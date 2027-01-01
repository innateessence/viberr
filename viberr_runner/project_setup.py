"""Coordinate project setup through the pinned worker and existing operation journal."""

from datetime import datetime, timedelta, timezone
import re

from viberr_executor.artifacts import safe_path, unpack
from viberr_executor.build_plan import (
    MAX_DOWNLOAD_BYTES,
    MAX_PACKAGE_BYTES,
    PACKAGE_ORIGINS,
)
from viberr_executor.compact_profiles import (
    PROJECT_ACQUIRE_ARGV,
    PROJECT_SETUP_ARGV,
    PROJECT_VERIFY_ARGV,
)
from viberr_executor.contracts import (
    MAX_LOG,
    Limits,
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
    MAX_INPUTS,
    MAX_PRIOR_RECEIPTS,
    PROJECT_PROFILES,
    SCHEMA_VERSION,
    SETUP_RESOURCE_LIMITS,
    bind_inputs,
    context_document,
    invokes_inline_verifier,
    parse_downloads,
    parse_request,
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
from .bootstrap_files import private_json
from .factory_contract import PROJECT_SETUP_FAILURE
from .finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY
from .native_automatic import IDENTITY_KEYS
from .native_contract import (
    identifier,
    manifest as validate_manifest,
    sha,
    validate_execution_identity,
)
from .native_workspace import atomic_bytes
from .recovery import ReconciliationRequired
from .workspaces import private_directory

DIAGNOSTIC_BYTES = 4096
PROJECT_SETUP_LAUNCHERS = {
    "acquire": PROJECT_ACQUIRE_ARGV,
    "setup": PROJECT_SETUP_ARGV,
    "verify": PROJECT_VERIFY_ARGV,
}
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


def project_setup_authority(host, capabilities):
    identity = validate_execution_identity(
        {key: capabilities.get(key) for key in IDENTITY_KEYS}
    )
    context = host.native["context"]["document"]
    recipe = host.snapshot.get("project_setup_recipe_digest")
    if (
        not recipe
        or recipe != capabilities.get("project_setup_recipe_digest")
        or recipe != context["validation_profile"]["profile_digest"]
    ):
        raise AutomaticEnvironmentError(
            "The qualified project verification recipe differs from the frozen claim."
        )
    intake = context["factory"]["profiles"]["intake"]["qualification"]
    if (
        identity["binding_digest"] != context["runtime_binding_digest"]
        or any(identity[key] != intake[key] for key in ("instance_id", "worker_boot"))
        or host.policy.digest != context["policy_digest"]
    ):
        raise ReconciliationRequired(
            "Project setup requires the original worker and execution policy."
        )
    profiles = project_operation_profiles(host.policy, capabilities)
    allowed_hosts = sorted(
        set(profiles["acquire"].network_hosts)
        & set(host.policy.network_hosts)
        & PACKAGE_ORIGINS.keys()
    )
    return identity, profiles, allowed_hosts


def project_operation_profiles(policy, capabilities):
    installed = capabilities.get("profiles")
    if (
        not isinstance(installed, list)
        or capabilities.get("qualified") is not True
        or capabilities.get("runtime") != "compact-worker-v1"
    ):
        raise AutomaticEnvironmentError(
            "The qualified worker is missing the selected project setup profiles."
        )
    expected_limits = (
        None
        if policy is None
        else Limits(
            policy.cpu_limit, policy.memory_mb, policy.pids_limit, policy.workspace_mb
        )
    )
    profiles = {}
    for mode, profile_id in PROJECT_PROFILES.items():
        records = [
            row
            for row in installed
            if isinstance(row, dict) and row.get("profile_id") == profile_id
        ]
        if len(records) != 1:
            raise AutomaticEnvironmentError(
                "The qualified worker is missing the selected project setup profiles."
            )
        row = records[0]
        try:
            profile = Profile.parse(
                {key: value for key, value in row.items() if key != "profile_digest"}
            )
        except Rejected:
            raise AutomaticEnvironmentError(
                "The worker project setup profile registration is invalid."
            ) from None
        if (
            profile.version != SCHEMA_VERSION
            or profile.phase != ("validation" if mode == "verify" else "setup")
            or profile.image != capabilities.get("image_digest")
            or profile.digest != row.get("profile_digest")
            or expected_limits is not None
            and profile.limits != expected_limits
            or profile.backend_secret_env
            or profile.database_image
            or profile.argv != PROJECT_SETUP_LAUNCHERS[mode]
            or mode != "acquire"
            and profile.network_hosts
        ):
            raise AutomaticEnvironmentError(
                "The worker project setup profile differs from the frozen policy."
            )
        expected_limits = profile.limits
        profiles[mode] = profile
    return profiles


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


def _bind_project_setup(proposal, source, *, allow_anticipated=False):
    try:
        request = bind_inputs(
            proposal, unpack(source.archive), allow_anticipated=allow_anticipated
        )
        if not any("behavior" in check for check in request["checks"]):
            raise Rejected("Project setup requires an independent behavioral check.")
        inputs = {entry["path"]: entry["sha256"] for entry in request["inputs"]}
        for check in request["checks"]:
            if "subject" not in check and any(
                entry["kind"] in {"junit", "lint"} for entry in check["evidence"]
            ):
                raise Rejected(
                    "Declare the exact suite subject for JUnit or lint evidence."
                )
            if any(not inputs[path] for path in check.get("verifier_inputs", [])):
                raise Rejected(
                    "Declare only existing source files as protected verifier inputs."
                )
            if behavior := check.get("behavior"):
                subject = behavior["subject"]
                if (
                    subject.startswith("source/")
                    and subject.removeprefix("source/") not in inputs
                ):
                    raise Rejected(
                        "Declare the behavioral subject in the required project inputs."
                    )
        return request
    except Rejected as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None


def freeze_project_setup(proposal, source, *, allow_anticipated=False):
    request = _bind_project_setup(proposal, source, allow_anticipated=allow_anticipated)
    existing = {entry["path"] for entry in request["inputs"] if entry["sha256"]}
    for check in request["checks"]:
        subject = check.get("subject")
        if subject is None:
            continue
        if (
            subject.startswith("source/")
            and subject.removeprefix("source/") in existing
        ):
            if subject.removeprefix("source/") not in check.get("verifier_inputs", []):
                raise AutomaticChecksError(
                    "An existing report suite must be a frozen verifier input.",
                    "waiting",
                )
        elif not invokes_inline_verifier(check):
            raise AutomaticChecksError(
                "An anticipated or scratch report suite requires an invoked frozen helper.",
                "waiting",
            )
    return request


def _digest(value):
    return digest(canonical(value))


def protected_project_inputs(request, source):
    files = unpack(source.archive)
    verifier_paths = sorted(
        {
            path
            for check in request["checks"]
            for path in check.get("verifier_inputs", [])
        }
    )
    return [
        {"path": path, "sha256": digest(files[path][1]), "mode": files[path][0]}
        for path in verifier_paths
        if path in files
    ]


def rebind_project_setup(saved, source):
    files = unpack(source.archive)
    for entry in saved["protected_inputs"]:
        item = files.get(entry["path"])
        if (
            item is None
            or item[0] != entry["mode"]
            or digest(item[1]) != entry["sha256"]
        ):
            raise AutomaticChecksError(
                "The candidate changed a frozen project verifier input.", "waiting"
            )
    request = saved["request"]
    return _bind_project_setup(
        {**request, "inputs": [{**row, "sha256": ""} for row in request["inputs"]]},
        source,
    )


def project_setup_obligations(saved):
    request = saved["request"]
    return {
        "required_paths": [row["path"] for row in request["inputs"]],
        "anticipated_paths": [
            row["path"] for row in request["inputs"] if not row["sha256"]
        ],
        "preserve_verifier_paths": [row["path"] for row in saved["protected_inputs"]],
        "check_count": len(request["checks"]),
    }


def project_setup_handoff_for_source(saved, source, run_id):
    baseline = saved["baseline"]
    if (
        baseline["source_digest"] == source.digest
        and baseline["setup"]["manifest"]["run_id"] == run_id
        and baseline["handoff"]["files"]
    ):
        return baseline["handoff"]
    return None


def junit_checks(request):
    return [
        index
        for index, check in enumerate(request["checks"])
        if any(entry["kind"] == "junit" for entry in check["evidence"])
    ]


def validate_project_setup_observation(value):
    counts = {
        "acquisition_operations",
        "setup_operations",
        "setup_commands",
        "verified_inputs",
    }
    reuse = {"reused_inputs", "downloaded_inputs"}
    if not isinstance(value, dict) or set(value) not in (counts, counts | reuse):
        raise Rejected("Record only bounded project setup counts.")
    if any(type(count) is not int or count < 0 for count in value.values()):
        raise Rejected("Project setup observation counts must be nonnegative integers.")
    acquisitions = value["acquisition_operations"]
    setups = value["setup_operations"]
    inputs = value["verified_inputs"]
    if (
        setups == 0
        or setups not in (acquisitions, acquisitions + 1)
        or setups + acquisitions > MAX_PRIOR_RECEIPTS
        or not setups - 1 <= value["setup_commands"] <= setups * MAX_COMMANDS
        or not acquisitions <= inputs <= MAX_DOWNLOADS
        or bool(acquisitions) != bool(inputs)
        or (
            "reused_inputs" in value
            and value["reused_inputs"] + value["downloaded_inputs"] != inputs
        )
    ):
        raise Rejected("Project setup observation counts do not agree.")
    return value


def validate_project_setup_certificate(value):
    if not isinstance(value, dict) or set(value) - {"project_setup_observation"} != {
        "manifest",
        "execution_identity",
        "receipt_digest",
        "result_digest",
        "started_at",
        "ended_at",
        "binding",
        "handoff_digest",
        "certificate_digest",
    }:
        raise Rejected("Record the exact completed project setup certificate.")
    manifest = validate_manifest(value["manifest"])
    identity = validate_execution_identity(value["execution_identity"])
    binding = value["binding"]
    started, ended = value["started_at"], value["ended_at"]
    if (
        manifest["profile_id"] != PROJECT_PROFILES["setup"]
        or manifest["phase"] != "setup"
        or manifest["network_hosts"] != []
        or identity["runtime"] != "compact-worker-v1"
        or type(started) not in (int, float)
        or type(ended) not in (int, float)
        or not 0
        < started
        <= ended
        < datetime.fromisoformat(manifest["deadline"]).timestamp()
        or not isinstance(binding, dict)
        or set(binding) != {"request_digest", "policy_digest", "context_digest"}
        or binding["context_digest"] != manifest["context_digest"]
        or value["certificate_digest"]
        != _digest(
            {key: item for key, item in value.items() if key != "certificate_digest"}
        )
    ):
        raise Rejected(
            "Project setup certificate differs from its completed operation."
        )
    for checksum in (
        value["receipt_digest"],
        value["result_digest"],
        value["handoff_digest"],
        *binding.values(),
    ):
        sha256(checksum)
    if "project_setup_observation" in value:
        validate_project_setup_observation(value["project_setup_observation"])
    return value


def validate_project_setup_baseline(value):
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "baseline_digest",
        "source_digest",
        "tree_sha",
        "request_digest",
        "checks_digest",
        "check_count",
        "check_digests",
        "junit_checks",
        "verifier_digest",
        "verifier_count",
        "required_paths_digest",
        "required_path_count",
        "setup",
        "handoff",
    }:
        raise Rejected("Record the exact protected project setup baseline.")
    for field in (
        "source_digest",
        "request_digest",
        "checks_digest",
        "verifier_digest",
        "required_paths_digest",
    ):
        sha256(value[field])
    sha(value["tree_sha"], git=True)
    certificate = validate_project_setup_certificate(value["setup"])
    manifest = certificate["manifest"]
    handoff = value["handoff"]
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != SCHEMA_VERSION
        or value["baseline_digest"]
        != _digest(
            {key: item for key, item in value.items() if key != "baseline_digest"}
        )
        or value["source_digest"] != manifest["source_digest"]
        or value["request_digest"] != certificate["binding"]["request_digest"]
        or not isinstance(handoff, dict)
        or set(handoff) != {"operation_id", "receipt_digest", "files"}
        or handoff["operation_id"] != manifest["operation_id"]
        or handoff["receipt_digest"] != certificate["receipt_digest"]
        or _digest(handoff["files"]) != certificate["handoff_digest"]
    ):
        raise Rejected("Project setup baseline differs from its protected setup.")
    for count, minimum, maximum in (
        (value["check_count"], 1, MAX_COMMANDS),
        (value["verifier_count"], 0, MAX_INPUTS),
        (value["required_path_count"], value["verifier_count"], MAX_INPUTS),
    ):
        if type(count) is not int or not minimum <= count <= maximum:
            raise Rejected("Project setup baseline counts exceed their limits.")
    if (
        not isinstance(value["check_digests"], list)
        or len(value["check_digests"]) != value["check_count"]
    ):
        raise Rejected("Project setup baseline must identify every frozen check.")
    for checksum in value["check_digests"]:
        sha256(checksum)
    suites = value["junit_checks"]
    if (
        not isinstance(suites, list)
        or len(suites) > value["check_count"]
        or any(
            type(index) is not int or not 0 <= index < value["check_count"]
            for index in suites
        )
        or suites != sorted(set(suites))
    ):
        raise Rejected("Record the exact positions of required JUnit checks.")
    paths = set()
    files = handoff["files"]
    if not isinstance(files, list) or len(files) > MAX_COMMANDS:
        raise Rejected("Project handoff inventory exceeds its path limit.")
    for row in files:
        if (
            not isinstance(row, dict)
            or set(row) != {"path", "sha256", "size"}
            or not safe_path(row["path"]).startswith("source/")
            or row["path"] in paths
            or type(row["size"]) is not int
            or not 0 <= row["size"] <= manifest["limits"]["workspace_mb"] * 1024**2
        ):
            raise Rejected("Project handoff inventory is invalid.")
        sha256(row["sha256"])
        paths.add(row["path"])
    return value


