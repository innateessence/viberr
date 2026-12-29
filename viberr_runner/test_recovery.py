import copy
from datetime import timedelta
from importlib.util import find_spec
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from uuid import uuid4
from unittest.mock import patch

from .client import AmbiguousRequest, NotFoundError
from .controller import Controller
from .gates import GateEvaluator, UsageReading
from .journal import ControllerLocked, Journal
from .native_contract import digest
from .processes import ProcessTracker, current_tracker, popen, reaped, group_alive
from .recovery import (
    DurableClient,
    RecoveryCoordinator,
    ReconciliationRequired,
    check_native_acknowledgement,
    verify_claim_identity,
)
from .reference_docs import withheld_catalog_snapshot
from .test_gates import CONFIG, NOW
from .backend_registry import BackendRegistry
from .gates import UsageWindow


class Queue:
    def __init__(self):
        self.calls, self.results = [], {}
        self.remote, self.claim_response = None, None
        self.lost = False
        self.configuration_document = copy.deepcopy(CONFIG)

    def request(self, method, path, payload=None, **limits):
        self.calls.append((method, path, copy.deepcopy(payload)))
        if method == "GET" and ("/operations/" in path or "/handoff/" in path):
            operation = path.rstrip("/").split("/")[-1]
            if operation not in self.results:
                raise NotFoundError()
            return (
                {"response": self.results[operation]}
                if "/operations/" in path
                else self.results[operation]
            )
        if path.endswith("/runs/claim/"):
            if payload.get("settle_empty") and self.claim_response is None:
                self.claim_response = {
                    "run": {"id": payload["run_id"], "state": "empty"}
                }
            elif self.claim_response is None:
                self.claim_response = {
                    "run": {"id": payload["run_id"], "state": "active"},
                    "item": {"claim_token": "claim"},
                }
                self.remote = copy.deepcopy(self.claim_response)
            result = self.claim_response
        elif payload and "operation_id" in payload:
            result = self.results.setdefault(
                payload["operation_id"], {"context": {"id": str(uuid4())}}
            )
        else:
            result = {}
        if self.lost:
            self.lost = False
            raise AmbiguousRequest()
        return result

    def reconcile(self, run_id):
        if self.remote is None or self.remote["run"]["id"] != run_id:
            raise NotFoundError()
        return copy.deepcopy(self.remote)

    def configuration(self):
        return copy.deepcopy(self.configuration_document)

    def gate_report(self, report):
        return {}


