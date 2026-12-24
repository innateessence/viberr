import re
import uuid
from datetime import UTC, timedelta

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Case, F, IntegerField, OuterRef, Q, Subquery, When
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from credentials.models import APISettings
from projects.models import Project, ValidationChecks
from projects.validators import normalize_repository_url, validate_branch
from viberr_runner.analysis_contract import (
    AnalysisContractError,
    validate_analysis_identity,
)

from .github import issue_revision, pull_revision
from .models import IssueDecision, MergeEvidence, QueueItem


ISSUE_MONITORING_DISABLED = "Project issue monitoring is disabled."
ISSUE_HOLD_LABELS = ("viberr:hold", "vibearr:hold")
ISSUE_AUTHOR_NOT_PERMITTED = "Issue author is not permitted."
ISSUE_CLOSED_CANCELLATION = "GitHub issue was closed."
REVIEW_WAIT_REASON = "Waiting for private review."
ANALYSIS_WAIT_REASON = "Waiting for private project analysis."
READ_ONLY_SOURCES = (QueueItem.Source.PULL, QueueItem.Source.ANALYSIS)
REVIEW_WITHDRAWN = "Pull request is no longer eligible for review."
REVIEW_ID_FIELDS = (
    "repository_id",
    "repository_owner_id",
    "number",
    "pull_id",
    "head_repository_id",
    "head_owner_id",
)
REVIEW_PULL_FIELDS = (
    "repository_id",
    "repository_owner_id",
    "number",
    "pull_id",
    "base_ref",
    "base_sha",
    "head_repository_id",
    "head_owner_id",
    "head_ref",
    "head_sha",
    "draft",
)
ISSUE_LABEL_REASONS = (
    ({"duplicate"}, "Issue is labeled as a duplicate."),
    ({"question"}, "Issue is labeled as a question."),
    ({"design", "needs design", "needs-design"}, "Issue needs a design decision."),
)


def claim_auto_sync(saved, *, now=None):
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=saved.auto_sync_interval_seconds)
    due = Q(last_auto_sync_at__isnull=True) | Q(last_auto_sync_at__lte=cutoff)
    matching = APISettings.objects.filter(pk=saved.pk).filter(due)
    return matching.update(last_auto_sync_at=now) == 1


def enqueue_item(
    *, project, title, instructions="", priority=QueueItem.Priority.NORMAL
):
    title = title.strip()
    instructions = instructions.strip()
    item = QueueItem(
        project=project, title=title, instructions=instructions, priority=priority
    )
    item.full_clean()
    item.save()
    return item


def issue_directives(body):
    dependencies = []
    branch = ""
    for line in body.splitlines():
        line = line.strip()
        if line.lower().startswith("depends on:"):
            value = line.split(":", 1)[1].strip()
            if dependencies or not re.fullmatch(
                r"#[1-9][0-9]*(?:\s*,\s*#[1-9][0-9]*)*", value
            ):
                return (
                    [],
                    branch,
                    "Malformed or cross-repository dependencies; use Depends on: #123, #124.",
                )
            numerals = [part.strip()[1:] for part in value.split(",")]
            if any(len(number) > 19 for number in numerals):
                return [], branch, "Dependency issue number is too large."
            dependencies = [int(number) for number in numerals]
            if any(number >= 2**63 for number in dependencies):
                return [], branch, "Dependency issue number is too large."
        if line.lower().startswith("branch:"):
            value = line.split(":", 1)[1].strip()
            try:
                validate_branch(value)
                if not value or len(value) > 200 or value.startswith("refs/") or branch:
                    raise ValidationError("Invalid branch")
            except ValidationError:
                return dependencies, "", "Invalid or repeated Branch directive."
            branch = value
    return dependencies, branch, ""


def repository_authority_state(project):
    fields = (
        "github_authority_version",
        "github_repository_id",
        "github_owner_id",
        "github_default_branch",
        "repository_url",
    )
    return {field: getattr(project, field) for field in fields}


def observed_owner_transfer(repository, expected):
    return bool(
        repository
        and repository["repository_id"] == expected["github_repository_id"]
        and expected["github_owner_id"] is not None
        and repository["owner_id"] != expected["github_owner_id"]
    )


class RepositoryObservationSuperseded(ValidationError):
    pass


class RepositoryOwnerChanged(Exception):
    pass


def verify_observed_repository_owner(
    repository_id, owner_id, expected_id, expected_owner
):
    if (
        type(repository_id) is int
        and repository_id == expected_id
        and type(owner_id) is int
        and 0 < owner_id < 2**63
        and owner_id != expected_owner
    ):
        raise RepositoryOwnerChanged


def revoke_observed_repository_owner(project, expected):
    """Record an owner change under the caller's locked, reauthorized source scope."""
    from runner_control.services import RunConflict

    try:
        verify_repository_authority(project, expected)
    except ValidationError as exc:
        raise RunConflict(
            "Repository authority changed during the GitHub read."
        ) from exc
    # A partial read has no verified canonical URL for the new owner.
    Project.objects.filter(pk=project.pk).update(
        github_owner_id=None,
        github_authority_version=project.github_authority_version + 1,
        runner_approvals={},
        access_version=project.access_version + 1,
    )


def verify_repository_authority(project, expected):
    if project.deleted_at:
        raise ValidationError("This project was deleted.")
    current = repository_authority_state(project)
    if current == expected:
        return
    version = "github_authority_version"
    previous = {**current, version: expected[version]}
    error = ValidationError
    if previous == expected and current[version] > expected[version]:
        error = RepositoryObservationSuperseded
    raise error(
        "Repository authority changed during source collection; refresh and retry."
    )


def verify_sync_lease(project, token, *, shared=False):
    if shared and not project.sync_enabled:
        raise ValidationError("Project synchronization is disabled.")
    if not shared and not project.issue_monitoring_enabled:
        raise ValidationError(ISSUE_MONITORING_DISABLED)
    if (
        project.sync_lock_token != token
        or not project.sync_lock_until
        or project.sync_lock_until <= timezone.now()
    ):
        raise ValidationError("Project synchronization lease expired.")


