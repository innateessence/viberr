"""Run-scoped native protocol authorization and immutable receipt binding."""

from datetime import timedelta
from functools import wraps

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from credentials.redaction import redact_run_payload
from projects.models import Project
from viberr_runner import native_contract as contract
from viberr_runner.factory_contract import repair_limit, validate_review_report
from viberr_runner.factory_coverage import MAX_BATCHED_RUN_OPERATIONS
from viberr_runner.factory_delivery import factory_enabled
from viberr_runner.factory_routing import AGENT_ROLES
from viberr_runner.factory_visual import require_workspace_platform_verification
from viberr_runner.platform_verification import PLATFORM_VERIFICATION_VERSION
from viberr_runner.policy import ExecutionPolicy
from work_queue.models import QueueItem
from work_queue.services import (
    automatic_attempt,
    check_competing_work,
    issue_work_wait_reason,
    native_delivery_exists,
    normalized_issue_revision,
    reset_retry_item,
    source_wait_reason,
)

from .automatic_recovery import (
    LEGACY_AUTOMATIC_HOLD,
    PROJECT_SETUP_RECIPE,
    PROJECT_SETUP_UNQUALIFIED,
    current_worker_health,
    project_setup_claim,
    validate_project_setup_blocker_binding,
)
from .configuration import (
    authorize_project_access,
    configuration_for_run,
    factory_preflight_approved,
    private_fix_errors,
    project_fork,
)
from .factory_native import intake_only
from .models import Run
from .project_setup_authority import (
    bind_project_verification,
    project_builder_result,
    validate_project_dispatch,
)
from .services import (
    RunConflict,
    is_analysis_run,
    is_review_run,
    is_triage_run,
    lock_controller,
    owned_run,
    verify_active,
)
from .settings_models import RunnerSettings
from .task_routes import route


def checked(operation):
    @wraps(operation)
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (
            contract.NativeContractError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
        ) as exc:
            raise ValidationError(
                {"native": str(exc) or "Native metadata is invalid."}
            ) from None

    return call


def registered(run):
    return run.evidence.filter(kind="native_intent").exists()


def prior_delivery(item):
    return native_delivery_exists(item)


def known_delivery_url(run):
    for entry in run.evidence.filter(kind="native_delivery").order_by("-pk"):
        if entry.payload["pull_request"]:
            return entry.payload["pull_request"]["url"]
    return ""


def complete_retry(run):
    if automatic_attempt(run.configuration_snapshot):
        run.wait_reason = (
            "Automatic retry requires the original verified setup and a qualified capability change."
            if project_setup_claim(run.configuration_snapshot)
            else LEGACY_AUTOMATIC_HOLD
        )
        run.item.error_summary = run.wait_reason
        run.item.save(update_fields=["error_summary"])
        run.save(update_fields=["wait_reason", "updated_at"])
        return
    if prior_delivery(run.item):
        run.wait_reason = "Prior native delivery requires reconciliation before retry."
        run.item.error_summary = run.wait_reason
        run.item.save(update_fields=["error_summary"])
        run.save(update_fields=["wait_reason", "updated_at"])
        return
    reset_retry_item(run.item)


def native_policy(run):
    if run.configuration_snapshot.get("execution_kind") != "native":
        raise RunConflict("This run does not use native execution.")
    policy = ExecutionPolicy.from_data(run.configuration_snapshot["execution_policy"])
    if policy.delivery_mode != "pull_request":
        raise RunConflict("Human pull request review and merge are required.")
    if policy.digest != run.configuration_snapshot.get("policy_digest"):
        raise RunConflict("Native policy snapshot is invalid.")
    return policy


def selected_account(run, stage="implementation"):
    effective = run.configuration_snapshot["effective"]
    backend, model, reference = route(effective, stage)
    metadata = next(
        (
            entry
            for entry in run.configuration_snapshot["credential_references"]
            if entry["id"] == reference
        ),
        None,
    )
    if metadata is None:
        raise RunConflict("Native account metadata is missing.")
    return {
        "backend": backend,
        "credential_id": reference,
        "credential_version": metadata["secret_version"],
        "model": model,
    }


def lock_scope(
    run, claim_token, *, reporting=False, require_configuration=True, allow_triage=False
):
    if run.item_id is None:
        raise RunConflict("Run no longer owns active work.")
    analysis = is_analysis_run(run)
    document = None
    if analysis or allow_triage or not require_configuration:
        RunnerSettings.objects.get_or_create(pk=1)
        RunnerSettings.objects.select_for_update().get(pk=1)
    else:
        document = configuration_for_run(run)
    project_ids = {
        run.item.project_id,
        run.configuration_snapshot.get("project_id", run.item.project_id),
    }
    repository_ids = {
        run.item.project.github_repository_id,
        run.configuration_snapshot.get("source_policy", {}).get("repository_id"),
    } - {None}
    project_ids.update(
        Project.objects.filter(github_repository_id__in=repository_ids).values_list(
            "pk", flat=True
        )
    )
    projects = {
        entry.pk: entry
        for entry in Project.objects.select_for_update()
        .filter(pk__in=project_ids)
        .order_by("pk")
    }
    item = QueueItem.all_objects.select_for_update().get(pk=run.item_id)
    current = Run.objects.select_for_update().get(pk=run.pk)
    if item.deleted_at or item.project_id not in projects:
        raise RunConflict("Project changed during native authorization.")
    item.project = projects[item.project_id]
    current.item = item
    verify_active(
        current, claim_token, allow_cancellation=reporting, allow_triage=allow_triage
    )
    native_policy(current)
    if document is None and require_configuration:
        document = configuration_for_run(current)
    return current, document


def validate_claimed_fork(run, fork):
    selection = run.configuration_snapshot.get("fork")
    if selection is None and fork is None:
        return
    if (
        selection is None
        or fork is None
        or fork["repository"].lower() != selection["repository"].lower()
        or (
            (selection["repository_id"], selection["owner_id"]) != (None, None)
            and any(
                fork[key] != selection[key] for key in ("repository_id", "owner_id")
            )
        )
    ):
        raise RunConflict("Native context differs from the claimed GitHub fork.")


def authorize_fork(run, document=None):
    if run.configuration_snapshot.get("execution_kind") != "native":
        return
    if run.configuration_snapshot.get("fix_intent") == "private":
        if run.configuration_snapshot.get("fork") or run.configuration_snapshot.get(
            "followup"
        ):
            raise RunConflict("Private fixes require an upstream checkout.")
        return
    project = run.item.project
    if document is not None and any(
        entry["project_id"] == project.pk
        and any(error["code"] == "invalid_fork" for error in entry["errors"])
        for entry in document["projects"]
    ):
        raise RunConflict("The current GitHub fork or its identity is invalid.")
    try:
        current = project_fork(project)
    except ValidationError:
        raise RunConflict(
            "The current GitHub fork or its identity is invalid."
        ) from None
    if (
        run.configuration_snapshot.get("project_id", project.pk) != project.pk
        or run.configuration_snapshot.get("fork_authority_version", 0)
        != project.github_fork_authority_version
    ):
        raise RunConflict(
            "Publication project or GitHub fork changed; retry explicitly."
        )
    selection = run.configuration_snapshot.get("fork")
    if selection is not None and run.context_reference:
        fork = latest_context(run).document["repository"].get("fork")
        # The first verified context binds IDs while leaving the claim snapshot immutable.
        selection = {**fork, "repository": selection["repository"]}
    if current != selection:
        raise RunConflict(
            "GitHub fork selection or identity changed; retry explicitly."
        )


def pin_verified_fork(project, fork):
    if fork is None or project.github_fork_repository_id is not None:
        return
    # The caller holds the project lock and has verified the selected fork.
    project.github_fork_repository_id = fork["repository_id"]
    project.github_fork_owner_id = fork["owner_id"]
    Project.objects.filter(pk=project.pk).update(
        github_fork_repository_id=project.github_fork_repository_id,
        github_fork_owner_id=project.github_fork_owner_id,
    )


def authorize_factory_models(snapshot, project):
    frozen_enabled = factory_enabled(snapshot)
    current = project["effective"].get("factory")
    current_enabled = isinstance(current, dict) and current.get("enabled") is True
    if frozen_enabled != current_enabled:
        raise RunConflict("Factory enablement changed; retry explicitly.")
    if not frozen_enabled:
        return
    if not project["route_approved"]["review"]:
        raise RunConflict(
            "Required fix review account is unavailable; confirm project access."
        )
    if (
        private_fix_errors(project)
        if snapshot.get("fix_intent") == "private"
        else project["errors"]
    ):
        raise RunConflict("Current factory configuration is unavailable.")
    frozen_roles = snapshot["effective"]["factory"].get("roles", {})
    current_roles = current.get("roles", {})
    if any(
        frozen_roles.get(role, {}).get("model")
        != current_roles.get(role, {}).get("model")
        for role in AGENT_ROLES
    ):
        raise RunConflict("Factory role model selection changed; retry explicitly.")
    effective = snapshot["effective"]
    current_review = route(project["effective"], "review")
    if snapshot.get("fix_review_routing") is True:
        if current_review != route(effective, "review"):
            raise RunConflict(
                "Factory review account or default model changed; retry explicitly."
            )
    else:
        review_backend, _, review_reference = current_review
        implementation_backend, _, implementation_reference = route(
            effective, "implementation"
        )
        if (review_backend, review_reference) != (
            implementation_backend,
            implementation_reference,
        ):
            raise RunConflict(
                "Legacy factory review requires its original fixes connection."
            )


