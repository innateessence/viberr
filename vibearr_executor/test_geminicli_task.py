import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from vibearr_runner.native_codex import AUTH_PROMPT, auth_source

from .contracts import Rejected
from .geminicli_task import PROXY_KEYS, UNAVAILABLE, invocation
from .native_task import command, main
from .private_review_qualification import probe_source
from .private_review_task import ANALYSIS_PROMPT, REVIEW_PROMPT, ROLE, private_stdin


class GeminiCLITaskTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "slot-home"
        self.home.mkdir()
        self.source = self.root / "source.tar"
        self.source.write_bytes(auth_source())
        self.context = {
            "schema_version": 1,
            "adapter": "geminicli",
            "model": "gemini-4-hydrogen-medium",
            "prompt": AUTH_PROMPT,
            "auth_kind": "login",
            "account_digest": "a" * 64,
            "credential_id": 42,
        }
        self.proxy = "http://grant:" + "a" * 64 + "@172.21.0.2:3128"
        self.environment = dict.fromkeys(PROXY_KEYS, self.proxy)

    def test_review_keeps_canonical_source_in_one_stdin_event(self):
        self.context.update(
            prompt=REVIEW_PROMPT, factory_role=ROLE, private_review=True
        )
        self.environment.update(VIBEARR_FACTORY_ROLE=ROLE)
        self.source.write_bytes(probe_source())

        argv, event, cwd, _ = invocation(
            self.home, self.context, self.source, self.environment
        )

        expected = private_stdin(self.source, "review").decode()
        self.assertEqual(event.count(b"\n"), 1)
        self.assertTrue(event.endswith(b"\n"))
        self.assertEqual(
            json.loads(event), {"event": "user", "message": {"content": expected}}
        )
        self.assertNotIn("$(echo inert)", " ".join(argv))
        self.assertEqual(list(cwd.iterdir()), [])

    def test_auth_probe_uses_pinned_flags_and_fresh_process_environment(self):
        overrides = {
            "GEMINI_API_KEY": "alternate-api-key",
            "GOOGLE_APPLICATION_CREDENTIALS": "/secrets/cloud",
            "GOOGLE_CLOUD_PROJECT": "billing-override",
            "ANTIGRAVITY_API_ENDPOINT": "https://endpoint.example",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "false",
            "HOME": "/outside",
            "NO_PROXY": "*",
            "PATH": "/outside",
            "XDG_CONFIG_HOME": "/outside",
        }
        self.environment.update(overrides)
        (self.home / ".gemini").mkdir()
        (self.home / ".gemini/hooks.json").write_text("inherited hook fixture")

        argv, event, cwd, environment = invocation(
            self.home, self.context, self.source, self.environment
        )

        self.assertEqual(
            json.loads(event), {"event": "user", "message": {"content": AUTH_PROMPT}}
        )
        self.assertEqual(argv[0], "/usr/local/bin/agy")
        self.assertIn("--no-server", argv)
        self.assertIn("--remote-agent=false", argv)
        self.assertIn("--remote-control=false", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertNotIn("--print", argv)
        for option, expected in {
            "--input-format": "stream-json",
            "--output-format": "stream-json",
            "--print-timeout": "2m",
            "--model": self.context["model"],
        }.items():
            self.assertEqual(argv[argv.index(option) + 1], expected)
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings["agentMode"], "")
        self.assertFalse(settings["useG1Credits"])
        self.assertEqual(settings["modelProvider"], "")
        self.assertFalse(settings.keys() & {"gcp", "customModelsConfig"})
        self.assertEqual(settings["toolPermission"], "strict")
        self.assertEqual(settings["permissions"]["allow"], [])
        self.assertEqual(
            settings["permissions"]["deny"],
            [
                "command(*)",
                "read_file(*)",
                "write_file(*)",
                "read_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ],
        )
        child_home = Path(environment["HOME"])
        self.assertEqual(child_home.parent, cwd.parent)
        self.assertNotEqual(child_home, cwd)
        self.assertFalse((child_home / ".gemini").exists())
        self.assertEqual(environment["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
        self.assertEqual({environment[key] for key in PROXY_KEYS}, {self.proxy})
        for name, value in overrides.items():
            self.assertNotEqual(environment.get(name), value)
        with self.assertRaises(FileExistsError):
            invocation(self.home, self.context, self.source, self.environment)

    def test_rejects_unsupported_model_auth_and_roles_before_preparing_home(self):
        for changes in (
            {"model": "gemini-pro-orchestrator"},
            {"model": "--remote-agent"},
            {"auth_kind": "api_key"},
            {"auth_kind": "gcp"},
            {"prompt": "arbitrary task"},
            {"prompt": ANALYSIS_PROMPT, "private_analysis": True, "factory_role": ROLE},
            {"factory_role": "decision"},
            {"prompt": REVIEW_PROMPT, "private_review": True, "factory_role": ROLE},
            {"browser_capture": {}},
            {"endpoint": "https://endpoint.example"},
        ):
            with self.subTest(changes=changes), self.assertRaises(Rejected):
                invocation(
                    self.home, self.context | changes, self.source, self.environment
                )
        with self.assertRaises(Rejected):
            invocation(
                self.home,
                self.context,
                self.source,
                self.environment | {"VIBEARR_FACTORY_ROLE": "build"},
            )
        self.assertEqual(list(self.home.iterdir()), [])

    def test_rejects_proxy_mismatch_and_altered_probe_source(self):
        for proxy in (
            "",
            self.proxy.replace("172.21.0.2", "8.8.8.8"),
            self.proxy.replace("3128", "80"),
        ):
            with self.subTest(proxy=proxy), self.assertRaises(Rejected):
                invocation(
                    self.home,
                    self.context,
                    self.source,
                    dict.fromkeys(PROXY_KEYS, proxy),
                )
        with self.assertRaises(Rejected):
            invocation(
                self.home,
                self.context,
                self.source,
                self.environment | {"http_proxy": ""},
            )
        self.source.write_bytes(auth_source() + b"unexpected trailing bytes")
        with self.assertRaisesRegex(Rejected, "probe source differs"):
            invocation(self.home, self.context, self.source, self.environment)

    def test_native_entrypoint_blocks_before_accessing_login_or_starting_cli(self):
        context = self.root / "context"
        context.write_text(json.dumps(self.context))
        with (
            patch.dict(os.environ, {"VIBEARR_CONTEXT": str(context)}, clear=True),
            patch("vibearr_executor.native_task.install_login") as install_login,
            patch("vibearr_executor.native_task.subprocess.Popen") as popen,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            self.assertEqual(main(), 1)
            self.assertEqual(json.loads(stderr.getvalue())["error"], UNAVAILABLE)
            install_login.assert_not_called()
            popen.assert_not_called()
        with self.assertRaisesRegex(
            ValueError, "GeminiCLI requires a qualified worker"
        ):
            command("geminicli", self.context["model"], self.home)
