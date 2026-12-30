from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from runner_control.auth import token_digest
from runner_control.configuration import (
    configuration_document,
    locked_configuration_snapshot,
)
from runner_control.models import Run, RunnerIdentity
from runner_control.services import lock_controller
from runner_control.test_support import approve_test_project, provision_test_profile
from viberr_runner.policy import ExecutionPolicy

from .api import item_data
from .models import QueueItem
from .services import (
    claim_item,
    claimable_items,
    enqueue_item,
    finish_item,
    import_issue,
    normalized_issue_revision,
    refresh_issue_for_launch,
    requeue_items,
    source_wait_reason,
    sync_followup,
)
from .test_fixtures import assess_issue
from .test_selection import selected_project, source_issue, source_repository


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FollowupQueueTests(TestCase):
    def setUp(self):
        self.project = selected_project()
        self.runner = RunnerIdentity.objects.create(name="followup")
        approve_test_project(
            self.project, provision_test_profile(self.runner), publish_prs=True
        )
        self.url = "https://github.com/example/repo/pull/7"

    def delivered(self, issue=None):
        if issue:
            import_issue(project=self.project, **issue)
            item = assess_issue(self.project.items.get(issue_number=issue["number"]))
        else:
            item = enqueue_item(project=self.project, title="Fix export")
        item = claim_item(item)
        item.source_snapshot["comments"] = []
        QueueItem.objects.filter(pk=item.pk).update(
            source_snapshot=item.source_snapshot
        )
        finish_item(
            item_id=item.pk,
            claim_token=item.claim_token,
            status=QueueItem.Status.SUCCEEDED,
            result_url=self.url,
        )
        item.refresh_from_db()
        run = Run.objects.create(
            item=item,
            runner=self.runner,
            state=Run.State.COMPLETED,
            native_outcome="delivered",
            result_status=QueueItem.Status.SUCCEEDED,
            result_url=self.url,
            finished_at=item.finished_at,
            source_snapshot=item.source_snapshot,
        )
        candidate = {
            "run_id": str(run.pk),
            "workspace": {"repository_id": 99, "branch": item.branch_name},
            "pull_number": 7,
            "owner_id": 42,
            "event": {"kind": "review", "id": 53, "attempt": 1, "digest": "a" * 64},
        }
        return item, run, candidate

    def observe(self, run, followup):
        with transaction.atomic():
            lock_controller()
            Project.objects.select_for_update().get(pk=self.project.pk)
            sync_followup(run, followup)

    def claim_native(self, item):
        with (
            patch(
                "runner_control.followup_services.followup_wait_reason", return_value=""
            ),
            patch(
                "runner_control.followup_services.owned_followup_pull",
                return_value=(99, 7),
            ),
        ):
            claimed = claim_item(item, execution_ref="repair-run", native=True)
        self.assertIsNotNone(claimed)
        return claimed

    def active(self, item, candidate):
        revision, snapshot = locked_configuration_snapshot(
            self.project, configuration_document(self.runner)["revision"], self.runner
        )
        return Run.objects.create(
            item=item,
            runner=self.runner,
            state=Run.State.ACTIVE,
            active_slot=1,
            claim_digest=token_digest(str(item.claim_token)),
            configuration_revision=revision,
            configuration_snapshot={**snapshot, "followup": candidate},
            source_snapshot=item.source_snapshot,
        )

    @override_settings(VIBERR_API_TOKEN="test")
    def test_manual_item_followup_is_reserved_for_automated_native_claims(self):
        item, run, candidate = self.delivered()
        self.observe(run, candidate)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertIsNone(claim_item(item, native=True, manual_only=True))
        self.assertFalse(claimable_items(native=True, manual_only=True).exists())
        response = self.client.post(
            reverse("api_claim"),
            "{}",
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test",
        )
        self.assertEqual(response.status_code, 410)
        with patch(
            "runner_control.followup_services.followup_wait_reason", return_value=""
        ):
            self.assertNotIn("followup", item_data(item))
        claimed = self.claim_native(item)
        self.assertNotEqual(claimed.claim_token, item.claim_token)
        self.assertEqual(claimed.branch_name, item.branch_name)
        self.assertEqual(claimed.source_snapshot, run.source_snapshot)
        self.assertEqual(claimed.result_url, self.url)

    def test_unknown_publication_history_holds_automatic_repair(self):
        self.project.validation_profile = ValidationChecks.AUTOMATIC
        self.project.save(update_fields=["validation_profile"])
        item, run, candidate = self.delivered()
        previous = ExecutionPolicy(validation_profile=ValidationChecks.AUTOMATIC)
        snapshot = {
            "execution_kind": "native",
            "validation_profile": ValidationChecks.AUTOMATIC,
            "execution_policy": previous.to_data(),
            "policy_digest": previous.digest,
        }
        run.configuration_snapshot = snapshot
        run.save(update_fields=["configuration_snapshot"])
        candidate["workspace"].update(
            repository="example/repo",
            base_branch="main",
            base_revision="b" * 40,
            tree_sha="c" * 40,
            commit_sha="d" * 40,
        )
        self.observe(run, candidate)
        item.refresh_from_db()
        reason = source_wait_reason(item)
        self.assertIn("verified publication", reason)
        self.assertIsNone(claim_item(item, native=True))
        item.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertEqual(item.followup, candidate)
        self.assertEqual(run.configuration_snapshot, snapshot)

    def test_stale_observation_cannot_clear_pending_or_running_repair(self):
        item, run, candidate = self.delivered()
        older = Run.objects.create(
            item=item, runner=self.runner, state=Run.State.COMPLETED
        )
        self.observe(run, candidate)
        self.observe(older, None)
        item.refresh_from_db()
        self.assertEqual(item.followup, candidate)
        item = self.claim_native(item)
        self.active(item, candidate)
        self.observe(run, None)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.RUNNING)
        self.assertEqual(item.followup, candidate)

    def test_withdrawal_restores_previous_terminal_result(self):
        item, run, candidate = self.delivered()
        finished_at, token = item.finished_at, item.claim_token
        self.observe(run, candidate)
        self.observe(run, None)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(item.finished_at, finished_at)
        self.assertEqual(item.claim_token, token)
        self.assertEqual(item.result_url, self.url)
        self.assertEqual(item.followup, {})

    def test_queue_shows_the_pr_and_feedback_type_without_event_payload(self):
        _, run, candidate = self.delivered()
        self.observe(run, candidate)
        with (
            patch(
                "runner_control.followup_services.followup_wait_reason", return_value=""
            ),
            patch(
                "runner_control.followup_services.owned_followup_pull",
                return_value=(99, 7),
            ),
        ):
            response = self.client.get(reverse("index"))
        self.assertContains(response, f'href="{self.url}"')
        self.assertContains(response, "Repair PR #7")
        self.assertContains(response, "Changes requested")
        self.assertNotContains(response, candidate["event"]["digest"])

    @override_settings(VIBERR_API_TOKEN="test")
    def test_enqueue_rejects_followup_metadata(self):
        response = self.client.post(
            reverse("api_enqueue"),
            {"project_id": self.project.pk, "title": "Repair", "followup": {}},
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(QueueItem.objects.exists())

    def test_failure_preserves_delivery_and_cannot_requeue_same_attempt(self):
        item, run, candidate = self.delivered()
        self.observe(run, candidate)
        claimed = self.claim_native(item)
        repair = self.active(claimed, candidate)
        items = QueueItem.objects.filter(pk=item.pk)
        self.assertEqual(
            finish_item(
                item_id=item.pk,
                claim_token=claimed.claim_token,
                status=QueueItem.Status.FAILED,
            ),
            0,
        )
        items.update(followup={})
        self.assertEqual(requeue_items(items, return_summary=True)["held"], 1)
        self.assertEqual(
            finish_item(
                item_id=item.pk,
                claim_token=claimed.claim_token,
                status=QueueItem.Status.FAILED,
                error_summary="Required checks failed.",
                runner_run=repair,
            ),
            1,
        )
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, QueueItem.Status.FAILED)
        self.assertEqual(claimed.result_url, self.url)
        self.assertEqual(claimed.followup, {})
        repair.refresh_from_db()
        self.assertEqual(repair.configuration_snapshot["followup"], candidate)
        Run.objects.filter(pk=repair.pk).update(
            state=Run.State.COMPLETED,
            active_slot=None,
            result_status=QueueItem.Status.FAILED,
        )
        response = self.client.get(reverse("index"), {"status": "failed"})
        self.assertContains(response, "Repair PR #7")
        self.assertContains(response, "Changes requested")
        new_event = {**candidate["event"], "id": 54}
        self.observe(run, {**candidate, "event": new_event})
        self.observe(run, None)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, QueueItem.Status.FAILED)
        self.assertEqual(claimed.error_summary, "Required checks failed.")

    def test_source_refresh_exempts_only_owned_pr_and_keeps_frozen_comments(self):
        issue = source_issue()
        item, run, candidate = self.delivered(issue)
        self.observe(run, candidate)
        claimed = self.claim_native(item)
        repair = self.active(claimed, candidate)
        refresh = {
            "item_id": claimed.pk,
            "claim_token": claimed.claim_token,
            "token": "test",
            "runner": self.runner,
            "run_id": repair.pk,
            "mode": "initial",
        }
        with (
            patch("runner_control.native_services.native_policy"),
            patch("runner_control.native_services.authorize"),
            patch(
                "runner_control.native_services.lock_scope", return_value=(repair, {})
            ),
            patch(
                "runner_control.secrets.issue_source_credential",
                return_value={"credential": {}, "material": {"secret": "test"}},
            ),
            patch(
                "work_queue.github.repository_metadata",
                return_value=source_repository(),
            ),
            patch("work_queue.github.read_issue", return_value=issue) as read,
            patch(
                "work_queue.github.open_pull_references", return_value={1: {7}}
            ) as pulls,
            patch("work_queue.github.issue_comments") as comments,
        ):
            self.assertEqual(refresh_issue_for_launch(**refresh), run.source_snapshot)
            comments.assert_not_called()
            pulls.return_value = {1: {7, 8}}
            with self.assertRaisesMessage(ValidationError, "Open pull request #8"):
                refresh_issue_for_launch(**refresh)
            pulls.return_value = {1: {7}}
            normalized = normalized_issue_revision(run.source_snapshot)
            QueueItem.objects.filter(pk=claimed.pk).update(issue_revision=normalized)
            read.return_value = {**issue, "revision": normalized, "revision_version": 2}
            self.assertEqual(refresh_issue_for_launch(**refresh), run.source_snapshot)
            read.return_value = {**issue, "revision": "f" * 64}
            with self.assertRaisesMessage(
                ValidationError, "Issue source changed after the original delivery"
            ):
                refresh_issue_for_launch(**refresh)
        repair.refresh_from_db()
        claimed.refresh_from_db()
        self.assertEqual(repair.source_snapshot, run.source_snapshot)
        self.assertEqual(claimed.source_snapshot, run.source_snapshot)
