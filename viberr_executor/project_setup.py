"""Tool-independent setup requests and authenticated worker observations."""

import re
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Mapping
from urllib.parse import unquote, urlsplit

from .build_plan import (
    MAX_AUTOMATIC_EVIDENCE,
    MAX_DOWNLOAD_BYTES,
    MAX_PACKAGE_BYTES,
    MAX_PLAN_BYTES,
    _evidence,
    check_command,
    evidence_path,
    relative_path,
)
from .contracts import (
    Manifest,
    Rejected,
    canonical,
    digest,
    identifier,
    public_host,
    sha256,
)

SCHEMA_VERSION = 1
MAX_INPUTS = 128
MAX_DOWNLOADS = 128
MAX_COMMANDS = 32
MAX_PRIOR_RECEIPTS = 32
MAX_HELPER_BYTES = 16 * 1024
MAX_STDOUT_BYTES = 4096
MAX_BEHAVIOR_CASES = 8
MAX_VERIFICATION_PROOF_BYTES = 48 * 1024
CONTROL_REPLACEMENTS = ("missing", "inert")
EMPTY_DOWNLOAD_BATCH = canonical([])
SETUP_RESOURCE_LIMITS = ("memory_mb", "pids", "workspace_mb")
PROJECT_PROFILES = {
    "acquire": "project-acquire",
    "setup": "project-setup",
    "verify": "project-verify",
}


def _fields(value: Any, required: set[str], optional: set[str] | None = None) -> dict:
    allowed = required | (optional or set())
    if not isinstance(value, dict) or not required <= value.keys() <= allowed:
        raise Rejected("Invalid project setup fields.")
    return value


def _items(value: Any, limit: int, *, required: bool = False) -> list:
    if not isinstance(value, list) or not int(required) <= len(value) <= limit:
        raise Rejected("Project setup list exceeds its limits.")
    return value


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise Rejected("Invalid project setup text.")
    try:
        if len(value.encode()) <= limit:
            return value
    except UnicodeEncodeError:
        pass
    raise Rejected("Invalid project setup text.")


def _version(value: Any) -> None:
    if type(value) is not int or value != SCHEMA_VERSION:
        raise Rejected("Unsupported project setup schema.")


def _unique(values: list[str]) -> None:
    if len(set(values)) != len(values):
        raise Rejected("Project setup paths must be unique.")


def _file_targets(paths: list[str]) -> None:
    _unique(paths)
    targets = set(paths)
    if any(
        str(parent) in targets
        for path in paths
        for parent in PurePosixPath(path).parents
    ):
        raise Rejected("A project input cannot be both a file and directory.")


def _public_url(value: Any) -> str:
    url = _text(value, 2048)
    if not re.fullmatch(r"https://[^/?#]+/[^?#]*", url) or any(
        not 33 <= ord(char) <= 126 for char in url
    ):
        raise Rejected("Use a public HTTPS input URL without a query or fragment.")
    try:
        parsed = urlsplit(url)
        path = unquote(parsed.path, errors="strict")
    except (ValueError, UnicodeError):
        raise Rejected("Invalid public input URL.") from None
    if (
        not public_host(parsed.netloc)
        or re.search(r"%(?![0-9A-Fa-f]{2})", parsed.path)
        or path.count("/") != parsed.path.count("/")
        or set(path.split("/")) & {".", ".."}
        or any(char in path for char in "\\?#%")
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or "//" in path
    ):
        raise Rejected("Invalid public input URL path or authority.")
    return url


def parse_downloads(value: Any) -> list[dict]:
    """Validate references, which require independent authorization before any fetch."""
    rows = []
    for row in _items(value, MAX_DOWNLOADS):
        entry = _fields(row, {"url", "target"}, {"metadata_url"})
        reference = {
            "url": _public_url(entry["url"]),
            "target": relative_path(entry["target"]),
        }
        if "metadata_url" in entry:
            reference["metadata_url"] = _public_url(entry["metadata_url"])
        rows.append(reference)
    _file_targets([row["target"] for row in rows])
    if len(canonical(rows)) > MAX_PLAN_BYTES:
        raise Rejected("Project download references exceed their byte limit.")
    return rows


def _command(row: dict, *, verifiers=False) -> dict:
    args = _items(row["argv"], 64, required=True)
    # The historical parser is part of the installed recipe hash. INPUTS has
    # the same operand syntax and length as SOURCE for validation purposes.
    checked = [
        arg.replace("${INPUTS}", "${SOURCE}") if isinstance(arg, str) else arg
        for arg in args
    ]
    if verifiers:
        checked = [
            arg.replace("${VERIFIERS}", "${SOURCE}") if isinstance(arg, str) else arg
            for arg in checked
        ]
    command = check_command({"cwd": row["cwd"], "argv": checked})
    return {"cwd": command.cwd, "argv": list(args)}


def _setup_step(row: Any) -> dict:
    row = _fields(row, {"cwd", "argv", "outputs"}, {"requests", "helper"})
    outputs = [
        evidence_path(path) for path in _items(row["outputs"], MAX_AUTOMATIC_EVIDENCE)
    ]
    _file_targets(outputs)
    step = {**_command(row), "outputs": outputs}
    if "requests" in row:
        path = evidence_path(row["requests"])
        if not path.startswith("scratch/") or path not in outputs:
            raise Rejected("A download batch must be a declared scratch output.")
        step["requests"] = path
    if "helper" in row:
        helper = _fields(row["helper"], {"path", "text"})
        path = evidence_path(helper["path"])
        if not path.startswith("scratch/"):
            raise Rejected("A temporary helper must be staged under scratch.")
        _file_targets([*outputs, path])
        step["helper"] = {"path": path, "text": _text(helper["text"], MAX_HELPER_BYTES)}
    return step


