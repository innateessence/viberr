import hashlib
import json
import os
from dataclasses import replace

from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential, RunnerPreflightGrant
from credentials.redaction import redact_selected_payload
from credentials.subscription_authority import subscription_authority
from projects.access import (
    current_recipients,
    repository_owner_unverified,
    github_credential_references,
    publication_approved,
    recipient_approved,
)
from projects.models import Project, ProjectMode, ValidationChecks
from projects.validators import normalize_fork_url
from viberr_executor.build_plan import PACKAGE_HOSTS
from viberr_runner.native_contract import NativeContractError, validate_fork
from viberr_runner.factory_delivery import factory_enabled as frozen_factory_enabled
from viberr_runner.gates import SUBSCRIPTION_BACKENDS
from viberr_runner.policy import ExecutionPolicy, PolicyError
from viberr_runner.native_evidence import native_evidence_contract
from viberr_runner.reference_docs import ISSUE_REFERENCE_BINDING
from viberr_executor import (
    SLOT_QUALIFICATION_VERSION as QUALIFICATION_VERSION,
    SLOT_PROTOCOL_VERSION as PROTOCOL_VERSION,
)

from .settings_models import (
    ProjectRunnerSettings,
    RunnerSettings,
    RunnerSchedule,
    validate_token_budget_entries,
)
from .validators import OVERRIDE_FIELDS
from .factory_configuration import (
    effective_factory_configuration,
    factory_defaults,
    validate_factory_configuration,
)
from .task_routes import (
    EMPTY_ROUTE,
    ROUTE_FIELDS,
    WORKFLOW_STAGES,
    resolve_routes,
    route,
    route_errors,
    set_route,
    workflow_stages,
)

SCHEMA_VERSION = 2
SHARED_SCHEMA_VERSION = 5
SNAPSHOT_SCHEMA_VERSION = 1
REVIEW_EFFECTIVE_FIELDS = (
    "implementation_backend",
    "implementation_model",
    "implementation_credential_id",
    "issue_credential_id",
)
REVIEW_CONTROL_FIELDS = (
    "enabled",
    "paused",
    "polling_interval_seconds",
    "task_timeout_seconds",
    "implementation_timeout_seconds",
    "workspace_retention_days",
    "plan_retention_days",
    "log_retention_days",
    "schedule_id",
    "schedule_mode",
    "timezone",
    "windows",
)
UNSUPPORTED_CHECKS_MESSAGE = "No supported checks selected for this project."
INVALID_FORK = {
    "field": "fork_url",
    "code": "invalid_fork",
    "message": "The configured GitHub fork or its identity is invalid.",
}


def settings_values(saved):
    values = model_to_dict(saved, exclude=["token_budgets"])
    values["budget_conflict"] = saved.budget_conflict
    values["factory"] = factory_defaults()
    values.pop("id", None)
    values.pop("name", None)
    values.pop("identity", None)
    values["schedule_id"] = values.pop("schedule")
    try:
        schedule = saved.schedule
    except RunnerSchedule.DoesNotExist:
        schedule = RunnerSchedule()
    for field in ("schedule_mode", "timezone", "windows"):
        values[field] = getattr(schedule, field)
    for field in ("implementation", "review", "analysis", "issue", "repository"):
        values[f"{field}_credential_id"] = values.pop(f"{field}_credential")
    return values


def project_fork(project):
    fork = {
        "repository_id": project.github_fork_repository_id,
        "owner_id": project.github_fork_owner_id,
    }
    if (
        project.fork_url == ""
        and fork["repository_id"] is None
        and fork["owner_id"] is None
    ):
        return None
    try:
        url = normalize_fork_url(project.fork_url)
        if url != project.fork_url:
            raise ValidationError("Expected a normalized fork URL.")
        return validate_fork(
            {
                **fork,
                "repository": url.removeprefix("https://github.com/").removesuffix(
                    ".git"
                ),
            },
            upstream_id=project.github_repository_id,
            upstream_repository=project.repository_url.removeprefix(
                "https://github.com/"
            ).removesuffix(".git"),
            unresolved=True,
        )
    except (ValidationError, NativeContractError):
        raise ValidationError(INVALID_FORK["message"]) from None


@sensitive_variables()
def redact_fork_urls(values, *, lock=True):
    """Check shared fork URLs against stored GitHub tokens."""
    if not values:
        return values
    # A local revocation or retained deletion can leave the token valid on GitHub.
    references = set(
        Credential.all_objects.filter(
            provider=Credential.Provider.GITHUB, kind=Credential.Kind.TOKEN
        ).values_list("pk", flat=True)
    )
    return redact_selected_payload(references, values, lock=lock)


@sensitive_variables()
def exclude_unsafe_forks(projects, *, lock=True):
    configured = [entry for entry in projects if entry["fork"] is not None]
    if not configured:
        return
    original = [
        f"https://github.com/{entry['fork']['repository']}.git" for entry in configured
    ]
    try:
        safe = redact_fork_urls(original, lock=lock)
    except ValidationError:
        safe = [None] * len(original)
    for entry, before, after in zip(configured, original, safe):
        if before != after:
            entry["fork"] = None
            if (
                entry["fix_intent"] == "private"
                and entry["mode"] != ProjectMode.OBSERVE
                and entry["access_approved"]
            ):
                continue
            entry.update(structurally_valid=False, native_dispatch_available=False)
            entry["errors"].append(dict(INVALID_FORK))


