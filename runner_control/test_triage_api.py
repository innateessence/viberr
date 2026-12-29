from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4

from django.db.models import F
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from projects.models import Project, ValidationChecks
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner import native_contract as contract
from viberr_runner.client import AmbiguousRequest, Client as RunnerClient
from viberr_runner.native_cli import NativeCLIAdapter
from viberr_runner.native_sessions import NativeSession
from viberr_runner.test_factory_spec_sessions import RoleExecutor
from viberr_runner.triage import TRIAGE_PROMPT, triage_source
from work_queue.decisions import assessment_state, current_assessment
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem
from work_queue.services import import_issue
from work_queue.test_selection import source_issue

from .models import Run
from .native_services import selected_account
from .recovery_services import request_cancellation
from .test_native_protocol import NativeProtocolMixin
from .test_review_claims import ReviewClaimFixture
from .test_support import approve_test_project

REPORT = {
    "recommendation": "ready",
    "reason": "The scope is clear.",
    "question": "",
    "prerequisites": [],
}


class TriageApiTests(ReviewClaimFixture, TestCase):
    make_review_item = False

    def setUp(self):
        super().setUp()
        self.project.fix_issues = True
        self.project.backfill_issues = True
        self.project.base_branch = "main"
        self.project.save()
        approve_test_project(self.project, self.settings)
        self.fresh = source_issue(2, body="Fix the crash described in #1.")
        import_issue(project=self.project, **source_issue(1))
        import_issue(project=self.project, **self.fresh)
        self.item = self.project.items.get(issue_number=2)
        claim = self.configured_review_claim(item_id=self.item.pk)
        self.assertEqual(claim.status_code, 200, claim.content)
        self.run = Run.objects.get(pk=claim.json()["run"]["id"])
        self.claim = claim.json()["item"]["claim_token"]
        self.assertNotContains(claim, self.fresh["body"])
        self.assertEqual(self.run.configuration_snapshot["workflow"], "triage")
        executor = RoleExecutor(
            ValidationProfile("sha256:" + "a" * 64, "sha256:" + "a" * 64, "b" * 64)
        )
        self.profile = executor.role_profiles["reviewer-code"]
        self.role = executor.capabilities()["factory_roles"]["reviewer-code"]
        self.worker_identity = executor.identity()
        self.repository = self.enterContext(
            patch(
                "runner_control.triage_source.repository_metadata",
                return_value={
                    "repository_id": self.project.github_repository_id,
                    "owner_id": self.project.github_owner_id,
                    "repository_url": self.project.repository_url,
                    "default_branch": "main",
                },
            )
        )
        self.read = self.enterContext(
            patch("runner_control.triage_source.read_issue", return_value=self.fresh)
        )
        self.comments = self.enterContext(
            patch(
                "runner_control.triage_source.issue_comments",
                return_value=[{"body": "The reproduction needs no hardware."}],
            )
        )

    def post(self, endpoint, **fields):
        return self.client.post(
            reverse(endpoint, args=[self.run.pk]),
            {
                "claim_token": self.claim,
                **fields,
            },
            content_type="application/json",
        )

    def source(self):
        return self.post("runner_triage_source", mode="bundle", role_profile=self.role)

    def artifact(self, kind, data, operation_id=None):
        return self.post(
            "runner_artifact",
            kind=kind,
            data=data,
            operation_id=str(operation_id or uuid4()),
        )

    def prepared_intent(self, source_digest):
        account = selected_account(self.run)
        adapter = NativeCLIAdapter(None, account["backend"])
        session = NativeSession(
            account["backend"],
            adapter.version,
            account,
            "login",
            self.profile.image,
            self.worker_identity["binding_digest"],
            {
                "schema_version": 1,
                "run_id": str(self.run.pk),
                "operation_id": str(uuid4()),
                "profile_id": self.profile.profile_id,
                "profile_digest": self.profile.digest,
                "source_digest": source_digest,
                "context_digest": contract.digest(
                    adapter.context(
                        account,
                        TRIAGE_PROMPT,
                        "login",
                        factory_role="reviewer-code",
                    )
                ),
                "phase": "agent",
                "limits": self.profile.data()["limits"],
                "deadline": (timezone.now() + timedelta(seconds=120)).isoformat(),
                "network_hosts": list(self.profile.network_hosts),
            },
            self.worker_identity,
        )
        intent = contract.agent_intent(
            context_id=str(self.run.pk),
            context_digest=source_digest,
            attempt=0,
            session=session,
            policy_digest=self.run.configuration_snapshot["policy_digest"],
        )
        return session, intent

    def protect_result(self, report):
        response = self.source()
        self.assertEqual(response.status_code, 200, response.content)
        source = triage_source(response.json()["bundle"])
        session, intent = self.prepared_intent(response.json()["source_digest"])
        intent_id = str(uuid4())
        response = self.artifact("native_intent", intent, intent_id)
        self.assertEqual(response.status_code, 200, response.content)
        observed = NativeProtocolMixin.observed(
            self, session.manifest["operation_id"], source, source
        )
        result = contract.agent_result(
            intent_id=intent_id,
            session=session,
            observed=observed,
            outcome={
                "result": observed["result"],
                "artifact": observed["result"]["artifact"],
                "source": source,
                "successful": True,
                "session_id": "test-session",
                "agent_version": session.agent_version,
                "usage": {"input_tokens": 17},
                "usage_unit": "tokens",
            },
            report_digest=contract.digest(report),
        )
        response = self.artifact("native_agent", result)
        self.assertEqual(response.status_code, 200, response.content)
        response = self.artifact(
            "native_termination",
            contract.termination_record(
                intent_ids=[intent_id],
                operations=[observed],
                local_processes={},
                publications=[],
            ),
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_source_checks_require_the_claim_and_pin_private_related_hints(self):
        response = self.post(
            "runner_triage_source", mode="check", claim_token=str(uuid4())
        )
        self.assertEqual(response.status_code, 409)
        self.read.assert_not_called()
        response = self.source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["bundle"]["related"], [{"number": 1, "title": "Issue 1"}]
        )
        self.project.items.filter(issue_number=1).update(title="Another title")
        check = self.post("runner_triage_source", mode="check")
        self.assertEqual(
            check.json(),
            {"eligible": True, "source_digest": response.json()["source_digest"]},
        )
        generic = self.client.get(reverse("runner_detail", args=[self.run.pk]))
        self.assertNotContains(generic, "Issue 1")
        self.assertNotContains(generic, self.fresh["body"])

    def test_empty_settlement_cannot_read_triage_source(self):
        settled = self.configured_review_claim(settle_empty=True)
        self.assertEqual(settled.status_code, 200, settled.content)
        run = settled.json()["run"]
        self.assertEqual(run["state"], Run.State.EMPTY)
        response = self.client.post(
            reverse("runner_triage_source", args=[run["id"]]),
            {"claim_token": self.claim, "mode": "bundle", "role_profile": self.role},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.repository.assert_not_called()
        self.comments.assert_not_called()
        self.read.assert_not_called()

    def test_history_allows_cancellation_and_hides_retry_and_private_input(self):
        private_title = "Unpublished related issue details"
        self.project.items.filter(issue_number=1).update(title=private_title)
        source = self.source()
        self.assertContains(source, private_title)
        detail = reverse("runner_plan_detail", args=[self.run.pk])
        retry = reverse("runner_operator_retry", args=[self.run.pk])

        active = self.client.get(detail)
        self.assertContains(
            active, '<h2 id="execution">Issue assessment</h2>', html=True
        )
        self.assertContains(active, "Assessment in progress")
        self.assertContains(
            active,
            "Read-only assessments leave issues in the queue for a separate readiness decision.",
        )
        self.assertContains(active, "Request cancellation")
        self.assertNotContains(active, "Stop and retry")
        self.assertNotContains(active, retry)
        self.assertNotContains(active, private_title)
        self.assertNotContains(active, self.fresh["body"])
        self.assertEqual(self.client.post(retry).status_code, 409)
        self.run.refresh_from_db()
        self.assertIsNone(self.run.cancellation_requested_at)

        finish = self.post("runner_finish", status="failed", outcome="failed")
        self.assertEqual(finish.status_code, 200, finish.content)
        completed = self.client.get(detail)
        self.assertContains(completed, "Assessment failed")
        self.assertContains(completed, "Effective configuration at claim")
        self.assertContains(completed, "Run evidence")
        self.assertContains(completed, "Retention and recovery data")
        for unrelated in (
            "Execution and delivery",
            "Validation not started",
            "Repairs 0 / 2",
            "Factory rounds and evidence",
            "Frozen task and validation",
            "No plan saved",
            'href="#role-evidence-heading"',
            'href="#frozen-task"',
        ):
            self.assertNotContains(completed, unrelated)
        self.assertNotContains(completed, "Retry task")
        self.assertNotContains(completed, retry)
        self.assertNotContains(completed, private_title)

        ordinary_run = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.COMPLETED,
            configuration_snapshot={"execution_kind": "native"},
            result_status=QueueItem.Status.FAILED,
        )
        ordinary = self.client.get(
            reverse("runner_plan_detail", args=[ordinary_run.pk])
        )
        self.assertContains(ordinary, "Execution and delivery")
        self.assertContains(ordinary, "Factory rounds and evidence")
        self.assertContains(ordinary, "Frozen task and validation")
        self.project.items.filter(pk=self.item.pk).update(
            status=QueueItem.Status.FAILED
        )
        self.assertEqual(self.client.post(retry).status_code, 409)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)

    def test_triage_operator_views_hide_coding_fields_for_automatic_projects(self):
        source = self.source()
        self.assertEqual(source.status_code, 200, source.content)
        status = self.post(
            "runner_native_status",
            sequence=1,
            stage="review",
            wait_reason="Waiting for fresh issue context.",
        )
        self.assertEqual(status.status_code, 200, status.content)
        self.run.configuration_snapshot["execution_policy"][
            "validation_profile"
        ] = ValidationChecks.AUTOMATIC
        self.run.save(update_fields=["configuration_snapshot"])

        activity = self.client.get(reverse("runner_activity"))
        self.assertContains(activity, "<span>Issue assessment</span>", html=True)
        self.assertContains(activity, "Pinned for this stage")
        self.assertNotContains(activity, "<dt>Validation</dt>", html=True)
        self.assertNotContains(activity, "Repair attempts")
        self.assertNotContains(activity, 'aria-label="Factory evidence summary"')
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(
            history, '<span class="cell-note">Issue assessment</span>', html=True
        )
        self.assertNotContains(history, "#automatic-checks")
        self.assertNotContains(history, "Repairs:")
        self.assertNotContains(history, "not_started")
        dashboard = self.client.get(reverse("home"))
        self.assertContains(dashboard, "Waiting · Issue assessment")
        self.assertContains(dashboard, "Assessing issue #2")
        for response in (activity, history, dashboard):
            self.assertContains(response, "Waiting for fresh issue context.")
            self.assertNotContains(response, self.fresh["body"])
            self.assertNotContains(response, "The reproduction needs no hardware.")

    def test_only_the_frozen_model_grant_and_reviewer_evidence_are_permitted(self):
        self.assertEqual(self.source().status_code, 200)
        for scope, purpose, expected in (
            ("run", "issue", 400),
            ("reconciliation", "repository", 400),
            ("run", "implementation", 200),
        ):
            response = self.client.post(
                reverse("runner_selected_secret"),
                {
                    "run_id": str(self.run.pk),
                    "claim_token": self.claim,
                    "scope": scope,
                    "purpose": purpose,
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, expected, response.content)
            self.assertNotContains(
                response, "review-issue-read-secret", status_code=expected
            )
        self.assertEqual(response.json()["access_mode"], "triage-read-only")
        self.assertEqual(self.post("runner_refresh_source").status_code, 409)
        self.assertEqual(self.artifact("triage_report", REPORT).status_code, 409)
        self.assertEqual(self.artifact("native_workspace", {}).status_code, 409)
        self.assertEqual(
            self.post("runner_native_status", sequence=1, stage="delivery").status_code,
            409,
        )
        self.assertEqual(
            self.post(
                "runner_finish",
                status="succeeded",
                outcome="triaged",
                triage_report=REPORT,
            ).status_code,
            409,
        )
        self.assertFalse(self.run.plans.exists())
        self.assertFalse(self.run.evidence.filter(kind="triage_report").exists())

    def test_provider_access_loss_is_sticky_and_releases_with_a_bounded_wait(self):
        self.assertEqual(self.source().status_code, 200)
        self.comments.side_effect = GitHubAPIError("GitHub returned HTTP 403.")
        check = self.post("runner_triage_source", mode="check")
        self.assertEqual(check.json()["eligible"], False)
        self.comments.side_effect = None
        self.assertEqual(
            self.post("runner_triage_source", mode="check").status_code, 409
        )
        finish = self.post(
            "runner_finish",
            status="failed",
            outcome="failed",
            error_summary="review-issue-read-secret",
        )
        self.assertEqual(finish.status_code, 200, finish.content)
        self.assertNotContains(finish, "review-issue-read-secret")
        self.item.refresh_from_db()
        self.assertIsNone(self.item.claim_token)
        self.assertIn("error", self.item.assessment)
        self.assertNotIn("recommendation", self.item.assessment)

    def test_model_grant_sync_wait_is_retryable_without_losing_protected_result(self):
        self.protect_result(REPORT)
        path = reverse("runner_selected_secret")
        payload = {
            "scope": "run",
            "run_id": str(self.run.pk),
            "claim_token": self.claim,
            "purpose": "implementation",
        }
        Project.objects.filter(pk=self.project.pk).update(sync_error="GitHub timeout")
        waiting = self.client.post(path, payload, content_type="application/json")
        self.assertEqual(waiting.status_code, 503, waiting.content)
        self.assertEqual(waiting.json()["code"], "triage_source_superseded")
        self.assertNotIn("material", waiting.json())

        runner = RunnerClient("http://queue.invalid", self.runner_token)
        transport_error = HTTPError(
            runner.url + path,
            waiting.status_code,
            "Service Unavailable",
            None,
            BytesIO(waiting.content),
        )
        with patch.object(runner.opener, "open", side_effect=transport_error):
            with self.assertRaises(AmbiguousRequest):
                runner.request("POST", path, payload)

        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertEqual(self.run.evidence.filter(kind="native_agent").count(), 1)
        Project.objects.filter(pk=self.project.pk).update(sync_error="")
        granted = self.client.post(path, payload, content_type="application/json")
        self.assertEqual(granted.status_code, 200, granted.content)
        self.assertEqual(granted.json()["access_mode"], "triage-read-only")
        finish = self.post(
            "runner_finish", status="succeeded", outcome="triaged", triage_report=REPORT
        )
        self.assertEqual(finish.status_code, 200, finish.content)
        self.assertEqual(finish.json()["run"]["native_outcome"], "triaged")
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 1)

    def test_model_grant_sync_wait_does_not_hide_an_issue_revision_change(self):
        self.assertEqual(self.source().status_code, 200)
        Project.objects.filter(pk=self.project.pk).update(sync_error="GitHub timeout")
        self.project.items.filter(pk=self.item.pk).update(issue_revision="d" * 64)
        response = self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": "run",
                "run_id": str(self.run.pk),
                "claim_token": self.claim,
                "purpose": "implementation",
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertNotIn("material", response.json())

    def test_prepared_intent_registers_while_source_and_model_grant_wait(self):
        source = self.source()
        self.assertEqual(source.status_code, 200, source.content)
        grant_path = reverse("runner_selected_secret")
        grant_payload = {
            "scope": "run",
            "run_id": str(self.run.pk),
            "claim_token": self.claim,
            "purpose": "implementation",
        }
        grant = self.client.post(
            grant_path, grant_payload, content_type="application/json"
        )
        self.assertEqual(grant.status_code, 200, grant.content)
        source_digest = source.json()["source_digest"]
        _, intent = self.prepared_intent(source_digest)
        intent_id = uuid4()
        Project.objects.filter(pk=self.project.pk).update(sync_error="GitHub timeout")

        registered = self.artifact("native_intent", intent, intent_id)
        self.assertEqual(registered.status_code, 200, registered.content)
        self.assertEqual(registered.json()["evidence"]["operation_id"], str(intent_id))
        check = self.post("runner_triage_source", mode="check")
        self.assertEqual(check.status_code, 200, check.content)
        self.assertIs(check.json()["eligible"], False)
        self.assertEqual(check.json()["code"], "triage_source_superseded")
        waiting = self.client.post(
            grant_path, grant_payload, content_type="application/json"
        )
        self.assertEqual(waiting.status_code, 503, waiting.content)
        self.assertEqual(waiting.json()["code"], "triage_source_superseded")
        self.assertNotIn("material", waiting.json())
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertEqual(str(self.item.claim_token), self.claim)
        self.assertEqual(self.item.assessment, {})

        Project.objects.filter(pk=self.project.pk).update(sync_error="")
        check = self.post("runner_triage_source", mode="check")
        self.assertEqual(
            check.json(), {"eligible": True, "source_digest": source_digest}
        )
        granted = self.client.post(
            grant_path, grant_payload, content_type="application/json"
        )
        self.assertEqual(granted.status_code, 200, granted.content)
        replay = self.artifact("native_intent", intent, intent_id)
        self.assertEqual(replay.json(), registered.json())
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 1)

    def test_sync_wait_does_not_allow_an_intent_for_a_changed_issue(self):
        source = self.source()
        self.assertEqual(source.status_code, 200, source.content)
        _, intent = self.prepared_intent(source.json()["source_digest"])
        Project.objects.filter(pk=self.project.pk).update(sync_error="GitHub timeout")
        self.project.items.filter(pk=self.item.pk).update(issue_revision="d" * 64)

        rejected = self.artifact("native_intent", intent)
        self.assertEqual(rejected.status_code, 409, rejected.content)
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())

    def test_completed_operator_stop_is_excluded_from_candidate_poll(self):
        self.protect_result(REPORT)
        request_cancellation(self.run.pk, "Stop and check scope with the issue author.")
        confirmation = self.post("runner_cancellation", termination_confirmed=True)
        self.assertEqual(confirmation.status_code, 200, confirmation.content)
        finish = self.post("runner_finish", status="failed", outcome="canceled")
        self.assertEqual(finish.status_code, 200, finish.content)
        self.assertEqual(finish.json()["run"]["native_outcome"], "canceled")
        self.item.refresh_from_db()
        self.assertIsNone(self.item.claim_token)
        self.assertEqual(assessment_state(self.item)[0], "needs_input")
        self.assertFalse(self.run.evidence.filter(kind="triage_report").exists())
        candidates = self.client.get(reverse("runner_candidates"))
        self.assertEqual(candidates.status_code, 200, candidates.content)
        self.assertNotIn(
            self.item.pk, {row["item_id"] for row in candidates.json()["items"]}
        )

    def supersede(self, *args, **kwargs):
        Project.objects.filter(pk=self.project.pk).update(
            github_authority_version=F("github_authority_version") + 1
        )
        return self.fresh

    def test_source_retries_after_an_unchanged_reconciliation(self):
        self.read.side_effect = lambda *args, **kwargs: (
            self.supersede() if self.read.call_count == 1 else self.fresh
        )
        source = self.source()
        self.assertEqual(source.status_code, 200, source.content)
        self.assertEqual(source.json()["eligible"], True)
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.run.evidence.filter(kind="triage_input").count(), 1)
        self.assertFalse(self.run.evidence.filter(kind="triage_discard").exists())

    def test_finish_retries_after_an_unchanged_reconciliation(self):
        self.protect_result(REPORT)
        self.read.reset_mock()
        self.read.side_effect = lambda *args, **kwargs: (
            self.supersede() if self.read.call_count == 1 else self.fresh
        )
        finish = self.post(
            "runner_finish", status="succeeded", outcome="triaged", triage_report=REPORT
        )
        self.assertEqual(finish.status_code, 200, finish.content)
        self.assertEqual(finish.json()["run"]["native_outcome"], "triaged")
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 1)
        self.assertFalse(self.run.evidence.filter(kind="triage_discard").exists())

    def test_repeated_reconciliation_preserves_the_original_protected_result(self):
        self.protect_result(REPORT)
        self.read.reset_mock()
        self.read.side_effect = self.supersede
        check = self.post("runner_triage_source", mode="check")
        self.assertEqual(check.status_code, 200, check.content)
        self.assertEqual(check.json()["code"], "triage_source_superseded")
        options = {"status": "succeeded", "outcome": "triaged", "triage_report": REPORT}
        finish = self.post("runner_finish", **options)
        self.assertEqual(finish.status_code, 503, finish.content)
        self.assertEqual(finish.json()["code"], "triage_source_superseded")
        self.assertEqual(self.read.call_count, 4)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertFalse(self.run.evidence.filter(kind="triage_discard").exists())
        self.read.side_effect = None
        resumed = self.post("runner_finish", **options)
        self.assertEqual(resumed.status_code, 200, resumed.content)
        self.assertEqual(resumed.json()["run"]["native_outcome"], "triaged")
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 1)

    def test_sync_failure_during_finish_preserves_the_claim_and_protected_result(self):
        self.protect_result(REPORT)

        def fail_sync(*args, **kwargs):
            Project.objects.filter(pk=self.project.pk).update(
                sync_error="GitHub timeout"
            )
            return self.fresh

        self.read.side_effect = fail_sync
        options = {"status": "succeeded", "outcome": "triaged", "triage_report": REPORT}
        waiting = self.post("runner_finish", **options)
        self.assertEqual(waiting.status_code, 503, waiting.content)
        self.assertEqual(waiting.json()["code"], "triage_source_superseded")
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertEqual(str(self.item.claim_token), self.claim)
        self.assertFalse(
            self.run.evidence.filter(
                kind__in=["triage_report", "triage_discard"]
            ).exists()
        )

        Project.objects.filter(pk=self.project.pk).update(sync_error="")
        self.read.side_effect = None
        finished = self.post("runner_finish", **options)
        self.assertEqual(finished.status_code, 200, finished.content)
        self.assertEqual(finished.json()["run"]["native_outcome"], "triaged")
        for kind in ("native_intent", "native_agent", "triage_report"):
            self.assertEqual(self.run.evidence.filter(kind=kind).count(), 1)

    def test_fresh_edit_discards_protected_success_at_finish(self):
        self.protect_result(REPORT)
        changed = {**self.fresh, "revision": "d" * 64, "body": "A different request."}
        self.read.return_value = changed
        self.repository.return_value = {**self.repository.return_value, "public": True}
        finish = self.post(
            "runner_finish", status="succeeded", outcome="triaged", triage_report=REPORT
        )
        self.assertEqual(finish.status_code, 200, finish.content)
        self.assertEqual(finish.json()["run"]["native_outcome"], "failed")
        self.assertFalse(self.run.evidence.filter(kind="triage_report").exists())
        self.item.refresh_from_db()
        self.assertIsNone(self.item.claim_token)
        self.assertEqual(self.item.issue_revision, changed["revision"])
        self.assertIs(self.item.source_metadata["public_repository"], True)
        self.assertEqual(assessment_state(self.item)[0], "stale")
        self.assertIsNone(current_assessment(self.item))

    def test_visibility_change_does_not_change_triage_issue_identity(self):
        repository = self.repository.return_value
        self.repository.side_effect = [{**repository, "public": True}, repository]
        response = self.source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIs(response.json()["eligible"], True)

    def test_malformed_report_finishes_without_marking_the_issue_ready(self):
        malformed = {**REPORT, "question": "An unexpected question?"}
        self.protect_result(malformed)
        finish = self.post(
            "runner_finish",
            status="succeeded",
            outcome="triaged",
            triage_report=malformed,
        )
        self.assertEqual(finish.status_code, 200, finish.content)
        self.assertEqual(finish.json()["run"]["native_outcome"], "failed")
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        self.assertIsNone(self.item.claim_token)
        self.assertIn("error", self.item.assessment)

    def test_revocation_during_fresh_read_discards_a_protected_report(self):
        self.protect_result(REPORT)

        def revoke(*args, **kwargs):
            Project.objects.filter(pk=self.project.pk).update(
                runner_approvals={},
                access_version=self.project.access_version + 1,
                sync_error="GitHub timeout",
            )
            return self.fresh

        self.read.side_effect = revoke
        finish = self.post(
            "runner_finish", status="succeeded", outcome="triaged", triage_report=REPORT
        )
        self.assertEqual(finish.status_code, 200, finish.content)
        self.assertEqual(finish.json()["run"]["native_outcome"], "failed")
        self.item.refresh_from_db()
        self.assertIsNone(self.item.claim_token)
        self.assertEqual(self.item.assessment, {})
        self.assertFalse(self.run.evidence.filter(kind="triage_report").exists())

    def test_success_replays_the_same_result_without_another_provider_read(self):
        self.protect_result(REPORT)
        options = {"status": "succeeded", "outcome": "triaged", "triage_report": REPORT}
        result = self.post("runner_finish", **options)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["run"]["native_outcome"], "triaged")
        calls = self.read.call_count
        replay = self.post("runner_finish", **options)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(
            replay.json()["run"]["finish_digest"], result.json()["run"]["finish_digest"]
        )
        self.assertEqual(self.read.call_count, calls)
        self.item.refresh_from_db()
        self.assertEqual(self.item.assessment["recommendation"], "ready")
        self.assertEqual(self.run.evidence.filter(kind="triage_report").count(), 1)
