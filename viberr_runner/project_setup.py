"""Coordinate project setup through the pinned worker and existing operation journal."""

from datetime import datetime, timedelta, timezone
import re

from viberr_executor.artifacts import unpack
from viberr_executor.build_plan import (
    MAX_DOWNLOAD_BYTES,
    MAX_PACKAGE_BYTES,
    PACKAGE_ORIGINS,
)
from viberr_executor.compact_profiles import PROJECT_ACQUIRE_ARGV, PROJECT_SETUP_ARGV
from viberr_executor.contracts import (
    MAX_LOG,
    Manifest,
    Profile,
    Rejected,
    canonical,
    digest,
    sha256,
)
from viberr_executor.project_setup import (
    MAX_COMMANDS,
    MAX_DOWNLOADS,
    MAX_PRIOR_RECEIPTS,
    PROJECT_PROFILES,
    SCHEMA_VERSION,
    bind_inputs,
    context_document,
    parse_downloads,
    validate_observation,
)
from viberr_executor.project_acquisition import AcquisitionHold, acquisition_hosts

from .automatic import (
    AutomaticChecksError,
    AutomaticEnvironmentError,
    automatic_project,
)
from .automatic_setup import (
    conclusive_preparation_exit,
    preparation_operation,
    sealed_result,
)
from .factory_contract import PROJECT_SETUP_FAILURE
from .finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY
from .native_automatic import IDENTITY_KEYS
from .native_contract import validate_execution_identity
from .recovery import ReconciliationRequired

DIAGNOSTIC_BYTES = 4096
PROJECT_SETUP_LAUNCHERS = {"acquire": PROJECT_ACQUIRE_ARGV, "setup": PROJECT_SETUP_ARGV}
PRIVATE_DIAGNOSTIC = re.compile(
    r"(?i)\b(?:token|secret|password|passphrase|api[_-]?key|authorization|cookie)\b[\"']?\s*(?:[:=]|--?|\s)\s*\S"
    r"|\b[a-z][a-z0-9+.-]*://[^\s<>]+[?@][^\s<>]+"
)
MULTILINE_CREDENTIAL = re.compile(
    r"(?im)\b(?:[\w-]*(?:token|secret|password|passphrase|api[_-]?key)|authorization|cookie)"
    r"[\"']?[ \t]*[:=][ \t]*(?:\n[ \t]*)+\S"
)


def project_setup_enabled(snapshot):
    version = snapshot.get("project_setup_version")
    if version is None:
        return False
    if (
        type(version) is not int
        or version != SCHEMA_VERSION
        or not automatic_project(snapshot)
    ):
        raise AutomaticEnvironmentError(
            "The run requires an unsupported project setup capability."
        )
    return True


def project_setup_authority(host, capabilities, *, require_verify=False):
    identity = validate_execution_identity(
        {key: capabilities.get(key) for key in IDENTITY_KEYS}
    )
    context = host.native["context"]["document"]
    intake = context["factory"]["profiles"]["intake"]["qualification"]
    if (
        identity["binding_digest"] != context["runtime_binding_digest"]
        or any(identity[key] != intake[key] for key in ("instance_id", "worker_boot"))
        or host.policy.digest != context["policy_digest"]
    ):
        raise ReconciliationRequired(
            "Project setup requires the original worker and execution policy."
        )
    expected_limits = {
        "cpu": host.policy.cpu_limit,
        "memory_mb": host.policy.memory_mb,
        "pids": host.policy.pids_limit,
        "workspace_mb": host.policy.workspace_mb,
    }
    profiles = {}
    for mode, profile_id in PROJECT_PROFILES.items():
        if mode == "verify" and not require_verify:
            continue
        records = [
            row
            for row in capabilities.get("profiles", [])
            if row.get("profile_id") == profile_id
        ]
        if (
            len(records) != 1
            or capabilities.get("qualified") is not True
            or identity["runtime"] != "compact-worker-v1"
        ):
            raise AutomaticEnvironmentError(
                "The qualified worker is missing the selected project setup profiles."
            )
        row = records[0]
        profile = Profile.parse(
            {key: value for key, value in row.items() if key != "profile_digest"}
        )
        if (
            profile.version != SCHEMA_VERSION
            or profile.phase != ("validation" if mode == "verify" else "setup")
            or profile.image != capabilities["image_digest"]
            or profile.digest != row.get("profile_digest")
            or profile.limits.__dict__ != expected_limits
            or profile.backend_secret_env
            or profile.database_image
            or mode in PROJECT_SETUP_LAUNCHERS
            and profile.argv != PROJECT_SETUP_LAUNCHERS[mode]
            or mode != "acquire"
            and profile.network_hosts
        ):
            raise AutomaticEnvironmentError(
                "The worker project setup profile differs from the frozen policy."
            )
        profiles[mode] = profile
    allowed_hosts = sorted(
        set(profiles["acquire"].network_hosts)
        & set(host.policy.network_hosts)
        & PACKAGE_ORIGINS.keys()
    )
    return identity, profiles, allowed_hosts