def project_configuration(
    project, defaults, overrides, credentials, *, keep_factory=False
):
    effective = {field: defaults[field] for field in OVERRIDE_FIELDS}
    sources = {field: "global" for field in OVERRIDE_FIELDS}
    for field, entry in overrides.items():
        mode = entry["mode"]
        if mode == "inherit":
            continue
        value = [] if field.endswith("commands") else ""
        if field.endswith("credential_id"):
            value = None
        effective[field] = entry["value"] if mode == "replace" else value
        sources[field] = mode
    resolve_routes(effective, defaults, credentials)
    errors = route_errors(effective, "implementation", defaults, credentials)
    review_errors = route_errors(effective, "review", defaults, credentials)
    analysis_errors = route_errors(effective, "analysis", defaults, credentials)
    review_required = project.fix_issues and project.require_independent_review
    factory_required = review_required or keep_factory
    factory_enabled = factory_required or (
        isinstance(effective["factory"], dict)
        and effective["factory"].get("enabled") is True
    )
    effective["triage_model"] = effective["implementation_model"]
    try:
        if factory_enabled:
            settings = validate_factory_configuration(effective["factory"])
            intake_model = settings["roles"].get("intake", {}).get("model")
            if intake_model:
                effective["triage_model"] = intake_model
        if factory_enabled and review_errors:
            effective["factory"] = {**factory_defaults(), "enabled": True}
            errors.append(
                {
                    "field": "factory",
                    "code": "factory_review_route_unavailable",
                    "message": "Required fix reviewers need an available Review PRs route.",
                }
            )
        else:
            effective["factory"] = effective_factory_configuration(
                effective["factory"], effective, required=factory_required
            )
    except ValidationError as exc:
        effective["factory"] = {**factory_defaults(), "enabled": factory_enabled}
        errors.append(
            {
                "field": "factory",
                "code": "invalid_factory",
                "message": "; ".join(exc.messages),
            }
        )
    triage_errors = route_errors(effective, "triage", defaults, credentials)
    capabilities = [
        "isolated_runtime",
        "native_session",
        "validation_profile",
        "checkpoint",
        "issue_context",
        "git_delivery",
    ]
    if factory_enabled:
        capabilities.append("factory_roles")
    for stage in (
        ("implementation", "review") if factory_enabled else ("implementation",)
    ):
        backend, _, _ = route(effective, stage)
        if backend:
            capabilities.append(f"backend:{backend}")
        if backend in SUBSCRIPTION_BACKENDS:
            capabilities.append(f"usage:{backend}")
    for field in ("issue_credential_id", "repository_credential_id"):
        reference = effective[field]
        credential = credentials.get(reference)
        if not reference:
            errors.append(
                {
                    "field": field,
                    "code": "required",
                    "message": "Select a GitHub token for this runner purpose.",
                }
            )
        elif credential and (
            credential["provider"] != "github" or credential["kind"] != "token"
        ):
            errors.append(
                {
                    "field": field,
                    "code": "wrong_provider",
                    "message": "Select a GitHub token credential.",
                }
            )
        elif not credential:
            errors.append(
                {
                    "field": field,
                    "code": "missing_credential",
                    "message": "The selected credential no longer exists.",
                }
            )
        elif credential["revoked_at"]:
            errors.append(
                {
                    "field": field,
                    "code": "revoked_credential",
                    "message": "The selected credential is revoked.",
                }
            )
    source_errors = [
        error for error in errors if error["field"] == "issue_credential_id"
    ]
    review_errors.extend(source_errors)
    analysis_errors.extend(source_errors)
    triage_errors.extend(source_errors)
    if not project.github_repository_id or not project.github_owner_id:
        repository_error = {
            "field": "repository_url",
            "code": "unbound_repository",
            "message": "Wait for GitHub synchronization to verify the repository.",
        }
        review_errors.append(repository_error)
        analysis_errors.append(repository_error)
        triage_errors.append(repository_error)
    policy = ExecutionPolicy.from_data(
        effective["execution_policy"]
    ).for_project_checks(project.validation_profile)
    automatic_selected = project.validation_profile == ValidationChecks.AUTOMATIC
    if automatic_selected:
        setup_hosts = tuple(dict.fromkeys((*policy.network_hosts, *PACKAGE_HOSTS)))
        expanded = replace(policy, network_hosts=setup_hosts)
        try:
            policy = ExecutionPolicy.from_data(expanded.to_data())
        except PolicyError:
            errors.append(
                {
                    "field": "execution_policy",
                    "code": "automatic_setup_hosts_exceed_policy",
                    "message": "Automatic setup exceeds the Code Runner's network host limit.",
                }
            )
    checks = ValidationChecks.from_policy(policy.validation_profile)
    if checks == ValidationChecks.AUTOMATIC and not automatic_selected:
        checks = ValidationChecks.UNSUPPORTED
    checks_supported = checks != ValidationChecks.UNSUPPORTED
    if not checks_supported:
        policy = replace(policy, validation_profile=ValidationChecks.UNSUPPORTED)
    effective["execution_policy"] = policy.to_data()
    if project.validation_profile != ValidationChecks.STDLIB:
        analysis_errors.append(
            {
                "field": "validation_profile",
                "code": "unsupported_analysis_checks",
                "message": "Private analysis requires the Python 3.12 unittest checks.",
            }
        )
    if policy.delivery_mode == "merge":
        errors.append(
            {
                "field": "execution_policy",
                "code": "human_merge_required",
                "message": "Automatic merge is disabled; select pull-request delivery for human review.",
            }
        )
        analysis_errors.append(errors[-1])
        triage_errors.append(errors[-1])
    if not checks_supported:
        errors = [
            {
                "field": "validation_profile",
                "code": "unsupported_checks",
                "message": UNSUPPORTED_CHECKS_MESSAGE,
            }
        ]
    try:
        fork = project_fork(project)
    except ValidationError:
        fork = None
        errors.append(dict(INVALID_FORK))
    return {
        "execution_kind": "native",
        "execution_policy": effective["execution_policy"],
        "validation_profile": checks,
        "policy_digest": policy.digest,
        "delivery_contract_version": 2,
        "project_id": project.pk,
        "project_name": project.name,
        "repository_url": project.repository_url,
        "base_branch": project.base_branch,
        "fork": fork,
        "fork_authority_version": project.github_fork_authority_version,
        "autonomous": project.issue_monitoring_enabled and checks_supported,
        "monitored": project.monitored,
        "fix_issues": project.fix_issues,
        "require_independent_review": project.require_independent_review,
        "review_prs": project.review_prs,
        "publish_reviews": project.publish_reviews,
        "review_errors": review_errors,
        "review_dispatch_available": project.review_monitoring_enabled
        and not review_errors,
        "analyze_project": project.analyze_project,
        "file_issues": project.file_issues,
        "analysis_errors": analysis_errors,
        "analysis_dispatch_available": project.analysis_monitoring_enabled
        and not analysis_errors,
        "triage_errors": triage_errors,
        "triage_dispatch_available": project.issue_monitoring_enabled
        and not triage_errors,
        "source_policy": {
            "repository_id": project.github_repository_id,
            "owner_id": project.github_owner_id,
            "default_branch": project.github_default_branch,
            "permitted_author_ids": project.permitted_author_ids,
            "enabled_at": (
                project.enabled_at.isoformat() if project.enabled_at else None
            ),
            "backfill_issues": project.backfill_issues,
        },
        "effective": effective,
        "sources": sources,
        "errors": errors,
        "structurally_valid": not errors,
        "required_capabilities": sorted(set(capabilities)) if checks_supported else [],
        "execution_ready": False,
        "native_dispatch_available": defaults["implementation_enabled"]
        and checks_supported
        and not any(
            error["field"] in {"factory", "execution_policy"} for error in errors
        )
        and not (
            (project.review_prs or project.analyze_project) and not project.fix_issues
        ),
    }


