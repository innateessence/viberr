from copy import deepcopy
from datetime import datetime, timedelta
import json
import shutil
from subprocess import TimeoutExpired
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential, RunnerPreflightGrant
from credentials.test_models import TEST_KEY
from projects.models import ProjectMode
from viberr_executor.artifacts import digest, pack, result_manifest, unpack
from viberr_executor.client import ExecutorRejected
from viberr_runner.client import AmbiguousRequest
from viberr_runner.controller import Controller
from viberr_runner.delivery import DeliveryError
from viberr_runner.factory_roles import BASE_ROLES
from viberr_runner.native_contract import digest as native_digest
from viberr_runner.native_lifecycle import NativeFailure
from viberr_runner.native_preflight import NativePreflight
from viberr_runner.native_sessions import NativeSessionError
from viberr_runner.policy import ExecutionPolicy
from viberr_runner.private_fix import KIND, OUTCOME, operation_id
from viberr_runner.recovery import ReconciliationRequired
from viberr_runner.test_factory_spec_sessions import CRITERIA, RoleExecutor
from viberr_runner.workspaces import git
from work_queue.github import issue_data
from work_queue.models import QueueItem
from work_queue.services import delete_queue_item, import_issue, requeue_items
from work_queue.test_auto_import import issue
from work_queue.test_fixtures import assess_issue

from .configuration import configuration_document, shared_configuration
from .models import Run, RunEvidence
from .private_fix_evidence import private_fix_summary
from .publication_services import publication_facts
from .retention import acknowledge, purge_run
from .services import PUBLICATION_RECEIPTS
from .settings_models import ProjectRunnerSettings, RunnerSettings
from .test_native_supervision import NativeSupervisionFixture
from .test_support import approve_test_project, verify_fixture_subscription


class PrivateFixWorker(RoleExecutor):
    def request(self, path, payload=None):
        return super().request(path)


class PrivateInstructionRotationMixin:
    opaque = "zF7a13."
    instruction_url = f"https://docs.python.org/3/{opaque}"

    def enqueue_native_task(self):
        RunnerSettings.objects.filter(pk=1).update(
            implementation_instructions=f"Read [ref]({self.instruction_url})."
        )
        return super().enqueue_native_task()

    def assert_instruction_rotation_fences_worker(self, phase, source):
        self.run_to(phase)
        frozen = deepcopy(self.run.configuration_snapshot)
        self.assertNotIn("documentation_urls", frozen)
        self.assertEqual(self.item.source, source)
        self.assertIn(
            self.instruction_url, frozen["effective"]["implementation_instructions"]
        )
        self.assertEqual(self.executor.manifests, {})

        with self.settings(VIBERR_API_TOKEN=self.opaque):
            shared = self.client.get(reverse("runner_configuration"))
            owned = self.client.get(reverse("runner_detail", args=[self.run.pk]))
            for response in (shared, owned):
                self.assertNotContains(response, self.opaque)
            [profile] = shared.json()["profiles"]
            [project] = profile["projects"]
            self.assertFalse(project["native_dispatch_available"])
            self.assertEqual(profile["global"]["implementation_instructions"], "")
            runner_view = owned.json()["run"]
            self.assertEqual(
                runner_view["documentation_catalog_withheld"], native_digest(frozen)
            )
            self.assertEqual(
                runner_view["configuration_snapshot"]["effective"][
                    "implementation_instructions"
                ],
                "",
            )
            grant = self.client.post(
                reverse("runner_selected_secret"),
                {
                    "scope": "run",
                    "purpose": "implementation",
                    "run_id": str(self.run.pk),
                    "claim_token": str(self.claim),
                },
                content_type="application/json",
            )
            self.assertEqual(grant.status_code, 409, grant.content)
            self.assertNotIn(self.opaque.encode(), grant.content)
            self.assertIn("Remove credential material", grant.json()["error"])

            with patch.object(
                self.executor,
                "stop",
                side_effect=ExecutorRejected("No such operation.", http_status=404),
            ):
                self.assertEqual(self.engine().step(self.state), "reporting_pending")
            self.assertEqual(self.executor.manifests, {})
        self.run.refresh_from_db()
        self.assertEqual(self.run.configuration_snapshot, frozen)
        self.assertEqual(self.run.state, Run.State.COMPLETED)
        self.assertEqual(self.run.native_outcome, "failed")
        self.assertTrue(self.run.evidence.filter(kind="native_termination").exists())
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())