def project_setup_prompt_capabilities(host, capabilities):
    _, profiles, allowed_hosts = project_setup_authority(host, capabilities)
    return {
        "schema_version": SCHEMA_VERSION,
        "approved_input_origins": {
            name: list(PACKAGE_ORIGINS[name]) for name in allowed_hosts
        },
        "limits": {
            "operations": MAX_PRIOR_RECEIPTS,
            "download_references": MAX_DOWNLOADS,
            "commands_per_operation": MAX_COMMANDS,
            "bytes_per_input": MAX_PACKAGE_BYTES,
            "cumulative_transfer_bytes": MAX_DOWNLOAD_BYTES,
            "workspace_mb": profiles["setup"].limits.workspace_mb,
            "setup_seconds": min(
                3600, host.snapshot["global"]["validation_timeout_seconds"]
            ),
        },
    }


def require_project_setup_operation_capacity(host, deadline):
    resources = host.resources.load(host.run_id)
    used = sum(
        operation_id in resources.get("dispatched", {})
        and entry["manifest"]["deadline"] == deadline
        and entry["manifest"]["profile_id"] in PROJECT_PROFILES.values()
        for operation_id, entry in resources["operations"].items()
    )
    if used >= MAX_PRIOR_RECEIPTS:
        raise AutomaticChecksError(
            "Project setup exhausted its operation allowance.", "waiting"
        )


def project_setup_deadline(host, limit):
    allowance = min(3600, host.snapshot["global"]["validation_timeout_seconds"])
    return min(
        datetime.fromisoformat(limit),
        datetime.fromisoformat(host.native["deadline"]),
        datetime.now(timezone.utc) + timedelta(seconds=allowance),
    ).isoformat()


def freeze_project_setup(proposal, source, *, allow_anticipated=False):
    try:
        return bind_inputs(
            proposal, unpack(source.archive), allow_anticipated=allow_anticipated
        )
    except Rejected as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None


def _terminal_result(host, operation, observed):
    manifest = operation["manifest"]
    operation_id = manifest["operation_id"]
    resources = host.resources.load(host.run_id)
    if resources["operations"].get(operation_id) != {
        "kind": manifest["phase"],
        "manifest": manifest,
    } or operation_id not in resources.get("dispatched", {}):
        raise ReconciliationRequired(
            "Project setup lacks its original dispatched worker operation."
        )
    terminal = host.resources.verify_presence(resources, operation_id, host.executor)
    if (
        terminal["state"] != "exited"
        or terminal.get("resources_terminated") is not True
        or terminal.get("receipt_digest") != observed.get("receipt_digest")
        or operation.get("receipt_digest") not in (None, observed.get("receipt_digest"))
    ):
        raise ReconciliationRequired(
            "Project setup lacks its original terminal worker receipt."
        )
    result = sealed_result(observed, operation)
    if "receipt_digest" not in operation:
        operation["receipt_digest"] = observed["receipt_digest"]
        host.save()
    return result


