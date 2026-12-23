from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from .gates import GateEvaluator, UsageReading, UsageWindow
from .journal import Journal
from .test_gates import CONFIG, NOW
from .test_subscription_gates import BoundUsage


class GeminiCLIGateTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.journal = self.enterContext(Journal(Path(temporary) / "journal"))
        self.state = self.journal.load()
        self.config = deepcopy(CONFIG)
        self.account = {
            "backend": "geminicli",
            "credential_id": 1,
            "subscription_verified": True,
            "token_budget": None,
        }
        self.config.update(schema_version=2, accounts=[self.account])
        self.now = NOW
        self.reset = self.now + timedelta(days=3)
        self.adapter = BoundUsage("f" * 64, (self.weekly(),))
        self.gates = GateEvaluator(
            self.journal,
            clock=lambda: self.now,
            adapters={("geminicli", 1): self.adapter},
        )

    def weekly(self, remaining=1):
        return UsageWindow("weekly", remaining, self.now, self.reset)

    def evaluate(self, **kwargs):
        return self.gates.evaluate(self.config, self.state, **kwargs)

    def budget(self, **overrides):
        self.account["token_budget"] = {
            "id": 2,
            "name": "Weekly policy",
            "weekly_remaining_percent": 25,
            "five_hour_remaining_percent": 0,
            "drain_at_hours": 0,
            "drain_remaining_percent": 5,
            **overrides,
        }

    def test_weekly_quota_is_enforced_without_a_budget(self):
        decision = self.evaluate()
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.reserve_enabled)
        self.assertEqual(decision.readings[0]["windows"][0]["remaining_percent"], 1)
        self.gates.prepare_claim(self.state, "owned", decision)
        self.gates.record_claim(self.state, "owned", self.account)
        self.adapter.reading = UsageReading(True, (self.weekly(0),))
        self.assertEqual(
            self.evaluate(checkpoint="model", run_id="owned").reasons,
            ("usage_reserve",),
        )
        self.assertTrue(
            self.evaluate(checkpoint="periodic", run_id="owned").permits_active_prompt
        )

    def test_remaining_must_strictly_exceed_weekly_reserve(self):
        self.budget()
        self.adapter.reading = UsageReading(True, (self.weekly(25),))
        self.assertEqual(self.evaluate().reasons, ("usage_reserve",))
        self.adapter.reading = UsageReading(True, (self.weekly(25.01),))
        decision = self.evaluate()
        self.assertTrue(decision.allowed)
        self.assertNotIn("weekly_drain", decision.readings[0])
        self.assertNotIn("weekly_drain_history", self.state["gates"])

    def test_unavailable_or_incompatible_reading_holds_the_account(self):
        five_hour = UsageWindow("five_hour", 90, self.now, self.reset)
        for reading, expected in (
            (UsageReading(False), "unsupported"),
            (UsageReading(True), "missing"),
            (UsageReading(True, (five_hour,)), "invalid"),
            (UsageReading(True, (self.weekly(), five_hour)), "invalid"),
            (UsageReading(True, (self.weekly(), self.weekly())), "invalid"),
            (UsageReading(True, (self.weekly(float("nan")),)), "invalid"),
            (UsageReading(True, (UsageWindow("weekly", 80, self.now),)), "invalid"),
            (
                UsageReading(
                    True, (UsageWindow("weekly", 80, self.now, self.reset, "tokens"),)
                ),
                "invalid",
            ),
            (
                UsageReading(
                    True,
                    (
                        UsageWindow(
                            "weekly", 80, self.now - timedelta(minutes=5), self.reset
                        ),
                    ),
                ),
                "stale",
            ),
            (
                UsageReading(
                    True,
                    (
                        UsageWindow(
                            "weekly", 80, self.now + timedelta(seconds=1), self.reset
                        ),
                    ),
                ),
                "stale",
            ),
        ):
            with self.subTest(reading=reading):
                self.adapter.reading = reading
                decision = self.evaluate()
                self.assertEqual(decision.reasons, (f"usage_{expected}",))
                self.assertEqual(decision.readings[0]["status"], expected)
                self.assertEqual(decision.accounts, ())
        self.gates.adapters.clear()
        self.assertEqual(self.evaluate().reasons, ("usage_missing",))

    def test_reset_expires_checkpoint_and_requires_new_reading(self):
        self.reset = self.now + timedelta(seconds=10)
        self.adapter.reading = UsageReading(True, (self.weekly(),))
        decision = self.evaluate()
        self.assertEqual(decision.next_check_at, self.reset.isoformat())
        self.now = self.reset
        self.assertFalse(self.gates.current(decision))
        self.assertEqual(self.evaluate().reasons, ("usage_stale",))
        self.reset = self.now + timedelta(days=7)
        self.adapter.reading = UsageReading(True, (self.weekly(),))
        self.assertTrue(self.evaluate().allowed)

    def test_incompatible_budget_is_reported_without_reading_or_mutating_it(self):
        for field, value in (
            ("five_hour_remaining_percent", 1),
            ("five_hour_remaining_percent", 0.0),
            ("drain_at_hours", 1),
            ("drain_at_hours", False),
            ("weekly_remaining_percent", False),
        ):
            with self.subTest(field=field):
                self.budget(**{field: value})
                original = deepcopy(self.account["token_budget"])
                decision = self.evaluate()
                self.assertEqual(decision.reasons, ("usage_conflict",))
                self.assertEqual(decision.readings[0]["windows"], [])
                self.assertEqual(decision.readings[0]["token_budget"][field], value)
                self.assertEqual(self.account["token_budget"], original)
                self.assertFalse(self.adapter.calls)

    def test_gemini_profiles_share_usage_and_other_providers_keep_both_windows(self):
        other_profile = {**self.account, "credential_id": 2}
        other_gemini = BoundUsage(self.adapter.key, (self.weekly(30),))
        self.gates.adapters[("geminicli", 2)] = other_gemini
        self.config["accounts"].append(other_profile)
        shared = self.evaluate()
        self.assertTrue(shared.allowed)
        self.assertEqual(
            len({account["subscription_key"] for account in shared.accounts}), 1
        )
        self.assertEqual(len(self.adapter.calls) + len(other_gemini.calls), 1)

        self.adapter.reading = UsageReading(True, (self.weekly(0),))
        other_gemini.reading = self.adapter.reading
        self.budget(five_hour_remaining_percent=10, drain_at_hours=24)
        reset = self.now + timedelta(hours=8)
        for credential_id, backend in enumerate(("codex", "claude"), 3):
            account = {
                **self.account,
                "backend": backend,
                "credential_id": credential_id,
            }
            self.config["accounts"].append(account)
            windows = (
                UsageWindow("weekly", 10, self.now, reset),
                UsageWindow("five_hour", 20, self.now, self.now + timedelta(hours=4)),
            )
            self.gates.adapters[(backend, credential_id)] = BoundUsage(
                self.adapter.key, windows
            )
        self.assertFalse(self.evaluate().allowed)
        decision = self.evaluate(alternatives=True)
        self.assertTrue(decision.allowed)
        self.assertEqual(
            [account["backend"] for account in decision.accounts], ["codex", "claude"]
        )
        self.assertEqual(
            [row["status"] for row in decision.readings],
            ["conflict", "reserve", "ready", "ready"],
        )
        for reading in decision.readings[-2:]:
            self.assertTrue(reading["weekly_drain"]["active"])
            self.assertEqual(
                {window["window_id"] for window in reading["windows"]},
                {"weekly", "five_hour"},
            )

    def test_legacy_configuration_cannot_skip_verified_weekly_quota(self):
        self.config["schema_version"] = 1
        self.assertEqual(self.evaluate().reasons, ("usage_unsupported",))
        self.assertFalse(self.adapter.calls)
