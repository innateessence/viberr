"""Identify the Linux process and file description holding a managed login lease."""

import os
from pathlib import Path
import select


def process_start(pid):
    status = (Path("/proc") / str(pid) / "stat").read_text()
    return int(status.rpartition(")")[2].split()[19])


def lease_owner(stream):
    pid = os.getpid()
    return {"pid": pid, "descriptor": stream.fileno(), "started": process_start(pid)}


class LoginLease:
    def __init__(self, path, *, stream=None, owner=None):
        self.stream = stream
        self.pidfd = None
        if stream is not None and owner is None:
            owner = lease_owner(stream)
        elif stream is not None:
            raise ValueError("Select only one managed login lease owner.")
        if not isinstance(owner, dict) or set(owner) != {
            "pid",
            "descriptor",
            "started",
        }:
            raise ValueError("Select the managed login lease owner.")
        self.pid, self.descriptor, self.started = (
            owner["pid"],
            owner["descriptor"],
            owner["started"],
        )
        if (
            type(self.pid) is not int
            or not 0 < self.pid < 2**31
            or type(self.descriptor) is not int
            or not 0 <= self.descriptor < 2**31
            or type(self.started) is not int
            or self.started < 0
        ):
            raise ValueError("Invalid managed login lease owner.")
        details = path.stat()
        self.inode = f"{os.major(details.st_dev):02x}:{os.minor(details.st_dev):02x}:{details.st_ino}"
        self.poll = select.poll()
        self.pidfd = os.pidfd_open(self.pid)
        self.poll.register(self.pidfd, select.POLLIN)

    def live(self):
        if self.stream is not None and self.stream.closed:
            return False
        if self.pidfd is None or self.poll.poll(0):
            return False
        try:
            if process_start(self.pid) != self.started:
                return False
            descriptor = Path("/proc") / str(self.pid) / "fdinfo" / str(self.descriptor)
            with descriptor.open() as opened:
                locks = opened.read(4096).splitlines()
            owner = ["FLOCK", "ADVISORY", "WRITE", str(self.pid), self.inode]
            return any(
                line.split()[2:7] == owner for line in locks if line.startswith("lock:")
            ) and not self.poll.poll(0)
        except (OSError, ValueError, IndexError):
            return False

    def close(self):
        if self.pidfd is not None:
            self.poll.unregister(self.pidfd)
            os.close(self.pidfd)
            self.pidfd = None
