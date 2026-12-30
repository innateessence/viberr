"""Select and authorize a fresh publication attempt for an immutable private fix."""

from uuid import uuid4

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models import Q
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential
from projects.models import Project, ProjectMode, ValidationChecks
from viberr_runner import native_contract as contract
from viberr_runner.automatic import baseline_digest
from viberr_runner.delivery import DeliveryError
from viberr_runner.native_github import NativeGitHub
from work_queue import github
from work_queue.decisions import current_assessment, issue_work_wait_reason, work_branch
from work_queue.models import QueueItem
from work_queue.services import (
    automatic_attempt,
    normalized_issue_revision,
    queue_retained_publication,
    settle_retained_publication,
    source_wait_reason,
)
from work_queue.trial_scope import current_trial_scope, trial_item_allowed

from .automatic_recovery import LEGACY_AUTOMATIC_HOLD, project_setup_claim
from .configuration import shared_configuration
from .models import RetainedFix, Run, RunnerIdentity
from .publication_services import capacity_wait_reason, outstanding_project_counts
from .retained_fixes import available_fix, fix_expired, load_bundle, replay_snapshot
from .secrets import publication_token
from .services import (
    PUBLICATION_RECEIPTS,
    RunConflict,
    authorize_trial_claim,
    json_digest,
)
from .settings_models import RunnerSettings
from .task_routes import route

UNAVAILABLE = "The retained private fix or its original evidence is unavailable."
BUNDLE_EXPIRED = "The retained bundle expired under artifact retention."
ALREADY_REQUESTED = "Publication was already requested for this private fix."
AUTHORITY_CHANGED = "Publication authority changed after this request."
SOURCE_CHANGED = "The original retained fix no longer matches the issue source."
REPOSITORY_CHANGED = "The retained fix no longer matches the repository and base."
PROFILES_REMOVED = "The runner profiles approved for this request were removed."
UNPUBLISHED_FAILURE = "Publication ended before any write was dispatched."
PROFILE_UNAVAILABLE = (
    "Publication requires a current runner profile with approved fixes, "
    "independent review and an approved GitHub publication connection."
)


def is_replay(run):
    return "retained_fix" in run.configuration_snapshot


def requested_fixes(*, without_followup=False):
    fixes = RetainedFix.objects.filter(
        request_id__isnull=False, original__item__isnull=False, request_closed_reason=""
    )
    if without_followup:
        fixes = fixes.filter(original__item__followup={})
    return fixes


def context_repository(original):
    context = original.contexts.filter(pk=original.context_reference).first()
    if context is None or contract.digest(context.document) != context.digest:
        raise RunConflict(UNAVAILABLE)
    return context, context.document["repository"]


def retained_requirements(original):
    from .factory_native import automatic_baseline, latest_artifact
    from .project_setup_authority import project_baseline

    context, _ = context_repository(original)
    plan = original.plans.filter(pk=original.plan_reference, context=context).first()
    if plan is None or contract.digest(plan.document) != plan.digest:
        raise RunConflict(UNAVAILABLE)
    proposal = None
    baseline = {}
    if (
        original.configuration_snapshot.get("validation_profile")
        == ValidationChecks.AUTOMATIC
    ):
        intake = latest_artifact(original, context, "intake")
        if contract.digest(intake.document) != intake.digest:
            raise RunConflict(UNAVAILABLE)
        if project_setup_claim(original.configuration_snapshot):
            baseline["project_setup"] = project_baseline(original, context)
        else:
            proposal = automatic_baseline(original, context)
    return {
        "acceptance_criteria": contract.validate_plan(plan.document)[
            "acceptance_criteria"
        ],
        "automatic_checks": proposal,
        **baseline,
    }


def retained_checks_digest(run_id, binding, proposal):
    return contract.digest(
        {
            "run_id": str(run_id),
            "retained_fix": binding,
            "proposal": baseline_digest(proposal),
        }
    )


def profile_credentials_versions(effective, routes, document):
    references = {option[2] for option in routes} | {
        effective["issue_credential_id"],
        effective["repository_credential_id"],
    }
    credentials = {
        entry["id"]: entry["secret_version"]
        for entry in document["credentials"]
        if entry["id"] in references and not entry["revoked_at"]
    }
    if not references <= credentials.keys():
        return {}
    return {str(reference): version for reference, version in credentials.items()}


