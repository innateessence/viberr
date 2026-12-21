import hashlib
import json
import os
from dataclasses import replace

from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential
from credentials.redaction import redact_selected_payload
from credentials.subscription_authority import subscription_authority
from projects.access import (
    current_recipient,
    repository_owner_unverified,
    github_read_references,
    publication_approved,
    recipient_approved,
)
from projects.models import Project, ProjectMode, ValidationChecks
from projects.validators import normalize_fork_url
from vibearr_runner.native_contract import NativeContractError, validate_fork
from vibearr_runner.policy import ExecutionPolicy
from vibearr_runner.native_evidence import native_evidence_contract
from vibearr_executor import (
    SLOT_QUALIFICATION_VERSION as QUALIFICATION_VERSION,
    SLOT_PROTOCOL_VERSION as PROTOCOL_VERSION,
)

from .settings_models import (
    ProjectRunnerSettings,
    RunnerSettings,
    RunnerSchedule,
    TokenBudget,
)
from .validators import OVERRIDE_FIELDS, validate_backend_model
from .factory_configuration import effective_factory_configuration, factory_defaults


SCHEMA_VERSION = 2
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
    "tasks_per_window",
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
    values = model_to_dict(saved)
    values["factory"] = factory_defaults()
    values.pop("id", None)
    values.pop("name", None)
    values.pop("identity", None)
    values["schedule_id"] = values.pop("schedule")
    schedule = (
        RunnerSchedule.objects.filter(pk=saved.schedule_id).first() or RunnerSchedule()
    )
    for field in ("schedule_mode", "timezone", "windows"):
        values[field] = getattr(schedule, field)
    for field in ("implementation", "issue", "repository"):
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


