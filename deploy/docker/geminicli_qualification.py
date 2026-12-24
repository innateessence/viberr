"""Report the signed-out GeminiCLI behavior of the bundled Antigravity CLI."""

from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile


AGY = "/usr/local/bin/agy"
PINNED_VERSION = Path("/opt/geminicli-version")
OUTPUT_LIMIT = 8192
SIGNED_OUT = b"Error: not signed in; run 'agy login' to sign in"
SIGN_IN_HINT = b". Launch the CLI without arguments to sign in."
BLOCKED_CHECKS = (
    "stable_account_identity",
    "isolated_credential_handoff",
    "signed_in_restart_renewal_and_logout",
)


@dataclass(frozen=True)
class CommandOutput:
    exit_code: int | None
    output: bytes = b""
    error: str | None = None

    def check(self, expected: int, recognized: bool) -> dict:
        return {
            "exit_code": self.exit_code,
            "error": self.error,
            "passed": self.error is None and self.exit_code == expected and recognized,
        }


def run(
    args: tuple[str, ...], directory: Path, environment: dict[str, str]
) -> CommandOutput:
    with TemporaryFile(dir=directory) as output:
        try:
            process = subprocess.Popen(
                [AGY, *args],
                cwd=directory,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError:
            return CommandOutput(None, error="could_not_start")
        with process:
            try:
                exit_code = process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                return CommandOutput(None, error="timed_out")
        output.seek(0)
        content = output.read(OUTPUT_LIMIT + 1)
        if len(content) > OUTPUT_LIMIT:
            return CommandOutput(exit_code, error="output_limit")
        return CommandOutput(exit_code, content.strip())


def qualify(expected_version: bytes) -> dict:
    with TemporaryDirectory(prefix="geminicli-qualification-", dir="/tmp") as scratch:
        root = Path(scratch)
        directory = root / "work"
        directory.mkdir(mode=0o700)
        environment = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }
        for variable in (
            "HOME",
            "TMPDIR",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_RUNTIME_DIR",
            "XDG_STATE_HOME",
        ):
            path = root / variable.lower()
            path.mkdir(mode=0o700)
            environment[variable] = str(path)

        version = run(("--version",), directory, environment)
        login_help = run(("login", "--help"), directory, environment)
        logout_help = run(("logout", "--help"), directory, environment)
        status = run(("login", "--status"), directory, environment)
        checks = {
            "version": version.check(0, version.output == expected_version),
            "login_help": login_help.check(
                0,
                b"Usage: agy login" in login_help.output
                and {b"--no-browser", b"--status"}.issubset(login_help.output.split()),
            ),
            "logout_help": logout_help.check(
                0, b"Usage: agy logout" in logout_help.output
            ),
            "signed_out_status": status.check(1, status.output == SIGNED_OUT),
        }
        if checks["signed_out_status"]["passed"]:
            models = run(("models",), directory, environment)
            usage = run(("usage", "--json"), directory, environment)
            logout = run(("logout",), directory, environment)
            checks.update(
                signed_out_models=models.check(
                    1,
                    models.output
                    == b"Fetching available models...\nError: Please sign in to view available models"
                    + SIGN_IN_HINT,
                ),
                signed_out_usage=usage.check(
                    1,
                    usage.output
                    == b"Error: Please sign in to view account usage" + SIGN_IN_HINT,
                ),
                signed_out_logout=logout.check(
                    0, logout.output == b"Not currently signed in."
                ),
            )

    return {
        "kind": "geminicli-offline-login",
        "expected_cli_version": expected_version.decode("ascii"),
        "checks": checks,
        "offline_checks_passed": all(check["passed"] for check in checks.values()),
        "blocked_checks": BLOCKED_CHECKS,
        "production_qualified": False,
    }


def main() -> int:
    if os.geteuid() == 0 or {name for _, name in socket.if_nameindex()} != {"lo"}:
        print("Run this check as an unprivileged user in Docker with --network none.")
        return 2
    try:
        expected_version = PINNED_VERSION.read_bytes().strip()
    except OSError:
        print("GeminiCLI qualification image is missing its version pin.")
        return 2
    if not re.fullmatch(rb"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}", expected_version):
        print("GeminiCLI qualification image contains an invalid version pin.")
        return 2
    report = qualify(expected_version)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["offline_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
