"""Run the image-owned package setup or offline build phase."""

import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
from typing import Mapping

from .build_downloads import (
    CHUNK,
    STORAGE_ERRORS,
    PackageError,
    download_packages,
    read_package,
)
from .build_plan import (
    MAX_PLAN_BYTES,
    PATH_VARIABLE,
    BuildPlan,
    BuildPlanError,
    Package,
    parse_build_plan,
)
from .contracts import MAX_ARCHIVE
from .gradle_environment import (
    GRADLE_INIT_NAME,
    gradle_environment,
    package_distribution,
)

DOWNLOAD_WAIT = 20
VALIDATION_WAIT = 21
PHASES = {
    "download": "setup",
    "validate": "validation",
    "materialize": "validation",
    "npm-install": "validation",
    "npm-resolve": "validation",
}
RUNTIME_LAYOUTS = {
    "node": (
        "node",
        None,
        "tar",
        "https://nodejs.org/dist/v{version}/node-v{version}-linux-x64.tar.xz",
    ),
    "go": (
        "go",
        "GOROOT",
        "tar",
        "https://dl.google.com/go/go{version}.linux-amd64.tar.gz",
    ),
    "corretto": (
        "jdk",
        "JAVA_HOME",
        "tar",
        "https://corretto.aws/downloads/resources/{version}/amazon-corretto-{version}-linux-x64.tar.gz",
    ),
    "gradle": (
        "gradle",
        None,
        "zip",
        "https://mirrors.huaweicloud.com/gradle/gradle-{version}-bin.zip",
    ),
}


def _plan(path: Path, *, preparation: bool = False) -> BuildPlan:
    with read_package(path) as stream:
        content = stream.read(MAX_PLAN_BYTES + 1)
    if len(content) > MAX_PLAN_BYTES:
        raise BuildPlanError("Build plan exceeds its byte limit.")
    try:
        data = json.loads(content)
    except (ValueError, UnicodeError, RecursionError):
        raise BuildPlanError("Build plan is not valid JSON.") from None
    return parse_build_plan(data, preparation=preparation)


def _verify_locks(plan: BuildPlan, source: Path) -> None:
    source = source.resolve(strict=True)
    for lock in plan.locks:
        path = source / lock.path
        hasher = hashlib.sha256()
        try:
            if any(
                not stat.S_ISDIR(parent.lstat().st_mode)
                for parent in path.parents
                if parent.is_relative_to(source)
            ):
                raise OSError("Linked lock directory")
            with read_package(path) as stream:
                remaining = MAX_ARCHIVE
                while content := stream.read(min(CHUNK, remaining + 1)):
                    remaining -= len(content)
                    if remaining < 0:
                        raise OSError("Lock file size")
                    hasher.update(content)
        except (OSError, PackageError):
            raise BuildPlanError(
                f"Build lock is missing or unreadable: {lock.path}"
            ) from None
        if hasher.hexdigest() != lock.sha256:
            raise BuildPlanError(f"Build lock has changed: {lock.path}")


def command_environment(source: Path, tools: Path, scratch: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(scratch / "home"),
        "TMPDIR": str(scratch / "tmp"),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "VIBERR_PHASE": "validation",
        "VIBERR_BUILD_DIR": str(scratch),
        "VIBERR_DEPENDENCY_DIR": str(tools),
        "VIBERR_VALIDATION_DIR": str(source.parent),
    }