class RecoveryFixture:
    def create_recovery(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "journal"
        self.journal = Journal(self.path)
        self.journal.__enter__()
        self.addCleanup(self.journal.__exit__)
        self.state = self.journal.load()
        self.client = Queue()
        self.gates = GateEvaluator(self.journal, clock=lambda: NOW)
        self.recovery = RecoveryCoordinator(self.client, self.journal, self.gates)
        self.run_id = str(uuid4())

    def pending_claim(self):
        decision = self.gates.evaluate(copy.deepcopy(CONFIG), self.state)
        self.gates.prepare_claim(self.state, self.run_id, decision)
        self.journal.prepare(
            self.state,
            self.run_id,
            "claim",
            {"run_id": self.run_id, "configuration_revision": "test"},
        )

    def owned(self):
        self.pending_claim()
        result = self.client.request(
            "POST", "/api/v1/runner/runs/claim/", self.state["operation"]["payload"]
        )
        self.recovery.accept_claim(self.state, result)
        return result


class RecoveryTests(RecoveryFixture, unittest.TestCase):
    def setUp(self):
        self.create_recovery()

    def test_withheld_catalog_fences_checkpoint_and_never_rehydrates_on_reconcile(self):
        owned = self.owned()
        approved_url = "https://reference.example.com/guide"
        frozen = {
            "execution_kind": "native",
            "issue_intake_required": True,
            "documentation_access_version": 1,
            "project_id": 2,
            "documentation_urls": [approved_url],
            "effective": {
                "implementation_instructions": f"Read {approved_url}",
                "factory": {
                    "roles": {
                        "intake": {
                            "instructions": f"Inspect {approved_url}",
                            "model": "fixture",
                        }
                    }
                },
            },
        }
        visible = withheld_catalog_snapshot(frozen)
        owned["run"]["configuration_snapshot"] = frozen
        original = copy.deepcopy(owned["run"])
        withheld = {
            **original,
            "configuration_snapshot": visible,
            "documentation_catalog_withheld": digest(frozen),
        }
        self.client.remote["run"] = withheld
        controller = Controller(self.client, self.journal, gates=self.gates)
        controller.state = self.state
        self.assertFalse(
            controller.checkpoint(
                verify_authority=lambda: self.fail("Unexpected stage authorization")
            )
        )
        self.assertEqual(self.journal.load()["run"]["run"], withheld)
        self.assertEqual(original["configuration_snapshot"], frozen)

        self.client.remote["run"] = {**original, "state": "completed"}
        self.recovery.reconcile(self.state)
        self.assertEqual(self.state["run"]["run"], {**withheld, "state": "completed"})
        self.assertNotIn(approved_url, self.journal.path.read_text())

        for altered in (
            {**withheld, "documentation_catalog_withheld": "0" * 64},
            {**withheld, "configuration_snapshot": {**visible, "project_id": 3}},
            {
                **withheld,
                "configuration_snapshot": {**visible, "effective": frozen["effective"]},
            },
            {**withheld, "configuration_snapshot": frozen},
            {**original, "configuration_snapshot": visible},
        ):
            with (
                self.subTest(altered=altered),
                self.assertRaises(ReconciliationRequired),
            ):
                verify_claim_identity(original, altered)

    def test_withheld_evidence_requires_exact_digest_and_owned_operation_scope(
        self,
    ):
        claim_token, operation = str(uuid4()), str(uuid4())
        payload = {"state": "exited"}
        record = {
            "operation_id": operation,
            "kind": "native_termination",
            "payload": payload,
        }
        snapshot = {
            "execution_kind": "native",
            "issue_intake_required": True,
            "documentation_access_version": 1,
            "documentation_urls": ["https://docs.example.net/exited"],
        }
        state = {
            "run": {
                "run": {"id": self.run_id, "configuration_snapshot": snapshot},
                "item": {"source": "github", "claim_token": claim_token},
            },
            "request": {
                "path": f"/api/v1/runner/runs/{self.run_id}/artifacts/",
                "payload": {
                    "operation_id": operation,
                    "kind": "native_termination",
                    "claim_token": claim_token,
                    "data": payload,
                },
            },
        }
        masked = {
            "operation_id": operation,
            "kind": "native_termination",
            "data": None,
            "withheld_digest": digest(payload),
        }
        self.assertIs(
            check_native_acknowledgement(
                state, self.run_id, claim_token, record, {"evidence": masked}
            ),
            state["request"],
        )
        for change in (
            {"operation_id": str(uuid4())},
            {"kind": "native_agent"},
            {"withheld_digest": "0" * 64},
            {"withheld_digest": None},
            {"data": payload},
        ):
            with self.subTest(change=change), self.assertRaises(ReconciliationRequired):
                check_native_acknowledgement(
                    state,
                    self.run_id,
                    claim_token,
                    record,
                    {"evidence": {**masked, **change}},
                )
        with self.assertRaises(ReconciliationRequired):
            check_native_acknowledgement(
                state, self.run_id, str(uuid4()), record, {"evidence": masked}
            )
        del snapshot["documentation_urls"]
        with self.assertRaises(ReconciliationRequired):
            check_native_acknowledgement(
                state, self.run_id, claim_token, record, {"evidence": masked}
            )
        private = {
            "execution_kind": "native",
            "fix_intent": "private",
            "effective": {"implementation_instructions": "Read the guide."},
        }
        for source in ("manual", "github"):
            frozen = (
                {**private, "issue_intake_required": True}
                if source == "github"
                else private
            )
            state["run"]["item"].update(id=41, source=source)
            state["run"]["run"].update(
                item_id=41,
                configuration_snapshot=withheld_catalog_snapshot(frozen),
                documentation_catalog_withheld=digest(frozen),
            )
            with self.subTest(source=source):
                check_native_acknowledgement(
                    state, self.run_id, claim_token, record, {"evidence": masked}
                )
                state["request"]["payload"]["kind"] = "verified_delivery"
                with self.assertRaises(ReconciliationRequired):
                    check_native_acknowledgement(
                        state,
                        self.run_id,
                        claim_token,
                        {**record, "kind": "verified_delivery"},
                        {"evidence": {**masked, "kind": "verified_delivery"}},
                    )
                state["request"]["payload"]["kind"] = record["kind"]
        state["run"]["run"]["documentation_catalog_withheld"] = "invalid"
        with self.assertRaises(ReconciliationRequired):
            check_native_acknowledgement(
                state, self.run_id, claim_token, record, {"evidence": masked}
            )

    def test_private_manual_instruction_hold_fences_and_retains_the_exact_projection(
        self,
    ):
        owned = self.owned()
        owned["item"].update(id=41, source="manual")
        unsafe_instruction = "Use https://docs.example.net/fixture-control-token."
        frozen = {
            "execution_kind": "native",
            "fix_intent": "private",
            "project_id": 2,
            "effective": {"implementation_instructions": unsafe_instruction},
        }
        owned["run"].update(item_id=41, configuration_snapshot=frozen)
        original, item = copy.deepcopy(owned["run"]), copy.deepcopy(owned["item"])
        visible = withheld_catalog_snapshot(frozen)
        withheld = {
            **original,
            "configuration_snapshot": visible,
            "documentation_catalog_withheld": digest(frozen),
        }
        self.client.remote = {"run": withheld, "item": {"id": 41, "source": "manual"}}
        controller = Controller(self.client, self.journal, gates=self.gates)
        controller.state = self.state
        self.assertFalse(
            controller.checkpoint(
                checkpoint="periodic",
                resume=True,
                verify_authority=lambda: self.fail("Unexpected resume authorization"),
            )
        )
        self.assertEqual(self.journal.load()["run"]["run"], withheld)
        self.assertNotIn(unsafe_instruction, self.journal.path.read_text())
        refreshed = self.journal.load()
        self.client.remote["run"] = original
        self.recovery.reconcile(refreshed)
        self.assertEqual(refreshed["run"]["run"], withheld)
        self.assertEqual(refreshed["run"]["item"]["claim_token"], item["claim_token"])
        self.assertNotIn(unsafe_instruction, self.journal.path.read_text())

        for changed_run, changed_item in (
            ({**withheld, "documentation_catalog_withheld": "0" * 64}, item),
            ({**withheld, "configuration_snapshot": frozen}, item),
            (
                {**withheld, "configuration_snapshot": {**visible, "project_id": 3}},
                item,
            ),
            (withheld, {**item, "source": "github"}),
            (withheld, {**item, "id": 42}),
        ):
            with (
                self.subTest(changed_run=changed_run, changed_item=changed_item),
                self.assertRaises(ReconciliationRequired),
            ):
                verify_claim_identity(
                    original, changed_run, saved_item=item, current_item=changed_item
                )

    def test_instruction_hold_requires_original_private_manual_claim_with_instructions(
        self,
    ):
        item = {"id": 41, "source": "manual"}
        base = {"execution_kind": "native", "fix_intent": "private"}
        for snapshot in (
            base,
            {
                **base,
                "fix_intent": "publish",
                "effective": {"implementation_instructions": "Read the guide."},
            },
        ):
            run = {"id": self.run_id, "item_id": 41, "configuration_snapshot": snapshot}
            withheld = {
                **run,
                "configuration_snapshot": withheld_catalog_snapshot(snapshot),
                "documentation_catalog_withheld": digest(snapshot),
            }
            with (
                self.subTest(snapshot=snapshot),
                self.assertRaises(ReconciliationRequired),
            ):
                verify_claim_identity(run, withheld, saved_item=item, current_item=item)
        snapshot = {
            **base,
            "effective": {"implementation_instructions": "Read the guide."},
        }
        withheld = {
            "id": self.run_id,
            "item_id": 41,
            "configuration_snapshot": withheld_catalog_snapshot(snapshot),
            "documentation_catalog_withheld": digest(snapshot),
        }
        with self.assertRaises(ReconciliationRequired):
            verify_claim_identity(withheld, withheld, current_item=item)

    def test_initial_private_github_instruction_hold_requires_unchanged_item_source(
        self,
    ):
        item = {"id": 41, "source": "github"}
        snapshot = {
            "execution_kind": "native",
            "fix_intent": "private",
            "issue_intake_required": True,
            "effective": {"implementation_instructions": "Read the guide."},
        }
        run = {"id": self.run_id, "item_id": 41, "configuration_snapshot": snapshot}
        withheld = {
            **run,
            "configuration_snapshot": withheld_catalog_snapshot(snapshot),
            "documentation_catalog_withheld": digest(snapshot),
        }
        self.assertEqual(
            verify_claim_identity(run, withheld, saved_item=item, current_item=item),
            withheld,
        )
        with self.assertRaises(ReconciliationRequired):
            verify_claim_identity(
                run,
                withheld,
                saved_item=item,
                current_item={**item, "source": "manual"},
            )
        followup = {**snapshot, "followup": {}}
        with self.assertRaises(ReconciliationRequired):
            verify_claim_identity(
                {**run, "configuration_snapshot": followup},
                {
                    **withheld,
                    "configuration_snapshot": withheld_catalog_snapshot(followup),
                    "documentation_catalog_withheld": digest(followup),
                },
                saved_item=item,
                current_item=item,
            )

    def scoped_pending_claim(self):
        account = {"backend": "opencode", "credential_id": 7}
        config = self.client.configuration_document
        config.update(schema_version=2, accounts=[account])
        decision = self.gates.evaluate(config, self.state, selected_accounts=[account])
        self.gates.prepare_claim(self.state, self.run_id, decision)
        self.journal.prepare(
            self.state,
            self.run_id,
            "claim",
            {
                "run_id": self.run_id,
                "configuration_revision": config["revision"],
                "project_ids": [99],
                "review_project_ids": [99],
                "analysis_project_ids": [99],
            },
        )

    def test_blocked_scoped_retry_reconciles_original_commit_after_negative_lookup(
        self,
    ):
        self.scoped_pending_claim()
        self.client.configuration_document["global"]["paused"] = True
        original = copy.deepcopy(self.state["operation"])
        request = self.client.request

        def delayed_claim(method, path, payload=None):
            if path.endswith("/runs/claim/"):
                self.assertEqual(self.journal.load()["operation"], original)
                self.assertEqual(
                    payload,
                    {"run_id": self.run_id, "settle_empty": True},
                )
                self.client.claim_response = {
                    "run": {"id": self.run_id, "state": "active"},
                    "item": {"claim_token": "late-original"},
                }
                self.client.remote = copy.deepcopy(self.client.claim_response)
            return request(method, path, payload)

        with patch.object(self.client, "request", side_effect=delayed_claim):
            self.recovery.reconcile(self.state)
        self.assertEqual(self.state["run"]["item"]["claim_token"], "late-original")
        self.assertEqual(sum(self.state["gates"]["counts"].values()), 1)
        self.assertIsNone(self.state["operation"])

    def test_changed_scoped_configuration_seals_without_selecting_new_work(self):
        self.scoped_pending_claim()
        self.client.configuration_document["revision"] = "updated"
        self.client.claim_response = {"run": {"id": self.run_id, "state": "empty"}}
        self.recovery.reconcile(self.state)
        [(_, _, payload)] = self.client.calls
        self.assertEqual(
            payload,
            {"run_id": self.run_id, "settle_empty": True},
        )
        self.assertNotIn("run", self.state)
        self.assertEqual(self.state["gates"]["counts"], {})
        self.assertIsNone(self.state["gates"]["pending_claim"])

    def test_loss_before_claim_seals_absent_original_uuid(self):
        self.pending_claim()
        self.recovery.reconcile(self.state)
        self.assertNotIn("run", self.state)
        claims = [
            call for call in self.client.calls if call[1].endswith("/runs/claim/")
        ]
        self.assertEqual(
            claims,
            [
                (
                    "POST",
                    "/api/v1/runner/runs/claim/",
                    {"run_id": self.run_id, "settle_empty": True},
                )
            ],
        )
        self.assertEqual(self.state["gates"]["counts"], {})

    def test_no_claim_is_sent_when_weekly_drain_ends_while_persisting_intent(self):
        from .test_shared_dispatch import (
            ReadyLifecycle,
            SharedQueue,
            candidate,
            profile,
        )
        from .test_subscription_gates import BoundUsage

        config = profile(1, "codex", 1, 1)
        queue = SharedQueue([config], [candidate(71, 1, [1], drain=[1])])
        now = NOW
        reset = NOW + timedelta(seconds=1)
        self.gates.clock = lambda: now
        usage = BoundUsage(
            "f" * 64,
            [
                UsageWindow("weekly", 20, now, reset),
                UsageWindow("five_hour", 70, now, now + timedelta(hours=1)),
            ],
        )
        config["accounts"][0]["token_budget"] = {
            "id": 1,
            "name": "Weekly reserve",
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 0,
            "drain_at_hours": 24,
            "drain_remaining_percent": 5,
        }
        controller = Controller(
            queue,
            self.journal,
            gates=self.gates,
            backends=BackendRegistry({"codex": lambda: usage}),
            lifecycle_factory=lambda *_, **__: ReadyLifecycle(),
        )
        prepare = self.journal.prepare

        def slow_prepare(*args):
            nonlocal now
            prepare(*args)
            now = reset

        with patch.object(self.journal, "prepare", side_effect=slow_prepare) as intent:
            self.assertEqual(
                controller.cycle(self.state, queue.configuration()), "wait"
            )
        intent.assert_called_once()
        self.assertEqual(queue.claims, [])
        recovered = self.journal.load()
        self.assertIsNone(recovered["operation"])
        self.assertIsNone(recovered["gates"]["pending_claim"])
        self.assertEqual(recovered["gates"]["counts"], {})

    def test_retry_gate_cannot_ignore_a_different_pending_claim(self):
        from .journal import JournalError

        self.pending_claim()
        with self.assertRaises(JournalError):
            self.gates.evaluate(
                self.client.configuration(), self.state, retry_claim_id=str(uuid4())
            )
        self.assertEqual(self.state["operation"]["run_id"], self.run_id)

    def test_loss_after_claim_never_consumes_a_second_item(self):
        self.pending_claim()
        self.client.request(
            "POST", "/api/v1/runner/runs/claim/", self.state["operation"]["payload"]
        )
        self.state["remote_active_run_id"] = self.run_id
        self.recovery.reconcile(self.state)
        self.recovery.reconcile(self.state)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(sum(self.state["gates"]["counts"].values()), 1)

    def test_crash_after_counter_write_never_charges_window_twice(self):
        self.pending_claim()
        result = self.client.request(
            "POST", "/api/v1/runner/runs/claim/", self.state["operation"]["payload"]
        )
        original_save = self.journal.save

        def crash_after_count(state):
            original_save(state)
            if state["gates"]["attempts"].get(self.run_id) and state.get("operation"):
                raise RuntimeError("Terminated after durable accounting")

        with patch.object(self.journal, "save", side_effect=crash_after_count):
            with self.assertRaises(RuntimeError):
                self.recovery.accept_claim(self.state, result)
        restored = self.journal.load()
        self.recovery.reconcile(restored)
        self.assertEqual(sum(restored["gates"]["counts"].values()), 1)
        self.assertIsNone(restored["operation"])

    def test_empty_claim_acceptance_is_idempotent(self):
        self.pending_claim()
        result = {"run": {"id": self.run_id, "state": "empty"}, "item": None}
        self.recovery.accept_claim(self.state, result)
        self.recovery.accept_claim(self.state, result)
        self.assertIsNone(self.state["gates"]["pending_claim"])
        self.assertEqual(self.state["gates"]["counts"], {})

    def test_termination_between_gate_preparation_and_claim_intent_is_safe(self):
        decision = self.gates.evaluate(copy.deepcopy(CONFIG), self.state)
        self.gates.prepare_claim(self.state, self.run_id, decision)
        self.recovery.reconcile(self.state)
        self.assertIsNone(self.state["gates"]["pending_claim"])
        self.assertEqual(self.state["gates"]["counts"], {})
        self.assertEqual(self.client.calls, [])

    def test_missing_journal_never_adopts_remote_run(self):
        self.state["remote_active_run_id"] = self.run_id
        with self.assertRaises(ReconciliationRequired):
            self.recovery.bind(self.state)
        self.assertEqual(self.client.calls, [])

    def test_existing_proof_without_matching_run_does_not_adopt_remote_work(self):
        self.state["controller_secret"] = "a" * 64
        self.state["remote_active_run_id"] = self.run_id
        with self.assertRaises(ReconciliationRequired):
            self.recovery.reconcile(self.state)
        self.assertEqual(self.client.calls, [])

    def test_obsolete_run_cannot_resume(self):
        self.owned()
        self.client.remote["run"]["state"] = "obsolete"
        with self.assertRaises(ReconciliationRequired):
            self.recovery.reconcile(self.state)

    def test_owned_work_retains_original_window_count_after_restart(self):
        self.owned()
        original = copy.deepcopy(self.state["gates"]["counts"])
        self.recovery.reconcile(self.journal.load())
        self.assertEqual(self.journal.load()["gates"]["counts"], original)

    def owned_subscription(self):
        from .test_runtime import shared_configuration
        from .test_shared_dispatch import profile
        from .test_subscription_gates import BoundUsage

        configuration = profile(7, "codex", 1, 99)
        self.client.configuration_document = shared_configuration(configuration)
        usage = BoundUsage(
            "f" * 64,
            [
                UsageWindow(window, 90, NOW, NOW + timedelta(hours=1))
                for window in ("weekly", "five_hour")
            ],
        )
        self.gates.adapters[("codex", 1)] = usage
        decision = self.gates.evaluate(configuration, self.state)
        self.gates.prepare_claim(self.state, self.run_id, decision)
        self.client.remote = {
            "run": {
                "id": self.run_id,
                "state": "active",
                "configuration_snapshot": {
                    "runner_configuration_id": 7,
                    "effective": configuration["projects"][0]["effective"],
                },
            },
            "item": {"claim_token": "claim"},
        }
        self.recovery.accept_claim(self.state, copy.deepcopy(self.client.remote))
        usage.calls.clear()
        return configuration, usage

    def test_global_pause_is_rechecked_before_owned_execution(self):
        config, usage = self.owned_subscription()
        config["global"]["paused"] = True
        controller = Controller(
            self.client,
            self.journal,
            gates=self.gates,
            backends=BackendRegistry({"codex": lambda: usage}),
        )
        controller.state = self.state
        self.assertFalse(controller.checkpoint())
        self.assertEqual(self.state["gates"]["checkpoint"]["reasons"], ["paused"])

    def test_cancellation_stops_checkpoint_before_model_work(self):
        self.owned()
        self.client.remote["run"]["cancellation_requested_at"] = "now"
        controller = Controller(self.client, self.journal, gates=self.gates)
        controller.state = self.state
        self.assertFalse(controller.checkpoint())

    def test_restart_checks_only_the_frozen_account(self):
        from .test_subscription_gates import BoundUsage

        configuration, frozen = self.owned_subscription()
        configuration["accounts"].append(
            {"backend": "codex", "credential_id": 2, "subscription_verified": True}
        )
        configuration["accounts"][0]["token_budget"] = {
            "id": 1,
            "name": "Fixture budget",
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 30,
        }
        frozen.reading = UsageReading(
            True,
            (
                UsageWindow("weekly", 90, NOW, NOW + timedelta(hours=1)),
                UsageWindow("five_hour", 30, NOW, NOW + timedelta(hours=1)),
            ),
        )
        current = BoundUsage("e" * 64, frozen.reading.windows)
        adapters = {("codex", 1): frozen, ("codex", 2): current}
        controller = Controller(
            self.client,
            self.journal,
            gates=GateEvaluator(self.journal, clock=lambda: NOW),
            backends=SimpleNamespace(usage_adapters=lambda _: adapters),
        )
        controller.state = self.journal.load()
        self.assertFalse(controller.checkpoint(checkpoint="model"))
        self.assertEqual([account["credential_id"] for account in frozen.calls], [1])
        self.assertEqual(current.calls, [])
        self.assertEqual(
            controller.state["gates"]["checkpoint"]["reasons"], ["usage_reserve"]
        )
        self.assertTrue(controller.checkpoint(checkpoint="periodic"))

        configuration["global"].update(schedule_mode="windows", windows=[])
        self.assertFalse(controller.checkpoint(checkpoint="periodic"))
        self.assertIn(
            "outside_window", controller.state["gates"]["checkpoint"]["reasons"]
        )
        configuration["global"].update(schedule_mode="continuous", enabled=False)
        self.assertFalse(controller.checkpoint(checkpoint="periodic"))
        self.assertIn("disabled", controller.state["gates"]["checkpoint"]["reasons"])
        configuration["global"]["enabled"] = True
        self.client.remote["run"]["cancellation_requested_at"] = "now"
        self.assertFalse(controller.checkpoint(checkpoint="periodic"))
        self.assertEqual(sum(controller.state["gates"]["counts"].values()), 1)

    def test_final_model_gate_rechecks_cancellation_after_usage_read(self):
        _, usage = self.owned_subscription()

        def verify_authority():
            self.client.remote["run"]["cancellation_requested_at"] = "now"

        controller = Controller(
            self.client,
            self.journal,
            gates=self.gates,
            backends=BackendRegistry({"codex": lambda: usage}),
        )
        controller.state = self.state
        self.assertFalse(
            controller.checkpoint(checkpoint="model", verify_authority=verify_authority)
        )
        self.assertEqual(self.state["run"]["run"]["cancellation_requested_at"], "now")

    def test_slow_usage_failure_blocks_new_prompt_and_preserves_existing_prompt(self):
        configuration, adapter = self.owned_subscription()
        now = NOW
        configuration["global"]["polling_interval_seconds"] = 1
        configuration["accounts"][0]["token_budget"] = {
            "id": 1,
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 30,
        }

        def timeout(account, checked, *, binding=None):
            nonlocal now
            now += timedelta(seconds=5)
            raise TimeoutError

        adapter.read_usage = timeout
        controller = Controller(
            self.client,
            self.journal,
            gates=GateEvaluator(self.journal, clock=lambda: now),
            backends=BackendRegistry({"codex": lambda: adapter}),
        )
        controller.state = self.state
        self.assertFalse(controller.checkpoint(checkpoint="model"))
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"],
            ["usage_unavailable", "checkpoint_expired"],
        )
        self.assertTrue(controller.checkpoint(checkpoint="periodic"))

        configuration["global"].update(
            schedule_mode="windows",
            windows=[{"days": [0], "start": "22:00", "end": "23:01"}],
        )
        now = NOW + timedelta(seconds=58)
        self.assertFalse(controller.checkpoint(checkpoint="periodic"))
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"],
            ["usage_unavailable", "checkpoint_expired"],
        )

    def test_only_running_prompt_survives_a_concurrent_budget_only_edit(self):
        configuration, adapter = self.owned_subscription()
        controls = configuration["global"]
        account = configuration["accounts"][0]
        budget = {
            "id": 1,
            "name": "Fixture budget",
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 30,
        }
        controller = Controller(
            self.client,
            self.journal,
            gates=GateEvaluator(self.journal, clock=lambda: NOW),
            backends=BackendRegistry({"codex": lambda: adapter}),
        )
        controller.state = self.state
        for checkpoint, replacement_id, policy_change, allowed in (
            ("periodic", 1, False, True),
            ("model", 1, False, False),
            ("periodic", 1, True, False),
            ("periodic", 2, False, False),
        ):
            with self.subTest(
                checkpoint=checkpoint,
                replacement_id=replacement_id,
                policy_change=policy_change,
            ):
                configuration["revision"] = "before-read"
                controls["polling_interval_seconds"] = 60
                account["token_budget"] = copy.deepcopy(budget)

                def read_usage(selected_account, observed, *, binding=None):
                    configuration["revision"] = "after-read"
                    account["token_budget"] = {
                        **budget,
                        "id": replacement_id,
                        "weekly_remaining_percent": 95,
                    }
                    if policy_change:
                        controls["polling_interval_seconds"] = 90
                    return adapter.reading

                with patch.object(adapter, "read_usage", side_effect=read_usage):
                    self.assertEqual(
                        controller.checkpoint(checkpoint=checkpoint), allowed
                    )
                evidence = self.state["gates"]["checkpoint"]
                self.assertEqual(evidence["configuration_revision"], "before-read")
                self.assertEqual(
                    evidence["readings"][0]["token_budget"]["id"], budget["id"]
                )
                self.assertFalse(
                    controller.checkpoint(checkpoint="periodic", resume=True)
                )

    def test_completed_remote_run_preserves_claim_for_reporting_ack(self):
        self.owned()
        self.client.remote["run"]["state"] = "completed"
        self.client.remote["item"] = {"id": 1}
        self.recovery.reconcile(self.state)
        self.assertEqual(self.state["run"]["item"]["claim_token"], "claim")

    def test_completed_callback_receives_private_claim_after_lost_finish(self):
        from .test_runtime import shared_configuration

        self.owned()
        self.state["controller_secret"] = "a" * 64
        self.client.remote["run"].update(state="completed", finish_digest="f" * 64)
        self.client.remote["item"] = {"id": 1}
        callbacks = []

        def completed(state, run_id, token, finish_digest):
            callbacks.append((run_id, token, finish_digest))

        controller = Controller(
            self.client, self.journal, gates=self.gates, completed=completed
        )
        self.assertEqual(
            controller.cycle(self.state, shared_configuration()), "completed"
        )
        self.assertEqual(callbacks, [(self.run_id, "claim", "f" * 64)])
        self.assertNotIn("run", self.state)

    def test_same_volume_rejects_second_controller(self):
        with self.assertRaises(ControllerLocked):
            with Journal(self.path):
                pass