def _literal_path(path: str) -> str:
    if "${" in path:
        raise Rejected("A verification path cannot contain nested substitutions.")
    return path


def subject_operand(subject: str) -> str:
    root, path = subject.split("/", 1)
    return f"${{{root.upper()}}}/{path}"


def _expected_controls(check: dict) -> list[tuple[int | None, str]]:
    cases: list[int | None]
    if "subject" in check:
        cases = [None]
    elif (behavior := check.get("behavior")) and check["argv"][0] != subject_operand(
        behavior["subject"]
    ):
        cases = list(range(len(behavior["cases"])))
    else:
        return []
    return [
        (index, replacement) for index in cases for replacement in CONTROL_REPLACEMENTS
    ]


def _verifier_operand(check: dict, subject: str) -> str | None:
    argv = check["argv"]
    operand = subject_operand(subject)
    interpreter = "/" not in argv[0] or argv[0].startswith("${INPUTS}/")
    protected = {"${SOURCE}/" + path for path in check.get("verifier_inputs", [])}
    if helper := check.get("helper"):
        protected.add("${VERIFIERS}/" + helper["path"])
    for arg in argv[:2]:
        if arg.startswith("${INPUTS}/"):
            _literal_path(relative_path(arg.removeprefix("${INPUTS}/")))
            protected.add(arg)
    if (
        len(argv) >= 2
        and argv[0] != operand
        and argv[0] in protected
        and argv[1] == operand
    ):
        return argv[0]
    if (
        len(argv) >= 3
        and interpreter
        and argv[1] != operand
        and argv[1] in protected
        and argv[2] == operand
    ):
        return argv[1]
    return None


def invokes_inline_verifier(check: dict) -> bool:
    helper, subject = check.get("helper"), check.get("subject")
    return bool(
        helper
        and subject
        and _verifier_operand(check, subject) == "${VERIFIERS}/" + helper["path"]
    )


def _behavior(value: Any, check: dict) -> dict:
    row = _fields(value, {"subject", "cases"})
    subject = _literal_path(evidence_path(row["subject"]))
    if check["argv"][0] != subject_operand(subject) and not _verifier_operand(
        check, subject
    ):
        raise Rejected(
            "A behavioral check must directly invoke its declared subject or a frozen verifier."
        )
    cases = []
    for item in _items(row["cases"], MAX_BEHAVIOR_CASES):
        case = _fields(item, {"stdin", "stdout"})
        cases.append(
            {key: _text(case[key], MAX_STDOUT_BYTES) for key in ("stdin", "stdout")}
        )
    if len(cases) < 2 or any(
        len({case[key].strip() for case in cases if case[key].strip()}) != len(cases)
        for key in ("stdin", "stdout")
    ):
        raise Rejected(
            "Behavioral checks require distinct nonempty input and output cases."
        )
    if any(case["stdin"].split() == case["stdout"].split() for case in cases):
        raise Rejected("Behavioral evidence cannot directly echo its case input.")
    return {"subject": subject, "cases": cases}


def _check(row: Any) -> dict:
    row = _fields(
        row,
        {"cwd", "argv", "evidence"},
        {"behavior", "verifier_inputs", "subject", "helper"},
    )
    check = _command(row, verifiers="helper" in row)
    evidence = []
    paths = []
    has_stdout = False
    for item in _items(
        row["evidence"], MAX_AUTOMATIC_EVIDENCE, required="behavior" not in row
    ):
        if isinstance(item, dict) and item.get("kind") == "stdout":
            _fields(item, {"kind", "exact"})
            if has_stdout:
                raise Rejected("Use one exact stdout expectation per check.")
            has_stdout = True
            exact = _text(item["exact"], MAX_STDOUT_BYTES)
            if not exact.strip():
                raise Rejected(
                    "An exact stdout expectation must contain meaningful text."
                )
            evidence.append({"kind": "stdout", "exact": exact})
        else:
            parsed = _evidence(item)
            paths.append(parsed.path)
            expected: dict = {"kind": parsed.kind, "path": parsed.path}
            if parsed.kind == "zip":
                expected["required_entries"] = list(parsed.required_entries)
                if "entry_prefixes" in item:
                    expected["entry_prefixes"] = {
                        entry: prefix.hex() for entry, prefix in parsed.entry_prefixes
                    }
            if parsed.prefix:
                expected["prefix"] = parsed.prefix.hex()
            evidence.append(expected)
    _file_targets(paths)
    check["evidence"] = evidence
    if "verifier_inputs" in row:
        check["verifier_inputs"] = [
            _literal_path(relative_path(path))
            for path in _items(row["verifier_inputs"], MAX_INPUTS)
        ]
        _file_targets(check["verifier_inputs"])
    if "helper" in row:
        helper = _fields(row["helper"], {"path", "text"})
        check["helper"] = {
            "path": _literal_path(relative_path(helper["path"])),
            "text": _text(helper["text"], MAX_HELPER_BYTES),
        }
    if "subject" in row:
        subject = _literal_path(evidence_path(row["subject"]))
        if not any(
            item["kind"] in {"junit", "lint"} for item in evidence
        ) or not _verifier_operand(check, subject):
            raise Rejected(
                "Report evidence requires a distinct suite subject and directly invoked frozen verifier."
            )
        check["subject"] = subject
    if "behavior" in row:
        if evidence:
            raise Rejected(
                "Use separate commands for behavioral cases and ordinary evidence."
            )
        check["behavior"] = _behavior(row["behavior"], check)
    return check


