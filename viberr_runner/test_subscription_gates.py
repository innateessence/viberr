from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from .controller import Controller
from .gates import (
    CodexWeeklyOnly,
    MAX_GATE_REPORT_BYTES,
    GateEvaluator,
    SubscriptionBinding,
    UsageReading,
    UsageWindow,
)
from .journal import Journal
from .test_gates import CONFIG, NOW, FakeUsage


def staged_budget(weekly=40, five_hour=20, *, weekly_drains=(), five_hour_drains=()):
    return {
        "weekly": {"reserve": weekly, "drains": list(weekly_drains)},
        "five_hour": {"reserve": five_hour, "drains": list(five_hour_drains)},
    }


class BoundUsage(FakeUsage):
    def __init__(self, key, windows, *, aliases=(), supported=True):
        super().__init__(windows, supported)
        self.key = key
        self.aliases = aliases

    def bind(self, account):
        return SubscriptionBinding(self.key, (account["credential_id"], *self.aliases))

    def read_usage(self, account, now, *, binding=None):
        return super().read_usage(account, now)


class SubscriptionGateTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.journal = self.enterContext(Journal(Path(temporary) / "journal"))
        self.state = self.journal.load()
        self.config = deepcopy(CONFIG)
        self.config.update(schema_version=2, accounts=[])
        self.now = NOW
        self.gates = GateEvaluator(self.journal, clock=lambda: self.now)

    def allowance(self, reset, weekly=35, five=70):
        return (
            UsageWindow("weekly", weekly, self.now, reset),
            UsageWindow("five_hour", five, self.now, self.now + timedelta(hours=4)),
        )

    def evaluate(self, **kwargs):
        return self.gates.evaluate(self.config, self.state, **kwargs)

    def subscription(
        self,
        credential_id=1,
        *,
        key="f" * 64,
        weekly=35,
        five=70,
        hours=24,
        target=5,
        aliases=(),
    ):
        account = {
            "backend": "codex",
            "credential_id": credential_id,
            "subscription_verified": True,
            "budget_conflict": False,
            "token_budget": {
                "id": 1,
                "name": "Shared budget",
                "weekly_remaining_percent": 40,
                "five_hour_remaining_percent": 10,
                "drain_at_hours": hours,
                "drain_remaining_percent": target,
            },
        }
        self.config["accounts"].append(account)
        adapter = BoundUsage(
            key,
            self.allowance(self.now + timedelta(hours=8), weekly, five),
            aliases=aliases,
        )
        self.gates.adapters[("codex", credential_id)] = adapter
        return account, adapter

    def sample(self, adapter, weekly, reset, five=70):
        adapter.reading = UsageReading(True, self.allowance(reset, weekly, five))

    def weekly_sample(self, adapter, weekly, reset):
        adapter.reading = UsageReading(
            True,
            (UsageWindow("weekly", weekly, self.now, reset),),
            CodexWeeklyOnly(adapter.key, self.now),
        )

    def staged_sample(self, adapter, weekly, five_hour, weekly_reset, five_hour_reset):
        adapter.reading = UsageReading(
            True,
            (
                UsageWindow("weekly", weekly, self.now, weekly_reset),
                UsageWindow("five_hour", five_hour, self.now, five_hour_reset),
            ),
        )

    def staged_decision(self, *args, **kwargs):
        decision = self.evaluate(*args, **kwargs)
        [reading] = decision.readings
        return decision, reading.get("window_limits", {})

    def test_weekly_stages_replace_the_reserve_at_both_inclusive_boundaries(self):
        account, usage = self.subscription()
        account["token_budget"] = staged_budget(weekly_drains=([1440, 10], [720, 5]))
        reset = self.now + timedelta(hours=24, seconds=1)
        for time_left, weekly, target, allowed in (
            (timedelta(hours=24, seconds=1), 40, 40, False),
            (timedelta(hours=24), 10, 10, False),
            (timedelta(hours=13), 10, 10, False),
            (timedelta(hours=12), 10, 5, True),
        ):
            with self.subTest(time_left=time_left):
                self.now = reset - time_left
                self.sample(usage, weekly, reset)
                decision, limits = self.staged_decision()
                self.assertEqual(decision.allowed, allowed)
                self.assertEqual(limits["weekly"]["target_percent"], target)
                self.assertEqual(limits["weekly"]["drain_active"], target < 40)
                self.assertEqual(limits["five_hour"]["target_percent"], 20)
                self.assertEqual(
                    limits["weekly"]["next_change_at"],
                    (
                        reset - timedelta(hours={40: 24, 10: 12, 5: 0}[target])
                    ).isoformat(),
                )

    def test_five_hour_stages_overlap_independently_and_a_fresh_reset_restores_reserve(
        self,
    ):
        account, usage = self.subscription()
        account["token_budget"] = staged_budget(
            weekly_drains=([720, 5],),
            five_hour_drains=([90, 8], [15, 0]),
        )
        weekly_reset = self.now + timedelta(hours=3)
        short_reset = self.now + timedelta(minutes=90, seconds=1)
        for time_left, remaining, target, allowed in (
            (timedelta(minutes=90, seconds=1), 20, 20, False),
            (timedelta(minutes=90), 8, 8, False),
            (timedelta(minutes=15), 0.1, 0, True),
            (timedelta(minutes=14), 0, 0, False),
        ):
            with self.subTest(time_left=time_left):
                self.now = short_reset - time_left
                self.staged_sample(usage, 10, remaining, weekly_reset, short_reset)
                decision, limits = self.staged_decision()
                self.assertEqual(decision.allowed, allowed)
                self.assertTrue(limits["weekly"]["drain_active"])
                self.assertEqual(limits["weekly"]["target_percent"], 5)
                self.assertEqual(limits["five_hour"]["target_percent"], target)
                if target == 20:
                    self.assertEqual(
                        decision.next_check_at,
                        (self.now + timedelta(seconds=1)).isoformat(),
                    )

        self.now = short_reset
        self.assertEqual(self.evaluate().reasons, ("usage_stale",))
        self.staged_sample(
            usage, 10, 20, weekly_reset, short_reset + timedelta(hours=5)
        )
        decision, limits = self.staged_decision()
        self.assertEqual(decision.reasons, ("usage_reserve",))
        self.assertTrue(limits["weekly"]["drain_active"])
        self.assertEqual(limits["five_hour"]["target_percent"], 20)

    def test_shared_account_refill_survives_restart_and_later_stage(self):
        first, usage = self.subscription(aliases=(2,))
        alias, other_profile_usage = self.subscription(2, aliases=(1,))
        first["token_budget"] = staged_budget(
            weekly_drains=([720, 5],), five_hour_drains=([90, 8], [15, 0])
        )
        alias["token_budget"] = staged_budget(
            weekly_drains=([720, 2],), five_hour_drains=([90, 5], [15, 0])
        )
        first_profile = {
            **self.config,
            "accounts": [first],
            "runner_configuration_id": 1,
        }
        self.config.update(accounts=[alias], runner_configuration_id=2)
        weekly_reset = self.now + timedelta(hours=4)
        short_reset = self.now + timedelta(minutes=45)
        self.staged_sample(usage, 12, 10, weekly_reset, short_reset)
        self.assertTrue(
            self.gates.evaluate(
                first_profile, self.state, selected_accounts=[first]
            ).allowed
        )

        self.now += timedelta(seconds=1)
        corrected = short_reset + timedelta(minutes=5)
        self.staged_sample(other_profile_usage, 12, 25, weekly_reset, corrected)
        decision, limits = self.staged_decision(selected_accounts=[alias])
        self.assertTrue(decision.allowed)
        self.assertTrue(limits["weekly"]["drain_active"])
        self.assertEqual(
            limits["five_hour"]["suppressed_until"], short_reset.isoformat()
        )

        self.state = self.journal.load()
        self.gates = GateEvaluator(
            self.journal, clock=lambda: self.now, adapters=self.gates.adapters
        )
        self.config = first_profile
        self.now = short_reset - timedelta(seconds=1)
        self.staged_sample(usage, 12, 2, weekly_reset, corrected)
        decision, limits = self.staged_decision(selected_accounts=[first])
        self.assertEqual(decision.reasons, ("usage_reserve",))
        self.assertEqual(limits["five_hour"]["target_percent"], 20)
        self.assertEqual(
            limits["five_hour"]["suppressed_until"], short_reset.isoformat()
        )
        self.assertTrue(limits["weekly"]["drain_active"])
        self.assertEqual(limits["weekly"]["target_percent"], 5)

        self.now = short_reset
        self.assertEqual(self.evaluate().reasons, ("usage_stale",))
        self.staged_sample(
            usage, 12, 21, weekly_reset, short_reset + timedelta(hours=5)
        )
        decision, limits = self.staged_decision()
        self.assertTrue(decision.allowed)
        self.assertIsNone(limits["five_hour"]["suppressed_until"])
        self.assertTrue(limits["weekly"]["drain_active"])

    def test_refill_history_is_isolated_between_providers(self):
        codex, usage = self.subscription()
        codex["token_budget"] = staged_budget(weekly_drains=([720, 5],))
        claude = {**codex, "backend": "claude", "credential_id": 2}
        claude_usage = BoundUsage(usage.key, ())
        self.config["accounts"].append(claude)
        self.gates.adapters[("claude", 2)] = claude_usage
        reset = self.now + timedelta(hours=3)
        self.sample(usage, 10, reset)
        self.sample(claude_usage, 10, reset)
        self.assertTrue(self.evaluate().allowed)

        self.now += timedelta(seconds=1)
        self.sample(usage, 20, reset)
        self.sample(claude_usage, 10, reset)
        decision = self.evaluate(alternatives=True)
        self.assertEqual([row["backend"] for row in decision.accounts], ["claude"])
        self.assertEqual(
            decision.readings[0]["window_limits"]["weekly"]["suppressed_until"],
            reset.isoformat(),
        )
        self.assertTrue(decision.readings[1]["window_limits"]["weekly"]["drain_active"])

    def test_legacy_weekly_history_upgrades_by_account_without_suppressing_short_window(
        self,
    ):
        account, usage = self.subscription(2, aliases=(1,))
        account["token_budget"] = staged_budget(
            weekly_drains=([720, 5],), five_hour_drains=([90, 8],)
        )
        weekly_reset = self.now + timedelta(hours=8)
        short_reset = self.now + timedelta(minutes=45)
        self.state["gates"] = {
            "counts": {},
            "attempts": {},
            "waits": {},
            "weekly_drain_history": {
                "codex:1": {
                    "reset_at": weekly_reset.isoformat(),
                    "observed_at": (self.now - timedelta(seconds=1)).isoformat(),
                    "remaining_percent": 60,
                    "suppressed": True,
                },
            },
        }
        self.journal.save(self.state)
        self.state = self.journal.load()
        self.staged_sample(usage, 10, 10, weekly_reset, short_reset)
        decision, limits = self.staged_decision()
        self.assertEqual(decision.reasons, ("usage_reserve",))
        self.assertEqual(limits["weekly"]["suppressed_until"], weekly_reset.isoformat())
        self.assertTrue(limits["five_hour"]["drain_active"])
        self.assertNotIn("weekly_drain_history", self.journal.load()["gates"])
        self.assertNotIn(usage.key, repr(decision.report_data()))

    def test_fresh_weekly_refill_is_recorded_when_short_window_is_stale(self):
        account, usage = self.subscription()
        account["token_budget"] = staged_budget(weekly_drains=([720, 5], [60, 0]))
        reset = self.now + timedelta(hours=2)
        self.sample(usage, 10, reset)
        self.assertTrue(self.evaluate().allowed)

        self.now += timedelta(minutes=5)
        previous_short = usage.reading.windows[1]
        usage.reading = UsageReading(
            True, (UsageWindow("weekly", 50, self.now, reset), previous_short)
        )
        decision, limits = self.staged_decision()
        self.assertEqual(decision.reasons, ("usage_stale",))
        self.assertNotIn("five_hour", limits)
        self.assertEqual(limits["weekly"]["suppressed_until"], reset.isoformat())

        self.now = reset - timedelta(minutes=15)
        self.sample(usage, 10, reset)
        decision, limits = self.staged_decision()
        self.assertEqual(decision.reasons, ("usage_reserve",))
        self.assertEqual(limits["weekly"]["target_percent"], 40)

    def test_omitted_reserves_still_require_fresh_telemetry_and_nonzero_allowance(self):
        account, usage = self.subscription()
        account["token_budget"] = staged_budget(weekly=None, five_hour=None)
        reset = self.now + timedelta(hours=3)
        self.sample(usage, 0.1, reset, five=0.1)
        initial = self.evaluate()
        self.assertTrue(initial.allowed)
        self.gates.prepare_claim(self.state, "owned", initial)
        self.gates.record_claim(self.state, "owned", account)
        self.sample(usage, 0.1, reset, five=0)
        self.assertEqual(
            self.evaluate(checkpoint="model", run_id="owned").reasons,
            ("usage_reserve",),
        )
        self.assertTrue(
            self.evaluate(checkpoint="periodic", run_id="owned").permits_active_prompt
        )

        usage.reading = replace(usage.reading, windows=usage.reading.windows[:1])
        self.assertEqual(
            self.evaluate(checkpoint="model", run_id="owned").reasons,
            ("usage_missing",),
        )
        self.now += timedelta(minutes=5)
        self.weekly_sample(usage, 0.1, reset)
        self.assertTrue(self.evaluate(checkpoint="model", run_id="owned").allowed)
        self.now += timedelta(minutes=5)
        self.assertEqual(
            self.evaluate(checkpoint="model", run_id="owned").reasons, ("usage_stale",)
        )

    def test_weekly_only_codex_rejects_short_drains_even_at_zero_reserve(self):
        account, usage = self.subscription()
        account["token_budget"] = staged_budget(
            five_hour=0, five_hour_drains=([10, 0],)
        )
        self.weekly_sample(usage, 55, self.now + timedelta(hours=3))
        decision, limits = self.staged_decision()
        self.assertEqual(decision.reasons, ("usage_reserve",))
        self.assertTrue(decision.permits_active_prompt)
        self.assertEqual(decision.readings[0]["status"], "conflict")
        self.assertEqual(decision.readings[0]["window_capability"], "weekly_only")
        self.assertFalse(limits)

    def test_codex_weekly_only_requires_capability_and_balance_from_the_same_read(self):
        account, usage = self.subscription()
        account["token_budget"] = staged_budget(five_hour=None)
        self.weekly_sample(usage, 55, self.now + timedelta(hours=3))
        usage.reading = replace(
            usage.reading,
            codex_weekly_only=CodexWeeklyOnly(
                usage.key, self.now - timedelta(seconds=1)
            ),
        )
        decision, limits = self.staged_decision()
        self.assertEqual(decision.reasons, ("usage_invalid",))
        self.assertEqual(decision.readings[0]["windows"], [])
        self.assertFalse(limits)

    def test_confirmed_weekly_only_retains_reserve_drain_refill_and_reset(self):
        account, usage = self.subscription()
        account["token_budget"]["five_hour_remaining_percent"] = 0
        reset = self.now + timedelta(hours=25)
        self.weekly_sample(usage, 40, reset)
        usual = self.evaluate(selected_accounts=[account])
        self.assertEqual(usual.reasons, ("usage_reserve",))
        self.assertFalse(usual.readings[0]["weekly_drain"]["active"])

        self.now += timedelta(hours=1)
        self.weekly_sample(usage, 35, reset)
        draining = self.evaluate(selected_accounts=[account])
        self.assertTrue(draining.allowed)
        [reading] = draining.report_data()["readings"]
        self.assertEqual(reading["window_capability"], "weekly_only")
        self.assertEqual([row["window_id"] for row in reading["windows"]], ["weekly"])
        self.assertTrue(reading["weekly_drain"]["active"])
        self.assertNotIn(usage.key, repr(draining.report_data()))

        self.now += timedelta(seconds=1)
        account["token_budget"]["five_hour_remaining_percent"] = 10
        self.weekly_sample(usage, 100, reset)
        conflict = self.evaluate()
        self.assertEqual(conflict.reasons, ("usage_reserve",))
        self.assertEqual(conflict.readings[0]["status"], "conflict")
        self.assertNotIn("weekly_drain", conflict.readings[0])

        self.now += timedelta(seconds=1)
        account["token_budget"]["five_hour_remaining_percent"] = 0
        self.weekly_sample(usage, 35, reset)
        self.state = self.journal.load()
        refill = self.evaluate()
        self.assertEqual(refill.reasons, ("usage_reserve",))
        self.assertEqual(
            refill.readings[0]["weekly_drain"]["suppressed_until"], reset.isoformat()
        )

        self.now = reset
        self.assertEqual(self.evaluate().reasons, ("usage_stale",))
        self.weekly_sample(usage, 41, reset + timedelta(days=7))
        replenished = self.evaluate()
        self.assertTrue(replenished.allowed)
        self.assertFalse(replenished.readings[0]["weekly_drain"]["active"])
        self.assertNotIn("suppressed_until", replenished.readings[0]["weekly_drain"])

        self.now += timedelta(days=6)
        self.weekly_sample(usage, 5, reset + timedelta(days=7))
        target = self.evaluate()
        self.assertEqual(target.reasons, ("usage_reserve",))
        self.assertTrue(target.readings[0]["weekly_drain"]["active"])

    def test_confirmed_weekly_only_refuses_incompatible_reserve_and_evidence(self):
        account, usage = self.subscription(hours=0)
        reset = self.now + timedelta(days=1)
        self.weekly_sample(usage, 80, reset)
        conflict = self.evaluate()
        self.assertFalse(conflict.allowed)
        self.assertFalse(conflict.accounts)
        self.assertEqual(conflict.reasons, ("usage_reserve",))
        self.assertEqual(conflict.readings[0]["status"], "conflict")
        self.assertEqual(conflict.readings[0]["window_capability"], "weekly_only")
        self.assertNotIn("weekly_drain", conflict.readings[0])

        account["token_budget"]["five_hour_remaining_percent"] = False
        invalid = self.evaluate()
        self.assertEqual(invalid.reasons, ("usage_invalid",))
        self.assertNotIn("window_capability", invalid.readings[0])

        account["token_budget"]["five_hour_remaining_percent"] = 0
        good = usage.reading
        expired = self.now - timedelta(minutes=5)
        wrong_account = CodexWeeklyOnly("b" * 64, self.now)
        different_read = CodexWeeklyOnly(usage.key, self.now - timedelta(seconds=1))
        stale_proof = CodexWeeklyOnly(usage.key, expired)
        stale_weekly = replace(good.windows[0], observed_at=expired)
        for reading, status in (
            (replace(good, codex_weekly_only=wrong_account), "invalid"),
            (replace(good, windows=self.allowance(reset, 80)), "invalid"),
            (replace(good, codex_weekly_only=different_read), "invalid"),
            (replace(good, codex_weekly_only=stale_proof), "stale"),
            (replace(good, windows=(stale_weekly,)), "stale"),
        ):
            with self.subTest(reading=reading):
                usage.reading = reading
                decision = self.evaluate()
                self.assertEqual(decision.reasons, (f"usage_{status}",))
                self.assertNotIn("window_capability", decision.readings[0])

    def test_weekly_only_capability_is_scoped_to_the_bound_account_and_live_read(self):
        first, usage = self.subscription(aliases=(2,), hours=0)
        alias, shared = self.subscription(2, aliases=(1,), hours=0)
        separate, unrelated = self.subscription(3, key="e" * 64, hours=0)
        for account in (first, alias, separate):
            account["token_budget"]["five_hour_remaining_percent"] = 0
        reset = self.now + timedelta(days=1)
        self.weekly_sample(usage, 80, reset)
        unrelated.reading = UsageReading(True, self.allowance(reset, weekly=80)[:1])

        eligible = self.evaluate(
            selected_accounts=[first, alias, separate], alternatives=True
        )
        self.assertTrue(eligible.allowed)
        self.assertEqual([row["credential_id"] for row in eligible.accounts], [1, 2])
        self.assertEqual(
            [row["status"] for row in eligible.readings], ["ready", "ready", "missing"]
        )
        self.assertNotIn("window_capability", eligible.readings[2])
        self.assertFalse(shared.calls)
        self.gates.prepare_claim(self.state, "owned", eligible)
        self.gates.record_claim(self.state, "owned", first)

        self.now += timedelta(seconds=1)
        usage.reading = UsageReading(True, self.allowance(reset, weekly=40)[:1])
        missing = self.evaluate(
            checkpoint="model", run_id="owned", selected_accounts=[first]
        )
        self.assertEqual(missing.reasons, ("usage_missing",))
        self.assertNotIn("window_capability", missing.readings[0])

        usage.key = unrelated.key
        self.weekly_sample(usage, 80, reset)
        replaced = self.evaluate(
            checkpoint="model", run_id="owned", selected_accounts=[first]
        )
        self.assertEqual(replaced.reasons, ("usage_selection_changed",))
        self.assertNotIn("window_capability", replaced.readings[0])

    def test_two_selected_aliases_bind_separately_and_read_shared_allowance_once(self):
        implementation, first = self.subscription(aliases=(2,))
        review, second = self.subscription(2, aliases=(1,))
        other, unrelated = self.subscription(3, key="a" * 64)
        decision = self.evaluate(selected_accounts=[implementation, review])
        self.assertTrue(decision.allowed)
        self.assertEqual([row["credential_id"] for row in decision.accounts], [1, 2])
        self.assertEqual(len({row["subscription_key"] for row in decision.accounts}), 1)
        self.assertEqual(len(first.calls) + len(second.calls), 1)
        self.assertFalse(unrelated.calls)
        self.assertEqual(other["credential_id"], 3)

    def test_refill_survives_restart_and_shared_budget_is_independent(self):
        first, usage = self.subscription()
        other, other_usage = self.subscription(2, key="e" * 64)
        reset = self.now + timedelta(hours=8)
        draining = self.evaluate(selected_accounts=[first])
        self.assertTrue(draining.allowed)
        self.assertTrue(draining.readings[0]["weekly_drain"]["active"])
        self.assertFalse(other_usage.calls)
        self.now += timedelta(seconds=1)
        self.sample(usage, 100, reset)
        self.assertEqual(
            self.evaluate(selected_accounts=[first]).readings[0]["weekly_drain"][
                "suppressed_until"
            ],
            reset.isoformat(),
        )
        self.state = self.journal.load()
        self.gates = GateEvaluator(
            self.journal, clock=lambda: self.now, adapters=self.gates.adapters
        )
        self.now += timedelta(seconds=1)
        self.sample(usage, 40, reset)
        both = self.evaluate(selected_accounts=[first, other], alternatives=True)
        self.assertTrue(both.allowed)
        self.assertEqual([row["credential_id"] for row in both.accounts], [2])
        self.assertEqual([row["status"] for row in both.readings], ["reserve", "ready"])
        self.assertNotIn("f" * 64, repr(both.data()))
        self.assertNotIn("e" * 64, repr(both.data()))

    def test_refill_uses_existing_history_after_replacement_and_legacy_upgrade(self):
        first, usage = self.subscription(3, aliases=(1, 2))
        reset = self.now + timedelta(hours=8)
        prior = {
            "reset_at": reset.isoformat(),
            "observed_at": (self.now - timedelta(seconds=1)).isoformat(),
            "remaining_percent": 35,
            "suppressed": False,
        }
        self.state["gates"] = {
            "counts": {},
            "attempts": {},
            "waits": {},
            "weekly_drain_history": {
                "codex:1": prior,
                "codex:2": {**prior, "suppressed": True},
            },
        }
        self.sample(usage, 40, reset)
        self.assertEqual(
            self.evaluate(selected_accounts=[first]).reasons, ("usage_reserve",)
        )
        self.assertEqual(
            list(self.journal.load()["gates"]["weekly_drain_history"]),
            ["subscription:codex:" + usage.key],
        )
        self.config["accounts"].remove(first)
        replacement, renewed = self.subscription(4, aliases=(1, 2, 3))
        self.sample(renewed, 40, reset)
        self.assertEqual(
            self.evaluate(selected_accounts=[replacement]).reasons, ("usage_reserve",)
        )

    def test_unrelated_ollama_skips_unverified_or_blocked_subscription(self):
        account, usage = self.subscription()
        account["subscription_verified"] = False
        ollama = {"backend": "opencode", "credential_id": 4, "token_budget": None}
        self.config["accounts"].append(ollama)
        decision = self.evaluate(selected_accounts=[account, ollama], alternatives=True)
        self.assertTrue(decision.allowed)
        self.assertEqual(
            decision.accounts, ({"backend": "opencode", "credential_id": 4},)
        )
        self.assertEqual(
            [row["status"] for row in decision.readings], ["unverified", "unsupported"]
        )
        self.assertFalse(usage.calls)
        self.assertEqual(
            self.evaluate(selected_accounts=[account]).reasons, ("usage_unverified",)
        )
        self.assertTrue(self.evaluate(selected_accounts=[ollama]).allowed)

    def test_claim_excludes_blocked_route_but_keeps_other_workflows(self):
        from .test_shared_dispatch import (
            ReadyLifecycle,
            SharedQueue,
            candidate,
            profile,
        )

        account, usage = self.subscription(credential_id=3, hours=0)
        ollama = {"backend": "opencode", "credential_id": 4, "token_budget": None}
        self.config["accounts"].append(ollama)
        codex_profile = profile(1, "codex", account["credential_id"], 1)
        ollama_profile = profile(1, "opencode", ollama["credential_id"], 2)
        self.config.update(
            runner_configuration_id=1,
            credentials=codex_profile["credentials"] + ollama_profile["credentials"],
            projects=codex_profile["projects"] + ollama_profile["projects"],
        )
        queue = SharedQueue(
            [self.config],
            [candidate(71, 1, [1]), candidate(72, 2, [1], workflow="review")],
        )
        lifecycle = ReadyLifecycle()
        controller = Controller(
            queue,
            self.journal,
            gates=self.gates,
            backends=SimpleNamespace(usage_adapters=lambda _: {}),
            lifecycle_factory=lambda *_, **__: lifecycle,
        )

        self.assertEqual(controller.cycle(self.state, queue.configuration()), "claimed")
        self.assertEqual(len(usage.calls), 1)
        [payload] = queue.claims
        self.assertEqual(payload["item_id"], 72)
        self.assertEqual(lifecycle.selected.workflow, "review")
        run_id = payload["run_id"]
        self.assertEqual(
            self.state["gates"]["attempt_accounts"][run_id],
            [{"backend": "opencode", "credential_id": 4}],
        )

    def test_scoped_report_bound_does_not_limit_the_admissible_accounts(self):
        accounts = [
            {"backend": "opencode", "credential_id": ref} for ref in range(1, 160)
        ]
        self.config["accounts"] = accounts
        result = self.evaluate(selected_accounts=accounts, alternatives=True)
        self.assertTrue(result.allowed)
        self.assertEqual(len(result.accounts), 159)
        report = result.report_data()
        self.assertLessEqual(len(report["readings"]), 128)
        self.assertLessEqual(
            len(json.dumps({"report": report}).encode()), MAX_GATE_REPORT_BYTES
        )
        self.gates.prepare_claim(self.state, "all-eligible", result)
        self.assertEqual(len(self.state["gates"]["pending_claim"]["accounts"]), 159)

    def test_idle_refresh_is_scoped_and_captures_refill_without_claiming(self):
        from .test_shared_dispatch import ReadyLifecycle, SharedQueue

        account, usage = self.subscription()
        _, unrelated = self.subscription(2, key="e" * 64)
        reset = self.now + timedelta(hours=8)
        self.config.update(runner_configuration_id=1, credentials=[])
        queue = SharedQueue([self.config], [])
        queue.usage_credential_ids = [account["credential_id"]]
        controller = Controller(
            queue,
            self.journal,
            gates=self.gates,
            backends=SimpleNamespace(usage_adapters=lambda _: {}),
            lifecycle_factory=lambda *_, **__: ReadyLifecycle(),
        )

        self.assertEqual(controller.cycle(self.state, queue.configuration()), "wait")
        self.assertTrue(
            self.state["gates"]["checkpoint"]["readings"][0]["weekly_drain"]["active"]
        )
        self.assertEqual(self.state["gates"]["checkpoint"]["checkpoint"], "idle")
        self.sample(usage, 100, reset)
        self.assertEqual(controller.cycle(self.state, queue.configuration()), "wait")
        self.assertEqual(len(usage.calls), 1)
        self.now += timedelta(seconds=150)
        self.sample(usage, 100, reset)
        self.assertEqual(controller.cycle(self.state, queue.configuration()), "wait")
        self.assertEqual(len(usage.calls), 2)
        self.assertEqual(
            self.state["gates"]["checkpoint"]["readings"][0]["weekly_drain"][
                "suppressed_until"
            ],
            reset.isoformat(),
        )
        self.assertFalse(unrelated.calls)
        self.assertFalse(
            any(path.endswith("/runs/claim/") for _, path, _ in queue.calls)
        )
        self.sample(usage, 40, reset)
        self.assertEqual(
            self.evaluate(selected_accounts=[account]).reasons, ("usage_reserve",)
        )

    def test_idle_refresh_records_a_shared_drain_with_different_runner_policies(self):
        from .test_shared_dispatch import ReadyLifecycle, SharedQueue

        account, usage = self.subscription()
        account["token_budget"] = staged_budget(five_hour_drains=([90, 5],))
        self.config.update(runner_configuration_id=1, credentials=[])
        other = deepcopy(self.config)
        other.update(runner_configuration_id=2, revision="other profile")
        other["accounts"][0]["token_budget"] = staged_budget()
        queue = SharedQueue([self.config, other], [])
        queue.usage_credential_ids = [account["credential_id"]]
        controller = Controller(
            queue,
            self.journal,
            gates=self.gates,
            backends=SimpleNamespace(usage_adapters=lambda _: {}),
            lifecycle_factory=lambda *_, **__: ReadyLifecycle(),
        )
        weekly_reset = self.now + timedelta(days=1)
        short_reset = self.now + timedelta(minutes=80)
        self.staged_sample(usage, 60, 10, weekly_reset, short_reset)
        self.assertEqual(controller.cycle(self.state, queue.configuration()), "wait")
        self.assertEqual(len(usage.calls), 1)

        self.now += timedelta(minutes=3)
        self.staged_sample(usage, 60, 15, weekly_reset, short_reset)
        self.assertEqual(controller.cycle(self.state, queue.configuration()), "wait")
        self.assertEqual(len(usage.calls), 2)
        self.assertFalse(queue.claims)
        decision, limits = self.staged_decision()
        self.assertEqual(decision.reasons, ("usage_reserve",))
        self.assertEqual(
            limits["five_hour"]["suppressed_until"], short_reset.isoformat()
        )

    def test_idle_refresh_wakes_for_each_shared_account_stage_then_backs_off_after_stale_reset(
        self,
    ):
        from .test_shared_dispatch import ReadyLifecycle, SharedQueue

        account, usage = self.subscription()
        account["token_budget"] = staged_budget(five_hour_drains=([2, 5],))
        self.config.update(
            runner_configuration_id=1, credentials=[], revision="earlier"
        )
        self.config["global"]["polling_interval_seconds"] = 86400
        other = deepcopy(self.config)
        other.update(runner_configuration_id=2, revision="later")
        other["accounts"][0]["token_budget"] = staged_budget(five_hour_drains=([1, 7],))
        queue = SharedQueue([self.config, other], [])
        queue.usage_credential_ids = [account["credential_id"]]
        queue.configuration_document["global"]["polling_interval_seconds"] = 86400
        stop = Event()
        controller = Controller(
            queue,
            self.journal,
            stop,
            gates=self.gates,
            backends=SimpleNamespace(usage_adapters=lambda _: {}),
            lifecycle_factory=lambda *_, **__: ReadyLifecycle(),
        )
        weekly_reset = self.now + timedelta(days=1)
        short_reset = self.now + timedelta(seconds=150)
        self.staged_sample(usage, 60, 15, weekly_reset, short_reset)
        delays = []

        def wait(seconds):
            delays.append(seconds)
            self.now += timedelta(seconds=seconds)
            if self.now < short_reset:
                self.staged_sample(usage, 60, 15, weekly_reset, short_reset)
            if len(delays) == 4:
                stop.set()

        with (
            patch.object(
                controller, "probe", side_effect=lambda _: queue.configuration()
            ),
            patch.object(stop, "wait", side_effect=wait),
            patch.object(queue, "gate_report", wraps=queue.gate_report) as published,
        ):
            controller.run()

        self.assertEqual(delays, [30, 60, 60, 150])
        self.assertEqual(len(usage.calls), 4)
        self.assertFalse(queue.claims)
        reports = [call.args[0] for call in published.call_args_list]
        targets = [
            report["readings"][0]
            .get("window_limits", {})
            .get("five_hour", {})
            .get("target_percent")
            for report in reports
        ]
        self.assertEqual(targets, [20, 20, 5, 20, 5, 7, None, None])
        self.assertEqual(
            [report["reasons"] for report in reports[-2:]],
            [["usage_stale"], ["usage_stale"]],
        )

    def test_per_account_zero_target_and_zero_hours(self):
        account, usage = self.subscription(target=0, weekly=0.1, five=10)
        self.assertEqual(
            self.evaluate(selected_accounts=[account]).reasons, ("usage_reserve",)
        )
        reset = self.now + timedelta(hours=8)
        self.sample(usage, 0.1, reset)
        self.assertTrue(self.evaluate(selected_accounts=[account]).allowed)
        self.sample(usage, 0, reset)
        self.assertEqual(
            self.evaluate(selected_accounts=[account]).reasons, ("usage_reserve",)
        )
        account["token_budget"]["drain_at_hours"] = 0
        no_drain = self.evaluate(selected_accounts=[account])
        self.assertEqual(no_drain.reasons, ("usage_reserve",))
        self.assertNotIn("weekly_drain", no_drain.readings[0])

    def test_budget_blocks_bad_readings_and_retains_running_prompt_below_reserve(self):
        account, usage = self.subscription()
        allowed = self.evaluate(selected_accounts=[account])
        self.gates.prepare_claim(self.state, "owned", allowed)
        self.gates.record_claim(self.state, "owned", account)
        reset = self.now + timedelta(hours=8)
        good = self.allowance(reset)
        for reading, reason in (
            (UsageReading(False), "usage_unsupported"),
            (UsageReading(True, good[:1]), "usage_missing"),
            (UsageReading(True, good + good[:1]), "usage_invalid"),
            (
                UsageReading(
                    True, (UsageWindow("weekly", 90, self.now, None), good[1])
                ),
                "usage_invalid",
            ),
            (
                UsageReading(
                    True,
                    (
                        UsageWindow(
                            "weekly", 90, self.now - timedelta(minutes=5), reset
                        ),
                        good[1],
                    ),
                ),
                "usage_stale",
            ),
        ):
            with self.subTest(reason=reason):
                usage.reading = reading
                self.assertEqual(
                    self.evaluate(
                        checkpoint="model", run_id="owned", selected_accounts=[account]
                    ).reasons,
                    (reason,),
                )
        self.sample(usage, 5, reset)
        periodic = self.evaluate(
            checkpoint="periodic", run_id="owned", selected_accounts=[account]
        )
        self.assertEqual(periodic.reasons, ("usage_reserve",))
        self.assertTrue(periodic.permits_active_prompt)
        usage.key = "x" * 64
        different = self.evaluate(
            checkpoint="periodic", run_id="owned", selected_accounts=[account]
        )
        self.assertEqual(different.reasons, ("usage_selection_changed",))
        self.assertFalse(different.permits_active_prompt)