def profile_settings(runner):
    return (
        RunnerSettings.objects.filter(identity=runner)
        .select_related("schedule")
        .order_by("priority", "pk")
    )


def validate_machine_profile(profile, *, validate_schedule=True):
    if validate_schedule:
        profile.schedule.full_clean(validate_unique=False, validate_constraints=False)
    ExecutionPolicy.from_data(profile.execution_policy)


def runner_settings(runner=None):
    if runner is not None:
        profiles = list(profile_settings(runner)[:2])
        return profiles[0] if len(profiles) == 1 else RunnerSettings()
    return RunnerSettings.objects.get_or_create(pk=1)[0]


def configuration_document(
    runner=None, *, profile_id=None, validate_schedule=True, factory_project_id=None
):
    with transaction.atomic():
        RunnerSettings.objects.get_or_create(pk=1)
        RunnerSettings.objects.select_for_update().get(pk=1)
        if runner is not None and profile_id is not None:
            saved = (
                profile_settings(runner).filter(pk=profile_id).first()
                or RunnerSettings()
            )
            if saved.pk is not None:
                validate_machine_profile(saved, validate_schedule=validate_schedule)
        else:
            saved = runner_settings(runner)
        return _configuration_document(
            saved, runner=runner, factory_project_id=factory_project_id
        )


def configuration_for_run(run, *, validate_schedule=True):
    from .services import RunConflict

    profile_id = run.configuration_snapshot.get("runner_configuration_id")
    # An owned factory fix retains its review requirements if the project opts out.
    try:
        return configuration_document(
            run.runner,
            profile_id=profile_id or 0,
            validate_schedule=validate_schedule,
            factory_project_id=(
                run.item.project_id
                if frozen_factory_enabled(run.configuration_snapshot)
                and "retained_fix" not in run.configuration_snapshot
                else None
            ),
        )
    except (PolicyError, ValidationError) as exc:
        raise RunConflict(
            "The pinned code runner has an invalid schedule or execution policy."
        ) from exc


