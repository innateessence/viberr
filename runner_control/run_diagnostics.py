"""Operator labels derived from the frozen claim and retained role evidence."""

from credentials.models import Credential
from viberr_runner.factory_routing import AGENT_ROLES, factory_role_stage
from viberr_runner.shared_dispatch import routed_fix, workflow_of_snapshot
from work_queue.models import QueueItem

from .factory_presentation import ROLE_LABELS


def stage_model(snapshot, stage, *, model=None):
    effective = snapshot.get("effective", {})
    if not isinstance(effective, dict):
        return {}
    model = model or effective.get(f"{stage}_model")
    backend = effective.get(f"{stage}_backend")
    if not isinstance(model, str) or not model or not isinstance(backend, str):
        return {}
    provider = (
        "Ollama"
        if backend == Credential.Provider.OPENCODE
        else dict(Credential.Provider.choices).get(backend, "")
    )
    references = snapshot.get("credential_references", [])
    credential = effective.get(f"{stage}_credential_id")
    account = (
        next(
            (
                entry.get("name", "")
                for entry in references
                if isinstance(entry, dict)
                and entry.get("id") == credential
                and entry.get("provider") == backend
            ),
            "",
        )
        if isinstance(references, list) and type(credential) is int
        else ""
    )
    return {
        "model": model,
        "provider": provider,
        "account": account if isinstance(account, str) else "",
    }


def stage_routes(run):
    snapshot = run.configuration_snapshot
    effective = snapshot.get("effective", {})
    if not isinstance(effective, dict):
        return []
    primary = stage_model(snapshot, "implementation")
    workflow = workflow_of_snapshot(snapshot)
    if workflow == "triage":
        return (
            [{"role": "triage", "label": "Issue assessment", **primary}]
            if primary
            else []
        )
    if workflow == "review" or run.item and run.item.source == QueueItem.Source.PULL:
        return (
            [{"role": "incoming", "label": "Incoming PR review", **primary}]
            if primary
            else []
        )
    if (
        workflow == "analysis"
        or run.item
        and run.item.source == QueueItem.Source.ANALYSIS
    ):
        return (
            [{"role": "analysis", "label": "Project analysis", **primary}]
            if primary
            else []
        )
    factory = effective.get("factory") or {}
    roles = factory.get("roles") or {}
    factory_enabled = factory.get("enabled") is True
    recorded = {
        row["role"]: row["document"].get("execution", {})
        for row in getattr(run, "_factory_documents", ())
        if row.get("document")
    }
    routes = []
    for role in AGENT_ROLES:
        if not factory_enabled and (
            role != "intake" or not snapshot.get("issue_intake_required")
        ):
            continue
        model = roles.get(role, {}).get("model")
        if not model:
            continue
        stage = factory_role_stage(role) if routed_fix(snapshot) else "implementation"
        fields = stage_model(snapshot, stage, model=model)
        execution = recorded.get(role, {})
        if fields:
            routes.append(
                {
                    "role": role,
                    "label": ROLE_LABELS[role],
                    "recorded": execution.get("model") == model
                    and execution.get("adapter") == effective.get(f"{stage}_backend"),
                    **fields,
                }
            )
    if not factory_enabled and primary:
        routes.append({"role": "implementation", "label": "Implementation", **primary})
    return routes


def current_stage_models(stage, routes, factory_role):
    roles = {
        "intake": {"intake"},
        "planning": {"implementation"},
        "specification": {"specification"},
        "build": {"build"},
        "review": {"analysis", "incoming", "triage"}
        | {role for role in AGENT_ROLES if role.startswith("reviewer-")},
        "decision": {"decision"},
        "implementation": {"implementation"},
    }.get(stage, set())
    if factory_role in roles:
        roles = {factory_role}
    models = {}
    for route in routes:
        if route["role"] in roles:
            group = models.setdefault((route["account"], route["provider"]), [])
            if route["model"] not in group:
                group.append(route["model"])
    return [
        {"account": account, "provider": provider, "models": names}
        for (account, provider), names in models.items()
    ]


def execution_diagnostics(run):
    snapshot = run.configuration_snapshot
    profile_id = snapshot.get("runner_configuration_id")
    decision = snapshot.get("selection")
    if not isinstance(decision, dict):
        decision = {}
    profile = decision.get("profile_name") or (
        f"Profile #{profile_id}" if type(profile_id) is int else ""
    )
    reason = ""
    position = decision.get("candidate_position")
    if type(position) is int and position > 0:
        lane = snapshot.get("turn")
        if position > 1:
            reason = (
                "Later profile in drain turn order"
                if lane == "drain"
                else "Later profile in ordinary order"
            )
        elif lane == "drain":
            reason = (
                "Subscription drain · first in turn order"
                if decision.get("turn_changed_order") is True
                else "Subscription drain · first in priority order"
            )
        elif lane == "ordinary":
            if decision.get("turn_changed_order") is True:
                reason = "First in turn order"
            elif decision.get("priority_position", 1) > 1:
                reason = "First eligible profile in priority order"
            else:
                reason = "First in priority order"
    elif snapshot.get("turn") == "drain":
        reason = "Subscription drain claim"
    routes = stage_routes(run)
    return {
        "profile": profile,
        "reason": reason,
        "priority": decision.get("priority_position"),
        "position": position,
        "turn_claim": decision.get("turn_claim"),
        "continued_turn": decision.get("continued_turn"),
        "turn_limit": decision.get("tasks_per_turn"),
        "routes": routes,
        "current_models": current_stage_models(
            run.stage, routes, run.native_status.get("factory_role")
        ),
    }