def parse_request(value: Any) -> dict:
    """Validate untrusted intent without selecting a tool or granting authority."""
    row = _fields(
        value, {"schema_version", "inputs", "downloads", "setup", "checks", "handoff"}
    )
    _version(row["schema_version"])
    inputs = []
    for item in _items(row["inputs"], MAX_INPUTS):
        entry = _fields(item, {"path", "sha256"})
        checksum = entry["sha256"]
        inputs.append(
            {
                "path": relative_path(entry["path"]),
                "sha256": "" if checksum == "" else sha256(checksum),
            }
        )
    _file_targets([entry["path"] for entry in inputs])
    setup = [_setup_step(step) for step in _items(row["setup"], MAX_COMMANDS)]
    checks = [
        _check(check) for check in _items(row["checks"], MAX_COMMANDS, required=True)
    ]
    handoff = [
        evidence_path(path) for path in _items(row["handoff"], MAX_AUTOMATIC_EVIDENCE)
    ]
    _file_targets(handoff)
    generated_paths = [path for step in setup for path in step["outputs"]]
    verifier_paths = {
        path for check in checks for path in check.get("verifier_inputs", [])
    }
    input_paths = {row["path"] for row in inputs}
    if not verifier_paths <= input_paths:
        raise Rejected(
            "Declare every protected verifier in the candidate input inventory."
        )
    for check in checks:
        subject = check.get("subject") or check.get("behavior", {}).get("subject", "")
        if (
            subject.startswith("source/")
            and subject.removeprefix("source/") not in input_paths
        ):
            raise Rejected(
                "Declare each source verification subject in the candidate input inventory."
            )
        if subject and any(item.get("path") == subject for item in check["evidence"]):
            raise Rejected("A verification subject cannot also be report output.")
        if behavior := check.get("behavior"):
            subject = behavior["subject"]
            if subject.startswith("scratch/") and generated_paths.count(subject) != 1:
                raise Rejected(
                    "A scratch subject requires one declared setup output producer."
                )
            if (
                subject.startswith("source/")
                and subject.removeprefix("source/") in verifier_paths
            ):
                raise Rejected(
                    "The tested subject cannot also be a protected verifier input."
                )
        if (
            check.get("subject", "").startswith("scratch/")
            and generated_paths.count(check["subject"]) != 1
        ):
            raise Rejected(
                "A scratch suite subject requires one declared setup output producer."
            )
    request_paths = {step["requests"] for step in setup if "requests" in step}
    if any(generated_paths.count(path) != 1 for path in request_paths):
        raise Rejected("Each download batch must have only one declared producer.")
    helper_paths = [step["helper"]["path"] for step in setup if "helper" in step]
    _file_targets([*sorted(set(generated_paths)), *helper_paths])
    if any(
        not path.startswith("source/") or generated_paths.count(path) != 1
        for path in handoff
    ):
        raise Rejected(
            "Generated handoff files must each have one declared source output."
        )
    request = {
        "schema_version": SCHEMA_VERSION,
        "inputs": inputs,
        "downloads": parse_downloads(row["downloads"]),
        "setup": setup,
        "checks": checks,
        "handoff": handoff,
    }
    if len(canonical(request)) > MAX_PLAN_BYTES:
        raise Rejected("Project setup request exceeds its byte limit.")
    return request


def bind_inputs(
    request: Any,
    files: Mapping[str, tuple[int, bytes]],
    *,
    allow_anticipated: bool = False,
) -> dict:
    """Fill the hashes from exact source bytes and preserve only truly absent paths."""
    result = parse_request(request)
    for entry in result["inputs"]:
        found = files.get(entry["path"])
        if found is None:
            path = PurePosixPath(entry["path"])
            if any(str(parent) in files for parent in path.parents) or any(
                name.startswith(entry["path"] + "/") for name in files
            ):
                raise Rejected(
                    "An anticipated project input conflicts with the source."
                )
            if not allow_anticipated or entry["sha256"]:
                raise Rejected("A bound project input is missing from the source.")
            continue
        checksum = digest(found[1])
        if entry["sha256"] and entry["sha256"] != checksum:
            raise Rejected("A bound project input differs from the source.")
        entry["sha256"] = checksum
    return result


def _size(value: Any, limit: int) -> int:
    if type(value) is not int or not 0 <= value <= limit:
        raise Rejected("Project setup byte count exceeds its limits.")
    return value


def _verified_inputs(value: Any) -> list[dict]:
    rows: list[dict] = []
    for row in _items(value, MAX_DOWNLOADS):
        row = _fields(row, {"url", "target", "sha256", "size", "provenance_digest"})
        size = _size(row["size"], MAX_PACKAGE_BYTES)
        if not size:
            raise Rejected("Verified project inputs must contain bytes.")
        rows.append(
            {
                "url": _public_url(row["url"]),
                "target": relative_path(row["target"]),
                "sha256": sha256(row["sha256"]),
                "size": size,
                "provenance_digest": sha256(row["provenance_digest"]),
            }
        )
    _file_targets([row["target"] for row in rows])
    if sum(row["size"] for row in rows) > MAX_DOWNLOAD_BYTES:
        raise Rejected("Verified project inputs exceed their cumulative byte limit.")
    return rows


