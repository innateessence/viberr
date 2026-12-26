"""Resolve the three cumulative Python 3.12 dependency sets with pip."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


GROUPS = (
    "requirements",
    "viberr_executor/validation-requirements",
    "requirements-dev",
)


def resolve(arguments: list[str]) -> dict[str, str]:
    report = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--dry-run",
            "--ignore-installed",
            "--only-binary=:all:",
            "--quiet",
            "--report",
            "-",
            *arguments,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if report.returncode:
        raise SystemExit(report.stderr)
    return {
        re.sub(r"[-_.]+", "-", entry["metadata"]["name"]).lower(): entry["metadata"][
            "version"
        ]
        for entry in json.loads(report.stdout)["install"]
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--check", type=Path, metavar="WHEELHOUSE")
    args = parser.parse_args()
    options = []
    if args.check:
        options = ["--no-index", "--find-links", str(args.check)]
    previous: dict[str, str] = {}
    for group in GROUPS:
        manifest, lock = Path(f"{group}.in"), Path(f"{group}.txt")
        options.extend(("-r", str(manifest)))
        pinned = ["--constraint", str(lock)] if args.check else []
        current = resolve(options + pinned)
        generated = "".join(
            f"{name}=={current[name]}\n" for name in sorted(current.keys() - previous)
        )
        if args.check:
            if lock.read_text() != generated:
                raise SystemExit(f"Dependency pins drifted from {manifest}: {lock}")
            options.extend(("--constraint", str(lock)))
        else:
            target = args.output / lock
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(generated)
            options.extend(("--constraint", str(target)))
        previous = current


if __name__ == "__main__":
    main()
