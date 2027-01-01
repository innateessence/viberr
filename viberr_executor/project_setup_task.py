"""Image-owned launchers for public acquisition and unprivileged offline setup."""

import ctypes
import errno
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys

from .artifacts import pack
from .automatic_evidence import inspect_path
from .build_downloads import (
    DownloadExit,
    PackageError,
    PublisherRedirect,
    STORAGE_ERRORS,
    _proxy,
    read_package,
)
from .build_plan import MAX_EXPANDED_BYTES, MAX_PACKAGE_ENTRIES, MAX_PLAN_BYTES
from .contracts import MAX_CONTEXT, MAX_LOG, Rejected, canonical, digest
from .project_acquisition import AcquisitionHold, PublisherInputs, acquisition_hosts
from .project_setup import parse_downloads, verify_handoff
from .runtime import durable
from .worker import terminate_children
from .worker_resources import limit_events

COMMAND_PATH = "/usr/local/bin:/usr/bin:/bin"
ACQUISITION_REPORT = "acquisition.json"
HANDOFF = "project-handoff.tar"
SETUP_REPORT = "project-setup.json"
PROVENANCE = "project-provenance.json"
CHUNK = 1024 * 1024
PATH_VARIABLES = re.compile(r"\$\{(INPUTS|TOOLS|SOURCE|SCRATCH|VERIFIERS)\}")
CHILD_ARGV = (
    "/usr/local/bin/python",
    "-I",
    "-m",
    "viberr_executor.slot_child",
    "--automatic",
)


class MissingExecutable(Rejected):
    pass


class WorkspaceLimit(Rejected):
    pass


class WorkspaceFull(Rejected):
    pass


def clean_operation_files(
    directory, *, handoff=False, provenance=False, verification=False
):
    from .project_verification import DETAILS, REPLAY, REPORT

    for name, keep in (
        (SETUP_REPORT, False),
        (HANDOFF, handoff),
        (PROVENANCE, provenance),
        (REPORT, False),
        (DETAILS, verification),
        (REPLAY, verification),
    ):
        path = directory / name
        path.with_suffix(".pending").unlink(missing_ok=True)
        if not keep:
            path.unlink(missing_ok=True)


def _load(path, limit=MAX_PLAN_BYTES):
    with read_package(path) as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise Rejected("Project setup data exceeds its byte limit.")
    return json.loads(content)


def _acquire():
    if os.getuid() != 1000:
        raise Rejected("Project acquisition requires the isolated downloader identity.")
    config = _load(Path(os.environ["VIBERR_PROJECT_CONFIG"]), limit=MAX_CONTEXT)
    batch = parse_downloads(config["batch"])
    hosts = acquisition_hosts(batch, config["hosts"])
    directory = Path(os.environ["VIBERR_PROJECT_DIRECTORY"])
    publisher = PublisherInputs(
        _proxy(os.environ["HTTPS_PROXY"]),
        hosts,
        config["remaining"],
        input_bytes=config["input_bytes"],
    )
    rows, proofs = [], []
    reason = ""
    try:
        for entry, name in zip(batch, config["candidates"], strict=True):
            candidate = directory.parent / "cached" / name if name is not None else None
            row, proof = publisher.fetch(entry, directory, candidate)
            rows.append(row)
            proofs.append(proof)
    except AcquisitionHold as error:
        reason = str(error)
    except PublisherRedirect:
        reason = "The approved publisher redirected the input instead of serving its exact URL."
    except PackageError as error:
        if error.setup_exit == DownloadExit.INTEGRITY:
            reason = "A project input failed independent size or checksum verification."
        else:
            reason = (
                "An approved publisher did not provide the requested project input."
            )
    except (OSError, HTTPException) as error:
        if isinstance(error, OSError) and error.errno in STORAGE_ERRORS:
            reason = "Project acquisition exhausted bounded storage."
        else:
            publisher.spend(publisher.remaining)
            reason = "The approved public transfer was interrupted."
    durable(
        directory / ACQUISITION_REPORT,
        canonical(
            {
                "inputs": rows,
                "proofs": proofs,
                "transferred": publisher.transferred,
                "reused_inputs": publisher.reused_inputs,
                "reused_bytes": publisher.reused_bytes,
                "wait_reason": reason,
            }
        ),
    )
    return int(bool(reason))


def _file(root, relative, limit):
    info = inspect_path(root, relative)
    if (
        info is None
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size > limit
    ):
        raise Rejected("A declared project output is missing, unsafe or oversized.")
    path = root / relative
    checksum = sha256()
    size = 0
    with read_package(path) as stream:
        while block := stream.read(CHUNK):
            size += len(block)
            if size > limit:
                raise Rejected("A declared project output exceeds its byte limit.")
            checksum.update(block)
    return {"path": relative, "sha256": checksum.hexdigest(), "size": size}


