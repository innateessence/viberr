"""Bounded factory role documents; these do not grant execution authority."""

from copy import deepcopy
import json
import math
import re
from uuid import UUID

from . import native_contract as native
from .automatic import AutomaticChecksError, validate_automatic_checks
from .browser_receipts import validate_binding, validate_worker_binding
from .factory_routing import SURFACES, SURFACE_REVIEWERS, visual_requirements
from .reference_docs import ReferenceError, validate_selection

MAX_ARTIFACT_BYTES = 256 * 1024
MAX_DEPTH = 20
MAX_ROUND = 100
MAX_EXECUTION_TIMESTAMP = 253402300799
MAX_REVIEW_REPORT_BYTES = 12 * 1024
REVIEW_RESULT_FIELDS = {"verdict", "findings", "coverage"}
REVIEW_RECEIPT_FIELDS = {
    "intent_id",
    "result_id",
    "operation_id",
    "receipt_digest",
    "result_digest",
}
REVIEW_INPUT_FIELDS = {"plan_digest", "inputs_digest", "routing_id", "routing_digest"}
REVIEWERS = {"reviewer-code", "reviewer-security", "reviewer-ux", "reviewer-ui"}
AGENT_ROLES = {"intake", "specification", "build", "decision"} | REVIEWERS
ROLES = AGENT_ROLES | {"checks", "routing", "visual"}
PUBLICATION_ACTIONS = {"fix", "implement", "update"}
PUBLICATION_AREAS = {
    "automation": "automation",
    "build": "build and dependency setup",
    "configuration": "configuration",
    "data": "data handling",
    "docs": "documentation",
    "general": "project behavior",
    "integration": "platform integration",
    "native-ui": "native interface",
    "protocol": "protocol handling",
    "security": "security controls",
    "tests": "test coverage",
    "web-ui": "web interface",
}
PUBLICATION_VERIFICATION = {
    "browser": "Verify the affected behavior in the target browser.",
    "ci": "Verify the change in the required external CI environment.",
    "device": "Verify the affected behavior on physical hardware.",
    "external-service": "Verify the affected behavior against the target external service.",
    "maintainer": "Ask a maintainer to confirm the remaining acceptance criteria.",
    "other": "Confirm the remaining acceptance criteria with the appropriate verifier.",
}
FIELDS = {
    "schema_version",
    "run_id",
    "operation_id",
    "role",
    "round",
    "context_id",
    "context_digest",
    "specification_id",
    "specification_digest",
    "source_digest",
    "tree_sha",
    "base_sha",
    "head_sha",
    "configuration_digest",
    "payload",
}
EXECUTION_FIELDS = {
    "intent_id",
    "result_id",
    "adapter",
    "model",
    "agent_version",
    "session_id",
    "operation_id",
    "execution_identity",
    "input_source_digest",
    "input_digest",
    "prompt_digest",
    "started_at",
    "ended_at",
}
PROJECT_SETUP_FAILURE = "project_setup_command_failed"
MAX_PROJECT_SETUP_CORRECTION_BYTES = 48 * 1024
SETUP_CORRECTION_REASONS = {
    "release_unavailable": "The approved publisher did not have a release matching a requested tool version.",
    "launcher_missing": "The verified packages did not supply a launcher required by the frozen checks.",
    PROJECT_SETUP_FAILURE: "An offline project setup command failed.",
}


class FactoryContractError(ValueError):
    pass


def repair_limit(snapshot, policy_limit):
    factory = snapshot.get("effective", {}).get("factory", {})
    if factory.get("enabled") is not True:
        return min(2, policy_limit)
    configured = factory.get("max_repairs", policy_limit)
    if type(configured) is not int or not 0 <= configured <= 10:
        raise FactoryContractError("Frozen factory repair limit is invalid.")
    return min(2, policy_limit, configured)


def repairs_used(native):
    return native["attempt"] + int("intake_setup_correction" in native)


