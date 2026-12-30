"""Bind Automatic checks to one accepted baseline and one committed candidate."""

from datetime import datetime
import math
from uuid import UUID, uuid5

from viberr_executor.artifacts import unpack
from viberr_executor.build_downloads import SETUP_WAIT_REASONS, DownloadExit
from viberr_executor.build_plan import parse_build_plan, validate_locks
from viberr_executor.contracts import Manifest, Rejected, canonical, digest, sha256
from viberr_executor.dynamic_build import (
    BUILD_WAITING_EXPORT_ERROR,
    SETUP_PROFILE_ID,
    context_document,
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


def matches_intake_tool_receipt(receipt, context, worker_boot):
    return (
        receipt.get("source_digest") == context["source_digest"]
        and receipt.get("policy_digest") == context["policy_digest"]
        and receipt.get("worker_boot") == worker_boot
    )


def setup_failure_phase(reason):
    from viberr_executor.dynamic_build import VALIDATION_PROFILE_ID
    from viberr_executor.tool_resolution import TOOL_RESOLUTION_PROFILE_ID

    return {
        "release_unavailable": ("setup", TOOL_RESOLUTION_PROFILE_ID),
        "launcher_missing": ("validation", VALIDATION_PROFILE_ID),
    }[reason]


def setup_failure_policy(correction):
    from .factory_contract import PROJECT_SETUP_FAILURE

    proof = correction["proof"]
    if correction["reason"] == PROJECT_SETUP_FAILURE:
        return proof["result"]["project_setup_binding"]["policy_digest"]
    if correction["reason"] == "release_unavailable":
        return proof["resolution_context"]["proposal"]["policy_digest"]
    return proof["result"]["environment_preparation"]["binding"]["policy_digest"]


def verify_setup_failure(correction):
    from .factory_contract import PROJECT_SETUP_FAILURE

    if correction["reason"] == PROJECT_SETUP_FAILURE:
        from .project_setup import verify_project_setup_failure

        verify_project_setup_failure(correction)
        return

    from viberr_executor.dynamic_build import (
        PREPARATION_LAUNCHER_MISSING,
        preparation_binding,
    )
    from viberr_executor.tool_resolution import check_tool_resolution_context
    from viberr_executor.tool_resolution_task import (
        TOOL_RELEASE_MISSING_EXIT,
        TOOL_WAIT_REASONS,
    )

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
    phase, profile = setup_failure_phase(correction["reason"])
    exit_code, reason = (
        (21, PREPARATION_LAUNCHER_MISSING)
        if launcher
        else (TOOL_RELEASE_MISSING_EXIT, TOOL_WAIT_REASONS[TOOL_RELEASE_MISSING_EXIT])
    )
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
        or result["wait_reason"] != reason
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
        preparation_binding(report["binding"])
    else:
        context = proof["resolution_context"]
        check_tool_resolution_context(context, identity["binding_digest"])
        if (
            "proposal" not in context
            or digest(canonical(context)) != manifest["context_digest"]
        ):
            raise Rejected(
                "Automatic setup failure differs from its frozen resolution context."
            )


def corrected_tool_requests(original, revised):
    from .automatic import AutomaticChecksError, proposed_tool_requests

    if revised.get("verdict") != "accept":
        if revised.get("questions_about") == "automatic_checks":
            return None
        raise AutomaticChecksError(
            "Unresolved Automatic setup correction requires an environment question."
        )
    original_checks = original["automatic_checks"]
    revised_checks = revised.get("automatic_checks")
    if (
        not isinstance(revised_checks, dict)
        or {key: value for key, value in original.items() if key != "automatic_checks"}
        != {key: value for key, value in revised.items() if key != "automatic_checks"}
        or {
            key: value
            for key, value in original_checks.items()
            if key != "tool_requests"
        }
        != {
            key: value
            for key, value in revised_checks.items()
            if key != "tool_requests"
        }
    ):
        raise AutomaticChecksError(
            "Automatic setup correction changed the original intake requirements or checks."
        )
    requests = proposed_tool_requests(revised_checks)
    if not requests or requests == proposed_tool_requests(original_checks):
        raise AutomaticChecksError(
            "Automatic setup correction must revise the tool requirements.", "waiting"
        )
    return requests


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


def plan_digests(plan):
    if (
        not isinstance(plan, dict)
        or type(plan.get("schema_version")) is not int
        or plan["schema_version"] != 2
    ):
        raise Rejected("Automatic checks require an evidence-bearing v2 build plan.")
    parsed = parse_build_plan(plan)
    return parsed, {
        "plan_digest": digest(canonical(plan)),
        "checks_digest": digest(canonical(plan["checks"])),
        "input_paths_digest": digest(
            canonical(sorted(lock.path for lock in parsed.locks))
        ),
    }


def automatic_context(
    plan,
    binding,
    setup_operation_id=None,
    build_outputs=None,
    *,
    scoped_tool_count=None,
):
    return canonical(
        context_document(
            plan,
            binding["execution_identity"]["binding_digest"],
            setup_operation_id,
            native_binding={key: binding[key] for key in BINDING_KEYS},
            build_outputs=build_outputs,
            scoped_tool_count=scoped_tool_count,
        )
    )


def authorize_automatic_profiles(policy, profiles):
    setup, validation = profiles
    limits = {
        "cpu": policy.cpu_limit,
        "memory_mb": policy.memory_mb,
        "pids": policy.pids_limit,
        "workspace_mb": policy.workspace_mb,
    }
    if setup.limits.__dict__ != limits or validation.limits.__dict__ != limits:
        raise Rejected(
            "Automatic checks require the configured worker resource limits."
        )
    if not set(setup.network_hosts) <= set(policy.network_hosts):
        raise Rejected(
            "The frozen policy does not authorize Automatic setup package hosts."
        )


def prepare_automatic(
    client,
    session,
    source,
    profile,
    plan,
    baseline,
    capabilities,
    deadline,
    *,
    scoped_tool_count=None,
):
    parsed, digests = plan_digests(plan)
    validate_locks(parsed, unpack(source.archive))
    binding = automatic_binding(
        {
            "commit_sha": source.commit_sha,
            "tree_sha": source.tree_sha,
            "baseline_digest": baseline,
            **digests,
            "execution_identity": {key: capabilities.get(key) for key in IDENTITY_KEYS},
        },
        source.tree_sha,
    )
    session.update(automatic=binding, automatic_plan=plan)
    if client.upload("source", source.archive)["sha256"] != source.digest:
        raise Rejected("Executor upload differs from the committed Automatic source.")
    setup_id = str(uuid5(UUID(session["attempt_id"]), "setup"))
    for check, fixed in zip(profile.check_ids, profile.executor_profiles()):
        setup = fixed.profile_id == SETUP_PROFILE_ID
        context = automatic_context(
            plan,
            binding,
            None if setup else setup_id,
            None if setup else session.get("build_outputs"),
            scoped_tool_count=scoped_tool_count,
        )
        context_digest = digest(context)
        if client.upload("context", context)["sha256"] != context_digest:
            raise Rejected("Executor upload differs from the frozen Automatic context.")
        manifest = {
            "schema_version": 1,
            "run_id": session["run_id"],
            "operation_id": str(uuid5(UUID(session["attempt_id"]), check)),
            "profile_id": fixed.profile_id,
            "profile_digest": fixed.digest,
            "source_digest": source.digest,
            "context_digest": context_digest,
            "phase": fixed.phase,
            "limits": fixed.limits.__dict__,
            "deadline": deadline,
            "network_hosts": list(fixed.network_hosts),
        }
        Manifest.parse(manifest, fixed)
        check_worker(client.prepare(manifest), manifest, binding)
        session["operations"].append({"id": check, "manifest": manifest})
    return session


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


def checked_plan(session, *, metadata_only):
    binding = automatic_binding(session["automatic"], session["tree_sha"])
    if metadata_only:
        return None
    plan = session["automatic_plan"]
    _, digests = plan_digests(plan)
    if any(binding[key] != value for key, value in digests.items()):
        raise Rejected("Saved Automatic build plan changed after preparation.")
    return plan


def setup_wait_is_environment(result, deadline):
    exit_code = result.get("exit_code")
    started_at, ended_at = result.get("started_at"), result.get("ended_at")
    return (
        type(exit_code) is int
        and exit_code in (DownloadExit.UNAVAILABLE, DownloadExit.WORKSPACE)
        and result.get("export_error") == BUILD_WAITING_EXPORT_ERROR
        and result.get("wait_reason") == SETUP_WAIT_REASONS[exit_code]
        and result.get("canceled") is False
        and result.get("timed_out") is False
        and result.get("log_truncated") is False
        and {
            "error",
            "artifact",
            "dynamic_build",
            "automatic_checks",
            "tool_resolution",
        }.isdisjoint(result)
        and type(started_at) in (int, float)
        and type(ended_at) in (int, float)
        and 0 < started_at <= ended_at < deadline
    )


def automatic_outcome(entry, observed, binding, plan):
    """Read the protected setup or verification result before accepting the exit status."""
    from viberr_executor.automatic_evidence import (
        parse_report,
        report_for,
        require_plan_report,
        validate_report,
    )

    result = observed["result"]
    if result.get("execution_identity") != binding["execution_identity"]:
        raise Rejected("Automatic result belongs to another worker boot.")
    if (
        observed.get("descendants_terminated") is not True
        or result.get("terminated") is not True
    ):
        raise Rejected("Automatic operation termination is unconfirmed.")
    if observed.get("receipt_digest") != digest(
        canonical(
            {
                "manifest": entry["manifest"],
                "result": result,
                "boot": binding["execution_identity"]["worker_boot"],
            }
        )
    ):
        raise Rejected("Automatic operation differs from its sealed worker receipt.")

    deadline = datetime.fromisoformat(entry["manifest"]["deadline"]).timestamp()
    if entry["id"] == "setup":
        build = result.get("dynamic_build")
        if (
            isinstance(build, dict)
            and build.get("plan_digest") == binding["plan_digest"]
        ):
            return {}
        reason = result.get("wait_reason")
        if (
            type(result.get("exit_code")) is int
            and result["exit_code"] == 0
            and not reason
            and not result.get("export_error")
        ):
            return {
                "state": "failed",
                "automatic_blocker": "Automatic setup has no matching protected build receipt.",
            }
        return {
            "state": "waiting",
            "environment_blocker": setup_wait_is_environment(result, deadline),
            "automatic_blocker": (
                reason
                if isinstance(reason, str) and 0 < len(reason) <= 500
                else (
                    "Automatic setup did not complete within the worker's environment and resource limits."
                )
            ),
        }

    if result.get("canceled") is True:
        return {
            "state": "failed",
            "automatic_blocker": "The Automatic verification operation was canceled.",
        }

    ended_at = result.get("ended_at")
    if result.get("canceled") is False and (
        result.get("timed_out") is True
        or (type(ended_at) in {int, float} and deadline <= ended_at < float("inf"))
    ):
        return {
            "state": "waiting",
            "automatic_blocker": "The Automatic validation stage deadline expired before verification completed.",
        }

    arguments = {
        "source_digest": entry["manifest"]["source_digest"],
        "plan_digest": binding["plan_digest"],
    }
    report = result.get("automatic_checks")
    if report is not None:
        try:
            details = parse_report(report, **arguments)
            parsed = parse_build_plan(plan)
            require_plan_report(details, parsed)
            if details["tools"] != report_for(parsed, **arguments)["tools"]:
                raise Rejected(
                    "Automatic evidence does not identify the pinned build tools."
                )
            if details["state"] == "passed":
                validate_report(details, **arguments)
            return {"state": details["state"], "automatic_checks": details}
        except (Rejected, TypeError, ValueError, KeyError):
            return {
                "state": "failed",
                "automatic_blocker": "Protected Automatic check results did not match the frozen build plan.",
            }

    reason = result.get("wait_reason")
    if isinstance(reason, str) and 0 < len(reason) <= 500:
        return {"state": "waiting", "automatic_blocker": reason}
    return {
        "state": "failed",
        "automatic_blocker": "The worker returned no protected Automatic check evidence.",
    }
