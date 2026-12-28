from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project
from runner_control.auth import token_digest
from runner_control.models import Run, RunnerIdentity
from runner_control.services import RunConflict, claim_run, recover_claim
from runner_control.test_support import (
    approve_test_project,
    claim_hints,
    provision_test_profile,
)

from .models import QueueItem
from .services import (
    REVIEW_WAIT_REASON,
    REVIEW_WITHDRAWN,
    claim_item,
    claim_next,
    claimable_items,
    delete_queue_item,
    enqueue_item,
    finish_item,
    import_issue,
    reconcile_review_pulls,
    refresh_issue_for_launch,
    requeue_items,
    reset_retry_item,
    source_wait_reason,
    sync_followup,
)
from .test_fixtures import assess_issue
from .test_selection import source_issue


def review_project(**changes):
    values = {
        "name": "Review candidates",
        "repository_url": "https://github.com/example/project",
        "github_repository_id": 99,
        "github_owner_id": 42,
        "monitored": True,
        "review_prs": True,
    }
    return Project.objects.create(**{**values, **changes})


def pull(number=1, **changes):
    return {
        "repository_id": 99,
        "repository_owner_id": 42,
        "number": number,
        "pull_id": 1000 + number,
        "base_ref": "main",
        "base_sha": "a" * 40,
        "head_repository_id": 511,
        "head_owner_id": 271,
        "head_ref": "feature",
        "head_sha": "b" * 40,
        "draft": False,
        **changes,
    }


@transaction.atomic
def reconcile(project_id, *pulls):
    project = Project.objects.select_for_update().get(pk=project_id)
    return reconcile_review_pulls(project, pulls)


