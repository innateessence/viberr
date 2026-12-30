"""Bind Automatic checks to one accepted baseline and one committed candidate."""

from datetime import datetime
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