def project_setup_receipt_profile(proof):
    registration = dict(proof["profile"])
    if "backend_secret_env" in registration:
        raise Rejected("Project setup receipts cannot select a credential environment.")
    profile = Profile.parse({**registration, "backend_secret_env": ""})
    if profile.argv != PROJECT_SETUP_ARGV:
        raise Rejected("Project setup receipts must use the registered launcher.")
    return profile


def _output_evidence(observed, operation, profile, document, identity):
    result = observed["result"]
    manifest = Manifest.parse_archived(
        operation["manifest"], profile, result["started_at"]
    )
    if result.get("project_setup_binding") != {
        "request_digest": digest(canonical(document["request"])),
        "policy_digest": document["policy_digest"],
        "context_digest": manifest.context_digest,
    }:
        raise Rejected(
            "The worker did not bind its project setup observation to the request."
        )
    return validate_observation(
        observed,
        manifest,
        document,
        identity,
        policy_digest=document["policy_digest"],
    )


def _classify_project_setup_failure(correction, *, request=None):
    proof = correction["proof"]
    if not isinstance(proof, dict) or proof.keys() != {
        "manifest",
        "profile",
        "result",
    }:
        raise Rejected("Record the exact protected project setup failure.")
    manifest, result = proof["manifest"], proof["result"]
    profile = project_setup_receipt_profile(proof)
    Manifest.parse_archived(manifest, profile, result.get("started_at"))
    identity = validate_execution_identity(result["execution_identity"])
    binding = result["project_setup_binding"]
    if (
        manifest["phase"] != "setup"
        or manifest["profile_id"] != PROJECT_PROFILES["setup"]
        or manifest["operation_id"] != correction["operation_id"]
        or manifest["deadline"] != correction["deadline"]
        or result.get("run_id") != manifest["run_id"]
        or result.get("operation_id") != manifest["operation_id"]
        or result.get("terminated") is not True
        or type(result.get("schema_version")) is not int
        or result["schema_version"] != SCHEMA_VERSION
        or identity["runtime"] != "compact-worker-v1"
        or proof["profile"]["version"] != SCHEMA_VERSION
        or proof["profile"]["database_image"]
        or proof["profile"]["network_hosts"]
        or result.get("wait_reason")
        or result.get("export_error")
        or type(result.get("exit_code")) is not int
        or not 0 < result["exit_code"] <= 255
        or not conclusive_preparation_exit(result, proof, result["exit_code"])
        or not isinstance(binding, dict)
        or set(binding) != {"request_digest", "policy_digest", "context_digest"}
        or binding["context_digest"] != manifest["context_digest"]
        or (
            request is not None
            and binding["request_digest"] != digest(canonical(request))
        )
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
            "Only a conclusive offline setup command failure permits correction."
        )
    sha256(binding["request_digest"])
    sha256(binding["policy_digest"])
    evidence = result["project_setup"]
    launches = evidence["launches"]
    if (
        set(evidence) != {"inputs", "launches", "next_downloads", "handoff"}
        or evidence["handoff"] != []
        or evidence["next_downloads"] is not None
        or not isinstance(launches, list)
        or len(launches) > MAX_COMMANDS
        or any(type(launch["exit_code"]) is not int for launch in launches)
    ):
        raise Rejected("Project setup correction lacks an observed command failure.")
    detail = result.get("project_setup_failure")
    if detail is None:
        if (
            not launches
            or not 0 < launches[-1]["exit_code"] <= 255
            or any(launch["exit_code"] for launch in launches[:-1])
        ):
            raise Rejected(
                "Project setup correction lacks an observed command failure."
            )
        return {
            "kind": "command_exit",
            "step": len(launches),
            "exit_code": launches[-1]["exit_code"],
        }
    steps = request["setup"] if request is not None else None
    if (
        not isinstance(detail, dict)
        or set(detail) != {"kind", "step"}
        or type(detail["step"]) is not int
        or not 0 <= detail["step"] < (len(steps) if steps is not None else MAX_COMMANDS)
        or any(launch["exit_code"] for launch in launches)
    ):
        raise Rejected("Project setup correction lacks its observed failed step.")
    step = detail["step"]
    kind = detail["kind"]
    if kind == "missing_executable" and step == len(launches):
        return {"kind": kind, "step": step + 1}
    if kind == "missing_output" and step == len(launches) - 1:
        if steps is None or set(steps[step]["outputs"]) - {
            row["path"] for row in launches[step]["outputs"]
        }:
            return {"kind": kind, "step": step + 1}
    raise Rejected("Project setup correction does not match its observed failure.")


