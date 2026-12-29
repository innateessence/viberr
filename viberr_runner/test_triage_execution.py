from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import tempfile
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from . import test_native_review as fixture
from .client import AmbiguousRequest
from .journal import Journal
from .lifecycle import Lifecycle
from .native_contract import digest
from .native_lifecycle import NativeLifecycle
from .policy import default_execution_policy
from .recovery import ReconciliationRequired

if fixture.SDK_AVAILABLE:
    from viberr_executor.artifacts import unpack
    from viberr_executor.validation_profile import ValidationProfile

    from .test_factory_spec_sessions import RoleExecutor
    from .triage import TRIAGE_PROMPT, triage_context, triage_source


class TriageQueue(fixture.ReviewQueue):
    changed_digest = False
    source_superseded = False

    def request(self, method, path, payload=None, *, query=None):
        if path.endswith("/triage/source/"):
            self.calls.append((method, path, deepcopy(payload), query))
            if self.source_superseded:
                return {"eligible": False, "code": "triage_source_superseded"}
            source_digest = hashlib.sha256(triage_source(self.bundle)).hexdigest()
            if payload["mode"] == "bundle":
                return {
                    "eligible": True,
                    "source_digest": source_digest,
                    "bundle": self.bundle,
                }
            assert payload["mode"] == "check"
            return {
                "eligible": True,
                "source_digest": "f" * 64 if self.changed_digest else source_digest,
            }
        if path.endswith("/secrets/"):
            result = super().request(method, path, payload, query=query)
            return {**result, "access_mode": "triage-read-only"}
        return super().request(method, path, payload, query=query)