def identifier(value):
    if not isinstance(value, str):
        raise FactoryContractError("Factory identifiers must be UUID strings.")
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise FactoryContractError("Use canonical factory UUID identifiers.") from None
    return value


def sha(value, *, git=False, empty=False):
    if empty and value == "":
        return value
    pattern = r"[a-f0-9]{40}|[a-f0-9]{64}" if git else r"[a-f0-9]{64}"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise FactoryContractError("Factory source and document digests are invalid.")
    return value


def text(value, *, empty=False, limit=10000):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise FactoryContractError("Factory text must be bounded Unicode strings.")
    if not empty and not value.strip():
        raise FactoryContractError("Factory text cannot be empty.")
    return value


def bounded(value, depth=0):
    if depth > MAX_DEPTH:
        raise FactoryContractError("Reduce factory JSON nesting.")
    if value is None or type(value) is bool or type(value) is int:
        return
    if type(value) is float and math.isfinite(value):
        return
    if isinstance(value, str):
        text(value, empty=True, limit=MAX_ARTIFACT_BYTES)
        return
    if isinstance(value, list):
        if len(value) > 1000:
            raise FactoryContractError("Reduce factory JSON array size.")
        for item in value:
            bounded(item, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 1000:
            raise FactoryContractError("Reduce factory JSON object size.")
        for key, item in value.items():
            text(key, limit=200)
            bounded(item, depth + 1)
        return
    raise FactoryContractError("Factory artifacts require finite JSON values.")


def text_list(value, *, empty=True, limit=100):
    if not isinstance(value, list) or len(value) > limit or not empty and not value:
        raise FactoryContractError("Factory fields require bounded lists.")
    for item in value:
        text(item)
    return value


def criteria(value):
    if not isinstance(value, list) or not value or len(value) > 100:
        raise FactoryContractError("Record bounded, testable acceptance criteria.")
    identities = []
    for index, item in enumerate(value):
        if isinstance(item, str):
            text(item)
            identities.append(f"criterion-{index + 1}")
            continue
        if not isinstance(item, dict):
            raise FactoryContractError(
                "Acceptance criteria require text or identified objects."
            )
        identities.append(text(item.get("id"), limit=100))
        text(item.get("description", item.get("text")))
    if len(set(identities)) != len(identities):
        raise FactoryContractError("Acceptance criterion IDs must be unique.")
    return identities


def execution(value):
    if not isinstance(value, dict) or set(value) != EXECUTION_FIELDS:
        raise FactoryContractError(
            "Record the complete native role execution identity."
        )
    for key in ("intent_id", "result_id", "operation_id"):
        identifier(value[key])
    if value["adapter"] not in {"codex", "claude", "opencode"}:
        raise FactoryContractError("Choose a registered native role backend.")
    for key in ("model", "agent_version", "session_id"):
        text(value[key], limit=200)
    for key in ("input_source_digest", "input_digest", "prompt_digest"):
        sha(value[key])
    try:
        native.validate_execution_identity(value["execution_identity"])
    except native.NativeContractError as exc:
        raise FactoryContractError(str(exc)) from None
    for key in ("started_at", "ended_at"):
        number = value[key]
        if (
            type(number) not in {int, float}
            or not 0 <= number <= MAX_EXECUTION_TIMESTAMP
        ):
            raise FactoryContractError(
                "Record actual finite native execution timestamps."
            )
    if value["ended_at"] < value["started_at"]:
        raise FactoryContractError("Native role ended before it started.")


def validate_role_intent(value):
    expected = {
        "role",
        "round",
        "prompt_digest",
        "input_digest",
    }
    if isinstance(value, dict) and "specification_id" in value:
        expected.update({"specification_id", "specification_digest"})
    if isinstance(value, dict) and "review_stage" in value:
        expected.add("review_stage")
    if isinstance(value, dict) and "setup_correction" in value:
        expected.add("setup_correction")
    if not isinstance(value, dict) or set(value) != expected:
        raise FactoryContractError("Record the exact factory role dispatch descriptor.")
    if value["role"] not in AGENT_ROLES:
        raise FactoryContractError("Only native agent roles have dispatch descriptors.")
    if type(value["round"]) is not int or not 1 <= value["round"] <= MAX_ROUND:
        raise FactoryContractError(
            "Factory dispatch requires a bounded positive round."
        )
    sha(value["prompt_digest"])
    sha(value["input_digest"])
    if "specification_id" in value:
        if value["specification_id"] is None:
            if value["specification_digest"] != "":
                raise FactoryContractError(
                    "Unbound factory dispatch cannot name a specification digest."
                )
        else:
            identifier(value["specification_id"])
            sha(value["specification_digest"])
    if "review_stage" in value:
        if value["role"] not in REVIEWERS or not value.get("specification_id"):
            raise FactoryContractError(
                "A staged review requires a reviewer and frozen specification."
            )
        validate_review_stage(value["review_stage"])
    if "setup_correction" in value:
        if value["role"] != "intake" or value.get("specification_id") is not None:
            raise FactoryContractError(
                "Only initial intake can correct Automatic setup."
            )
        validate_setup_correction(value["setup_correction"])
    return deepcopy(value)


def validate_setup_correction(value):
    from .native_automatic import verify_setup_failure

    if not isinstance(value, dict) or set(value) != {
        "original_result_id",
        "operation_id",
        "receipt_digest",
        "reason",
        "deadline",
        "proof",
    }:
        raise FactoryContractError("Record the original Automatic setup failure.")
    identifier(value["original_result_id"])
    identifier(value["operation_id"])
    sha(value["receipt_digest"])
    if (
        not isinstance(value["reason"], str)
        or value["reason"] not in SETUP_CORRECTION_REASONS
    ):
        raise FactoryContractError(
            "Automatic setup failure does not permit correction."
        )
    native.timestamp(value["deadline"])
    if (
        value["reason"] == PROJECT_SETUP_FAILURE
        and len(native.canonical(value)) > MAX_PROJECT_SETUP_CORRECTION_BYTES
    ):
        raise FactoryContractError(
            "Project setup correction evidence exceeds its reporting limit."
        )
    try:
        verify_setup_failure(value)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise FactoryContractError(
            "Automatic setup correction requires the original protected failure."
        ) from None
    return deepcopy(value)


def validate_review_stage(value):
    from .review_batches import MAX_REVIEW_BATCHES

    common = REVIEW_INPUT_FIELDS | {"kind"}
    if not isinstance(value, dict):
        raise FactoryContractError("Record a bounded factory review stage.")
    if value.get("kind") in {"batch", "single"} and set(value) == common | {
        "number",
        "batch_digest",
    }:
        if (
            type(value["number"]) is not int
            or not 1 <= value["number"] <= MAX_REVIEW_BATCHES
            or value["kind"] == "single"
            and value["number"] != 1
        ):
            raise FactoryContractError("Record the planned review batch number.")
        sha(value["batch_digest"])
    elif value.get("kind") == "synthesis" and set(value) == common | {"batches_digest"}:
        sha(value["batches_digest"])
    else:
        raise FactoryContractError(
            "Record the exact single, batch or synthesis dispatch binding."
        )
    identifier(value["routing_id"])
    for key in ("plan_digest", "inputs_digest", "routing_digest"):
        sha(value[key])


def validate_review_report(report, kind):
    if kind not in {"single", "batch", "synthesis"}:
        raise FactoryContractError("Choose a single, batch or synthesis review report.")
    fields = REVIEW_RESULT_FIELDS | (
        {"summary", "references"} if kind == "batch" else set()
    )
    confirms_visual = (
        isinstance(report, dict) and "visual_impact" in report and kind != "batch"
    )
    if confirms_visual:
        fields = fields | {"visual_impact"}
    if not isinstance(report, dict) or set(report) != fields:
        raise FactoryContractError("Review stage must use the exact result schema.")
    bounded(report)
    validate_payload("reviewer-ui" if confirms_visual else "reviewer-code", report)
    if (
        report["verdict"] == "pass"
        and report["findings"]
        or (report["verdict"] != "pass" and not report["findings"])
    ):
        raise FactoryContractError(
            "A review stage verdict must agree with its findings."
        )
    if len(set(report["coverage"])) != len(report["coverage"]):
        raise FactoryContractError("Review stage criterion IDs must be unique.")
    if any(
        set(finding) != {"id", "summary", "evidence", "criterion_ids"}
        for finding in report["findings"]
    ):
        raise FactoryContractError("Review findings must use the exact result schema.")
    if kind == "batch":
        text(report["summary"], limit=2000)
        paths = text_list(report["references"], limit=24)
        if len(set(paths)) != len(paths) or any(
            len(path) > 4096
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            for path in paths
        ):
            raise FactoryContractError(
                "Review references must be unique repository-relative paths."
            )
    if len(native.canonical(report)) > MAX_REVIEW_REPORT_BYTES:
        raise FactoryContractError("Review stage output exceeds its byte limit.")
    return report


def combine_review_reports(batch_reports, synthesis_report):
    validate_review_report(synthesis_report, "synthesis")
    verdict = synthesis_report["verdict"]
    findings = []
    stages = [
        (f"batch-{number}", report)
        for number, report in enumerate(batch_reports, start=1)
    ]
    for prefix, report in [*stages, ("synthesis", synthesis_report)]:
        if prefix != "synthesis":
            validate_review_report(report, "batch")
        if (
            report["verdict"] == "blocked"
            or report["verdict"] == "changes"
            and verdict == "pass"
        ):
            verdict = report["verdict"]
        for finding in report["findings"]:
            identity = f"{prefix}:{finding['id']}"
            if len(identity) > 100:
                identity = identity[:75] + ":" + native.digest(identity)[:24]
            findings.append({**finding, "id": identity})
    if len(findings) > 100:
        raise FactoryContractError(
            "Complete review findings exceed the factory artifact finding limit."
        )
    return {
        "verdict": verdict,
        "findings": findings,
        "coverage": synthesis_report["coverage"],
        **(
            {"visual_impact": "none"}
            if verdict == "pass" and synthesis_report.get("visual_impact") == "none"
            else {}
        ),
    }


def coverage_receipt(stage, intent_id, result_id, native_agent):
    receipt = native_agent["receipt"]
    return {
        "intent_id": intent_id,
        "result_id": result_id,
        "operation_id": receipt["operation_id"],
        "receipt_digest": native.digest(receipt),
        "result_digest": native.digest(native_agent),
        **(
            {"number": stage["number"], "batch_digest": stage["batch_digest"]}
            if stage["kind"] in {"single", "batch"}
            else {}
        ),
    }


def validate_review_coverage(value, *, plan=None, routing=None, final_execution=None):
    from .review_batches import MAX_REVIEW_BATCHES, REVIEW_COVERAGE_VERSION

    if (
        not isinstance(value, dict)
        or set(value)
        != REVIEW_INPUT_FIELDS | {"schema_version", "batches", "synthesis"}
        or type(value["schema_version"]) is not int
        or value["schema_version"] != REVIEW_COVERAGE_VERSION
        or not isinstance(value["batches"], list)
        or not 2 <= len(value["batches"]) <= MAX_REVIEW_BATCHES
    ):
        raise FactoryContractError(
            "Record every batch and the mandatory review synthesis."
        )
    identifier(value["routing_id"])
    for key in ("plan_digest", "inputs_digest", "routing_digest"):
        sha(value[key])
    batches = value["batches"]
    for number, receipt in enumerate(batches, start=1):
        if (
            not isinstance(receipt, dict)
            or set(receipt) != REVIEW_RECEIPT_FIELDS | {"number", "batch_digest"}
            or type(receipt["number"]) is not int
            or receipt["number"] != number
        ):
            raise FactoryContractError(
                "Review batch receipts must be complete and ordered."
            )
        sha(receipt["batch_digest"])
    synthesis = value["synthesis"]
    if not isinstance(synthesis, dict) or set(synthesis) != REVIEW_RECEIPT_FIELDS:
        raise FactoryContractError("Record the complete review synthesis receipt.")
    receipts = [*batches, synthesis]
    for key in ("intent_id", "result_id", "operation_id"):
        identities = [identifier(receipt[key]) for receipt in receipts]
        if len(identities) != len(set(identities)):
            raise FactoryContractError(
                "Review stages require distinct native operations and receipts."
            )
    for receipt in receipts:
        sha(receipt["result_digest"])
        sha(receipt["receipt_digest"])
    if plan is not None and (
        value["plan_digest"] != plan["manifest_digest"]
        or [
            {"number": record["number"], "digest": record["batch_digest"]}
            for record in batches
        ]
        != plan["batches"]
    ):
        raise FactoryContractError(
            "Review coverage differs from the frozen candidate batch plan."
        )
    if routing is not None and (value["routing_id"], value["routing_digest"]) != (
        routing["id"],
        routing["digest"],
    ):
        raise FactoryContractError(
            "Review coverage belongs to different routing evidence."
        )
    if final_execution is not None and any(
        synthesis[key] != final_execution[key]
        for key in ("intent_id", "result_id", "operation_id")
    ):
        raise FactoryContractError(
            "Final reviewer evidence must come from the synthesis execution."
        )


def validate_reference_receipts(urls, payload):
    try:
        selected = validate_selection(urls, payload.get("required_references", []))
    except ReferenceError:
        raise FactoryContractError(
            "Intake must select up to three distinct approved documentation reference IDs."
        ) from None
    receipts = payload.get("documentation")
    if not selected and "documentation" not in payload:
        return
    if (
        payload.get("verdict") != "accept"
        or not selected
        or not isinstance(receipts, list)
        or len(receipts) != len(selected)
    ):
        raise FactoryContractError(
            "Accepted intake requires every selected documentation receipt."
        )
    for url, receipt in zip(selected, receipts, strict=True):
        if (
            not isinstance(receipt, dict)
            or set(receipt) != {"url", "sha256", "text_sha256"}
            or receipt["url"] != url
        ):
            raise FactoryContractError(
                "Intake documentation receipts must match the approved references."
            )
        sha(receipt["sha256"])
        sha(receipt["text_sha256"])


def validate_publication_scope(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"action", "area", "pending_verification"}
        or not isinstance(value["action"], str)
        or value["action"] not in PUBLICATION_ACTIONS
        or not isinstance(value["area"], str)
        or value["area"] not in PUBLICATION_AREAS
    ):
        raise FactoryContractError("Invalid intake publication scope.")
    validate_pending_verification(value["pending_verification"])
    return value