def factory_preflight_approved(runner_id, effective):
    references = {
        effective["implementation_credential_id"],
        effective["review_credential_id"],
    }
    return (
        set(
            RunnerPreflightGrant.objects.filter(
                runner_id=runner_id, credential_id__in=references
            ).values_list("credential_id", flat=True)
        )
        == references
    )


def active_factory_snapshot(runner):
    from .models import Run

    owned = (
        Run.objects.filter(
            runner=runner,
            state=Run.State.ACTIVE,
            cancellation_requested_at__isnull=True,
            configuration_snapshot__fix_review_routing=True,
        )
        .values_list("configuration_snapshot", "item__project_id")
        .first()
    )
    if owned:
        snapshot, project_id = owned
        if snapshot.get("project_id") == project_id and factory_preflight_approved(
            runner.pk, snapshot["effective"]
        ):
            return snapshot
    return None


def retains_review_account(owned, project, credentials):
    if (
        not owned
        or owned["project_id"] != project["project_id"]
        or owned["access_version"] != project["access_version"]
        or owned["policy_digest"] != project["policy_digest"]
        or project["mode"] == ProjectMode.OBSERVE
        or owned["fix_intent"] == "publish"
        and (
            not project["publish_prs"]
            or owned["pr_access_version"] != project["pr_access_version"]
        )
    ):
        return False
    pinned = {
        entry["id"]: entry["secret_version"] for entry in owned["credential_references"]
    }
    for stage in ("implementation", "review"):
        selected = route(owned["effective"], stage)
        reference = selected[2]
        if (
            not project["route_approved"][stage]
            or selected != route(project["effective"], stage)
            or reference not in pinned
            or pinned[reference] != credentials.get(reference, {}).get("secret_version")
        ):
            return False
    return True


@transaction.atomic
def shared_configuration(runner, *, for_reports=False, read_only=False):
    if not read_only:
        RunnerSettings.objects.get_or_create(pk=1)
        RunnerSettings.objects.select_for_update().get(pk=1)
    profiles = (
        list(profile_settings(runner).prefetch_related("token_budgets"))
        if runner.enabled
        else []
    )
    inputs = configuration_inputs() if profiles else None
    owned = active_factory_snapshot(runner) if profiles else None
    documents = []
    for profile in profiles:
        try:
            validate_machine_profile(profile)
            document = _configuration_document(
                profile,
                runner=runner,
                inputs=inputs,
                scoped=True,
                lock_credentials=not read_only,
                owned_factory=(
                    owned
                    if owned and owned["runner_configuration_id"] == profile.pk
                    else None
                ),
            )
        except (PolicyError, ValidationError):
            continue
        documents.append(document)
    selected_references = {
        entry["id"] for document in documents for entry in document["credentials"]
    }
    granted = set(
        RunnerPreflightGrant.objects.filter(
            runner=runner, credential_id__in=selected_references
        ).values_list("credential_id", flat=True)
    )
    accounts = {}
    credentials = {}
    polling = []
    for document in documents:
        revision = {
            key: value
            for key, value in document.items()
            if key not in {"revision", "priority", "profile_name"}
        }
        document["preflight_credential_ids"] = sorted(
            entry["id"] for entry in document["credentials"] if entry["id"] in granted
        )
        revision["preflight_credential_ids"] = document["preflight_credential_ids"]
        document["revision"] = configuration_revision(revision)
        if document["global"]["enabled"] and not document["global"]["paused"]:
            polling.append(document["global"]["polling_interval_seconds"])
        for account in document["accounts"]:
            key = (account["backend"], account["credential_id"])
            shared = accounts.setdefault(
                key, {**account, "project_ids": [], "token_budget": None}
            )
            shared["project_ids"] = sorted(
                set(shared["project_ids"] + account["project_ids"])
            )
        credentials.update((entry["id"], entry) for entry in document["credentials"])
    result = {
        "schema_version": SHARED_SCHEMA_VERSION,
        "profiles": documents,
        "accounts": list(accounts.values()),
        "credentials": list(credentials.values()),
        "global": {"polling_interval_seconds": min(polling, default=60)},
        "native_dispatch_available": True,
        "execution_kind": "native",
        "execution_ready": False,
    }
    result["revision"] = configuration_revision(result)
    if for_reports and inputs is not None:
        available, _, overrides, _, _ = inputs
        references = {
            reference
            for profile in profiles
            for reference in (
                profile.implementation_credential_id,
                profile.review_credential_id,
                profile.analysis_credential_id,
                profile.issue_credential_id,
                profile.repository_credential_id,
            )
            if reference is not None and (read_only or reference in available)
        }
        references.update(
            entry.get("value")
            for fields in overrides.values()
            for field, entry in fields.items()
            if field.endswith("credential_id")
            and entry.get("mode") == "replace"
            and isinstance(entry.get("value"), int)
            and (read_only or entry["value"] in available)
        )
        result["redaction_credential_ids"] = references
    return result


