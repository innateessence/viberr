"""Verify public npm releases without invoking a package manager."""

from base64 import b64decode, b64encode
from dataclasses import dataclass
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from .build_downloads import (
    DownloadExit,
    PackageError,
    PublisherNotFound,
    publisher_response,
    read_package,
    response_length,
    verify_package_bytes,
)
from .build_plan import MAX_PACKAGE_BYTES, Package
from .contracts import Rejected

NPM_HOST = "registry.npmjs.org"
NPM_ORIGIN = f"https://{NPM_HOST}"
NPM_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
NPM_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,3})(?:\.(?:0|[1-9][0-9]{0,3})){2}")
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 256 * 1024


def valid_npm_name(name: str) -> bool:
    return len(name) <= 128 and NPM_NAME.fullmatch(name) is not None


def valid_npm_constraint(constraint: str) -> bool:
    version = constraint[1:] if constraint.startswith(("^", "~")) else constraint
    return NPM_VERSION.fullmatch(version) is not None


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def matches_npm_release(version: str, constraint: str) -> bool:
    if not NPM_VERSION.fullmatch(version):
        return False
    operator = constraint[0]
    if operator not in "^~":
        return version == constraint
    minimum = _version_key(constraint[1:])
    selected = _version_key(version)
    prefix = 2
    if operator == "^":
        prefix = next((index + 1 for index, part in enumerate(minimum) if part), 3)
    return selected >= minimum and selected[:prefix] == minimum[:prefix]


def npm_tarball_url(name: str, version: str) -> str:
    filename = name.rsplit("/", 1)[-1]
    return f"{NPM_ORIGIN}/{name}/-/{filename}-{version}.tgz"


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate npm JSON field.")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("Invalid npm JSON constant.")


def _json_record(content):
    data = json.loads(
        content.decode("utf-8"),
        object_pairs_hook=_unique_fields,
        parse_constant=_reject_constant,
    )
    if not isinstance(data, dict):
        raise ValueError("Expected an npm JSON record.")
    return data


class NpmReleaseMissing(Rejected):
    """The registry has no matching release for the requested package."""


def _npm_metadata(endpoint, path, *, exact):
    accept = "application/json" if exact else "application/vnd.npm.install-v1+json"
    try:
        record, _ = _read_metadata(endpoint, path, accept)
        return record
    except PublisherNotFound:
        raise NpmReleaseMissing("The npm registry has no matching release.") from None


def npm_packument(name, endpoint, *, remaining):
    if not valid_npm_name(name) or remaining <= 0:
        raise Rejected(
            "npm metadata requires a bounded registry identity and byte allowance."
        )
    return _read_metadata(
        endpoint,
        "/" + quote(name, safe="@"),
        "application/vnd.npm.install-v1+json",
        limit=min(remaining, MAX_METADATA_BYTES),
    )


def _read_metadata(endpoint, path, accept, *, limit=MAX_METADATA_BYTES):
    with publisher_response(endpoint, NPM_HOST, path, accept=accept) as response:
        length = response_length(response)
        if length is None and not response.chunked:
            raise Rejected("npm registry metadata has no complete response framing.")
        if length is not None and not 0 < length <= limit:
            raise Rejected("npm registry metadata exceeds its byte limit.")
        content = response.read(limit + 1)
        if not content or len(content) > limit:
            raise Rejected("npm registry metadata exceeds its byte limit.")
        if length is not None and len(content) != length:
            raise Rejected("npm registry metadata is incomplete.")
    return _json_record(content), len(content)


def _release_record(endpoint, name, constraint, lock):
    path = "/" + quote(name, safe="@")
    if lock is not None:
        return lock.version, _npm_metadata(
            endpoint, f"{path}/{lock.version}", exact=True
        )
    if constraint[0] not in "^~":
        return constraint, _npm_metadata(endpoint, f"{path}/{constraint}", exact=True)
    data = _npm_metadata(endpoint, path, exact=False)
    versions = data.get("versions")
    if data.get("name") != name or not isinstance(versions, dict):
        raise Rejected("npm registry metadata does not identify the requested package.")
    version = max(
        (version for version in versions if matches_npm_release(version, constraint)),
        key=_version_key,
        default="",
    )
    if not version:
        if not versions or any(
            not isinstance(release, dict) or release.get("version") != key
            for key, release in versions.items()
        ):
            raise Rejected(
                "npm registry metadata does not identify the requested package releases."
            )
        raise NpmReleaseMissing("The npm registry has no matching stable release.")
    return version, versions[version]