def verified_inputs_digest(inputs: Any) -> str:
    return digest(canonical(_verified_inputs(inputs)))


def _require_references(references: list[dict], inputs: list[dict]) -> None:
    acquired = {row["target"]: row["url"] for row in inputs}
    if any(acquired.get(row["target"]) != row["url"] for row in references):
        raise Rejected("A verified project input differs from its requested reference.")


def _prior_receipts(value: Any) -> list[dict]:
    receipts = []
    for raw in _items(value, MAX_PRIOR_RECEIPTS):
        row = _fields(raw, {"operation_id", "receipt_digest"})
        try:
            operation_id = identifier(row["operation_id"])
        except ValueError:
            raise Rejected("Invalid prior project setup operation ID.") from None
        receipts.append(
            {
                "operation_id": operation_id,
                "receipt_digest": sha256(row["receipt_digest"]),
            }
        )
    if len({row["operation_id"] for row in receipts}) != len(receipts):
        raise Rejected("Prior project setup operation IDs must be unique.")
    return receipts


def eligible_build_output_paths(request: Any) -> set[str]:
    from .build_outputs import ZIP_PREFIX

    return {
        item["path"]
        for check in parse_request(request)["checks"]
        for item in check["evidence"]
        if item["kind"] == "zip"
        or item["kind"] == "file"
        and item.get("prefix", "").startswith(ZIP_PREFIX.hex())
    }


def _verification_context(
    value, request, inputs, receipts, protected_inputs, build_outputs
):
    from .build_outputs import BuildOutputError, parse_build_outputs

    binding = _fields(
        value,
        {
            "commit_sha",
            "tree_sha",
            "purpose",
            "baseline_digest",
            "checks_digest",
            "verifier_digest",
            "request_digest",
            "setup_operation_id",
            "setup_receipt_digest",
            "prior_receipts_digest",
            "inputs_digest",
        },
    )
    objects = (binding["commit_sha"], binding["tree_sha"])
    if (
        any(
            not isinstance(obj, str)
            or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", obj)
            for obj in objects
        )
        or len(objects[0]) != len(objects[1])
        or binding["purpose"] not in ("builder", "independent")
    ):
        raise Rejected(
            "Bind project verification to an exact commit, tree and purpose."
        )
    sha256(binding["baseline_digest"])
    if not receipts or receipts[-1] != {
        "operation_id": binding["setup_operation_id"],
        "receipt_digest": binding["setup_receipt_digest"],
    }:
        raise Rejected(
            "Project verification requires its exact terminal setup receipt."
        )
    checks = request["checks"]
    if not any("behavior" in check for check in checks):
        raise Rejected("Project verification requires independent behavioral cases.")
    if (
        2048
        + sum(
            630
            + 110 * len(check.get("behavior", {}).get("cases", []))
            + 220 * len(_expected_controls(check))
            for check in checks
        )
        > MAX_VERIFICATION_PROOF_BYTES
    ):
        raise Rejected(
            "Project checks and controls exceed the bounded verification proof."
        )
    if any(
        "subject" not in check
        and any(item["kind"] in {"junit", "lint"} for item in check["evidence"])
        for check in checks
    ):
        raise Rejected(
            "Report verification requires its exact suite subject and frozen launcher."
        )
    staged_targets = {row["target"] for row in inputs}
    for check in checks:
        subject = check.get("subject") or check.get("behavior", {}).get("subject")
        if subject is None or check["argv"][0] == subject_operand(subject):
            continue
        if "subject" in check and not (
            subject.startswith("source/")
            and subject.removeprefix("source/") in check.get("verifier_inputs", [])
            or invokes_inline_verifier(check)
        ):
            raise Rejected(
                "Report verification requires a protected suite or its invoked frozen inline verifier."
            )
        verifier = _verifier_operand(check, subject)
        for operand in (verifier, check["argv"][0]):
            if (
                operand
                and operand.startswith("${INPUTS}/")
                and operand.removeprefix("${INPUTS}/") not in staged_targets
            ):
                raise Rejected("The frozen verifier must be an exact acquired input.")
    protected = []
    for row in _items(protected_inputs, MAX_INPUTS):
        row = _fields(row, {"path", "sha256", "mode"})
        if row["mode"] not in (0o644, 0o755) or type(row["mode"]) is not int:
            raise Rejected(
                "Protected verifier inputs require exact regular-file modes."
            )
        protected.append(
            {
                "path": relative_path(row["path"]),
                "sha256": sha256(row["sha256"]),
                "mode": row["mode"],
            }
        )
    protected.sort(key=lambda row: row["path"])
    paths = [row["path"] for row in protected]
    _file_targets(paths)
    expected_paths = {
        path for check in checks for path in check.get("verifier_inputs", [])
    }
    candidate_inputs = {row["path"]: row["sha256"] for row in request["inputs"]}
    if set(paths) != expected_paths or any(
        candidate_inputs[row["path"]] != row["sha256"] for row in protected
    ):
        raise Rejected(
            "Project verification differs from the complete bound verifier inventory."
        )
    expected_digests = {
        "verifier_digest": digest(canonical(protected)),
        "request_digest": digest(canonical(request)),
        "checks_digest": digest(canonical(checks)),
        "prior_receipts_digest": digest(canonical(receipts)),
        "inputs_digest": verified_inputs_digest(inputs),
    }
    if any(binding[key] != checksum for key, checksum in expected_digests.items()):
        raise Rejected(
            "The verification binding differs from its request, checks or receipt lineage."
        )
    try:
        selection = list(parse_build_outputs(build_outputs))
    except BuildOutputError as error:
        raise Rejected(str(error)) from None
    if selection and (
        binding["purpose"] != "independent"
        or not set(selection) <= eligible_build_output_paths(request)
    ):
        raise Rejected(
            "Select declared build packages only for independent project verification."
        )
    return {
        "verification": dict(binding),
        "protected_inputs": protected,
        "build_outputs": selection,
    }


