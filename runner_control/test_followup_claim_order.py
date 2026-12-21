from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project
from work_queue.models import QueueItem
from work_queue.services import enqueue_item, import_issue, source_wait_reason
from work_queue.test_selection import source_issue

from .auth import token_digest
from .configuration import configuration_document
from .models import Run, RunnerIdentity
from .native_services import candidates
from .services import claim_run, finish_run
from .settings_models import RunnerSettings
from .test_factory_delivery import PublicationObservationMixin
from .test_support import approve_test_project


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class FollowupClaimOrderTests(PublicationObservationMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.project.monitored = self.project.fix_issues = True
        self.project.save(update_fields=["monitored", "fix_issues"])
        self.provider.raw.update(
            draft=False,
            url=self.pull["url"]
            .replace("github.com/", "api.github.com/repos/")
            .replace("/pull/", "/pulls/"),
        )
        self.provider.raw["base"]["sha"] = self.workspace["base_revision"]
        for side in ("base", "head"):
            self.provider.raw[side]["repo"].setdefault(
                "owner", {"id": self.provider.owner_id}
            )
        self.other = Project.objects.create(
            name="Independent", repository_url="https://github.com/example/independent"
        )
        approve_test_project(
            self.other, RunnerSettings.objects.get(pk=1), publish_prs=True
        )

    def complete_delivery(self):
        QueueItem.objects.filter(pk=self.item.pk).update(
            branch_name="task/bounded-change"
        )
        self.item.refresh_from_db()
        super().complete_delivery()

    def queue_feedback(self):
        event = {"kind": "review", "id": 255, "attempt": 1, "digest": "8" * 64}
        with patch(
            "runner_control.publication_observations.feedback_events",
            return_value=[(event, "Review fixture")],
        ):
            self.assertEqual(self.observe()["status"], "awaiting_review")
        self.item.refresh_from_db()
        self.assertEqual(self.item.followup["event"], event)

    def claim_next_run(self, runner=None, *, manual_only=False):
        runner = runner or self.runner
        return claim_run(
            runner=runner,
            run_id=uuid4(),
            configuration_revision=configuration_document(runner)["revision"],
            manual_only=manual_only,
        )

    def test_priority_then_verified_followup_at_own_pull_capacity(self):
        self.queue_feedback()
        older = enqueue_item(project=self.other, title="Older normal work")
        QueueItem.objects.filter(pk=older.pk).update(
            created_at=self.item.created_at - timedelta(days=1)
        )
        higher = enqueue_item(
            project=self.other, title="High priority", priority="high"
        )
        blocked = enqueue_item(
            project=self.project, title="Blocked at capacity", priority="high"
        )

        self.assertEqual(
            candidates(self.runner)["project_ids"], [self.other.pk, self.project.pk]
        )
        first = self.claim_next_run()
        self.assertEqual(first.item_id, higher.pk)
        finish_run(
            runner=self.runner,
            run_id=first.pk,
            claim_token=first.item.claim_token,
            status=QueueItem.Status.FAILED,
            error_summary="No delivery",
        )
        self.assertEqual(
            candidates(self.runner)["project_ids"], [self.project.pk, self.other.pk]
        )
        self.assertEqual(
            candidates(self.runner, manual_only=True)["project_ids"], [self.other.pk]
        )
        self.assertEqual(self.claim_next_run().item_id, self.item.pk)
        for item in (older, blocked):
            item.refresh_from_db()
            self.assertEqual(item.status, QueueItem.Status.QUEUED)

    def test_capacity_skips_source_checks_for_blocked_project_backlog(self):
        for number in range(1, 6):
            import_issue(project=self.project, **source_issue(number, author_id=456))
        ready = enqueue_item(
            project=self.other, title="Independent work", priority="low"
        )
        with patch(
            "work_queue.services.source_wait_reason", wraps=source_wait_reason
        ) as source_check:
            self.assertEqual(candidates(self.runner)["project_ids"], [self.other.pk])
            self.assertEqual(self.claim_next_run().item_id, ready.pk)
        self.assertEqual(
            {call.args[0].pk for call in source_check.call_args_list}, {ready.pk}
        )

    def test_dashboard_reads_queued_followup_at_capacity_without_locking(self):
        self.queue_feedback()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/")
        self.assertContains(response, "Waiting for a current runner report")
        self.assertEqual(response.context["queued"], 1)
        self.assertFalse(
            any(
                query["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
                or "FOR UPDATE" in query["sql"]
                for query in queries
            )
        )
        revision = configuration_document(self.runner)["revision"]
        with CaptureQueriesContext(connection) as claim_queries:
            claimed = claim_run(
                runner=self.runner, run_id=uuid4(), configuration_revision=revision
            )
        self.assertEqual(claimed.item_id, self.item.pk)
        self.assertTrue(
            any(
                "FOR UPDATE" in query["sql"]
                and RunnerSettings._meta.db_table in query["sql"]
                for query in claim_queries
            )
        )

    def test_followup_candidate_respects_selected_runner_account(self):
        self.queue_feedback()
        runner = RunnerIdentity.objects.create(
            name="other", token_digest=token_digest("test-other-account")
        )
        repository = Credential.objects.create(
            name="Other repository",
            provider="github",
            kind="token",
            encrypted_payload="unused-test-reference",
        )
        RunnerSettings.objects.create(
            name="Other runner",
            identity=runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model="implementation-model",
            implementation_credential=self.backend,
            issue_credential=self.source_read,
            repository_credential=repository,
        )

        self.assertEqual(candidates(runner)["project_ids"], [])
        self.assertEqual(self.claim_next_run(runner).state, Run.State.EMPTY)
        self.assertEqual(candidates(self.runner)["project_ids"], [self.project.pk])
        self.assertEqual(self.claim_next_run().item_id, self.item.pk)
