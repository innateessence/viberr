from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .configuration import configuration_document
from .models import Run, RunnerIdentity


class TaskRouteMigrationTests(TransactionTestCase):
    before = [("runner_control", "0007_shared_runner_turns")]
    after = [("runner_control", "0008_task_routes")]

    def test_upgrade_preserves_models_project_account_and_active_slot(self):
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        # Newer credential migrations require the window-budget runner schema.
        other = [
            node for node in leaves if node[0] not in {"credentials", "runner_control"}
        ]
        other.append(("credentials", "0005_subscription_budgets"))
        executor.migrate([*other, *self.before])
        old = executor.loader.project_state([*other, *self.before]).apps
        credential_model = old.get_model("credentials", "Credential")
        first = credential_model.objects.create(
            name="Profile Codex", provider="codex", kind="login"
        )
        second = credential_model.objects.create(
            name="Project Codex", provider="codex", kind="login"
        )
        reader = credential_model.objects.create(
            name="Source reader", provider="github", kind="token"
        )
        old.get_model("credentials", "SubscriptionLogin").objects.create(
            credential_id=second.pk,
            provider="codex",
            account="a" * 64,
            account_owner=True,
            available=True,
        )
        runner = old.get_model("runner_control", "RunnerIdentity").objects.create(
            name="Fixture machine"
        )
        old.get_model("runner_control", "RunnerSchedule").objects.get_or_create(
            pk=1, defaults={"name": "Always on"}
        )
        profile = old.get_model("runner_control", "RunnerSettings").objects.create(
            identity_id=runner.pk,
            enabled=False,
            implementation_backend="codex",
            implementation_model="gpt-6.2-sol",
            implementation_credential_id=first.pk,
            review_model="gpt-6.3-astra",
            analysis_model="gpt-6.3-astra",
            issue_credential_id=reader.pk,
        )
        project = old.get_model("projects", "Project").objects.create(
            name="Legacy project",
            repository_url="https://github.com/fixture/legacy",
            github_repository_id=42,
            github_owner_id=43,
            monitored=True,
            mode="private",
            review_prs=True,
            runner_approvals={
                str(profile.pk): {
                    "identity_id": runner.pk,
                    "backend": "codex",
                    "credential_id": second.pk,
                    "subscription_verified": True,
                    "connection_version": None,
                    "repository_url": "https://github.com/fixture/legacy",
                    "repository_id": 42,
                    "repository_owner_id": 43,
                    "source_credential_id": reader.pk,
                    "source_credential_version": reader.secret_version,
                    "publication": None,
                }
            },
        )
        old.get_model("runner_control", "ProjectRunnerSettings").objects.create(
            project_id=project.pk,
            overrides={
                "implementation_credential_id": {"mode": "replace", "value": second.pk}
            },
        )
        item = old.get_model("work_queue", "QueueItem").objects.create(
            project_id=project.pk,
            title="Owned legacy review",
            source="pr",
            status="running",
            pull_number=7,
            github_repository_id=42,
        )
        snapshot = {
            "runner_configuration_id": profile.pk,
            "effective": {
                "implementation_backend": "codex",
                "implementation_credential_id": second.pk,
                "implementation_model": "gpt-6.3-astra",
                "issue_credential_id": reader.pk,
            },
        }
        run = old.get_model("runner_control", "Run").objects.create(
            runner_id=runner.pk,
            item_id=item.pk,
            state="active",
            active_slot=1,
            configuration_snapshot=snapshot,
        )

        executor = MigrationExecutor(connection)
        target = [*other, *self.after]
        executor.migrate(target)
        migrated = executor.loader.project_state(target).apps
        saved = migrated.get_model("runner_control", "RunnerSettings").objects.get(
            pk=profile.pk
        )
        self.assertFalse(saved.enabled)
        self.assertTrue(saved.implementation_enabled)
        self.assertEqual(
            (saved.review_mode, saved.analysis_mode), ("inherit", "inherit")
        )
        MigrationExecutor(connection).migrate(leaves)
        [config] = configuration_document(RunnerIdentity.objects.get(pk=runner.pk))[
            "projects"
        ]
        self.assertTrue(config["review_dispatch_available"])
        self.assertEqual(config["effective"]["implementation_model"], "gpt-6.2-sol")
        for stage in ("review", "analysis"):
            self.assertEqual(config["effective"][f"{stage}_credential_id"], second.pk)
            self.assertEqual(config["effective"][f"{stage}_model"], "gpt-6.3-astra")
        active = Run.objects.get(pk=run.pk)
        self.assertEqual(active.active_slot, 1)
        self.assertEqual(active.configuration_snapshot, snapshot)
