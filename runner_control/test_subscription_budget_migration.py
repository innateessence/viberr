from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class SubscriptionBudgetMigrationTests(TransactionTestCase):
    before = [
        ("credentials", "0004_subscriptionlogin"),
        ("projects", "0009_project_file_issues"),
        ("runner_control", "0005_runnersettings_task_models"),
    ]
    after = [("runner_control", "0006_subscription_budgets")]

    def setUp(self):
        executor = MigrationExecutor(connection)
        self.leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(self.leaves))
        executor.migrate(self.before)
        self.old = executor.loader.project_state(self.before).apps
        self.old.get_model("runner_control", "RunnerSchedule").objects.get_or_create(
            pk=1, defaults={"name": "Always on"}
        )

    def upgrade(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        return executor.loader.project_state(self.after).apps

    def subscription(self, name, *, provider="codex", account=""):
        credential = self.old.get_model("credentials", "Credential").objects.create(
            name=name,
            provider=provider,
            kind="login",
            encrypted_payload="legacy-reference",
        )
        if account:
            self.old.get_model("credentials", "SubscriptionLogin").objects.create(
                credential_id=credential.pk,
                provider=provider,
                account=account,
                available=True,
            )
        return credential

    def test_upgrade_preserves_unambiguous_disabled_profile_overrides_and_reserves(
        self,
    ):
        original = self.subscription("Primary Codex", account="a" * 64)
        overridden = self.subscription("Project Codex")
        legacy = self.subscription("Legacy Claude", provider="claude")
        untouched = self.subscription("No assigned reserve")
        schedule = self.old.get_model(
            "runner_control", "RunnerSchedule"
        ).objects.create(
            name="Pacific mornings",
            schedule_mode="windows",
            timezone="America/Los_Angeles",
            windows=[{"days": list(range(7)), "start": "03:00", "end": "10:00"}],
        )
        budget = self.old.get_model("runner_control", "TokenBudget").objects.create(
            name="24 hours to 5 percent",
            weekly_remaining_percent=40,
            five_hour_remaining_percent=0,
            drain_at_hours=24,
            drain_remaining_percent=5,
        )
        runners = self.old.get_model("runner_control", "RunnerSettings").objects
        profile = runners.create(
            name="Disabled primary",
            enabled=False,
            schedule_id=schedule.pk,
            tasks_per_window=1,
            implementation_model="gpt-6.2-sol",
            review_model="gpt-6.3-astra",
            analysis_model="gpt-6.3-astra",
            implementation_backend="codex",
            implementation_credential_id=original.pk,
            token_budget_id=budget.pk,
            reserve_enabled=True,
            minimum_remaining_usage_percent=90,
        )
        runners.create(
            name="Shared primary",
            enabled=True,
            implementation_backend="codex",
            implementation_credential_id=original.pk,
            token_budget_id=budget.pk,
        )
        runners.create(
            name="Legacy reserve",
            reserve_enabled=True,
            minimum_remaining_usage_percent=0,
            implementation_backend="claude",
            implementation_credential_id=legacy.pk,
        )
        project = self.old.get_model("projects", "Project").objects.create(
            name="Project override",
            repository_url="https://github.com/fixture/override",
        )
        self.old.get_model("runner_control", "ProjectRunnerSettings").objects.create(
            project_id=project.pk,
            overrides={
                "implementation_credential_id": {
                    "mode": "replace",
                    "value": overridden.pk,
                }
            },
        )
        self.old.get_model("credentials", "APISettings").objects.create(
            auto_sync_interval_seconds=60
        )

        upgraded = self.upgrade()
        credentials = upgraded.get_model("credentials", "Credential").objects
        for reference in (original.pk, overridden.pk):
            selected = credentials.get(pk=reference)
            self.assertFalse(selected.budget_conflict)
            self.assertEqual(selected.token_budget_id, budget.pk)
        self.assertIsNone(credentials.get(pk=untouched.pk).token_budget_id)
        converted = credentials.get(pk=legacy.pk).token_budget
        self.assertEqual(
            (
                converted.weekly_remaining_percent,
                converted.five_hour_remaining_percent,
                converted.drain_at_hours,
            ),
            (0, 0, 0),
        )
        self.assertTrue(
            upgraded.get_model("credentials", "SubscriptionLogin")
            .objects.get(pk=original.pk)
            .account_owner
        )
        after = upgraded.get_model("runner_control", "RunnerSettings").objects.get(
            pk=profile.pk
        )
        self.assertEqual(
            (after.enabled, after.tasks_per_window, after.schedule_id),
            (False, 1, schedule.pk),
        )
        self.assertEqual(
            (after.implementation_model, after.review_model, after.analysis_model),
            ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-astra"),
        )
        self.assertEqual(after.schedule.timezone, "America/Los_Angeles")
        self.assertEqual(
            after.schedule.windows,
            [{"days": list(range(7)), "start": "03:00", "end": "10:00"}],
        )
        self.assertEqual(
            upgraded.get_model("credentials", "APISettings")
            .objects.get()
            .auto_sync_interval_seconds,
            60,
        )

    def test_conflicting_profiles_and_legacy_duplicate_accounts_are_held(self):
        first = self.subscription("First connection", account="a" * 64)
        duplicate = self.subscription("Duplicate connection", account="a" * 64)
        independent = self.subscription("Independent connection", account="b" * 64)
        conflict = self.subscription("Different policies for one connection")
        budgets = self.old.get_model("runner_control", "TokenBudget").objects
        disabled = budgets.create(name="Disabled drain", drain_at_hours=0)
        drain = budgets.create(
            name="Drain to zero", drain_at_hours=12, drain_remaining_percent=0
        )
        profiles = self.old.get_model("runner_control", "RunnerSettings").objects
        for label, subscription, budget in (
            ("First", first, disabled),
            ("Duplicate", duplicate, drain),
            ("Unambiguous", independent, drain),
            ("Selected", conflict, disabled),
            ("Explicitly unbudgeted", conflict, None),
        ):
            profiles.create(
                name=label,
                implementation_backend="codex",
                implementation_credential_id=subscription.pk,
                token_budget_id=budget.pk if budget else None,
            )

        upgraded = self.upgrade()
        credentials = upgraded.get_model("credentials", "Credential").objects
        for reference in (first.pk, duplicate.pk, conflict.pk):
            selected = credentials.get(pk=reference)
            self.assertTrue(selected.budget_conflict)
            self.assertIsNone(selected.token_budget_id)
        safe = credentials.get(pk=independent.pk)
        self.assertFalse(safe.budget_conflict)
        self.assertEqual(
            (
                safe.token_budget.drain_at_hours,
                safe.token_budget.drain_remaining_percent,
            ),
            (12, 0),
        )
        logins = upgraded.get_model("credentials", "SubscriptionLogin").objects
        self.assertFalse(
            logins.filter(pk__in=[first.pk, duplicate.pk], account_owner=True).exists()
        )
        self.assertTrue(logins.get(pk=independent.pk).account_owner)
