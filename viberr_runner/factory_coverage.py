"""Bind a routed review's plan and final artifact to ordered native evidence."""

from . import native_contract as native
from .factory_contract import (
    combine_review_reports,
    coverage_receipt,
    validate_review_report,
)
from .factory_visual import (
    expected_visual_inputs,
    require_supported_visuals,
    require_visual_record,
)

BINDING_FIELDS = (
    "run_id",
    "context_id",
    "context_digest",
    "specification_id",
    "specification_digest",
    "source_digest",
    "tree_sha",
    "base_sha",
    "head_sha",
    "configuration_digest",
    "round",
)
# Each compact worker operation adds a receipt and intent ID to the 64 KiB
# termination evidence. Leave space for validation, publication and local facts.
MAX_BATCHED_RUN_OPERATIONS = 45


class FactoryCoverageError(ValueError):
    pass


def review_inputs_digest(
    binding, *, workspace_id, plan_digest, routing, checks, visual
):
    return native.digest(
        {
            "binding": {key: binding[key] for key in (*BINDING_FIELDS, "role")},
            "workspace_id": str(workspace_id),
            "plan_digest": plan_digest,
            **{
                name: {key: entry[key] for key in ("id", "digest")} if entry else None
                for name, entry in (
                    ("routing", routing),
                    ("checks", checks),
                    ("visual", visual),
                )
            },
        }
    )


def staged_plan(workspace, *, coverage_required):
    plan = workspace.get("review_plan")
    if plan is None and coverage_required:
        raise FactoryCoverageError("Factory candidate lacks its frozen review plan.")
    if plan is None:
        return None
    native.validate_native_artifact("native_workspace", workspace)
    return plan


def stage_dispatches(evidence, binding):
    return [
        (position, entry)
        for position, entry in enumerate(evidence)
        if entry["kind"] == "native_intent"
        and entry["payload"].get("kind") == "agent"
        and entry["payload"].get("context_id") == binding["context_id"]
        and entry["payload"].get("attempt") == binding["round"] - 1
        and entry["payload"].get("data", {}).get("factory", {}).get("role")
        == binding["role"]
    ]


def require_review_operation_capacity(intents, binding, plan, reviewers):
    prior = sum(len(native.intent_operations(intent)) for intent in intents)
    dispatched = sum(
        intent["context_id"] == binding["context_id"]
        and intent["attempt"] == binding["round"] - 1
        and intent["data"].get("factory", {}).get("role") in reviewers
        and "review_stage" in intent["data"]["factory"]
        for intent in intents
    )
    calls = len(plan["batches"]) + int(plan["requires_synthesis"])
    projected = prior + calls * len(reviewers) - dispatched + 1
    if projected > MAX_BATCHED_RUN_OPERATIONS:
        raise FactoryCoverageError(
            "Factory review would exceed the run's termination evidence capacity."
        )


def require_review_criteria(report, criterion_ids, *, complete=False):
    covered = set(report["coverage"])
    findings = {
        identity
        for finding in report["findings"]
        for identity in finding["criterion_ids"]
    }
    if not covered <= criterion_ids or not findings <= criterion_ids:
        raise FactoryCoverageError(
            "Review report references a criterion outside the specification."
        )
    if complete and report["verdict"] == "pass" and covered != criterion_ids:
        raise FactoryCoverageError(
            "Passing factory review requires every specification criterion."
        )


def require_unique_provider_sessions(results):
    sessions = set()
    for result in results:
        session = result.get("session_id")
        if session:
            if session in sessions:
                raise FactoryCoverageError("Factory review reused a provider session.")
            sessions.add(session)


