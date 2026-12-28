import re
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.functions import Cast, ExtractDay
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
from .settings_models import RunnerSettings
from viberr_runner.native_contract import ARTIFACT_KINDS, digest
from viberr_runner.private_fix import KIND as PRIVATE_FIX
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
    "triage_report",
    "triage_discard",
}
PRESERVED_EVIDENCE.update(ARTIFACT_KINDS | ANALYSIS_EVIDENCE | PUBLICATION_RECEIPTS)


RETENTION_FIELDS = {
    "workspace_days": "workspace_retention_days",
    "document_days": "plan_retention_days",
    "log_days": "log_retention_days",
}
PROFILE_PIN = "configuration_snapshot__runner_configuration_id"


def legacy_profile(runner):
    profiles = list(RunnerSettings.objects.filter(identity=runner).order_by("pk")[:2])
    if len(profiles) > 1:
        return None
    saved = (
        profiles[0]
        if profiles
        else RunnerSettings.objects.filter(pk=1, identity__isnull=True).first()
    )
    if saved is None:
        return None
    # A different pin in history can outlive its profile. Preserve unpinned runs when ownership is ambiguous.
    if (
        Run.objects.filter(
            runner=runner, configuration_snapshot__has_key="runner_configuration_id"
        )
        .exclude(**{PROFILE_PIN: saved.pk})
        .exists()
    ):
        return None
    return saved


def legacy_profile_for_run(run):
    if "runner_configuration_id" in run.configuration_snapshot:
        return None
    return legacy_profile(run.runner_id)


def with_policy(runs, runner, legacy, *resources):
    # Keep JSON string quotes and reject an out-of-range pin before casting to the indexed PK type.
    runs = runs.alias(pin_text=Cast(PROFILE_PIN, models.CharField())).alias(
        retention_pin=models.Case(
            models.When(
                models.Q(pin_text__regex=r"^[1-9][0-9]{0,17}$")
                | models.Q(
                    pin_text__regex=r"^[1-9][0-9]{18}$", pin_text__lte=str(2**63 - 1)
                ),
                then=Cast("pin_text", models.BigIntegerField()),
            )
        )
    )
    pinned = RunnerSettings.objects.filter(pk=models.OuterRef("retention_pin"))
    # The saved default was selectable by an unassigned machine before shared profiles.
    owner = models.Q(identity=runner) | (
        models.Q(pk=1, identity__isnull=True)
        & ~models.Exists(RunnerSettings.objects.filter(identity=runner))
    )
    owned = pinned.filter(owner)
    for resource in resources:
        field = RETENTION_FIELDS[resource]
        frozen = Cast(f"configuration_snapshot__global__{field}", models.CharField())
        runs = runs.alias(frozen_days=frozen).annotate(
            **{
                resource: models.Case(
                    models.When(
                        **{f"{PROFILE_PIN}__isnull": True},
                        then=models.Value(getattr(legacy, field, None)),
                    ),
                    models.When(
                        ~models.Exists(pinned)
                        & models.Q(
                            retention_pin__isnull=False,
                            frozen_days__regex=r"^[1-9][0-9]{0,9}$",
                        ),
                        then=Cast(frozen, models.BigIntegerField()),
                    ),
                    default=models.Subquery(owned.values(field)[:1]),
                    output_field=models.BigIntegerField(),
                )
            }
        )
    return runs


def due(resource, removed_at=None):
    deadline = models.Q(
        **{f"{resource}__gt": 0, f"{resource}__lte": models.F("retention_age")}
    )
    return (
        deadline & models.Q(**{f"retention__{removed_at}__isnull": True})
        if removed_at
        else deadline
    )


def candidates(runner, legacy, now, *resources):
    runs = eligible_runs(runner).alias(
        retention_age=ExtractDay(models.Value(now) - models.F("finished_at"))
    )
    return with_policy(runs, runner, legacy, *resources).order_by("finished_at", "pk")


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


def connection_receipts(runner, run_ids):
    runs = eligible_runs(runner).filter(pk__in=run_ids).exclude(finish_digest="")
    return {
        str(run_id): digest
        for run_id, digest in runs.values_list("pk", "finish_digest")
    }


def purge_candidates(runner, now=None):
    now = now or timezone.now()
    runs = candidates(runner, legacy_profile(runner), now, "document_days", "log_days")
    return runs.filter(
        due("document_days", "documents_removed_at")
        | due("log_days", "logs_removed_at")
    )[:100]


def plan(runner, now=None):
    now = now or timezone.now()
    legacy = legacy_profile(runner)
    runs = candidates(runner, legacy, now, "workspace_days", "log_days")
    workspaces = runs.filter(due("workspace_days", "workspace_removed_at")).values_list(
        "pk", flat=True
    )[:100]
    logs = runs.filter(due("log_days", "local_logs_removed_at")).values_list(
        "pk", flat=True
    )[:100]
    return {
        "schema_version": 1,
        "policy": (
            {key: getattr(legacy, field) for key, field in RETENTION_FIELDS.items()}
            if legacy
            else {}
        ),
        "workspaces": [str(pk) for pk in workspaces],
        "logs": [str(pk) for pk in logs],
    }


@transaction.atomic
def workspace_removed(runner, run_id, status, resource="workspace"):
    if resource not in {"workspace", "logs"}:
        raise ValidationError({"resource": "Choose workspace or logs."})
    lock_controller(runner)
    run = owned_run(runner, run_id)
    name = "workspace_days" if resource == "workspace" else "log_days"
    runs = candidates(runner, legacy_profile_for_run(run), timezone.now(), name)
    if not runs.filter(due(name), pk=run.pk).exists():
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
    runs = with_policy(
        Run.objects.filter(pk=run_id),
        run.runner_id,
        legacy_profile_for_run(run),
        "document_days",
        "log_days",
    )
    document_days, log_days = runs.values_list("document_days", "log_days").get()
    if document_days is None and log_days is None:
        raise RunConflict("This run has no resolved retention policy.")
    age = (now - run.finished_at).days
    retention = RunRetention.objects.select_for_update().get(run=run)
    if document_days and 0 < document_days <= age:
        if retention.documents_removed_at is None:
            plans = PlanVersion.objects.filter(run=run)
            contexts = ContextSnapshot.objects.filter(run=run)
            artifacts = run.factory_artifacts.all()
            private_documents = run.evidence.filter(
                kind__in=[PRIVATE_FIX, "triage_input"]
            )
            summaries = list(artifacts.values("sequence", "role", "round", "digest"))
            count = (
                plans.count()
                + contexts.count()
                + len(summaries)
                + private_documents.count()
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
            private_documents.delete()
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
    if log_days and 0 < log_days <= age:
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
