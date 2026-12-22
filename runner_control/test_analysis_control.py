"""Claim, credential and protected evidence boundaries for scheduled scans."""

from copy import deepcopy
from datetime import UTC, timedelta
from unittest.mock import patch
from uuid import uuid4, uuid5

from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from credentials.models import RunnerPreflightGrant
from projects.models import Project, ValidationChecks
from vibearr_executor.contracts import digest
from vibearr_executor.validation_profile import ValidationProfile
from vibearr_runner import native_contract as contract
from vibearr_runner.analysis_contract import (
    ANALYSIS_PROMPT,
    analysis_files,
    analysis_source,
    probe_source,
)
from vibearr_runner.native_cli import NativeCLIAdapter
from vibearr_runner.native_sessions import NativeSession
from vibearr_runner.native_validation import CandidateSource, ValidationRunner
from vibearr_runner.review_contract import REVIEW_PROMPT, blob_sha
from vibearr_runner.test_factory_spec_sessions import RoleExecutor
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem
from work_queue.services import enqueue_item, reconcile_analysis

from .configuration import configuration_document
from .models import Run
from .native_services import native_policy, selected_account
from .recovery_services import request_cancellation
from .retention import acknowledge, purge_run
from .test_native_protocol import NativeProtocolMixin
from .test_review_claims import ReviewClaimFixture
from .test_support import approve_test_project


PAUSED = {"error": "Native execution is paused.", "code": "analysis_paused"}


class AnalysisFixture(ReviewClaimFixture):
    make_review_item = False

    def setUp(self):
        super().setUp()
        self.project.review_prs = False
        self.project.analyze_project = True
        self.project.base_branch = "main"
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save()
        self.repository = self.review_credential(
            "Publication", "github", "token", "analysis-publication-test-secret"
        )
        self.settings.repository_credential = self.repository
        self.settings.save(update_fields=["repository_credential"])
        self.revision = {
            "repository_id": self.project.github_repository_id,
            "owner_id": self.project.github_owner_id,
            "branch": "main",
            "sha": "a" * 40,
            "day": timezone.now().astimezone(UTC).date().isoformat(),
        }
        self.reconcile_scan()

    @transaction.atomic
    def reconcile_scan(self):
        reconcile_analysis(self.project, self.revision)
        Project.objects.filter(pk=self.project.pk).update(
            sync_analysis_failed=False, sync_analysis_not_before=None
        )
        self.project.refresh_from_db()

    def claim_analysis(self, *, expected_state=Run.State.ACTIVE, **selectors):
        if expected_state == Run.State.ACTIVE:
            item = QueueItem.objects.get(
                project=self.project,
                source=QueueItem.Source.ANALYSIS,
                status=QueueItem.Status.QUEUED,
            )
            selectors = {"item_id": item.pk, **selectors}
        response = self.configured_review_claim(**selectors)
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(pk=response.json()["run"]["id"])
        self.assertEqual(run.state, expected_state, response.content)
        return run

    def candidates(self, **params):
        response = self.client.get(reverse("runner_candidates"), params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def grant(self, run, purpose, scope="run"):
        return self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": scope,
                "run_id": str(run.pk),
                "claim_token": str(run.item.claim_token),
                "purpose": purpose,
            },
            content_type="application/json",
        )

    def set_pause(self, paused):
        self.settings.paused = paused
        self.settings.save(update_fields=["paused"])

    def assert_paused(self, response):
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json(), PAUSED)


