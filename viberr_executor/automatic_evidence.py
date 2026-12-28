"""Inspect fresh validation outputs and validate their protected receipt."""

from hashlib import sha256 as hash_sha256
import os
from pathlib import Path
import re
import stat
from struct import Struct, error as StructError
from typing import Any, BinaryIO
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as CompressionError

from .build_downloads import CHUNK
from .build_plan import (
    MAX_AUTOMATIC_EVIDENCE,
    MAX_NATIVE_BYTES,
    MIB,
    NATIVE_EVIDENCE,
    NATIVE_HEIGHT,
    NATIVE_REPETITIONS,
    NATIVE_WIDTH,
    BuildPlan,
    BuildPlanError,
    Evidence,
    check_command,
    evidence_path,
    junit_tool_path,
    native_entrypoint,
    native_evidence_path,
    relative_path,
)
from .contracts import Rejected, canonical, digest, sha256

MAX_REPORT_BYTES = 24 * 1024
MAX_TOOLS = 16
MAX_XML_BYTES = 2 * MIB
MAX_ARTIFACT_BYTES = 128 * MIB
MAX_ZIP_EXPANDED_BYTES = 256 * MIB
MAX_ZIP_ENTRIES = 4096
MAX_CASES = 10000
ZIP_END = Struct("<4s4H2IH")
NATIVE_ARTIFACT = "native-render.png"
NATIVE_PNG_HEADER = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + Struct(">II").pack(
    NATIVE_WIDTH, NATIVE_HEIGHT
)


class EvidenceError(Rejected):
    """An expected command output was absent, unsafe or invalid."""


def inspect_path(root: Path, path: str) -> os.stat_result | None:
    current = root
    parts = Path(path).parts
    for index, part in enumerate(parts):
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return None
        if index == len(parts) - 1:
            return info
        if not stat.S_ISDIR(info.st_mode):
            raise EvidenceError(
                f"Evidence path crosses a link or non-directory. {path}"
            )
    return None


def require_absent(root: Path, evidence: tuple[Evidence, ...]) -> None:
    for entry in evidence:
        if inspect_path(root, entry.path) is not None:
            raise EvidenceError(f"Evidence existed before the command. {entry.path}")


def _xml(stream: BinaryIO) -> ElementTree.Element:
    try:
        content = stream.read(MAX_XML_BYTES + 1).decode("utf-8-sig")
        if len(content) > MAX_XML_BYTES or re.search(
            r"<!\s*(?:DOCTYPE|ENTITY)\b", content, re.IGNORECASE
        ):
            raise EvidenceError(
                "Evidence XML exceeds its bounds or contains a declaration."
            )
        return ElementTree.fromstring(content)
    except (UnicodeError, ElementTree.ParseError):
        raise EvidenceError("Evidence is not a well-formed UTF-8 XML report.") from None


JUNIT_OUTCOMES = {
    "passed": "passed",
    "pass": "passed",
    "ok": "passed",
    "success": "passed",
    "run": "",
    "executed": "",
    "completed": "",
    "notrun": "skipped",
    "disabled": "skipped",
    "skipped": "skipped",
    "skip": "skipped",
    "ignored": "skipped",
    "suppressed": "skipped",
    "pending": "skipped",
    "failure": "failure",
    "failed": "failure",
    "error": "error",
}


def _case_outcome(case: ElementTree.Element) -> str:
    if not case.get("name"):
        raise EvidenceError("JUnit contains an unnamed case.")
    results = {
        child.tag for child in case if child.tag in ("skipped", "failure", "error")
    }
    for field in ("status", "result"):
        if field not in case.attrib:
            continue
        value = re.sub(r"[\s_-]+", "", case.attrib[field].lower())
        if value not in JUNIT_OUTCOMES:
            raise EvidenceError("JUnit contains an unrecognized test outcome.")
        if outcome := JUNIT_OUTCOMES[value]:
            results.add(outcome)
    if len(results) > 1:
        raise EvidenceError("JUnit contains a case with conflicting outcomes.")
    return next(iter(results), "passed")


