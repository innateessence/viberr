"""Restrict retained Automatic outputs to explicitly selected, bounded packages."""

from pathlib import PurePosixPath
import re
import stat
from struct import Struct, error as StructError
from typing import Any, BinaryIO, Callable, Iterable
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo
import zlib

from .build_plan import BuildPlan, BuildPlanError, evidence_path

MAX_BUILD_OUTPUTS = 3
MAX_BUILD_OUTPUT_BYTES = 64 * 1024**2
BUILD_OUTPUT_CHUNK_BYTES = 1024**2
MAX_EXPANDED_BYTES = 256 * 1024**2
MAX_ENTRIES = 4096
MAX_DIRECTORY_BYTES = 1024**2
READ_SIZE = 64 * 1024
ZIP_PREFIX = b"PK\x03\x04"
ZIP_END = Struct("<4s4H2IH")
ZIP64_LOCATOR = Struct("<4sIQI")
ZIP_LOCAL = Struct("<4s5H3I2H")
ZIP_DESCRIPTOR = Struct("<3I")
ZIP_EXTRA = Struct("<2H")
ZIP_EXTENDED_TIMESTAMP = 0x5455
# Kotlin emits only an mtime of 1980-01-01T00:00:00Z in reproducible JARs.
KOTLIN_JAR_TIMESTAMP = b"\x01\x00\xa6\xce\x12"
PACKAGE_SUFFIXES = {".apk", ".aab", ".jar", ".whl", ".zip"}
NESTED_SUFFIXES = PACKAGE_SUFFIXES | {
    ".7z",
    ".bz2",
    ".ear",
    ".gz",
    ".rar",
    ".tar",
    ".tgz",
    ".war",
    ".xz",
    ".zst",
}
PRIVATE_SUFFIXES = {
    ".asc",
    ".bks",
    ".cer",
    ".crt",
    ".der",
    ".dsa",
    ".ec",
    ".gpg",
    ".jceks",
    ".jks",
    ".kdbx",
    ".key",
    ".keystore",
    ".mobileprovision",
    ".p12",
    ".pem",
    ".pfx",
    ".pkcs12",
    ".pkr",
    ".rsa",
    ".sf",
    ".sig",
    ".skr",
    ".storepass",
    ".truststore",
}
PRIVATE_NAMES = {
    "__pycache__",
    "aws",
    "auth.json",
    "cache",
    "caches",
    "credentials",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "keyring",
    "keystore",
    "node_modules",
    "secrets",
    "signing",
    "thumbs.db",
    "tokens.json",
}
PRIVATE_STEM = re.compile(
    r"(?:^|[_.-])(?:credentials?|secrets?|keystores?|truststores?|passwords?|private[-_]?keys?|"
    r"api[-_]?keys?|service[-_]?accounts?|signing[-_]?keys?|caches?)(?:$|[_.-])"
)
PATH_COMPONENT = re.compile(r"[A-Za-z0-9_@$+-][A-Za-z0-9_.$@+()-]{0,254}", re.ASCII)
WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)")
PRIVATE_CONTENT = re.compile(
    rb"-----BEGIN [A-Z0-9 ]{0,48}(?:PRIVATE KEY(?: BLOCK)?|PGP MESSAGE)-----"
    rb"|(?:AKIA|ASIA)[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9]{30,}"
    rb"|github_pat_[A-Za-z0-9_]{30,}|xox[baprs]-[A-Za-z0-9-]{16,}|sk-(?:proj-)?[A-Za-z0-9_-]{24,}"
    rb"|(?:glpat-|npm_)[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{35}"
    rb"|eyJ[A-Za-z0-9_-]{8,256}\.eyJ[A-Za-z0-9_-]{8}"
    rb"|\b(?:api[_-]?key|(?:auth|access|refresh|id)[_-]?token|client[_-]?secret|secret[_-]?access[_-]?key|"
    rb"(?:store|key)?password|passphrase|private[_-]?key|token|secret)[\"']?[ \t]{0,8}[:=][ \t]{0,8}"
    rb"(?:\"[^\"\r\n]{8}|'[^'\r\n]{8}|[A-Za-z0-9_.+%/@:=-]{8})"
    rb"|(?:^|[\r\n])[ \t]{0,16}(?:export[ \t]{1,8})?(?:[A-Z0-9_]{1,48}_)?"
    rb"(?:PASSWORD|PASSPHRASE|TOKEN|SECRET|PRIVATE_KEY|API_KEY)[ \t]{0,8}=[ \t]{0,8}"
    rb"[\"']?[A-Za-z0-9_.+%/@:=-]{8}"
    rb"|\bauthorization[\"']?[ \t]{0,8}[:=][ \t]{0,8}[\"']?(?:Bearer|Basic)[ \t]{1,8}[A-Za-z0-9_.+/-]{8}"
    rb"|\b[a-z][a-z0-9+.-]{1,20}://[^@/\s:]{1,64}:[^@/\s]{4,128}@",
    re.IGNORECASE,
)
NESTED_MAGIC = (
    ZIP_PREFIX,
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x1f\x8b",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
    b"\x28\xb5\x2f\xfd",
)