def authorize(run, document=None):
    from .retained_selection import authorize_replay

    if is_review_run(run):
        raise RunConflict("Private reviews cannot start coding or publication.")
    if is_analysis_run(run):
        raise RunConflict("Private analysis cannot start coding or publication.")
    if is_triage_run(run):
        raise RunConflict("Private triage cannot start coding or publication.")
    policy = native_policy(run)
    snapshot = run.configuration_snapshot
    if automatic_attempt(snapshot):
        if not project_setup_claim(snapshot):
            raise RunConflict(LEGACY_AUTOMATIC_HOLD)
        # Workers are sampled between claims. An active run binds each dispatch to its qualified worker.
        health = current_worker_health(run.runner)
        if health is not None and (
            health.get("worker_qualification") != "qualified"
            or health.get(PROJECT_SETUP_RECIPE) != snapshot[PROJECT_SETUP_RECIPE]
        ):
            raise RunConflict(PROJECT_SETUP_UNQUALIFIED)
    document = document or configuration_for_run(run)
    if run.configuration_snapshot.get("runner_configuration_id", 1) != document.get(
        "runner_configuration_id", 1
    ):
        raise RunConflict("Runner configuration assignment changed; retry explicitly.")
    controls = document["global"]
    if not controls["enabled"] or controls["paused"]:
        raise RunConflict("Native execution is disabled or paused.")
    project = authorize_project_access(run, document, "native")
    authorize_replay(run, document, project)
    private = run.configuration_snapshot.get("fix_intent") == "private"
    if (
        private
        and project_setup_claim(snapshot)
        and not factory_enabled(snapshot)
        and project.get("require_independent_review") is not False
    ):
        raise RunConflict(
            "The project now requires independent review for private fixes."
        )
    errors = private_fix_errors(project) if private else project["errors"]
    if errors:
        raise RunConflict("Native project configuration is unavailable.")
    if (
        project["project_id"] != run.configuration_snapshot["project_id"]
        or project["policy_digest"] != policy.digest
    ):
        raise RunConflict(
            "Native project or execution policy changed; retry explicitly."
        )
    authorize_fork(run)
    effective = run.configuration_snapshot["effective"]
    current = project["effective"]
    keys = [
        "implementation_backend",
        "implementation_model",
        "implementation_credential_id",
        "issue_credential_id",
    ]
    if not private:
        keys.append("repository_credential_id")
    for key in keys:
        if current.get(key) != effective.get(key):
            raise RunConflict(
                "Native account or credential selection changed; retry explicitly."
            )
    authorize_factory_models(run.configuration_snapshot, project)
    versions = {entry["id"]: entry for entry in document["credentials"]}
    required = {
        effective[key]
        for key in keys
        if key.endswith("_credential_id") and effective[key]
    }
    if run.configuration_snapshot.get("fix_review_routing") is True:
        if not factory_preflight_approved(run.runner_id, effective):
            raise RunConflict(
                "A required factory connection lost runner preflight approval."
            )
        required.add(effective["review_credential_id"])
    pinned = {
        entry["id"]: entry
        for entry in run.configuration_snapshot["credential_references"]
    }
    for reference in required:
        entry = pinned.get(reference)
        actual = versions.get(reference)
        if (
            not entry
            or not actual
            or actual.get("revoked_at")
            or actual["secret_version"] != entry["secret_version"]
        ):
            raise RunConflict(
                "Native selected credential changed or was revoked; retry explicitly."
            )
    followup = run.configuration_snapshot.get("followup")
    if followup:
        from .followup_services import authorize_followup

        authorize_followup(
            run.item,
            followup,
            run=run,
            configuration={**project, "credential_references": document["credentials"]},
        )
    reason = source_wait_reason(run.item, run=run)
    if reason:
        raise RunConflict(reason)
    frozen = run.source_snapshot
    actual = (
        run.item.source_metadata
        if run.item.source == "github"
        else {"title": run.item.title, "body": run.item.instructions}
    )
    original = frozen.get("metadata", {}) if run.item.source == "github" else frozen
    if actual.get("title") != original.get("title", frozen.get("title")) or actual.get(
        "body", ""
    ) != original.get("body", frozen.get("body", "")):
        raise RunConflict("Issue instructions changed; retry explicitly.")
    if (
        not registered(run)
        and not followup
        and run.item.source == "github"
        and (
            run.item.issue_revision != frozen.get("revision")
            or "comments" not in frozen
        )
    ):
        raise RunConflict(
            "Refresh the strict complete source before initial native dispatch."
        )
    return policy


@transaction.atomic
@checked
def update_status(*, runner, run_id, claim_token, data):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    triage = is_triage_run(run)
    verify_active(run, claim_token, allow_cancellation=True, allow_triage=triage)
    native_policy(run)
    value = contract.status_document(**data)
    role = value.pop("factory_role", "")
    if role:
        snapshot = run.configuration_snapshot
        factory = snapshot.get("effective", {}).get("factory", {})
        if (
            is_review_run(run)
            or is_analysis_run(run)
            or triage
            or role not in factory.get("roles", {})
            or (
                factory.get("enabled") is not True
                and (
                    role != "intake"
                    or snapshot.get("issue_intake_required") is not True
                )
            )
        ):
            raise RunConflict("Native status role is unavailable for this attempt.")
    if (is_review_run(run) or triage) and (
        value["stage"] not in {"claimed", "review", "waiting"}
        or value["repair_count"] != 0
        or value["validation_status"] != "not_started"
    ):
        raise RunConflict(
            "Read-only reviewer operations cannot enter coding stages or count repair attempts."
        )
    if is_analysis_run(run):
        from .analysis_evidence import validate_status

        validate_status(run, value)
    value = redact_run_payload(run, value)
    if role:
        value["factory_role"] = role
    contract.status_document(**value)
    previous = run.native_status
    if previous.get("sequence", 0) > value["sequence"]:
        return run
    if previous.get("sequence") == value["sequence"]:
        if previous != value:
            raise RunConflict(
                "Native status sequence already contains different content."
            )
        return run
    if value["repair_count"] < previous.get("repair_count", 0) or value[
        "repair_count"
    ] > repair_limit(run.configuration_snapshot, native_policy(run).repair_limit):
        raise RunConflict("Native repair accounting cannot reset or exceed the policy.")
    if run.configuration_snapshot.get("followup") and value["repair_count"]:
        raise RunConflict("Publication follow-up cannot start a local repair attempt.")
    run.native_status = value
    run.heartbeat_at = timezone.now()
    run.stage = value["stage"]
    run.wait_reason = value["wait_reason"]
    run.save(
        update_fields=[
            "native_status",
            "heartbeat_at",
            "stage",
            "wait_reason",
            "updated_at",
        ]
    )
    return run


def saved(run, operation_id, kind):
    entry = run.evidence.filter(operation_id=operation_id, kind=kind).first()
    if entry is None:
        raise RunConflict("Native metadata does not reference an owned saved fact.")
    return entry


def context(run, context_id, context_digest):
    entry = run.contexts.filter(pk=context_id, digest=context_digest).first()
    if entry is None:
        raise RunConflict("Native context is not an owned immutable version.")
    if (
        project_setup_claim(run.configuration_snapshot)
        and contract.digest(entry.document) != entry.digest
    ):
        raise RunConflict(
            "Automatic context differs from its immutable qualified binding."
        )
    contract.validate_context(entry.document)
    validate_claimed_fork(run, entry.document["repository"].get("fork"))
    return entry


def latest_context(run):
    entry = run.contexts.filter(pk=run.context_reference).first()
    if entry is None:
        raise RunConflict("Save a native context before execution.")
    contract.validate_context(entry.document)
    validate_claimed_fork(run, entry.document["repository"].get("fork"))
    return entry


