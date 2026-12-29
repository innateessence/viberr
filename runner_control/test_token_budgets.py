from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from credentials.models import Credential, SubscriptionLogin
from credentials.test_models import TEST_KEY

from .budget_forms import RunnerBudgetForm, TokenBudgetForm
from .deletion import delete_credential
from .settings_models import RunnerSettings, TokenBudgetEntry, set_runner_token_budgets
from .test_multiple_runners import form_data
from .test_support import verify_fixture_subscription


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class TokenBudgetTests(TestCase):
    def budget(self, name, *, window="weekly", kind="reserve", percent=40, minutes=0):
        return TokenBudgetEntry.objects.create(
            name=name,
            window=window,
            kind=kind,
            remaining_percent=percent,
            before_reset_minutes=minutes,
        )

    def subscription(self, name):
        credential = Credential(name=name, provider="codex", kind="login")
        credential.set_secret("managed-subscription-login")
        credential.save()
        return credential

    def runner_form(self, runner, **assignments):
        return {
            **form_data(runner),
            "budgets_present": "1",
            "budgets-revision": RunnerBudgetForm(runner=runner).current_revision,
            **{f"budgets-{key}": value for key, value in assignments.items()},
        }

    def test_navigation_places_budgets_after_schedules(self):
        response = self.client.get(reverse("token_budget_list"))
        self.assertContains(response, "No token budgets yet")
        html = response.content.decode()
        self.assertLess(
            html.index('href="/schedules/"'), html.index('href="/token-budgets/"')
        )

    def test_create_and_edit_a_five_hour_drain_at_a_minute_offset(self):
        form = {
            "name": "Drain five-hour window",
            "window": "five_hour",
            "kind": "drain",
            "remaining_percent": 0,
            "hours": 1,
            "minutes": 15,
        }
        response = self.client.post(reverse("token_budget_add"), form)
        entry = TokenBudgetEntry.objects.get(name=form["name"])
        url = reverse("token_budget_edit", args=[entry.pk])
        self.assertRedirects(response, url)
        self.assertEqual(entry.before_reset_minutes, 75)
        self.assertContains(
            self.client.get(reverse("token_budget_list")),
            "1h 15m before reset · 0% target",
        )

        response = self.client.post(
            url,
            {
                **form,
                "revision": TokenBudgetForm(instance=entry).current_revision,
                "name": "Keep weekly allowance",
                "kind": "reserve",
                "window": "weekly",
                "remaining_percent": 35,
                "minutes": 60,
            },
        )
        self.assertRedirects(response, url)
        entry.refresh_from_db()
        self.assertEqual(
            (
                entry.kind,
                entry.window,
                entry.remaining_percent,
                entry.before_reset_minutes,
            ),
            ("reserve", "weekly", 35, 0),
        )

    def test_reject_invalid_offset_and_percentage(self):
        base = {
            "name": "Drain",
            "kind": "drain",
            "window": "five_hour",
            "remaining_percent": 5,
        }
        for changes, field in (
            ({"hours": 5, "minutes": 0}, "hours"),
            ({"hours": 0, "minutes": 0}, "hours"),
            ({"hours": 4, "minutes": 60}, "minutes"),
            ({"minutes": 15, "remaining_percent": 110}, "remaining_percent"),
        ):
            response = self.client.post(
                reverse("token_budget_add"), {**base, **changes}
            )
            self.assertTrue(response.context["form"][field].errors)
            self.assertFalse(TokenBudgetEntry.objects.exists())

    def test_assign_multiple_drains_in_chronological_order_and_keep_other_settings(
        self,
    ):
        runner = RunnerSettings.objects.create(name="Test profile", tasks_per_turn=6)
        reserve = self.budget("Weekly reserve")
        five = self.budget("Five-hour reserve", window="five_hour", percent=10)
        early = self.budget("Starts at 24h", kind="drain", percent=10, minutes=1440)
        final = self.budget("Starts at 12h", kind="drain", percent=5, minutes=720)
        url = reverse("coding_runner_edit", args=[runner.pk])
        response = self.client.post(
            url,
            self.runner_form(
                runner,
                weekly_reserve=reserve.pk,
                weekly_drain=[final.pk, early.pk],
                five_hour_reserve=five.pk,
            ),
        )
        self.assertRedirects(response, url)
        self.assertCountEqual(runner.token_budgets.all(), [reserve, five, early, final])
        page = self.client.get(url)
        html = page.content.decode()
        self.assertLess(
            html.index("From 24h before reset"), html.index("From 12h before reset")
        )
        self.assertContains(page, "Usual reserve · 10% remaining")
        self.assertEqual(RunnerSettings.objects.get(pk=runner.pk).tasks_per_turn, 6)
        self.assertContains(
            self.client.get(reverse("token_budget_edit", args=[early.pk])), runner.name
        )

    def test_invalid_runner_field_preserves_budget_preview_without_saving(self):
        runner = RunnerSettings.objects.create(name="Before")
        reserve = self.budget("Weekly reserve")
        data = self.runner_form(runner, weekly_reserve=reserve.pk)
        data["runner-name"] = ""
        response = self.client.post(
            reverse("coding_runner_edit", args=[runner.pk]), data
        )
        self.assertContains(response, "Usual reserve · 40% remaining")
        self.assertTrue(response.context["runner_form"]["name"].errors)
        self.assertFalse(runner.token_budgets.exists())

    def test_invalid_assignment_keeps_config_and_all_existing_assignments(self):
        runner = RunnerSettings.objects.create(name="Before")
        reserve = self.budget("Weekly reserve")
        original = self.budget("Weekly drain", kind="drain", percent=10, minutes=720)
        duplicate = self.budget("Duplicate start", kind="drain", percent=5, minutes=720)
        set_runner_token_budgets(runner, [reserve, original])
        url = reverse("coding_runner_edit", args=[runner.pk])
        data = self.runner_form(
            runner, weekly_reserve=reserve.pk, weekly_drain=[original.pk, duplicate.pk]
        )
        data["runner-name"] = "After"
        response = self.client.post(url, data)
        self.assertContains(response, "Choose distinct start times for Weekly drains.")
        self.assertContains(response, "Earlier than 12h before reset · 40% reserve")
        self.assertContains(response, "From 12h before reset · 10% target")
        self.assertEqual(RunnerSettings.objects.get(pk=runner.pk).name, "Before")
        self.assertCountEqual(runner.token_budgets.all(), [reserve, original])

    def test_edit_shared_entry_checks_assignments_for_each_runner(self):
        large = self.budget("Large reserve")
        small = self.budget("Small reserve", percent=10)
        drain = self.budget("Five percent", kind="drain", percent=5, minutes=720)
        for name, reserve in (("Large profile", large), ("Small profile", small)):
            runner = RunnerSettings.objects.create(name=name)
            set_runner_token_budgets(runner, [reserve, drain])
        response = self.client.post(
            reverse("token_budget_edit", args=[drain.pk]),
            {
                "name": drain.name,
                "revision": TokenBudgetForm(instance=drain).current_revision,
                "window": drain.window,
                "kind": drain.kind,
                "remaining_percent": 15,
                "hours": 12,
            },
        )
        self.assertContains(response, "drain targets must stay at or below")
        self.assertEqual(TokenBudgetEntry.objects.get(pk=drain.pk).remaining_percent, 5)

    def test_migration_hold_requires_explicit_confirmation_and_can_clear_all_assignments(
        self,
    ):
        runner = RunnerSettings.objects.create(
            name="Review budget assignments",
            budget_conflict=True,
            budget_conflict_details=[
                {
                    "connection_id": 42,
                    "limits": [40, 0, 1440, 5],
                    "prior_conflict": False,
                },
                {"connection_id": 52, "limits": None, "prior_conflict": True},
            ],
        )
        url = reverse("coding_runner_edit", args=[runner.pk])
        page = self.client.get(url)
        self.assertContains(page, "Subscription work is on hold.")
        self.assertContains(
            page,
            "Connection #42 · 40% weekly reserve · 0% five-hour reserve · Weekly drain 24h before reset · 5% target",
        )
        self.assertContains(
            page,
            "Connection #52 · Previous limits unavailable · Previously held for a budget conflict",
        )
        self.assertRedirects(self.client.post(url, self.runner_form(runner)), url)
        runner.refresh_from_db()
        self.assertTrue(runner.budget_conflict)
        self.assertRedirects(
            self.client.post(url, self.runner_form(runner, resolve_conflict="on")), url
        )
        runner.refresh_from_db()
        self.assertFalse(runner.budget_conflict)
        self.assertEqual(runner.budget_conflict_details, [])

    def test_stale_runner_editor_cannot_overwrite_concurrent_assignment(self):
        runner = RunnerSettings.objects.create(name="Test profile")
        reserve = self.budget("Weekly reserve")
        data = self.runner_form(runner)
        set_runner_token_budgets(runner, [reserve])
        response = self.client.post(
            reverse("coding_runner_edit", args=[runner.pk]), data
        )
        self.assertContains(response, "The available budgets or assignments changed.")
        self.assertEqual(list(runner.token_budgets.all()), [reserve])

    def test_changed_budget_requires_review_before_saving_an_assignment_or_edit(self):
        runner = RunnerSettings.objects.create(
            name="Test profile", budget_conflict=True
        )
        reserve = self.budget("Weekly reserve")
        assignment = self.runner_form(
            runner, weekly_reserve=reserve.pk, resolve_conflict="on"
        )
        edit = {
            "revision": TokenBudgetForm(instance=reserve).current_revision,
            "name": reserve.name,
            "window": reserve.window,
            "kind": reserve.kind,
            "remaining_percent": 30,
        }
        reserve.remaining_percent = 0
        reserve.save()
        response = self.client.post(
            reverse("coding_runner_edit", args=[runner.pk]), assignment
        )
        self.assertContains(response, "The available budgets or assignments changed.")
        runner.refresh_from_db()
        self.assertTrue(runner.budget_conflict)
        self.assertFalse(runner.token_budgets.exists())
        response = self.client.post(
            reverse("token_budget_edit", args=[reserve.pk]), edit
        )
        self.assertContains(response, "This token budget changed.")
        self.assertEqual(
            TokenBudgetEntry.objects.get(pk=reserve.pk).remaining_percent, 0
        )

        response = self.client.post(
            reverse("token_budget_edit", args=[reserve.pk]),
            {**edit, "revision": "\x00"},
        )
        self.assertContains(response, "This token budget changed.")
        self.assertEqual(
            TokenBudgetEntry.objects.get(pk=reserve.pk).remaining_percent, 0
        )

    def test_runner_assignments_require_csrf(self):
        runner = RunnerSettings.objects.create(
            name="Test profile", budget_conflict=True
        )
        response = Client(enforce_csrf_checks=True).post(
            reverse("coding_runner_edit", args=[runner.pk]),
            self.runner_form(runner, resolve_conflict="on"),
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(RunnerSettings.objects.get(pk=runner.pk).budget_conflict)

    def test_connection_status_and_budget_labels_redact_subscription_fingerprints(self):
        original = self.subscription("Retired connection")
        pin = verify_fixture_subscription(original)
        delete_credential(original.pk)

        budget = self.budget("Budget " + pin.account)
        runner = RunnerSettings.objects.create(name="Runner " + pin.account)
        set_runner_token_budgets(runner, [budget])
        account = self.subscription("Connection " + pin.account)
        second = self.subscription("Another subscription")
        verify_fixture_subscription(account)
        login = SubscriptionLogin.objects.get(credential_id=account.pk)
        SubscriptionLogin.objects.create(
            credential_id=second.pk,
            provider=account.provider,
            account=login.account,
            account_owner=False,
            available=False,
        )
        response = self.client.get(reverse("credential_list"))
        self.assertContains(response, "Connected")
        self.assertContains(response, "Duplicate sign-in")
        for url in (
            reverse("credential_list"),
            reverse("credential_edit", args=[account.pk]),
            reverse("token_budget_list"),
            reverse("token_budget_edit", args=[budget.pk]),
            reverse("coding_runner_edit", args=[runner.pk]),
        ):
            page = self.client.get(url)
            self.assertNotContains(page, pin.account)
            self.assertNotContains(page, "Save budget selection")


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
