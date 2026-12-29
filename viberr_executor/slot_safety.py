"""Observe actual slot ceilings rather than accepting job claims."""

import hashlib
import os
from pathlib import Path
import threading

from .worker_resources import MIB, ceilings_match


CGROUP = Path("/sys/fs/cgroup")
CODE_DIRECTORY = Path(__file__).parent
MOUNT_TABLE = Path("/proc/self/mountinfo")


def resource_ceilings(limits):
    resources = {
        name.replace(".", "_"): (CGROUP / name).read_text().strip()
        for name in ("memory.max", "memory.swap.max", "pids.max")
    }
    quota, period = (CGROUP / "cpu.max").read_text().split()
    if (
        not ceilings_match(resources, limits)
        or quota == "max"
        or int(quota) != int(period) * limits.cpu
    ):
        raise RuntimeError(
            "Compose resource ceilings differ from the registered worker slot."
        )
    return resources


def source_digest():
    code = hashlib.sha256()
    for path in sorted(CODE_DIRECTORY.glob("*.py")):
        if not path.name.startswith("test_"):
            code.update(path.name.encode() + b"\0" + path.read_bytes())
    return code.hexdigest()


def readonly_identity(path):
    if not os.statvfs(path).f_flag & os.ST_RDONLY:
        raise RuntimeError(
            "Trusted worker image files must reside on read-only mounts."
        )
    info = path.stat()
    return (
        str(path),
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


class ImageFacts:
    """Reuse installed image facts while the same read-only mount identities hold."""

    def __init__(self):
        self.lock = threading.Lock()
        self.identity = None
        self.source = ""
        self.postgres = None

    @staticmethod
    def mount_identity(database):
        postgres = None
        if database is not None:
            postgres = (
                database.expected_major,
                readonly_identity(database.binary_directory / "postgres"),
            )
        return MOUNT_TABLE.read_bytes(), readonly_identity(CODE_DIRECTORY), postgres

    def get(self, database):
        with self.lock:
            identity = self.mount_identity(database)
            if self.identity is None:
                source = source_digest()
                postgres = database.provenance() if database is not None else None
                if identity != self.mount_identity(database):
                    raise RuntimeError(
                        "Trusted worker image mount or identity changed."
                    )
                self.identity, self.source, self.postgres = identity, source, postgres
            elif identity != self.identity:
                raise RuntimeError("Trusted worker image mount or identity changed.")
            return self.source, (
                self.postgres.copy() if self.postgres is not None else None
            )


def binding(runtime, *, image_facts=None):
    limits = next(iter(runtime.profiles.values())).limits
    resources = resource_ceilings(limits)
    filesystem = os.statvfs(runtime.work)
    if (
        filesystem.f_blocks * filesystem.f_frsize != limits.workspace_mb * MIB
        or runtime.work.stat().st_dev != runtime.scratch.stat().st_dev
    ):
        raise RuntimeError("Workspace tmpfs capacity differs from the registered slot.")
    if not os.statvfs("/").f_flag & os.ST_RDONLY:
        raise RuntimeError("Worker image root must be read-only.")
    if Path("/var/run/docker.sock").exists() or any(
        name.startswith("DOCKER_") for name in os.environ
    ):
        raise RuntimeError("Workers must not receive engine access.")
    if image_facts is None:
        source, postgres = source_digest(), None
    else:
        database = runtime.database
        if database is not None and not hasattr(database, "provenance"):
            database = None
        source, postgres = image_facts.get(database)
    value = {
        "protocol_version": 2,
        "runtime": "compose-slot-v2",
        "instance_id": runtime.instance,
        "worker_boot": runtime.boot,
        "source_digest": source,
        "profiles": {
            name: profile.digest for name, profile in runtime.profiles.items()
        },
        "limits": limits.__dict__,
        "resources": resources,
    }
    if postgres is not None:
        value["local_database"] = postgres
    return value
