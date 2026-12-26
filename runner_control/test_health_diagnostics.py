from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY

from .health_presentation import REPORT_LIMIT, runner_reports
from .models import RunnerHealth, RunnerIdentity
from .plan_presentation import WorkspaceRedaction


class HealthDiagnosticsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.runner = RunnerIdentity.objects.create(
            name="Health runner", token_digest="h" * 64
        )

    def local_report(self, **overrides):
        current = int(timezone.now().timestamp())
        return {
            "connection_records": 50,
            "connection_limit": 1000,
            "connection_unresolved": 0,
            "connection_removed": 3,
            "connection_checked_at": current,
            "connection_last_cleanup_at": current,
            "worker_qualification": "qualified",
            "worker_qualification_checked_at": current,
            **overrides,
        }

    def test_both_views_keep_healthy_stale_and_unknown_distinct(self):
        entry = RunnerHealth.objects.create(runner=self.runner)
        stale = int((timezone.now() - timedelta(hours=1)).timestamp())
        for report, expected in (
            ({}, ("Unknown", "No removal reported")),
            (self.local_report(), ("Available", "Clear", "Qualified", "3 removed")),
            (
                self.local_report(connection_records=900),
                ("Near capacity", "Check retention acknowledgements"),
            ),
            (
                self.local_report(connection_records=1000),
                ("Full", "1000 of 1000 records used", "Clear"),
            ),
            (
                self.local_report(
                    connection_recovery_reason="Verify the original login return.",
                    connection_unresolved=1,
                ),
                ("Recovering", "Blocked", "Verify the original login return."),
            ),
            (self.local_report(), ("Available", "Clear")),
            (
                self.local_report(
                    connection_checked_at=stale,
                    worker_qualification_checked_at=stale,
                    worker_qualification="unqualified",
                ),
                ("Stale", "Observed"),
            ),
            (
                self.local_report(worker_qualification="unqualified"),
                ("Qualification required",),
            ),
            (
                self.local_report(worker_qualification="unavailable"),
                ("Worker unavailable",),
            ),
        ):
            entry.report = report
            entry.save()
            for name in ("runner_system", "runner_activity"):
                with self.subTest(view=name, expected=expected):
                    response = self.client.get(reverse(name))
                    for text in expected:
                        if name == "runner_activity" and text in (
                            "No removal reported",
                            "3 removed",
                        ):
                            continue
                        self.assertContains(response, text)
                    self.assertEqual(response["Cache-Control"], "no-store")
                    self.assertContains(
                        response, "docker-operations.md#troubleshooting"
                    )

    def test_scheduler_progress_is_read_once_and_probe_never_reads_diagnostics(self):
        now = timezone.now().timestamp()
        with patch(
            "runner_control.health_presentation.read_scheduler_progress",
            return_value={
                "imports": {"status": "idle", "observed_at": now, "completed_at": now},
                "publications": {
                    "status": "stale",
                    "observed_at": now - 200,
                    "progress_at": now - 200,
                },
                "login_cleanup": {"status": "retrying", "observed_at": now},
            },
        ) as progress:
            with self.assertNumQueries(1):
                response = self.client.get(reverse("health"))
            self.assertEqual(response.json(), {"status": "ok"})
            progress.assert_not_called()
            for name in ("runner_system", "runner_activity"):
                progress.reset_mock()
                response = self.client.get(reverse(name))
                progress.assert_called_once_with()
                for text in (
                    "Idle",
                    "Stale",
                    "Retrying",
                    "Last completed",
                    "Last progress",
                ):
                    self.assertContains(response, text)

    def test_report_scan_caps_records_and_does_not_query_per_runner(self):
        RunnerHealth.objects.create(runner=self.runner, report=self.local_report())
        with CaptureQueriesContext(connection) as single:
            runner_reports(timezone.now(), [], WorkspaceRedaction())
        for number in range(REPORT_LIMIT + 2):
            runner = RunnerIdentity.objects.create(
                name=f"Runner {number}", token_digest=f"{number:064x}"
            )
            RunnerHealth.objects.create(runner=runner, report=self.local_report())
        with self.assertNumQueries(len(single)):
            reports, truncated = runner_reports(
                timezone.now(), [], WorkspaceRedaction()
            )
        self.assertEqual(len(reports), REPORT_LIMIT)
        self.assertTrue(truncated)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_connection_recovery_report_redacts_saved_credentials(self):
        credential = Credential(
            name="Diagnostics credential", provider="github", kind="token"
        )
        credential.set_secret("test-health-diagnostics-secret")
        credential.save()
        RunnerHealth.objects.create(
            runner=self.runner,
            report=self.local_report(
                connection_recovery_reason="Check test-health-diagnostics-secret"
            ),
        )
        for name in ("runner_system", "runner_activity"):
            response = self.client.get(reverse(name))
            self.assertContains(response, "Check [redacted]")
            self.assertNotContains(response, "test-health-diagnostics-secret")

    def test_reports_render_bounded_known_fields_without_opening_provider_connections(
        self,
    ):
        RunnerHealth.objects.create(
            runner=self.runner,
            report=self.local_report(
                connection_recovery_reason="<script>alert(1)</script>",
                secret_detail="do-not-render-unrecognized-content",
            ),
        )
        with patch(
            "urllib.request.OpenerDirector.open",
            side_effect=AssertionError("Unexpected network access"),
        ):
            for name in ("runner_system", "runner_activity"):
                response = self.client.get(reverse(name))
                self.assertContains(response, "&lt;script&gt;")
                self.assertNotContains(response, "do-not-render-unrecognized-content")
