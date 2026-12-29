from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from viberr_runner.journal import Journal
from viberr_runner.backend_registry import BackendRegistry
from viberr_runner.controller import Controller
from viberr_runner.client import ConflictError, UnavailableError
from viberr_runner.factory_routing import AGENT_ROLES, factory_role_stage
from viberr_runner.gates import GateEvaluator, UsageReading, UsageWindow
from viberr_runner.native_preflight import NativePreflight
from viberr_runner.native_sessions import NativeSession
from viberr_runner.policy import default_execution_policy
from viberr_runner.recovery import ReconciliationRequired
from .test_gates import CONFIG
from .test_shared_dispatch import SharedQueue, candidate, profile
from .test_subscription_gates import BoundUsage


class Executor:
    compact = True

    def __init__(self):
        self.instance, self.boot = str(uuid4()), str(uuid4())
        self.stopped = []
        self.purged = []
        self.paused = set()
        self.resumed = []
        self.manifests = {}
        self.profiles = []

    def identity(self):
        return {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "instance_id": self.instance,
            "worker_boot": self.boot,
            "binding_digest": "b" * 64,
        }

    def capabilities(self):
        return {
            **self.identity(),
            "schema_version": 1,
            "qualified": True,
            "qualification_version": 1,
            "accepting_work": True,
            "profiles": [
                {**profile.data(), "profile_digest": profile.digest}
                for profile in self.profiles
            ],
        }

    def stop(self, operation):
        self.stopped.append(operation)
        return self.status(operation)

    def prepare(self, manifest):
        self.manifests[manifest["operation_id"]] = manifest
        return {"execution_identity": self.identity(), "worker_boot": self.boot}

    def termination_receipt(self, operation):
        from viberr_executor.client import ExecutorRejected

        if operation not in self.manifests:
            raise ExecutorRejected(
                "Fixture operation was not prepared.", http_status=404
            )
        manifest = self.manifests[operation]
        stopped = operation in self.stopped
        return {
            "schema_version": 1,
            "instance_id": self.instance,
            "run_id": manifest["run_id"],
            "operation_id": operation,
            "manifest_digest": hashlib.sha256(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "state": "exited" if stopped else "prepared",
            "resources_terminated": stopped,
        }

    def status(self, operation):
        if operation in self.stopped and operation in self.manifests:
            return {
                "state": "exited",
                "descendants_terminated": True,
                "result": {
                    "canceled": True,
                    "started_at": None,
                    "operation_id": operation,
                    "run_id": self.manifests.get(operation, {}).get("run_id"),
                },
            }
        return {
            "state": "not-started",
            "execution_identity": self.identity(),
            "worker_boot": self.boot,
        }

    def purge(self, operation, *, run_id):
        self.purged.append(operation)

    def pause(self, operation):
        self.paused.add(operation)
        return {}

    def resume(self, operation):
        self.paused.remove(operation)
        self.resumed.append(operation)
        return {}


class Adapter:
    def __init__(self, journal, executor):
        self.journal, self.executor = journal, executor
        self.state = "not-started"
        self.starts = []
        self.prepared = []
        self.prepared_models = []
        self.prepared_accounts = []
        self.terminated = True

    def diagnostics(self, policy, grant, *, model, proof=None):
        return {
            "auth_available": True,
            "native_agent_ready": bool(proof and proof["account"]["model"] == model),
            "reason": "fixture",
        }

    def prepare_auth_probe(self, **request):
        self.prepared.append(request["operation_id"])
        self.prepared_models.append(request["model"])
        self.state = "not-started"
        reference = request["credential"]["credential"]
        account = {
            "backend": reference.get("provider", "codex"),
            "credential_id": reference["id"],
            "credential_version": reference["version"],
            "model": request["model"],
        }
        self.prepared_accounts.append(account)
        manifest = {
            "run_id": request["run_id"],
            "operation_id": request["operation_id"],
            "source_digest": "a" * 64,
            "context_digest": "c" * 64,
            "profile_digest": "d" * 64,
        }
        return NativeSession(
            account["backend"],
            "test",
            account,
            "connection" if account["backend"] == "opencode" else "login",
            "sha256:" + "a" * 64,
            "b" * 64,
            manifest,
            self.executor.identity(),
        )

    def reconcile(self, session):
        return {
            "state": self.state,
            "descendants_terminated": self.terminated,
            "paused": session.manifest["operation_id"] in self.executor.paused,
        }

    def start(self, session, *, before_start):
        if not before_start():
            return None
        saved = self.journal.load()["native_preflight"]["accounts"]
        assert any(
            entry.get("session") == session.to_data() and entry.get("start_intent")
            for entry in saved.values()
        )
        if session.manifest["operation_id"] not in self.starts:
            self.starts.append(session.manifest["operation_id"])
        self.state = "running"
        return {"state": self.state}

    def authentication_result(self, session):
        return {"account": session.account, "authenticated": True}


class Queue:
    def __init__(self):
        self.candidates = [1, 2]
        self.manual_candidates = None
        self.review_candidates = []
        self.analysis_candidates = []
        self.calls = []

    def request(self, method, path, payload=None, *, query=None):
        self.calls.append((method, path, payload))
        if path.endswith("/candidates/"):
            candidates = self.candidates
            if (query or {}).get(
                "manual_only"
            ) == "true" and self.manual_candidates is not None:
                candidates = self.manual_candidates
            return {
                "configuration_revision": "revision",
                "project_ids": candidates,
                "review_project_ids": self.review_candidates,
                "analysis_project_ids": self.analysis_candidates,
            }
        return {
            "credential": {"id": 1, "version": 2},
            "material": {"secret": "fixture"},
        }


@unittest.skipUnless(
    importlib.util.find_spec("viberr_executor") is not None,
    "Install the native-runtime extra for native preflight tests",
)
class NativePreflightTests(unittest.TestCase):
    def setUp(self):
        from viberr_executor.validation_profile import (
            STDLIB_PROFILE_ID,
            ValidationProfile,
        )

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.journal = Journal(Path(temporary.name) / "journal")
        self.journal.__enter__()
        self.addCleanup(self.journal.__exit__)
        self.state = self.journal.load()
        self.executor, self.queue = Executor(), Queue()
        parent = ValidationProfile("sha256:" + "a" * 64, "sha256:" + "b" * 64, "c" * 64)
        self.stdlib = parent.for_recipe(STDLIB_PROFILE_ID)
        self.executor.profiles = [
            *parent.executor_profiles(),
            *self.stdlib.executor_profiles(),
        ]
        self.adapter = Adapter(self.journal, self.executor)
        original_prepare = self.adapter.prepare_auth_probe

        def prepare(**request):
            session = original_prepare(**request)
            self.executor.prepare(session.manifest)
            return session

        self.adapter.prepare_auth_probe = prepare
        registry = SimpleNamespace(create=lambda provider, executor: self.adapter)
        self.preflight = NativePreflight(
            self.queue,
            self.executor,
            self.journal,
            registry=registry,
            profile=parent,
            github_check=lambda grant, project: {"read_verified": True},
        )
        self.configuration = {
            "revision": "revision",
            "credentials": [{"id": 1, "provider": "codex", "secret_version": 2}],
            "projects": [],
        }
        for identity in (1, 2):
            self.configuration["projects"].append(
                {
                    "project_id": identity,
                    "access_version": 1,
                    "pr_access_version": 1,
                    "native_dispatch_available": True,
                    "route_approved": dict.fromkeys(
                        ("implementation", "review", "analysis"), True
                    ),
                    "execution_policy": default_execution_policy(),
                    "effective": {
                        "implementation_backend": "codex",
                        "implementation_model": "model",
                        "implementation_credential_id": 1,
                        "review_backend": "codex",
                        "review_model": "model",
                        "review_credential_id": 1,
                        "analysis_backend": "codex",
                        "analysis_model": "model",
                        "analysis_credential_id": 1,
                        "repository_credential_id": 3,
                        "issue_credential_id": 4,
                    },
                }
            )

    def select(self, *, state=None, dispatch_checkpoint=lambda **_: True):
        return self.preflight.select(
            self.configuration,
            self.state if state is None else state,
            dispatch_checkpoint=dispatch_checkpoint,
        )

    def shared_controller(self):
        from .lifecycle import Lifecycle
        from .native_lifecycle import NativeLifecycle

        selected = profile(7, "codex", 1, 1, 2)
        selected.update(self.configuration)
        selected["revision"] = "selected-profile"
        queue = SharedQueue([selected], [candidate(31, 1, [7]), candidate(32, 2, [7])])
        self.preflight.client = queue
        host = SimpleNamespace(client=queue, journal=self.journal)
        engine = NativeLifecycle(
            host, executor=self.executor, validation_profile=self.preflight.profile
        )
        engine.preflight = self.preflight
        self.enterContext(patch.object(Lifecycle, "native_engine", return_value=engine))
        usage = BoundUsage("f" * 64, ())
        factory = BackendRegistry({"codex": lambda: usage})
        return queue, Controller(queue, self.journal, backends=factory)

    def test_shared_paid_probe_rechecks_exact_work_after_preparation(self):
        queue, controller = self.shared_controller()
        prepare = self.adapter.prepare_auth_probe

        def remove_work(**request):
            session = prepare(**request)
            queue.pages[None] = ([], None)
            queue.selection_revision = "withdrawn-work"
            return session

        with patch.object(self.adapter, "prepare_auth_probe", side_effect=remove_work):
            self.assertEqual(
                controller.cycle(self.state, queue.configuration()), "wait"
            )
        self.assertEqual(len(self.adapter.prepared), 1)
        self.assertEqual(self.adapter.starts, [])
        self.assertEqual(self.executor.purged, self.adapter.prepared)
        grants = [
            payload for _, path, payload in queue.calls if path.endswith("/secrets/")
        ]
        self.assertTrue(grants)
        self.assertTrue(
            all(grant["profile_id"] == 7 and grant["item_id"] == 31 for grant in grants)
        )
        self.assertTrue(
            all(grant["selection_revision"] == "candidate-set" for grant in grants)
        )
        self.assertEqual(queue.claims, [])

    def assert_mixed_task_preflight(self, workflow, backend, credential_id, model):
        self.qualify_read_only_workflows()
        queue, controller = self.shared_controller()
        selected = queue.configuration_document["profiles"][0]
        selected["accounts"].append({"backend": "opencode", "credential_id": 8})
        selected["credentials"].append(
            {"id": 8, "provider": "opencode", "secret_version": 2}
        )
        project = selected["projects"][0]
        project.update(review_dispatch_available=True, analysis_dispatch_available=True)
        project["execution_policy"]["validation_profile"] = self.stdlib.profile_id
        project["effective"].update(
            implementation_backend="opencode",
            implementation_credential_id=8,
            implementation_model="fixture-ollama:latest",
            review_model="fixture-astra",
            analysis_backend="opencode",
            analysis_credential_id=8,
            analysis_model="fixture-ollama:latest",
        )
        queue.pages[None] = ([candidate(31, 1, [7], workflow=workflow)], None)

        def cycle(state):
            return controller.cycle(state, queue.configuration())

        self.assertEqual(cycle(self.state), "preflight_pending")
        [operation] = self.adapter.starts
        [actual] = self.adapter.prepared_accounts
        self.assertEqual(
            actual,
            {
                "backend": backend,
                "credential_id": credential_id,
                "credential_version": 2,
                "model": model,
            },
        )
        self.adapter.state = "exited"
        receipt = self.executor.termination_receipt(operation)
        receipt.update(state="exited", resources_terminated=True)
        state = self.journal.load()
        with patch.object(self.executor, "termination_receipt", return_value=receipt):
            self.assertEqual(cycle(state), "preflight_pending")
        self.assertEqual(cycle(state), "claimed")
        self.assertEqual(self.adapter.starts, [operation])
        grants = [
            payload
            for _, path, payload in queue.calls
            if path.endswith("/secrets/") and payload.get("backend") != "github"
        ]
        self.assertGreaterEqual(len(grants), 2)
        self.assertEqual(
            {
                (grant["backend"], grant["credential_id"], grant["item_id"])
                for grant in grants
            },
            {(backend, credential_id, 31)},
        )
        snapshot = state["run"]["run"]["configuration_snapshot"]
        self.assertEqual(snapshot["effective"]["implementation_model"], model)
        self.assertEqual(
            [reference["id"] for reference in snapshot["credential_references"]],
            [credential_id],
        )

    def test_mixed_profile_preflights_ollama_fix(self):
        self.assert_mixed_task_preflight(
            "native", "opencode", 8, "fixture-ollama:latest"
        )

    def test_mixed_profile_preflights_codex_review(self):
        self.assert_mixed_task_preflight("review", "codex", 1, "fixture-astra")

    def test_mixed_profile_preflights_inherited_ollama_analysis(self):
        self.assert_mixed_task_preflight(
            "analysis", "opencode", 8, "fixture-ollama:latest"
        )

    def test_triage_preflights_only_intake_model_without_github_grant(self):
        private_review = self.qualify_read_only_workflows()
        queue, controller = self.shared_controller()
        project = queue.configuration_document["profiles"][0]["projects"][0]
        project.update(mode="private", triage_dispatch_available=True)
        project["effective"]["triage_model"] = "fixture-intake"
        queue.pages[None] = ([candidate(31, 1, [7], workflow="triage")], None)

        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        self.assertEqual(self.adapter.prepared_models, ["fixture-intake"])
        self.assertEqual(len(self.adapter.starts), 1)
        self.assertEqual(private_review.call_args.kwargs, {"triage": True})
        self.assertEqual(
            {
                (payload["backend"], payload["credential_id"], payload["item_id"])
                for _, path, payload in queue.calls
                if path.endswith("/secrets/")
            },
            {("codex", 1, 31)},
        )

    def test_factory_preflight_requires_and_recovers_both_exact_stage_grants(self):
        self.qualify_read_only_workflows()
        queue, controller = self.shared_controller()
        selected = queue.configuration_document["profiles"][0]
        selected["accounts"].append({"backend": "opencode", "credential_id": 8})
        selected["credentials"].append(
            {"id": 8, "provider": "opencode", "secret_version": 2}
        )
        project = selected["projects"][0]
        project.update(review_dispatch_available=False, review_prs=False)
        project["effective"].update(
            implementation_backend="opencode",
            implementation_credential_id=8,
            implementation_model="fixture-ollama:latest",
            review_model="fixture-astra",
            factory={
                "enabled": True,
                "roles": {
                    role: {
                        "model": (
                            "fixture-astra"
                            if factory_role_stage(role) == "review"
                            else "fixture-ollama:latest"
                        )
                    }
                    for role in AGENT_ROLES
                },
            },
        )
        project["effective"]["factory"]["roles"]["reviewer-code"][
            "model"
        ] = "fixture-review-override"
        queue.pages[None] = ([candidate(31, 1, [7])], None)
        request = queue.request

        def refuse_review(method, path, payload=None, **kwargs):
            if path.endswith("/secrets/") and payload.get("purpose") == "review":
                raise ConflictError()
            return request(method, path, payload, **kwargs)

        with patch.object(queue, "request", side_effect=refuse_review):
            self.assertEqual(
                controller.cycle(self.state, queue.configuration()), "wait"
            )
        self.assertFalse(self.adapter.prepared)
        self.assertFalse(queue.claims)
        state = self.state
        for index, (backend, credential, model) in enumerate(
            (
                ("opencode", 8, "fixture-ollama:latest"),
                ("codex", 1, "fixture-review-override"),
                ("codex", 1, "fixture-astra"),
            )
        ):
            self.assertEqual(
                controller.cycle(state, queue.configuration()), "preflight_pending"
            )
            self.assertEqual(len(self.adapter.starts), index + 1)
            operation = self.adapter.starts[-1]
            self.assertEqual(
                self.adapter.prepared_accounts[-1],
                {
                    "backend": backend,
                    "credential_id": credential,
                    "credential_version": 2,
                    "model": model,
                },
            )
            self.assertFalse(queue.claims)
            state = self.journal.load()
            [pending] = controller.pending_preflight(state)
            self.assertEqual(
                pending.get("purpose"), "review" if backend == "codex" else None
            )
            self.assertEqual(
                controller.cycle(state, queue.configuration()), "preflight_pending"
            )
            self.assertEqual(len(self.adapter.starts), index + 1)
            self.adapter.state = "exited"
            receipt = self.executor.termination_receipt(operation)
            receipt.update(state="exited", resources_terminated=True)
            with patch.object(
                self.executor, "termination_receipt", return_value=receipt
            ):
                self.assertEqual(
                    controller.cycle(state, queue.configuration()), "preflight_pending"
                )
        self.assertEqual(controller.cycle(state, queue.configuration()), "claimed")
        self.assertEqual(len(queue.claims), 1)
        provider_grants = [
            grant
            for _, path, grant in queue.calls
            if path.endswith("/secrets/") and grant["backend"] != "github"
        ]
        self.assertEqual(
            {
                (
                    grant["item_id"],
                    grant["profile_id"],
                    grant["backend"],
                    grant["credential_id"],
                    grant.get("purpose"),
                )
                for grant in provider_grants
            },
            {(31, 7, "opencode", 8, None), (31, 7, "codex", 1, "review")},
        )

    def test_shared_probe_rejects_a_forged_grant_version_before_preparation(self):
        queue, controller = self.shared_controller()
        request = queue.request

        def wrong_version(method, path, payload=None, **kwargs):
            response = request(method, path, payload, **kwargs)
            if path.endswith("/secrets/") and payload.get("backend") != "github":
                response["credential"]["version"] = 3
            return response

        with patch.object(queue, "request", side_effect=wrong_version):
            self.assertEqual(
                controller.cycle(self.state, queue.configuration()), "wait"
            )
        self.assertEqual(self.adapter.prepared, [])
        self.assertEqual(self.adapter.starts, [])
        self.assertEqual(queue.claims, [])
        self.assertIn(
            "grant differs", self.state["native_preflight"]["projects"]["2"]["reason"]
        )

    def test_shared_restart_keeps_probe_deadline_and_requires_terminal_presence(self):
        queue, controller = self.shared_controller()
        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        [operation] = self.adapter.starts
        state = self.journal.load()
        [entry] = state["native_preflight"]["accounts"].values()
        deadline = entry["request"]["deadline"]

        self.adapter.state = "exited"
        controller = Controller(queue, self.journal, backends=controller.backends)
        self.assertEqual(
            controller.cycle(state, queue.configuration()), "preflight_pending"
        )
        [retained] = self.journal.load()["native_preflight"]["accounts"].values()
        self.assertTrue(retained["pending"])
        self.assertEqual(retained["request"]["deadline"], deadline)
        self.assertEqual(retained["selection"]["profile_id"], 7)
        self.assertEqual(queue.claims, [])
        self.assertEqual(self.adapter.starts, [operation])

        receipt = self.executor.termination_receipt(operation)
        receipt.update(state="exited", resources_terminated=True)
        with patch.object(self.executor, "termination_receipt", return_value=receipt):
            self.assertEqual(
                controller.cycle(state, queue.configuration()), "preflight_pending"
            )
        self.assertEqual(controller.cycle(state, queue.configuration()), "claimed")
        self.assertEqual(self.adapter.starts, [operation])
        self.assertEqual(queue.claims[0]["item_id"], 31)

    def test_shared_pending_probe_retires_original_operation_after_revision_change(
        self,
    ):
        queue, controller = self.shared_controller()
        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        [operation] = self.adapter.starts
        queue.configuration_document["revision"] = "reordered"
        queue.selection_revision = "reordered-candidates"
        self.assertEqual(
            controller.cycle(self.journal.load(), queue.configuration()),
            "preflight_pending",
        )
        self.assertEqual(self.executor.stopped, [operation])
        self.assertEqual(self.executor.purged, [operation])
        self.assertEqual(queue.claims, [])

    def test_shared_restart_retires_pre_upgrade_probe_without_reissuing_it(self):
        queue, controller = self.shared_controller()
        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        [operation] = self.adapter.starts
        [entry] = self.state["native_preflight"]["accounts"].values()
        del entry["selection"]["account"]
        self.journal.save(self.state)
        restarted = Controller(queue, self.journal, backends=controller.backends)
        self.assertEqual(
            restarted.cycle(self.journal.load(), queue.configuration()),
            "preflight_pending",
        )
        self.assertEqual(self.adapter.starts, [operation])
        self.assertEqual(self.executor.stopped, [operation])
        self.assertEqual(self.executor.purged, [operation])
        self.assertEqual(queue.claims, [])
        self.assertFalse(restarted.pending_preflight(self.journal.load()))

    def test_shared_running_probe_pauses_when_candidate_authority_is_unavailable(self):
        self.assert_shared_running_probe_pauses(malformed_route=False)

    def test_shared_running_probe_pauses_when_machine_route_is_malformed(self):
        self.assert_shared_running_probe_pauses(malformed_route=True)

    def assert_shared_running_probe_pauses(self, *, malformed_route):
        from .lifecycle import Lifecycle
        from .native_resources import suspend_owned

        queue, controller = self.shared_controller()
        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        [operation] = self.adapter.starts
        original = queue.configuration()

        def suspend(lifecycle, state, *, ownership_lost=False):
            suspend_owned(
                self.journal,
                state,
                ownership_lost=ownership_lost,
                executor=self.executor,
            )

        if malformed_route:
            queue.configuration_document["profiles"][0]["projects"][0][
                "effective"
            ] = None
        else:
            self.enterContext(
                patch.object(
                    controller, "shared_checkpoint", side_effect=UnavailableError
                )
            )
        with (
            patch.object(controller, "probe", return_value=original),
            patch.object(
                controller.stop, "wait", side_effect=lambda _: controller.stop.set()
            ),
            patch.object(self.executor, "status", return_value={"state": "running"}),
            patch.object(
                Lifecycle, "suspend_owned", autospec=True, side_effect=suspend
            ),
        ):
            controller.run()
        self.assertEqual(self.executor.paused, {operation})
        self.assertTrue(controller.pending_preflight(self.journal.load()))
        self.assertEqual(self.adapter.starts, [operation])
        self.assertEqual(queue.claims, [])

    def test_shared_probe_low_disk_pause_needs_no_retention_round_trip(self):
        from .maintenance import Maintenance

        queue, controller = self.shared_controller()
        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        [operation] = self.adapter.starts
        disk_usage = Mock(return_value=SimpleNamespace(free=0))
        controller.maintenance = Maintenance(
            queue, self.journal, self.journal.directory, disk_usage=disk_usage
        )

        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        disk_usage.assert_called_once_with(self.journal.directory)
        self.assertEqual(self.executor.paused, {operation})
        self.assertTrue(controller.pending_preflight(self.journal.load()))
        self.assertFalse(any("/retention/" in path for _, path, _ in queue.calls))

    def test_uncertain_unprepared_probe_retirement_survives_restart(self):
        from .native_resources import suspend_owned
        from .shared_dispatch import TaskSelection

        queue, controller = self.shared_controller()
        self.preflight.select_candidate_mode(self.executor.capabilities())
        selection = TaskSelection(
            31,
            1,
            "native",
            7,
            "selected-profile",
            "machine",
            "candidate-set",
            self.preflight.manual_only,
            None,
            {
                "backend": "codex",
                "credential_id": 1,
                "credential_version": 2,
                "model": "model",
            },
        )
        operation = str(uuid4())
        self.state["native_preflight"] = {
            "accounts": {
                "fixture": {
                    "pending": True,
                    "selection": selection.data(),
                    "request": {
                        "run_id": str(uuid4()),
                        "operation_id": operation,
                        "model": "model",
                        "deadline": (
                            datetime.now(timezone.utc) + timedelta(minutes=2)
                        ).isoformat(),
                        "policy": self.configuration["projects"][0]["execution_policy"],
                    },
                },
            },
        }
        self.journal.save(self.state)

        def stop_unknown(_):
            [saved] = controller.pending_preflight(self.journal.load())
            self.assertTrue(saved["retiring"])
            return {"state": "unknown"}

        with patch.object(self.executor, "stop", side_effect=stop_unknown) as stop:
            with self.assertRaises(ReconciliationRequired):
                suspend_owned(
                    self.journal,
                    self.state,
                    ownership_lost=True,
                    executor=self.executor,
                )
            restarted = Controller(queue, self.journal, backends=controller.backends)
            self.assertEqual(
                restarted.cycle(self.journal.load(), queue.configuration()),
                "preflight_pending",
            )
        self.assertEqual(
            [call.args for call in stop.call_args_list], [(operation,), (operation,)]
        )
        self.assertEqual(self.adapter.prepared, [])
        self.assertEqual(queue.claims, [])

    def test_lost_controller_proof_cannot_clear_uncertain_probe_termination(self):
        from .native_resources import suspend_owned

        queue, controller = self.shared_controller()
        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        [operation] = self.adapter.starts
        state = self.journal.load()
        with patch.object(
            self.executor, "stop", return_value={"state": "unknown"}
        ) as stop:
            with self.assertRaisesRegex(
                ReconciliationRequired, "termination remains uncertain"
            ):
                suspend_owned(
                    self.journal, state, ownership_lost=True, executor=self.executor
                )
        stop.assert_called_once_with(operation)
        [entry] = controller.pending_preflight(self.journal.load())
        self.assertTrue(entry["retiring"])
        self.assertEqual(self.executor.purged, [])

        suspend_owned(self.journal, state, ownership_lost=True, executor=self.executor)
        self.assertFalse(controller.pending_preflight(self.journal.load()))
        self.assertEqual(self.executor.purged, [operation])

    def test_last_claim_read_blocks_worker_boot_capacity_or_qualification_change(self):
        queue, controller = self.shared_controller()
        self.assertEqual(
            controller.cycle(self.state, queue.configuration()), "preflight_pending"
        )
        [operation] = self.adapter.starts
        self.adapter.state = "exited"
        receipt = self.executor.termination_receipt(operation)
        receipt.update(state="exited", resources_terminated=True)
        with patch.object(self.executor, "termination_receipt", return_value=receipt):
            self.assertEqual(
                controller.cycle(self.state, queue.configuration()), "preflight_pending"
            )

        original_capabilities = self.executor.capabilities
        original_prepare = self.journal.prepare
        for changed in (
            {"worker_boot": str(uuid4())},
            {"accepting_work": False},
            {"qualified": False},
        ):
            with self.subTest(changed=changed):
                saved_intent = False

                def prepare(*args):
                    nonlocal saved_intent
                    original_prepare(*args)
                    saved_intent = True

                def capabilities():
                    current = original_capabilities()
                    return {**current, **changed} if saved_intent else current

                with (
                    patch.object(self.journal, "prepare", side_effect=prepare),
                    patch.object(
                        self.executor, "capabilities", side_effect=capabilities
                    ),
                ):
                    self.assertEqual(
                        controller.cycle(self.state, queue.configuration()), "wait"
                    )
                self.assertTrue(saved_intent)
                self.assertIsNone(self.journal.load()["operation"])
                self.assertIsNone(self.journal.load()["gates"]["pending_claim"])
        self.assertEqual(queue.claims, [])
        self.assertEqual(self.adapter.starts, [operation])

    def usage_checkpoint(self, read_usage):
        self.configuration = {**deepcopy(CONFIG), **self.configuration}
        self.configuration["accounts"] = [{"backend": "codex", "credential_id": 1}]
        self.configuration["global"]["token_budget"] = {
            "id": 1,
            "name": "Fixture budget",
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 30,
        }
        self.queue.configuration = lambda: deepcopy(self.configuration)
        self.queue.gate_report = Mock()
        usage = SimpleNamespace(read_usage=read_usage)
        gates = GateEvaluator(self.journal, adapters={("codex", 1): usage})

        def check(*, active_prompt=False, verify_authority=None):
            if active_prompt:
                return True
            decision = gates.evaluate(self.configuration, self.state)
            if decision.allowed and verify_authority is not None:
                verify_authority()
            return decision.allowed and gates.current(decision)

        return check

    def test_budget_checked_after_repository_reads_before_authentication_starts(self):
        self.queue.candidates = [1]
        remaining = 90

        def read_usage(account, observed):
            return UsageReading(
                True,
                (
                    UsageWindow("weekly", remaining, observed),
                    UsageWindow("five_hour", 90, observed),
                ),
            )

        check = self.usage_checkpoint(read_usage)

        def read_repository(grant, project):
            nonlocal remaining
            remaining = 40
            return {"read_verified": True}

        self.assertTrue(check())
        self.assertEqual(self.adapter.prepared, [])
        with patch.object(self.preflight, "github_check", read_repository):
            self.assertEqual(self.select(dispatch_checkpoint=check), [])
        [operation] = self.adapter.prepared
        self.assertEqual(self.adapter.starts, [])
        self.assertEqual(self.executor.purged, [operation])
        self.assertFalse(
            self.preflight.pending_accounts(self.state["native_preflight"])
        )

        self.state = self.journal.load()
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_reserve"]
        )
        remaining = 41
        self.assertEqual(self.select(dispatch_checkpoint=check), [])
        [started] = self.adapter.starts
        self.assertNotEqual(started, operation)
        self.adapter.state = "exited"
        remaining = 40
        self.preflight.settle_pending(
            self.state["native_preflight"],
            self.state,
            self.configuration,
            dispatch_checkpoint=check,
        )
        self.assertFalse(
            self.preflight.pending_accounts(self.state["native_preflight"])
        )
        self.assertEqual(self.adapter.starts, [started])
        self.assertEqual(self.state["gates"]["counts"], {})

    def test_candidate_removed_during_fresh_usage_read_cannot_start_authentication(
        self,
    ):
        self.queue.candidates = [1]

        def read_usage(account, observed):
            self.queue.candidates = []
            return UsageReading(
                True,
                (
                    UsageWindow("weekly", 90, observed),
                    UsageWindow("five_hour", 90, observed),
                ),
            )

        check = self.usage_checkpoint(read_usage)
        self.assertEqual(self.select(dispatch_checkpoint=check), [])
        self.assertEqual(len(self.adapter.prepared), 1)
        self.assertEqual(self.adapter.starts, [])
        self.assertEqual(self.select(dispatch_checkpoint=check), [])
        self.assertEqual(self.executor.purged, self.adapter.prepared)

    def test_denied_prepared_codex_probe_does_not_hold_ready_ollama(self):
        self.verify_blocked_codex_probe_does_not_hold_ready_ollama()

    def test_authority_error_on_prepared_codex_probe_does_not_hold_ready_ollama(self):
        self.verify_blocked_codex_probe_does_not_hold_ready_ollama(
            authority_error=ConflictError("Selected preflight grant was revoked")
        )

    def verify_blocked_codex_probe_does_not_hold_ready_ollama(
        self, *, authority_error=None
    ):
        self.configuration["schema_version"] = 2
        self.queue.candidates = [1, 2]
        self.configuration["projects"][1]["effective"][
            "implementation_backend"
        ] = "opencode"
        ollama = SimpleNamespace(
            diagnostics=lambda *args, **kwargs: {
                "native_agent_ready": True,
                "reason": "Fixture Ollama authentication passed.",
            }
        )
        self.preflight.registry = SimpleNamespace(
            create=lambda provider, _: self.adapter if provider == "codex" else ollama
        )
        observed = []

        def checkpoint(*, selected_accounts, verify_authority=None):
            observed.append((selected_accounts, verify_authority is not None))
            if verify_authority is None:
                return True
            if authority_error is not None:
                with patch.object(
                    self.preflight, "selected_grant", side_effect=authority_error
                ):
                    verify_authority()
            return False

        self.assertEqual(self.select(dispatch_checkpoint=checkpoint), [2])
        [operation] = self.adapter.prepared
        self.assertEqual(self.executor.stopped, [operation])
        self.assertEqual(self.executor.purged, [operation])
        self.assertEqual(self.adapter.starts, [])
        self.assertFalse(
            self.preflight.pending_accounts(self.state["native_preflight"])
        )
        self.assertEqual(
            observed,
            [
                ([{"backend": "codex", "credential_id": 1}], False),
                ([{"backend": "codex", "credential_id": 1}], True),
            ],
        )

    def test_preflight_grant_revoked_during_usage_blocks_authentication(self):
        revoked = False

        def read_usage(account, observed):
            nonlocal revoked
            revoked = True
            return UsageReading(
                True,
                (
                    UsageWindow("weekly", 90, observed),
                    UsageWindow("five_hour", 90, observed),
                ),
            )

        check = self.usage_checkpoint(read_usage)
        request = self.queue.request

        def selected_grant(method, path, payload=None, **kwargs):
            if (
                revoked
                and path.endswith("/secrets/")
                and payload.get("backend") == "codex"
            ):
                raise ConflictError("Selected preflight grant was revoked")
            return request(method, path, payload, **kwargs)

        with patch.object(self.queue, "request", side_effect=selected_grant):
            self.assertEqual(self.select(dispatch_checkpoint=check), [])
        self.assertTrue(revoked)
        self.assertEqual(len(self.adapter.prepared), 1)
        self.assertEqual(self.adapter.starts, [])
        self.assertEqual(self.executor.purged, self.adapter.prepared)
        self.assertFalse(
            self.preflight.pending_accounts(self.state["native_preflight"])
        )
        self.assertTrue(self.state["gates"]["checkpoint"]["allowed"])
        self.assertEqual(self.configuration["revision"], "revision")

    def test_expired_held_probe_is_retired_without_failed_authentication(self):
        self.interrupt_before_auth_start()
        [operation] = self.adapter.prepared
        self.assertEqual(self.adapter.starts, [])
        self.state = self.journal.load()
        [entry] = self.state["native_preflight"]["accounts"].values()
        after_deadline = datetime.fromisoformat(
            entry["request"]["deadline"]
        ) + timedelta(seconds=1)
        self.queue.candidates = []
        with patch("viberr_runner.native_preflight.now", return_value=after_deadline):
            self.assertEqual(self.select(dispatch_checkpoint=lambda **_: False), [])
        self.assertEqual(self.executor.stopped, [operation])
        self.assertEqual(self.executor.purged, [operation])
        self.assertEqual(entry, {})
        self.assertFalse(
            self.preflight.pending_accounts(self.state["native_preflight"])
        )

    def test_running_probe_resumes_under_active_only_controls(self):
        self.select()
        [operation] = self.adapter.starts
        checks = []
        allow_existing = False

        def checkpoint(*, active_prompt=False):
            checks.append(active_prompt)
            return active_prompt and allow_existing

        self.assertEqual(self.select(dispatch_checkpoint=checkpoint), [])
        self.assertEqual(self.executor.paused, {operation})
        self.state = self.journal.load()
        allow_existing = True
        self.assertEqual(self.select(dispatch_checkpoint=checkpoint), [])
        self.assertEqual(checks, [True, True])
        self.assertEqual(self.executor.paused, set())
        self.assertEqual(self.executor.resumed, [operation])
        self.assertEqual(self.adapter.starts, [operation])
        [entry] = self.state["native_preflight"]["accounts"].values()
        self.assertNotIn("retry_at", entry)
        self.assertNotIn("failures", entry)

    def test_candidate_removed_during_active_checkpoint_cannot_resume_authentication(
        self,
    ):
        self.select()
        [operation] = self.adapter.starts
        self.assertEqual(self.select(dispatch_checkpoint=lambda **_: False), [])
        self.assertEqual(self.executor.paused, {operation})

        def checkpoint(*, active_prompt=False):
            self.assertTrue(active_prompt)
            self.queue.candidates = []
            return True

        self.assertEqual(self.select(dispatch_checkpoint=checkpoint), [])
        self.assertEqual(self.executor.resumed, [])
        self.assertEqual(self.executor.purged, [operation])
        self.assertEqual(self.adapter.prepared, [operation])

    def test_disconnected_subscription_cannot_resume_a_paused_preflight(self):
        self.select()
        [operation] = self.adapter.starts
        self.assertEqual(self.select(dispatch_checkpoint=lambda **_: False), [])
        self.assertEqual(self.executor.paused, {operation})
        self.state = self.journal.load()
        self.configuration["credentials"][0]["revoked_at"] = "2026-12-20T22:00:00+00:00"
        self.assertEqual(
            self.select(
                dispatch_checkpoint=lambda active_prompt=False, **_: active_prompt
            ),
            [],
        )
        self.assertEqual(self.executor.resumed, [])
        self.assertEqual(self.executor.stopped, [operation])

    def test_active_preflight_is_polled_before_a_long_idle_interval(self):
        controller = Controller(self.queue, self.journal)
        configuration = {"global": {"polling_interval_seconds": 600}}
        with (
            patch.object(controller, "probe", return_value=configuration),
            patch.object(controller, "cycle", return_value="preflight_pending"),
            patch.object(
                controller.stop, "wait", side_effect=lambda _: controller.stop.set()
            ) as wait,
        ):
            controller.run()
        wait.assert_called_once_with(5)

    def test_active_only_settlement_retains_pending_probe_when_worker_is_unavailable(
        self,
    ):
        from viberr_executor.client import ExecutorUnavailable

        self.select()
        [operation] = self.adapter.starts
        checkpoint = Mock(return_value=True)
        with patch.object(
            self.executor,
            "capabilities",
            side_effect=ExecutorUnavailable("Fixture worker unavailable"),
        ):
            self.preflight.settle_pending(
                self.state["native_preflight"],
                self.state,
                self.configuration,
                dispatch_checkpoint=checkpoint,
            )
        [entry] = self.journal.load()["native_preflight"]["accounts"].values()
        self.assertTrue(entry["pending"])
        self.assertEqual(entry["request"]["operation_id"], operation)
        self.assertIn("Fixture worker unavailable", entry["reason"])
        checkpoint.assert_not_called()

    def test_active_only_settlement_after_restart_filters_out_unqualified_issue_intake(
        self,
    ):
        self.queue.manual_candidates = [1]
        self.select()
        [operation] = self.adapter.starts
        self.select(dispatch_checkpoint=lambda **_: False)
        self.state = self.journal.load()
        self.preflight.manual_only = False
        self.queue.manual_candidates = []

        self.preflight.settle_pending(
            self.state["native_preflight"],
            self.state,
            self.configuration,
            dispatch_checkpoint=lambda **_: True,
        )
        self.assertTrue(self.preflight.manual_only)
        self.assertEqual(self.executor.purged, [operation])
        self.assertEqual(self.executor.resumed, [])

    def test_idle_queue_makes_no_secret_requests_or_paid_probe(self):
        self.queue.candidates = []
        self.assertEqual(self.select(), [])
        self.assertEqual(self.adapter.prepared, [])
        self.assertEqual(len(self.queue.calls), 1)

    def test_missing_intake_qualification_only_preflights_manual_work(self):
        self.queue.manual_candidates = []
        self.assertEqual(self.select(), [])
        self.assertTrue(self.preflight.manual_only)
        self.assertIn("Factory", self.preflight.intake_readiness_error)
        self.assertEqual(self.adapter.starts, [])
        self.assertEqual(len(self.queue.calls), 1)

        self.queue.manual_candidates = [2]
        self.select()
        self.adapter.state = "exited"
        self.assertEqual(self.select(), [2])
        self.assertEqual(len(self.adapter.starts), 1)

    def test_missing_reviewer_qualification_leaves_coding_available(self):
        self.queue.review_candidates = [1]
        self.configuration["projects"][0]["review_dispatch_available"] = True
        self.select()
        self.adapter.state = "exited"

        self.assertEqual(self.select(), [1, 2])
        self.assertEqual(self.preflight.review_projects, [])
        self.assertIn(
            "Factory", self.state["native_preflight"]["reviews"]["1"]["reason"]
        )
        self.assertEqual(len(self.adapter.starts), 1)

    def qualify_read_only_workflows(self):
        self.enterContext(
            patch(
                "viberr_runner.native_conformance.require_factory_capabilities",
                return_value={
                    "reviewer-code": {
                        "qualification": {"image_digest": self.stdlib.image}
                    }
                },
            )
        )
        return self.enterContext(
            patch("viberr_runner.native_conformance.require_private_review")
        )

    def test_eligible_workflows_prove_only_their_distinct_models(self):
        self.qualify_read_only_workflows()
        first, second = self.configuration["projects"]
        first.update(review_dispatch_available=True, analysis_dispatch_available=True)
        first["effective"]["analysis_model"] = "analysis-model"
        first["execution_policy"]["validation_profile"] = self.stdlib.profile_id
        second["review_dispatch_available"] = True
        second["effective"].update(
            review_model="review-model", analysis_model="unused-model"
        )
        self.queue.candidates = [1]
        self.queue.review_candidates = [1, 2]
        self.queue.analysis_candidates = [1, 2]

        for model in ("model", "review-model", "analysis-model"):
            self.assertEqual(self.select(), [])
            self.assertEqual(self.adapter.prepared_models[-1], model)
            self.adapter.state = "exited"
        self.assertEqual(self.select(), [1])
        self.assertEqual(self.preflight.review_projects, [1, 2])
        self.assertEqual(self.preflight.analysis_projects, [1])
        self.assertEqual(
            self.adapter.prepared_models, ["model", "review-model", "analysis-model"]
        )

    def test_restart_retires_review_probe_when_only_an_ineligible_project_keeps_its_model(
        self,
    ):
        self.qualify_read_only_workflows()
        first, second = self.configuration["projects"]
        first["review_dispatch_available"] = True
        first["effective"]["review_model"] = "former-review-model"
        second["effective"]["implementation_model"] = "former-review-model"
        self.queue.candidates = []
        self.queue.review_candidates = [1]
        self.assertEqual(self.select(), [])
        [operation] = self.adapter.starts

        self.state = self.journal.load()
        first["effective"]["review_model"] = "replacement-review-model"
        self.assertEqual(self.select(), [])
        self.assertEqual(self.executor.stopped, [operation])
        self.assertEqual(
            self.adapter.prepared_models,
            ["former-review-model", "replacement-review-model"],
        )
        self.adapter.state = "exited"
        self.assertEqual(self.select(), [])
        self.assertEqual(self.preflight.review_projects, [1])
        proofs = [
            entry["proof"]["account"]["model"]
            for entry in self.state["native_preflight"]["accounts"].values()
            if "proof" in entry
        ]
        self.assertEqual(proofs, ["replacement-review-model"])

    def test_invalid_review_model_does_not_fall_back_or_request_credentials(self):
        first = self.configuration["projects"][0]
        first["review_dispatch_available"] = True
        first["effective"]["review_model"] = ""
        self.queue.candidates = []
        self.queue.review_candidates = [1]

        self.assertEqual(self.select(), [])
        self.assertEqual(self.preflight.review_projects, [])
        self.assertEqual(self.adapter.prepared, [])
        self.assertEqual(len(self.queue.calls), 1)
        self.assertIn(
            "valid native CLI model",
            self.state["native_preflight"]["reviews"]["1"]["reason"],
        )

    def test_reselected_model_waits_for_recorded_retirement_before_a_new_probe(self):
        self.select()
        [original] = self.adapter.starts
        self.queue.candidates = []
        with patch.object(
            self.executor, "stop", return_value={"state": "running"}
        ) as stop:
            self.assertEqual(self.select(), [])
            self.state = self.journal.load()
            self.queue.candidates = [1]
            checkpoint = Mock(return_value=True)
            self.assertEqual(self.select(dispatch_checkpoint=checkpoint), [])
            self.assertEqual(
                [call.args for call in stop.call_args_list], [(original,), (original,)]
            )
            checkpoint.assert_not_called()
            self.assertEqual(self.adapter.prepared, [original])

        self.assertEqual(self.select(), [])
        self.assertEqual(self.executor.purged, [original])
        self.assertEqual(len(self.adapter.starts), 2)
        self.assertNotEqual(self.adapter.starts[1], original)

    def test_merge_policy_is_rejected_before_secrets_or_paid_probe(self):
        for project in self.configuration["projects"]:
            project["execution_policy"]["delivery_mode"] = "merge"
        self.assertEqual(self.select(), [])
        self.assertEqual(self.adapter.prepared, [])
        self.assertEqual(self.adapter.starts, [])
        self.assertEqual(len(self.queue.calls), 1)
        for report in self.state["native_preflight"]["projects"].values():
            self.assertIn("human", report["reason"])

    def test_eligible_projects_share_one_journaled_authentication_operation(self):
        self.configuration["projects"][1]["execution_policy"][
            "validation_profile"
        ] = self.stdlib.profile_id
        self.assertEqual(self.select(), [])
        self.assertEqual(len(self.adapter.starts), 1)
        self.adapter.state = "exited"
        self.assertEqual(self.select(), [1, 2])
        self.assertEqual(len(self.adapter.prepared), 1)
        self.assertEqual(len(self.adapter.starts), 1)

    def test_unsupported_or_uninstalled_recipe_blocks_preflight_before_secrets(self):
        self.configuration["projects"][0]["execution_policy"][
            "validation_profile"
        ] = "unsupported"
        self.configuration["projects"][1]["execution_policy"][
            "validation_profile"
        ] = self.stdlib.profile_id
        self.executor.profiles.remove(self.stdlib.executor_profiles()[0])
        self.assertEqual(self.select(), [])
        self.assertEqual(len(self.queue.calls), 1)
        self.assertEqual(self.adapter.prepared, [])
        reports = self.state["native_preflight"]["projects"]
        self.assertIn("not installed", reports["1"]["reason"])
        self.assertIn("every required validation", reports["2"]["reason"])

    def test_unknown_probe_after_restart_keeps_the_original_operation(self):
        self.select()
        original = deepcopy(self.state["native_preflight"])
        self.adapter.state = "unknown"
        recovered = self.journal.load()
        self.assertEqual(self.select(state=recovered), [])
        self.assertEqual(self.adapter.prepared, self.adapter.starts)
        self.assertEqual(
            set(recovered["native_preflight"]["accounts"]), set(original["accounts"])
        )

    def test_rotation_stops_pending_authentication_instead_of_starting_another(self):
        self.select()
        self.configuration["credentials"][0]["secret_version"] = 3
        self.queue.candidates = []
        self.select()
        self.assertEqual(self.executor.stopped, self.adapter.starts)
        self.assertEqual(len(self.adapter.starts), 1)

    def test_executor_storage_reset_fences_preflight_recovery(self):
        self.select()
        self.executor.instance = str(uuid4())
        with self.assertRaises(ReconciliationRequired):
            self.select()
        self.assertEqual(len(self.adapter.starts), 1)

    def test_expired_unprepared_probe_does_not_create_a_new_identity(self):
        request = {
            "run_id": str(uuid4()),
            "operation_id": str(uuid4()),
            "deadline": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        }
        self.state["native_preflight"] = {
            "accounts": {"old": {"pending": True, "request": request}},
            "projects": {},
        }
        self.queue.candidates = []
        self.select()
        self.assertEqual(self.executor.stopped, [request["operation_id"]])
        self.assertEqual(self.adapter.prepared, [])

    def test_expired_unprepared_journal_retires_the_worker_record_before_replacement(
        self,
    ):
        self.interrupt_before_auth_start()
        self.state = self.journal.load()
        [entry] = self.state["native_preflight"]["accounts"].values()
        original = entry["request"]["operation_id"]
        entry.pop("session")
        self.journal.save(self.state)
        after_deadline = datetime.fromisoformat(
            entry["request"]["deadline"]
        ) + timedelta(seconds=1)

        with patch("viberr_runner.native_preflight.now", return_value=after_deadline):
            self.assertEqual(self.select(), [])
        self.assertEqual(self.executor.purged, [original])
        [started] = self.adapter.starts
        self.assertNotEqual(started, original)

    def interrupt_before_auth_start(self):
        from viberr_executor.client import ExecutorUnavailable

        with patch.object(
            self.adapter,
            "start",
            side_effect=ExecutorUnavailable(
                "Fixture worker disconnected before start."
            ),
        ):
            self.select()

    def test_exited_probe_without_descendant_proof_keeps_the_original_fence(self):
        self.select()
        self.adapter.state = "exited"
        self.adapter.terminated = False
        self.assertEqual(self.select(), [])
        self.assertTrue(self.preflight.pending_accounts(self.state["native_preflight"]))
        self.assertEqual(len(self.adapter.starts), 1)
