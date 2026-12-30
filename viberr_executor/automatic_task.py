"""Supervise version two validation in the worker without task credentials."""

from bisect import bisect_left
import ctypes
import errno
import json
import os
import re
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
from threading import Thread
from typing import BinaryIO, Any, Mapping, Sequence

from .artifacts import require_original_files, unpack
from .automatic_evidence import (
    EvidenceError,
    NATIVE_ARTIFACT,
    inspect_output,
    inspect_path,
    parse_report,
    report_for,
    require_absent,
    require_passing,
    require_plan_report,
)
from .build_downloads import STORAGE_ERRORS, PackageError, read_package
from .build_plan import (
    MAX_EXPANDED_BYTES,
    MAX_PACKAGE_ENTRIES,
    NATIVE_EVIDENCE,
    NATIVE_HEIGHT,
    NATIVE_REPETITIONS,
    NATIVE_WIDTH,
    PATH_VARIABLE,
    BuildPlan,
    BuildPlanError,
    Check,
    Package,
    junit_entrypoint,
    junit_tool_path,
    package_host,
    relative_path,
)
from .build_task import (
    VALIDATION_WAIT,
    _plan,
    check_argv,
    command_environment,
    project_environment,
)
from .contracts import MAX_ARCHIVE, MAX_CONTEXT, Rejected, canonical, digest, sha256
from .dynamic_build import (
    PREPARATION_LAUNCHER_MISSING,
    PREPARATION_MAVEN_MISSING,
    BuildWaiting,
    preparation_report,
)
from .gradle_environment import (
    GRADLE_INIT_NAME,
    gradle_arguments,
    gradle_package_root,
    package_distribution,
    stage_gradle_init,
)
from .runtime import durable
from .tool_resolution_jvm import (
    MAX_RESOLUTION_DIAGNOSTIC,
    maven_requests,
    missing_maven_artifacts,
)
from .tool_resolution_jvm_inputs import authorized_maven_misses
from .worker import terminate_children

AUTOMATIC_ARGV = ("/usr/local/bin/python", "-I", "-m", "viberr_executor.automatic_task")
AUTOMATIC_EXITS = {"passed": 0, "failed": 1, "waiting": VALIDATION_WAIT}
CHILD_ARGV = (
    "/usr/local/bin/python",
    "-I",
    "-m",
    "viberr_executor.slot_child",
    "--automatic",
)
MATERIALIZE_ARGV = (
    "/usr/local/bin/python",
    "-I",
    "-m",
    "viberr_executor.build_task",
    "materialize",
)
LIMIT_EVENTS = (
    (Path("/sys/fs/cgroup/memory.events"), "oom"),
    (Path("/sys/fs/cgroup/pids.events"), "max"),
)


def _limit_events() -> tuple[int, ...]:
    counts = []
    for path, name in LIMIT_EVENTS:
        try:
            counts.append(
                int(dict(line.split() for line in path.read_text().splitlines())[name])
            )
        except (OSError, ValueError, KeyError):
            counts.append(0)
    return tuple(counts)


def _launch(
    argv: Sequence[str],
    cwd: Path,
    environment: Mapping[str, str],
    file_limit: int,
    *,
    capture: BinaryIO | None = None,
) -> tuple[int, int | None]:
    # The root supervisor and its receipt location never become task state.
    read_end, write_end = os.pipe()
    with os.fdopen(read_end, "rb") as errors:
        try:
            result = subprocess.run(
                [*CHILD_ARGV, str(write_end), str(file_limit), str(cwd), *argv],
                stdin=subprocess.DEVNULL,
                stdout=capture,
                stderr=subprocess.STDOUT if capture is not None else None,
                env=environment,
                pass_fds=(write_end,),
                check=False,
            )
        finally:
            os.close(write_end)
            terminate_children()
        error = errors.read(16)
    return result.returncode, int(error) if error else None


def _cwd(validation: Path, cwd: str) -> Path:
    path = "source" if cwd == "." else f"source/{cwd}"
    info = inspect_path(validation, path)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise EvidenceError(
            "The required source working directory is missing or unsafe."
        )
    return validation / path


def _seal_tools(validation: Path) -> tuple[int, int]:
    # The materializer has exited and no candidate code has run in this workspace.
    os.chown(validation, 0, 0)
    validation.chmod(0o711)
    return _seal_tree(validation / "tools")


