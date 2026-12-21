"""Validate factory settings against each selected native route."""

from django.core.exceptions import ValidationError

from vibearr_runner.factory_routing import (
    AGENT_ROLES,
    FactoryRoutingError,
    default_configuration,
    factory_role_stage,
    normalize_configuration,
)
from vibearr_runner.policy import ExecutionPolicy

from .validators import validate_backend_model


def validate_factory_configuration(value):
    try:
        settings = normalize_configuration(value)
    except FactoryRoutingError as exc:
        raise ValidationError(str(exc)) from None
    for role in settings["roles"].values():
        try:
            validate_backend_model(None, role.get("model", ""))
        except ValidationError:
            raise ValidationError(
                "Factory models must be model IDs, not URLs or CLI arguments."
            ) from None
    return settings


def effective_factory_configuration(value, effective, *, required=False):
    settings = validate_factory_configuration(value)
    settings["enabled"] = settings["enabled"] or required
    backend = effective["implementation_backend"]
    if settings["enabled"] and backend not in {"codex", "claude", "opencode"}:
        raise ValidationError("Select a native backend before enabling factory roles.")
    implementation_model = effective["implementation_model"]
    roles = {}
    for role in AGENT_ROLES:
        override = settings["roles"].get(role, {})
        override_model = override.get("model")
        reviewing = factory_role_stage(role) == "review"
        role_backend = effective.get("review_backend") if reviewing else backend
        default_model = (
            effective.get("review_model")
            if settings["enabled"] and reviewing
            else implementation_model
        )
        model = override_model or default_model
        instructions = (
            override.get("instructions") or effective["implementation_instructions"]
        )
        if settings["enabled"] and not model:
            raise ValidationError(f"Select a model for factory role {role}.")
        if settings["enabled"] or override_model:
            validate_backend_model(role_backend, model)
        roles[role] = {"model": model, "instructions": instructions}
    settings["roles"] = roles
    settings["max_repairs"] = min(
        settings["max_repairs"],
        ExecutionPolicy.from_data(effective["execution_policy"]).repair_limit,
    )
    return settings


def factory_defaults():
    return default_configuration()
