"""Private review authorization, protected evidence and terminal replay."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from viberr_executor.artifacts import pack
from viberr_executor.contracts import digest
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner import native_contract as contract
from viberr_runner.native_cli import NativeCLIAdapter
from viberr_runner.native_sessions import NativeSession
from viberr_runner.review_contract import (
    REVIEW_PROMPT,
    incoming_batches,
    review_lines,
    review_source,
)
from viberr_runner.test_factory_spec_sessions import RoleExecutor
from viberr_runner.test_review_contract import review_bundle, review_finding
from work_queue.github import GitHubAPIError
from work_queue.test_review_queue import pull, reconcile

from .models import Run
from .native_services import selected_account
from .recovery_services import request_cancellation
from .retention import acknowledge, purge_run
from .services import RunConflict
from .test_native_protocol import NativeProtocolMixin
from .test_review_claims import ReviewClaimFixture


class ReviewEvidenceTests(ReviewClaimFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.run = self.claim_review()
        self.claim = self.run.item.claim_token
        executor = RoleExecutor(
            ValidationProfile("sha256:" + "a" * 64, "sha256:" + "a" * 64, "b" * 64)
        )
        profile = executor.role_profiles["reviewer-code"]
        self.worker_identity = executor.identity()
        self.source = pack({"review.json": (0o644, b"{}")})
        source_digest = digest(self.source)
        self.run.evidence.create(
            operation_id=uuid4(),
            kind="review_input",
            payload={
                "source_digest": source_digest,
                "lines": {"example.py": {"side": "right", "ranges": [[3, 6]]}},
                "role_profile": executor.capabilities()["factory_roles"][
                    "reviewer-code"
                ],
            },
        )
        account = selected_account(self.run)
        adapter = NativeCLIAdapter(None, account["backend"])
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
                "source_digest": source_digest,
                "context_digest": contract.digest(
                    adapter.context(
                        account, REVIEW_PROMPT, "login", factory_role="reviewer-code"
                    )
                ),
                "phase": "agent",
                "limits": profile.data()["limits"],
                "deadline": (timezone.now() + timedelta(seconds=120)).isoformat(),
                "network_hosts": list(profile.network_hosts),
            },
            self.worker_identity,
        )
        self.intent = contract.agent_intent(
            context_id=str(self.run.pk),
            context_digest=source_digest,
            policy_digest=self.run.configuration_snapshot["policy_digest"],
            attempt=0,
            session=self.session,
        )
        self.intent_id = str(uuid4())
        self.report = {
            "findings": [
                {
                    "path": "example.py",
                    "line": 3,
                    "impact": "An empty row now aborts the import.",
                    "evidence": "The parser indexes a field before checking for an empty row.",
                    "sensitive": False,
                }
            ]
        }
        self.live_check = self.enterContext(
            patch("runner_control.review_source.verify_review_source")
        )

    def post(self, name, **fields):
        return self.client.post(
            reverse(name, args=[self.run.pk]),
            {"claim_token": str(self.claim), **fields},
            content_type="application/json",
        )

    def artifact(self, kind, payload, operation_id=None):
        return self.post(
            "runner_artifact",
            kind=kind,
            data=payload,
            operation_id=operation_id or str(uuid4()),
        )

    def start(self):
        response = self.artifact("native_intent", self.intent, self.intent_id)
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def write_receipts(self, *, export=None, report=None, include_report_digest=True):
        exported = self.source if export is None else export
        observation = NativeProtocolMixin.observed(
            self, self.session.manifest["operation_id"], self.source, exported
        )
        outcome = {
            "result": observation["result"],
            "artifact": observation["result"]["artifact"],
            "source": exported,
            "successful": True,
            "session_id": "test-session",
            "agent_version": self.session.agent_version,
            "usage": {"input_tokens": 42},
            "usage_unit": "tokens",
        }
        report = self.report if report is None else report
        binding = (
            {"report_digest": contract.digest(report)} if include_report_digest else {}
        )
        response = self.artifact(
            "native_agent",
            contract.agent_result(
                intent_id=self.intent_id,
                session=self.session,
                outcome=outcome,
                observed=observation,
                **binding,
            ),
        )
        termination = contract.termination_record(
            intent_ids=[self.intent_id],
            operations=[observation],
            local_processes={},
            publications=[],
        )
        return response, termination

    def complete_receipts(self):
        agent, termination = self.write_receipts()
        self.assertEqual(agent.status_code, 200, agent.content)
        response = self.artifact("native_termination", termination)
        self.assertEqual(response.status_code, 200, response.content)

    def finish(self, **changes):
        request = {
            "status": "succeeded",
            "outcome": "reviewed",
            "review_report": self.report,
        }
        return self.post("runner_finish", **{**request, **changes})

    def batch_sessions(self):
        bundle = review_bundle()
        file = bundle["files"][0]
        bundle["files"] = [{**file, "path": f"src/file-{i:02}.py"} for i in range(9)]
        archives = [review_source(batch) for batch in incoming_batches(bundle)]
        entry = self.run.evidence.get(kind="review_input")
        entry.payload.update(
            source_digest=digest(review_source(bundle)),
            lines=review_lines(bundle, allow_batches=True),
            batches=[
                {"number": number, "digest": digest(source)}
                for number, source in enumerate(archives, 1)
            ],
        )
        entry.save(update_fields=["payload"])
        return [
            (
                source,
                replace(
                    self.session,
                    manifest={
                        **self.session.manifest,
                        "source_digest": digest(source),
                        "operation_id": str(uuid4()),
                    },
                ),
                str(uuid4()),
            )
            for source in archives
        ]

    def use_batch(self, batch):
        self.source, self.session, self.intent_id = batch
        self.intent = contract.agent_intent(
            context_id=str(self.run.pk),
            context_digest=digest(self.source),
            policy_digest=self.run.configuration_snapshot["policy_digest"],
            attempt=0,
            session=self.session,
        )

    def test_batch_dispatch_rejects_gaps_duplicate_results_and_operation_reuse(self):
        first, second = self.batch_sessions()
        self.use_batch(second)
        self.assertEqual(self.artifact("native_intent", self.intent).status_code, 409)
        self.use_batch(first)
        self.start()
        self.use_batch(second)
        self.assertEqual(self.artifact("native_intent", self.intent).status_code, 409)
        self.use_batch(first)
        agent, first_end = self.write_receipts(report={"findings": []})
        self.assertEqual(agent.status_code, 200, agent.content)
        duplicate, _ = self.write_receipts(report={"findings": []})
        self.assertEqual(duplicate.status_code, 409)
        self.use_batch(second)
        reused = deepcopy(self.intent)
        reused["data"]["session"]["manifest"]["operation_id"] = first[1].manifest[
            "operation_id"
        ]
        self.assertEqual(self.artifact("native_intent", reused).status_code, 409)
        self.start()
        self.assertEqual(
            self.artifact("native_termination", first_end).status_code, 409
        )
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 2)
        self.assertEqual(self.run.evidence.filter(kind="native_agent").count(), 1)

    def test_partial_termination_cannot_finish_an_incomplete_review(self):
        first, _ = self.batch_sessions()
        self.use_batch(first)
        self.start()
        agent, termination = self.write_receipts(report={"findings": []})
        self.assertEqual(agent.status_code, 200, agent.content)
        self.assertEqual(
            self.artifact("native_termination", termination).status_code, 200
        )
        self.assertEqual(self.finish(review_report={"findings": []}).status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())

    def test_combined_review_cannot_truncate_batches_to_meet_the_global_limit(self):
        first, second = self.batch_sessions()
        first_finding = review_finding(path="src/file-00.py")
        last_finding = review_finding(path="src/file-08.py")
        first_findings = [first_finding] * 10
        self.use_batch(first)
        self.start()
        agent, first_end = self.write_receipts(report={"findings": first_findings})
        self.assertEqual(agent.status_code, 200, agent.content)
        self.use_batch(second)
        self.start()
        agent, second_end = self.write_receipts(report={"findings": [last_finding]})
        self.assertEqual(agent.status_code, 200, agent.content)
        termination = {
            **first_end,
            "intent_ids": first_end["intent_ids"] + second_end["intent_ids"],
            "operations": first_end["operations"] + second_end["operations"],
        }
        modified = deepcopy(termination)
        modified["operations"][1]["receipt_digest"] = "a" * 64
        self.assertEqual(self.artifact("native_termination", modified).status_code, 409)
        modified = deepcopy(termination)
        modified["operations"][1]["execution_identity"]["worker_boot"] = str(uuid4())
        self.assertEqual(self.artifact("native_termination", modified).status_code, 409)
        response = self.artifact("native_termination", termination)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            self.finish(
                review_report={"findings": first_findings + [last_finding]}
            ).status_code,
            400,
        )
        for findings in (
            first_findings,
            [last_finding],
            first_findings[:-1] + [last_finding],
        ):
            with self.subTest(findings=len(findings)):
                self.assertEqual(
                    self.finish(review_report={"findings": findings}).status_code, 409
                )
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())

    def test_review_finish_requires_findings_in_pinned_batch_order(self):
        first, second = self.batch_sessions()
        first_finding = review_finding(path="src/file-00.py")
        last_finding = review_finding(path="src/file-08.py")
        self.use_batch(first)
        self.start()
        agent, first_end = self.write_receipts(report={"findings": [first_finding]})
        self.assertEqual(agent.status_code, 200, agent.content)
        self.use_batch(second)
        self.start()
        agent, second_end = self.write_receipts(report={"findings": [last_finding]})
        self.assertEqual(agent.status_code, 200, agent.content)
        termination = {
            **first_end,
            "intent_ids": first_end["intent_ids"] + second_end["intent_ids"],
            "operations": first_end["operations"] + second_end["operations"],
        }
        response = self.artifact("native_termination", termination)
        self.assertEqual(response.status_code, 200, response.content)
        reversed_report = {"findings": [last_finding, first_finding]}
        self.assertEqual(self.finish(review_report=reversed_report).status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())
        report = {"findings": [first_finding, last_finding]}
        self.assertEqual(self.finish(review_report=report).status_code, 200)
        self.assertEqual(self.run.evidence.get(kind="review_report").payload, report)

    def test_report_and_terminal_receipt_replay_survive_retention(self):
        self.start()
        self.complete_receipts()
        self.live_check.assert_not_called()
        self.assertEqual(self.finish(review_report={"findings": []}).status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())
        response = self.finish()
        self.assertEqual(response.status_code, 200, response.content)
        run = response.json()["run"]
        self.assertEqual(run["native_outcome"], "reviewed")
        self.assertEqual(run["result_url"], "")
        self.run.refresh_from_db()
        self.assertEqual(self.run.item.status, "succeeded")
        self.assertIsNone(self.run.active_slot)
        self.assertEqual(
            self.run.evidence.get(kind="review_report").payload, self.report
        )
        self.assertEqual(self.live_check.call_count, 2)

        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        purge_run(self.run.pk, timezone.now() + timedelta(days=1000))
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot["head_sha"], pull()["head_sha"])
        self.assertTrue(self.run.evidence.filter(kind="review_input").exists())
        self.assertEqual(
            self.run.evidence.get(kind="review_report").payload, self.report
        )
        self.live_check.reset_mock(side_effect=True)
        self.live_check.side_effect = GitHubAPIError("network unavailable")
        self.assertEqual(self.finish().status_code, 200)
        self.assertEqual(self.finish(review_report={"findings": []}).status_code, 409)
        self.assertEqual(self.finish(claim_token=str(uuid4())).status_code, 409)
        self.live_check.assert_not_called()

    def test_fail_closed_on_stale_provider_or_current_authority(self):
        self.start()
        self.complete_receipts()
        self.live_check.side_effect = GitHubAPIError("do not include raw provider text")
        response = self.finish()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("raw provider text", response.content.decode())
        self.live_check.side_effect = RunConflict("The pull request revision changed.")
        self.assertEqual(self.finish().status_code, 409)
        self.live_check.side_effect = lambda *_: reconcile(
            self.project.pk, pull(head_sha="c" * 40)
        )
        self.assertEqual(self.finish().status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertEqual(
            self.post("runner_cancellation", termination_confirmed=True).status_code,
            200,
        )
        response = self.post(
            "runner_finish",
            status="failed",
            outcome="canceled",
            error_summary="The pull request revision changed.",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.run.refresh_from_db()
        self.assertIsNone(self.run.active_slot)
        self.assertEqual(self.run.item.status, "queued")

    def test_finish_requires_termination_and_safe_anchored_findings(self):
        self.start()
        clean = {"findings": []}
        agent, termination = self.write_receipts(report=clean)
        self.assertEqual(agent.status_code, 200, agent.content)
        self.assertEqual(self.finish().status_code, 409)
        self.assertEqual(
            self.artifact("native_termination", termination).status_code, 200
        )
        finding = self.report["findings"][0]
        for changes in (
            {"line": True},
            {"line": 100},
            {"path": "untouched.py"},
            {"evidence": "review-issue-read-secret"},
            {"evidence": "review-runner-token"},
        ):
            with self.subTest(changes=changes):
                forged = {"findings": [{**finding, **changes}]}
                self.assertEqual(self.finish(review_report=forged).status_code, 400)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())
        response = self.finish(review_report=clean)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.run.evidence.get(kind="review_report").payload, clean)

    def test_dispatch_binds_fixed_prompt_and_single_operation(self):
        self.live_check.side_effect = GitHubAPIError("network unavailable")
        tampered = deepcopy(self.intent)
        tampered["data"]["session"]["manifest"]["context_digest"] = "f" * 64
        self.assertEqual(self.artifact("native_intent", tampered).status_code, 409)
        first = self.start()
        replay = self.start()
        self.assertEqual(
            first.json()["evidence"]["id"], replay.json()["evidence"]["id"]
        )
        self.assertEqual(self.artifact("native_intent", self.intent).status_code, 409)
        self.live_check.assert_not_called()
        result, termination = self.write_receipts(
            export=pack({"review.json": (0o644, b"...")})
        )
        self.assertEqual(result.status_code, 409)
        self.assertEqual(
            self.artifact("native_termination", termination).status_code, 200
        )
        self.live_check.side_effect = None
        self.assertEqual(self.finish().status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())

    def test_dispatch_rechecks_local_permissions_without_github(self):
        self.settings.paused = True
        self.settings.save(update_fields=["paused"])
        self.assertEqual(self.artifact("native_intent", self.intent).status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())
        self.live_check.assert_not_called()

    def test_successful_reviewer_result_requires_report_digest(self):
        self.start()
        agent, termination = self.write_receipts(include_report_digest=False)
        self.assertEqual(agent.status_code, 409, agent.content)
        self.assertEqual(
            self.artifact("native_termination", termination).status_code, 200
        )
        self.assertEqual(self.finish().status_code, 409)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())

    def test_cancel_requires_original_termination_and_recovers_claim(self):
        self.start()
        request_cancellation(self.run.pk)
        response = self.client.post(
            reverse("runner_recover", args=[self.run.pk]),
            {},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["item"]["claim_token"], str(self.claim))
        self.assertEqual(
            self.post("runner_cancellation", termination_confirmed=True).status_code,
            409,
        )
        self.complete_receipts()
        response = self.post("runner_cancellation", termination_confirmed=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            self.post(
                "runner_finish",
                status="failed",
                outcome="canceled",
                review_report=self.report,
            ).status_code,
            400,
        )
        self.assertEqual(self.finish().status_code, 409)
        response = self.post(
            "runner_finish",
            status="failed",
            outcome="canceled",
            error_summary="Operator canceled.",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(self.run.evidence.filter(kind="review_report").exists())
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")
        self.assertIsNone(self.run.active_slot)

    def test_coding_routes_and_generic_evidence_cannot_write_review_data(self):
        for kind in (
            "review_input",
            "review_report",
            "verified_delivery",
            "native_workspace",
            "log",
        ):
            with self.subTest(kind=kind):
                self.assertEqual(self.artifact(kind, {}).status_code, 409)
        self.assertEqual(
            self.post(
                "runner_progress", operation_id=str(uuid4()), stage="review"
            ).status_code,
            409,
        )
        for route in ("runner_contexts", "runner_plans", "runner_factory_artifacts"):
            self.assertEqual(
                self.post(route, operation_id=str(uuid4()), document={}).status_code,
                409,
            )
        self.assertEqual(self.post("runner_refresh_source").status_code, 409)
        self.assertEqual(
            self.post("runner_native_status", sequence=1, stage="delivery").status_code,
            409,
        )
        self.assertEqual(
            self.post("runner_native_status", sequence=1, stage="review").status_code,
            200,
        )
        self.assertEqual(
            self.post(
                "runner_native_status",
                sequence=2,
                stage="review",
                factory_role="reviewer-code",
            ).status_code,
            409,
        )
        self.assertEqual(self.run.evidence.count(), 1)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class CodingEvidenceTests(NativeProtocolMixin, TestCase):
    def test_coding_agent_rejects_review_report_digest(self):
        self.complete_agent()
        agent = self.run.evidence.get(kind="native_agent")
        response = self.post(
            "runner_artifact",
            {
                "claim_token": str(self.claim),
                "operation_id": str(uuid4()),
                "kind": "native_agent",
                "data": {**agent.payload, "report_digest": "a" * 64},
            },
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(self.run.evidence.filter(kind="native_agent").count(), 1)