def _seal_tree(root: Path, *, npm: bool = False) -> tuple[int, int]:
    pending = [root]
    expanded = entries = 0
    hardlinks: dict[tuple[int, int], list[Path]] = {}
    while pending:
        path = pending.pop()
        info = path.lstat()
        entries += 1
        mode = info.st_mode
        if npm and stat.S_ISREG(mode) and info.st_nlink > 1:
            hardlinks.setdefault((info.st_dev, info.st_ino), []).append(path)
            expanded += info.st_size
            continue
        os.chown(path, 0, 0, follow_symlinks=False)
        if stat.S_ISLNK(mode):
            if npm and not _safe_npm_link(path, root):
                raise EvidenceError(
                    "The installed npm dependency tree includes an unsafe link."
                )
            continue
        if stat.S_ISDIR(mode):
            pending.extend(path.iterdir())
        elif not stat.S_ISREG(mode):
            raise EvidenceError("The locked tool tree includes an unsafe entry.")
        else:
            expanded += info.st_size
        path.chmod(0o555 if mode & 0o111 else 0o444)
    for links in hardlinks.values():
        path = links[0]
        info = path.lstat()
        if len(links) != info.st_nlink:
            raise EvidenceError(
                "An installed npm hard link escapes the dependency directory."
            )
        os.chown(path, 0, 0, follow_symlinks=False)
        path.chmod(0o555 if info.st_mode & 0o111 else 0o444)
    return expanded, entries


