from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone as fixed_timezone
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode, ValidationChecks
from runner_control.auth import token_digest
from runner_control.models import Run, RunnerIdentity
from runner_control.services import RunConflict, claim_run
from runner_control.test_support import (
    claim_hints,
    approve_test_project,
    provision_controller,
    provision_test_profile,
)
from viberr_runner.policy import ExecutionPolicy

from .github import GitHubAPIError, fetch_analysis_revision
from .models import QueueItem
from .services import (
    analysis_wait_reason,
    claim_item,
    claim_next,
    claimable_items,
    delete_queue_item,
    enqueue_item,
    finish_analysis_item,
    finish_item,
    reconcile_analysis,
    requeue_items,
    reset_retry_item,
    verify_source_claim,
)
from .tasks import import_auto_issues
from .test_auto_import import issue
from .test_review_sync import raw_pull
from .test_selection import source_repository

NOW = datetime(2026, 12, 17, 23, 30, tzinfo=UTC)
TOMORROW = NOW + timedelta(hours=1)


def revision(now=NOW, **changes):
    return {
        "repository_id": 99,
        "owner_id": 42,
        "branch": "main",
        "sha": "a" * 40,
        "day": now.date().isoformat(),
        **changes,
    }


def analysis_project(**changes):
    return Project.objects.create(
        name="Example",
        repository_url="https://github.com/example/repo",
        monitored=True,
        analyze_project=True,
        validation_profile=ValidationChecks.STDLIB,
        **changes,
    )