PROJECT_SETUP_FAILURE_FIELDS = {
    "schema_version",
    "run_id",
    "operation_id",
    "execution_identity",
    "started_at",
    "ended_at",
    "exit_code",
    "terminated",
    "timed_out",
    "canceled",
    "log_truncated",
    "project_setup_binding",
}


def _projection_digest(proof, receipt_digest):
    return digest(
        canonical(
            {
                "proof": {
                    key: value
                    for key, value in proof.items()
                    if key != "projection_digest"
                },
                "receipt_digest": receipt_digest,
            }
        )
    )


def project_setup_failure_projection(correction, *, request=None):
    """Seal a bounded projection only after checking the entire original worker result."""
    failure = _classify_project_setup_failure(correction, request=request)
    proof = correction["proof"]
    result = proof["result"]
    projected = {
        "manifest": proof["manifest"],
        "profile": proof["profile"],
        "result": {
            **{key: result[key] for key in PROJECT_SETUP_FAILURE_FIELDS},
            "failure": failure,
        },
        "result_digest": digest(canonical(result)),
    }
    projected["projection_digest"] = _projection_digest(
        projected, correction["receipt_digest"]
    )
    return {**correction, "proof": projected}


def verify_project_setup_failure(correction):
    proof = correction["proof"]
    if not isinstance(proof, dict) or set(proof) != {
        "manifest",
        "profile",
        "result",
        "result_digest",
        "projection_digest",
    }:
        raise Rejected("Record the exact projected project setup failure.")
    if proof["projection_digest"] != _projection_digest(
        proof, correction["receipt_digest"]
    ):
        raise Rejected(
            "Project setup projection differs from the original failure receipt."
        )
    manifest, result = proof["manifest"], proof["result"]
    profile = project_setup_receipt_profile(proof)
    parsed = Manifest.parse_archived(manifest, profile, result["started_at"])
    binding = result["project_setup_binding"]
    failure = result["failure"]
    identity = validate_execution_identity(result["execution_identity"])
    if (
        set(result) != PROJECT_SETUP_FAILURE_FIELDS | {"failure"}
        or type(result["schema_version"]) is not int
        or result["schema_version"] != SCHEMA_VERSION
        or parsed.phase != "setup"
        or parsed.profile_id != PROJECT_PROFILES["setup"]
        or profile.version != SCHEMA_VERSION
        or profile.database_image
        or profile.network_hosts
        or parsed.operation_id != correction["operation_id"]
        or parsed.deadline != correction["deadline"]
        or result["run_id"] != parsed.run_id
        or result["operation_id"] != parsed.operation_id
        or identity["runtime"] != "compact-worker-v1"
        or result["terminated"] is not True
        or any(
            result[field] is not False
            for field in ("timed_out", "canceled", "log_truncated")
        )
        or type(result["ended_at"]) not in (int, float)
        or not result["started_at"]
        <= result["ended_at"]
        < datetime.fromisoformat(parsed.deadline).timestamp()
        or type(result["exit_code"]) is not int
        or not 0 < result["exit_code"] <= 255
        or not isinstance(binding, dict)
        or set(binding) != {"request_digest", "policy_digest", "context_digest"}
        or binding["context_digest"] != parsed.context_digest
        or not isinstance(failure, dict)
        or type(failure.get("step")) is not int
        or not 1 <= failure["step"] <= MAX_COMMANDS
    ):
        raise Rejected(
            "Project setup projection differs from its original operation and failure."
        )
    sha256(proof["result_digest"])
    sha256(binding["request_digest"])
    sha256(binding["policy_digest"])
    if (
        set(failure) == {"kind", "step", "exit_code"}
        and failure["kind"] == "command_exit"
    ):
        if type(failure["exit_code"]) is int and 0 < failure["exit_code"] <= 255:
            return {"step": failure["step"], "exit_code": failure["exit_code"]}
    if set(failure) == {"kind", "step"} and failure["kind"] in {
        "missing_executable",
        "missing_output",
    }:
        reason = (
            "The declared executable was unavailable."
            if failure["kind"] == "missing_executable"
            else "The command did not generate a declared setup output."
        )
        return {"step": failure["step"], "reason": reason}
    raise Rejected(
        "Project setup projection has an invalid failed-step classification."
    )