def profile_authority(project, document):
    effective = project["effective"]
    routes = [route(effective, stage) for stage in ("implementation", "review")]
    credentials = profile_credentials_versions(effective, routes, document)
    if (
        not project["native_dispatch_available"]
        or project["fix_intent"] != "publish"
        or not project["publish_prs"]
        or not effective["factory"]["enabled"]
        or not project["route_approved"]["review"]
        or not document["global"]["enabled"]
        or document["global"]["paused"]
        or project["errors"]
        or not credentials
    ):
        return ""
    return json_digest(
        [
            project["policy_digest"],
            project["validation_profile"],
            project["access_version"],
            project["pr_access_version"],
            routes,
            effective["factory"],
            effective["issue_credential_id"],
            effective["repository_credential_id"],
            credentials,
        ]
    )


def project_authority(item):
    project = item.project
    scope = current_trial_scope()
    return {
        "project_id": project.pk,
        "repository_id": project.github_repository_id,
        "repository_owner_id": project.github_owner_id,
        "repository_url": project.repository_url,
        "base_branch": project.base_branch or project.github_default_branch,
        "access_version": project.access_version,
        "pr_access_version": project.pr_access_version,
        "documentation_access_version": project.documentation_access_version,
        "fork_authority_version": project.github_fork_authority_version,
        "fork_repository_id": project.github_fork_repository_id,
        "fork_owner_id": project.github_fork_owner_id,
        "scope": list(scope) if scope is not None else None,
        "issue_revision": item.issue_revision,
        "assessment_version": item.assessment_version,
    }


def require_current_source(original, item, *, check_work=True):
    project = item.project
    source = original.source_snapshot
    _, repository = context_repository(original)
    if (
        item.followup
        or item.deleted_at
        or project.deleted_at
        or original.configuration_snapshot.get("project_id") != project.pk
        or project.mode != ProjectMode.CONTRIBUTE
        or not project.publish_prs
    ):
        raise RunConflict("Allow pull request publication on this project first.")
    if (
        repository["repository_id"] != project.github_repository_id
        or repository["repository_url"] != project.repository_url
        or repository["base_branch"]
        != (project.base_branch or project.github_default_branch)
        or repository["branch"] != work_branch(item)
        or source.get(
            "repository_owner_id",
            original.configuration_snapshot["source_policy"]["owner_id"],
        )
        != project.github_owner_id
        or source.get(
            "repository_default_branch",
            original.configuration_snapshot["source_policy"]["default_branch"],
        )
        != project.github_default_branch
        or not project.github_owner_id
    ):
        raise RunConflict(REPOSITORY_CHANGED)
    if not trial_item_allowed(item, current_trial_scope()):
        from work_queue.trial_scope import TRIAL_SCOPE_CONFLICT

        raise RunConflict(TRIAL_SCOPE_CONFLICT)
    reason = source_wait_reason(item, check_issue_work=check_work)
    if reason:
        raise RunConflict(reason)
    if not isinstance(source.get("comments"), list):
        raise RunConflict(UNAVAILABLE)
    if item.source == QueueItem.Source.GITHUB:
        metadata = source.get("metadata") or {}
        if (
            source.get("repository_id") != item.github_repository_id
            or metadata.get("issue_id") != item.github_issue_id
            or source.get("issue_number") != item.issue_number
            or item.issue_revision != source.get("revision")
            or metadata.get("title") != item.source_metadata.get("title")
            or metadata.get("body") != item.source_metadata.get("body")
            or source.get("assessment") != current_assessment(item)
        ):
            raise RunConflict(SOURCE_CHANGED)
    elif (
        item.source != QueueItem.Source.MANUAL
        or source.get("title") != item.title
        or source.get("body") != item.instructions
    ):
        raise RunConflict(SOURCE_CHANGED)


def historical_delivery_blocks_request(item):
    history = item.runs.filter(
        evidence__kind="native_intent", evidence__payload__kind="delivery"
    ).distinct()
    for run in history.iterator():
        closed = (
            RetainedFix.objects.filter(
                original__item_id=item.pk,
                replay=run,
                request_id__isnull=False,
                request_closed_reason=UNPUBLISHED_FAILURE,
            )
            .defer("bundle")
            .first()
        )
        if (
            closed is None
            or run.configuration_snapshot.get("retained_fix") != replay_snapshot(closed)
            or not failed_replay_without_dispatch(run)
        ):
            return True
    return False


