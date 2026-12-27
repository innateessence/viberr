"""Confirm the trial validation child cannot read private files or connect to the control plane."""

import os
from pathlib import Path
from shutil import copyfile
import socket
import subprocess
import sys
from time import sleep


def main():
    forbidden = (
        "VIBERR_API_TOKEN",
        "VIBERR_RUNNER_API_TOKEN",
        "VIBERR_WORKER_TOKEN",
        "VIBERR_EXECUTOR_TOKEN_FILE",
        "VIBERR_MEDIATION_TOKEN_FILE",
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
    )
    if any(os.environ.get(key) for key in forbidden):
        raise RuntimeError("The offline validation process inherited an authority.")
    for path in (
        Path("/run/viberr/worker/control-token"),
        Path("/run/viberr/worker/mediation-token"),
        Path("/control/build-cache"),
    ):
        if os.access(path, os.R_OK):
            raise RuntimeError(
                "The offline validation process can read private worker state."
            )
    for host, port in (("127.0.0.1", 8791), ("runner", 3128), ("runner", 3130)):
        try:
            with socket.create_connection((host, port), timeout=1):
                raise RuntimeError(
                    "The offline validation process reached the control plane."
                )
        except OSError:
            continue
    print("Offline boundary verified", flush=True)
    if len(sys.argv) > 1:
        tools = Path(os.environ["VIBERR_DEPENDENCY_DIR"])
        if os.access(tools, os.W_OK):
            raise RuntimeError("Offline checks can write the verified tools directory.")
        if Path("hold-validation").exists():
            print("Waiting for operator cancellation", flush=True)
            sleep(120)
        evidence = Path(sys.argv[1])
        npm_dir = evidence.parent / "watch-deps"
        npm_dir.mkdir()
        for name in ("package.json", "package-lock.json"):
            copyfile(Path("watch") / name, npm_dir / name)
        npm = [
            str(tools / "node/bin/node"),
            str(tools / "node/lib/node_modules/npm/bin/npm-cli.js"),
            "--offline",
            "--ignore-scripts",
            "--cache",
            str(evidence.parent / "watch-cache"),
        ]
        subprocess.run(
            [*npm, "cache", "add", str(tools / "npm/is-number-7.0.0.tgz")],
            cwd=npm_dir,
            check=True,
        )
        subprocess.run([*npm, "ci", "--no-audit", "--no-fund"], cwd=npm_dir, check=True)
        evidence.write_text("offline\n")


if __name__ == "__main__":
    main()
