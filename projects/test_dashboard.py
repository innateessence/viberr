from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4, uuid5

from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from runner_control.configuration import shared_configuration
from runner_control.models import (
    Run,
    RunEvidence,
    RunnerGateEvidence,
    RunnerIdentity,
    RunRetention,
)
from runner_control.retention import purge_run
from runner_control.services import (
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
)
from runner_control.settings_models import RunnerSchedule, RunnerSettings
from runner_control.test_findings import completed_review, finding
from runner_control.test_support import (
    approve_test_project,
    provision_test_profile,
    verify_fixture_subscription,
)
from viberr_runner.gates import WAIT_FOR_PROCESSING_CONTROLS
from work_queue.models import ImportJob, QueueItem
from work_queue.test_review_queue import pull

from .models import Project, ValidationChecks

NOW = datetime(2026, 6, 5, 15, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
MICROSECOND = timedelta(microseconds=1)


@override_settings(
    VIBERR_CREDENTIAL_KEY=TEST_KEY, VIBERR_API_TOKEN="dashboard-queue-token"
)
class DashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.runner = RunnerIdentity.objects.create(
            name="dashboard-runner", token_digest="x" * 64
        )

    def setUp(self):
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def project(self, name="Archive tools", **kwargs):
        return Project.objects.create(
            name=name, repository_url="https://github.com/example/archive", **kwargs
        )

    def run_for(
        self,
        project,
        source=QueueItem.Source.MANUAL,
        *,
        outcome="delivered",
        **snapshot,
    ):
        fields = {"title": "Preserve timestamps", "status": QueueItem.Status.SUCCEEDED}
        if source == QueueItem.Source.MANUAL:
            item = QueueItem.objects.create(project=project, source=source, **fields)
        else:
            identity = (
                {"github_repository_id": 314, "pull_number": 19}
                if source == QueueItem.Source.PULL
                else {}
            )
            item, _ = QueueItem.objects.get_or_create(
                project=project, source=source, defaults=fields, **identity
            )
        return Run.objects.create(
            runner=self.runner,
            item=item,
            state=Run.State.COMPLETED,
            result_status=QueueItem.Status.SUCCEEDED,
            native_outcome=outcome,
            finished_at=NOW,
            configuration_snapshot={
                "execution_kind": "native",
                "repository_url": project.repository_url,
                **snapshot,
            },
        )

    def evidence(self, run, kind, at, payload, *, protected=False):
        row = RunEvidence.objects.create(
            run=run,
            kind=kind,
            payload=payload,
            operation_id=uuid5(run.pk, kind) if protected else uuid4(),
        )
        RunEvidence.objects.filter(pk=row.pk).update(created_at=at)
        return row

    def pull(self, project, number, at, *, repository=314, **snapshot):
        run = self.run_for(project, **snapshot)
        payload = {
            "workspace": {"repository_id": repository, "repository": "example/archive"},
            "pull_request": {
                "repository_id": repository,
                "number": number,
                "url": f"https://github.com/example/archive/pull/{number}",
            },
        }
        self.evidence(run, "native_delivery", at, payload)
        self.evidence(
            run,
            "verified_delivery",
            NOW,
            {
                "workspace": payload["workspace"],
                "delivery": {
                    "mode": "pull_request",
                    "pull_request": payload["pull_request"],
                },
            },
        )
        return run

    def posting(
        self, project, kind, object_id, at, *, outcome="posted", dispatched=True
    ):
        if kind == "review":
            identity = {"repository_id": 314, "number": 19, "head_sha": "a" * 40}
            run = self.run_for(
                project,
                QueueItem.Source.PULL,
                outcome="reviewed",
                review=identity,
                feedback={"enabled": True},
            )
            dispatch, result, field = (
                REVIEW_FEEDBACK_DISPATCH,
                REVIEW_FEEDBACK_RESULT,
                "review_id",
            )
        else:
            identity = {
                "repository_id": 314,
                "owner_id": 2,
                "branch": "main",
                "sha": "b" * 40,
            }
            run = self.run_for(
                project,
                QueueItem.Source.ANALYSIS,
                outcome="analyzed",
                analysis=identity,
                filing={"enabled": True},
            )
            dispatch, result, field = (
                ISSUE_FILING_DISPATCH,
                ISSUE_FILING_RESULT,
                "issue_number",
            )
        if dispatched:
            self.evidence(
                run, dispatch, at - timedelta(minutes=2), identity, protected=True
            )
        if outcome:
            self.evidence(
                run, result, at, {"outcome": outcome, field: object_id}, protected=True
            )
        return run

    def test_anonymous_dashboard_is_read_only_and_admin_still_requires_login(self):
        client = Client(enforce_csrf_checks=True)
        with CaptureQueriesContext(connection) as queries:
            response = client.get("/")
        self.assertTemplateUsed(response, "projects/dashboard.html")
        self.assertContains(response, "Processing is disabled")
        self.assertContains(
            response, "No GitHub contributions confirmed in this period."
        )
        self.assertContains(response, "Connect GitHub")
        self.assertContains(response, "Add project")
        self.assertContains(response, "Configure runner")
        self.assertContains(response, 'href="/" aria-current="page"')
        self.assertIn("no-store", response["Cache-Control"])
        self.assertFalse(
            any(
                query["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
                for query in queries
            )
        )
        self.assertFalse(ImportJob.objects.exists())
        self.assertEqual(client.head("/").status_code, 200)
        self.assertEqual(client.get("/admin/").url, "/admin/login/?next=/admin/")
        self.assertEqual(client.post(reverse("api_claim")).status_code, 401)
        self.assertEqual(client.post("/", {"name": "Requires CSRF"}).status_code, 403)

    def test_findings_and_credential_redaction_do_not_lock_or_provision_defaults(self):
        revision = pull()
        project = self.project(
            monitored=True,
            review_prs=True,
            github_repository_id=revision["repository_id"],
            github_owner_id=revision["repository_owner_id"],
        )
        account = self.credential("Sample subscription", Credential.Provider.CODEX)
        completed_review(project, self.runner, revision, [finding()])
        RunnerSettings.objects.filter(pk=1).delete()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/")
        self.assertContains(response, account.name)
        self.assertContains(response, "1 finding")
        self.assertFalse(RunnerSettings.objects.exists())
        self.assertFalse(
            any(
                query["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
                or "FOR UPDATE" in query["sql"]
                for query in queries
            )
        )

    def test_rolling_ranges_use_earliest_confirmation_and_include_exact_edges(self):
        archive = self.project()
        duplicate = self.project("Second record")
        self.pull(archive, 1, NOW)
        self.pull(archive, 2, NOW - DAY)
        self.pull(duplicate, 2, NOW - HOUR)
        self.pull(archive, 3, NOW - DAY - MICROSECOND)
        self.pull(duplicate, 3, NOW - HOUR)
        self.pull(archive, 4, NOW - 7 * DAY)
        self.pull(archive, 5, NOW - 7 * DAY - MICROSECOND)
        self.pull(archive, 6, NOW - 30 * DAY)
        self.pull(archive, 7, NOW - 30 * DAY - MICROSECOND)
        self.pull(archive, 8, NOW + MICROSECOND)
        self.pull(duplicate, 2, NOW - HOUR, repository=315)
        self.pull(archive, 2, NOW - HOUR, followup={"run_id": str(uuid4())})
        self.posting(archive, "review", 2, NOW - DAY)
        self.posting(duplicate, "review", 2, NOW - HOUR)
        self.posting(archive, "issue", 2, NOW - 7 * DAY)
        self.posting(duplicate, "issue", 2, NOW - HOUR)
        for query, expected in (
            ("", (3, 1, 0)),
            ("?period=7d", (5, 1, 1)),
            ("?period=30d", (7, 1, 1)),
            ("?period=30d&period=7d", (3, 1, 0)),
            ("?period=2d", (3, 1, 0)),
        ):
            with self.subTest(query=query):
                response = self.client.get("/" + query)
                counts = response.context["counts"]
                self.assertEqual(
                    tuple(counts[kind] for kind in ("pr", "review", "issue")), expected
                )
                self.assertEqual(response.context["queued"], 0)
        response = self.client.get("/")
        self.assertContains(
            response, "https://github.com/example/archive/pull/19#pullrequestreview-2"
        )
        self.assertContains(response, "https://github.com/example/archive/pull/1")
        self.assertNotContains(response, "https://github.com/example/archive/pull/3")

    def test_failed_run_only_counts_if_a_github_write_was_confirmed(self):
        project = self.project(monitored=True, fix_issues=True)
        run = self.pull(project, 9, NOW - HOUR)
        Run.objects.filter(pk=run.pk).update(
            result_status=QueueItem.Status.FAILED, native_outcome="failed"
        )
        private = self.posting(
            project, "review", 19, NOW, outcome=None, dispatched=False
        )
        uncertain_review = self.posting(project, "review", 20, NOW, outcome="unknown")
        self.posting(project, "review", 21, NOW, dispatched=False)
        self.posting(project, "issue", 9, NOW, outcome="duplicate")
        uncertain_issue = self.posting(project, "issue", 10, NOW, outcome=None)
        self.evidence(
            run,
            "publication_observation",
            NOW,
            {"repository_id": 314, "pull_number": 10, "status": "merged"},
        )
        response = self.client.get("/")
        self.assertEqual(dict(response.context["counts"]), {"pr": 1})
        self.assertContains(response, "A GitHub posting outcome is unconfirmed.")
        self.assertIn(
            response.context["attention"][0]["link"],
            [
                reverse("runner_plan_detail", args=[candidate.pk])
                for candidate in (uncertain_review, uncertain_issue)
            ],
        )
        self.assertContains(
            self.client.get(reverse("runner_plan_history")),
            reverse("runner_plan_detail", args=[private.pk]),
        )
        self.assertNotContains(response, "pullrequestreview-19")
        self.assertNotContains(response, "pullrequestreview-21")
        self.assertNotContains(response, "/pull/10")

    def test_expired_opening_evidence_does_not_use_final_receipt_or_restart_as_confirmation(
        self,
    ):
        project = self.project()
        historical = self.pull(project, 9, NOW - 11 * DAY)
        historical.evidence.filter(kind="native_delivery").delete()
        RunEvidence.objects.filter(run=historical).update(created_at=NOW - 10 * DAY)
        Run.objects.filter(pk=historical.pk).update(
            created_at=NOW - 12 * DAY, finished_at=NOW - 10 * DAY
        )
        self.pull(project, 9, NOW - 3 * HOUR)
        recent = self.client.get("/")
        month = self.client.get("/?period=30d")
        self.assertNotContains(recent, "PR opening times are unavailable")
        self.assertContains(month, "PR opening times are unavailable")
        self.assertEqual(recent.context["counts"]["pr"], 0)
        self.assertEqual(month.context["counts"]["pr"], 0)

    def test_log_retention_keeps_confirmation_time_and_contribution(self):
        project = self.project()
        run = self.pull(project, 9, NOW - 3 * DAY)
        Run.objects.filter(pk=run.pk).update(
            created_at=NOW - 4 * DAY, finished_at=NOW - 2 * DAY
        )
        run.evidence.filter(kind="verified_delivery").update(created_at=NOW - 2 * DAY)
        RunRetention.objects.create(run=run, reporting_acknowledged_at=NOW - 2 * DAY)
        RunnerSettings.objects.filter(pk=1).update(log_retention_days=1)
        self.evidence(run, "log", NOW - 2 * DAY, {})
        retention = purge_run(run.pk, NOW)
        self.assertEqual(retention.logs_removed_at, NOW)
        self.assertFalse(run.evidence.filter(kind="log").exists())
        response = self.client.get("/?period=7d")
        self.assertNotContains(response, "PR opening times are unavailable")
        self.assertEqual(response.context["counts"]["pr"], 1)
        self.assertEqual(response.context["recent"][0]["when"], NOW - 3 * DAY)

    def test_confirmed_pull_without_a_related_item_can_still_be_counted(self):
        run = self.pull(self.project(), 9, NOW - HOUR)
        Run.objects.filter(pk=run.pk).update(item=None)
        response = self.client.get("/")
        self.assertEqual(response.context["counts"]["pr"], 1)
        self.assertContains(response, "Opened PR #9")
        self.assertContains(response, "/pull/9")

    def test_all_monitored_discovery_workflows_report_missing_import_access(self):
        self.project("Issues", monitored=True, fix_issues=True)
        self.project("Reviews", monitored=True, review_prs=True)
        self.project("Analysis", monitored=True, analyze_project=True)
        self.project("Paused", monitored=False, review_prs=True)
        response = self.client.get("/")
        self.assertEqual(response.context["attention_total"], 3)
        self.assertContains(response, "GitHub import access is missing.", count=3)
        self.assertEqual(
            {item["name"] for item in response.context["attention"]},
            {"Issues", "Reviews", "Analysis"},
        )

    def credential(self, name, provider):
        credential = Credential(
            name=name, provider=provider, kind=Credential.Kind.LOGIN
        )
        credential.set_secret("managed-subscription-login")
        credential.save()
        return credential

    def test_active_work_capacity_and_attention_use_redacted_saved_data(self):
        project = self.project(monitored=True, fix_issues=True)
        account = self.credential("Development subscription", Credential.Provider.CODEX)
        revoked = self.credential("Old subscription", Credential.Provider.CLAUDE)
        Credential.objects.filter(pk=revoked.pk).update(revoked_at=NOW - DAY)
        verify_fixture_subscription(account)
        settings = provision_test_profile(self.runner, account=account)
        settings.name = "Morning runner"
        settings.implementation_backend = "codex"
        settings.implementation_model = "gpt-6.2-sol"
        settings.implementation_credential = account
        settings.save()
        approve_test_project(project, settings, publish_prs=True)
        run = self.run_for(
            project,
            runner_configuration_id=settings.pk,
            selection={"profile_name": settings.name},
            effective={
                "implementation_backend": "codex",
                "implementation_model": "gpt-6.2-sol",
                "implementation_credential_id": account.pk,
            },
        )
        Run.objects.filter(pk=run.pk).update(
            state=Run.State.ACTIVE,
            active_slot=1,
            stage=Run.Stage.CHECKS,
            created_at=NOW - 9 * HOUR,
            native_status={"validation_status": "failed"},
            wait_reason="Check failed with managed-subscription-login",
        )
        other = RunnerIdentity.objects.create(
            name="backup-runner", token_digest="y" * 64
        )
        data = {
            "schema_version": 1,
            "checked_at": (NOW - timedelta(seconds=20)).isoformat(),
            "next_check_at": (NOW + timedelta(seconds=40)).isoformat(),
            "checkpoint": "stage",
            "configuration_revision": shared_configuration(self.runner)["profiles"][0][
                "revision"
            ],
            "readings": [
                {
                    "backend": "codex",
                    "credential_id": account.pk,
                    "status": "ready",
                    "weekly_drain": {"active": True},
                    "windows": [
                        {
                            "window_id": "weekly",
                            "status": "ready",
                            "unit": "percent",
                            "remaining_percent": 64,
                            "observed_at": NOW.isoformat(),
                            "reset_at": (NOW + DAY).isoformat(),
                        },
                        {
                            "window_id": "five_hour",
                            "status": "ready",
                            "unit": "percent",
                            "remaining_percent": 82,
                            "observed_at": NOW.isoformat(),
                            "reset_at": (NOW + HOUR).isoformat(),
                        },
                    ],
                }
            ],
            "token_budget": {
                "weekly_remaining_percent": 40,
                "five_hour_remaining_percent": 0,
                "drain_remaining_percent": 5,
            },
        }
        for runner in (self.runner, other):
            RunnerGateEvidence.objects.create(
                runner=runner, report=data, checked_at=NOW - timedelta(seconds=20)
            )
        response = self.client.get("/")
        self.assertContains(response, "Morning runner")
        self.assertContains(response, "Started 9 hr ago")
        self.assertContains(response, "Required checks failed.")
        self.assertContains(response, "64%")
        self.assertContains(response, "40% reserve")
        self.assertContains(response, "Weekly drain active · 5% target")
        self.assertContains(response, "Disconnected")
        self.assertEqual(len(response.context["accounts"]), 2)
        self.assertNotContains(response, "managed-subscription-login")
        self.assertFalse(ImportJob.objects.exists())
        with patch(
            "django.utils.timezone.now", return_value=NOW + timedelta(seconds=40)
        ):
            response = self.client.get("/")
        self.assertContains(response, "Stale")
        self.assertNotContains(response, "64%")

        del data["token_budget"]
        data["reserve_enabled"] = True
        data["minimum_remaining_usage_percent"] = 35
        data["readings"][0]["windows"][0]["observed_at"] = (
            NOW - timedelta(minutes=5)
        ).isoformat()
        RunnerGateEvidence.objects.update(report=data)
        response = self.client.get("/")
        self.assertContains(response, "Stale")
        self.assertNotContains(response, "64%")
        self.assertContains(response, "82%")
        self.assertContains(response, "35% reserve")

    def test_capacity_keeps_each_subscription_policy_across_unrelated_checkpoints(self):
        first = self.credential("First subscription", Credential.Provider.CODEX)
        second = self.credential("Second subscription", Credential.Provider.CLAUDE)
        project = self.project()
        for account in (first, second):
            verify_fixture_subscription(account)
        primary = provision_test_profile(self.runner, account=first)
        backup = RunnerSettings.objects.create(
            name="Backup profile",
            identity=self.runner,
            enabled=True,
            implementation_backend="claude",
            implementation_model="claude-sonnet-4-6",
            implementation_credential=second,
            issue_credential=primary.issue_credential,
            repository_credential=primary.repository_credential,
        )
        for profile in (primary, backup):
            approve_test_project(project, profile, publish_prs=True)
        revision = shared_configuration(self.runner)["revision"]

        def saved(connection, reserve, remaining, checked):
            return {
                "configuration_revision": revision,
                "checked_at": checked.isoformat(),
                "reading": {
                    "backend": connection.provider,
                    "credential_id": connection.pk,
                    "status": "ready",
                    "token_budget": {
                        "weekly_remaining_percent": reserve,
                        "five_hour_remaining_percent": 0,
                    },
                    "windows": [
                        {
                            "window_id": "weekly",
                            "status": "ready",
                            "unit": "percent",
                            "remaining_percent": remaining,
                            "observed_at": checked.isoformat(),
                            "reset_at": (NOW + DAY).isoformat(),
                        }
                    ],
                },
            }

        RunnerGateEvidence.objects.create(
            runner=self.runner,
            checked_at=NOW,
            report={
                "schema_version": 2,
                "checked_at": NOW.isoformat(),
                "next_check_at": (NOW + timedelta(seconds=30)).isoformat(),
                "configuration_revision": revision,
                "checkpoint": "claim",
                "readings": [],
                "account_readings": [
                    saved(first, 31, 60, NOW - timedelta(seconds=30)),
                    saved(second, 24, 84, NOW),
                ],
            },
        )
        response = self.client.get("/")
        capacities = {
            row["name"]: row["windows"][0] for row in response.context["accounts"]
        }
        self.assertEqual(
            (
                capacities["First subscription"]["reserve"],
                capacities["First subscription"]["remaining"],
            ),
            (31, 60),
        )
        self.assertEqual(
            (
                capacities["Second subscription"]["reserve"],
                capacities["Second subscription"]["remaining"],
            ),
            (24, 84),
        )

    def test_owned_gate_only_stops_the_matching_run_when_the_checkpoint_is_blocked(
        self,
    ):
        project = self.project()
        profile = provision_test_profile(self.runner)
        approve_test_project(project, profile, publish_prs=True)
        run = self.run_for(project, runner_configuration_id=profile.pk)
        Run.objects.filter(pk=run.pk).update(
            state=Run.State.ACTIVE,
            active_slot=1,
            stage=Run.Stage.IMPLEMENTATION,
        )
        report = {
            "schema_version": 1,
            "checked_at": NOW.isoformat(),
            "next_check_at": (NOW + timedelta(seconds=30)).isoformat(),
            "configuration_revision": shared_configuration(self.runner)["profiles"][0][
                "revision"
            ],
            "run_id": str(run.pk),
            "checkpoint": "periodic",
            "allowed": False,
            "reasons": ["usage_reserve"],
            "readings": [],
        }
        gate = RunnerGateEvidence.objects.create(
            runner=self.runner, checked_at=NOW, report=report
        )
        self.assertEqual(self.client.get("/").context["work"]["state"], "Running")
        report["checkpoint"] = "model"
        RunnerGateEvidence.objects.filter(pk=gate.pk).update(report=report)
        response = self.client.get("/")
        self.assertEqual(response.context["work"]["state"], "Waiting")
        self.assertContains(response, "Token reserve reached.")
        Run.objects.filter(pk=run.pk).update(wait_reason=WAIT_FOR_PROCESSING_CONTROLS)
        response = self.client.get("/")
        self.assertContains(response, "Token reserve reached.")
        self.assertNotContains(response, WAIT_FOR_PROCESSING_CONTROLS)
        Run.objects.filter(pk=run.pk).update(
            wait_reason="Waiting for required CI checks"
        )
        self.assertContains(self.client.get("/"), "Waiting for required CI checks")
        Run.objects.filter(pk=run.pk).update(wait_reason="")
        report["run_id"] = str(uuid4())
        RunnerGateEvidence.objects.filter(pk=gate.pk).update(report=report)
        self.assertEqual(self.client.get("/").context["work"]["state"], "Running")

    def test_queued_items_without_an_eligible_claim_do_not_display_schedule_wait(self):
        project = self.project(validation_profile="unsupported")
        QueueItem.objects.create(project=project, title="Queued work")
        profile = provision_test_profile(self.runner)
        approve_test_project(project, profile, publish_prs=True)
        response = self.client.get("/")
        self.assertContains(response, "No eligible queued work")
        self.assertEqual(response.context["queued"], 1)

    def test_idle_uses_schedule_only_while_its_report_is_current(self):
        project = self.project()
        QueueItem.objects.create(project=project, title="Queued work")
        settings = provision_test_profile(self.runner)
        approve_test_project(project, settings, publish_prs=True)
        recheck = NOW + timedelta(seconds=30)
        RunnerGateEvidence.objects.create(
            runner=self.runner,
            checked_at=NOW,
            report={
                "schema_version": 1,
                "checked_at": NOW.isoformat(),
                "next_check_at": recheck.isoformat(),
                "next_boundary": (NOW + HOUR).isoformat(),
                "checkpoint": "claim",
                "configuration_revision": shared_configuration(self.runner)["profiles"][
                    0
                ]["revision"],
                "reasons": ["outside_window"],
                "readings": [],
            },
        )
        response = self.client.get("/")
        self.assertContains(response, "Outside the processing schedule.")
        self.assertContains(response, "Next opportunity")
        self.assertContains(response, "No actionable exceptions recorded.")
        with patch("django.utils.timezone.now", return_value=recheck):
            response = self.client.get("/")
        self.assertContains(response, "Waiting for a current runner report")
        self.assertNotContains(response, "Next opportunity")
        settings.paused = True
        settings.save()
        self.assertContains(self.client.get("/"), "Processing is paused")

    def test_reported_missing_usage_has_a_specific_wait_without_a_reserve(self):
        project = self.project()
        QueueItem.objects.create(project=project, title="Queued work")
        profile = provision_test_profile(self.runner)
        approve_test_project(project, profile, publish_prs=True)
        [configuration] = shared_configuration(self.runner)["profiles"]
        [account] = configuration["accounts"]
        RunnerGateEvidence.objects.create(
            runner=self.runner,
            checked_at=NOW,
            report={
                "schema_version": 2,
                "checkpoint": "idle",
                "configuration_revision": configuration["revision"],
                "checked_at": NOW.isoformat(),
                "next_check_at": (NOW + timedelta(seconds=30)).isoformat(),
                "readings": [
                    {
                        "backend": account["backend"],
                        "credential_id": account["credential_id"],
                        "status": "missing",
                        "token_budget": account["token_budget"],
                        "windows": [],
                        "window_limits": {},
                    }
                ],
            },
        )
        response = self.client.get("/")
        self.assertContains(response, "Waiting for usable subscription readings")
        self.assertNotContains(response, "Waiting for a current runner report")

    def test_scheduled_profile_does_not_hide_a_nonclaimable_followup(self):
        project = self.project(validation_profile=ValidationChecks.STDLIB)
        profile = provision_test_profile(self.runner)
        approve_test_project(project, profile)
        profile.schedule = RunnerSchedule.objects.create(
            name="Sunday only",
            schedule_mode="windows",
            windows=[{"days": [6], "start": "03:00", "end": "10:00"}],
        )
        profile.save()
        QueueItem.objects.create(
            project=project,
            title="Unapproved publication follow-up",
            followup={"run_id": str(uuid4())},
        )
        self.assertContains(self.client.get("/"), "No eligible queued work")