def correction_diagnostic(executor, failure, result):
    diagnostic = verify_project_setup_failure(failure)
    length = result.get("log_bytes")
    if type(length) is not int or not 0 <= length <= MAX_LOG:
        raise ReconciliationRequired(
            "Project setup diagnostic has an invalid byte count."
        )
    log = b"".join(
        executor.logs(failure["operation_id"], offset, min(65536, length - offset))
        for offset in range(0, length, 65536)
    )
    if len(log) != length or digest(log) != result.get("log_digest"):
        raise ReconciliationRequired(
            "Project setup diagnostic differs from its sealed receipt."
        )
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", log.decode(errors="replace"))
    output = UNSAFE_DISPLAY.sub("", output).replace("\r\n", "\n").replace("\r", "\n")
    if re.search(
        r"-----BEGIN [\w ]*(?:PRIVATE KEY|PGP MESSAGE)", output
    ) or MULTILINE_CREDENTIAL.search(output):
        output = "[redacted]"
    else:
        output = "\n".join(
            (
                "[redacted]"
                if any(
                    pattern.search(line)
                    for pattern in (CREDENTIAL, SOURCE_CREDENTIAL, PRIVATE_DIAGNOSTIC)
                )
                else line
            )
            for line in output.splitlines()
        )
    return {
        **diagnostic,
        "output": output.encode()[-DIAGNOSTIC_BYTES:].decode(errors="replace"),
    }


def corrected_project_setup(original, revised, source):
    if revised["verdict"] != "accept":
        if (
            revised.get("questions_about") == "automatic_checks"
            and "project_setup" not in revised
        ):
            return None
        raise AutomaticChecksError(
            "Unresolved project setup correction requires a concrete question."
        )
    previous = freeze_project_setup(
        original["project_setup"], source, allow_anticipated=True
    )
    request = freeze_project_setup(
        revised.get("project_setup"), source, allow_anticipated=True
    )
    if {key: value for key, value in original.items() if key != "project_setup"} != {
        key: value for key, value in revised.items() if key != "project_setup"
    } or any(request[key] != previous[key] for key in ("inputs", "checks")):
        raise AutomaticChecksError(
            "Project setup correction changed the frozen intake requirements or checks.",
            "waiting",
        )
    if request == previous:
        raise AutomaticChecksError(
            "Project setup correction requires a changed setup request.", "waiting"
        )
    return request


class ProjectSetupFailure(AutomaticChecksError):
    def __init__(self, failure, result):
        super().__init__(
            "An offline project setup command failed. Inspect the worker diagnostics.",
            "waiting",
        )
        self.failure = failure
        self.result = result