def check_workspace(run, value, ctx, *, current_namespace=False):
    contract.validate_workspace(value)
    source = ctx.document["repository"]
    expected = {
        "repository_id": source["repository_id"],
        "branch": source["branch"],
        "base_branch": source["base_branch"],
    }
    if any(value[key] != entry for key, entry in expected.items()):
        raise RunConflict("Native workspace differs from the claimed repository/base.")
    if value.get("fork") != source.get("fork"):
        raise RunConflict("Native workspace differs from its inspected GitHub fork.")
    if value["base_revision"] != source["base_revision"]:
        raise RunConflict("Native workspace differs from its frozen base revision.")
    if current_namespace:
        current = run.item.project
        expected_name = current.repository_url.removeprefix(
            "https://github.com/"
        ).removesuffix(".git")
        if (
            current.github_repository_id != value["repository_id"]
            or value["repository"] != expected_name
        ):
            raise RunConflict(
                "Resolve the current canonical repository by stable ID before publication."
            )


@checked
def validate_context_binding(run, value, base_commit, resolved_base_branch):
    from .retained_selection import is_replay, require_replay_context

    document = contract.validate_context(value)
    native_policy(run)
    if document["run_id"] != str(run.pk) or document["source"] != run.source_snapshot:
        raise RunConflict("Native context must preserve this run's immutable source.")
    if document["policy_digest"] != run.configuration_snapshot[
        "policy_digest"
    ] or document["account"] != selected_account(run):
        raise RunConflict("Native context differs from the frozen policy/account.")
    selected = document["repository"]
    if is_replay(run):
        require_replay_context(run, document)
    fork = selected.get("fork")
    validate_claimed_fork(run, fork)
    if run.context_reference and fork is not None:
        previous_fork = latest_context(run).document["repository"].get("fork")
        if fork != previous_fork:
            raise RunConflict(
                "Native context cannot replace its inspected GitHub fork."
            )
    if (
        selected["base_revision"] != base_commit
        or selected["base_branch"] != resolved_base_branch
        or selected["branch"] != run.item.branch_name
    ):
        raise RunConflict("Native context differs from the inspected checkout.")
    if (
        not run.item.project.github_repository_id
        or selected["repository_id"] != run.item.project.github_repository_id
    ):
        raise RunConflict(
            "Observe and bind the stable repository before saving context."
        )
    if selected["repository_url"] != run.item.project.repository_url:
        raise RunConflict(
            "Resolve the current canonical repository before saving context."
        )
    if document["source"].get("repository_id") != selected["repository_id"]:
        raise RunConflict(
            "Native source does not contain the verified repository identity."
        )
    if run.item.base_branch and resolved_base_branch != run.item.base_branch:
        raise RunConflict("Native context changed the frozen base branch.")
    followup = run.configuration_snapshot.get("followup")
    if followup:
        pinned = followup["workspace"]
        if (
            base_commit != pinned["base_revision"]
            or selected["base_tree_sha"] != pinned["tree_sha"]
            or selected["branch"] != pinned["branch"]
            or selected["base_branch"] != pinned["base_branch"]
            or selected["repository_id"] != pinned["repository_id"]
            or selected["repository_url"]
            != f"https://github.com/{pinned['repository']}.git"
            or fork != pinned.get("fork")
            or registered(run)
        ):
            raise RunConflict(
                "Follow-up context must preserve its pinned publication and tested tree."
            )
    policy = native_policy(run)
    if document["validation_profile"]["profile_id"] != policy.validation_profile:
        raise RunConflict("Native context selected a different validation recipe.")
    if project_setup_claim(run.configuration_snapshot) and (
        document["validation_profile"]["version"] != 2
        or document["validation_profile"]["profile_digest"]
        != run.configuration_snapshot[PROJECT_SETUP_RECIPE]
    ):
        raise RunConflict("Automatic context differs from its claimed worker recipe.")
    full_factory = factory_enabled(run.configuration_snapshot)
    required_intake = intake_only(run)
    if full_factory or required_intake:
        from .factory_native import context_binding

        context_binding(run, document)
    elif "factory" in document:
        raise RunConflict("Disabled factory execution cannot register role profiles.")
    has_dispatch = registered(run)
    if "factory_generation" in document and not (full_factory and has_dispatch):
        raise RunConflict(
            "Only a dispatched factory context can claim a prior generation."
        )
    if has_dispatch:
        if required_intake:
            raise RunConflict("A dispatched issue intake context is immutable.")
        require_termination(run)
        previous = latest_context(run)
        immutable = ["source", "policy_digest", "account", "validation_profile"]
        if project_setup_claim(run.configuration_snapshot):
            immutable.extend(("runtime_binding_digest", "factory"))
        for key in immutable:
            if previous.document[key] != document[key]:
                raise RunConflict(
                    "An active native attempt cannot rewrite frozen instructions/policy."
                )
        if full_factory:
            from .factory_native import generation_binding

            generation_binding(run, document, previous)
    if not run.item.base_branch:
        QueueItem.objects.filter(pk=run.item_id, base_branch="").update(
            base_branch=resolved_base_branch
        )
        run.item.base_branch = resolved_base_branch
    return document


@checked
def validate_plan_binding(run, value, ctx):
    document = contract.validate_plan(value)
    if (
        document["context_id"] != str(ctx.pk)
        or document["context_digest"] != ctx.digest
    ):
        raise RunConflict("Native plan must reference the current immutable context.")
    if factory_enabled(run.configuration_snapshot):
        from .factory_native import plan_binding

        plan_binding(run, document, ctx)
    elif "factory_specification_id" in document:
        raise RunConflict(
            "Ordinary native context cannot claim a factory specification."
        )
    elif intake_only(run):
        from .factory_native import intake_plan_binding

        intake_plan_binding(run, document, ctx)
    elif document["acceptance_criteria"] != ctx.document["acceptance_criteria"]:
        raise RunConflict("Native plan must retain the frozen acceptance criteria.")
    return document


def all_intents(run):
    return list(run.evidence.filter(kind="native_intent"))


def setup_corrections(run):
    return [
        entry.payload["data"]["factory"]["setup_correction"]
        for entry in run.evidence.filter(
            kind="native_intent", payload__data__factory__setup_correction__isnull=False
        )
    ]


def require_unused_operations(run, value):
    intents = all_intents(run)
    existing = {
        operation
        for entry in intents
        for operation in contract.intent_operations(entry.payload)
    }
    proposed = set(contract.intent_operations(value))
    if proposed & existing:
        raise RunConflict("Native operation identity was already registered.")
    if len(existing | proposed) > MAX_BATCHED_RUN_OPERATIONS and any(
        "review_stage" in intent["data"].get("factory", {})
        for intent in [value, *(entry.payload for entry in intents)]
    ):
        raise RunConflict(
            "Batched review exhausted the run's termination evidence capacity."
        )


def resolved(run):
    operations, publications = set(), set()
    operations.update(
        correction["operation_id"] for correction in setup_corrections(run)
    )
    for entry in run.evidence.filter(kind="native_agent"):
        operations.add(entry.payload["receipt"]["operation_id"])
    for entry in run.evidence.filter(kind="native_validation"):
        operations.update(
            check["receipt"]["operation_id"] for check in entry.payload["checks"]
        )
    for entry in run.evidence.filter(kind="native_intent"):
        if (
            entry.payload["kind"] == "validation"
            and entry.payload["data"]["provenance"]
        ):
            operations.add(entry.payload["data"]["provenance"]["build_id"])
    for entry in run.evidence.filter(kind="native_delivery"):
        for identity in entry.payload["intent_ids"]:
            intent = saved(run, identity, "native_intent").payload
            if (
                intent["data"]["stage"] == "push"
                or entry.payload["pull_request"] is not None
            ):
                publications.add(identity)
    for entry in run.evidence.filter(kind="native_termination"):
        operations.update(
            value["operation_id"] for value in entry.payload["operations"]
        )
        publications.update(
            value["intent_id"] for value in entry.payload["publications"]
        )
    return operations, publications


def require_prior_terminal(run, *, ready_build=None):
    operations, publications = resolved(run)
    if ready_build:
        operations.add(ready_build)
    for entry in all_intents(run):
        if entry.payload["kind"] == "delivery":
            if str(entry.operation_id) not in publications:
                raise RunConflict("Prior publication outcome remains ambiguous.")
        elif not set(contract.intent_operations(entry.payload)) <= operations:
            raise RunConflict("Prior native operation remains active or uncertain.")