def require_new_request(original, item, fix):
    require_current_source(original, item)
    retained_requirements(original)
    if (
        item.status != QueueItem.Status.SUCCEEDED
        or item.result_url
        or item.runs.order_by("-created_at", "-pk").values_list("pk", flat=True).first()
        != original.pk
        or requested_fixes().filter(original__item_id=item.pk).exists()
        or RetainedFix.objects.filter(
            original__item_id=item.pk,
            request_id__isnull=False,
            binding__base_sha=fix.binding["base_sha"],
            binding__tree_sha=fix.binding["tree_sha"],
        ).exists()
        or historical_delivery_blocks_request(item)
    ):
        raise RunConflict("The queue item no longer has an unpublished private result.")
    reason = capacity_wait_reason(item.project)
    if reason:
        raise RunConflict(reason)


def authorized_profiles(original, *, read_only):
    from .shared_selection import eligible_pairs

    project_id = original.item.project_id
    original_profile = original.configuration_snapshot["validation_profile"]
    profiles = {}
    runners = RunnerIdentity.objects.filter(enabled=True).order_by("pk")
    if automatic_attempt(original.configuration_snapshot):
        if not project_setup_claim(original.configuration_snapshot):
            raise RunConflict(LEGACY_AUTOMATIC_HOLD)
        runners = runners.filter(pk=original.runner_id)
    for runner in runners:
        documents = shared_configuration(runner, read_only=read_only)["profiles"]
        choices = eligible_pairs(documents)["native"].get(project_id, {})
        for document in documents:
            profile_id = document["runner_configuration_id"]
            if profile_id not in choices:
                continue
            project, _ = choices[profile_id]
            if project["validation_profile"] == original_profile and (
                authority := profile_authority(project, document)
            ):
                profiles[str(profile_id)] = (authority, project, document)
    if not profiles:
        raise RunConflict(PROFILE_UNAVAILABLE)
    return profiles


def request_wait_reason(original_run):
    if original_run.item_id is None:
        return UNAVAILABLE
    try:
        fix = available_fix(original_run)
        if fix is None:
            return UNAVAILABLE
        if fix.request_id is not None:
            return fix.request_closed_reason or ALREADY_REQUESTED
        require_new_request(original_run, original_run.item, fix)
        authorized_profiles(original_run, read_only=True)
    except RunConflict as exc:
        return str(exc)
    except (ValidationError, KeyError, TypeError, ValueError):
        return UNAVAILABLE
    return ""


@sensitive_variables()
def profile_credentials(project, document):
    effective = project["effective"]
    reference = effective["repository_credential_id"]
    writer_version = next(
        entry["secret_version"]
        for entry in document["credentials"]
        if entry["id"] == reference
    )
    writer = publication_token(reference, writer_version)
    source = Credential.objects.filter(
        pk=effective["issue_credential_id"],
        provider="github",
        kind="token",
        revoked_at__isnull=True,
    ).first()
    if writer is None or source is None:
        raise RunConflict(PROFILE_UNAVAILABLE)
    try:
        return source.get_secret()["secret"], writer
    except (ImproperlyConfigured, ValidationError, KeyError, ValueError):
        raise RunConflict(PROFILE_UNAVAILABLE) from None


def require_fresh_issue(original_source, issue, comments):
    metadata = original_source["metadata"]
    if (
        issue["state"] != "open"
        or issue["number"] != original_source["issue_number"]
        or issue["issue_id"] != metadata.get("issue_id")
        or issue["revision"]
        not in {
            original_source.get("revision"),
            normalized_issue_revision(original_source),
        }
        or issue["assigned"]
        or comments != original_source["comments"]
    ):
        raise RunConflict(SOURCE_CHANGED)


@sensitive_variables()
def observe_publication_base(original, binding, project_configuration, writer):
    item = original.item
    project = item.project
    _, expected = context_repository(original)
    fork = project_configuration["fork"]
    try:
        client = NativeGitHub(writer, read_only=True)
        repository, _ = client.repository(
            repository_id=project.github_repository_id,
            require_push=fork is None,
            require_available=True,
        )
        if (
            repository["repository_url"] != project.repository_url
            or repository["owner_id"] != project.github_owner_id
            or repository["default_branch"] != project.github_default_branch
            or client.base_sha(expected) != binding["base_sha"]
        ):
            raise RunConflict(REPOSITORY_CHANGED)
        if fork is not None:
            fork = client.fork(
                fork,
                repository,
                require_push=True,
                exact_name=False,
                branch=expected["branch"],
            )
        return repository, fork
    except DeliveryError:
        raise RunConflict(
            "Current GitHub publication access could not be verified."
        ) from None