@skipUnless(shutil.which("git"), "Private manual fixture requires Docker Git tooling")
@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PrivateManualInstructionTests(
    PrivateInstructionRotationMixin, NativeSupervisionFixture, TestCase
):
    publish_prs = False

    def test_frozen_instruction_rotation_fences_private_manual_worker_preparation(self):
        self.assert_instruction_rotation_fences_worker("agent", QueueItem.Source.MANUAL)

    def test_unsafe_instruction_echo_is_withheld_from_every_owned_evidence_view(self):
        self.assertNotIn("documentation_urls", self.run.configuration_snapshot)
        reports = (
            ("progress", {"detail": f"Read {self.instruction_url}"}),
            ("log", {"notes": {self.opaque: "Earlier progress"}}),
            (
                "native_agent",
                {"review_report": {"message": f"Consult {self.instruction_url}"}},
            ),
            (self.instruction_url, {"message": "A saved artifact"}),
        )
        entries = [
            RunEvidence.objects.create(
                run=self.run, operation_id=uuid4(), kind=kind, payload=payload
            )
            for kind, payload in reports
        ]
        active_args = {"HTTP_X_VIBERR_CONTROLLER_SECRET": ""}
        active_url = reverse("runner_active")
        detail_url = reverse("runner_detail", args=[self.run.pk])
        listing_url = reverse("runner_evidence", args=[self.run.pk])
        history_url = reverse("runner_plan_detail", args=[self.run.pk])
        self.assertContains(self.client.get(active_url, **active_args), self.opaque)
        self.assertContains(self.client.get(detail_url), self.opaque)
        self.assertContains(self.client.get(history_url), self.instruction_url)
        self.assertEqual(
            self.client.get(listing_url).json()["evidence"][-1]["kind"],
            self.instruction_url,
        )

        def assert_masked(payloads):
            self.assertEqual(len(payloads), len(entries))
            for payload, entry in zip(payloads, entries, strict=True):
                self.assertEqual(payload["operation_id"], str(entry.operation_id))
                if entry.kind == self.instruction_url:
                    self.assertEqual(payload["kind"], "[redacted]")
                    self.assertEqual(payload["data"], entry.payload)
                    self.assertNotIn("withheld_digest", payload)
                    continue
                self.assertEqual(payload["kind"], entry.kind)
                self.assertIsNone(payload["data"])
                self.assertEqual(
                    payload["withheld_digest"], native_digest(entry.payload)
                )

        with self.settings(VIBERR_API_TOKEN=self.opaque):
            active = self.client.get(active_url, **active_args)
            detail = self.client.get(detail_url)
            listing = self.client.get(listing_url)
            history = self.client.get(history_url)
            for response in (active, detail, listing, history):
                self.assertNotContains(response, self.opaque)
            self.assertContains(history, "[redacted] ·")
            self.assertNotIn("documentation_catalog_withheld", active.json()["run"])
            self.assertIn("documentation_catalog_withheld", detail.json()["run"])
            assert_masked(active.json()["run"]["evidence"])
            assert_masked(detail.json()["run"]["evidence"])
            assert_masked(listing.json()["evidence"])
            operations = []
            for entry in entries:
                response = self.client.get(
                    reverse("runner_operation", args=[self.run.pk, entry.operation_id])
                )
                self.assertNotContains(response, self.opaque)
                operations.append(response.json()["response"]["evidence"])
            assert_masked(operations)
        self.assertEqual(
            list(self.run.evidence.order_by("pk").values_list("kind", "payload")),
            list(reports),
        )


class PrivateFixFixture(NativeSupervisionFixture):
    publish_prs = False

    def enqueue_native_task(self):
        self.project.monitored = self.project.fix_issues = (
            self.project.backfill_issues
        ) = True
        self.project.save()
        self.fresh = issue_data(issue(12, user={"id": 456, "login": "owner"}))
        import_issue(project=self.project, repository_id=123, **self.fresh)
        return assess_issue(
            QueueItem.objects.get(project=self.project, issue_number=12)
        )

    def setUp(self):
        super().setUp()
        self.executor = PrivateFixWorker(self.profile)
        git(
            ["checkout", "--detach", self.workspace.base_revision],
            self.workspace.checkout,
        )
        self.enterContext(
            patch("work_queue.github.read_issue", return_value=self.fresh)
        )
        self.enterContext(patch("work_queue.github.issue_comments", return_value=[]))
        self.enterContext(
            patch("work_queue.github.open_pull_references", return_value={})
        )
        self.enterContext(
            patch(
                "viberr_runner.native_delivery.NativeDelivery",
                side_effect=AssertionError("Private work entered publication."),
            )
        )
        original = self.host.client.request
        self.repository_grants = []

        def request(method, path, payload=None):
            if path.endswith("/secrets/") and payload.get("purpose") == "repository":
                self.repository_grants.append(payload)
            return original(method, path, payload)

        self.host.client.request = request

    def finish(self):
        return self.post(
            "runner_finish",
            {"claim_token": str(self.claim), "status": "succeeded", "outcome": OUTCOME},
        )

    def receipt(
        self, *, diff="diff --git a/answer.py b/answer.py\n+answer = 2\n", **changes
    ):
        native = self.state["native"]
        return self.post(
            "runner_artifact",
            {
                "operation_id": str(operation_id(self.run.pk)),
                "claim_token": str(self.claim),
                "kind": KIND,
                "data": {
                    "schema_version": 1,
                    "context_id": native["context"]["id"],
                    "context_digest": native["context"]["digest"],
                    "workspace_id": native["workspace_id"],
                    "validation_id": native["validation"]["result_id"],
                    "diff_status": "available",
                    "diff": diff,
                    **changes,
                },
            },
        )

    def assert_no_publication(self):
        self.assertEqual(self.repository_grants, [])
        self.assertFalse(
            self.run.evidence.filter(
                kind="native_intent", payload__kind="delivery"
            ).exists()
        )
        self.assertFalse(
            self.run.evidence.filter(
                kind__in=PUBLICATION_RECEIPTS | {"verified_delivery", "native_delivery"}
            ).exists()
        )
        self.assertFalse(publication_facts().filter(run=self.run).exists())

    def github_preflight(self, credential):
        RunnerPreflightGrant.objects.get_or_create(
            runner=self.runner, credential=credential
        )
        return self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": "preflight",
                "backend": "github",
                "project_id": self.project.pk,
                "credential_id": credential.pk,
            },
            content_type="application/json",
        )