class AnalysisBranchTests(SimpleTestCase):
    @patch("work_queue.github.github_read")
    def test_uses_verified_repository_id_exact_branch_and_utc_day(self, read):
        branch = "release/stable"
        read.return_value = (
            {
                "name": branch,
                "commit": {"sha": "a" * 40},
                "url": "https://untrusted.example",
            },
            {},
        )
        local_time = TOMORROW.astimezone(fixed_timezone(timedelta(hours=-8)))
        self.assertEqual(
            fetch_analysis_revision(
                source_repository(default_branch=branch),
                "",
                token="test-token",
                now=local_time,
            ),
            revision(TOMORROW, branch=branch),
        )
        read.assert_called_once_with(
            "/repositories/99/branches/release%2Fstable", "test-token"
        )

    @patch("work_queue.github.github_read")
    def test_rejects_mismatched_or_malformed_branch_response(self, read):
        for payload in (
            None,
            {"name": "main", "commit": {"sha": "b" * 40}},
            {"name": "stable", "commit": {"sha": "not-a-commit"}},
        ):
            with self.subTest(payload=payload), self.assertRaises(GitHubAPIError):
                read.return_value = (payload, {})
                fetch_analysis_revision(
                    source_repository(), "stable", token="test-token"
                )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class AnalysisDiscoveryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = analysis_project()
        selected = Credential(name="GitHub import", provider="github", kind="token")
        selected.set_secret("import-token")
        selected.save()
        APISettings.objects.create(github_credential=selected)

    @patch("work_queue.tasks.repository_metadata", return_value=source_repository())
    @patch("work_queue.github.github_read")
    def test_only_scheduled_supported_opt_in_discovers_analysis(self, read, metadata):
        Project.objects.filter(pk=self.project.pk).update(
            validation_profile=ValidationChecks.UNSUPPORTED
        )
        with patch("work_queue.tasks.timezone.now", return_value=NOW):
            self.assertEqual(import_auto_issues(scheduled=True)["projects"], 0)
            Project.objects.filter(pk=self.project.pk).update(
                validation_profile=ValidationChecks.STDLIB
            )
            self.assertEqual(import_auto_issues()["projects"], 0)
        metadata.assert_not_called()

        read.return_value = ({"name": "main", "commit": {"sha": "a" * 40}}, {})
        with patch(
            "work_queue.tasks.timezone.now", return_value=NOW + timedelta(days=1)
        ):
            summary = import_auto_issues(scheduled=True)
        self.assertEqual(summary["created"], 1)
        metadata.assert_called_once_with(
            self.project.repository_url, "import-token", None
        )
        read.assert_called_once_with("/repositories/99/branches/main", "import-token")
        item = QueueItem.objects.get(project=self.project)
        self.assertEqual(item.source, QueueItem.Source.ANALYSIS)
        self.assertEqual(item.priority, QueueItem.Priority.LOW)
        self.assertEqual(item.source_metadata, revision(NOW + timedelta(days=1)))

    @patch("work_queue.tasks.repository_metadata", return_value=source_repository())
    @patch("work_queue.github.github_read")
    def test_scan_error_and_backoff_leave_issue_and_pr_reconciliation_available(
        self, read, _metadata
    ):
        self.project.fix_issues = self.project.review_prs = True
        self.project.backfill_issues = True
        self.project.save(update_fields=["fix_issues", "review_prs", "backfill_issues"])

        def get(path, token, *args):
            self.assertEqual(token, "import-token")
            if "/issues?" in path:
                return [issue()], {}
            if "/pulls?" in path:
                return [raw_pull()], {}
            raise GitHubAPIError(
                "private response", NOW + timedelta(days=1), rate_limited=True
            )

        read.side_effect = get
        with patch("work_queue.tasks.timezone.now", return_value=NOW):
            self.assertEqual(import_auto_issues(scheduled=True)["failed"], 1)
        self.project.refresh_from_db()
        self.assertTrue(self.project.sync_analysis_failed)
        self.assertEqual(self.project.sync_analysis_not_before, NOW + timedelta(days=1))
        self.assertIsNone(self.project.sync_not_before)
        self.assertFalse(self.project.sync_review_failed)
        self.assertEqual(self.project.sync_error, "")
        self.assertCountEqual(
            QueueItem.objects.values_list("source", flat=True), ["github", "pr"]
        )

        read.reset_mock()
        with patch("work_queue.tasks.timezone.now", return_value=TOMORROW):
            self.assertEqual(import_auto_issues(scheduled=True)["projects"], 1)
        self.assertEqual(read.call_count, 2)

    @patch("work_queue.tasks.repository_metadata", return_value=source_repository())
    @patch("work_queue.github.github_read")
    def test_branch_edit_while_fetching_discards_the_observation(self, read, _metadata):
        def change_branch(path, token):
            self.project.base_branch = "stable"
            self.project.save(update_fields=["base_branch"])
            return {"name": "main", "commit": {"sha": "a" * 40}}, {}

        read.side_effect = change_branch
        self.assertEqual(import_auto_issues(scheduled=True)["created"], 0)
        self.assertFalse(QueueItem.objects.exists())
        self.project.refresh_from_db()
        self.assertTrue(self.project.sync_analysis_failed)
        self.assertEqual(self.project.base_branch, "stable")


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class AnalysisQueueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = analysis_project(
            github_repository_id=99, github_owner_id=42, github_default_branch="main"
        )
        cls.runner = RunnerIdentity.objects.create(
            name="analysis-runner", token_digest=token_digest("runner-token")
        )
        approve_test_project(
            cls.project, provision_test_profile(cls.runner, writer=False)
        )

    def setUp(self):
        clock = patch("work_queue.services.timezone.now", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.assertEqual(reconcile_analysis(self.project, revision()), 1)
        self.item = QueueItem.objects.get(
            project=self.project, source=QueueItem.Source.ANALYSIS
        )

    def start(self):
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.assertEqual(run.state, Run.State.ACTIVE)
        self.assertEqual(run.item_id, self.item.pk)
        self.item = run.item
        return run

    @override_settings(VIBERR_API_TOKEN="manual-token")
    def test_explicit_analysis_selector_and_claim_api(self):
        self.project.documentation_urls = ["https://docs.example.com/manual-token"]
        self.project.save(update_fields=["documentation_urls"])
        manual = enqueue_item(project=self.project, title="Explicit manual task")
        self.assertEqual(list(claimable_items(native=True)), [])
        self.assertEqual(
            list(claimable_items(native=True, project_ids=[self.project.pk])), []
        )
        self.assertEqual(
            list(
                claimable_items(
                    native=True,
                    manual_only=True,
                    project_ids=[],
                    analysis_project_ids=[self.project.pk],
                )
            ),
            [self.item],
        )
        self.assertEqual(
            list(claimable_items(analysis_project_ids=[self.project.pk])), [manual]
        )
        self.assertIsNone(claim_item(self.item, native=True))
        self.assertIsNone(claim_item(self.item, analysis=True))
        self.assertIsNone(claim_item(manual, native=True, manual_only=True))
        self.assertIsNone(claim_next(source=QueueItem.Source.ANALYSIS))
        response = self.client.post(
            reverse("api_claim"),
            {},
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer manual-token",
        )
        self.assertEqual(response.status_code, 410)
        provision_controller(self)
        hints = claim_hints(self.runner, manual_only=True, item_id=self.item.pk)
        rejected_id = uuid4()
        response = self.client.post(
            reverse("runner_claim"),
            {
                "run_id": str(rejected_id),
                **hints,
                "item_id": manual.pk,
            },
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer runner-token",
        )
        self.assertContains(
            response, "not eligible for the selected work", status_code=409
        )
        self.assertFalse(Run.objects.filter(pk=rejected_id).exists())
        run = self.start()
        self.assertNotIn("documentation_urls", run.configuration_snapshot)
        manual.refresh_from_db()
        self.assertEqual(manual.status, QueueItem.Status.QUEUED)

    def test_generic_finish_retry_and_source_refresh_cannot_mutate_scan(self):
        run = self.start()
        self.assertEqual(
            finish_item(
                item_id=self.item.pk, claim_token=self.item.claim_token, status="failed"
            ),
            0,
        )
        with self.assertRaisesMessage(ValidationError, "private project analysis"):
            verify_source_claim(self.item, self.item.claim_token)
        self.assertEqual(reset_retry_item(self.item), 0)
        items = QueueItem.objects.filter(pk=self.item.pk)
        self.assertEqual(requeue_items(items), 0)
        with self.assertRaisesMessage(RunConflict, "only run on its schedule"):
            requeue_items(items, expected_run_id=run.pk)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.RUNNING)

    def test_coalesces_commits_and_pauses_after_one_claim_per_utc_day(self):
        newest = revision(sha="b" * 40)
        self.assertEqual(reconcile_analysis(self.project, newest), 0)
        run = self.start()
        self.assertEqual(self.item.source_snapshot, newest)
        self.assertEqual(self.item.branch_name, "")
        self.assertEqual(self.item.analysis_last_claim_day, NOW.date())
        newest = revision(sha="c" * 40)
        reconcile_analysis(self.project, newest)
        run.refresh_from_db()
        self.assertIsNotNone(run.cancellation_requested_at)
        self.item.refresh_from_db()
        self.assertEqual(self.item.source_snapshot["sha"], "b" * 40)
        self.assertEqual(self.item.source_metadata, newest)
        Run.objects.filter(pk=run.pk).update(
            state=Run.State.COMPLETED,
            active_slot=None,
            result_status="failed",
            native_outcome="canceled",
            finished_at=NOW,
        )
        run.refresh_from_db()
        self.assertFalse(
            finish_analysis_item(
                item_id=self.item.pk,
                claim_token=uuid4(),
                status="failed",
                runner_run=run,
            )
        )
        self.assertTrue(
            finish_analysis_item(
                item_id=self.item.pk,
                claim_token=self.item.claim_token,
                status="failed",
                runner_run=run,
            )
        )

        reconcile_analysis(self.project, newest)
        self.assertIsNone(claim_item(self.item, native=True, analysis=True))
        self.clock.return_value = TOMORROW
        reconcile_analysis(self.project, revision(TOMORROW, sha="c" * 40))
        claimed = claim_item(self.item, native=True, analysis=True)
        self.assertEqual(claimed.source_snapshot, revision(TOMORROW, sha="c" * 40))
        self.assertNotEqual(claimed.claim_token, self.item.claim_token)

    def test_rollover_keeps_a_pinned_active_revision_until_configuration_changes(self):
        run = self.start()
        self.clock.return_value = TOMORROW
        reconcile_analysis(self.project, revision(TOMORROW))
        self.item.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(self.item.source_metadata, revision())
        self.assertEqual(analysis_wait_reason(self.item), "")
        self.assertIsNone(run.cancellation_requested_at)
        self.project.validation_profile = ValidationChecks.UNSUPPORTED
        self.project.save(update_fields=["validation_profile"])
        run.refresh_from_db()
        self.assertIsNotNone(run.cancellation_requested_at)
        self.assertIn(
            "requires the Python 3.12 unittest checks",
            analysis_wait_reason(QueueItem.objects.get(pk=self.item.pk)),
        )

    def test_analysis_requires_explicit_project_checks_even_with_a_fixed_runner_recipe(
        self,
    ):
        settings = self.runner.configuration.get()
        settings.execution_policy = ExecutionPolicy(
            validation_profile=ValidationChecks.STDLIB
        ).to_data()
        settings.save(update_fields=["execution_policy"])
        for selection in (ValidationChecks.AUTOMATIC, "", ValidationChecks.UNSUPPORTED):
            with self.subTest(selection=selection):
                self.project.validation_profile = selection
                self.project.save(update_fields=["validation_profile"])
                item = QueueItem.objects.get(pk=self.item.pk)
                self.assertIn(
                    "requires the Python 3.12 unittest checks",
                    analysis_wait_reason(item),
                )
                self.assertIsNone(claim_item(item, native=True, analysis=True))
                with self.assertRaisesMessage(
                    ValidationError, "configuration or source changed"
                ):
                    reconcile_analysis(self.project, revision())
        self.assertFalse(Run.objects.filter(item=self.item).exists())

    def test_tombstone_blocks_discovery_on_future_days(self):
        QueueItem.objects.filter(pk=self.item.pk).update(deleted_at=NOW)
        self.clock.return_value = TOMORROW
        self.assertEqual(reconcile_analysis(self.project, revision(TOMORROW)), 0)
        self.assertFalse(QueueItem.objects.filter(project=self.project).exists())
        self.assertEqual(
            QueueItem.all_objects.get(project=self.project).pk, self.item.pk
        )

    def test_scan_cannot_be_removed_through_generic_queue_deletion(self):
        with self.assertRaisesMessage(ValidationError, "Pause monitoring in Projects"):
            delete_queue_item(self.item)
        response = self.client.post(
            reverse("remove_item", args=[self.item.pk]), follow=True
        )
        self.assertRedirects(response, reverse("index"))
        self.assertContains(
            response, "Pause monitoring in Projects to stop scheduled scans."
        )
        confirm = reverse("delete_item", args=[self.item.pk])
        self.assertEqual(self.client.get(confirm).status_code, 404)
        self.assertEqual(self.client.post(confirm).status_code, 404)
        self.item.refresh_from_db()
        self.assertIsNone(self.item.deleted_at)

    def test_admin_cannot_delete_scan_individually_or_in_bulk(self):
        operator = get_user_model().objects.create_superuser(
            "operator", password="test-password"
        )
        self.client.force_login(operator)
        individual = reverse("admin:work_queue_queueitem_delete", args=[self.item.pk])
        self.assertEqual(self.client.post(individual, {"post": "yes"}).status_code, 403)
        manual = enqueue_item(project=self.project, title="Manual work")
        response = self.client.post(
            reverse("admin:work_queue_queueitem_changelist"),
            {
                "action": "delete_selected",
                "index": "0",
                "post": "yes",
                "_selected_action": [str(manual.pk), str(self.item.pk)],
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(QueueItem.objects.filter(pk=manual.pk).exists())
        self.item.refresh_from_db()
        self.assertIsNone(self.item.deleted_at)

    def test_deleting_the_project_still_tombstones_its_scan(self):
        response = self.client.post(reverse("delete_project", args=[self.project.pk]))
        self.assertRedirects(
            response, reverse("project_list"), fetch_redirect_response=False
        )
        self.assertFalse(QueueItem.objects.filter(pk=self.item.pk).exists())
        self.assertIsNotNone(QueueItem.all_objects.get(pk=self.item.pk).deleted_at)

    def test_queue_search_finds_scan_by_its_visible_name(self):
        enqueue_item(project=self.project, title="Explicit manual task")
        response = self.client.get(reverse("index"), {"q": "project analysis"})
        self.assertContains(response, "Project analysis")
        self.assertContains(response, "1 eligible · 2 queued total")
        self.assertEqual(response.context["items"], [self.item])

        self.project.mode = ProjectMode.OBSERVE
        self.project.save(update_fields=["mode"])
        response = self.client.get(reverse("index"), {"q": "project analysis"})
        self.assertContains(response, "0 eligible · 2 queued total")
        self.assertContains(response, "Project is in Observe mode.")

    def test_queued_scan_waits_for_current_utc_day_and_verified_project_identity(self):
        self.clock.return_value = TOMORROW
        self.assertIn("today's scheduled", analysis_wait_reason(self.item))
        self.assertIsNone(claim_item(self.item, native=True, analysis=True))
        with self.assertRaisesMessage(
            ValidationError, "configuration or source changed"
        ):
            reconcile_analysis(self.project, revision(TOMORROW, owner_id=43))
        reconcile_analysis(self.project, revision(TOMORROW))
        self.assertIsNotNone(claim_item(self.item, native=True, analysis=True))


class AnalysisQueueConcurrencyTests(TransactionTestCase):
    @patch("work_queue.services.timezone.now", return_value=NOW)
    def test_simultaneous_discovery_and_claim_leave_a_single_owned_scan(self, _clock):
        project = analysis_project(
            github_repository_id=99, github_owner_id=42, github_default_branch="main"
        )
        start = Barrier(2)
        claim = Barrier(2)

        def discover_then_claim():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                start.wait(timeout=5)
                added = reconcile_analysis(project, revision())
                candidate = QueueItem.objects.get(project=project)
                claim.wait(timeout=5)
                claimed = claim_item(candidate, native=True, analysis=True)
                return added, claimed is not None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(discover_then_claim) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertCountEqual([added for added, _ in results], [0, 1])
        self.assertCountEqual([claimed for _, claimed in results], [False, True])
        item = QueueItem.objects.get(project=project)
        self.assertEqual(item.analysis_last_claim_day, NOW.date())
        self.assertEqual(item.status, QueueItem.Status.RUNNING)
