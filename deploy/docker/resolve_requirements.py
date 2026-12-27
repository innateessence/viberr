"""Resolve each Python 3.12 dependency set under the preceding locks."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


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


def lock_pins(content: str) -> list[str]:
    # pip-compile puts setuptools in a separate, commented section.
    return sorted(
        line for line in content.splitlines() if line and not line.startswith("#")
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--check", type=Path, metavar="WHEELHOUSE")
    args = parser.parse_args()
    # Resolve relative -c references against freshly generated locks, never stale checkout files.
    with TemporaryDirectory() as directory:
        for group in GROUPS:
            manifest, lock = Path(f"{group}.in"), Path(f"{group}.txt")
            source = Path(directory) / manifest
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(manifest.read_bytes())
            options = ["-r", str(source)]
            if args.check:
                options.extend(
                    ["--no-index", "--find-links", str(args.check), "-c", str(lock)]
                )
            current = resolve(options)
            generated = "".join(
                f"{name}=={current[name]}\n" for name in sorted(current)
            )
            (Path(directory) / lock).write_text(generated)
            if args.check:
                if lock_pins(lock.read_text()) != lock_pins(generated):
                    raise SystemExit(f"Dependency pins drifted from {manifest}: {lock}")
            else:
                target = args.output / lock
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(generated)


if __name__ == "__main__":
    main()
