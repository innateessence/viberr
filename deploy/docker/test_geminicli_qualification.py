import json
import os
from pathlib import Path
import signal
import subprocess
import unittest
from unittest.mock import MagicMock, patch

from deploy.docker import geminicli_qualification as qualification


class OfflineGeminiCLITests(unittest.TestCase):
    version = b"1.6.3"

    def test_clean_login_evidence_leaves_production_unqualified(self):
        commands = {
            ("--version",): qualification.CommandOutput(0, self.version),
            ("login", "--help"): qualification.CommandOutput(
                0, b"Usage: agy login\n--no-browser --status"
            ),
            ("logout", "--help"): qualification.CommandOutput(0, b"Usage: agy logout"),
            ("login", "--status"): qualification.CommandOutput(
                1, qualification.SIGNED_OUT
            ),
            ("models",): qualification.CommandOutput(
                1,
                b"Fetching available models...\nError: Please sign in to view available models"
                + qualification.SIGN_IN_HINT,
            ),
            ("usage", "--json"): qualification.CommandOutput(
                1,
                b"Error: Please sign in to view account usage"
                + qualification.SIGN_IN_HINT,
            ),
            ("logout",): qualification.CommandOutput(0, b"Not currently signed in."),
        }

        def run(args, directory, environment):
            self.assertEqual(list(directory.iterdir()), [])
            self.assertEqual(list(Path(environment["HOME"]).iterdir()), [])
            self.assertNotIn("GEMINI_API_KEY", environment)
            self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", environment)
            self.assertNotIn("HTTPS_PROXY", environment)
            return commands[args]

        with (
            patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "fixture",
                    "DBUS_SESSION_BUS_ADDRESS": "fixture",
                    "HTTPS_PROXY": "fixture",
                },
            ),
            patch.object(qualification, "run", side_effect=run) as cli,
        ):
            report = qualification.qualify(self.version)

        self.assertEqual(cli.call_count, len(commands))
        self.assertTrue(report["offline_checks_passed"])
        self.assertEqual(report["expected_cli_version"], "1.6.3")
        self.assertTrue(report["checks"]["signed_out_models"]["passed"])
        self.assertTrue(report["checks"]["signed_out_usage"]["passed"])
        self.assertFalse(report["production_qualified"])
        self.assertIn("stable_account_identity", report["blocked_checks"])
        self.assertIn("isolated_credential_handoff", report["blocked_checks"])

    def test_status_failure_records_exit_without_output_or_logout(self):
        for exit_code in (0, 1):
            with (
                self.subTest(exit_code=exit_code),
                patch.object(
                    qualification,
                    "run",
                    return_value=qualification.CommandOutput(
                        exit_code, b"Unexpected account: example@example.test"
                    ),
                ) as cli,
            ):
                report = qualification.qualify(self.version)

            self.assertEqual(cli.call_count, 4)
            self.assertEqual(
                report["checks"]["signed_out_status"]["exit_code"], exit_code
            )
            self.assertFalse(report["offline_checks_passed"])
            self.assertNotIn("example@example.test", json.dumps(report))

    def test_different_cli_version_fails_expected_pin(self):
        with patch.object(
            qualification, "run", return_value=qualification.CommandOutput(0, b"1.6.2")
        ):
            report = qualification.qualify(self.version)

        self.assertFalse(report["checks"]["version"]["passed"])

    def test_command_failure_discards_partial_output(self):
        def oversized_command(*args, **kwargs):
            kwargs["stdout"].write(b"x" * (qualification.OUTPUT_LIMIT + 1))
            process = MagicMock()
            process.wait.return_value = 0
            return process

        with patch.object(
            qualification.subprocess, "Popen", side_effect=oversized_command
        ):
            result = qualification.run(("--version",), Path("/tmp"), {})

        self.assertEqual(result, qualification.CommandOutput(0, error="output_limit"))

    def test_timeout_kills_cli_process_group(self):
        with (
            patch.object(qualification.subprocess, "Popen") as popen,
            patch.object(qualification.os, "killpg") as killpg,
        ):
            popen.return_value.pid = 1234
            popen.return_value.wait.side_effect = subprocess.TimeoutExpired("agy", 15)
            result = qualification.run(("--version",), Path("/tmp"), {})

        self.assertEqual(result, qualification.CommandOutput(None, error="timed_out"))
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        killpg.assert_called_once_with(1234, signal.SIGKILL)

    def test_network_interface_refuses_to_start_cli(self):
        with (
            patch.object(qualification.os, "geteuid", return_value=1000),
            patch.object(
                qualification.socket,
                "if_nameindex",
                return_value=[(1, "lo"), (2, "eth0")],
            ),
            patch.object(qualification, "qualify") as invoke,
            patch("builtins.print"),
        ):
            self.assertEqual(qualification.main(), 2)

        invoke.assert_not_called()
