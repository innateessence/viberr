from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project
from work_queue.models import QueueItem
from work_queue.services import enqueue_item, import_issue, source_wait_reason
from work_queue.test_selection import source_issue

from .configuration import shared_configuration
from .gate_models import RunnerGateEvidence
from .models import Run
from .services import RunConflict, claim_run, finish_run
from .shared_selection import candidates
from .settings_models import RunnerSettings
from .test_factory_delivery import PublicationObservationMixin
from .test_support import approve_test_project, claim_hints, verify_fixture_subscription


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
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
            **claim_hints(runner, manual_only=manual_only),
        )

    @override_settings(VIBERR_API_TOKEN="fixture-followup-catalog-token")
    def test_unsafe_catalog_keeps_pull_request_repair_eligible(self):
        self.queue_feedback()
        self.project.documentation_urls = [
            "https://docs.example.com/fixture-followup-catalog-token"
        ]
        self.project.save(update_fields=["documentation_urls"])
        run = self.claim_next_run()
        self.assertEqual(run.item_id, self.item.pk)
        self.assertNotIn("documentation_urls", run.configuration_snapshot)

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
            [row["item_id"] for row in candidates(self.runner)["items"]],
            [higher.pk, self.item.pk, older.pk],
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
            [row["item_id"] for row in candidates(self.runner)["items"]],
            [self.item.pk, older.pk],
        )
        self.assertEqual(
            [
                row["project_id"]
                for row in candidates(self.runner, manual_only=True)["items"]
            ],
            [self.other.pk],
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
            self.assertEqual(
                [row["project_id"] for row in candidates(self.runner)["items"]],
                [self.other.pk],
            )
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
        hints = claim_hints(self.runner)
        with CaptureQueriesContext(connection) as claim_queries:
            claimed = claim_run(runner=self.runner, run_id=uuid4(), **hints)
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
        account = Credential(name="Other Codex account", provider="codex", kind="login")
        account.set_secret("managed-subscription-login")
        account.save()
        verify_fixture_subscription(account)
        alternate = self.alternate_profile(account_id=account.pk)

        [candidate] = candidates(self.runner)["items"]
        original_profile_id = self.run.configuration_snapshot["runner_configuration_id"]
        self.assertEqual(candidate["item_id"], self.item.pk)
        self.assertEqual(candidate["profile_ids"], [original_profile_id])
        configuration = next(
            row
            for row in shared_configuration(self.runner)["profiles"]
            if row["runner_configuration_id"] == original_profile_id
        )
        checked = timezone.now()
        RunnerGateEvidence.objects.create(
            runner=self.runner,
            checked_at=checked,
            report={
                "schema_version": 1,
                "allowed": False,
                "reasons": ["outside_window"],
                "checkpoint": "claim",
                "run_id": None,
                "configuration_revision": configuration["revision"],
                "checked_at": checked.isoformat(),
                "next_check_at": (checked + timedelta(seconds=60)).isoformat(),
            },
        )
        queue = self.client.get(reverse("index"))
        repair = next(
            item for item in queue.context["items"] if item.pk == self.item.pk
        )
        self.assertEqual(repair.runner_wait_reason, "Outside the processing schedule.")
        hints = {
            **claim_hints(self.runner, item_id=self.item.pk),
            "profile_id": alternate.pk,
        }
        rejected_id = uuid4()
        with self.assertRaisesMessage(
            RunConflict, "not eligible for the selected work"
        ):
            claim_run(runner=self.runner, run_id=rejected_id, **hints)
        self.assertFalse(Run.objects.filter(pk=rejected_id).exists())
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        run = self.claim_next_run()
        self.assertEqual(run.item_id, self.item.pk)
        self.assertEqual(
            run.configuration_snapshot["runner_configuration_id"], original_profile_id
        )

    def alternate_profile(self, *, account_id=None):
        values = RunnerSettings.objects.values().get(identity=self.runner)
        values.pop("id")
        values["name"] = "Backup follow-up profile"
        if account_id is not None:
            values["implementation_credential_id"] = account_id
        profile = RunnerSettings.objects.create(**values)
        approve_test_project(self.project, profile, publish_prs=True)
        return profile

    def test_followup_can_use_approved_profile_with_the_same_pins(self):
        self.queue_feedback()
        alternate = self.alternate_profile()
        original_profile_id = self.run.configuration_snapshot["runner_configuration_id"]
        RunnerSettings.objects.filter(pk=original_profile_id).update(paused=True)

        [candidate] = candidates(self.runner)["items"]
        self.assertEqual(candidate["item_id"], self.item.pk)
        self.assertEqual(candidate["profile_ids"], [alternate.pk])
        run = self.claim_next_run()
        self.assertEqual(run.item_id, self.item.pk)
        self.assertEqual(
            run.configuration_snapshot["runner_configuration_id"], alternate.pk
        )
        self.assertEqual(
            run.configuration_snapshot["followup"],
            self.item.followup,
        )