class ReviewQueueTests(TestCase):
    def setUp(self):
        self.project = review_project()
        self.runner = RunnerIdentity.objects.create(name="runner")

    def scan(self, *pulls):
        return reconcile(self.project.pk, *pulls)

    def item(self, number=1):
        return QueueItem.objects.get(project=self.project, pull_number=number)

    def seed_run(
        self, item, revision, *, active=False, result=QueueItem.Status.SUCCEEDED
    ):
        token = uuid4()
        now = timezone.now()
        QueueItem.objects.filter(pk=item.pk).update(
            status=QueueItem.Status.RUNNING if active else result,
            claim_token=token,
            source_snapshot=revision,
            started_at=now,
            finished_at=None if active else now,
        )
        return Run.objects.create(
            runner=self.runner,
            item=item,
            state=Run.State.ACTIVE if active else Run.State.COMPLETED,
            active_slot=1 if active else None,
            claim_digest=token_digest(str(token)),
            configuration_snapshot={"review": revision},
            source_snapshot=revision,
            native_outcome=(
                "" if active else "reviewed" if result == "succeeded" else "failed"
            ),
            result_status="" if active else result,
            finished_at=None if active else now,
        )

    def test_three_pushes_coalesce_in_one_pending_fork_review(self):
        self.assertEqual(self.scan(pull()), 1)
        item_id = self.item().pk
        for head in ("c", "d", "e"):
            with self.subTest(head=head):
                revision = pull(head_sha=head * 40)
                self.assertEqual(
                    self.scan(
                        {
                            **revision,
                            "body": "remote text",
                            "html_url": "untrusted",
                            "comments": ["discard"],
                        }
                    ),
                    0,
                )
                item = self.item()
                self.assertEqual(item.pk, item_id)
                self.assertEqual(item.title, "Review PR #1")
                self.assertEqual(item.instructions, "")
                self.assertEqual(item.source_metadata, revision)
                self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertEqual(
            QueueItem.objects.filter(source=QueueItem.Source.PULL).count(), 1
        )

    def test_draft_and_closed_pulls_leave_the_queue_and_can_reopen(self):
        self.assertEqual(self.scan(pull(draft=True)), 0)
        self.assertFalse(QueueItem.objects.filter(project=self.project).exists())
        self.assertEqual(self.scan(pull()), 1)
        item_id = self.item().pk
        for unavailable in ([pull(draft=True)], []):
            self.assertEqual(self.scan(*unavailable), 0)
            self.assertEqual(self.item().status, QueueItem.Status.CLOSED)
            self.assertEqual(self.item().selection_error, REVIEW_WITHDRAWN)
            self.assertEqual(self.scan(pull()), 0)
            self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
            self.assertEqual(self.item().pk, item_id)

    def test_soft_deleted_and_manually_closed_reviews_stay_held(self):
        self.scan(pull(), pull(2))
        deleted = self.item()
        delete_queue_item(deleted)
        QueueItem.objects.filter(pk=self.item(2).pk).update(
            status=QueueItem.Status.CLOSED
        )
        self.scan()
        self.assertEqual(
            self.scan(pull(head_sha="c" * 40), pull(2, head_sha="c" * 40)), 0
        )
        self.assertEqual(QueueItem.objects.count(), 1)
        retained = QueueItem.all_objects.get(pk=deleted.pk)
        self.assertIsNotNone(retained.deleted_at)
        self.assertEqual(retained.source_metadata, pull())
        self.assertEqual(self.item(2).status, QueueItem.Status.CLOSED)
        self.assertEqual(self.item(2).selection_error, "")

    def test_reviewed_head_survives_retention_base_changes_and_force_push_back(self):
        self.scan(pull())
        run = self.seed_run(self.item(), pull())
        Run.objects.filter(pk=run.pk).update(source_snapshot={"purged": True})
        QueueItem.objects.filter(pk=self.item().pk).update(
            source_snapshot={"purged": True}
        )

        self.scan(pull(base_sha="c" * 40))
        self.assertEqual(self.item().status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(self.item().source_metadata["base_sha"], "c" * 40)
        self.scan(pull(base_sha="c" * 40, draft=True))
        self.assertEqual(self.item().status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(self.item().selection_error, REVIEW_WITHDRAWN)
        self.scan(pull(base_sha="c" * 40, head_sha="d" * 40))
        self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
        self.scan(pull(base_sha="c" * 40))
        self.assertEqual(self.item().status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(self.item().selection_error, "")

    def test_other_pull_receipt_cannot_mark_current_head_reviewed(self):
        self.scan(pull(), pull(2))
        self.seed_run(self.item(), pull(2))
        self.scan(pull(), pull(2))
        self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
        self.assertEqual(self.item(2).status, QueueItem.Status.QUEUED)

    def test_force_push_back_to_a_reviewed_head_clears_the_other_attempt(self):
        self.scan(pull())
        reviewed = self.seed_run(self.item(), pull())
        for head, outcome in (
            ("c", QueueItem.Status.FAILED),
            ("d", QueueItem.Status.SUCCEEDED),
        ):
            with self.subTest(outcome=outcome):
                revision = pull(head_sha=head * 40)
                self.scan(revision)
                attempted = self.seed_run(self.item(), revision, result=outcome)
                QueueItem.objects.filter(pk=attempted.item_id).update(
                    execution_ref="other-attempt", error_summary="Other attempt details"
                )

                self.scan(pull())
                item = self.item()
                self.assertEqual(item.status, QueueItem.Status.SUCCEEDED)
                self.assertEqual(item.finished_at, reviewed.finished_at)
                self.assertEqual(item.source_metadata, pull())
                self.assertEqual(item.source_snapshot, {})
                self.assertIsNone(item.claim_token)
                self.assertIsNone(item.started_at)
                self.assertEqual(item.execution_ref, "")
                self.assertEqual(item.error_summary, "")
                attempted.refresh_from_db()
                self.assertEqual(attempted.result_status, outcome)
                self.assertEqual(attempted.source_snapshot, revision)

    def test_failed_attempt_stays_terminal_only_for_its_exact_revision(self):
        self.scan(pull())
        self.seed_run(self.item(), pull(), result=QueueItem.Status.FAILED)
        self.scan(pull())
        self.assertEqual(self.item().status, QueueItem.Status.FAILED)
        self.scan(pull(base_sha="c" * 40))
        self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
        self.scan()
        self.assertEqual(self.item().selection_error, REVIEW_WITHDRAWN)
        self.scan(pull(base_sha="c" * 40))
        self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
        self.scan(pull(head_sha="d" * 40))
        item = self.item()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertEqual(item.source_snapshot, {})
        self.assertIsNone(item.claim_token)
        self.scan(pull())
        self.assertEqual(self.item().status, QueueItem.Status.FAILED)

    def test_active_revision_stays_pinned_through_pushes_and_confirmed_termination(
        self,
    ):
        revision = pull()
        self.scan(revision)
        run = self.seed_run(self.item(), revision, active=True)
        first = self.item()
        self.scan(revision)
        run.refresh_from_db()
        self.assertIsNone(run.cancellation_requested_at)

        self.scan(pull(base_sha="c" * 40))
        run.refresh_from_db()
        requested_at = run.cancellation_requested_at
        self.assertIsNotNone(requested_at)
        newest = pull(base_sha="c" * 40, head_sha="e" * 40)
        self.scan(pull(base_sha="c" * 40, head_sha="d" * 40))
        self.scan(newest)
        run.refresh_from_db()
        item = self.item()
        self.assertEqual(run.cancellation_requested_at, requested_at)
        self.assertEqual(run.source_snapshot, revision)
        self.assertEqual(run.configuration_snapshot, {"review": revision})
        self.assertEqual(item.status, QueueItem.Status.RUNNING)
        self.assertEqual(item.claim_token, first.claim_token)
        self.assertEqual(item.started_at, first.started_at)
        self.assertEqual(item.source_snapshot, revision)
        self.assertEqual(item.source_metadata, newest)

        now = timezone.now()
        Run.objects.filter(pk=run.pk).update(
            state=Run.State.COMPLETED,
            active_slot=None,
            result_status=QueueItem.Status.FAILED,
            native_outcome="canceled",
            cancellation_confirmed_at=now,
            finished_at=now,
        )
        QueueItem.objects.filter(pk=item.pk).update(status=QueueItem.Status.FAILED)
        self.scan(newest)
        self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
        self.assertEqual(self.item().source_metadata, newest)
        self.assertIsNone(self.item().claim_token)

    def test_closing_an_active_pull_requests_cancellation(self):
        self.scan(pull())
        run = self.seed_run(self.item(), pull(), active=True)
        self.scan()
        run.refresh_from_db()
        self.assertIsNotNone(run.cancellation_requested_at)
        self.assertEqual(run.cancellation_reason, REVIEW_WITHDRAWN)
        self.assertEqual(self.item().status, QueueItem.Status.RUNNING)
        self.assertEqual(self.item().source_snapshot, pull())

    def test_owned_publications_from_retained_projects_are_excluded_by_identity(self):
        self.scan(pull())
        other = review_project(name="Earlier registration")
        for number, kind, repository_id in (
            (1, "native_delivery", 99),
            (2, "verified_delivery", 99),
            (3, "native_delivery", 100),
        ):
            delivered = enqueue_item(project=other, title=f"Delivered {number}")
            run = Run.objects.create(
                runner=self.runner,
                item=delivered,
                state=Run.State.COMPLETED,
                configuration_snapshot={"execution_kind": "native"},
            )
            pr = {"number": number}
            publication = (
                {"pull_request": pr}
                if kind == "native_delivery"
                else {
                    "execution_kind": "native",
                    "delivery": {"mode": "pull_request", "pull_request": pr},
                }
            )
            run.evidence.create(
                operation_id=uuid4(),
                kind=kind,
                payload={"workspace": {"repository_id": repository_id}, **publication},
            )
            delete_queue_item(delivered)
        Project.objects.filter(pk=other.pk).update(deleted_at=timezone.now())

        self.assertEqual(
            self.scan(pull(), pull(2), pull(3, head_ref="viberr/issue-3")), 1
        )
        self.assertEqual(self.item().status, QueueItem.Status.CLOSED)
        self.assertFalse(QueueItem.objects.filter(pull_number=2).exists())
        self.assertEqual(self.item(3).status, QueueItem.Status.QUEUED)

    def test_wrong_repository_or_owner_and_duplicate_scan_leave_queue_intact(self):
        self.scan(pull())
        for malformed in (
            [pull(2, repository_id=100)],
            [pull(2, repository_owner_id=43)],
            [pull(2), pull(2)],
        ):
            with self.assertRaises(ValidationError):
                self.scan(*malformed)
            self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
        self.assertEqual(QueueItem.objects.count(), 1)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_coding_claims_skip_reviews_even_with_approved_source_access(self):
        approve_test_project(
            self.project, provision_test_profile(self.runner, writer=False)
        )
        self.scan(pull())
        item = self.item()
        item.source = QueueItem.Source.MANUAL
        self.assertIsNone(claim_item(item))
        self.assertIsNone(claim_item(item, native=True))
        self.assertIsNone(claim_item(item, native=True, manual_only=True))
        self.assertIsNone(claim_next())
        self.assertIsNone(claim_next(source=QueueItem.Source.PULL))
        self.assertIsNone(claim_next(source=QueueItem.Source.MANUAL))
        revision = claim_hints(self.runner, item_id=item.pk)["configuration_revision"]
        legacy_run_id = uuid4()
        with self.assertRaisesMessage(
            ValidationError, "Select an exact item and profile"
        ):
            claim_run(
                runner=self.runner,
                run_id=legacy_run_id,
                configuration_revision=revision,
                project_ids=[self.project.pk],
            )
        self.assertFalse(Run.objects.filter(pk=legacy_run_id).exists())
        self.assertEqual(source_wait_reason(self.item()), "")

        manual = enqueue_item(project=self.project, title="Independent manual task")
        self.assertEqual(list(claimable_items(native=True)), [])
        self.assertEqual(claim_next(), manual)
        self.assertEqual(self.item().status, QueueItem.Status.QUEUED)
        review = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.assertEqual(review.item_id, item.pk)

    def test_issue_claims_wait_for_issue_reconciliation_after_sync_failure(self):
        self.project.fix_issues = True
        self.project.base_branch = "main"
        self.project.save(update_fields=["fix_issues", "base_branch"])
        import_issue(project=self.project, **source_issue())
        issue = assess_issue(
            QueueItem.objects.get(project=self.project, issue_number=1)
        )

        Project.objects.filter(pk=self.project.pk).update(
            sync_error="GitHub source is unavailable.", sync_review_failed=True
        )
        self.assertEqual(
            source_wait_reason(issue), "Waiting for successful GitHub reconciliation."
        )
        self.assertIsNone(claim_item(issue))
        Project.objects.filter(pk=self.project.pk).update(sync_error="")
        self.assertEqual(claim_item(issue).pk, issue.pk)

    def test_coding_refresh_finish_retry_and_followup_cannot_change_review(self):
        self.scan(pull())
        item = self.item()
        token = uuid4()
        review = QueueItem.objects.filter(pk=item.pk)
        review.update(status=QueueItem.Status.RUNNING, claim_token=token)
        self.assertEqual(
            finish_item(item_id=item.pk, claim_token=token, status="succeeded"), 0
        )
        with self.assertRaisesMessage(ValidationError, REVIEW_WAIT_REASON):
            refresh_issue_for_launch(item_id=item.pk, claim_token=token, token="unused")

        run = self.seed_run(item, pull(), active=True)
        item.refresh_from_db()
        with self.assertRaisesMessage(RunConflict, "unavailable through coding claims"):
            claim_run(runner=self.runner, run_id=run.pk)
        self.assertEqual(recover_claim(runner=self.runner, run_id=run.pk).pk, run.pk)
        self.assertEqual(
            finish_item(
                item_id=item.pk,
                claim_token=item.claim_token,
                status="failed",
                runner_run=run,
            ),
            0,
        )
        self.assertEqual(requeue_items(review, expected_run_id=run.pk), 0)
        self.assertEqual(reset_retry_item(item), 0)
        run.refresh_from_db()
        self.assertEqual(run.state, Run.State.ACTIVE)
        self.assertIsNone(run.cancellation_requested_at)

        Run.objects.filter(pk=run.pk).update(
            state=Run.State.COMPLETED, active_slot=None
        )
        review.update(status=QueueItem.Status.FAILED)
        run.refresh_from_db()
        sync_followup(run, {"run_id": str(run.pk)})
        self.assertEqual(self.item().status, QueueItem.Status.FAILED)
        self.assertEqual(self.item().followup, {})

    def test_admin_cannot_edit_review_as_coding_work_and_soft_deletes_it(self):
        self.scan(pull())
        item = self.item()
        user = get_user_model().objects.create_superuser(
            "operator", password="test-password"
        )
        self.client.force_login(user)
        change_url = reverse("admin:work_queue_queueitem_change", args=[item.pk])
        self.assertContains(self.client.get(change_url), "Review PR #1")

        Project.objects.filter(pk=self.project.pk).update(
            github_owner_id=77, github_authority_version=5
        )
        current_revision = pull(repository_owner_id=77, head_sha="c" * 40)
        self.scan(current_revision)
        response = self.client.post(
            change_url,
            {
                "source": "manual",
                "title": "Changed",
                "instructions": "Task",
                "priority": "high",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.github_repository_id, 99)
        self.assertEqual(item.project.github_authority_version, 5)
        self.assertEqual(item.project.github_owner_id, 77)
        self.assertEqual(item.source_metadata, current_revision)
        self.assertEqual(item.source, QueueItem.Source.PULL)
        self.assertEqual(item.instructions, "")
        self.assertEqual(item.title, "Review PR #1")
        self.assertEqual(item.priority, QueueItem.Priority.NORMAL)

        response = self.client.post(
            reverse("admin:work_queue_queueitem_changelist"),
            {
                "action": "delete_selected",
                "index": "0",
                "post": "yes",
                "_selected_action": [str(item.pk)],
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(QueueItem.all_objects.get(pk=item.pk).deleted_at)
        self.assertEqual(self.scan(current_revision), 0)

    def test_schema_distinguishes_issue_and_pull_and_protects_retained_identity(self):
        import_issue(
            project=self.project, number=1, title="Issue", body="", state="open"
        )
        self.assertEqual(self.scan(pull()), 1)
        self.assertEqual(QueueItem.objects.filter(project=self.project).count(), 2)
        item = self.item()
        delete_queue_item(item)
        with self.assertRaises(IntegrityError), transaction.atomic():
            QueueItem.objects.create(
                project=self.project,
                title="Duplicate",
                source=QueueItem.Source.PULL,
                github_repository_id=99,
                pull_number=1,
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            QueueItem.objects.create(
                project=self.project,
                title="Without identity",
                source=QueueItem.Source.PULL,
            )


class ReviewQueueConcurrencyTests(TransactionTestCase):
    def test_overlapping_reconciliation_creates_one_review(self):
        project_id = review_project().pk
        barrier = Barrier(2)

        def sync():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                barrier.wait(timeout=5)
                return reconcile(project_id, pull())
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(sync) for _ in range(2)]
            self.assertCountEqual(
                [future.result(timeout=10) for future in futures], [1, 0]
            )
        self.assertEqual(
            QueueItem.objects.filter(project_id=project_id, pull_number=1).count(), 1
        )
