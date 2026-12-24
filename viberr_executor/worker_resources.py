"""Operator-owned ceilings for the dedicated worker container."""

import os
import re

from .contracts import Limits


MEMORY_SETTING = "VIBERR_WORKER_MEMORY_LIMIT"
MIB = 1024**2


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