def deadline_and_limits(run, manifest, ceiling, *, stage):
    policy = native_policy(run)
    desired = {
        "cpu": policy.cpu_limit,
        "memory_mb": policy.memory_mb,
        "pids": policy.pids_limit,
        "workspace_mb": policy.workspace_mb,
    }
    expected = {key: min(value, ceiling[key]) for key, value in desired.items()}
    if manifest["limits"] != expected:
        raise RunConflict(
            "Native manifest must enforce the frozen policy resource limits."
        )
    end = contract.timestamp(manifest["deadline"])
    maximum = run.created_at + timedelta(
        seconds=run.configuration_snapshot["global"]["task_timeout_seconds"]
    )
    allowance = run.configuration_snapshot["global"][f"{stage}_timeout_seconds"]
    maximum = min(maximum, timezone.now() + timedelta(seconds=allowance))
    if end > maximum or end <= timezone.now():
        raise RunConflict(
            "Native manifest exceeds or exhausted the frozen task/stage deadline."
        )
    prior = []
    for entry in all_intents(run):
        kind = entry.payload["kind"]
        data = entry.payload["data"]
        if (
            stage == "implementation"
            and kind == "agent"
            and "setup_correction" not in data.get("factory", {})
        ):
            prior.append(contract.timestamp(data["session"]["manifest"]["deadline"]))
        if stage == "validation" and kind == "validation":
            prior.append(
                contract.timestamp(data["operations"][0]["manifest"]["deadline"])
            )
    if prior and end > min(prior):
        raise RunConflict("Native repairs cannot extend the original stage deadline.")


def workspace_fact(run, operation_id, ctx):
    from .publication_services import workspace_entry

    entry = workspace_entry(run, operation_id)
    value = entry.payload
    if value["context_id"] != str(ctx.pk) or value["context_digest"] != ctx.digest:
        raise RunConflict("Native workspace belongs to a different context.")
    check_workspace(run, value["workspace"], ctx)
    return entry


def validate_publication_workspace(run, data, ctx, workspace):
    from .factory_delivery import validate_factory_workspace
    from .retained_selection import is_replay, require_replay_workspace

    if contract.workspace_identity(data["workspace"]) != contract.workspace_identity(
        workspace["workspace"]
    ):
        raise RunConflict("Native publication differs from its inspected commit.")
    check_workspace(run, data["workspace"], ctx, current_namespace=True)
    if is_replay(run):
        require_replay_workspace(
            run, data["workspace"], source_digest=workspace["source_digest"]
        )
    validate_followup_push(run, data)
    if (
        workspace["workspace"]["tree_sha"]
        == ctx.document["repository"]["base_tree_sha"]
    ):
        raise RunConflict("No-change native work cannot publish an empty commit.")
    passing_workspace_validation(run, ctx, data["workspace_id"], workspace)
    validate_factory_workspace(run, data["workspace"], ctx)


def validate_followup_push(run, data):
    followup = run.configuration_snapshot.get("followup")
    if not followup:
        return
    pinned = followup["workspace"]
    current = data["workspace"]
    if (
        data["stage"] != "push"
        or any(
            current[key] != pinned[key]
            for key in (
                "repository_id",
                "repository",
                "branch",
                "base_branch",
                "base_revision",
            )
        )
        or current.get("fork") != pinned.get("fork")
        or current["tree_sha"] == pinned["tree_sha"]
        or current["commit_sha"] == pinned["commit_sha"]
    ):
        raise RunConflict(
            "Follow-up publication requires one new tested commit on the original pull request branch."
        )


def passing_workspace_validation(run, ctx, workspace_id, workspace):
    passed = run.evidence.filter(kind="native_validation").last()
    if (
        passed is None
        or passed.payload["state"] != "passed"
        or not contract.independent_validation(passed.payload)
        or passed.payload["tree_sha"] != workspace["workspace"]["tree_sha"]
        or passed.payload["source_digest"] != workspace["source_digest"]
    ):
        raise RunConflict("Independent validation must pass before publication.")
    intent = saved(run, passed.payload["intent_id"], "native_intent").payload
    if (
        intent["kind"] != "validation"
        or intent["context_id"] != str(ctx.pk)
        or intent["context_digest"] != ctx.digest
        or intent["data"]["workspace_id"] != workspace_id
        or intent["attempt"] != workspace["attempt"]
    ):
        raise RunConflict(
            "Passing validation differs from the inspected workspace/context."
        )
    validation_profile_binding(run, passed.payload, workspace, ctx)
    if contract.profile_from_reference(ctx.document["validation_profile"]).is_automatic:
        if passed.payload.get("purpose") != "independent":
            raise RunConflict("Independent Automatic validation must pass.")
        latest = run.evidence.filter(kind="native_workspace").last()
        if latest is None or str(latest.operation_id) != workspace_id:
            raise RunConflict(
                "Automatic validation must pass for the current candidate."
            )
        contract.validate_intent(intent)
        contract.validate_native_artifact("native_validation", passed.payload)
        validate_validation_binding(run, passed.payload)
        if project_setup_claim(run.configuration_snapshot):
            project_builder_result(
                run, intent, operation_id=passed.payload["intent_id"]
            )
    return passed.payload


@checked
def pending_publication(run, operation_id):
    require_publication_intent(run)
    authorize_fork(run)
    intent = saved(run, operation_id, "native_intent").payload
    if intent["kind"] != "delivery" or str(operation_id) in resolved(run)[1]:
        raise RunConflict(
            "Publication refresh requires an unresolved owned delivery intent."
        )
    ctx = context(run, intent["context_id"], intent["context_digest"])
    if str(ctx.pk) != run.context_reference:
        raise RunConflict("Native publication requires the current context.")
    data = intent["data"]
    workspace = workspace_fact(run, data["workspace_id"], ctx).payload
    validate_publication_workspace(run, data, ctx, workspace)
    return data


def require_publication_intent(run):
    if is_triage_run(run):
        raise RunConflict("Private triage cannot publish or reconcile publication.")
    if run.configuration_snapshot.get("fix_intent") == "private":
        raise RunConflict("Private fixes cannot publish or reconcile publication.")


def authorize_delivery(run, data):
    from .publication_services import enforce_publication_capacity, owned_pull_number

    if run.item.source == QueueItem.Source.GITHUB:
        revisions = {run.source_snapshot.get("revision")}
        if run.configuration_snapshot.get("followup"):
            revisions.add(normalized_issue_revision(run.source_snapshot))
        if run.item.issue_revision not in revisions:
            raise RunConflict("Issue source changed after claim; retry explicitly.")
        owned_pull = owned_pull_number(run, data)
        reason = issue_work_wait_reason(run.item, owned_pull=owned_pull)
        if reason:
            raise RunConflict(reason)
    enforce_publication_capacity(run, data)


def authorize_pending_repository_grant(run, claim_token):
    if run.configuration_snapshot.get("execution_kind") != "native":
        return
    require_publication_intent(run)
    followup = run.configuration_snapshot.get("followup")
    factory = factory_enabled(run.configuration_snapshot)
    if automatic_attempt(run.configuration_snapshot):
        if not project_setup_claim(run.configuration_snapshot):
            raise RunConflict(LEGACY_AUTOMATIC_HOLD)
        if not factory:
            raise RunConflict(
                "Automatic publication requires configured independent factory review."
            )
    intents = list(run.evidence.filter(kind="native_intent", payload__kind="delivery"))
    if not intents and not (followup or factory):
        return
    _, terminal = resolved(run)
    pending = next(
        (entry for entry in intents if str(entry.operation_id) not in terminal), None
    )
    if pending is not None or followup or factory:
        run, document = lock_scope(run, claim_token)
        authorize(run, document)
    if pending is None and followup and run.item.source == QueueItem.Source.GITHUB:
        reason = issue_work_wait_reason(run.item, owned_pull=followup["pull_number"])
        if reason:
            raise RunConflict(reason)
    if pending is not None:
        data = pending_publication(run, pending.operation_id)
        project = run.item.project
        source = run.configuration_snapshot.get("source_policy", {})
        frozen_owner = run.source_snapshot.get("repository_owner_id") or source.get(
            "owner_id"
        )
        frozen_default = run.source_snapshot.get(
            "repository_default_branch"
        ) or source.get("default_branch")
        if (frozen_owner and project.github_owner_id != frozen_owner) or (
            frozen_default and project.github_default_branch != frozen_default
        ):
            raise RunConflict("Repository authority changed before publication.")
        authorize_delivery(run, data)


def failed_local_validation(run, workspace_id, attempt):
    intent = run.evidence.filter(
        kind="native_intent",
        payload__kind="validation",
        payload__attempt=attempt,
        payload__data__workspace_id=workspace_id,
    ).last()
    if intent is None:
        return False
    result = run.evidence.filter(
        kind="native_validation", payload__intent_id=str(intent.operation_id)
    ).last()
    return result is not None and result.payload["state"] == "failed"


