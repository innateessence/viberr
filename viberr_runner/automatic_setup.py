"""Operate the source-bound setup sandbox through the existing native journal."""

from datetime import datetime, timezone
from uuid import uuid4

from viberr_executor.contracts import Manifest, Rejected, canonical, digest

from .automatic import AutomaticChecksError
from .native_automatic import check_worker
from .recovery import ReconciliationRequired


def sealed_result(observed, entry):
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
    return result


def conclusive_preparation_exit(result, entry, exit_code):
    deadline = datetime.fromisoformat(entry["manifest"]["deadline"]).timestamp()
    return (
        type(result.get("exit_code")) is int
        and result["exit_code"] == exit_code
        and result.get("timed_out") is False
        and result.get("canceled") is False
        and result.get("log_truncated") is False
        and not result.get("error")
        and type(result.get("started_at")) in (int, float)
        and type(result.get("ended_at")) in (int, float)
        and 0 < result["started_at"] <= result["ended_at"] < deadline
    )


def preparation_operation(
    host,
    entry,
    source,
    identity,
    profile,
    document,
    deadline,
    capabilities,
    *,
    announce=True,
    network_hosts=None,
    require_presence=False,
):
    context = canonical(document)
    binding = {
        "source_digest": source.digest,
        "context_digest": digest(context),
        "profile_digest": profile.digest,
        "network_hosts": (
            list(profile.network_hosts) if network_hosts is None else network_hosts
        ),
    }
    if "manifest" in entry:
        manifest = entry["manifest"]
        if (
            manifest["run_id"] != host.run_id
            or any(manifest.get(key) != value for key, value in binding.items())
            or entry["execution_identity"] != identity
            or datetime.fromisoformat(manifest["deadline"]) != deadline
        ):
            raise ReconciliationRequired(
                "The original Automatic environment preparation inputs changed."
            )
    else:
        if deadline <= datetime.now(timezone.utc):
            raise AutomaticChecksError(
                "The Automatic environment allowance expired before preparation.",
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
        }
        Manifest.parse(manifest, profile)
        entry.update(manifest=manifest, execution_identity=identity)
        host.save()
    operation_id = manifest["operation_id"]
    if not entry.get("prepared"):
        if deadline <= datetime.now(timezone.utc):
            raise AutomaticChecksError(
                "The Automatic environment allowance expired before preparation.",
                "waiting",
            )
        if capabilities.get("accepting_work") is not True:
            return None
        host.resources.reserve(host.run_id, operation_id)
        for kind, content in (("source", source.archive), ("context", context)):
            if host.executor.upload(kind, content)["sha256"] != digest(content):
                raise ReconciliationRequired(
                    "Automatic environment upload differs from its frozen input."
                )
        check_worker(host.executor.prepare(manifest), manifest, entry)
        host.resources.operation(host.run_id, manifest, kind=profile.phase)
        entry["prepared"] = True
        host.save()
    observed = host.executor.status(operation_id)
    try:
        check_worker(observed, manifest, entry)
    except Rejected as exc:
        if require_presence:
            raise ReconciliationRequired(str(exc)) from None
        raise
    if observed["state"] == "exited":
        return observed
    if require_presence and entry.get("receipt_digest"):
        raise ReconciliationRequired(
            "A completed project setup operation lost its terminal receipt."
        )
    if observed["state"] == "not-started":
        if require_presence:
            resources = host.resources.load(host.run_id)
            present = host.resources.verify_presence(
                resources, operation_id, host.executor
            )
            if present["state"] != "not-started":
                raise ReconciliationRequired(
                    "Project setup dispatch remains uncertain."
                )
            if capabilities.get("accepting_work") is not True:
                return None
        if deadline <= datetime.now(timezone.utc):
            raise AutomaticChecksError(
                "The Automatic environment allowance expired before dispatch.",
                "waiting",
            )
        if not host.checkpoint(force_source=True):
            return None
        host.resources.dispatch(host.run_id, operation_id)
        host.executor.start(operation_id)
    elif observed["state"] != "running":
        raise ReconciliationRequired(
            "Automatic environment preparation is uncertain. Retain its original operation."
        )
    first_status = not entry.get("reported_running")
    if announce:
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


def current_preparation(entry, operation_id=None, *, dispatched=None):
    for candidate in reversed(entry.get("operations", [])):
        if not candidate.get("prepared"):
            continue
        identity = candidate["manifest"]["operation_id"]
        if (operation_id is None or operation_id == identity) and (
            dispatched is None or identity in dispatched
        ):
            return candidate
    return None
