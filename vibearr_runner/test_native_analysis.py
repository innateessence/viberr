from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import UUID, uuid5

from . import test_native_review as fixture
from .client import AmbiguousRequest, ConflictError
from .native_lifecycle import NativeLifecycle


if fixture.SDK_AVAILABLE:
    from vibearr_executor.validation_profile import STDLIB_PROFILE_ID

    from .analysis_contract import analysis_source, probe_source
    from .review_contract import blob_sha


CONTENT = "def average(values):\n    return sum(values) / len(values)\n"
REPORT = {
    "finding": {
        "kind": "crash",
        "path": "metrics.py",
        "line": 2,
        "impact": "An empty input interrupts its caller.",
        "evidence": "The divisor is zero for an empty list.",
        "expected": "Handle empty input without an unexpected exception.",
        "sensitive": False,
        "probe": {
            "function": "average",
            "control": [[1, 2]],
            "args": [[]],
            "error": "ZeroDivisionError",
        },
    }
}


class AnalysisQueue(fixture.ReviewQueue):
    def request(self, method, path, payload=None, *, query=None):
        if path.endswith("/candidates/"):
            self.calls.append((method, path, payload, query))
            return {
                "configuration_revision": "fixture",
                "project_ids": [],
                "analysis_project_ids": [7],
            }
        if path.endswith("/analysis/source/"):
            self.calls.append((method, path, deepcopy(payload), query))
            if self.source_changed:
                raise ConflictError("Fixture source changed.")
            if payload["mode"] == "check":
                return {"eligible": True}
            if payload["mode"] == "source":
                assert payload["role_profile"]["source_access"] == "read_only"
                return {
                    "eligible": True,
                    "bundle": self.bundle,
                    "source_digest": sha256(analysis_source(self.bundle)).hexdigest(),
                }
            assert payload["mode"] == "probe"
            archive = probe_source(payload["analysis_report"], CONTENT)
            return {"eligible": True, "source_digest": sha256(archive).hexdigest()}
        return super().request(method, path, payload, query=query)


