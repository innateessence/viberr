import re
import uuid
from datetime import UTC, timedelta

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import F, OuterRef, Q, Subquery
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
from viberr_runner.automatic import (
    ENVIRONMENT_BLOCKED,
    TERMINAL_OUTCOMES,
    automatic_project,
)
from viberr_runner.triage import TriageError

from .decisions import (
    HISTORY_LIMIT,
    ISSUE_AUTHOR_NOT_PERMITTED as ISSUE_AUTHOR_NOT_PERMITTED,
    ISSUE_HOLD_LABELS as ISSUE_HOLD_LABELS,
    ISSUE_LABEL_REASONS as ISSUE_LABEL_REASONS,
    ISSUE_MONITORING_DISABLED as ISSUE_MONITORING_DISABLED,
    READ_ONLY_SOURCES as READ_ONLY_SOURCES,
    REVIEW_ID_FIELDS as REVIEW_ID_FIELDS,
    REVIEW_PULL_FIELDS as REVIEW_PULL_FIELDS,
    REVIEW_WITHDRAWN as REVIEW_WITHDRAWN,
    TRIAGE_FAILED_REASON,
    TRIAGE_STOPPED_REASON,
    analysis_revision_matches,
    analysis_wait_reason as analysis_wait_reason,
    assessment_input_digest,
    assessment_matches_issue,
    assessment_state,
    branch_wait_reason as branch_wait_reason,
    claimable_items as claimable_items,
    coding_attempts,
    coding_source_wait_reason,
    current_assessment,
    dependency_wait_reason as dependency_wait_reason,
    issue_priority as issue_priority,
    issue_readiness,
    issue_selection_wait_reason as issue_selection_wait_reason,
    issue_source_wait_reason as issue_source_wait_reason,
    issue_work_wait_reason as issue_work_wait_reason,
    item_capacity_wait_reason as item_capacity_wait_reason,
    native_delivery_exists as native_delivery_exists,
    owned_review_pulls as _owned_review_pulls,
    readiness_actions,
    readiness_history,
    terminal_assessment_event,
    review_wait_reason as review_wait_reason,
    triage_identity,
    triage_wait_reason,
    valid_assessment,
    valid_recommendation,
    work_branch as work_branch,
)
from .github import issue_revision
from .models import IssueDecision, MergeEvidence, QueueItem
from .trial_scope import (
    TRIAL_SCOPE_CONFLICT,
    current_trial_scope,
    restrict_trial_items,
    trial_claim_allowed,
    trial_item_allowed,
)

ISSUE_CLOSED_CANCELLATION = "GitHub issue was closed."
REVIEW_WAIT_REASON = "Waiting for private review."
ANALYSIS_WAIT_REASON = "Waiting for private project analysis."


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
    public_repository=False,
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
        "source_metadata": {
            **metadata,
            "title": title,
            "body": body,
            **({"public_repository": True} if public_repository is True else {}),
        },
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
    if not created and (
        item.issue_revision != revision
        or item.github_issue_id != metadata.get("issue_id")
        or item.issue_state != state
    ):
        values["assessment_version"] = item.assessment_version + 1
        assessment, _ = assessment_state(item)
        if assessment not in ("stale", "ignored") and (
            item.assessment
            or item.claim_token
            and item.status == QueueItem.Status.QUEUED
        ):
            values["assessment_history"] = _record_readiness(item, "stale", observed_at)
        if (
            item.status == QueueItem.Status.QUEUED
            and item.claim_token
            and item.assessment == {}
        ):
            values["assessment"] = {"identity": triage_identity(item)}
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


def source_wait_reason(
    item,
    *,
    check_issue_work=None,
    run=None,
    lock_followup=False,
    followup_configuration=None,
    check_assessment=True,
    facts=None,
):
    if item.deleted_at or item.project.deleted_at:
        return "This work item or project was deleted."
    if item.source == QueueItem.Source.PULL:
        return review_wait_reason(item)
    if item.source == QueueItem.Source.ANALYSIS:
        return analysis_wait_reason(item)
    if item.source not in (QueueItem.Source.MANUAL, QueueItem.Source.GITHUB):
        return "Unsupported queue source."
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
        else:
            if native_delivery_exists(item, facts=facts):
                return "Prior native delivery requires reconciliation before another execution."
            previous = (
                facts.coding_snapshots.get(item.pk)
                if facts is not None
                else coding_attempts([item.pk])
                .values_list("configuration_snapshot", flat=True)
                .first()
            )
            if reason := automatic_retry_reason(item, previous):
                return reason
    elif run is not None:
        followup = run.configuration_snapshot.get("followup")
    return coding_source_wait_reason(
        item,
        followup=followup,
        check_issue_work=check_issue_work,
        check_assessment=check_assessment,
        facts=facts,
    )