def _junit_summary(suite: ElementTree.Element, depth: int) -> dict[str, int]:
    if depth > 32:
        raise EvidenceError("JUnit suite nesting exceeds its bounds.")
    counters = {"tests": 0, "skipped": 0, "failures": 0, "errors": 0}
    for child in suite:
        if child.tag == "testsuite":
            for metric, count in _junit_summary(child, depth + 1).items():
                counters[metric] += count
        elif child.tag == "testcase":
            outcome = _case_outcome(child)
            counters["skipped" if outcome == "skipped" else "tests"] += 1
            if outcome == "failure":
                counters["failures"] += 1
            if outcome == "error":
                counters["errors"] += 1
    for metric in (*counters, "disabled"):
        if metric not in suite.attrib:
            continue
        value = suite.attrib[metric]
        if not re.fullmatch(r"[0-9]{1,5}", value):
            raise EvidenceError("JUnit contains an invalid suite count.")
        count = int(value)
        if metric == "disabled" and count <= counters["skipped"]:
            continue
        expected = counters.get(metric, -1)
        if metric == "tests":
            expected += counters["skipped"]
        if count != expected:
            raise EvidenceError("JUnit suite counts disagree with its test cases.")
    return counters


def _junit(root: ElementTree.Element) -> dict[str, int]:
    if root.tag not in ("testsuites", "testsuite"):
        raise EvidenceError("Expected a JUnit testsuite or testsuites report.")
    suites = sum(1 for _ in root.iter("testsuite"))
    cases = sum(1 for _ in root.iter("testcase"))
    if suites > MAX_CASES or cases > MAX_CASES:
        raise EvidenceError("JUnit suite or test inventory exceeds its bounds.")
    counters = _junit_summary(root, 0)
    if cases != counters["tests"] + counters["skipped"]:
        raise EvidenceError("JUnit test cases must belong to a test suite.")
    return counters


def _lint(root: ElementTree.Element) -> dict[str, int]:
    if (
        root.tag != "issues"
        or any(child.tag != "issue" for child in root)
        or len(root) > MAX_CASES
    ):
        raise EvidenceError("Expected a bounded lint issues report.")
    return {"issues": len(root)}


def _zip_directory(stream: BinaryIO, size: int) -> int:
    tail_size = min(size, 65535 + ZIP_END.size)
    stream.seek(-tail_size, os.SEEK_END)
    tail = stream.read(tail_size)
    index = tail.rfind(b"PK\x05\x06")
    if index < 0:
        raise EvidenceError("Evidence is not a valid ZIP artifact.")
    try:
        _, disk, start, disk_entries, entries, byte_count, offset, comment = (
            ZIP_END.unpack_from(tail, index)
        )
    except StructError:
        raise EvidenceError("Evidence has a truncated ZIP directory.") from None
    if (
        disk
        or start
        or disk_entries != entries
        or not 1 <= entries <= MAX_ZIP_ENTRIES
        or byte_count > MIB
        or offset + byte_count != size - tail_size + index
        or index + ZIP_END.size + comment != tail_size
    ):
        raise EvidenceError("Evidence ZIP directory exceeds its bounds or is invalid.")
    return entries