def _baseline_file(host, baseline):
    owner = identifier(baseline["setup"]["manifest"]["run_id"])
    root = private_directory(host.journal.directory / "project-baselines")
    return private_directory(root / owner) / (
        sha256(baseline["baseline_digest"]) + ".json"
    )


def save_project_baseline(host, source, prepared):
    request = prepared["request"]
    protected_inputs = protected_project_inputs(request, source)
    baseline = {
        "schema_version": SCHEMA_VERSION,
        "source_digest": source.digest,
        "tree_sha": source.tree_sha,
        "request_digest": _digest(request),
        "checks_digest": _digest(request["checks"]),
        "check_count": len(request["checks"]),
        "check_digests": [_digest(check) for check in request["checks"]],
        "junit_checks": junit_checks(request),
        "verifier_digest": _digest(protected_inputs),
        "verifier_count": len(protected_inputs),
        "required_paths_digest": _digest([row["path"] for row in request["inputs"]]),
        "required_path_count": len(request["inputs"]),
        "setup": prepared["setup"],
        "handoff": prepared["handoff"],
    }
    baseline["baseline_digest"] = _digest(baseline)
    validate_project_setup_baseline(baseline)
    if baseline["setup"]["manifest"]["run_id"] != host.run_id:
        raise ReconciliationRequired(
            "The completed project setup belongs to another run."
        )
    record = {
        "request": request,
        "protected_inputs": protected_inputs,
        "baseline": baseline,
    }
    path = _baseline_file(host, baseline)
    try:
        original = private_json(path)
    except FileNotFoundError:
        atomic_bytes(path, canonical(record))
    else:
        if original != record:
            raise ReconciliationRequired(
                "The private frozen project setup baseline changed."
            )
    return baseline