@skipUnless(
    fixture.SDK_AVAILABLE,
    "Install the native-runtime extra for issue assessment execution tests",
)
class TriageExecutionTests(TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.journal = self.enterContext(Journal(scratch / "runner"))
        self.bundle = triage_context(
            number=2,
            title="Implement support",
            body="This work requires #1 to be merged.",
            comments=[{"body": "Several clients need this."}],
            related=[{"number": 1, "title": "Add data model"}],
        )
        self.report = {
            "recommendation": "ready",
            "reason": "The scope is clear.",
            "question": "",
            "prerequisites": [{"number": 1, "evidence": self.bundle["body"]}],
        }
        self.queue = TriageQueue(self.bundle)
        self.profile = ValidationProfile(
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
            "c" * 64,
        )
        self.executor = RoleExecutor(self.profile)
        self.executor.results["reviewer-code"] = self.report
        self.blocked = set()
        self.host = Lifecycle(self.queue, self.journal, self.checkpoint)
        self.run_id = str(uuid4())
        self.state = self.journal.load()
        self.state["run"] = {
            "run": {
                "id": self.run_id,
                "created_at": datetime.now(UTC).isoformat(),
                "configuration_snapshot": {
                    "workflow": "triage",
                    "execution_kind": "native",
                    "execution_policy": default_execution_policy(),
                    "triage": {"number": 2},
                    "effective": {
                        "implementation_backend": "codex",
                        "implementation_credential_id": 1,
                        "implementation_model": "intake-model",
                    },
                    "global": {
                        "task_timeout_seconds": 600,
                        "implementation_timeout_seconds": 300,
                    },
                },
            },
            "item": {"source": "github", "claim_token": str(uuid4())},
        }

    def checkpoint(self, *, checkpoint, verify_authority=None, resume=False):
        if checkpoint in self.blocked:
            return False
        if verify_authority:
            verify_authority()
        return True

    def step(self):
        return NativeLifecycle(self.host, executor=self.executor).step(self.state)

    def test_private_assessment_binds_one_source_model_intent_and_result(self):
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.step(), "reporting_pending")
        [operation] = self.executor.started
        manifest = self.executor.manifests[operation]
        source = self.executor.artifacts[manifest["source_digest"]]
        context = json.loads(self.executor.artifacts[manifest["context_digest"]])
        self.assertEqual(source, triage_source(self.bundle))
        self.assertEqual(set(unpack(source)), {"triage.json"})
        self.assertEqual(context["model"], "intake-model")
        self.assertEqual(context["factory_role"], "reviewer-code")
        self.assertEqual(context["prompt"], TRIAGE_PROMPT)
        self.assertIs(context["private_triage"], True)
        self.assertFalse(
            (self.host.workspaces.directory / self.run_id / "checkout").exists()
        )
        [intent] = self.queue.artifacts("native_intent")
        self.assertIsNone(intent["data"]["workspace_id"])
        self.assertEqual(intent["context_digest"], manifest["source_digest"])
        [evidence] = self.queue.artifacts("native_agent")
        self.assertEqual(evidence["report_digest"], digest(self.report))
        self.assertEqual(
            evidence["receipt"]["export_digest"], manifest["source_digest"]
        )
        [finish] = self.queue.finishes
        self.assertEqual(finish["outcome"], "triaged")
        self.assertEqual(finish["triage_report"], self.report)
        self.assertEqual(finish["result_url"], "")
        self.assertEqual(len(self.queue.artifacts("native_termination")), 1)

    def test_recovery_reuses_model_operation_on_lost_responses(self):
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
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(len(self.executor.manifests), 1)
        self.assertEqual(len(self.queue.artifacts("native_intent")), 1)
        self.assertEqual(len(self.queue.artifacts("native_agent")), 1)
        self.assertEqual(len(self.queue.finishes), 1)

    def assert_failed_assessment_preserves_usage(self):
        self.assertEqual(self.step(), "reporting_pending")
        [finish] = self.queue.finishes
        self.assertEqual(finish["outcome"], "failed")
        self.assertNotIn("triage_report", finish)
        [agent] = self.queue.artifacts("native_agent")
        self.assertFalse(agent["successful"])
        self.assertEqual(
            agent["usage"],
            [
                {"name": "input_tokens", "value": 10, "unit": "tokens"},
                {"name": "output_tokens", "value": 5, "unit": "tokens"},
            ],
        )
        self.assertEqual(len(self.queue.artifacts("native_termination")), 1)

    def test_edited_issue_after_call_discards_result_and_preserves_usage(self):
        self.assertEqual(self.step(), "wait")
        self.queue.changed_digest = True
        self.assert_failed_assessment_preserves_usage()

    def test_invalid_report_preserves_usage(self):
        self.executor.results["reviewer-code"] = {"recommendation": "ignored"}
        self.assertEqual(self.step(), "wait")
        self.assert_failed_assessment_preserves_usage()

    def test_failed_cli_preserves_usage_before_a_malformed_diagnostic(self):
        self.assertEqual(self.step(), "wait")
        [operation] = self.executor.started
        self.executor.logfiles[operation] += b"[]\n"
        result = self.executor.states[operation]["result"]
        result.update(
            exit_code=1,
            log_digest=hashlib.sha256(self.executor.logfiles[operation]).hexdigest(),
        )
        self.assert_failed_assessment_preserves_usage()
        [agent] = self.queue.artifacts("native_agent")
        self.assertEqual(agent["receipt"]["exit_code"], 1)

    def test_failed_cli_does_not_accept_usage_from_an_unverified_log(self):
        self.assertEqual(self.step(), "wait")
        [operation] = self.executor.started
        self.executor.logfiles[operation] += b"[]\n"
        self.executor.states[operation]["result"]["exit_code"] = 1
        self.assertEqual(self.step(), "reporting_pending")
        [agent] = self.queue.artifacts("native_agent")
        self.assertFalse(agent["successful"])
        self.assertEqual(agent["usage"], [])

    def test_superseded_source_waits_and_reuses_the_assessment(self):
        self.queue.source_superseded = True
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes, [])
        self.queue.source_superseded = False
        self.assertEqual(self.step(), "wait")
        [operation] = self.executor.started
        self.queue.source_superseded = True
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.queue.finishes, [])
        self.queue.source_superseded = False
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(self.queue.finishes[0]["outcome"], "triaged")

    def test_sync_wait_after_intent_registration_defers_model_start(self):
        request = self.queue.request

        def start_sync_wait(method, path, payload=None, *, query=None):
            response = request(method, path, payload, query=query)
            if path.endswith("/artifacts/") and payload["kind"] == "native_intent":
                self.queue.source_superseded = True
            return response

        with patch.object(self.queue, "request", side_effect=start_sync_wait):
            self.assertEqual(self.step(), "wait")
        [intent] = self.queue.artifacts("native_intent")
        operation = intent["data"]["session"]["manifest"]["operation_id"]
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes, [])

        self.state = self.journal.load()
        self.queue.source_superseded = False
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(self.queue.artifacts("native_intent"), [intent])
        self.assertEqual(self.queue.finishes[0]["outcome"], "triaged")

    def interrupt_before_agent_request(self):
        request = NativeLifecycle.metadata_request

        def interrupted(lifecycle, path, payload):
            if payload["kind"] == "native_agent":
                raise SystemExit
            return request(lifecycle, path, payload)

        with patch.object(NativeLifecycle, "metadata_request", interrupted):
            with self.assertRaises(SystemExit):
                self.step()
        self.state = self.journal.load()
        saved = self.state["native"]["metadata"]["triage-agent"]
        self.assertFalse(saved["acknowledged"])
        self.assertNotEqual(
            self.state["request"]["payload"]["operation_id"], saved["operation_id"]
        )
        self.assertEqual(self.queue.artifacts("native_agent"), [])
        self.assertEqual(self.queue.artifacts("native_termination"), [])
        return saved

    def test_restart_replays_frozen_failed_usage_before_termination(self):
        self.executor.results["reviewer-code"] = {"recommendation": "ignored"}
        self.assertEqual(self.step(), "wait")
        saved = self.interrupt_before_agent_request()
        self.assertFalse(saved["payload"]["successful"])
        with patch.object(self.executor, "logs", side_effect=AssertionError):
            self.assert_failed_assessment_preserves_usage()
        self.assertTrue(saved["acknowledged"])
        self.assertEqual(
            self.queue.evidence[saved["operation_id"]]["evidence"]["data"],
            saved["payload"],
        )
        self.assertEqual(
            [
                payload["kind"]
                for _, path, payload, _ in self.queue.calls
                if path.endswith("/artifacts/")
            ],
            ["native_intent", "native_agent", "native_termination"],
        )
        self.assertEqual(len(self.executor.started), 1)

    def test_restart_retains_frozen_successful_usage_after_source_changes(self):
        self.assertEqual(self.step(), "wait")
        saved = self.interrupt_before_agent_request()
        self.assertTrue(saved["payload"]["successful"])
        self.queue.changed_digest = True
        with patch.object(self.executor, "logs", side_effect=AssertionError):
            self.assertEqual(self.step(), "reporting_pending")
        self.assertTrue(saved["acknowledged"])
        self.assertEqual(
            self.queue.evidence[saved["operation_id"]]["evidence"]["data"],
            saved["payload"],
        )
        [finish] = self.queue.finishes
        self.assertEqual(finish["outcome"], "failed")
        self.assertNotIn("triage_report", finish)
        self.assertEqual(len(self.executor.started), 1)

    def test_worker_without_triage_qualification_never_collects_source(self):
        capabilities = self.executor.capabilities()
        checks = capabilities["factory_roles"]["reviewer-code"]["qualification"][
            "checks"
        ]
        del checks["private_triage_no_execution"]
        with patch.object(self.executor, "capabilities", return_value=capabilities):
            self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.started, [])
        self.assertFalse(
            any(path.endswith("/triage/source/") for _, path, _, _ in self.queue.calls)
        )
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")

    def test_model_gate_blocks_dispatch_and_revoked_source_prevents_retry(self):
        self.blocked.add("model")
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.executor.started, [])
        self.blocked.clear()
        self.queue.changed_digest = True
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