def project_configuration(project, defaults, overrides, credentials):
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
    backend = effective["implementation_backend"]
    inherits_models = backend == defaults["implementation_backend"]
    task_models = {
        field: defaults.get(field, "") if inherits_models else ""
        for field in ("review_model", "analysis_model")
    }
    for field, model in task_models.items():
        effective[field] = model or effective["implementation_model"]
    errors = []
    factory_enabled = False
    try:
        effective["factory"] = effective_factory_configuration(
            effective["factory"], effective
        )
        factory_enabled = effective["factory"].get("enabled") is True
    except ValidationError as exc:
        errors.append(
            {
                "field": "factory",
                "code": "invalid_factory",
                "message": "; ".join(exc.messages),
            }
        )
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
    for stage in ("implementation",):
        for field in ("backend", "model", "credential_id"):
            key = f"{stage}_{field}"
            if not effective[key]:
                errors.append(
                    {
                        "field": key,
                        "code": "required",
                        "message": "Select a value for this stage.",
                    }
                )
        backend = effective[f"{stage}_backend"]
        if backend:
            capabilities.append(f"backend:{backend}")
        try:
            validate_backend_model(backend, effective[f"{stage}_model"])
        except ValidationError as exc:
            errors.append(
                {
                    "field": f"{stage}_model",
                    "code": "invalid_model",
                    "message": "; ".join(exc.messages),
                }
            )
        reference = effective[f"{stage}_credential_id"]
        if reference and reference in credentials:
            credential = credentials[reference]
            if credential["provider"] != backend:
                errors.append(
                    {
                        "field": f"{stage}_credential_id",
                        "code": "wrong_provider",
                        "message": "Credential provider must match the backend.",
                    }
                )
        credential = credentials.get(reference)
        if credential and credential["budget_conflict"]:
            errors.append(
                {
                    "field": f"{stage}_credential_id",
                    "code": "budget_conflict",
                    "message": "Choose the subscription's token budget in Connections to resolve conflicting policies.",
                }
            )
        if credential and credential["token_budget_id"]:
            capabilities.append(f"usage:{backend}")
    for field in ("issue_credential_id", "repository_credential_id"):
        reference = effective[field]
        credential = credentials.get(reference)
        if not reference:
            errors.append(
                {
                    "field": field,
                    "code": "required",
                    "message": "Select a runner GitHub token; import credentials are independent.",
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
    for field in OVERRIDE_FIELDS:
        if (
            field.endswith("credential_id")
            and effective[field]
            and effective[field] not in credentials
        ):
            errors.append(
                {
                    "field": field,
                    "code": "missing_credential",
                    "message": "The selected credential no longer exists.",
                }
            )
    for field in OVERRIDE_FIELDS:
        if not field.endswith("credential_id"):
            continue
        credential = credentials.get(effective[field])
        if credential and credential.get("revoked_at"):
            errors.append(
                {
                    "field": field,
                    "code": "revoked_credential",
                    "message": "The selected credential is revoked.",
                }
            )
        if not credential or not field.startswith(("implementation",)):
            continue
        allowed = {
            "codex": ("login",),
            "claude": ("login",),
            "opencode": ("connection",),
        }
        if credential["kind"] not in allowed.get(credential["provider"], ()):
            errors.append(
                {
                    "field": field,
                    "code": "wrong_kind",
                    "message": "Credential type is unsupported for this backend.",
                }
            )
    private_errors = {}
    for field, model in task_models.items():
        workflow_errors = [
            error
            for error in errors
            if error["field"] in REVIEW_EFFECTIVE_FIELDS
            and (not model or error["field"] != "implementation_model")
        ]
        try:
            validate_backend_model(backend, model)
        except ValidationError as exc:
            workflow_errors.append(
                {
                    "field": field,
                    "code": "invalid_model",
                    "message": "; ".join(exc.messages),
                }
            )
        private_errors[field] = workflow_errors
    review_errors = private_errors["review_model"]
    analysis_errors = private_errors["analysis_model"]
    if not project.github_repository_id or not project.github_owner_id:
        repository_error = {
            "field": "repository_url",
            "code": "unbound_repository",
            "message": "Wait for GitHub synchronization to verify the repository.",
        }
        review_errors.append(repository_error)
        analysis_errors.append(repository_error)
    policy = ExecutionPolicy.from_data(effective["execution_policy"])
    if project.validation_profile:
        policy = replace(policy, validation_profile=project.validation_profile)
    effective["execution_policy"] = policy.to_data()
    checks = ValidationChecks.from_policy(policy.validation_profile)
    checks_supported = checks != ValidationChecks.UNSUPPORTED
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
        "native_dispatch_available": checks_supported
        and not (
            (project.review_prs or project.analyze_project) and not project.fix_issues
        ),
    }


def runner_settings(runner=None):
    if runner is not None:
        saved = RunnerSettings.objects.filter(identity=runner).first()
        if saved is not None:
            return saved
    saved, _ = RunnerSettings.objects.get_or_create(pk=1)
    return saved


def configuration_document(runner=None):
    with transaction.atomic():
        RunnerSettings.objects.get_or_create(pk=1)
        RunnerSettings.objects.select_for_update().get(pk=1)
        saved = runner_settings(runner)
        return _configuration_document(saved, runner=runner)


def configuration_for_settings(saved, *, read_only=False):
    if read_only:
        return _configuration_document(saved, lock_credentials=False)
    with transaction.atomic():
        RunnerSettings.objects.select_for_update().get(pk=1)
        saved = (
            RunnerSettings.objects.get(pk=saved.pk) if saved.pk else RunnerSettings()
        )
        return _configuration_document(saved)


def account_configuration(backend, reference, credentials, budgets, verified):
    credential = credentials.get(reference, {})
    return {
        "backend": backend,
        "credential_id": reference,
        "project_ids": [],
        "token_budget": budgets.get(credential.get("token_budget_id")),
        "budget_conflict": credential.get("budget_conflict", False),
        "subscription_verified": reference in verified
        and credential.get("provider") == backend,
    }


@sensitive_variables("projects")
def _configuration_document(saved, *, lock_credentials=True, runner=None):
    defaults = settings_values(saved)
    credential_rows = Credential.objects.values(
        "id",
        "name",
        "provider",
        "kind",
        "updated_at",
        "revoked_at",
        "secret_version",
        "token_budget_id",
        "budget_conflict",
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
    budget_ids = {
        row["token_budget_id"] for row in credentials.values() if row["token_budget_id"]
    }
    budgets = {
        row["id"]: row
        for row in TokenBudget.objects.filter(pk__in=budget_ids).values(
            "id",
            "name",
            "weekly_remaining_percent",
            "five_hour_remaining_percent",
            "drain_at_hours",
            "drain_remaining_percent",
        )
    }
    overrides = dict(
        ProjectRunnerSettings.objects.values_list("project_id", "overrides")
    )
    identity = saved.identity if runner is None else runner
    identity_id = (
        identity.pk
        if identity and identity.enabled and saved.identity_id == identity.pk
        else None
    )
    read_references = github_read_references()
    projects = []
    for project in Project.objects.all():
        configuration = project_configuration(
            project, defaults, overrides.get(project.pk, {}), credentials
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
        projects.append(configuration)
    exclude_unsafe_forks(projects, lock=lock_credentials)
    selected = set()
    accounts = {}
    for project in projects:
        effective = project["effective"]
        selected.update(
            effective[field]
            for field in OVERRIDE_FIELDS
            if field.endswith("credential_id") and effective[field]
        )
        if not (
            project["native_dispatch_available"]
            or project["review_dispatch_available"]
            or project["analysis_dispatch_available"]
        ):
            continue
        for stage in ("implementation",):
            backend = effective[f"{stage}_backend"]
            reference = effective[f"{stage}_credential_id"]
            if backend:
                key = (backend, reference)
                account = accounts.setdefault(
                    key,
                    account_configuration(*key, credentials, budgets, verified),
                )
                if project["project_id"] not in account["project_ids"]:
                    account["project_ids"].append(project["project_id"])
    for field in (
        "implementation_credential_id",
        "issue_credential_id",
        "repository_credential_id",
    ):
        if defaults[field]:
            selected.add(defaults[field])
    document = {
        "schema_version": SCHEMA_VERSION,
        "runner_configuration_id": saved.pk,
        "global": defaults,
        "projects": projects,
        "accounts": list(accounts.values()),
        "credentials": [
            {
                key: value
                for key, value in credentials[reference].items()
                if key not in {"token_budget_id", "budget_conflict"}
            }
            for reference in sorted(selected)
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
        "runtime": os.environ.get("VIBEARR_RUNTIME_PROTOCOL", "compact-worker-v1"),
        "protocol_version": PROTOCOL_VERSION,
        "qualification_version": QUALIFICATION_VERSION,
        "qualification_source": "authenticated_executor_capabilities",
        "requires_production_run": False,
    }
    document["readiness_reason"] = document["release_verification"]["reason"]
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    document["revision"] = hashlib.sha256(encoded).hexdigest()
    return document


def apply_project_access(
    project,
    configuration,
    profile_id,
    identity_id,
    credentials,
    read_references,
    verified,
):
    choice = {
        "id": profile_id,
        "recipient": current_recipient(
            project,
            identity_id,
            configuration["effective"],
            credentials,
            read_references,
            verified,
        ),
    }
    approved = recipient_approved(project, choice)
    processing = project.mode != ProjectMode.OBSERVE and approved
    writing = project.mode == ProjectMode.CONTRIBUTE and publication_approved(
        project, choice
    )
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
    elif publish and not writing:
        reason = "Confirm the separate GitHub publication connection and destination."
    if processing and not publish:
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
        access_version=project.access_version,
        pr_access_version=project.pr_access_version,
        publish_prs=writing and publish,
        reconcile_prs=(
            project.mode == ProjectMode.CONTRIBUTE
            and project.publish_prs
            and publication_approved(project, choice, match_version=False)
        ),
        publish_reviews=writing and project.publish_reviews,
        file_issues=writing and project.file_issues,
        native_dispatch_available=configuration["native_dispatch_available"]
        and processing
        and (not publish or writing)
        and not any(
            error["code"] == "invalid_fork" for error in configuration["errors"]
        ),
        review_dispatch_available=configuration["review_dispatch_available"]
        and processing,
        analysis_dispatch_available=configuration["analysis_dispatch_available"]
        and processing,
        access_wait_reason=reason,
    )


def private_fix_errors(project):
    return [
        error
        for error in project["errors"]
        if error["field"] not in {"repository_credential_id", "fork_url"}
    ]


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
    if (
        project is None
        or project["access_version"] != snapshot.get("access_version")
        or document["runner_configuration_id"]
        != snapshot.get("runner_configuration_id")
        or not (private or project[f"{workflow}_dispatch_available"])
        or private
        and (
            not project["access_approved"]
            or project["mode"] == ProjectMode.OBSERVE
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
    return project


def effective_project_configuration(project, runner=None):
    document = configuration_document(runner)
    return next(
        entry for entry in document["projects"] if entry["project_id"] == project.pk
    )


def locked_configuration_snapshot(
    project, expected_revision, runner=None, *, review=False, analysis=False
):
    # The caller owns the claim transaction; configuration writers share this lock.
    RunnerSettings.objects.get_or_create(pk=1)
    list(RunnerSettings.objects.select_for_update().filter(pk=1))
    list(Credential.objects.select_for_update().values_list("pk", flat=True))
    document = configuration_document(runner)
    if expected_revision != document["revision"]:
        raise ValidationError(
            {
                "configuration_revision": "Configuration changed; fetch configuration and repeat preflight."
            }
        )
    effective = next(
        entry for entry in document["projects"] if entry["project_id"] == project.pk
    )
    mode = "analysis" if analysis else "review" if review else "native"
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
    selected_backend = effective["effective"]["implementation_backend"]
    selected_credential = effective["effective"]["implementation_credential_id"]
    if selected_backend in {"codex", "claude"} and not any(
        account["backend"] == selected_backend
        and account["credential_id"] == selected_credential
        and account["subscription_verified"]
        for account in document["accounts"]
    ):
        raise ValidationError(
            {"configuration": "Verify the selected subscription in Connections."}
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
        "global": document["global"],
        **effective,
    }
    return document["revision"], snapshot


def review_configuration_snapshot(document, project, *, model_field="review_model"):
    effective = {key: project["effective"][key] for key in REVIEW_EFFECTIVE_FIELDS}
    effective["implementation_model"] = (
        project["effective"].get(model_field) or effective["implementation_model"]
    )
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
    snapshot = review_configuration_snapshot(
        document, project, model_field="analysis_model"
    )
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
