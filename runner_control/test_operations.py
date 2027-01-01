import uuid
import json
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from cryptography.fernet import Fernet
from django.urls import reverse
from django.utils import timezone

from projects.models import Project
from work_queue.services import enqueue_item

from .auth import token_digest
from .followup_services import original_delivery
from .models import (
    ContextSnapshot,
    PlanVersion,
    RetainedFix,
    Run,
    RunEvidence,
    RunRetention,
    RunnerIdentity,
)
from .retention import acknowledge, plan, purge_run, workspace_removed
from .services import RunConflict
from .test_support import (
    approve_test_project,
    provision_controller,
    verify_fixture_subscription,
)


class RetentionTests(TestCase):
    def setUp(self):
        self.runner = RunnerIdentity.objects.create(
            name="operations", token_digest=token_digest("test-token")
        )
        provision_controller(self)
        self.project = Project.objects.create(
            name="Test", repository_url="https://github.com/example/test"
        )
        self.item = enqueue_item(
            project=self.project,
            title="Test task",
            instructions="Keep recovery evidence",
        )
        self.token = uuid.uuid4()
        self.run = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state="completed",
            stage="finished",
            finished_at=timezone.now() - timedelta(days=100),
            claim_digest=token_digest(str(self.token)),
            finish_digest="f" * 64,
        )
        self.retention = RunRetention.objects.create(run=self.run)

    def ack(self):
        return acknowledge(self.runner, self.run.pk, self.token, self.run.finish_digest)

    def documents(self, run=None):
        run = run or self.run
        context = ContextSnapshot.objects.create(
            run=run,
            operation_id=uuid.uuid4(),
            document={"title": "saved"},
            digest="a" * 64,
            reason="Original",
            sequence=1,
            inspected_base_commit="a" * 40,
            resolved_base_branch="main",
            discussion_digest="b" * 64,
        )
        first = PlanVersion.objects.create(
            run=run,
            context=context,
            version=1,
            operation_id=uuid.uuid4(),
            document={},
            digest="c" * 64,
            reason="Original",
        )
        PlanVersion.objects.create(
            run=run,
            context=context,
            version=2,
            supersedes=first,
            operation_id=uuid.uuid4(),
            document={},
            digest="d" * 64,
            reason="Revision",
        )
        return context

    def test_completed_run_with_lost_finish_response_is_protected(self):
        self.assertEqual(plan(self.runner)["workspaces"], [])
        with self.assertRaises(RunConflict):
            purge_run(self.run.pk)

    def test_stale_claim_cannot_acknowledge_reporting(self):
        with self.assertRaises(RunConflict):
            acknowledge(self.runner, self.run.pk, uuid.uuid4(), self.run.finish_digest)

    def test_wrong_finish_digest_cannot_release_retention(self):
        with self.assertRaises(RunConflict):
            acknowledge(self.runner, self.run.pk, self.token, "e" * 64)

    def test_acknowledgement_is_idempotent(self):
        first = self.ack().reporting_acknowledged_at
        self.assertEqual(self.ack().reporting_acknowledged_at, first)

    def test_active_run_cannot_be_purged_even_with_old_acknowledgement(self):
        self.ack()
        self.run.state, self.run.active_slot = "active", 1
        self.run.save()
        with self.assertRaises(RunConflict):
            purge_run(self.run.pk)

    def test_guarded_terminal_purge_removes_immutable_versions(self):
        self.documents()
        self.ack()
        result = purge_run(self.run.pk)
        self.assertEqual(result.documents_removed, 3)
        self.assertFalse(self.run.plans.exists())
        self.assertFalse(self.run.contexts.exists())
        self.assertTrue(Run.objects.filter(pk=self.run.pk).exists())

    def test_normal_document_querysets_still_forbid_deletion(self):
        self.documents()
        with self.assertRaises(ValidationError):
            self.run.plans.all().delete()

    def test_purge_preserves_delivery_validation_recovery_and_stage_evidence(self):
        self.ack()
        for kind in (
            "log",
            "custom-artifact",
            "verified_delivery",
            "validation",
            "progress",
            "recovery",
        ):
            RunEvidence.objects.create(
                run=self.run,
                operation_id=uuid.uuid4(),
                kind=kind,
                payload={"kind": kind},
            )
        result = purge_run(self.run.pk)
        self.assertEqual(result.artifacts_removed, 2)
        self.assertEqual(
            set(self.run.evidence.values_list("kind", flat=True)),
            {"verified_delivery", "validation", "progress", "recovery"},
        )

    def test_workspace_cleanup_rechecks_cutoff_and_ownership(self):
        self.ack()
        self.run.finished_at = timezone.now()
        self.run.save()
        with self.assertRaises(RunConflict):
            workspace_removed(self.runner, self.run.pk, "removed")

    def test_old_acknowledged_workspace_is_listed_without_server_filesystem_access(
        self,
    ):
        self.ack()
        self.assertEqual(plan(self.runner)["workspaces"], [str(self.run.pk)])
        result = workspace_removed(self.runner, self.run.pk, "missing")
        self.assertEqual(result.local_status, "missing")
        self.assertEqual(plan(self.runner)["workspaces"], [])

    def test_history_tombstone_renders_after_document_retention(self):
        self.documents()
        self.ack()
        purge_run(self.run.pk)
        response = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        self.assertContains(response, "history tombstones")
        self.assertContains(response, "Test task")
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_system_lists_global_blocking_reason(self):
        response = self.client.get(reverse("runner_system"))
        self.assertContains(response, "<h1>Health</h1>", html=True)
        self.assertContains(
            response,
            "Live execution requires Docker worker qualification for the current boot",
        )

    def test_machine_retention_endpoint_requires_machine_authorization(self):
        self.assertEqual(self.client.get(reverse("runner_retention")).status_code, 401)

    def test_http_reporting_ack_requires_controller_volume_proof(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        self.client.defaults["HTTP_X_VIBERR_CONTROLLER_SECRET"] = "incorrect-proof"
        response = self.client.post(
            reverse("runner_retention_ack", args=[self.run.pk]),
            json.dumps(
                {
                    "claim_token": str(self.token),
                    "finish_digest": self.run.finish_digest,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409)
        self.retention.refresh_from_db()
        self.assertIsNone(self.retention.reporting_acknowledged_at)

    def test_http_reporting_ack_releases_only_its_owned_terminal_run(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        response = self.client.post(
            reverse("runner_retention_ack", args=[self.run.pk]),
            json.dumps(
                {
                    "claim_token": str(self.token),
                    "finish_digest": self.run.finish_digest,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        plan_response = self.client.get(reverse("runner_retention"))
        self.assertEqual(plan_response.json()["workspaces"], [str(self.run.pk)])
        self.assertEqual(plan_response.headers["Cache-Control"], "no-store")

    def test_connection_retention_receipts_require_owned_terminal_acknowledgement(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        url = reverse("runner_retention_connections")
        attempts = {"run_ids": [str(self.run.pk), str(uuid.uuid4())]}
        response = self.client.post(url, attempts, content_type="application/json")
        self.assertEqual(response.json(), {"receipts": {}})

        self.ack()
        foreign = RunnerIdentity.objects.create(
            name="other", token_digest=token_digest("other-token")
        )
        foreign_run = Run.objects.create(
            runner=foreign,
            state="completed",
            finished_at=timezone.now(),
            finish_digest="a" * 64,
        )
        RunRetention.objects.create(
            run=foreign_run, reporting_acknowledged_at=timezone.now()
        )
        nonterminal_run = Run.objects.create(
            runner=self.runner,
            state=Run.State.OBSOLETE,
            finished_at=timezone.now(),
            finish_digest="b" * 64,
        )
        RunRetention.objects.create(
            run=nonterminal_run, reporting_acknowledged_at=timezone.now()
        )
        attempts["run_ids"].extend([str(foreign_run.pk), str(nonterminal_run.pk)])
        response = self.client.post(url, attempts, content_type="application/json")
        self.assertEqual(response.json(), {"receipts": {str(self.run.pk): "f" * 64}})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_connection_retention_receipts_require_proof_and_bounded_canonical_ids(
        self,
    ):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        url = reverse("runner_retention_connections")
        response = self.client.post(
            url,
            {"run_ids": [str(self.run.pk)]},
            content_type="application/json",
            HTTP_X_VIBERR_CONTROLLER_SECRET="incorrect-proof",
        )
        self.assertEqual(response.status_code, 409)
        for run_ids in (["invalid"], [str(self.run.pk)] * 101):
            with self.subTest(run_ids=len(run_ids)):
                response = self.client.post(
                    url, {"run_ids": run_ids}, content_type="application/json"
                )
                self.assertEqual(response.status_code, 400)

    def older_acknowledged_runs(self):
        runs = [
            Run(
                runner=self.runner,
                state="completed",
                finished_at=timezone.now() - timedelta(days=101),
            )
            for _ in range(100)
        ]
        Run.objects.bulk_create(runs)
        RunRetention.objects.bulk_create(
            [
                RunRetention(run=run, reporting_acknowledged_at=timezone.now())
                for run in runs
            ]
        )
        return runs

    def test_http_retention_advances_beyond_already_purged_runs(self):
        runs = self.older_acknowledged_runs()
        RunRetention.objects.filter(run__in=runs).update(
            documents_removed_at=timezone.now(), logs_removed_at=timezone.now()
        )
        self.documents()
        self.ack()
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        response = self.client.post(
            reverse("runner_retention"), "{}", content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.run.plans.exists())
        self.retention.refresh_from_db()
        self.assertIsNotNone(self.retention.logs_removed_at)

    def test_project_baseline_receipts_require_the_owners_purged_documents_and_no_active_consumer(
        self,
    ):
        self.run.configuration_snapshot = {"project_setup_version": 1}
        self.run.save(update_fields=["configuration_snapshot"])
        self.documents()
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        url = reverse("runner_retention")
        foreign = RunnerIdentity.objects.create(
            name="other", token_digest=token_digest("other-token")
        )
        foreign_run = Run.objects.create(
            runner=foreign,
            state=Run.State.COMPLETED,
            finished_at=timezone.now(),
            finish_digest="a" * 64,
            configuration_snapshot={"project_setup_version": 1},
        )
        RunRetention.objects.create(
            run=foreign_run,
            reporting_acknowledged_at=timezone.now(),
            documents_removed_at=timezone.now(),
        )
        request = {"project_baseline_run_ids": [str(self.run.pk), str(foreign_run.pk)]}
        response = self.client.post(url, request, content_type="application/json")
        self.assertEqual(response.json()["project_baseline_receipts"], {})

        self.ack()
        consumer = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.ACTIVE,
            active_slot=1,
            configuration_snapshot={
                "followup": {"run_id": str(uuid.uuid4())},
                "project_setup_baseline_run_id": str(self.run.pk),
            },
        )
        response = self.client.post(url, request, content_type="application/json")
        self.assertEqual(response.json()["project_baseline_receipts"], {})
        self.assertTrue(self.run.plans.exists())
        self.retention.refresh_from_db()
        self.assertIsNone(self.retention.documents_removed_at)

        Run.objects.filter(pk=consumer.pk).update(
            state=Run.State.COMPLETED, active_slot=None
        )
        response = self.client.post(url, request, content_type="application/json")
        self.assertEqual(
            response.json()["project_baseline_receipts"], {str(self.run.pk): "f" * 64}
        )
        self.assertFalse(self.run.plans.exists())
        self.retention.refresh_from_db()
        self.assertIsNotNone(self.retention.documents_removed_at)

    def test_project_baseline_retention_request_is_bounded_and_canonical(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        for run_ids in (["../outside"], [str(self.run.pk)] * 101):
            with self.subTest(run_ids=len(run_ids)):
                response = self.client.post(
                    reverse("runner_retention"),
                    {"project_baseline_run_ids": run_ids},
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)

    def test_nested_followup_keeps_the_retained_root_publication_and_parent_until_finish(
        self,
    ):
        self.run.configuration_snapshot = {
            "project_setup_version": 1,
            "fix_intent": "private",
        }
        self.run.save(update_fields=["configuration_snapshot"])

        def completed_publication(snapshot):
            run = Run.objects.create(
                runner=self.runner,
                item=self.item,
                state=Run.State.COMPLETED,
                finished_at=self.run.finished_at,
                finish_digest="a" * 64,
                configuration_snapshot={"project_setup_version": 1, **snapshot},
                result_status="succeeded",
                native_outcome="delivered",
            )
            RunRetention.objects.create(
                run=run, reporting_acknowledged_at=timezone.now()
            )
            return run

        publication = completed_publication(
            {"retained_fix": {"run_id": str(self.run.pk)}}
        )
        RetainedFix.objects.create(
            original=self.run, replay=publication, binding={}, bundle_digest="b" * 64
        )
        previous = completed_publication({"followup": {"run_id": str(publication.pk)}})
        self.assertEqual(original_delivery(self.item, previous), publication)
        protected = (self.run, publication, previous)
        for run in protected:
            self.documents(run)
        self.ack()

        followup = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.ACTIVE,
            active_slot=1,
            configuration_snapshot={
                "followup": {"run_id": str(previous.pk)},
                "project_setup_baseline_run_id": str(self.run.pk),
                "project_setup_publication_run_id": str(publication.pk),
            },
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        url = reverse("runner_retention")
        request = {"project_baseline_run_ids": [str(self.run.pk)]}
        response = self.client.post(url, request, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["project_baseline_receipts"], {})
        for run in protected:
            self.assertTrue(run.contexts.exists())
            self.assertIsNone(purge_run(run.pk).documents_removed_at)

        Run.objects.filter(pk=followup.pk).update(
            state=Run.State.COMPLETED, active_slot=None
        )
        response = self.client.post(url, request, content_type="application/json")
        self.assertEqual(
            response.json()["project_baseline_receipts"],
            {str(self.run.pk): self.run.finish_digest},
        )
        for run in protected:
            self.assertFalse(run.contexts.exists())

    def test_machine_token_cannot_replace_browser_csrf_for_controls(self):
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"
        response = client.post(
            reverse("runner_operator_cancel", args=[self.run.pk]), {"reason": "Stop"}
        )
        self.assertEqual(response.status_code, 403)


@override_settings(VIBERR_CREDENTIAL_KEY=Fernet.generate_key().decode("ascii"))
class OperatorPresentationTests(TestCase):
    def setUp(self):
        from credentials.models import Credential
        from .configuration import configuration_document
        from .models import RunnerHealth
        from .settings_models import RunnerSettings

        self.runner = RunnerIdentity.objects.create(
            name="Operator test", token_digest=token_digest("operator-test-token")
        )
        provision_controller(self)
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer operator-test-token"
        self.current = Credential(
            name="Current selection", provider="github", kind="token"
        )
        self.current.set_secret("previous-global-selection")
        self.current.save()
        self.current.set_secret("current-global-selection")
        self.current.save()
        self.historical = Credential(
            name="Run selection", provider="github", kind="token"
        )
        self.historical.set_secret("previous-run-selection")
        self.historical.save()
        self.historical.set_secret("current-run-selection")
        self.historical.save()
        self.settings = RunnerSettings.objects.get(pk=1)
        self.settings.identity = self.runner
        self.settings.implementation_backend = "codex"
        self.settings.implementation_model = "fixture-model"
        self.settings.repository_credential = self.current
        self.settings.save()
        self.project = Project.objects.create(
            name="Fixture project", repository_url="https://github.com/example/test"
        )
        self.item = enqueue_item(project=self.project, title="previous-run-selection")
        self.run = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state="completed",
            stage="finished",
            finished_at=timezone.now(),
            result_status="failed",
            error_summary="current-run-selection",
            wait_reason="previous-run-selection",
            result_url="https://github.com/example/test/pull/1?detail=current-run-selection",
            configuration_snapshot={
                "effective": {"repository_credential_id": self.historical.pk},
                "instructions": "previous-run-selection and current-run-selection",
            },
        )
        self.delivery = self.run.evidence.create(
            operation_id=uuid.uuid4(),
            kind="delivery",
            payload={"diagnostic": "previous-run-selection"},
        )
        self.health = RunnerHealth.objects.create(
            runner=self.runner,
            report={
                "free_bytes": 2000000000,
                "removed": 0,
                "missing": 0,
                "busy": 0,
                "blocking_reason": "previous-global-selection",
            },
        )
        now = timezone.now()
        from .gate_models import RunnerGateEvidence

        self.gate = RunnerGateEvidence.objects.create(
            runner=self.runner,
            checked_at=now,
            report={
                "schema_version": 1,
                "reserve_enabled": True,
                "minimum_remaining_usage_percent": 40,
                "interval": None,
                "next_boundary": None,
                "tasks_started": 0,
                "run_id": str(self.run.pk),
                "configuration_revision": configuration_document(self.runner)[
                    "revision"
                ],
                "next_check_at": (now + timedelta(seconds=60)).isoformat(),
                "checked_at": now.isoformat(),
                "allowed": False,
                "checkpoint": "periodic",
                "reasons": ["usage_reserve"],
                "readings": [
                    {
                        "backend": "codex",
                        "credential_id": self.current.pk,
                        "status": "reserve",
                        "windows": [
                            {
                                "window_id": "previous-run-selection current-global-selection",
                                "remaining_percent": 20,
                                "status": "reserve",
                                "observed_at": now.isoformat(),
                                "reset_at": None,
                            }
                        ],
                    }
                ],
            },
        )

    def approve_machine_project(self):
        from credentials.models import Credential

        account = Credential(
            name="Operator model account", provider="codex", kind="login"
        )
        account.set_secret("managed-subscription-login")
        account.save()
        verify_fixture_subscription(account)
        reader = Credential(
            name="Operator source reader", provider="github", kind="token"
        )
        reader.set_secret("operator-fixture-source-reader")
        reader.save()
        self.settings.identity = self.runner
        self.settings.enabled = True
        self.settings.implementation_credential = account
        self.settings.issue_credential = reader
        self.settings.save()
        approve_test_project(self.project, self.settings)

    def assert_safe(self, response, *, global_values=False):
        self.assertEqual(response.status_code, 200, response.content[:1000])
        self.assertNotContains(response, "previous-run-selection")
        self.assertNotContains(response, "current-run-selection")
        if global_values:
            self.assertNotContains(response, "previous-global-selection")
            self.assertNotContains(response, "current-global-selection")
        self.assertIn("no-store", response["Cache-Control"])

    def test_detail_redacts_expanded_fields_without_rewriting_evidence(self):
        response = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        self.assert_safe(response)
        self.assertContains(response, "[redacted]")
        self.run.refresh_from_db()
        self.delivery.refresh_from_db()
        self.assertEqual(self.run.error_summary, "current-run-selection")
        self.assertEqual(self.delivery.payload["diagnostic"], "previous-run-selection")

    def test_system_scrubs_current_global_and_owned_historical_selections(self):
        response = self.client.get(reverse("runner_system"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "[redacted]")
        self.health.refresh_from_db()
        self.assertEqual(
            self.health.report["blocking_reason"], "previous-global-selection"
        )

    def test_gate_api_scrubs_historical_run_and_current_global_values(self):
        response = self.client.get(reverse("runner_gates"))
        self.assert_safe(response, global_values=True)
        window = response.json()["evidence"]["report"]["readings"][0]["windows"][0]
        self.assertEqual(window["window_id"], "[redacted] [redacted]")

    def test_unavailable_selected_key_hides_expanded_content(self):
        with override_settings(VIBERR_CREDENTIAL_KEY=""):
            detail = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
            history = self.client.get(reverse("runner_system"))
            gate = self.client.get(reverse("runner_gates"))
        self.assert_safe(detail)
        self.assert_safe(history, global_values=True)
        self.assertContains(detail, "unavailable")
        self.assertContains(history, "unavailable")
        self.assertEqual(gate.status_code, 400)
        self.assertNotContains(gate, "previous-run-selection", status_code=400)

    def test_unselected_broken_credential_is_not_decrypted(self):
        from credentials.models import Credential

        Credential.objects.create(
            name="Unselected corrupt",
            provider="github",
            kind="token",
            encrypted_payload="invalid",
        )
        self.assert_safe(self.client.get(reverse("runner_system")), global_values=True)
        self.assert_safe(
            self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        )

    def test_health_api_validates_optional_worker_qualification(self):
        from viberr_executor.worker_resources import worker_limits
        from viberr_runner.worker_health import (
            PROJECT_SETUP_CAPABILITIES,
            PROJECT_SETUP_RECIPE,
        )

        capabilities = {
            "limits": worker_limits().__dict__,
            "acquisition_hosts": ["publisher.example.org"],
        }
        report = {
            "free_bytes": 2000000000,
            "minimum_free_bytes": 1000000000,
            "removed": 0,
            "missing": 0,
            "busy": 0,
            "blocking_reason": "",
            "worker_qualification": "qualified",
            "connection_recovery_reason": "Verify original login for previous-global-selection",
            "worker_qualification_checked_at": 1800000000,
            PROJECT_SETUP_RECIPE: "b" * 64,
            PROJECT_SETUP_CAPABILITIES: capabilities,
        }
        url = reverse("runner_health")
        self.assertEqual(
            self.client.post(url, report, content_type="application/json").status_code,
            200,
        )
        self.health.refresh_from_db()
        self.assertEqual(self.health.report["worker_qualification"], "qualified")
        self.assertEqual(self.health.report[PROJECT_SETUP_CAPABILITIES], capabilities)
        self.assertEqual(
            self.health.report["connection_recovery_reason"],
            "Verify original login for [redacted]",
        )
        for invalid in (
            {"worker_qualification": "credential detail"},
            {"worker_qualification_checked_at": True},
            {PROJECT_SETUP_RECIPE: ""},
            {
                PROJECT_SETUP_CAPABILITIES: {
                    **capabilities,
                    "acquisition_hosts": ["unknown.internal"],
                }
            },
        ):
            response = self.client.post(
                url, {**report, **invalid}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 400)

    def test_health_api_redacts_selected_and_machine_secrets_before_storage(self):
        from .test_support import CONTROLLER_SECRET

        report = {
            "free_bytes": 2000000000,
            "minimum_free_bytes": 1000000000,
            "removed": 0,
            "missing": 0,
            "busy": 0,
            "blocking_reason": "previous-global-selection operator-test-token "
            + CONTROLLER_SECRET,
            "connection_limit": 1000,
            "connection_records": 1000,
            "connection_blocking_reason": "operator-test-token",
            "connection_recovery_reason": CONTROLLER_SECRET,
        }
        response = self.client.post(
            reverse("runner_health"),
            json.dumps(report),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.health.refresh_from_db()
        self.assertEqual(
            self.health.report["blocking_reason"], "[redacted] [redacted] [redacted]"
        )
        self.assertEqual(self.health.report["connection_limit"], 1000)
        self.assertEqual(self.health.report["connection_records"], 1000)
        self.assertEqual(self.health.report["connection_blocking_reason"], "[redacted]")
        self.assertEqual(self.health.report["connection_recovery_reason"], "[redacted]")

    def test_health_gate_sections_use_safe_presentation(self):
        response = self.client.get(reverse("runner_system"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Processing gates")
        self.assertContains(response, "[redacted]")

    def test_project_selected_credentials_are_included_without_report_run(self):
        from .settings_models import ProjectRunnerSettings

        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                "repository_credential_id": {
                    "mode": "replace",
                    "value": self.historical.pk,
                }
            },
        )
        self.gate.report["run_id"] = None
        self.gate.save(update_fields=["report"])
        response = self.client.get(reverse("runner_gates"))
        self.assert_safe(response, global_values=True)

    def test_missing_project_selected_credential_hides_global_reports(self):
        from .settings_models import ProjectRunnerSettings

        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                "repository_credential_id": {"mode": "replace", "value": 999999}
            },
        )
        response = self.client.get(reverse("runner_system"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "unavailable")

    def test_machine_configuration_keeps_executable_contract(self):
        from .configuration import shared_configuration

        self.approve_machine_project()
        expected = shared_configuration(self.runner)
        response = self.client.get(reverse("runner_configuration"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)
        reference = next(
            row
            for row in response.json()["credentials"]
            if row["id"] == self.current.pk
        )
        self.assertEqual(reference["secret_version"], 2)
        self.settings.issue_credential.revoke()
        revoked = self.client.get(reverse("runner_configuration"))
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(revoked.json()["profiles"][0]["projects"], [])
        self.assertEqual(revoked.json()["credentials"], [])
        self.assertNotContains(revoked, self.project.repository_url)

    def test_settings_form_withholds_secret_values_without_changing_configuration(self):
        self.settings.implementation_instructions = "previous-global-selection"
        self.settings.save()
        response = self.client.get(reverse("coding_runner_edit", args=[1]))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Selected credential content is withheld")
        self.assertNotContains(response, "Save code runner settings")
        machine = self.client.get(reverse("runner_configuration"))
        self.assertEqual(
            machine.json()["profiles"][0]["global"]["implementation_instructions"],
            "previous-global-selection",
        )
        self.settings.refresh_from_db()
        self.assertEqual(
            self.settings.implementation_instructions, "previous-global-selection"
        )

    def test_schedule_form_withholds_secret_values_in_submitted_ranges(self):
        response = self.client.post(
            reverse("runner_schedule_add"),
            {
                "name": "Invalid schedule",
                "schedule_mode": "windows",
                "timezone": "UTC",
                "windows-editor": "1",
                "windows-row": "0",
                "windows-0-days": "4",
                "windows-0-start": "previous-global-selection",
                "windows-0-end": "06:00",
            },
        )
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Selected credential content is withheld")
        self.assertNotContains(response, "Save schedule")

    def test_health_report_keeps_its_owned_run_redaction_after_completion(self):
        self.run.state, self.run.active_slot = "active", 1
        self.run.save(update_fields=["state", "active_slot"])
        report = {
            "free_bytes": 2000000000,
            "minimum_free_bytes": 1000000000,
            "removed": 0,
            "missing": 0,
            "busy": 0,
            "blocking_reason": "previous-run-selection current-global-selection",
        }
        response = self.client.post(
            reverse("runner_health"),
            json.dumps(report),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.health.refresh_from_db()
        self.assertEqual(self.health.report["run_id"], str(self.run.pk))
        self.assertEqual(self.health.report["blocking_reason"], "[redacted] [redacted]")
        self.run.state, self.run.active_slot = "completed", None
        self.run.save(update_fields=["state", "active_slot"])
        self.health.report["blocking_reason"] = "previous-run-selection"
        self.health.save(update_fields=["report"])
        self.assert_safe(self.client.get(reverse("runner_system")), global_values=True)

    def test_selected_current_credential_name_cannot_leak_through_runner_choices(self):
        self.current.name = "Current label: current-global-selection"
        self.current.save(update_fields=["name"])
        response = self.client.get(reverse("coding_runner_edit", args=[1]))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Selected credential content is withheld")
        self.assertNotContains(response, "Save code runner settings")

    def test_selected_historical_credential_name_cannot_leak_through_api_choices(self):
        from credentials.models import Credential

        Credential.objects.create(
            name="Import label: previous-global-selection",
            provider="github",
            kind="token",
            encrypted_payload="unselected-invalid",
        )
        response = self.client.get(reverse("api_settings"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Selected credential content is withheld")
        self.assertNotContains(response, ">Save settings</button>", html=False)

    def test_missing_key_hides_labels_in_both_settings_forms(self):
        from credentials.models import Credential

        self.current.name = "Current label: current-global-selection"
        self.current.save(update_fields=["name"])
        Credential.objects.create(
            name="Import label: previous-global-selection",
            provider="github",
            kind="token",
            encrypted_payload="unselected-invalid",
        )
        with override_settings(VIBERR_CREDENTIAL_KEY=""):
            response = self.client.get(reverse("api_settings"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "unavailable")
        self.assertNotContains(response, "Save code runner settings")
        self.assertNotContains(response, ">Save settings</button>", html=False)

    def test_unselected_invalid_credential_does_not_hide_safe_choice_labels(self):
        from credentials.models import Credential

        Credential.objects.create(
            name="Unselected safe label",
            provider="github",
            kind="token",
            encrypted_payload="invalid",
        )
        response = self.client.get(reverse("api_settings"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Unselected safe label")
        self.assertContains(response, ">Save settings</button>", html=False)
        runner_response = self.client.get(reverse("coding_runner_edit", args=[1]))
        self.assertContains(runner_response, "Save code runner settings")

    def escaped_selected_token(self):
        token = 'synthetic-quote-"-slash-\\-unicode-☃'
        self.current.set_secret(token)
        self.current.save()
        return token

    def assert_escaped_secret_absent(self, response, token):
        from html import unescape

        self.assertEqual(response.status_code, 200)
        decoded = unescape(response.content.decode())
        self.assertNotIn(token, decoded)
        self.assertNotIn(json.dumps(token)[1:-1], decoded)
        self.assertIn("no-store", response["Cache-Control"])

    def test_runner_editor_hides_saved_commands_with_selected_material(self):
        token = self.escaped_selected_token()
        commands = ["/usr/bin/echo " + token]
        self.settings.setup_commands = commands
        self.settings.save()
        for current_value in (token, "new-current-value"):
            with self.subTest(current=current_value == token):
                if current_value != token:
                    self.current.set_secret(current_value)
                    self.current.save()
                response = self.client.get(reverse("coding_runner_edit", args=[1]))
                self.assert_escaped_secret_absent(response, token)
                self.assertContains(response, "Save code runner settings")
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.setup_commands, commands)
        machine = self.client.get(reverse("runner_configuration"))
        self.assertEqual(
            machine.json()["profiles"][0]["global"]["setup_commands"], commands
        )

    def test_project_create_inspects_decoded_bound_json_for_selected_material(self):
        token = self.escaped_selected_token()
        response = self.client.post(
            reverse("project_list"),
            {
                "name": "",
                "runner-setup_commands_mode": "replace",
                "runner-setup_commands": json.dumps(["/usr/bin/echo " + token]),
            },
        )
        self.assert_escaped_secret_absent(response, token)
        self.assertNotContains(response, ">Create project</button>")
        self.assertContains(response, "Selected credential content is withheld")
        self.assertEqual(Project.objects.count(), 1)

    def test_runner_editor_ignores_invalid_json_with_selected_material(self):
        token = self.escaped_selected_token()
        invalid = json.dumps(["/usr/bin/echo " + token])[:-1]
        response = self.client.post(
            reverse("coding_runner_edit", args=[1]),
            {"runner-name": "", "runner-setup_commands": invalid},
        )
        self.assert_escaped_secret_absent(response, token)
        self.assertContains(response, "Save code runner settings")
        self.assertFormError(
            response.context["runner_form"], "name", "This field is required."
        )
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.setup_commands, [])

    def test_unselected_corrupt_credential_does_not_block_safe_project_json_form(self):
        from credentials.models import Credential
        from .settings_models import ProjectRunnerSettings

        Credential.objects.create(
            name="Unselected corrupt JSON fixture",
            provider="github",
            kind="token",
            encrypted_payload="invalid",
        )
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                "setup_commands": {
                    "mode": "replace",
                    "value": ['echo safe-quote-"-slash-\\-unicode-☃'],
                },
            },
        )
        response = self.client.get(reverse("edit_project", args=[self.project.pk]))
        self.assertContains(response, "Save changes")
        self.assertContains(response, "echo safe-quote-")

    def test_project_editor_redacts_inherited_effective_values_without_rewriting(self):
        self.settings.implementation_instructions = "current-global-selection"
        self.settings.save()
        response = self.client.get(reverse("edit_project", args=[self.project.pk]))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "[redacted]")
        self.assertContains(response, "Save changes")
        self.settings.refresh_from_db()
        self.assertEqual(
            self.settings.implementation_instructions, "current-global-selection"
        )

    def test_project_create_hides_selected_material_in_runner_choice_labels(self):
        self.current.name = "Runner label: current-global-selection"
        self.current.save(update_fields=["name"])
        response = self.client.get(reverse("project_list"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Selected credential content is withheld")
        self.assertNotContains(response, ">Create project</button>", html=False)

    def test_project_create_hides_selected_material_in_import_choice_labels(self):
        from credentials.models import Credential

        Credential.objects.create(
            name="Import label: previous-global-selection",
            provider="github",
            kind="token",
            encrypted_payload="unselected-invalid",
        )
        response = self.client.get(reverse("project_list"))
        self.assert_safe(response, global_values=True)
        self.assertNotContains(response, ">Create project</button>", html=False)

    def test_project_editor_withholds_escaped_historical_json_overrides(self):
        from .settings_models import ProjectRunnerSettings

        self.approve_machine_project()
        token = self.escaped_selected_token()
        self.current.set_secret("next-current-project-value")
        self.current.save()
        commands = ["echo " + token]
        overrides = {"setup_commands": {"mode": "replace", "value": commands}}
        saved = ProjectRunnerSettings.objects.create(
            project=self.project, overrides=overrides
        )
        response = self.client.get(reverse("edit_project", args=[self.project.pk]))
        self.assert_escaped_secret_absent(response, token)
        self.assertNotContains(response, ">Save changes</button>", html=False)
        self.assertContains(response, "[redacted]")
        saved.refresh_from_db()
        self.assertEqual(saved.overrides, overrides)
        machine = self.client.get(reverse("runner_configuration"))
        project = next(
            row
            for row in machine.json()["profiles"][0]["projects"]
            if row["project_id"] == self.project.pk
        )
        self.assertEqual(project["effective"]["setup_commands"], commands)

    def test_project_create_withholds_invalid_json_with_escaped_selected_material(self):
        token = self.escaped_selected_token()
        invalid = json.dumps(["echo " + token])[:-1]
        response = self.client.post(
            reverse("project_list"),
            {
                "name": "",
                "runner-setup_commands_mode": "replace",
                "runner-setup_commands": invalid,
            },
        )
        self.assert_escaped_secret_absent(response, token)
        self.assertNotContains(response, ">Create project</button>", html=False)
        self.assertContains(response, "Invalid JSON content is withheld")
        self.assertEqual(Project.objects.count(), 1)

    def test_project_routes_hide_selected_labels_and_values_when_key_is_missing(self):
        self.current.name = "Runner label: current-global-selection"
        self.current.save(update_fields=["name"])
        self.project.name = "Project: previous-global-selection"
        self.project.save()
        with override_settings(VIBERR_CREDENTIAL_KEY=""):
            created = self.client.get(reverse("project_list"))
            edited = self.client.get(reverse("edit_project", args=[self.project.pk]))
        self.assert_safe(created, global_values=True)
        self.assert_safe(edited, global_values=True)
        self.assertContains(created, "unavailable")
        self.assertContains(edited, "unavailable")
        self.assertNotContains(created, ">Create project</button>", html=False)
        self.assertNotContains(edited, ">Save changes</button>", html=False)

    def test_safe_project_forms_remain_editable_without_decrypting_unselected_credentials(
        self,
    ):
        from credentials.models import Credential

        Credential.objects.create(
            name="Unselected project label",
            provider="github",
            kind="token",
            encrypted_payload="invalid",
        )
        created = self.client.get(reverse("project_list"))
        edited = self.client.get(reverse("edit_project", args=[self.project.pk]))
        self.assert_safe(created, global_values=True)
        self.assert_safe(edited, global_values=True)
        self.assertContains(created, "Unselected project label")
        self.assertContains(created, ">Create project</button>", html=False)
        self.assertContains(edited, ">Save changes</button>", html=False)

    def test_project_list_redacts_metadata_copies_without_rewriting_project(self):
        self.project.name = "Project: previous-global-selection"
        self.project.save()
        response = self.client.get(reverse("project_list"))
        self.assert_safe(response, global_values=True)
        self.assertContains(response, "Project: [redacted]")
        self.assertContains(response, ">Create project</button>", html=False)
        self.project.refresh_from_db()
        self.assertEqual(self.project.name, "Project: previous-global-selection")