def context_document(
    request: Any,
    *,
    mode: str,
    source_digest: str,
    policy_digest: str,
    worker_binding: str,
    download_batch: Any = None,
    verified_inputs: Any = None,
    prior_receipts: Any = None,
    verification: Any = None,
    protected_inputs: Any = None,
    build_outputs: Any = None,
) -> dict:
    """Bind an operation after the runner has independently established authority."""
    request = parse_request(request)
    inputs = _verified_inputs([] if verified_inputs is None else verified_inputs)
    receipts = _prior_receipts([] if prior_receipts is None else prior_receipts)
    batch = parse_downloads([] if download_batch is None else download_batch)
    if mode == "acquire":
        if download_batch is None:
            batch = request["downloads"]
        if not batch or inputs:
            raise Rejected("Acquisition requires a nonempty download batch.")
        if batch != request["downloads"] and not receipts:
            raise Rejected("Supplemental acquisition requires a prior worker receipt.")
    elif mode in ("setup", "verify"):
        if batch:
            raise Rejected("Offline project commands cannot fetch inputs.")
        if inputs and not receipts:
            raise Rejected("Offline verified inputs require prior worker receipts.")
        _require_references(request["downloads"], inputs)
        if mode == "verify" and any(not row["sha256"] for row in request["inputs"]):
            raise Rejected("Verification requires every candidate input to be bound.")
    else:
        raise Rejected("Unsupported project setup operation.")
    context = {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "request": request,
        "source_digest": sha256(source_digest),
        "policy_digest": sha256(policy_digest),
        "worker_binding": sha256(worker_binding),
        "download_batch": batch,
        "verified_inputs": inputs,
        "prior_receipts": receipts,
    }
    if verification is not None:
        if mode != "verify":
            raise Rejected(
                "Verification bindings belong to the offline verification operation."
            )
        context.update(
            _verification_context(
                verification,
                request,
                inputs,
                receipts,
                [] if protected_inputs is None else protected_inputs,
                [] if build_outputs is None else build_outputs,
            )
        )
    elif protected_inputs is not None or build_outputs is not None:
        raise Rejected(
            "Protected verifier inputs and output selections require a verification binding."
        )
    return context


def check_context(
    document: Any, manifest: Manifest, *, policy_digest: str, worker_binding: str
) -> dict:
    """Require the original sealed operation context and the locally trusted authority."""
    row = _fields(
        document,
        {
            "schema_version",
            "mode",
            "request",
            "source_digest",
            "policy_digest",
            "worker_binding",
            "download_batch",
            "verified_inputs",
            "prior_receipts",
        },
        {"verification", "protected_inputs", "build_outputs"},
    )
    _version(row["schema_version"])
    checked = context_document(
        row["request"],
        mode=row["mode"],
        source_digest=row["source_digest"],
        policy_digest=row["policy_digest"],
        worker_binding=row["worker_binding"],
        download_batch=row["download_batch"],
        verified_inputs=row["verified_inputs"],
        prior_receipts=row["prior_receipts"],
        verification=row.get("verification"),
        protected_inputs=row.get("protected_inputs"),
        build_outputs=row.get("build_outputs"),
    )
    if (
        canonical(checked) != canonical(row)
        or manifest.context_digest != digest(canonical(checked))
        or manifest.source_digest != checked["source_digest"]
        or policy_digest != checked["policy_digest"]
        or worker_binding != checked["worker_binding"]
        or manifest.profile_id != PROJECT_PROFILES[checked["mode"]]
        or manifest.phase != ("validation" if checked["mode"] == "verify" else "setup")
        or any(
            receipt["operation_id"] == manifest.operation_id
            for receipt in checked["prior_receipts"]
        )
        or checked["mode"] != "acquire"
        and manifest.network_hosts
    ):
        raise Rejected(
            "Project setup context differs from its trusted source or policy binding."
        )
    return checked


def _observed_files(value: Any, limit: int) -> list[dict]:
    files: list[dict] = []
    for row in _items(value, MAX_AUTOMATIC_EVIDENCE):
        row = _fields(row, {"path", "sha256", "size"})
        files.append(
            {
                "path": evidence_path(row["path"]),
                "sha256": sha256(row["sha256"]),
                "size": _size(row["size"], limit),
            }
        )
    _file_targets([row["path"] for row in files])
    if sum(row["size"] for row in files) > limit:
        raise Rejected("Observed project files exceed the workspace limit.")
    return files