def load_project_baseline(host):
    replay = host.snapshot.get("project_setup_baseline")
    intake = host.native.get("factory", {}).get("artifacts", {}).get("intake", {})
    current = intake.get("document", {}).get("payload", {}).get("project_setup")
    context = host.native["context"]["document"]
    if (
        current is None
        and context.get("factory_generation")
        and host.native.get("factory_generations")
    ):
        previous = host.native["factory_generations"][-1]["factory"]["artifacts"].get(
            "intake", {}
        )
        current = previous.get("document", {}).get("payload", {}).get("project_setup")
    try:
        baseline = validate_project_setup_baseline(
            replay if replay is not None else current
        )
        origin = host.snapshot.get("project_setup_baseline_run_id", host.run_id)
        if (
            baseline["setup"]["manifest"]["run_id"] != origin
            or current is not None
            and current != baseline
        ):
            raise Rejected("Project setup baseline belongs to another run.")
        saved = private_json(_baseline_file(host, baseline))
        request = parse_request(saved["request"])
        protected = saved["protected_inputs"]
        required = [row["path"] for row in request["inputs"]]
        if (
            saved["baseline"] != baseline
            or request != saved["request"]
            or _digest(request) != baseline["request_digest"]
            or _digest(request["checks"]) != baseline["checks_digest"]
            or [_digest(check) for check in request["checks"]]
            != baseline["check_digests"]
            or junit_checks(request) != baseline["junit_checks"]
            or _digest(protected) != baseline["verifier_digest"]
            or len(protected) != baseline["verifier_count"]
            or len(required) != baseline["required_path_count"]
            or _digest(required) != baseline["required_paths_digest"]
        ):
            raise Rejected(
                "Private project setup baseline bytes differ from their protected receipt."
            )
        return saved
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AutomaticChecksError(
            "The original protected project setup baseline is unavailable or changed.",
            "waiting",
        ) from exc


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


