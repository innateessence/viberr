from .test_support import (
    CONTROLLER_SECRET,
    approve_test_project,
    provision_controller,
    provision_test_profile,
    set_test_token_budgets,
    verify_fixture_subscription,
)
import copy
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential, RunnerPreflightGrant
from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode
from viberr_runner.token_budgets import subscription_limits

from .auth import token_digest
from .configuration import configuration_document, shared_configuration
from .gate_models import RunnerGateEvidence
from .models import RunnerIdentity
from .plan_presentation import WEEKLY_ONLY_RESERVE_WAIT
from .settings_models import RunnerSettings, TokenBudgetEntry, set_runner_token_budgets


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class GateEvidenceTests(TestCase):
    def setUp(self):
        self.runner = RunnerIdentity.objects.create(
            controller_digest=token_digest(CONTROLLER_SECRET),
            name="test-runner",
            token_digest=token_digest("gate-test-token"),
        )
        provision_controller(self)
        RunnerSettings.objects.filter(pk=1).update(identity=self.runner)
        self.auth = {
            "HTTP_AUTHORIZATION": "Bearer gate-test-token",
            "HTTP_X_VIBERR_CONTROLLER_SECRET": CONTROLLER_SECRET,
        }
        now = timezone.now()
        self.report = {
            "schema_version": 1,
            "allowed": False,
            "reasons": ["release_disabled", "usage_reserve"],
            "checked_at": now.isoformat(),
            "checkpoint": "claim",
            "run_id": None,
            "configuration_revision": configuration_document(self.runner)["revision"],
            "interval": {
                "id": "day:UTC:2026-11-16",
                "start": now.isoformat(),
                "end": (now + timedelta(days=1)).isoformat(),
            },
            "next_boundary": (now + timedelta(days=1)).isoformat(),
            "next_check_at": (now + timedelta(seconds=60)).isoformat(),
            "reserve_enabled": True,
            "minimum_remaining_usage_percent": 40,
            "tasks_started": 0,
            "readings": [
                {
                    "backend": "fake",
                    "credential_id": 1,
                    "status": "reserve",
                    "windows": [
                        {
                            "window_id": "weekly",
                            "remaining_percent": 40,
                            "observed_at": now.isoformat(),
                            "reset_at": (now + timedelta(days=1)).isoformat(),
                            "unit": "percent",
                            "status": "reserve",
                        }
                    ],
                }
            ],
        }

    def post(self, report=None, **kwargs):
        return self.client.post(
            reverse("runner_gate_report"),
            json.dumps({"report": report or self.report}),
            content_type="application/json",
            **(kwargs or self.auth),
        )

    def test_reports_require_runner_authentication(self):
        self.assertEqual(
            self.post(HTTP_AUTHORIZATION="Bearer generic-token").status_code, 401
        )

    def test_report_accepts_token_budget_thresholds(self):
        self.report["token_budget"] = {
            "id": 1,
            "name": "Weekly reserve",
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 0,
        }
        self.assertEqual(self.post().status_code, 200)
        self.report["token_budget"]["weekly_remaining_percent"] = 101
        self.assertEqual(self.post().status_code, 400)

    def weekly_drain_report(self, name="Keep spare usage", repository_credential=None):
        connection = Credential(
            name="Test subscription",
            provider="codex",
            kind="login",
        )
        connection.set_secret("managed-subscription-login")
        connection.save()
        verify_fixture_subscription(connection)
        RunnerSettings.objects.filter(pk=1).update(identity=None)
        self.profile = provision_test_profile(
            self.runner, account=connection, writer=repository_credential or True
        )
        budget, self.drain_entry = set_test_token_budgets(
            self.profile, drains=[("weekly", 1440, 0)]
        )
        self.project = approve_test_project(
            Project.objects.create(
                name="Budget fixture",
                repository_url="https://github.com/example/budget",
            ),
            self.profile,
            publish_prs=True,
        )
        config = shared_configuration(self.runner)["profiles"][0]
        self.report["configuration_revision"] = config["revision"]
        self.report["token_budget"] = {
            "id": budget.pk,
            "name": name,
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 0,
            "drain_at_hours": 24,
            "drain_remaining_percent": 0,
        }
        checked = datetime.fromisoformat(self.report["checked_at"])
        reading = self.report["readings"][0]
        reading.update(backend="codex", credential_id=connection.pk)
        weekly = reading["windows"][0]
        weekly.update(
            remaining_percent=23,
            status="ready",
            reset_at=(checked + timedelta(hours=3)).isoformat(),
        )
        reading["windows"].append(
            {
                **weekly,
                "window_id": "five_hour",
                "remaining_percent": 77,
                "reset_at": (checked + timedelta(hours=2)).isoformat(),
            }
        )
        reading["status"] = "ready"
        reading["weekly_drain"] = {
            "starts_at": (checked - timedelta(hours=21)).isoformat(),
            "active": True,
        }
        return budget

    def scoped_weekly_report(self):
        budget = self.weekly_drain_report()
        self.report.update(schema_version=2, reasons=["release_disabled"])
        [reading] = self.report["readings"]
        reading["token_budget"] = self.report.pop("token_budget")
        reading["window_capability"] = "weekly_only"
        reading["windows"].pop()
        return budget, reading

    def staged_report(self):
        self.weekly_drain_report()
        set_test_token_budgets(
            self.profile,
            weekly=60,
            five_hour=25,
            drains=[("weekly", 720, 10), ("weekly", 180, 5), ("five_hour", 120, 20)],
        )
        config = shared_configuration(self.runner)["profiles"][0]
        self.report.pop("token_budget")
        self.report.update(
            schema_version=2,
            reasons=["release_disabled"],
            configuration_revision=config["revision"],
        )
        [reading] = self.report["readings"]
        reading.pop("weekly_drain")
        reading["token_budget"] = config["accounts"][0]["token_budget"]
        self.apply_window_limits(
            reading, datetime.fromisoformat(self.report["checked_at"])
        )
        return reading

    def apply_window_limits(self, reading, checked):
        reading["window_limits"] = {
            window["window_id"]: subscription_limits(
                reading["token_budget"],
                window["window_id"],
                checked,
                datetime.fromisoformat(window["reset_at"]),
            )
            for window in reading["windows"]
        }

    def test_staged_report_roundtrips_limits_and_rejects_inconsistent_targets(self):
        reading = self.staged_report()
        self.assertEqual(
            [
                (key, limits["target_percent"])
                for key, limits in reading["window_limits"].items()
            ],
            [("weekly", 5), ("five_hour", 20)],
        )
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["evidence"]["report"]["readings"], [reading])
        for field, value in (
            ("target_percent", 10),
            ("drain_active", False),
            ("next_change_at", self.report["checked_at"]),
            ("suppressed_until", self.report["checked_at"]),
        ):
            with self.subTest(field=field):
                report = copy.deepcopy(self.report)
                report["readings"][0]["window_limits"]["weekly"][field] = value
                self.assertEqual(self.post(report).status_code, 400)

    def test_staged_report_retains_independent_policy_readings_for_a_shared_account(
        self,
    ):
        first = self.staged_report()
        self.assertEqual(self.post().status_code, 200)
        other = RunnerSettings.objects.create(
            name="Other runner using the same account",
            identity=self.runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model=self.profile.implementation_model,
            implementation_credential=self.profile.implementation_credential,
            issue_credential=self.profile.issue_credential,
            repository_credential=self.profile.repository_credential,
        )
        set_test_token_budgets(other, weekly=10, five_hour=5)
        approve_test_project(self.project, other, publish_prs=True)
        config = next(
            profile
            for profile in shared_configuration(self.runner)["profiles"]
            if profile["runner_configuration_id"] == other.pk
        )
        report = copy.deepcopy(self.report)
        checked = datetime.fromisoformat(report["checked_at"]) + timedelta(
            microseconds=1
        )
        report.update(
            checked_at=checked.isoformat(), configuration_revision=config["revision"]
        )
        [second] = report["readings"]
        second["token_budget"] = config["accounts"][0]["token_budget"]
        self.apply_window_limits(second, checked)
        response = self.post(report)
        self.assertEqual(response.status_code, 200, response.content)
        evidence = response.json()["evidence"]["report"]["account_readings"]
        self.assertEqual(
            {row["configuration_revision"]: row["reading"] for row in evidence},
            {self.report["configuration_revision"]: first, config["revision"]: second},
        )

    def test_weekly_only_coverage_roundtrips_and_renders(self):
        _, reading = self.scoped_weekly_report()
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["evidence"]["report"]["readings"][0]["window_capability"],
            "weekly_only",
        )
        for route in ("runner_system", "runner_activity", "home"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(page, "Weekly-only coverage confirmed.")
                self.assertContains(page, "Weekly drain active")
                self.assertNotContains(page, "5-hour reserve 0%")

    def test_missing_five_hour_coverage_is_distinct_from_confirmation(self):
        _, reading = self.scoped_weekly_report()
        reading.pop("window_capability")
        reading.pop("weekly_drain")
        reading["status"] = "missing"
        self.report["reasons"].append("usage_missing")
        self.assertEqual(self.post().status_code, 200)
        for route in ("runner_system", "home"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(
                    page,
                    "A 5-hour reading or Codex confirmation of weekly-only coverage is required.",
                )
                self.assertNotContains(page, "Weekly-only coverage confirmed.")

    def test_weekly_only_coverage_cannot_use_a_nonzero_five_hour_reserve(self):
        budget, reading = self.scoped_weekly_report()
        five_hour = TokenBudgetEntry.objects.create(
            name="Short reserve",
            window="five_hour",
            kind="reserve",
            remaining_percent=15,
        )
        set_runner_token_budgets(self.profile, [budget, self.drain_entry, five_hour])
        config = shared_configuration(self.runner)["profiles"][0]
        self.report["configuration_revision"] = config["revision"]
        self.report["reasons"].append("usage_reserve")
        reading["token_budget"]["five_hour_remaining_percent"] = 15
        reading.pop("weekly_drain")
        reading["windows"][0]["remaining_percent"] = 64
        self.assertEqual(self.post().status_code, 400)
        reading["status"] = "conflict"
        self.assertEqual(self.post().status_code, 200)
        for route in ("runner_system", "home"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(page, WEEKLY_ONLY_RESERVE_WAIT)
                self.assertNotContains(page, "Weekly drain active")

    def test_scoped_report_rejects_inconsistent_weekly_only_coverage(self):
        self.scoped_weekly_report()
        for changes in (
            {"backend": "claude"},
            {"credential_id": None},
            {"window_capability": "assumed"},
            {"status": "conflict"},
            {"windows": []},
            {
                "windows": [
                    {
                        **self.report["readings"][0]["windows"][0],
                        "window_id": "five_hour",
                    }
                ]
            },
        ):
            with self.subTest(changes=changes):
                report = copy.deepcopy(self.report)
                report["readings"][0].update(changes)
                self.assertEqual(self.post(report).status_code, 400)
        checked = datetime.fromisoformat(self.report["checked_at"])
        weekly = self.report["readings"][0]["windows"][0]
        for field, value in (
            ("observed_at", checked - timedelta(minutes=5)),
            ("observed_at", checked + timedelta(minutes=5)),
            ("reset_at", checked),
        ):
            with self.subTest(field=field, value=value):
                report = copy.deepcopy(self.report)
                report["readings"][0]["windows"][0][field] = value.isoformat()
                self.assertEqual(self.post(report).status_code, 400)
        report = copy.deepcopy(self.report)
        report["readings"][0]["windows"].append({**weekly, "window_id": "five_hour"})
        self.assertEqual(self.post(report).status_code, 400)

    def test_expired_weekly_only_reading_no_longer_shows_confirmation(self):
        self.scoped_weekly_report()
        self.assertEqual(self.post().status_code, 200)
        later = datetime.fromisoformat(self.report["checked_at"]) + timedelta(minutes=5)
        with patch("runner_control.plan_presentation.timezone.now", return_value=later):
            for route in ("runner_system", "runner_activity", "home"):
                with self.subTest(route=route):
                    page = self.client.get(reverse(route))
                    self.assertNotContains(page, "Weekly-only coverage confirmed.")
                    self.assertNotContains(page, "Weekly drain active")

    def test_scoped_codex_ready_requires_confirmed_window_coverage(self):
        _, reading = self.scoped_weekly_report()
        reading.pop("window_capability")
        reading.pop("weekly_drain")
        weekly = reading["windows"][0]
        checked = datetime.fromisoformat(self.report["checked_at"])
        for windows in ([weekly], [], [weekly, weekly]):
            with self.subTest(windows=windows):
                reading["windows"] = windows
                self.assertEqual(self.post().status_code, 400)

        reading["windows"] = [weekly]
        reading["status"] = "reserve"
        weekly.update(status="reserve", remaining_percent=40)
        self.assertEqual(self.post().status_code, 200)

        # Already-stored reports could claim readiness with an incomplete reading.
        reading["status"] = "ready"
        weekly.update(status="ready", remaining_percent=64)
        RunnerGateEvidence.objects.filter(runner=self.runner).update(
            report=self.report, checked_at=checked
        )
        health = self.client.get(reverse("runner_system"))
        self.assertContains(health, "Test subscription</a> · Missing</p>")
        self.assertNotContains(health, "Test subscription</a> · Ready</p>")
        dashboard = self.client.get(reverse("home"))
        account = next(
            entry
            for entry in dashboard.context["accounts"]
            if entry["pk"] == reading["credential_id"]
        )
        self.assertNotEqual(account["status"], "Available")
        self.assertContains(
            dashboard,
            "A 5-hour reading or Codex confirmation of weekly-only coverage is required.",
        )

    def test_scoped_codex_ready_rejects_placeholder_windows(self):
        _, reading = self.scoped_weekly_report()
        reading.pop("window_capability")
        reading.pop("weekly_drain")
        [weekly] = reading["windows"]
        weekly["remaining_percent"] = 64
        five_hour = {**weekly, "window_id": "five_hour"}
        reading["windows"].append(five_hour)
        self.assertEqual(self.post().status_code, 200)
        for placeholder in (
            {"status": "missing"},
            {"status": "invalid"},
            {"status": "reserve"},
            {"remaining_percent": None},
            {"reset_at": None},
        ):
            with self.subTest(placeholder=placeholder):
                report = copy.deepcopy(self.report)
                report["readings"][0]["windows"][1].update(placeholder)
                self.assertEqual(self.post(report).status_code, 400)

        five_hour["reset_at"] = None
        RunnerGateEvidence.objects.filter(runner=self.runner).update(report=self.report)
        health = self.client.get(reverse("runner_system"))
        self.assertContains(health, "Test subscription</a> · Missing</p>")
        self.assertNotContains(health, "Test subscription</a> · Ready</p>")
        dashboard = self.client.get(reverse("home"))
        account = next(
            entry
            for entry in dashboard.context["accounts"]
            if entry["pk"] == reading["credential_id"]
        )
        self.assertNotEqual(account["status"], "Available")
        self.assertContains(
            dashboard,
            "A 5-hour reading or Codex confirmation of weekly-only coverage is required.",
        )

    def test_weekly_only_status_matches_the_effective_weekly_threshold(self):
        _, reading = self.scoped_weekly_report()
        weekly = reading["windows"][0]
        self.assertEqual(self.post().status_code, 200)
        for remaining, status in ((0, "ready"), (23, "reserve")):
            with self.subTest(remaining=remaining, status=status):
                report = copy.deepcopy(self.report)
                [changed] = report["readings"]
                changed["status"] = status
                changed["windows"][0].update(status=status, remaining_percent=remaining)
                self.assertEqual(self.post(report).status_code, 400)

        reading.pop("weekly_drain")
        self.assertEqual(self.post().status_code, 400)
        reading["status"] = weekly["status"] = "reserve"
        self.report["reasons"].append("usage_reserve")
        reading["windows"][0]["remaining_percent"] = 40
        checked = datetime.fromisoformat(self.report["checked_at"])
        self.report["checked_at"] = (checked + timedelta(microseconds=1)).isoformat()
        self.assertEqual(self.post().status_code, 200)

    def test_health_hides_weekly_only_drain_at_account_reset_before_next_check(self):
        _, reading = self.scoped_weekly_report()
        checked = datetime.fromisoformat(self.report["checked_at"])
        reset = checked + timedelta(seconds=15)
        reading["windows"][0].update(
            remaining_percent=0, status="reserve", reset_at=reset.isoformat()
        )
        reading["status"] = "reserve"
        reading["weekly_drain"]["starts_at"] = (reset - timedelta(hours=24)).isoformat()
        self.report["reasons"].append("usage_reserve")
        self.assertEqual(self.post().status_code, 200)

        with patch("runner_control.plan_presentation.timezone.now", return_value=reset):
            health = self.client.get(reverse("runner_system"))
        self.assertNotContains(health, "Report expired")
        self.assertNotContains(health, "Weekly-only coverage confirmed.")
        self.assertNotContains(health, "Weekly drain active")
        self.assertContains(health, "Waiting for fresh usage readings.")

    def test_scoped_report_enforces_the_database_budget_id_range(self):
        self.weekly_drain_report()
        self.report["schema_version"] = 2
        budget = self.report.pop("token_budget")
        self.report["readings"][0]["token_budget"] = budget
        for invalid_id in (2**63, 10**3999):
            budget["id"] = invalid_id
            self.assertEqual(self.post().status_code, 400)
        self.assertFalse(RunnerGateEvidence.objects.exists())

        budget["id"] = 2**63 - 1
        self.assertEqual(self.post().status_code, 200)

    def test_scoped_report_retains_last_reading_after_an_unrelated_checkpoint(self):
        self.weekly_drain_report()
        self.report["schema_version"] = 2
        reading = self.report["readings"][0]
        reading["token_budget"] = self.report.pop("token_budget")
        reading["token_budget"]["name"] = "Private budget title"
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 200)
        self.report["checked_at"] = (
            datetime.fromisoformat(self.report["checked_at"])
            + timedelta(microseconds=1)
        ).isoformat()
        self.report["readings"] = []
        self.report["checkpoint"] = "idle"
        result = self.post()
        self.assertEqual(result.status_code, 200)
        report = result.json()["evidence"]["report"]
        self.assertEqual(report["readings"], [])
        self.assertEqual(
            report["account_readings"][0]["reading"]["token_budget"]["name"],
            f"Budget #{reading['token_budget']['id']}",
        )
        self.assertNotContains(result, "Private budget title")

    def test_idle_candidates_list_only_selected_granted_subscriptions(self):
        self.weekly_drain_report()
        reference = self.report["readings"][0]["credential_id"]
        settings = self.profile
        url = reverse("runner_candidates")
        self.assertEqual(
            self.client.get(url, **self.auth).json()["usage_credential_ids"], []
        )
        RunnerPreflightGrant.objects.create(runner=self.runner, credential_id=reference)
        self.assertEqual(
            self.client.get(url, **self.auth).json()["usage_credential_ids"],
            [reference],
        )
        self.project.mode = ProjectMode.OBSERVE
        self.project.save(update_fields=["mode"])
        self.assertNotIn(
            "usage_credential_ids", self.client.get(url, **self.auth).json()
        )
        approve_test_project(self.project, settings, publish_prs=True)
        settings.paused = True
        settings.save(update_fields=["paused"])
        self.assertNotIn(
            "usage_credential_ids", self.client.get(url, **self.auth).json()
        )

    def test_scoped_report_rejects_private_identity_fields(self):
        self.weekly_drain_report()
        self.report["schema_version"] = 2
        self.report["readings"][0]["token_budget"] = self.report.pop("token_budget")
        self.report["readings"][0]["subscription_key"] = "a" * 64
        self.assertEqual(self.post().status_code, 400)

    def test_weekly_drain_roundtrips_and_renders_in_activity_and_system(self):
        budget = self.weekly_drain_report()
        label = f"Budget #{budget.pk}"
        response = self.post()
        self.assertEqual(response.status_code, 200)
        expected = copy.deepcopy(self.report)
        expected["token_budget"]["name"] = label
        self.assertEqual(response.json()["evidence"]["report"], expected)
        for route in ("runner_activity", "runner_system"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(page, label)
                self.assertNotContains(page, "Keep spare usage")
                self.assertContains(
                    page, "Weekly drain active · 23% weekly remaining · 0% target"
                )
                if route == "runner_system":
                    self.assertContains(
                        page, "Usual weekly reserve 40% · 5-hour reserve 0%"
                    )
                    self.assertContains(page, "weekly: 23% remaining")

    def test_weekly_drain_suppression_roundtrips_and_renders(self):
        self.weekly_drain_report()
        checked = datetime.fromisoformat(self.report["checked_at"])
        reading = self.report["readings"][0]
        reading["weekly_drain"].update(
            active=False, suppressed_until=(checked + timedelta(hours=1)).isoformat()
        )
        self.report["reasons"] = ["release_disabled"]
        weekly, five_hour = reading["windows"]
        weekly["remaining_percent"] = 100
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["evidence"]["report"]["readings"], self.report["readings"]
        )
        for route in ("runner_activity", "runner_system"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(
                    page,
                    "Weekly allowance increased · 100% weekly remaining · Usual 40% weekly reserve applies",
                )
                self.assertNotContains(page, "Weekly drain active")

        self.report["checked_at"] = (checked + timedelta(microseconds=1)).isoformat()
        self.report["reasons"].append("usage_reserve")
        reading["status"] = "reserve"
        weekly.update(remaining_percent=40, status="reserve")
        five_hour.update(remaining_percent=0, status="reserve")
        self.assertEqual(self.post().status_code, 200)
        for route in ("runner_activity", "runner_system"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(
                    page,
                    "Weekly allowance increased · 40% weekly remaining · Weekly reserve reached",
                )
                self.assertContains(page, "5-hour reserve reached")
                self.assertNotContains(page, "Weekly drain active")

    def test_report_rejects_invalid_weekly_drain_suppression(self):
        self.weekly_drain_report()
        checked = datetime.fromisoformat(self.report["checked_at"])
        for active, until in (
            (True, (checked + timedelta(hours=1)).isoformat()),
            (False, self.report["checked_at"]),
            (False, (checked + timedelta(seconds=30)).isoformat()),
            (False, (checked + timedelta(hours=168)).isoformat()),
            (False, None),
        ):
            with self.subTest(active=active, until=until):
                report = copy.deepcopy(self.report)
                report["readings"][0]["weekly_drain"].update(
                    active=active, suppressed_until=until
                )
                self.assertEqual(self.post(report).status_code, 400)

    def test_activity_marks_expired_drain_without_showing_it_as_active(self):
        self.weekly_drain_report()
        self.report["next_check_at"] = self.report["checked_at"]
        self.assertEqual(self.post().status_code, 200)
        page = self.client.get(reverse("runner_activity"))
        self.assertContains(page, "Report expired. Waiting for fresh usage readings.")
        self.assertNotContains(page, "Weekly drain active")

    def test_activity_hides_the_previous_target_after_drain_is_disabled(self):
        budget = self.weekly_drain_report()
        self.assertEqual(self.post().status_code, 200)
        set_runner_token_budgets(self.profile, [budget])
        self.assertNotContains(
            self.client.get(reverse("runner_activity")), "Weekly drain active"
        )

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_weekly_drain_report_hides_budget_name_after_credential_deselection(self):
        secret = "private-gate-selected-credential-value"
        credential = Credential(name="Repository", provider="github", kind="token")
        credential.set_secret(secret)
        credential.save()
        budget = self.weekly_drain_report(f"Weekly {secret}", credential)
        label = f"Budget #{budget.pk}"
        self.assertEqual(self.post().status_code, 200)
        evidence = self.client.get(reverse("runner_gates"), **self.auth)
        self.assertEqual(
            evidence.json()["evidence"]["report"]["token_budget"]["name"],
            label,
        )
        for route in ("runner_activity", "runner_system"):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(page, label)
                self.assertNotContains(page, secret)
        replacement = Credential(
            name="Replacement writer", provider="github", kind="token"
        )
        replacement.set_secret("replacement-budget-fixture-publication")
        replacement.save()
        self.profile.repository_credential = replacement
        self.profile.save(update_fields=["repository_credential"])
        approve_test_project(self.project, self.profile, publish_prs=True)
        evidence = self.client.get(reverse("runner_gates"), **self.auth)
        self.assertNotContains(evidence, secret)
        self.report["configuration_revision"] = shared_configuration(self.runner)[
            "profiles"
        ][0]["revision"]
        checked = datetime.fromisoformat(self.report["checked_at"])
        self.report["checked_at"] = (checked + timedelta(microseconds=1)).isoformat()
        self.assertEqual(self.post().status_code, 200)
        evidence = self.client.get(reverse("runner_gates"), **self.auth)
        self.assertEqual(
            evidence.json()["evidence"]["report"]["token_budget"]["name"],
            label,
        )
        for route in ("runner_activity", "runner_system"):
            page = self.client.get(reverse(route))
            self.assertContains(page, label)
            self.assertNotContains(page, secret)

    def test_report_expires_by_either_reset_and_the_drain_start(self):
        self.weekly_drain_report()
        checked = datetime.fromisoformat(self.report["checked_at"])
        for weekly_hours, five_hour_hours in ((2, 3), (3, 2)):
            with self.subTest(weekly=weekly_hours, five_hour=five_hour_hours):
                report = copy.deepcopy(self.report)
                reading = report["readings"][0]
                reading["weekly_drain"]["starts_at"] = (
                    checked + timedelta(hours=weekly_hours - 24)
                ).isoformat()
                reading["windows"][0]["reset_at"] = (
                    checked + timedelta(hours=weekly_hours)
                ).isoformat()
                reading["windows"][1]["reset_at"] = (
                    checked + timedelta(hours=five_hour_hours)
                ).isoformat()
                report["next_check_at"] = (
                    checked + timedelta(hours=2, seconds=1)
                ).isoformat()
                self.assertEqual(self.post(report).status_code, 400)
        reading = self.report["readings"][0]
        start = checked + timedelta(seconds=30)
        reading["windows"][0]["reset_at"] = (start + timedelta(hours=24)).isoformat()
        reading["weekly_drain"].update(starts_at=start.isoformat(), active=False)
        self.assertEqual(self.post().status_code, 400)
        self.report["next_check_at"] = start.isoformat()
        self.assertEqual(self.post().status_code, 200)

    def test_report_rejects_invalid_weekly_drain_metadata(self):
        self.weekly_drain_report()
        for key, value in (
            ("drain_at_hours", 168),
            ("drain_remaining_percent", 41),
            ("drain_remaining_percent", False),
        ):
            with self.subTest(key=key, value=value):
                report = copy.deepcopy(self.report)
                report["token_budget"][key] = value
                self.assertEqual(self.post(report).status_code, 400)
        for key, value in (
            ("active", False),
            ("starts_at", "no time"),
            ("secret", "private"),
        ):
            with self.subTest(key=key, value=value):
                report = copy.deepcopy(self.report)
                report["readings"][0]["weekly_drain"][key] = value
                self.assertEqual(self.post(report).status_code, 400)
        self.report["readings"][0]["windows"].pop()
        self.assertEqual(self.post().status_code, 400)

    def test_read_latest_requires_runner_authentication(self):
        self.assertEqual(self.client.get(reverse("runner_gates")).status_code, 401)

    def test_empty_evidence_is_explicit(self):
        response = self.client.get(reverse("runner_gates"), **self.auth)
        self.assertEqual(response.json(), {"schema_version": 1, "evidence": None})

    def test_report_is_durable_and_roundtrips(self):
        self.assertEqual(self.post().status_code, 200)
        response = self.client.get(reverse("runner_gates"), **self.auth)
        self.assertEqual(response.json()["evidence"]["report"], self.report)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_repeated_report_is_retry_safe(self):
        self.post()
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(RunnerGateEvidence.objects.count(), 1)

    def test_same_timestamp_cannot_change_evidence(self):
        self.post()
        changed = copy.deepcopy(self.report)
        changed["tasks_started"] = 1
        self.assertEqual(self.post(changed).status_code, 409)

    def test_old_retry_cannot_replace_newer_evidence(self):
        old = copy.deepcopy(self.report)
        old["checked_at"] = (timezone.now() - timedelta(minutes=5)).isoformat()
        self.post()
        self.assertEqual(self.post(old).status_code, 200)
        self.assertEqual(RunnerGateEvidence.objects.get().report, self.report)

    def test_report_does_not_expose_other_runners_evidence(self):
        self.post()
        RunnerIdentity.objects.create(
            controller_digest=token_digest(CONTROLLER_SECRET),
            name="other",
            token_digest=token_digest("other-token"),
        )
        response = self.client.get(
            reverse("runner_gates"), HTTP_AUTHORIZATION="Bearer other-token"
        )
        self.assertIsNone(response.json()["evidence"])

    def test_extra_secret_fields_are_rejected(self):
        self.report["claim_token"] = "must-not-persist"
        self.assertEqual(self.post().status_code, 400)
        self.assertFalse(RunnerGateEvidence.objects.exists())

    def test_nested_extra_secret_fields_are_rejected(self):
        self.report["readings"][0]["secret"] = "must-not-persist"
        self.assertEqual(self.post().status_code, 400)

    def test_arbitrary_blocking_text_is_rejected(self):
        self.report["reasons"] = ["provider exception secret"]
        self.assertEqual(self.post().status_code, 400)

    def test_future_check_timestamp_is_rejected(self):
        self.report["checked_at"] = (timezone.now() + timedelta(days=1)).isoformat()
        self.assertEqual(self.post().status_code, 400)

    def test_naive_timestamp_is_rejected(self):
        self.report["checked_at"] = "2026-11-16T23:00:00"
        self.assertEqual(self.post().status_code, 400)

    def test_unknown_run_is_rejected(self):
        self.report["checkpoint"] = "stage"
        self.report["run_id"] = "680ae6ae-9f9e-48d1-a0d9-6774980dc184"
        self.assertEqual(self.post().status_code, 400)

    def test_oversized_report_is_rejected(self):
        self.report["readings"][0]["windows"][0]["window_id"] = "x" * 65536
        self.assertEqual(self.post().status_code, 400)

    def test_invalid_usage_values_are_rejected(self):
        self.report["readings"][0]["windows"][0]["remaining_percent"] = 101
        self.assertEqual(self.post().status_code, 400)

    def test_null_characters_in_window_ids_are_rejected(self):
        self.report["readings"][0]["windows"][0]["window_id"] = "private\x00window"
        response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("private", response.content.decode())
        self.assertFalse(RunnerGateEvidence.objects.exists())

    def test_unpaired_surrogates_in_window_ids_are_rejected(self):
        self.report["readings"][0]["windows"][0]["window_id"] = "private\ud800window"
        response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("private", response.content.decode())
        self.assertFalse(RunnerGateEvidence.objects.exists())

    def test_window_ids_preserve_valid_unicode_and_literal_json_escapes(self):
        identity = "Weekly \U0001f600 \u00e9 " + r"\u0000"
        self.report["readings"][0]["windows"][0]["window_id"] = identity
        self.assertEqual(self.post().status_code, 200)
        evidence = RunnerGateEvidence.objects.get()
        self.assertEqual(
            evidence.report["readings"][0]["windows"][0]["window_id"], identity
        )

    def test_health_shows_reason_remaining_freshness_reset_and_boundary(self):
        self.post()
        response = self.client.get(reverse("runner_system"))
        for text in (
            "test-runner",
            "usage_reserve",
            "40% remaining",
            "Refreshed",
            "Reset",
            "Next schedule boundary",
        ):
            with self.subTest(text=text):
                self.assertContains(response, text)

    def test_health_marks_expired_reports(self):
        self.report["checked_at"] = (timezone.now() - timedelta(minutes=5)).isoformat()
        self.report["next_check_at"] = (
            timezone.now() - timedelta(minutes=4)
        ).isoformat()
        self.post()
        self.assertContains(self.client.get(reverse("runner_system")), "Report expired")

    def test_health_marks_changed_configuration(self):
        self.report["configuration_revision"] = "previous-revision"
        self.post()
        self.assertContains(
            self.client.get(reverse("runner_system")),
            "Configuration changed since this report",
        )