@skipUnless(shutil.which("git"), "Private issue fixture requires Docker Git tooling")
@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PrivateGitHubInstructionTests(
    PrivateInstructionRotationMixin, PrivateFixFixture, TestCase
):
    def test_frozen_instruction_rotation_fences_private_issue_worker_preparation(self):
        self.assert_instruction_rotation_fences_worker(
            "factory", QueueItem.Source.GITHUB
        )


@skipUnless(shutil.which("git"), "Private fix fixture requires Docker Git tooling")
@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PrivateFixTests(PrivateFixFixture, TestCase):
    def test_read_only_issue_intake_validation_repair_and_private_finish_survive_restart(
        self,
    ):
        self.assertTrue(self.run.configuration_snapshot["issue_intake_required"])
        self.assertEqual(self.run.configuration_snapshot["fix_intent"], "private")
        self.assertIsNone(
            self.run.configuration_snapshot["effective"]["repository_credential_id"]
        )
        self.executor.validation_failures = 1
        self.run_to("finish_private_fix")
        self.assertEqual(self.state["native"]["attempt"], 1)
        self.assertEqual(
            self.run.factory_artifacts.get(role="intake").document["payload"][
                "verdict"
            ],
            "accept",
        )
        self.assertEqual(self.finish().status_code, 409)
        original = self.host.client.request

        def lose_artifact_response(method, path, payload=None):
            reply = original(method, path, payload)
            if path.endswith("/artifacts/") and payload["kind"] == KIND:
                raise AmbiguousRequest("Fixture lost the private evidence response.")
            return reply

        with patch.object(
            self.host.client, "request", side_effect=lose_artifact_response
        ):
            with self.assertRaises(AmbiguousRequest):
                self.engine().step(self.state)
        self.assertEqual(self.run.evidence.filter(kind=KIND).count(), 1)
        self.assertEqual(self.finish().status_code, 409)
        self.state = self.journal.load()
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.item.refresh_from_db()
        self.run.refresh_from_db()
        self.assertEqual(
            (self.item.status, self.run.native_outcome), ("succeeded", OUTCOME)
        )
        self.assertEqual((self.run.result_url, self.item.result_url), ("", ""))
        self.assertIsNone(self.run.active_slot)
        preview = private_fix_summary(self.run)
        self.assertIn("-answer = 1", preview["diff"])
        answer = (self.workspace.checkout / "answer.py").read_text().strip()
        self.assertIn("+" + answer, preview["diff"])
        self.assertEqual(
            preview["workspace"]["commit_sha"],
            git(["rev-parse", "HEAD"], self.workspace.checkout),
        )
        self.assertTrue(preview["checks"])
        self.assertNotIn("diff --git", self.journal.path.read_text())
        self.assertNotIn(
            "diff --git", json.dumps(self.host.client.reconcile(str(self.run.pk)))
        )
        self.assertEqual(self.finish().status_code, 200)
        self.assert_no_publication()

    def test_escalation_cannot_publish_frozen_fix_or_unlock_publication_grants(self):
        self.run_to("finish_private_fix")
        saved = RunnerSettings.objects.get(pk=1)
        saved.repository_credential = self.github
        saved.save(update_fields=["repository_credential"])
        approve_test_project(self.project, saved, publish_prs=True)
        entry = configuration_document(self.runner)["projects"][0]
        self.assertTrue(entry["publish_prs"])
        self.assertEqual(self.github_preflight(self.github).status_code, 400)
        for scope in ("run", "reconciliation"):
            response = self.client.post(
                reverse("runner_selected_secret"),
                {
                    "scope": scope,
                    "run_id": str(self.run.pk),
                    "claim_token": str(self.claim),
                    "purpose": "repository",
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.post(
                "runner_refresh_source",
                {
                    "claim_token": str(self.claim),
                    "mode": "publication",
                    "operation_id": str(uuid4()),
                },
            ).status_code,
            409,
        )
        self.state = self.journal.load()
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, OUTCOME)
        self.assert_no_publication()
        self.assertEqual(self.github_preflight(self.github).status_code, 200)

    def test_missing_or_stale_candidate_cannot_complete_and_withdrawal_terminates(self):
        self.executor.validation_failures = 1
        self.run_to("finish_private_fix")
        stale = self.run.evidence.filter(kind="native_workspace").first()
        self.assertEqual(
            self.receipt(workspace_id=str(stale.operation_id)).status_code, 409
        )
        self.assertFalse(self.run.evidence.filter(kind=KIND).exists())
        self.project.mode = ProjectMode.OBSERVE
        self.project.save(update_fields=["mode"])
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "failed")
        self.assertTrue(self.run.evidence.filter(kind="native_termination").exists())
        self.assert_no_publication()

    def test_local_tree_mismatch_blocks_private_completion(self):
        self.run_to("finish_private_fix")
        self.state["native"]["candidate"]["workspace"]["tree_sha"] = "0" * 40
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "failed")
        self.assertIn(
            "differs from the inspected validated candidate", self.run.error_summary
        )
        self.assertFalse(self.run.evidence.filter(kind=KIND).exists())
        self.assert_no_publication()

    def test_local_git_timeout_terminates_and_finishes_private_run_as_failed(self):
        self.run_to("finish_private_fix")
        with patch(
            "viberr_runner.native_lifecycle.git",
            side_effect=TimeoutExpired(["git", "rev-parse"], 1),
        ):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "failed")
        self.assertIn(
            "Timed out checking the local private candidate", self.run.error_summary
        )
        self.assertTrue(self.run.evidence.filter(kind="native_termination").exists())
        self.assertIsNone(self.run.active_slot)

    def test_retry_before_first_intent_waits_for_confirmed_stop(self):
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())
        with self.assertRaisesMessage(ValidationError, "Stop and requeue running work"):
            delete_queue_item(self.item)
        summary = requeue_items(
            QueueItem.objects.filter(pk=self.item.pk), return_summary=True
        )
        self.assertEqual(summary["pending"], 1)
        self.run.refresh_from_db()
        self.assertEqual(self.run.active_slot, 1)
        confirmation = self.post(
            "runner_cancellation",
            {"claim_token": str(self.claim), "termination_confirmed": True},
        )
        self.assertEqual(confirmation.status_code, 409)
        attempted_finish = self.post(
            "runner_finish",
            {"claim_token": str(self.claim), "status": "failed", "outcome": "canceled"},
        )
        self.assertEqual(attempted_finish.status_code, 409)
        self.state["run"]["run"] = self.host.client.reconcile(str(self.run.pk))["run"]
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")
        self.assertTrue(self.run.evidence.filter(kind="native_termination").exists())
        self.assertEqual(self.item.status, "queued")
        self.assertIsNone(self.run.active_slot)
        self.assert_no_publication()

    def interrupt_first_intent(self, receipt_state):
        self.run_to("factory")
        original = self.host.client.request
        confirmed = None

        def lose_intent_response(method, path, payload=None):
            nonlocal confirmed
            if path.endswith("/artifacts/") and payload["kind"] == "native_intent":
                if receipt_state != "absent":
                    confirmed = original(method, path, payload)
                raise AmbiguousRequest("Fixture lost the first native intent response.")
            return original(method, path, payload)

        with patch.object(
            self.host.client, "request", side_effect=lose_intent_response
        ):
            with self.assertRaises(AmbiguousRequest):
                self.engine().step(self.state)
        self.state = self.journal.load()
        request = self.state["request"]
        identity = request["payload"]["operation_id"]
        self.assertEqual(request["status"], "pending")
        self.assertFalse(self.state["native"].get("intents"))
        if receipt_state in {"received", "acknowledged"}:
            request.update(status="received", response=confirmed)
        if receipt_state == "acknowledged":
            record = next(
                entry
                for entry in self.state["native"]["metadata"].values()
                if entry["operation_id"] == identity
            )
            record["acknowledged"] = True
        self.journal.save(self.state)
        return identity

    def assert_canceled_intent_restart(self, receipt_state):
        identity = self.interrupt_first_intent(receipt_state)
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        self.state = self.journal.load()
        self.state["run"]["run"] = self.host.client.reconcile(str(self.run.pk))["run"]
        original = self.host.client.request

        def refuse_dispatch(method, path, payload=None):
            if path.endswith("/artifacts/") and payload["kind"] == "native_intent":
                self.fail("Cancellation replayed the original intent POST.")
            return original(method, path, payload)

        with patch.object(self.host.client, "request", side_effect=refuse_dispatch):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")
        self.assertIsNone(self.run.active_slot)
        receipt = self.run.evidence.get(kind="native_termination").payload
        self.assertEqual(
            receipt["intent_ids"], [] if receipt_state == "absent" else [identity]
        )
        self.assertEqual(self.executor.started, [])

    def test_cancel_after_lost_first_intent_response_recovers_confirmed_operation(self):
        self.assert_canceled_intent_restart("pending")

    def test_cancel_restores_first_intent_with_saved_response(self):
        self.assert_canceled_intent_restart("received")

    def test_cancel_restores_first_intent_acknowledged_before_ownership_map(self):
        self.assert_canceled_intent_restart("acknowledged")

    def test_cancel_does_not_dispatch_an_intent_absent_on_readback(self):
        self.assert_canceled_intent_restart("absent")

    def test_expired_private_attempt_fences_late_intent_and_reports_failure(self):
        self.interrupt_first_intent("absent")
        after_deadline = datetime.fromisoformat(
            self.state["native"]["deadline"]
        ) + timedelta(seconds=1)
        with patch.object(timezone, "now", return_value=after_deadline):
            late = self.post("runner_artifact", self.state["request"]["payload"])
        self.assertContains(late, "Private fix dispatch ended", status_code=409)
        with patch(
            "viberr_runner.native_lifecycle.utcnow", return_value=after_deadline
        ):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "failed")
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())
        self.assertIsNone(self.run.active_slot)

    def test_missing_inventory_after_preparation_retains_private_slot(self):
        self.run_to("factory")
        inventory = self.engine().resources.path(str(self.run.pk))
        inventory.unlink()
        with self.assertRaisesMessage(
            ReconciliationRequired, "resource inventory is missing"
        ):
            self.engine().step(self.state)
        with patch(
            "viberr_executor.client.Client.from_environment",
            return_value=self.executor,
        ):
            Controller(self.host.client, self.journal).suspend_owned(self.state)
        self.assertIn(
            "resource inventory is missing", self.state["native_stop_uncertain"]
        )
        self.assertFalse(inventory.exists())
        self.engine().resources.controls(str(self.run.pk), self.executor, pause=True)
        self.assertFalse(inventory.exists())
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        self.state = self.journal.load()
        self.state["run"]["run"] = self.host.client.reconcile(str(self.run.pk))["run"]
        with self.assertRaisesMessage(
            ReconciliationRequired, "resource inventory is missing"
        ):
            self.engine().step(self.state)
        self.run.refresh_from_db()
        self.assertEqual(self.run.active_slot, 1)
        self.assertFalse(self.run.evidence.filter(kind="native_termination").exists())
        self.assertFalse(inventory.exists())

    def test_credential_like_diff_withheld_and_under_document_retention(self):
        self.run_to("finish_private_fix")
        reply = self.receipt(
            diff="diff --git a/answer.py b/answer.py\n+github-native-source-secret\n"
        )
        self.assertEqual(reply.status_code, 200, reply.content)
        entry = self.run.evidence.get(kind=KIND)
        self.assertEqual(
            (entry.payload["diff_status"], entry.payload["diff"]), ("withheld", "")
        )
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(private_fix_summary(self.run)["diff_status"], "withheld")
        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        saved = RunnerSettings.objects.get(pk=1)
        saved.log_retention_days = 1
        saved.plan_retention_days = 4
        saved.save()
        retention = purge_run(self.run.pk, now=self.run.finished_at + timedelta(days=2))
        self.assertIsNotNone(retention.logs_removed_at)
        self.assertIsNone(retention.documents_removed_at)
        self.assertTrue(self.run.evidence.filter(kind=KIND).exists())
        purge_run(self.run.pk, now=self.run.finished_at + timedelta(days=5))
        self.assertFalse(self.run.evidence.filter(kind=KIND).exists())
        self.assertEqual(private_fix_summary(self.run)["diff_status"], "expired")
        self.assertEqual(self.finish().status_code, 200)

    def test_document_expiry_removes_private_artifact_before_logs(self):
        self.run_to("finish_private_fix")
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(private_fix_summary(self.run)["diff_status"], "available")
        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        saved = RunnerSettings.objects.get(pk=1)
        saved.log_retention_days = 4
        saved.plan_retention_days = 1
        saved.save()
        retention = purge_run(self.run.pk, now=self.run.finished_at + timedelta(days=2))
        self.assertIsNone(retention.logs_removed_at)
        self.assertEqual(private_fix_summary(self.run)["diff_status"], "expired")
        self.assertFalse(self.run.evidence.filter(kind=KIND).exists())

    def test_preview_ingest_and_render_decrypt_only_claim_selected_credentials(self):
        self.run_to("finish_private_fix")
        selected = {self.backend.pk, self.source_read.pk}
        original = Credential.get_secret
        accessed = set()

        def decrypt(credential):
            if credential.pk is not None:
                self.assertIn(credential.pk, selected)
                accessed.add(credential.pk)
            return original(credential)

        with patch.object(Credential, "get_secret", autospec=True, side_effect=decrypt):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
            self.run.refresh_from_db()
            self.assertEqual(private_fix_summary(self.run)["diff_status"], "available")
        self.assertEqual(accessed, selected)

    def test_explicit_retry_after_bounded_failed_validation(self):
        self.executor.validation_failures = 30
        for _ in range(60):
            if self.engine().step(self.state) == "reporting_pending":
                break
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "failed")
        self.assertFalse(self.run.evidence.filter(kind=KIND).exists())
        self.assert_no_publication()
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "queued")

    def test_private_preflight_rejects_writer_even_with_its_grant(self):
        Run.objects.filter(pk=self.run.pk).update(
            state=Run.State.OBSOLETE, active_slot=None
        )
        saved = RunnerSettings.objects.get(pk=1)
        saved.repository_credential = self.github
        saved.save(update_fields=["repository_credential"])
        for credential, status in [(self.github, 400), (self.source_read, 200)]:
            response = self.github_preflight(credential)
            self.assertEqual(response.status_code, status, response.content)

    def test_private_preflight_checks_upstream_without_repository_write_permission(
        self,
    ):
        Run.objects.filter(pk=self.run.pk).update(
            state=Run.State.OBSOLETE, active_slot=None
        )
        project = configuration_document(self.runner)["projects"][0]
        RunnerPreflightGrant.objects.create(
            runner=self.runner, credential=self.source_read
        )
        preflight = NativePreflight(
            self.host.client, self.executor, self.journal, profile=self.profile
        )
        report = {}
        repository_identity = {
            "owner_id": 456,
            "repository": "example/configured",
            "default_branch": "main",
        }
        with (
            patch(
                "viberr_runner.native_github.NativeGitHub.repository",
                return_value=(repository_identity, {"push": False}),
            ),
            patch(
                "viberr_runner.native_github.NativeGitHub.base_sha",
                return_value="1" * 40,
            ) as base,
        ):
            preflight.check_coding_project(
                project,
                ExecutionPolicy.from_data(project["execution_policy"]),
                self.executor.capabilities(),
                report,
            )
        self.assertTrue(report["repository"]["read_verified"])
        self.assertFalse(report["repository"]["write_verified"])
        base.assert_called_once_with(
            {"repository": "example/configured", "base_branch": "main"}
        )
        self.assert_no_publication()
        with (
            patch(
                "viberr_runner.native_github.NativeGitHub.repository",
                return_value=(repository_identity, {"push": False}),
            ),
            patch(
                "viberr_runner.native_github.NativeGitHub.base_sha",
                side_effect=DeliveryError("Contents read permission unavailable."),
            ),
            patch.object(preflight, "account_readiness") as model,
        ):
            state = {"native_preflight": {"projects": {}}}
            self.assertEqual(
                preflight.select_projects(
                    configuration_document(self.runner),
                    state,
                    [self.project.pk],
                    workflow="coding",
                    dispatch_checkpoint=lambda **_: True,
                ),
                [],
            )
        model.assert_not_called()
        self.assertIn(
            "Contents read permission unavailable",
            state["native_preflight"]["projects"][str(self.project.pk)]["reason"],
        )

    def test_misrouted_github_grants_are_rejected_before_checkout_or_preflight_read(
        self,
    ):
        engine = self.engine()
        engine.state = self.state
        original = self.host.client.request

        def wrong_grant(method, path, payload=None):
            response = original(method, path, payload)
            if path.endswith("/secrets/"):
                response["credential"]["id"] = self.github.pk
            return response

        with patch.object(self.host.client, "request", side_effect=wrong_grant):
            with self.assertRaisesMessage(NativeFailure, "frozen GitHub source reader"):
                engine.secret("issue")
            Run.objects.filter(pk=self.run.pk).update(
                state=Run.State.OBSOLETE, active_slot=None
            )
            RunnerPreflightGrant.objects.create(
                runner=self.runner, credential=self.source_read
            )
            project = configuration_document(self.runner)["projects"][0]
            with (
                patch(
                    "viberr_runner.native_github.NativeGitHub.repository",
                    side_effect=AssertionError(
                        "Unverified grant attempted a GitHub read."
                    ),
                ),
                self.assertRaisesMessage(
                    NativeSessionError, "selected GitHub source reader"
                ),
            ):
                engine.preflight.check_coding_project(
                    project,
                    ExecutionPolicy.from_data(project["execution_policy"]),
                    self.executor.capabilities(),
                    {},
                )

    def test_supervisor_withholds_known_grant_material_before_transport(self):
        self.run_to("finish_private_fix")
        secret = "managed-subscription-login"
        original = self.host.client.request

        def inspect_request(method, path, payload=None):
            if path.endswith("/artifacts/") and payload.get("kind") == KIND:
                self.assertEqual(payload["data"]["diff_status"], "withheld")
                self.assertEqual(payload["data"]["diff"], "")
            return original(method, path, payload)

        with (
            patch.object(self.host.client, "request", side_effect=inspect_request),
            patch(
                "viberr_runner.private_fix.candidate_diff",
                return_value=(
                    f"diff --git a/answer.py b/answer.py\n+{secret}\n",
                    "available",
                ),
            ),
        ):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(
            self.run.evidence.get(kind=KIND).payload["diff_status"], "withheld"
        )

    def test_legacy_or_public_claim_cannot_submit_private_success(self):
        self.run_to("finish_private_fix")
        snapshot = self.run.configuration_snapshot.copy()
        for intent in (None, "publish"):
            if intent is None:
                snapshot.pop("fix_intent", None)
            else:
                snapshot["fix_intent"] = intent
            Run.objects.filter(pk=self.run.pk).update(configuration_snapshot=snapshot)
            with patch.object(
                Credential,
                "get_secret",
                side_effect=AssertionError(
                    "Invalid private result decrypted stored material."
                ),
            ):
                self.assertEqual(self.receipt().status_code, 409)
            self.assertEqual(self.finish().status_code, 409)


