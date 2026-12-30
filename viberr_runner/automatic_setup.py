"""Prepare the Automatic toolchain before the accepted intake can dispatch edits."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from viberr_executor.build_downloads import SETUP_WAIT_REASONS, DownloadExit
from viberr_executor.build_plan import MAX_DOWNLOAD_BYTES, parse_build_plan
from viberr_executor.contracts import Manifest, Rejected, canonical, digest
from viberr_executor.dynamic_build import (
    BUILD_WAITING_EXPORT_ERROR,
    PREPARATION_LAUNCHER_MISSING,
    PREPARATION_MAVEN_MISSING,
    context_document,
    plan_hosts,
    preparation_report,
)
from viberr_executor.tool_resolution_jvm import MAX_MAVEN_ROUNDS, maven_identities
from viberr_executor.tool_resolution_jvm_download import validate_maven_pins
from viberr_executor.tool_resolution_task import (
    TOOL_RELEASE_MISSING_EXIT,
    TOOL_WAIT_REASONS,
)

from .automatic import (
    AutomaticChecksError,
    AutomaticEnvironmentError,
    baseline_digest,
    committed_tool_pins,
    dependency_inputs,
    freeze_automatic_checks,
    resolve_packages,
    with_resolved_tools,
)
from .native_automatic import IDENTITY_KEYS, authorize_automatic_profiles, check_worker
from .native_contract import validate_execution_identity
from .recovery import ReconciliationRequired


class PreparationCorrection(AutomaticChecksError):
    def __init__(self, message, reason, entry, observed):
        super().__init__(message, "waiting")
        self.setup_failure = {
            "operation_id": entry["manifest"]["operation_id"],
            "receipt_digest": observed["receipt_digest"],
            "reason": reason,
            "deadline": entry["manifest"]["deadline"],
        }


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


def resolution_observation(observed, entry, requests, junit_tools):
    from viberr_executor.tool_resolution import validate_tool_resolution

    result = sealed_result(observed, entry)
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


def preparation_authority(host, entry, capabilities):
    identity = {key: capabilities.get(key) for key in IDENTITY_KEYS}
    validate_execution_identity(identity)
    frozen_context = host.native["context"]["document"]
    if identity["binding_digest"] != frozen_context["runtime_binding_digest"]:
        raise ReconciliationRequired(
            "Automatic tool setup requires the pinned worker boot."
        )
    if "manifest" in entry and entry["execution_identity"] != identity:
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
    if frozen_context["policy_digest"] != host.policy.digest:
        raise ReconciliationRequired(
            "Automatic setup requires the original execution policy."
        )
    return identity, profiles


def preparation_deadline(host, entry, proposal_digest):
    if "manifest" in entry:
        if entry["proposal_digest"] != proposal_digest:
            raise ReconciliationRequired(
                "The original Automatic tool proposal changed."
            )
        return datetime.fromisoformat(entry["manifest"]["deadline"])
    now = datetime.now(timezone.utc)
    allowance = min(3600, host.snapshot["global"]["validation_timeout_seconds"])
    deadline = min(
        datetime.fromisoformat(host.native["deadline"]),
        now + timedelta(seconds=allowance),
    )
    if "deadline" in entry:
        pinned = datetime.fromisoformat(entry["deadline"])
        if pinned > deadline:
            raise ReconciliationRequired(
                "The original Automatic preparation allowance changed."
            )
        deadline = pinned
    entry["proposal_digest"] = proposal_digest
    return deadline


def require_preparation_profiles(capabilities, profiles):
    for profile in profiles:
        if {**profile.data(), "profile_digest": profile.digest} not in capabilities[
            "profiles"
        ]:
            raise AutomaticEnvironmentError(
                "The qualified worker does not support Automatic environment preparation."
            )


def prepare_intake_tools(
    host,
    entry,
    source,
    proposal,
    requests,
    capabilities,
    *,
    announce=True,
    expected_tool_pins=None,
):
    from viberr_executor.build_plan import junit_tool_path
    from viberr_executor.tool_resolution import (
        ToolUnavailable,
        parse_tool_requests,
        tool_resolution_context,
        tool_resolution_hosts,
        tool_resolution_profile,
    )

    identity, profiles = preparation_authority(host, entry, capabilities)
    try:
        requests = parse_tool_requests(requests)
        required_hosts = tool_resolution_hosts(requests)
    except ToolUnavailable as exc:
        raise AutomaticEnvironmentError(str(exc)) from None
    except Rejected as exc:
        raise AutomaticChecksError(str(exc)) from None
    resolution_profile = tool_resolution_profile(
        capabilities["image_digest"], profiles[0].limits
    )
    require_preparation_profiles(capabilities, (*profiles, resolution_profile))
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
    proposal_digest = digest(canonical(proposal))
    policy_digest = host.policy.digest
    deadline = preparation_deadline(host, entry, proposal_digest)
    context = tool_resolution_context(
        requests,
        identity["binding_digest"],
        junit_tools=junit_tools,
        proposal={"policy_digest": policy_digest, "proposal_digest": proposal_digest},
    )
    observed = preparation_operation(
        host,
        entry,
        source,
        identity,
        resolution_profile,
        context,
        deadline,
        capabilities,
        announce=announce,
    )
    if observed is None:
        return None
    try:
        packages = resolution_observation(observed, entry, requests, junit_tools)
    except AutomaticChecksError:
        result = observed["result"]
        reason = TOOL_WAIT_REASONS[TOOL_RELEASE_MISSING_EXIT]
        if (
            conclusive_preparation_exit(result, entry, TOOL_RELEASE_MISSING_EXIT)
            and result.get("wait_reason") == reason
            and result.get("export_error") == BUILD_WAITING_EXPORT_ERROR
            and not {"artifact", "tool_resolution"} & result.keys()
        ):
            raise PreparationCorrection(
                reason, "release_unavailable", entry, observed
            ) from None
        raise
    require_preparation_success(observed["result"], entry)
    if expected_tool_pins is not None and packages != expected_tool_pins:
        raise AutomaticChecksError(
            "The candidate toolchain differs from the original verified scoped packages.",
            "waiting",
        )
    operation_id = entry["manifest"]["operation_id"]
    binding = {
        "operation_id": operation_id,
        "source_digest": source.digest,
        "proposal_digest": entry["proposal_digest"],
        "policy_digest": policy_digest,
        "worker_boot": identity["worker_boot"],
    }
    request_digest = digest(canonical(requests))
    resolved = with_resolved_tools(
        proposal,
        packages,
        {
            **binding,
            "schema_version": 2,
            "request_digest": request_digest,
            "catalog_digest": observed["result"]["tool_resolution"]["catalog_digest"],
            "receipt_digest": observed["receipt_digest"],
            "packages_digest": digest(canonical(packages)),
        },
        binding=binding,
    )
    plan, parsed = preparation_plan(resolved, source)
    maven_pins = []
    maven_operations = []
    operation_id = binding["operation_id"]
    total_transferred = observed["result"]["tool_resolution"]["downloaded_bytes"]
    attempted_maven = set()
    for index in range(MAX_MAVEN_ROUNDS + 1):
        state = (
            entry
            if index == 0
            else entry.setdefault("jvm_rounds", {}).setdefault(str(index), {})
        )
        if not set(plan_hosts(parsed)) <= set(host.policy.network_hosts):
            raise AutomaticEnvironmentError(
                "The frozen policy does not authorize the required package publishers."
            )
        if index == 0 and (len(parsed.packages) > len(packages) or parsed.npm_projects):
            acquisition = state.setdefault("package_setup", {})
            document = context_document(plan, identity["binding_digest"])
            download = preparation_operation(
                host,
                acquisition,
                source,
                identity,
                profiles[0],
                document,
                deadline,
                capabilities,
                announce=announce,
            )
            if download is None:
                return None
            result = sealed_result(download, acquisition)
            require_preparation_success(result, acquisition)
            if result.get("dynamic_build", {}).get("plan_digest") != digest(
                canonical(plan)
            ):
                raise ReconciliationRequired(
                    "Automatic package setup did not verify the exact package plan."
                )
            operation_id = acquisition["manifest"]["operation_id"]
            total_transferred += result["dynamic_build"]["downloaded_bytes"]
        document = context_document(
            plan,
            identity["binding_digest"],
            operation_id,
            environment_preparation={
                "resolution_operation_id": binding["operation_id"],
                "resolution_receipt_digest": observed["receipt_digest"],
                "policy_digest": policy_digest,
                "proposal_digest": proposal_digest,
                "request_digest": request_digest,
                **({"maven_operations": maven_operations} if maven_operations else {}),
            },
        )
        preparation = state.setdefault("environment_preparation", {})
        offline = preparation_operation(
            host,
            preparation,
            source,
            identity,
            profiles[1],
            document,
            deadline,
            capabilities,
            announce=announce,
        )
        if offline is None:
            return None
        output = sealed_result(offline, preparation)
        plan_digest = digest(canonical(plan))
        proof = output.get("environment_preparation", {})
        if (missing := proof.get("maven_requests")) is not None:
            if (
                proof
                != preparation_report(
                    document,
                    source.digest,
                    plan_digest,
                    reason=PREPARATION_MAVEN_MISSING,
                    maven=missing,
                )
                or not conclusive_preparation_exit(output, preparation, 21)
                or output.get("wait_reason") != PREPARATION_MAVEN_MISSING
                or output.get("export_error") != BUILD_WAITING_EXPORT_ERROR
            ):
                raise ReconciliationRequired(
                    "Gradle dependency requests differ from the sealed offline proof."
                )
            if index == MAX_MAVEN_ROUNDS:
                raise AutomaticChecksError(
                    "The offline Gradle dependency round limit was reached.", "waiting"
                )
            current = {package.target for package in parsed.packages}
            pending = []
            for root, artifact in maven_identities(missing):
                key = root, artifact
                if key not in attempted_maven and artifact.target(root) not in current:
                    pending.append(
                        {"root": root, "origin": artifact.origin, "path": artifact.path}
                    )
                    attempted_maven.add(key)
            if not pending:
                names = sorted(
                    {
                        f"{artifact.name} {artifact.version}"
                        for _, artifact in maven_identities(missing)
                    }
                )
                raise AutomaticChecksError(
                    "Unavailable verified Maven artifacts: " + ", ".join(names[:3]),
                    "waiting",
                )
            if not {
                artifact.publisher[0] for _, artifact in maven_identities(pending)
            } <= set(host.policy.network_hosts):
                raise AutomaticEnvironmentError(
                    "The frozen policy does not authorize a required Maven publisher."
                )
            present = {package.sha256: package.size for package in parsed.packages}
            round = {
                "operation_id": preparation["manifest"]["operation_id"],
                "receipt_digest": offline["receipt_digest"],
                "remaining": min(
                    MAX_DOWNLOAD_BYTES - sum(present.values()),
                    MAX_DOWNLOAD_BYTES - total_transferred,
                ),
                "requests": pending,
            }
            if round["remaining"] <= 0:
                raise AutomaticChecksError(
                    "Gradle reached its cumulative Maven transfer limit.", "waiting"
                )
            fetch = state.setdefault("maven_resolution", {})
            publisher_document = {**context, "maven_round": round}
            acquisition_result = preparation_operation(
                host,
                fetch,
                source,
                identity,
                resolution_profile,
                publisher_document,
                deadline,
                capabilities,
                announce=announce,
            )
            if acquisition_result is None:
                return None
            acquired = sealed_result(acquisition_result, fetch)
            require_preparation_success(acquired, fetch)
            observation = acquired.get("maven_resolution", {})
            if observation.get("round") != round:
                raise ReconciliationRequired(
                    "Verified Maven artifacts differ from the offline dependency request."
                )
            transferred = observation.get("downloaded_bytes")
            if (
                type(transferred) is not int
                or not 0 <= transferred <= round["remaining"]
            ):
                raise ReconciliationRequired(
                    "Maven acquisition exceeded its validated transfer allowance."
                )
            total_transferred += transferred
            maven_operations = [
                *maven_operations,
                {
                    "operation_id": fetch["manifest"]["operation_id"],
                    "receipt_digest": acquisition_result["receipt_digest"],
                },
            ]
            attempted_maven.update(maven_identities(pending, include_module=True))
            pins = observation.get("packages")
            validate_maven_pins(pending, pins, remaining=round["remaining"])
            new = [pin for pin in pins if pin["target"] not in current]
            if not new:
                raise AutomaticChecksError(
                    "The approved Maven publishers did not provide the requested artifacts.",
                    "waiting",
                )
            maven_pins.extend(new)
            plan = {**plan, "packages": [*plan["packages"], *new]}
            parsed = parse_build_plan(plan, preparation=True)
            continue
        try:
            require_preparation_success(output, preparation)
        except AutomaticChecksError:
            expected = preparation_report(
                document,
                source.digest,
                plan_digest,
                reason=PREPARATION_LAUNCHER_MISSING,
            )
            if (
                proof == expected
                and output.get("wait_reason") == PREPARATION_LAUNCHER_MISSING
                and output.get("export_error") == BUILD_WAITING_EXPORT_ERROR
                and conclusive_preparation_exit(output, preparation, 21)
            ):
                raise PreparationCorrection(
                    PREPARATION_LAUNCHER_MISSING,
                    "launcher_missing",
                    preparation,
                    offline,
                ) from None
            raise
        if proof != preparation_report(document, source.digest, plan_digest):
            raise ReconciliationRequired(
                "The worker did not prove the requested environment offline."
            )
        if (
            preparation.get("receipt_digest", offline["receipt_digest"])
            != offline["receipt_digest"]
        ):
            raise ReconciliationRequired(
                "The original environment preparation proof changed."
            )
        if "receipt_digest" not in preparation:
            preparation["receipt_digest"] = offline["receipt_digest"]
            host.save()
        if maven_pins:
            resolved["jvm_resolution"] = {
                "packages": maven_pins,
                "packages_digest": digest(canonical(maven_pins)),
                "operation_id": preparation["manifest"]["operation_id"],
                "plan_digest": plan_digest,
                "policy_digest": policy_digest,
                "proposal_digest": proposal_digest,
                "worker_boot": identity["worker_boot"],
                "maven_operations": maven_operations,
                "receipt_digest": offline["receipt_digest"],
                "source_digest": source.digest,
            }
        if expected_tool_pins is None:
            resolved = prepare_intake_npm(
                host,
                entry,
                source,
                resolved,
                plan,
                identity,
                profiles,
                deadline,
                capabilities,
                document,
                preparation,
                total_transferred,
            )
        return resolved
    raise AssertionError("Gradle preparation exceeded its closed round limit")


def prepare_intake_npm(
    host,
    entry,
    source,
    resolved,
    plan,
    identity,
    profiles,
    deadline,
    capabilities,
    document,
    preparation,
    total_transferred,
):
    from .npm_prepare import (
        bind_generated_lock,
        bootstrap_project,
        prepare_generated_lock,
        verify_generated_lock,
    )

    project = bootstrap_project(resolved, source)
    if project is None:
        return resolved
    if "registry.npmjs.org" not in host.policy.network_hosts:
        raise AutomaticEnvironmentError(
            "The frozen policy does not authorize npm publisher metadata."
        )
    if total_transferred >= MAX_DOWNLOAD_BYTES:
        raise AutomaticChecksError(
            "npm requires room in the shared preparation transfer allowance.", "waiting"
        )
    base_probe_id = preparation["manifest"]["operation_id"]
    binding = document["environment_preparation"]
    reference = prepare_generated_lock(
        host,
        entry.setdefault("npm_bootstrap", {}),
        source,
        plan,
        project,
        identity,
        profiles,
        deadline,
        capabilities,
        document["setup_operation_id"],
        binding,
        base_probe_id,
    )
    if reference is None:
        return None
    reference = verify_generated_lock(
        host,
        entry.setdefault("npm_smoke", {}),
        source,
        plan,
        reference,
        identity,
        profiles,
        deadline,
        capabilities,
        binding,
        base_probe_id,
    )
    return None if reference is None else bind_generated_lock(resolved, reference)


def prepare_intake_pins(host, entry, source, proposal, capabilities):
    """Prove a fresh source-pinned environment without issuing a resolution receipt."""
    committed_tool_pins(proposal, source)
    frozen = freeze_automatic_checks(proposal, source)
    identity, profiles = preparation_authority(host, entry, capabilities)
    require_preparation_profiles(capabilities, profiles)
    plan, parsed = preparation_plan(frozen, source)
    if not set(plan_hosts(parsed)) <= set(host.policy.network_hosts):
        raise AutomaticEnvironmentError(
            "The frozen execution policy does not authorize the required package publishers."
        )
    proposal_digest = digest(canonical(proposal))
    deadline = preparation_deadline(host, entry, proposal_digest)
    native_binding = {
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "baseline_digest": baseline_digest(frozen),
    }
    acquisition = context_document(
        plan,
        identity["binding_digest"],
        native_binding=native_binding,
        scoped_tool_count=len(frozen["packages"]),
    )
    setup = preparation_operation(
        host, entry, source, identity, profiles[0], acquisition, deadline, capabilities
    )
    if setup is None:
        return None
    result = sealed_result(setup, entry)
    require_preparation_success(result, entry)
    if result.get("dynamic_build", {}).get("plan_digest") != digest(canonical(plan)):
        raise ReconciliationRequired(
            "Automatic pinned packages differ from their verified build plan."
        )
    document = context_document(
        plan,
        identity["binding_digest"],
        entry["manifest"]["operation_id"],
        native_binding=native_binding,
        environment_preparation={
            "package_setup_receipt_digest": setup["receipt_digest"],
            "policy_digest": host.policy.digest,
            "proposal_digest": proposal_digest,
        },
    )
    preparation = entry.setdefault("environment_preparation", {})
    offline = preparation_operation(
        host,
        preparation,
        source,
        identity,
        profiles[1],
        document,
        deadline,
        capabilities,
    )
    if offline is None:
        return None
    output = sealed_result(offline, preparation)
    require_preparation_success(output, preparation)
    record_environment_proof(host, preparation, offline, document, plan)
    return frozen


def record_environment_proof(host, entry, observed, document, plan):
    expected = preparation_report(
        document, entry["manifest"]["source_digest"], digest(canonical(plan))
    )
    if observed["result"].get("environment_preparation") != expected:
        raise ReconciliationRequired(
            "The worker did not prove the requested environment offline."
        )
    checksum = observed["receipt_digest"]
    if entry.get("receipt_digest", checksum) != checksum:
        raise ReconciliationRequired(
            "The original environment preparation proof changed."
        )
    if "receipt_digest" not in entry:
        entry["receipt_digest"] = checksum
        host.save()


def preparation_plan(proposal, source):
    from viberr_executor.artifacts import unpack
    from viberr_executor.build_plan import BuildPlanError, parse_build_plan

    from .automatic import build_plan

    frozen = freeze_automatic_checks(proposal, source)
    hashes = {row["path"]: row["sha256"] for row in frozen["inputs"] if row["sha256"]}
    dependencies = dependency_inputs(frozen, frozen["inputs"])
    packages = resolve_packages(
        frozen, unpack(source.archive), hashes, dependencies, set()
    )
    plan = build_plan(
        frozen,
        [{"path": path, "sha256": checksum} for path, checksum in hashes.items()],
        packages,
    )
    try:
        return plan, parse_build_plan(plan, preparation=True)
    except BuildPlanError as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None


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


def require_preparation_success(result, entry):
    if conclusive_preparation_exit(result, entry, 0) and not (
        result.get("export_error") or result.get("wait_reason")
    ):
        return
    reason = result.get("wait_reason")
    if result.get("canceled") is True:
        reason = "Automatic environment preparation was canceled."
    elif result.get("timed_out") is True:
        reason = "The Automatic environment preparation allowance expired."
    elif (
        not isinstance(reason, str)
        or not 0 < len(reason) <= 500
        or not reason.isprintable()
    ):
        reason = "Automatic environment preparation failed. Inspect the worker's redacted diagnostics."
    raise AutomaticChecksError(reason, "waiting")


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
):
    context = canonical(document)
    binding = {
        "source_digest": source.digest,
        "context_digest": digest(context),
        "profile_digest": profile.digest,
    }
    if "manifest" in entry:
        manifest = entry["manifest"]
        if (
            manifest["run_id"] != host.run_id
            or any(manifest[key] != value for key, value in binding.items())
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
            "network_hosts": list(profile.network_hosts),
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
    check_worker(observed, manifest, entry)
    if observed["state"] == "exited":
        return observed
    if observed["state"] == "not-started":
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
    rounds = entry.get("jvm_rounds", {})
    states = [rounds[key] for key in sorted(rounds, key=int, reverse=True)] + [entry]
    candidates = [
        state.get(name, {})
        for state in states
        for name in ("maven_resolution", "environment_preparation", "package_setup")
    ]
    npm = entry.get("npm_bootstrap", {})
    smoke = entry.get("npm_smoke", {})
    npm_candidates = [
        npm[number].get(phase, {})
        for number in sorted(npm, key=int, reverse=True)
        for phase in ("metadata", "resolution")
    ]
    for candidate in [
        smoke.get("validation", {}),
        smoke.get("setup", {}),
        *npm_candidates,
        *candidates,
        entry,
    ]:
        if not candidate.get("prepared"):
            continue
        identity = candidate["manifest"]["operation_id"]
        if (operation_id is None or operation_id == identity) and (
            dispatched is None or identity in dispatched
        ):
            return candidate
    return None


def prepare_candidate_jvm(host, entry, source, deadline):
    from viberr_executor.artifacts import unpack

    from .automatic import (
        baseline_digest,
        require_generated_npm_lock,
        resolve_automatic_checks,
    )

    original = host.automatic_checks
    generated = original.get("generated_npm_lock")
    if generated is not None and generated["run_id"] == host.run_id:
        require_generated_npm_lock(original, unpack(source.archive))
    proposal = {
        "schema_version": original["schema_version"],
        "packages": [],
        "tool_requests": original["tools"],
        "inputs": [{**item, "sha256": ""} for item in original["inputs"]],
        "checks": original["checks"],
    }
    if "package_manifest" in original:
        proposal["package_manifest"] = original["package_manifest"]
    entry.setdefault("deadline", deadline)
    prepared = prepare_intake_tools(
        host,
        entry,
        source,
        proposal,
        proposal["tool_requests"],
        host.executor.capabilities(),
        announce=False,
        expected_tool_pins=original["packages"],
    )
    if prepared is None:
        return None
    plan = resolve_automatic_checks(freeze_automatic_checks(prepared, source), source)
    return plan, baseline_digest(original)
