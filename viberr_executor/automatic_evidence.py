"""Inspect fresh validation outputs and validate their protected receipt."""

from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha1 as hash_sha1
from hashlib import sha256 as hash_sha256
import json
import os
from pathlib import Path
import re
import stat
from struct import Struct, error as StructError
from tempfile import TemporaryFile
from typing import IO, Any, BinaryIO, Iterator
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo
from zlib import adler32, error as CompressionError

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
    android_apk_evidence,
    check_command,
    evidence_path,
    junit_tool_path,
    native_entrypoint,
    native_evidence_path,
    relative_path,
    zepp_zab_evidence,
)
from .contracts import Rejected, canonical, digest, sha256

MAX_REPORT_BYTES = 24 * 1024
MAX_TOOLS = 16
MAX_XML_BYTES = 2 * MIB
MAX_ARTIFACT_BYTES = 128 * MIB
MAX_ZIP_EXPANDED_BYTES = 256 * MIB
MAX_ZIP_ENTRIES = 4096
MAX_ZEPP_JSON_BYTES = 256 * 1024
MAX_CASES = 10000
ZIP_END = Struct("<4s4H2IH")
ANDROID_XML_CHUNK = Struct("<HHI")
DEX_HEADER = Struct("<20I")
DEX_MAP_ITEM = Struct("<HHII")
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


@dataclass
class _ZipBudget:
    entries: int
    expanded_bytes: int


@contextmanager
def _bounded_zip(
    stream: BinaryIO, size: int, budget: _ZipBudget
) -> Iterator[tuple[ZipFile, dict[str, ZipInfo]]]:
    count = _zip_directory(stream, size)
    if count > budget.entries:
        raise EvidenceError("Evidence ZIP inventory exceeds its bounds.")
    with ZipFile(stream) as archive:
        items = archive.infolist()
        expanded = sum(item.file_size for item in items)
        if len(items) != count or expanded > budget.expanded_bytes:
            raise EvidenceError("Evidence ZIP inventory exceeds its bounds.")
        budget.entries -= count
        budget.expanded_bytes -= expanded
        members = {}
        for item in items:
            name = relative_path(item.filename.rstrip("/"))
            mode = stat.S_IFMT(item.external_attr >> 16)
            if (
                name in members
                or item.orig_filename != item.filename
                or mode not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG)
                or item.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            ):
                raise EvidenceError(
                    "Evidence ZIP inventory contains an unsafe or duplicate entry."
                )
            members[name] = item
        yield archive, members


def _read_zip_members(
    archive: ZipFile,
    members: dict[str, ZipInfo],
    required: set[str],
    prefixes: dict[str, bytes],
) -> None:
    if required - members.keys():
        raise EvidenceError("Evidence ZIP is missing required entries.")
    for name, item in members.items():
        prefix = prefixes.get(name, b"")
        with archive.open(item) as member:
            content = member.read(max(1, len(prefix)))
            if name in required and (
                item.is_dir() or not content or not content.startswith(prefix)
            ):
                raise EvidenceError(
                    "Required ZIP entry has missing or invalid contents."
                )
            while member.read(CHUNK):
                pass


def _android_manifest(content: bytes) -> bool:
    if len(content) < 36 or ANDROID_XML_CHUNK.unpack_from(content) != (
        3,
        8,
        len(content),
    ):
        return False
    pool_type, pool_header, pool_size = ANDROID_XML_CHUNK.unpack_from(content, 8)
    strings, styles, flags, strings_start, styles_start = Struct("<5I").unpack_from(
        content, 16
    )
    strings_end = styles_start or pool_size
    if not (
        pool_type == 1
        and 28 <= pool_header
        and strings > 0
        and pool_header + 4 * (strings + styles) <= strings_start < strings_end
        and strings_end <= pool_size <= len(content) - 8
    ):
        return False
    root = None
    elements: list[int] = []
    offset = 8 + pool_size
    while offset < len(content):
        kind, header, size = ANDROID_XML_CHUNK.unpack_from(content, offset)
        if not 8 <= header <= size <= len(content) - offset:
            return False
        if kind in (0x0102, 0x0103):
            extension = 20 if kind == 0x0102 else 8
            if header < 16 or size < header + extension:
                return False
            _, name = Struct("<II").unpack_from(content, offset + header)
            if name >= strings:
                return False
            if kind == 0x0102:
                if not elements:
                    if root is not None:
                        return False
                    start, width, count = Struct("<HHH").unpack_from(
                        content, offset + header + 8
                    )
                    if (
                        start < 20
                        or width < 20
                        or not count
                        or header + start + count * width > size
                    ):
                        return False
                    root = name
                elements.append(name)
            elif not elements or elements.pop() != name:
                return False
        elif kind not in (0x0100, 0x0101, 0x0104, 0x0180):
            return False
        offset += size
    if elements or root is None:
        return False
    [name_offset] = Struct("<I").unpack_from(content, 8 + pool_header + 4 * root)
    start = 8 + strings_start + name_offset
    expected = (
        b"\x08\x08manifest\0"
        if flags & 0x100
        else b"\x08\0" + "manifest".encode("utf-16-le") + b"\0\0"
    )
    return start + len(expected) <= 8 + strings_end and content.startswith(
        expected, start
    )


