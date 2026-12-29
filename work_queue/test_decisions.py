from datetime import UTC, datetime
from unittest.mock import patch

from django.test import TestCase

from runner_control.models import Run, RunnerIdentity

from .models import QueueItem
from .services import (
    claim_item,
    claimable_items,
    enqueue_item,
    import_issue,
    source_wait_reason,
    work_branch,
)
from .test_analysis_queue import analysis_project, revision
from .test_fixtures import assess_issue
from .test_review_queue import pull, reconcile, review_project
from .test_selection import selected_project, source_issue


class QueueDecisionTests(TestCase):
    @patch(
        "django.utils.timezone.now", return_value=datetime(2026, 12, 17, 12, tzinfo=UTC)
    )
    def setUp(self, clock):
        self.now = clock.return_value
        self.project = selected_project()
        self.manual = enqueue_item(project=self.project, title="Manual")
        for number, body in ((2, "Implement it"), (4, "Depends on: #77")):
            import_issue(project=self.project, **source_issue(number, body=body))
        self.issue = assess_issue(self.project.items.get(issue_number=2))
        self.blocked_issue = assess_issue(self.project.items.get(issue_number=4))
        # A saved follow-up carries the prior claim's branch into its next attempt.
        self.followup = QueueItem.objects.create(
            project=self.project,
            title="Follow-up",
            followup={"pull_number": 7},
            branch_name="feature/delivered",
            requested_branch="feature/requested",
        )
        self.review_project = review_project()
        reconcile(self.review_project.pk, pull())
        self.review = self.review_project.items.get()
        self.analysis_project = analysis_project(
            github_repository_id=99, github_owner_id=42, base_branch="main"
        )
        self.analysis = QueueItem.objects.create(
            project=self.analysis_project,
            source=QueueItem.Source.ANALYSIS,
            github_repository_id=99,
            source_metadata=revision(self.now),
            title="Analysis",
        )

    def candidate_ids(self, *, native):
        return list(
            claimable_items(
                native=native,
                review_project_ids=[self.review_project.pk],
                analysis_project_ids=[self.analysis_project.pk],
            ).values_list("pk", flat=True)
        )

    @patch("runner_control.followup_services.followup_wait_reason", return_value="")
    def test_candidates_preserve_priority_and_native_tiebreakers(self, authorize):
        QueueItem.objects.filter(pk=self.review.pk).update(
            priority=QueueItem.Priority.HIGH
        )
        QueueItem.objects.filter(pk=self.analysis.pk).update(
            priority=QueueItem.Priority.LOW
        )
        other = enqueue_item(
            project=selected_project(name="Other"), title="Unclaimed project"
        )
        runner = RunnerIdentity.objects.create(name="Previous runner")
        Run.objects.create(runner=runner, item=self.manual, state=Run.State.COMPLETED)
        with patch("django.utils.timezone.now", return_value=self.now):
            for native, expected in (
                (False, (self.manual, self.issue, other)),
                (
                    True,
                    (
                        self.review,
                        self.followup,
                        other,
                        self.manual,
                        self.issue,
                        self.analysis,
                    ),
                ),
            ):
                with self.subTest(native=native):
                    self.assertEqual(
                        self.candidate_ids(native=native),
                        [item.pk for item in expected],
                    )
        authorize.assert_called_once_with(self.followup, None, lock=False)

    @patch("runner_control.followup_services.followup_wait_reason", return_value="")
    def test_preview_and_claim_use_the_same_branch(self, authorize):
        requested = enqueue_item(project=self.project, title="Requested")
        QueueItem.objects.filter(pk=requested.pk).update(
            requested_branch="feature/requested"
        )
        requested.refresh_from_db()
        with patch("django.utils.timezone.now", return_value=self.now):
            for item, options, branch in (
                (self.manual, {}, f"viberr/manual-{self.manual.pk}"),
                (requested, {}, "feature/requested"),
                (self.issue, {}, "viberr/issue-2"),
                (self.followup, {"native": True}, "feature/delivered"),
                (self.review, {"native": True, "review": True}, ""),
                (self.analysis, {"native": True, "analysis": True}, ""),
            ):
                with self.subTest(source=item.source, title=item.title):
                    self.assertEqual(source_wait_reason(item), "")
                    self.assertEqual(work_branch(item), branch)
                    claimed = claim_item(item, **options)
                    self.assertIsNotNone(claimed)
                    self.assertEqual(claimed.branch_name, branch)
        self.assertEqual(
            [call.kwargs["lock"] for call in authorize.call_args_list], [False, True]
        )

    def test_wait_reasons_and_ineligible_claims(self):
        cases = (
            (
                self.manual,
                {"requested_branch": "main"},
                {},
                "Requested branch is the repository base branch.",
            ),
            (self.blocked_issue, {}, {}, "Missing dependency #77."),
            (self.followup, {}, {"native": True}, "Follow-up no longer authorized."),
            (
                self.review,
                {"selection_error": "withdrawn"},
                {"native": True, "review": True},
                "Pull request is no longer eligible for review.",
            ),
            (
                self.analysis,
                {"analysis_last_claim_day": self.now.date()},
                {"native": True, "analysis": True},
                "Waiting for the next scheduled project analysis.",
            ),
        )
        with (
            patch("django.utils.timezone.now", return_value=self.now),
            patch(
                "runner_control.followup_services.followup_wait_reason",
                return_value="Follow-up no longer authorized.",
            ),
        ):
            for item, fields, options, reason in cases:
                with self.subTest(source=item.source, title=item.title):
                    if fields:
                        QueueItem.objects.filter(pk=item.pk).update(**fields)
                    item.refresh_from_db()
                    self.assertEqual(source_wait_reason(item), reason)
                    self.assertNotIn(item.pk, self.candidate_ids(native=True))
                    self.assertIsNone(claim_item(item, **options))
                    item.refresh_from_db()
                    self.assertEqual(item.status, QueueItem.Status.QUEUED)
