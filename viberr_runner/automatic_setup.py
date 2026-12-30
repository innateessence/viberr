"""Prepare the Automatic toolchain before the accepted intake can dispatch edits."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from viberr_executor.build_downloads import SETUP_WAIT_REASONS, DownloadExit
from viberr_executor.contracts import Manifest, Rejected, canonical, digest
from viberr_executor.dynamic_build import BUILD_WAITING_EXPORT_ERROR

from .automatic import (
    AutomaticChecksError,
    AutomaticEnvironmentError,
    with_resolved_tools,
)
from .native_automatic import IDENTITY_KEYS, authorize_automatic_profiles, check_worker
from .native_contract import validate_execution_identity
from .recovery import ReconciliationRequired


def resolution_observation(observed, entry, requests, junit_tools):
    from viberr_executor.tool_resolution import validate_tool_resolution

    manifest = entry["manifest"]
    identity = entry["execution_identity"]
    result = observed.get("result")
    if (
        not isinstance(result, dict)
        or result.get("execution_identity") != identity
        or result.get("run_id") != manifest["run_id"]
        or result.get("operation_id") != manifest["operation_id"]
        or observed.get("descendants_terminated") is not True
        or result.get("terminated") is not True
        or observed.get("receipt_digest")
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
        raise ReconciliationRequired(
            "Automatic tool setup differs from its sealed worker receipt."
        )
    if (
        type(result.get("exit_code")) is not int
        or result["exit_code"] != 0
        or result.get("canceled") is not False
        or result.get("timed_out") is not False
        or result.get("export_error")
        or result.get("wait_reason")
    ):
        reason = result.get("wait_reason")
        if (
            not isinstance(reason, str)
            or not 0 < len(reason) <= 500
            or not reason.isprintable()
        ):
            reason = "Automatic tool setup did not complete within the worker's limits."
        if (
            type(result.get("exit_code")) is int
            and result["exit_code"] == DownloadExit.WORKSPACE
            and result.get("canceled") is False
            and result.get("timed_out") is False
            and result.get("export_error") == BUILD_WAITING_EXPORT_ERROR
            and reason == SETUP_WAIT_REASONS[DownloadExit.WORKSPACE]
            and not {"error", "artifact", "tool_resolution"} & result.keys()
        ):
            raise AutomaticEnvironmentError(reason)
        if result.get("canceled") is True:
            reason = "Automatic tool setup was canceled."
        elif result.get("timed_out") is True:
            reason = "The Automatic tool setup allowance expired during preparation."
        raise AutomaticChecksError(reason, "waiting")
    try:
        return validate_tool_resolution(
            result.get("tool_resolution"), requests, junit_tools=junit_tools
        )
    except Rejected:
        raise ReconciliationRequired(
            "The worker did not return verified packages for the original tool requests."
        ) from None


def prepare_intake_tools(host, entry, source, proposal, requests, capabilities):
    from viberr_executor.build_plan import junit_tool_path
    from viberr_executor.tool_resolution import (
        ToolUnavailable,
        parse_tool_requests,
        tool_resolution_catalog,
        tool_resolution_context,
        tool_resolution_hosts,
        tool_resolution_profile,
    )

    identity = {key: capabilities.get(key) for key in IDENTITY_KEYS}
    validate_execution_identity(identity)
    if (
        identity["binding_digest"]
        != host.native["context"]["document"]["runtime_binding_digest"]
    ):
        raise ReconciliationRequired(
            "Automatic tool setup requires the pinned worker boot."
        )
    if entry and entry["execution_identity"] != identity:
        raise ReconciliationRequired(
            "Preserve the original Automatic tool setup worker boot."
        )
    if capabilities.get("qualified") is not True:
        raise AutomaticEnvironmentError(
            "Qualify the isolated worker before resolving Automatic tools."
        )
    profiles = host.selected_profile.executor_profiles()
    try:
        authorize_automatic_profiles(host.policy, profiles)
    except Rejected as exc:
        raise AutomaticEnvironmentError(str(exc)) from None
    profile = tool_resolution_profile(capabilities["image_digest"], profiles[0].limits)
    if not any(
        item == {**profile.data(), "profile_digest": profile.digest}
        for item in capabilities["profiles"]
    ):
        raise AutomaticEnvironmentError(
            "The qualified worker does not support Automatic tool resolution."
        )
    tool_limit = len(tool_resolution_catalog())
    if len(requests) > tool_limit:
        raise AutomaticEnvironmentError(
            f"This worker can prepare at most {tool_limit} distinct tool releases at once."
        )
    try:
        requests = parse_tool_requests(requests)
        required_hosts = tool_resolution_hosts(requests)
    except ToolUnavailable as exc:
        raise AutomaticEnvironmentError(str(exc)) from None
    except Rejected as exc:
        raise AutomaticChecksError(str(exc)) from None
    if not set(required_hosts) <= set(host.policy.network_hosts):
        raise AutomaticEnvironmentError(
            "The frozen execution policy does not authorize the requested tools' publishers."
        )
    junit_tools = sorted(
        {
            junit_tool_path(check["argv"][0])
            for check in proposal["checks"]
            if any(output["kind"] == "junit" for output in check["evidence"])
        }
    )
    context = canonical(
        tool_resolution_context(
            requests, identity["binding_digest"], junit_tools=junit_tools
        )
    )
    binding = {
        "source_digest": source.digest,
        "context_digest": digest(context),
        "profile_digest": profile.digest,
    }
    proposal_digest = digest(canonical(proposal))
    if entry:
        manifest = entry["manifest"]
        if (
            manifest["run_id"] != host.run_id
            or any(manifest[key] != value for key, value in binding.items())
            or entry["proposal_digest"] != proposal_digest
        ):
            raise ReconciliationRequired(
                "The original Automatic tool setup inputs changed."
            )
    else:
        now = datetime.now(timezone.utc)
        allowance = min(3600, host.snapshot["global"]["validation_timeout_seconds"])
        deadline = min(
            datetime.fromisoformat(host.native["deadline"]),
            now + timedelta(seconds=allowance),
        )
        if deadline <= now:
            raise AutomaticChecksError(
                "The Automatic tool setup allowance expired before preparation.",
                "waiting",
            )
        manifest = {
            "schema_version": 1,
            "run_id": host.run_id,
            "operation_id": str(uuid4()),
            "profile_id": profile.profile_id,
            **binding,
            "phase": profile.phase,
            "limits": profile.data()["limits"],
            "deadline": deadline.isoformat(),
            "network_hosts": list(profile.network_hosts),
        }
        Manifest.parse(manifest, profile)
        entry.update(
            manifest=manifest,
            execution_identity=identity,
            proposal_digest=proposal_digest,
        )
        host.save()
    operation_id = manifest["operation_id"]
    if not entry.get("prepared"):
        if datetime.fromisoformat(manifest["deadline"]) <= datetime.now(timezone.utc):
            raise AutomaticChecksError(
                "The Automatic tool setup allowance expired before preparation.",
                "waiting",
            )
        if capabilities.get("accepting_work") is not True:
            return None
        host.resources.reserve(host.run_id, operation_id)
        for kind, content in (("source", source.archive), ("context", context)):
            if host.executor.upload(kind, content)["sha256"] != digest(content):
                raise ReconciliationRequired(
                    "Automatic tool setup upload differs from its frozen input."
                )
        check_worker(host.executor.prepare(manifest), manifest, entry)
        host.resources.operation(host.run_id, manifest, kind="setup")
        entry["prepared"] = True
        host.save()
    observed = host.executor.status(operation_id)
    check_worker(observed, manifest, entry)
    if observed["state"] == "exited":
        packages = resolution_observation(observed, entry, requests, junit_tools)
        return with_resolved_tools(
            proposal,
            packages,
            {
                "operation_id": operation_id,
                "source_digest": source.digest,
                "catalog_digest": observed["result"]["tool_resolution"][
                    "catalog_digest"
                ],
                "receipt_digest": observed["receipt_digest"],
                "packages_digest": digest(canonical(packages)),
            },
        )
    if observed["state"] == "not-started":
        if datetime.fromisoformat(manifest["deadline"]) <= datetime.now(timezone.utc):
            raise AutomaticChecksError(
                "The Automatic tool setup allowance expired before dispatch.", "waiting"
            )
        if not host.checkpoint(force_source=True):
            return None
        host.resources.dispatch(host.run_id, operation_id)
        host.executor.start(operation_id)
    elif observed["state"] != "running":
        raise ReconciliationRequired(
            "Automatic tool setup is uncertain; retain its original operation."
        )
    first_status = not entry.get("reported_running")
    host.status(
        "intake",
        factory_role="intake",
        detail="setup",
        validation_status="running",
        force=first_status,
    )
    if first_status:
        entry["reported_running"] = True
        host.save()
    return None
