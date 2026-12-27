"""Observe actual slot ceilings rather than accepting job claims."""

import hashlib
import os
from pathlib import Path

from .worker_resources import MIB, ceilings_match


CGROUP = Path("/sys/fs/cgroup")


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


def binding(runtime):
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
    code = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        if not path.name.startswith("test_"):
            code.update(path.name.encode() + b"\0" + path.read_bytes())
    return {
        "protocol_version": 2,
        "runtime": "compose-slot-v2",
        "instance_id": runtime.instance,
        "worker_boot": runtime.boot,
        "source_digest": code.hexdigest(),
        "profiles": {
            name: profile.digest for name, profile in runtime.profiles.items()
        },
        "limits": limits.__dict__,
        "resources": resources,
    }