@unittest.skipUnless(
    find_spec("viberr_executor"), "Automatic checks require the native runtime extra"
)
class AutomaticFollowupRecoveryTests(RecoveryFixture, unittest.TestCase):
    def setUp(self):
        self.create_recovery()

    def completed_runs(self, *, chained=False):
        from viberr_executor.validation_profile import AUTOMATIC_PROFILE_ID

        from .automatic import baseline_digest
        from .test_automatic import proposed_checks

        original = str(uuid4())
        proposal = proposed_checks()
        baseline = {"run_id": original, "digest": baseline_digest(proposal)}
        snapshot = {
            "execution_kind": "native",
            "execution_policy": {"validation_profile": AUTOMATIC_PROFILE_ID},
            "project_id": 1,
            "followup": {
                "run_id": str(uuid4()) if chained else original,
                "workspace": {
                    "repository_id": 17,
                    "repository": "owner/repository",
                    "branch": "task/41",
                    "base_branch": "main",
                    "base_revision": "a" * 40,
                    "commit_sha": "b" * 40,
                    "tree_sha": "c" * 40,
                },
                "pull_number": 12,
                "owner_id": 8,
                "event": {"kind": "review", "id": 3, "attempt": 1, "digest": "d" * 64},
            },
        }
        saved = {
            "id": self.run_id,
            "state": "completed",
            "item_id": 41,
            "created_at": NOW.isoformat(),
            "finished_at": (NOW + timedelta(seconds=1)).isoformat(),
            "finish_digest": "f" * 64,
            "configuration_revision": "a" * 64,
            "configuration_snapshot": {
                **snapshot,
                "automatic_followup_baseline": {**baseline, "proposal": proposal},
            },
        }
        projected = {
            **saved,
            "configuration_snapshot": copy.deepcopy(
                {**snapshot, "automatic_followup_baseline": baseline}
            ),
        }
        return saved, projected

    def test_first_followup_accepts_exact_completed_projection(self):
        saved, projected = self.completed_runs()
        self.assertEqual(verify_claim_identity(saved, projected), projected)

    def test_chained_followup_reconciles_after_ack_before_journal_clear(self):
        from .test_runtime import shared_configuration

        self.owned()
        saved, projected = self.completed_runs(chained=True)
        self.state["run"]["run"] = {**saved, "state": "active", "finish_digest": ""}
        self.state["controller_secret"] = "a" * 64
        self.client.remote = {"run": saved, "item": {"id": 41}}
        callbacks = []

        def acknowledge(state, run_id, token, finish_digest):
            expected = projected if callbacks else saved
            self.assertEqual(self.journal.load()["run"]["run"], expected)
            callbacks.append((run_id, token, finish_digest))
            if len(callbacks) == 1:
                self.client.remote["run"] = projected
                raise KeyboardInterrupt(
                    "Fixture interrupted after completion acknowledgement."
                )

        controller = Controller(
            self.client, self.journal, gates=self.gates, completed=acknowledge
        )
        with self.assertRaises(KeyboardInterrupt):
            controller.cycle(self.state, shared_configuration())
        recovered = self.journal.load()
        self.assertEqual(recovered["run"]["run"], saved)
        self.assertEqual(
            controller.cycle(recovered, shared_configuration()), "completed"
        )
        self.assertEqual(callbacks, [(self.run_id, "claim", "f" * 64)] * 2)
        self.assertNotIn("run", self.journal.load())

    def test_projection_rejects_changed_or_unconfirmed_completion(self):
        saved, projected = self.completed_runs()
        for changes in (
            {"state": "active"},
            {"state": "obsolete"},
            {"finished_at": None},
            {"finish_digest": ""},
            {"finish_digest": "1" * 64},
            {"item_id": 42},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaises(ReconciliationRequired),
            ):
                verify_claim_identity(saved, {**projected, **changes})
        with self.assertRaises(ReconciliationRequired):
            verify_claim_identity({**saved, "state": "active"}, projected)
        with self.assertRaises(ReconciliationRequired):
            verify_claim_identity(
                {**saved, "finish_digest": "malformed"},
                {**projected, "finish_digest": "malformed"},
            )
        with self.assertRaises(ReconciliationRequired):
            verify_claim_identity(
                saved, {**projected, "documentation_catalog_withheld": "f" * 64}
            )

    def test_projection_rejects_changed_configuration_or_unverified_baseline(self):
        saved, projected = self.completed_runs()
        snapshot = projected["configuration_snapshot"]
        baseline = snapshot["automatic_followup_baseline"]
        for changes in (
            {"project_id": True},
            {"extra": "configuration"},
            {"automatic_followup_baseline": {**baseline, "run_id": str(uuid4())}},
            {"automatic_followup_baseline": {**baseline, "digest": "a" * 64}},
            {"automatic_followup_baseline": {**baseline, "extra": "metadata"}},
            {"followup": {**snapshot["followup"], "run_id": str(uuid4())}},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaises(ReconciliationRequired),
            ):
                verify_claim_identity(
                    saved,
                    {**projected, "configuration_snapshot": {**snapshot, **changes}},
                )
        saved_baseline = saved["configuration_snapshot"]["automatic_followup_baseline"]
        saved_baseline["proposal"]["checks"].pop()
        with self.assertRaises(ReconciliationRequired):
            verify_claim_identity(saved, projected)

    def test_projection_rejects_malformed_or_self_referencing_delivery_identities(self):
        for path, bad_id in (
            ("automatic_followup_baseline", "malformed"),
            ("automatic_followup_baseline", self.run_id),
            ("followup", "malformed"),
            ("followup", self.run_id),
        ):
            saved, projected = self.completed_runs()
            for run in (saved, projected):
                run["configuration_snapshot"][path]["run_id"] = bad_id
            with (
                self.subTest(path=path, bad_id=bad_id),
                self.assertRaises(ReconciliationRequired),
            ):
                verify_claim_identity(saved, projected)