def _artifact_zip(stream: BinaryIO, size: int, entry: Evidence) -> None:
    count = _zip_directory(stream, size)
    names = set()
    required = set(entry.required_entries)
    prefixes = dict(entry.entry_prefixes)
    try:
        with ZipFile(stream) as archive:
            items = archive.infolist()
            if (
                len(items) != count
                or sum(item.file_size for item in items) > MAX_ZIP_EXPANDED_BYTES
            ):
                raise EvidenceError("Evidence ZIP inventory exceeds its bounds.")
            for item in items:
                name = relative_path(item.filename.rstrip("/"))
                mode = stat.S_IFMT(item.external_attr >> 16)
                if (
                    name in names
                    or item.orig_filename != item.filename
                    or mode not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG)
                    or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                ):
                    raise EvidenceError(
                        "Evidence ZIP inventory contains an unsafe or duplicate entry."
                    )
                names.add(name)
                prefix = prefixes.get(name, b"")
                with archive.open(item) as member:
                    content = member.read(max(1, len(prefix)))
                    if name in required:
                        if (
                            item.is_dir()
                            or not content
                            or not content.startswith(prefix)
                        ):
                            raise EvidenceError(
                                "Required ZIP entry has missing or invalid contents."
                            )
                        required.remove(name)
                    while member.read(CHUNK):
                        pass
    except (
        BadZipFile,
        BuildPlanError,
        CompressionError,
        EOFError,
        NotImplementedError,
        RuntimeError,
        ValueError,
    ) as exc:
        if isinstance(exc, EvidenceError):
            raise
        raise EvidenceError("Evidence is not a valid ZIP artifact.") from None
    if required:
        raise EvidenceError("Evidence ZIP is missing required entries.")