class AnalysisClaimTests(AnalysisFixture, TestCase):
    def test_private_scan_dispatches_with_no_publication_connection(self):
        self.settings.repository_credential = None
        self.settings.save(update_fields=["repository_credential"])

        run = self.claim_analysis()

        self.assertNotIn("filing", run.configuration_snapshot)
        self.assertEqual(self.grant(run, "implementation").status_code, 200)
        self.assertEqual(self.grant(run, "repository").status_code, 400)

    def test_scan_is_explicit_and_coding_keeps_its_own_authority(self):
        manual = enqueue_item(project=self.project, title="Existing manual task")
        for ready in (self.candidates(), self.candidates(manual_only="true")):
            [candidate] = ready["items"]
            self.assertEqual(
                (candidate["workflow"], candidate["project_id"]),
                ("analysis", self.project.pk),
            )
        for fields in (
            {"analysis_project_ids": [self.project.pk], "project_ids": None},
            {"analysis_project_ids": [True]},
            {"analysis_project_ids": [self.project.pk, self.project.pk]},
        ):
            self.assertEqual(self.configured_review_claim(**fields).status_code, 400)
        response = self.configured_review_claim(settle_empty=True)
        self.assertEqual(response.json()["run"]["state"], Run.State.EMPTY)
        approve_test_project(self.project, self.settings, publish_prs=True)
        ready = self.candidates()["items"]
        self.assertEqual(
            {(row["workflow"], row["project_id"]) for row in ready},
            {("native", self.project.pk), ("analysis", self.project.pk)},
        )
        self.assertIn(manual.pk, [row["item_id"] for row in ready])

        run = self.claim_analysis(manual_only=True)
        self.assertEqual(run.state, Run.State.ACTIVE)
        self.assertEqual(run.item.source, QueueItem.Source.ANALYSIS)
        self.assertEqual(run.configuration_snapshot["analysis"], self.revision)
        self.assertEqual(run.source_snapshot, self.revision)
        self.assertEqual(run.item.source_snapshot, self.revision)
        self.assertEqual(
            {
                entry["id"]
                for entry in run.configuration_snapshot["credential_references"]
            },
            {self.login.pk, self.issue.pk},
        )
        for key in ("review", "feedback", "fork"):
            self.assertNotIn(key, run.configuration_snapshot)
        self.assertEqual(self.configured_review_claim(run.pk).status_code, 409)
        self.assertEqual(
            self.configured_review_claim(
                run.pk, analysis_project_ids=[self.project.pk]
            ).status_code,
            200,
        )

    def test_disabled_and_unsupported_configs_cannot_claim_scan(self):
        self.project.validation_profile = ValidationChecks.VIBEARR
        self.project.save(update_fields=["validation_profile"])
        [configuration] = configuration_document(self.runner)["projects"]
        self.assertFalse(configuration["analysis_dispatch_available"])
        self.assertEqual(
            configuration["analysis_errors"][0]["code"], "unsupported_analysis_checks"
        )
        self.claim_analysis(expected_state=Run.State.EMPTY)
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.analyze_project = False
        self.project.save(update_fields=["analyze_project", "validation_profile"])
        self.assertEqual(
            [
                row
                for row in self.candidates()["items"]
                if row["workflow"] == "analysis"
            ],
            [],
        )
        self.claim_analysis(expected_state=Run.State.EMPTY)

    def test_reenabled_analysis_waits_for_successful_base_branch_reconciliation(self):
        self.project.monitored = False
        self.project.save(update_fields=["monitored"])
        self.project.monitored = True
        self.project.save(update_fields=["monitored"])
        self.assertTrue(self.project.sync_analysis_failed)
        self.assertEqual(
            [
                row
                for row in self.candidates()["items"]
                if row["workflow"] == "analysis"
            ],
            [],
        )
        self.claim_analysis(expected_state=Run.State.EMPTY)
        self.reconcile_scan()
        self.assertEqual(self.claim_analysis().source_snapshot, self.revision)

    def test_only_selected_model_grant_with_current_analysis_authority(self):
        RunnerPreflightGrant.objects.create(
            runner=self.runner, credential=self.repository
        )
        preflight = self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": "preflight",
                "backend": "github",
                "credential_id": self.repository.pk,
                "project_id": self.project.pk,
            },
            content_type="application/json",
        )
        self.assertEqual(preflight.status_code, 400)
        run = self.claim_analysis()
        self.assertEqual(
            self.grant(run, "implementation").json()["credential"]["id"], self.login.pk
        )
        for purpose in ("issue", "repository", "implementation"):
            self.assertEqual(
                self.grant(run, purpose, "reconciliation").status_code, 400
            )
        for purpose in ("issue", "repository"):
            self.assertEqual(self.grant(run, purpose).status_code, 400)
        self.set_pause(True)
        self.assert_paused(self.grant(run, "implementation"))
        self.issue.revoke()
        self.assertEqual(self.grant(run, "implementation").status_code, 409)