def _exit_code(value: Any) -> int:
    if type(value) is not int or not -255 <= value <= 255:
        raise Rejected("Invalid observed project command exit status.")
    return value


def _launches(
    value: Any,
    steps: list[dict],
    input_digests: dict[str, str],
    *,
    check: bool,
    complete: bool,
    require_outputs: bool,
    limit: int,
) -> list[dict]:
    launches = []
    rows = _items(value, len(steps))
    if complete and len(rows) != len(steps):
        raise Rejected("The worker skipped a required project command.")
    for row, step in zip(rows, steps):
        row = _fields(
            row,
            {
                "cwd",
                "argv",
                "executable_sha256",
                "exit_code",
                "stdout_sha256",
                "outputs",
            },
        )
        command = _command(row)
        if command != {"cwd": step["cwd"], "argv": step["argv"]}:
            raise Rejected("A worker launch differs from its project command.")
        executable = command["argv"][0]
        executable_digest = sha256(row["executable_sha256"])
        if (
            executable.startswith("${INPUTS}/")
            and input_digests.get(executable.removeprefix("${INPUTS}/"))
            != executable_digest
        ):
            raise Rejected(
                "A direct project launch differs from its staged verified input."
            )
        exit_code = _exit_code(row["exit_code"])
        stdout = sha256(row["stdout_sha256"])
        outputs = _observed_files(row["outputs"], limit)
        if check:
            expected_paths = {
                item["path"] for item in step["evidence"] if "path" in item
            }
            expected_stdout = next(
                (
                    item["exact"]
                    for item in step["evidence"]
                    if item["kind"] == "stdout"
                ),
                None,
            )
        else:
            expected_paths = set(step["outputs"])
            expected_stdout = None
        observed_paths = {item["path"] for item in outputs}
        if not observed_paths <= expected_paths or (
            require_outputs
            and (
                exit_code != 0
                or observed_paths != expected_paths
                or expected_stdout is not None
                and stdout != digest(expected_stdout.encode())
            )
        ):
            raise Rejected(
                "The worker did not observe the required project command outputs."
            )
        launches.append(
            {
                **command,
                "executable_sha256": executable_digest,
                "exit_code": exit_code,
                "stdout_sha256": stdout,
                "outputs": outputs,
            }
        )
    return launches


def _next_downloads(value: Any, launches: list[dict], steps: list[dict]) -> dict | None:
    if value is None:
        return None
    row = _fields(value, {"path", "sha256", "downloads"})
    path = evidence_path(row["path"])
    checksum = sha256(row["sha256"])
    downloads = parse_downloads(row["downloads"])
    if not downloads:
        raise Rejected("An additional download batch must be nonempty.")
    content = canonical(downloads)
    output = {"path": path, "sha256": digest(content), "size": len(content)}
    if (
        not launches
        or steps[len(launches) - 1].get("requests") != path
        or output not in launches[-1]["outputs"]
        or output["sha256"] != checksum
    ):
        raise Rejected(
            "Additional download references lack their observed producer output."
        )
    return {"path": path, "sha256": checksum, "downloads": downloads}


def _operation_evidence(
    value: Any, context: dict, *, clean_exit: bool, limit: int
) -> dict:
    row = _fields(value, {"inputs", "launches", "next_downloads", "handoff"})
    inputs = _verified_inputs(row["inputs"])
    mode = context["mode"]
    steps = (
        []
        if mode == "acquire"
        else context["request"]["checks" if mode == "verify" else "setup"]
    )
    complete = clean_exit and row["next_downloads"] is None
    if mode == "acquire":
        _require_references(inputs, context["download_batch"])
        if complete:
            _require_references(context["download_batch"], inputs)
    elif inputs != context["verified_inputs"]:
        raise Rejected("Offline project commands used different verified inputs.")
    if row["next_downloads"] is not None and (mode != "setup" or not clean_exit):
        raise Rejected(
            "Only an observed offline setup step may request more downloads."
        )
    launches = _launches(
        row["launches"],
        steps,
        {row["target"]: row["sha256"] for row in inputs},
        check=mode == "verify",
        complete=complete,
        require_outputs=clean_exit,
        limit=limit,
    )
    pending_downloads = _next_downloads(row["next_downloads"], launches, steps)
    if mode == "setup" and clean_exit:
        finished_steps = launches[:-1] if pending_downloads else launches
        for launch, step in zip(finished_steps, steps):
            path = step.get("requests")
            expected = {
                "path": path,
                "sha256": digest(EMPTY_DOWNLOAD_BATCH),
                "size": len(EMPTY_DOWNLOAD_BATCH),
            }
            if path and expected not in launch["outputs"]:
                raise Rejected(
                    "A project setup launch omitted its observed download batch."
                )
    if pending_downloads:
        targets = [row["target"] for row in [*inputs, *pending_downloads["downloads"]]]
        if len(targets) > MAX_DOWNLOADS:
            raise Rejected(
                "Additional downloads exceed the cumulative project input limit."
            )
        _file_targets(targets)
    handoff = _observed_files(row["handoff"], limit)
    expected_handoff = (
        set(context["request"]["handoff"]) if mode == "setup" and complete else set()
    )
    observed = {
        output["path"]: output for launch in launches for output in launch["outputs"]
    }
    if {output["path"] for output in handoff} != expected_handoff or any(
        observed.get(output["path"]) != output for output in handoff
    ):
        raise Rejected(
            "Generated file handoff differs from its observed setup outputs."
        )
    return {
        "inputs": inputs,
        "launches": launches,
        "next_downloads": pending_downloads,
        "handoff": handoff,
    }


