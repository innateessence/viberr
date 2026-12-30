"""Measure the independent trial containers without starting a Viberr installation."""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

MIB = 1024**2
BLOCK = 128 * 1024
WORKSPACE = Path("/workspace")
CGROUP = Path("/sys/fs/cgroup")
LIMITS = {
    "runner_memory_bytes": 512 * MIB,
    "worker_memory_bytes": 8192 * MIB,
    "workspace_bytes": 2048 * MIB,
    "package_bytes": 384 * MIB,
    "downloaded_bytes": 768 * MIB,
    "expanded_bytes": 1200 * MIB,
    "package_count": 512,
    "cache_bytes": 2048 * MIB,
}


def memory_value(name: str) -> int | None:
    value = (CGROUP / name).read_text().strip()
    return None if value == "max" else int(value)


class Measurements:
    def __init__(self, path: Path):
        self.path = path
        self.started = time.monotonic()
        self.scratch = 0
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.sample)
        self.thread.start()

    def sample(self) -> None:
        while True:
            stats = os.statvfs(self.path)
            used = (stats.f_blocks - stats.f_bfree) * stats.f_frsize
            self.scratch = max(self.scratch, used)
            if self.done.wait(0.05):
                break

    def report(self) -> dict[str, object]:
        self.done.set()
        self.thread.join()
        stats = os.statvfs(self.path)
        used = (stats.f_blocks - stats.f_bfree) * stats.f_frsize
        return {
            "elapsed_seconds": round(time.monotonic() - self.started, 3),
            "memory_peak_bytes": memory_value("memory.peak"),
            "memory_limit_bytes": memory_value("memory.max"),
            "memory_events": {
                key: int(value)
                for line in (CGROUP / "memory.events").read_text().splitlines()
                for key, value in [line.split()]
            },
            "scratch_peak_bytes": max(self.scratch, used),
            "scratch_limit_bytes": stats.f_blocks * stats.f_frsize,
        }


def command(
    args: list[str], cwd: Path, env: dict[str, str], timeout: int = 120
) -> None:
    try:
        subprocess.run(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
            check=True,
            timeout=timeout,
        )
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            f"{' '.join(args[:3])} exited with status {exc.returncode}"
        ) from exc


def main() -> int:
    from . import android_probe, zepp

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("zepp-fetch", "zepp-build", "android", "zepp-renderer")
    )
    parser.add_argument("fixture", type=Path)
    args = parser.parse_args()
    measurements = Measurements(WORKSPACE)
    out: dict[str, object] = {
        "phase": args.phase,
        "plan_limits": LIMITS,
        "status": "measured",
    }
    exit_code = 0
    try:
        if args.phase == "zepp-fetch":
            zepp.fetch(args.fixture, WORKSPACE, out)
        elif args.phase == "zepp-build":
            zepp.build(args.fixture, WORKSPACE, out)
        elif args.phase == "android":
            android_probe.probe(out)
        else:
            zepp.renderer(WORKSPACE, out)
    except (
        OSError,
        ValueError,
        KeyError,
        ParseError,
        BadZipFile,
        subprocess.SubprocessError,
    ) as exc:
        out["status"] = "failed"
        out["observed_error"] = str(exc)
        exit_code = 1
    finally:
        out.update(measurements.report())
        print(
            json.dumps(out, indent=2),
            file=sys.stderr if args.phase == "zepp-fetch" else sys.stdout,
        )
    if args.phase == "zepp-fetch" and exit_code == 0:
        subprocess.run(
            ["tar", "-C", str(WORKSPACE), "-cf", "-", "cache"], check=True, timeout=30
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
