from copy import deepcopy
from datetime import timedelta
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from .backend_registry import BackendRegistry
from .client import AmbiguousRequest, InvalidResponse
from .controller import Controller
from .gates import GateEvaluator, UsageReading, UsageWindow
from .journal import Journal
from .recovery import ReconciliationRequired, RecoveryCoordinator
from .shared_dispatch import ROUTE_STAGES
from .test_gates import CONFIG, NOW
from .test_recovery import Queue
from .test_subscription_gates import BoundUsage, staged_budget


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
        "credentials": [{"id": credential, "provider": backend, "secret_version": 2}],
        "projects": [
            {
                "project_id": project,
                "access_version": 1,
                "pr_access_version": 1,
                "native_dispatch_available": True,
                "review_dispatch_available": True,
                "analysis_dispatch_available": True,
                "route_approved": dict.fromkeys(ROUTE_STAGES.values(), True),
                "effective": {
                    f"{stage}_{field}": value
                    for stage in ROUTE_STAGES.values()
                    for field, value in (
                        ("backend", backend),
                        ("credential_id", credential),
                        ("model", "fixture-model"),
                    )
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
            "schema_version": 5,
            "global": {"polling_interval_seconds": 15},
            "revision": "machine",
            "profiles": profiles,
        }
        self.pages = {None: (items, None)}
        self.selection_revision = "candidate-set"
        self.claims = []
        self.claim_override = None
        self.usage_credential_ids = []
        self.automatic_intake_blocked = False

    def request(self, method, path, payload=None, *, query=None, **limits):
        if path.endswith("/candidates/"):
            self.calls.append((method, path, query))
            items, after = self.pages[(query or {}).get("after")]
            page = {
                "schema_version": 2,
                "configuration_revision": self.configuration_document["revision"],
                "selection_revision": self.selection_revision,
                "items": deepcopy(items),
                "next_after": after,
                "usage_credential_ids": self.usage_credential_ids,
            }
            if (
                self.automatic_intake_blocked
                and (query or {}).get("manual_only") == "true"
            ):
                page["automatic_intake_blocked"] = True
            return page
        if path.endswith("/secrets/"):
            self.calls.append((method, path, payload))
            return {
                "credential": {
                    "id": payload["credential_id"],
                    "provider": payload["backend"],
                    "version": 2,
                },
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
                workflow = item["workflow"]
                stage = ROUTE_STAGES[workflow]
                effective = {
                    f"implementation_{field}": project["effective"][f"{stage}_{field}"]
                    for field in ("backend", "credential_id", "model")
                }
                if workflow == "triage":
                    effective["implementation_model"] = project["effective"][
                        "triage_model"
                    ]
                factory = (
                    workflow == "native"
                    and project["effective"].get("factory", {}).get("enabled") is True
                )
                if factory:
                    effective = deepcopy(project["effective"])
                references = {effective["implementation_credential_id"]}
                if factory:
                    references.add(effective["review_credential_id"])
                snapshot = {
                    "revision": selected["revision"],
                    "runner_configuration_id": identity,
                    "turn": "drain" if payload["drain"] else "ordinary",
                    "project_id": project["project_id"],
                    "access_version": project["access_version"],
                    "pr_access_version": project["pr_access_version"],
                    "effective": effective,
                    "credential_references": [
                        deepcopy(row)
                        for row in selected["credentials"]
                        if row["id"] in references
                    ],
                }
                if workflow != "native":
                    snapshot[workflow] = {}
                if workflow == "triage":
                    snapshot["workflow"] = "triage"
                if factory:
                    snapshot["fix_review_routing"] = True
                self.claim_response = {
                    "run": {
                        "id": run_id,
                        "state": "active",
                        "item_id": item["item_id"],
                        "created_at": NOW.isoformat(),
                        "configuration_snapshot": snapshot,
                    },
                    "item": {"claim_token": "fixture-claim"},
                }
                self.remote = deepcopy(self.claim_response)
            return super().request(method, path, payload)
        return super().request(method, path, payload, **limits)


class ReadyLifecycle:
    selected = None
    intake_readiness_error = ""

    def candidate_mode(self):
        return bool(self.intake_readiness_error)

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

    def configure_mixed_profile(self):
        self.primary["accounts"].extend(self.backup["accounts"])
        self.primary["credentials"].extend(self.backup["credentials"])
        for project in self.primary["projects"]:
            project["effective"].update(
                implementation_model="fixture-ollama",
                review_backend="codex",
                review_credential_id=22,
                review_model="fixture-review",
                analysis_model="fixture-ollama",
            )

    def block_intake_qualification(self):
        if find_spec("viberr_executor") is None:
            self.lifecycle.intake_readiness_error = (
                "Factory intake has no qualified worker profile."
            )

            def qualify_stub():
                self.lifecycle.intake_readiness_error = ""

            return qualify_stub

        from viberr_executor.validation_profile import ValidationProfile

        from .lifecycle import Lifecycle
        from .native_preflight import NativePreflight
        from .test_factory_spec_sessions import RoleExecutor

        self.lifecycle = Lifecycle(self.queue, self.journal, self.controller.checkpoint)
        validation = ValidationProfile(
            "sha256:" + "a" * 64, "sha256:" + "b" * 64, "c" * 64
        )
        executor = RoleExecutor(validation)
        preflight = NativePreflight(
            self.queue, executor, self.journal, profile=validation
        )
        engine = SimpleNamespace(executor=executor, preflight=preflight)
        qualified = executor.role_profiles.pop("intake")
        self.enterContext(
            patch.object(self.lifecycle, "native_engine", return_value=engine)
        )

        def qualify_native():
            executor.role_profiles["intake"] = qualified

        return qualify_native

    def test_automatic_intake_block_reports_and_clears_without_stopping_idle_usage(
        self,
    ):
        from .maintenance import Maintenance, MINIMUM_FREE_BYTES

        usage = self.allowance()
        self.wire([])
        self.queue.automatic_intake_blocked = True
        self.queue.usage_credential_ids = [22]
        qualify = self.block_intake_qualification()
        health = []
        request = self.queue.request

        def report(method, path, payload=None, **kwargs):
            if path.endswith("/retention/"):
                return {"schema_version": 1, "workspaces": []}
            if path.endswith("/health/"):
                health.append(payload["blocking_reason"])
                return {}
            return request(method, path, payload, **kwargs)

        self.controller.maintenance = Maintenance(
            self.queue,
            self.journal,
            self.journal.directory,
            disk_usage=lambda _: SimpleNamespace(free=MINIMUM_FREE_BYTES + 1),
        )
        with patch.object(self.queue, "request", side_effect=report):
            self.assertEqual(self.cycle(), "wait")
            self.assertEqual(
                health[-1],
                "Automatic checks require qualified intake. Factory intake has no qualified worker profile.",
            )
            self.assertTrue(usage.calls)
            self.assertFalse(self.queue.claims)
            qualify()
            self.assertEqual(self.cycle(), "wait")
            self.assertEqual(health[-1], "")
            self.assertEqual(self.lifecycle.intake_readiness_error, "")

    def test_automatic_intake_block_does_not_stop_eligible_review(self):
        self.wire([candidate(71, 1, [1], workflow="review")])
        self.queue.automatic_intake_blocked = True
        self.lifecycle.intake_readiness_error = (
            "Factory intake has no qualified worker profile."
        )
        self.controller.maintenance = Mock(return_value=True)
        self.assertEqual(self.cycle(), "claimed")
        self.assertEqual(self.queue.claims[0]["item_id"], 71)
        self.assertTrue(self.queue.claims[0]["manual_only"])
        self.controller.maintenance.blocked.assert_called_once_with(
            self.state,
            "Automatic checks require qualified intake. Factory intake has no qualified worker profile.",
        )

    def test_codex_review_reserve_does_not_block_ollama_analysis_on_same_profile(self):
        usage = self.allowance(five_hour=10)
        self.configure_mixed_profile()
        self.wire(
            [
                candidate(71, 1, [1], drain=[1], workflow="review"),
                candidate(72, 2, [1], workflow="analysis"),
            ]
        )
        self.assertEqual(self.cycle(), "claimed")
        self.assertTrue(usage.calls)
        self.assertEqual(self.queue.claims[0]["item_id"], 72)
        self.assertFalse(self.queue.claims[0]["drain"])
        self.assertEqual(
            self.lifecycle.selected.account,
            {
                "backend": "opencode",
                "credential_id": 11,
                "credential_version": 2,
                "model": "fixture-ollama",
            },
        )
        run = self.state["run"]["run"]
        self.assertEqual(
            self.state["gates"]["attempt_accounts"][run["id"]],
            [{"backend": "opencode", "credential_id": 11}],
        )

    def test_review_uses_its_own_drain_and_blocks_on_a_live_route_change(self):
        usage = self.allowance()
        self.configure_mixed_profile()
        self.wire([candidate(71, 1, [1], drain=[1], workflow="review")])
        self.assertEqual(self.cycle(), "claimed")
        self.assertTrue(self.queue.claims[0]["drain"])
        selected = self.lifecycle.selected
        self.assertEqual(selected.account["model"], "fixture-review")
        self.assertEqual(selected.account["credential_id"], 22)
        self.assertTrue(self.controller.checkpoint(checkpoint="model"))
        read_count = len(usage.calls)
        self.primary["projects"][0]["effective"]["review_model"] = "different-model"
        from .native_lifecycle import NativeFailure

        with self.assertRaisesRegex(NativeFailure, "Project access changed"):
            self.controller.checkpoint(checkpoint="model")
        self.assertEqual(len(usage.calls), read_count)
        self.assertEqual(selected.account["model"], "fixture-review")

    def test_disabled_or_missing_route_does_not_fall_back(self):
        usage = self.allowance()
        self.configure_mixed_profile()
        first, second = self.primary["projects"]
        first["effective"]["review_model"] = ""
        del first["effective"]["analysis_credential_id"]
        second["effective"]["factory"] = {"enabled": True}
        second["route_approved"]["review"] = False
        self.wire(
            [
                candidate(71, 1, [1], workflow="review"),
                candidate(72, 1, [1], workflow="analysis"),
                candidate(73, 2, [1], workflow="native"),
            ]
        )
        self.assertEqual(self.cycle(), "wait")
        self.assertIsNone(self.lifecycle.selected)
        self.assertEqual(self.queue.claims, [])
        self.assertEqual(usage.calls, [])

    def test_triage_uses_only_the_fixes_account_and_intake_model(self):
        review_usage = self.allowance(five_hour=10)
        self.configure_mixed_profile()
        project = self.primary["projects"][0]
        project.update(mode="private", triage_dispatch_available=True)
        project["effective"].update(
            triage_model="fixture-intake", factory={"enabled": True}
        )
        self.wire([candidate(71, 1, [1], workflow="triage")])
        self.assertEqual(self.cycle(), "claimed")
        selected = self.lifecycle.selected
        self.assertEqual(selected.account["model"], "fixture-intake")
        self.assertEqual(selected.account["credential_id"], 11)
        self.assertIsNone(selected.review_account)
        self.assertEqual(review_usage.calls, [])
        self.assertTrue(self.controller.checkpoint(checkpoint="model"))
        project["mode"] = "observe"
        from .native_lifecycle import NativeFailure

        with self.assertRaisesRegex(NativeFailure, "Project access changed"):
            self.controller.checkpoint(checkpoint="model")

    def test_observe_cannot_start_triage_or_read_allowance(self):
        usage = self.allowance()
        project = self.backup["projects"][0]
        project.update(mode="observe", triage_dispatch_available=True)
        project["effective"]["triage_model"] = "fixture-intake"
        self.wire([candidate(71, 1, [2], workflow="triage")])

        self.assertEqual(self.cycle(), "wait")
        self.assertIsNone(self.lifecycle.selected)
        self.assertEqual(self.queue.claims, [])
        self.assertEqual(usage.calls, [])

    def test_lost_triage_claim_retains_the_account_model_and_single_slot(self):
        project = self.primary["projects"][0]
        project.update(mode="contribute", triage_dispatch_available=True)
        project["effective"]["triage_model"] = "fixture-intake"
        self.wire([candidate(71, 1, [1], workflow="triage")])
        request = self.queue.request

        def lose_claim(method, path, payload=None, **kwargs):
            response = request(method, path, payload, **kwargs)
            if path.endswith("/runs/claim/"):
                raise AmbiguousRequest()
            return response

        with patch.object(self.queue, "request", side_effect=lose_claim):
            with self.assertRaises(AmbiguousRequest):
                self.cycle()
        self.state = self.journal.load()
        self.assertEqual(self.cycle(), "owned")
        run = self.state["run"]["run"]
        self.assertEqual(
            run["configuration_snapshot"]["effective"]["implementation_model"],
            "fixture-intake",
        )
        self.assertEqual(self.state["gates"]["owned_run_id"], run["id"])
        self.assertEqual(len(self.queue.claims), 1)

    def test_fix_reviewer_reserve_skips_to_the_next_unrelated_task(self):
        self.allowance(five_hour=10)
        self.configure_mixed_profile()
        self.primary["projects"][0]["effective"]["factory"] = {"enabled": True}
        self.wire([candidate(71, 1, [1], drain=[1]), candidate(72, 2, [1])])
        self.assertEqual(self.cycle(), "claimed")
        self.assertEqual(self.lifecycle.selected.item_id, 72)
        self.assertEqual([claim["item_id"] for claim in self.queue.claims], [72])

    def test_fix_reviewer_drain_and_reserve_remain_bound_across_lost_claim(self):
        usage = self.allowance()
        self.configure_mixed_profile()
        project = self.primary["projects"][0]
        project.update(review_prs=False, review_dispatch_available=False)
        project["effective"]["factory"] = {"enabled": True}
        self.wire([candidate(71, 1, [1], drain=[1])])
        request = self.queue.request

        def lose_claim(method, path, payload=None, **kwargs):
            response = request(method, path, payload, **kwargs)
            if path.endswith("/runs/claim/"):
                raise AmbiguousRequest()
            return response

        with patch.object(self.queue, "request", side_effect=lose_claim):
            with self.assertRaises(AmbiguousRequest):
                self.cycle()
        self.state = self.journal.load()
        self.assertEqual(self.cycle(), "owned")
        [claim] = self.queue.claims
        self.assertTrue(claim["drain"])
        run_id = claim["run_id"]
        self.assertEqual(
            {
                pin["credential_id"]
                for pin in self.state["gates"]["attempt_accounts"][run_id]
            },
            {11, 22},
        )
        self.assertTrue(self.controller.checkpoint(checkpoint="model"))
        usage.reading = UsageReading(
            True,
            (
                UsageWindow("weekly", 18, NOW, NOW + timedelta(hours=8)),
                UsageWindow("five_hour", 10, NOW, NOW + timedelta(hours=2)),
            ),
        )
        self.assertFalse(self.controller.checkpoint(checkpoint="model"))
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_reserve"]
        )
        project["route_approved"]["review"] = False
        from .native_lifecycle import NativeFailure

        with self.assertRaisesRegex(NativeFailure, "Project access changed"):
            self.controller.checkpoint(checkpoint="periodic")
        self.assertEqual(self.journal.load()["gates"]["owned_run_id"], run_id)

    def test_shared_machine_rejects_legacy_schema_before_preflight(self):
        self.wire([candidate(71, 1, [1])])
        for schema_version in (1, 2, 3, 4, True):
            with self.subTest(schema_version=schema_version):
                self.queue.configuration_document["schema_version"] = schema_version
                with self.assertRaisesRegex(InvalidResponse, "configuration version"):
                    self.cycle()
        self.assertIsNone(self.lifecycle.selected)
        self.assertFalse(self.queue.calls)

    def test_malformed_profile_configuration_blocks_new_dispatch(self):
        self.wire([candidate(71, 1, [1])])
        for group, fields in (
            ("projects", None),
            ("projects", {"effective": None}),
            ("projects", {"route_approved": None}),
            ("projects", {"project_id": []}),
            ("credentials", None),
            ("credentials", {"id": []}),
            ("accounts", None),
            ("accounts", {"credential_id": []}),
            ("accounts", {"backend": []}),
        ):
            with self.subTest(group=group, fields=fields):
                configuration = self.queue.configuration()
                rows = configuration["profiles"][0][group]
                if fields is None:
                    rows[0] = None
                else:
                    rows[0].update(fields)
                with self.assertRaisesRegex(InvalidResponse, "Runner profile"):
                    self.controller.cycle(self.state, configuration)
        self.assertIsNone(self.lifecycle.selected)
        self.assertFalse(self.queue.calls)
        self.assertFalse(self.queue.claims)

    def test_malformed_configuration_during_owned_checkpoint_suspends_the_run(self):
        self.wire([candidate(71, 1, [1])])
        self.assertEqual(self.cycle(), "claimed")
        original = self.queue.configuration()
        owned_id = self.state["run"]["run"]["id"]
        self.state["native"] = {"run_id": owned_id}
        self.journal.save(self.state)
        self.primary["projects"][0]["route_approved"] = None

        def checkpoint(_):
            return self.controller.checkpoint(checkpoint="periodic")

        with (
            patch.object(self.controller, "probe", return_value=original),
            patch.object(self.lifecycle, "step", side_effect=checkpoint) as step,
            patch.object(self.lifecycle, "suspend_owned", create=True) as suspend,
            patch.object(
                self.controller.stop,
                "wait",
                side_effect=lambda _: self.controller.stop.set(),
            ),
        ):
            self.controller.run()
        step.assert_called_once()
        suspend.assert_called_once_with(self.controller.state, ownership_lost=False)
        self.assertEqual(self.journal.load()["run"]["run"]["id"], owned_id)
        self.assertEqual(len(self.queue.claims), 1)

    def test_review_requires_a_compatible_model_and_its_own_approval_before_allowance(
        self,
    ):
        usage = self.allowance()
        self.configure_mixed_profile()
        project = self.primary["projects"][0]
        self.wire([candidate(71, 1, [1], drain=[1], workflow="review")])
        for model, approved in (
            ("claude-sonnet-5-5", True),
            ("fixture-review", False),
        ):
            with self.subTest(model=model, approved=approved):
                project["effective"]["review_model"] = model
                project["route_approved"]["review"] = approved
                self.assertEqual(self.cycle(), "wait")
        self.assertIsNone(self.lifecycle.selected)
        self.assertEqual(self.queue.claims, [])
        self.assertEqual(usage.calls, [])

    def test_wrong_model_in_lost_review_claim_never_becomes_owned(self):
        self.allowance()
        self.configure_mixed_profile()
        self.wire([candidate(71, 1, [1], drain=[1], workflow="review")])
        request = self.queue.request

        def lose_claim(method, path, payload=None, **kwargs):
            response = request(method, path, payload, **kwargs)
            if path.endswith("/runs/claim/"):
                snapshot = self.queue.remote["run"]["configuration_snapshot"]
                snapshot["effective"]["implementation_model"] = "other-model"
                raise AmbiguousRequest()
            return response

        with patch.object(self.queue, "request", side_effect=lose_claim):
            with self.assertRaises(AmbiguousRequest):
                self.cycle()
        self.state = self.journal.load()
        with self.assertRaisesRegex(ReconciliationRequired, "account or model"):
            self.cycle()
        self.assertNotIn("run", self.journal.load())
        pending = self.journal.load()["gates"]["pending_claim"]
        self.assertEqual(pending["selection"]["account"]["model"], "fixture-review")
        self.assertEqual(len(self.queue.claims), 1)

    def test_wrong_reviewer_version_in_lost_fix_claim_never_becomes_owned(self):
        self.allowance()
        self.configure_mixed_profile()
        self.primary["projects"][0]["effective"]["factory"] = {"enabled": True}
        self.wire([candidate(71, 1, [1], drain=[1])])
        request = self.queue.request

        def lose_claim(method, path, payload=None, **kwargs):
            response = request(method, path, payload, **kwargs)
            if path.endswith("/runs/claim/"):
                snapshot = self.queue.remote["run"]["configuration_snapshot"]
                snapshot["credential_references"][1]["secret_version"] = 3
                raise AmbiguousRequest()
            return response

        with patch.object(self.queue, "request", side_effect=lose_claim):
            with self.assertRaises(AmbiguousRequest):
                self.cycle()
        self.state = self.journal.load()
        with self.assertRaisesRegex(ReconciliationRequired, "account or model"):
            self.cycle()
        saved = self.journal.load()
        self.assertNotIn("run", saved)
        selection = saved["gates"]["pending_claim"]["selection"]
        self.assertEqual(selection["review_account"]["credential_version"], 2)
        self.assertEqual(len(self.queue.claims), 1)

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

    def test_five_hour_drain_has_the_same_priority_as_a_weekly_drain(self):
        self.allowance(weekly=60, five_hour=11)
        self.backup["accounts"][0]["token_budget"] = staged_budget(
            five_hour_drains=([120, 10], [15, 0]),
        )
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