class BuildOutputError(ValueError):
    """A package or selection falls outside the download policy."""


def _safe_name(name: str) -> None:
    parts = name.split("/")
    if len(name) > 512 or len(parts) > 32:
        raise BuildOutputError("Build package paths exceed their bounds.")
    for part in parts:
        folded = part.lower()
        if (
            not PATH_COMPONENT.fullmatch(part)
            or part.endswith(".")
            or folded in PRIVATE_NAMES
            or WINDOWS_DEVICE.match(folded)
            or PRIVATE_STEM.search(folded)
            or any(
                suffix in PRIVATE_SUFFIXES for suffix in PurePosixPath(folded).suffixes
            )
        ):
            raise BuildOutputError(
                "Build package paths contain unsafe or private names."
            )
    if PRIVATE_CONTENT.search(name.encode("ascii")):
        raise BuildOutputError("Build package paths contain unsafe or private names.")


def _required_path(path: Any) -> str:
    try:
        checked = evidence_path(path)
    except BuildPlanError:
        raise BuildOutputError(
            "Select exact build package paths under source or scratch."
        ) from None
    _safe_name(checked)
    if PurePosixPath(checked).suffix not in PACKAGE_SUFFIXES:
        raise BuildOutputError("Select APK, AAB, JAR, WHL or ZIP build packages.")
    return checked