def save_issue_decision(item, reason):
    IssueDecision.objects.get_or_create(
        item=item, revision=item.issue_revision, reason=reason
    )


def _record_readiness(item, event, at=None):
    history = readiness_history(item)
    if not history:
        receipt = item.assessment
        previous = terminal_assessment_event(item, receipt)
        if valid_assessment(receipt) and assessment_matches_issue(item, receipt):
            previous = receipt["recommendation"]
        if previous:
            history = [{"event": previous, "at": receipt["assessed_at"]}]
    return [
        {"event": event, "at": (at or timezone.now()).isoformat()},
        *history[: HISTORY_LIMIT - 1],
    ]


def _owns_triage_reservation(item):
    from runner_control.auth import token_digest
    from runner_control.models import Run

    return Run.objects.filter(
        item=item,
        state=Run.State.ACTIVE,
        active_slot=1,
        configuration_snapshot__workflow="triage",
        claim_digest=token_digest(str(item.claim_token)),
    ).exists()


def _apply_readiness_action(item, action, version):
    if item.assessment_version != version:
        return False
    previous = automatic_wait_attempt(item)
    blocked = previous is not None
    if action not in readiness_actions(item, blocked=blocked):
        return False
    if item.claim_token and not blocked and not _owns_triage_reservation(item):
        return False
    assessment = {}
    if action == "ignore":
        assessment = {
            **(item.assessment if isinstance(item.assessment, dict) else {}),
            "ignored": True,
        }
    event = {"ignore": "ignored", "restore": "restored"}.get(action, action)
    if previous is not None and action in ("restore", "reset"):
        if automatic_retry_reason(
            item, previous.configuration_snapshot
        ) or not reset_retry_item(item):
            return False
        if item.issue_state == QueueItem.IssueState.CLOSED:
            QueueItem.objects.filter(pk=item.pk).update(status=QueueItem.Status.CLOSED)
    QueueItem.objects.filter(pk=item.pk).update(
        assessment=assessment,
        assessment_version=version + 1,
        assessment_history=_record_readiness(item, event),
    )
    return True


@transaction.atomic
def change_issue_readiness(*, item_id, project_id, version, action):
    project = Project.objects.select_for_update().filter(pk=project_id).first()
    if project is None:
        return False
    item = (
        QueueItem.objects.select_for_update()
        .filter(pk=item_id, project_id=project_id)
        .first()
    )
    return item is not None and _apply_readiness_action(item, action, version)


@transaction.atomic
def _reset_project_stale_issues(project_id, versions):
    if not Project.objects.select_for_update().filter(pk=project_id).first():
        return 0
    items = (
        QueueItem.objects.select_for_update()
        .filter(project_id=project_id, pk__in=versions)
        .order_by("pk")
    )
    return sum(
        _apply_readiness_action(item, "reset", versions[item.pk]) for item in items
    )


def reset_stale_issues(snapshot, *, project_id=None):
    """Apply only the shown versions, under the same locks as sync and claiming."""
    projects = {}
    for item_id, owner_id, version in snapshot:
        if project_id is None or project_id == owner_id:
            projects.setdefault(owner_id, {})[item_id] = version
    return sum(
        _reset_project_stale_issues(owner_id, versions)
        for owner_id, versions in projects.items()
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
            item, check_issue_work=False, check_assessment=False
        ):
            if item.followup:
                reason = issue_work_wait_reason(
                    item, owned_pull=item.followup["pull_number"]
                )
            if reason:
                save_issue_decision(item, reason)
            elif reconsider:
                reset_retry_item(item)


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
        or not analysis_revision_matches(project, revision)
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


