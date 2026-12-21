"""Scope a follow-up to a previously verified native publication."""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from vibearr_runner.delivery import DeliveryError
from vibearr_runner.factory_contract import repair_limit
from vibearr_runner.followup import validate_followup
from vibearr_runner.native_contract import pull as validate_pull, validate_workspace
from vibearr_runner.policy import ExecutionPolicy
from work_queue.models import QueueItem
from work_queue.services import normalized_issue_revision

from .configuration import (
    configuration_for_run,
    configuration_for_settings,
    project_fork,
    shared_configuration,
)
from .models import Run
from .publication_services import canonical_publication_facts, publication_facts
from .services import RunConflict
from .settings_models import RunnerSettings


def verified_publication(run, *, canonical=True):
    if (
        run.state != Run.State.COMPLETED
        or run.active_slot is not None
        or run.result_status != QueueItem.Status.SUCCEEDED
        or run.native_outcome != "delivered"
        or run.configuration_snapshot.get("execution_kind") != "native"
    ):
        raise RunConflict("Follow-up requires a completed verified native delivery.")
    facts = canonical_publication_facts() if canonical else publication_facts()
    entry = facts.filter(run=run, kind="verified_delivery").last()
    if entry is None:
        raise RunConflict(
            "This run is no longer the verified publication for the pull request."
        )
    value = entry.payload
    workspace = validate_workspace(value["workspace"])
    pull = value["delivery"]["pull_request"]
    validate_pull(pull, workspace)
    if (
        value["run_id"] != str(run.pk)
        or value["delivery"]["pushed_sha"] != workspace["commit_sha"]
        or run.result_url != pull["url"]
        or not run.evidence.filter(
            kind="native_delivery",
            payload__workspace=workspace,
            payload__pull_request=pull,
            payload__pushed_sha=workspace["commit_sha"],
        ).exists()
    ):
        raise RunConflict(
            "Follow-up requires the original inspected push and pull request."
        )
    return workspace, pull


def prior_run(item, followup, *, canonical=True):
    validate_followup(followup)
    previous = item.runs.filter(pk=followup["run_id"]).first()
    if previous is None:
        raise RunConflict("Follow-up does not reference a delivery owned by this item.")
    workspace, pull = verified_publication(previous, canonical=canonical)
    if workspace != followup["workspace"] or pull["number"] != followup["pull_number"]:
        raise RunConflict("Follow-up differs from the previous verified publication.")
    return previous


def reconciled_followup_delivery(run, observation):
    """Recognize a confirmed push to an existing PR even when the run was canceled."""
    followup = run.configuration_snapshot.get("followup")
    if (
        not followup
        or run.native_outcome != "canceled"
        or not run.cancellation_confirmed_at
    ):
        return False
    from .native_services import require_termination, validate_delivery_binding

    try:
        previous = prior_run(run.item, followup, canonical=False)
        owner = previous.source_snapshot.get(
            "repository_owner_id"
        ) or previous.configuration_snapshot.get("source_policy", {}).get("owner_id")
        if (
            owner != followup["owner_id"]
            or previous.configuration_snapshot["project_id"] != run.item.project_id
            or any(
                previous.source_snapshot.get(key) != expected
                or run.source_snapshot.get(key) != expected
                for key, expected in (
                    ("repository_id", observation["repository_id"]),
                    ("issue_number", run.item.issue_number),
                )
            )
        ):
            return False
        fact = run.evidence.filter(
            kind="native_delivery",
            payload__pull_request__number=followup["pull_number"],
            payload__pushed_sha=observation["head_sha"],
        ).last()
        if fact is None:
            return False
        value = fact.payload
        validate_delivery_binding(run, value)
        require_termination(run)
        push = value["intent_ids"][0]
        if not run.evidence.filter(
            kind="native_termination",
            payload__publications__contains=[
                {
                    "intent_id": push,
                    "state": "known_pr",
                    "pull_request": value["pull_request"],
                }
            ],
        ).exists():
            return False
        validation = run.evidence.filter(
            kind="native_intent",
            payload__kind="validation",
            payload__data__workspace_id=value["workspace_id"],
        ).last()
        return (
            validation is not None
            and run.evidence.filter(
                kind="native_validation",
                payload__intent_id=str(validation.operation_id),
                payload__state="passed",
                payload__tree_sha=value["workspace"]["tree_sha"],
            ).exists()
        )
    except (
        DeliveryError,
        RunConflict,
        ValidationError,
        KeyError,
        TypeError,
        ValueError,
    ):
        return False