def _android_dex(member: IO[bytes], size: int) -> bool:
    header = member.read(112)
    if header[:8] == b"dex\n041\0":
        raise EvidenceError("APK evidence uses an unsupported DEX 041 container.")
    if len(header) != 112 or header[:8] not in (
        b"dex\n035\0",
        b"dex\n037\0",
        b"dex\n038\0",
        b"dex\n039\0",
        b"dex\n040\0",
    ):
        return False
    fields = DEX_HEADER.unpack_from(header, 32)
    file_size, header_size, endian, _, _, map_offset = fields[:6]
    if header_size != 112 or file_size != size or endian != 0x12345678:
        return False
    expected_sections = {0: (1, 0), 0x1000: (1, map_offset)}
    next_offset = header_size
    for kind, width in enumerate((4, 4, 12, 8, 8, 32), start=1):
        count, offset = fields[4 + 2 * kind : 6 + 2 * kind]
        if not count and not offset and kind in (3, 4, 5):
            continue
        if not count or offset % 4 or not next_offset <= offset < size:
            return False
        next_offset = offset + count * width
        expected_sections[kind] = (count, offset)
    if map_offset % 4 or not next_offset <= map_offset < size - 4:
        return False
    member.seek(map_offset)
    [count] = Struct("<I").unpack(member.read(4))
    if not 0 < count <= 128 or map_offset + 4 + count * DEX_MAP_ITEM.size > size:
        return False
    sections = {}
    previous = -1
    for kind, reserved, entries, offset in DEX_MAP_ITEM.iter_unpack(
        member.read(count * DEX_MAP_ITEM.size)
    ):
        if kind in sections or reserved or not entries or not previous < offset < size:
            return False
        sections[kind] = (entries, offset)
        previous = offset
    if 0x2001 not in sections or any(
        sections.get(kind) != metadata for kind, metadata in expected_sections.items()
    ):
        return False
    member.seek(len(header))
    signature = hash_sha1(header[32:], usedforsecurity=False)
    checksum = adler32(header[12:])
    while chunk := member.read(CHUNK):
        signature.update(chunk)
        checksum = adler32(chunk, checksum)
    return signature.digest() == header[12:32] and checksum == int.from_bytes(
        header[8:12], "little"
    )


def _apk_evidence(archive: ZipFile, members: dict[str, ZipInfo]) -> None:
    manifest = members["AndroidManifest.xml"]
    try:
        with archive.open(manifest) as member:
            valid_manifest = manifest.file_size <= MAX_XML_BYTES and _android_manifest(
                member.read(MAX_XML_BYTES + 1)
            )
    except StructError:
        valid_manifest = False
    if not valid_manifest:
        raise EvidenceError("APK evidence lacks a compiled binary Android manifest.")
    dex = members["classes.dex"]
    try:
        with archive.open(dex) as member:
            valid_dex = _android_dex(member, dex.file_size)
    except StructError:
        valid_dex = False
    if not valid_dex:
        raise EvidenceError("APK evidence lacks a compiled classes.dex inventory.")


def _unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON fields.")
    return fields


def _reject_json_constant(_value: str) -> None:
    raise ValueError("Invalid JSON constant.")