def normalized_issue_revision(snapshot):
    if not isinstance(snapshot, dict):
        return None
    metadata = snapshot.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    retained = snapshot.get("normalized_revision")
    if snapshot.get("revision_version") == 2 or metadata.get("revision_version") == 2:
        retained = snapshot.get("revision")
    if retained is not None:
        return (
            retained
            if isinstance(retained, str) and re.fullmatch(r"[0-9a-f]{64}", retained)
            else None
        )
    try:
        return issue_revision(
            {**metadata, "number": snapshot["issue_number"], "state": "open"}
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def bind_legacy_issues(project, repository):
    QueueItem.objects.filter(
        project=project,
        source=QueueItem.Source.GITHUB,
        github_repository_id__isnull=True,
        issue_repository=project.repository_url,
    ).update(
        github_repository_id=repository["repository_id"],
        issue_repository=repository["repository_url"],
    )


@transaction.atomic
def accept_repository_observation(*, project, repository, expected):
    current = Project.all_objects.select_for_update().get(pk=project.pk)
    verify_repository_authority(current, expected)
    if (
        current.github_repository_id
        and current.github_repository_id != repository["repository_id"]
    ):
        raise ValidationError("Repository identity changed; observation is blocked.")
    approvals = current.runner_approvals
    access_version = current.access_version
    if (
        current.github_owner_id is not None
        and current.github_owner_id != repository["owner_id"]
    ):
        approvals = {}
        access_version += 1
    elif (
        current.github_repository_id is None
        and current.repository_url.casefold() == repository["repository_url"].casefold()
    ):
        # Pin first verification without interrupting a manual claim against the approved URL.
        approvals = {
            profile: (
                {
                    **pin,
                    "repository_id": repository["repository_id"],
                    "repository_owner_id": repository["owner_id"],
                }
                if pin["repository_id"] is None
                and pin["repository_url"].casefold()
                == current.repository_url.casefold()
                else pin
            )
            for profile, pin in approvals.items()
        }
    Project.objects.filter(pk=current.pk).update(
        github_repository_id=repository["repository_id"],
        github_owner_id=repository["owner_id"],
        github_default_branch=repository["default_branch"],
        repository_url=repository["repository_url"],
        github_authority_version=current.github_authority_version + 1,
        runner_approvals=approvals,
        access_version=access_version,
    )
    current.refresh_from_db()
    return current


@transaction.atomic
def import_issue(
    *,
    project,
    number,
    title,
    body,
    state,
    sync_lock_token=None,
    expected_revision=None,
    expected_authority=None,
    **metadata,
):
    project = Project.all_objects.select_for_update().get(pk=project.pk)
    if project.deleted_at:
        return False
    if expected_authority is not None:
        verify_repository_authority(project, expected_authority)
    if sync_lock_token is not None:
        verify_sync_lease(project, sync_lock_token)
    repository = normalize_repository_url(project.repository_url)
    identity = {"project": project, "issue_number": number}
    repository_id = metadata.get("repository_id") or project.github_repository_id
    if repository_id:
        identity["github_repository_id"] = repository_id
        legacy = QueueItem.all_objects.filter(
            project=project,
            issue_number=number,
            github_repository_id__isnull=True,
            issue_repository=repository,
        )
        legacy.update(github_repository_id=repository_id)
    else:
        identity["issue_repository"] = repository
    item, created = QueueItem.all_objects.get_or_create(
        **identity,
        defaults={
            "source": QueueItem.Source.GITHUB,
            "title": title[:200],
            "instructions": body,
            "issue_repository": repository,
        },
    )
    if item.deleted_at:
        return False
    if expected_revision is not None and item.issue_revision != expected_revision:
        raise ValidationError(
            "Issue instructions changed after claim; retry explicitly with refreshed context."
        )
    upstream_updated = metadata.get("updated_at")
    upstream_updated = (
        parse_datetime(upstream_updated)
        if isinstance(upstream_updated, str)
        else upstream_updated
    )
    if (
        item.issue_updated_at
        and upstream_updated
        and upstream_updated < item.issue_updated_at
    ):
        return False
    dependencies, branch, error = issue_directives(body)
    labels = metadata.get("labels", [])
    revision = metadata.get("revision", "")
    if (
        item.status == QueueItem.Status.RUNNING
        and item.issue_revision == item.source_snapshot.get("revision")
        and metadata.get("revision_version") == 2
        and revision == normalized_issue_revision(item.source_snapshot)
    ):
        # An upgrade in digest format must not invalidate an unchanged claim.
        revision = item.issue_revision
    observed_at = timezone.now()
    values = {
        "issue_state": state,
        "issue_repository": repository,
        "source_metadata": {**metadata, "title": title, "body": body},
        "github_issue_id": metadata.get("issue_id"),
        "author_id": metadata.get("author_id"),
        "author_login": metadata.get("author_login", ""),
        "issue_labels": labels,
        "issue_created_at": metadata.get("created_at"),
        "issue_updated_at": metadata.get("updated_at"),
        "issue_revision": revision,
        "issue_synced_at": observed_at,
        "dependencies": dependencies,
        "requested_branch": branch,
        "selection_error": error,
    }
    QueueItem.objects.filter(pk=item.pk).update(**values)
    priority = issue_priority(labels)
    if state == QueueItem.IssueState.OPEN:
        QueueItem.objects.filter(pk=item.pk, status=QueueItem.Status.CLOSED).update(
            status=QueueItem.Status.QUEUED, finished_at=None
        )
    queued = QueueItem.objects.filter(
        pk=item.pk, status=QueueItem.Status.QUEUED, followup={}
    )
    queued.update(title=title[:200], instructions=body, priority=priority)
    if state == QueueItem.IssueState.CLOSED:
        queued.update(status=QueueItem.Status.CLOSED, finished_at=timezone.now())
    if state == "closed" or any(label in labels for label in ISSUE_HOLD_LABELS):
        from runner_control.models import Run

        Run.objects.filter(
            item=item, state=Run.State.ACTIVE, cancellation_requested_at__isnull=True
        ).update(
            cancellation_requested_at=observed_at,
            cancellation_reason=(
                ISSUE_CLOSED_CANCELLATION
                if state == "closed"
                else "GitHub issue was held."
            ),
            updated_at=observed_at,
        )
    return created


def issue_priority(labels):
    if "viberr:priority-high" in labels or "vibearr:priority-high" in labels:
        return QueueItem.Priority.HIGH
    if "viberr:priority-low" in labels or "vibearr:priority-low" in labels:
        return QueueItem.Priority.LOW
    return QueueItem.Priority.NORMAL


def dependency_wait_reason(item, *, evidence=None, issues=None):
    if not item.dependencies:
        return ""
    if evidence is None:
        evidence = set(
            MergeEvidence.objects.filter(
                repository_id=item.github_repository_id
            ).values_list("issue_number", flat=True)
        )
    if issues is None:
        issues = {
            number: (error, dependencies)
            for number, error, dependencies in QueueItem.objects.filter(
                project=item.project, github_repository_id=item.github_repository_id
            ).values_list("issue_number", "selection_error", "dependencies")
        }
    visited = set()
    pending = [(item.issue_number, ())]
    while pending:
        number, ancestors = pending.pop()
        if number in ancestors:
            return "Cyclic issue dependencies."
        if number in visited:
            continue
        visited.add(number)
        if number not in issues:
            return f"Missing dependency #{number}."
        error, dependencies = issues[number]
        if error:
            return error
        for dependency in dependencies:
            if dependency not in issues and dependency not in evidence:
                return f"Missing dependency #{dependency}."
            if dependency not in evidence:
                pending.append((dependency, (*ancestors, number)))
    unmet = [number for number in item.dependencies if number not in evidence]
    return f"Waiting for verified merge of #{unmet[0]}." if unmet else ""


def work_branch(item):
    if item.branch_name or item.requested_branch:
        return item.branch_name or item.requested_branch
    return (
        f"viberr/issue-{item.issue_number}"
        if item.source == QueueItem.Source.GITHUB
        else f"viberr/manual-{item.pk}"
    )


def branch_wait_reason(item):
    branch = work_branch(item)
    try:
        validate_branch(branch)
    except ValidationError:
        return "Invalid work branch."
    project = item.project
    if branch in {project.base_branch, project.github_default_branch, "HEAD"}:
        return "Requested branch is the repository base branch."
    if item.source == QueueItem.Source.GITHUB and branch.startswith(
        ("viberr/manual-", "vibearr/manual-")
    ):
        return "Requested branch collides with the reserved manual work namespace."
    others = (
        QueueItem.all_objects.filter(project=project)
        .exclude(pk=item.pk)
        .exclude(branch_name="")
    )
    if others.filter(branch_name=branch).exists():
        return "Requested branch collides with another work item."
    return ""


def issue_source_wait_reason(item):
    project = item.project
    if not project.issue_monitoring_enabled:
        return ISSUE_MONITORING_DISABLED
    if item.issue_state != QueueItem.IssueState.OPEN:
        return "Issue is closed."
    if any(label in item.issue_labels for label in ISSUE_HOLD_LABELS):
        return "Issue is held on GitHub."
    complete = (
        item.github_repository_id
        and item.github_issue_id
        and item.author_id
        and item.issue_created_at
        and item.issue_updated_at
        and item.issue_revision
        and project.github_owner_id
        and project.enabled_at
        and (project.base_branch or project.github_default_branch)
    )
    if not complete or item.github_repository_id != project.github_repository_id:
        return "Waiting for complete GitHub source context."
    if project.sync_error and item.status != QueueItem.Status.RUNNING:
        return "Waiting for successful GitHub reconciliation."
    permitted = project.permitted_author_ids or [project.github_owner_id]
    if item.author_id not in permitted:
        return ISSUE_AUTHOR_NOT_PERMITTED
    if not project.backfill_issues and item.issue_created_at < project.enabled_at:
        return "Historical issue; project backfill is disabled."
    return ""


def source_wait_reason(
    item,
    *,
    check_issue_work=None,
    run=None,
    lock_followup=False,
    followup_configuration=None,
):
    if item.deleted_at or item.project.deleted_at:
        return "This work item or project was deleted."
    if item.source == QueueItem.Source.PULL:
        return review_wait_reason(item)
    if item.source == QueueItem.Source.ANALYSIS:
        return analysis_wait_reason(item)
    project = item.project
    followup = None
    if item.status == QueueItem.Status.QUEUED:
        if item.followup:
            from runner_control.followup_services import followup_wait_reason

            reason = followup_wait_reason(
                item, followup_configuration, lock=lock_followup
            )
            if reason:
                return reason
            followup = item.followup
        elif native_delivery_exists(item):
            return "Prior native delivery requires reconciliation before another execution."
    elif run is not None:
        followup = run.configuration_snapshot.get("followup")
    if item.source == QueueItem.Source.MANUAL:
        if followup and not project.issue_monitoring_enabled:
            return ISSUE_MONITORING_DISABLED
        return branch_wait_reason(item)
    reason = issue_source_wait_reason(item)
    if reason:
        return reason
    if (item.result_url and not followup) or MergeEvidence.objects.filter(
        repository_id=item.github_repository_id, issue_number=item.issue_number
    ).exists():
        return "Issue already has delivery or merge evidence."
    if item.status == QueueItem.Status.QUEUED and not followup:
        from runner_control.models import RunEvidence

        if RunEvidence.objects.filter(
            run__item=item, kind="verified_delivery"
        ).exists():
            return "Prior delivery requires reconciliation before another execution."
    if item.selection_error:
        return item.selection_error
    reason = branch_wait_reason(item) or dependency_wait_reason(item)
    if reason:
        return reason
    if check_issue_work is None:
        check_issue_work = item.status == QueueItem.Status.QUEUED
    if not check_issue_work:
        return ""
    return issue_work_wait_reason(
        item, owned_pull=followup["pull_number"] if followup else None
    )


def issue_work_wait_reason(item, *, competing_pulls=None, owned_pull=None):
    if (
        QueueItem.objects.filter(
            github_repository_id=item.github_repository_id,
            issue_number=item.issue_number,
            status=QueueItem.Status.RUNNING,
        )
        .exclude(pk=item.pk)
        .exists()
    ):
        return "This issue already has active work in Viberr."
    return issue_selection_wait_reason(
        item, competing_pulls=competing_pulls, owned_pull=owned_pull
    )


def issue_selection_wait_reason(
    item, *, competing_pulls=None, owned_pull=None, assigned=None
):
    labels = {label.strip().lower() for label in item.issue_labels}
    if labels & {"in progress", "in-progress"}:
        return "Issue is labeled as work in progress."
    if assigned is None:
        assigned = bool(item.source_metadata.get("assigned"))
    if assigned:
        return "Issue is already assigned on GitHub."
    for names, reason in ISSUE_LABEL_REASONS:
        if labels & names:
            return reason
    pulls = item.competing_pulls if competing_pulls is None else competing_pulls
    competing = next((number for number in pulls if number != owned_pull), None)
    if competing is not None:
        return f"Open pull request #{competing} already references this issue."
    return ""


def save_issue_decision(item, reason):
    IssueDecision.objects.get_or_create(
        item=item, revision=item.issue_revision, reason=reason
    )


def reconsiderable_issue(item):
    from runner_control.models import Run

    revision = item.source_snapshot.get("revision")
    if not revision or revision == item.issue_revision:
        return False
    if item.source_metadata.get("revision_version") == 2 and normalized_issue_revision(
        item.source_snapshot
    ) in (None, item.issue_revision):
        return False
    latest = item.runs.order_by("-created_at", "-pk").first()
    return (
        latest is not None
        and latest.state == Run.State.COMPLETED
        and latest.native_outcome in {"needs_info", "rejected"}
        and latest.source_snapshot.get("revision") == revision
    )


def reconcile_issue_selection(project, competing_pulls):
    """Apply only a complete repository scan while the caller owns the project lock."""
    items = QueueItem.objects.filter(
        project=project,
        source=QueueItem.Source.GITHUB,
        issue_state=QueueItem.IssueState.OPEN,
        github_repository_id=project.github_repository_id,
        status__in=(
            QueueItem.Status.QUEUED,
            QueueItem.Status.RUNNING,
            QueueItem.Status.FAILED,
        ),
    )
    for item in items.iterator():
        item.project = project
        pulls = sorted(competing_pulls.get(item.issue_number, ()))
        if pulls != item.competing_pulls:
            QueueItem.objects.filter(pk=item.pk).update(competing_pulls=pulls)
            item.competing_pulls = pulls
        reconsider = item.status == QueueItem.Status.FAILED and reconsiderable_issue(
            item
        )
        if reconsider:
            item.status = QueueItem.Status.QUEUED
        if item.status != QueueItem.Status.QUEUED:
            continue
        reason = issue_work_wait_reason(item)
        if (reason or reconsider) and not source_wait_reason(
            item, check_issue_work=False
        ):
            if item.followup:
                reason = issue_work_wait_reason(
                    item, owned_pull=item.followup["pull_number"]
                )
            if reason:
                save_issue_decision(item, reason)
            elif reconsider:
                reset_retry_item(item)


def _owned_review_pulls(repository_id, numbers):
    from runner_control.publication_services import publication_facts

    facts = (
        publication_facts()
        .filter(payload__workspace__repository_id=repository_id)
        .filter(
            Q(payload__pull_request__number__in=numbers)
            | Q(payload__delivery__pull_request__number__in=numbers)
        )
        .order_by()
        .values_list(
            "payload__pull_request__number", "payload__delivery__pull_request__number"
        )
    )
    return {native or verified for native, verified in facts}


def review_wait_reason(item, *, owned=None):
    project = item.project
    if item.deleted_at or project.deleted_at:
        return "This work item or project was deleted."
    if not project.review_monitoring_enabled:
        return "Project pull request review is disabled."
    if item.selection_error:
        return REVIEW_WITHDRAWN
    if project.sync_review_failed:
        return "Waiting for successful pull request reconciliation."
    pull = item.source_metadata
    if (
        not isinstance(pull, dict)
        or set(pull) != set(REVIEW_PULL_FIELDS)
        or pull["draft"] is not False
        or any(
            type(pull[key]) is not int or not 0 < pull[key] < 2**63
            for key in REVIEW_ID_FIELDS
        )
        or pull["repository_id"] != item.github_repository_id
        or pull["repository_id"] != project.github_repository_id
        or pull["repository_owner_id"] != project.github_owner_id
        or pull["number"] != item.pull_number
        or item.followup
        or (
            pull["head_repository_id"] == pull["repository_id"]
            and pull["head_owner_id"] != pull["repository_owner_id"]
        )
    ):
        return "Waiting for complete pull request source context."
    try:
        for side in ("base", "head"):
            pull_revision({"ref": pull[f"{side}_ref"], "sha": pull[f"{side}_sha"]})
    except (ValueError, ValidationError):
        return "Waiting for complete pull request source context."
    if owned is None:
        owned = _owned_review_pulls(item.github_repository_id, [item.pull_number])
    return REVIEW_WITHDRAWN if item.pull_number in owned else ""


def _review_results(items, repository_id, ready):
    from runner_control.models import Run, RunEvidence

    discovery_cancellation = RunEvidence.objects.filter(
        run_id=OuterRef("pk"), kind="cancellation", payload__source="review_discovery"
    ).values("payload__requested_at")[:1]
    runs = (
        Run.objects.filter(
            item_id__in=[item.pk for item in items],
            state=Run.State.COMPLETED,
            configuration_snapshot__review__repository_id=repository_id,
            configuration_snapshot__review__head_sha__in={
                pull["head_sha"] for pull in ready.values()
            },
        )
        .filter(
            Q(result_status=QueueItem.Status.SUCCEEDED, native_outcome="reviewed")
            | Q(
                result_status=QueueItem.Status.FAILED,
                retry_requested_at__isnull=True,
                native_outcome="failed",
            )
            | Q(
                result_status=QueueItem.Status.FAILED,
                native_outcome="canceled",
                cancellation_requested_at__isnull=False,
                cancellation_confirmed_at__isnull=False,
            )
        )
        .annotate(discovery_cancellation=Subquery(discovery_cancellation))
        .order_by("-created_at", "-pk")
        .values_list(
            "pk",
            "item_id",
            "item__pull_number",
            "configuration_snapshot__review",
            "result_status",
            "finished_at",
            "claim_digest",
            "cancellation_requested_at",
            "discovery_cancellation",
        )
    )
    outcomes = {}
    for (
        run_id,
        item_id,
        number,
        pinned,
        status,
        finished_at,
        claim_digest,
        canceled_at,
        superseded_at,
    ) in runs:
        current = ready[number]
        if number != pinned.get("number") or current["head_sha"] != pinned["head_sha"]:
            continue
        if status == QueueItem.Status.FAILED and (
            current != pinned
            or (canceled_at and canceled_at.isoformat() == superseded_at)
        ):
            continue
        if item_id not in outcomes or (
            status == QueueItem.Status.SUCCEEDED
            and outcomes[item_id][0] == QueueItem.Status.FAILED
        ):
            outcomes[item_id] = (status, finished_at, claim_digest, run_id)
    return outcomes


def _reconcile_review_item(item, pull, eligible, active, outcomes, now):
    from runner_control.auth import token_digest
    from runner_control.models import Run, RunEvidence

    values = {}
    if pull is not None and pull != item.source_metadata:
        values["source_metadata"] = pull
    if active or item.status == QueueItem.Status.RUNNING:
        if active:
            pinned = (
                active.configuration_snapshot.get("review") or active.source_snapshot
            )
            if not eligible or (pinned and pinned != pull):
                requested = Run.objects.filter(
                    pk=active.pk,
                    state=Run.State.ACTIVE,
                    cancellation_requested_at__isnull=True,
                ).update(
                    cancellation_requested_at=now,
                    cancellation_reason=(
                        "Pull request revision changed."
                        if eligible
                        else REVIEW_WITHDRAWN
                    ),
                    updated_at=now,
                )
                if requested:
                    RunEvidence.objects.create(
                        run=active,
                        operation_id=uuid.uuid4(),
                        kind="cancellation",
                        payload={
                            "source": "review_discovery",
                            "requested_at": now.isoformat(),
                        },
                    )
        values["selection_error"] = "" if eligible else REVIEW_WITHDRAWN
    elif (
        item.status != QueueItem.Status.CLOSED
        or item.selection_error == REVIEW_WITHDRAWN
    ):
        if eligible:
            head = pull["head_sha"]
            status, finished_at, completed_claim, _ = outcomes.get(
                item.pk, (QueueItem.Status.QUEUED, None, "", None)
            )
            values["selection_error"] = ""
            if status == QueueItem.Status.QUEUED:
                if item.status != status:
                    values.update(_retry_values())
            elif (
                status != item.status
                or head != item.source_metadata.get("head_sha")
                or head != item.source_snapshot.get("head_sha", head)
                or (
                    item.claim_token
                    and completed_claim
                    and token_digest(str(item.claim_token)) != completed_claim
                )
            ):
                values.update(
                    _retry_values(), status=status, finished_at=finished_at or now
                )
        else:
            values["selection_error"] = REVIEW_WITHDRAWN
            if item.status == QueueItem.Status.QUEUED:
                values.update(status=QueueItem.Status.CLOSED, finished_at=now)
    changed = {
        key: value for key, value in values.items() if getattr(item, key) != value
    }
    if changed:
        QueueItem.objects.filter(pk=item.pk).update(**changed)


def reconcile_review_pulls(project, pulls):
    """Apply a complete, normalized pull scan under the authorized project lock."""
    from runner_control.models import Run

    repository_id = project.github_repository_id
    if project.deleted_at or not project.review_monitoring_enabled:
        raise ValidationError("Project review monitoring is disabled.")
    if repository_id is None or project.github_owner_id is None:
        raise ValidationError("Pull request discovery requires a verified repository.")
    observed = {}
    for pull in pulls:
        number = pull["number"]
        if (
            pull["repository_id"] != repository_id
            or pull["repository_owner_id"] != project.github_owner_id
            or number in observed
        ):
            raise ValidationError(
                "Pull request scan does not match the verified repository."
            )
        observed[number] = {field: pull[field] for field in REVIEW_PULL_FIELDS}

    items = QueueItem.all_objects.filter(
        project=project,
        source=QueueItem.Source.PULL,
        github_repository_id=repository_id,
    )
    needs_withdrawal = (
        Q(deleted_at__isnull=True)
        & ~Q(status=QueueItem.Status.CLOSED)
        & (Q(status=QueueItem.Status.RUNNING) | ~Q(selection_error=REVIEW_WITHDRAWN))
    )
    existing = {
        item.pull_number: item
        for item in items.filter(Q(pull_number__in=observed) | needs_withdrawal)
    }
    owned = _owned_review_pulls(repository_id, observed)
    ready = {
        number: pull
        for number, pull in observed.items()
        if not pull["draft"] and number not in owned
    }
    active = {
        run.item_id: run
        for run in Run.objects.filter(
            item_id__in=[item.pk for item in existing.values() if not item.deleted_at],
            state=Run.State.ACTIVE,
        )
    }
    outcomes = _review_results(
        [
            item
            for number, item in existing.items()
            if number in ready and not item.deleted_at
        ],
        repository_id,
        ready,
    )
    now = timezone.now()
    for number, item in existing.items():
        if not item.deleted_at:
            _reconcile_review_item(
                item,
                observed.get(number),
                number in ready,
                active.get(item.pk),
                outcomes,
                now,
            )
    new = [
        QueueItem(
            project=project,
            source=QueueItem.Source.PULL,
            github_repository_id=repository_id,
            pull_number=number,
            title=f"Review PR #{number}",
            source_metadata=pull,
        )
        for number, pull in ready.items()
        if number not in existing
    ]
    QueueItem.objects.bulk_create(new)
    return len(new)


def _analysis_revision_matches(project, revision):
    return (
        revision["repository_id"] == project.github_repository_id
        and revision["owner_id"] == project.github_owner_id
        and revision["branch"] == (project.base_branch or project.github_default_branch)
    )


def analysis_wait_reason(item, *, check_schedule=True, now=None):
    project = item.project
    if item.deleted_at or project.deleted_at:
        return "This work item or project was deleted."
    if not project.analysis_monitoring_enabled:
        return "Project analysis is disabled."
    if project.validation_profile != ValidationChecks.STDLIB:
        return "Project analysis requires the Python 3.12 unittest checks."
    if project.sync_analysis_failed:
        return "Waiting for successful base branch reconciliation."
    try:
        revision = validate_analysis_identity(item.source_metadata)
    except AnalysisContractError:
        return "Waiting for verified base branch source."
    if (
        not _analysis_revision_matches(project, revision)
        or item.github_repository_id != revision["repository_id"]
        or item.followup
    ):
        return "Waiting for verified base branch source."
    if check_schedule and item.status == QueueItem.Status.QUEUED:
        today = (now or timezone.now()).astimezone(UTC).date()
        if item.analysis_last_claim_day and item.analysis_last_claim_day >= today:
            return "Waiting for the next scheduled project analysis."
        if revision["day"] != today.isoformat():
            return "Waiting for today's scheduled base branch reconciliation."
    return ""


def cancel_analysis_run(project, reason):
    """Withdraw an active scan while settings and the project are locked."""
    from runner_control.models import Run
    from runner_control.recovery_services import record_cancellation_request

    run = Run.objects.filter(
        item__project=project,
        item__source=QueueItem.Source.ANALYSIS,
        state=Run.State.ACTIVE,
        cancellation_requested_at__isnull=True,
    ).first()
    if run is not None:
        record_cancellation_request(run, reason)


@transaction.atomic
def reconcile_analysis(project, revision):
    """Update the single scheduled scan under the authorized project lock."""
    project = Project.all_objects.select_for_update().get(pk=project.pk)
    try:
        revision = validate_analysis_identity(revision)
    except AnalysisContractError:
        raise ValidationError("Project analysis source is invalid.") from None
    if (
        project.deleted_at
        or not project.analysis_monitoring_enabled
        or project.validation_profile != ValidationChecks.STDLIB
        or not _analysis_revision_matches(project, revision)
    ):
        raise ValidationError("Project analysis configuration or source changed.")
    items = QueueItem.all_objects.filter(
        project=project, source=QueueItem.Source.ANALYSIS
    )
    item = items.select_for_update().first()
    values = {
        "source_metadata": revision,
        "github_repository_id": revision["repository_id"],
    }
    if item is None:
        items.create(
            project=project,
            source=QueueItem.Source.ANALYSIS,
            title=QueueItem.Source.ANALYSIS.label,
            priority=QueueItem.Priority.LOW,
            **values,
        )
        return 1
    if item.deleted_at or item.status == QueueItem.Status.CLOSED:
        return 0
    previous_day = (
        item.source_metadata.get("day")
        if isinstance(item.source_metadata, dict)
        else None
    )
    if isinstance(previous_day, str) and revision["day"] < previous_day:
        return 0
    if item.status == QueueItem.Status.RUNNING:
        if (
            item.source_snapshot == item.source_metadata
            and isinstance(item.source_snapshot, dict)
            and all(
                item.source_snapshot.get(field) == revision[field]
                for field in ("repository_id", "owner_id", "branch", "sha")
            )
        ):
            # Rollover changes the next sample only. The active run keeps its pinned input.
            return 0
        cancel_analysis_run(
            project, "Base branch revision changed during project analysis."
        )
    elif item.status != QueueItem.Status.QUEUED and (
        not item.analysis_last_claim_day
        or revision["day"] > item.analysis_last_claim_day.isoformat()
    ):
        values.update(_retry_values())
    changed = {
        key: value for key, value in values.items() if getattr(item, key) != value
    }
    if changed:
        items.filter(pk=item.pk).update(**changed)
    return 0


def item_capacity_wait_reason(item, outstanding=None, *, followup_configuration=None):
    if item.source in READ_ONLY_SOURCES or not (
        item.followup or item.project.publish_prs
    ):
        return ""
    from runner_control.publication_services import capacity_wait_reason

    reason = capacity_wait_reason(item.project, outstanding)
    if not reason or not item.followup:
        return reason
    if (
        outstanding is not None
        and outstanding[item.project_id] > item.project.max_open_prs
    ):
        return reason

    from runner_control.followup_services import owned_followup_pull

    pull = owned_followup_pull(item, followup_configuration)
    return (
        capacity_wait_reason(item.project, outstanding, exempt_pull=pull)
        if pull
        else reason
    )


def claimable_items(
    *,
    source=None,
    native=False,
    project_ids=None,
    manual_only=False,
    review_project_ids=None,
    analysis_project_ids=None,
    followup_configurations=None,
    item_ids=None,
):
    coding = ~Q(source__in=READ_ONLY_SOURCES)
    if not native or manual_only:
        coding &= Q(followup={})
    if manual_only:
        coding &= Q(source=QueueItem.Source.MANUAL)
    if native:
        read_only_projects = Q(project__review_prs=True) | Q(
            project__analyze_project=True
        )
        coding &= ~(read_only_projects & Q(project__fix_issues=False))
    if project_ids is not None:
        coding &= Q(project_id__in=project_ids)
    selection = coding
    if native and review_project_ids:
        selection |= Q(source=QueueItem.Source.PULL, project_id__in=review_project_ids)
    if native and analysis_project_ids:
        selection |= Q(
            source=QueueItem.Source.ANALYSIS, project_id__in=analysis_project_ids
        )
    queued = QueueItem.objects.filter(
        selection, status=QueueItem.Status.QUEUED
    ).select_related("project")
    if source is not None:
        queued = queued.filter(source=source)
    if item_ids is not None:
        queued = queued.filter(pk__in=item_ids)
    items = list(queued)
    reviews = [item for item in items if item.source == QueueItem.Source.PULL]
    scans = [item for item in items if item.source == QueueItem.Source.ANALYSIS]
    items = [item for item in items if item.source not in READ_ONLY_SOURCES]
    outstanding = None
    if native:
        from runner_control.publication_services import outstanding_project_counts

        outstanding = outstanding_project_counts(
            item.project for item in items if item.followup or item.project.publish_prs
        )
    eligible_ids = []
    for item in items:
        configurations = (
            followup_configurations.get(item.project_id, ())
            if item.followup and followup_configurations is not None
            else (None,)
        )
        if any(
            (
                not native
                or not item_capacity_wait_reason(
                    item, outstanding, followup_configuration=configuration
                )
            )
            and not source_wait_reason(item, followup_configuration=configuration)
            for configuration in configurations
        ):
            eligible_ids.append(item.pk)
    eligible_ids.extend(item.pk for item in scans if not analysis_wait_reason(item))
    reviews_by_repository = {}
    for item in reviews:
        reviews_by_repository.setdefault(item.github_repository_id, []).append(
            item.pull_number
        )
    owned = {
        repo: _owned_review_pulls(repo, numbers)
        for repo, numbers in reviews_by_repository.items()
    }
    eligible_ids.extend(
        item.pk
        for item in reviews
        if not review_wait_reason(item, owned=owned[item.github_repository_id])
    )
    eligible = queued.filter(pk__in=eligible_ids)
    priority = Case(
        When(priority="high", then=0),
        When(priority="normal", then=1),
        default=2,
        output_field=IntegerField(),
    )
    if not native:
        return eligible.order_by(priority, "created_at", "pk")

    from runner_control.models import Run

    last_claim = (
        Run.objects.filter(item__project_id=OuterRef("project_id"))
        .exclude(state=Run.State.EMPTY)
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    followup = Case(When(followup={}, then=1), default=0, output_field=IntegerField())
    return eligible.alias(last_project_claim=Subquery(last_claim)).order_by(
        priority,
        followup,
        F("last_project_claim").asc(nulls_first=True),
        "created_at",
        "pk",
    )


def claim_next(*, execution_ref="", source=None):
    while True:
        item = claimable_items(source=source).select_related("project").first()
        if item is None:
            return None
        claimed = claim_item(item, execution_ref=execution_ref)
        if claimed is not None:
            return claimed


@transaction.atomic
def claim_item(
    item,
    *,
    execution_ref="",
    native=False,
    manual_only=False,
    review=False,
    analysis=False,
    followup_configuration=None,
):
    project_id = item.project_id
    project = Project.all_objects.select_for_update().get(pk=item.project_id)
    if project.deleted_at:
        return None
    item = (
        QueueItem.all_objects.select_for_update()
        .select_related("project")
        .get(pk=item.pk)
    )
    if (
        item.project_id != project_id
        or item.deleted_at
        or item.status != QueueItem.Status.QUEUED
    ):
        return None
    item.project = project
    if (
        review != (item.source == QueueItem.Source.PULL)
        or analysis != (item.source == QueueItem.Source.ANALYSIS)
        or (review or analysis)
        and not native
    ):
        return None
    now = timezone.now()
    # The claim rechecks follow-up authority under the settings lock before
    # applying any own-PR capacity exemption.
    reason = (
        analysis_wait_reason(item, now=now)
        if analysis
        else source_wait_reason(
            item,
            lock_followup=native and bool(item.followup),
            followup_configuration=followup_configuration,
        )
    )
    if reason:
        return None
    if review or analysis:
        schedule = (
            {"analysis_last_claim_day": now.astimezone(UTC).date()} if analysis else {}
        )
        QueueItem.objects.filter(pk=item.pk).update(
            status=QueueItem.Status.RUNNING,
            claim_token=uuid.uuid4(),
            started_at=now,
            finished_at=None,
            branch_name="",
            execution_ref=execution_ref,
            repository_url=project.repository_url,
            base_branch="",
            source_snapshot=item.source_metadata,
            result_url="",
            error_summary="",
            **schedule,
        )
        return QueueItem.objects.select_related("project").get(pk=item.pk)
    if (
        (
            native
            and (project.review_prs or project.analyze_project)
            and not project.fix_issues
        )
        or (manual_only and (item.source != QueueItem.Source.MANUAL or item.followup))
        or (item.followup and not native)
    ):
        return None
    if native and item_capacity_wait_reason(
        item, followup_configuration=followup_configuration
    ):
        return None
    repository_url = item.repository_url or normalize_repository_url(
        item.project.repository_url
    )
    base_branch = (
        item.base_branch
        if item.repository_url
        else (item.project.base_branch or item.project.github_default_branch)
    )
    if item.source == QueueItem.Source.GITHUB:
        repository_url = item.repository_url or item.issue_repository
    branch = item.branch_name or item.requested_branch
    if not branch:
        branch = (
            f"viberr/issue-{item.issue_number}"
            if item.issue_number
            else f"viberr/manual-{item.pk}"
        )
    snapshot = item.source_snapshot or {
        "title": item.title,
        "body": item.instructions,
        "repository_id": item.github_repository_id,
        "issue_number": item.issue_number,
        "revision": item.issue_revision,
        "metadata": item.source_metadata,
    }
    token = uuid.uuid4()
    QueueItem.objects.filter(pk=item.pk, status=QueueItem.Status.QUEUED).update(
        status=QueueItem.Status.RUNNING,
        claim_token=token,
        started_at=now,
        finished_at=None,
        branch_name=branch,
        execution_ref=execution_ref,
        repository_url=repository_url,
        base_branch=base_branch,
        source_snapshot=snapshot,
        result_url=item.result_url if item.followup else "",
        error_summary="",
    )
    return QueueItem.objects.select_related("project").get(pk=item.pk)


@transaction.atomic
def sync_followup(run, followup):
    """Apply feedback for the verified delivery under the controller and project locks."""
    from runner_control.models import Run

    if run.state != Run.State.COMPLETED or run.item_id is None:
        return
    items = QueueItem.objects.filter(pk=run.item_id).exclude(
        source__in=READ_ONLY_SOURCES
    )
    item = items.select_for_update().first()
    if item is None or item.status == QueueItem.Status.RUNNING:
        return
    if Run.objects.filter(item=item, state=Run.State.ACTIVE).exists():
        return
    run_id = str(run.pk)
    pending = (
        item.status == QueueItem.Status.QUEUED
        and isinstance(item.followup, dict)
        and item.followup.get("run_id") == run_id
    )
    if followup is None:
        if pending:
            status = (
                Run.objects.filter(item=item, state=Run.State.COMPLETED)
                .filter(
                    result_status__in=[
                        QueueItem.Status.SUCCEEDED,
                        QueueItem.Status.FAILED,
                    ]
                )
                .order_by("-created_at", "-pk")
                .values_list("result_status", flat=True)
                .first()
            )
            if status is not None:
                items.update(status=status, followup={})
        return
    if followup["run_id"] != run_id:
        return
    if pending or item.status in (QueueItem.Status.SUCCEEDED, QueueItem.Status.FAILED):
        items.update(status=QueueItem.Status.QUEUED, followup=followup)


@transaction.atomic
def delete_queue_item(item):
    from runner_control.models import Run

    Project.all_objects.select_for_update().get(pk=item.project_id)
    current = QueueItem.objects.select_for_update().get(pk=item.pk)
    if current.source == QueueItem.Source.ANALYSIS:
        raise ValidationError("Pause monitoring in Projects to stop scheduled scans.")
    if (
        current.status == QueueItem.Status.RUNNING
        or Run.objects.filter(item=current, state=Run.State.ACTIVE).exists()
    ):
        raise ValidationError("Stop and requeue running work before deleting it.")
    QueueItem.objects.filter(pk=current.pk).update(deleted_at=timezone.now())


@transaction.atomic
def record_verified_merge(
    *,
    repository_id,
    issue_number,
    pull_number,
    merge_sha,
    merged_at,
    provenance,
    operation_id,
):
    """Trusted provider reconciliation only; never call with task-authored evidence."""
    if not all(
        type(value) is int and 0 < value < 2**63
        for value in (repository_id, issue_number, pull_number)
    ):
        raise ValidationError("Merge evidence requires positive provider IDs.")
    if (
        not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", merge_sha)
        or not provenance
        or not merged_at
    ):
        raise ValidationError(
            "Merge evidence requires a provider merge commit, timestamp and provenance."
        )
    projects = Project.objects.filter(github_repository_id=repository_id).order_by("pk")
    list(projects.select_for_update())
    values = dict(
        repository_id=repository_id,
        issue_number=issue_number,
        pull_number=pull_number,
        merge_sha=merge_sha,
        merged_at=merged_at,
        provenance=provenance,
    )
    previous = MergeEvidence.objects.filter(
        Q(operation_id=operation_id)
        | Q(repository_id=repository_id, issue_number=issue_number)
    ).first()
    if previous:
        if any(getattr(previous, key) != value for key, value in values.items()):
            raise ValidationError(
                "Merge evidence conflicts with previously verified evidence."
            )
        return previous
    evidence = MergeEvidence(operation_id=operation_id, **values)
    evidence.full_clean()
    evidence.save()
    return evidence


def finish_item(
    *, item_id, claim_token, status, result_url="", error_summary="", runner_run=None
):
    from runner_control.models import Run

    if status not in (QueueItem.Status.SUCCEEDED, QueueItem.Status.FAILED):
        raise ValidationError({"status": "Choose succeeded or failed."})
    result_field = QueueItem._meta.get_field("result_url")
    try:
        result_field.clean(result_url, None)
        if result_url:
            URLValidator(schemes=["http", "https"])(result_url)
    except ValidationError as exc:
        raise ValidationError({"result_url": exc.messages})
    running = QueueItem.objects.filter(
        pk=item_id, status=QueueItem.Status.RUNNING
    ).exclude(source__in=READ_ONLY_SOURCES)
    claimed = running.filter(claim_token=claim_token)
    owned = Run.objects.filter(item_id=item_id, state=Run.State.ACTIVE)
    saved_result_url = result_url
    if runner_run is None:
        if owned.exists():
            return 0
        claimed = claimed.filter(followup={})
    else:
        if not owned.filter(pk=runner_run.pk).exists():
            return 0
        if runner_run.configuration_snapshot.get("followup"):
            saved_result_url = F("result_url")
    return claimed.update(
        status=status,
        finished_at=timezone.now(),
        result_url=saved_result_url,
        error_summary=error_summary,
        followup={},
    )


def finish_review_item(*, item_id, claim_token, status, runner_run, error_summary=""):
    """Apply a private result after recording the terminal run under the claim lock."""
    from runner_control.auth import token_digest
    from runner_control.models import Run

    if (
        runner_run.state != Run.State.COMPLETED
        or runner_run.item_id != item_id
        or runner_run.result_status != status
        or not runner_run.configuration_snapshot.get("review")
        or token_digest(str(claim_token)) != runner_run.claim_digest
        or status not in (QueueItem.Status.SUCCEEDED, QueueItem.Status.FAILED)
        or (status == QueueItem.Status.SUCCEEDED)
        != (runner_run.native_outcome == "reviewed")
    ):
        return 0
    claimed = QueueItem.objects.filter(
        pk=item_id,
        status=QueueItem.Status.RUNNING,
        claim_token=claim_token,
        source=QueueItem.Source.PULL,
    )
    updated = claimed.update(
        status=status,
        finished_at=runner_run.finished_at,
        result_url="",
        error_summary=error_summary,
    )
    if not updated:
        return 0
    item = QueueItem.objects.select_related("project").get(pk=item_id)
    if item.source_metadata != item.source_snapshot and not review_wait_reason(item):
        outcomes = _review_results(
            [item], item.github_repository_id, {item.pull_number: item.source_metadata}
        )
        _reconcile_review_item(
            item, item.source_metadata, True, None, outcomes, runner_run.finished_at
        )
    return updated


def finish_analysis_item(*, item_id, claim_token, status, runner_run, error_summary=""):
    """Apply the terminal result for the owned, pinned analysis claim."""
    from runner_control.auth import token_digest
    from runner_control.models import Run

    revision = runner_run.configuration_snapshot.get("analysis")
    if (
        runner_run.state != Run.State.COMPLETED
        or runner_run.item_id != item_id
        or runner_run.result_status != status
        or not revision
        or runner_run.source_snapshot != revision
        or token_digest(str(claim_token)) != runner_run.claim_digest
        or status not in (QueueItem.Status.SUCCEEDED, QueueItem.Status.FAILED)
        or (status == QueueItem.Status.SUCCEEDED)
        != (runner_run.native_outcome == "analyzed")
    ):
        return False
    return bool(
        QueueItem.objects.filter(
            pk=item_id,
            status=QueueItem.Status.RUNNING,
            claim_token=claim_token,
            source=QueueItem.Source.ANALYSIS,
            source_snapshot=revision,
        ).update(
            status=status,
            finished_at=runner_run.finished_at,
            result_url="",
            error_summary=error_summary,
        )
    )


def native_delivery_exists(item):
    from runner_control.models import RunEvidence

    return (
        RunEvidence.objects.filter(run__item_id=item.pk)
        .filter(
            Q(kind="native_delivery")
            | Q(kind="verified_delivery", payload__execution_kind="native")
        )
        .exists()
    )


def _retry_values():
    return {
        "status": QueueItem.Status.QUEUED,
        "claim_token": None,
        "started_at": None,
        "finished_at": None,
        "execution_ref": "",
        "result_url": "",
        "error_summary": "",
        "source_snapshot": {},
    }


def reset_retry_item(item):
    values = _retry_values()
    if item.source == QueueItem.Source.GITHUB and item.source_metadata:
        values.update(
            title=item.source_metadata.get("title", item.title)[:200],
            instructions=item.source_metadata.get("body", item.instructions),
            priority=issue_priority(item.issue_labels),
        )
        if item.source_metadata.get("revision_version") == 2:
            values["issue_revision"] = item.source_metadata["revision"]
    return (
        QueueItem.objects.filter(pk=item.pk, followup={})
        .exclude(source__in=READ_ONLY_SOURCES)
        .update(**values)
    )


def review_retry_available(item, run):
    from runner_control.models import Run

    if (
        item.source != QueueItem.Source.PULL
        or item.status != QueueItem.Status.FAILED
        or run.item_id != item.pk
        or run.state != Run.State.COMPLETED
        or run.result_status != QueueItem.Status.FAILED
        or run.native_outcome != "failed"
        or run.cancellation_requested_at
        or run.retry_requested_at
        or run.configuration_snapshot.get("review") != item.source_metadata
        or review_wait_reason(item)
    ):
        return False
    attempts = Run.objects.filter(item_id=item.pk)
    if attempts.filter(state=Run.State.ACTIVE).exists():
        return False
    current = _review_results(
        [item], item.github_repository_id, {item.pull_number: item.source_metadata}
    ).get(item.pk)
    return (
        current is not None
        and current[0] == QueueItem.Status.FAILED
        and current[3] == run.pk
    )


@transaction.atomic
def requeue_items(items, *, return_summary=False, expected_run_id=None):
    """Stop the previous workflow before requeuing."""
    from runner_control.models import Run
    from runner_control.services import lock_controller

    lock_controller()
    summary = {"requeued": 0, "pending": 0, "held": 0}
    if expected_run_id is not None:
        from runner_control.services import RunConflict

        expected = Run.objects.filter(pk=expected_run_id).first()
        if (
            not expected
            or not expected.item_id
            or not items.filter(pk=expected.item_id).exists()
        ):
            raise RunConflict(
                "This retry refers to an older attempt; inspect the current run."
            )
        if expected.item.source == QueueItem.Source.ANALYSIS:
            raise RunConflict("Project analysis can only run on its schedule.")
        if expected.item.source == QueueItem.Source.PULL:
            project = (
                Project.objects.select_for_update()
                .filter(pk=expected.item.project_id)
                .first()
            )
            item = items.filter(pk=expected.item_id).select_for_update().first()
            if project is not None and item is not None:
                item.project = project
                expected = Run.objects.select_for_update().get(pk=expected.pk)
                if review_retry_available(item, expected):
                    expected.retry_requested_at = timezone.now()
                    expected.save(update_fields=["retry_requested_at", "updated_at"])
                    summary["requeued"] = QueueItem.objects.filter(pk=item.pk).update(
                        **_retry_values()
                    )
                elif (
                    expected.configuration_snapshot.get("review")
                    != item.source_metadata
                    or Run.objects.filter(
                        item_id=item.pk,
                        state=Run.State.ACTIVE,
                    )
                    .exclude(pk=expected.pk)
                    .exists()
                ):
                    raise RunConflict(
                        "This retry refers to an older attempt; inspect the current run."
                    )
            return summary if return_summary else summary["requeued"]
        latest_id = (
            Run.objects.filter(item_id=expected.item_id)
            .order_by("-created_at", "-pk")
            .values_list("pk", flat=True)
            .first()
        )
        if latest_id != expected.pk:
            raise RunConflict(
                "This retry refers to an older attempt; inspect the current run."
            )
    statuses = [QueueItem.Status.RUNNING, QueueItem.Status.FAILED]
    retryable = items.filter(status__in=statuses).exclude(source__in=READ_ONLY_SOURCES)
    project_ids = retryable.values_list("project_id", flat=True)
    list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by("pk"))
    list(retryable.select_for_update().order_by("pk"))
    immediate = []
    for item in retryable:
        active = Run.objects.filter(item=item, state=Run.State.ACTIVE).first()
        if active and active.configuration_snapshot.get("followup"):
            summary["held"] += 1
            continue
        if active and (
            active.configuration_snapshot.get("fix_intent") == "private"
            or active.evidence.filter(kind="native_intent").exists()
        ):
            from runner_control.recovery_services import record_cancellation_request

            if active.cancellation_requested_at is None:
                record_cancellation_request(
                    active, "Retry requested; stop owned native work first."
                )
            now = timezone.now()
            active.retry_requested_at = active.retry_requested_at or now
            active.wait_reason = (
                "Retry requested; waiting for confirmed native termination."
            )
            active.stage = Run.Stage.WAITING
            active.save(
                update_fields=[
                    "retry_requested_at",
                    "wait_reason",
                    "stage",
                    "updated_at",
                ]
            )
            summary["pending"] += 1
            continue
        if native_delivery_exists(item):
            summary["held"] += 1
            continue
        immediate.append(item)
    item_ids = [item.pk for item in immediate]
    previous = Run.objects.filter(item_id__in=item_ids).exclude(
        state=Run.State.OBSOLETE
    )
    previous.filter(finished_at__isnull=True).update(finished_at=timezone.now())
    previous.update(
        state=Run.State.OBSOLETE, active_slot=None, updated_at=timezone.now()
    )
    for item in immediate:
        summary["requeued"] += reset_retry_item(item)
    return summary if return_summary else summary["requeued"]


def check_competing_work(run):
    if not run:
        return False
    if run.configuration_snapshot.get("followup"):
        return True
    if run.configuration_snapshot.get("issue_intake_required") is not True:
        return False
    # Once delivery starts, live competition may include this run's own PR.
    return not run.evidence.filter(
        kind="native_intent", payload__kind="delivery"
    ).exists()


@sensitive_variables()
def verify_source_read_credential(selected, token, credential):
    if (credential is not None and selected["credential"] != credential) or (
        not constant_time_compare(selected["material"]["secret"], token)
    ):
        raise ValidationError(
            "Issue credential changed during source collection; collect fresh context."
        )


@sensitive_variables()
def refresh_issue_for_launch(
    *,
    item_id,
    claim_token,
    token,
    runner=None,
    run_id=None,
    mode=None,
    operation_id=None,
    credential=None,
):
    """Fetch without locks; apply only while the original owner is still valid."""
    from .github import (
        GitHubAPIError,
        issue_comments,
        open_pull_references,
        open_pulls,
        read_issue,
        repository_metadata,
    )
    from runner_control.models import Run
    from runner_control.native_services import (
        authorize,
        authorize_fork,
        native_policy,
        pending_publication,
        registered,
    )
    from runner_control.secrets import issue_source_credential
    from runner_control.services import RunConflict, owned_run, verify_active

    if mode is not None and (
        not isinstance(mode, str)
        or mode not in {"initial", "continuation", "publication"}
    ):
        raise ValidationError(
            "Choose initial, continuation or publication source mode."
        )
    item = QueueItem.objects.select_related("project").get(pk=item_id)
    verify_source_claim(item, claim_token)
    owner = Run.objects.filter(item=item, state=Run.State.ACTIVE).first()
    if owner and (runner is None or run_id != owner.pk):
        raise ValidationError(
            "Owned source refresh requires its runner and run identity."
        )
    followup = owner.configuration_snapshot.get("followup") if owner else None
    if runner is not None:
        run = owned_run(runner, run_id)
        verify_active(run, claim_token)
        authorize_fork(run)
    if (
        item.source == QueueItem.Source.GITHUB or followup
    ) and not item.project.issue_monitoring_enabled:
        raise ValidationError(ISSUE_MONITORING_DISABLED)
    if followup and mode is None:
        raise ValidationError("Follow-up requires an owned native source mode.")
    publication = mode == "publication"
    continuation = mode in {"continuation", "publication"}
    if mode is not None:
        if runner is None or owner is None:
            raise ValidationError("Native refresh requires its owned run.")
        native_policy(owner)
        if mode == "continuation" and not registered(owner):
            raise ValidationError("Continuation requires a registered native intent.")
    expected_authority = repository_authority_state(item.project)
    expected_revision = item.issue_revision

    @transaction.atomic
    @sensitive_variables()
    def verify_publication_read():
        selected = issue_source_credential(runner, run_id, claim_token)
        verify_source_read_credential(selected, token, credential)
        run = owned_run(runner, run_id)
        verify_repository_authority(run.item.project, expected_authority)
        authorize(run)

    def verify_observed_owner(repository):
        if not observed_owner_transfer(repository, expected_authority):
            return
        _apply_source_refresh(
            expected_authority=expected_authority,
            project_id=item.project_id,
            item_id=item_id,
            claim_token=claim_token,
            repository=repository,
            fresh=None,
            comments=None,
            competing_pulls=None,
            fresh_open_pulls=(),
            runner=runner,
            run_id=run_id,
            mode=mode,
            expected_revision=expected_revision,
            token=token,
            operation_id=operation_id,
            credential=credential,
        )
        raise RunConflict(
            "Project access changed after GitHub transferred repository ownership."
        )

    repository = None
    comments = None
    fresh = None
    competing_pulls = None
    fresh_open_pulls = ()
    if publication:
        if operation_id is None or credential is None:
            raise ValidationError(
                "Publication requires an owned operation and issue credential."
            )
        pending_publication(owner, operation_id)
        verify_publication_read()
    issue_source = item.source == QueueItem.Source.GITHUB
    if issue_source or mode is not None:
        repository = repository_metadata(
            item.project.repository_url,
            token,
            (
                item.github_repository_id
                if issue_source
                else item.project.github_repository_id
            ),
        )
        verify_observed_owner(repository)
    if publication or followup:
        frozen_owner = (
            followup["owner_id"]
            if followup
            else owner.source_snapshot.get("repository_owner_id")
            or owner.configuration_snapshot["source_policy"]["owner_id"]
        )
        if repository != {
            "repository_id": expected_authority["github_repository_id"],
            "owner_id": expected_authority["github_owner_id"],
            "repository_url": expected_authority["repository_url"],
            "default_branch": expected_authority["github_default_branch"],
        } or frozen_owner not in {None, repository["owner_id"]}:
            raise ValidationError(
                "Repository identity changed; publication is blocked."
                if publication
                else "Repository identity changed; follow-up is blocked."
            )
    read_issue_after_pulls = publication or bool(followup)
    if issue_source and not read_issue_after_pulls:
        if not continuation and "comments" not in item.source_snapshot:
            comments = issue_comments(
                item.project, item.issue_number, token, repository=repository
            )
        fresh = read_issue(
            item.project, item.issue_number, token, repository=repository
        )
    if publication:
        refs, fresh_open_pulls = open_pulls(
            repository["repository_url"],
            token,
            before_page=verify_publication_read,
            confirm_pages=True,
        )
        competing_pulls = sorted(refs.get(item.issue_number, ()))
    elif issue_source and mode is not None and check_competing_work(owner):
        refs = open_pull_references(repository["repository_url"], token)
        competing_pulls = sorted(refs.get(item.issue_number, ()))
    if issue_source and read_issue_after_pulls:
        if publication:
            verify_publication_read()
        fresh = read_issue(
            item.project, item.issue_number, token, repository=repository
        )
    if issue_source or publication or followup:
        if issue_source and (
            fresh["number"] != item.issue_number
            or fresh["issue_id"] != item.github_issue_id
        ):
            raise GitHubAPIError("Issue identity changed; launch is blocked.")
        current_repository = repository_metadata(
            item.project.repository_url, token, repository["repository_id"]
        )
        verify_observed_owner(current_repository)
        if (publication or followup) and current_repository != repository:
            raise GitHubAPIError(
                "Repository identity changed during publication source collection."
                if publication
                else "Repository identity changed during follow-up source collection."
            )
        if (
            competing_pulls is not None
            and current_repository["repository_url"] != repository["repository_url"]
        ):
            raise GitHubAPIError(
                "Repository namespace changed during source collection."
            )
        repository = current_repository
    return _apply_source_refresh(
        expected_authority=expected_authority,
        project_id=item.project_id,
        item_id=item_id,
        claim_token=claim_token,
        repository=repository,
        fresh=fresh,
        comments=comments,
        competing_pulls=competing_pulls,
        fresh_open_pulls=fresh_open_pulls,
        runner=runner,
        run_id=run_id,
        mode=mode,
        expected_revision=expected_revision,
        token=token,
        operation_id=operation_id,
        credential=credential,
    )


def verify_source_claim(item, claim_token):
    if item.source == QueueItem.Source.PULL:
        raise ValidationError(REVIEW_WAIT_REASON)
    if item.source == QueueItem.Source.ANALYSIS:
        raise ValidationError(ANALYSIS_WAIT_REASON)
    if item.status != QueueItem.Status.RUNNING or str(item.claim_token) != str(
        claim_token
    ):
        raise ValidationError("Item is not running under this claim.")


@sensitive_variables()
def _apply_source_refresh(
    *,
    expected_authority,
    project_id,
    item_id,
    claim_token,
    repository,
    fresh,
    comments,
    competing_pulls,
    fresh_open_pulls,
    runner,
    run_id,
    token,
    mode=None,
    expected_revision=None,
    operation_id=None,
    credential=None,
):
    from runner_control.auth import token_digest
    from runner_control.configuration import (
        authorize_project_access,
        configuration_for_run,
    )
    from runner_control.models import Run
    from runner_control.native_services import (
        authorize,
        authorize_fork,
        lock_scope,
        pending_publication,
        registered,
    )
    from runner_control.publication_services import (
        enforce_publication_capacity,
        owned_pull_number,
    )
    from runner_control.secrets import issue_source_credential
    from runner_control.services import lock_controller, owned_run, verify_active

    publication = mode == "publication"
    continuation = mode in {"continuation", "publication"}
    transfer = observed_owner_transfer(repository, expected_authority)
    reason = ""
    run = None
    followup = None
    with transaction.atomic():
        lock_controller(runner)
        if runner is not None:
            run = owned_run(runner, run_id)
            verify_active(run, claim_token)
            if run.item_id != item_id:
                raise ValidationError("Run does not own this source item.")
            authorize_project_access(run, configuration_for_run(run), "native")
            followup = run.configuration_snapshot.get("followup")
            if run.item.source == QueueItem.Source.GITHUB or mode is not None:
                secret = issue_source_credential(runner, run_id, claim_token)
                if (
                    competing_pulls is not None
                    or followup
                    or (transfer and credential is not None)
                ):
                    verify_source_read_credential(secret, token, credential)
            if mode is not None:
                run, _ = lock_scope(run, claim_token)
                if mode == "continuation" and not registered(run):
                    raise ValidationError(
                        "Continuation requires a registered native intent."
                    )
                if publication:
                    intent = pending_publication(run, operation_id)
        project = Project.objects.select_for_update().get(pk=project_id)
        item = QueueItem.objects.select_for_update().get(pk=item_id)
        if item.project_id != project_id:
            raise ValidationError("Project changed during source refresh.")
        item.project = project
        verify_source_claim(item, claim_token)
        owner = Run.objects.filter(item=item, state=Run.State.ACTIVE).first()
        if owner and (runner is None or run_id != owner.pk):
            raise ValidationError(
                "Owned source refresh requires its runner and run identity."
            )
        if runner is not None:
            run.item = item
            verify_active(run, claim_token)
            authorize_fork(run)
        if transfer:
            # Commit the new owner and revoke approvals without importing source for the old claim.
            accept_repository_observation(
                project=project, repository=repository, expected=expected_authority
            )
            return None
        if item.source == QueueItem.Source.MANUAL:
            if mode is None:
                return item.source_snapshot
            project = accept_repository_observation(
                project=project, repository=repository, expected=expected_authority
            )
            item.project = project
            reason = source_wait_reason(item, run=run)
            if reason:
                raise ValidationError(reason)
            snapshot = dict(run.source_snapshot)
            if not continuation and not followup:
                if registered(run):
                    if snapshot.get("repository_id") != repository["repository_id"] or (
                        snapshot.get("repository_owner_id", repository["owner_id"])
                        != repository["owner_id"]
                    ):
                        raise ValidationError(
                            "Native source identity is immutable after dispatch."
                        )
                else:
                    snapshot.update(
                        repository_id=repository["repository_id"],
                        repository_owner_id=repository["owner_id"],
                        repository_default_branch=repository["default_branch"],
                        comments=[],
                    )
                    item.source_snapshot = snapshot
                    item.save(update_fields=["source_snapshot"])
                    run.source_snapshot = snapshot
                    run.save(update_fields=["source_snapshot", "updated_at"])
            run.item = item
            authorize(run)
            if publication:
                enforce_publication_capacity(
                    run, intent, fresh_open_pulls=fresh_open_pulls
                )
            return snapshot
        if not project.issue_monitoring_enabled:
            raise ValidationError(ISSUE_MONITORING_DISABLED)
        if (
            not repository
            or repository["repository_id"] != item.github_repository_id
            or repository["repository_id"] != project.github_repository_id
        ):
            raise ValidationError("Repository identity changed; launch is blocked.")
        verify_repository_authority(project, expected_authority)
        frozen = run.source_snapshot if followup else item.source_snapshot
        frozen_revision = frozen.get("revision")
        import_issue(
            project=project,
            repository_id=item.github_repository_id,
            expected_revision=(
                expected_revision if continuation or followup else frozen_revision
            ),
            **fresh,
        )
        project = accept_repository_observation(
            project=project, repository=repository, expected=expected_authority
        )
        item.refresh_from_db()
        item.project = project
        reason = source_wait_reason(item, run=run)
        if competing_pulls is not None and (publication or check_competing_work(owner)):
            if item.competing_pulls != competing_pulls:
                QueueItem.objects.filter(pk=item.pk).update(
                    competing_pulls=competing_pulls
                )
                item.competing_pulls = competing_pulls
            if not reason:
                owned_pull = None
                if followup:
                    owned_pull = followup["pull_number"]
                elif publication:
                    owned_pull = owned_pull_number(run, intent)
                reason = issue_work_wait_reason(
                    item,
                    competing_pulls=competing_pulls,
                    owned_pull=owned_pull,
                )
                if reason:
                    save_issue_decision(item, reason)
        if continuation or followup:
            frozen = run.source_snapshot.get("metadata", run.source_snapshot)
            if fresh["title"] != frozen.get("title") or fresh["body"] != frozen.get(
                "body"
            ):
                reason = reason or (
                    "Issue instructions changed after the original delivery."
                    if followup
                    else "Issue instructions changed after claim; retry explicitly with refreshed context."
                )
            source_changed = False
            if followup:
                revisions = {
                    frozen_revision,
                    normalized_issue_revision(run.source_snapshot),
                } - {None}
                source_changed = (
                    not {item.issue_revision, fresh["revision"]} <= revisions
                )
            elif publication:
                source_changed = run.source_snapshot.get(
                    "revision"
                ) != item.issue_revision or (
                    fresh["revision"] != item.issue_revision
                    and fresh["revision"]
                    != normalized_issue_revision(run.source_snapshot)
                )
            if source_changed:
                reason = reason or (
                    "Issue source changed after the original delivery."
                    if followup
                    else "Issue source changed after claim; retry explicitly with refreshed context."
                )
            if not reason:
                run.item = item
                authorize(run)
                if publication:
                    enforce_publication_capacity(
                        run, intent, fresh_open_pulls=fresh_open_pulls
                    )
                return run.source_snapshot
        elif item.issue_revision != frozen_revision or (
            fresh["revision"] != frozen_revision
            and (
                fresh.get("revision_version") != 2
                or fresh["revision"] != normalized_issue_revision(item.source_snapshot)
            )
        ):
            reason = (
                reason
                or "Issue instructions changed after claim; retry explicitly with refreshed context."
            )
        if not reason:
            if comments is not None and "comments" not in item.source_snapshot:
                item.source_snapshot["comments"] = comments
                item.save(update_fields=["source_snapshot"])
            Run.objects.filter(
                item=item,
                state=Run.State.ACTIVE,
                claim_digest=token_digest(str(claim_token)),
            ).exclude(source_snapshot__has_key="comments").update(
                source_snapshot=item.source_snapshot
            )
        snapshot = item.source_snapshot
        if mode is not None and not reason:
            authorize(owned_run(runner, run_id))
    if reason:
        raise ValidationError(reason)
    return snapshot