def validation_profile_binding(run, value, workspace, ctx):
    if workspace.get("missing_automatic_inputs"):
        raise RunConflict("Restore the missing verification inputs before validation.")
    selected = contract.profile_from_reference(value["profile"])
    parent = contract.profile_from_reference(ctx.document["validation_profile"])
    if (
        selected.profile_id != parent.profile_id
        or parent.profile_id != native_policy(run).validation_profile
    ):
        raise RunConflict("Validation must use the recipe frozen for this run.")
    if selected.dependency_digest != workspace["requirements_digest"]:
        raise RunConflict(
            "Validation image does not bind the committed candidate requirements."
        )
    proof = value.get("provenance")
    project_setup = project_setup_claim(run.configuration_snapshot)
    if not project_setup and any(
        key in value for key in ("project_setup", "project_verification")
    ):
        raise RunConflict("Project verification requires a versioned Automatic claim.")
    if parent.is_automatic:
        if selected.digest != parent.digest or proof is not None:
            raise RunConflict(
                "Automatic validation must use the frozen worker profiles."
            )
        if project_setup:
            if parent.digest != run.configuration_snapshot[PROJECT_SETUP_RECIPE]:
                raise RunConflict(
                    "Project verification differs from the claimed worker recipe."
                )
            bind_project_verification(run, value, workspace, ctx)
        else:
            validate_automatic_binding(run, value, workspace, ctx)
        return None
    if project_setup:
        raise RunConflict("Automatic project setup cannot use fixed recipe validation.")
    try:
        require_workspace_platform_verification(workspace, None)
    except ValueError as exc:
        raise RunConflict(str(exc)) from None
    if selected.digest == parent.digest:
        if proof is not None:
            raise RunConflict(
                "The configured validation image cannot claim a derived build."
            )
        return None
    if not parent.requires_dependencies:
        raise RunConflict("This validation recipe cannot use a derived build.")
    from viberr_executor.validation_profile import validate_dependency_provenance

    validate_dependency_provenance(proof, selected, parent=parent, run_id=str(run.pk))
    build = next(
        (
            entry
            for entry in all_intents(run)
            if entry.payload["kind"] == "dependency"
            and entry.payload["data"]["build_id"] == proof["build_id"]
        ),
        None,
    )
    if build is None:
        raise RunConflict(
            "Derived validation lacks a registered owned dependency build."
        )
    source = workspace_fact(run, build.payload["data"]["workspace_id"], ctx).payload
    if (
        proof["source_digest"] != source["source_digest"]
        or source["requirements_digest"] != workspace["requirements_digest"]
        or proof["parent_runtime_binding"] != ctx.document["runtime_binding_digest"]
    ):
        raise RunConflict(
            "Derived validation provenance differs from its owned source/runtime."
        )
    return proof["build_id"]


def validate_automatic_binding(run, value, workspace, ctx):
    from viberr_runner.automatic import baseline_digest
    from viberr_runner.native_automatic import automatic_binding

    from .factory_native import automatic_baseline

    candidate = workspace["workspace"]
    binding = automatic_binding(value.get("automatic"), candidate["tree_sha"])
    proposal = automatic_baseline(run, ctx)
    try:
        require_workspace_platform_verification(workspace, proposal)
    except ValueError as exc:
        raise RunConflict(str(exc)) from None
    expected = {
        "commit_sha": candidate["commit_sha"],
        "baseline_digest": baseline_digest(proposal),
        "checks_digest": contract.digest(proposal["checks"]),
        "input_paths_digest": contract.digest(
            sorted(entry["path"] for entry in proposal["inputs"])
        ),
    }
    if (
        any(binding[key] != entry for key, entry in expected.items())
        or binding["execution_identity"]["binding_digest"]
        != ctx.document["runtime_binding_digest"]
    ):
        raise RunConflict(
            "Automatic validation differs from its accepted baseline, committed candidate or worker."
        )
    report = value.get("automatic_checks")
    if report is None:
        return
    checks = report["checks"]
    required = proposal["checks"]
    if len(checks) > len(required) or (
        report["state"] == "passed" and len(checks) != len(required)
    ):
        raise RunConflict("Automatic evidence must cover the accepted baseline checks.")
    for actual, expected_check in zip(checks, required):
        if any(actual[key] != expected_check[key] for key in ("cwd", "argv")):
            raise RunConflict("Automatic evidence changed an accepted command.")
        outputs, expected_outputs = actual["evidence"], expected_check["evidence"]
        if len(outputs) > len(expected_outputs) or (
            actual["state"] == "passed" and len(outputs) != len(expected_outputs)
        ):
            raise RunConflict(
                "Automatic evidence is missing an accepted command output."
            )
        for output, required_output in zip(outputs, expected_outputs):
            if any(
                output.get(key) != required_output.get(key)
                for key in ("kind", "path", "required_entries")
            ):
                raise RunConflict(
                    "Automatic evidence changed an accepted command output."
                )


