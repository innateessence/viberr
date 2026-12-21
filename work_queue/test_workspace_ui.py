from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project
from runner_control.models import Run, RunnerIdentity
from runner_control.test_findings import completed_review, finding

from .models import IssueDecision, QueueItem
from .test_review_queue import pull, review_project


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class WorkspaceUITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = Project.objects.create(
            name="Private workspace",
            repository_url="https://github.com/example/workspace",
        )
        cls.item = QueueItem.objects.create(project=cls.project, title="Queued work")
        cls.runner = RunnerIdentity.objects.create(
            name="Workspace runner", token_digest="x" * 64
        )
        cls.attempt = Run.objects.create(
            runner=cls.runner, item=cls.item, state=Run.State.COMPLETED
        )

    def test_queue_page_preserves_filters_through_evidence_and_cancel(self):
        QueueItem.objects.bulk_create(
            [
                QueueItem(project=self.project, title=f"Queued work {number}")
                for number in range(25)
            ]
        )
        QueueItem.objects.exclude(pk=self.item.pk).update(
            created_at=self.item.created_at - timedelta(days=1)
        )
        params = {
            "q": "Queued work",
            "priority": QueueItem.Priority.NORMAL,
            "project": self.project.pk,
            "status": QueueItem.Status.QUEUED,
        }
        queue = reverse("index")
        first_page = self.client.get(queue, params)
        self.assertEqual(first_page.context["page"].paginator.count, 26)
        self.assertEqual(len(first_page.context["items"]), 25)
        target = f"{queue}?{urlencode({**params, 'page': 2})}"
        second_page = self.client.get(target)
        self.assertEqual(second_page.context["items"], [self.item])
        back = second_page.context["back_query"]
        detail = self.client.get(
            f"{reverse('runner_plan_detail', args=[self.attempt.pk])}?{back}"
        )
        self.assertContains(detail, "Back to Queue")
        self.assertEqual(detail.context["back_url"], target)
        deletion = f"{reverse('delete_item', args=[self.item.pk])}?{back}"
        confirmation = self.client.get(deletion)
        self.assertEqual(confirmation.context["cancel_url"], target)
        self.assertTrue(QueueItem.objects.filter(pk=self.item.pk).exists())
        self.assertRedirects(
            self.client.post(deletion), target, fetch_redirect_response=False
        )

    def test_return_links_reject_modified_and_cross_workspace_targets(self):
        filtered = self.client.get(reverse("index"), {"q": "Queued work"})
        back = filtered.context["back_query"]
        run = reverse("runner_plan_detail", args=[self.attempt.pk])
        history = reverse("runner_plan_history")
        for extra in ("other", "&back=extra"):
            self.assertEqual(
                self.client.get(f"{run}?{back}{extra}").context["back_url"], history
            )
        edit = reverse("edit_project", args=[self.project.pk])
        self.assertEqual(
            self.client.get(f"{edit}?{back}").context["back_url"],
            reverse("project_list"),
        )

    def test_queue_hides_secrets_in_rows_forms_and_return_links(self):
        secret = "fixture-github-secret"
        connection = Credential(
            name="Sample GitHub connection", provider="github", kind="token"
        )
        connection.set_secret(secret)
        connection.save()
        Project.objects.filter(pk=self.project.pk).update(name=f"Private {secret}")
        QueueItem.objects.filter(pk=self.item.pk).update(
            title=f"<script>{secret}</script>",
            instructions=f"Read {secret}",
            error_summary=secret,
            result_url=f"https://github.com/example/workspace/{secret}",
        )
        response = self.client.get(reverse("index"), {"q": secret})
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, secret)
        self.assertNotContains(
            response, "https://github.com/example/workspace/[REDACTED]"
        )
        self.assertFalse(response.context["items"][0].result_url)

    def test_queue_redacts_invalid_form_text_and_token_from_a_filtered_out_claim(self):
        token = uuid4()
        QueueItem.objects.create(
            project=self.project,
            title="Active claim",
            status=QueueItem.Status.RUNNING,
            claim_token=token,
        )
        QueueItem.objects.filter(pk=self.item.pk).update(instructions=f"Copied {token}")
        queue = reverse("index")
        for value in (str(token), token.hex.upper()):
            with self.subTest(value=value):
                response = self.client.get(queue, {"q": value, "status": "queued"})
                self.assertNotContains(response, str(token))
                self.assertNotContains(response, token.hex)
                self.assertNotContains(response, token.hex.upper())
                self.assertEqual(response.context["query"], "[redacted]")
                self.assertNotContains(response, "Active claim")
        prefix = "a" * 3097
        response = self.client.get(queue, {"q": f"{prefix}{token.hex}b"})
        self.assertEqual(response.context["query"], f"{prefix}[redacted]b")
        self.assertNotContains(response, token.hex)
        posted = self.client.post(queue, {"instructions": f"Copied {token}"})
        self.assertContains(posted, "Please check your work item")
        self.assertNotContains(posted, str(token))

    def test_invalid_add_form_redaction_keeps_validation_feedback(self):
        secret = "fixture-invalid-form-secret"
        credential = Credential(
            name="Sample GitHub connection", provider="github", kind="token"
        )
        credential.set_secret(secret)
        credential.save()
        response = self.client.post(
            reverse("index"),
            {
                "title": f"Keep context {secret}",
                "instructions": f"Copied {secret}",
                "priority": secret,
            },
        )
        self.assertContains(response, "Keep context [redacted]")
        self.assertContains(response, "Copied [redacted]")
        self.assertContains(response, "This field is required.")
        self.assertContains(response, "Select a valid choice. [redacted]")
        self.assertNotContains(response, secret)

    def test_long_queue_search_does_not_change_when_return_link_is_shortened(self):
        queue = reverse("index")
        detail = reverse("runner_plan_detail", args=[self.attempt.pk])
        text = "query for a private workspace " * 90 + "last word"
        QueueItem.objects.filter(pk=self.item.pk).update(instructions=text)
        for length in (300, len(text)):
            with self.subTest(length=length):
                query = text[:length].strip()
                listing = self.client.get(queue, {"q": query, "status": "queued"})
                self.assertEqual(listing.context["items"], [self.item])
                self.assertEqual(listing.context["query"], query)
                details = self.client.get(f"{detail}?{listing.context['back_query']}")
                filters = parse_qs(urlsplit(details.context["back_url"]).query)
                self.assertEqual(filters["status"], ["queued"])
                self.assertEqual(filters.get("q"), [query] if length == 300 else None)

    def test_empty_status_view_links_back_to_all_work(self):
        queue = reverse("index")
        listing = self.client.get(queue, {"status": "failed"})
        self.assertContains(
            listing,
            f'<a href="{queue}" class="button-filter">Show all work</a>',
            html=True,
        )
        self.assertEqual(self.client.get(queue).context["items"], [self.item])

    def test_history_preserves_first_skipped_issue_page_on_round_trip(self):
        IssueDecision.objects.create(
            item=self.item, reason="Issue skipped by selection", revision="a" * 64
        )
        Run.objects.bulk_create(
            [Run(runner=self.runner, state=Run.State.COMPLETED) for _ in range(25)]
        )
        history = reverse("runner_plan_history")
        details = reverse("runner_plan_detail", args=[self.attempt.pk])
        listing = self.client.get(f"{history}?state=completed&issue_page=1")
        self.assertContains(listing, "Issue skipped by selection")
        self.assertContains(listing, "?page=2&amp;state=completed&amp;issue_page=1")
        attempt = self.client.get(f"{details}?{listing.context['back_query']}")
        self.assertEqual(
            attempt.context["back_url"], f"{history}?state=completed&issue_page=1"
        )
        self.assertContains(
            self.client.get(attempt.context["back_url"]), "Issue skipped by selection"
        )

    def test_list_presentation_reads_credentials_without_locking(self):
        credential = Credential(name="Fixture", provider="github", kind="token")
        credential.set_secret("fixture-read-only-secret")
        credential.save()
        monitored = review_project(name="Private review project")
        run = completed_review(monitored, self.runner, pull(), [finding()])
        run.configuration_snapshot["effective"] = {"issue_credential_id": credential.pk}
        run.save(update_fields=["configuration_snapshot"])
        for route in ("project_list", "index"):
            with (
                self.subTest(route=route),
                CaptureQueriesContext(connection) as captured,
            ):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)
                if route == "project_list":
                    self.assertContains(
                        response, "1 active finding for Private review project"
                    )
            self.assertFalse(
                any("FOR UPDATE" in query["sql"].upper() for query in captured)
            )
