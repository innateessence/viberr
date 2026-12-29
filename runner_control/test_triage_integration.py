"""Exercise issue discovery and private triage through the shared controller."""

from copy import deepcopy
import json
from urllib.parse import urlsplit

from django.test import TestCase, override_settings

from projects.models import ProjectMode
from viberr_executor.artifacts import unpack
from viberr_runner.client import AmbiguousRequest
from viberr_runner.journal import Journal
from viberr_runner.native_contract import digest as evidence_digest
from viberr_runner.triage import TRIAGE_PROMPT
from work_queue.decisions import assessment_state, current_assessment
from work_queue.models import QueueItem
from work_queue.services import source_wait_reason
from work_queue.tasks import import_auto_issues
from work_queue.test_auto_import import issue

from .gate_models import RunnerGateEvidence
from .models import Run
from .recovery_services import request_cancellation
from .settings_models import TokenBudget
from .test_analysis_integration import REPOSITORY, AnalysisIntegrationFixture
from .test_support import approve_test_project
from .triage_evidence import DISCARDED_REPORT


ISSUE = 4
RELATED = 12
ISSUE_BODY = "This report requests real-device testing. See #12 for background."
COMMENT = "The reproduction needs a physical device."
SKIPPED = {
    "recommendation": "skipped",
    "reason": "This issue requires physical device testing.",
    "question": "",
    "prerequisites": [],
}


