from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from .gates import GateEvaluator, UsageReading, UsageWindow
from .geminicli_usage import parse_geminicli_usage
from .journal import Journal
from .test_gates import CONFIG, NOW
from .test_subscription_gates import BoundUsage, staged_budget


OBSERVED = datetime(2026, 12, 23, 12, tzinfo=UTC)
RESET = OBSERVED + timedelta(days=2)
MODEL = "fixture-gemini-model"


def usage_payload():
    return {
        "status": "SUCCESS",
        "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.7345,
                                "reset_time": RESET.isoformat().replace("+00:00", "Z"),
                            }
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.1,
                            }
                        ],
                    },
                ]
            },
        },
    }


class GeminiCLIUsageTests(TestCase):
    def parse(self, payload, **overrides):
        arguments = {
            "model_id": MODEL,
            "weekly_models": frozenset({MODEL}),
            "observed_at": OBSERVED,
            **overrides,
        }
        return parse_geminicli_usage(payload, **arguments)

    def test_cli_fraction_becomes_one_weekly_percent_window(self):
        payload = usage_payload()
        original = deepcopy(payload)
        reading = self.parse(payload)
        self.assertEqual(
            reading,
            UsageReading(True, (UsageWindow("weekly", 73.45, OBSERVED, RESET),)),
        )
        self.assertEqual(payload, original)

    def test_exhausted_allowance_keeps_reported_reset(self):
        payload = usage_payload()
        group, _ = payload["command"]["data"]["groups"]
        group["buckets"][0]["remaining_fraction"] = 0
        payload["command"]["data"]["groups"] = [group]
        reading = self.parse(payload)
        self.assertEqual(reading.windows, (UsageWindow("weekly", 0, OBSERVED, RESET),))

    def test_exact_percentage_is_preserved_at_integer_reserve(self):
        payload = usage_payload()
        gemini = payload["command"]["data"]["groups"][0]
        gemini["buckets"][0]["remaining_fraction"] = 0.07
        self.assertEqual(self.parse(payload).windows[0].remaining_percent, 7)

    def test_exact_model_mapping_must_be_verified_by_the_caller(self):
        for model_ids in (frozenset(), frozenset({MODEL + "-different"})):
            with (
                self.subTest(model_ids=model_ids),
                self.assertRaisesRegex(ValueError, "selected model"),
            ):
                self.parse(usage_payload(), weekly_models=model_ids)

    def test_requires_successful_usage_command_without_model_turns(self):
        for change in (
            {"status": "ERROR", "error": "private provider message"},
            {"num_turns": 1},
            {"num_turns": False},
            {"conversation_id": "unexpected-conversation"},
            {"usage": {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3}},
            {"command": {"name": "models"}},
        ):
            with self.subTest(change=change):
                with self.assertRaises(ValueError) as failure:
                    self.parse({**usage_payload(), **change})
                self.assertNotIn("private provider message", str(failure.exception))

    def test_unknown_duplicate_or_short_windows_fail_closed(self):
        payload = usage_payload()
        gemini, third_party = payload["command"]["data"]["groups"]
        bucket = gemini["buckets"][0]
        short = {"id": "gemini-5h", "window": "5h"}
        for groups in (
            [],
            [third_party],
            [gemini, gemini],
            [{**gemini, "name": "Other Gemini models"}],
            [{**gemini, "buckets": [bucket, short]}],
            [{**gemini, "buckets": [{**bucket, "id": "gemini-other-weekly"}]}],
        ):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                payload["command"]["data"]["groups"] = groups
                self.parse(payload)

    def test_required_fraction_and_future_aware_reset_remain_strict(self):
        payload = usage_payload()
        gemini = payload["command"]["data"]["groups"][0]
        bucket = gemini["buckets"][0]
        for change in (
            {"remaining_fraction": None, "remaining_count": 73},
            {"remaining_count": 73, "total_count": 100},
            {"remaining_fraction": True},
            {"remaining_fraction": "0.9"},
            {"remaining_fraction": 1.01},
            {"remaining_fraction": float("nan")},
            {"reset_time": None},
            {"reset_time": "private provider message"},
            {"reset_time": "1970-01-01T00:00:00Z"},
            {"reset_time": RESET.replace(tzinfo=None).isoformat()},
            {"reset_time": OBSERVED.isoformat()},
            {"disabled": True},
        ):
            with self.subTest(change=change):
                gemini["buckets"] = [{**bucket, **change}]
                with self.assertRaises(ValueError) as failure:
                    self.parse(payload)
                self.assertNotIn("private provider message", str(failure.exception))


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

    def test_staged_policy_accepts_only_a_gemini_weekly_reserve(self):
        self.account["token_budget"] = staged_budget(weekly=25, five_hour=None)
        self.adapter.reading = UsageReading(True, (self.weekly(25),))
        decision = self.evaluate()
        self.assertEqual(decision.reasons, ("usage_reserve",))
        self.assertEqual(
            decision.readings[0]["window_limits"]["weekly"]["target_percent"], 25
        )
        self.assertEqual(len(self.adapter.calls), 1)
        for policy in (
            staged_budget(weekly=25, five_hour=5),
            staged_budget(weekly=25, five_hour=None, weekly_drains=([90, 5],)),
            staged_budget(weekly=25, five_hour=0, five_hour_drains=([90, 0],)),
        ):
            self.account["token_budget"] = policy
            self.assertEqual(self.evaluate().reasons, ("usage_conflict",))
        self.assertEqual(len(self.adapter.calls), 1)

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
