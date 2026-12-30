"""Bound the alternating npm metadata and lock-generation phases."""

from hashlib import sha256
from pathlib import Path
from typing import Any

from .build_downloads import PackageError, read_package
from .build_plan import BuildPlan, BuildPlanError, NpmProject, relative_path
from .contracts import canonical, identifier, sha256 as checked_sha256
from .npm_acquisition import (
    MAX_METADATA_TOTAL,
    MAX_PACKUMENTS,
    fetch_packuments,
    require_publisher_lock,
)
from .npm_locks import (
    MAX_LOCK_BYTES,
    MAX_MANIFEST_BYTES,
    NPM_LOCKS,
    is_package_name,
    npm_closure,
    npm_json,
)
from .npm_workspace import current_platform, resolve_lock

MAX_BOOTSTRAP_ROUNDS = 12
MAX_BOOTSTRAP_REPORT = 24 * 1024
METADATA = "npm-metadata"
METADATA_INDEX = "npm-metadata.json"
BOOTSTRAP_REPORT = "npm-bootstrap.json"
GENERATED_LOCK = "npm-package-lock.json"


def smoke_configuration(environment):
    lock = environment.get("VIBERR_NPM_SMOKE_LOCK")
    if not lock:
        return None
    return (
        NpmProject(
            *(
                environment["VIBERR_NPM_SMOKE_" + field.upper()]
                for field in ("root", "manifest", "path", "node")
            )
        ),
        read_bounded(Path(lock), MAX_LOCK_BYTES),
        int(environment["VIBERR_NPM_SMOKE_SPENT"]),
    )


def bootstrap_context(value: Any, *, offline: bool) -> dict:
    fields = {"project", "metadata_ids", "base_probe_id"}
    if not offline:
        fields.add("probe_id")
    if not isinstance(value, dict) or value.keys() != fields:
        raise BuildPlanError(
            "npm bootstrap requires one project and its authorized metadata rounds."
        )
    raw = value["project"]
    if not isinstance(raw, dict) or raw.keys() != set(NpmProject.__dataclass_fields__):
        raise BuildPlanError("npm bootstrap requires one bounded project root.")
    root = relative_path(raw["root"], root=True)
    prefix = "" if root == "." else root + "/"
    node = relative_path(raw["node"])
    targets = {"node"} if not prefix else {"node", f"roots/{prefix}node"}
    if (
        raw["manifest"] != prefix + "package.json"
        or raw["lock"] != prefix + "package-lock.json"
        or node not in targets
        or ":" in node
    ):
        raise BuildPlanError(
            "npm bootstrap requires a project manifest and its ordinary absent lock."
        )
    operations = value["metadata_ids"]
    if not isinstance(operations, list) or len(operations) > MAX_BOOTSTRAP_ROUNDS - int(
        not offline
    ):
        raise BuildPlanError("npm bootstrap exceeds the metadata round limit.")
    if len({identifier(operation) for operation in operations}) != len(operations):
        raise BuildPlanError("npm bootstrap metadata operations must be unique.")
    if not offline:
        identifier(value["probe_id"])
    identifier(value["base_probe_id"])
    return value


def authorized_project(
    spec: dict, plan: BuildPlan, files: dict, *, packages=None
) -> NpmProject:
    project = NpmProject(**spec["project"])
    if packages is None:
        packages = plan.packages
    prefix = "" if project.root == "." else project.root + "/"
    if (
        project.manifest not in {entry.path for entry in plan.locks}
        or project.manifest not in files
        or any(prefix + name in files for name in NPM_LOCKS)
        or any(parent + ".npmrc" in files for parent in _prefixes(prefix))
        or not any(
            package.name == "node"
            and package.target == project.node
            and package.format == "tar"
            and package.strip_components == 1
            and package.url
            == f"https://nodejs.org/dist/v{package.version}/node-v{package.version}-linux-x64.tar.xz"
            for package in packages
        )
    ):
        raise BuildPlanError(
            "npm bootstrap requires a source-bound manifest, absent lock and verified Node runtime."
        )
    return project


def _prefixes(prefix: str):
    yield ""
    parts = prefix.rstrip("/").split("/") if prefix else []
    for end in range(1, len(parts) + 1):
        yield "/".join(parts[:end]) + "/"


def packument_path(directory: Path, name: str) -> Path:
    return directory / sha256(name.encode()).hexdigest()


def read_bounded(path: Path, maximum: int) -> bytes:
    try:
        with read_package(path) as stream:
            value = stream.read(maximum + 1)
    except (OSError, PackageError):
        raise BuildPlanError(
            "A required npm bootstrap input is missing or unreadable."
        ) from None
    if not 0 < len(value) <= maximum:
        raise BuildPlanError("An npm bootstrap input exceeds its byte limit.")
    return value


def metadata_delta(request: Path, directory: Path, proxy: str) -> None:
    from .build_downloads import _proxy

    data = npm_json(read_bounded(request, MAX_BOOTSTRAP_REPORT), MAX_BOOTSTRAP_REPORT)
    names = missing_identities(data.get("missing"))
    remaining = data.get("remaining")
    if type(remaining) is not int or not 0 < remaining <= MAX_METADATA_TOTAL:
        raise BuildPlanError("npm bootstrap has no remaining metadata allowance.")
    records, received = fetch_packuments(names, _proxy(proxy), remaining=remaining)
    directory.mkdir(mode=0o700)
    pins = {}
    for name, content in records.items():
        packument_path(directory, name).write_bytes(content)
        pins[name] = sha256(content).hexdigest()
    stored = sum(len(content) for content in records.values())
    if stored > remaining:
        raise BuildPlanError(
            "Normalized npm publisher metadata exceeds the remaining allowance."
        )
    (directory / METADATA_INDEX).write_bytes(
        canonical({"pins": pins, "received": received, "stored": stored})
    )