def claim_next(*, execution_ref="", source=None):
    while True:
        item = claimable_items(source=source).select_related("project").first()
        if item is None:
            return None
        claimed = claim_item(item, execution_ref=execution_ref)
        if claimed is not None:
            return claimed


def queue_retained_publication(item, source):
    # The caller holds the controller, project and item locks.
    QueueItem.objects.filter(pk=item.pk).update(
        **{**_retry_values(), "source_snapshot": source}
    )


def settle_retained_publication(item, reason):
    QueueItem.objects.filter(pk=item.pk, status=QueueItem.Status.QUEUED).update(
        status=QueueItem.Status.FAILED, finished_at=timezone.now(), error_summary=reason
    )


@transaction.atomic
def reserve_triage(item, *, run_id):
    """Reserve an issue for read-only assessment under the caller's controller lock."""
    from runner_control.models import Run
    from runner_control.retained_selection import requested_fixes

    project = Project.all_objects.select_for_update().get(pk=item.project_id)
    current = QueueItem.all_objects.select_for_update().get(pk=item.pk)
    if current.project_id != project.pk or triage_identity(current) != triage_identity(
        item
    ):
        return None
    current.project = project
    if (
        not trial_item_allowed(current, current_trial_scope())
        or requested_fixes().filter(original__item_id=current.pk).exists()
        or Run.objects.filter(Q(pk=run_id) | Q(state=Run.State.ACTIVE)).exists()
        or triage_wait_reason(current)
        or item_capacity_wait_reason(current)
    ):
        return None
    current.claim_token = uuid.uuid4()
    QueueItem.objects.filter(pk=current.pk).update(claim_token=current.claim_token)
    return current


@transaction.atomic
def finish_triage(
    item, *, claim_token, run, assessment=None, context=None, error="", discard=False
):
    """Release the owned reservation and retain only a current, validated result."""
    from runner_control.auth import token_digest

    project = Project.all_objects.select_for_update().get(pk=item.project_id)
    current = QueueItem.all_objects.select_for_update().get(pk=item.pk)
    canceled = run.cancellation_requested_at is not None
    if (
        current.project_id != project.pk
        or current.source != QueueItem.Source.GITHUB
        or current.status not in (QueueItem.Status.QUEUED, QueueItem.Status.CLOSED)
        or not claim_token
        or str(current.claim_token) != str(claim_token)
        or run.item_id != current.pk
        or run.configuration_snapshot.get("workflow") != "triage"
        or run.claim_digest != token_digest(str(claim_token))
        or (canceled and run.cancellation_confirmed_at is None)
    ):
        return False
    current.project = project
    values = {"claim_token": None}
    has_recommendation = (
        assessment is not None and not canceled and not discard and not error
    )
    if (
        (canceled or not discard or bool(error))
        and trial_claim_allowed(current, run.configuration_snapshot.get("trial_scope"))
        and run.source_snapshot == triage_identity(current)
        and run.configuration_snapshot.get("access_version") == project.access_version
        and not triage_wait_reason(
            current, claim_token=claim_token, check_reconciliation=has_recommendation
        )
    ):
        current.assessment_version += 1
        payload = {"error": TRIAGE_STOPPED_REASON if canceled else TRIAGE_FAILED_REASON}
        if has_recommendation:
            payload = _issue_assessment_receipt(current, assessment, context) or payload
        assessed_at = timezone.now()
        event = payload.get("recommendation", "stopped" if canceled else "failed")
        values.update(
            assessment={
                **payload,
                "identity": triage_identity(current),
                "assessed_at": assessed_at.isoformat(),
            },
            assessment_version=current.assessment_version,
            assessment_history=_record_readiness(current, event, assessed_at),
        )
    return QueueItem.all_objects.filter(pk=current.pk).update(**values) == 1