def _executable(argv, cwd, *roots):
    name = argv[0]
    if "/" in name:
        try:
            resolved = (cwd / name).resolve(strict=True)
        except FileNotFoundError:
            raise MissingExecutable from None
        if not any(resolved.is_relative_to(root) for root in roots):
            raise Rejected("A project executable escaped its task directory.")
    else:
        installed = shutil.which(name, path=COMMAND_PATH)
        if installed is None:
            raise MissingExecutable
        resolved = Path(installed).resolve(strict=True)
    if not resolved.is_file() or not os.stat(resolved).st_mode & 0o111:
        raise MissingExecutable
    checksum = sha256()
    with resolved.open("rb") as stream:
        while block := stream.read(CHUNK):
            checksum.update(block)
    return str(resolved), checksum.hexdigest()


def _launch(
    argv,
    cwd,
    environment,
    limit,
    *,
    stdin=subprocess.DEVNULL,
    check_paths=None,
    quiet=False,
):
    read_end, write_end = os.pipe()
    checksum = sha256()
    size = 0
    launcher = CHILD_ARGV
    if check_paths is not None:
        launcher = (*CHILD_ARGV[:-1], "--project-check")
        environment = {
            **environment,
            "VIBERR_PROJECT_CHECK_PATHS": json.dumps(check_paths),
        }
    with os.fdopen(read_end, "rb") as errors:
        try:
            with subprocess.Popen(
                [*launcher, str(write_end), str(limit), str(cwd), *argv],
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL if quiet else None,
                env=environment,
                pass_fds=(write_end,),
            ) as process:
                os.close(write_end)
                write_end = -1
                assert process.stdout is not None
                while True:
                    if process.poll() is not None:
                        terminate_children()
                    ready, _, _ = select.select([process.stdout], [], [], 0.1)
                    if not ready:
                        continue
                    block = os.read(process.stdout.fileno(), 65536)
                    if not block:
                        break
                    size += len(block)
                    if size > MAX_LOG:
                        process.kill()
                        terminate_children()
                        raise Rejected("Project setup stdout exceeds the log limit.")
                    checksum.update(block)
                    if not quiet:
                        sys.stdout.buffer.write(block)
                        sys.stdout.buffer.flush()
                status = process.wait()
        finally:
            if write_end != -1:
                os.close(write_end)
            terminate_children()
        if errors.read(16):
            print("The requested project executable could not start.", flush=True)
    return status, checksum.hexdigest()


def _stage_helper(root, helper):
    relative = Path(helper["path"])
    current = root
    for part in relative.parts[:-1]:
        current /= part
        try:
            current.mkdir(mode=0o755)
        except FileExistsError:
            pass
        else:
            current.chmod(0o755)
        if not stat.S_ISDIR(current.lstat().st_mode):
            raise Rejected("The project helper path crosses a link or non-directory.")
    with (root / relative).open("xb") as stream:
        stream.write(helper["text"].encode())
        os.fchmod(stream.fileno(), 0o555)


def _seal_tools(tools, limit):
    pending = [tools]
    size = entries = 0
    while pending:
        path = pending.pop()
        info = path.lstat()
        entries += 1
        if entries > MAX_PACKAGE_ENTRIES:
            raise WorkspaceLimit
        if stat.S_ISLNK(info.st_mode):
            if not path.resolve(strict=True).is_relative_to(tools):
                raise Rejected("A project tool link escapes its sealed directory.")
            continue
        if stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                if entries + len(pending) >= MAX_PACKAGE_ENTRIES:
                    raise WorkspaceLimit
                pending.append(child)
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Rejected("A project tool is not a regular unlinked file.")
        else:
            size += info.st_size
            if size > min(limit, MAX_EXPANDED_BYTES):
                raise WorkspaceLimit
        os.chown(path, 0, 0, follow_symlinks=False)
        path.chmod(
            0o555 if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111 else 0o444
        )


def _step(root, step, environment, limit, *, quiet=False):
    rel = "source" if step["cwd"] == "." else f"source/{step['cwd']}"
    info = inspect_path(root, rel)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise Rejected("A required project working directory is missing or unsafe.")
    if helper := step.get("helper"):
        try:
            _stage_helper(root, helper)
        except OSError as error:
            if error.errno == errno.ENOSPC and not os.statvfs(root).f_bavail:
                raise WorkspaceFull from None
            raise
    before = {path: inspect_path(root, path) for path in step["outputs"]}
    if step.get("requests") in before and before[step["requests"]] is not None:
        raise Rejected("A download batch must be produced by this project command.")
    argv = [
        PATH_VARIABLES.sub(lambda match: str(root / match[1].lower()), value)
        for value in step["argv"]
    ]
    argv[0], executable = _executable(argv, root / rel, root)
    status, stdout = _launch(argv, root / rel, environment, limit, quiet=quiet)
    outputs = []
    missing = False
    for path, old in before.items():
        info = inspect_path(root, path)
        if info is None or old is not None and old.st_ctime_ns == info.st_ctime_ns:
            missing = True
            continue
        outputs.append(_file(root, path, limit))
    return {
        "cwd": step["cwd"],
        "argv": step["argv"],
        "executable_sha256": executable,
        "exit_code": status,
        "stdout_sha256": stdout,
        "outputs": outputs,
    }, missing