class MetadataRecoveryTests(RecoveryFixture, unittest.TestCase):
    def setUp(self):
        self.create_recovery()
        self.durable = DurableClient(self.client, self.journal, self.state)
        self.endpoint = f"/api/v1/runner/runs/{self.run_id}/contexts/"
        self.payload = {
            "claim_token": "claim",
            "operation_id": str(uuid4()),
            "document": {"title": "one"},
        }

    def test_recovery_lookup_and_replay_share_fresh_timeout_without_journaling_options(
        self,
    ):
        clock = [10.0]
        options = []
        request = self.client.request

        def bounded(method, path, payload=None, **limits):
            options.append(limits)
            clock[0] += 0.25
            return request(method, path, payload)

        self.state["request"] = {
            "path": self.endpoint,
            "payload": self.payload,
            "status": "pending",
        }
        with (
            patch(
                "viberr_runner.recovery.time.monotonic", side_effect=lambda: clock[0]
            ),
            patch.object(self.client, "request", side_effect=bounded),
        ):
            self.durable.recover(timeout=1, checkpoint=lambda: True)
        self.assertEqual([entry["timeout"] for entry in options], [1, 0.75])
        saved = self.journal.load()["request"]
        self.assertEqual(set(saved), {"path", "payload", "status", "response"})
        self.assertEqual(saved["payload"], self.payload)

    def test_identical_metadata_retry_is_one_write(self):
        first = self.durable.request("POST", self.endpoint, self.payload)
        second = self.durable.request("POST", self.endpoint, self.payload)
        self.assertEqual(first, second)
        self.assertEqual(len(self.client.calls), 1)

    def test_new_operation_on_same_endpoint_creates_new_document(self):
        first = self.durable.request("POST", self.endpoint, self.payload)
        second = self.durable.request(
            "POST", self.endpoint, {**self.payload, "operation_id": str(uuid4())}
        )
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.client.calls), 2)

    def test_same_operation_cannot_change_payload(self):
        self.durable.request("POST", self.endpoint, self.payload)
        with self.assertRaises(ReconciliationRequired):
            self.durable.request(
                "POST",
                self.endpoint,
                {**self.payload, "document": {"title": "changed"}},
            )

    def test_lost_upload_response_is_reconciled_without_another_upload(self):
        self.client.lost = True
        with self.assertRaises(AmbiguousRequest):
            self.durable.request("POST", self.endpoint, self.payload)
        restarted = DurableClient(self.client, self.journal, self.journal.load())
        result = restarted.request("POST", self.endpoint, self.payload)
        self.assertIn("context", result)
        self.assertEqual(
            [method for method, _, _ in self.client.calls], ["POST", "GET"]
        )

    def test_crash_before_upload_reconciles_absence_before_exact_replay(self):
        self.state["request"] = {
            "path": self.endpoint,
            "payload": self.payload,
            "status": "pending",
        }
        self.durable.recover()
        self.assertEqual(
            [method for method, _, _ in self.client.calls], ["GET", "POST"]
        )

    def test_pending_upload_is_not_replaced_by_new_operation(self):
        self.state["request"] = {
            "path": self.endpoint,
            "payload": self.payload,
            "status": "pending",
        }
        with self.assertRaises(ReconciliationRequired):
            self.durable.request(
                "POST", self.endpoint, {**self.payload, "operation_id": str(uuid4())}
            )
        self.assertEqual(self.state["request"]["payload"], self.payload)

    def test_metadata_loss_reconciles_each_endpoint(self):
        for endpoint in (
            "contexts",
            "plans",
            "approvals",
            "artifacts",
            "handoff",
            "progress",
        ):
            with self.subTest(endpoint=endpoint):
                self.state["request"] = None
                payload = {"claim_token": "claim", "operation_id": str(uuid4())}
                path = f"/api/v1/runner/runs/{self.run_id}/{endpoint}/"
                self.client.lost = True
                with self.assertRaises(AmbiguousRequest):
                    self.durable.request("POST", path, payload)
                self.durable.recover()
                calls = [
                    call
                    for call in self.client.calls
                    if call[0] == "POST" and call[1] == path
                ]
                self.assertEqual(len(calls), 1)


