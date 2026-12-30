from uuid import uuid4

from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import ProjectMode, ValidationChecks
from runner_control.auth import token_digest
from runner_control.automatic_recovery import qualified_automatic_environment
from runner_control.configuration import shared_configuration
from runner_control.models import Run, RunEvidence, RunnerHealth, RunnerIdentity
from runner_control.services import RunConflict, claim_run, lock_controller
from runner_control.shared_selection import candidates
from runner_control.test_support import (
    approve_test_project,
    claim_hints,
    provision_test_profile,
)
from viberr_runner.automatic import ENVIRONMENT_BLOCKED
from viberr_runner.policy import default_execution_policy

from .models import QueueItem
from .services import (
    automatic_environment_candidates,
    change_issue_readiness,
    claim_item,
    import_issue,
    requeue_environment_claim,
    requeue_items,
    reset_stale_issues,
)
from .test_fixtures import assess_issue
from .test_selection import selected_project, source_issue


class AutomaticRecoveryTests(TestCase):
    def setUp(self):
        self.project = selected_project(
            mode=ProjectMode.PRIVATE, validation_profile=ValidationChecks.AUTOMATIC
        )
        self.runner = RunnerIdentity.objects.create(name="recovery")
        self.policy = {
            **default_execution_policy(),
            "validation_profile": ValidationChecks.AUTOMATIC,
        }
        self.source = source_issue(title="Enable offline checks")
        import_issue(project=self.project, **self.source)
        item = assess_issue(self.project.items.get())
        self.item = claim_item(item, native=True)
        self.run = self.block(self.item)

    def block(self, item, *, outcome=ENVIRONMENT_BLOCKED, environment="a" * 64):
        now = timezone.now()
        reason = "No approved SDK package is available."
        QueueItem.objects.filter(pk=item.pk).update(
            status=QueueItem.Status.FAILED, finished_at=now, error_summary=reason
        )
        run = Run.objects.create(
            runner=self.runner,
            item=item,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            finished_at=now,
            result_status=QueueItem.Status.FAILED,
            native_outcome=outcome,
            error_summary=reason,
            configuration_snapshot={
                "execution_kind": "native",
                "runner_configuration_id": 1,
                "execution_policy": self.policy,
                "automatic_environment": environment,
            },
            claim_digest=token_digest(str(item.claim_token)),
            source_snapshot=item.source_snapshot,
        )
        RunEvidence.objects.create(
            run=run, operation_id=uuid4(), kind="native_termination", payload={}
        )
        item.refresh_from_db()
        return run

    def environment(self, digest, *, seconds_ago=0):
        report = {
            "worker_qualification": "qualified" if digest else "unavailable",
            "worker_qualification_checked_at": int(timezone.now().timestamp())
            - seconds_ago,
        }
        if digest:
            report["automatic_environment"] = digest
        RunnerHealth.objects.update_or_create(
            runner=self.runner, defaults={"report": report}
        )

    def select(self, *, policy=None, profile_id=1):
        policy = policy or self.policy
        configuration = {
            "runner_configuration_id": profile_id,
            "execution_policy": policy,
        }
        available = automatic_environment_candidates(
            self.runner, {self.project.pk: {profile_id: (configuration, [])}}
        )
        self.item.refresh_from_db()
        if self.item.pk not in available:
            return
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        with transaction.atomic():
            runner = lock_controller(self.runner)
            self.assertTrue(
                requeue_environment_claim(
                    self.item,
                    runner,
                    configuration,
                    qualified_automatic_environment(runner),
                )
            )

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_exact_claim_rechecks_changed_environment_and_original_profile(self):
        profile = provision_test_profile(self.runner, writer=False)
        approve_test_project(self.project, profile)
        alternative = provision_test_profile(
            RunnerIdentity.objects.create(name="other-recovery"), writer=False
        )
        alternative.identity = self.runner
        alternative.save(update_fields=["identity"])
        approve_test_project(self.project, alternative)
        configuration = shared_configuration(self.runner)
        document = next(
            candidate
            for candidate in configuration["profiles"]
            if candidate["runner_configuration_id"] == profile.pk
        )
        Run.objects.filter(pk=self.run.pk).update(
            configuration_snapshot={
                **self.run.configuration_snapshot,
                "runner_configuration_id": profile.pk,
                "execution_policy": document["projects"][0]["execution_policy"],
            }
        )
        self.environment("b" * 64)
        offered = candidates(self.runner)["items"]
        self.assertEqual(offered[0]["profile_ids"], [profile.pk])
        hints = claim_hints(self.runner, item_id=self.item.pk)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        response = self.client.get(
            reverse("index"), {"readiness": "waiting_environment"}
        )
        self.assertContains(response, "Enable offline checks")
        self.assertContains(response, "Failed or blocked")
        self.environment("a" * 64)
        with self.assertRaises(RunConflict):
            claim_run(runner=self.runner, run_id=uuid4(), **hints)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.environment("b" * 64)
        fresh = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner, item_id=self.item.pk),
        )
        self.assertEqual(
            fresh.configuration_snapshot["runner_configuration_id"], profile.pk
        )
        self.assertEqual(
            fresh.configuration_snapshot["automatic_environment"], "b" * 64
        )
        self.assertIs(fresh.configuration_snapshot["automatic_environment_retry"], True)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.RUNNING)
        self.assertEqual(candidates(self.runner)["items"], [])

    def test_changed_qualified_environment_requeues_once_with_current_assessment(self):
        previous = self.item.assessment
        for digest, age in (("", 0), ("a" * 64, 0), ("b" * 64, 120)):
            self.environment(digest, seconds_ago=age)
            self.select()
            self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.environment("b" * 64)
        self.select()
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        self.assertEqual(self.item.assessment, previous)
        self.assertIsNone(self.item.claim_token)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.COMPLETED)
        self.block(claim_item(self.item, native=True), environment="b" * 64)
        self.environment("")
        self.select()
        self.environment("b" * 64)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(Run.objects.filter(item=self.item).count(), 2)

    def test_only_original_profiles_relevant_policy_releases_wait(self):
        self.select(policy={**self.policy, "repair_limit": 5})
        self.select(
            policy={
                **self.policy,
                "network_hosts": list(reversed(self.policy["network_hosts"])),
            }
        )
        self.select(policy={**self.policy, "workspace_mb": 4096}, profile_id=2)
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.select(policy={**self.policy, "workspace_mb": 4096})
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)

    def test_an_automatic_retry_requires_operator_action_if_it_blocks_again(self):
        Run.objects.filter(pk=self.run.pk).update(
            configuration_snapshot={
                **self.run.configuration_snapshot,
                "automatic_environment_retry": True,
            }
        )
        self.environment("b" * 64)
        self.select(policy={**self.policy, "workspace_mb": 8192})
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(
            requeue_items(
                QueueItem.objects.filter(pk=self.item.pk), expected_run_id=self.run.pk
            ),
            1,
        )

    def test_legacy_intake_wait_can_only_retry_explicitly(self):
        Run.objects.filter(pk=self.run.pk).update(native_outcome="needs_input")
        self.environment("b" * 64)
        self.select(policy={**self.policy, "memory_mb": 16384})
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        response = self.client.get(reverse("index"))
        self.assertContains(response, '#automatic-checks">Needs input</a>')
        self.assertContains(response, "No approved SDK package is available.")
        self.assertContains(response, "Retry after changes")
        items = QueueItem.objects.filter(pk=self.item.pk)
        self.assertEqual(requeue_items(items, expected_run_id=self.run.pk), 1)
        self.assertEqual(requeue_items(items, expected_run_id=self.run.pk), 0)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.COMPLETED)

    def test_edited_issue_stays_blocked_until_current_explicit_reset(self):
        old_version = self.item.assessment_version
        import_issue(
            project=self.project,
            **{**self.source, "body": "Updated criteria", "revision": "e" * 64},
        )
        self.environment("b" * 64)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        response = self.client.get(reverse("index"), {"readiness": "stale"})
        self.assertContains(response, "Issue changed since assessment.")
        self.assertNotContains(response, "Retry after changes")
        snapshot = [[self.item.pk, self.project.pk, old_version]]
        self.assertEqual(reset_stale_issues(snapshot), 0)
        snapshot[0][2] = self.item.assessment_version
        self.assertEqual(reset_stale_issues(snapshot), 1)
        self.assertEqual(reset_stale_issues(snapshot), 0)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        self.assertEqual(self.item.assessment, {})

    def test_ignore_survives_environment_change_and_restore_reassesses(self):
        self.assertTrue(
            change_issue_readiness(
                item_id=self.item.pk,
                project_id=self.project.pk,
                version=self.item.assessment_version,
                action="ignore",
            )
        )
        self.environment("b" * 64)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertTrue(self.item.assessment["ignored"])
        self.assertTrue(
            change_issue_readiness(
                item_id=self.item.pk,
                project_id=self.project.pk,
                version=self.item.assessment_version,
                action="restore",
            )
        )
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        self.assertEqual(self.item.assessment, {})

    def test_requires_termination_and_no_publication_intent_or_results(self):
        self.environment("b" * 64)
        self.run.evidence.all().delete()
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.run.evidence.create(
            operation_id=uuid4(), kind="native_termination", payload={}
        )
        for kind, payload in (
            ("native_intent", {"kind": "delivery"}),
            ("verified_delivery", {}),
        ):
            evidence = self.run.evidence.create(
                operation_id=uuid4(), kind=kind, payload=payload
            )
            self.select()
            self.assertEqual(self.item.status, QueueItem.Status.FAILED)
            self.assertEqual(
                requeue_items(
                    QueueItem.objects.filter(pk=self.item.pk),
                    expected_run_id=self.run.pk,
                ),
                0,
            )
            evidence.delete()

    @override_settings(VIBERR_TRIAL_SCOPE="99:1002,1003")
    def test_trial_excludes_even_eligible_changed_environment(self):
        self.environment("b" * 64)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