def _zepp_manifest(
    archive: ZipFile, members: dict[str, ZipInfo], name: str
) -> dict[str, Any]:
    item = members.get(name)
    if item is None or item.is_dir() or not 0 < item.file_size <= MAX_ZEPP_JSON_BYTES:
        raise EvidenceError(f"Zepp package requires a bounded {name} file.")
    try:
        with archive.open(item) as member:
            data = json.loads(
                member.read(MAX_ZEPP_JSON_BYTES + 1).decode("utf-8"),
                object_pairs_hook=_unique_json_fields,
                parse_constant=_reject_json_constant,
            )
    except (ValueError, RecursionError):
        raise EvidenceError(f"Zepp package contains an invalid {name} file.") from None
    if not isinstance(data, dict):
        raise EvidenceError(f"Zepp package contains an invalid {name} file.")
    return data


@contextmanager
def _nested_zepp_zip(
    archive: ZipFile, item: ZipInfo, root: Path, budget: _ZipBudget
) -> Iterator[tuple[ZipFile, dict[str, ZipInfo]]]:
    if item.is_dir() or not 0 < item.file_size <= MAX_ARTIFACT_BYTES:
        raise EvidenceError("Zepp package has an invalid nested archive size.")
    # Materialize only the current nested package on the bounded validation tmpfs.
    with TemporaryFile(dir=root) as nested, archive.open(item) as member:
        while chunk := member.read(CHUNK):
            nested.write(chunk)
        if nested.tell() != item.file_size:
            raise EvidenceError("Zepp package has a truncated nested archive.")
        with _bounded_zip(nested, item.file_size, budget) as result:
            yield result


def _zepp_targets(
    archive: ZipFile, members: dict[str, ZipInfo], root: Path, budget: _ZipBudget
) -> None:
    targets = _zepp_manifest(archive, members, "manifest.json").get("zpks")
    if not isinstance(targets, list) or not 0 < len(targets) <= len(members):
        raise EvidenceError("Zepp package manifest must declare device packages.")
    declared = {}
    for target in targets:
        name = target.get("name") if isinstance(target, dict) else None
        if (
            not isinstance(name, str)
            or "/" in name
            or not name.endswith(".zpk")
            or name not in members
            or name in declared
        ):
            raise EvidenceError(
                "Zepp package manifest declares an invalid device package."
            )
        declared[name] = target
    if declared.keys() != _zepp_package_names(members):
        raise EvidenceError("Zepp package manifest must declare every device package.")
    for name in sorted(declared):
        with _nested_zepp_zip(archive, members[name], root, budget) as (target, files):
            device = files.get("device.zip")
            if device is None:
                raise EvidenceError("Zepp device package is missing device.zip.")
            with _nested_zepp_zip(target, device, root, budget) as (bundle, payload):
                app = _zepp_manifest(bundle, payload, "app.json").get("app")
                if (
                    not isinstance(app, dict)
                    or type(app.get("appId")) is not int
                    or not 0 < app["appId"] < 2**53
                    or not isinstance(app.get("appName"), str)
                    or not app["appName"]
                ):
                    raise EvidenceError(
                        "Zepp device app.json has an invalid app identity."
                    )
                version = declared[name].get("version")
                if version is not None and version != app.get("version"):
                    raise EvidenceError("Zepp package and device app versions differ.")
                if not any(
                    name in payload
                    and not payload[name].is_dir()
                    and payload[name].file_size
                    for name in ("app.js", "app.bin")
                ):
                    raise EvidenceError("Zepp device package lacks packaged app code.")
                _read_zip_members(bundle, payload, set(), {})
            _read_zip_members(target, files, set(), {})


def _zepp_package_names(names: Iterable[str]) -> set[str]:
    return {name for name in names if "/" not in name and name.endswith(".zpk")}


def _artifact_zip(
    stream: BinaryIO, size: int, entry: Evidence, root: Path, *, platform_checks: bool
) -> None:
    required = set(entry.required_entries)
    prefixes = dict(entry.entry_prefixes)
    budget = _ZipBudget(MAX_ZIP_ENTRIES, MAX_ZIP_EXPANDED_BYTES)
    try:
        with _bounded_zip(stream, size, budget) as (archive, members):
            _read_zip_members(archive, members, required, prefixes)
            if platform_checks and android_apk_evidence(
                entry.kind, entry.path, required
            ):
                _apk_evidence(archive, members)
            if platform_checks and zepp_zab_evidence(entry.kind, entry.path, required):
                _zepp_targets(archive, members, root, budget)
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


def inspect_output(
    root: Path, entry: Evidence, *, platform_checks: bool = True
) -> dict[str, Any]:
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
            _artifact_zip(
                stream, info.st_size, entry, root, platform_checks=platform_checks
            )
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