def validate_intent_binding(run, value, operation_id=None):
    from .factory_delivery import validate_delivery_policy
    from .retained_selection import is_replay

    validate_delivery_policy(run, value)
    ctx = context(run, value["context_id"], value["context_digest"])
    if str(ctx.pk) != run.context_reference:
        raise RunConflict("Native dispatch requires the current context.")
    plan = (
        run.plans.filter(pk=run.plan_reference, context=ctx).first()
        if run.plan_reference
        else None
    )
    factory = value["data"].get("factory") if value["kind"] == "agent" else None
    before_plan = factory and factory.get("role") in {"intake", "specification"}
    if plan is None and not before_plan:
        raise RunConflict("Save a native plan artifact before dispatch.")
    if plan is not None:
        if intake_only(run):
            validate_plan_binding(run, plan.document, ctx)
        else:
            contract.validate_plan(plan.document)
    policy = authorize(run)
    if value["policy_digest"] != policy.digest or value["attempt"] + len(
        setup_corrections(run)
    ) > repair_limit(run.configuration_snapshot, policy.repair_limit):
        raise RunConflict("Native dispatch exceeds its frozen policy/repair limit.")
    kind, data = value["kind"], value["data"]
    project_setup = project_setup_claim(run.configuration_snapshot)
    if project_setup and kind == "dependency":
        raise RunConflict(
            "Automatic project setup cannot dispatch a fixed dependency recipe."
        )
    if is_replay(run) and value["attempt"] != 0:
        raise RunConflict(
            "Retained fix publication permits only the original candidate."
        )
    if kind == "delivery":
        require_publication_intent(run)
    followup = run.configuration_snapshot.get("followup")
    if followup and value["attempt"] != 0:
        raise RunConflict("A publication follow-up permits a single build attempt.")
    if kind == "agent" and check_competing_work(run):
        reason = issue_work_wait_reason(
            run.item, owned_pull=followup["pull_number"] if followup else None
        )
        if reason:
            raise RunConflict(reason)
    if kind == "agent" and (
        factory is not None or factory_enabled(run.configuration_snapshot)
    ):
        if factory is None:
            raise RunConflict("Factory dispatch requires a typed role intent.")
        from .factory_native import dispatch_binding

        dispatch_binding(run, value, ctx, policy)
        require_unused_operations(run, value)
        require_prior_terminal(run)
        return
    if kind not in {"agent", "validation", "dependency", "delivery"}:
        raise RunConflict("Unsupported native dispatch kind.")
    ready_build = None
    if kind == "agent":
        from viberr_executor.contracts import Limits
        from viberr_runner.native_sessions import NativeSession

        session = NativeSession.from_data(data["session"])
        if session.account != selected_account(run) or session.manifest[
            "run_id"
        ] != str(run.pk):
            raise RunConflict("Native session belongs to another run/account.")
        expected_profile = policy.runtime_profile
        if project_setup:
            from viberr_runner.native_conformance import validate_role_binding

            from .factory_native import context_binding

            context_binding(run, ctx.document)
            entry = ctx.document["factory"]["profiles"]["build"]
            validate_role_binding(
                entry,
                "build",
                runtime_binding_digest=ctx.document["runtime_binding_digest"],
                execution_identity=session.execution_identity,
            )
            expected_profile = entry["profile_id"]
            if (
                expected_profile != "automatic-build"
                or session.manifest["profile_digest"] != entry["profile_digest"]
                or session.image_digest != entry["qualification"]["image_digest"]
                or any(
                    entry["qualification"]["checks"].get(key) is not True
                    for key in (
                        "project_model_filesystem_v1",
                        f"project_model_{session.adapter}_v1",
                    )
                )
            ):
                raise RunConflict(
                    "Automatic build requires the frozen isolated builder role."
                )
        if (
            session.runtime_binding_digest != ctx.document["runtime_binding_digest"]
            or session.manifest["profile_id"] != expected_profile
        ):
            raise RunConflict(
                "Native session differs from its qualified runtime/profile."
            )
        reference = next(
            entry
            for entry in run.configuration_snapshot["credential_references"]
            if entry["id"] == session.account["credential_id"]
        )
        if session.auth_kind != reference["kind"] or not set(
            session.manifest["network_hosts"]
        ) <= set(policy.network_hosts):
            raise RunConflict(
                "Native session authentication/network differs from the policy."
            )
        prior = [
            entry.payload["attempt"]
            for entry in all_intents(run)
            if entry.payload["kind"] == "agent"
            and "factory" not in entry.payload["data"]
        ]
        expected_attempt = max(prior, default=-1) + 1
        if value["attempt"] != expected_attempt:
            raise RunConflict(
                "Native agent attempts cannot skip or repeat an invocation."
            )
        expected_source = ctx.document["source_digest"]
        if value["attempt"]:
            from .publication_services import latest_workspace

            previous_entry = workspace_fact(run, data["workspace_id"], ctx)
            previous = previous_entry.payload
            if previous_entry.pk != latest_workspace(run).pk:
                raise RunConflict(
                    "Native repair requires the latest inspected workspace."
                )
            if previous["attempt"] != value["attempt"] - 1:
                raise RunConflict(
                    "Native repair must use the preceding inspected workspace."
                )
            expected_source = previous["source_digest"]
            if (
                contract.profile_from_reference(
                    ctx.document["validation_profile"]
                ).is_automatic
                or run.evidence.filter(kind="native_delivery").exists()
            ):
                published = run.evidence.filter(
                    kind="native_delivery", payload__workspace_id=data["workspace_id"]
                ).exists()
                if published:
                    raise RunConflict(
                        "Published work requires an explicit new attempt."
                    )
                if not previous.get(
                    "missing_automatic_inputs"
                ) and not failed_local_validation(
                    run, data["workspace_id"], previous["attempt"]
                ):
                    raise RunConflict(
                        "Unpublished candidate repair requires its latest failed local validation."
                    )
        elif data["workspace_id"] is not None:
            raise RunConflict("Initial native work starts from the inspected base.")
        if session.manifest["source_digest"] != expected_source:
            raise RunConflict(
                "Native invocation source differs from its inspected tree."
            )
        ceiling = {
            "cpu": policy.cpu_limit,
            "memory_mb": policy.memory_mb,
            "pids": policy.pids_limit,
            "workspace_mb": policy.workspace_mb,
        }
        Limits.parse(ceiling)
        deadline_and_limits(run, session.manifest, ceiling, stage="implementation")
    else:
        workspace = workspace_fact(run, data["workspace_id"], ctx).payload
        if workspace["attempt"] != value["attempt"]:
            raise RunConflict(
                "Native phase attempt differs from its inspected workspace."
            )
        if kind == "validation":
            if (
                data["run_id"] != str(run.pk)
                or data["tree_sha"] != workspace["workspace"]["tree_sha"]
                or data["source_digest"] != workspace["source_digest"]
            ):
                raise RunConflict(
                    "Native validation differs from the inspected committed tree."
                )
            ready_build = validation_profile_binding(run, data, workspace, ctx)
            profile = contract.profile_from_reference(data["profile"])
            if project_setup:
                validate_project_dispatch(run, value, ctx)
            for operation, fixed in zip(
                data["operations"], profile.executor_profiles()
            ):
                deadline_and_limits(
                    run,
                    operation["manifest"],
                    fixed.limits.__dict__,
                    stage="validation",
                )
        elif kind == "dependency":
            if (
                data["run_id"] != str(run.pk)
                or data["source_digest"] != workspace["source_digest"]
                or data["validation_profile"] != ctx.document["validation_profile"]
            ):
                raise RunConflict(
                    "Dependency setup differs from its owned parent/source."
                )
            profile = contract.profile_from_reference(data["validation_profile"])
            if not profile.requires_dependencies:
                raise RunConflict("This validation recipe cannot build dependencies.")
            deadline_and_limits(
                run, data, profile.setup_profile().limits.__dict__, stage="validation"
            )
            if not set(data["network_hosts"]) <= set(policy.network_hosts):
                raise RunConflict("Dependency setup requires forbidden network hosts.")
        else:
            authorize_delivery(run, data)
            publications = [
                entry.payload["data"]
                for entry in all_intents(run)
                if entry.payload["kind"] == "delivery"
            ]
            if followup and publications:
                raise RunConflict("Reconcile the existing follow-up push intent.")
            if any(
                entry["publication_id"] != data["publication_id"]
                for entry in publications
            ):
                raise RunConflict("A native run owns only one publication identity.")
            if any(
                entry["stage"] == data["stage"]
                and entry["workspace_id"] == data["workspace_id"]
                for entry in publications
            ):
                raise RunConflict(
                    "Reconcile the existing publication stage instead of replacing its identity."
                )
            if (
                data["stage"] == "create_pr"
                and run.evidence.filter(
                    kind="native_delivery", payload__pull_request__isnull=False
                )
                .exclude(payload__pull_request=None)
                .exists()
            ):
                raise RunConflict(
                    "A publication revision must preserve the original PR identity."
                )
            if (
                data["stage"] == "create_pr"
                and not run.evidence.filter(
                    kind="native_delivery",
                    payload__publication_id=data["publication_id"],
                    payload__workspace_id=data["workspace_id"],
                    payload__pushed_sha=data["workspace"]["commit_sha"],
                ).exists()
            ):
                raise RunConflict(
                    "Record the owned verified push before creating its pull request."
                )
            validate_publication_workspace(run, data, ctx, workspace)
    require_unused_operations(run, value)
    require_prior_terminal(run, ready_build=ready_build)


def receipt_binding(run, receipt, manifest, *, passed):
    now = timezone.now().timestamp() + 5
    start, end = receipt["started_at"], receipt["ended_at"]
    if start is not None and (start < run.created_at.timestamp() - 5 or start > now):
        raise RunConflict(
            "Native receipt start does not belong to this run's lifetime."
        )
    if end is not None and end > now:
        raise RunConflict("Native receipt completion is in the future.")
    if passed and (
        not end or end > contract.timestamp(manifest["deadline"]).timestamp() + 5
    ):
        raise RunConflict("Native passing receipt exceeds its original deadline.")


def validate_agent_binding(run, value, *, allow_empty_source=False):
    from .retained_selection import is_replay

    intent = saved(run, value["intent_id"], "native_intent").payload
    if intent["kind"] != "agent":
        raise RunConflict("Agent result does not reference an agent intent.")
    session = intent["data"]["session"]
    receipt = value["receipt"]
    receipt_binding(run, receipt, session["manifest"], passed=value["successful"])
    if (
        receipt["run_id"] != str(run.pk)
        or receipt["operation_id"] != session["manifest"]["operation_id"]
    ):
        raise RunConflict("Agent receipt belongs to another invocation.")
    sources = {session["manifest"]["source_digest"]}
    if allow_empty_source and not value["successful"] and not receipt["export_digest"]:
        sources.add("")
    if (
        receipt["source_digest"] not in sources
        or value["agent_version"] != session["agent_version"]
    ):
        raise RunConflict("Agent result differs from its prepared source/version.")
    identity = session["execution_identity"]
    if receipt["execution_identity"] != identity:
        raise RunConflict("Agent result differs from its prepared worker identity.")
    if is_replay(run) and intent["data"].get("factory", {}).get("role") == "build":
        if value["successful"] and receipt["export_digest"] != receipt["source_digest"]:
            raise RunConflict(
                "Retained fix attestation must preserve the candidate export."
            )


