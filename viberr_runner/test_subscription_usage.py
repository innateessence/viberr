from copy import deepcopy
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
ACCOUNT = "a" * 64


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


def codex_weekly_payload(plan="prolite"):
    return {
        "plan_type": plan,
        "account_id": "selected-account",
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": {
                "used_percent": 20,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 3600,
                "reset_at": int(RESET.timestamp()),
            },
            "secondary_window": None,
        },
        "additional_rate_limits": [
            {"limit_name": "Spark", "rate_limit": codex_payload()["rate_limit"]}
        ],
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
    def read(self, provider, files, payload, *, account=""):
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(payload).encode())
        reading = read_subscription_usage(
            provider, files, NOW, account=account, opener=opener
        )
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

    def test_codex_personal_pro_confirms_the_ordinary_weekly_primary(self):
        for plan in ("pro", "prolite", "promax"):
            with self.subTest(plan=plan):
                payload = codex_weekly_payload(plan)
                reading, _ = self.read("codex", login_files(), payload, account=ACCOUNT)
                self.assertEqual(
                    reading.windows, (UsageWindow("weekly", 80, NOW, RESET),)
                )
                self.assertEqual(
                    reading.codex_weekly_only, CodexWeeklyOnly(ACCOUNT, NOW)
                )

    def test_codex_other_or_missing_plan_evidence_leaves_a_partial_read(self):
        for plan in (
            None,
            "Pro",
            "plus",
            "pro_future",
            "business",
            "self_serve_business_prolite",
            [],
        ):
            with self.subTest(plan=plan):
                payload = codex_weekly_payload(plan)
                if plan is None:
                    del payload["plan_type"]
                reading, _ = self.read("codex", login_files(), payload, account=ACCOUNT)
                self.assertEqual(
                    reading.windows, (UsageWindow("weekly", 80, NOW, RESET),)
                )
                self.assertIsNone(reading.codex_weekly_only)

    def test_codex_unbound_or_inconsistent_weekly_read_cannot_confirm_coverage(self):
        for field, value in (
            ("account_id", "another-account"),
            ("account_id", ""),
            ("account_id", None),
            ("rate_limit_reached_type", {"type": "rate_limit_reached"}),
            ("spend_control", {"reached": True}),
            ("spend_control", {}),
        ):
            with self.subTest(field=field, value=value):
                payload = codex_weekly_payload()
                payload[field] = value
                reading, _ = self.read("codex", login_files(), payload, account=ACCOUNT)
                self.assertIsNone(reading.codex_weekly_only)
        payload = codex_weekly_payload()
        del payload["account_id"]
        reading, _ = self.read("codex", login_files(), payload, account=ACCOUNT)
        self.assertIsNone(reading.codex_weekly_only)
        reading, _ = self.read("codex", login_files(), codex_weekly_payload())
        self.assertIsNone(reading.codex_weekly_only)

    def test_codex_incomplete_or_conflicting_ordinary_windows_do_not_confirm_coverage(
        self,
    ):
        weekly = codex_weekly_payload()["rate_limit"]["primary_window"]
        five_hour = codex_payload()["rate_limit"]["primary_window"]
        for updates, omitted in (
            ({}, "secondary_window"),
            ({}, "allowed"),
            ({}, "limit_reached"),
            ({"allowed": False}, None),
            ({"allowed": 1}, None),
            ({"limit_reached": True}, None),
            ({"limit_reached": 0}, None),
            ({"primary_window": None}, None),
            ({"primary_window": five_hour}, None),
            ({"secondary_window": five_hour}, None),
            ({"primary_window": None, "secondary_window": weekly}, None),
            ({"tertiary_window": five_hour}, None),
            ({"primary_window": {**weekly, "used_percent": 100}}, None),
            ({"primary_window": {**weekly, "reset_at": int(NOW.timestamp())}}, None),
            (
                {
                    "primary_window": {
                        **weekly,
                        "reset_at": int((NOW + timedelta(days=8)).timestamp()),
                    }
                },
                None,
            ),
        ):
            with self.subTest(updates=updates, omitted=omitted):
                payload = codex_weekly_payload()
                limits = payload["rate_limit"]
                limits.update(updates)
                if omitted:
                    del limits[omitted]
                reading, _ = self.read("codex", login_files(), payload, account=ACCOUNT)
                self.assertIsNone(reading.codex_weekly_only)

    def test_codex_weekly_confirmation_needs_a_valid_relative_reset(self):
        for value in (None, True, 0, -1, 1.0, 604801):
            with self.subTest(value=value):
                payload = codex_weekly_payload()
                weekly = payload["rate_limit"]["primary_window"]
                if value is None:
                    del weekly["reset_after_seconds"]
                else:
                    weekly["reset_after_seconds"] = value
                reading, _ = self.read("codex", login_files(), payload, account=ACCOUNT)
                self.assertIsNone(reading.codex_weekly_only)

    def test_codex_weekly_confirmation_requires_the_two_reset_times_to_agree(self):
        for difference, agrees in ((-31, False), (-30, True), (30, True), (31, False)):
            with self.subTest(difference=difference):
                payload = codex_weekly_payload()
                payload["rate_limit"]["primary_window"][
                    "reset_after_seconds"
                ] += difference
                reading, _ = self.read("codex", login_files(), payload, account=ACCOUNT)
                self.assertEqual(reading.codex_weekly_only is not None, agrees)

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
            ("used_percent", 10**400),
            ("limit_window_seconds", 3600),
            ("reset_at", "tomorrow"),
            ("reset_at", 10**400),
        ):
            for payload in (codex_payload(), codex_weekly_payload()):
                payload["rate_limit"]["primary_window"][field] = value
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaises(ValueError),
                ):
                    self.read("codex", login_files(), payload, account=ACCOUNT)

    def test_codex_does_not_hide_an_ordinary_window_behind_a_duplicate_field(self):
        five_hour = json.dumps(codex_payload()["rate_limit"]["primary_window"])
        content = json.dumps(codex_weekly_payload()).replace(
            '"secondary_window": null',
            f'"secondary_window": {five_hour}, "secondary_window": null',
        )
        opener = Mock()
        opener.open.return_value = io.BytesIO(content.encode())
        with self.assertRaisesRegex(ValueError, "duplicate fields"):
            read_subscription_usage(
                "codex", login_files(), NOW, account=ACCOUNT, opener=opener
            )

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
                    self.assertEqual(fetch.call_args.kwargs["account"], fingerprint)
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
                    fetch.return_value = UsageReading(
                        True,
                        (UsageWindow("weekly", 80, NOW, RESET),),
                        CodexWeeklyOnly(ACCOUNT, NOW),
                    )
                    with self.assertRaises(Rejected):
                        adapter.read_usage(account, NOW, binding=binding)

                account.update(
                    subscription_verified=True,
                    token_budget={
                        "weekly": {"reserve": 60, "drains": [[1440, 10], [720, 5]]},
                        "five_hour": {"reserve": 0, "drains": []},
                    },
                )
                config = deepcopy(CONFIG)
                config.update(schema_version=2, accounts=[account])
                payload = codex_payload()
                payload["rate_limit"]["secondary_window"]["used_percent"] = 20
                opener = Mock()
                opener.open.side_effect = lambda *_args, **_options: io.BytesIO(
                    json.dumps(payload).encode()
                )
                with (
                    patch(
                        "viberr_runner.subscription_usage.urllib.request.build_opener",
                        return_value=opener,
                    ),
                    patch("viberr_runner.compact_connections.datetime") as clock,
                    Journal(root / "journal") as journal,
                ):
                    clock.now.return_value = NOW
                    state = journal.load()
                    gate = GateEvaluator(
                        journal, clock=lambda: NOW, adapters={("codex", 7): adapter}
                    )
                    self.assertTrue(gate.evaluate(config, state).allowed)
                    payload = codex_weekly_payload("plus")
                    incomplete = gate.evaluate(config, state)
                    self.assertEqual(incomplete.reasons, ("usage_missing",))
                    self.assertNotIn("window_capability", incomplete.readings[0])

                    payload["plan_type"] = "prolite"
                    actual = adapter.read_usage(account, NOW, binding=binding)
                    self.assertEqual(
                        actual.windows, (UsageWindow("weekly", 80, NOW, RESET),)
                    )
                    self.assertEqual(
                        actual.codex_weekly_only, CodexWeeklyOnly(fingerprint, NOW)
                    )
                    request = opener.open.call_args.args[0]
                    self.assertEqual(
                        request.full_url, "https://chatgpt.com/backend-api/wham/usage"
                    )
                    self.assertEqual(
                        request.get_header("Chatgpt-account-id"), "selected-account"
                    )
                    weekly = gate.evaluate(config, state)
                    self.assertTrue(weekly.allowed)
                    self.assertEqual(
                        weekly.readings[0]["window_capability"], "weekly_only"
                    )
                    limits = weekly.readings[0]["window_limits"]
                    self.assertEqual(limits["weekly"]["target_percent"], 5)
                    self.assertNotIn("five_hour", limits)
                    report = repr(weekly.report_data())
                    for private in (
                        fingerprint,
                        "selected-account",
                        "selected-access-token",
                        "prolite",
                    ):
                        self.assertNotIn(private, report)

                    budget = account["token_budget"]
                    payload["rate_limit"]["primary_window"]["used_percent"] = 95
                    self.assertEqual(
                        gate.evaluate(config, state).reasons, ("usage_reserve",)
                    )
                    payload["rate_limit"]["primary_window"]["used_percent"] = 20
                    for five_hour in (
                        {"reserve": 10, "drains": []},
                        {"reserve": 0, "drains": [[10, 0]]},
                    ):
                        budget["five_hour"] = five_hour
                        conflict = gate.evaluate(config, state)
                        self.assertEqual(conflict.reasons, ("usage_reserve",))
                        self.assertEqual(conflict.readings[0]["status"], "conflict")
                    budget["five_hour"] = {"reserve": 0, "drains": []}

                    def replace_login(*_args, **_options):
                        replacement = login_files()
                        replacement[".codex/auth.json"]["tokens"][
                            "account_id"
                        ] = "another-account"
                        (path / "login.json").write_text(json.dumps(replacement))
                        return io.BytesIO(json.dumps(payload).encode())

                    opener.open.side_effect = replace_login
                    changed = gate.evaluate(config, state)
                    self.assertEqual(changed.reasons, ("usage_unavailable",))
                    self.assertNotIn("window_capability", changed.readings[0])
            finally:
                server.shutdown()
                thread.join()
                server.server_close()
                manager.close()