def configuration_for_settings(saved, *, read_only=False):
    if read_only:
        return _configuration_document(saved, lock_credentials=False)
    with transaction.atomic():
        RunnerSettings.objects.select_for_update().get(pk=1)
        saved = (
            RunnerSettings.objects.get(pk=saved.pk) if saved.pk else RunnerSettings()
        )
        return _configuration_document(saved)


def account_configuration(backend, reference, credentials, policy, conflict, verified):
    credential = credentials.get(reference, {})
    return {
        "backend": backend,
        "credential_id": reference,
        "project_ids": [],
        "token_budget": policy if backend in SUBSCRIPTION_BACKENDS else None,
        "budget_conflict": conflict and backend in SUBSCRIPTION_BACKENDS,
        "subscription_verified": reference in verified
        and credential.get("provider") == backend,
    }


def configuration_inputs():
    credential_rows = Credential.objects.values(
        "id",
        "name",
        "provider",
        "kind",
        "updated_at",
        "revoked_at",
        "secret_version",
    )
    credentials = {
        row["id"]: {
            **row,
            "updated_at": row["updated_at"].isoformat(),
            "revoked_at": row["revoked_at"].isoformat() if row["revoked_at"] else None,
        }
        for row in credential_rows
    }
    verified, disconnected = subscription_authority(credentials)
    for reference, disconnected_at in disconnected.items():
        # The live runner must fence a reversible disconnect like a revocation.
        credentials[reference]["revoked_at"] = disconnected_at
    overrides = dict(
        ProjectRunnerSettings.objects.values_list("project_id", "overrides")
    )
    return (
        credentials,
        verified,
        overrides,
        github_credential_references(),
        list(Project.objects.order_by("pk")),
    )


def configuration_revision(document):
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


@sensitive_variables()
def withhold_unsafe_configuration_instructions(defaults, projects):
    from .plan_presentation import (
        IMPLEMENTATION_INSTRUCTIONS_UNAVAILABLE,
        WorkspaceRedaction,
    )

    redaction = WorkspaceRedaction()
    message = IMPLEMENTATION_INSTRUCTIONS_UNAVAILABLE

    def withhold(values, key):
        if redaction.unsafe_instruction_urls(values.get(key)):
            values[key] = ""
            return True
        return False

    withhold(defaults, "implementation_instructions")
    for project in projects:
        effective = project["effective"]
        affected = withhold(effective, "implementation_instructions")
        factory = effective["factory"]
        for role in factory["roles"].values():
            affected_role = withhold(role, "instructions")
            affected |= factory["enabled"] and affected_role
        if affected:
            project["native_dispatch_available"] = False
            project["structurally_valid"] = False
            project["access_wait_reason"] = message
            project["errors"].append(
                {
                    "field": "implementation_instructions",
                    "code": "unsafe_documentation_instructions",
                    "message": message,
                }
            )