def current_configuration(item, run, *, read_only=False):
    if read_only:
        saved = RunnerSettings.objects.filter(
            identity_id=run.runner_id,
            pk=run.configuration_snapshot.get("runner_configuration_id"),
        ).first()
        if saved is None:
            raise RunConflict(
                "Project native execution is disabled, paused or unavailable."
            )
        document = configuration_for_settings(saved, read_only=True)
    else:
        document = configuration_for_run(run)
    project = next(
        (
            entry
            for entry in document["projects"]
            if entry["project_id"] == item.project_id
        ),
        None,
    )
    if (
        project is None
        or project["errors"]
        or not project["publish_prs"]
        or not document["global"]["enabled"]
        or document["global"]["paused"]
    ):
        raise RunConflict(
            "Project native execution is disabled, paused or unavailable."
        )
    return {**project, "credential_references": document["credentials"]}


def original_delivery(item, previous):
    """Walk the bounded chain to preserve the original authorization and limits."""
    for _ in range(3):
        followup = previous.configuration_snapshot.get("followup")
        if not followup:
            return previous
        previous = item.runs.filter(
            pk=followup["run_id"], created_at__lt=previous.created_at
        ).first()
        if previous is None:
            raise RunConflict("Original pull request delivery history is unavailable.")
    raise RunConflict(
        "Original pull request delivery history exceeds the follow-up limit."
    )


def selected_credentials(snapshot):
    versions = {
        entry["id"]: entry["secret_version"]
        for entry in snapshot["credential_references"]
        if not entry.get("revoked_at")
    }
    selected = snapshot["effective"]
    return {
        field: (selected[field], versions[selected[field]])
        for field in (
            "implementation_credential_id",
            "issue_credential_id",
            "repository_credential_id",
        )
        if selected.get(field) is not None
    }


def matches_fork(project, expected):
    configured = project_fork(project)
    if configured is None or expected is None:
        return configured is expected
    return (
        configured["repository"].casefold() == expected["repository"].casefold()
        and configured["repository_id"] == expected["repository_id"]
        and configured["owner_id"] == expected["owner_id"]
    )


def repair_allowance(item, previous, workspace, owner_id, configuration):
    project = item.project
    original = original_delivery(item, previous)
    old = original.configuration_snapshot
    source = original.source_snapshot
    policy = ExecutionPolicy.from_data(configuration["execution_policy"])
    original_policy = ExecutionPolicy.from_data(old["execution_policy"])
    if (
        item.deleted_at
        or project.deleted_at
        or not configuration["publish_prs"]
        or not project.issue_monitoring_enabled
        or not source
        or source.get("purged")
        or source != previous.source_snapshot
        or source != item.source_snapshot
        or workspace["repository_id"] != source.get("repository_id")
        or workspace["repository_id"] != project.github_repository_id
        or owner_id != project.github_owner_id
        or owner_id
        != (
            source.get("repository_owner_id")
            or old.get("source_policy", {}).get("owner_id")
        )
        or old.get("project_id") != project.pk
        or workspace["branch"] != item.branch_name
        or workspace["base_branch"] != item.base_branch
        or workspace["base_branch"]
        != (project.base_branch or project.github_default_branch)
        or project.repository_url != f"https://github.com/{workspace['repository']}.git"
        or old.get("fork_authority_version", 0) != project.github_fork_authority_version
        or not matches_fork(project, workspace.get("fork"))
        or selected_credentials(old) != selected_credentials(configuration)
        or policy.delivery_mode != "pull_request"
        or policy.validation_profile != original_policy.validation_profile
    ):
        raise RunConflict(
            "Original publication authority or frozen source has changed."
        )
    old_factory = old["effective"].get("factory", {})
    factory = configuration["effective"].get("factory", {})
    if old_factory.get("enabled") is True and any(
        factory.get(key) != value
        for key, value in old_factory.items()
        if key != "max_repairs"
    ):
        raise RunConflict(
            "Original factory checks and reviews are required for follow-up."
        )
    if item.source == QueueItem.Source.GITHUB and (
        source.get("issue_number") != item.issue_number
        or source.get("repository_id") != item.github_repository_id
        or "comments" not in source
        or item.issue_revision
        not in {source.get("revision"), normalized_issue_revision(source)}
    ):
        raise RunConflict("Original issue source has changed or is incomplete.")
    return min(
        repair_limit(configuration, policy.repair_limit),
        repair_limit(old, original_policy.repair_limit),
    )