@sensitive_variables()
def check_provider(original, binding, project_configuration, reader, writer):
    item = original.item
    project = item.project
    repository, fork = observe_publication_base(
        original, binding, project_configuration, writer
    )
    try:
        refs, pulls = github.open_pulls(
            project.repository_url, reader, confirm_pages=True
        )
        if item.source == QueueItem.Source.GITHUB:
            comments = github.issue_comments(
                project, item.issue_number, reader, repository=repository
            )
            issue = github.read_issue(
                project, item.issue_number, reader, repository=repository
            )
            require_fresh_issue(original.source_snapshot, issue, comments)
            reason = issue_work_wait_reason(
                item, competing_pulls=sorted(refs.get(item.issue_number, ()))
            )
            if reason:
                raise RunConflict(reason)
        counts = outstanding_project_counts([project], fresh_open_pulls=pulls)
        reason = capacity_wait_reason(project, counts)
        if reason:
            raise RunConflict(reason)
    except github.GitHubAPIError:
        raise RunConflict(
            "Current GitHub publication access could not be verified."
        ) from None
    return fork


def request_subject(original_run_id):
    original = Run.objects.filter(pk=original_run_id).first()
    if original is None or original.item_id is None:
        raise RunConflict(UNAVAILABLE)
    project = (
        Project.objects.select_for_update().filter(pk=original.item.project_id).first()
    )
    item = QueueItem.objects.select_for_update().filter(pk=original.item_id).first()
    if project is None or item is None or item.project_id != project.pk:
        raise RunConflict(UNAVAILABLE)
    item.project = project
    original.item = item
    return original


def request_inputs(original_run_id):
    from .deletion import lock_configuration

    lock_configuration()
    original = request_subject(original_run_id)
    fix = available_fix(original, lock=True)
    if fix is None:
        raise RunConflict(UNAVAILABLE)
    if fix.request_closed_reason:
        raise RunConflict(fix.request_closed_reason)
    if fix.request_id is not None:
        return fix, original, {}, {}
    require_new_request(original, original.item, fix)
    profiles = authorized_profiles(original, read_only=False)
    authority = {
        **project_authority(original.item),
        "profiles": {key: row[0] for key, row in profiles.items()},
        "credentials": {
            key: profile_credentials_versions(
                project["effective"],
                [
                    route(project["effective"], stage)
                    for stage in ("implementation", "review")
                ],
                document,
            )
            for key, (_, project, document) in profiles.items()
        },
    }
    return fix, original, authority, profiles


@sensitive_variables()
def request_publication(original_run_id):
    from .native_services import pin_verified_fork

    with transaction.atomic():
        fix, original, authority, profiles = request_inputs(original_run_id)
        if fix.request_id is not None:
            return fix
        references = {
            int(reference)
            for credentials in authority["credentials"].values()
            for reference in credentials
        }
        load_bundle(fix, extra_references=references)
        _, project, document = next(iter(profiles.values()))
        reader, writer = profile_credentials(project, document)
        binding, bundle_digest = fix.binding, fix.bundle_digest
    fork = check_provider(original, binding, project, reader, writer)
    with transaction.atomic():
        fix, original, current_authority, _ = request_inputs(original_run_id)
        if fix.request_id is not None:
            return fix
        if (
            current_authority != authority
            or fix.bundle_digest != bundle_digest
            or fix.binding != binding
        ):
            raise RunConflict(AUTHORITY_CHANGED)
        pin_verified_fork(original.item.project, fork)
        queue_retained_publication(original.item, original.source_snapshot)
        fix.request_id = uuid4()
        fix.request_authority = {**authority, **project_authority(original.item)}
        fix.save(update_fields=["request_id", "request_authority"])
        return fix


def require_project_authority(fix, item):
    authority = fix.request_authority
    if not authority or any(
        authority.get(key) != value for key, value in project_authority(item).items()
    ):
        raise RunConflict(AUTHORITY_CHANGED)