@sensitive_variables("projects")
def _configuration_document(
    saved,
    *,
    lock_credentials=True,
    runner=None,
    inputs=None,
    scoped=False,
    factory_project_id=None,
    owned_factory=None,
):
    defaults = settings_values(saved)
    try:
        policy = validate_token_budget_entries(
            saved.token_budgets.all() if saved.pk else ()
        )
    except ValidationError:
        policy = None
        defaults["budget_conflict"] = True
    if policy is not None:
        for window in policy.values():
            stages = []
            for stage in window["drains"]:
                if not stages or stage[1] != stages[-1][1]:
                    stages.append(stage)
            window["drains"] = stages
    credentials, verified, overrides, read_references, all_projects = (
        inputs if inputs is not None else configuration_inputs()
    )
    identity = saved.identity if runner is None else runner
    identity_id = (
        identity.pk
        if identity and identity.enabled and saved.identity_id == identity.pk
        else None
    )
    projects = []
    for project in all_projects:
        if scoped and str(saved.pk) not in project.runner_approvals:
            continue
        configuration = project_configuration(
            project,
            defaults,
            overrides.get(project.pk, {}),
            credentials,
            keep_factory=project.pk == factory_project_id,
        )
        apply_project_access(
            project,
            configuration,
            saved.pk,
            identity_id,
            credentials,
            read_references,
            verified,
        )
        if not scoped or configuration["access_approved"]:
            projects.append(configuration)
    if scoped:
        withhold_unsafe_configuration_instructions(defaults, projects)
    exclude_unsafe_forks(projects, lock=lock_credentials)
    selected = set()
    accounts = {}
    for project in projects:
        effective = project["effective"]
        retain_review = retains_review_account(owned_factory, project, credentials)
        native_stages = (
            workflow_stages(effective, "native")
            if project["native_dispatch_available"]
            else ()
        )
        selected.update(
            (effective["issue_credential_id"], effective["repository_credential_id"])
        )
        for workflow, stage in WORKFLOW_STAGES.items():
            backend, _, reference = route(effective, stage)
            if scoped and not project["route_approved"][stage]:
                set_route(effective, stage, EMPTY_ROUTE)
                if stage == "implementation":
                    effective["implementation_instructions"] = ""
                    effective["triage_model"] = ""
                continue
            selected.add(reference)
            if (
                not project[f"{workflow}_dispatch_available"]
                and not (
                    stage == "implementation" and project["triage_dispatch_available"]
                )
                and stage not in native_stages
                and not (stage == "review" and retain_review)
            ):
                continue
            if backend:
                key = (backend, reference)
                account = accounts.setdefault(
                    key,
                    account_configuration(
                        *key, credentials, policy, defaults["budget_conflict"], verified
                    ),
                )
                if project["project_id"] not in account["project_ids"]:
                    account["project_ids"].append(project["project_id"])
        if scoped and not all(
            project["route_approved"][stage] for stage in ("implementation", "review")
        ):
            effective["factory"] = {
                **factory_defaults(),
                "enabled": "factory_roles" in project["required_capabilities"],
            }
    for field in (
        "implementation_credential_id",
        "review_credential_id",
        "analysis_credential_id",
        "issue_credential_id",
        "repository_credential_id",
    ):
        if not scoped and defaults[field]:
            selected.add(defaults[field])
    if scoped:
        hidden = {
            f"{stage}_{field}"
            for stage in WORKFLOW_STAGES.values()
            for field in ROUTE_FIELDS
        }
        defaults = {
            key: value
            for key, value in defaults.items()
            if key not in hidden and not key.endswith("_credential_id")
        }
    document = {
        "schema_version": SCHEMA_VERSION,
        "runner_configuration_id": saved.pk,
        "global": defaults,
        "projects": projects,
        "accounts": list(accounts.values()),
        "credentials": [
            credentials[reference]
            for reference in sorted(selected - {None})
            if reference in credentials
        ],
        "execution_ready": False,
        "native_dispatch_available": True,
        "host_readiness": "supervisor-required",
        "readiness_reason": "Native dispatch is installed; the supervisor must qualify current runtime, profiles, credentials, and source eligibility.",
    }
    document["execution_kind"] = "native"
    document["delivery_contract"] = native_evidence_contract()
    document["release_verification"] = {
        "qualified": False,
        "execution_kind": "native",
        "reason": "Legacy release proofs do not qualify native execution. Current host runtime, profile, and authentication checks are required before claim.",
    }
    document["runtime_contract"] = {
        "schema_version": 1,
        "runtime": os.environ.get("VIBERR_RUNTIME_PROTOCOL", "compact-worker-v1"),
        "protocol_version": PROTOCOL_VERSION,
        "qualification_version": QUALIFICATION_VERSION,
        "qualification_source": "authenticated_executor_capabilities",
        "requires_production_run": False,
    }
    document["readiness_reason"] = document["release_verification"]["reason"]
    document["revision"] = configuration_revision(document)
    if scoped:
        document.update(priority=saved.priority, profile_name=saved.name)
    return document


def runtime_controls(defaults):
    return {
        key: value
        for key, value in defaults.items()
        if key
        in (*REVIEW_CONTROL_FIELDS, "validation_timeout_seconds", "tasks_per_turn")
    }


def apply_project_access(
    project,
    configuration,
    profile_id,
    identity_id,
    credentials,
    github_references,
    verified,
):
    choice = {
        "id": profile_id,
        "recipients": current_recipients(
            project,
            identity_id,
            configuration["effective"],
            credentials,
            github_references,
            verified,
        ),
    }
    route_approved = {
        stage: recipient_approved(project, choice, stage)
        for stage in WORKFLOW_STAGES.values()
    }
    approved = any(route_approved.values())
    processing = project.mode != ProjectMode.OBSERVE
    writing = {
        workflow: project.mode == ProjectMode.CONTRIBUTE
        and publication_approved(project, choice, stage=stage)
        for workflow, stage in WORKFLOW_STAGES.items()
    }
    publish = project.mode == ProjectMode.CONTRIBUTE and project.publish_prs
    reason = ""
    if project.mode == ProjectMode.OBSERVE:
        reason = "This project is in Observe mode."
    elif repository_owner_unverified(project):
        reason = "Sync this repository with GitHub before confirming runner access."
    elif not approved:
        reason = (
            "Confirm the current runner, account and source access for this project."
        )
    elif publish and not writing["native"]:
        reason = "Confirm the GitHub publication connection and destination."
    if processing and route_approved["implementation"] and not publish:
        configuration["errors"] = private_fix_errors(configuration)
        configuration["required_capabilities"] = [
            entry
            for entry in configuration["required_capabilities"]
            if entry != "git_delivery"
        ]
    configuration["structurally_valid"] = not configuration["errors"]
    configuration.update(
        mode=project.mode,
        fix_intent="publish" if publish else "private",
        access_approved=approved,
        route_approved=route_approved,
        access_version=project.access_version,
        pr_access_version=project.pr_access_version,
        publish_prs=writing["native"] and publish,
        reconcile_prs=(
            project.mode == ProjectMode.CONTRIBUTE
            and project.publish_prs
            and publication_approved(
                project, choice, stage="implementation", match_version=False
            )
        ),
        publish_reviews=writing["review"] and project.publish_reviews,
        file_issues=writing["analysis"] and project.file_issues,
        native_dispatch_available=configuration["native_dispatch_available"]
        and processing
        and route_approved["implementation"]
        and (not publish or writing["native"])
        and (
            "factory_roles" not in configuration["required_capabilities"]
            or route_approved["review"]
        )
        and not any(
            error["code"] == "invalid_fork" for error in configuration["errors"]
        ),
        review_dispatch_available=configuration["review_dispatch_available"]
        and processing
        and route_approved["review"],
        analysis_dispatch_available=configuration["analysis_dispatch_available"]
        and processing
        and route_approved["analysis"],
        triage_dispatch_available=configuration["triage_dispatch_available"]
        and processing
        and route_approved["implementation"],
        access_wait_reason=reason,
    )