def _clean_exit(result: dict, deadline: str) -> bool:
    if (
        result["exit_code"] != 0
        or result["canceled"]
        or result["timed_out"]
        or result.get("error")
        or result.get("export_error")
        or result.get("wait_reason")
    ):
        return False
    if result.get("log_truncated") is not False:
        raise Rejected("Clean project completion requires complete logs.")
    started, ended = result.get("started_at"), result.get("ended_at")
    if (
        not isinstance(started, (int, float))
        or not isinstance(ended, (int, float))
        or isinstance(started, bool)
        or isinstance(ended, bool)
        or not 0 < started <= ended < datetime.fromisoformat(deadline).timestamp()
    ):
        raise Rejected(
            "Clean project completion requires worker timing within the deadline."
        )
    return True


def validate_verification_report(report: Any, *, binding_digest: str) -> dict:
    """Validate the bounded public projection of the private verification evidence."""
    from .build_outputs import (
        MAX_BUILD_OUTPUT_BYTES,
        MAX_BUILD_OUTPUTS,
        BuildOutputError,
        parse_build_outputs,
    )

    row = _fields(
        report,
        {
            "schema_version",
            "state",
            "binding_digest",
            "replay_digest",
            "checks",
            "build_outputs",
        },
    )
    _version(row["schema_version"])
    if (
        row["state"] not in ("passed", "failed")
        or sha256(row["binding_digest"]) != sha256(binding_digest)
        or len(canonical(row)) > MAX_VERIFICATION_PROOF_BYTES
    ):
        raise Rejected("Project verification report differs from its bound operation.")
    sha256(row["replay_digest"])
    completed = row["state"] == "passed"
    for entry in _items(row["checks"], MAX_COMMANDS, required=completed):
        check = _fields(
            entry,
            {
                "check_digest",
                "executable_sha256",
                "exit_code",
                "stdout_sha256",
                "evidence_digest",
                "evidence_count",
                "counts",
                "behavior",
                "suite_subject_sha256",
                "controls",
            },
        )
        for key in (
            "check_digest",
            "executable_sha256",
            "stdout_sha256",
            "evidence_digest",
        ):
            sha256(check[key])
        _size(check["evidence_count"], MAX_AUTOMATIC_EVIDENCE)
        counts = _fields(
            check["counts"], {"tests", "skipped", "failures", "errors", "issues"}
        )
        for count in counts.values():
            _size(count, 10_000_000)
        if completed and (
            _exit_code(check["exit_code"])
            or counts["failures"]
            or counts["errors"]
            or counts["issues"]
            or counts["skipped"]
            and not counts["tests"]
        ):
            raise Rejected(
                "A passing project verification includes a failed command or check."
            )
        _exit_code(check["exit_code"])
        suite = check["suite_subject_sha256"]
        if suite is not None:
            sha256(suite)
        controls = []
        for item in _items(check["controls"], 2 * MAX_BEHAVIOR_CASES):
            control = _fields(
                item,
                {
                    "case",
                    "replacement",
                    "exit_code",
                    "stdout_sha256",
                    "evidence_digest",
                },
            )
            case = control["case"]
            if case is not None:
                _size(case, MAX_BEHAVIOR_CASES - 1)
            if (
                control["replacement"] not in CONTROL_REPLACEMENTS
                or not 0 <= _exit_code(control["exit_code"]) < 125
            ):
                raise Rejected("A project verification control did not complete.")
            sha256(control["stdout_sha256"])
            sha256(control["evidence_digest"])
            controls.append((case, control["replacement"]))
        if check["behavior"] is not None:
            behavior = _fields(check["behavior"], {"subject_sha256", "cases"})
            sha256(behavior["subject_sha256"])
            cases = _items(behavior["cases"], MAX_BEHAVIOR_CASES)
            if completed and len(cases) < 2:
                raise Rejected(
                    "A passing behavioral check requires its independent cases."
                )
            for item in cases:
                case = _fields(item, {"exit_code", "stdout_sha256"})
                sha256(case["stdout_sha256"])
                if _exit_code(case["exit_code"]) and completed:
                    raise Rejected("A passing behavioral check includes a failed case.")
        else:
            cases = []
        expected_controls: list[tuple[int | None, str]]
        if suite is not None:
            expected_controls = [
                (None, replacement) for replacement in CONTROL_REPLACEMENTS
            ]
        elif controls and check["behavior"] is not None:
            expected_controls = [
                (index, replacement)
                for index in range(len(cases))
                for replacement in CONTROL_REPLACEMENTS
            ]
        else:
            expected_controls = []
        if (
            controls != expected_controls
            or suite is not None
            and check["behavior"] is not None
        ):
            raise Rejected(
                "A project verification report contains incomplete or unordered controls."
            )
    outputs = _items(row["build_outputs"], MAX_BUILD_OUTPUTS)
    if not completed and outputs:
        raise Rejected("Failed project verification cannot retain build packages.")
    for output in outputs:
        _fields(output, {"path", "bytes", "sha256"})
        sha256(output["sha256"])
        if not _size(output["bytes"], MAX_BUILD_OUTPUT_BYTES):
            raise Rejected("A retained build package must contain bytes.")
    try:
        parse_build_outputs([item["path"] for item in outputs])
    except BuildOutputError as error:
        raise Rejected(str(error)) from None
    if sum(item["bytes"] for item in outputs) > MAX_BUILD_OUTPUT_BYTES:
        raise Rejected("Retained project build packages exceed their aggregate bound.")
    return row


