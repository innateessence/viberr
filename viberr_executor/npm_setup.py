"""Bind the bulk npm cache to an exact Automatic setup and source."""

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .build_cache import MAX_CACHE_FILES, cache_key
from .build_downloads import PackageError, _proxy, read_package
from .build_plan import (
    MAX_DOWNLOAD_BYTES,
    MAX_PACKAGE_BYTES,
    BuildPlan,
    BuildPlanError,
    Package,
)
from .contracts import canonical, sha256
from .npm_locks import (
    MAX_ARCHIVES,
    MAX_MANIFEST_BYTES,
    NpmArchive,
    NpmClosure,
    npm_closure,
    npm_json,
)
from .npm_workspace import current_platform, project_closure

NPM_PINS = "npm-pins.json"
MAX_PIN_BYTES = 512 * 1024


def _unique_archives(closures) -> dict[str, NpmArchive]:
    result: dict[str, NpmArchive] = {}
    for closure in closures:
        for archive in closure.archives:
            if result.setdefault(archive.url, archive).sha512 != archive.sha512:
                raise BuildPlanError(
                    f"Conflicting npm locks for {archive.name} {archive.version}."
                )
    if len(result) > MAX_ARCHIVES:
        raise BuildPlanError(
            "The combined npm closures exceed the verified archive limit."
        )
    return result


def _remaining(plan: BuildPlan) -> int:
    return MAX_DOWNLOAD_BYTES - sum(
        {package.sha256: package.size for package in plan.packages}.values()
    )


def acquire_npm(
    plan: BuildPlan, source: Path, directory: Path, proxy: str, *, smoke=None
) -> None:
    """Download locked bytes using the setup grant. This phase never invokes npm."""
    from .npm_acquisition import stage_npm_archive

    remaining = _remaining(plan)
    closures: Iterable[NpmClosure]
    if smoke is None:
        closures = (project_closure(source, project) for project in plan.npm_projects)
    else:
        from .npm_bootstrap import read_bounded

        project, lock, spent = smoke
        closures = (
            npm_closure(
                read_bounded(source / project.manifest, MAX_MANIFEST_BYTES),
                lock,
                current_platform(),
            ),
        )
        remaining -= spent
    archives = _unique_archives(closures)
    if (
        len(archives) + len({cache_key(package) for package in plan.packages})
        > MAX_CACHE_FILES
    ):
        raise BuildPlanError(
            "npm and tool packages exceed the verified cache file limit."
        )
    pins = {}
    endpoint = _proxy(proxy)
    for archive in archives.values():
        try:
            checksum, size = stage_npm_archive(
                archive, directory, endpoint, remaining=remaining
            )
        except PackageError as exc:
            raise PackageError(
                f"{archive.name} {archive.version}: {exc}", setup_exit=exc.setup_exit
            ) from None
        remaining -= size
        pins[archive.url] = [checksum, size]
    content = canonical(pins)
    if len(content) > MAX_PIN_BYTES:
        raise BuildPlanError("The verified npm closure exceeds its receipt limit.")
    (directory / NPM_PINS).write_bytes(content)


def read_npm_pins(path: Path) -> tuple[bytes, dict[str, Any]]:
    try:
        with read_package(path) as stream:
            content = stream.read(MAX_PIN_BYTES + 1)
        return content, npm_json(content, MAX_PIN_BYTES)
    except (OSError, PackageError):
        raise BuildPlanError(
            "The verified npm pins are missing or unreadable."
        ) from None


def npm_packages(
    plan: BuildPlan,
    files: dict[str, tuple[int, bytes]],
    pins: dict[str, Any],
    *,
    spent=0,
) -> tuple[Package, ...]:
    platform = current_platform()
    archives = _unique_archives(
        npm_closure(files[project.manifest][1], files[project.lock][1], platform)
        for project in plan.npm_projects
    )
    if pins.keys() != archives.keys():
        raise BuildPlanError("The npm closure differs from the exact project lock.")
    sizes: dict[str, int] = {}
    packages = []
    for url, archive in archives.items():
        row = pins[url]
        if not isinstance(row, list) or len(row) != 2:
            raise BuildPlanError(
                "The npm setup receipt must bind exact archive digests and sizes."
            )
        checksum, size = row
        checksum = sha256(checksum)
        if (
            type(size) is not int
            or not 0 < size <= MAX_PACKAGE_BYTES
            or sizes.setdefault(checksum, size) != size
        ):
            raise BuildPlanError(
                "The npm setup receipt must bind exact archive digests and sizes."
            )
        packages.append(
            Package(
                archive.name,
                archive.version,
                url,
                checksum,
                size,
                "file",
                f"npm-blobs/{checksum}.tgz",
                0,
                archive.sha512,
            )
        )
    if sum(sizes.values()) > _remaining(plan) - spent:
        raise BuildPlanError(
            "npm and tool packages exceed the aggregate download byte limit."
        )
    return tuple(packages)
