from django.core.exceptions import ValidationError

from projects.access import ACCOUNT_KINDS
from viberr_runner.gates import SUBSCRIPTION_BACKENDS

from .settings_models import RunnerSettings
from .validators import validate_backend_model


WORKFLOW_STAGES = {
    "native": "implementation",
    "review": "review",
    "analysis": "analysis",
}
ROUTE_FIELDS = ("backend", "model", "credential_id")
EMPTY_ROUTE = ("", "", None)
BUDGET_CONFLICT_WAIT = (
    "Review the subscription’s token budget assignments in Code Runners."
)


def workflow_stages(effective, workflow):
    if workflow == "triage":
        return ("triage",)
    primary = WORKFLOW_STAGES[workflow]
    if workflow == "native" and effective.get("factory", {}).get("enabled") is True:
        return (primary, "review")
    return (primary,)


def route(effective, stage):
    if stage == "triage":
        backend, _, reference = route(effective, "implementation")
        return backend, effective["triage_model"], reference
    return tuple(effective[f"{stage}_{field}"] for field in ROUTE_FIELDS)


def set_route(effective, stage, values):
    effective.update(zip((f"{stage}_{field}" for field in ROUTE_FIELDS), values))


def resolve_routes(effective, defaults, credentials):
    implementation = route(effective, "implementation")
    if not defaults["implementation_enabled"]:
        set_route(effective, "implementation", EMPTY_ROUTE)
    for stage in ("review", "analysis"):
        mode = defaults[f"{stage}_mode"]
        model = defaults[f"{stage}_model"]
        if mode == RunnerSettings.RouteMode.EXPLICIT:
            reference = defaults[f"{stage}_credential_id"]
            values = (
                credentials.get(reference, {}).get("provider", ""),
                model,
                reference,
            )
        elif (
            mode == RunnerSettings.RouteMode.INHERIT
            and defaults["implementation_enabled"]
        ):
            backend, inherited_model, reference = implementation
            if backend != defaults["implementation_backend"]:
                model = ""
            values = (backend, model or inherited_model, reference)
        else:
            values = EMPTY_ROUTE
        set_route(effective, stage, values)


def route_errors(effective, stage, defaults, credentials):
    backend, model, reference = route(effective, stage)
    issues = []

    def add(field, code, message):
        issues.append({"field": f"{stage}_{field}", "code": code, "message": message})

    enabled = defaults["implementation_enabled"]
    mode = defaults.get(f"{stage}_mode")
    if (
        mode == RunnerSettings.RouteMode.DISABLED
        or stage in {"implementation", "triage"}
        and not enabled
    ):
        add("backend", "disabled_route", "This task is disabled on this code runner.")
        return issues
    if mode == RunnerSettings.RouteMode.INHERIT:
        if not enabled:
            add(
                "backend",
                "disabled_inheritance",
                "Enable fixes or choose a connection.",
            )
            return issues
        # Point at the account or model that the operator can edit.
        if not defaults[f"{stage}_model"]:
            stage = "implementation"
    for field, value in zip(ROUTE_FIELDS, (backend, model, reference)):
        if not value:
            add(field, "required", "Select a value for this stage.")
    try:
        validate_backend_model(backend, model)
    except ValidationError as exc:
        add("model", "invalid_model", "; ".join(exc.messages))
    credential = credentials.get(reference)
    if not credential:
        if reference:
            add(
                "credential_id",
                "missing_credential",
                "The selected credential no longer exists.",
            )
        return issues
    if credential["provider"] != backend:
        add(
            "credential_id",
            "wrong_provider",
            "Credential provider must match the backend.",
        )
    if credential["kind"] != ACCOUNT_KINDS.get(backend):
        add(
            "credential_id",
            "wrong_kind",
            "Credential type is unsupported for this backend.",
        )
    if credential["revoked_at"]:
        add(
            "credential_id", "revoked_credential", "The selected credential is revoked."
        )
    if defaults.get("budget_conflict") and backend in SUBSCRIPTION_BACKENDS:
        add(
            "credential_id",
            "budget_conflict",
            BUDGET_CONFLICT_WAIT,
        )
    return issues
