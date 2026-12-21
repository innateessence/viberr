from datetime import timedelta
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .auth import token_digest
from .models import ContextSnapshot, Run, RunRetention, RunnerIdentity
from .retention import plan, purge_candidates, purge_run
from .services import RunConflict
from .settings_models import RunnerSettings
from .test_support import provision_controller


class SharedRetentionTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.runner = RunnerIdentity.objects.create(
            name="shared-retention", token_digest=token_digest("shared-retention-test")
        )
        provision_controller(self)
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer shared-retention-test"
        self.short = RunnerSettings.objects.create(
            name="Short",
            identity=self.runner,
            workspace_retention_days=2,
            plan_retention_days=3,
            log_retention_days=1,
        )
        self.long = RunnerSettings.objects.create(
            name="Long",
            identity=self.runner,
            workspace_retention_days=12,
            plan_retention_days=13,
            log_retention_days=6,
        )

    def finished_run(self, snapshot, *, days=5, acknowledged=True):
        run = Run.objects.create(
            runner=self.runner,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            finished_at=self.now - timedelta(days=days),
            configuration_snapshot=snapshot,
        )
        RunRetention.objects.create(
            run=run, reporting_acknowledged_at=self.now if acknowledged else None
        )
        ContextSnapshot.objects.create(
            run=run, operation_id=uuid4(), sequence=1, document={}
        )
        run.evidence.create(operation_id=uuid4(), kind="log", payload={})
        run.evidence.create(operation_id=uuid4(), kind="validation", payload={})
        return run

    def report(self, run, resource="workspace"):
        return self.client.post(
            reverse("runner_retention_workspace", args=[run.pk]),
            {"status": "removed", "resource": resource},
            content_type="application/json",
        )

    def test_inventory_purge_and_reports_follow_the_pinned_current_policy(self):
        short = self.finished_run({"runner_configuration_id": self.short.pk})
        long = self.finished_run({"runner_configuration_id": self.long.pk})
        older = self.finished_run({"runner_configuration_id": self.long.pk}, days=7)
        self.finished_run(
            {"runner_configuration_id": self.short.pk}, acknowledged=False
        )
        with self.assertNumQueries(3):
            inventory = plan(self.runner, self.now)
        self.assertEqual(inventory["workspaces"], [str(short.pk)])
        self.assertEqual(inventory["logs"], [str(older.pk), str(short.pk)])
        self.assertEqual(inventory["policy"], {})
        self.assertEqual(self.report(long).status_code, 409)
        self.assertEqual(self.report(long, "logs").status_code, 409)
        self.assertEqual(self.report(older, "logs").status_code, 200)
        self.assertEqual(self.report(short).status_code, 200)

        response = self.client.post(
            reverse("runner_retention"), {}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(short.contexts.exists())
        self.assertTrue(long.contexts.exists())
        self.assertEqual(
            list(short.evidence.values_list("kind", flat=True)), ["validation"]
        )
        self.assertEqual(
            list(long.evidence.values_list("kind", flat=True)), ["log", "validation"]
        )
        self.assertEqual(
            list(older.evidence.values_list("kind", flat=True)), ["validation"]
        )

        self.long.workspace_retention_days = 5
        self.long.plan_retention_days = 5
        self.long.save(
            update_fields=["workspace_retention_days", "plan_retention_days"]
        )
        self.assertEqual(
            plan(self.runner, self.now)["workspaces"], [str(older.pk), str(long.pk)]
        )
        self.assertEqual(self.report(long).status_code, 200)
        self.assertEqual(
            list(purge_candidates(self.runner, self.now).values_list("pk", flat=True)),
            [older.pk, long.pk],
        )
        self.assertIsNotNone(purge_run(long.pk, self.now).documents_removed_at)

    def test_deleted_profile_uses_frozen_policy_and_ambiguous_history_is_preserved(
        self,
    ):
        pin = self.short.pk
        self.short.delete()
        frozen = {
            "workspace_retention_days": 8,
            "plan_retention_days": 9,
            "log_retention_days": 7,
        }
        newer = self.finished_run({"runner_configuration_id": pin, "global": frozen})
        older = self.finished_run(
            {"runner_configuration_id": pin, "global": frozen}, days=10
        )
        unpinned = self.finished_run({}, days=100)
        missing = self.finished_run({"runner_configuration_id": pin}, days=100)
        malformed = self.finished_run(
            {"runner_configuration_id": str(pin), "global": frozen}, days=100
        )
        wrong_type = self.finished_run(
            {
                "runner_configuration_id": pin,
                "global": {key: str(value) for key, value in frozen.items()},
            },
            days=100,
        )

        inventory = plan(self.runner, self.now)
        self.assertEqual(inventory["workspaces"], [str(older.pk)])
        self.assertEqual(inventory["logs"], [str(older.pk)])
        self.assertEqual(
            list(purge_candidates(self.runner, self.now).values_list("pk", flat=True)),
            [older.pk],
        )
        self.assertEqual(self.report(older).status_code, 200)
        self.assertEqual(self.report(newer).status_code, 409)
        self.assertIsNotNone(purge_run(older.pk, self.now).documents_removed_at)
        self.assertIsNone(purge_run(newer.pk, self.now).documents_removed_at)
        for protected in (unpinned, missing, malformed, wrong_type):
            with self.subTest(run=protected.pk):
                self.assertEqual(self.report(protected).status_code, 409)
                with self.assertRaises(RunConflict):
                    purge_run(protected.pk, self.now)
                self.assertTrue(protected.contexts.exists())

    def test_single_profile_legacy_history_uses_its_only_resolved_policy(self):
        self.long.delete()
        run = self.finished_run({})
        self.assertEqual(plan(self.runner, self.now)["workspaces"], [str(run.pk)])
        self.assertEqual(self.report(run).status_code, 200)
        self.assertIsNotNone(purge_run(run.pk, self.now).documents_removed_at)

    def test_foreign_profile_cannot_release_retention(self):
        foreign = RunnerIdentity.objects.create(name="foreign", token_digest="f" * 64)
        self.short.identity = foreign
        self.short.save(update_fields=["identity"])
        frozen = {
            "workspace_retention_days": 1,
            "plan_retention_days": 1,
            "log_retention_days": 1,
        }
        run = self.finished_run(
            {"runner_configuration_id": self.short.pk, "global": frozen}
        )
        self.assertEqual(plan(self.runner, self.now)["workspaces"], [])
        self.assertEqual(self.report(run).status_code, 409)
        with self.assertRaises(RunConflict):
            purge_run(run.pk, self.now)