def validate_workspace_binding(run, value):
    from .retained_selection import is_replay, require_replay_workspace

    ctx = context(run, value["context_id"], value["context_digest"])
    intent = saved(run, value["agent_intent_id"], "native_intent").payload
    factory_enabled = (
        run.configuration_snapshot["effective"].get("factory", {}).get("enabled")
        is True
    )
    project_setup = project_setup_claim(run.configuration_snapshot)
    if (factory_enabled or project_setup) and "factory_paths" not in value:
        raise RunConflict(
            "Factory candidate import requires its trusted changed-path inventory."
        )
    if (
        project_setup
        or factory_enabled
        and run.configuration_snapshot.get("factory_review_evidence_version") == 2
    ) and "factory_visual_paths" not in value:
        raise RunConflict(
            "Factory candidate import requires its inspected visual path inventory."
        )
    platform_verification = (
        project_setup
        or factory_enabled
        and run.configuration_snapshot.get("factory_platform_verification_version")
        == PLATFORM_VERIFICATION_VERSION
    )
    if platform_verification != ("factory_platforms" in value):
        raise RunConflict(
            "Factory candidate import requires its frozen platform verification inventory."
        )
    if (
        factory_enabled
        and run.configuration_snapshot.get("factory_review_coverage_version") == 1
        and "review_plan" not in value
    ):
        raise RunConflict("Factory workspace requires its frozen review plan.")
    if "review_plan" in value and not factory_enabled:
        raise RunConflict("Only a factory workspace can declare a review plan.")
    role = intent["data"].get("factory", {}).get("role")
    if (factory_enabled or role is not None) and role != "build":
        raise RunConflict("Only a factory builder may import candidate changes.")
    if factory_enabled:
        descriptor = intent["data"]["factory"]
        plan = run.plans.filter(pk=run.plan_reference, context=ctx).first()
        if (
            plan is None
            or descriptor.get("specification_id") != str(plan.pk)
            or descriptor.get("specification_digest") != plan.digest
        ):
            raise RunConflict(
                "Factory candidate import differs from its dispatched specification."
            )
    result = run.evidence.filter(
        kind="native_agent",
        payload__intent_id=value["agent_intent_id"],
        payload__successful=True,
    ).last()
    if (
        intent["kind"] != "agent"
        or intent["attempt"] != value["attempt"]
        or intent["context_id"] != str(ctx.pk)
        or result is None
    ):
        raise RunConflict(
            "Inspect a successful owned agent result before committing its workspace."
        )
    if value["export_digest"] != result.payload["receipt"]["export_digest"]:
        raise RunConflict("Native workspace differs from the verified agent export.")
    check_workspace(run, value["workspace"], ctx)
    if is_replay(run):
        require_replay_workspace(
            run, value["workspace"], source_digest=value["source_digest"]
        )
    profile = contract.profile_from_reference(ctx.document["validation_profile"])
    missing_inputs = value.get("missing_automatic_inputs")
    if missing_inputs:
        raise RunConflict(
            "Missing-input observations require the matching original Automatic worker image."
        )
    if (
        profile.is_automatic or factory_enabled and "review_plan" in value
    ) and run.evidence.filter(
        kind="native_workspace", payload__agent_intent_id=value["agent_intent_id"]
    ).exists():
        raise RunConflict(
            "Reconcile the original inspected workspace for this builder export."
        )
    if (
        not profile.requires_dependencies
        and value["requirements_digest"] != profile.dependency_digest
    ):
        raise RunConflict(
            "Workspace dependency identity differs from its validation recipe."
        )
    generation_attempt = ctx.document.get("factory_generation", {}).get("attempt", 0)
    if value["attempt"] != generation_attempt:
        previous = workspace_fact(run, intent["data"]["workspace_id"], ctx).payload
        if (
            value["workspace"]["base_revision"]
            != previous["workspace"]["base_revision"]
        ):
            raise RunConflict(
                "Agent repair must preserve its preceding inspected base revision."
            )


def validate_validation_binding(run, value):
    intent = saved(run, value["intent_id"], "native_intent").payload
    if intent["kind"] != "validation":
        raise RunConflict("Validation result does not reference a validation intent.")
    data = intent["data"]
    for key in (
        "run_id",
        "tree_sha",
        "source_digest",
        "profile",
        "provenance",
        "automatic",
        "project_setup",
        "purpose",
    ):
        if value.get(key) != data.get(key):
            raise RunConflict("Validation result differs from its immutable intent.")
    certificate = data.get("project_setup_certificate", {})
    if value.get("project_setup_observation") != certificate.get(
        "project_setup_observation"
    ):
        raise RunConflict(
            "Project setup counts differ from the recorded setup certificate."
        )
    ctx = context(run, intent["context_id"], intent["context_digest"])
    workspace = workspace_fact(run, data["workspace_id"], ctx).payload
    validation_profile_binding(run, value, workspace, ctx)
    if len(value["checks"]) != len(data["operations"]):
        raise RunConflict("Validation result must cover every required command.")
    for check, operation in zip(value["checks"], data["operations"]):
        receipt = check["receipt"]
        manifest = operation["manifest"]
        receipt_binding(run, receipt, manifest, passed=value["state"] == "passed")
        if (
            check["id"] != operation["id"]
            or receipt["operation_id"] != manifest["operation_id"]
            or receipt["run_id"] != str(run.pk)
            or receipt["execution_identity"]["binding_digest"]
            != ctx.document["runtime_binding_digest"]
        ):
            raise RunConflict("Validation result belongs to another required command.")
        if (
            value["state"] == "passed"
            and receipt["source_digest"] != data["source_digest"]
        ):
            raise RunConflict("Validation result does not bind the inspected source.")
        if project_setup_claim(run.configuration_snapshot) and (
            receipt["execution_identity"] != data["project_setup"]["execution_identity"]
            or (
                value["state"] == "passed"
                and (
                    not contract.receipt_passed(receipt)
                    or receipt["started_at"]
                    < data["project_setup_certificate"]["ended_at"]
                )
            )
        ):
            raise RunConflict(
                "Project verification receipt differs from its qualified worker or did not pass."
            )


def validate_delivery_binding(run, value):
    from .publication_services import owned_pull_number, workspace_entry

    workspace = workspace_entry(run, value["workspace_id"]).payload
    if contract.workspace_identity(
        workspace["workspace"]
    ) != contract.workspace_identity(value["workspace"]):
        raise RunConflict("Published ref differs from its owned workspace.")
    followup = run.configuration_snapshot.get("followup")
    stages = []
    for identity in value["intent_ids"]:
        intent = saved(run, identity, "native_intent").payload
        if (
            intent["kind"] != "delivery"
            or intent["data"]["publication_id"] != value["publication_id"]
            or intent["data"]["workspace_id"] != value["workspace_id"]
        ):
            raise RunConflict("Publication fact does not reference its owned intent.")
        if contract.workspace_identity(
            intent["data"]["workspace"]
        ) != contract.workspace_identity(value["workspace"]):
            raise RunConflict("Publication fact changed the expected commit.")
        if value["workspace"].get("fork") is not None and (
            intent["data"]["workspace"]["repository"]
            != value["workspace"]["repository"]
        ):
            raise RunConflict(
                "Publication fact changed its intended upstream repository."
            )
        if followup:
            validate_followup_push(
                run, {**intent["data"], "workspace": value["workspace"]}
            )
        stages.append(intent["data"]["stage"])
    expected_stages = (
        ["create_pr", "push"] if value["pull_request"] and not followup else ["push"]
    )
    if sorted(stages) != expected_stages:
        raise RunConflict(
            "Publication fact does not cover the exact owned delivery stages."
        )
    if value["pull_request"] is not None:
        prior_number = owned_pull_number(run, value)
        if prior_number is not None and value["pull_request"]["number"] != prior_number:
            raise RunConflict("Publication fact cannot replace its owned pull request.")


def validate_termination_binding(run, value):
    _validate_termination_binding(run, value, contract.intent_operations)


def _validate_termination_binding(run, value, intent_operations):
    if "project_setup_blocker" in value:
        validate_project_setup_blocker_binding(run, value["project_setup_blocker"])
    intents = {str(entry.operation_id): entry.payload for entry in all_intents(run)}
    if set(value["intent_ids"]) != set(intents):
        raise RunConflict("Termination must cover every registered native intent.")
    expected = {
        identity
        for intent in intents.values()
        for identity in intent_operations(intent)
    }
    actual = {entry["operation_id"]: entry for entry in value["operations"]}
    if set(actual) != expected or any(
        entry["run_id"] != str(run.pk) for entry in actual.values()
    ):
        raise RunConflict("Termination must cover the exact owned executor operations.")
    expected_publications = {
        key for key, intent in intents.items() if intent["kind"] == "delivery"
    }
    observed_publications = {
        entry["intent_id"]: entry for entry in value["publications"]
    }
    if (
        len(observed_publications) != len(value["publications"])
        or set(observed_publications) != expected_publications
    ):
        raise RunConflict("Termination must resolve every publication intent.")
    for identity, entry in observed_publications.items():
        data = intents[identity]["data"]
        if (
            entry["publication_id"] != data["publication_id"]
            or entry["stage"] != data["stage"]
        ):
            raise RunConflict("Publication termination belongs to another intent.")
        if entry["state"] != "not_started":
            fact = run.evidence.filter(
                kind="native_delivery", payload__intent_ids__contains=[identity]
            ).last()
            if (
                fact is None
                or entry["pushed_sha"] != fact.payload["pushed_sha"]
                or entry["pull_request"] != fact.payload["pull_request"]
            ):
                raise RunConflict(
                    "Known publication termination requires its immutable delivery fact."
                )
        elif run.evidence.filter(
            kind="native_delivery", payload__intent_ids__contains=[identity]
        ).exists():
            raise RunConflict("A published ref cannot be reported as unstarted.")
    expected_builds = {
        intent["data"]["build_id"]
        for intent in intents.values()
        if intent["kind"] == "dependency"
    }
    actual_builds = {entry["build_id"]: entry for entry in value["builds"]}
    if (
        len(actual_builds) != len(value["builds"])
        or set(actual_builds) != expected_builds
        or any(entry["run_id"] != str(run.pk) for entry in actual_builds.values())
    ):
        raise RunConflict(
            "Termination must cover owned dependency qualification resources."
        )
    known_receipts = {}
    for correction in setup_corrections(run):
        proof = correction["proof"]
        known_receipts[correction["operation_id"]] = (
            proof["result_digest"]
            if "result_digest" in proof
            else contract.digest(proof["result"])
        )
    for entry in run.evidence.filter(kind="native_agent"):
        known_receipts[entry.payload["receipt"]["operation_id"]] = entry.payload[
            "receipt"
        ]["receipt_digest"]
    for entry in run.evidence.filter(kind="native_validation"):
        for check in entry.payload["checks"]:
            known_receipts[check["receipt"]["operation_id"]] = check["receipt"][
                "receipt_digest"
            ]
    if any(
        actual[key]["receipt_digest"] != value for key, value in known_receipts.items()
    ):
        raise RunConflict("Termination changed a protected result already reported.")


