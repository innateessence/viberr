"""Confirm descendant termination before reusing the worker boundary."""

import os
from pathlib import Path
import signal
import time


NATIVE_RENDER_UID = 10004
NATIVE_APP_UID = 10005
JOB_UIDS = (1000, NATIVE_RENDER_UID, NATIVE_APP_UID)


def kill_task_group(leader: int) -> None:
    try:
        os.killpg(leader, signal.SIGKILL)
    except ProcessLookupError:
        pass


def task_pids() -> list[int]:
    children = []
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            status = (path / "status").read_text()
            uid = next(
                line.split()[1]
                for line in status.splitlines()
                if line.startswith("Uid:")
            )
            if int(uid) in JOB_UIDS:
                children.append(int(path.name))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return children


def terminate_children() -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        children = task_pids()
        for child in children:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
        while True:
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    break
            except ChildProcessError:
                break
        if not children:
            return
        time.sleep(0.01)
    raise RuntimeError("Task descendants did not terminate.")
