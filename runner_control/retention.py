from datetime import timedelta
import re
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from .auth import token_digest
from .models import ContextSnapshot, PlanVersion, Run, RunRetention
from .services import (
    ANALYSIS_EVIDENCE,
    PUBLICATION_RECEIPTS,
    RunConflict,
    is_private_run,
    lock_controller,
    owned_run,
)
from .configuration import runner_settings
from vibearr_runner.native_contract import ARTIFACT_KINDS, digest
from vibearr_runner.private_fix import KIND as PRIVATE_FIX
from work_queue.services import normalized_issue_revision

PRESERVED_EVIDENCE = {
    "verified_delivery",
    "delivery",
    "validation",
    "progress",
    "recovery",
    "cancellation",
    "finish",
    "release",
    "factory_retention",
    "publication_observation",
    "review_input",
    "review_report",
}
PRESERVED_EVIDENCE.update(ARTIFACT_KINDS | ANALYSIS_EVIDENCE | PUBLICATION_RECEIPTS)


def policy(runner=None):
    settings = runner_settings(runner)
    return {
        "workspace_days": settings.workspace_retention_days,
        "document_days": settings.plan_retention_days,
        "log_days": settings.log_retention_days,
    }


def reported_terminal(run):
    return run.state == Run.State.COMPLETED or (
        run.state == Run.State.OBSOLETE
        and run.configuration_snapshot.get("execution_kind") == "native"
        and bool(run.finish_digest)
    )


def eligible(run):
    if not reported_terminal(run) or not run.finished_at:
        return False
    retention = RunRetention.objects.filter(run=run).first()
    return bool(retention and retention.reporting_acknowledged_at)


@transaction.atomic
def acknowledge(runner, run_id, claim_token, finish_digest):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    if not reported_terminal(run) or not run.finish_digest:
        raise RunConflict(
            "Only confirmed completed reporting can release retention protection."
        )
    if not constant_time_compare(run.claim_digest, token_digest(str(claim_token))):
        raise RunConflict("Reporting acknowledgement has a stale claim.")
    if not constant_time_compare(run.finish_digest, finish_digest):
        raise RunConflict(
            "Reporting acknowledgement does not match the completed result."
        )
    retention, _ = RunRetention.objects.get_or_create(run=run)
    if not retention.reporting_acknowledged_at:
        retention.reporting_acknowledged_at = timezone.now()
        retention.save(update_fields=["reporting_acknowledged_at"])
    return retention


def eligible_runs(runner):
    return Run.objects.filter(
        models.Q(state=Run.State.COMPLETED)
        | (
            models.Q(
                state=Run.State.OBSOLETE,
                configuration_snapshot__execution_kind="native",
            )
            & ~models.Q(finish_digest="")
        ),
        runner=runner,
        finished_at__isnull=False,
        retention__reporting_acknowledged_at__isnull=False,
    )


def purge_candidates(runner, now=None):
    now = now or timezone.now()
    effective = policy(runner)
    documents = models.Q(
        finished_at__lte=now - timedelta(days=effective["document_days"]),
        retention__documents_removed_at__isnull=True,
    )
    logs = models.Q(
        finished_at__lte=now - timedelta(days=effective["log_days"]),
        retention__logs_removed_at__isnull=True,
    )
    return (
        eligible_runs(runner)
        .filter(documents | logs)
        .distinct()
        .order_by("finished_at")[:100]
    )


def plan(runner, now=None):
    now = now or timezone.now()
    effective = policy(runner)
    cutoff = now - timedelta(days=effective["workspace_days"])
    candidates = (
        eligible_runs(runner)
        .filter(finished_at__lte=cutoff, retention__workspace_removed_at__isnull=True)
        .order_by("finished_at")[:100]
    )
    log_cutoff = now - timedelta(days=effective["log_days"])
    logs = (
        eligible_runs(runner)
        .filter(
            finished_at__lte=log_cutoff, retention__local_logs_removed_at__isnull=True
        )
        .order_by("finished_at")[:100]
    )
    return {
        "schema_version": 1,
        "policy": effective,
        "workspaces": [str(run.pk) for run in candidates],
        "logs": [str(run.pk) for run in logs],
    }