@dataclass(frozen=True)
class NpmLock:
    """Lock identity and integrity normalized by the trusted caller."""

    name: str
    version: str
    url: str
    sha512: str
    size: int | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class NpmRelease:
    name: str
    version: str
    sha512: str
    size: int | None = None
    sha256: str = ""

    @property
    def url(self) -> str:
        return npm_tarball_url(self.name, self.version)


def npm_release(
    name: str,
    constraint: str,
    endpoint: tuple[str, str],
    *,
    lock: NpmLock | None = None,
) -> NpmRelease:
    if not valid_npm_name(name) or not valid_npm_constraint(constraint):
        raise Rejected(
            "npm setup requires a package identity and bounded stable version."
        )
    if lock is not None:
        if (
            lock.name != name
            or not isinstance(lock.version, str)
            or not matches_npm_release(lock.version, constraint)
            or lock.url != npm_tarball_url(name, lock.version)
        ):
            raise Rejected(
                "The npm lock conflicts with the requested package or version."
            )
        if (
            not isinstance(lock.sha512, str)
            or not re.fullmatch(r"[a-f0-9]{128}", lock.sha512)
            or (
                lock.sha256 is not None
                and (
                    not isinstance(lock.sha256, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", lock.sha256)
                )
            )
            or (
                lock.size is not None
                and (
                    type(lock.size) is not int or not 0 < lock.size <= MAX_PACKAGE_BYTES
                )
            )
        ):
            raise Rejected(
                "The npm lock requires exact digests and any known archive size."
            )
    version, record = _release_record(endpoint, name, constraint, lock)
    if (
        not isinstance(record, dict)
        or record.get("name") != name
        or record.get("version") != version
        or not isinstance(dist := record.get("dist"), dict)
        or dist.get("tarball") != npm_tarball_url(name, version)
    ):
        raise Rejected(
            "npm registry metadata does not verify the exact release archive."
        )
    integrity = dist.get("integrity")
    if not isinstance(integrity, str) or not re.fullmatch(
        r"sha512-[A-Za-z0-9+/]{86}==", integrity
    ):
        raise Rejected("The npm registry did not publish exact SHA-512 integrity.")
    verified = b64decode(integrity[7:], validate=True)
    if b64encode(verified).decode("ascii") != integrity[7:]:
        raise Rejected("The npm registry did not publish canonical SHA-512 integrity.")
    checksum = verified.hex()
    if lock is not None and checksum != lock.sha512:
        raise Rejected("The npm lock integrity conflicts with the publisher release.")
    return NpmRelease(
        name,
        version,
        checksum,
        lock.size if lock else None,
        (lock.sha256 or "") if lock else "",
    )


def stage_npm_release(
    release: NpmRelease,
    directory: Path,
    endpoint: tuple[str, str],
    *,
    remaining: int,
) -> tuple[str, int]:
    limit = min(remaining, MAX_PACKAGE_BYTES)
    if limit <= 0 or (release.size is not None and release.size > limit):
        raise Rejected("Tool resolution exceeds the aggregate package byte limit.")
    temporary = None
    try:
        path = release.url.removeprefix(NPM_ORIGIN)
        with publisher_response(endpoint, NPM_HOST, path) as response:
            length = response_length(response)
            if length is not None and not 0 < length <= limit:
                raise PackageError(
                    "The npm archive response exceeds its allowed byte limit.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            if (
                release.size is not None
                and length is not None
                and length != release.size
            ):
                raise PackageError(
                    "The npm archive response differs from the verified byte count.",
                    setup_exit=DownloadExit.INTEGRITY,
                )
            with NamedTemporaryFile(
                dir=directory, prefix=".download-", delete=False
            ) as output:
                temporary = Path(output.name)
                checksum, size = verify_package_bytes(
                    response,
                    limit=limit,
                    size=release.size if release.size is not None else length,
                    sha256=release.sha256,
                    sha512=release.sha512,
                    output=output,
                )
        temporary.replace(directory / checksum)
        return checksum, size
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def verify_npm_manifest(package: Package, tools: Path) -> dict[str, object]:
    try:
        with read_package(tools / package.target / "package.json") as stream:
            content = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(content) > MAX_MANIFEST_BYTES:
            raise ValueError("npm package manifest exceeds its byte limit.")
        data = _json_record(content)
        if data.get("name") != package.name or data.get("version") != package.version:
            raise ValueError("npm package manifest identity differs from the pin.")
        return data
    except (OSError, ValueError, RecursionError):
        raise PackageError(
            f"{package.name} {package.version}: archive lacks a matching regular package.json.",
            setup_exit=DownloadExit.INTEGRITY,
        ) from None