def parse_build_outputs(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_BUILD_OUTPUTS:
        raise BuildOutputError("Select up to three exact build package paths.")
    paths = tuple(_required_path(path) for path in value)
    if len({path.lower() for path in paths}) != len(paths):
        raise BuildOutputError("Select distinct build package paths.")
    return paths


def build_output_plan_paths(
    plan: BuildPlan, selected: tuple[str, ...]
) -> tuple[str, ...]:
    eligible = {
        output.path
        for check in plan.checks
        for output in check.evidence
        if output.kind == "zip"
        or (output.kind == "file" and output.prefix.startswith(ZIP_PREFIX))
    }
    return tuple(path for path in selected if path in eligible)


def build_output_evidence(report: dict, path: str) -> dict | None:
    if report.get("state") != "passed":
        return None
    for check in report["checks"]:
        if check.get("state") != "passed" or check.get("exit_code") != 0:
            continue
        for output in check["evidence"]:
            if (
                output["path"] == path
                and output["kind"] in {"file", "zip"}
                and type(output["bytes"]) is int
                and 0 < output["bytes"] <= MAX_BUILD_OUTPUT_BYTES
                and re.fullmatch(r"[a-f0-9]{64}", output["sha256"])
            ):
                return output
    return None


def _extras(value: bytes, *, local: bool, jar: bool) -> bool:
    offset = 0
    fixed_timestamp = False
    while offset < len(value):
        kind, length = ZIP_EXTRA.unpack_from(value, offset)
        offset += ZIP_EXTRA.size
        if offset + length > len(value):
            raise BuildOutputError("Invalid build package extra data.")
        data = value[offset : offset + length]
        if kind == 0xCAFE and not data:
            pass
        elif (
            jar
            and kind == ZIP_EXTENDED_TIMESTAMP
            and data == KOTLIN_JAR_TIMESTAMP
            and not fixed_timestamp
        ):
            fixed_timestamp = True
        elif local and kind == 0xD935 and len(data) >= 2:
            alignment = int.from_bytes(data[:2], "little")
            if (
                alignment not in {4, 4096, 16384, 65536}
                or len(data) > alignment + 1
                or any(data[2:])
            ):
                raise BuildOutputError("Invalid build package alignment.")
        else:
            raise BuildOutputError("Unsupported build package extra data.")
        offset += length
    return fixed_timestamp


def _directory(stream: BinaryIO, size: int) -> tuple[int, int, int]:
    stream.seek(0, 2)
    if stream.tell() != size or not ZIP_END.size < size <= MAX_BUILD_OUTPUT_BYTES:
        raise BuildOutputError("Build package has an invalid length.")
    stream.seek(size - ZIP_END.size)
    signature, disk, start, disk_entries, entries, length, offset, comment = (
        ZIP_END.unpack(stream.read(ZIP_END.size))
    )
    if (
        signature != b"PK\x05\x06"
        or disk
        or start
        or comment
        or disk_entries != entries
        or not 1 <= entries <= MAX_ENTRIES
        or not 0 < length <= MAX_DIRECTORY_BYTES
        or offset + length != size - ZIP_END.size
    ):
        raise BuildOutputError("Invalid build package ZIP directory.")
    if size >= ZIP_END.size + ZIP64_LOCATOR.size:
        stream.seek(size - ZIP_END.size - ZIP64_LOCATOR.size)
        if stream.read(4) == b"PK\x06\x07":
            raise BuildOutputError("ZIP64 build packages are unsupported.")
    return entries, offset, length


def _local_header(
    stream: BinaryIO, item: ZipInfo, next_offset: int, *, jar: bool
) -> int:
    stream.seek(item.header_offset)
    (
        signature,
        version,
        flags,
        method,
        _,
        _,
        crc,
        packed,
        size,
        name_bytes,
        extra_bytes,
    ) = ZIP_LOCAL.unpack(stream.read(ZIP_LOCAL.size))
    expected = (item.CRC, item.compress_size, item.file_size)
    descriptor = flags & 8
    if (
        signature != ZIP_PREFIX
        or version != item.extract_version
        or flags != item.flag_bits
        or method != item.compress_type
        or (crc, packed, size) != ((0, 0, 0) if descriptor else expected)
        or name_bytes != len(item.filename)
        or item.header_offset
        + ZIP_LOCAL.size
        + name_bytes
        + extra_bytes
        + item.compress_size
        > next_offset
        or stream.read(name_bytes) != item.filename.encode("ascii")
    ):
        raise BuildOutputError("Invalid build package ZIP member header.")
    if _extras(stream.read(extra_bytes), local=True, jar=jar) != _extras(
        item.extra, local=False, jar=jar
    ):
        raise BuildOutputError("Inconsistent build package ZIP timestamp.")
    start = stream.tell()
    end = start + item.compress_size
    stream.seek(end)
    if not descriptor:
        if end != next_offset:
            raise BuildOutputError("Build package contains untracked ZIP data.")
    else:
        remaining = next_offset - end
        if remaining == ZIP_DESCRIPTOR.size + 4 and stream.read(4) == b"PK\x07\x08":
            remaining -= 4
        if (
            remaining != ZIP_DESCRIPTOR.size
            or ZIP_DESCRIPTOR.unpack(stream.read(remaining)) != expected
        ):
            raise BuildOutputError("Invalid build package ZIP data descriptor.")
    return start


def _member(
    stream: BinaryIO,
    item: ZipInfo,
    start: int,
    check: Callable[[], None],
    secrets: tuple[bytes, ...],
) -> bytes:
    stream.seek(start)
    inflater = zlib.decompressobj(-15) if item.compress_type == ZIP_DEFLATED else None
    remaining = item.compress_size
    size = crc = 0
    prefix = previous = b""
    overlap = max(512, *(len(secret) - 1 for secret in secrets)) if secrets else 512
    while remaining:
        check()
        packed = stream.read(min(remaining, READ_SIZE))
        if not packed:
            raise BuildOutputError("Truncated build package entry.")
        remaining -= len(packed)
        while packed:
            check()
            chunk = inflater.decompress(packed, READ_SIZE) if inflater else packed
            packed = inflater.unconsumed_tail if inflater else b""
            size += len(chunk)
            if size > item.file_size or (inflater and inflater.unused_data):
                raise BuildOutputError("Build package contains untracked ZIP data.")
            crc = zlib.crc32(chunk, crc)
            if len(prefix) < 512:
                prefix = (prefix + chunk)[:512]
            window = previous + chunk
            if PRIVATE_CONTENT.search(window) or any(
                secret in window for secret in secrets
            ):
                raise BuildOutputError("Build package contains private material.")
            previous = window[-overlap:]
    if (
        size != item.file_size
        or crc != item.CRC
        or (inflater and not inflater.eof)
        or prefix.startswith(NESTED_MAGIC)
        or prefix.startswith((b"\xfe\xed\xfe\xed", b"\xce\xce\xce\xce"))
        or prefix[257:262] == b"ustar"
    ):
        raise BuildOutputError("Invalid build package ZIP member data.")
    return prefix


def _format(suffix: str, members: dict[str, bytes]) -> None:
    if not any(members.values()):
        raise BuildOutputError("Build package contains no file data.")
    if suffix == ".apk" and not members.get("AndroidManifest.xml", b"").startswith(
        b"\x03\x00\x08\x00"
    ):
        raise BuildOutputError("Build package lacks an APK manifest.")
    if suffix == ".aab" and not (
        members.get("BundleConfig.pb")
        and members.get("base/manifest/AndroidManifest.xml")
    ):
        raise BuildOutputError("Build package lacks an Android bundle manifest.")
    if suffix == ".jar" and not members.get("META-INF/MANIFEST.MF", b"").startswith(
        b"Manifest-Version:"
    ):
        raise BuildOutputError("Build package lacks a JAR manifest.")
    if suffix == ".whl":
        wheel = [
            name
            for name in members
            if name.endswith(".dist-info/WHEEL") and name.count("/") == 1
        ]
        if (
            len(wheel) != 1
            or not members[wheel[0]].startswith(b"Wheel-Version:")
            or not members.get(wheel[0].removesuffix("WHEEL") + "METADATA")
            or not members.get(wheel[0].removesuffix("WHEEL") + "RECORD")
        ):
            raise BuildOutputError("Build package lacks wheel metadata.")


def _no_check() -> None:
    pass


def validate_build_output(
    path: str,
    source: BinaryIO,
    size: int,
    *,
    check: Callable[[], None] = _no_check,
    secrets: Iterable[bytes] = (),
) -> None:
    """Inspect the complete ZIP container and members without extracting anything."""
    suffix = PurePosixPath(_required_path(path)).suffix
    protected = tuple({secret for secret in secrets if secret})
    path_bytes = path.encode("ascii")
    if any(secret in path_bytes for secret in protected):
        raise BuildOutputError("Build package paths contain unsafe or private names.")
    try:
        count, directory, directory_bytes = _directory(source, size)
        if protected:
            overlap = max(len(secret) for secret in protected)
            source.seek(0)
            previous = b""
            while chunk := source.read(READ_SIZE):
                check()
                window = previous + chunk
                if any(secret in window for secret in protected):
                    raise BuildOutputError("Build package contains private material.")
                previous = window[-overlap:]
        with ZipFile(source) as archive:
            items = sorted(archive.infolist(), key=lambda item: item.header_offset)
            if (
                len(items) != count
                or items[0].header_offset != 0
                or sum(item.file_size for item in items) > MAX_EXPANDED_BYTES
            ):
                raise BuildOutputError(
                    "Build package entry inventory exceeds its bounds."
                )
            offsets = [item.header_offset for item in items[1:]] + [directory]
            members: dict[str, bytes] = {}
            names: dict[str, str] = {}
            entries_seen = set()
            file_names = set()
            central_bytes = 0
            for item, next_offset in zip(items, offsets, strict=True):
                check()
                name = item.filename.removesuffix("/")
                _safe_name(name)
                folded = name.lower()
                directory_entry = item.is_dir()
                mode = item.external_attr >> 16
                flags = 0x808 | (0x6 if item.compress_type == ZIP_DEFLATED else 0)
                if (
                    folded in entries_seen
                    or (folded in names and names[folded] != name)
                    or item.orig_filename != item.filename
                    or item.extract_version > 20
                    or item.comment
                    or item.flag_bits & ~flags
                    or item.volume
                    or mode & 0o7000
                    or stat.S_IFMT(mode)
                    not in {0, stat.S_IFDIR if directory_entry else stat.S_IFREG}
                    or item.external_attr & 0x440
                    or (item.external_attr & 0x10 and not directory_entry)
                    or item.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                    or (directory_entry and item.file_size)
                    or (
                        not directory_entry
                        and PurePosixPath(name.lower()).suffix in NESTED_SUFFIXES
                    )
                    or next_offset <= item.header_offset
                ):
                    raise BuildOutputError(
                        "Build package contains an unsupported ZIP entry."
                    )
                for parent in PurePosixPath(name).parents:
                    parent_name = str(parent)
                    prior = names.setdefault(parent_name.lower(), parent_name)
                    if prior != parent_name:
                        raise BuildOutputError(
                            "Build package contains ambiguous ZIP paths."
                        )
                names[folded] = name
                entries_seen.add(folded)
                central_bytes += 46 + len(item.filename) + len(item.extra)
                prefix = _member(
                    source,
                    item,
                    _local_header(source, item, next_offset, jar=suffix == ".jar"),
                    check,
                    protected,
                )
                if not directory_entry:
                    members[name] = prefix
                    file_names.add(folded)
            if central_bytes != directory_bytes or any(
                str(parent).lower() in file_names
                for name in names.values()
                for parent in PurePosixPath(name).parents
                if str(parent) != "."
            ):
                raise BuildOutputError("Build package contains ambiguous ZIP data.")
    except BuildOutputError:
        raise
    except (
        BadZipFile,
        EOFError,
        NotImplementedError,
        OSError,
        OverflowError,
        RuntimeError,
        StructError,
        ValueError,
        zlib.error,
    ):
        raise BuildOutputError("Invalid build package ZIP data.") from None
    _format(suffix, members)