def _reused_project_inputs(result, inputs):
    if "project_acquisition" not in result:
        return None
    metrics = result["project_acquisition"]
    if not isinstance(metrics, dict) or set(metrics) != {
        "reused_inputs",
        "reused_bytes",
        "transferred_bytes",
    }:
        raise Rejected("Project acquisition lacks its bounded reuse counts.")
    reused, reused_bytes, transferred = (
        metrics["reused_inputs"],
        metrics["reused_bytes"],
        metrics["transferred_bytes"],
    )
    sizes = sorted(row["size"] for row in inputs)
    if (
        any(type(count) is not int for count in metrics.values())
        or not 0 <= reused <= len(sizes)
        or not sum(sizes[:reused]) <= reused_bytes <= sum(sizes[len(sizes) - reused :])
        or not sum(sizes) - reused_bytes <= transferred <= MAX_DOWNLOAD_BYTES
    ):
        raise Rejected(
            "Project acquisition reuse counts differ from its verified inputs."
        )
    return reused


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
    # Replaying a preparation must reproduce its original setup certificate.
    previous = entry.get("binding", {})
    record_observation = "binding" not in entry or (
        isinstance(previous, dict) and "observation_version" in previous
    )
    if record_observation:
        binding["observation_version"] = 1
    if (
        ("binding" not in entry and entry.get("operations"))
        or entry.setdefault("binding", binding) != binding
        or record_observation
        and type(entry["binding"]["observation_version"]) is not int
    ):
        raise ReconciliationRequired(
            "The original project setup authority or request changed."
        )
    operations = entry.setdefault("operations", [])
    known_downloads, inputs, receipts = [], [], []
    acquisitions = 0
    setup_commands = 0
    reused_inputs = 0
    # Legacy acquisition receipts can verify inputs without reporting reuse.
    reuse_known = True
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
                try:
                    requested = acquisition_hosts(batch, PACKAGE_ORIGINS.keys())
                except AcquisitionHold:
                    raise AutomaticChecksError(str(exc), "waiting") from None
                raise AutomaticEnvironmentError(
                    str(exc),
                    blocker={
                        "missing_acquisition_hosts": sorted(
                            set(requested) - set(allowed_hosts)
                        )
                    },
                ) from None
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
                resource = result.get("project_setup_resource_limit")
                if (
                    mode == "setup"
                    and isinstance(resource, str)
                    and resource in SETUP_RESOURCE_LIMITS
                    and not result.get("export_error")
                    and result.get("exit_code") != 0
                    and conclusive_preparation_exit(
                        result, operation, result.get("exit_code")
                    )
                ):
                    raise AutomaticEnvironmentError(
                        reason,
                        blocker={
                            "resource_limit": resource,
                            "operation_id": operation["manifest"]["operation_id"],
                            "receipt_digest": operation["receipt_digest"],
                            "result_digest": _digest(result),
                        },
                    )
                raise AutomaticChecksError(reason, "waiting")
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
            if mode == "setup" and "project_acquisition" in result:
                raise Rejected(
                    "Offline setup cannot record project acquisition counts."
                )
        except Rejected as exc:
            raise ReconciliationRequired(str(exc)) from None
        if not conclusive_preparation_exit(result, operation, result.get("exit_code")):
            raise AutomaticChecksError(
                "Project setup did not finish conclusively.", "waiting"
            )
        receipts.append(reference)
        if mode == "setup":
            setup_commands += len(evidence["launches"])
        next_downloads = evidence["next_downloads"]
        if mode == "acquire" and result["exit_code"] == 0:
            try:
                reused = _reused_project_inputs(result, evidence["inputs"])
            except Rejected as exc:
                raise ReconciliationRequired(str(exc)) from None
            acquisitions += 1
            if reused is None:
                reuse_known = False
            else:
                reused_inputs += reused
            inputs.extend(evidence["inputs"])
            batch = []
        elif next_downloads:
            batch = next_downloads["downloads"]
        elif mode == "setup" and result["exit_code"] == 0:
            if index + 1 != len(operations):
                raise ReconciliationRequired(
                    "Project setup has operations after its final receipt."
                )
            certificate = {
                "manifest": operation["manifest"],
                "execution_identity": identity,
                "receipt_digest": reference["receipt_digest"],
                "result_digest": _digest(result),
                "started_at": result["started_at"],
                "ended_at": result["ended_at"],
                "binding": result["project_setup_binding"],
                "handoff_digest": _digest(evidence["handoff"]),
            }
            if record_observation:
                observation = {
                    "acquisition_operations": acquisitions,
                    "setup_operations": len(receipts) - acquisitions,
                    "setup_commands": setup_commands,
                    "verified_inputs": len(inputs),
                }
                if reuse_known:
                    observation.update(
                        reused_inputs=reused_inputs,
                        downloaded_inputs=len(inputs) - reused_inputs,
                    )
                certificate["project_setup_observation"] = (
                    validate_project_setup_observation(observation)
                )
            certificate["certificate_digest"] = _digest(certificate)
            return {
                "request": request,
                "source_digest": source.digest,
                "inputs": inputs,
                "receipts": receipts,
                "setup": certificate,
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
