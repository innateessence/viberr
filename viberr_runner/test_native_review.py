from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from .client import AmbiguousRequest, ConflictError, NotFoundError
from .journal import Journal
from .lifecycle import Lifecycle
from .native_contract import digest
from .native_lifecycle import NativeLifecycle
from .policy import default_execution_policy
from .recovery import ReconciliationRequired

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import unpack
    from viberr_executor.validation_profile import ValidationProfile

    from .review_contract import REVIEW_PROMPT, blob_sha, review_source
    from .test_factory_spec_sessions import RoleExecutor
    from .test_review_contract import review_bundle, review_finding


class ReviewQueue:
    def __init__(self, bundle):
        self.bundle = bundle
        self.calls = []
        self.evidence = {}
        self.finishes = []
        self.source_changed = False
        self.current_pull = dict(bundle.get("pull", {}))
        self.source_unavailable = False
        self.lose_intent = False
        self.drop_intent = False
        self.lose_result = False
        self.lose_finish = False

    def request(self, method, path, payload=None, *, query=None):
        self.calls.append((method, path, deepcopy(payload), query))
        if path.endswith("/candidates/"):
            return {
                "configuration_revision": "fixture",
                "project_ids": [7],
                "review_project_ids": [7],
            }
        if path.endswith("/secrets/"):
            assert payload.get("purpose") == "implementation" or payload == {
                "scope": "preflight",
                "backend": "codex",
                "credential_id": 1,
            }
            return {
                "credential": {
                    "id": 1,
                    "provider": "codex",
                    "kind": "login",
                    "version": 2,
                },
                "material": {"secret": "private-selected-login-reference"},
            }
        if path.endswith("/review/source/"):
            if payload["mode"] == "check":
                if self.source_changed or self.current_pull != self.bundle["pull"]:
                    raise ConflictError("Fixture source changed.")
                if self.source_unavailable:
                    raise AmbiguousRequest("Review source is temporarily unavailable.")
                return {"eligible": True}
            assert payload["mode"] == "bundle"
            assert payload["role_profile"]["source_access"] == "read_only"
            return {
                "eligible": True,
                "source_digest": hashlib.sha256(review_source(self.bundle)).hexdigest(),
                "bundle": self.bundle,
            }
        if path.endswith("/artifacts/"):
            identifier = payload["operation_id"]
            if payload["kind"] == "native_intent" and self.drop_intent:
                self.drop_intent = False
                raise AmbiguousRequest("Fixture lost the intent before storage.")
            response = {
                "evidence": {
                    key: payload[key] for key in ("operation_id", "kind", "data")
                }
            }
            self.evidence.setdefault(identifier, response)
            assert response == self.evidence[identifier]
            if payload["kind"] == "native_intent" and self.lose_intent:
                self.lose_intent = False
                raise AmbiguousRequest("Fixture lost the intent response.")
            if payload["kind"] == "native_agent" and self.lose_result:
                self.lose_result = False
                raise AmbiguousRequest("Fixture lost the agent result response.")
            return response
        if method == "GET" and "/operations/" in path:
            response = self.evidence.get(path.split("/")[-2])
            if response is None:
                raise NotFoundError("Fixture operation was not committed.")
            return {"response": response}
        if path.endswith("/finish/"):
            if self.lose_finish:
                self.lose_finish = False
                raise AmbiguousRequest(
                    "Fixture finish response was lost before completion."
                )
            self.finishes.append(deepcopy(payload))
            return {}
        if path.endswith(("/native/status/", "/cancellation/")):
            return {}
        raise AssertionError(f"Unexpected review API call: {method} {path}")

    def artifacts(self, kind):
        return [
            value["evidence"]["data"]
            for value in self.evidence.values()
            if value["evidence"]["kind"] == kind
        ]


