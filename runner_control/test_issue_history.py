from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project
from work_queue.models import IssueDecision, QueueItem

from .deletion import delete_credential
from .models import Run, RunnerIdentity


class IssueHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = Project.objects.create(
            name="Older project", repository_url="https://github.com/example/older"
        )
        cls.item = QueueItem.objects.create(
            project=cls.project,
            source=QueueItem.Source.GITHUB,
            issue_number=17,
            title="Issue title outside the decision section",
        )
        cls.decision = IssueDecision.objects.create(
            item=cls.item, reason="Issue is already assigned on GitHub."
        )
        other = Project.objects.create(
            name="Newer project", repository_url="https://github.com/example/newer"
        )
        for issue_number in range(21, 27):
            item = QueueItem.objects.create(
                project=other,
                source=QueueItem.Source.GITHUB,
                issue_number=issue_number,
                title=f"GitHub issue #{issue_number}",
            )
            IssueDecision.objects.create(
                item=item, reason="Issue is labeled as a duplicate."
            )

    def setUp(self):
        self.url = reverse("runner_plan_history")

    def test_decision_link_opens_older_decision_and_reset_preserves_run_state(self):
        first_page = self.client.get(self.url)
        self.assertContains(first_page, "Newer project")
        self.assertNotContains(first_page, "Older project")
        self.assertContains(first_page, "Older decisions")
        runner = RunnerIdentity.objects.create(name="history-runner")
        run = Run.objects.create(runner=runner, state=Run.State.EMPTY)
        Run.objects.create(runner=runner, state=Run.State.COMPLETED)

        direct = self.client.get(
            self.url, {"decision": self.decision.pk, "issue_page": 2, "state": "empty"}
        )
        self.assertEqual(
            [row.pk for row in direct.context["decision_page"]], [self.decision.pk]
        )
        self.assertContains(direct, 'id="issue-selection"')
        self.assertContains(direct, "Older project · Issue #17")
        self.assertContains(direct, self.decision.reason)
        self.assertNotContains(direct, self.item.title)
        self.assertNotContains(direct, "Newer project")
        self.assertContains(
            direct,
            '<a href="?page=1&amp;state=empty&amp;issue_page=1#issue-selection">Show all skipped issues</a>',
            html=True,
        )
        self.assertEqual([row.pk for row in direct.context["runs"]], [run.pk])

        reset = self.client.get(self.url, {"state": "empty", "issue_page": 1})
        self.assertContains(reset, "Newer project")
        self.assertContains(reset, "Older decisions")
        self.assertNotContains(reset, "Show all skipped issues")
        self.assertEqual([row.pk for row in reset.context["runs"]], [run.pk])

    def assert_decision_unavailable(self, decision):
        response = self.client.get(self.url, {"decision": decision})
        self.assertContains(response, "This skipped issue decision is unavailable.")
        self.assertContains(response, "Show all skipped issues")
        self.assertNotContains(response, "Older project")
        self.assertNotContains(response, "Newer project")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_unavailable_decision_never_falls_back_to_other_records(self):
        for invalid in (
            "",
            "invalid",
            0,
            -1,
            "９",
            "9" * 20,
            2**63,
            self.decision.pk + 100,
            [self.decision.pk, self.decision.pk],
        ):
            with self.subTest(decision=invalid):
                self.assert_decision_unavailable(invalid)

    def test_deleted_item_or_project_is_unavailable_in_a_direct_link(self):
        QueueItem.objects.filter(pk=self.item.pk).update(deleted_at=timezone.now())
        self.assert_decision_unavailable(self.decision.pk)
        QueueItem.all_objects.filter(pk=self.item.pk).update(deleted_at=None)
        Project.objects.filter(pk=self.project.pk).update(deleted_at=timezone.now())
        self.assert_decision_unavailable(self.decision.pk)

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_decision_project_name_redacts_retained_credential_versions(self):
        secret = "historical-issue-material"
        credential = Credential(
            name="Former issue account", provider="github", kind="token"
        )
        credential.set_secret(secret)
        credential.save()
        runner = RunnerIdentity.objects.create(name="history-runner")
        Run.objects.create(
            runner=runner,
            state=Run.State.COMPLETED,
            configuration_snapshot={
                "effective": {"issue_credential_id": credential.pk}
            },
        )
        credential.set_secret("rotated-issue-material")
        credential.save()
        delete_credential(credential.pk)
        Project.objects.filter(pk=self.project.pk).update(
            name=f"Older project {secret}"
        )

        direct = self.client.get(self.url, {"decision": self.decision.pk})
        self.assertContains(direct, "Older project [redacted] · Issue #17")
        self.assertNotContains(direct, secret)
