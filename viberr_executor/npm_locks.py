"""Validate ordinary npm locks before an offline npm installation."""

from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Any

from .build_plan import BuildPlanError

NPM_LOCKS = frozenset(("npm-shrinkwrap.json", "package-lock.json"))
NPM_REGISTRY = "https://registry.npmjs.org"
NPM_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_IDENTIFIERS = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
NPM_VERSION = re.compile(
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-{_IDENTIFIERS})?(?:\+{_IDENTIFIERS})?"
)
# npm decides what the range means. Keep package paths, aliases and URLs out.
REGISTRY_RANGE = re.compile(r"[0-9A-Za-z.*^~<>=| +,-]{1,128}")
PLATFORM_TOKEN = re.compile(r"!?[a-z][a-z0-9_-]{0,31}")
DEPENDENCIES = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)
PLATFORM_FIELDS = ("os", "cpu", "libc")
MAX_LOCK_BYTES = 1024 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_LOCK_ENTRIES = 2048
MAX_ARCHIVES = 1024
MAX_DEPENDENCIES = 128


@dataclass(frozen=True)
class NpmPlatform:
    os: str
    cpu: str
    libc: str


@dataclass(frozen=True)
class NpmArchive:
    name: str
    version: str
    url: str
    sha512: str
    constraints: tuple[tuple[str, ...], ...] = ((), (), ())

    @property
    def integrity(self) -> str:
        return "sha512-" + b64encode(bytes.fromhex(self.sha512)).decode("ascii")


@dataclass(frozen=True)
class NpmClosure:
    manifest_sha256: str
    lock_sha256: str
    platform: NpmPlatform
    archives: tuple[NpmArchive, ...]
    platform_entries: tuple[tuple[str, str], ...]
    required_archives: frozenset[str]
    copies: tuple[tuple[str, int], ...]


def is_package_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 128
        and NPM_NAME.fullmatch(value) is not None
    )


def tarball_url(name: str, version: str) -> str:
    return f"{NPM_REGISTRY}/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"