def _safe_npm_link(path: Path, root: Path) -> bool:
    if Path(os.readlink(path)).is_absolute():
        return False
    try:
        return path.resolve(strict=True).is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def verify_junit_tool(
    validation: Path, executable: str, *, sealed: bool = True
) -> None:
    path = f"tools/{junit_tool_path(executable)}"
    info = inspect_path(validation, path)
    if info is None:
        raise BuildWaiting("The pinned test tool executable is unavailable.")
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not info.st_mode & 0o111
        or sealed
        and (info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o555)
    ):
        raise EvidenceError(
            "JUnit requires a sealed native tool executable without links."
        )
    descriptor = os.open(validation / path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if os.fstat(stream.fileno()) != info or stream.read(4) != b"\x7fELF":
            raise EvidenceError(
                "JUnit requires a sealed native tool executable without links."
            )


def _verify_source(validation: Path, source: bytes) -> None:
    try:
        require_original_files(validation / "source", source)
    except (Rejected, FileNotFoundError, NotADirectoryError):
        raise EvidenceError(
            "The original candidate source is missing, changed or unsafe."
        ) from None


def _require_clean_test_source(
    source: Path, paths: list[str], installed: Mapping[str, tuple[int, int]]
) -> None:
    for name, expected in installed.items():
        info = inspect_path(source, name)
        if (
            info is None
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o555
            or expected != (info.st_dev, info.st_ino)
        ):
            raise EvidenceError("The verified npm dependency directory changed.")
    pending = [source]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                name = path.relative_to(source).as_posix()
                if entry.is_dir(follow_symlinks=False):
                    if name in installed:
                        continue
                    prefix = name + "/"
                    index = bisect_left(paths, prefix)
                    if index < len(paths) and paths[index].startswith(prefix):
                        pending.append(path)
                        continue
                elif entry.is_file(follow_symlinks=False):
                    index = bisect_left(paths, name)
                    if index < len(paths) and paths[index] == name:
                        continue
                raise EvidenceError(
                    "JUnit requires the original source tree. Write generated files under ${SCRATCH}."
                )


def _verify_junit_entrypoint(validation: Path, cwd: Path, check: Check) -> None:
    operand = junit_entrypoint(check.argv)
    if operand is None:
        return
    [argument] = check_argv(
        (operand,), validation / "source", validation / "tools", validation / "scratch"
    )
    path = Path(os.path.normpath(cwd / argument))
    if path.is_relative_to(validation):
        info = inspect_path(validation, path.relative_to(validation).as_posix())
        if info is None or stat.S_ISDIR(info.st_mode):
            return
    raise EvidenceError("JUnit cannot directly launch a candidate or generated file.")


def _run_check(
    check: Check,
    row: dict[str, Any],
    validation: Path,
    environment: Mapping[str, str],
    file_limit: int,
    source_paths: list[str],
    installed: Mapping[str, tuple[int, int]],
) -> None:
    require_absent(validation, check.evidence)
    cwd = _cwd(validation, check.cwd)
    if any(entry.kind == "junit" for entry in check.evidence):
        source = validation / "source"
        _require_clean_test_source(source, source_paths, installed)
        if any(cwd.is_relative_to(source / path) for path in installed):
            raise EvidenceError("JUnit requires an original project working directory.")
        if installed and any(
            "node_modules" in Path(argument.split("=", 1)[-1]).parts
            for argument in check.argv[1:]
        ):
            raise EvidenceError(
                "JUnit must select tests from the original source or the verified tools."
            )
        verify_junit_tool(validation, check.argv[0])
        _verify_junit_entrypoint(validation, cwd, check)
    argv = check_argv(
        check.argv, validation / "source", validation / "tools", validation / "scratch"
    )
    before = _limit_events()
    status, launch_error = _launch(argv, cwd, environment, file_limit)
    if launch_error is not None:
        if launch_error in STORAGE_ERRORS or launch_error in {
            errno.EAGAIN,
            errno.ENOMEM,
            errno.EMFILE,
        }:
            raise BuildWaiting("Required worker resources are unavailable.")
        if "/" not in check.argv[0] or check.argv[0].startswith("${TOOLS}/"):
            raise BuildWaiting(
                "The selected tool executable is unavailable or incompatible."
            )
        raise EvidenceError("The required source executable could not start.")
    row["exit_code"] = status
    if status:
        filesystem = os.statvfs(validation)
        if status == -signal.SIGXFSZ or not filesystem.f_bavail:
            raise BuildWaiting(
                "The offline check exhausted the bounded workspace or file limit."
            )
        if any(
            after > prior for prior, after in zip(before, _limit_events(), strict=True)
        ):
            raise BuildWaiting(
                "The offline check exhausted the worker memory or process limit."
            )
        raise EvidenceError(f"The required command failed with exit status {status}.")


def _record_failure(report: dict[str, Any], state: str, reason: str) -> None:
    reason = "".join(
        char if char.isascii() and char.isprintable() else "?" for char in reason
    )[:256]
    report.update(state=state, reason=reason)
    if report["checks"] and report["checks"][-1]["state"] != "passed":
        report["checks"][-1].update(state=state, reason=reason)
    print(f"Automatic validation {state}. {reason}", flush=True)


def _run_checks(
    plan: BuildPlan,
    report: dict[str, Any],
    validation: Path,
    file_limit: int,
    source: bytes,
    receipt: Path,
    *,
    scoped_tools: int = 0,
    installed: Mapping[str, tuple[int, int]] | None = None,
) -> None:
    source_files = {
        name: digest(content) for name, (_, content) in unpack(source).items()
    }
    paths = sorted(source_files)
    originals = set(source_files.values())
    _verify_source(validation, source)
    source_dir, tools, scratch = (
        validation / name for name in ("source", "tools", "scratch")
    )
    image_environment = command_environment(source_dir, tools, scratch)
    for check in plan.checks:
        require_absent(validation, check.evidence)
    native_png = b""
    for number, check in enumerate(plan.checks, start=1):
        row: dict[str, Any] = {
            "cwd": check.cwd,
            "argv": list(check.argv),
            "state": "failed",
            "exit_code": None,
            "evidence": [],
        }
        report["checks"].append(row)
        print(f"Running offline build check {number}.", flush=True)
        if check.evidence[0].kind == NATIVE_EVIDENCE:
            from .native_render_task import render

            require_absent(validation, check.evidence)
            for _ in range(NATIVE_REPETITIONS):
                current = render(check, source, validation, receipt.parent, file_limit)
                _verify_source(validation, source)
                if native_png and current != native_png:
                    raise EvidenceError(
                        "The native X11 screen differed between isolated runs."
                    )
                native_png = current
            require_absent(validation, check.evidence)
            fingerprint = digest(native_png)
            if fingerprint in originals:
                raise EvidenceError(
                    "The native X11 capture duplicates original source bytes."
                )
            row.update(
                exit_code=0,
                state="passed",
                evidence=[
                    {
                        "kind": NATIVE_EVIDENCE,
                        "path": check.evidence[0].path,
                        "sha256": fingerprint,
                        "bytes": len(native_png),
                        "width": NATIVE_WIDTH,
                        "height": NATIVE_HEIGHT,
                        "repetitions": NATIVE_REPETITIONS,
                    }
                ],
            )
            continue
        environment = (
            project_environment(
                source_dir, tools, scratch, check.cwd, plan.packages[:scoped_tools]
            )
            if scoped_tools
            else image_environment
        )
        _run_check(
            check, row, validation, environment, file_limit, paths, installed or {}
        )
        _verify_source(validation, source)
        for entry in check.evidence:
            output = inspect_output(validation, entry)
            if output["sha256"] in originals:
                raise EvidenceError(
                    f"Evidence duplicates an original source file. {entry.path}"
                )
            row["evidence"].append(output)
            require_passing(output)
        row["state"] = "passed"
    if native_png:
        durable(receipt.with_name(NATIVE_ARTIFACT), native_png)


def _materialize(
    plan: BuildPlan, validation: Path, environment: Mapping[str, str], file_limit: int
) -> dict[str, tuple[int, int]]:
    scratch = validation / "scratch"
    for part in (scratch, scratch / "home", scratch / "tmp"):
        part.mkdir(mode=0o700)
        os.chown(part, 1000, 1000)
    materialize_environment = command_environment(
        validation / "source", validation / "tools", scratch
    )
    for key in (
        "VIBERR_BUILD_PLAN",
        "VIBERR_BUILD_PACKAGES",
        "VIBERR_PREPARE_ENVIRONMENT",
    ):
        if key in environment:
            materialize_environment[key] = environment[key]
    status, error = _launch(
        MATERIALIZE_ARGV, validation / "source", materialize_environment, file_limit
    )
    if status or error is not None:
        raise BuildWaiting(
            "Locked tools or dependencies could not be materialized within the worker."
        )
    tool_count = int(
        environment.get(
            "VIBERR_RESOLVED_TOOL_COUNT",
            environment.get("VIBERR_SCOPED_BUILD_TOOLS", "0"),
        )
    )
    stage_gradle_init(
        validation / "source",
        validation / "tools",
        plan.packages[:tool_count],
        [check.argv for check in plan.checks],
    )
    expanded, entries = _seal_tools(validation)
    installed = {}
    if "VIBERR_NPM_PINS" in environment:
        from .npm_bootstrap import smoke_configuration

        materialize_environment["VIBERR_NPM_PINS"] = environment["VIBERR_NPM_PINS"]
        projects = plan.npm_projects
        smoke = smoke_configuration(environment)
        if smoke:
            project, lock, _ = smoke
            root = _cwd(validation, project.root)
            path = "source/" + project.lock
            if inspect_path(validation, path) is not None:
                raise EvidenceError(
                    "The generated npm lock collides with the original source."
                )
            durable(root / "package-lock.json", lock, 0o444)
            materialize_environment.update(
                {
                    key: value
                    for key, value in environment.items()
                    if key.startswith("VIBERR_NPM_SMOKE_")
                }
            )
            projects = (project,)
        for index, project in enumerate(projects):
            source = validation / "source"
            relative = (Path(project.root) / "node_modules").as_posix()
            selected = "source/" + relative
            if inspect_path(validation, selected) is not None:
                raise EvidenceError(
                    "An Automatic npm project requires a clean dependency directory."
                )
            settings = {
                **materialize_environment,
                "VIBERR_NPM_PROJECT": str(index),
                "VIBERR_NPM_EXPANDED_LIMIT": str(MAX_EXPANDED_BYTES - expanded),
                "VIBERR_NPM_ENTRY_LIMIT": str(MAX_PACKAGE_ENTRIES - entries),
            }
            status, error = _launch(
                [*MATERIALIZE_ARGV[:-1], "npm-install"],
                validation / "source",
                settings,
                file_limit,
            )
            if status or error is not None:
                raise BuildWaiting(
                    "The locked npm dependencies could not be installed offline."
                )
            info = inspect_path(validation, selected)
            if info is None:
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise EvidenceError("The installed npm dependency directory is unsafe.")
            current_bytes, current_entries = _seal_tree(source / relative, npm=True)
            expanded += current_bytes
            entries += current_entries
            if expanded > MAX_EXPANDED_BYTES or entries > MAX_PACKAGE_ENTRIES:
                raise BuildWaiting(
                    "The combined npm and tool trees exceed the bounded workspace."
                )
            installed[relative] = (info.st_dev, info.st_ino)
    return installed


def _tool_launcher_path(launcher: str) -> str:
    try:
        path = relative_path(launcher.removeprefix("${TOOLS}/"))
    except BuildPlanError:
        raise EvidenceError(
            "Tool launchers require a canonical path under ${TOOLS}."
        ) from None
    if PATH_VARIABLE.search(path):
        raise EvidenceError("Tool launchers require a canonical path under ${TOOLS}.")
    return path


def _probe_tools(
    plan: BuildPlan, tools_count: int, validation: Path, file_limit: int
) -> None:
    from .tool_resolution_npm import NPM_ORIGIN, verify_npm_manifest

    source, tools, scratch = (
        validation / part for part in ("source", "tools", "scratch")
    )
    approved_tools = plan.packages[:tools_count]
    for check in plan.checks:
        executable = check.argv[0]
        launchers = [executable]
        if len(check.argv) > 1 and (
            executable == "node" or executable.endswith("/bin/node")
        ):
            launchers.append(check.argv[1])
        for launcher in launchers:
            if launcher.startswith("${TOOLS}/"):
                launcher_path = _tool_launcher_path(launcher)
                if inspect_path(validation, "tools/" + launcher_path) is None:
                    raise BuildWaiting(PREPARATION_LAUNCHER_MISSING)
        if any(entry.kind == "junit" for entry in check.evidence):
            junit_path = junit_tool_path(executable)
            if not any(
                package.target == "." or junit_path.startswith(package.target + "/")
                for package in approved_tools
            ):
                raise BuildWaiting(PREPARATION_LAUNCHER_MISSING)
            try:
                verify_junit_tool(validation, check.argv[0])
            except BuildWaiting:
                raise BuildWaiting(PREPARATION_LAUNCHER_MISSING) from None
    inputs = validation / "probe-inputs"
    inputs.mkdir(mode=0o700)
    for name, content in (
        ("probe.js", "if (1 + 1 !== 2) process.exit(1);\n"),
        ("probe.go", "package probe\nfunc Value() int { return 2 }\n"),
        ("Probe.java", "class Probe { int value() { return 2; } }\n"),
    ):
        path = inputs / name
        path.write_text(content, encoding="ascii")
        path.chmod(0o444)
    inputs.chmod(0o555)
    for package in approved_tools:
        if package.url.startswith(NPM_ORIGIN + "/"):
            continue
        target = tools / package.target
        tool = {"node": "node", "go": "go", "jdk": "corretto", "aapt2": "aapt2"}.get(
            target.name
        )
        if package.name != tool:
            continue
        root = target.parent.relative_to(tools).as_posix()
        cwd = root.removeprefix("roots/") if root.startswith("roots/") else "."
        commands = {
            "node": (
                ("bin/node", "--version"),
                ("bin/node", str(inputs / "probe.js")),
            ),
            "go": (
                ("bin/go", "version"),
                (
                    "bin/go",
                    "tool",
                    "compile",
                    "-o",
                    str(scratch / "probe.o"),
                    str(inputs / "probe.go"),
                ),
            ),
            "corretto": (
                ("bin/java", "-version"),
                ("bin/javac", "-d", str(scratch), str(inputs / "Probe.java")),
            ),
            "aapt2": (("aapt2", "version"),),
        }
        print(f"Probing {package.name} {package.version} offline.", flush=True)
        settings = project_environment(source, tools, scratch, cwd, approved_tools)
        for command in commands[package.name]:
            status, error = _launch(
                [str(target / command[0]), *command[1:]], scratch, settings, file_limit
            )
            if error is not None or status:
                raise BuildWaiting(
                    f"The offline probe failed for {package.name} {package.version}."
                )
    for package in plan.packages:
        if package.url.startswith(NPM_ORIGIN + "/"):
            manifest = verify_npm_manifest(package, tools)
            if package in approved_tools:
                _probe_npm_cli(
                    package,
                    manifest.get("bin"),
                    plan,
                    approved_tools,
                    validation,
                    file_limit,
                )


def _probe_npm_cli(
    package: Package,
    bins: object,
    plan: BuildPlan,
    approved: tuple[Package, ...],
    validation: Path,
    file_limit: int,
) -> None:
    tools, scratch = validation / "tools", validation / "scratch"
    node_paths = {
        str(tools / tool.target / "bin/node")
        for tool in approved
        if tool.name == "node" and package_host(tool) == "nodejs.org"
    }
    prefix = "${TOOLS}/" + package.target + "/"
    commands = []
    for check in plan.checks:
        executable = check.argv[0]
        if executable.startswith(prefix):
            commands.append((check.cwd, executable, executable))
        elif (
            len(check.argv) > 1
            and check.argv[1].startswith(prefix)
            and (
                executable == "node"
                or executable.startswith("${TOOLS}/")
                and executable.endswith("/bin/node")
            )
        ):
            commands.append((check.cwd, executable, check.argv[1]))
    if not commands:
        return
    if isinstance(bins, str):
        values = [bins]
    elif isinstance(bins, dict):
        values = list(bins.values())
    else:
        values = []
    launchers = set()
    for value in values:
        if not isinstance(value, str):
            continue
        try:
            path = relative_path(package.target + "/" + value.removeprefix("./"))
        except BuildPlanError:
            continue
        launchers.add(path)
    for cwd, executable, selected in sorted(set(commands)):
        path = _tool_launcher_path(selected)
        if path not in launchers:
            raise BuildWaiting(
                f"A selected CLI path is not published by {package.name} {package.version}."
            )
        info = inspect_path(validation, "tools/" + path)
        if (
            info is None
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o222
        ):
            raise BuildWaiting(
                f"The published CLI launcher is unavailable for {package.name} {package.version}."
            )
        settings = project_environment(
            validation / "source", tools, scratch, cwd, approved
        )
        argv = [str(tools / path), "--version"]
        if executable != selected:
            node = (
                shutil.which("node", path=settings["PATH"])
                if executable == "node"
                else str(tools / _tool_launcher_path(executable))
            )
            if node is None or node not in node_paths:
                raise BuildWaiting(
                    f"A verified Node runtime is required for {package.name} {package.version}."
                )
            verify_junit_tool(
                validation, "${TOOLS}/" + Path(node).relative_to(tools).as_posix()
            )
            argv.insert(0, node)
        print(f"Probing {package.name} {package.version} CLI offline.", flush=True)
        status, error = _launch(argv, scratch, settings, file_limit)
        if error is not None or status:
            raise BuildWaiting(
                f"The offline CLI probe failed for {package.name} {package.version}."
            )


def _executed_gradle_failure(check: Check, validation: Path) -> bool:
    for evidence in check.evidence:
        if evidence.kind != "junit":
            continue
        try:
            report = inspect_output(validation, evidence)
        except EvidenceError:
            continue
        if report["failures"] or report["errors"]:
            return True
    return False


def _gradle_diagnostics(argv, cwd, settings, file_limit):
    output = bytearray()
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as received, os.fdopen(writer, "wb") as capture:

        def drain():
            while block := received.read(64 * 1024):
                available = MAX_RESOLUTION_DIAGNOSTIC + 1 - len(output)
                if available:
                    output.extend(block[:available])

        reader_thread = Thread(target=drain)
        reader_thread.start()
        try:
            status, error = _launch(argv, cwd, settings, file_limit, capture=capture)
        finally:
            capture.close()
            reader_thread.join()
    if len(output) > MAX_RESOLUTION_DIAGNOSTIC:
        raise BuildWaiting(
            "The offline Gradle dependency diagnostic exceeds its byte limit."
        )
    return status, error, bytes(output)


def _require_gradle_launcher(
    argv: list[str], expected: list[str], init: Path, scratch: Path
) -> None:
    try:
        main = argv.index("org.gradle.launcher.GradleMain")
        cache = Path(argv[argv.index("--project-cache-dir") + 1])
        script = Path(argv[argv.index("--init-script") + 1])
    except (ValueError, IndexError):
        raise BuildWaiting(
            "A Gradle check requires the verified launcher, local init script and scratch cache."
        ) from None
    if (
        main < 3
        or argv[0] != expected[0]
        or argv[main - 2] not in {"-cp", "-classpath"}
        or argv[main - 1] != expected[3]
        or script != init
        or not cache.is_relative_to(scratch)
        or ".." in cache.parts
        or not {"--offline", "--no-daemon"} <= set(argv[main + 1 :])
        or any(
            not re.fullmatch(
                r"(?:-XX:ActiveProcessorCount=[1-4]|-Xmx[0-9]{2,4}m|-Dfile.encoding=UTF-8)",
                arg,
            )
            for arg in argv[1 : main - 2]
        )
    ):
        raise BuildWaiting(
            "The frozen Gradle command differs from its verified offline launch configuration."
        )


def _probe_gradle(
    plan: BuildPlan,
    validation: Path,
    file_limit: int,
    source_files: Mapping[str, tuple[int, bytes]],
    maven_packages: Sequence[Package],
    approved_tools: tuple[Package, ...],
) -> list[dict[str, str]]:
    source, tools, scratch = (
        validation / part for part in ("source", "tools", "scratch")
    )
    for package in approved_tools:
        root = gradle_package_root(package)
        if root is None:
            continue
        project = source / root
        if not any(
            (project / name).is_file()
            for name in (
                "build.gradle",
                "build.gradle.kts",
                "settings.gradle",
                "settings.gradle.kts",
            )
        ):
            continue
        root_tools = (tools / package.target).parent
        init = "${TOOLS}/" + package.target + "/" + GRADLE_INIT_NAME
        distribution = package_distribution(package)
        if distribution is None or not any(init in check.argv for check in plan.checks):
            continue
        init_path = tools / package.target / GRADLE_INIT_NAME
        expected = gradle_arguments(distribution, root_tools, scratch, init_path)
        settings = project_environment(source, tools, scratch, root, approved_tools)
        version_status, version_error, _ = _gradle_diagnostics(
            [*expected, "--version"], scratch, settings, file_limit
        )
        if version_status or version_error is not None:
            raise BuildWaiting(
                "The verified Gradle launcher cannot run with the staged JDK."
            )
        for check in plan.checks:
            if init not in check.argv:
                continue
            settings = project_environment(
                source, tools, scratch, check.cwd, approved_tools
            )
            argv = check_argv(check.argv, source, tools, scratch)
            _require_gradle_launcher(argv, expected, init_path, scratch)
            verify_junit_tool(validation, check.argv[0])
            require_absent(validation, check.evidence)
            status, error, output = _gradle_diagnostics(
                argv, _cwd(validation, check.cwd), settings, file_limit
            )
            if error is not None:
                raise BuildWaiting("The staged Gradle check could not launch offline.")
            if not status:
                for evidence in check.evidence:
                    require_passing(inspect_output(validation, evidence))
                continue
            missing = missing_maven_artifacts(output, root_tools)
            if missing:
                missing = tuple(
                    authorized_maven_misses(
                        missing, source_files, root, tools, maven_packages
                    )
                )
                if not missing:
                    raise BuildWaiting(
                        "Gradle requested artifacts outside the declared or verified dependency metadata."
                    )
                return maven_requests(
                    [
                        {"root": root, "origin": item.origin, "path": item.path}
                        for item in missing
                    ]
                )
            if (
                b"Dependency verification failed" in output
                or b"signature didn't match" in output
            ):
                raise BuildWaiting(
                    "Gradle dependency verification failed for an artifact or its signature."
                )
            if (
                b"SDK location not found" in output
                or b"Failed to find target with hash string 'android-" in output
            ):
                raise BuildWaiting(
                    "Android SDK components require license approval and an approved package source."
                )
            if not _executed_gradle_failure(check, validation):
                raise BuildWaiting(
                    "The staged Gradle check failed within the offline environment."
                )
    return []


def _prepare(
    plan: BuildPlan,
    validation: Path,
    environment: Mapping[str, str],
    file_limit: int,
    source: bytes,
) -> tuple[str, list[dict[str, str]]]:
    try:
        _verify_source(validation, source)
        _materialize(plan, validation, environment, file_limit)
        _probe_tools(
            plan, int(environment["VIBERR_RESOLVED_TOOL_COUNT"]), validation, file_limit
        )
        package_count = int(environment.get("VIBERR_ATTESTED_MAVEN_COUNT", "0"))
        maven_packages = plan.packages[-package_count:] if package_count else ()
        missing = _probe_gradle(
            plan,
            validation,
            file_limit,
            unpack(source),
            maven_packages,
            plan.packages[: int(environment["VIBERR_RESOLVED_TOOL_COUNT"])],
        )
        _verify_source(validation, source)
    except (BuildWaiting, EvidenceError, PackageError) as exc:
        return str(exc)[:256], []
    except OSError as exc:
        if exc.errno in STORAGE_ERRORS or exc.errno in {
            errno.EAGAIN,
            errno.ENOMEM,
            errno.EMFILE,
        }:
            return "Required worker resources are unavailable during preparation.", []
        return "Required preparation files are missing or unreadable.", []
    return PREPARATION_MAVEN_MISSING if missing else "", missing


def _prepare_npm_bootstrap(
    plan, validation, environment, file_limit, source, document, receipt
):
    from .build_plan import NpmProject
    from .npm_bootstrap import BOOTSTRAP_REPORT, GENERATED_LOCK, resolved_bootstrap

    try:
        _verify_source(validation, source)
        _materialize(plan, validation, environment, file_limit)
        project = NpmProject(**document["npm_bootstrap"]["project"])
        scratch = validation / "scratch"
        selected = command_environment(
            validation / "source", validation / "tools", scratch
        )
        selected.update(
            {
                key: environment[key]
                for key in (
                    "VIBERR_BUILD_PLAN",
                    "VIBERR_BUILD_PACKAGES",
                    "VIBERR_PREPARE_ENVIRONMENT",
                    "VIBERR_NPM_METADATA",
                    "VIBERR_NPM_MANIFEST",
                    "VIBERR_NPM_NODE",
                )
            }
        )
        status, error = _launch(
            [*MATERIALIZE_ARGV[:-1], "npm-resolve"],
            validation / "source",
            selected,
            file_limit,
        )
        if status or error is not None:
            raise BuildWaiting(
                "npm did not generate a lock from the staged registry metadata."
            )
        report, lock = resolved_bootstrap(
            project,
            unpack(source)[project.manifest][1],
            scratch / "npm-resolve",
            Path(environment["VIBERR_NPM_METADATA"]),
        )
        _verify_source(validation, source)
        if lock is not None:
            durable(receipt.with_name(GENERATED_LOCK), lock)
        durable(receipt.with_name(BOOTSTRAP_REPORT), canonical(report))
    except (Rejected, PackageError) as exc:
        return str(exc)[:256]
    except OSError:
        return (
            "Required worker files or resources are unavailable during npm resolution."
        )
    return ""


def run(
    environment: Mapping[str, str],
    file_limit: int,
    receipt: Path,
    source_digest: str,
    plan_digest: str,
) -> int:
    if (
        os.getuid() != 0
        or environment.get("VIBERR_PHASE") != "validation"
        or any(
            environment.get(key)
            for key in (
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "http_proxy",
                "https_proxy",
                "VIBERR_BACKEND_SECRET_FILE",
                "DATABASE_URL",
                "VIBERR_DISPOSABLE_DATABASE_URL",
            )
        )
    ):
        raise BuildWaiting(
            "Automatic validation requires the credential-free offline worker."
        )
    plan_path = Path(environment["VIBERR_BUILD_PLAN"])
    preparation = environment.get("VIBERR_PREPARE_ENVIRONMENT") == "1"
    plan = _plan(plan_path, preparation=preparation)
    if plan.version != 2:
        raise BuildWaiting("Automatic validation requires version two check evidence.")
    validation = Path(environment["VIBERR_VALIDATION_DIR"]).resolve(strict=True)
    if preparation:
        with read_package(Path(environment["VIBERR_CONTEXT"])) as stream:
            content = stream.read(MAX_CONTEXT + 1)
        if len(content) > MAX_CONTEXT:
            raise BuildWaiting(
                "Environment preparation context exceeds its byte limit."
            )
        with read_package(plan_path.with_name("source.tar")) as stream:
            source = stream.read(MAX_ARCHIVE + 1)
        if len(source) > MAX_ARCHIVE or digest(source) != source_digest:
            raise BuildWaiting(
                "The preparation source archive differs from its protected digest."
            )
        document = json.loads(content)
        if "npm_bootstrap" in document:
            missing: list[dict[str, str]] = []
            reason = _prepare_npm_bootstrap(
                plan, validation, environment, file_limit, source, document, receipt
            )
        else:
            reason, missing = _prepare(
                plan, validation, environment, file_limit, source
            )
        if reason:
            print(f"Environment preparation waiting. {reason}", flush=True)
        durable(
            receipt,
            canonical(
                preparation_report(
                    document,
                    source_digest,
                    plan_digest,
                    reason=reason,
                    maven=missing,
                )
            ),
        )
        return AUTOMATIC_EXITS["waiting" if reason else "passed"]
    report = report_for(plan, sha256(source_digest), sha256(plan_digest))
    try:
        with read_package(plan_path.with_name("source.tar")) as stream:
            source = stream.read(MAX_ARCHIVE + 1)
        if len(source) > MAX_ARCHIVE or digest(source) != source_digest:
            raise EvidenceError(
                "The validation source archive does not match its protected digest."
            )
        installed = _materialize(plan, validation, environment, file_limit)
        _run_checks(
            plan,
            report,
            validation,
            file_limit,
            source,
            receipt,
            scoped_tools=int(environment.get("VIBERR_SCOPED_BUILD_TOOLS", "0")),
            installed=installed,
        )
    except BuildWaiting as exc:
        _record_failure(report, "waiting", str(exc))
    except EvidenceError as exc:
        _record_failure(report, "failed", str(exc))
    except OSError as exc:
        if exc.errno in STORAGE_ERRORS or exc.errno in {
            errno.EAGAIN,
            errno.ENOMEM,
            errno.EMFILE,
        }:
            _record_failure(
                report, "waiting", "Required worker resources are unavailable."
            )
        else:
            _record_failure(
                report, "failed", "Required offline check state could not be read."
            )
    parse_report(report, source_digest=source_digest, plan_digest=plan_digest)
    require_plan_report(report, plan)
    durable(receipt, canonical(report))
    return AUTOMATIC_EXITS[report["state"]]


def main() -> int:
    file_limit, receipt, source_digest, plan_digest = sys.argv[1:]
    os.umask(0o077)
    # Adopt orphaned task descendants so cleanup can reap them between checks.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(
            ctypes.get_errno(), "Cannot adopt automatic validation descendants."
        )
    return run(os.environ, int(file_limit), Path(receipt), source_digest, plan_digest)


if __name__ == "__main__":
    sys.exit(main())
