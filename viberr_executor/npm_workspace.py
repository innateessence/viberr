"""Run npm in a disposable offline worker workspace."""

from hashlib import file_digest, sha256
import gzip
import io
from itertools import batched
import os
from pathlib import Path
import platform
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from typing import cast

from .build_downloads import PackageError, read_package
from .build_packages import _Budget, _TarInfo, _TarStream
from .build_plan import (
    BuildPlanError,
    MAX_DOWNLOAD_BYTES,
    MAX_EXPANDED_BYTES,
    MAX_PACKAGE_BYTES,
    MAX_PACKAGE_ENTRIES,
    NpmProject,
    relative_path,
)
from .npm_locks import (
    MAX_LOCK_BYTES,
    MAX_MANIFEST_BYTES,
    NPM_LOCKS,
    NPM_REGISTRY,
    NpmArchive,
    NpmClosure,
    NpmPlatform,
    is_package_name,
    npm_closure,
    npm_json,
    npm_manifest,
    platform_constraints,
    supports_platform,
)

CACHE_BATCH = 32
MAX_RESOLVER_OUTPUT = 24 * 1024


def current_platform() -> NpmPlatform:
    arch = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
    if (
        not arch
        or platform.system() != "Linux"
        or not os.confstr("CS_GNU_LIBC_VERSION")
    ):
        raise BuildPlanError("npm requires a supported Linux glibc worker platform.")
    return NpmPlatform("linux", arch, "glibc")


def _read(path: Path, limit: int) -> bytes:
    try:
        with read_package(path) as stream:
            content = stream.read(limit + 1)
    except (OSError, PackageError):
        raise BuildPlanError(f"Missing or unsafe npm input: {path.name}.") from None
    if len(content) > limit:
        raise BuildPlanError(f"npm input exceeds its byte limit: {path.name}.")
    return content


def project_closure(source: Path, project: NpmProject) -> NpmClosure:
    root = source / project.root
    for parent in (root, *root.parents):
        if not parent.is_relative_to(source):
            break
        if (
            parent.is_symlink()
            or (parent / ".npmrc").exists()
            or (parent / ".npmrc").is_symlink()
        ):
            raise BuildPlanError(
                "npm Automatic setup requires a regular project directory without .npmrc."
            )
    if any(
        (root / name).exists() for name in NPM_LOCKS if name != Path(project.lock).name
    ):
        raise BuildPlanError("npm requires one lock per project root.")
    return npm_closure(
        _read(source / project.manifest, MAX_MANIFEST_BYTES),
        _read(source / project.lock, MAX_LOCK_BYTES),
        current_platform(),
    )


def npm_environment(node: Path, workspace: Path) -> dict[str, str]:
    if not node.is_absolute() or os.pathsep in str(node):
        raise BuildPlanError("The verified Node runtime requires a safe absolute path.")
    cache = workspace / "home/npm"
    for path in (workspace / "home", workspace / "tmp", cache):
        path.mkdir(mode=0o700, exist_ok=True)
    return {
        "CI": "1",
        "HOME": str(workspace / "home"),
        "TMPDIR": str(workspace / "tmp"),
        "LANG": "C.UTF-8",
        "PATH": f"{node / 'bin'}:/usr/local/bin:/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "NPM_CONFIG_CACHE": str(cache),
        "NPM_CONFIG_USERCONFIG": "/dev/null",
        "NPM_CONFIG_GLOBALCONFIG": str(node / "etc/npmrc"),
        "NPM_CONFIG_OFFLINE": "true",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "NPM_CONFIG_REGISTRY": NPM_REGISTRY,
        "NPM_CONFIG_LOGS_MAX": "0",
    }