def require_termination(run):
    _require_termination(run, validate_termination_binding)


def _require_termination(run, validate):
    if run.configuration_snapshot.get("fix_intent") != "private" and not registered(
        run
    ):
        return
    for entry in run.evidence.filter(kind="native_termination").order_by("-pk"):
        try:
            validate(run, entry.payload)
            return
        except RunConflict:
            continue
    raise RunConflict(
        "Confirm every native/local/publication resource terminal before releasing ownership."
    )


@checked
def bind_artifact(run, claim_token, kind, value, operation_id=None):
    contract.validate_native_artifact(kind, value)
    triage = is_triage_run(run)
    # These records settle existing bindings even when the current profile is invalid.
    run, document = lock_scope(
        run,
        claim_token,
        reporting=kind != "native_intent",
        require_configuration=kind not in {"native_delivery", "native_termination"}
        and (not triage or kind == "native_intent"),
        allow_triage=triage,
    )
    if triage or is_analysis_run(run) or is_review_run(run):
        staged_intent = kind == "native_intent" and "review_stage" in value["data"].get(
            "factory", {}
        )
        staged_result = kind == "native_agent" and "review_report" in value
        if staged_intent or staged_result:
            raise RunConflict("Factory review stages require a batched fix reviewer.")
    if triage:
        from .triage_evidence import bind_artifact as bind_triage_artifact

        bind_triage_artifact(run, document, kind, value)
    elif is_analysis_run(run):
        from .analysis_evidence import bind_artifact as bind_analysis_artifact

        bind_analysis_artifact(run, document, kind, value)
    elif is_review_run(run):
        from .review_evidence import bind_agent, bind_intent, bind_termination

        if kind == "native_intent":
            bind_intent(run, document, value)
        elif kind == "native_agent":
            bind_agent(run, value)
        elif kind == "native_termination":
            bind_termination(run, value)
        else:
            raise RunConflict(
                "Private reviews accept only reviewer operation evidence."
            )
    elif kind == "native_intent":
        from .factory_delivery import validate_delivery_policy

        if run.configuration_snapshot.get("fix_intent") == "private" and (
            timezone.now()
            >= run.created_at
            + timedelta(
                seconds=run.configuration_snapshot["global"]["task_timeout_seconds"]
            )
            or run.evidence.filter(kind="native_termination").exists()
        ):
            raise RunConflict(
                "Private fix dispatch ended before this intent was registered."
            )
        validate_delivery_policy(run, value)
        authorize(run, document)
        validate_intent_binding(run, value, operation_id)
    elif kind == "native_agent":
        intent = saved(run, value["intent_id"], "native_intent").payload
        factory = intent["data"].get("factory", {})
        if "project_setup_digest" in value:
            from viberr_runner.project_setup import project_setup_enabled

            if (
                factory.get("role") != "intake"
                or not project_setup_enabled(run.configuration_snapshot)
                or value["receipt"]["export_digest"]
                != value["receipt"]["source_digest"]
                or run.evidence.filter(
                    kind="native_agent", payload__intent_id=value["intent_id"]
                ).exists()
            ):
                raise RunConflict(
                    "Project setup requires the original read-only intake result."
                )
        stage = factory.get("review_stage")
        if stage is not None:
            if run.evidence.filter(
                kind="native_agent", payload__intent_id=value["intent_id"]
            ).exists():
                raise RunConflict("Reconcile the original factory review stage result.")
            if "review_report" in value:
                validate_review_report(value["review_report"], stage["kind"])
            if value["successful"] and (
                "review_report" not in value
                or value.get("report_digest") != contract.digest(value["review_report"])
                or value["receipt"]["export_digest"]
                != value["receipt"]["source_digest"]
            ):
                raise RunConflict(
                    "Factory review stage requires its protected read-only report."
                )
        elif "report_digest" in value or "review_report" in value:
            raise RunConflict("Only private workflows can bind a report digest.")
        if (
            factory
            and (
                "setup_correction" in factory
                or run.configuration_snapshot.get("factory_review_coverage_version")
                == 1
            )
            and value["session_id"]
            and run.evidence.filter(
                kind="native_agent", payload__session_id=value["session_id"]
            ).exists()
        ):
            raise RunConflict("Factory role cannot reuse a provider session.")
        validate_agent_binding(run, value)
    elif kind == "native_workspace":
        authorize_fork(run, document)
        validate_workspace_binding(run, value)
    elif kind == "native_validation":
        if (
            value.get("purpose")
            and run.evidence.filter(
                kind="native_validation", payload__intent_id=value["intent_id"]
            ).exists()
        ):
            raise RunConflict("Reconcile the recorded Automatic validation result.")
        validate_validation_binding(run, value)
    elif kind == "native_private_fix":
        from .private_fix_evidence import bind_private_fix

        bind_private_fix(run, document, operation_id, value)
    elif kind == "native_delivery":
        require_publication_intent(run)
        validate_delivery_binding(run, value)
    elif kind == "native_termination":
        validate_termination_binding(run, value)
    else:
        raise RunConflict("Unsupported native evidence kind.")
    return run


@checked
def validate_delivery(run, value):
    from viberr_runner.native_evidence import validate_native_evidence

    require_publication_intent(run)
    validate_native_evidence(value)
    if (
        value["run_id"] != str(run.pk)
        or value["runner_id"] != run.runner_id
        or value["configuration_revision"] != run.configuration_revision
    ):
        raise RunConflict("Native delivery belongs to another owned configuration/run.")
    if value["policy_digest"] != run.configuration_snapshot["policy_digest"]:
        raise RunConflict("Native delivery changed its frozen policy.")
    policy = native_policy(run)
    if policy.delivery_mode != value["delivery"]["mode"]:
        raise RunConflict("Native delivery mode differs from the frozen policy.")
    ctx = context(run, value["context"]["id"], value["context"]["digest"])
    if str(ctx.pk) != run.context_reference:
        raise RunConflict("Native delivery must use its current context.")
    check_workspace(run, value["workspace"], ctx)
    if (
        value["workspace"]["tree_sha"] == ctx.document["repository"]["base_tree_sha"]
        or value["workspace"]["commit_sha"]
        == ctx.document["repository"]["base_revision"]
    ):
        raise RunConflict("No-change native work cannot claim delivery.")
    workspace = next(
        (
            entry
            for entry in run.evidence.filter(kind="native_workspace").order_by("-pk")
            if contract.workspace_identity(entry.payload["workspace"])
            == contract.workspace_identity(value["workspace"])
        ),
        None,
    )
    if workspace is None:
        raise RunConflict("Native delivery lacks an inspected committed workspace.")
    agent = run.evidence.filter(
        kind="native_agent",
        payload__intent_id=workspace.payload["agent_intent_id"],
        payload__successful=True,
    ).last()
    if agent is None:
        raise RunConflict("Native delivery lacks its successful native session.")
    session = saved(run, workspace.payload["agent_intent_id"], "native_intent").payload[
        "data"
    ]["session"]
    expected_runtime = {
        "image_digest": session["image_digest"],
        "profile_id": session["manifest"]["profile_id"],
        "agent_version": agent.payload["agent_version"],
        "session_id": agent.payload["session_id"],
    }
    if value["runtime"] != expected_runtime:
        raise RunConflict("Native delivery runtime differs from its protected session.")
    validation = passing_workspace_validation(
        run, ctx, str(workspace.operation_id), workspace.payload
    )
    if value["validation"] != contract.validation_evidence(validation):
        raise RunConflict(
            "Native delivery lacks exact required committed-tree validation."
        )
    publication = next(
        (
            entry
            for entry in run.evidence.filter(kind="native_delivery").order_by("-pk")
            if entry.payload["pull_request"] == value["delivery"]["pull_request"]
            and entry.payload["pushed_sha"] == value["delivery"]["pushed_sha"]
            and contract.workspace_identity(entry.payload["workspace"])
            == contract.workspace_identity(value["workspace"])
        ),
        None,
    )
    if publication is None:
        raise RunConflict("Native delivery lacks a verified owned publication.")
    from .factory_delivery import validate_factory_workspace

    validate_factory_workspace(run, value["workspace"], ctx)
    return value