def parse_integrity(value: Any, *, sha256_allowed: bool = False) -> tuple[str, str]:
    algorithm, _, encoded = (
        value.partition("-") if isinstance(value, str) else ("", "", "")
    )
    sizes = {"sha512": 64}
    if sha256_allowed:
        sizes["sha256"] = 32
    size = sizes.get(algorithm)
    if size is None or len(encoded) != 4 * ((size + 2) // 3):
        raise ValueError("Invalid npm registry checksum.")
    checksum = b64decode(encoded, validate=True)
    if len(checksum) != size or b64encode(checksum).decode("ascii") != encoded:
        raise ValueError("Invalid npm registry checksum.")
    return algorithm, checksum.hex()


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate npm JSON field.")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("Invalid npm JSON constant.")


def npm_json(content: bytes, limit: int) -> dict[str, Any]:
    if not 0 < len(content) <= limit:
        raise BuildPlanError("npm input exceeds its byte limit.")
    try:
        data = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=_unique_fields,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        raise BuildPlanError("npm input is invalid JSON.") from None
    if not isinstance(data, dict):
        raise BuildPlanError("npm input must be a JSON object.")
    return data


def registry_dependencies(record: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for field in DEPENDENCIES:
        entries = record.get(field, {})
        if not isinstance(entries, dict) or len(entries) > MAX_DEPENDENCIES:
            raise BuildPlanError("npm dependency declarations exceed their limits.")
        for name, version in entries.items():
            if (
                not is_package_name(name)
                or not isinstance(version, str)
                or version.strip() in {".", ".."}
                or not REGISTRY_RANGE.fullmatch(version)
            ):
                raise BuildPlanError(
                    "npm dependencies must use registry names and versions."
                )
            names.add(name)
    return names


def npm_manifest(content: bytes) -> dict[str, Any]:
    data = npm_json(content, MAX_MANIFEST_BYTES)
    if any(
        data.get(field)
        for field in (
            "workspaces",
            "bundleDependencies",
            "bundledDependencies",
            "overrides",
        )
    ):
        raise BuildPlanError(
            "npm workspace, bundled and override dependencies are unsupported."
        )
    registry_dependencies(data)
    return data


def package_location(path: str) -> str:
    if not path.startswith("node_modules/") or len(path) > 512:
        raise BuildPlanError("Invalid npm lock package path.")
    parts = path.removeprefix("node_modules/").split("/node_modules/")
    if len(parts) > 16 or any(
        not is_package_name(part) or part == "node_modules" for part in parts
    ):
        raise BuildPlanError("Invalid npm lock package path.")
    return parts[-1]


def _dependency_location(
    owner: str, name: str, packages: dict, *, peer: bool
) -> str | None:
    if peer and owner:
        owner = owner.rpartition("/node_modules/")[0]
    while owner:
        candidate = f"{owner}/node_modules/{name}"
        if candidate in packages:
            return candidate
        owner = owner.rpartition("/node_modules/")[0]
    candidate = "node_modules/" + name
    return candidate if candidate in packages else None


def _reachable_packages(
    packages: dict, excluded: frozenset[str] = frozenset()
) -> set[str]:
    pending = [""]
    visited = set()
    while pending:
        location = pending.pop()
        if location in visited:
            continue
        visited.add(location)
        if location in excluded:
            continue
        row = packages[location]
        for field in DEPENDENCIES:
            if location and field == "devDependencies":
                continue
            for name in row.get(field, {}):
                dependency = _dependency_location(
                    location, name, packages, peer=field == "peerDependencies"
                )
                if dependency is not None:
                    pending.append(dependency)
    return visited


def platform_constraints(row: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    result = []
    for field in PLATFORM_FIELDS:
        values = row.get(field, [])
        if isinstance(values, str):
            values = [values]
        if (
            not isinstance(values, list)
            or len(values) > 32
            or any(
                not isinstance(value, str) or not PLATFORM_TOKEN.fullmatch(value)
                for value in values
            )
        ):
            raise BuildPlanError("npm package has invalid platform metadata.")
        result.append(tuple(sorted(values)))
    return tuple(result)


def _allows(values: tuple[str, ...], target: str) -> bool:
    if f"!{target}" in values:
        return False
    included = tuple(value for value in values if not value.startswith("!"))
    return not included or target in included or values == ("any",)


def supports_platform(
    constraints: tuple[tuple[str, ...], ...], platform: NpmPlatform
) -> bool:
    target = (platform.os, platform.cpu, platform.libc)
    return all(
        _allows(values, value)
        for values, value in zip(constraints, target, strict=True)
    )


def _archive(name: str, row: dict[str, Any]) -> NpmArchive:
    version = row.get("version")
    if (
        row.get("name", name) != name
        or not isinstance(version, str)
        or len(version) > 128
        or not NPM_VERSION.fullmatch(version)
        or row.get("link")
        or row.get("inBundle")
    ):
        raise BuildPlanError(
            "npm locks require exact registry releases without links or bundles."
        )
    url = tarball_url(name, version)
    if row.get("resolved") != url:
        raise BuildPlanError(
            f"npm lock release must use its canonical registry artifact: {name}."
        )
    try:
        _, integrity = parse_integrity(row.get("integrity"))
    except ValueError:
        raise BuildPlanError(
            f"npm lock release requires canonical SHA-512 integrity: {name}."
        ) from None
    return NpmArchive(name, version, url, integrity, platform_constraints(row))


def npm_closure(manifest: bytes, lock: bytes, platform: NpmPlatform) -> NpmClosure:
    data = npm_json(lock, MAX_LOCK_BYTES)
    declarations = npm_manifest(manifest)
    packages = data.get("packages")
    if not isinstance(packages, dict):
        raise BuildPlanError(
            "npm requires a bounded v3 lock matching its package.json."
        )
    root = packages.get("")
    if (
        type(data.get("lockfileVersion")) is not int
        or data["lockfileVersion"] != 3
        or not isinstance(root, dict)
        or len(packages) > MAX_LOCK_ENTRIES + 1
        or "dependencies" in data
        or any(
            key in declarations and root.get(key) != declarations[key]
            for key in ("name", "version")
        )
        or any(
            key in declarations and key in data and data[key] != declarations[key]
            for key in ("name", "version")
        )
        or any(
            root.get(field, {}) != declarations.get(field, {}) for field in DEPENDENCIES
        )
        or any(
            root.get(field)
            for field in (
                "workspaces",
                "bundleDependencies",
                "bundledDependencies",
                "overrides",
            )
        )
    ):
        raise BuildPlanError(
            "npm requires a bounded v3 lock matching its package.json."
        )
    archives: dict[str, NpmArchive] = {}
    paths: dict[str, NpmArchive] = {}
    incompatible = set()
    incompatible_required = set()
    for path, row in sorted(packages.items()):
        if not path:
            continue
        name = package_location(path)
        if not isinstance(row, dict) or type(row.get("optional", False)) is not bool:
            raise BuildPlanError("npm lock contains invalid package metadata.")
        registry_dependencies(row)
        artifact = _archive(name, row)
        if archives.setdefault(artifact.url, artifact) != artifact:
            raise BuildPlanError(
                f"npm lock contains conflicting integrity values: {name}."
            )
        paths[path] = artifact
        parent = path.rpartition("/node_modules/")[0]
        blocked = not supports_platform(artifact.constraints, platform)
        if blocked and not row.get("optional") and parent not in incompatible:
            incompatible_required.add(path)
        if blocked or parent in incompatible:
            incompatible.add(path)
    if len(_reachable_packages(packages)) != len(packages):
        raise BuildPlanError(
            "npm lock contains packages outside the declared dependency tree."
        )
    reachable = _reachable_packages(packages, frozenset(incompatible))
    if required := sorted(reachable & incompatible_required):
        raise BuildPlanError(
            "Required npm release is incompatible with the worker platform: "
            f"{paths[required[0]].name}."
        )
    selected: dict[str, NpmArchive] = {}
    platform_entries = []
    required_archives = set()
    counts: dict[str, int] = {}
    for path, artifact in paths.items():
        if path not in reachable or path in incompatible:
            continue
        selected[artifact.url] = artifact
        counts[artifact.url] = counts.get(artifact.url, 0) + 1
        if not packages[path].get("optional"):
            required_archives.add(artifact.url)
        if any(artifact.constraints):
            platform_entries.append((path, artifact.url))
    if len(selected) > MAX_ARCHIVES:
        raise BuildPlanError("npm closure exceeds its verified archive limit.")
    return NpmClosure(
        sha256(manifest).hexdigest(),
        sha256(lock).hexdigest(),
        platform,
        tuple(sorted(selected.values(), key=lambda archive: archive.url)),
        tuple(platform_entries),
        frozenset(required_archives),
        tuple(sorted(counts.items())),
    )