def validate_pending_verification(value):
    pending = text_list(value, limit=len(PUBLICATION_VERIFICATION))
    if (
        len(set(pending)) != len(pending)
        or set(pending) - PUBLICATION_VERIFICATION.keys()
    ):
        raise FactoryContractError("Invalid pending verification choices.")


def validate_payload(role, payload):
    if not isinstance(payload, dict):
        raise FactoryContractError("Factory role payload must be an object.")
    if "visual_impact" in payload and (
        role != "reviewer-ui"
        or payload.get("verdict") != "pass"
        or payload["visual_impact"] != "none"
    ):
        raise FactoryContractError(
            "Only a passing UI review can confirm no visual impact."
        )
    if role != "intake" and {"required_references", "documentation"} & payload.keys():
        raise FactoryContractError(
            "Only intake can select and record documentation references."
        )
    if "publication" in payload:
        if role != "intake" or payload.get("verdict") != "accept":
            raise FactoryContractError(
                "Only accepted intake can describe publication scope."
            )
        validate_publication_scope(payload["publication"])
    if "pending_verification" in payload:
        if role != "decision" or payload.get("verdict") != "ready":
            raise FactoryContractError(
                "Only a ready decision can report remaining verification."
            )
        validate_pending_verification(payload["pending_verification"])
    if role == "intake":
        if payload.get("verdict") not in {"accept", "needs_info", "reject"}:
            raise FactoryContractError("Unknown intake verdict.")
        for field in ("scope", "rationale"):
            text(payload.get(field))
        if payload["verdict"] == "accept":
            criteria(payload.get("criteria"))
        text_list(payload.get("questions"))
        if payload["verdict"] == "needs_info" and not payload["questions"]:
            raise FactoryContractError(
                "Needs-information intake requires concrete questions."
            )
        if "questions_about" in payload and (
            payload["verdict"] != "needs_info"
            or payload["questions_about"] != "automatic_checks"
        ):
            raise FactoryContractError(
                "Automatic checks questions require a needs-information verdict."
            )
        if payload["verdict"] != "accept" and (
            payload.get("required_references", []) != [] or "documentation" in payload
        ):
            raise FactoryContractError(
                "Only accepted intake can select documentation references."
            )
    elif role == "specification":
        criteria(payload.get("criteria"))
        text(payload.get("scope"))
        text_list(payload.get("exclusions"))
        text_list(payload.get("verification"), empty=False)
    elif role == "build":
        text(payload.get("summary"))
        if (
            not isinstance(payload.get("criteria"), (list, dict))
            or not payload["criteria"]
        ):
            raise FactoryContractError("Map build changes to the acceptance criteria.")
    elif role == "routing":
        required = text_list(payload.get("required_reviewers"), empty=False, limit=4)
        if len(set(required)) != len(required) or not set(required) <= REVIEWERS:
            raise FactoryContractError("Unknown or duplicate factory reviewer.")
        if "reviewer-code" not in required:
            raise FactoryContractError("Code review is always required.")
        sha(payload.get("rule_digest"))
        for field in ("paths_digest", "settings_digest"):
            if field in payload:
                sha(payload[field])
        if "visual_requirements" in payload:
            visual_requirements(payload)
    elif role == "visual":
        if not payload or set(payload) - {"web", "native"}:
            raise FactoryContractError("Record the required candidate visual evidence.")
        if "web" in payload:
            record = payload["web"]
            if not isinstance(record, dict) or set(record) != {
                "receipt",
                "archive_digest",
                "report_digest",
                "source_binding",
                "worker_binding",
            }:
                raise FactoryContractError(
                    "Record the protected browser capture receipt."
                )
            sha(record["archive_digest"])
            sha(record["report_digest"])
            native.validate_receipt(record["receipt"])
            validate_binding(record["source_binding"])
            validate_worker_binding(record["worker_binding"])
        if "native" in payload:
            record = payload["native"]
            if not isinstance(record, dict) or set(record) != {
                "operation_id",
                "artifact_digest",
            }:
                raise FactoryContractError(
                    "Record the protected native capture reference."
                )
            identifier(record["operation_id"])
            sha(record["artifact_digest"])
    elif role == "checks":
        if "workspace_id" in payload:
            identifier(payload["workspace_id"])
            if (
                set(payload) != {"workspace_id", "state"}
                or payload["state"] != "failed"
            ):
                raise FactoryContractError(
                    "Missing verification inputs require a failed workspace check."
                )
        else:
            identifier(payload.get("validation_id"))
            if payload.get("state") not in {"passed", "failed"}:
                raise FactoryContractError("Record the actual validation state.")
    elif role in REVIEWERS:
        if payload.get("verdict") not in {"pass", "changes", "blocked"}:
            raise FactoryContractError("Unknown reviewer verdict.")
        findings = payload.get("findings")
        if not isinstance(findings, list) or len(findings) > 100:
            raise FactoryContractError("Record bounded reviewer findings.")
        identities = []
        for finding in findings:
            if not isinstance(finding, dict):
                raise FactoryContractError("Findings must be identified objects.")
            identities.append(text(finding.get("id"), limit=100))
            text(finding.get("summary"))
            text_list(finding.get("evidence"), empty=False)
            text_list(finding.get("criterion_ids"))
        if len(set(identities)) != len(identities):
            raise FactoryContractError("Finding IDs must be unique.")
        text_list(payload.get("coverage"))
        if "review_coverage" in payload:
            validate_review_coverage(payload["review_coverage"])
    elif role == "decision":
        if set(payload) - {"pending_verification"} != {
            "verdict",
            "rationale",
            "artifact_ids",
        }:
            raise FactoryContractError("Decision must use the exact result schema.")
        if payload.get("verdict") not in {"ready", "unresolved"}:
            raise FactoryContractError("Unknown readiness decision.")
        text(payload.get("rationale"))
        for identity in text_list(payload.get("artifact_ids"), empty=False):
            identifier(identity)
    if role in {"intake", "routing"}:
        if payload.get("risk") not in {"low", "medium", "high"}:
            raise FactoryContractError("Record a known risk level.")
        allowed = SURFACES if role == "intake" else SURFACE_REVIEWERS
        surfaces = text_list(payload.get("surfaces"), limit=len(allowed))
        if not set(surfaces) <= set(allowed) or len(set(surfaces)) != len(surfaces):
            raise FactoryContractError("Unknown or duplicate affected surface.")