def project_environment(
    source: Path, tools: Path, scratch: Path, cwd: str, packages: tuple[Package, ...]
) -> dict[str, str]:
    environment = command_environment(source, tools, scratch)
    roots = [tools]
    if cwd != ".":
        project = tools / "roots" / cwd
        roots[:0] = [
            project,
            *(
                p
                for p in project.parents
                if p.is_relative_to(tools / "roots") and p != tools / "roots"
            ),
        ]
    paths = []
    approved = set()
    for package in packages:
        layout = RUNTIME_LAYOUTS.get(package.name)
        if layout is None:
            continue
        _, _, archive_type, archive_url = layout
        if package.name == "gradle" and package_distribution(package) is not None:
            approved.add((package.name, tools / package.target))
            continue
        if (
            package.format == archive_type
            and package.strip_components == 1
            and package.url == archive_url.format(version=package.version)
        ):
            approved.add((package.name, tools / package.target))
    for root in roots:
        for name, (directory, setting, _, _) in RUNTIME_LAYOUTS.items():
            target = root / directory
            bin_dir = target / "bin"
            if (
                (name, target) in approved
                and bin_dir.is_dir()
                and os.pathsep not in str(bin_dir)
            ):
                paths.append(str(bin_dir))
                if setting:
                    environment.setdefault(setting, str(bin_dir.parent))
    environment.update(
        PATH=os.pathsep.join([*paths, environment["PATH"]]),
        GOTOOLCHAIN="local",
        GOPROXY="off",
        GOSUMDB="off",
        GRADLE_USER_HOME=str(scratch / "home" / "gradle"),
        npm_config_offline="true",
        npm_config_cache=str(scratch / "home" / "npm"),
    )
    for root in roots:
        target = root / "gradle"
        if ("gradle", target) in approved and (target / GRADLE_INIT_NAME).is_file():
            environment = gradle_environment(environment, source, root, scratch)
            break
    return environment


def check_argv(
    argv: tuple[str, ...], source: Path, tools: Path, scratch: Path
) -> list[str]:
    paths = {"SOURCE": str(source), "TOOLS": str(tools), "SCRATCH": str(scratch)}
    return [PATH_VARIABLE.sub(lambda match: paths[match[1]], item) for item in argv]


def _run_checks(plan: BuildPlan, source: Path, tools: Path, scratch: Path) -> int:
    for part in (scratch, scratch / "home", scratch / "tmp"):
        part.mkdir(mode=0o700)
    environment = command_environment(source, tools, scratch)
    for number, check in enumerate(plan.checks, start=1):
        try:
            cwd = (source / check.cwd).resolve(strict=True)
            if not cwd.is_relative_to(source) or not cwd.is_dir():
                raise BuildPlanError(
                    f"Build check {number} requires a source directory."
                )
            argv = check_argv(check.argv, source, tools, scratch)
            print(f"Running offline build check {number}.", flush=True)
            result = subprocess.run(
                argv, cwd=cwd, env=environment, stdin=subprocess.DEVNULL, check=False
            )
        except FileNotFoundError:
            raise BuildPlanError(
                f"Build check {number} requires an unavailable executable or source directory."
            ) from None
        except OSError as exc:
            if exc.errno in STORAGE_ERRORS:
                raise BuildPlanError(
                    "Offline validation exhausted the bounded workspace."
                ) from None
            raise BuildPlanError(f"Build check {number} could not start.") from None
        if result.returncode == -signal.SIGXFSZ:
            raise BuildPlanError("Offline validation exceeded its file size limit.")
        if result.returncode:
            print(
                f"Offline build check {number} failed (exit {result.returncode}).",
                flush=True,
            )
            return 1
    return 0


