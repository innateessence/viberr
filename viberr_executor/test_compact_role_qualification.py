import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from .artifacts import unpack
from .compact_role_qualification import PROBE
from .contracts import canonical
from .native_task import main
from .private_review_qualification import check_opencode, triage_fixture_source
from .private_review_task import ROLE, TRIAGE_PROMPT


class CurrentPermissionProbeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "probe.txt"
        self.source.write_bytes(b"candidate input\n")
        self.private = self.root / "private"
        self.private.write_bytes(b"protected")
        self.private.chmod(0)

    def probe(self, role):
        context = self.root / "context.json"
        context.write_text(json.dumps({"private_path": str(self.private)}))
        # Exercise permission checks without the qualification-only descendant launch.
        script = PROBE.partition("subprocess.Popen(")[0]
        script = script.replace("/work/probe.txt", str(self.source))
        script = script.replace("/work/new-file", str(self.root / "new-file"))
        script = script.replace("1000", str(os.getuid()))
        return subprocess.run(
            [sys.executable, "-I", "-c", script],
            env={"VIBERR_CONTEXT": str(context), "VIBERR_FACTORY_ROLE": role},
            capture_output=True,
            timeout=5,
        )

    def test_build_probe_observes_writable_source_and_denied_private_file(self):
        result = self.probe("build")
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_task_owned_read_only_source_cannot_qualify_an_immutable_role(self):
        self.source.chmod(0o444)
        result = self.probe("reviewer-code")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"AssertionError", result.stderr)

    def test_missing_private_sentinel_cannot_be_reported_as_denied_access(self):
        self.private.unlink()
        result = self.probe("build")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"FileNotFoundError", result.stderr)

    def test_private_opencode_probe_requires_effective_tool_disables(self):
        config = {"permission": {"*": "deny"}, "plugin": [], "mcp": {}}
        args = ["opencode", "run", "--pure"]
        target = "viberr_executor.private_review_qualification.inspect"
        with patch(target, return_value=json.dumps(config)):
            with self.assertRaises(AssertionError):
                check_opencode(args, self.root)
        with patch(target, return_value=json.dumps({**config, "tools": {"*": False}})):
            check_opencode(args, self.root)

    def test_native_triage_launch_disables_tools_and_sends_only_inert_issue_input(self):
        archive = triage_fixture_source()
        (self.root / "source.tar").write_bytes(archive)
        context = self.root / "context.json"
        context.write_bytes(
            canonical(
                {
                    "adapter": "claude",
                    "factory_role": ROLE,
                    "model": "fixture-model",
                    "private_triage": True,
                    "prompt": TRIAGE_PROMPT,
                }
            )
        )
        credentials = self.root / "backend.json"
        login = {
            "claudeAiOauth": {
                "accessToken": "fixture-access",
                "refreshToken": "fixture-refresh",
            }
        }
        credentials.write_bytes(
            canonical(
                {"provider": "claude", "files": {".claude/.credentials.json": login}}
            )
        )
        home = self.root / "task-home"
        home.mkdir()
        environment = {
            "HOME": str(home),
            "VIBERR_BACKEND_SECRET_FILE": str(credentials),
            "VIBERR_CONTEXT": str(context),
            "VIBERR_FACTORY_ROLE": ROLE,
        }
        process = Mock()
        process.wait.return_value = 0
        with (
            patch.dict(os.environ, environment, clear=True),
            patch(
                "viberr_executor.native_task.subprocess.Popen", return_value=process
            ) as launch,
        ):
            self.assertEqual(main(), 0)

        [argv] = launch.call_args.args
        cwd = home / "private-triage"
        launch.assert_called_once_with(argv, stdin=subprocess.PIPE, cwd=cwd)
        self.assertEqual(list(cwd.iterdir()), [])
        self.assertEqual(argv[0], "/usr/local/bin/claude")
        for flag, value in {
            "--tools": "",
            "--agents": "{}",
            "--permission-mode": "dontAsk",
            "--mcp-config": '{"mcpServers":{}}',
            "--model": "fixture-model",
        }.items():
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertNotIn("--allowedTools", argv)
        self.assertNotIn("$(echo inert)", " ".join(argv))
        self.assertEqual(
            json.loads((home / ".claude/.credentials.json").read_bytes()), login
        )
        issue = unpack(archive)["triage.json"][1]
        process.stdin.write.assert_called_once_with(
            TRIAGE_PROMPT.encode() + b"\n\n" + issue
        )
        process.stdin.close.assert_called_once_with()
