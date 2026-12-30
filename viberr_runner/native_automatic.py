"""Read archived Automatic proofs and compare authenticated worker identity."""

from datetime import datetime
import math
from viberr_executor.contracts import (
    BUILD_WAITING_EXPORT_ERROR,
    Rejected,
    canonical,
    digest,
    sha256,
)

from .native_contract import sha, validate_execution_identity

IDENTITY_KEYS = (
    "runtime",
    "protocol_version",
    "instance_id",
    "worker_boot",
    "binding_digest",
)
BINDING_KEYS = ("commit_sha", "tree_sha", "baseline_digest")
SETUP_RESULT_FIELDS = {
    "schema_version",
    "run_id",
    "operation_id",
    "execution_identity",
    "exit_code",
    "terminated",
    "timed_out",
    "canceled",
    "log_truncated",
    "started_at",
    "ended_at",
    "log_digest",
    "log_bytes",
    "build_resources",
    "wait_reason",
    "export_error",
}


def setup_failure_phase(reason):
    return {
        "release_unavailable": ("setup", "dynamic-tool-resolution", 28),
        "launcher_missing": ("validation", "dynamic-build-validation", 21),
    }[reason]


def verify_setup_failure(correction):
    from .factory_contract import PROJECT_SETUP_FAILURE

    if correction["reason"] == PROJECT_SETUP_FAILURE:
        from .project_setup import verify_project_setup_failure

        verify_project_setup_failure(correction)
        return

    from .native_contract import manifest as native_manifest

    proof = correction["proof"]
    launcher = correction["reason"] == "launcher_missing"
    expected = (
        {"manifest", "result"}
        if launcher
        else {"manifest", "result", "resolution_context"}
    )
    if not isinstance(proof, dict) or proof.keys() != expected:
        raise Rejected("Record the exact protected Automatic setup proof.")
    manifest = native_manifest(proof["manifest"])
    result = proof["result"]
    if not isinstance(result, dict) or result.keys() != SETUP_RESULT_FIELDS | (
        {"environment_preparation"} if launcher else set()
    ):
        raise Rejected("Automatic setup failure has an unexpected protected result.")
    identity = validate_execution_identity(result["execution_identity"])
    phase, profile, exit_code = setup_failure_phase(correction["reason"])
    reason = result["wait_reason"]
    started, ended = result["started_at"], result["ended_at"]
    if (
        type(result["schema_version"]) is not int
        or result["schema_version"] != 1
        or manifest["phase"] != phase
        or manifest["profile_id"] != profile
        or manifest["operation_id"] != correction["operation_id"]
        or manifest["deadline"] != correction["deadline"]
        or (result["run_id"], result["operation_id"])
        != (manifest["run_id"], manifest["operation_id"])
        or type(result["exit_code"]) is not int
        or result["exit_code"] != exit_code
        or not isinstance(reason, str)
        or not 0 < len(reason) <= 500
        or not reason.isprintable()
        or result["export_error"] != BUILD_WAITING_EXPORT_ERROR
        or result["terminated"] is not True
        or any(
            result[key] is not False
            for key in ("timed_out", "canceled", "log_truncated")
        )
        or any(
            type(value) not in (int, float) or not math.isfinite(value)
            for value in (started, ended)
        )
        or not 0
        < started
        <= ended
        < datetime.fromisoformat(manifest["deadline"]).timestamp()
        or correction["receipt_digest"]
        != digest(
            canonical(
                {
                    "manifest": manifest,
                    "result": result,
                    "boot": identity["worker_boot"],
                }
            )
        )
    ):
        raise Rejected(
            "Automatic setup correction requires a matching protected worker failure."
        )
    sha256(result["log_digest"])
    resources = result["build_resources"]
    if (
        not isinstance(resources, dict)
        or resources.keys()
        != {
            "samples",
            "cgroup_memory_sampled_peak_bytes",
            "workspace_sampled_peak_bytes",
        }
        or any(
            type(value) is not int or not 0 <= value < 2**63
            for value in (*resources.values(), result["log_bytes"])
        )
    ):
        raise Rejected("Automatic setup failure has invalid resource evidence.")
    if launcher:
        report = result["environment_preparation"]
        if (
            not isinstance(report, dict)
            or report.keys()
            != {
                "schema_version",
                "source_digest",
                "plan_digest",
                "binding",
                "state",
                "reason",
            }
            or type(report["schema_version"]) is not int
            or report["schema_version"] != 1
            or report["source_digest"] != manifest["source_digest"]
            or report["state"] != "waiting"
            or report["reason"] != reason
            or manifest["network_hosts"]
        ):
            raise Rejected(
                "The launcher failure lacks its offline preparation evidence."
            )
        sha256(report["plan_digest"])
        sha256(report["binding"]["proposal_digest"])
        sha256(report["binding"]["policy_digest"])
    else:
        context = proof["resolution_context"]
        if (
            context["worker_binding"] != identity["binding_digest"]
            or digest(canonical(context)) != manifest["context_digest"]
        ):
            raise Rejected(
                "Automatic setup failure differs from its frozen resolution context."
            )
        sha256(context["proposal"]["proposal_digest"])
        sha256(context["proposal"]["policy_digest"])


def automatic_binding(value, tree_sha):
    if not isinstance(value, dict) or set(value) != {
        *BINDING_KEYS,
        "plan_digest",
        "checks_digest",
        "input_paths_digest",
        "execution_identity",
    }:
        raise Rejected(
            "Automatic validation requires the frozen candidate and baseline binding."
        )
    if value["tree_sha"] != tree_sha:
        raise Rejected("Automatic validation belongs to another committed tree.")
    for key in ("commit_sha", "tree_sha"):
        sha(value[key], git=True)
    for key in (
        "baseline_digest",
        "plan_digest",
        "checks_digest",
        "input_paths_digest",
    ):
        sha256(value[key])
    validate_execution_identity(value["execution_identity"])
    return value


def check_worker(observed, manifest, binding):
    identity = binding["execution_identity"]
    if (
        observed.get("operation_id") != manifest["operation_id"]
        or observed.get("execution_identity") != identity
        or observed.get("worker_boot") != identity["worker_boot"]
    ):
        raise Rejected(
            "Automatic operation belongs to another worker boot or operation."
        )