class AnalysisEvidenceFixture(AnalysisFixture):
    content = "def average(values):\n    return sum(values) / len(values)\n"

    def setUp(self):
        super().setUp()
        self.prepare_analysis_claim()
        self.run = self.claim_analysis()
        self.claim = self.run.item.claim_token
        installed = ValidationProfile(
            "sha256:" + "a" * 64, "sha256:" + "a" * 64, "b" * 64
        )
        self.executor = RoleExecutor(installed)
        self.worker_identity = self.executor.identity()
        self.profile = installed.for_recipe(ValidationChecks.STDLIB)
        self.executor.profiles.extend(self.profile.executor_profiles())
        self.bundle = {
            "analysis": self.revision,
            "files": [
                {
                    "path": "example.py",
                    "sha": blob_sha(self.content.encode(), 40),
                    "content": self.content,
                }
            ],
        }
        self.source = analysis_source(self.bundle)
        self.source_digest = digest(self.source)
        reviewer = self.executor.capabilities()["factory_roles"]["reviewer-code"]
        reviewer["qualification"]["checks"]["private_analysis_no_execution"] = True
        self.analysis_input = self.run.evidence.create(
            operation_id=uuid5(self.run.pk, "analysis_input"),
            kind="analysis_input",
            payload={
                "source_digest": self.source_digest,
                "files": analysis_files(self.bundle),
                "role_profile": reviewer,
            },
        )
        self.report = {
            "finding": {
                "kind": "crash",
                "path": "example.py",
                "line": 2,
                "impact": "Empty samples abort a requested average.",
                "evidence": "The empty collection supplies a zero divisor.",
                "expected": "Handle an empty sample explicitly.",
                "sensitive": False,
                "probe": {
                    "function": "average",
                    "control": [[1, 2]],
                    "args": [[]],
                    "error": "ZeroDivisionError",
                },
            }
        }
        self.deadline = (timezone.now() + timedelta(seconds=120)).isoformat()
        self.agent_id = str(uuid4())
        self.operations = []
        self.intents = []
        self.live_check = self.enterContext(
            patch("runner_control.analysis_source.verify_analysis_source")
        )

    def prepare_analysis_claim(self):
        pass

    def post(self, name, **fields):
        return self.client.post(
            reverse(name, args=[self.run.pk]),
            {"claim_token": str(self.claim), **fields},
            content_type="application/json",
        )

    def artifact(self, kind, data, operation_id=None):
        return self.post(
            "runner_artifact",
            kind=kind,
            data=data,
            operation_id=operation_id or str(uuid4()),
        )

    def agent_intent(self, prompt):
        account = selected_account(self.run)
        adapter = NativeCLIAdapter(None, account["backend"])
        profile = self.executor.role_profiles["reviewer-code"]
        self.session = NativeSession(
            account["backend"],
            adapter.version,
            account,
            "login",
            profile.image,
            self.worker_identity["binding_digest"],
            {
                "schema_version": 1,
                "run_id": str(self.run.pk),
                "operation_id": str(uuid4()),
                "profile_id": profile.profile_id,
                "profile_digest": profile.digest,
                "source_digest": self.source_digest,
                "context_digest": contract.digest(
                    adapter.context(
                        account, prompt, "login", factory_role="reviewer-code"
                    )
                ),
                "phase": "agent",
                "limits": profile.data()["limits"],
                "deadline": self.deadline,
                "network_hosts": list(profile.network_hosts),
            },
            self.worker_identity,
        )
        return contract.agent_intent(
            context_id=str(self.run.pk),
            context_digest=self.source_digest,
            policy_digest=self.run.configuration_snapshot["policy_digest"],
            attempt=0,
            session=self.session,
        )

    def start_agent(self):
        response = self.artifact(
            "native_intent", self.agent_intent(ANALYSIS_PROMPT), self.agent_id
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.intents.append(self.agent_id)

    def record_agent(self, export=None):
        observation = NativeProtocolMixin.observed(
            self,
            self.session.manifest["operation_id"],
            self.source,
            self.source if export is None else export,
        )
        value = {
            "schema_version": 1,
            "intent_id": self.agent_id,
            "receipt": contract.receipt_summary(observation),
            "successful": True,
            "session_id": "fixture",
            "agent_version": self.session.agent_version,
            "usage": [],
            "report_digest": contract.digest(self.report),
        }
        response = self.artifact("native_agent", value)
        if response.status_code == 200:
            self.operations.append(observation)
        return response

    def prepare_validation(self, archive, **changes):
        archive_sha = digest(archive)
        session = ValidationRunner(self.executor).prepare(
            run_id=str(self.run.pk),
            attempt_id=changes.get(
                "attempt_id", str(uuid5(self.run.pk, "analysis-probe"))
            ),
            source=CandidateSource(self.revision["sha"], archive_sha, archive),
            profile=self.profile,
            policy=native_policy(self.run),
            deadline=self.deadline,
        )
        return contract.validation_intent(
            context_id=str(self.run.pk),
            context_digest=self.source_digest,
            policy_digest=native_policy(self.run).digest,
            attempt=0,
            session=session,
            workspace_id=str(self.run.pk),
        )

    def finish(self, **changes):
        return self.post(
            "runner_finish",
            **{
                "status": "succeeded",
                "outcome": "analyzed",
                "analysis_report": self.report,
                **changes,
            },
        )

    def terminate(self):
        terminal = contract.termination_record(
            intent_ids=self.intents,
            operations=self.operations,
            local_processes={},
            publications=[],
        )
        response = self.artifact("native_termination", terminal)
        self.assertEqual(response.status_code, 200, response.content)


class AnalysisEvidenceTests(AnalysisEvidenceFixture, TestCase):
    def test_scan_cannot_create_coding_or_publication_resources_or_proof(self):
        for kind in (
            "analysis_input",
            "analysis_probe",
            "analysis_report",
            "native_workspace",
            "native_delivery",
            "verified_delivery",
        ):
            with self.subTest(kind=kind):
                self.assertEqual(self.artifact(kind, {}).status_code, 409)
        for kind in ("analysis_input", "analysis_probe", "analysis_report"):
            self.assertEqual(
                self.artifact(
                    "native_intent", {}, str(uuid5(self.run.pk, kind))
                ).status_code,
                409,
            )
        self.assertEqual(
            self.post(
                "runner_contexts", operation_id=str(uuid4()), document={}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(
                "runner_plans", operation_id=str(uuid4()), document={}
            ).status_code,
            409,
        )
        self.assertEqual(self.post("runner_refresh_source").status_code, 409)
        self.assertEqual(
            self.post("runner_native_status", sequence=1, stage="build").status_code,
            409,
        )
        self.assertEqual(
            self.post(
                "runner_native_status",
                sequence=1,
                stage="review",
                factory_role="reviewer-code",
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(
                "runner_native_status",
                sequence=1,
                stage="validation",
                validation_status="passed",
            ).status_code,
            409,
        )
        self.assertEqual(
            self.finish(
                result_url="https://github.com/example/project/pull/1"
            ).status_code,
            400,
        )
        self.assertEqual(self.finish(outcome="delivered").status_code, 400)

    def test_agent_result_report_digest_and_unverified_crash(self):
        self.assertEqual(
            self.artifact(
                "native_intent", self.agent_intent(REVIEW_PROMPT)
            ).status_code,
            409,
        )
        self.start_agent()
        modified = analysis_source(
            {**self.bundle, "analysis": {**self.revision, "sha": "b" * 40}}
        )
        self.assertEqual(self.record_agent(export=modified).status_code, 409)
        self.assertEqual(self.record_agent().status_code, 200)
        self.assertEqual(self.finish().status_code, 409)
        self.terminate()
        self.assertEqual(
            self.finish(analysis_report={**self.report, "verified": True}).status_code,
            400,
        )
        self.assertEqual(
            self.finish(analysis_report={"finding": None}).status_code, 409
        )
        self.assertEqual(self.finish().status_code, 200)
        self.assertEqual(
            self.run.evidence.get(kind="analysis_report").payload,
            {**self.report, "verified": False},
        )

    def test_review_only_worker_proof_cannot_register_analysis_intent(self):
        payload = deepcopy(self.analysis_input.payload)
        del payload["role_profile"]["qualification"]["checks"][
            "private_analysis_no_execution"
        ]
        self.run.evidence.filter(pk=self.analysis_input.pk).update(payload=payload)
        response = self.artifact("native_intent", self.agent_intent(ANALYSIS_PROMPT))
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())

    def test_paused_reviewer_intent_and_receipt_can_retry_after_resume(self):
        intent = self.agent_intent(ANALYSIS_PROMPT)
        self.set_pause(True)
        self.assert_paused(self.artifact("native_intent", intent, self.agent_id))
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())
        self.set_pause(False)
        accepted = self.artifact("native_intent", intent, self.agent_id)
        self.assertEqual(accepted.status_code, 200, accepted.content)

        self.set_pause(True)
        self.assert_paused(self.record_agent())
        self.assertFalse(self.run.evidence.filter(kind="native_agent").exists())
        self.set_pause(False)
        accepted = self.record_agent()
        self.assertEqual(accepted.status_code, 200, accepted.content)

    def test_probe_requires_exact_archive_receipt_and_worker(self):
        self.start_agent()
        self.assertEqual(self.record_agent().status_code, 200)
        archive = probe_source(self.report, self.content)
        intent = self.prepare_validation(archive)
        self.assertEqual(self.artifact("native_intent", intent).status_code, 409)
        self.run.evidence.create(
            operation_id=uuid5(self.run.pk, "analysis_probe"),
            kind="analysis_probe",
            payload={
                "source_digest": digest(archive),
                "report_digest": contract.digest(self.report),
            },
        )
        wrong_attempt = self.prepare_validation(archive, attempt_id=str(uuid4()))
        self.assertEqual(self.artifact("native_intent", wrong_attempt).status_code, 409)
        unrelated = self.prepare_validation(self.source, attempt_id=str(uuid4()))
        self.assertEqual(self.artifact("native_intent", unrelated).status_code, 409)
        validation_id = str(uuid4())
        response = self.artifact("native_intent", intent, validation_id)
        self.assertEqual(response.status_code, 200, response.content)
        self.intents.append(validation_id)
        operation = intent["data"]["operations"][0]["manifest"]["operation_id"]
        observation = NativeProtocolMixin.observed(self, operation, archive, archive)
        receipt = contract.receipt_summary(observation)
        result = {
            "schema_version": 1,
            "intent_id": validation_id,
            "state": "passed",
            "checks": [{"id": "unittest", "receipt": receipt}],
            **{
                key: intent["data"][key]
                for key in (
                    "run_id",
                    "tree_sha",
                    "source_digest",
                    "profile",
                    "provenance",
                )
            },
        }
        for changes in (
            {"export_digest": self.source_digest},
            {
                "execution_identity": {
                    **self.worker_identity,
                    "worker_boot": str(uuid4()),
                }
            },
        ):
            incorrect = deepcopy(result)
            incorrect["checks"][0]["receipt"].update(changes)
            self.assertEqual(
                self.artifact("native_validation", incorrect).status_code, 409
            )
        self.assertEqual(self.artifact("native_validation", result).status_code, 200)
        self.operations.append(observation)
        self.terminate()
        self.assertEqual(self.finish().status_code, 200)
        self.run.refresh_from_db()
        expected = {**self.report, "verified": True}
        self.assertEqual(
            self.run.evidence.get(
                operation_id=uuid5(self.run.pk, "analysis_report")
            ).payload,
            expected,
        )
        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        purge_run(self.run.pk, timezone.now() + timedelta(days=1000))
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, self.revision)
        self.assertEqual(
            self.run.evidence.get(kind="analysis_report").payload, expected
        )
        self.live_check.reset_mock()
        self.assertEqual(self.finish().status_code, 200)
        self.live_check.assert_not_called()

    def test_revoked_authority_and_source_failure_block_reporting(self):
        self.start_agent()
        self.assertEqual(self.record_agent().status_code, 200)
        self.terminate()
        self.live_check.side_effect = GitHubAPIError("raw provider response")
        response = self.finish()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"raw provider response", response.content)
        self.live_check.side_effect = None
        self.issue.revoke()
        self.assertEqual(self.finish().status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="analysis_report").exists())
        request_cancellation(self.run.pk)
        self.assertEqual(
            self.post("runner_cancellation", termination_confirmed=True).status_code,
            200,
        )
        self.assertEqual(
            self.post("runner_finish", status="failed", outcome="canceled").status_code,
            200,
        )

    def test_pause_after_source_verification_preserves_claim_for_finish_retry(self):
        self.start_agent()
        self.assertEqual(self.record_agent().status_code, 200)
        self.terminate()

        def pause_after_verification(*_):
            self.set_pause(True)

        self.live_check.side_effect = pause_after_verification
        self.assert_paused(self.finish())
        self.live_check.assert_called_once()
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertEqual(self.run.item.status, QueueItem.Status.RUNNING)
        self.assertEqual(self.run.item.claim_token, self.claim)
        self.assertFalse(self.run.evidence.filter(kind="analysis_report").exists())

        self.set_pause(False)
        self.live_check.side_effect = None
        accepted = self.finish()
        self.assertEqual(accepted.status_code, 200, accepted.content)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.COMPLETED)
        self.assertEqual(self.run.native_outcome, "analyzed")
        self.assertEqual(
            self.run.evidence.get(kind="analysis_report").payload["finding"],
            self.report["finding"],
        )
