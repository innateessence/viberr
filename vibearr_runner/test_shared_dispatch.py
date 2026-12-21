from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from .backend_registry import BackendRegistry
from .client import AmbiguousRequest, InvalidResponse
from .controller import Controller
from .gates import GateEvaluator, UsageWindow
from .journal import Journal
from .recovery import ReconciliationRequired, RecoveryCoordinator
from .test_gates import CONFIG, NOW
from .test_recovery import Queue
from .test_subscription_gates import BoundUsage


def profile(identity, backend, credential, *projects):
    account = {
        "backend": backend,
        "credential_id": credential,
        "subscription_verified": True,
    }
    return {
        **deepcopy(CONFIG),
        "schema_version": 2,
        "revision": f"profile-{identity}",
        "runner_configuration_id": identity,
        "accounts": [account],
        "credentials": [],
        "projects": [
            {
                "project_id": project,
                "effective": {
                    "implementation_backend": backend,
                    "implementation_credential_id": credential,
                },
            }
            for project in projects
        ],
    }


def candidate(item, project, profiles, *, drain=(), workflow="native"):
    return {
        "item_id": item,
        "project_id": project,
        "workflow": workflow,
        "profile_ids": list(profiles),
        "drain_profile_ids": list(drain),
    }


class SharedQueue(Queue):
    def __init__(self, profiles, items):
        super().__init__()
        self.configuration_document = {
            "schema_version": 3,
            "global": {"polling_interval_seconds": 15},
            "revision": "machine",
            "profiles": profiles,
        }
        self.pages = {None: (items, None)}
        self.selection_revision = "candidate-set"
        self.claims = []
        self.claim_override = None
        self.usage_credential_ids = []

    def request(self, method, path, payload=None, *, query=None, **limits):
        if path.endswith("/candidates/"):
            self.calls.append((method, path, query))
            items, after = self.pages[(query or {}).get("after")]
            return {
                "schema_version": 2,
                "configuration_revision": self.configuration_document["revision"],
                "selection_revision": self.selection_revision,
                "items": deepcopy(items),
                "next_after": after,
                "usage_credential_ids": self.usage_credential_ids,
            }
        if path.endswith("/secrets/"):
            self.calls.append((method, path, payload))
            return {
                "credential": {"id": payload["credential_id"], "version": 2},
                "material": {"secret": "fixture"},
            }
        if path.endswith("/runs/claim/"):
            self.claims.append(deepcopy(payload))
            run_id = payload["run_id"]
            if payload.get("settle_empty"):
                self.claim_response = {"run": {"id": run_id, "state": "empty"}}
            else:
                identity = self.claim_override or payload["profile_id"]
                selected = next(
                    p
                    for p in self.configuration_document["profiles"]
                    if p["runner_configuration_id"] == identity
                )
                item = next(
                    i
                    for items, _ in self.pages.values()
                    for i in items
                    if i["item_id"] == payload["item_id"]
                )
                project = next(
                    p
                    for p in selected["projects"]
                    if p["project_id"] == item["project_id"]
                )
                self.claim_response = {
                    "run": {
                        "id": run_id,
                        "state": "active",
                        "item_id": item["item_id"],
                        "created_at": NOW.isoformat(),
                        "configuration_snapshot": {
                            "revision": selected["revision"],
                            "runner_configuration_id": identity,
                            "turn": "drain" if payload["drain"] else "ordinary",
                            "effective": deepcopy(project["effective"]),
                        },
                    },
                    "item": {"claim_token": "fixture-claim"},
                }
                self.remote = deepcopy(self.claim_response)
            return super().request(method, path, payload)
        return super().request(method, path, payload, **limits)


class ReadyLifecycle:
    selected = None

    def candidate_mode(self):
        return False

    def ready(self, profile, state, *, dispatch_checkpoint, selection):
        self.selected = selection
        return True

    def claim_ready(self):
        return True

    def step(self, state):
        return "owned"