def private_fix_errors(project):
    return [
        error
        for error in project["errors"]
        if error["field"] not in {"repository_credential_id", "fork_url"}
    ]


def without_documentation_catalog(snapshot):
    return {
        key: value
        for key, value in snapshot.items()
        if key
        not in {
            "documentation_urls",
            "documentation_access_version",
            ISSUE_REFERENCE_BINDING,
        }
    }


def without_automatic_followup_proposal(snapshot):
    baseline = snapshot.get("automatic_followup_baseline")
    if isinstance(baseline, dict) and "proposal" in baseline:
        return {
            **snapshot,
            "automatic_followup_baseline": {
                key: value for key, value in baseline.items() if key != "proposal"
            },
        }
    project_setup = snapshot.get("project_setup_baseline")
    if isinstance(project_setup, dict) and "setup" in project_setup:
        return {
            **snapshot,
            "project_setup_baseline": {
                "baseline_digest": project_setup["baseline_digest"]
            },
        }
    return snapshot


def authorize_project_access(run, document, workflow):
    from .services import RunConflict

    project = next(
        (
            entry
            for entry in document["projects"]
            if entry["project_id"] == run.item.project_id
        ),
        None,
    )
    snapshot = run.configuration_snapshot
    private = workflow == "native" and snapshot.get("fix_intent") == "private"
    stage = "implementation" if workflow == "triage" else WORKFLOW_STAGES[workflow]
    if (
        project is None
        or project["access_version"] != snapshot.get("access_version")
        or document["runner_configuration_id"]
        != snapshot.get("runner_configuration_id")
        or not project["route_approved"][stage]
        or not (private or project[f"{workflow}_dispatch_available"])
        or private
        and (
            project["mode"] == ProjectMode.OBSERVE
            or (project["review_prs"] or project["analyze_project"])
            and not project["fix_issues"]
        )
        or workflow == "native"
        and not private
        and (
            not snapshot.get("publish_prs")
            or not project["publish_prs"]
            or project["pr_access_version"] != snapshot.get("pr_access_version")
        )
    ):
        raise RunConflict(
            "Project access changed or is unavailable; confirm access and retry explicitly."
        )
    if workflow == "native":
        from .plan_presentation import (
            IMPLEMENTATION_INSTRUCTIONS_UNAVAILABLE,
            WorkspaceRedaction,
        )

        redaction = WorkspaceRedaction()
        if redaction.unsafe_frozen_instruction_urls(run):
            raise RunConflict(IMPLEMENTATION_INSTRUCTIONS_UNAVAILABLE)
    if "documentation_urls" in snapshot:
        from .documentation_approvals import catalog_matches_approval

        current = run.item.project
        if (
            workflow != "native"
            or snapshot.get("project_id") != current.pk
            or snapshot.get("issue_intake_required") is not True
            or run.item.source != "github"
            or snapshot.get("followup")
            or run.item.followup
            or snapshot.get("documentation_access_version")
            != current.documentation_access_version
            or not catalog_matches_approval(run, redaction)
        ):
            raise RunConflict(
                "Project documentation approval changed; retry explicitly."
            )
    if route(
        project["effective"], "triage" if workflow == "triage" else stage
    ) != route(snapshot["effective"], "implementation"):
        raise RunConflict(
            "The selected task account or model changed; retry explicitly."
        )
    if workflow == "native" and snapshot["effective"].get("factory", {}).get("enabled"):
        if not project["route_approved"]["review"] or any(
            error["field"] == "factory" for error in project["errors"]
        ):
            raise RunConflict(
                "Required fix review account is unavailable; confirm project access."
            )
    return project


def effective_project_configuration(project, runner=None):
    document = configuration_document(runner)
    return next(
        entry for entry in document["projects"] if entry["project_id"] == project.pk
    )


