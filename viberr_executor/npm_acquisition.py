"""Stage npm metadata and archives in the image-owned acquisition phase."""

from http.client import HTTPException
from pathlib import Path

from .build_downloads import DownloadExit, PackageError
from .build_plan import BuildPlanError, MAX_DOWNLOAD_BYTES, MIB
from .contracts import canonical
from .npm_locks import (
    NPM_VERSION,
    NpmArchive,
    NpmClosure,
    is_package_name,
    parse_integrity,
    registry_dependencies,
    tarball_url,
)
from .tool_resolution_npm import NpmRelease, npm_packument, stage_npm_release

MAX_METADATA_TOTAL = 32 * MIB
MAX_PACKUMENTS = 128
_METADATA_FIELDS = frozenset(
    (
        "name",
        "version",
        "dependencies",
        "optionalDependencies",
        "peerDependencies",
        "peerDependenciesMeta",
        "os",
        "cpu",
        "libc",
        "engines",
        "bin",
        "deprecated",
        "hasInstallScript",
        "license",
        "funding",
    )
)


def verified_packument(name: str, record: dict) -> dict:
    versions = record.get("versions")
    tags = record.get("dist-tags")
    if (
        not is_package_name(name)
        or record.get("name") != name
        or not isinstance(versions, dict)
        or not isinstance(tags, dict)
    ):
        raise BuildPlanError(
            "npm registry metadata does not match the requested package."
        )
    validated = {}
    for version, row in versions.items():
        if (
            len(version) > 128
            or not NPM_VERSION.fullmatch(version)
            or not isinstance(row, dict)
            or row.get("name") != name
            or row.get("version") != version
            or row.get("bundleDependencies")
            or row.get("bundledDependencies")
        ):
            continue
        dist = row.get("dist")
        if not isinstance(dist, dict) or dist.get("tarball") != tarball_url(
            name, version
        ):
            continue
        normalized = {
            key: value for key, value in row.items() if key in _METADATA_FIELDS
        }
        try:
            parse_integrity(dist.get("integrity"))
            registry_dependencies(normalized)
        except ValueError:
            continue
        normalized["dist"] = {key: dist[key] for key in ("tarball", "integrity")}
        validated[version] = normalized
    if not validated:
        raise BuildPlanError(
            f"No releases with verified registry metadata are available for {name}."
        )
    return {
        "name": name,
        "dist-tags": {
            tag: version
            for tag, version in tags.items()
            if isinstance(version, str) and version in validated
        },
        "versions": validated,
    }


def fetch_packuments(
    names, endpoint, *, remaining: int
) -> tuple[dict[str, bytes], int]:
    if not 0 < len(names) <= MAX_PACKUMENTS or any(
        not is_package_name(name) for name in names
    ):
        raise BuildPlanError(
            "npm metadata requests require a bounded list of registry identities."
        )
    records = {}
    received = 0
    stored = 0
    for name in sorted(set(names)):
        try:
            data, size = npm_packument(name, endpoint, remaining=remaining - received)
        except PackageError as exc:
            raise PackageError(f"{name}: {exc}", setup_exit=exc.setup_exit) from None
        except (OSError, HTTPException, ValueError, RecursionError):
            raise BuildPlanError(
                f"Could not verify npm registry metadata for {name}."
            ) from None
        data = canonical(verified_packument(name, data))
        received += size
        stored += len(data)
        if stored > remaining:
            raise BuildPlanError(
                "Normalized npm publisher metadata exceeds the remaining allowance."
            )
        records[name] = data
    return records, received


def require_publisher_lock(closure: NpmClosure, records: dict[str, dict]) -> None:
    for release in closure.archives:
        selected = (
            records.get(release.name, {}).get("versions", {}).get(release.version, {})
        )
        if selected.get("dist") != {
            "tarball": release.url,
            "integrity": release.integrity,
        }:
            raise BuildPlanError(
                f"Generated npm lock differs from verified publisher metadata: {release.name}."
            )


def stage_npm_archive(
    archive: NpmArchive, directory: Path, endpoint, *, remaining: int
) -> tuple[str, int]:
    release = NpmRelease(archive.name, archive.version, archive.sha512)
    if release.url != archive.url:
        raise BuildPlanError(
            "npm acquisition requires a canonical registry artifact path."
        )
    try:
        return stage_npm_release(
            release, directory, endpoint, remaining=min(remaining, MAX_DOWNLOAD_BYTES)
        )
    except HTTPException:
        raise PackageError(
            "The npm archive response was interrupted.",
            setup_exit=DownloadExit.UNAVAILABLE,
        ) from None
