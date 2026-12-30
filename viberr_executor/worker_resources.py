"""Operator-owned ceilings for the dedicated worker container."""

import os
from pathlib import Path
import re
import time

from .contracts import Limits

MEMORY_SETTING = "VIBERR_WORKER_MEMORY_LIMIT"
MIB = 1024**2
CGROUP_MEMORY_CURRENT = Path("/sys/fs/cgroup/memory.current")
LIMIT_EVENTS = (
    (Path("/sys/fs/cgroup/memory.events"), "oom"),
    (Path("/sys/fs/cgroup/pids.events"), "max"),
)


def limit_events() -> tuple[int, ...]:
    counts = []
    for path, name in LIMIT_EVENTS:
        try:
            counts.append(
                int(dict(line.split() for line in path.read_text().splitlines())[name])
            )
        except (OSError, ValueError, KeyError):
            counts.append(0)
    return tuple(counts)


def memory_bytes(value: str) -> int:
    size = re.fullmatch(r"([0-9]{1,12})([kmg]?)(?:b)?", value, re.IGNORECASE)
    if size is not None:
        unit = {"": 1, "k": 1024, "m": MIB, "g": 1024**3}[size[2].lower()]
        capacity = int(size[1]) * unit
        if 2176 * MIB <= capacity <= 262144 * MIB and capacity % MIB == 0:
            return capacity
    raise ValueError(
        f"{MEMORY_SETTING} must be a finite whole MiB size between 2176m and 256g."
    )


def worker_limits() -> Limits:
    memory_mb = memory_bytes(os.environ.get(MEMORY_SETTING, "8g")) // MIB
    return Limits(cpu=2, memory_mb=memory_mb, pids=128, workspace_mb=2048)


def ceilings_match(resources: object, limits: Limits) -> bool:
    return (
        isinstance(resources, dict)
        and resources.get("memory_max") == str(limits.memory_mb * MIB)
        and resources.get("memory_swap_max") == "0"
        and resources.get("pids_max") == str(limits.pids)
    )


class BuildResourceSamples:
    """Sample live cgroup memory and workspace occupancy during one build phase."""

    def __init__(self, workspace):
        self.workspace = workspace
        self.next_sample = 0.0
        self.count = 0
        self.memory = 0
        self.workspace_bytes = 0

    def observe(self, *, force=False):
        now = time.monotonic()
        if not force and now < self.next_sample:
            return
        self.next_sample = now + 0.25
        try:
            memory = int(CGROUP_MEMORY_CURRENT.read_text())
            workspace = os.statvfs(self.workspace)
        except (OSError, ValueError):
            return
        used = (workspace.f_blocks - workspace.f_bfree) * workspace.f_frsize
        self.count += 1
        self.memory = max(self.memory, memory)
        self.workspace_bytes = max(self.workspace_bytes, used)

    def data(self):
        return {
            "samples": self.count,
            "cgroup_memory_sampled_peak_bytes": self.memory,
            "workspace_sampled_peak_bytes": self.workspace_bytes,
        }