def locked_configuration_snapshot(
    project,
    expected_revision,
    runner=None,
    *,
    review=False,
    analysis=False,
    triage=False,
    document=None,
    environment_retry=False,
):
    # The caller owns the claim transaction; configuration writers share this lock.
    RunnerSettings.objects.get_or_create(pk=1)
    list(RunnerSettings.objects.select_for_update().filter(pk=1))
    list(Credential.objects.select_for_update().values_list("pk", flat=True))
    if document is None:
        document = configuration_document(runner)
    elif triage or environment_retry:
        profile_id = document["runner_configuration_id"]
        document = next(
            (
                profile
                for profile in shared_configuration(runner)["profiles"]
                if profile["runner_configuration_id"] == profile_id
            ),
            {"revision": ""},
        )
    if expected_revision != document["revision"]:
        raise ValidationError(
            {
                "configuration_revision": "Configuration changed; fetch configuration and repeat preflight."
            }
        )
    effective = next(
        entry for entry in document["projects"] if entry["project_id"] == project.pk
    )
    mode = (
        "triage"
        if triage
        else "analysis" if analysis else "review" if review else "native"
    )
    errors = effective[f"{mode}_errors" if mode != "native" else "errors"]
    dispatch = effective[f"{mode}_dispatch_available"]
    if errors or not dispatch:
        raise ValidationError(
            {
                "configuration": [error["message"] for error in errors]
                or [
                    effective["access_wait_reason"]
                    or "Project workflow is unavailable."
                ]
            }
        )
    if triage and (not document["global"]["enabled"] or document["global"]["paused"]):
        raise ValidationError(
            {"configuration": "Issue assessment is disabled or paused."}
        )
    if environment_retry and (
        not document["global"]["enabled"] or document["global"]["paused"]
    ):
        raise ValidationError(
            {"configuration": "The selected runner profile is disabled or paused."}
        )
    stages = workflow_stages(effective["effective"], mode)
    for stage in stages:
        backend, _, reference = route(effective["effective"], stage)
        if backend in {"codex", "claude"} and not any(
            account["backend"] == backend
            and account["credential_id"] == reference
            and account["subscription_verified"]
            for account in document["accounts"]
        ):
            raise ValidationError(
                {"configuration": "Verify the selected subscription in Connections."}
            )
    if triage:
        return document["revision"], review_configuration_snapshot(
            document, effective, stage="triage"
        )
    if analysis:
        snapshot = analysis_configuration_snapshot(document, effective)
        if effective["file_issues"]:
            current = Project.objects.select_for_update().get(pk=project.pk)
            if current.file_issues and current.analysis_monitoring_enabled:
                snapshot["filing"] = issue_filing_snapshot(document, effective, current)
        return document["revision"], snapshot
    if review:
        snapshot = review_configuration_snapshot(document, effective)
        if effective["publish_reviews"]:
            current = Project.objects.select_for_update().get(pk=project.pk)
            snapshot["feedback"] = review_feedback_snapshot(
                document, effective, current
            )
        return document["revision"], snapshot
    if effective["fix_intent"] == "private":
        effective = {
            **effective,
            "effective": {**effective["effective"], "repository_credential_id": None},
            "fork": None,
        }
    factory_review = "review" in stages
    effective = {
        **effective,
        "effective": {
            key: value
            for key, value in effective["effective"].items()
            if not key.startswith("analysis_")
            and (factory_review or not key.startswith("review_"))
        },
        "route_approved": {
            stage: effective["route_approved"][stage] for stage in stages
        },
    }
    selected = {
        value
        for key, value in effective["effective"].items()
        if key.endswith("credential_id") and value
    }
    snapshot = {
        "credential_references": [
            entry for entry in document["credentials"] if entry["id"] in selected
        ],
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "revision": document["revision"],
        "runner_configuration_id": document["runner_configuration_id"],
        "global": runtime_controls(document["global"]),
        **effective,
    }
    if factory_review:
        snapshot["fix_review_routing"] = True
    return document["revision"], snapshot


def review_configuration_snapshot(document, project, *, stage="review"):
    effective = {key: project["effective"][key] for key in REVIEW_EFFECTIVE_FIELDS}
    set_route(effective, "implementation", route(project["effective"], stage))
    selected = {
        effective["implementation_credential_id"],
        effective["issue_credential_id"],
    }
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "revision": document["revision"],
        "runner_configuration_id": document["runner_configuration_id"],
        "credential_references": [
            entry for entry in document["credentials"] if entry["id"] in selected
        ],
        "global": {key: document["global"][key] for key in REVIEW_CONTROL_FIELDS},
        "effective": effective,
        "source_policy": {
            key: project["source_policy"][key] for key in ("repository_id", "owner_id")
        },
        **{
            key: project[key]
            for key in (
                "execution_kind",
                "execution_policy",
                "access_version",
                "policy_digest",
                "project_id",
                "project_name",
                "repository_url",
            )
        },
    }


def analysis_configuration_snapshot(document, project):
    snapshot = review_configuration_snapshot(document, project, stage="analysis")
    snapshot["global"]["validation_timeout_seconds"] = document["global"][
        "validation_timeout_seconds"
    ]
    return snapshot


def review_feedback_snapshot(document, configuration, project):
    reference = configuration["effective"]["repository_credential_id"]
    version = next(
        (
            row["secret_version"]
            for row in document["credentials"]
            if row["id"] == reference
        ),
        None,
    )
    return {
        "project_updated_at": project.updated_at.isoformat(),
        "credential_id": reference,
        "secret_version": version,
    }


def issue_filing_snapshot(document, configuration, project):
    return {
        **review_feedback_snapshot(document, configuration, project),
        "uses_default_branch": not project.base_branch,
    }