@transaction.atomic
def workspace_removed(runner, run_id, status, resource="workspace"):
    if resource not in {"workspace", "logs"}:
        raise ValidationError({"resource": "Choose workspace or logs."})
    lock_controller(runner)
    run = owned_run(runner, run_id)
    cutoff = timezone.now() - timedelta(
        days=policy(runner)["workspace_days" if resource == "workspace" else "log_days"]
    )
    if not eligible(run) or run.finished_at > cutoff:
        raise RunConflict("Run remains protected from workspace retention.")
    if status not in {"removed", "missing"}:
        raise ValidationError({"status": "Report removed or missing."})
    retention = RunRetention.objects.select_for_update().get(run=run)
    if resource == "logs":
        retention.local_logs_removed_at = (
            retention.local_logs_removed_at or timezone.now()
        )
    else:
        retention.workspace_removed_at = (
            retention.workspace_removed_at or timezone.now()
        )
        retention.local_status = status
    retention.save()
    return retention


@transaction.atomic
def purge_run(run_id, now=None):
    # Controller lock and a fresh eligibility check are mandatory for the immutable-document escape hatch.
    lock_controller()
    run = Run.objects.select_for_update().get(pk=run_id)
    if not eligible(run):
        raise RunConflict("Active or unacknowledged runs cannot be purged.")
    now = now or timezone.now()
    effective = policy(run.runner)
    retention = RunRetention.objects.select_for_update().get(run=run)
    if run.finished_at <= now - timedelta(days=effective["document_days"]):
        if retention.documents_removed_at is None:
            plans = PlanVersion.objects.filter(run=run)
            contexts = ContextSnapshot.objects.filter(run=run)
            artifacts = run.factory_artifacts.all()
            private_fixes = run.evidence.filter(kind=PRIVATE_FIX)
            summaries = list(artifacts.values("sequence", "role", "round", "digest"))
            count = (
                plans.count()
                + contexts.count()
                + len(summaries)
                + private_fixes.count()
            )
            if summaries:
                run.evidence.create(
                    operation_id=uuid4(),
                    kind="factory_retention",
                    payload={
                        "schema_version": 1,
                        "count": len(summaries),
                        "digest": digest(summaries),
                    },
                )
            # Reverse version references are removed together; external references still PROTECT.
            models.QuerySet.delete(artifacts)
            private_fixes.delete()
            models.QuerySet.update(plans, supersedes=None)
            models.QuerySet.delete(plans)
            models.QuerySet.delete(contexts)
            retention.documents_removed = count
            retention.documents_removed_at = now
            if run.configuration_snapshot.get(
                "execution_kind"
            ) == "native" and not is_private_run(run):
                original = run.source_snapshot
                tombstone = {"purged": True, "digest": digest(original)}
                from .publication_services import publication_facts

                if (
                    run.native_outcome == "delivered"
                    or publication_facts().filter(run=run).exists()
                ):
                    for field in (
                        "repository_id",
                        "repository_owner_id",
                        "issue_number",
                    ):
                        if type(original.get(field)) is int:
                            tombstone[field] = original[field]
                elif run.native_outcome in {"needs_info", "rejected"}:
                    revision = original.get("revision")
                    if isinstance(revision, str) and re.fullmatch(
                        r"[a-f0-9]{64}", revision
                    ):
                        tombstone["revision"] = revision
                        metadata = original.get("metadata")
                        if (
                            isinstance(metadata, dict)
                            and metadata.get("revision_version") == 2
                        ):
                            tombstone["revision_version"] = 2
                        else:
                            normalized_revision = normalized_issue_revision(original)
                            if normalized_revision:
                                tombstone["normalized_revision"] = normalized_revision
                Run.objects.filter(pk=run.pk).update(source_snapshot=tombstone)
                from work_queue.models import QueueItem

                newer = Run.objects.filter(
                    item=run.item, created_at__gt=run.created_at
                ).exclude(state=Run.State.OBSOLETE)
                if not newer.exists() and run.item.source_snapshot == original:
                    QueueItem.objects.filter(
                        pk=run.item_id, source_snapshot=original
                    ).update(source_snapshot=tombstone)
    if run.finished_at <= now - timedelta(days=effective["log_days"]):
        if retention.logs_removed_at is None:
            entries = run.evidence.exclude(kind__in=PRESERVED_EVIDENCE)
            retention.artifacts_removed = entries.count()
            entries.delete()
            retention.logs_removed_at = now
            if run.native_status:
                status = dict(run.native_status, detail="")
                Run.objects.filter(pk=run.pk).update(native_status=status)
    retention.save()
    return retention
