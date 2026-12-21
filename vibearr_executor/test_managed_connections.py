import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from .managed_login import (
    DuplicateAccount,
    account_fingerprint,
    collect,
    install_login,
    login_record,
    main,
    mark_login_disconnected,
    read_login,
    remove_login,
    save_login,
    validate,
)
from .native_task import command
from .ollama_relay import external_endpoint
from .test_browser_login import CODEX_TEST_ID


class ExternalOllamaTests(unittest.TestCase):
    def test_explicit_external_dns_endpoint_is_supported(self):
        self.assertEqual(
            external_endpoint("https://ollama.example:11434/api"),
            "https://ollama.example:11434",
        )

    def test_explicit_private_endpoint_is_supported(self):
        self.assertEqual(
            external_endpoint("http://192.168.1.20:11434"), "http://192.168.1.20:11434"
        )

    def test_internal_and_metadata_endpoints_are_rejected(self):
        for endpoint in (
            "http://127.0.0.1:11434",
            "http://169.254.169.254",
            "http://postgres:5432",
            "http://app:8000",
            "http://runner-ollama:11434",
            "http://localhost:11434",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                external_endpoint(endpoint)

    def test_endpoint_cannot_inject_paths_credentials_or_query(self):
        for endpoint in (
            "https://user:secret@ollama.example",
            "http://ollama.example/api/pull",
            "http://ollama.example?model=other",
            "http://ollama.example#fragment",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                external_endpoint(endpoint)


class ManagedLoginTests(unittest.TestCase):
    def codex(self):
        return {
            ".codex/auth.json": {
                "auth_mode": "chatgpt",
                "tokens": {
                    "access_token": "access",
                    "refresh_token": "refresh",
                    "id_token": CODEX_TEST_ID,
                    "account_id": "account",
                },
            }
        }

    def test_login_roundtrip_preserves_refresh_material(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("vibearr_executor.managed_login.ROOT", Path(directory)),
        ):
            save_login("codex", 1, self.codex())
            self.assertEqual(read_login("codex", 1), self.codex())

    def test_accounts_do_not_share_login_files(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("vibearr_executor.managed_login.ROOT", Path(directory)),
        ):
            save_login("codex", 1, self.codex())
            with self.assertRaises(FileNotFoundError):
                read_login("codex", 2)
            different = self.codex()
            different[".codex/auth.json"]["tokens"]["account_id"] = "other-account"
            save_login("codex", 2, different)
            self.assertEqual(read_login("codex", 2), different)

    def test_cli_duplicate_points_to_legacy_connection_without_exposing_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "logins"
            scratch = root.parent / "scratch"
            scratch.mkdir()
            files = self.codex()
            original = root / "codex/17/login.json"
            original.parent.mkdir(parents=True)
            original.write_text(json.dumps(files))
            saved = original.read_bytes()
            with (
                patch("vibearr_executor.managed_login.ROOT", root),
                patch("vibearr_executor.managed_login.task_pids", return_value=[]),
                patch(
                    "vibearr_executor.managed_login.tempfile.mkdtemp",
                    return_value=str(scratch),
                ),
                patch("vibearr_executor.managed_login.os.chown"),
                patch(
                    "vibearr_executor.managed_login.ProviderLogin",
                    return_value=Mock(outcome=True),
                ),
                patch(
                    "vibearr_executor.managed_login.collect_authorized",
                    return_value=files,
                ),
                patch.dict(
                    "os.environ", {"VIBEARR_MEDIATION_CONTROLLER_TOKEN_FILE": ""}
                ),
                patch.object(
                    sys,
                    "argv",
                    ["managed_login", "login", "codex", "--credential-id", "29"],
                ),
                self.assertRaisesRegex(SystemExit, "connection #17") as rejected,
            ):
                main()
            message = str(rejected.exception)
            self.assertNotIn(account_fingerprint("codex", files), message)
            self.assertNotIn(CODEX_TEST_ID, message)
            self.assertNotIn("/codex/17", message)
            self.assertEqual(original.read_bytes(), saved)
            self.assertFalse((root / "codex/29").exists())
            self.assertFalse(scratch.exists())

    def test_local_ownership_survives_disconnect_and_releases_after_permanent_revoke(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = self.codex()
            original = root / "codex/17/login.json"
            save_login("codex", 17, files, root=root, started_at=100)
            mark_login_disconnected(original, 101, False)
            remove_login(original, "codex", before=101)
            with self.assertRaisesRegex(DuplicateAccount, "connection #17"):
                save_login("codex", 29, files, root=root, started_at=102)
            original.write_text(json.dumps(files))
            mark_login_disconnected(original, 103, True)
            save_login("codex", 29, files, root=root, started_at=104)
            self.assertEqual(
                login_record(root / "codex/29/login.json", "codex")["files"], files
            )
            self.assertEqual(login_record(original, "codex")["files"], files)

    def test_ambiguous_legacy_duplicates_require_an_operator_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = self.codex()
            for reference in (17, 29):
                path = root / f"codex/{reference}/login.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(files))
            with self.assertRaisesRegex(
                DuplicateAccount, "More than one saved connection"
            ) as rejected:
                save_login("codex", 17, files, root=root)
            self.assertIn(
                "Test connection or Verify Docker login", str(rejected.exception)
            )
            self.assertNotIn("Revoke the extra connections", str(rejected.exception))
            self.assertNotIn("#17", str(rejected.exception))
            self.assertNotIn("#29", str(rejected.exception))

    def test_codex_api_key_is_rejected(self):
        files = self.codex()
        files[".codex/auth.json"]["OPENAI_API_KEY"] = "api-key"
        with self.assertRaises(ValueError):
            validate("codex", files)

    def test_claude_api_credentials_are_rejected(self):
        with self.assertRaises(ValueError):
            validate("claude", {".claude/.credentials.json": {"apiKey": "api-key"}})

    def test_collect_rejects_symlinked_auth_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "home").mkdir()
            (root / "elsewhere").mkdir()
            install_login("codex", self.codex(), root / "elsewhere")
            (root / "home/.codex").symlink_to(root / "elsewhere/.codex")
            with self.assertRaises(OSError):
                collect("codex", root / "home")

    def test_install_rejects_non_auth_files(self):
        files = {**self.codex(), ".codex/config.toml": {"hooks": "untrusted"}}
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            install_login("codex", files, Path(directory))

    def test_cli_revokes_egress_even_when_process_cleanup_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scratch = root / "scratch"
            scratch.mkdir()
            token = root / "token"
            token.write_text("fixture-mediation-controller-token")
            process = Mock(outcome=True)
            process.close.side_effect = OSError("Detached fixture process")
            with (
                patch("vibearr_executor.managed_login.ROOT", root / "logins"),
                patch("vibearr_executor.managed_login.task_pids", return_value=[]),
                patch(
                    "vibearr_executor.managed_login.tempfile.mkdtemp",
                    return_value=str(scratch),
                ),
                patch("vibearr_executor.managed_login.os.chown"),
                patch(
                    "vibearr_executor.managed_login.ProviderLogin", return_value=process
                ),
                patch(
                    "vibearr_runner.compact_connections.MediationClient"
                ) as mediation,
                patch.dict(
                    "os.environ",
                    {"VIBEARR_MEDIATION_CONTROLLER_TOKEN_FILE": str(token)},
                ),
                patch.object(
                    sys,
                    "argv",
                    ["managed_login", "login", "codex", "--credential-id", "1"],
                ),
            ):
                mediation.return_value.request.return_value = {
                    "token": "private-fixture-grant"
                }
                with self.assertRaisesRegex(
                    SystemExit, "login process has not stopped"
                ):
                    main()
                mediation.return_value.request.assert_any_call(
                    "/v4/logins/end", {"token": "private-fixture-grant"}
                )
            self.assertFalse(scratch.exists())

    def test_cli_records_start_time_before_provider_can_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scratch = root / "scratch"
            scratch.mkdir()
            clock = 100

            def launch(*_):
                nonlocal clock
                clock = 200
                return Mock(outcome=True)

            with (
                patch("vibearr_executor.managed_login.ROOT", root / "logins"),
                patch("vibearr_executor.managed_login.task_pids", return_value=[]),
                patch(
                    "vibearr_executor.managed_login.tempfile.mkdtemp",
                    return_value=str(scratch),
                ),
                patch("vibearr_executor.managed_login.os.chown"),
                patch(
                    "vibearr_executor.managed_login.time.time",
                    side_effect=lambda: clock,
                ),
                patch(
                    "vibearr_executor.managed_login.ProviderLogin", side_effect=launch
                ),
                patch(
                    "vibearr_executor.managed_login.collect_authorized",
                    return_value=self.codex(),
                ),
                patch.dict(
                    "os.environ", {"VIBEARR_MEDIATION_CONTROLLER_TOKEN_FILE": ""}
                ),
                patch.object(
                    sys,
                    "argv",
                    ["managed_login", "login", "codex", "--credential-id", "1"],
                ),
                patch("builtins.print"),
            ):
                main()
            path = root / "logins/codex/1/login.json"
            self.assertEqual(login_record(path, "codex")["changed_at"], 100)

    def test_cli_rejects_operations_while_a_prior_login_uid_remains(self):
        with tempfile.TemporaryDirectory() as directory:
            for action in ("status", "logout", "login"):
                with (
                    self.subTest(action=action),
                    patch("vibearr_executor.managed_login.ROOT", Path(directory)),
                    patch(
                        "vibearr_executor.managed_login.task_pids", return_value=[123]
                    ),
                    patch.object(
                        sys,
                        "argv",
                        ["managed_login", action, "codex", "--credential-id", "1"],
                    ),
                ):
                    with self.assertRaisesRegex(SystemExit, "prior login process"):
                        main()


class NativeCommandTests(unittest.TestCase):
    def test_claude_subscription_mode_does_not_use_bare_api_mode(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {}, clear=True),
        ):
            arguments = command("claude", "claude-sonnet-5-5", Path(directory))
        self.assertNotIn("--bare", arguments)
        self.assertIn("bypassPermissions", arguments)
        self.assertIn("--strict-mcp-config", arguments)

    def test_opencode_has_only_external_ollama_provider(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {}, clear=True),
        ):
            arguments = command("opencode", "qwen3-coder:30b", Path(directory))
            config = json.loads((Path(directory) / "opencode.json").read_text())
        self.assertIn("--pure", arguments)
        self.assertEqual(config["enabled_providers"], ["ollama"])
        self.assertEqual(config["model"], "ollama/qwen3-coder:30b")
        self.assertNotIn("apiKey", json.dumps(config))