def review_stage_progress(
    binding,
    *,
    workspace,
    workspace_id,
    routing,
    checks,
    visual,
    evidence,
    criterion_ids,
):
    plan = staged_plan(workspace, coverage_required=True)
    if not criterion_ids:
        raise FactoryCoverageError(
            "Factory review requires its trusted specification criteria."
        )
    criterion_ids = frozenset(criterion_ids)
    route = routing["document"]["payload"]
    if (
        binding["role"] not in route["required_reviewers"]
        or checks["document"]["payload"]["state"] != "passed"
    ):
        raise FactoryCoverageError(
            "Review stages require passing checks and the routed reviewer."
        )
    if require_supported_visuals(route) and "visual_requirements" in route:
        if visual is None:
            raise FactoryCoverageError("Review stages require the routed visual proof.")
        require_visual_record(route, visual["document"]["payload"], binding)
    candidate = workspace["workspace"]
    if (
        workspace["context_id"] != binding["context_id"]
        or workspace["context_digest"] != binding["context_digest"]
        or workspace["attempt"] != binding["round"] - 1
        or workspace["source_digest"] != binding["source_digest"]
        or candidate["base_revision"] != binding["base_sha"]
        or candidate["commit_sha"] != binding["head_sha"]
        or candidate["tree_sha"] != binding["tree_sha"]
    ):
        raise FactoryCoverageError(
            "Factory review belongs to another inspected workspace."
        )
    for record in (routing, checks, visual):
        if record and (
            record["digest"] != native.digest(record["document"])
            or any(
                record["document"].get(key) != binding[key] for key in BINDING_FIELDS
            )
        ):
            raise FactoryCoverageError(
                "Review stage prerequisites belong to another candidate or round."
            )
    route_binding = {
        "plan_digest": plan["manifest_digest"],
        "inputs_digest": review_inputs_digest(
            binding,
            workspace_id=workspace_id,
            plan_digest=plan["manifest_digest"],
            routing=routing,
            checks=checks,
            visual=visual,
        ),
        "routing_id": routing["id"],
        "routing_digest": routing["digest"],
    }
    stages = [
        {
            **route_binding,
            "kind": "batch" if plan["requires_synthesis"] else "single",
            "number": batch["number"],
            "batch_digest": batch["digest"],
        }
        for batch in plan["batches"]
    ]
    stage_count = len(stages) + int(plan["requires_synthesis"])
    completed = []
    results = {}
    require_unique_provider_sessions(
        entry["payload"] for entry in evidence if entry["kind"] == "native_agent"
    )
    for position, entry in enumerate(evidence):
        if entry["kind"] == "native_agent":
            result = entry["payload"]
            results.setdefault(result["intent_id"], []).append((position, entry))

    def stage_at(index):
        if index < len(stages):
            return stages[index]
        if index < stage_count:
            return {
                **route_binding,
                "kind": "synthesis",
                "batches_digest": native.digest(
                    [entry["reference"] for entry in completed]
                ),
            }
        raise FactoryCoverageError(
            "Factory review attempted another stage after completing its plan."
        )

    prior_result_position = -1
    prior_end = None
    operations = set()
    for index, (position, entry) in enumerate(stage_dispatches(evidence, binding)):
        stage = stage_at(index)
        if position <= prior_result_position:
            raise FactoryCoverageError(
                "Factory review stages must follow their preceding results."
            )
        intent_id = str(entry["operation_id"])
        intent = native.validate_native_artifact("native_intent", entry["payload"])
        session = intent["data"]["session"]
        manifest = session["manifest"]
        descriptor = intent["data"]["factory"]
        if (
            descriptor.get("review_stage") != stage
            or descriptor["specification_id"] != binding["specification_id"]
            or descriptor["specification_digest"] != binding["specification_digest"]
            or descriptor["round"] != binding["round"]
            or intent["context_digest"] != binding["context_digest"]
            or str(intent["data"]["workspace_id"]) != str(workspace_id)
            or descriptor["input_digest"] != manifest["context_digest"]
            or manifest["source_digest"] != binding["source_digest"]
            or manifest["run_id"] != binding["run_id"]
            or manifest.get("visual_inputs_digest")
            != expected_visual_inputs(
                binding["role"], visual["document"]["payload"] if visual else None
            )
            or manifest["operation_id"] in operations
        ):
            raise FactoryCoverageError(
                "Factory review stage differs from its immutable planned inputs."
            )
        operations.add(manifest["operation_id"])
        completed_result = results.get(intent_id, [])
        if len(completed_result) != 1:
            raise FactoryCoverageError(
                "Factory review stage requires its one successful native result."
            )
        prior_result_position, result_entry = completed_result[0]
        result = native.validate_native_artifact(
            "native_agent", result_entry["payload"]
        )
        receipt = result["receipt"]
        if (
            prior_result_position <= position
            or result["successful"] is not True
            or "review_report" not in result
            or result.get("report_digest") != native.digest(result["review_report"])
            or receipt["run_id"] != binding["run_id"]
            or receipt["operation_id"] != manifest["operation_id"]
            or receipt["execution_identity"] != session["execution_identity"]
            or not receipt["started_at"]
            or not receipt["ended_at"]
            or prior_end is not None
            and receipt["started_at"] < prior_end
            or receipt["source_digest"] != binding["source_digest"]
            or receipt["export_digest"] != binding["source_digest"]
            or result["agent_version"] != session["agent_version"]
        ):
            raise FactoryCoverageError(
                "Factory review stage lacks its matching protected native result."
            )
        report = validate_review_report(result["review_report"], stage["kind"])
        require_review_criteria(
            report, criterion_ids, complete=stage["kind"] != "batch"
        )
        prior_end = receipt["ended_at"]
        completed.append(
            {
                "intent": intent,
                "result": result,
                "reference": coverage_receipt(
                    stage, intent_id, str(result_entry["operation_id"]), result
                ),
            }
        )
    next_stage = stage_at(len(completed)) if len(completed) < stage_count else None
    return route_binding, next_stage, completed