def event_identity(event):
    return event["kind"], event["id"], event["attempt"]


def previous_attempts(item, followup, *, exclude=None):
    runs = item.runs.filter(
        configuration_snapshot__followup__workspace__repository_id=followup[
            "workspace"
        ]["repository_id"],
        configuration_snapshot__followup__pull_number=followup["pull_number"],
    ).exclude(pk=exclude)
    return [
        event_identity(event)
        for event in runs.values_list(
            "configuration_snapshot__followup__event", flat=True
        )[:3]
    ]


def authorize_followup(
    item, followup, *, run=None, configuration=None, read_only=False
):
    previous = prior_run(item, followup)
    current = configuration or current_configuration(
        item, run or previous, read_only=read_only
    )
    limit = repair_allowance(
        item, previous, followup["workspace"], followup["owner_id"], current
    )
    attempts = previous_attempts(item, followup, exclude=run.pk if run else None)
    if len(attempts) >= limit or event_identity(followup["event"]) in attempts:
        raise RunConflict(
            "Follow-up limit reached or this feedback was already attempted."
        )
    if run is None:
        observation = previous.native_status.get("publication_observation", {})
        oldest = (timezone.now() - timedelta(minutes=2)).isoformat()
        if (
            observation.get("status") != "awaiting_review"
            or observation.get("followup_event") != followup["event"]
            or observation.get("observed_at", "") < oldest
        ):
            raise RunConflict(
                "Follow-up no longer matches a current publication observation."
            )
    return previous


def followup_wait_reason(item, configuration=None, *, lock=False):
    try:
        authorize_followup(
            item, item.followup, configuration=configuration, read_only=not lock
        )
    except RunConflict as exc:
        return str(exc)
    except (DeliveryError, ValidationError, KeyError, TypeError, ValueError):
        return "Follow-up authorization is unavailable."
    return ""


def owned_followup_pull(item, configuration=None):
    if item.followup and not followup_wait_reason(item, configuration):
        return item.followup["workspace"]["repository_id"], item.followup["pull_number"]
    return None


def compatible_repair_limit(run, workspace, owner_id):
    limit = 0
    for profile in shared_configuration(run.runner)["profiles"]:
        controls = profile["global"]
        if not controls["enabled"] or controls["paused"]:
            continue
        project = next(
            (
                entry
                for entry in profile["projects"]
                if entry["project_id"] == run.item.project_id
                and entry["native_dispatch_available"]
                and entry["publish_prs"]
                and not entry["errors"]
            ),
            None,
        )
        if project is None:
            continue
        try:
            allowed = repair_allowance(
                run.item,
                run,
                workspace,
                owner_id,
                {**project, "credential_references": profile["credentials"]},
            )
        except RunConflict:
            continue
        limit = max(limit, allowed)
    return limit


def candidate_followup(run, events, owner_id):
    if not events:
        return None
    try:
        workspace, pull = verified_publication(run)
        limit = compatible_repair_limit(run, workspace, owner_id)
        candidate = {
            "run_id": str(run.pk),
            "workspace": workspace,
            "pull_number": pull["number"],
            "owner_id": owner_id,
        }
        attempts = previous_attempts(run.item, candidate)
        if len(attempts) < limit:
            for event in events:
                if event_identity(event) not in attempts:
                    return validate_followup({**candidate, "event": event})
    except (
        RunConflict,
        DeliveryError,
        ValidationError,
        KeyError,
        TypeError,
        ValueError,
    ):
        return None
    return None