@skipUnless(
    fixture.SDK_AVAILABLE, "Install the native-runtime extra for private analysis tests"
)
class NativeAnalysisTests(TestCase):
    def setUp(self):
        fixture.NativeReviewTests.setUp(self)
        identity = {
            "repository_id": 99,
            "owner_id": 42,
            "branch": "main",
            "sha": "a" * 40,
            "day": "2026-11-20",
        }
        self.bundle = {
            "analysis": identity,
            "files": [
                {
                    "path": "metrics.py",
                    "sha": blob_sha(CONTENT.encode(), 40),
                    "content": CONTENT,
                }
            ],
        }
        self.queue = AnalysisQueue(self.bundle)
        self.host.client = self.queue
        self.snapshot.pop("review")
        self.snapshot["analysis"] = identity
        self.snapshot["global"]["validation_timeout_seconds"] = 90
        self.snapshot["execution_policy"]["validation_profile"] = STDLIB_PROFILE_ID
        self.state["run"]["item"]["source"] = "scan"
        self.executor.results["reviewer-code"] = deepcopy(REPORT)
        [self.stdlib] = self.profile.for_recipe(STDLIB_PROFILE_ID).executor_profiles()
        self.executor.profiles.append(self.stdlib)

    checkpoint = fixture.NativeReviewTests.checkpoint

    def engine(self):
        return NativeLifecycle(
            self.host, executor=self.executor, validation_profile=self.profile
        )

    def step(self):
        return self.engine().step(self.state)

    def test_preflight_requires_exact_offline_profile_and_grants_only_model_access(
        self,
    ):
        run = self.state.pop("run")
        analysis_model = "analysis-model"
        project = {
            "project_id": 7,
            "effective": {
                **self.snapshot["effective"],
                "analysis_backend": "codex",
                "analysis_credential_id": 1,
                "analysis_model": analysis_model,
            },
            "execution_policy": self.snapshot["execution_policy"],
            "analysis_dispatch_available": True,
            "analysis_errors": [],
        }
        configuration = {
            "revision": "fixture",
            "credentials": [{"id": 1, "secret_version": 2}],
            "projects": [project],
        }
        self.executor.profiles.remove(self.stdlib)

        def checkpoint(**_):
            return True

        engine = self.engine()
        with patch.object(self.host, "native_engine", return_value=engine):
            args = (configuration, self.state)
            self.assertFalse(self.host.ready(*args, dispatch_checkpoint=checkpoint))
            self.assertEqual(len(self.queue.calls), 1)
            self.executor.profiles.append(self.stdlib)
            self.host.ready(*args, dispatch_checkpoint=checkpoint)
            self.assertTrue(self.host.ready(*args, dispatch_checkpoint=checkpoint))
        self.assertEqual(engine.ready_projects, [])
        self.assertEqual(engine.preflight.review_projects, [])
        self.assertEqual(engine.preflight.analysis_projects, [7])
        self.assertTrue(engine.preflight.manual_only)
        [probe] = self.executor.manifests.values()
        self.assertEqual(
            json.loads(self.executor.artifacts[probe["context_digest"]])["model"],
            analysis_model,
        )

        self.snapshot["effective"]["implementation_model"] = analysis_model
        self.state["run"] = run
        self.assertEqual(self.step(), "wait")
        session = self.state["native"]["analysis"]["session"]
        self.assertEqual(session["manifest"]["profile_id"], "factory-reviewer-code")
        self.assertEqual(session["account"]["model"], analysis_model)

    def test_restarts_reconcile_probe_intent_before_single_offline_dispatch(self):
        self.assertEqual(self.step(), "wait")
        self.queue.lose_intent = True
        with self.assertRaises(AmbiguousRequest):
            self.step()
        self.assertEqual(len(self.executor.started), 1)
        self.state = self.journal.load()
        self.assertEqual(self.step(), "wait")
        self.state = self.journal.load()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.started), 2)
        intent = [
            row
            for row in self.queue.artifacts("native_intent")
            if row["kind"] == "validation"
        ][0]
        self.assertEqual(
            intent["data"]["attempt_id"],
            str(uuid5(UUID(self.run_id), "analysis-probe")),
        )
        [result] = self.queue.artifacts("native_validation")
        self.assertEqual(result["state"], "passed")
        [termination] = self.queue.artifacts("native_termination")
        self.assertEqual(
            {operation["operation_id"] for operation in termination["operations"]},
            set(self.executor.started),
        )
        self.assertEqual(self.queue.finishes[0]["analysis_report"], REPORT)
        self.assertNotIn("verified", self.queue.finishes[0])

    def test_review_only_proof_is_rejected_before_analysis_source_collection(self):
        capabilities = self.executor.capabilities()
        checks = capabilities["factory_roles"]["reviewer-code"]["qualification"][
            "checks"
        ]
        del checks["private_analysis_no_execution"]
        with patch.object(self.executor, "capabilities", return_value=capabilities):
            self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(self.executor.manifests, {})
        self.assertFalse(
            any(
                path.endswith("/analysis/source/") for _, path, _, _ in self.queue.calls
            )
        )
        self.assertIn(
            "private analysis tool restrictions",
            self.queue.finishes[0]["error_summary"],
        )

    def probe_gate(self, reason, *, after_prepare=False):
        def checkpoint(*, checkpoint, verify_authority=None, resume=False):
            if checkpoint == "model" and (
                not after_prepare
                or self.state["native"]["analysis"].get("probe", {}).get("session")
            ):
                self.state.setdefault("gates", {})["checkpoint"] = {
                    "checkpoint": checkpoint,
                    "run_id": self.run_id,
                    "reasons": [reason],
                }
                return False
            return self.checkpoint(
                checkpoint=checkpoint, verify_authority=verify_authority, resume=resume
            )

        return patch.object(self.host, "checkpoint", side_effect=checkpoint)

    def test_usage_hold_skips_offline_check_before_preparing(self):
        self.assertEqual(self.step(), "wait")
        with self.probe_gate("usage_below_reserve"):
            self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.manifests), 1)
        self.assertEqual(self.executor.started, list(self.executor.manifests))
        self.assertEqual(self.queue.artifacts("native_validation"), [])
        self.assertEqual(self.queue.finishes[0]["analysis_report"], REPORT)

    def test_usage_hold_after_preparation_terminates_unstarted_probe_across_restart(
        self,
    ):
        self.assertEqual(self.step(), "wait")
        with self.probe_gate("usage_below_reserve", after_prepare=True):
            self.assertEqual(self.step(), "reporting_pending")
        self.state = self.journal.load()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.manifests), 2)
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(len(self.queue.artifacts("native_intent")), 2)
        self.assertEqual(self.queue.artifacts("native_validation"), [])
        [termination] = self.queue.artifacts("native_termination")
        self.assertEqual(len(termination["intent_ids"]), 2)
        [probe] = [
            operation
            for operation in termination["operations"]
            if operation["operation_id"] not in self.executor.started
        ]
        self.assertIs(probe["canceled"], True)
        self.assertEqual(self.queue.finishes[0]["analysis_report"], REPORT)

    def test_pause_after_preparation_keeps_probe_for_original_dispatch(self):
        self.assertEqual(self.step(), "wait")
        with self.probe_gate("paused", after_prepare=True):
            self.assertEqual(self.step(), "wait")
        self.assertEqual(len(self.executor.manifests), 2)
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(self.queue.finishes, [])
        self.state = self.journal.load()
        self.assertEqual(self.step(), "wait")
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(set(self.executor.started), set(self.executor.manifests))
        self.assertEqual(len(self.executor.started), 2)

    def test_expired_validation_allowance_retains_report_without_launching_a_check(
        self,
    ):
        self.assertEqual(self.step(), "wait")
        self.state["native"]["deadline:validation_timeout_seconds"] = (
            datetime.now(UTC) - timedelta(seconds=1)
        ).isoformat()
        self.assertEqual(self.step(), "reporting_pending")
        self.assertEqual(len(self.executor.started), 1)
        self.assertEqual(self.queue.artifacts("native_validation"), [])
        self.assertEqual(self.queue.finishes[0]["analysis_report"], REPORT)