class PrivateFactoryWorker(PrivateFixWorker):
    def __init__(self, profile, state):
        super().__init__(profile)
        self.run_state = state
        criteria = [entry["id"] for entry in CRITERIA]
        self.results["build"] = {
            "summary": "Made the fixture change.",
            "criteria": criteria,
        }
        self.results["reviewer-code"] = {
            "verdict": "pass",
            "findings": [],
            "coverage": criteria,
        }

    def start(self, operation):
        role = self.manifests[operation]["profile_id"].removeprefix("factory-")
        if role == "decision":
            factory = self.run_state["native"]["factory"]
            artifacts, round_number = factory["artifacts"], factory["round"]
            self.results["decision"] = {
                "verdict": "ready",
                "rationale": "The required check and review passed.",
                "artifact_ids": [
                    artifacts[f"{name}:{round_number}"]["id"]
                    for name in ("checks", "routing", "reviewer-code")
                ],
            }
        self.mutate_source = role == "build"
        try:
            return super().start(operation)
        finally:
            self.mutate_source = False


@skipUnless(shutil.which("git"), "Private fix fixture requires Docker Git tooling")
@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PrivateFactoryFixTests(PrivateFixFixture, TestCase):
    def enqueue_native_task(self):
        item = super().enqueue_native_task()
        factory = {
            "schema_version": 1,
            "enabled": True,
            "roles": {
                role: {"model": "role-model", "instructions": ""} for role in BASE_ROLES
            },
        }
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={"factory": {"mode": "replace", "value": factory}},
        )
        return item

    def test_private_factory_fix_requires_current_review_and_decision(self):
        self.executor = PrivateFactoryWorker(self.profile, self.state)
        for _ in range(50):
            if (
                self.state.get("native", {}).get("factory", {}).get("stage")
                == "decision"
            ):
                break
            self.engine().step(self.state)
        self.assertTrue(
            self.run.factory_artifacts.filter(role="reviewer-code").exists()
        )
        self.assertFalse(self.run.factory_artifacts.filter(role="decision").exists())
        self.assertEqual(self.receipt().status_code, 409)
        self.assertEqual(self.finish().status_code, 409)
        self.run_to("finish_private_fix")
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, OUTCOME)
        self.assertEqual(
            self.run.factory_artifacts.get(role="decision").document["payload"][
                "verdict"
            ],
            "ready",
        )
        self.assertEqual(private_fix_summary(self.run)["diff_status"], "available")
        self.assert_no_publication()


