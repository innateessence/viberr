from datetime import timedelta
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode, ValidationChecks
from runner_control.configuration import shared_configuration
from runner_control.gate_models import RunnerGateEvidence
from runner_control.models import RunnerIdentity
from runner_control.test_support import approve_test_project, provision_test_profile

from .models import QueueItem
from .test_review_queue import pull, review_project


@override_settings(VIBEARR_API_TOKEN="test-token")
class ReviewDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = review_project(
            name="Upstream",
            repository_url="https://github.com/example/upstream",
            monitored=True,
            review_prs=True,
            github_repository_id=101,
            github_owner_id=102,
            validation_profile=ValidationChecks.UNSUPPORTED,
        )
        cls.review = QueueItem.objects.create(
            project=cls.project,
            source=QueueItem.Source.PULL,
            title="Review PR #42",
            pull_number=42,
            github_repository_id=101,
            source_metadata=pull(
                42,
                repository_id=101,
                repository_owner_id=102,
                head_ref="private-fork-branch",
            ),
        )

    def api_post(self, endpoint, data, args=None):
        return self.client.post(
            reverse(endpoint, args=args),
            data,
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test-token",
        )

    def test_review_uses_upstream_link_and_omits_private_fields(self):
        QueueItem.objects.filter(pk=self.review.pk).update(
            instructions="private-instructions",
            branch_name="private-coding-branch",
            error_summary="private-error",
            result_url="https://example.invalid/private-result",
            source_snapshot={"body": "private-snapshot"},
            source_metadata={
                **self.review.source_metadata,
                "html_url": "https://example.invalid/private-provider-link",
            },
        )
        response = self.client.get(reverse("index"), {"q": "Review PR #42"})
        self.assertContains(
            response,
            '<a class="cell-title" href="https://github.com/example/upstream/pull/42" '
            'target="_blank" rel="noopener noreferrer">Review PR #42</a>',
            html=True,
        )
        self.assertContains(
            response, "Waiting for complete pull request source context."
        )
        self.assertContains(response, "0 eligible · 1 queued total")
        for text in (
            "private-",
            "a" * 40,
            "b" * 40,
            "head_repository_id",
            "No supported checks",
        ):
            self.assertNotContains(response, text)
        search = self.client.get(reverse("index"), {"q": "private-instructions"})
        self.assertEqual(search.context["items"], [])

    def test_review_link_requires_matching_repository_binding(self):
        QueueItem.objects.filter(pk=self.review.pk).update(github_repository_id=901)
        response = self.client.get(reverse("index"))
        self.assertContains(response, "Review PR #42")
        self.assertNotContains(response, "/pull/42")

    def report_schedule_wait(self, runner):
        checked = timezone.now()
        RunnerGateEvidence.objects.create(
            runner=runner,
            checked_at=checked,
            report={
                "schema_version": 1,
                "allowed": False,
                "reasons": ["outside_window"],
                "run_id": None,
                "checkpoint": "claim",
                "configuration_revision": shared_configuration(runner)["profiles"][0][
                    "revision"
                ],
                "checked_at": checked.isoformat(),
                "next_check_at": (checked + timedelta(seconds=60)).isoformat(),
            },
        )

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_review_wait_coexists_with_schedule_wait_and_queued_counts(self):
        self.project.mode = ProjectMode.PRIVATE
        self.project.save(update_fields=["mode"])
        coding_project = Project.objects.create(
            name="Supported",
            repository_url="https://github.com/example/supported",
            validation_profile=ValidationChecks.STDLIB,
        )
        task = QueueItem.objects.create(project=coding_project, title="Coding task")
        runner = RunnerIdentity.objects.create(name="schedule-reporter")
        approve_test_project(
            coding_project, provision_test_profile(runner), publish_prs=True
        )
        self.report_schedule_wait(runner)
        response = self.client.get(reverse("index"), {"status": "queued"})
        self.assertContains(response, "1 eligible · 2 queued total")
        self.assertContains(
            response,
            "Confirm the runner, account and source access in Projects.",
            count=1,
        )
        self.assertContains(
            response, "Runner wait · Outside the processing schedule.", count=1
        )
        rows = {item.pk: item for item in response.context["items"]}
        self.assertEqual(rows[self.review.pk].runner_wait_reason, "")
        self.assertEqual(
            rows[task.pk].runner_wait_reason, "Outside the processing schedule."
        )

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_configured_review_is_eligible_and_shows_the_runner_wait(self):
        runner = RunnerIdentity.objects.create(name="schedule-reporter")
        profile = provision_test_profile(runner, writer=False)
        approve_test_project(self.project, profile)
        self.report_schedule_wait(runner)
        response = self.client.get(reverse("index"), {"status": "queued"})
        self.assertContains(response, "1 eligible · 1 queued total")
        self.assertContains(response, "Runner wait · Outside the processing schedule.")
        self.assertNotContains(response, "No supported checks")
        self.assertNotContains(
            response, profile.issue_credential.get_secret()["secret"]
        )
        self.assertContains(
            self.client.get(reverse("runner_activity")),
            "Outside the processing schedule.",
        )

        Project.objects.filter(pk=self.project.pk).update(sync_review_failed=True)
        response = self.client.get(reverse("index"))
        self.assertContains(response, "0 eligible · 1 queued total")
        self.assertContains(
            response, "Waiting for successful pull request reconciliation."
        )
        self.assertNotContains(response, "Outside the processing schedule.")

    def test_generic_api_cannot_enqueue_claim_or_finish_a_review(self):
        response = self.api_post(
            "api_enqueue",
            {
                "project_id": self.project.pk,
                "title": "Review PR #43",
                "source": "pr",
                "pull_number": 43,
                "source_metadata": {"body": "private-body"},
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(QueueItem.objects.count(), 1)
        self.assertEqual(self.api_post("api_claim", {}).status_code, 410)

        token = uuid4()
        QueueItem.objects.filter(pk=self.review.pk).update(
            status="running", claim_token=token
        )
        response = self.api_post(
            "api_finish",
            {"claim_token": str(token), "status": "succeeded"},
            args=[self.review.pk],
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "Item not found."})
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, QueueItem.Status.RUNNING)
        self.assertEqual(self.review.claim_token, token)