def _issue_assessment_receipt(item, assessment, context):
    if not valid_recommendation(assessment) or not isinstance(context, dict):
        return None
    try:
        comments = context["comments"]
        input_digest = assessment_input_digest(context, comments)
        issue = {**item.source_metadata, "number": item.issue_number}
        if input_digest != assessment_input_digest(issue, comments):
            return None
    except (TriageError, KeyError):
        return None
    return {
        **{
            key: assessment[key]
            for key in ("recommendation", "reason", "question", "prerequisites")
        },
        "input_digest": input_digest,
    }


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
    retained_request_id=None,
):
    from runner_control.retained_selection import requested_fixes

    project_id = item.project_id
    expected_assessment = (
        triage_identity(item)
        if item.source == QueueItem.Source.GITHUB and not item.followup
        else None
    )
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
        or (
            expected_assessment is not None
            and expected_assessment != triage_identity(item)
        )
    ):
        return None
    item.project = project
    request = (
        requested_fixes(without_followup=True)
        .filter(original__item_id=item.pk)
        .values_list("request_id", "replay_id")
        .first()
    )
    if request != ((retained_request_id, None) if retained_request_id else None):
        return None
    if retained_request_id and (not native or manual_only or item.followup):
        return None
    if (
        not trial_item_allowed(item, current_trial_scope())
        or review != (item.source == QueueItem.Source.PULL)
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
            branch_name=work_branch(item),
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
    branch = work_branch(item)
    snapshot = item.source_snapshot or {
        "title": item.title,
        "body": item.instructions,
        "repository_id": item.github_repository_id,
        "issue_number": item.issue_number,
        "revision": item.issue_revision,
        "metadata": item.source_metadata,
    }
    if (
        item.source == QueueItem.Source.GITHUB
        and not item.followup
        and not retained_request_id
    ):
        snapshot = {**snapshot, "assessment": current_assessment(item)}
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
    from runner_control.retained_selection import requested_fixes

    if requested_fixes().filter(original__item_id=item.pk).exists():
        return 0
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


def automatic_wait_attempt(item, run=None):
    """A terminal Automatic blocker is retryable only before any delivery side effect."""
    from runner_control.auth import token_digest
    from runner_control.models import RetainedFix, Run, RunEvidence

    if (
        item.status != QueueItem.Status.FAILED
        or item.source in READ_ONLY_SOURCES
        or item.followup
        or item.result_url
        or not item.claim_token
    ):
        return None
    attempts = Run.objects.filter(item=item).order_by("-created_at", "-pk")
    run = run or attempts.first()
    if (
        run is None
        or run.state != Run.State.COMPLETED
        or run.result_status != QueueItem.Status.FAILED
        or run.native_outcome not in TERMINAL_OUTCOMES
        or run.configuration_snapshot.get("execution_kind") != "native"
        or not automatic_attempt(run.configuration_snapshot)
        or run.configuration_snapshot.get("followup")
        or run.configuration_snapshot.get("retained_fix")
        or run.cancellation_requested_at
        or run.result_url
        or token_digest(str(item.claim_token)) != run.claim_digest
        or attempts.values_list("pk", flat=True).first() != run.pk
        or attempts.filter(state=Run.State.ACTIVE).exists()
        or RetainedFix.objects.filter(original__item=item).exists()
        or not run.evidence.filter(kind="native_termination").exists()
    ):
        return None
    if (
        RunEvidence.objects.filter(run__item=item)
        .filter(
            Q(kind__in=("native_delivery", "verified_delivery"))
            | Q(kind="native_intent", payload__kind="delivery")
        )
        .exists()
    ):
        return None
    return run


def automatic_wait_can_retry(item, run):
    if automatic_retry_reason(
        item, run.configuration_snapshot
    ) or not trial_item_allowed(item, current_trial_scope()):
        return False
    if item.source == QueueItem.Source.GITHUB and (
        issue_readiness(item)[0] != "ready"
        or run.source_snapshot.get("assessment") != current_assessment(item)
        or run.source_snapshot.get("revision") != item.issue_revision
        or issue_work_wait_reason(item)
    ):
        return False
    return not source_wait_reason(item)


def automatic_retry_selection_reason(item):
    if item.project.validation_profile != ValidationChecks.AUTOMATIC:
        return "Retry requires this project's original Automatic check selection."
    return ""


def automatic_attempt(snapshot):
    if not isinstance(snapshot, dict) or snapshot.get("workflow") in (
        "analysis",
        "review",
        "triage",
    ):
        return False
    policy = snapshot.get("execution_policy")
    return (
        "project_setup_version" in snapshot
        or "project_setup_recipe_digest" in snapshot
        or "automatic_environment" in snapshot
        or snapshot.get("validation_profile") == ValidationChecks.AUTOMATIC
        or isinstance(policy, dict)
        and policy.get("validation_profile") == ValidationChecks.AUTOMATIC
    )


def automatic_retry_reason(item, snapshot):
    from runner_control.automatic_recovery import (
        LEGACY_AUTOMATIC_HOLD,
        project_setup_claim,
    )

    if not automatic_attempt(snapshot):
        return ""
    if (
        not isinstance(snapshot.get("execution_policy"), dict)
        or not automatic_project(snapshot)
        or not project_setup_claim(snapshot)
    ):
        return LEGACY_AUTOMATIC_HOLD
    return automatic_retry_selection_reason(item)


def automatic_environment_candidates(runner, configurations):
    """Offer a settled environment blocker only to the profile that can retry it."""
    from runner_control.automatic_recovery import (
        automatic_environment_changed,
        qualified_automatic_environment,
    )
    from runner_control.models import Run

    if not configurations:
        return {}
    latest_attempt = Run.objects.filter(item_id=OuterRef("pk")).order_by(
        "-created_at", "-pk"
    )
    waiting = restrict_trial_items(
        QueueItem.objects.filter(
            project_id__in=configurations, status=QueueItem.Status.FAILED
        )
        .annotate(
            latest_outcome=Subquery(latest_attempt.values("native_outcome")[:1]),
            latest_runner=Subquery(latest_attempt.values("runner_id")[:1]),
        )
        .filter(latest_outcome=ENVIRONMENT_BLOCKED, latest_runner=runner.pk),
        current_trial_scope(),
    )
    waiting = list(waiting.select_related("project"))
    if not waiting:
        return {}
    environment = qualified_automatic_environment(runner)
    eligible = {}
    for item in waiting:
        run = automatic_wait_attempt(item)
        if run is None:
            continue
        snapshot = run.configuration_snapshot
        if snapshot.get("automatic_environment_retry"):
            continue
        profile_id = snapshot.get("runner_configuration_id")
        configured = configurations[item.project_id].get(profile_id)
        if (
            configured
            and automatic_project(configured[0])
            and automatic_environment_changed(
                snapshot, configured[0].get("execution_policy"), environment
            )
            and automatic_wait_can_retry(item, run)
        ):
            eligible[item.pk] = profile_id
    return eligible


def requeue_environment_claim(item, runner, snapshot, environment):
    """Reset the previous attempt inside the locked claim transaction."""
    from runner_control.automatic_recovery import automatic_environment_changed

    run = automatic_wait_attempt(item)
    if (
        run is None
        or run.runner_id != runner.pk
        or run.native_outcome != ENVIRONMENT_BLOCKED
        or not automatic_project(snapshot)
        or run.configuration_snapshot.get("automatic_environment_retry")
        or run.configuration_snapshot.get("runner_configuration_id")
        != snapshot.get("runner_configuration_id")
        or not automatic_environment_changed(
            run.configuration_snapshot, snapshot.get("execution_policy"), environment
        )
        or not automatic_wait_can_retry(item, run)
        or not reset_retry_item(item)
    ):
        return False
    item.refresh_from_db()
    return True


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
def requeue_items(
    items, *, return_summary=False, expected_run_id=None, retry_retained=False
):
    """Stop the previous workflow before requeuing."""
    from runner_control.models import RetainedFix, Run
    from runner_control.retained_selection import (
        close_pending_requests,
        retained_retry_allowed,
    )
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
    if retry_retained:
        close_pending_requests(items=items)
    statuses = [QueueItem.Status.RUNNING, QueueItem.Status.FAILED]
    retryable = items.filter(status__in=statuses).exclude(source__in=READ_ONLY_SOURCES)
    project_ids = retryable.values_list("project_id", flat=True)
    list(Project.objects.select_for_update().filter(pk__in=project_ids).order_by("pk"))
    list(retryable.select_for_update().order_by("pk"))
    immediate = []
    for item in retryable:
        latest = coding_attempts([item.pk]).first()
        snapshot = latest.configuration_snapshot if latest else None
        if automatic_retry_reason(item, snapshot):
            summary["held"] += 1
            continue
        if (
            item.status == QueueItem.Status.FAILED
            and latest
            and latest.native_outcome in TERMINAL_OUTCOMES
        ):
            run = automatic_wait_attempt(item, latest)
            if (
                run is None
                or not automatic_wait_can_retry(item, run)
                or not reset_retry_item(item)
            ):
                summary["held"] += 1
            else:
                summary["requeued"] += 1
            continue
        if not retained_retry_allowed(item, permitted=retry_retained):
            summary["held"] += 1
            continue
        active = Run.objects.filter(item=item, state=Run.State.ACTIVE).first()
        if active and active.configuration_snapshot.get("followup"):
            summary["held"] += 1
            continue
        if active and (
            automatic_attempt(active.configuration_snapshot)
            or active.configuration_snapshot.get("fix_intent") == "private"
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
        if automatic_attempt(snapshot) or native_delivery_exists(item):
            summary["held"] += 1
            continue
        immediate.append(item)
    item_ids = [item.pk for item in immediate]
    previous = Run.objects.filter(item_id__in=item_ids).exclude(
        Q(state=Run.State.OBSOLETE)
        | Q(pk__in=RetainedFix.objects.values("original_id"))
        | Q(
            pk__in=RetainedFix.objects.filter(replay_id__isnull=False).values(
                "replay_id"
            )
        )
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


def _requires_assessed_discussion(item, mode):
    return mode in {"initial", "continuation"} and "assessment" in item.source_snapshot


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
        repository_identity,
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
    from runner_control.retained_selection import is_replay, require_fresh_issue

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
    retained = owner is not None and is_replay(owner)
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
    if publication or followup or retained:
        frozen_owner = (
            followup["owner_id"]
            if followup
            else owner.source_snapshot.get("repository_owner_id")
            or owner.configuration_snapshot["source_policy"]["owner_id"]
        )
        if repository_identity(repository) != {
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
        if (
            (not continuation and "comments" not in item.source_snapshot)
            or _requires_assessed_discussion(item, mode)
            or retained
        ):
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
        if retained:
            comments = issue_comments(
                item.project, item.issue_number, token, repository=repository
            )
        fresh = read_issue(
            item.project, item.issue_number, token, repository=repository
        )
    if retained and issue_source:
        require_fresh_issue(owner.source_snapshot, fresh, comments)
    if issue_source or publication or followup or retained:
        if issue_source and (
            fresh["number"] != item.issue_number
            or fresh["issue_id"] != item.github_issue_id
        ):
            raise GitHubAPIError("Issue identity changed; launch is blocked.")
        current_repository = repository_metadata(
            item.project.repository_url, token, repository["repository_id"]
        )
        verify_observed_owner(current_repository)
        if (publication or followup or retained) and (
            repository_identity(current_repository) != repository_identity(repository)
        ):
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
        public_repository = (
            repository.get("public") is True
            and current_repository.get("public") is True
        )
        repository = {**current_repository, "public": public_repository}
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
    if not trial_item_allowed(item, current_trial_scope()):
        raise ValidationError(TRIAL_SCOPE_CONFLICT)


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
    from viberr_runner.reference_docs import (
        ISSUE_REFERENCE_BINDING,
        PUBLIC_ISSUE_REQUIRED,
    )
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
            public_repository=repository.get("public") is True,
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
        if run and ISSUE_REFERENCE_BINDING in run.configuration_snapshot:
            if repository.get("public") is not True:
                reason = reason or PUBLIC_ISSUE_REQUIRED
            elif fresh["body"] != run.source_snapshot.get("body"):
                reason = (
                    reason
                    or "Issue documentation source changed after claim. Queue the issue again."
                )
        discussion_required = not followup and _requires_assessed_discussion(item, mode)
        if discussion_required and comments is None:
            reason = (
                reason or "Fresh issue discussion is required for the assessment check."
            )
        if (
            comments is not None
            and not followup
            and (discussion_required or mode is None)
        ):
            assessed = current_assessment(item)
            if assessed is not None and frozen.get("assessment") == assessed:
                try:
                    matches = (
                        assessment_input_digest(fresh, comments)
                        == assessed["input_digest"]
                    )
                except TriageError:
                    matches = False
                if not matches:
                    QueueItem.objects.filter(pk=item.pk).update(
                        assessment_version=item.assessment_version + 1,
                        assessment_history=_record_readiness(item, "stale"),
                    )
                    reason = "Issue or discussion changed since assessment."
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