class SharedDispatchTests(TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.journal = self.enterContext(Journal(Path(tmp) / "state"))
        self.state = self.journal.load()
        self.lifecycle = ReadyLifecycle()
        self.gates = GateEvaluator(self.journal, clock=lambda: NOW)
        self.primary = profile(1, "opencode", 11, 1, 2)
        self.backup = profile(2, "codex", 22, 1, 2)

    def wire(self, items):
        self.queue = SharedQueue([self.primary, self.backup], items)
        self.controller = Controller(
            self.queue,
            self.journal,
            gates=self.gates,
            backends=BackendRegistry(
                {"codex": lambda: self.gates.adapters[("codex", 22)]}
            ),
            lifecycle_factory=lambda *_, **__: self.lifecycle,
        )

    def cycle(self):
        return self.controller.cycle(self.state, self.queue.configuration())

    def allowance(self, weekly=18, five_hour=70):
        account = self.backup["accounts"][0]
        account["token_budget"] = {
            "id": 1,
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 10,
            "drain_at_hours": 24,
            "drain_remaining_percent": 5,
        }
        usage = self.gates.adapters[("codex", 22)] = BoundUsage(
            "f" * 64,
            [
                UsageWindow("weekly", weekly, NOW, NOW + timedelta(hours=8)),
                UsageWindow("five_hour", five_hour, NOW, NOW + timedelta(hours=2)),
            ],
        )
        return usage

    def test_queue_order_before_drain_and_only_the_task_account_is_read(self):
        usage = self.allowance()
        self.primary["accounts"].extend(self.backup["accounts"])
        self.wire(
            [
                candidate(71, 1, [1], workflow="review"),
                candidate(72, 2, [1, 2], drain=[2]),
            ]
        )
        self.assertEqual(self.cycle(), "claimed")
        self.assertEqual(
            (self.lifecycle.selected.item_id, self.lifecycle.selected.workflow),
            (71, "review"),
        )
        self.assertEqual(self.queue.claims[0]["profile_id"], 1)
        self.assertFalse(self.queue.claims[0]["drain"])
        self.assertEqual(usage.calls, [])

    def test_drain_precedes_ordinary_for_the_same_task(self):
        self.allowance()
        self.wire([candidate(71, 1, [1, 2], drain=[2])])
        self.assertEqual(self.cycle(), "claimed")
        self.assertEqual(self.queue.claims[0]["profile_id"], 2)
        self.assertTrue(self.queue.claims[0]["drain"])

    def test_target_returns_to_ordinary_order(self):
        self.allowance(weekly=5)
        self.wire([candidate(71, 1, [1, 2], drain=[2])])
        self.assertEqual(self.cycle(), "claimed")
        self.assertEqual(self.queue.claims[0]["profile_id"], 1)
        self.assertFalse(self.queue.claims[0]["drain"])

    def test_budget_block_skips_a_candidate_and_uses_the_next_page(self):
        self.allowance(five_hour=10)
        first = candidate(71, 1, [2], drain=[2])
        self.wire([first])
        self.queue.pages = {None: ([first], 71), 71: ([candidate(72, 2, [1])], None)}
        self.assertEqual(self.cycle(), "claimed")
        self.assertEqual(self.queue.claims[0]["item_id"], 72)
        self.assertEqual(self.queue.claims[0]["profile_id"], 1)

    def test_no_probe_or_provider_allowance_for_paused_or_unknown_candidates(self):
        usage = self.allowance()
        self.backup["global"]["paused"] = True
        self.wire([candidate(71, 1, [2], drain=[2])])
        self.assertEqual(self.cycle(), "wait")
        self.assertIsNone(self.lifecycle.selected)
        self.queue.pages[None] = ([candidate(72, 2, [9])], None)
        with self.assertRaises(InvalidResponse):
            self.cycle()
        self.assertFalse(usage.calls)
        self.assertFalse(self.queue.claims)

    def test_unexpected_claim_profile_stays_unresolved(self):
        self.wire([candidate(71, 1, [1, 2])])
        self.queue.claim_override = 2
        with self.assertRaisesRegex(
            ReconciliationRequired, "selected item, profile or account"
        ):
            self.cycle()
        self.assertNotIn("run", self.journal.load())
        self.assertEqual(self.journal.load()["operation"]["payload"]["profile_id"], 1)

    def test_lost_active_claim_uses_the_original_profile_after_reordering(self):
        self.wire([candidate(71, 1, [1, 2])])
        self.state["controller_secret"] = "a" * 64
        self.journal.save(self.state)
        original = self.queue.request

        def lose_claim(method, path, payload=None, **kwargs):
            response = original(method, path, payload, **kwargs)
            if path.endswith("/runs/claim/"):
                raise AmbiguousRequest()
            return response

        self.queue.request = lose_claim
        with self.assertRaises(AmbiguousRequest):
            self.cycle()
        self.queue.request = original
        self.queue.configuration_document["profiles"].reverse()
        self.queue.configuration_document["revision"] = "reordered"
        self.state = self.journal.load()
        self.assertEqual(self.cycle(), "owned")
        self.assertEqual(
            self.state["run"]["run"]["configuration_snapshot"][
                "runner_configuration_id"
            ],
            1,
        )
        self.assertEqual(len(self.queue.claims), 1)
        self.assertTrue(self.controller.checkpoint(checkpoint="model"))
        self.primary["global"]["paused"] = True
        self.assertFalse(self.controller.checkpoint(checkpoint="model"))
        self.queue.remote["run"]["created_at"] = (NOW + timedelta(hours=1)).isoformat()
        with self.assertRaisesRegex(
            ReconciliationRequired, "claim identity or configuration changed"
        ):
            self.controller.checkpoint(checkpoint="model")

    def test_restart_with_absent_claim_seals_original_uuid_without_paid_reads(self):
        usage = self.allowance()
        self.wire([candidate(71, 1, [2], drain=[2])])
        decision = self.gates.evaluate(
            self.backup, self.state, selected_accounts=self.backup["accounts"]
        )
        run_id = str(uuid4())
        self.gates.prepare_claim(self.state, run_id, decision)
        self.journal.prepare(
            self.state,
            run_id,
            "claim",
            {"run_id": run_id, "profile_id": 2, "item_id": 71},
        )
        usage.calls.clear()
        state = self.journal.load()
        RecoveryCoordinator(self.queue, self.journal, self.gates).reconcile(state)
        self.assertEqual(self.queue.claims, [{"run_id": run_id, "settle_empty": True}])
        self.assertIsNone(state["operation"])
        self.assertIsNone(state["gates"]["pending_claim"])
        self.assertEqual(usage.calls, [])
