from uuid import uuid4

from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import ProjectMode, ValidationChecks
from runner_control.auth import token_digest
from runner_control.automatic_recovery import (
    LEGACY_AUTOMATIC_HOLD,
    PROJECT_SETUP_CAPABILITIES,
    PROJECT_SETUP_RECIPE,
    PROJECT_SETUP_VERSION,
    qualified_automatic_environment,
)
from runner_control.configuration import shared_configuration
from runner_control.models import Run, RunEvidence, RunnerHealth, RunnerIdentity
from runner_control.services import RunConflict, claim_run, lock_controller
from runner_control.shared_selection import candidates
from runner_control.test_support import (
    approve_test_project,
    claim_hints,
    provision_test_profile,
)
from viberr_executor.build_plan import PACKAGE_ORIGINS
from viberr_runner.automatic import ENVIRONMENT_BLOCKED
from viberr_runner.policy import default_execution_policy

from .models import QueueItem
from .services import (
    automatic_environment_candidates,
    change_issue_readiness,
    claim_item,
    claimable_items,
    import_issue,
    requeue_environment_claim,
    requeue_items,
    reset_stale_issues,
    source_wait_reason,
)
from .test_fixtures import assess_issue
from .test_selection import selected_project, source_issue


class AutomaticRecoveryTests(TestCase):
    def setUp(self):
        self.project = selected_project(
            mode=ProjectMode.PRIVATE, validation_profile=ValidationChecks.AUTOMATIC
        )
        self.runner = RunnerIdentity.objects.create(name="recovery")
        defaults = default_execution_policy()
        self.hosts = sorted(PACKAGE_ORIGINS)
        self.policy = {
            **defaults,
            "validation_profile": ValidationChecks.AUTOMATIC,
            "network_hosts": list(
                dict.fromkeys([*defaults["network_hosts"], *self.hosts])
            ),
        }
        self.capabilities = {
            "limits": {
                "cpu": self.policy["cpu_limit"],
                "memory_mb": self.policy["memory_mb"],
                "pids": self.policy["pids_limit"],
                "workspace_mb": self.policy["workspace_mb"],
            },
            "acquisition_hosts": self.hosts[1:],
        }
        self.source = source_issue(title="Enable offline checks")
        import_issue(project=self.project, **self.source)
        item = assess_issue(self.project.items.get())
        self.item = claim_item(item, native=True)
        self.run = self.block(self.item)

    def block(self, item, *, outcome=ENVIRONMENT_BLOCKED, environment="a" * 64):
        now = timezone.now()
        reason = "The project input is outside the approved public paths."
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
                "project_setup_version": PROJECT_SETUP_VERSION,
                PROJECT_SETUP_RECIPE: environment,
                PROJECT_SETUP_CAPABILITIES: self.capabilities,
            },
            claim_digest=token_digest(str(item.claim_token)),
            source_snapshot=item.source_snapshot,
        )
        RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="native_termination",
            payload={
                "project_setup_blocker": {"missing_acquisition_hosts": self.hosts[:1]},
            },
        )
        item.refresh_from_db()
        return run

    def environment(self, digest, *, seconds_ago=0, expanded=False, limits=None):
        report = {
            "worker_qualification": "qualified" if digest else "unavailable",
            "worker_qualification_checked_at": int(timezone.now().timestamp())
            - seconds_ago,
        }
        if digest:
            report[PROJECT_SETUP_RECIPE] = digest
            report[PROJECT_SETUP_CAPABILITIES] = {
                "limits": self.capabilities["limits"] if limits is None else limits,
                "acquisition_hosts": (
                    self.hosts if expanded else self.capabilities["acquisition_hosts"]
                ),
            }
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
        self.environment("b" * 64, expanded=True)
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
        self.environment("b" * 64, expanded=True)
        run_id = uuid4()
        hints = claim_hints(self.runner, item_id=self.item.pk)
        fresh = claim_run(runner=self.runner, run_id=run_id, **hints)
        recovered = claim_run(runner=self.runner, run_id=run_id, **hints)
        self.assertEqual(recovered.pk, fresh.pk)
        self.assertEqual(recovered.claim_digest, fresh.claim_digest)
        self.assertEqual(Run.objects.filter(item=self.item).count(), 2)
        self.assertEqual(
            fresh.configuration_snapshot["runner_configuration_id"], profile.pk
        )
        self.assertEqual(fresh.configuration_snapshot[PROJECT_SETUP_RECIPE], "b" * 64)
        self.assertEqual(
            fresh.configuration_snapshot[PROJECT_SETUP_CAPABILITIES][
                "acquisition_hosts"
            ],
            self.hosts,
        )
        self.assertIs(fresh.configuration_snapshot["automatic_environment_retry"], True)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.RUNNING)
        self.assertEqual(candidates(self.runner)["items"], [])

    def test_changed_qualified_environment_requeues_once_with_current_assessment(self):
        previous = self.item.assessment
        for digest, age, expanded in (
            ("b" * 64, 120, True),
            ("a" * 64, 0, False),
            ("", 0, False),
            ("b" * 64, 0, False),
        ):
            self.environment(digest, seconds_ago=age, expanded=expanded)
            self.select()
            self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.environment("b" * 64, expanded=True)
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
        self.environment("a" * 64)
        self.select(policy={**self.policy, "repair_limit": 5})
        self.select(
            policy={
                **self.policy,
                "network_hosts": list(reversed(self.policy["network_hosts"])),
            }
        )
        self.select(
            policy={
                **self.policy,
                "network_hosts": [*self.policy["network_hosts"], "model.example.org"],
            }
        )
        self.environment("b" * 64, expanded=True)
        self.select(profile_id=2)
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.select(policy={**self.policy, "workspace_mb": 4096})
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)

    def test_approval_of_an_acquisition_origin_changes_the_environment(self):
        self.environment("a" * 64, expanded=True)
        self.select(
            policy={
                **self.policy,
                "network_hosts": [
                    host
                    for host in self.policy["network_hosts"]
                    if host != self.hosts[0]
                ],
            }
        )
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)

    def test_reduced_acquisition_or_workspace_authority_cannot_release_the_hold(self):
        self.environment("b" * 64, expanded=True)
        self.select(
            policy={
                **self.policy,
                "network_hosts": [
                    host
                    for host in self.policy["network_hosts"]
                    if host != self.hosts[1]
                ],
            }
        )
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        workspace_mb = self.policy["workspace_mb"] // 2
        self.environment(
            "b" * 64,
            expanded=True,
            limits={**self.capabilities["limits"], "workspace_mb": workspace_mb},
        )
        self.select(policy={**self.policy, "workspace_mb": workspace_mb})
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)

    def test_unproved_resource_hold_cannot_retry_after_verified_increase(self):
        self.run.evidence.update(
            payload={
                "project_setup_blocker": {
                    "resource_limit": "memory_mb",
                    "operation_id": str(uuid4()),
                    "receipt_digest": "c" * 64,
                }
            }
        )
        memory_mb = self.policy["memory_mb"] * 2
        policy = {**self.policy, "memory_mb": memory_mb}
        self.environment(
            "d" * 64, limits={**self.capabilities["limits"], "memory_mb": memory_mb}
        )
        self.select(policy=policy)
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)

    def test_automatic_retry_holds_if_the_selection_or_offered_policy_is_fixed(self):
        self.environment("b" * 64, expanded=True)
        fixed = {
            "runner_configuration_id": 1,
            "execution_policy": {
                **self.policy,
                "validation_profile": ValidationChecks.STDLIB,
            },
        }
        self.assertEqual(
            automatic_environment_candidates(
                self.runner, {self.project.pk: {1: (fixed, [])}}
            ),
            {},
        )
        with transaction.atomic():
            runner = lock_controller(self.runner)
            self.assertFalse(
                requeue_environment_claim(
                    self.item, runner, fixed, qualified_automatic_environment(runner)
                )
            )

        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save(update_fields=["validation_profile"])
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        stale = {"runner_configuration_id": 1, "execution_policy": self.policy}
        with transaction.atomic():
            runner = lock_controller(self.runner)
            self.assertFalse(
                requeue_environment_claim(
                    self.item, runner, stale, qualified_automatic_environment(runner)
                )
            )
        self.assertEqual(
            requeue_items(
                QueueItem.objects.filter(pk=self.item.pk),
                expected_run_id=self.run.pk,
                return_summary=True,
            )["held"],
            1,
        )
        response = self.client.get(
            reverse("index"), {"readiness": "waiting_environment"}
        )
        self.assertContains(response, "original Automatic check selection")
        self.assertNotContains(response, "Retry after changes")

    def test_an_automatic_retry_requires_operator_action_if_it_blocks_again(self):
        Run.objects.filter(pk=self.run.pk).update(
            configuration_snapshot={
                **self.run.configuration_snapshot,
                "automatic_environment_retry": True,
            }
        )
        self.environment("b" * 64, expanded=True)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(
            requeue_items(
                QueueItem.objects.filter(pk=self.item.pk), expected_run_id=self.run.pk
            ),
            1,
        )

    def test_current_intake_wait_can_only_retry_explicitly(self):
        Run.objects.filter(pk=self.run.pk).update(native_outcome="needs_input")
        self.environment("b" * 64)
        self.select(policy={**self.policy, "memory_mb": 16384})
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        response = self.client.get(reverse("index"))
        self.assertContains(response, '#automatic-checks">Needs input</a>')
        self.assertContains(
            response, "The project input is outside the approved public paths."
        )
        self.assertContains(response, "Retry after changes")
        items = QueueItem.objects.filter(pk=self.item.pk)
        self.assertEqual(requeue_items(items, expected_run_id=self.run.pk), 1)
        self.assertEqual(requeue_items(items, expected_run_id=self.run.pk), 0)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.COMPLETED)

    def test_queue_and_history_explain_automatic_holds_with_existing_retry(self):
        secret = "ghp_test_redaction_marker"
        reason = f"The requested input is outside the approved paths. {secret}"
        Run.objects.filter(pk=self.run.pk).update(error_summary=reason)
        QueueItem.objects.filter(pk=self.item.pk).update(error_summary=reason)
        queue = self.client.get(reverse("index"))
        self.assertContains(queue, '#automatic-checks">Waiting for environment</a>')
        self.assertContains(
            queue, "The requested input is outside the approved paths. [redacted]"
        )
        self.assertNotContains(queue, secret)

        detail_url = reverse("runner_plan_detail", args=[self.run.pk])
        history = self.client.get(detail_url)
        self.assertContains(history, "Review the environment requirement above.")
        self.assertContains(
            history, "The requested input is outside the approved paths. [redacted]"
        )
        self.assertContains(history, ">Retry after changes</button>", count=1)
        self.assertNotContains(history, secret)
        self.assertNotContains(history, "project_setup_blocker")
        self.assertNotContains(history, "missing_acquisition_hosts")

        question = "Should the registry return cached data?"
        Run.objects.filter(pk=self.run.pk).update(
            native_outcome="needs_input", error_summary=question
        )
        history = self.client.get(detail_url)
        self.assertContains(history, question)
        self.assertContains(history, "Review the reported requirement before retrying.")
        self.assertNotContains(history, "Review the environment requirement above.")

    def test_archived_automatic_cannot_be_requeued_from_old_evidence(self):
        old_snapshot = {
            key: value
            for key, value in self.run.configuration_snapshot.items()
            if key not in ("project_setup_version", PROJECT_SETUP_RECIPE)
        }
        Run.objects.filter(pk=self.run.pk).update(configuration_snapshot=old_snapshot)
        self.environment("b" * 64)
        self.select()
        items = QueueItem.objects.filter(pk=self.item.pk)
        for selection in (ValidationChecks.AUTOMATIC, ValidationChecks.STDLIB, ""):
            with self.subTest(selection=selection):
                self.project.validation_profile = selection
                self.project.save(update_fields=["validation_profile"])
                self.assertEqual(requeue_items(items, return_summary=True)["held"], 1)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertContains(self.client.get(reverse("index")), LEGACY_AUTOMATIC_HOLD)

        Run.objects.filter(pk=self.run.pk).update(
            configuration_snapshot={
                "execution_kind": "native",
                "automatic_environment": "a" * 64,
            }
        )
        self.assertEqual(requeue_items(items, return_summary=True)["held"], 1)
        self.assertContains(self.client.get(reverse("index")), LEGACY_AUTOMATIC_HOLD)

    def test_other_automatic_failure_cannot_fall_through_to_immediate_retry(self):
        Run.objects.filter(pk=self.run.pk).update(native_outcome="failed")
        self.environment("b" * 64, expanded=True)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        summary = requeue_items(
            QueueItem.objects.filter(pk=self.item.pk), return_summary=True
        )
        self.assertEqual(summary, {"requeued": 0, "pending": 0, "held": 1})
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.COMPLETED)

    def test_old_compatible_hold_without_capability_evidence_requires_manual_retry(
        self,
    ):
        snapshot = dict(self.run.configuration_snapshot)
        snapshot.pop(PROJECT_SETUP_CAPABILITIES)
        Run.objects.filter(pk=self.run.pk).update(configuration_snapshot=snapshot)
        self.environment("b" * 64, expanded=True)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(
            requeue_items(
                QueueItem.objects.filter(pk=self.item.pk), expected_run_id=self.run.pk
            ),
            1,
        )

    def test_active_automatic_retry_waits_for_cancellation_before_any_reset(self):
        Run.objects.filter(pk=self.run.pk).update(
            state=Run.State.ACTIVE,
            active_slot=1,
            finished_at=None,
            configuration_snapshot={
                **self.run.configuration_snapshot,
                "workflow": None,
            },
        )
        self.run.evidence.all().delete()
        QueueItem.objects.filter(pk=self.item.pk).update(
            status=QueueItem.Status.RUNNING, finished_at=None
        )
        items = QueueItem.objects.filter(pk=self.item.pk)
        self.assertEqual(requeue_items(items, return_summary=True)["pending"], 1)
        self.run.refresh_from_db()
        self.assertEqual(self.run.active_slot, 1)
        self.assertIsNotNone(self.run.cancellation_requested_at)
        self.assertIsNotNone(self.run.retry_requested_at)
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save(update_fields=["validation_profile"])
        self.assertEqual(requeue_items(items, return_summary=True)["held"], 1)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.RUNNING)

    def test_queued_retry_still_requires_automatic_after_a_project_edit(self):
        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=self.item.pk)), 1)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        self.assertEqual(source_wait_reason(self.item), "")
        Run.objects.create(
            item=self.item,
            runner=self.runner,
            state=Run.State.COMPLETED,
            configuration_snapshot={"workflow": "triage"},
        )
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save(update_fields=["validation_profile"])
        self.item.refresh_from_db()
        self.assertIn(
            "original Automatic check selection", source_wait_reason(self.item)
        )
        self.assertFalse(
            claimable_items(native=True, project_ids=[self.project.pk]).exists()
        )
        self.assertIsNone(claim_item(self.item, native=True))

    def test_edited_issue_stays_blocked_until_current_explicit_reset(self):
        old_version = self.item.assessment_version
        import_issue(
            project=self.project,
            **{**self.source, "body": "Updated criteria", "revision": "e" * 64},
        )
        self.environment("b" * 64, expanded=True)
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

    def test_stale_archived_automatic_shows_hold_and_only_offers_ignore(self):
        archived = dict(self.run.configuration_snapshot)
        archived.pop("project_setup_version")
        Run.objects.filter(pk=self.run.pk).update(configuration_snapshot=archived)
        import_issue(
            project=self.project,
            **{**self.source, "body": "Updated criteria", "revision": "e" * 64},
        )
        response = self.client.get(reverse("index"), {"readiness": "stale"})
        self.assertContains(response, LEGACY_AUTOMATIC_HOLD)
        self.assertNotContains(response, 'name="action" value="reset"')
        self.assertNotContains(response, "Reset stale issues")
        self.assertContains(response, 'name="action" value="ignore"')
        self.item.refresh_from_db()
        self.assertTrue(
            change_issue_readiness(
                item_id=self.item.pk,
                project_id=self.project.pk,
                version=self.item.assessment_version,
                action="ignore",
            )
        )

    def test_ignore_survives_environment_change_and_restore_reassesses(self):
        self.assertTrue(
            change_issue_readiness(
                item_id=self.item.pk,
                project_id=self.project.pk,
                version=self.item.assessment_version,
                action="ignore",
            )
        )
        self.environment("b" * 64, expanded=True)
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

    def test_ignored_automatic_with_a_new_profile_shows_hold_without_restore(self):
        self.assertTrue(
            change_issue_readiness(
                item_id=self.item.pk,
                project_id=self.project.pk,
                version=self.item.assessment_version,
                action="ignore",
            )
        )
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save(update_fields=["validation_profile"])
        response = self.client.get(reverse("index"), {"readiness": "ignored"})
        self.assertContains(response, "original Automatic check selection")
        self.assertNotContains(response, 'name="action" value="restore"')
        self.item.refresh_from_db()
        self.assertTrue(self.item.assessment["ignored"])

    def test_requires_termination_and_no_publication_intent_or_results(self):
        self.environment("b" * 64, expanded=True)
        termination = self.run.evidence.get().payload
        self.run.evidence.all().delete()
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.run.evidence.create(
            operation_id=uuid4(), kind="native_termination", payload=termination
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
        self.environment("b" * 64, expanded=True)
        self.select()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