def read_delta(directory: Path) -> tuple[bytes, dict]:
    content = read_bounded(directory / METADATA_INDEX, MAX_BOOTSTRAP_REPORT)
    data = npm_json(content, MAX_BOOTSTRAP_REPORT)
    if (
        data.keys() != {"pins", "received", "stored"}
        or not isinstance(data["pins"], dict)
        or not 0 < len(data["pins"]) <= MAX_PACKUMENTS
        or any(
            type(data[key]) is not int or not 0 < data[key] <= MAX_METADATA_TOTAL
            for key in ("received", "stored")
        )
    ):
        raise BuildPlanError("Malformed npm publisher metadata receipt.")
    for name, checksum in data["pins"].items():
        if not is_package_name(name):
            raise BuildPlanError(
                "Malformed npm publisher identity in the metadata receipt."
            )
        checked_sha256(checksum)
    return content, data


def copy_delta(directory: Path, target: Path, index: dict) -> None:
    remaining = index["stored"]
    for name, expected in index["pins"].items():
        content = read_bounded(packument_path(directory, name), remaining)
        if sha256(content).hexdigest() != expected:
            raise BuildPlanError(
                "Verified npm publisher metadata changed before resolution."
            )
        remaining -= len(content)
        path = packument_path(target, name)
        with path.open("xb") as stream:
            stream.write(content)
        path.chmod(0o444)
    if remaining:
        raise BuildPlanError(
            "Verified npm publisher metadata differs from its stored byte count."
        )


def missing_identities(value) -> list[str]:
    if (
        not isinstance(value, list)
        or not 0 < len(value) <= MAX_PACKUMENTS
        or not all(is_package_name(name) for name in value)
        or value != sorted(set(value))
    ):
        raise BuildPlanError("Offline npm reported invalid missing package identities.")
    return value


def resolve_bootstrap(manifest: Path, node: Path, work: Path, metadata: Path) -> None:
    work.mkdir(mode=0o700)
    lock, missing = resolve_lock(
        read_bounded(manifest, MAX_MANIFEST_BYTES), node, work, metadata
    )
    report: dict[str, Any] = {"missing": list(missing)}
    if lock is not None:
        (work / GENERATED_LOCK).write_bytes(lock)
        report = {"sha256": sha256(lock).hexdigest(), "size": len(lock)}
    (work / BOOTSTRAP_REPORT).write_bytes(canonical(report))


def resolved_bootstrap(
    project: NpmProject, manifest: bytes, work: Path, metadata: Path
) -> tuple[dict, bytes | None]:
    report = npm_json(
        read_bounded(work / BOOTSTRAP_REPORT, MAX_BOOTSTRAP_REPORT),
        MAX_BOOTSTRAP_REPORT,
    )
    if report.keys() == {"missing"}:
        missing = missing_identities(report["missing"])
        if any(packument_path(metadata, name).exists() for name in missing):
            raise BuildPlanError(
                "Offline npm requested metadata that was already staged."
            )
        return {"missing": missing}, None
    lock = read_bounded(work / GENERATED_LOCK, MAX_LOCK_BYTES)
    checksum = sha256(lock).hexdigest()
    if report != {"sha256": checksum, "size": len(lock)}:
        raise BuildPlanError("Generated npm lock differs from the offline result.")
    closure = npm_closure(manifest, lock, current_platform())
    publisher = {}
    for release in closure.archives:
        if release.name not in publisher:
            data = read_bounded(
                packument_path(metadata, release.name), MAX_METADATA_TOTAL
            )
            publisher[release.name] = npm_json(data, MAX_METADATA_TOTAL)
    require_publisher_lock(closure, publisher)
    return {"path": project.lock, "sha256": checksum, "size": len(lock)}, lock


def lock_reference(value: Any) -> dict:
    fields = {
        "operation_id",
        "receipt_digest",
        "run_id",
        "source_digest",
        "path",
        "sha256",
        "size",
    }
    smoke_fields = {"smoke_operation_id", "smoke_receipt_digest"}
    if not isinstance(value, dict) or value.keys() not in (
        fields,
        fields | smoke_fields,
    ):
        raise BuildPlanError(
            "A generated npm lock requires its sealed source and setup reference."
        )
    for field in ("operation_id", "run_id"):
        identifier(value[field])
    for field in ("receipt_digest", "source_digest", "sha256"):
        checked_sha256(value[field])
    if "smoke_operation_id" in value:
        identifier(value["smoke_operation_id"])
        checked_sha256(value["smoke_receipt_digest"])
    if (
        relative_path(value["path"]).rsplit("/", 1)[-1] != "package-lock.json"
        or type(value["size"]) is not int
        or not 0 < value["size"] <= MAX_LOCK_BYTES
    ):
        raise BuildPlanError(
            "A generated npm lock requires a bounded project lock path."
        )
    return value
