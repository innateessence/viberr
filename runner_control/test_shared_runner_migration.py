from uuid import uuid4

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class SharedRunnerMigrationTests(TransactionTestCase):
    before = [("runner_control", "0006_subscription_budgets")]
    after = [("runner_control", "0007_shared_runner_turns")]

    def setUp(self):
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(self.before)
        self.legacy = executor.loader.project_state(self.before).apps
        self.legacy.get_model("runner_control", "RunnerSchedule").objects.get_or_create(
            pk=1, defaults={"name": "Always on"}
        )

    def upgrade(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        return executor.loader.project_state(self.after).apps

    def test_upgrade_pauses_processing_preserves_dormant_profile_and_historical_cap(
        self,
    ):
        profiles = self.legacy.get_model("runner_control", "RunnerSettings").objects
        identities = self.legacy.get_model("runner_control", "RunnerIdentity").objects
        schedule = self.legacy.get_model(
            "runner_control", "RunnerSchedule"
        ).objects.get(pk=1)
        original = identities.create(
            name="legacy-controller",
            token_digest="a" * 64,
            controller_digest="b" * 64,
        )
        dormant = profiles.create(
            name="Unassigned", enabled=False, schedule_id=schedule.pk
        )
        configured = profiles.create(
            name="Assigned",
            identity_id=original.pk,
            enabled=True,
            schedule_id=schedule.pk,
            implementation_model="gpt-6.2-sol",
            review_model="gpt-6.3-astra",
            analysis_model="gpt-6.3-astra",
            tasks_per_window=1,
            polling_interval_seconds=60,
        )
        historical = self.legacy.get_model("runner_control", "Run").objects.create(
            id=uuid4(),
            runner_id=original.pk,
            state="completed",
            configuration_snapshot={
                "runner_configuration_id": configured.pk,
                "global": {"tasks_per_window": 1},
            },
        )
        credentials = self.legacy.get_model("credentials", "APISettings").objects
        credentials.update_or_create(pk=1, defaults={"auto_sync_interval_seconds": 60})

        apps = self.upgrade()
        upgraded = apps.get_model("runner_control", "RunnerSettings").objects
        first = upgraded.order_by("priority", "pk").first()
        self.assertEqual(first.pk, configured.pk)
        self.assertEqual(first.identity_id, original.pk)
        self.assertFalse(first.enabled)
        self.assertIsNone(first.tasks_per_turn)
        self.assertEqual(first.schedule_id, schedule.pk)
        self.assertEqual(first.implementation_model, configured.implementation_model)
        self.assertEqual(first.review_model, configured.review_model)
        self.assertEqual(first.analysis_model, configured.analysis_model)
        self.assertEqual(first.polling_interval_seconds, 60)
        self.assertEqual(upgraded.get(pk=dormant.pk).identity_id, None)
        self.assertFalse(upgraded.filter(enabled=True).exists())
        runner = apps.get_model("runner_control", "RunnerIdentity").objects.get(
            pk=original.pk
        )
        self.assertEqual(runner.controller_digest, original.controller_digest)
        self.assertEqual(runner.ordinary_turn, {})
        self.assertEqual(runner.drain_turn, {})
        run = apps.get_model("runner_control", "Run").objects.get(pk=historical.pk)
        self.assertEqual(run.configuration_snapshot, historical.configuration_snapshot)
        self.assertEqual(
            apps.get_model("credentials", "APISettings")
            .objects.get(pk=1)
            .auto_sync_interval_seconds,
            60,
        )

    def test_ambiguous_bindings_are_disabled_without_reattaching_profiles(self):
        profiles = self.legacy.get_model("runner_control", "RunnerSettings").objects
        identities = self.legacy.get_model("runner_control", "RunnerIdentity").objects
        bindings = {}
        for index in range(2):
            identity = identities.create(name=f"legacy-{index}")
            profile = profiles.create(
                name=f"Profile {index}", identity_id=identity.pk, enabled=True
            )
            bindings[profile.pk] = identity.pk
        apps = self.upgrade()
        upgraded = apps.get_model("runner_control", "RunnerSettings").objects.filter(
            pk__in=bindings
        )
        self.assertEqual(dict(upgraded.values_list("pk", "identity_id")), bindings)
        self.assertFalse(upgraded.filter(enabled=True).exists())
        self.assertEqual(len(set(upgraded.values_list("priority", flat=True))), 1)
