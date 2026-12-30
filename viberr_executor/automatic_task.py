"""Supervise version two validation in the worker without task credentials."""

from bisect import bisect_left
import ctypes
import errno
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
from typing import Any, Mapping, Sequence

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
from .build_downloads import STORAGE_ERRORS, read_package
from .build_plan import (
    NATIVE_EVIDENCE,
    NATIVE_HEIGHT,
    NATIVE_REPETITIONS,
    NATIVE_WIDTH,
    BuildPlan,
    Check,
    junit_entrypoint,
    junit_tool_path,
)
from .build_task import VALIDATION_WAIT, _plan, check_argv, command_environment
from .contracts import MAX_ARCHIVE, Rejected, canonical, digest, sha256
from .dynamic_build import BuildWaiting
from .runtime import durable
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
    argv: Sequence[str], cwd: Path, environment: Mapping[str, str], file_limit: int
) -> tuple[int, int | None]:
    # The root supervisor and its receipt location never become task state.
    read_end, write_end = os.pipe()
    with os.fdopen(read_end, "rb") as errors:
        try:
            result = subprocess.run(
                [*CHILD_ARGV, str(write_end), str(file_limit), str(cwd), *argv],
                stdin=subprocess.DEVNULL,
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


def _seal_tools(validation: Path) -> None:
    # The materializer has exited and no candidate code has run in this workspace.
    os.chown(validation, 0, 0)
    validation.chmod(0o711)
    pending = [validation / "tools"]
    while pending:
        path = pending.pop()
        mode = path.lstat().st_mode
        os.chown(path, 0, 0, follow_symlinks=False)
        if stat.S_ISLNK(mode):
            continue
        if stat.S_ISDIR(mode):
            pending.extend(path.iterdir())
        elif not stat.S_ISREG(mode):
            raise EvidenceError("The locked tool tree includes an unsafe entry.")
        path.chmod(0o555 if mode & 0o111 else 0o444)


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


def _require_clean_test_source(source: Path, paths: list[str]) -> None:
    pending = [source]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                name = path.relative_to(source).as_posix()
                if entry.is_dir(follow_symlinks=False):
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
) -> None:
    require_absent(validation, check.evidence)
    cwd = _cwd(validation, check.cwd)
    if any(entry.kind == "junit" for entry in check.evidence):
        _require_clean_test_source(validation / "source", source_paths)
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
) -> None:
    source_files = {
        name: digest(content) for name, (_, content) in unpack(source).items()
    }
    paths = sorted(source_files)
    originals = set(source_files.values())
    _verify_source(validation, source)
    environment = command_environment(
        validation / "source", validation / "tools", validation / "scratch"
    )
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
        _run_check(check, row, validation, environment, file_limit, paths)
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
    plan = _plan(plan_path)
    if plan.version != 2:
        raise BuildWaiting("Automatic validation requires version two check evidence.")
    validation = Path(environment["VIBERR_VALIDATION_DIR"]).resolve(strict=True)
    report = report_for(plan, sha256(source_digest), sha256(plan_digest))
    try:
        with read_package(plan_path.with_name("source.tar")) as stream:
            source = stream.read(MAX_ARCHIVE + 1)
        if len(source) > MAX_ARCHIVE or digest(source) != source_digest:
            raise EvidenceError(
                "The validation source archive does not match its protected digest."
            )
        scratch = validation / "scratch"
        for part in (scratch, scratch / "home", scratch / "tmp"):
            part.mkdir(mode=0o700)
            os.chown(part, 1000, 1000)
        materialize_environment = command_environment(
            validation / "source", validation / "tools", scratch
        )
        for key in ("VIBERR_BUILD_PLAN", "VIBERR_BUILD_PACKAGES"):
            materialize_environment[key] = environment[key]
        status, _ = _launch(
            MATERIALIZE_ARGV, validation / "source", materialize_environment, file_limit
        )
        if status:
            raise BuildWaiting(
                "Locked tools or dependencies could not be materialized within the worker."
            )
        _seal_tools(validation)
        _run_checks(plan, report, validation, file_limit, source, receipt)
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