def run(mode: str, environment: Mapping[str, str]) -> int:
    reason_code = DOWNLOAD_WAIT if mode == "download" else VALIDATION_WAIT
    plan = None
    try:
        if (
            environment.get("VIBERR_PHASE") != PHASES[mode]
            or os.getuid() != 1000
            or environment.get("VIBERR_BACKEND_SECRET_FILE")
            or environment.get("DATABASE_URL")
            or environment.get("VIBERR_DISPOSABLE_DATABASE_URL")
        ):
            raise BuildPlanError(
                "Build task requires its credential-free nonroot phase."
            )
        if mode != "download" and any(
            environment.get(key)
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
        ):
            raise BuildPlanError("Build validation requires an offline phase.")
        preparation = (
            mode in {"materialize", "npm-install", "npm-resolve"}
            and environment.get("VIBERR_PREPARE_ENVIRONMENT") == "1"
        )
        plan = _plan(Path(environment["VIBERR_BUILD_PLAN"]), preparation=preparation)
        packages = Path(environment["VIBERR_BUILD_PACKAGES"])
        from .npm_bootstrap import smoke_configuration

        smoke = smoke_configuration(environment)
        if mode == "download":
            source = Path("/work")
            _verify_locks(plan, source)
            proxy = environment.get("HTTPS_PROXY", "")
            if environment.get("VIBERR_NPM_METADATA_FETCH"):
                from .npm_bootstrap import METADATA, metadata_delta

                metadata_delta(
                    Path(environment["VIBERR_NPM_METADATA_FETCH"]),
                    packages / METADATA,
                    proxy,
                )
                return 0
            if plan.npm_projects or smoke:
                from .npm_setup import acquire_npm

                # The compact image owns this alias. Project directories still pass
                # the npm workspace's independent symlink and configuration checks.
                actual_source = Path("/workspace/source")
                if source.is_symlink():
                    if source.readlink() != actual_source or actual_source.is_symlink():
                        raise BuildPlanError(
                            "npm setup requires the image-owned source root."
                        )
                    source = actual_source
                acquire_npm(plan, source, packages, proxy, smoke=smoke)
                if smoke:
                    return 0
            download_packages(plan, packages, proxy)
            print("Locked package bytes verified.", flush=True)
            return 0

        from .build_packages import materialize_packages

        if (mode != "validate") != (plan.version == 2):
            raise BuildPlanError(
                "Automatic checks require their image-owned supervisor."
            )
        validation = Path(environment["VIBERR_VALIDATION_DIR"]).resolve(strict=True)
        source = validation / "source"
        tools = validation / "tools"
        _verify_locks(plan, source)
        if mode == "npm-resolve":
            from .npm_bootstrap import resolve_bootstrap

            resolve_bootstrap(
                source / environment["VIBERR_NPM_MANIFEST"],
                tools / environment["VIBERR_NPM_NODE"],
                validation / "scratch/npm-resolve",
                Path(environment["VIBERR_NPM_METADATA"]),
            )
            return 0
        if mode == "npm-install":
            from .npm_setup import read_npm_pins
            from .npm_workspace import install_project, project_closure

            project = (
                smoke[0]
                if smoke
                else plan.npm_projects[int(environment["VIBERR_NPM_PROJECT"])]
            )
            _, pins = read_npm_pins(Path(environment["VIBERR_NPM_PINS"]))
            closure = project_closure(source, project)
            blobs = {
                archive.url: packages / pins[archive.url][0]
                for archive in closure.archives
            }
            install_project(
                source / project.root,
                tools / project.node,
                validation / "scratch",
                closure,
                blobs,
                run_hooks=True,
                expanded_limit=int(environment["VIBERR_NPM_EXPANDED_LIMIT"]),
                entry_limit=int(environment["VIBERR_NPM_ENTRY_LIMIT"]),
            )
            return 0
        materialize_packages(plan, packages, tools)
        if mode == "materialize":
            return 0
        return _run_checks(plan, source, tools, validation / "scratch")
    except PackageError as exc:
        print(f"Build environment waiting. {exc}", flush=True)
        if (
            mode == "download"
            and plan is not None
            and plan.version == 2
            and exc.setup_exit
        ):
            return exc.setup_exit
    except BuildPlanError as exc:
        print(f"Build environment waiting. {exc}", flush=True)
    except OSError as exc:
        reason = (
            "The build workspace is exhausted."
            if exc.errno in STORAGE_ERRORS
            else "Required build state is unreadable."
        )
        print(f"Build environment waiting. {reason}", flush=True)
    except KeyError:
        print(
            "Build environment waiting. Required worker paths are unavailable.",
            flush=True,
        )
    return reason_code


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in PHASES:
        raise SystemExit("Supply one fixed build task mode.")
    return run(sys.argv[1], os.environ)


if __name__ == "__main__":
    sys.exit(main())
