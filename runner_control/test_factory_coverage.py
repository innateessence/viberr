"""The owned app gates require exact completed native review stages."""

from copy import deepcopy
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from credentials.test_models import TEST_KEY
from viberr_runner import native_contract as native
from viberr_runner.factory_contract import combine_review_reports, coverage_receipt
from viberr_runner.factory_coverage import review_inputs_digest
from viberr_runner.factory_routing import route
from viberr_runner.native_codex import CODEX_VERSION
from viberr_runner.native_sessions import NativeSession

from .factory_delivery import validate_factory_workspace
from .factory_native import artifact_record
from .private_fix_evidence import bound_result
from .services import RunConflict
from .test_factory_native import FactoryNativeFixture
from .test_native_protocol import NativeProtocolMixin


class BatchedFactoryFixture(FactoryNativeFixture):
    review_batch_count = 2

    def setUp(self):
        super().setUp()
        self.run.configuration_snapshot["factory_review_evidence_version"] = 2
        if self.review_batch_count:
            self.run.configuration_snapshot["factory_review_coverage_version"] = 1
        self.run.save(update_fields=["configuration_snapshot"])
        self.intake["surfaces"] = ["security"]
        specification = self.complete_specification()
        self.plan = self.save_plan(self.plan_document(specification))
        self.review_plan = None
        if self.review_batch_count:
            self.review_plan = {
                "schema_version": 1,
                "manifest_digest": native.digest("frozen review manifest"),
                "inventory_digest": native.digest("file sections"),
                "paths_digest": native.digest(["file.py"]),
                "batches": [
                    {"number": number, "digest": native.digest(f"batch-{number}")}
                    for number in range(1, self.review_batch_count + 1)
                ],
                "requires_synthesis": self.review_batch_count > 1,
            }
        self.complete_candidate(self.plan, review_plan=self.review_plan)
        builder = self.run.evidence.get(
            kind="native_agent", payload__intent_id=str(self.agent_intent.operation_id)
        )
        self.save_candidate_artifact(
            "build",
            {
                "summary": "Update file.py",
                "criteria": {"requested": "Updated behavior"},
            },
            intent=self.agent_intent,
            result=builder,
        )
        NativeProtocolMixin.complete_validation(self)
        self.checks = self.save_candidate_artifact(
            "checks",
            {"state": "passed", "validation_id": str(self.validation.operation_id)},
        )
        self.routing = self.save_candidate_artifact(
            "routing",
            route(self.configuration, self.intake, ["file.py"], visual_paths={}),
        )
        self.run.refresh_from_db()

    def review_binding(self, role):
        return {**self.routing.document, "role": role}

    def stage(self, role, *, number=None, references=()):
        plan = self.review_plan
        common = {
            "plan_digest": plan["manifest_digest"],
            "routing_id": str(self.routing.pk),
            "routing_digest": self.routing.digest,
            "inputs_digest": review_inputs_digest(
                self.review_binding(role),
                workspace_id=self.workspace_entry.operation_id,
                plan_digest=plan["manifest_digest"],
                routing=artifact_record(self.routing),
                checks=artifact_record(self.checks),
                visual=None,
            ),
        }
        if number is None:
            return {
                **common,
                "kind": "synthesis",
                "batches_digest": native.digest(list(references)),
            }
        return {
            **common,
            "kind": "batch" if plan["requires_synthesis"] else "single",
            "number": number,
            "batch_digest": plan["batches"][number - 1]["digest"],
        }

    def stage_intent(self, role, stage):
        value = self.role_intent(
            role, specification=self.plan, workspace=self.workspace_entry
        )
        if stage is not None:
            value["data"]["factory"]["review_stage"] = stage
        return value

    def stage_result(self, intent, report):
        session = NativeSession.from_data(intent.payload["data"]["session"])
        observed = self.observed(
            session.manifest["operation_id"], self.changed, self.changed
        )
        observed["result"]["started_at"] = observed["result"]["ended_at"]
        self.operations.append(observed)
        return native.agent_result(
            intent_id=str(intent.operation_id),
            session=session,
            observed=observed,
            outcome={
                "result": observed["result"],
                "artifact": observed["result"]["artifact"],
                "source": self.changed,
                "successful": True,
                "session_id": "ses_" + session.manifest["operation_id"],
                "agent_version": CODEX_VERSION,
            },
            review_report=report,
            report_digest=native.digest(report),
        )

    def report(self, *, batch=False, findings=(), covered=True):
        return {
            "verdict": "changes" if findings else "pass",
            "findings": list(findings),
            "coverage": ["requested"] if covered else [],
            **(
                {"summary": "Reviewed this section", "references": ["file.py"]}
                if batch
                else {}
            ),
        }

    def complete_stage(self, role, stage, report):
        intent = self.post_evidence("native_intent", self.stage_intent(role, stage))
        result = self.post_evidence("native_agent", self.stage_result(intent, report))
        reference = coverage_receipt(
            stage, str(intent.operation_id), str(result.operation_id), result.payload
        )
        return intent, result, reference

    def post_evidence(self, kind, data):
        operation = uuid4()
        response = self.post(
            "runner_artifact",
            {
                "claim_token": str(self.claim),
                "operation_id": str(operation),
                "kind": kind,
                "data": data,
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        return self.run.evidence.get(operation_id=operation)

    def complete_review(self, role, *, synthesis_report=None, batch_reports=None):
        if not self.review_plan["requires_synthesis"]:
            report = synthesis_report if synthesis_report is not None else self.report()
            intent, result, _ = self.complete_stage(
                role, self.stage(role, number=1), report
            )
            return report, intent, result
        if batch_reports is None:
            batch_reports = [
                self.report(batch=True) for _ in self.review_plan["batches"]
            ]
        batches = [
            self.complete_stage(role, self.stage(role, number=number), report)[2]
            for number, report in enumerate(batch_reports, start=1)
        ]
        stage = self.stage(role, references=batches)
        synthesis = synthesis_report if synthesis_report is not None else self.report()
        intent, result, reference = self.complete_stage(role, stage, synthesis)
        coverage = {
            "schema_version": 1,
            **{
                key: stage[key]
                for key in (
                    "plan_digest",
                    "inputs_digest",
                    "routing_id",
                    "routing_digest",
                )
            },
            "batches": batches,
            "synthesis": reference,
        }
        return (
            {
                **combine_review_reports(batch_reports, synthesis),
                "review_coverage": coverage,
            },
            intent,
            result,
        )

    def save_review(self, role, review):
        payload, intent, result = review
        return self.save_candidate_artifact(role, payload, intent=intent, result=result)

    def complete_decision(self, reviews):
        intent, result = self.record_role(
            "decision", specification=self.plan, workspace=self.workspace_entry
        )
        references = [str(entry.pk) for entry in (self.checks, self.routing, *reviews)]
        with self.assertRaisesMessage(RunConflict, "complete routed review"):
            self.save_candidate_artifact(
                "decision",
                {
                    "verdict": "ready",
                    "rationale": "Ready",
                    "artifact_ids": references[:-1],
                },
                intent=intent,
                result=result,
            )
        return self.save_candidate_artifact(
            "decision",
            {"verdict": "ready", "rationale": "Ready", "artifact_ids": references},
            intent=intent,
            result=result,
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FactoryBatchCoverageTests(BatchedFactoryFixture, TestCase):
    def test_complete_routed_reviews_and_synthesis_unlock_publication(self):
        code_role = "reviewer-code"
        code = self.save_review(code_role, self.complete_review(code_role))
        with self.assertRaisesMessage(RunConflict, "immutable reviewer-security"):
            self.write("native_intent", self.stage_intent("decision", None))
        with self.assertRaises(RunConflict):
            validate_factory_workspace(self.run, self.workspace, self.context)
        security_role = "reviewer-security"
        security = self.save_review(security_role, self.complete_review(security_role))
        decision = self.complete_decision([code, security])
        authority = validate_factory_workspace(self.run, self.workspace, self.context)
        self.assertEqual(authority["decision_id"], str(decision.pk))
        self.assertEqual(
            list(
                self.run.factory_artifacts.filter(
                    role__startswith="reviewer-"
                ).values_list("role", flat=True)
            ),
            [code_role, security_role],
        )

    def test_dispatch_requires_each_stage_to_complete_in_order(self):
        role = "reviewer-code"
        with self.assertRaisesMessage(RunConflict, "frozen workspace plan"):
            self.write("native_intent", self.stage_intent(role, None))
        second = self.stage(role, number=2)
        with self.assertRaisesMessage(RunConflict, "next planned stage"):
            self.write("native_intent", self.stage_intent(role, second))
        first = self.stage(role, number=1)
        intent = self.write("native_intent", self.stage_intent(role, first))
        with self.assertRaisesMessage(RunConflict, "one successful native result"):
            self.write("native_intent", self.stage_intent(role, second))
        result = self.stage_result(intent, self.report(batch=True))
        self.write("native_agent", result)
        with self.assertRaisesMessage(
            RunConflict, "original factory review stage result"
        ):
            self.write("native_agent", result)
        for stage in (first, self.stage(role), {**second, "batch_digest": "4" * 64}):
            with self.subTest(stage=stage["kind"], number=stage.get("number")):
                with self.assertRaisesMessage(RunConflict, "next planned stage"):
                    self.write("native_intent", self.stage_intent(role, stage))
        self.complete_stage(role, second, self.report(batch=True))
        with self.assertRaisesMessage(RunConflict, "next planned stage"):
            self.write("native_intent", self.stage_intent(role, self.stage(role)))

    def test_saved_review_rejects_replaced_receipts_and_missing_cross_file_proof(self):
        role = "reviewer-code"
        payload, intent, result = self.complete_review(role)
        incomplete = {
            key: value for key, value in payload.items() if key != "review_coverage"
        }
        with self.assertRaisesMessage(
            RunConflict, "every planned batch and cross-file synthesis"
        ):
            self.save_review(role, (incomplete, intent, result))
        altered = deepcopy(payload)
        altered["review_coverage"]["batches"][0]["result_id"] = str(uuid4())
        with self.assertRaisesMessage(RunConflict, "ordered native receipts"):
            self.save_review(role, (altered, intent, result))
        self.save_review(role, (payload, intent, result))

    def test_passing_synthesis_must_cover_every_requested_criterion(self):
        role = "reviewer-code"
        evidence = self.complete_review(
            role, synthesis_report=self.report(covered=False)
        )
        with self.assertRaisesMessage(RunConflict, "every specification criterion"):
            self.save_review(role, evidence)

    def test_changes_batch_does_not_excuse_incomplete_passing_synthesis(self):
        role = "reviewer-code"
        changes = self.report(
            batch=True,
            findings=[
                {
                    "id": "unfixed-counter",
                    "summary": "The caller still reads the old counter.",
                    "evidence": ["file.py:23"],
                    "criterion_ids": ["requested"],
                }
            ],
        )
        evidence = self.complete_review(
            role,
            batch_reports=[changes, self.report(batch=True)],
            synthesis_report=self.report(covered=False),
        )
        self.assertEqual(evidence[0]["verdict"], "changes")
        with self.assertRaisesMessage(RunConflict, "every specification criterion"):
            self.save_review(role, evidence)

    def test_cross_file_synthesis_findings_block_decision(self):
        role = "reviewer-code"
        synthesis = self.report(
            findings=[
                {
                    "id": "wrong-counter",
                    "summary": "The consumer uses the old counter updated by the producer.",
                    "evidence": [
                        "file.py:2300 and file.py:9000 read different counters."
                    ],
                    "criterion_ids": ["requested"],
                }
            ]
        )
        payload, intent, result = self.complete_review(role, synthesis_report=synthesis)
        with self.assertRaisesMessage(
            RunConflict, "completed batch and synthesis findings"
        ):
            self.save_review(
                role, ({**payload, "verdict": "pass", "findings": []}, intent, result)
            )
        review = self.save_review(role, (payload, intent, result))
        self.assertEqual(
            review.document["payload"]["findings"][0]["id"], "synthesis:wrong-counter"
        )
        with self.assertRaisesMessage(RunConflict, "required review to pass"):
            self.write("native_intent", self.stage_intent("decision", None))

    def test_stage_report_needs_the_correct_stage_schema(self):
        role = "reviewer-code"
        intent = self.write(
            "native_intent", self.stage_intent(role, self.stage(role, number=1))
        )
        with self.assertRaisesMessage(ValidationError, "exact result schema"):
            self.write("native_agent", self.stage_result(intent, self.report()))

    def test_batch_coverage_and_found_criteria_must_come_from_the_specification(self):
        code_report = {**self.report(batch=True), "coverage": ["unrequested"]}
        security_report = self.report(
            batch=True,
            findings=[
                {
                    "id": "unexpected",
                    "summary": "Unexpected criterion",
                    "evidence": ["file.py:1"],
                    "criterion_ids": ["unrequested"],
                }
            ],
        )
        for role, report in (
            ("reviewer-code", code_report),
            ("reviewer-security", security_report),
        ):
            self.complete_stage(role, self.stage(role, number=1), report)
            with self.assertRaisesMessage(
                RunConflict, "criterion outside the specification"
            ):
                self.write(
                    "native_intent", self.stage_intent(role, self.stage(role, number=2))
                )

    def test_provider_session_cannot_move_between_required_reviewers(self):
        _, original, _ = self.complete_stage(
            "reviewer-code",
            self.stage("reviewer-code", number=1),
            self.report(batch=True),
        )
        role = "reviewer-security"
        intent = self.write(
            "native_intent", self.stage_intent(role, self.stage(role, number=1))
        )
        result = self.stage_result(intent, self.report(batch=True))
        result["session_id"] = original.payload["session_id"]
        with self.assertRaisesMessage(RunConflict, "reuse a provider session"):
            self.write("native_agent", result)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FactorySingleCoverageTests(BatchedFactoryFixture, TestCase):
    review_batch_count = 1

    def test_single_batch_cannot_downgrade_or_substitute_its_report(self):
        role = "reviewer-code"
        with self.assertRaisesMessage(RunConflict, "frozen workspace plan"):
            self.write("native_intent", self.stage_intent(role, None))
        with self.assertRaisesMessage(RunConflict, "next planned stage"):
            self.write("native_intent", self.stage_intent(role, self.stage(role)))
        changes = self.report(
            findings=[
                {
                    "id": "defect",
                    "summary": "The caller still uses the previous behavior.",
                    "evidence": ["file.py:1"],
                    "criterion_ids": ["requested"],
                }
            ]
        )
        report, intent, result = self.complete_review(role, synthesis_report=changes)
        with self.assertRaisesMessage(RunConflict, "protected single-batch report"):
            self.save_review(role, (self.report(), intent, result))
        saved = self.save_review(role, (report, intent, result))
        self.assertEqual(saved.document["payload"], changes)
        with self.assertRaisesMessage(RunConflict, "required review to pass"):
            self.write("native_intent", self.stage_intent("decision", None))

    def test_single_batch_approves_with_one_receipt_per_reviewer(self):
        reviews = [
            self.save_review(role, self.complete_review(role))
            for role in ("reviewer-code", "reviewer-security")
        ]
        decision = self.complete_decision(reviews)
        self.assertEqual(
            validate_factory_workspace(self.run, self.workspace, self.context)[
                "decision_id"
            ],
            str(decision.pk),
        )
        self.assertEqual(
            self.run.evidence.filter(
                kind="native_intent",
                payload__data__factory__review_stage__kind="single",
            ).count(),
            2,
        )
        self.assertTrue(
            all(
                "review_coverage" not in review.document["payload"]
                for review in reviews
            )
        )

    def test_fixed_check_builder_workspace_cannot_be_replaced_or_publish_a_stale_candidate(
        self,
    ):
        candidate = deepcopy(self.workspace_entry.payload)
        candidate["workspace"]["commit_sha"] = "8" * 40
        with self.assertRaisesMessage(RunConflict, "original inspected workspace"):
            self.write("native_workspace", candidate)
        reviews = [
            self.save_review(role, self.complete_review(role))
            for role in ("reviewer-code", "reviewer-security")
        ]
        self.complete_decision(reviews)
        self.assertIsNotNone(
            validate_factory_workspace(self.run, self.workspace, self.context)
        )
        self.run.evidence.create(
            kind="native_workspace", operation_id=uuid4(), payload=candidate
        )
        with self.assertRaises(RunConflict):
            validate_factory_workspace(self.run, self.workspace, self.context)

    def test_newer_inspected_workspace_blocks_a_stale_decision_dispatch(self):
        candidate = deepcopy(self.workspace_entry.payload)
        candidate["workspace"]["commit_sha"] = "8" * 40
        self.run.evidence.create(
            kind="native_workspace", operation_id=uuid4(), payload=candidate
        )
        with self.assertRaisesMessage(RunConflict, "latest inspected candidate"):
            self.write("native_intent", self.stage_intent("decision", None))


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class LegacyFactoryReviewTests(BatchedFactoryFixture, TestCase):
    review_batch_count = 0

    def test_legacy_review_finishes_with_its_original_native_receipt(self):
        reviews = [
            self.complete_role(
                role,
                self.report(),
                specification=self.plan,
                workspace=self.workspace_entry,
            )
            for role in ("reviewer-code", "reviewer-security")
        ]
        decision = self.complete_decision(reviews)
        authority = validate_factory_workspace(self.run, self.workspace, self.context)
        self.assertEqual(authority["decision_id"], str(decision.pk))


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PrivateFactoryBatchCoverageTests(BatchedFactoryFixture, TestCase):
    publish_prs = False

    def test_private_completion_uses_the_same_review_evidence_gate(self):
        private = {
            "context_id": str(self.context.pk),
            "context_digest": self.context.digest,
            "workspace_id": str(self.workspace_entry.operation_id),
            "validation_id": str(self.validation.operation_id),
        }
        with self.assertRaises(RunConflict):
            bound_result(self.run, private)
        reviews = [
            self.save_review(role, self.complete_review(role))
            for role in ("reviewer-code", "reviewer-security")
        ]
        self.complete_decision(reviews)
        workspace, checks = bound_result(self.run, private)
        self.assertEqual(workspace, self.workspace)
        self.assertEqual(checks, self.validation.payload)
        receipt = reviews[0].document["payload"]["review_coverage"]["batches"][0]
        self.run.evidence.filter(operation_id=receipt["result_id"]).delete()
        with self.assertRaises(RunConflict):
            bound_result(self.run, private)
