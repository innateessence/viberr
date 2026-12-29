from datetime import UTC
from unittest.mock import patch
from uuid import uuid4

from django.core.checks import Tags, run_checks
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from projects.models import Project, ValidationChecks
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner import native_contract as contract
from viberr_runner.test_factory_spec_sessions import RoleExecutor
from work_queue.models import QueueItem
from work_queue.services import (
    claim_item,
    claim_next,
    enqueue_item,
    import_issue,
    reconcile_analysis,
    reserve_triage,
)
from work_queue.test_fixtures import assess_issue
from work_queue.test_selection import selected_project, source_issue, source_repository
from work_queue.trial_scope import TRIAL_SCOPE_CONFLICT

from .models import Run
from .test_review_claims import ReviewClaimFixture
from .test_support import approve_test_project, claim_hints


SCOPE = "99:1001,1002"


@override_settings(VIBERR_TRIAL_SCOPE=SCOPE)
class TrialScopeTests(ReviewClaimFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.project.fix_issues = self.project.analyze_project = True
        self.project.backfill_issues = True
        self.project.base_branch = "main"
        self.project.validation_profile = ValidationChecks.STDLIB
        approve_test_project(self.project, self.settings)
        self.review = self.item
        reconcile_analysis(
            self.project,
            {
                "repository_id": 99,
                "owner_id": 42,
                "branch": "main",
                "sha": "a" * 40,
                "day": timezone.now().astimezone(UTC).date().isoformat(),
            },
        )
        Project.objects.filter(pk=self.project.pk).update(
            sync_analysis_failed=False, sync_analysis_not_before=None
        )
        self.analysis = self.project.items.get(source=QueueItem.Source.ANALYSIS)
        self.first = assess_issue(self.queue_issue(17, issue_id=1001))
        self.second = self.queue_issue(23, issue_id=1002)
        self.number_collision = assess_issue(self.queue_issue(1001, issue_id=7000))
        self.manual = enqueue_item(project=self.project, title="Manual work")

    def queue_issue(self, number, *, project=None, **changes):
        project = project or self.project
        import_issue(project=project, **source_issue(number, **changes))
        return project.items.get(issue_number=number)

    def offered(self, **query):
        response = self.client.get(reverse("runner_candidates"), query)
        self.assertEqual(response.status_code, 200, response.content)
        return {item["item_id"]: item["workflow"] for item in response.json()["items"]}

    def claim_request(self, **fields):
        return self.client.post(
            reverse("runner_claim"), fields, content_type="application/json"
        )

    def run_request(self, endpoint, run_id, **fields):
        return self.client.post(
            reverse(endpoint, args=[run_id]), fields, content_type="application/json"
        )

    def test_candidates_and_direct_claims_use_numeric_issue_and_repository_ids(self):
        other = selected_project(
            repository_url="https://github.com/example/other", github_repository_id=102
        )
        approve_test_project(other, self.settings)
        wrong_repository = assess_issue(
            self.queue_issue(17, project=other, issue_id=1001)
        )
        expected = {self.first.pk: "native", self.second.pk: "triage"}
        self.assertEqual(self.offered(), expected)
        # Workers without intake support can still perform the read-only assessment.
        self.assertEqual(self.offered(manual_only="true"), {self.second.pk: "triage"})
        with override_settings(VIBERR_TRIAL_SCOPE=""):
            self.assertEqual(
                self.offered(),
                {
                    **expected,
                    self.manual.pk: "native",
                    self.number_collision.pk: "native",
                    wrong_repository.pk: "native",
                    self.review.pk: "review",
                    self.analysis.pk: "analysis",
                },
            )
            old_selection = claim_hints(self.runner, item_id=wrong_repository.pk)
        response = self.claim_request(run_id=str(uuid4()), **old_selection)
        self.assertEqual(response.status_code, 409, response.content)
        for item, flags in (
            (self.manual, {}),
            (self.number_collision, {}),
            (wrong_repository, {}),
            (self.review, {"native": True, "review": True}),
            (self.analysis, {"native": True, "analysis": True}),
        ):
            with self.subTest(source=item.source, item=item.pk):
                self.assertIsNone(claim_item(item, **flags))
        self.assertIsNone(reserve_triage(wrong_repository, run_id=uuid4()))
        self.assertEqual(claim_next().pk, self.first.pk)

    def test_followup_and_unverified_authority_cannot_enter_trial(self):
        QueueItem.objects.filter(pk=self.first.pk).update(followup={"pull_number": 10})
        self.assertEqual(self.offered(), {self.second.pk: "triage"})
        self.assertIsNone(claim_item(self.first, native=True))
        self.assertIsNone(reserve_triage(self.first, run_id=uuid4()))
        Project.objects.filter(pk=self.project.pk).update(github_owner_id=None)
        self.assertEqual(self.offered(), {})
        self.assertIsNone(reserve_triage(self.second, run_id=uuid4()))

    def test_invalid_values_fail_closed_with_a_redacted_system_check(self):
        for malformed in (
            "99:1001",
            "99:1001,1002,1003",
            "99:1001,1001",
            "99:1001,0",
            "99:1001,-2",
            "0:1001,1002",
            "99:1001, 1002",
            "99:1001,１００２",
            "99:1001,9223372036854775808",
            "operator-private-text",
        ):
            with (
                self.subTest(scope=malformed),
                override_settings(VIBERR_TRIAL_SCOPE=malformed),
            ):
                self.assertEqual(self.offered(), {})
                warnings = [
                    check
                    for check in run_checks(tags=[Tags.security])
                    if check.id == "work_queue.W001"
                ]
                self.assertEqual(len(warnings), 1)
                self.assertNotIn(malformed, str(warnings[0]))
        with override_settings(VIBERR_TRIAL_SCOPE="99:1001,1001"):
            self.assertIsNone(claim_item(self.first))
            self.assertIsNone(reserve_triage(self.second, run_id=uuid4()))

    def test_changed_scope_fences_replayed_claim_and_recovery_can_release_slot(self):
        run_id = str(uuid4())
        fields = claim_hints(self.runner, item_id=self.first.pk)
        claimed = self.claim_request(run_id=run_id, **fields)
        self.assertEqual(claimed.status_code, 200, claimed.content)
        self.queue_issue(91)
        with override_settings(VIBERR_TRIAL_SCOPE="99:1001,1003"):
            replay = self.claim_request(run_id=run_id, **fields)
            self.assertEqual(replay.status_code, 409, replay.content)
            self.assertEqual(replay.json()["error"], TRIAL_SCOPE_CONFLICT)
            recovered = self.run_request("runner_recover", run_id)
            self.assertEqual(recovered.status_code, 200, recovered.content)
            self.assertEqual(recovered.json(), claimed.json())
            settled = self.claim_request(run_id=run_id, settle_empty=True)
            self.assertEqual(settled.status_code, 200, settled.content)
            proof = {"claim_token": recovered.json()["item"]["claim_token"]}
            response = self.run_request("runner_cancellation", run_id, **proof)
            self.assertEqual(response.status_code, 200, response.content)
            response = self.run_request(
                "runner_artifact",
                run_id,
                kind="native_termination",
                operation_id=str(uuid4()),
                data=contract.termination_record(
                    intent_ids=[], operations=[], local_processes={}, publications=[]
                ),
                **proof,
            )
            self.assertEqual(response.status_code, 200, response.content)
            response = self.run_request(
                "runner_cancellation", run_id, termination_confirmed=True, **proof
            )
            self.assertEqual(response.status_code, 200, response.content)
            response = self.run_request(
                "runner_finish", run_id, status="failed", outcome="canceled", **proof
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["run"]["state"], Run.State.COMPLETED)
        self.assertEqual(self.offered(), {self.second.pk: "triage"})

    def test_current_triage_identity_and_scope_are_required_for_model_grants(self):
        response = self.claim_request(
            run_id=str(uuid4()), **claim_hints(self.runner, item_id=self.second.pk)
        )
        self.assertEqual(response.status_code, 200, response.content)
        run_id = response.json()["run"]["id"]
        proof = {"claim_token": response.json()["item"]["claim_token"]}
        role = RoleExecutor(
            ValidationProfile("sha256:" + "a" * 64, "sha256:" + "a" * 64, "b" * 64)
        ).capabilities()["factory_roles"]["reviewer-code"]
        repository = source_repository(repository_url=self.project.repository_url)
        issue = source_issue(23, issue_id=1002, revision=self.second.issue_revision)
        with (
            patch(
                "runner_control.triage_source.repository_metadata",
                return_value=repository,
            ),
            patch(
                "runner_control.triage_source.read_issue", return_value=issue
            ) as read,
            patch("runner_control.triage_source.issue_comments", return_value=[]),
        ):
            response = self.run_request(
                "runner_triage_source",
                run_id,
                mode="bundle",
                role_profile=role,
                **proof,
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(response.json()["eligible"])
            grant = {
                "scope": "run",
                "purpose": "implementation",
                "run_id": run_id,
                **proof,
            }
            url = reverse("runner_selected_secret")
            with override_settings(VIBERR_TRIAL_SCOPE="99:1002,1001"):
                response = self.client.post(url, grant, content_type="application/json")
                self.assertEqual(response.status_code, 200, response.content)
            read.reset_mock()
            with override_settings(VIBERR_TRIAL_SCOPE=""):
                response = self.client.post(url, grant, content_type="application/json")
                self.assertEqual(response.json(), {"error": TRIAL_SCOPE_CONFLICT})
                response = self.run_request(
                    "runner_triage_source", run_id, mode="check", **proof
                )
                self.assertEqual(response.status_code, 409, response.content)
            QueueItem.objects.filter(pk=self.second.pk).update(github_issue_id=1001)
            response = self.client.post(url, grant, content_type="application/json")
            self.assertEqual(response.status_code, 409, response.content)
            self.assertEqual(response.json(), {"error": TRIAL_SCOPE_CONFLICT})
            read.assert_not_called()