def resolve_lock(
    manifest: bytes, node: Path, workspace: Path, metadata: Path
) -> tuple[bytes | None, tuple[str, ...]]:
    """Resolve a normal npm lock in scratch or return missing publisher identities."""
    npm_manifest(manifest)
    project = workspace / "lock-project"
    project.mkdir(mode=0o700)
    (project / "package.json").write_bytes(manifest)
    env = npm_environment(node, workspace)
    helper = Path(__file__).with_name("npm_resolve.cjs")
    with (workspace / "npm-resolution.json").open("xb+") as output:
        try:
            result = subprocess.run(
                [
                    str(node / "bin/node"),
                    str(helper),
                    str(node / "lib/node_modules/npm"),
                    str(project),
                    env["NPM_CONFIG_CACHE"],
                    str(metadata),
                ],
                cwd=project,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except OSError:
            raise BuildPlanError(
                "The verified Node/npm lock resolver could not start."
            ) from None
        if result.returncode:
            raise BuildPlanError("The offline npm lock resolver did not complete.")
        output.seek(0)
        reply = npm_json(output.read(MAX_RESOLVER_OUTPUT + 1), MAX_RESOLVER_OUTPUT)
    if not reply:
        lock = _read(project / "package-lock.json", MAX_LOCK_BYTES)
        npm_closure(manifest, lock, current_platform())
        return lock, ()
    missing = reply.get("missing")
    if (
        reply.keys() == {"missing"}
        and isinstance(missing, list)
        and missing
        and all(is_package_name(name) for name in missing)
    ):
        return None, tuple(sorted(set(missing)))
    problem = reply.get("error")
    if problem in {
        "EBADENGINE",
        "EBADPLATFORM",
        "EINVALIDPACKAGENAME",
        "ERESOLVE",
        "ETARGET",
        "ENOSPC",
    }:
        name = reply.get("name")
        subject = f" for {name}" if is_package_name(name) else ""
        raise BuildPlanError(
            f"npm could not resolve an offline lock{subject} ({problem})."
        )
    raise BuildPlanError(
        "npm could not resolve an offline lock from the verified metadata."
    )


def _inspect_archive(
    path: Path,
    expected: NpmArchive,
    platform: NpmPlatform,
    budget: _Budget,
    remaining: int,
) -> tuple[int, int, int, bool]:
    before = budget.written
    previous_entries = budget.entries
    try:
        with read_package(path) as source:
            size = os.fstat(source.fileno()).st_size
            if not 0 < size <= min(remaining, MAX_PACKAGE_BYTES):
                raise BuildPlanError(
                    "npm archives exceed the verified download byte budget."
                )
            if (
                file_digest(cast(io.BufferedReader, source), "sha512").hexdigest()
                != expected.sha512
            ):
                raise BuildPlanError(
                    f"npm archive integrity verification failed: {expected.name}."
                )
            source.seek(0)
            with (
                gzip.GzipFile(fileobj=source) as compressed,
                io.BufferedReader(_TarStream(compressed, budget)) as stream,
                tarfile.open(fileobj=stream, mode="r|", tarinfo=_TarInfo) as archive,
            ):
                manifest = _archive_manifest(archive, budget)
    except BuildPlanError as exc:
        raise BuildPlanError(f"{expected.name}: {exc}") from None
    except (OSError, EOFError, tarfile.TarError, PackageError):
        raise BuildPlanError(
            f"npm archive is unavailable or malformed: {expected.name}."
        ) from None
    constraints = platform_constraints(manifest)
    if (
        manifest.get("name") != expected.name
        or manifest.get("version") != expected.version
        or any(
            declared and declared != actual
            for declared, actual in zip(expected.constraints, constraints, strict=True)
        )
    ):
        raise BuildPlanError(
            f"npm archive identity or platform differs from the lock: {expected.name}."
        )
    return (
        size,
        budget.written - before,
        budget.entries - previous_entries,
        supports_platform(constraints, platform),
    )


def _archive_manifest(archive, budget: _Budget) -> dict:
    root = None
    manifest = None
    names: dict[str, tuple[int, str] | None] = {}
    for member in archive:
        budget.entry()
        if member.isdir() and member.name in {".", "./"}:
            continue
        # Some registry archives include ./ segments or identical entries with
        # both spellings. Check identity after npm's path normalization.
        if member.name.startswith("/"):
            raise BuildPlanError("npm archive contains an absolute path.")
        path = relative_path(
            "/".join(part for part in member.name.split("/") if part not in {"", "."})
        )
        top, _, name = path.partition("/")
        if root is None:
            root = top
        if top != root or name.split("/", 1)[0] == "node_modules" or member.issparse():
            raise BuildPlanError(
                "npm archive includes unsafe or bundled package entries."
            )
        if member.isdir():
            if names.setdefault(path, None) is not None:
                raise BuildPlanError("npm archive contains conflicting entries.")
            continue
        if not member.isfile() or not name or member.mode & ~0o777:
            raise BuildPlanError(
                "npm archive entries must be regular files or directories."
            )
        budget.file(member.size)
        content = archive.extractfile(member)
        if content is None:
            raise BuildPlanError("npm archive lacks regular package bytes.")
        with content:
            if name == "package.json":
                raw = content.read(MAX_MANIFEST_BYTES + 1)
                manifest = npm_json(raw, MAX_MANIFEST_BYTES)
                checksum = sha256(raw).hexdigest()
            else:
                checksum = file_digest(content, "sha256").hexdigest()
        details = (member.mode, checksum)
        if names.setdefault(path, details) != details:
            raise BuildPlanError("npm archive contains conflicting entries.")
    if manifest is None:
        raise BuildPlanError("npm archive lacks a regular package.json.")
    return manifest


def _run_npm(node: Path, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
    try:
        result = subprocess.run(
            [
                str(node / "bin/node"),
                str(node / "lib/node_modules/npm/bin/npm-cli.js"),
                *argv,
            ],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        raise BuildPlanError("The verified npm launcher could not start.") from None
    if result.returncode:
        raise BuildPlanError(
            f"Offline npm {argv[0]} did not complete (exit {result.returncode})."
        )


def install_project(
    project: Path,
    node: Path,
    workspace: Path,
    closure: NpmClosure,
    blobs: dict[str, Path],
    *,
    run_hooks: bool = False,
    download_limit: int = MAX_DOWNLOAD_BYTES,
    expanded_limit: int = MAX_EXPANDED_BYTES,
    entry_limit: int = MAX_PACKAGE_ENTRIES,
) -> dict[str, str]:
    """Recheck each staged artifact and run npm ci. Call only from an offline slot."""
    _require_project_binding(project, closure)
    budget = _Budget()
    copies = dict(closure.copies)
    install_size = install_entries = 0
    remaining = download_limit
    paths = []
    incompatible = set()
    for expected in closure.archives:
        path = blobs.get(expected.url)
        if path is None:
            raise BuildPlanError(
                f"Missing npm dependency in the verified closure: {expected.name}."
            )
        size, expanded, entries, compatible = _inspect_archive(
            path, expected, closure.platform, budget, remaining
        )
        if not compatible:
            if expected.url in closure.required_archives:
                raise BuildPlanError(
                    f"Required npm release is incompatible with the worker platform: {expected.name}."
                )
            incompatible.add(expected.url)
        remaining -= size
        install_size += expanded * copies[expected.url]
        install_entries += entries * copies[expected.url]
        if install_size > expanded_limit or install_entries > entry_limit:
            raise BuildPlanError(
                "npm dependency tree exceeds its expanded workspace limits."
            )
        paths.append(path)

    space = os.statvfs(workspace)
    estimated = (
        install_size + download_limit - remaining + space.f_frsize * install_entries
    )
    if estimated > space.f_bavail * space.f_frsize:
        raise BuildPlanError(
            "The verified npm installation cannot fit in the remaining workspace."
        )

    env = npm_environment(node, workspace)
    with TemporaryDirectory(dir=workspace, prefix="npm-inputs-") as inputs:
        aliases = []
        for number, path in enumerate(paths):
            alias = Path(inputs) / f"{number}.tgz"
            alias.symlink_to(path)
            aliases.append(str(alias))
        for batch in batched(aliases, CACHE_BATCH):
            _run_npm(
                node,
                ["cache", "add", "--offline", "--ignore-scripts", *batch],
                workspace,
                env,
            )
    target = closure.platform
    _run_npm(
        node,
        [
            "ci",
            "--offline",
            "--no-audit",
            "--no-fund",
            "--include=dev",
            "--include=optional",
            f"--os={target.os}",
            f"--cpu={target.cpu}",
            f"--libc={target.libc}",
            f"--ignore-scripts={'false' if run_hooks else 'true'}",
        ],
        project,
        env,
    )
    for location, url in closure.platform_entries:
        if (
            url not in incompatible
            and not (project / location / "package.json").is_file()
        ):
            raise BuildPlanError(
                f"npm did not install a package selected for the worker platform: {location}."
            )
    _require_project_binding(project, closure)
    return env


def _require_project_binding(project: Path, closure: NpmClosure) -> None:
    if (
        sha256(_read(project / "package.json", MAX_MANIFEST_BYTES)).hexdigest()
        != closure.manifest_sha256
    ):
        raise BuildPlanError(
            "The npm project manifest differs from the verified closure."
        )
    locks = [
        project / name
        for name in NPM_LOCKS
        if (project / name).exists() or (project / name).is_symlink()
    ]
    if (
        len(locks) != 1
        or sha256(_read(locks[0], MAX_LOCK_BYTES)).hexdigest() != closure.lock_sha256
    ):
        raise BuildPlanError("The npm project lock differs from the verified closure.")
