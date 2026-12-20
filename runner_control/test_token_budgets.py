from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from .configuration import configuration_for_settings
from .settings_models import RunnerSettings, TokenBudget
from .test_multiple_runners import form_data


class TokenBudgetTests(TestCase):
    def budget(self, **changes):
        return TokenBudget.objects.create(name="Keep weekly reserve", **changes)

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
        self.assertEqual(budget.drain_at_hours, 0)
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
        self.assertEqual(budget.drain_at_hours, 0)

    def test_new_editor_defaults_and_explicit_zero_target(self):
        url = reverse("token_budget_add")
        response = self.client.get(url)
        form = response.context["form"]
        self.assertEqual(form["drain_at_hours"].value(), 24)
        self.assertEqual(form["drain_remaining_percent"].value(), 5)
        self.assertContains(response, "Drain tokens at")
        self.assertContains(response, "Drain target (%)")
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

    def test_runner_selects_budget_and_lists_shared_assignments(self):
        budget = self.budget()
        for name in ("First", "Second"):
            response = self.client.post(
                reverse("coding_runner_add"),
                form_data(
                    RunnerSettings(name=name),
                    token_budget=budget.pk,
                ),
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(RunnerSettings.objects.get(name=name).token_budget, budget)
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
        budget = self.budget()
        first = RunnerSettings.objects.create(name="First", token_budget=budget)
        second = RunnerSettings.objects.create(name="Second", token_budget=budget)
        other = RunnerSettings.objects.create(name="Other")
        before = [
            configuration_for_settings(runner) for runner in (first, second, other)
        ]
        self.assertTrue(before[0]["global"]["reserve_enabled"])
        for field, value in (
            ("weekly_remaining_percent", 55),
            ("drain_remaining_percent", 0),
        ):
            with self.subTest(field=field):
                setattr(budget, field, value)
                budget.save()
                after = [
                    configuration_for_settings(runner)
                    for runner in (first, second, other)
                ]
                for index in (0, 1):
                    self.assertNotEqual(
                        before[index]["revision"], after[index]["revision"]
                    )
                    self.assertEqual(
                        after[index]["global"]["token_budget"][field], value
                    )
                self.assertEqual(before[2]["revision"], after[2]["revision"])
                before = after

    def test_budget_assignment_can_be_cleared(self):
        budget = self.budget()
        runner = RunnerSettings.objects.create(name="Assigned", token_budget=budget)
        response = self.client.post(
            reverse("coding_runner_edit", args=[runner.pk]),
            form_data(runner, token_budget=""),
        )
        self.assertEqual(response.status_code, 302)
        runner.refresh_from_db()
        self.assertIsNone(runner.token_budget_id)
        self.assertFalse(
            configuration_for_settings(runner)["global"]["reserve_enabled"]
        )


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