def verify_review_coverage(
    document,
    *,
    workspace,
    workspace_id,
    routing,
    checks,
    visual,
    evidence,
    criterion_ids=None,
    coverage_required=False,
):
    coverage = document["payload"].get("review_coverage")
    plan = staged_plan(workspace, coverage_required=coverage_required)
    if plan is None:
        if coverage is not None or any(
            "review_stage" in entry["payload"]["data"]["factory"]
            for _, entry in stage_dispatches(evidence, document)
        ):
            raise FactoryCoverageError(
                "Factory review coverage differs from the frozen workspace plan."
            )
        return []
    if plan["requires_synthesis"] and coverage is None:
        raise FactoryCoverageError(
            "Batched review requires every planned batch and cross-file synthesis."
        )
    route_binding, next_stage, completed = review_stage_progress(
        document,
        workspace=workspace,
        workspace_id=workspace_id,
        routing=routing,
        checks=checks,
        visual=visual,
        evidence=evidence,
        criterion_ids=criterion_ids,
    )
    if next_stage is not None:
        raise FactoryCoverageError(
            "Factory review requires every planned stage to complete."
        )
    final = completed[-1]
    reference = final["reference"]
    if any(
        document["execution"][key] != reference[key]
        for key in ("intent_id", "result_id", "operation_id")
    ):
        raise FactoryCoverageError(
            "Factory review differs from its final native receipt."
        )
    if not plan["requires_synthesis"]:
        if document["payload"] != final["result"]["review_report"]:
            raise FactoryCoverageError(
                "Factory review differs from its protected single-batch report."
            )
        require_review_criteria(
            document["payload"], frozenset(criterion_ids), complete=True
        )
        return completed
    batches = completed[:-1]
    if coverage != {
        "schema_version": 1,
        **route_binding,
        "batches": [entry["reference"] for entry in batches],
        "synthesis": reference,
    }:
        raise FactoryCoverageError(
            "Factory review coverage differs from its ordered native receipts."
        )
    combined = combine_review_reports(
        [entry["result"]["review_report"] for entry in batches],
        final["result"]["review_report"],
    )
    if document["payload"] != {**combined, "review_coverage": coverage}:
        raise FactoryCoverageError(
            "Factory review differs from its completed batch and synthesis findings."
        )
    require_review_criteria(combined, frozenset(criterion_ids), complete=True)
    return completed