def prepare_project_setup(
    host, entry, source, request, capabilities, *, deadline, announce=True
):
    """Resolve batches for one exact request and return the final setup receipt and handoff."""
    identity, profiles, allowed_hosts = project_setup_authority(host, capabilities)
    binding = {
        "schema_version": SCHEMA_VERSION,
        "source_digest": source.digest,
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "request": request,
        "policy_digest": host.policy.digest,
        "execution_identity": identity,
        "deadline": deadline,
        "profiles": {mode: profile.digest for mode, profile in profiles.items()},
    }
    if entry.setdefault("binding", binding) != binding:
        raise ReconciliationRequired(
            "The original project setup authority or request changed."
        )
    operations = entry.setdefault("operations", [])
    known_downloads, inputs, receipts = [], [], []
    batch = request["downloads"]
    for index in range(MAX_PRIOR_RECEIPTS):
        mode = "acquire" if batch else "setup"
        profile = profiles[mode]
        origins = []
        if batch:
            try:
                known_downloads = parse_downloads([*known_downloads, *batch])
            except Rejected:
                raise AutomaticChecksError(
                    "Project setup repeated or exceeded its download allowance.",
                    "waiting",
                ) from None
            try:
                origins = acquisition_hosts(batch, allowed_hosts)
            except AcquisitionHold as exc:
                raise AutomaticEnvironmentError(str(exc)) from None
        document = context_document(
            request,
            mode=mode,
            source_digest=source.digest,
            policy_digest=host.policy.digest,
            worker_binding=identity["binding_digest"],
            download_batch=batch,
            verified_inputs=inputs if mode == "setup" else None,
            prior_receipts=receipts,
        )
        if index == len(operations):
            require_project_setup_operation_capacity(host, deadline)
            operations.append({})
        operation = operations[index]
        observed = preparation_operation(
            host,
            operation,
            source,
            identity,
            profile,
            document,
            datetime.fromisoformat(deadline),
            capabilities,
            announce=announce,
            network_hosts=origins,
            require_presence=True,
        )
        if observed is None:
            return None
        result = _terminal_result(host, operation, observed)
        if result.get("canceled") is True:
            raise AutomaticChecksError("Project setup was canceled.", "waiting")
        if result.get("timed_out") is True:
            raise AutomaticChecksError(
                "The project setup allowance expired.", "waiting"
            )
        if result.get("wait_reason") or result.get("export_error"):
            reason = result.get("wait_reason")
            if (
                isinstance(reason, str)
                and 0 < len(reason) <= 500
                and reason.isprintable()
            ):
                raise AutomaticEnvironmentError(reason)
            raise AutomaticChecksError(
                "The worker held project setup. Inspect the redacted diagnostics.",
                "waiting",
            )
        reference = {
            "operation_id": operation["manifest"]["operation_id"],
            "receipt_digest": operation["receipt_digest"],
        }
        try:
            evidence = _output_evidence(
                observed, operation, profile, document, identity
            )
        except Rejected as exc:
            raise ReconciliationRequired(str(exc)) from None
        if not conclusive_preparation_exit(result, operation, result.get("exit_code")):
            raise AutomaticChecksError(
                "Project setup did not finish conclusively.", "waiting"
            )
        receipts.append(reference)
        next_downloads = evidence["next_downloads"]
        if mode == "acquire" and result["exit_code"] == 0:
            inputs.extend(evidence["inputs"])
            batch = []
        elif next_downloads:
            batch = next_downloads["downloads"]
        elif mode == "setup" and result["exit_code"] == 0:
            if index + 1 != len(operations):
                raise ReconciliationRequired(
                    "Project setup has operations after its final receipt."
                )
            return {
                "request": request,
                "source_digest": source.digest,
                "inputs": inputs,
                "receipts": receipts,
                "handoff": {**reference, "files": evidence["handoff"]},
            }
        else:
            registration = profile.data()
            registration.pop("backend_secret_env")
            failure = {
                **reference,
                "reason": PROJECT_SETUP_FAILURE,
                "deadline": deadline,
                "proof": {
                    "manifest": operation["manifest"],
                    "profile": registration,
                    "result": result,
                },
            }
            try:
                projection = project_setup_failure_projection(failure, request=request)
            except Rejected:
                raise AutomaticChecksError(
                    "The project setup operation failed.", "waiting"
                ) from None
            raise ProjectSetupFailure(projection, result)
    raise AutomaticChecksError(
        "Project setup exhausted its operation allowance.", "waiting"
    )