class ProcessRecoveryTests(RecoveryFixture, unittest.TestCase):
    def setUp(self):
        self.create_recovery()

    def spawn(self):
        tracker = ProcessTracker(self.journal, self.state)
        token = current_tracker.set(tracker)
        self.addCleanup(current_tracker.reset, token)
        child = popen([sys.executable, "-c", "import time; time.sleep(60)"], env={})
        self.addCleanup(child.wait)
        self.addCleanup(tracker.recover)
        return tracker, child

    def test_preparation_process_stops_at_aggregate_active_deadline(self):
        import time
        from .budgets import BudgetExceeded
        from .processes import current_execution, run

        tracker = ProcessTracker(self.journal, self.state)
        context = current_tracker.set(tracker)
        execution = current_execution.set(
            (time.monotonic() + 0.1, lambda: True, lambda: True)
        )
        started = time.monotonic()
        try:
            with self.assertRaises(BudgetExceeded):
                run(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    capture_output=True,
                    timeout=120,
                )
        finally:
            current_execution.reset(execution)
            current_tracker.reset(context)
        self.assertLess(time.monotonic() - started, 0.7)
        self.assertTrue(
            all(row["status"] == "stopped" for row in self.state["processes"].values())
        )

    def test_preparation_process_stops_and_reaps_on_local_shutdown(self):
        import threading
        import time
        from .backends import BackendInterrupted
        from .processes import current_execution, run

        stopped = threading.Event()
        tracker = ProcessTracker(self.journal, self.state)
        context = current_tracker.set(tracker)
        execution = current_execution.set(
            (time.monotonic() + 10, lambda: not stopped.is_set(), lambda: True)
        )
        timer = threading.Timer(0.05, stopped.set)
        started = time.monotonic()
        try:
            timer.start()
            with self.assertRaises(BackendInterrupted):
                run(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    capture_output=True,
                )
        finally:
            timer.cancel()
            current_execution.reset(execution)
            current_tracker.reset(context)
        self.assertLess(time.monotonic() - started, 0.7)
        self.assertTrue(
            all(row["status"] == "stopped" for row in self.state["processes"].values())
        )

    def test_execution_limits_without_tracker_still_stop_an_owned_process_group(self):
        import time
        from .budgets import BudgetExceeded
        from .processes import current_execution, run

        execution = current_execution.set(
            (time.monotonic() + 0.1, lambda: True, lambda: True)
        )
        started = time.monotonic()
        try:
            with self.assertRaises(BudgetExceeded):
                run(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    capture_output=True,
                )
        finally:
            current_execution.reset(execution)
        self.assertLess(time.monotonic() - started, 0.7)

    def test_process_disappearing_during_stat_read_is_already_stopped(self):
        from .processes import identity

        with patch(
            "viberr_runner.processes.Path.read_text", side_effect=ProcessLookupError
        ):
            self.assertIsNone(identity(123))

    def test_child_exiting_between_group_check_and_signal_is_confirmed(self):
        import os
        import signal

        tracker, child = self.spawn()
        signal_group = os.killpg

        def exited_before_signal(pid, requested_signal):
            signal_group(pid, signal.SIGKILL)
            child.wait()
            signal_group(pid, requested_signal)

        with patch(
            "viberr_runner.processes.os.killpg", side_effect=exited_before_signal
        ):
            tracker.recover()
        self.assertFalse(group_alive(child.pid))
        self.assertEqual(
            next(iter(self.state["processes"].values()))["status"], "stopped"
        )

    def test_missing_signal_target_with_unconfirmed_group_stays_fenced(self):
        from .journal import JournalError

        tracker, child = self.spawn()
        with (
            patch("viberr_runner.processes.os.killpg", side_effect=ProcessLookupError),
            patch("viberr_runner.processes.group_alive", return_value=True),
            self.assertRaisesRegex(JournalError, "unconfirmed"),
        ):
            tracker.recover()
        self.assertEqual(
            next(iter(self.state["processes"].values()))["status"], "running"
        )
        tracker.recover()
        self.assertFalse(group_alive(child.pid))

    def test_restart_confirms_child_process_group_termination(self):
        _, child = self.spawn()
        saved = self.journal.load()
        ProcessTracker(self.journal, saved).recover()
        self.assertFalse(group_alive(child.pid))
        self.assertTrue(
            all(row["status"] == "stopped" for row in saved["processes"].values())
        )

    def test_process_is_recorded_before_trusted_command_executes(self):
        tracker, child = self.spawn()
        record = next(iter(self.journal.load()["processes"].values()))
        self.assertEqual(record["pid"], child.pid)
        self.assertEqual(record["status"], "running")
        self.assertGreater(record["start"], 0)
        tracker.recover()
        child.wait()
        reaped(child)
