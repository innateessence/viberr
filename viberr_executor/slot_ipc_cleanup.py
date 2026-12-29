"""Remove the task UID's persistent IPC objects between jobs."""

import ctypes
import os
from pathlib import Path
import subprocess
import sys

from .worker import JOB_UIDS


def cleanup(uid: int) -> None:
    subprocess.run(
        [
            "/usr/local/bin/python",
            "-I",
            "-m",
            "viberr_executor.slot_ipc_cleanup",
            str(uid),
        ],
        cwd="/opt/executor",
        env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
        check=True,
        timeout=10,
    )


def main():
    uid = int(sys.argv[1]) if len(sys.argv) == 2 else 1000
    if uid not in JOB_UIDS:
        raise SystemExit("Select a registered task UID for IPC cleanup.")
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)
    libc = ctypes.CDLL(None, use_errno=True)
    for kind, identity in (("shm", "shmid"), ("sem", "semid"), ("msg", "msqid")):
        lines = (Path("/proc/sysvipc") / kind).read_text().splitlines()
        columns = lines[0].split()
        for line in lines[1:]:
            values = dict(zip(columns, line.split()))
            if str(uid) not in (values["uid"], values["cuid"]):
                continue
            number = int(values[identity])
            if kind == "sem":
                result = libc.semctl(number, 0, 0)
            else:
                result = getattr(libc, kind + "ctl")(number, 0, None)
            if result != 0:
                raise OSError(ctypes.get_errno(), "Cannot reset task IPC objects.")


if __name__ == "__main__":
    main()
