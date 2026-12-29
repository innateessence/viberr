"""Bind each required visual check to protected evidence for the candidate."""

from .browser_receipts import validate_binding, validate_worker_binding
from .factory_routing import visual_requirements
from .native_contract import (
    NativeContractError,
    receipt_passed,
    sha,
    validate_native_artifact,
    validate_receipt,
)
from .platform_verification import (
    PLATFORMS,
    PLATFORM_NAMES,
    PlatformVerificationError,
    require_platform_checks,
)


class VisualEvidenceError(ValueError):
    pass


class PlatformRendererUnavailable(VisualEvidenceError):
    def __init__(self, platforms):
        names = " and ".join(PLATFORM_NAMES[platform] for platform in sorted(platforms))
        super().__init__(
            f"Required {names} screen verification is unavailable. "
            "Qualify a compatible offline renderer on the worker before requeuing."
        )


def require_platform_renderers(platforms):
    if platforms:
        raise PlatformRendererUnavailable(platforms)


def require_workspace_platform_verification(workspace, proposal):
    require_platform_renderers(
        PLATFORMS.intersection(workspace.get("factory_visual_paths", {}))
    )
    platforms = workspace.get("factory_platforms", ())
    if not platforms:
        return
    if proposal is None:
        names = " and ".join(PLATFORM_NAMES[platform] for platform in platforms)
        raise PlatformVerificationError(
            f"{names} verification requires the Automatic validation profile."
        )
    require_platform_checks(platforms, proposal["checks"])


def expected_visual_inputs(role, payload):
    if role not in {"reviewer-ux", "reviewer-ui"} or payload is None:
        return None
    from viberr_executor.contracts import visual_inputs_digest

    references = {}
    if "web" in payload:
        browser = payload["web"]
        references["browser_capture"] = {
            "operation_id": browser["worker_binding"]["operation_id"],
            "archive_digest": browser["archive_digest"],
        }
    if "native" in payload:
        references["native_capture"] = payload["native"]
    return visual_inputs_digest(references)


def require_supported_visuals(routing):
    required = visual_requirements(routing)
    require_platform_renderers(PLATFORMS.intersection(required))
    if "unknown" in required:
        raise VisualEvidenceError(
            "Required visual coverage could not be determined from the inspected change. "
            "Register the affected paths for web or native review in the project factory settings."
        )
    return required


def native_reference(validation, binding, *, client=None):
    try:
        validate_native_artifact("native_validation", validation)
        if (
            validation["purpose"] != "independent"
            or validation["state"] != "passed"
            or validation["run_id"] != binding["run_id"]
            or validation["source_digest"] != binding["source_digest"]
            or validation["tree_sha"] != binding["tree_sha"]
            or validation["automatic"]["commit_sha"] != binding["head_sha"]
        ):
            raise ValueError
        from viberr_executor.automatic_evidence import native_output

        capture = native_output(validation["automatic_checks"])
        if capture is None:
            raise ValueError
        receipt = next(
            entry["receipt"]
            for entry in validation["checks"]
            if entry["id"] == "automatic"
        )
    except (NativeContractError, KeyError, TypeError, ValueError, StopIteration):
        raise VisualEvidenceError(
            "Required native visual proof is missing. The exact candidate must pass an "
            "independent Automatic check with one reproducible native-x11 capture on the registered worker."
        ) from None
    if client is not None:
        from viberr_executor.client import ExecutorUnavailable

        try:
            report, _ = client.native_result(receipt["operation_id"])
        except ExecutorUnavailable as exc:
            raise VisualEvidenceError(
                "Required native capture is unavailable from its verified worker."
            ) from exc
        try:
            sha(report.get("receipt_digest"))
        except (NativeContractError, AttributeError):
            raise VisualEvidenceError(
                "Native capture lacks its sealed worker receipt."
            ) from None
        if {key: value for key, value in report.items() if key != "receipt_digest"} != {
            **{key: receipt[key] for key in ("operation_id", "execution_identity")},
            **{key: binding[key] for key in ("run_id", "source_digest", "tree_sha")},
            "commit_sha": binding["head_sha"],
            "evidence": capture,
            "result_digest": receipt["receipt_digest"],
        }:
            raise VisualEvidenceError(
                "Required native capture differs from the protected candidate receipt."
            )
    return {
        "operation_id": receipt["operation_id"],
        "artifact_digest": capture["sha256"],
    }


def require_visual_record(routing, payload, binding):
    required = require_supported_visuals(routing)
    if set(payload) != set(required):
        raise VisualEvidenceError(
            "Visual evidence must cover every routed web and native requirement."
        )
    if "web" in payload:
        web = payload["web"]
        receipt = web["receipt"]
        validate_receipt(receipt)
        source = validate_binding(web["source_binding"])
        worker = validate_worker_binding(web["worker_binding"])
        if (
            receipt["run_id"] != binding["run_id"]
            or receipt["source_digest"] != binding["source_digest"]
            or receipt["export_digest"] != binding["source_digest"]
            or any(
                receipt[key] != worker[key]
                for key in ("run_id", "operation_id", "execution_identity")
            )
            or source["source_digest"] != binding["source_digest"]
            or source["tree_sha"] != binding["tree_sha"]
            or source["revision"] != binding["head_sha"]
            or source["browser_image"] != source["application_image"]
            or not receipt_passed(receipt)
        ):
            raise VisualEvidenceError(
                "Required browser proof differs from the current successful candidate capture."
            )