def inspect_output(root: Path, entry: Evidence) -> dict[str, Any]:
    if entry.kind == NATIVE_EVIDENCE:
        raise EvidenceError("Native X11 proof must come from the worker capture.")
    info = inspect_path(root, entry.path)
    if info is None:
        raise EvidenceError(f"Required output was not produced. {entry.path}")
    limit = MAX_XML_BYTES if entry.kind in ("junit", "lint") else MAX_ARTIFACT_BYTES
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not 0 < info.st_size <= limit
    ):
        raise EvidenceError(
            f"Evidence must be a bounded regular file without links. {entry.path}"
        )
    descriptor = os.open(root / entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if os.fstat(stream.fileno()) != info:
            raise EvidenceError(f"Evidence changed while opening. {entry.path}")
        metrics: dict[str, Any] = {}
        if entry.kind == "junit":
            metrics.update(_junit(_xml(stream)))
        elif entry.kind == "lint":
            metrics.update(_lint(_xml(stream)))
        elif entry.kind == "zip":
            _artifact_zip(stream, info.st_size, entry)
            metrics["required_entries"] = list(entry.required_entries)
        elif not stream.read(len(entry.prefix)).startswith(entry.prefix):
            raise EvidenceError(
                f"Evidence file has an invalid content prefix. {entry.path}"
            )
        stream.seek(0)
        fingerprint = hash_sha256()
        while content := stream.read(CHUNK):
            fingerprint.update(content)
    return {
        "kind": entry.kind,
        "path": entry.path,
        "bytes": info.st_size,
        "sha256": fingerprint.hexdigest(),
        **metrics,
    }


def require_passing(output: dict[str, Any]) -> None:
    if output["kind"] == "junit":
        if output["failures"] or output["errors"]:
            raise EvidenceError(f"JUnit reported failed tests. {output['path']}")
        if not output["tests"]:
            raise EvidenceError(f"JUnit reported no tests executed. {output['path']}")
    if output["kind"] == "lint" and output["issues"]:
        raise EvidenceError(f"Lint reported issues. {output['path']}")


def native_output(report: dict[str, Any]) -> dict[str, Any] | None:
    return next(
        (
            output
            for row in report["checks"]
            for output in row["evidence"]
            if output["kind"] == NATIVE_EVIDENCE
        ),
        None,
    )


def verify_native_png(content: bytes, output: dict[str, Any]) -> None:
    if (
        len(content) > MAX_NATIVE_BYTES
        or not content.startswith(NATIVE_PNG_HEADER)
        or len(content) != output["bytes"]
        or digest(content) != output["sha256"]
    ):
        raise EvidenceError("Native render PNG differs from its protected receipt.")


def report_for(plan: BuildPlan, source_digest: str, plan_digest: str) -> dict[str, Any]:
    # The content-verified archives identify toolchains. Keep remaining package pins bounded.
    packages = sorted(plan.packages, key=lambda package: package.format == "file")
    tools = list(
        dict.fromkeys(
            (package.name, package.version, package.sha256) for package in packages
        )
    )
    return {
        "schema_version": 1,
        "source_digest": source_digest,
        "plan_digest": plan_digest,
        "state": "passed",
        "tools": [
            {"name": name, "version": version, "sha256": checksum}
            for name, version, checksum in tools[:MAX_TOOLS]
        ],
        "checks": [],
    }


def _keys(
    value: Any, required: set[str], optional: set[str] | None = None
) -> dict[str, Any]:
    if not isinstance(value, dict) or not required <= value.keys() <= required | (
        optional or set()
    ):
        raise Rejected("Invalid automatic check receipt fields.")
    return value


def _list(value: Any, maximum: int) -> list[Any]:
    if not isinstance(value, list) or len(value) > maximum:
        raise Rejected("Invalid automatic check receipt list.")
    return value


def _integer(value: Any, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise Rejected("Invalid automatic check receipt count.")
    return value


def _state(value: dict[str, Any]) -> str:
    state = value["state"]
    if state not in ("passed", "failed", "waiting"):
        raise Rejected("Invalid automatic check receipt state.")
    if state == "passed":
        if "reason" in value:
            raise Rejected("A passed automatic check cannot report a failure.")
    else:
        reason = value.get("reason")
        if (
            not isinstance(reason, str)
            or not 0 < len(reason) <= 256
            or not reason.isprintable()
        ):
            raise Rejected("Invalid automatic check receipt reason.")
    return state


def _output(value: Any) -> dict[str, Any]:
    output = _keys(
        value,
        {"kind", "path", "bytes", "sha256"},
        {
            "tests",
            "skipped",
            "failures",
            "errors",
            "issues",
            "required_entries",
            "width",
            "height",
            "repetitions",
        },
    )
    kind = output["kind"]
    evidence_path(output["path"])
    sha256(output["sha256"])
    _integer(
        output["bytes"],
        1,
        MAX_XML_BYTES if kind in ("junit", "lint") else MAX_ARTIFACT_BYTES,
    )
    fields = set(output) - {"kind", "path", "bytes", "sha256"}
    if kind == "junit" and fields == {"tests", "skipped", "failures", "errors"}:
        tests, skipped, failures, errors = [
            _integer(output[key], 0, MAX_CASES)
            for key in ("tests", "skipped", "failures", "errors")
        ]
        if tests + skipped <= MAX_CASES and failures + errors <= tests:
            return output
    if kind == "lint" and fields == {"issues"}:
        _integer(output["issues"], 0, MAX_CASES)
        return output
    if kind == "zip" and fields == {"required_entries"}:
        entries = [
            relative_path(name) for name in _list(output["required_entries"], 16)
        ]
        if entries and len(entries) == len(set(entries)):
            return output
    if kind == "file" and not fields:
        return output
    if kind == NATIVE_EVIDENCE and fields == {"width", "height", "repetitions"}:
        native_evidence_path(output["path"])
        _integer(output["bytes"], len(NATIVE_PNG_HEADER) + 1, MAX_NATIVE_BYTES)
        _integer(output["width"], NATIVE_WIDTH, NATIVE_WIDTH)
        _integer(output["height"], NATIVE_HEIGHT, NATIVE_HEIGHT)
        _integer(output["repetitions"], NATIVE_REPETITIONS, NATIVE_REPETITIONS)
        return output
    raise Rejected("Invalid automatic check receipt evidence.")


def parse_report(
    report: Any, *, source_digest: str, plan_digest: str
) -> dict[str, Any]:
    data = _keys(
        report,
        {"schema_version", "source_digest", "plan_digest", "state", "tools", "checks"},
        {"reason"},
    )
    if (
        type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or sha256(data["source_digest"]) != source_digest
        or sha256(data["plan_digest"]) != plan_digest
    ):
        raise Rejected(
            "Automatic check receipt does not bind the requested source and plan."
        )
    state = _state(data)
    tools = set()
    for value in _list(data["tools"], MAX_TOOLS):
        tool = _keys(value, {"name", "version", "sha256"})
        for key in ("name", "version"):
            if not isinstance(tool[key], str) or not re.fullmatch(
                r"[A-Za-z0-9@][A-Za-z0-9._+@:/~-]{0,127}", tool[key]
            ):
                raise Rejected("Invalid automatic check receipt package.")
        tools.add((tool["name"], tool["version"], sha256(tool["sha256"])))
    if len(tools) != len(data["tools"]):
        raise Rejected("Duplicate automatic check receipt package.")
    paths = set()
    suite = False
    captured = False
    incomplete = False
    for value in _list(data["checks"], 32):
        row = _keys(
            value, {"cwd", "argv", "state", "exit_code", "evidence"}, {"reason"}
        )
        command = check_command({"cwd": row["cwd"], "argv": row["argv"]})
        check_state = _state(row)
        exit_code = row["exit_code"]
        if exit_code is not None:
            _integer(exit_code, -64, 255)
        if incomplete or (state == "passed" and check_state != "passed"):
            raise Rejected(
                "Automatic check receipt includes incomplete command outcomes."
            )
        incomplete = check_state != "passed"
        outputs = [
            _output(value) for value in _list(row["evidence"], MAX_AUTOMATIC_EVIDENCE)
        ]
        if check_state == "passed" and (exit_code != 0 or not outputs):
            raise Rejected("A successful automatic command requires verified evidence.")
        for output in outputs:
            path = output["path"]
            if path in paths:
                raise Rejected("Duplicate automatic check receipt output.")
            paths.add(path)
            if output["kind"] == "junit":
                junit_tool_path(command.argv[0])
                suite |= output["tests"] > 0
            if output["kind"] == NATIVE_EVIDENCE:
                native_entrypoint(command.argv)
                if captured or len(outputs) != 1:
                    raise Rejected("Native X11 proof requires one dedicated check.")
                captured = True
            if check_state == "passed":
                require_passing(output)
    if (
        len(paths) > MAX_AUTOMATIC_EVIDENCE
        or len(canonical(data)) > MAX_REPORT_BYTES
        or (state == "passed" and not suite)
    ):
        raise Rejected(
            "Automatic check receipt exceeds its bounds or lacks a verified test suite."
        )
    return data


def validate_report(
    report: Any, *, source_digest: str, plan_digest: str
) -> dict[str, Any]:
    data = parse_report(report, source_digest=source_digest, plan_digest=plan_digest)
    if data["state"] != "passed":
        raise Rejected("Automatic checks did not pass.")
    return data


def require_plan_report(report: dict[str, Any], plan: BuildPlan) -> None:
    if len(report["checks"]) > len(plan.checks) or (
        report["state"] == "passed" and len(report["checks"]) != len(plan.checks)
    ):
        raise Rejected("Automatic receipt does not cover the required commands.")
    for row, check in zip(report["checks"], plan.checks):
        if row["cwd"] != check.cwd or row["argv"] != list(check.argv):
            raise Rejected(
                "Automatic receipt command differs from the required command."
            )
        outputs = row["evidence"]
        if len(outputs) > len(check.evidence) or (
            row["state"] == "passed" and len(outputs) != len(check.evidence)
        ):
            raise Rejected("Automatic receipt does not cover the required outputs.")
        for output, entry in zip(outputs, check.evidence):
            if (output["kind"], output["path"]) != (
                entry.kind,
                entry.path,
            ) or output.get("required_entries", []) != list(entry.required_entries):
                raise Rejected(
                    "Automatic receipt output differs from the required evidence."
                )