def _verification_observation(report, context, *, clean_exit):
    proof = validate_verification_report(
        report, binding_digest=digest(canonical(context["verification"]))
    )
    checks = context["request"]["checks"]
    observed = proof["checks"]
    inputs = {entry["path"]: entry["sha256"] for entry in context["request"]["inputs"]}
    if (
        clean_exit != (proof["state"] == "passed")
        or len(observed) > len(checks)
        or clean_exit
        and len(observed) != len(checks)
        or not {row["path"] for row in proof["build_outputs"]}
        <= set(context["build_outputs"])
    ):
        raise Rejected("The worker skipped a frozen verification obligation.")
    for check, row in zip(checks, observed):
        behavior = check.get("behavior")
        if (
            row["check_digest"] != digest(canonical(check))
            or bool(row["behavior"]) != bool(behavior)
            or bool(row["suite_subject_sha256"]) != bool(check.get("subject"))
        ):
            raise Rejected("A verification launch differs from its frozen check.")
        if [
            (item["case"], item["replacement"]) for item in row["controls"]
        ] != _expected_controls(check):
            raise Rejected(
                "A verification launch omitted its frozen negative controls."
            )
        subject = check.get("subject") or (behavior or {}).get("subject", "")
        if subject.startswith("source/") and inputs[
            subject.removeprefix("source/")
        ] != (row["suite_subject_sha256"] or row["behavior"]["subject_sha256"]):
            raise Rejected(
                "A verification subject differs from the exact candidate input."
            )
        if not clean_exit:
            continue
        if behavior:
            cases = row["behavior"]["cases"]
            if len(cases) != len(behavior["cases"]) or any(
                observed["stdout_sha256"] != digest(expected["stdout"].encode())
                for observed, expected in zip(cases, behavior["cases"], strict=True)
            ):
                raise Rejected(
                    "A behavioral case differs from its frozen expected output."
                )
            if (
                check["argv"][0] == subject_operand(behavior["subject"])
                and row["executable_sha256"] != row["behavior"]["subject_sha256"]
            ):
                raise Rejected(
                    "A direct behavioral check did not launch its exact subject."
                )
            if any(
                item["stdout_sha256"] == cases[item["case"]]["stdout_sha256"]
                for item in row["controls"]
            ):
                raise Rejected(
                    "A behavioral negative control matched the expected output."
                )
        else:
            if row["evidence_count"] != len(check["evidence"]) or (
                any(item["kind"] == "junit" for item in check["evidence"])
                and not row["counts"]["tests"]
            ):
                raise Rejected("Required project check evidence was not observed.")
            for item in check["evidence"]:
                if item["kind"] == "stdout" and row["stdout_sha256"] != digest(
                    item["exact"].encode()
                ):
                    raise Rejected("A check differs from its frozen stdout evidence.")
    return proof


def validate_observation(
    observed: Any,
    manifest: Manifest,
    document: Any,
    identity: dict,
    *,
    policy_digest: str,
) -> dict:
    """Read a receipt from the authenticated worker control channel.

    This binds observations to an operation. The caller still needs independent
    evidence to establish that a project check actually tested its requirement.
    """
    context = check_context(
        document,
        manifest,
        policy_digest=policy_digest,
        worker_binding=identity["binding_digest"],
    )
    result = observed.get("result") if isinstance(observed, dict) else None
    if (
        not isinstance(result, dict)
        or type(result.get("schema_version")) is not int
        or result["schema_version"] != SCHEMA_VERSION
        or observed.get("state") != "exited"
        or observed.get("descendants_terminated") is not True
        or result.get("terminated") is not True
        or result.get("execution_identity") != identity
        or result.get("run_id") != manifest.run_id
        or result.get("operation_id") != manifest.operation_id
        or observed.get("operation_id", manifest.operation_id) != manifest.operation_id
        or observed.get("worker_boot", identity["worker_boot"])
        != identity["worker_boot"]
        or type(result.get("timed_out")) is not bool
        or type(result.get("canceled")) is not bool
        or "exit_code" not in result
        or observed.get("receipt_digest")
        != digest(
            canonical(
                {
                    "manifest": manifest.data(),
                    "result": result,
                    "boot": identity["worker_boot"],
                }
            )
        )
    ):
        raise Rejected("Project setup requires its sealed worker observation.")
    if result["exit_code"] is not None:
        _exit_code(result["exit_code"])
    clean_exit = _clean_exit(result, manifest.deadline)
    if context.get("verification"):
        return _verification_observation(
            result.get("project_verification"), context, clean_exit=clean_exit
        )
    return _operation_evidence(
        result.get("project_setup"),
        context,
        clean_exit=clean_exit,
        limit=manifest.limits.workspace_mb * 1024**2,
    )


def verify_handoff(file: dict, content: bytes) -> None:
    """Check reobtained file bytes against a previously validated handoff observation."""
    if len(content) != file["size"] or digest(content) != file["sha256"]:
        raise Rejected(
            "Generated handoff bytes differ from the sealed worker observation."
        )