def validate_artifact(value):
    try:
        bounded(value)
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(encoded) > MAX_ARTIFACT_BYTES:
            raise FactoryContractError("Factory artifact exceeds its byte limit.")
        if not isinstance(value, dict) or value.get("role") not in ROLES:
            raise FactoryContractError("Record a registered factory role.")
        role = value["role"]
        expected = FIELDS | ({"execution"} if role in AGENT_ROLES else set())
        if (
            set(value) != expected
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
        ):
            raise FactoryContractError(
                "Record the exact version-1 factory artifact envelope."
            )
        for key in ("run_id", "operation_id", "context_id"):
            identifier(value[key])
        if type(value["round"]) is not int or not 1 <= value["round"] <= MAX_ROUND:
            raise FactoryContractError(
                "Factory round must be a bounded positive integer."
            )
        for key in ("context_digest", "source_digest", "configuration_digest"):
            sha(value[key])
        for key in ("tree_sha", "base_sha"):
            sha(value[key], git=True)
        sha(value["head_sha"], git=True, empty=True)
        if value["specification_id"] is None:
            if value["specification_digest"] != "" or role not in {
                "intake",
                "specification",
            }:
                raise FactoryContractError(
                    "Only intake/specification may lack a prior specification."
                )
        else:
            identifier(value["specification_id"])
            sha(value["specification_digest"])
        if role in AGENT_ROLES:
            execution(value["execution"])
        validate_payload(role, value["payload"])
        if role in REVIEWERS and "review_coverage" in value["payload"]:
            expected_review = (
                REVIEW_RESULT_FIELDS
                | {"review_coverage"}
                | ({"visual_impact"} & value["payload"].keys())
            )
            if set(value["payload"]) != expected_review:
                raise FactoryContractError(
                    "Final review must use the exact result schema."
                )
            validate_review_coverage(
                value["payload"]["review_coverage"], final_execution=value["execution"]
            )
        if role == "intake" and "automatic_checks" in value["payload"]:
            if value["payload"]["verdict"] != "accept":
                raise FactoryContractError(
                    "Only accepted intake freezes Automatic checks."
                )
            try:
                validate_automatic_checks(value["payload"]["automatic_checks"])
            except AutomaticChecksError as exc:
                raise FactoryContractError(str(exc)) from None
        if "project_setup" in value["payload"]:
            from .project_setup import validate_project_setup_baseline

            if (
                role != "intake"
                or value["payload"].get("verdict") != "accept"
                or "automatic_checks" in value["payload"]
            ):
                raise FactoryContractError(
                    "Only accepted intake can freeze a project setup baseline."
                )
            validate_project_setup_baseline(value["payload"]["project_setup"])
    except (UnicodeError, RecursionError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, FactoryContractError):
            raise
        raise FactoryContractError("Invalid finite factory artifact.") from None
    return deepcopy(value)


def artifact_document(**values):
    return validate_artifact({"schema_version": 1, **values})
