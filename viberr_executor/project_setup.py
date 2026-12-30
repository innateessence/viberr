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
EMPTY_DOWNLOAD_BATCH = canonical([])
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


def _command(row: dict) -> dict:
    args = _items(row["argv"], 64, required=True)
    # The historical parser is part of the installed recipe hash. INPUTS has
    # the same operand syntax and length as SOURCE for validation purposes.
    checked = [
        arg.replace("${INPUTS}", "${SOURCE}") if isinstance(arg, str) else arg
        for arg in args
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


def _check(row: Any) -> dict:
    row = _fields(row, {"cwd", "argv", "evidence"})
    evidence = []
    paths = []
    has_stdout = False
    for item in _items(row["evidence"], MAX_AUTOMATIC_EVIDENCE, required=True):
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
    return {**_command(row), "evidence": evidence}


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
    return {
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
    return _operation_evidence(
        result.get("project_setup"),
        context,
        clean_exit=_clean_exit(result, manifest.deadline),
        limit=manifest.limits.workspace_mb * 1024**2,
    )


def verify_handoff(file: dict, content: bytes) -> None:
    """Check reobtained file bytes against a previously validated handoff observation."""
    if len(content) != file["size"] or digest(content) != file["sha256"]:
        raise Rejected(
            "Generated handoff bytes differ from the sealed worker observation."
        )
