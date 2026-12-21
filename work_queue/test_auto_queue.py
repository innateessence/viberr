import json
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode, ValidationChecks
from runner_control.auth import token_digest
from runner_control.configuration import configuration_document
from runner_control.models import RunnerIdentity
from runner_control.test_support import (
    approve_test_project,
    provision_controller,
    provision_test_profile,
)

from .models import QueueItem
from .services import claim_item, claim_next, enqueue_item, import_issue
from .test_selection import source_issue


@override_settings(VIBEARR_API_TOKEN="test-token", VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class UnifiedQueueTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(
            name="Auto",
            repository_url="https://github.com/example/repo",
            monitored=True,
            fix_issues=True,
            github_repository_id=99,
            github_owner_id=42,
            base_branch="main",
        )
        import_issue(
            project=self.project,
            number=7,
            title="Imported issue",
            body="<script>context</script>",
            state="open",
        )
        self.imported = QueueItem.objects.get()
        import_issue(
            project=self.project,
            **source_issue(7, title="Imported issue", body="<script>context</script>"),
        )
        self.manual = enqueue_item(project=self.project, title="Manual work")

    def claim(self, data):
        return self.client.post(
            reverse("api_claim"),
            json.dumps(data),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test-token",
        )

    def approve_coding(self):
        runner = RunnerIdentity.objects.create(
            name="manual-queue", token_digest=token_digest("runner-token")
        )
        self.project.validation_profile = ValidationChecks.STDLIB
        approve_test_project(
            self.project, provision_test_profile(runner), publish_prs=True
        )
        return runner

    def test_queue_displays_both_sources_in_creation_order(self):
        self.approve_coding()
        response = self.client.get(reverse("index"))
        self.assertEqual(list(response.context["items"]), [self.imported, self.manual])
        self.assertEqual(response.context["queue_count"], 2)
        self.assertContains(response, "GitHub issue")
        self.assertContains(response, "Manual")
        self.assertNotContains(response, ">Auto queue</a>")

    def test_project_access_controls_queue_triage_and_dashboard_eligibility(self):
        runner = RunnerIdentity.objects.create(name="access-modes")
        profile = provision_test_profile(runner, writer=False)
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save()

        def assert_wait(reason):
            queue = self.client.get(reverse("index"), {"status": "queued"})
            self.assertContains(queue, "0 eligible · 2 queued total")
            self.assertContains(queue, reason, count=2)
            self.assertNotContains(queue, "Runner wait ·")
            dashboard = self.client.get(reverse("home"))
            self.assertEqual(dashboard.context["queued"], 2)
            self.assertContains(dashboard, "No eligible queued work")

        assert_wait("Project is in Observe mode.")
        self.project.mode = ProjectMode.PRIVATE
        self.project.save()
        assert_wait("Confirm the runner, account and source access in Projects.")

        approve_test_project(self.project, profile)
        self.assertContains(
            self.client.get(reverse("index")), "2 eligible · 2 queued total"
        )

        profile.repository_credential = Credential(
            name="Fixture writer",
            provider=Credential.Provider.GITHUB,
            kind=Credential.Kind.TOKEN,
        )
        profile.repository_credential.set_secret("fixture-publication-token")
        profile.repository_credential.save()
        profile.save(update_fields=["repository_credential"])
        approve_test_project(self.project, profile, publish_prs=True)
        with CaptureQueriesContext(connection) as captured:
            self.assertContains(
                self.client.get(reverse("index")), "2 eligible · 2 queued total"
            )
            self.assertContains(
                self.client.get(reverse("home")), "Waiting for a current runner report"
            )
        self.assertFalse(
            any("FOR UPDATE" in query["sql"].upper() for query in captured)
        )
        profile.repository_credential.revoke()
        assert_wait("Check Code Runners and GitHub publication access in Projects.")

    def test_search_matches_both_sources(self):
        response = self.client.get(reverse("index"), {"q": "context"})
        self.assertEqual(list(response.context["items"]), [self.imported])
        response = self.client.get(reverse("index"), {"q": "manual"})
        self.assertEqual(list(response.context["items"]), [self.manual])

    def test_old_auto_url_redirects_to_queue_and_preserves_filters(self):
        response = self.client.get(reverse("auto_queue"), {"q": "missing"})
        self.assertRedirects(response, reverse("index") + "?q=missing")

    def test_issue_content_is_escaped(self):
        response = self.client.get(reverse("index"))
        self.assertContains(response, "https://github.com/example/repo/issues/7")
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, "<script>context</script>")

    def test_default_claim_processes_both_sources_oldest_first(self):
        first = claim_next()
        self.assertEqual(first.pk, self.imported.pk)
        self.assertEqual(first.source, "github")
        self.assertEqual(first.issue_number, 7)
        second = claim_next()
        self.assertEqual(second.pk, self.manual.pk)
        self.assertEqual(second.source, "manual")
        self.assertIsNone(claim_next())

    def test_manual_only_runner_claim_leaves_imported_work_for_native_intake(self):
        self.runner = self.approve_coding()
        provision_controller(self)
        revision = configuration_document(self.runner)["revision"]
        response = self.client.post(
            reverse("runner_claim"),
            {
                "run_id": str(uuid4()),
                "configuration_revision": revision,
                "project_ids": [self.project.pk],
                "manual_only": True,
            },
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer runner-token",
        )
        self.assertEqual(response.status_code, 200, response.content)
        claimed = response.json()["item"]
        self.assertEqual(claimed["id"], self.manual.pk)
        self.assertEqual(claimed["source"], "manual")
        self.imported.refresh_from_db()
        self.assertEqual(self.imported.status, QueueItem.Status.QUEUED)
        self.assertIsNone(self.imported.claim_token)

    def test_generic_http_claim_requires_an_approved_runner_endpoint(self):
        response = self.claim({})
        self.assertEqual(response.status_code, 410)
        self.assertEqual(
            QueueItem.objects.filter(status=QueueItem.Status.QUEUED).count(), 2
        )

    def test_earlier_manual_work_is_claimed_before_later_issue(self):
        QueueItem.objects.filter(pk=self.imported.pk).update(status="succeeded")
        import_issue(
            project=self.project, **source_issue(8, title="Later issue", body="")
        )
        self.assertEqual(claim_next().pk, self.manual.pk)
        self.assertEqual(claim_next().issue_number, 8)

    def test_queue_selection_is_no_longer_accepted(self):
        response = self.claim({"queue": "auto"})
        self.assertEqual(response.status_code, 400)

    def test_closed_issue_remains_visible_without_blocking_manual_work(self):
        self.approve_coding()
        QueueItem.objects.filter(pk=self.imported.pk).update(issue_state="closed")
        response = self.client.get(reverse("index"))
        self.assertEqual(list(response.context["items"]), [self.imported, self.manual])
        self.assertEqual(response.context["queue_count"], 1)
        self.assertEqual(claim_next().pk, self.manual.pk)
        self.assertIsNone(claim_next())

    def test_issue_closed_since_candidate_read_cannot_be_claimed(self):
        QueueItem.objects.filter(pk=self.imported.pk).update(issue_state="closed")
        self.assertIsNone(claim_item(self.imported))

    def test_pausing_either_switch_blocks_stale_issue_candidates_and_keeps_manual_work(
        self,
    ):
        for field, manual in (
            ("monitored", self.manual),
            (
                "fix_issues",
                enqueue_item(project=self.project, title="More manual work"),
            ),
        ):
            with self.subTest(field=field):
                setattr(self.project, field, False)
                self.project.save(update_fields=[field])
                self.assertIsNone(claim_item(self.imported))
                self.assertEqual(claim_next().pk, manual.pk)
                setattr(self.project, field, True)
                self.project.save(update_fields=[field])
        self.assertEqual(claim_next().pk, self.imported.pk)

    def test_manual_submission_cannot_spoof_imported_source(self):
        self.client.post(
            reverse("index"),
            {
                "project": self.project.pk,
                "title": "Submitted",
                "priority": "normal",
                "source": "github",
            },
        )
        self.assertEqual(QueueItem.objects.get(title="Submitted").source, "manual")

    def test_removing_imported_item_does_not_break_deduplication(self):
        response = self.client.post(reverse("remove_item", args=[self.imported.pk]))
        self.assertRedirects(response, reverse("index"))
        self.assertFalse(QueueItem.objects.filter(pk=self.imported.pk).exists())
        self.assertIsNotNone(QueueItem.all_objects.get(pk=self.imported.pk).deleted_at)
