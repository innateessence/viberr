from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from viberr_runner.token_budgets import subscription_limits
from work_queue.models import ImportJob, QueueItem

from .configuration import shared_configuration
from .dispatch_presentation import WORKFLOW_LIMIT
from .models import Run, RunEvidence, RunnerGateEvidence
from .plan_presentation import WEEKLY_ONLY_RESERVE_WAIT
from .settings_models import RunnerSchedule, TokenBudgetEntry, set_runner_token_budgets
from .test_shared_selection import SelectionFixture
from .test_support import approve_test_project, set_test_token_budgets


NOW = datetime(2026, 6, 5, 15, 0, tzinfo=UTC)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class DispatchDiagnosticsTests(SelectionFixture, TestCase):
    def setUp(self):
        super().setUp()
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        for profile in (self.first, self.second):
            set_test_token_budgets(profile, drains=[("weekly", 480, 5)])

    def reading(
        self,
        profile,
        status,
        *,
        age=0,
        drain=False,
        weekly_reset=None,
        weekly_only=False,
    ):
        account = profile.implementation_credential
        checked = NOW - timedelta(seconds=age)
        document = next(
            row
            for row in shared_configuration(self.runner)["profiles"]
            if row["runner_configuration_id"] == profile.pk
        )
        selected = next(
            row for row in document["accounts"] if row["credential_id"] == account.pk
        )
        budget = selected["token_budget"]
        resets = {"weekly": weekly_reset or NOW + timedelta(hours=7 if drain else 9)}
        if not weekly_only:
            resets["five_hour"] = NOW + timedelta(hours=2)
        windows = [
            {
                "window_id": window,
                "status": (
                    "reserve" if window == "weekly" and status == "reserve" else "ready"
                ),
                "unit": "percent",
                "remaining_percent": 32 if status == "reserve" else 56,
                "observed_at": checked.isoformat(),
                "reset_at": reset.isoformat(),
            }
            for window, reset in resets.items()
        ]
        reading = {
            "backend": account.provider,
            "credential_id": account.pk,
            "status": status,
            "windows": windows,
            "token_budget": budget,
            "window_limits": (
                {}
                if weekly_only
                else {
                    window: subscription_limits(budget, window, checked, reset)
                    for window, reset in resets.items()
                }
            ),
        }
        if weekly_only:
            reading["window_capability"] = "weekly_only"
        return {
            "checked_at": checked.isoformat(),
            "configuration_revision": document["revision"],
            "reading": reading,
        }

    def save_report(self, *readings, reasons=()):
        configuration = shared_configuration(self.runner)
        RunnerGateEvidence.objects.update_or_create(
            runner=self.runner,
            defaults={
                "checked_at": NOW,
                "report": {
                    "schema_version": 2,
                    "configuration_revision": configuration["profiles"][0]["revision"],
                    "checked_at": NOW.isoformat(),
                    "next_check_at": (NOW + timedelta(seconds=45)).isoformat(),
                    "checkpoint": "claim",
                    "allowed": not reasons,
                    "reasons": list(reasons),
                    "readings": [entry["reading"] for entry in readings],
                    "account_readings": list(readings),
                },
            },
        )

    def activity(self):
        return self.client.get(reverse("runner_activity"))

    def test_mixed_profiles_explain_reserve_drain_and_schedule_without_a_global_wait(
        self,
    ):
        self.enqueue()
        scheduled = self.additional_profile("Scheduled profile")
        scheduled.schedule = RunnerSchedule.objects.create(
            name="Early window",
            schedule_mode="windows",
            windows=[{"days": [4], "start": "03:00", "end": "10:00"}],
        )
        scheduled.implementation_credential = self.second.implementation_credential
        scheduled.save()
        approve_test_project(self.project, scheduled)
        denied = self.additional_profile("Unapproved profile")
        self.save_report(
            self.reading(self.first, "reserve"),
            self.reading(self.second, "ready", drain=True),
            reasons=["usage_reserve"],
        )
        for route in ("runner_activity", "runner_system"):
            response = self.client.get(reverse(route))
            self.assertEqual(response.status_code, 200)
            rows = {row["pk"]: row for row in response.context["profiles"]}
            self.assertEqual(rows[self.first.pk]["waits"][0]["kind"], "reserve")
            self.assertEqual(rows[self.second.pk]["waits"][0]["kind"], "drain")
            self.assertEqual(rows[scheduled.pk]["kind"], "schedule")
            self.assertGreater(rows[scheduled.pk]["next_at"], NOW)
            self.assertEqual(rows[denied.pk]["waits"][0]["kind"], "access")
            self.assertNotContains(response, "Runner wait · Token reserve reached")
        dashboard = self.client.get("/")
        self.assertNotContains(
            dashboard, "Token reserve reached. New prompts are on hold."
        )
        self.assertNotContains(
            dashboard, "Runner access or a required connection needs attention."
        )
        names = [account["name"] for account in dashboard.context["accounts"]]
        self.assertEqual(names.count(self.second.implementation_credential.name), 1)
        self.assertFalse(ImportJob.objects.exists())

    def test_weekly_only_reserve_conflict_is_scoped_to_the_connection(self):
        self.enqueue()
        five_hour = TokenBudgetEntry.objects.create(
            name="Diagnostic 5-hour reserve",
            window="five_hour",
            kind="reserve",
            remaining_percent=15,
        )
        set_runner_token_budgets(
            self.first, [*self.first.token_budgets.all(), five_hour]
        )
        first = self.reading(self.first, "conflict", weekly_only=True)
        second = self.reading(self.second, "ready")
        self.save_report(first, second, reasons=["usage_reserve"])
        activity = self.activity()
        profiles = {row["pk"]: row for row in activity.context["profiles"]}
        [first_wait] = profiles[self.first.pk]["waits"]
        self.assertEqual(first_wait["kind"], "configuration")
        self.assertEqual(
            first_wait["text"],
            f"Fix connection · {WEEKLY_ONLY_RESERVE_WAIT}",
        )
        [second_wait] = profiles[self.second.pk]["waits"]
        self.assertEqual(second_wait["kind"], "unknown")
        self.assertContains(activity, first_wait["text"], count=1)

    def test_stale_and_missing_account_usage_do_not_show_saved_drain(self):
        self.enqueue()
        stale = self.reading(self.first, "ready", age=900, drain=True)
        self.save_report(stale)
        response = self.activity()
        rows = {row["pk"]: row for row in response.context["profiles"]}
        self.assertEqual(rows[self.first.pk]["waits"][0]["kind"], "stale")
        self.assertEqual(rows[self.second.pk]["waits"][0]["kind"], "missing_usage")
        self.assertNotContains(response, "Saved usage is in a subscription drain")

    def test_bounded_workflow_sample_cannot_report_a_global_reserve(self):
        self.second.enabled = False
        self.second.save()
        self.save_report(self.reading(self.first, "reserve"), reasons=["usage_reserve"])
        for index in range(WORKFLOW_LIMIT + 1):
            project = Project.objects.create(
                name=f"Fixture {index}",
                repository_url=f"https://github.com/fixture/project-{index}",
                validation_profile=ValidationChecks.STDLIB,
            )
            approve_test_project(project, self.first)
            QueueItem.objects.create(project=project, title="Work")
        # Project approval changes invalidate previous reports. The refreshed report
        # still describes only its participating account and profile.
        self.save_report(self.reading(self.first, "reserve"), reasons=["usage_reserve"])
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/")
        self.assertNotContains(
            response, "Token reserve reached. New prompts are on hold."
        )
        self.assertFalse(
            any(
                "FOR UPDATE" in query["sql"]
                or query["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
                for query in queries
            )
        )
        self.assertContains(self.activity(), "Showing waits for up to")

    def test_claim_facts_survive_replay_rename_and_continued_turn(self):
        self.first.tasks_per_turn = 1
        self.first.save()
        self.second.paused = True
        self.second.save()
        pinned_name = self.first.name
        for expected in (False, True):
            self.enqueue()
            payload = self.payload()
            claimed = self.claim(payload)
            self.assertEqual(claimed.status_code, 200, claimed.content)
            self.assertEqual(self.claim(payload).json(), claimed.json())
            run = Run.objects.get(pk=payload["run_id"])
            self.assertEqual(
                run.configuration_snapshot["selection"]["continued_turn"], expected
            )
            self.complete_fixture(run)
        self.first.name = "Renamed after the claims"
        self.first.save()
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(history, pinned_name)
        self.assertContains(history, "First in priority order")
        self.assertContains(history, "Continued after the turn limit")
        self.assertNotContains(history, "Claim 2 of 1")
        self.assertNotContains(history, self.first.name)

    def test_unrelated_credential_material_is_redacted_before_claim_replay(self):
        secret = "unrelated-workspace-secret-value"
        credential = Credential(name="Unrelated", provider="github", kind="token")
        credential.set_secret(secret)
        credential.save()
        self.first.name = "Profile " + secret
        self.first.save()
        self.enqueue()
        intent = self.payload()
        response = self.claim(intent)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotContains(response, secret)
        self.assertEqual(self.claim(intent).json(), response.json())
        run = Run.objects.get(pk=intent["run_id"])
        self.assertEqual(
            run.configuration_snapshot["selection"]["profile_name"],
            "Profile [redacted]",
        )
        snapshot = run.configuration_snapshot
        snapshot["fix_review_routing"] = True
        snapshot["effective"].update(
            review_backend="codex",
            review_credential_id=self.second.implementation_credential_id,
            factory={"enabled": True, "roles": {"reviewer-code": {"model": secret}}},
        )
        snapshot["credential_references"].append(
            {
                "id": self.second.implementation_credential_id,
                "provider": "codex",
                "name": secret,
            }
        )
        run.stage = Run.Stage.REVIEW
        run.native_status = {"factory_role": "reviewer-code"}
        run.save(update_fields=["configuration_snapshot", "stage", "native_status"])
        for response in (
            self.activity(),
            self.client.get(reverse("runner_plan_history")),
            self.client.get(reverse("runner_plan_detail", args=[run.pk])),
        ):
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Code review")
            self.assertContains(response, "[redacted] · Codex / [redacted]")
            self.assertNotContains(response, secret)

    def test_workflow_gate_uses_item_eligibility_for_that_profile(self):
        item = self.enqueue()
        QueueItem.objects.filter(pk=item.pk).update(followup={"run_id": "unavailable"})
        self.save_report(self.reading(self.first, "ready", drain=True))
        for route in ("runner_activity", "runner_system"):
            response = self.client.get(reverse(route))
            self.assertContains(
                response, "No claimable item confirmed for this profile"
            )
            self.assertNotContains(
                response, "Saved usage is in a subscription drain for this workflow"
            )

    def test_history_redacts_claims_and_withholds_only_the_run_with_a_missing_reference(
        self,
    ):
        archived_claim = uuid4()
        active_claim = uuid4()
        QueueItem.objects.create(
            project=self.project,
            title="Active task",
            status=QueueItem.Status.RUNNING,
            claim_token=active_claim,
        )
        archived = QueueItem.objects.create(
            project=self.project,
            title=f"Archived task {archived_claim} {active_claim.hex}",
            status=QueueItem.Status.FAILED,
            claim_token=archived_claim,
        )
        Run.objects.create(runner=self.runner, item=archived, state=Run.State.COMPLETED)
        withheld = QueueItem.objects.create(
            project=self.project, title="Task with missing reference"
        )
        Run.objects.create(
            runner=self.runner,
            item=withheld,
            state=Run.State.COMPLETED,
            configuration_snapshot={
                "effective": {"implementation_credential_id": 2**63 - 1}
            },
        )
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(history, "Archived task [redacted] [redacted]")
        self.assertContains(history, "Saved content unavailable")
        self.assertNotContains(history, "Task with missing reference")
        self.assertNotContains(history, str(archived_claim))
        self.assertNotContains(history, active_claim.hex)

    def test_paused_profile_cannot_supply_item_eligibility_for_unapproved_profile(self):
        self.project.runner_approvals.pop(str(self.first.pk))
        self.project.save(update_fields=["runner_approvals"])
        self.second.paused = True
        self.second.save()
        self.enqueue()
        response = self.client.get("/")
        self.assertContains(response, "No eligible queued work")
        self.assertContains(
            response, "Runner access or a required connection needs attention."
        )

    def test_gate_api_revision_limits_health_and_freshness_across_drain_start(self):
        self.enqueue()
        self.second.paused = True
        self.second.save(update_fields=["paused"])
        starts = NOW + timedelta(seconds=30)
        reading = self.reading(
            self.first, "reserve", weekly_reset=starts + timedelta(hours=8)
        )["reading"]
        unrelated = self.reading(self.second, "ready", drain=True)["reading"]
        revision = shared_configuration(self.runner)["profiles"][0]["revision"]
        report = {
            "schema_version": 2,
            "configuration_revision": revision,
            "checkpoint": "claim",
            "run_id": None,
            "interval": None,
            "next_boundary": None,
            "checked_at": NOW.isoformat(),
            "next_check_at": (NOW + timedelta(seconds=60)).isoformat(),
            "allowed": False,
            "reasons": ["usage_reserve"],
            "reserve_enabled": True,
            "minimum_remaining_usage_percent": 40,
            "tasks_started": 0,
            "readings": [reading, unrelated],
        }
        posted = self.client.post(
            reverse("runner_gate_report"),
            {"report": report},
            content_type="application/json",
        )
        self.assertEqual(posted.status_code, 200, posted.content)
        health = self.client.get(reverse("runner_system"))
        self.assertContains(health, self.first.implementation_credential.name)
        self.assertNotContains(health, self.second.implementation_credential.name)
        dashboard = self.client.get("/")
        self.assertContains(dashboard, "At reserve")
        self.assertContains(dashboard, "Next target check")
        self.assertNotContains(dashboard, "Earliest reported reset")
        self.assertContains(dashboard, "Weekly reserve · 32% remaining · 40% target")
        with patch("django.utils.timezone.now", return_value=starts):
            dashboard = self.client.get("/")
            self.assertNotContains(dashboard, "At reserve")
            self.assertNotContains(dashboard, "Next target check")
            self.assertNotContains(
                dashboard, "Weekly reserve · 32% remaining · 40% target"
            )
            account = next(
                row
                for row in dashboard.context["accounts"]
                if row["pk"] == self.first.implementation_credential_id
            )
            self.assertEqual(account["windows"][0]["remaining"], 32)
            self.assertContains(
                self.activity(), "Fix connection has a stale usage reading"
            )

    def test_diagnostics_gets_do_not_lock_or_provision_defaults(self):
        self.enqueue()
        response = self.claim(self.payload())
        self.assertEqual(response.status_code, 200, response.content)
        active = Run.objects.get(state=Run.State.ACTIVE)
        self.save_report(self.reading(self.first, "ready", drain=True))
        archived = Run.objects.create(
            runner=self.runner,
            item=active.item,
            state=Run.State.COMPLETED,
            configuration_snapshot=active.configuration_snapshot,
        )
        RunEvidence.objects.create(
            run=archived,
            operation_id=uuid4(),
            kind="log",
            payload={"message": "Saved check result"},
        )
        for route in (
            "home",
            "runner_activity",
            "runner_system",
            "runner_plan_history",
        ):
            with self.subTest(route=route):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)
                self.assertFalse(
                    any(
                        "FOR UPDATE" in query["sql"]
                        or query["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
                        for query in queries
                    ),
                    [query["sql"] for query in queries if "FOR UPDATE" in query["sql"]],
                )
