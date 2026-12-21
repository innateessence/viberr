from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import ProtectedError
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from credentials.models import Credential, SubscriptionLogin
from credentials.redaction import selected_credential_values
from credentials.test_models import TEST_KEY
from projects.models import Project

from .configuration import configuration_for_settings
from .deletion import delete_credential
from .models import RunnerIdentity
from .plan_presentation import present_project_names, present_workspace_payload
from .settings_models import RunnerSchedule, RunnerSettings, TokenBudget
from .test_multiple_runners import form_data
from .test_support import (
    approve_test_project,
    provision_test_profile,
    verify_fixture_subscription,
)


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class TokenBudgetTests(TestCase):
    def budget(self, **changes):
        return TokenBudget.objects.create(name="Keep weekly reserve", **changes)

    def connection(self, name, provider="codex", **fields):
        kind = "token" if provider == "github" else "login"
        credential = Credential(name=name, provider=provider, kind=kind, **fields)
        credential.set_secret(
            "fixture-token" if kind == "token" else "managed-subscription-login"
        )
        credential.save()
        return credential

    def test_navigation_places_budgets_after_schedules(self):
        response = self.client.get(reverse("token_budget_list"))
        self.assertContains(response, 'href="/token-budgets/" aria-current="page"')
        content = response.content.decode()
        self.assertLess(
            content.index('href="/schedules/"'), content.index('href="/token-budgets/"')
        )
        self.assertContains(response, "No token budgets yet")

    def test_create_and_edit_reusable_budget(self):
        response = self.client.post(
            reverse("token_budget_add"),
            {
                "name": "Weekly reserve",
                "weekly_remaining_percent": 40,
                "five_hour_remaining_percent": 0,
            },
        )
        budget = TokenBudget.objects.get(name="Weekly reserve")
        self.assertRedirects(response, reverse("token_budget_edit", args=[budget.pk]))
        self.assertEqual(budget.weekly_remaining_percent, 40)
        self.assertEqual(budget.five_hour_remaining_percent, 0)
        self.assertEqual(budget.drain_at_hours, 24)
        self.client.post(
            reverse("token_budget_edit", args=[budget.pk]),
            {
                "name": "Weekly reserve",
                "weekly_remaining_percent": 20,
                "five_hour_remaining_percent": 10,
            },
        )
        budget.refresh_from_db()
        self.assertEqual(
            (budget.weekly_remaining_percent, budget.five_hour_remaining_percent),
            (20, 10),
        )
        self.assertEqual(budget.drain_at_hours, 24)

    def test_new_editor_defaults_and_explicit_zero_target(self):
        url = reverse("token_budget_add")
        response = self.client.get(url)
        form = response.context["form"]
        self.assertEqual(form["drain_at_hours"].value(), 24)
        self.assertEqual(form["drain_remaining_percent"].value(), 5)
        self.assertContains(response, "Drain tokens at")
        self.assertContains(response, "Drain target (%)")
        html = response.content.decode()
        self.assertLess(
            html.index("5-hour reserve (%)"),
            html.index("<legend>Weekly drain</legend>"),
        )
        data = {
            "name": "Use all weekly usage",
            "weekly_remaining_percent": 10,
            "five_hour_remaining_percent": 20,
            "drain_at_hours": 24,
            "drain_remaining_percent": 0,
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        budget = TokenBudget.objects.get(name=data["name"])
        self.assertEqual(
            (budget.drain_at_hours, budget.drain_remaining_percent), (24, 0)
        )
        self.assertContains(
            self.client.get(reverse("token_budget_list")),
            "24h before reset · 0% target",
        )

    def test_legacy_edit_preserves_drain_and_partial_edit_cannot_enable_it(self):
        budget = self.budget(drain_at_hours=20, drain_remaining_percent=10)
        url = reverse("token_budget_edit", args=[budget.pk])
        data = {
            "name": budget.name,
            "weekly_remaining_percent": 20,
            "five_hour_remaining_percent": 0,
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        budget.refresh_from_db()
        self.assertEqual(
            (budget.drain_at_hours, budget.drain_remaining_percent), (20, 10)
        )
        self.assertContains(
            self.client.post(url, {**data, "drain_at_hours": ""}),
            "Enter hours before reset",
        )
        self.assertContains(
            self.client.post(url, {**data, "drain_remaining_percent": ""}),
            "Enter a weekly drain target",
        )
        self.assertEqual(
            self.client.post(
                url, {**data, "drain_at_hours": 0, "weekly_remaining_percent": 0}
            ).status_code,
            302,
        )
        self.assertContains(
            self.client.post(url, {**data, "drain_at_hours": 24}),
            "Enter a weekly drain target",
        )
        budget.refresh_from_db()
        self.assertEqual(
            (budget.drain_at_hours, budget.drain_remaining_percent), (0, 10)
        )

    def test_drain_field_bounds_and_active_target_validation(self):
        for field, value in (
            ("drain_at_hours", -1),
            ("drain_at_hours", 168),
            ("drain_remaining_percent", -1),
            ("drain_remaining_percent", 101),
            ("drain_remaining_percent", 41),
        ):
            with (
                self.subTest(field=field, value=value),
                self.assertRaises(ValidationError),
            ):
                self.budget(**{field: value})
        budget = self.budget(drain_at_hours=167, drain_remaining_percent=40)
        self.assertEqual(budget.drain_at_hours, 167)

    def test_partial_save_cannot_enable_drain_with_outdated_weekly_reserve(self):
        budget = self.budget(drain_at_hours=0)
        TokenBudget.objects.filter(pk=budget.pk).update(weekly_remaining_percent=0)
        budget.drain_at_hours = 24
        with self.assertRaises(IntegrityError), transaction.atomic():
            budget.save(update_fields=["drain_at_hours"])
        budget.refresh_from_db()
        self.assertEqual(budget.drain_at_hours, 0)

    def test_percentages_must_be_between_zero_and_one_hundred(self):
        for field in ("weekly_remaining_percent", "five_hour_remaining_percent"):
            for value in (-1, 101):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaises(ValidationError),
                ):
                    self.budget(**{field: value})

    def test_connections_select_shared_budget_and_link_to_editor(self):
        budget = self.budget()
        for name, provider in (
            ("First subscription", "codex"),
            ("Second subscription", "claude"),
        ):
            credential = self.connection(name, provider)
            url = reverse("credential_budget", args=[credential.pk])
            response = self.client.post(url, {"token_budget": budget.pk})
            self.assertEqual(response.status_code, 302)
            credential.refresh_from_db()
            self.assertEqual(credential.token_budget, budget)
            self.assertContains(self.client.get(response.url), "Edit selected budget")
        response = self.client.get(reverse("token_budget_list"))
        self.assertContains(response, "First")
        self.assertContains(response, "Second")
        self.assertContains(response, "40%")
        self.assertContains(response, "0%")
        self.assertContains(
            self.client.get(reverse("token_budget_edit", args=[budget.pk])), "First"
        )
        with self.assertRaises(ProtectedError):
            budget.delete()

    def test_shared_edit_changes_only_assigned_configuration_revisions(self):
        shared = self.budget()
        other = TokenBudget.objects.create(name="Independent reserve")
        runners = []
        for name, provider, budget in (
            ("First", "codex", shared),
            ("Second", "claude", shared),
            ("Independent", "codex", other),
        ):
            credential = self.connection(
                f"{name} subscription", provider, token_budget=budget
            )
            verify_fixture_subscription(credential)
            identity = RunnerIdentity.objects.create(name=f"{name.lower()}-budget")
            profile = provision_test_profile(identity, account=credential)
            approve_test_project(
                Project.objects.create(
                    name=name,
                    repository_url=f"https://github.com/example/{name.lower()}",
                ),
                profile,
                publish_prs=True,
            )
            runners.append(profile)

        before = [configuration_for_settings(runner) for runner in runners]
        self.assertEqual(
            [document["accounts"][0]["token_budget"]["id"] for document in before],
            [shared.pk, shared.pk, other.pk],
        )
        data = {
            "name": shared.name,
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 0,
            "drain_at_hours": 24,
            "drain_remaining_percent": 5,
        }
        url = reverse("token_budget_edit", args=[shared.pk])
        for field, value in (
            ("weekly_remaining_percent", 55),
            ("five_hour_remaining_percent", 10),
            ("drain_at_hours", 12),
            ("drain_remaining_percent", 0),
        ):
            with self.subTest(field=field):
                data[field] = value
                self.assertRedirects(self.client.post(url, data), url)
                after = [configuration_for_settings(runner) for runner in runners]
                for previous, current in zip(before[:2], after[:2]):
                    self.assertNotEqual(previous["revision"], current["revision"])
                    self.assertEqual(
                        current["accounts"][0]["token_budget"],
                        {"id": shared.pk, **data},
                    )
                self.assertEqual(after[2], before[2])
                before = after

    def test_conflict_requires_explicit_selection_and_allows_clearing(self):
        budget = self.budget()
        credential = self.connection("Migrated subscription", budget_conflict=True)
        edit = reverse("credential_edit", args=[credential.pk])
        select = reverse("credential_budget", args=[credential.pk])
        self.assertContains(
            self.client.get(edit), "Earlier runner settings assigned different budgets"
        )
        self.assertEqual(
            self.client.post(edit, {"name": "Renamed subscription"}).status_code, 302
        )
        for data in (
            {},
            {"token_budget": "choose-budget"},
            {"token_budget": "9999"},
            {"token_budget": ["", str(budget.pk)]},
        ):
            with self.subTest(data=data):
                self.assertContains(
                    self.client.post(select, data),
                    "Earlier runner settings assigned different budgets",
                )
                credential.refresh_from_db()
                self.assertTrue(credential.budget_conflict)
                self.assertIsNone(credential.token_budget_id)
        self.assertEqual(
            self.client.post(select, {"token_budget": budget.pk}).status_code, 302
        )
        credential.refresh_from_db()
        self.assertFalse(credential.budget_conflict)
        self.assertEqual(credential.token_budget, budget)
        self.assertEqual(
            self.client.post(edit, {"name": "Renamed again"}).status_code, 302
        )
        credential.refresh_from_db()
        self.assertEqual(credential.token_budget, budget)
        self.assertEqual(
            self.client.post(select, {"token_budget": ""}).status_code, 302
        )
        credential.refresh_from_db()
        self.assertIsNone(credential.token_budget_id)

    def test_budget_selector_rejects_non_subscription_and_revoked_connections(self):
        budget = self.budget()
        token = self.connection("GitHub access", "github")
        revoked = self.connection("Old subscription")
        revoked.revoke()
        for credential in (token, revoked):
            with self.subTest(credential=credential):
                self.assertNotContains(
                    self.client.get(reverse("credential_edit", args=[credential.pk])),
                    "Save budget selection",
                )
                self.assertEqual(
                    self.client.post(
                        reverse("credential_budget", args=[credential.pk]),
                        {"token_budget": budget.pk},
                    ).status_code,
                    404,
                )

    def test_budget_selection_requires_csrf(self):
        credential = self.connection("Budgeted subscription", budget_conflict=True)
        url = reverse("credential_budget", args=[credential.pk])
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.post(url, {"token_budget": ""}).status_code, 403)
        credential.refresh_from_db()
        self.assertTrue(credential.budget_conflict)

    def test_subscription_status_and_private_account_redaction(self):
        fingerprint = "42" * 32
        budget = self.budget()
        active = self.connection("Active " + fingerprint, token_budget=budget)
        duplicate = self.connection("Duplicate")
        self.connection("Needs login")
        for credential in (active, duplicate):
            SubscriptionLogin.objects.create(
                credential_id=credential.pk,
                provider=credential.provider,
                account=fingerprint,
                account_owner=credential == active,
                available=credential == active,
            )
        connections = self.client.get(reverse("credential_list"))
        self.assertContains(connections, "Connected")
        self.assertContains(connections, "Duplicate sign-in")
        self.assertContains(connections, "Unverified")
        for response in (
            connections,
            self.client.get(reverse("credential_edit", args=[active.pk])),
            self.client.get(reverse("token_budget_edit", args=[budget.pk])),
            self.client.get(reverse("token_budget_list")),
        ):
            self.assertNotContains(response, fingerprint)

    def test_labels_redact_fingerprint_retained_after_permanent_delete(self):
        original = self.connection("Retired connection")
        pin = verify_fixture_subscription(original)
        delete_credential(original.pk)
        self.assertFalse(Credential.all_objects.filter(pk=original.pk).exists())
        self.assertEqual(
            SubscriptionLogin.objects.get(credential_id=original.pk).account,
            pin.account,
        )
        budget = TokenBudget.objects.create(name="Budget " + pin.account)
        connection = self.connection("Connection " + pin.account, token_budget=budget)
        for url in (
            reverse("credential_list"),
            reverse("credential_edit", args=[connection.pk]),
            reverse("token_budget_list"),
            reverse("token_budget_edit", args=[budget.pk]),
        ):
            self.assertNotContains(self.client.get(url), pin.account)
        safe, error = present_workspace_payload("Workspace " + pin.account)
        self.assertFalse(error)
        self.assertNotIn(pin.account, safe)
        self.assertNotIn(
            pin.account, present_project_names({1: "Project " + pin.account})[1]
        )
        self.assertNotIn(pin.account, selected_credential_values({connection.pk}))

    def test_runner_edit_preserves_schedule_limit_and_subscription_policy(self):
        budget = self.budget()
        connection = self.connection("Shared account", token_budget=budget)
        schedule = RunnerSchedule.objects.create(
            name="Weekdays",
            schedule_mode="windows",
            windows=[{"days": [0, 2], "start": "07:00", "end": "19:00"}],
        )
        runner = RunnerSettings.objects.create(
            name="Assigned",
            schedule=schedule,
            tasks_per_window=12,
            implementation_backend="codex",
            implementation_credential=connection,
        )
        url = reverse("coding_runner_edit", args=[runner.pk])
        response = self.client.get(url)
        for field in (
            "token_budget",
            "reserve_enabled",
            "minimum_remaining_usage_percent",
        ):
            self.assertNotIn(field, response.context["runner_form"].fields)
        response = self.client.post(
            url,
            form_data(
                runner,
                name="Renamed runner",
                token_budget="",
                reserve_enabled="on",
                minimum_remaining_usage_percent=55,
            ),
        )
        self.assertEqual(response.status_code, 302)
        runner.refresh_from_db()
        schedule.refresh_from_db()
        connection.refresh_from_db()
        self.assertEqual(runner.schedule_id, schedule.pk)
        self.assertEqual(runner.tasks_per_window, 12)
        self.assertEqual(
            schedule.windows, [{"days": [0, 2], "start": "07:00", "end": "19:00"}]
        )
        self.assertEqual(connection.token_budget_id, budget.pk)


class WeeklyDrainMigrationTests(TransactionTestCase):
    def test_upgrade_disables_drain_for_existing_budgets(self):
        before = [("runner_control", "0003_findingdismissal")]
        after = [("runner_control", "0004_tokenbudget_weekly_drain")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        legacy = executor.loader.project_state(before).apps.get_model(
            "runner_control", "TokenBudget"
        )
        saved = legacy.objects.create(name="Legacy", weekly_remaining_percent=0)
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        upgraded = executor.loader.project_state(after).apps.get_model(
            "runner_control", "TokenBudget"
        )
        migrated = upgraded.objects.get(pk=saved.pk)
        self.assertEqual(
            (migrated.drain_at_hours, migrated.drain_remaining_percent), (0, 5)
        )
        self.assertEqual(upgraded.objects.create(name="New").drain_at_hours, 24)
