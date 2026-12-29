from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from .backend_registry import BackendRegistry
from .gates import CodexWeeklyOnly, GateEvaluator, UsageReading, UsageWindow
from .journal import Journal
from .subscription_usage import NoRedirect, SubscriptionUsage, read_subscription_usage
from .test_gates import CONFIG


NOW = datetime(2026, 11, 26, tzinfo=UTC)
RESET = NOW + timedelta(hours=1)


def codex_payload():
    return {
        "rate_limit": {
            "primary_window": {
                "used_percent": 90,
                "limit_window_seconds": 18000,
                "reset_at": int(RESET.timestamp()),
            },
            "secondary_window": {
                "used_percent": 60,
                "limit_window_seconds": 604800,
                "reset_at": int(RESET.timestamp()),
            },
        }
    }


def login_files():
    return {
        ".codex/auth.json": {
            "auth_mode": "chatgpt",
            "tokens": {
                "access_token": "selected-access-token",
                "refresh_token": "selected-refresh-token",
                "id_token": "fixture.eyJzdWIiOiJzZWxlY3RlZC11c2VyIn0.synthetic",
                "account_id": "selected-account",
            },
        }
    }


class SubscriptionUsageTests(unittest.TestCase):
    def read(self, provider, files, payload):
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(payload).encode())
        reading = read_subscription_usage(provider, files, NOW, opener=opener)
        request = opener.open.call_args.args[0]
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 5)
        self.assertEqual(request.get_method(), "GET")
        return reading, request

    def test_codex_reads_selected_subscription_and_converts_used_to_remaining(self):
        reading, request = self.read("codex", login_files(), codex_payload())
        self.assertEqual(request.full_url, "https://chatgpt.com/backend-api/wham/usage")
        self.assertEqual(
            request.get_header("Authorization"), "Bearer selected-access-token"
        )
        self.assertEqual(request.get_header("Chatgpt-account-id"), "selected-account")
        self.assertEqual(
            [(w.window_id, w.remaining_percent) for w in reading.windows],
            [("five_hour", 10), ("weekly", 40)],
        )
        self.assertTrue(
            all(w.observed_at == NOW and w.reset_at == RESET for w in reading.windows)
        )

    def test_codex_classifies_duration_instead_of_primary_position(self):
        payload = codex_payload()
        limits = payload["rate_limit"]
        limits["primary_window"], limits["secondary_window"] = (
            limits["secondary_window"],
            limits["primary_window"],
        )
        reading, _ = self.read("codex", login_files(), payload)
        self.assertEqual(reading.windows[0].window_id, "weekly")

    def test_codex_missing_and_null_windows_supply_no_capability_evidence(self):
        for primary in ({}, {"primary_window": None}):
            payload = codex_payload()
            del payload["rate_limit"]["primary_window"]
            payload["rate_limit"].update(primary)
            with self.subTest(primary=primary):
                reading, _ = self.read("codex", login_files(), payload)
                self.assertEqual(
                    [window.window_id for window in reading.windows], ["weekly"]
                )
                self.assertIsNone(reading.codex_weekly_only)

    def test_claude_reads_oauth_usage_without_model_call(self):
        files = {
            ".claude/.credentials.json": {
                "claudeAiOauth": {"accessToken": "claude-selected"}
            }
        }
        payload = {
            "five_hour": {"utilization": 25, "resets_at": RESET.isoformat()},
            "seven_day": {"utilization": 60, "resets_at": RESET.isoformat()},
        }
        reading, request = self.read("claude", files, payload)
        self.assertEqual(request.full_url, "https://api.anthropic.com/api/oauth/usage")
        self.assertEqual(request.get_header("Authorization"), "Bearer claude-selected")
        self.assertEqual([w.remaining_percent for w in reading.windows], [75, 40])

    def test_invalid_or_unknown_telemetry_is_rejected(self):
        for field, value in (
            ("used_percent", True),
            ("used_percent", -1),
            ("used_percent", 101),
            ("used_percent", float("nan")),
            ("limit_window_seconds", 3600),
            ("reset_at", "tomorrow"),
        ):
            payload = codex_payload()
            payload["rate_limit"]["primary_window"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.read("codex", login_files(), payload)

    def test_redirects_and_oversized_responses_are_rejected(self):
        with self.assertRaises(ValueError):
            NoRedirect().redirect_request(
                None, None, 302, "Found", {}, "https://other.example"
            )
        opener = Mock()
        opener.open.return_value = io.BytesIO(b" " * 32769)
        with self.assertRaises(ValueError):
            read_subscription_usage("codex", login_files(), NOW, opener=opener)

    def test_authenticated_usage_channel_returns_no_login_material(self):
        try:
            from viberr_executor.contracts import Rejected
            from viberr_executor.managed_login import account_fingerprint
            from .compact_connections import (
                CompactConnections,
                ConnectionServer,
                MediationClient,
            )
        except ModuleNotFoundError as exc:
            if exc.name != "viberr_executor":
                raise
            self.skipTest(
                "Install the native-runtime extra for private usage channel checks."
            )
        # The fixture runner shares a process namespace with the packaging task.
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "viberr_runner.compact_connections.task_pids", return_value=[4242]
            ) as tasks,
        ):
            root = Path(directory)
            manager = CompactConnections(
                root / "connections", object(), login_root=root / "logins"
            )
            path = root / "logins/codex/7"
            path.mkdir(parents=True)
            (path / "login.json").write_text(json.dumps(login_files()))
            server = ConnectionServer(("127.0.0.1", 0), manager, "c" * 48, "w" * 48)
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}
            )
            thread.start()
            try:
                origin = f"http://127.0.0.1:{server.server_port}"
                token_path = root / "controller-token"
                token_path.write_text("c" * 48)
                queue = Mock()
                fingerprint = account_fingerprint("codex", login_files())
                queue.request.return_value = {
                    "subscription_account": fingerprint,
                    "subscription_credential_ids": [7, 8],
                }
                with patch.dict(
                    "os.environ",
                    {
                        "VIBERR_MEDIATION_URL": origin,
                        "VIBERR_MEDIATION_CONTROLLER_TOKEN_FILE": str(token_path),
                    },
                ):
                    adapter = BackendRegistry(queue_client=queue).usage_adapters(
                        [{"backend": "codex", "credential_id": 7}]
                    )[("codex", 7)]
                self.assertIsInstance(adapter, SubscriptionUsage)
                with patch(
                    "viberr_runner.subscription_usage.read_subscription_usage"
                ) as occupied_fetch:
                    with self.assertRaises(Rejected):
                        adapter.read_usage(
                            {"backend": "codex", "credential_id": 7}, NOW
                        )
                    occupied_fetch.assert_not_called()
                tasks.return_value = []
                reading = UsageReading(
                    True,
                    (
                        UsageWindow("weekly", 40, NOW, RESET),
                        UsageWindow("five_hour", 10, NOW, RESET),
                    ),
                )
                with patch(
                    "viberr_runner.subscription_usage.read_subscription_usage",
                    return_value=reading,
                ) as fetch:
                    account = {"backend": "codex", "credential_id": 7}
                    binding = adapter.bind(account)
                    self.assertEqual(binding.key, fingerprint)
                    self.assertCountEqual(binding.credential_ids, [7, 8])
                    actual = adapter.read_usage(account, NOW, binding=binding)
                    self.assertEqual(actual, reading)
                    self.assertEqual(fetch.call_args.args[:2], ("codex", login_files()))
                    self.assertNotIn("selected-access-token", repr(actual))
                    with self.assertRaises(Rejected):
                        MediationClient(origin, "w" * 48).request(
                            "/v4/usage/read", {"provider": "codex", "credential_id": 7}
                        )
                    self.assertEqual(fetch.call_count, 1)
                    queue.request.return_value = {"subscription_account": "a" * 64}
                    with self.assertRaises(Rejected):
                        adapter.read_usage(
                            {"backend": "codex", "credential_id": 7}, NOW
                        )
                    self.assertEqual(fetch.call_count, 1)
                    with self.assertRaises(Rejected):
                        adapter.read_usage(
                            {"backend": "codex", "credential_id": 8}, NOW
                        )
                    self.assertEqual(fetch.call_count, 1)
                    queue.request.side_effect = ValueError("Preflight grant revoked.")
                    with self.assertRaisesRegex(ValueError, "revoked"):
                        adapter.read_usage(
                            {"backend": "codex", "credential_id": 7}, NOW
                        )
                    self.assertEqual(fetch.call_count, 1)
                    queue.request.side_effect = None
                    queue.request.return_value = {"subscription_account": fingerprint}
                    account.update(
                        subscription_verified=True,
                        token_budget={
                            "id": 1,
                            "weekly_remaining_percent": 40,
                            "five_hour_remaining_percent": 0,
                            "drain_at_hours": 24,
                            "drain_remaining_percent": 5,
                        },
                    )
                    config = deepcopy(CONFIG)
                    config.update(schema_version=2, accounts=[account])
                    with Journal(root / "journal") as journal:
                        state = journal.load()
                        gate = GateEvaluator(
                            journal, clock=lambda: NOW, adapters={("codex", 7): adapter}
                        )
                        self.assertTrue(gate.evaluate(config, state).allowed)
                        payload = codex_payload()
                        payload["rate_limit"]["primary_window"] = None
                        partial, _ = self.read("codex", login_files(), payload)
                        fetch.return_value = partial
                        incomplete = gate.evaluate(config, state)
                        self.assertEqual(incomplete.reasons, ("usage_missing",))
                        self.assertNotIn("window_capability", incomplete.readings[0])

                        attested = replace(
                            partial, codex_weekly_only=CodexWeeklyOnly(fingerprint, NOW)
                        )
                        fetch.return_value = attested
                        weekly = gate.evaluate(config, state)
                        self.assertTrue(weekly.allowed)
                        self.assertEqual(
                            weekly.readings[0]["window_capability"], "weekly_only"
                        )
                        self.assertNotIn(fingerprint, repr(weekly.report_data()))

                        def replace_login(*_):
                            replacement = login_files()
                            replacement[".codex/auth.json"]["tokens"][
                                "account_id"
                            ] = "another-account"
                            (path / "login.json").write_text(json.dumps(replacement))
                            return attested

                        fetch.side_effect = replace_login
                        changed = gate.evaluate(config, state)
                        self.assertEqual(changed.reasons, ("usage_unavailable",))
                        self.assertNotIn("window_capability", changed.readings[0])
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
                manager.close()
