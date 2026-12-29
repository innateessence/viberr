from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project
from viberr_runner.token_budgets import subscription_limits

from .configuration import shared_configuration
from .gate_models import RunnerGateEvidence
from .models import RunnerIdentity
from .settings_models import RunnerSettings, TokenBudgetEntry, set_runner_token_budgets
from .test_support import (
    approve_test_project,
    provision_test_profile,
    verify_fixture_subscription,
)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ActivityBudgetTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.checked = self.now - timedelta(seconds=30)
        latest = self.now - timedelta(seconds=5)
        reset = self.now + timedelta(hours=3)
        reserve = TokenBudgetEntry.objects.create(
            name="Usual limit", kind="reserve", window="weekly", remaining_percent=40
        )
        drain = TokenBudgetEntry.objects.create(
            name="Use weekly allowance",
            kind="drain",
            window="weekly",
            remaining_percent=0,
            before_reset_minutes=1440,
        )
        credential = Credential(name="Shared account", provider="codex", kind="login")
        credential.set_secret("managed-subscription-login")
        credential.save()
        verify_fixture_subscription(credential)
        identity = RunnerIdentity.objects.create(
            name="Fixture runner", token_digest="a" * 64
        )
        settings = provision_test_profile(identity, account=credential)
        set_runner_token_budgets(settings, [reserve, drain])
        self.project = approve_test_project(
            Project.objects.create(
                name="Activity fixture",
                repository_url="https://github.com/example/activity",
            ),
            settings,
            publish_prs=True,
        )
        self.settings = settings
        configuration = shared_configuration(identity)["profiles"][0]
        reading = {
            "backend": "codex",
            "credential_id": credential.pk,
            "status": "ready",
            "token_budget": configuration["accounts"][0]["token_budget"],
            "windows": [
                {
                    "window_id": name,
                    "remaining_percent": remaining,
                    "observed_at": (self.checked + timedelta(seconds=1)).isoformat(),
                    "reset_at": expiration.isoformat(),
                    "unit": "percent",
                    "status": "ready",
                }
                for name, remaining, expiration in (
                    ("weekly", 23, reset),
                    ("five_hour", 70, self.now + timedelta(hours=1)),
                )
            ],
            "window_limits": {},
        }
        reading["window_limits"] = {
            key: subscription_limits(reading["token_budget"], key, self.checked, end)
            for key, end in (
                ("weekly", reset),
                ("five_hour", self.now + timedelta(hours=1)),
            )
        }
        self.evidence = RunnerGateEvidence.objects.create(
            runner=identity,
            checked_at=latest,
            report={
                "schema_version": 2,
                "checkpoint": "idle",
                "allowed": False,
                "run_id": None,
                "checked_at": latest.isoformat(),
                "next_check_at": latest.isoformat(),
                "configuration_revision": configuration["revision"],
                "readings": [],
                "account_readings": [
                    {
                        "reading": reading,
                        "checked_at": self.checked.isoformat(),
                        "configuration_revision": configuration["revision"],
                    }
                ],
            },
        )
        clock = patch(
            "runner_control.plan_presentation.timezone.now", return_value=self.now
        )
        clock.start()
        self.addCleanup(clock.stop)

    def test_activity_keeps_fresh_reading_after_other_or_empty_checkpoint(self):
        other = Credential(name="Other account", provider="claude", kind="login")
        other.set_secret("managed-subscription-login")
        other.save()
        unrelated = {
            "backend": "claude",
            "credential_id": other.pk,
            "status": "unavailable",
            "token_budget": None,
            "windows": [],
        }
        for latest in ([], [unrelated]):
            with self.subTest(latest=latest):
                self.evidence.report["readings"] = latest
                self.evidence.save(update_fields=["report"])
                activity = self.client.get(reverse("runner_activity"))
                self.assertContains(
                    activity, "Weekly drain active · 23% remaining · 0% target"
                )
                [reading] = activity.context["drain_reports"][0].activity_readings
                self.assertEqual(reading["activity_checked_at"], self.checked)
                health = self.client.get(reverse("runner_system"))
                self.assertNotContains(health, "Shared account")
                self.assertContains(
                    health,
                    "No participating allowance readings reported.",
                )
                self.assertNotContains(health, other.name)

    def test_retained_allowance_requires_the_revision_of_a_profile_using_that_account(
        self,
    ):
        second = Credential(
            name="Second profile account",
            provider="codex",
            kind="login",
        )
        second.set_secret("managed-subscription-login")
        second.save()
        verify_fixture_subscription(second)
        values = RunnerSettings.objects.values().get(pk=self.settings.pk)
        values.pop("id")
        values.update(name="Second profile", implementation_credential_id=second.pk)
        alternate = RunnerSettings.objects.create(**values)
        set_runner_token_budgets(alternate, list(self.settings.token_budgets.all()))
        approve_test_project(self.project, alternate, publish_prs=True)
        profiles = {
            profile["runner_configuration_id"]: profile
            for profile in shared_configuration(self.evidence.runner)["profiles"]
        }
        first_revision = profiles[self.settings.pk]["revision"]
        second_revision = profiles[alternate.pk]["revision"]
        [first] = self.evidence.report["account_readings"]
        second_entry = deepcopy(first)
        second_entry["reading"]["credential_id"] = second.pk
        second_entry["reading"]["windows"][0]["remaining_percent"] = 31
        second_entry["configuration_revision"] = second_revision
        first["configuration_revision"] = second_revision
        self.evidence.report["configuration_revision"] = second_revision
        self.evidence.report["account_readings"] = [first, second_entry]
        self.evidence.save(update_fields=["report"])
        wrong_profile = self.client.get(reverse("runner_activity"))
        self.assertNotContains(wrong_profile, "Weekly drain active · 23% remaining")
        self.assertContains(wrong_profile, "Weekly drain active · 31% remaining")

        first["configuration_revision"] = first_revision
        self.evidence.save(update_fields=["report"])
        correct_profiles = self.client.get(reverse("runner_activity"))
        self.assertContains(
            correct_profiles, "Weekly drain active · 23% remaining", count=1
        )
        self.assertContains(
            correct_profiles, "Weekly drain active · 31% remaining", count=1
        )

    def test_shared_account_targets_remain_specific_to_each_runner(self):
        values = RunnerSettings.objects.values().get(pk=self.settings.pk)
        values.pop("id")
        values["name"] = "Conserve allowance"
        alternate = RunnerSettings.objects.create(**values)
        reserve = self.settings.token_budgets.get(kind="reserve")
        set_runner_token_budgets(alternate, [reserve])
        approve_test_project(self.project, alternate, publish_prs=True)
        configs = {
            row["runner_configuration_id"]: row
            for row in shared_configuration(self.evidence.runner)["profiles"]
        }
        [first] = self.evidence.report["account_readings"]
        second = deepcopy(first)
        first["configuration_revision"] = configs[self.settings.pk]["revision"]
        second["configuration_revision"] = configs[alternate.pk]["revision"]
        second_reading = second["reading"]
        second_reading["token_budget"] = configs[alternate.pk]["accounts"][0][
            "token_budget"
        ]
        second_reading["status"] = second_reading["windows"][0]["status"] = "reserve"
        second_reading["window_limits"]["weekly"].update(
            target_percent=40, drain_active=False
        )
        self.evidence.report["account_readings"] = [first, second]
        self.evidence.save(update_fields=["report"])
        for route in (reverse("runner_activity"), "/"):
            with self.subTest(route=route):
                page = self.client.get(route)
                self.assertContains(
                    page, "Weekly drain active · 23% remaining · 0% target"
                )
                self.assertContains(
                    page,
                    "Weekly reserve · 23% remaining · 40% target · Waiting at or below target",
                )
                self.assertContains(page, "Conserve allowance")

        later = self.checked + timedelta(seconds=10)
        second["checked_at"] = later.isoformat()
        second_reading["windows"][0].update(
            remaining_percent=20, observed_at=later.isoformat()
        )
        self.evidence.save(update_fields=["report"])
        for route in (reverse("runner_activity"), "/"):
            with self.subTest(later_observation=route):
                page = self.client.get(route)
                self.assertNotContains(page, "23% remaining")
                self.assertContains(page, "Weekly reserve · 20% remaining · 40% target")
                self.assertContains(page, "Waiting for fresh usage readings.")

    def test_activity_hides_expired_or_mismatched_retained_usage(self):
        original = deepcopy(self.evidence.report)
        for case in (
            "revision",
            "checked",
            "observed",
            "future",
            "reset",
            "start",
            "suppression",
        ):
            with self.subTest(case=case):
                self.evidence.report = deepcopy(original)
                [entry] = self.evidence.report["account_readings"]
                reading = entry["reading"]
                weekly, five_hour = reading["windows"]
                if case == "revision":
                    entry["configuration_revision"] = "a" * 64
                elif case == "checked":
                    entry["checked_at"] = (self.now - timedelta(minutes=5)).isoformat()
                    weekly["observed_at"] = five_hour["observed_at"] = entry[
                        "checked_at"
                    ]
                elif case == "observed":
                    weekly["observed_at"] = (
                        self.now - timedelta(minutes=5)
                    ).isoformat()
                elif case == "future":
                    weekly["observed_at"] = (
                        self.now + timedelta(seconds=1)
                    ).isoformat()
                elif case == "reset":
                    five_hour["reset_at"] = self.now.isoformat()
                elif case == "start":
                    weekly["reset_at"] = (self.now + timedelta(hours=24)).isoformat()
                    reading["window_limits"]["weekly"].update(
                        drain_active=False, next_change_at=self.now.isoformat()
                    )
                else:
                    reading["window_limits"]["weekly"].update(
                        drain_active=False,
                        suppressed_until=self.now.isoformat(),
                        next_change_at=self.now.isoformat(),
                    )
                self.evidence.save(update_fields=["report"])
                page = self.client.get(reverse("runner_activity"))
                message = (
                    "Budget changed. Waiting for a new report."
                    if case == "revision"
                    else "Waiting for fresh usage readings."
                )
                self.assertContains(page, message)
                if case == "reset":
                    self.assertContains(page, "Weekly drain active")
                    self.assertNotContains(page, "Five-hour reserve")
                else:
                    self.assertNotContains(page, "Weekly drain active")
                self.assertNotContains(page, "Allowance increased")