def close_pending_requests(*, items=None):
    # The caller holds the controller lock.
    pending = requested_fixes(without_followup=True).filter(
        replay__isnull=True,
        original__item__status=QueueItem.Status.QUEUED,
        original__item__deleted_at__isnull=True,
    )
    if items is not None:
        pending = pending.filter(original__item_id__in=items.values("pk"))
        if not pending.exists():
            return
        RunnerSettings.objects.get_or_create(pk=1)
        RunnerSettings.objects.select_for_update().get(pk=1)
    originals = pending.order_by("original__item__project_id", "original__item_id")
    for original_id in originals.values_list("original_id", flat=True):
        try:
            original = request_subject(original_id)
        except RunConflict:
            continue
        item = original.item
        if (
            item.status != QueueItem.Status.QUEUED
            or item.claim_token is not None
            or item.followup
        ):
            continue
        fix = (
            RetainedFix.objects.select_for_update()
            .defer("bundle")
            .get(original=original)
        )
        reason = permanent_request_reason(fix, item)
        if reason:
            settle_retained_publication(item, reason)
            close_request(fix, reason)


def close_request(fix, reason):
    fix.request_closed_reason = reason
    fix.save(update_fields=["request_closed_reason"])


def permanent_request_reason(fix, item):
    if fix_expired(fix.original):
        return BUNDLE_EXPIRED
    if available_fix(fix.original) is None:
        return UNAVAILABLE
    try:
        require_project_authority(fix, item)
    except RunConflict:
        return AUTHORITY_CHANGED
    pinned = fix.request_authority.get("profiles", {})
    profiles = fix.request_authority.get("credentials", {})
    if pinned:
        existing = {
            str(profile_id)
            for profile_id in RunnerSettings.objects.filter(pk__in=pinned).values_list(
                "pk", flat=True
            )
        }
        if not existing:
            return PROFILES_REMOVED
        profiles = {key: value for key, value in profiles.items() if key in existing}
    if profiles:
        references = {reference for pins in profiles.values() for reference in pins}
        versions = {
            str(reference): version
            for reference, version in Credential.objects.filter(
                pk__in=references, revoked_at__isnull=True
            ).values_list("pk", "secret_version")
        }
        if not any(
            all(versions.get(key) == version for key, version in pins.items())
            for pins in profiles.values()
        ):
            return AUTHORITY_CHANGED
    return ""


def pending_request_status(original, fix):
    if fix.request_closed_reason:
        return (
            fix.request_closed_reason,
            original.item.status == QueueItem.Status.FAILED,
        )
    reason = permanent_request_reason(fix, original.item)
    if reason:
        return reason, original.item.status == QueueItem.Status.QUEUED
    try:
        require_project_authority(fix, original.item)
        profiles = authorized_profiles(original, read_only=True)
        if not any(
            fix.request_authority["profiles"].get(profile_id) == authority
            for profile_id, (authority, _, _) in profiles.items()
        ):
            return AUTHORITY_CHANGED, False
        require_current_source(original, original.item)
        return capacity_wait_reason(original.item.project), False
    except RunConflict as exc:
        return str(exc), False
    except (ValidationError, KeyError, TypeError, ValueError):
        return UNAVAILABLE, False


def failed_replay_without_dispatch(run):
    from .native_services import validate_termination_binding

    if (
        not is_replay(run)
        or run.state != Run.State.COMPLETED
        or run.result_status != QueueItem.Status.FAILED
        or not run.finish_digest
        or not run.finished_at
        or run.result_url
    ):
        return False
    if run.evidence.filter(
        kind__in={
            "delivery",
            "native_delivery",
            "verified_delivery",
            "publication_observation",
        }
        | PUBLICATION_RECEIPTS
    ).exists():
        return False
    if not run.evidence.filter(kind="native_intent", payload__kind="delivery").exists():
        return True
    termination = run.evidence.filter(kind="native_termination").last()
    if termination is None:
        return False
    try:
        value = contract.validate_native_artifact(
            "native_termination", termination.payload
        )
        if any(entry["state"] != "not_started" for entry in value["publications"]):
            return False
        validate_termination_binding(run, value)
    except (RunConflict, KeyError, TypeError, ValueError):
        return False
    return True


def retained_retry_allowed(item, *, permitted):
    fix = (
        requested_fixes()
        .filter(original__item_id=item.pk)
        .select_for_update()
        .defer("bundle")
        .first()
    )
    if fix is not None:
        if (
            not permitted
            or fix.replay_id is None
            or item.status != QueueItem.Status.FAILED
            or item.result_url
            or fix.replay.item_id != item.pk
            or not failed_replay_without_dispatch(fix.replay)
        ):
            return False
        close_request(fix, UNPUBLISHED_FAILURE)
        return True
    if permitted:
        return True
    latest = (
        item.runs.order_by("-created_at", "-pk").values_list("pk", flat=True).first()
    )
    return (
        latest is None
        or not RetainedFix.objects.filter(
            Q(original_id=latest) | Q(replay_id=latest), request_id__isnull=False
        ).exists()
    )


