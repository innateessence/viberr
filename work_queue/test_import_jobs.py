from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks

from .github import GitHubAPIError
from .import_jobs import (
    claim_import,
    enqueue_import,
    finish_import,
    renew_import,
    run_import,
    tick,
)
from .models import ImportJob, QueueItem
from .tasks import import_auto_issues
from .test_analysis_queue import revision
from .test_selection import source_repository


class ImportJobTests(TestCase):
    def test_repeated_manual_requests_share_pending_job(self):
        self.assertEqual(enqueue_import().pk, enqueue_import().pk)

    def test_manual_request_during_execution_is_retained(self):
        enqueue_import()
        active = claim_import()
        queued = enqueue_import()
        self.assertNotEqual(active.pk, queued.pk)

    def test_claim_does_not_take_running_job(self):
        enqueue_import()
        self.assertIsNotNone(claim_import())
        self.assertIsNone(claim_import())

    def test_expired_lease_is_requeued(self):
        enqueue_import()
        old = claim_import()
        ImportJob.objects.filter(pk=old.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
        replacement = claim_import()
        old.refresh_from_db()
        self.assertEqual(old.status, ImportJob.Status.FAILED)
        self.assertNotEqual(old.pk, replacement.pk)

    def test_expired_owner_cannot_report_success(self):
        enqueue_import()
        job = claim_import()
        ImportJob.objects.filter(pk=job.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
        self.assertFalse(finish_import(job, {"created": 1}))

    def test_changed_lease_cannot_be_renewed(self):
        enqueue_import()
        job = claim_import()
        ImportJob.objects.filter(pk=job.pk).update(lease_token=None)
        self.assertFalse(renew_import(job))

    @patch("work_queue.import_jobs.import_auto_issues")
    def test_manual_job_bypasses_scheduled_interval(self, importer):
        importer.return_value = {"projects": 1, "created": 2}
        enqueue_import()
        job = claim_import()
        run_import(job)
        self.assertEqual(importer.call_count, 1)
        self.assertFalse(importer.call_args.kwargs["scheduled"])
        job.refresh_from_db()
        self.assertEqual(job.summary, {"projects": 1, "created": 2})
        self.assertEqual(job.status, ImportJob.Status.SUCCEEDED)

    @patch(
        "work_queue.import_jobs.import_auto_issues", side_effect=RuntimeError("private")
    )
    def test_failure_retries_with_backoff_without_private_error(self, _importer):
        enqueue_import()
        job = claim_import()
        run_import(job)
        job.refresh_from_db()
        self.assertEqual(job.summary, {"error": "Issue import failed."})
        self.assertIsNone(claim_import())
        self.assertEqual(ImportJob.objects.filter(status="queued").count(), 1)


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ImportSchedulerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.credential = Credential(name="Sync access", provider="github", kind="token")
        cls.credential.set_secret("test-sync-token")
        cls.credential.save()
        APISettings.objects.create(github_credential=cls.credential)

    def setUp(self):
        self.now = timezone.now()
        self.clock = self.enterContext(
            patch("work_queue.import_jobs.timezone.now", return_value=self.now)
        )
        self.metadata = self.enterContext(
            patch(
                "work_queue.tasks.repository_metadata", return_value=source_repository()
            )
        )

    def make_project(self, **changes):
        return Project.objects.create(
            name="Example", repository_url="https://github.com/example/repo", **changes
        )

    def test_idle_ticks_create_no_jobs_or_logs(self):
        with self.assertNoLogs("work_queue", level="INFO"):
            tick()
            project = self.make_project(fix_issues=True)
            tick()
            Project.objects.filter(pk=project.pk).update(
                monitored=True, fix_issues=False
            )
            tick()
            Project.objects.filter(pk=project.pk).update(
                analyze_project=True, validation_profile=ValidationChecks.UNSUPPORTED
            )
            tick()
        self.metadata.assert_not_called()
        self.assertFalse(ImportJob.objects.exists())
        self.assertIsNone(APISettings.objects.get().last_auto_sync_at)

    def test_revoked_credential_creates_no_jobs_or_logs(self):
        self.make_project(monitored=True, fix_issues=True)
        self.credential.revoke()
        with self.assertNoLogs("work_queue", level="INFO"):
            tick()
            tick()
        self.metadata.assert_not_called()
        self.assertFalse(ImportJob.objects.exists())

    @override_settings(VIBEARR_CREDENTIAL_KEY="")
    def test_unreadable_credential_leaves_direct_manual_feedback_available(self):
        self.make_project(monitored=True, fix_issues=True)
        with self.assertNoLogs("work_queue", level="INFO"):
            tick()
            tick()
        self.assertFalse(ImportJob.objects.exists())
        job = enqueue_import()
        with self.assertLogs("work_queue.tasks", level="ERROR") as logs:
            tick()
        self.assertIn("unable to decrypt", logs.output[0])
        self.metadata.assert_not_called()
        self.assertTrue(ImportJob.objects.get(pk=job.pk).summary["skipped"])
        self.assertIsNone(APISettings.objects.get().last_auto_sync_at)

    def test_project_lease_and_analysis_cooldown_delay_scan_only_project(self):
        project = self.make_project(
            monitored=True,
            analyze_project=True,
            validation_profile=ValidationChecks.STDLIB,
        )
        retry = self.now + timedelta(hours=1)
        Project.objects.filter(pk=project.pk).update(sync_analysis_not_before=retry)
        with self.assertNoLogs("work_queue", level="INFO"):
            tick()
            Project.objects.filter(pk=project.pk).update(
                sync_lock_until=retry + timedelta(seconds=1)
            )
            self.clock.return_value = retry
            tick()
        self.assertFalse(ImportJob.objects.exists())
        self.metadata.assert_not_called()

        self.clock.return_value = retry + timedelta(seconds=1)
        with patch(
            "work_queue.tasks.fetch_analysis_revision",
            return_value=revision(self.clock.return_value),
        ) as fetch:
            tick()
        self.metadata.assert_called_once()
        fetch.assert_called_once()
        self.assertEqual(
            QueueItem.objects.get(project=project).source, QueueItem.Source.ANALYSIS
        )
        job = ImportJob.objects.get(scheduled=True)
        self.assertEqual(job.status, ImportJob.Status.SUCCEEDED)
        self.assertEqual(job.summary["created"], 1)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_provider_backoff_outlasts_saved_interval(self, fetch):
        project = self.make_project(monitored=True, fix_issues=True)
        saved_interval = 60
        APISettings.objects.update(auto_sync_interval_seconds=saved_interval)
        retry = self.now + timedelta(minutes=30)
        fetch.side_effect = GitHubAPIError(
            "rate limited", retry_at=retry, rate_limited=True
        )
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            tick()
        project.refresh_from_db()
        self.assertEqual(project.sync_not_before, retry)
        self.assertEqual(ImportJob.objects.get().summary["failed"], 1)

        self.clock.return_value = self.now + timedelta(seconds=saved_interval)
        with self.assertNoLogs("work_queue", level="INFO"):
            tick()
        fetch.assert_called_once()
        self.assertEqual(ImportJob.objects.count(), 1)
        self.assertEqual(APISettings.objects.get().last_auto_sync_at, self.now)

        fetch.side_effect = None
        self.clock.return_value = retry
        tick()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(ImportJob.objects.count(), 2)
        self.assertEqual(APISettings.objects.get().last_auto_sync_success_at, retry)

    def test_idle_tick_recovers_expired_scheduled_job(self):
        enqueue_import(scheduled=True)
        expired = claim_import()
        ImportJob.objects.filter(pk=expired.pk).update(lease_until=self.now)
        with self.assertNoLogs("work_queue", level="INFO"):
            tick()
            tick()
        expired.refresh_from_db()
        self.assertEqual(expired.status, ImportJob.Status.FAILED)
        retried = ImportJob.objects.exclude(pk=expired.pk).get()
        self.assertTrue(retried.scheduled)
        self.assertEqual(retried.status, ImportJob.Status.SUCCEEDED)
        self.assertTrue(retried.summary["skipped"])
        self.metadata.assert_not_called()

    def interrupt_scheduled_import(self, project, *, retry_at=None, recover=True):
        enqueue_import(scheduled=True)
        job = claim_import()

        def interrupt(*_):
            project.refresh_from_db()
            raise SystemExit

        with (
            patch("work_queue.tasks.repository_metadata", side_effect=interrupt),
            self.assertRaises(SystemExit),
        ):
            run_import(job)
        job.refresh_from_db()
        self.assertEqual(job.sync_attempt_at, self.now)
        self.assertIsNotNone(project.sync_lock_token)
        self.assertNotEqual(project.sync_lock_token, job.lease_token)
        # A terminated process cannot execute the importer's finally block.
        Project.objects.filter(pk=project.pk).update(
            sync_lock_until=project.sync_lock_until,
            sync_lock_token=project.sync_lock_token,
            sync_not_before=retry_at,
        )
        self.clock.return_value = job.lease_until
        if recover:
            tick()
            self.metadata.assert_not_called()
        return job

    def test_expired_job_cannot_take_a_project_lease_after_its_checkpoint(self):
        project = self.make_project(monitored=True, fix_issues=True)
        enqueue_import(scheduled=True)
        job = claim_import()

        def expire_after_checkpoint():
            self.clock.return_value = job.lease_until

        with self.assertRaisesMessage(RuntimeError, "Issue import ownership expired."):
            import_auto_issues(
                scheduled=True, checkpoint=expire_after_checkpoint, job=job
            )
        self.metadata.assert_not_called()
        project.refresh_from_db()
        self.assertIsNone(project.sync_lock_token)
        self.assertIsNone(project.sync_attempt_at)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_due_sync_after_expiry_without_project_lease_advances_interval(self, fetch):
        project = self.make_project(monitored=True, fix_issues=True)
        APISettings.objects.update(auto_sync_interval_seconds=60)
        enqueue_import(scheduled=True)
        job = claim_import()

        def interrupt():
            raise SystemExit

        with self.assertRaises(SystemExit):
            import_auto_issues(scheduled=True, checkpoint=interrupt, job=job)
        project.refresh_from_db()
        self.assertIsNone(project.sync_lock_until)

        self.clock.return_value = job.lease_until
        tick()
        self.clock.return_value += timedelta(seconds=5)
        tick()
        fetch.assert_called_once()
        self.assertEqual(APISettings.objects.get().last_auto_sync_at, job.lease_until)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_interrupted_import_resumes_when_the_project_lease_expires(self, fetch):
        project = self.make_project(monitored=True, fix_issues=True)
        interrupted = self.interrupt_scheduled_import(project)
        replacement = ImportJob.objects.get(status=ImportJob.Status.QUEUED)
        self.assertEqual(replacement.available_at, project.sync_lock_until)
        manual = enqueue_import()
        tick()
        manual.refresh_from_db()
        self.assertEqual(manual.status, ImportJob.Status.SUCCEEDED)
        self.assertEqual(manual.summary["projects"], 0)
        fetch.assert_not_called()

        self.clock.return_value = project.sync_lock_until
        tick()
        replacement.refresh_from_db()
        interrupted.refresh_from_db()
        self.assertEqual(interrupted.status, ImportJob.Status.FAILED)
        self.assertFalse(renew_import(interrupted))
        self.assertFalse(finish_import(interrupted, {"projects": 0}))
        self.assertEqual(replacement.status, ImportJob.Status.SUCCEEDED)
        self.assertEqual(replacement.summary["projects"], 1)
        fetch.assert_called_once()
        saved = APISettings.objects.get()
        self.assertEqual(saved.last_auto_sync_at, self.now)
        self.assertEqual(saved.last_auto_sync_success_at, self.clock.return_value)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_interrupted_import_waits_for_provider_backoff(self, fetch):
        project = self.make_project(monitored=True, fix_issues=True)
        retry_at = self.now + timedelta(minutes=12)
        self.interrupt_scheduled_import(project, retry_at=retry_at)
        replacement = ImportJob.objects.get(status=ImportJob.Status.QUEUED)
        self.assertEqual(replacement.available_at, retry_at)
        self.clock.return_value = project.sync_lock_until
        tick()
        fetch.assert_not_called()

        self.clock.return_value = retry_at
        tick()
        fetch.assert_called_once()
        self.assertEqual(
            ImportJob.objects.get(pk=replacement.pk).summary["projects"], 1
        )

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_ready_recovery_advances_interval_when_regular_sync_is_due(self, fetch):
        project = self.make_project(monitored=True, fix_issues=True)
        APISettings.objects.update(auto_sync_interval_seconds=60)
        self.interrupt_scheduled_import(project)
        retry = ImportJob.objects.get(status=ImportJob.Status.QUEUED)
        self.clock.return_value = retry.available_at
        tick()
        self.clock.return_value += timedelta(seconds=5)
        tick()
        fetch.assert_called_once()
        retry.refresh_from_db()
        self.assertEqual(retry.sync_attempt_at, retry.available_at)
        self.assertEqual(
            APISettings.objects.get().last_auto_sync_at, retry.available_at
        )

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_scheduled_error_retries_after_one_minute_before_interval(self, fetch):
        self.make_project(monitored=True, fix_issues=True)
        self.metadata.side_effect = RuntimeError("private")
        with self.assertLogs("work_queue.import_jobs", level="WARNING"):
            tick()
        retry = ImportJob.objects.get(status=ImportJob.Status.QUEUED)
        self.assertEqual(retry.sync_attempt_at, self.now)
        self.assertEqual(retry.available_at, self.now + timedelta(seconds=60))

        self.clock.return_value = retry.available_at - timedelta(seconds=1)
        tick()
        fetch.assert_not_called()
        self.metadata.side_effect = None
        self.clock.return_value = retry.available_at
        tick()
        fetch.assert_called_once()
        self.assertEqual(ImportJob.objects.get(pk=retry.pk).summary["projects"], 1)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_fresh_interval_runs_other_projects_before_deferred_recovery(self, fetch):
        project = self.make_project(monitored=True, fix_issues=True)
        APISettings.objects.update(auto_sync_interval_seconds=60)
        interrupted = self.interrupt_scheduled_import(
            project, retry_at=self.now + timedelta(hours=1)
        )
        replacement = ImportJob.objects.get(status=ImportJob.Status.QUEUED)
        other = Project.objects.create(
            name="Other",
            repository_url="https://github.com/example/other",
            monitored=True,
            fix_issues=True,
        )
        self.metadata.return_value = source_repository(
            repository_id=100, repository_url=other.repository_url
        )
        self.clock.return_value = interrupted.lease_until + timedelta(seconds=60)
        tick()
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], other.repository_url)
        replacement.refresh_from_db()
        self.assertEqual(replacement.summary["projects"], 1)
        self.assertEqual(replacement.sync_attempt_at, self.clock.return_value)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_expired_lease_preserves_a_fresh_job_for_already_eligible_project(
        self, fetch
    ):
        interrupted_project = self.make_project(monitored=True, fix_issues=True)
        APISettings.objects.update(auto_sync_interval_seconds=60)
        interrupted = self.interrupt_scheduled_import(
            interrupted_project, recover=False
        )
        other = Project.objects.create(
            name="Other",
            repository_url="https://github.com/example/other",
            monitored=True,
            fix_issues=True,
        )
        self.metadata.return_value = source_repository(
            repository_id=100, repository_url=other.repository_url
        )
        tick()
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], other.repository_url)
        self.assertEqual(
            APISettings.objects.get().last_auto_sync_at, interrupted.lease_until
        )
        self.assertFalse(
            ImportJob.objects.filter(status=ImportJob.Status.QUEUED).exists()
        )

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_replacement_skips_an_attempt_superseded_by_a_newer_sync(self, fetch):
        project = self.make_project(monitored=True, fix_issues=True)
        APISettings.objects.update(auto_sync_interval_seconds=60)
        self.interrupt_scheduled_import(project)
        replacement = ImportJob.objects.get(status=ImportJob.Status.QUEUED)
        self.clock.return_value = project.sync_lock_until
        self.assertEqual(import_auto_issues(scheduled=True)["projects"], 1)

        with self.assertNoLogs("work_queue", level="INFO"):
            tick()
        self.assertTrue(ImportJob.objects.get(pk=replacement.pk).summary["skipped"])
        fetch.assert_called_once()
        saved = APISettings.objects.get()
        self.assertEqual(saved.last_auto_sync_at, self.clock.return_value)
        self.assertEqual(saved.last_auto_sync_success_at, self.clock.return_value)

    def test_idle_scheduler_still_checks_publication_state(self):
        with (
            patch(
                "work_queue.management.commands.run_scheduler.threading"
            ) as threading,
            patch("work_queue.management.commands.run_scheduler.signal"),
            patch("work_queue.management.commands.run_scheduler.Path"),
            patch("work_queue.management.commands.run_scheduler.close_old_connections"),
            patch(
                "runner_control.publication_observations.observe_delivered_publications"
            ) as observe,
            self.assertNoLogs("work_queue", level="INFO"),
        ):
            threading.Event.return_value.is_set.side_effect = [False, True]
            call_command("run_scheduler")
        observe.assert_called_once_with(limit=1)
        self.assertFalse(ImportJob.objects.exists())