@skipUnless(SDK_AVAILABLE, "Install the native-runtime extra for private review tests")
class NativeReviewTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.journal = self.enterContext(Journal(Path(temporary.name) / "runner"))
        self.bundle = review_bundle()
        self.report = {"findings": []}
        self.queue = ReviewQueue(self.bundle)
        self.profile = ValidationProfile(
            "sha256:" + "a" * 64, "sha256:" + "b" * 64, "c" * 64
        )
        self.executor = RoleExecutor(self.profile)
        self.executor.role_profiles = {
            "reviewer-code": self.executor.role_profiles["reviewer-code"]
        }
        self.executor.profiles = [
            self.executor.agent,
            *self.executor.role_profiles.values(),
        ]
        self.executor.results["reviewer-code"] = self.report
        self.executor.no_change = True
        self.blocked = set()
        self.host = Lifecycle(self.queue, self.journal, self.checkpoint)
        self.run_id = str(uuid4())
        self.snapshot = {
            "execution_kind": "native",
            "execution_policy": default_execution_policy(),
            "review": {
                **self.bundle["pull"],
                "base_ref": "main",
                "head_ref": "fork-patch",
            },
            "effective": {
                "implementation_backend": "codex",
                "implementation_credential_id": 1,
                "implementation_model": "model",
                "issue_credential_id": 2,
            },
            "global": {
                "task_timeout_seconds": 600,
                "implementation_timeout_seconds": 300,
            },
        }
        self.state = self.journal.load()
        self.state["run"] = {
            "run": {
                "id": self.run_id,
                "created_at": datetime.now(UTC).isoformat(),
                "configuration_snapshot": self.snapshot,
            },
            "item": {"claim_token": str(uuid4())},
        }

    def checkpoint(self, *, checkpoint="stage", verify_authority=None, resume=False):
        if checkpoint in self.blocked:
            return False
        if verify_authority:
            verify_authority()
        return True

    def step(self):
        return NativeLifecycle(self.host, executor=self.executor).step(self.state)

    def review_files(self, count=9):
        template = self.bundle["files"][0]
        files = [
            {**template, "path": f"file-{number:02d}.py"}
            for number in range(1, count + 1)
        ]
        content = "first\nsecond\nnew\n"
        files[-1].update(
            status="added",
            additions=3,
            deletions=0,
            blob_sha=blob_sha(content.encode(), 40),
            patch="@@ -0,0 +1,3 @@\n+first\n+second\n+new",
            content=content,
        )
        self.bundle["files"] = files
        return files

    def cancel(self):
        self.state = self.journal.load()
        self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
            UTC
        ).isoformat()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_review_only_preflight_requires_selected_account_and_read_only_worker(self):
        run = self.state.pop("run")
        review_model = "review-model"
        config = {
            "revision": "fixture",
            "credentials": [{"id": 1, "secret_version": 2}],
            "projects": [
                {
                    "project_id": 7,
                    "effective": {
                        **self.snapshot["effective"],
                        "review_backend": "codex",
                        "review_credential_id": 1,
                        "review_model": review_model,
                    },
                    "execution_policy": self.snapshot["execution_policy"],
                    "review_dispatch_available": True,
                    "native_dispatch_available": False,
                    "review_errors": [],
                    "errors": ["unsupported_checks"],
                }
            ],
        }
        engine = NativeLifecycle(self.host, executor=self.executor)
        with patch.object(self.host, "native_engine", return_value=engine):
            self.host.ready(config, self.state, dispatch_checkpoint=lambda **_: True)
            self.assertTrue(
                self.host.ready(
                    config, self.state, dispatch_checkpoint=lambda **_: True
                )
            )
        self.assertEqual(engine.ready_projects, [])
        self.assertEqual(engine.preflight.review_projects, [7])
        self.assertTrue(engine.preflight.manual_only)
        self.assertEqual(
            self.queue.calls[0][3],
            {
                "include_reviews": "true",
                "include_analysis": "true",
                "manual_only": "true",
            },
        )
        self.assertEqual(len(self.executor.started), 1)
        [probe] = self.executor.manifests.values()
        self.assertEqual(probe["profile_id"], "native-default")
        self.assertEqual(
            json.loads(self.executor.artifacts[probe["context_digest"]])["model"],
            review_model,
        )

        self.snapshot["effective"]["implementation_model"] = review_model
        self.state["run"] = run
        self.assertEqual(self.step(), "wait")
        session = self.state["native"]["review"]["session"]
        self.assertEqual(session["manifest"]["profile_id"], "factory-reviewer-code")
        self.assertEqual(session["account"]["model"], review_model)

    def test_review_uses_only_the_pinned_archive_and_rechecks_before_finishing(self):
        self.report["findings"].append(review_finding())
        self.step()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.started), 1)
        operation = self.executor.started[0]
        manifest = self.executor.manifests[operation]
        self.assertEqual(manifest["profile_id"], "factory-reviewer-code")
        self.assertEqual(
            set(unpack(self.executor.artifacts[manifest["source_digest"]])),
            {"review.json"},
        )
        context = json.loads(self.executor.artifacts[manifest["context_digest"]])
        self.assertEqual(context["prompt"], REVIEW_PROMPT)
        self.assertIs(context["private_review"], True)
        self.assertEqual(context["model"], "model")
        self.assertFalse(
            (self.host.workspaces.directory / self.run_id / "checkout").exists()
        )
        self.assertEqual(self.queue.finishes[0]["review_report"], self.report)
        self.assertEqual(self.queue.finishes[0]["outcome"], "reviewed")
        self.assertEqual(self.queue.finishes[0]["result_url"], "")
        self.assertEqual(
            self.queue.artifacts("native_agent")[0]["receipt"]["export_digest"],
            manifest["source_digest"],
        )
        self.assertEqual(
            self.queue.artifacts("native_agent")[0]["report_digest"],
            digest(self.report),
        )
        self.assertEqual(
            len(self.queue.artifacts("native_termination")[0]["operations"]), 1
        )
        self.assertEqual(
            [
                body["mode"]
                for _, path, body, _ in self.queue.calls
                if path.endswith("/review/source/")
            ],
            ["bundle", "check", "check"],
        )

    def test_nine_file_review_preserves_earlier_and_last_file_findings(self):
        files = self.review_files()
        first = review_finding(path=files[0]["path"])
        last = review_finding(path=files[-1]["path"], line=3)
        self.report["findings"] = [first]
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.step(), "continue")
        self.report["findings"] = [last]
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.step(), "continue")
        self.assertEqual(self.queue.finishes, [])
        self.assertEqual(self.step(), "reporting_pending")

        self.assertEqual(
            self.queue.finishes[0]["review_report"], {"findings": [first, last]}
        )
        intents = self.queue.artifacts("native_intent")
        agents = self.queue.artifacts("native_agent")
        (termination,) = self.queue.artifacts("native_termination")
        self.assertEqual(len(intents), 2)
        self.assertEqual(len(agents), 2)
        self.assertCountEqual(
            [operation["operation_id"] for operation in termination["operations"]],
            self.executor.started,
        )
        self.assertEqual(
            [entry["report_digest"] for entry in agents],
            [digest({"findings": [first]}), digest({"findings": [last]})],
        )
        for intent, acknowledged, operation, included in zip(
            intents, agents, self.executor.started, [files[:8], files[8:]], strict=True
        ):
            manifest = self.executor.manifests[operation]
            archive = self.executor.artifacts[manifest["source_digest"]]
            self.assertEqual(
                archive, review_source({"pull": self.bundle["pull"], "files": included})
            )
            self.assertEqual(
                intent["context_digest"], hashlib.sha256(archive).hexdigest()
            )
            self.assertEqual(intent["attempt"], 0)
            self.assertEqual(acknowledged["receipt"]["operation_id"], operation)
            session = intent["data"]["session"]
            self.assertEqual(
                session["account"], intents[0]["data"]["session"]["account"]
            )
            self.assertEqual(
                session["manifest"]["deadline"],
                intents[0]["data"]["session"]["manifest"]["deadline"],
            )
        self.assertEqual(
            [
                body["mode"]
                for _, path, body, _ in self.queue.calls
                if path.endswith("/review/source/")
            ],
            ["bundle", "check", "check", "check"],
        )

    def test_restart_replays_batch_evidence_and_budget_hold_without_repeating_work(
        self,
    ):
        files = self.review_files()
        self.assertEqual(self.step(), "wait")
        self.queue.lose_result = True
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.state = self.journal.load()
        with patch.object(self.executor, "logs", wraps=self.executor.logs) as logs:
            self.assertEqual(self.step(), "continue")
        logs.assert_not_called()

        self.queue.lose_intent = True
        self.blocked.add("model")
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.state = self.journal.load()
        self.assertEqual(self.step(), "wait")
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(self.queue.finishes, [])
        self.blocked.clear()
        last = review_finding(path=files[-1]["path"], line=3)
        self.report["findings"] = [last]
        self.executor.lose_start = True
        with self.assertRaises(ReconciliationRequired):
            self.step()
        self.state = self.journal.load()
        self.assertEqual(self.step(), "continue")
        self.queue.lose_finish = True
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.state = self.journal.load()
        self.assertEqual(self.step(), "reporting_pending")

        self.assertEqual(len(self.executor.started), 2)
        self.assertEqual(len(self.executor.manifests), 2)
        self.assertEqual(len(self.queue.artifacts("native_intent")), 2)
        self.assertEqual(
            [entry["report_digest"] for entry in self.queue.artifacts("native_agent")],
            [digest({"findings": []}), digest({"findings": [last]})],
        )
        finishes = [
            body for _, path, body, _ in self.queue.calls if path.endswith("/finish/")
        ]
        self.assertEqual(finishes, [self.queue.finishes[0]] * 2)

    def test_changed_head_between_batches_prevents_second_dispatch(self):
        self.review_files()
        self.step()
        self.step()
        self.queue.current_pull["head_sha"] = "c" * 40
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_batch_transition_respects_the_original_implementation_deadline(self):
        self.review_files()
        self.step()
        self.step()
        deadline = datetime.fromisoformat(
            self.state["native"]["deadline:implementation_timeout_seconds"]
        )
        with patch("viberr_runner.native_lifecycle.utcnow", return_value=deadline):
            self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_changed_base_after_complete_batches_withholds_combined_review(self):
        self.review_files()
        for _ in range(4):
            self.step()
        self.queue.current_pull["base_sha"] = "c" * 40
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.started), 2)
        self.assertEqual(len(self.queue.artifacts("native_agent")), 2)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_missing_prior_resource_inventory_holds_before_preparing_a_new_batch(self):
        self.review_files()
        self.step()
        self.step()
        self.state = self.journal.load()
        inventory = NativeLifecycle(self.host, executor=self.executor).resources.path(
            self.run_id
        )
        inventory.unlink()
        with self.assertRaisesRegex(
            ReconciliationRequired, "missing a completed batch resource"
        ):
            self.step()
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(len(self.executor.manifests), 1)
        self.assertEqual(self.queue.finishes, [])

    def test_paused_final_checkpoint_holds_before_reporting(self):
        self.review_files()
        for _ in range(4):
            self.step()
        self.blocked.add("periodic")
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.queue.finishes, [])
        self.state = self.journal.load()
        self.blocked.clear()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["review_report"], {"findings": []})

    def test_cross_batch_finding_fails_instead_of_reporting_partial_results(self):
        files = self.review_files()
        self.report["findings"] = [review_finding(path=files[0]["path"])]
        for _ in range(3):
            self.step()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.queue.artifacts("native_agent")), 1)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_combined_report_limit_withholds_every_finding(self):
        files = self.review_files()
        self.report["findings"] = [
            review_finding(path=entry["path"]) for entry in files[:6]
        ]
        self.step()
        self.step()
        self.report["findings"] = [
            review_finding(path=files[-1]["path"], impact=f"New failure {number}.")
            for number in range(5)
        ]
        self.step()
        self.step()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.queue.artifacts("native_agent")), 2)
        self.assertIn(
            "combined findings exceed", self.queue.finishes[0]["error_summary"]
        )
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_cancellation_recovers_pending_later_batch_result_without_a_report(self):
        self.review_files()
        for _ in range(3):
            self.step()
        self.queue.lose_result = True
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.cancel()
        self.assertEqual(len(self.executor.started), 2)
        self.assertEqual(len(self.queue.artifacts("native_agent")), 2)
        (termination,) = self.queue.artifacts("native_termination")
        self.assertEqual(len(termination["intent_ids"]), 2)

    def test_cancellation_does_not_register_an_absent_batch_intent(self):
        self.review_files()
        self.step()
        self.step()
        self.queue.drop_intent = True
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.cancel()
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(len(self.queue.artifacts("native_intent")), 1)
        (termination,) = self.queue.artifacts("native_termination")
        self.assertEqual(len(termination["operations"]), 1)
        self.assertTrue(
            all(state["state"] == "exited" for state in self.executor.states.values())
        )

    def test_cancellation_refuses_a_batch_request_with_different_content(self):
        self.review_files()
        self.step()
        self.queue.lose_result = True
        with self.assertRaises(AmbiguousRequest):
            self.step()

        saved = self.journal.load()
        pending = saved["request"]["payload"]
        for change in (
            {"claim_token": str(uuid4())},
            {"data": {**pending["data"], "schema_version": True}},
        ):
            with self.subTest(change=change):
                self.state = deepcopy(saved)
                self.state["request"]["payload"].update(change)
                self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
                    UTC
                ).isoformat()
                before = len(self.queue.calls)
                with self.assertRaisesRegex(ReconciliationRequired, "journal binding"):
                    self.step()
                self.assertFalse(
                    any(
                        "/operations/" in path or path.endswith("/artifacts/")
                        for _, path, _, _ in self.queue.calls[before:]
                    )
                )
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(self.queue.finishes, [])

    def test_unproven_review_tool_restrictions_block_a_claim_before_bundle_collection(
        self,
    ):
        capabilities = self.executor.capabilities()
        checks = capabilities["factory_roles"]["reviewer-code"]["qualification"][
            "checks"
        ]
        del checks["private_review_no_execution"]
        with patch.object(self.executor, "capabilities", return_value=capabilities):
            self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.manifests, {})
        self.assertFalse(
            any(path.endswith("/review/source/") for _, path, _, _ in self.queue.calls)
        )
        self.assertIn("tool restrictions", self.queue.finishes[0]["error_summary"])

    def test_restarts_reconcile_lost_intent_start_and_completion_responses(self):
        self.queue.lose_intent = True
        self.executor.lose_start = True
        self.queue.lose_finish = True
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.state = self.journal.load()
        with self.assertRaises(ReconciliationRequired):
            self.step()
        self.state = self.journal.load()
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.state = self.journal.load()
        self.assertEqual(self.step(), "reporting_pending")
        finishes = [
            payload
            for _, path, payload, _ in self.queue.calls
            if path.endswith("/finish/")
        ]
        self.assertEqual(len(finishes), 2)
        self.assertEqual(finishes[0], finishes[1])
        self.assertEqual(len(self.executor.manifests), 1)
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(len(self.queue.artifacts("native_intent")), 1)
        self.assertEqual(len(self.queue.artifacts("native_agent")), 1)

    def test_cancellation_recovers_a_lost_intent_and_confirms_worker_termination(self):
        self.queue.lose_intent = True
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.state = self.journal.load()
        self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
            UTC
        ).isoformat()
        self.step()
        self.assertEqual(self.executor.started, [])
        termination = self.queue.artifacts("native_termination")[0]
        self.assertEqual(len(termination["intent_ids"]), 1)
        self.assertTrue(termination["operations"][0]["canceled"])
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_held_model_dispatch_observes_changed_source_before_starting(self):
        self.blocked.add("model")
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.executor.started, [])
        self.blocked.clear()
        self.queue.source_changed = True
        self.step()
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_source_changes_after_model_exit_withhold_the_report(self):
        self.step()
        self.queue.source_changed = True
        self.step()
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(len(self.queue.artifacts("native_termination")), 1)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn("review_report", self.queue.finishes[0])

    def test_review_source_outage_exhausts_reads_without_launching(self):
        self.queue.source_unavailable = True
        for _ in range(2):
            self.assertEqual(self.step(), "wait")
            self.state = self.journal.load()
            for record in self.state["native"]["transport_reads"].values():
                record["retry_at"] = 0
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(len(self.executor.manifests), 1)
        self.assertEqual(len(self.queue.artifacts("native_termination")), 1)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")

    def test_restart_resumes_a_worker_paused_before_journal_acknowledgement(self):
        self.step()
        operation = self.executor.started[0]
        terminal = self.executor.states[operation]
        self.executor.states[operation] = {
            "operation_id": operation,
            "state": "running",
            "paused": True,
        }
        self.state = self.journal.load()
        self.queue.calls.clear()
        with patch.object(self.executor, "resume", create=True) as resume:
            self.assertEqual(self.step(), "wait")
        resume.assert_called_once_with(operation)
        self.assertTrue(
            any(
                path.endswith("/review/source/") and body["mode"] == "check"
                for _, path, body, _ in self.queue.calls
            )
        )
        self.executor.states[operation] = terminal
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.started, [operation])

    def test_modified_read_only_export_fails_review(self):
        self.executor.mutate_source = True
        self.step()
        self.step()
        self.assertEqual(self.queue.artifacts("native_agent"), [])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn("review_report", self.queue.finishes[0])