class MixedPrivateFactoryWorker(PrivateFactoryWorker):
    def start(self, operation):
        manifest = self.manifests[operation]
        if self.states[operation]["state"] != "not-started" or not manifest[
            "profile_id"
        ].startswith("factory-"):
            return super().start(operation)
        context = json.loads(self.artifacts[manifest["context_digest"]])
        role = context["factory_role"]
        round_number = self.run_state["native"]["factory"]["round"]
        if role == "reviewer-code":
            changes_required = round_number == 1
            self.results[role].update(
                verdict="changes" if changes_required else "pass",
                findings=(
                    [
                        {
                            "id": "change-requested",
                            "summary": "Use the requested constant in the new fixture module.",
                            "evidence": ["unexpected.py holds the initial value."],
                            "criterion_ids": ["answer-test"],
                        }
                    ]
                    if changes_required
                    else []
                ),
            )
        super().start(operation)
        result = self.states[operation]["result"]
        if role == "build" and round_number == 2:
            source = self.artifacts[manifest["source_digest"]]
            files = unpack(self.outputs[operation])
            files["unexpected.py"] = (0o644, b"unexpected = False\n")
            self.outputs[operation] = pack(files)
            result["artifact"] = result_manifest(source, self.outputs[operation])
        if context["adapter"] == "claude":
            event = {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": str(uuid4()),
                "result": json.dumps(self.results[role]),
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
            self.logfiles[operation] = (json.dumps(event) + "\n").encode()
            result["log_digest"] = digest(self.logfiles[operation])
        return self.status(operation)


@skipUnless(shutil.which("git"), "Private fix fixture requires Docker Git tooling")
@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class MixedPrivateFactoryFixTests(PrivateFixFixture, TestCase):
    def enqueue_native_task(self):
        self.project.require_independent_review = True
        self.reviewer = Credential(
            name="Synthetic Claude review", provider="claude", kind="login"
        )
        self.reviewer.set_secret("managed-subscription-login")
        self.reviewer.save()
        verify_fixture_subscription(self.reviewer)
        RunnerPreflightGrant.objects.create(
            runner=self.runner, credential=self.reviewer
        )
        saved = RunnerSettings.objects.get(pk=1)
        saved.review_mode = RunnerSettings.RouteMode.EXPLICIT
        saved.review_credential = self.reviewer
        saved.review_model = "claude-sonnet-4-6"
        saved.save()
        approve_test_project(self.project, saved, require_independent_review=True)
        return super().enqueue_native_task()

    def test_mixed_review_requests_repair_and_fresh_checks_through_restart(self):
        self.executor = MixedPrivateFactoryWorker(self.profile, self.state)
        self.project.require_independent_review = False
        self.project.save(update_fields=["require_independent_review"])
        configuration = shared_configuration(self.runner)
        self.assertIn(
            self.reviewer.pk,
            {account["credential_id"] for account in configuration["accounts"]},
        )
        request = self.host.client.request
        attempted_forgery = []

        def reject_forged_reviewer(method, path, payload=None):
            data = (
                (payload or {}).get("data", {}).get("data", {})
                if (payload or {}).get("kind") == "native_intent"
                else {}
            )
            if (
                data.get("factory", {}).get("role") == "reviewer-code"
                and not attempted_forgery
            ):
                forged = deepcopy(payload)
                forged_data = forged["data"]["data"]
                forged_data["session"]["account"]["credential_id"] = self.backend.pk
                response = self.client.post(
                    path, forged, content_type="application/json"
                )
                self.assertEqual(response.status_code, 409, response.content)
                self.assertIn(b"frozen role/account/worker binding", response.content)
                attempted_forgery.append(True)
            return request(method, path, payload)

        with patch.object(
            self.host.client, "request", side_effect=reject_forged_reviewer
        ):
            for _ in range(40):
                if self.run.factory_artifacts.filter(
                    role="reviewer-code", round=1
                ).exists():
                    break
                self.engine().step(self.state)
            else:
                self.fail("Initial review was not recorded.")
        self.assertEqual(attempted_forgery, [True])
        self.assertEqual(self.finish().status_code, 409)
        self.state = self.journal.load()
        self.executor.run_state = self.state
        self.run_to("finish_private_fix")
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, OUTCOME)
        self.assert_no_publication()
        configuration = shared_configuration(self.runner)
        self.assertNotIn(
            self.reviewer.pk,
            {account["credential_id"] for account in configuration["accounts"]},
        )
        for role in ("build", "checks", "reviewer-code"):
            first = self.run.factory_artifacts.get(role=role, round=1).document
            second = self.run.factory_artifacts.get(role=role, round=2).document
            self.assertNotEqual(first["head_sha"], second["head_sha"])
            decision = self.run.factory_artifacts.get(role="decision", round=2).document
            self.assertEqual(second["head_sha"], decision["head_sha"])
        intents = self.run.evidence.filter(kind="native_intent", payload__kind="agent")
        self.assertEqual(intents.count(), 7)
        for entry in intents:
            role = entry.payload["data"]["factory"]["role"]
            account = entry.payload["data"]["session"]["account"]
            expected = (
                self.reviewer if role in {"reviewer-code", "decision"} else self.backend
            )
            self.assertEqual(
                (account["backend"], account["credential_id"]),
                (expected.provider, expected.pk),
            )