def _requests(root, path, launch):
    if not path or launch["exit_code"]:
        return None
    expected = next(row for row in launch["outputs"] if row["path"] == path)
    with read_package(root / path) as stream:
        raw = stream.read(MAX_PLAN_BYTES + 1)
    if len(raw) > MAX_PLAN_BYTES or digest(raw) != expected["sha256"]:
        raise Rejected("The observed project download batch is invalid or oversized.")
    downloads = parse_downloads(json.loads(raw))
    if canonical(downloads) != raw:
        raise Rejected("The observed project download batch must be canonical JSON.")
    return (
        {"path": path, "sha256": expected["sha256"], "downloads": downloads}
        if downloads
        else None
    )


def _handoff(root, paths, launches, target):
    files, observations = {}, []
    total = 0
    observed = {row["path"]: row for launch in launches for row in launch["outputs"]}
    for path in paths:
        entry = observed[path]
        total += entry["size"]
        if total > MAX_PLAN_BYTES:
            raise Rejected("Generated project handoff exceeds its byte limit.")
        _file(root, path, entry["size"])
        with read_package(root / path) as stream:
            content = stream.read(entry["size"] + 1)
        verify_handoff(entry, content)
        observations.append(entry)
        files[path] = (0o644, content)
    if files:
        durable(target, pack(files))
    return observations


def _setup(report, root, context_path, limit):
    if os.getuid() != 0:
        raise Rejected("Project setup requires its trusted worker supervisor.")
    # Reap detached task children here before the next setup command.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Cannot adopt offline project descendants.")
    document = _load(context_path, limit=MAX_CONTEXT)
    request = document["request"]
    environment = {
        "PATH": COMMAND_PATH,
        "HOME": str(root / "scratch" / "home"),
        "TMPDIR": str(root / "scratch" / "tmp"),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    launches, handoff = [], []
    pending, failure, reason, status = None, None, "", 0
    resource_limit = None
    try:
        for index, step in enumerate(request["setup"]):
            oom_before, pids_before = limit_events()
            workspace_before = os.statvfs(root).f_bavail
            try:
                launch, missing = _step(
                    root, step, environment, limit, quiet=document["mode"] == "verify"
                )
            except MissingExecutable:
                failure = {"kind": "missing_executable", "step": index}
                print(
                    f"Offline setup command {index + 1} has no executable.", flush=True
                )
                status = 1
                break
            launches.append(launch)
            if launch["exit_code"]:
                oom, pids = limit_events()
                workspace_full = not os.statvfs(root).f_bavail
                reached = [
                    name
                    for name, exhausted in (
                        ("memory_mb", oom > oom_before),
                        ("pids", pids > pids_before),
                        ("workspace_mb", workspace_before > 0 and workspace_full),
                    )
                    if exhausted
                ]
                file_ceiling = launch["exit_code"] == -signal.SIGXFSZ
                if file_ceiling or reached or workspace_full:
                    reason = "Offline project setup exhausted a worker resource limit."
                if len(reached) == 1 and not file_ceiling:
                    resource_limit = reached[0]
                status = 1
                break
            if missing:
                failure = {"kind": "missing_output", "step": index}
                print(
                    f"Offline setup command {index + 1} did not produce its declared output.",
                    flush=True,
                )
                status = 1
                break
            pending = _requests(root, step.get("requests"), launch)
            if pending:
                break
        if not pending and not status:
            _seal_tools(root / "tools", limit)
            if document["mode"] == "setup":
                handoff = _handoff(
                    root, request["handoff"], launches, report.parent / HANDOFF
                )
    except WorkspaceLimit:
        reason = "The installed project tools exceed the bounded workspace size or file count."
        status = 1
    except WorkspaceFull:
        reason = "Offline project setup exhausted its bounded workspace."
        resource_limit = "workspace_mb"
        status = 1
    except (Rejected, ValueError):
        print(
            "An offline setup command or its declared outputs did not meet the project request.",
            flush=True,
        )
        status = 1
    except OSError as error:
        if error.errno in STORAGE_ERRORS:
            reason = "Offline project setup exhausted its bounded workspace."
        else:
            print(
                "An offline setup command could not start or its output was unreadable.",
                flush=True,
            )
        status = 1
    observation = {
        "inputs": document["verified_inputs"],
        "launches": launches,
        "next_downloads": pending,
        "handoff": handoff,
        "wait_reason": reason,
        "failure": failure,
    }
    if document["mode"] == "setup" and resource_limit is not None:
        observation["resource_limit"] = resource_limit
    durable(report, canonical(observation))
    return status


def main():
    if sys.argv[1:] == ["acquire"]:
        return _acquire()
    if len(sys.argv) == 6 and sys.argv[1] == "setup":
        return _setup(*(Path(value) for value in sys.argv[2:5]), int(sys.argv[5]))
    if len(sys.argv) == 6 and sys.argv[1] == "verify":
        from .project_verification import verify

        return verify(*(Path(value) for value in sys.argv[2:5]), int(sys.argv[5]))
    raise Rejected("Unknown registered project setup launcher.")


if __name__ == "__main__":
    sys.exit(main())