class TriageIntegrationTests(AnalysisIntegrationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.project.analyze_project = False
        self.project.fix_issues = True
        self.project.backfill_issues = True
        approve_test_project(self.project, self.settings)
        path = urlsplit(self.project.repository_url).path.removesuffix(".git")
        self.repository_path = f"/repos{path}"
        self.issues_path = f"{self.repository_path}/issues"
        self.target = issue(ISSUE, body=ISSUE_BODY, assignees=[])
        self.related = issue(RELATED, labels=[{"name": "viberr:hold"}], assignees=[])
        self.comment = {
            "id": 7,
            "body": COMMENT,
            "created_at": self.target["created_at"],
            "updated_at": self.target["updated_at"],
            "user": {"id": 42},
        }
        self.triage_reads = []
        self.worker.results["reviewer-code"] = deepcopy(SKIPPED)

    def discovery_read(self, url, token, etag="", **kwargs):
        path = urlsplit(url).path
        if token == self.issue.get_secret()["secret"]:
            self.triage_reads.append(path)
            if path == f"{self.issues_path}/{ISSUE}":
                return deepcopy(self.target), {}
            if path == f"{self.issues_path}/{ISSUE}/comments":
                return [deepcopy(self.comment)], {}
            self.assertEqual(path, REPOSITORY)
            return self.github_response(path), {}
        if path in {self.issues_path, f"{self.repository_path}/pulls"}:
            self.assertEqual(token, self.import_token.get_secret()["secret"])
            return (
                deepcopy([self.target, self.related])
                if path == self.issues_path
                else []
            ), {}
        return super().discovery_read(url, token, etag=etag, **kwargs)

    def discover(self):
        result = import_auto_issues(scheduled=True)
        self.assertEqual((result["failed"], result["created"]), (0, 2), result)
        self.assertEqual(self.worker.started, [])
        self.assertEqual(self.triage_reads, [])
        return QueueItem.objects.get(project=self.project, issue_number=ISSUE)

    def assert_usage_recorded(self, run):
        result = run.evidence.get(kind="native_agent").payload
        self.assertEqual(
            {entry["name"]: entry["value"] for entry in result["usage"]},
            {"input_tokens": 10, "output_tokens": 5},
        )
        self.assertEqual({entry["unit"] for entry in result["usage"]}, {"tokens"})
        return result

    def assessments_started(self):
        reviewer = self.worker.role_profiles["reviewer-code"].profile_id
        return [
            operation
            for operation in self.worker.started
            if self.worker.manifests[operation]["profile_id"] == reviewer
        ]

    def assert_trial_intent_stays_unstarted(self, replacement_scope, *, cancel=False):
        item = self.discover()
        issue_ids = f"{item.github_issue_id},{self.related['id']}"
        scope = f"{item.github_repository_id}:{issue_ids}"

        def lose_intent(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/artifacts/")
                and payload["kind"] == "native_intent"
            ):
                raise AmbiguousRequest("Fixture lost the committed intent response.")

        with override_settings(VIBERR_TRIAL_SCOPE=scope), Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            controller.client.after_response = lose_intent
            with self.assertRaises(AmbiguousRequest):
                self.advance(controller, state, "completed")

        run = Run.objects.get(item=item, state=Run.State.ACTIVE)
        intent = run.evidence.get(kind="native_intent")
        operation = intent.payload["data"]["session"]["manifest"]["operation_id"]
        self.assertEqual(self.worker.status(operation)["state"], "not-started")
        starts = self.worker.started[:]
        requests_before_restart = len(self.requests)
        with (
            override_settings(VIBERR_TRIAL_SCOPE=replacement_scope),
            Journal(self.root) as journal,
        ):
            if cancel:
                request_cancellation(run.pk)
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")

        self.assertEqual(self.worker.started, starts)
        run.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assertIsNone(run.active_slot)
        self.assertIsNone(item.claim_token)
        self.assertEqual(item.assessment, {})
        self.assertEqual(run.evidence.filter(kind="native_intent").count(), 1)
        self.assertFalse(run.evidence.filter(kind="native_agent").exists())
        termination = run.evidence.get(kind="native_termination").payload
        self.assertEqual(termination["intent_ids"], [str(intent.operation_id)])
        [receipt] = termination["operations"]
        self.assertEqual(receipt["operation_id"], operation)
        self.assertIsNone(receipt["started_at"])
        self.assertTrue(receipt["canceled"])
        requests = self.requests[requests_before_restart:]
        operation_path = (
            f"/api/v1/runner/runs/{run.pk}/operations/{intent.operation_id}/"
        )
        self.assertIn(
            ("GET", operation_path, None, None),
            requests,
        )
        if cancel:
            self.assertEqual(run.native_outcome, "canceled")
            self.assertIsNotNone(run.cancellation_confirmed_at)
        else:
            self.assertEqual(run.native_outcome, "failed")
            self.assertEqual(run.error_summary, DISCARDED_REPORT)
            self.assertTrue(
                any(
                    method == "POST"
                    and path.endswith("/triage/source/")
                    and payload["mode"] == "check"
                    for method, path, payload, _ in requests
                )
            )

    def test_scope_change_after_lost_intent_never_starts_worker(self):
        self.assert_trial_intent_stays_unstarted(f"99:{self.target['id']},9999")

    def test_scope_removal_after_lost_intent_never_starts_worker(self):
        self.assert_trial_intent_stays_unstarted("")

    def test_scope_removal_after_lost_intent_allows_cancellation(self):
        self.assert_trial_intent_stays_unstarted("", cancel=True)

    def test_lost_completion_response_reuses_the_original_private_assessment(self):
        item = self.discover()
        self.assertEqual(source_wait_reason(item), "Awaiting issue assessment.")
        self.runner.ordinary_turn = {"profile_id": self.settings.pk, "claimed": 2}
        self.runner.drain_turn = {"profile_id": self.settings.pk, "claimed": 1}
        self.runner.save(update_fields=["ordinary_turn", "drain_turn"])

        def lose_finish(method, path, payload):
            if method == "POST" and path.endswith("/finish/"):
                self.assertEqual(
                    payload["outcome"], "triaged", payload["error_summary"]
                )
                self.assertEqual(payload["triage_report"], SKIPPED)
                raise AmbiguousRequest("Fixture lost the committed triage response.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            run = Run.objects.get(item=item, state=Run.State.ACTIVE)
            self.assertEqual(run.active_slot, 1)
            self.assertEqual(run.configuration_snapshot["workflow"], "triage")
            item.refresh_from_db()
            self.assertEqual(item.status, QueueItem.Status.QUEUED)
            self.assertIsNotNone(item.claim_token)
            self.assertEqual(item.branch_name, "")
            self.assertIsNone(item.started_at)
            controller.client.after_response = lose_finish
            with self.assertRaises(AmbiguousRequest):
                self.advance(controller, state, "completed")

        run.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assertEqual(run.native_outcome, "triaged", run.error_summary)
        self.assertIsNone(run.active_slot)
        self.assertIsNone(item.claim_token)
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertEqual(item.branch_name, "")
        self.assertEqual(assessment_state(item), ("skipped", SKIPPED["reason"]))
        self.assertEqual(run.evidence.get(kind="triage_report").payload, SKIPPED)
        self.assertEqual(
            self.assert_usage_recorded(run)["report_digest"], evidence_digest(SKIPPED)
        )
        self.assertFalse(run.contexts.exists())
        self.assertFalse(run.plans.exists())
        self.assertFalse(run.factory_artifacts.exists())
        self.assertFalse(
            run.evidence.filter(
                kind__in={"native_workspace", "native_validation", "native_delivery"}
            ).exists()
        )
        self.assertEqual(
            {
                reference["id"]
                for reference in run.configuration_snapshot["credential_references"]
            },
            {self.login.pk, self.issue.pk},
        )
        [operation] = self.assessments_started()
        manifest = self.worker.manifests[operation]
        self.assertEqual(
            run.evidence.get(kind="triage_input").payload["source_digest"],
            manifest["source_digest"],
        )
        context = json.loads(self.worker.artifacts[manifest["context_digest"]])
        self.assertIs(context["private_triage"], True)
        self.assertEqual(context["prompt"], TRIAGE_PROMPT)
        self.assertEqual(context["model"], self.settings.implementation_model)
        source = unpack(self.worker.artifacts[manifest["source_digest"]])
        self.assertEqual(set(source), {"triage.json"})
        self.assertEqual(
            json.loads(source["triage.json"][1]),
            {
                "number": ISSUE,
                "title": self.target["title"],
                "body": ISSUE_BODY,
                "comments": [{"body": COMMENT}],
                "related": [{"number": RELATED, "title": self.related["title"]}],
            },
        )

        reads = self.triage_reads[:]
        starts = self.worker.started[:]
        version = item.assessment_version
        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")
            self.assertEqual(restarted.cycle(state, restarted.probe(state)), "wait")
            self.assertNotIn("run", state)

        item.refresh_from_db()
        self.runner.refresh_from_db()
        self.assertEqual(item.assessment_version, version)
        self.assertEqual(self.worker.started, starts)
        self.assertEqual(self.triage_reads, reads)
        self.assertEqual(Run.objects.filter(item=item).count(), 1)
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)
        self.assertEqual(
            self.runner.ordinary_turn, {"profile_id": self.settings.pk, "claimed": 2}
        )
        self.assertEqual(
            self.runner.drain_turn, {"profile_id": self.settings.pk, "claimed": 1}
        )
        self.github_delivery.assert_not_called()

    def test_malformed_recommendation_records_usage_and_remains_blocked(self):
        item = self.discover()
        self.worker.results["reviewer-code"] = {**SKIPPED, "recommendation": "ignored"}
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")
        run = Run.objects.get(item=item, state=Run.State.COMPLETED)
        self.assertEqual(run.native_outcome, "failed")
        self.assertFalse(self.assert_usage_recorded(run)["successful"])
        self.assertFalse(run.evidence.filter(kind="triage_report").exists())
        self.assertEqual(len(self.assessments_started()), 1)
        item.refresh_from_db()
        self.assertIsNone(current_assessment(item))
        self.assertEqual(assessment_state(item)[0], "needs_input")
        self.github_delivery.assert_not_called()

    def test_observe_discovers_issues_without_a_prompt_or_reservation(self):
        self.project.mode = ProjectMode.OBSERVE
        self.project.save(update_fields=["mode"])
        item = self.discover()
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")
        item.refresh_from_db()
        self.assertEqual(item.assessment, {})
        self.assertIsNone(item.claim_token)
        self.assertFalse(Run.objects.filter(item=item).exists())
        self.assertEqual(self.triage_reads, [])
        self.assertEqual(self.worker.started, [])
        self.github_delivery.assert_not_called()

    def test_unsupported_subscription_usage_blocks_triage_reservation(self):
        item = self.discover()
        self.login.token_budget = TokenBudget.objects.create(name="Fixture reserve")
        self.login.save(update_fields=["token_budget"])
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")
        gate = RunnerGateEvidence.objects.get(runner=self.runner)
        self.assertIn("usage_unsupported", gate.report["reasons"])
        item.refresh_from_db()
        self.assertEqual(item.assessment, {})
        self.assertIsNone(item.claim_token)
        self.assertFalse(Run.objects.filter(item=item).exists())
        self.assertEqual(self.triage_reads, [])
        self.assertEqual(self.worker.started, [])
        self.github_delivery.assert_not_called()