def require_request_authority(fix, item, project, document, *, publishing=False):
    if automatic_attempt(
        fix.original.configuration_snapshot
    ) and not project_setup_claim(fix.original.configuration_snapshot):
        raise RunConflict(LEGACY_AUTOMATIC_HOLD)
    require_project_authority(fix, item)
    profile_id = str(document["runner_configuration_id"])
    selected = profile_authority(project, document)
    if not selected or fix.request_authority["profiles"].get(profile_id) != selected:
        raise RunConflict(AUTHORITY_CHANGED)
    require_current_source(fix.original, item, check_work=not publishing)
    reason = capacity_wait_reason(item.project)
    if reason:
        raise RunConflict(reason)


def eligible_request(item, fix, project, document):
    if fix.replay_id is not None:
        return False
    try:
        require_request_authority(fix, item, project, document)
    except RunConflict:
        return False
    return True


def claim_request(item, project, document):
    marker = (
        requested_fixes(without_followup=True).filter(original__item_id=item.pk).first()
    )
    if marker is None:
        return None
    fix = available_fix(marker.original, lock=True)
    if fix is None or fix.replay_id is not None:
        raise RunConflict(ALREADY_REQUESTED if fix else UNAVAILABLE)
    require_request_authority(fix, item, project, document)
    return fix


def replay_fix(run):
    identity = run.configuration_snapshot["retained_fix"]
    original = Run.objects.filter(
        pk=identity["original_run_id"], item_id=run.item_id
    ).first()
    fix = available_fix(original) if original else None
    if fix is None or fix.replay_id != run.pk or replay_snapshot(fix) != identity:
        raise RunConflict(UNAVAILABLE)
    return fix


def authorize_replay(run, document=None, project=None):
    from .configuration import authorize_project_access, configuration_for_run

    if not is_replay(run):
        return
    authorize_trial_claim(run)
    document = document or configuration_for_run(run)
    project = project or authorize_project_access(run, document, "native")
    fix = replay_fix(run)
    if project_setup_claim(run.configuration_snapshot):
        requirements = retained_requirements(fix.original)
        if (
            fix.original.runner_id != run.runner_id
            or run.configuration_snapshot.get("project_setup_baseline_run_id")
            != str(fix.original_id)
            or run.configuration_snapshot.get("project_setup_baseline")
            != requirements.get("project_setup")
            or not requirements.get("project_setup")
        ):
            raise RunConflict(
                "Retained publication requires its original frozen Automatic checks."
            )
    if fix.original.source_snapshot != run.source_snapshot:
        raise RunConflict(SOURCE_CHANGED)
    has_delivery = run.evidence.filter(
        kind="native_intent", payload__kind="delivery"
    ).exists()
    require_request_authority(fix, run.item, project, document, publishing=has_delivery)


def require_replay_context(run, document):
    fix = replay_fix(run)
    _, original_repo = context_repository(fix.original)
    requirements = retained_requirements(fix.original)
    repo = document["repository"]
    if (
        run.context_reference
        or any(
            repo[field] != original_repo[field]
            for field in (
                "repository_id",
                "repository",
                "repository_url",
                "base_branch",
                "base_revision",
                "base_tree_sha",
                "branch",
            )
        )
        or document["source_digest"] != fix.binding["source_digest"]
        or document["validation_profile"]["profile_id"]
        != fix.original.configuration_snapshot["validation_profile"]
        or not all(
            criterion in document["acceptance_criteria"]
            for criterion in requirements["acceptance_criteria"]
        )
    ):
        raise RunConflict(
            "Replay context must preserve the original base, candidate and requirements."
        )


def require_replay_workspace(run, workspace, *, source_digest):
    binding = run.configuration_snapshot["retained_fix"]["binding"]
    if (
        workspace["base_revision"] != binding["base_sha"]
        or workspace["commit_sha"] != binding["head_sha"]
        or workspace["tree_sha"] != binding["tree_sha"]
        or source_digest != binding["source_digest"]
    ):
        raise RunConflict("Replay must preserve the exact retained candidate.")
