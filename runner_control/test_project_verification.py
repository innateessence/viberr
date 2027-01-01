import os
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4, uuid5

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project
from viberr_executor.artifacts import digest, pack
from viberr_executor.contracts import Limits
from viberr_executor.local_services import browser_profile
from viberr_executor.project_setup import verified_inputs_digest
from viberr_runner import native_contract as contract
from viberr_runner.factory_coverage import review_inputs_digest
from viberr_runner.factory_delivery import expected_routing
from viberr_runner.factory_roles import validate_issue_intake
from viberr_runner.factory_visual import expected_visual_inputs
from viberr_runner.native_validation import CandidateSource
from viberr_runner.native_workspace import candidate_commit_message
from viberr_runner.private_fix import (
    KIND,
    OUTCOME,
    operation_id as private_fix_operation,
)
from viberr_runner.project_validation import FAILURE_REASONS, VERIFICATION_FIELDS
from viberr_runner.retained_candidate import capture_candidate, encode_bundle
from viberr_runner.test_retained_candidate import RetainedCandidateFixture
from viberr_runner.workspaces import Workspace, git

from .archived_validation import validate_saved_validation
from .build_outputs import download_build_output, prepare_upload, store_build_output
from .factory_delivery import validate_factory_workspace
from .factory_models import FactoryArtifact
from .factory_native import artifact_record
from .models import RetainedFix, Run, RunEvidence
from .native_services import passing_workspace_validation
from .publication_observations import observe_run
from .private_fix_evidence import private_fix_summary
from .retained_fixes import candidate_binding
from .retained_selection import authorized_profiles
from .retention import acknowledge, purge_run
from .settings_models import RunnerSettings
from .services import RunConflict, finish_run
from .test_build_outputs import OPERATOR_TOKEN, OUTPUT_PATH, package_bytes
from .test_factory_coverage import BatchedFactoryFixture
from .test_factory_delivery import Provider
from .test_factory_native import AutomaticFactoryFixture, project_health
from .test_support import approve_test_project, claim_hints


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ProjectVerificationApiTests(AutomaticFactoryFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.save_context()
        self.save_role_document(
            self.project_intake(include_junit=True, observe_download=True)
        )
        specification = self.complete_role("specification", self.specification)
        self.plan = self.save_plan(self.plan_document(specification))
        self.review_plan = {
            "schema_version": 1,
            "manifest_digest": contract.digest("frozen review plan"),
            "inventory_digest": contract.digest("file sections"),
            "paths_digest": contract.digest(["file.py"]),
            "batches": [
                {"number": 1, "digest": contract.digest("all changed sections")}
            ],
            "requires_synthesis": False,
        }
        self.complete_candidate(self.plan, review_plan=self.review_plan)

    def artifact(self, kind, data, operation_id=None):
        return self.post(
            "runner_artifact",
            {
                "claim_token": str(self.claim),
                "operation_id": str(operation_id or uuid4()),
                "kind": kind,
                "data": data,
            },
        )

    def intent(self, purpose, *, setup=None, inputs=None):
        source = self.workspace_entry.payload["source_digest"]
        request_digest = contract.digest(["request bound to the candidate", source])
        certificate = setup or self.setup_certificate(
            request_digest, source, timezone.now().timestamp()
        )
        fixed = self.profile.executor_profiles()[0]
        attempt = uuid4()
        binding = {
            "commit_sha": self.workspace["commit_sha"],
            "tree_sha": self.workspace["tree_sha"],
            "purpose": purpose,
            **{
                key: self.baseline[key]
                for key in ("baseline_digest", "checks_digest", "verifier_digest")
            },
            "request_digest": request_digest,
            "setup_operation_id": certificate["manifest"]["operation_id"],
            "setup_receipt_digest": certificate["receipt_digest"],
            "prior_receipts_digest": contract.digest([certificate["receipt_digest"]]),
            "inputs_digest": verified_inputs_digest(inputs or []),
            "execution_identity": self.worker_identity,
        }
        manifest = {
            **certificate["manifest"],
            "operation_id": str(uuid5(attempt, "project-verify")),
            "profile_id": fixed.profile_id,
            "profile_digest": fixed.digest,
            "phase": "validation",
            "context_digest": contract.digest(binding),
        }
        return {
            "schema_version": 1,
            **self.common(),
            "kind": "validation",
            "data": {
                "schema_version": 1,
                "run_id": str(self.run.pk),
                "attempt_id": str(attempt),
                "profile": contract.profile_reference(self.profile),
                "profile_digest": self.profile.digest,
                "tree_sha": self.workspace["tree_sha"],
                "source_digest": source,
                "operations": [{"id": "project-verify", "manifest": manifest}],
                "workspace_id": str(self.workspace_entry.operation_id),
                "provenance": None,
                "purpose": purpose,
                "project_setup": binding,
                "project_setup_certificate": certificate,
            },
        }

    def result(self, intent_id, intent, *, build_outputs=None, failure=None):
        data = intent["data"]
        binding = data["project_setup"]
        manifest = data["operations"][0]["manifest"]
        report = {
            "schema_version": 1,
            "state": "passed",
            "binding_digest": contract.digest(
                {key: binding[key] for key in VERIFICATION_FIELDS}
            ),
            "replay_digest": contract.digest("observed setup"),
            "checks": [
                {
                    "check_digest": check_digest,
                    "executable_sha256": (
                        "2" if index in self.baseline["junit_checks"] else "5"
                    )
                    * 64,
                    "exit_code": 0,
                    "stdout_sha256": "3" * 64,
                    "evidence_digest": "4" * 64,
                    "evidence_count": int(index in self.baseline["junit_checks"]),
                    "suite_subject_sha256": (
                        "8" * 64 if index in self.baseline["junit_checks"] else None
                    ),
                    "controls": (
                        [
                            {
                                "case": None,
                                "replacement": replacement,
                                "exit_code": 1,
                                "stdout_sha256": "9" * 64,
                                "evidence_digest": contract.digest([]),
                            }
                            for replacement in ("missing", "inert")
                        ]
                        if index in self.baseline["junit_checks"]
                        else []
                    ),
                    "counts": {
                        "tests": 2 if index in self.baseline["junit_checks"] else 0,
                        "skipped": 2 if index in self.baseline["junit_checks"] else 0,
                        "failures": 0,
                        "errors": 0,
                        "issues": 0,
                    },
                    "behavior": (
                        None
                        if index in self.baseline["junit_checks"]
                        else {
                            "subject_sha256": "5" * 64,
                            "cases": [
                                {"exit_code": 0, "stdout_sha256": "6" * 64},
                                {"exit_code": 0, "stdout_sha256": "7" * 64},
                            ],
                        }
                    ),
                }
                for index, check_digest in enumerate(self.baseline["check_digests"])
            ],
            "build_outputs": build_outputs or [],
        }
        observed = self.observed(manifest["operation_id"], self.changed, self.changed)
        observed["result"]["started_at"] = observed["result"]["ended_at"]
        if failure:
            report["state"] = "failed"
            report["checks"][0]["exit_code"] = 1
            observed["result"]["exit_code"] = 1
        observed["result"]["project_verification"] = report
        self.operations.append(observed)
        receipt = contract.receipt_summary(observed)
        if failure:
            receipt["project_failure_kind"] = failure
        return {
            "schema_version": 1,
            "intent_id": str(intent_id),
            **{
                key: data[key]
                for key in (
                    "run_id",
                    "tree_sha",
                    "source_digest",
                    "profile",
                    "provenance",
                    "purpose",
                    "project_setup",
                )
            },
            "state": report["state"],
            "checks": [{"id": "project-verify", "receipt": receipt}],
            "project_verification": report,
            **({"project_diagnostic": FAILURE_REASONS[failure]} if failure else {}),
        }

    def push(self, workspace):
        return self.artifact(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=workspace,
            ),
        )

    def record_project_pass(self, purpose, *, observation=None, inputs=None):
        intent_id, result_id = uuid4(), uuid4()
        intent = self.intent(purpose, inputs=inputs)
        if observation is not None:
            certificate = intent["data"]["project_setup_certificate"]
            certificate.pop("certificate_digest")
            certificate["project_setup_observation"] = observation
            certificate["certificate_digest"] = contract.digest(certificate)
        dispatch = self.artifact("native_intent", intent, intent_id)
        self.assertEqual(dispatch.status_code, 200, dispatch.content)
        self.intent_ids.append(str(intent_id))
        result = self.result(intent_id, intent)
        if observation is not None:
            result["project_setup_observation"] = observation
        response = self.artifact("native_validation", result, result_id)
        self.assertEqual(response.status_code, 200, response.content)
        return self.run.evidence.get(operation_id=result_id)

    @override_settings(VIBERR_API_TOKEN=OPERATOR_TOKEN)
    def test_archived_verification_keeps_history_and_retained_package_readable(self):
        self.project.build_outputs = [OUTPUT_PATH]
        self.project.save(update_fields=["build_outputs"])
        self.run.configuration_snapshot["build_outputs"] = [OUTPUT_PATH]
        self.run.save(update_fields=["configuration_snapshot"])
        self.record_project_pass("builder")
        intent_id, result_id = uuid4(), uuid4()
        intent = self.intent("independent")
        self.assertEqual(
            self.artifact("native_intent", intent, intent_id).status_code, 200
        )
        content = package_bytes()
        proof = self.result(
            intent_id,
            intent,
            build_outputs=[
                {"path": OUTPUT_PATH, "bytes": len(content), "sha256": digest(content)}
            ],
        )
        response = self.artifact("native_validation", proof, result_id)
        self.assertEqual(response.status_code, 200, response.content)
        operation_id = UUID(proof["checks"][0]["receipt"]["operation_id"])
        upload_args = (
            self.runner,
            self.run.pk,
            self.claim,
            result_id,
            operation_id,
            OUTPUT_PATH,
            len(content),
        )
        binding = prepare_upload(*upload_args)
        output_id = store_build_output(
            self.runner, self.run.pk, self.claim, binding, OUTPUT_PATH, content
        )

        url = reverse("runner_plan_detail", args=[self.run.pk])
        with (
            patch(
                "viberr_executor.validation_profile.recipe_digest",
                return_value=contract.digest("next recipe"),
            ),
            patch.dict(os.environ, {"VIBERR_WORKER_MEMORY_LIMIT": "9g"}),
        ):
            self.assertEqual(self.artifact("native_validation", proof).status_code, 400)
            with self.assertRaises(RunConflict):
                prepare_upload(*upload_args)
            with self.assertRaises(RunConflict):
                store_build_output(
                    self.runner, self.run.pk, self.claim, binding, OUTPUT_PATH, content
                )
            history = self.client.get(url)
            summary = history.context["automatic_check_summary"]
            self.assertEqual(summary["passes"][-1]["state"], "passed")
            self.assertContains(history, "Independent verification")
            self.assertContains(history, "Download reuse was not recorded.")
            _, downloaded = download_build_output(self.run.pk, output_id)
            self.assertEqual(bytes(downloaded), content)

            saved = self.run.evidence.filter(operation_id=result_id)
            recorded = saved.get().payload
            saved.update(
                payload={
                    **recorded,
                    "profile": contract.profile_reference(self.profile),
                }
            )
            summary = self.client.get(url).context["automatic_check_summary"]
            self.assertTrue(summary["unavailable"])
            self.assertIsNone(download_build_output(self.run.pk, output_id))
            saved.update(payload=recorded)

            intent["data"]["operations"][0]["manifest"]["limits"]["memory_mb"] += 1
            self.run.evidence.filter(operation_id=intent_id).update(payload=intent)
            summary = self.client.get(url).context["automatic_check_summary"]
            self.assertTrue(summary["unavailable"])
            self.assertIsNone(download_build_output(self.run.pk, output_id))

    def test_history_reports_observed_checks_and_reuse_for_the_exact_candidate(self):
        inputs = [
            {
                "url": f"https://example.org/releases/fixture-{index}.bin",
                "target": f"fixture-{index}.bin",
                "sha256": str(index) * 64,
                "size": 100,
                "provenance_digest": "a" * 64,
            }
            for index in (1, 2)
        ]
        cold = {
            "acquisition_operations": 1,
            "setup_operations": 2,
            "setup_commands": 3,
            "verified_inputs": 2,
            "reused_inputs": 0,
            "downloaded_inputs": 2,
        }
        self.record_project_pass("builder", observation=cold, inputs=inputs)
        self.record_project_pass(
            "independent",
            observation={**cold, "reused_inputs": 2, "downloaded_inputs": 0},
            inputs=inputs,
        )

        response = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        summary = response.context["automatic_check_summary"]
        self.assertEqual(summary["candidate"], self.workspace["commit_sha"])
        self.assertEqual(
            [
                (entry["purpose"], entry["observation"]["reused_inputs"])
                for entry in summary["passes"]
            ],
            [("builder", 0), ("independent", 2)],
        )
        self.assertContains(response, "Behavioral cases 2 · Exit codes 0, 0", count=2)
        self.assertContains(response, "Tests 2 · Skipped 2", count=2)
        self.assertNotContains(
            response, "Tests 0 · Skipped 0 · Failures 0 · Errors 0 · Issues 0"
        )
        self.assertContains(
            response, "<dt>Setup commands launched</dt><dd>3</dd>", count=2, html=True
        )
        self.assertNotContains(response, "project_setup_certificate")
        self.assertNotContains(response, "project_verification&quot;")
        self.assertNotContains(response, inputs[0]["url"])

    def test_history_withholds_candidate_checks_from_an_earlier_workspace(self):
        self.record_project_pass("builder")
        self.record_project_pass("independent")
        url = reverse("runner_plan_detail", args=[self.run.pk])
        archived = self.client.get(url)
        self.assertContains(archived, "Independent verification")
        self.assertContains(archived, "Download reuse was not recorded.")

        # The commit identity alone cannot bind a result to a newer inspection.
        RunEvidence.objects.create(
            run=self.run,
            operation_id=uuid4(),
            kind="native_workspace",
            payload=self.workspace_entry.payload,
        )
        Run.objects.filter(pk=self.run.pk).update(
            native_status={"validation_status": "passed"}
        )
        expired = self.client.get(url)
        self.assertContains(expired, "Waiting for checks on the current candidate.")
        self.assertNotContains(expired, "Observed checks")
        history = self.client.get(reverse("runner_plan_history"))
        [run] = history.context["runs"]
        self.assertEqual(run.native_status["validation_status"], "not_started")

    def test_history_does_not_call_reported_progress_a_verified_pass(self):
        Run.objects.filter(pk=self.run.pk).update(
            native_status={"validation_status": "passed"}
        )
        self.assertFalse(self.run.evidence.filter(kind="native_validation").exists())
        history = self.client.get(reverse("runner_plan_history"))
        [run] = history.context["runs"]
        self.assertEqual(run.native_status["validation_status"], "not_started")

        self.record_project_pass("builder")
        history = self.client.get(reverse("runner_plan_history"))
        [run] = history.context["runs"]
        self.assertEqual(run.native_status["validation_status"], "not_started")

        self.record_project_pass("independent")
        history = self.client.get(reverse("runner_plan_history"))
        [run] = history.context["runs"]
        self.assertEqual(run.native_status["validation_status"], "passed")

    def test_failed_independent_candidate_retains_worker_diagnostic_in_history(self):
        self.record_project_pass("builder")
        intent = self.intent("independent")
        intent_id, result_id = uuid4(), uuid4()
        registered = self.artifact("native_intent", intent, intent_id)
        self.assertEqual(registered.status_code, 200, registered.content)
        result = self.result(intent_id, intent, failure="command_failed")
        saved = self.artifact("native_validation", result, result_id)
        self.assertEqual(saved.status_code, 200, saved.content)
        proof = self.run.evidence.get(operation_id=result_id).payload
        self.assertEqual(
            proof["project_setup"]["commit_sha"], self.workspace["commit_sha"]
        )
        self.assertEqual(
            proof["checks"][0]["receipt"]["project_failure_kind"], "command_failed"
        )

        history = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        independent = history.context["automatic_check_summary"]["passes"][-1]
        self.assertEqual(
            (independent["purpose"], independent["state"]), ("independent", "failed")
        )
        self.assertContains(history, "A required project check command failed.")
        self.assertContains(
            history, "Review the failed checks and address the cause before retrying."
        )
        self.assertNotContains(history, "project_diagnostic")
        self.assertNotContains(history, "project_failure_kind")

    def test_setup_counts_must_match_the_exact_intent_certificate(self):
        intent_id = uuid4()
        intent = self.intent("builder")
        certificate = intent["data"]["project_setup_certificate"]
        certificate.pop("certificate_digest")
        observation = {
            "acquisition_operations": 0,
            "setup_operations": 1,
            "setup_commands": 0,
            "verified_inputs": 0,
            "reused_inputs": 0,
            "downloaded_inputs": 0,
        }
        certificate["project_setup_observation"] = observation
        certificate["certificate_digest"] = contract.digest(certificate)
        dispatch = self.artifact("native_intent", intent, intent_id)
        self.assertEqual(dispatch.status_code, 200, dispatch.content)
        result = self.result(intent_id, intent)
        for artifact in (
            result,
            {
                **result,
                "project_setup_observation": {**observation, "setup_commands": 1},
            },
        ):
            with self.subTest(observation=artifact.get("project_setup_observation")):
                self.assertContains(
                    self.artifact("native_validation", artifact),
                    "counts differ from the recorded setup certificate",
                    status_code=409,
                )
        result["project_setup_observation"] = observation
        accepted = self.artifact("native_validation", result)
        self.assertEqual(accepted.status_code, 200, accepted.content)

    def test_requires_two_fresh_passes_on_the_same_exact_candidate(self):
        early = self.artifact("native_intent", self.intent("independent"))
        self.assertContains(early, "one passing builder check", status_code=409)
        builder_id = uuid4()
        builder = self.intent("builder")
        response = self.artifact("native_intent", builder, builder_id)
        self.assertEqual(response.status_code, 200, response.content)
        replay = self.artifact("native_intent", builder, builder_id)
        self.assertEqual(replay.status_code, 200, replay.content)
        recovered = self.post("runner_recover", {})
        self.assertContains(recovered, "project_setup_recipe_digest", status_code=200)
        response = self.artifact("native_validation", self.result(builder_id, builder))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertContains(
            self.push(self.workspace),
            "Independent validation must pass",
            status_code=409,
        )

        reused = self.artifact(
            "native_intent",
            self.intent(
                "independent", setup=builder["data"]["project_setup_certificate"]
            ),
        )
        self.assertContains(
            reused, "fresh setup and acquisition receipts", status_code=409
        )
        wrong_commit = self.intent("independent")
        wrong_commit["data"]["project_setup"]["commit_sha"] = "0" * 40
        self.assertContains(
            self.artifact("native_intent", wrong_commit),
            "exact candidate",
            status_code=409,
        )
        wrong_inputs = self.intent("independent")
        wrong_inputs["data"]["project_setup"]["inputs_digest"] = "0" * 64
        self.assertContains(
            self.artifact("native_intent", wrong_inputs),
            "same exact passing builder",
            status_code=409,
        )

        independent = self.intent("independent")
        verification_id = uuid4()
        response = self.artifact("native_intent", independent, verification_id)
        self.assertEqual(response.status_code, 200, response.content)
        result = self.result(verification_id, independent)
        for change, status, expected in (
            ("check", 409, "all frozen checks"),
            ("behavior", 400, "complete passing worker evidence"),
            ("canned", 409, "observed behavioral cases"),
            ("suite", 400, "violates its versioned contract"),
            ("empty", 409, "no executed tests"),
            ("no-controls", 409, "lacks negative controls"),
        ):
            with self.subTest(change=change):
                tampered = deepcopy(result)
                report = tampered["project_verification"]
                if change == "check":
                    report["checks"][0]["check_digest"] = "0" * 64
                elif change == "behavior":
                    report["checks"][0]["behavior"] = None
                elif change == "canned":
                    cases = report["checks"][0]["behavior"]["cases"]
                    cases[1]["stdout_sha256"] = cases[0]["stdout_sha256"]
                elif change == "no-controls":
                    report["checks"][1].update(suite_subject_sha256=None, controls=[])
                else:
                    report["checks"][1]["counts"].update(
                        tests=0, skipped=2 if change == "suite" else 0
                    )
                tampered["checks"][0]["receipt"]["project_verification_digest"] = (
                    contract.digest(report)
                )
                response = self.artifact("native_validation", tampered)
                self.assertContains(response, expected, status_code=status)
        result_id = uuid4()
        response = self.artifact("native_validation", result, result_id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            passing_workspace_validation(
                self.run,
                self.context,
                str(self.workspace_entry.operation_id),
                self.workspace_entry.payload,
            ),
            result,
        )
        history = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        self.assertContains(history, "Independent verification")
        self.assertContains(
            self.push({**self.workspace, "commit_sha": "0" * 40}),
            "inspected commit",
            status_code=409,
        )
        self.assertEqual(self.push(self.workspace).status_code, 409)
        self.complete_required_reviews(result_id)
        publication = self.push(self.workspace)
        self.assertEqual(publication.status_code, 200, publication.content)

    def complete_required_reviews(self, result_id):
        builder = self.run.evidence.get(
            kind="native_agent", payload__intent_id=str(self.agent_intent.operation_id)
        )
        self.save_candidate_artifact(
            "build",
            {
                "summary": "Implement the requested behavior",
                "criteria": {"requested": "Behavior now passes"},
            },
            intent=self.agent_intent,
            result=builder,
        )
        checks = self.save_candidate_artifact(
            "checks", {"state": "passed", "validation_id": str(result_id)}
        )
        routed = expected_routing(
            self.run.configuration_snapshot,
            self.intake,
            self.workspace_entry.payload,
            None,
        )
        self.assertIs(routed["confirm_no_visual_impact"], True)
        routing = self.save_candidate_artifact("routing", routed)
        reviews = []
        for role in routed["required_reviewers"]:
            intent = self.role_intent(
                role, specification=self.plan, workspace=self.workspace_entry
            )
            plan_digest = self.review_plan["manifest_digest"]
            intent["data"]["factory"]["review_stage"] = {
                "kind": "single",
                "number": 1,
                "batch_digest": self.review_plan["batches"][0]["digest"],
                "plan_digest": plan_digest,
                "routing_id": str(routing.pk),
                "routing_digest": routing.digest,
                "inputs_digest": review_inputs_digest(
                    {**routing.document, "role": role},
                    workspace_id=self.workspace_entry.operation_id,
                    plan_digest=plan_digest,
                    routing=artifact_record(routing),
                    checks=artifact_record(checks),
                    visual=None,
                ),
            }
            invocation = self.write("native_intent", intent)
            self.intent_ids.append(str(invocation.operation_id))
            report = {"verdict": "pass", "findings": [], "coverage": ["requested"]}
            if role == "reviewer-ui":
                report["visual_impact"] = "none"
            result = self.write(
                "native_agent",
                BatchedFactoryFixture.stage_result(self, invocation, report),
            )
            if role == "reviewer-ui":
                with self.assertRaisesMessage(RunConflict, "no visual impact"):
                    self.save_candidate_artifact(
                        role,
                        {
                            key: value
                            for key, value in report.items()
                            if key != "visual_impact"
                        },
                        intent=invocation,
                        result=result,
                    )
            entry = self.save_candidate_artifact(
                role, report, intent=invocation, result=result
            )
            reviews.append(entry)
        intent, result = self.record_role(
            "decision", specification=self.plan, workspace=self.workspace_entry
        )
        self.save_candidate_artifact(
            "decision",
            {
                "verdict": "ready",
                "rationale": "Required checks and all reviews passed",
                "artifact_ids": [
                    str(entry.pk) for entry in (checks, routing, *reviews)
                ],
            },
            intent=intent,
            result=result,
        )

    def test_rejects_unbounded_or_credential_bearing_wire_evidence(self):
        proposal = self.intent("builder")
        for unsafe, expected in (
            ("x" * 66_000, "at most 65536 bytes"),
            (self.runner_token, "free of runner credentials"),
        ):
            proposal["data"]["untrusted"] = unsafe
            self.assertContains(
                self.artifact("native_intent", proposal), expected, status_code=400
            )
        self.assertFalse(
            self.run.evidence.filter(
                kind="native_intent", payload__kind="validation"
            ).exists()
        )

    def test_legacy_browser_proof_cannot_authorize_an_automatic_review(self):
        self.workspace_entry.payload["factory_visual_paths"] = {"web": ["file.py"]}
        self.workspace_entry.save(update_fields=["payload"])
        self.record_project_pass("builder")
        independent = self.record_project_pass("independent")
        self.save_candidate_artifact(
            "checks",
            {"state": "passed", "validation_id": str(independent.operation_id)},
        )
        routing = self.save_candidate_artifact(
            "routing",
            expected_routing(
                self.run.configuration_snapshot,
                self.intake,
                self.workspace_entry.payload,
                None,
            ),
        )
        role = self.context.document["factory"]["profiles"]["reviewer-ui"]
        image = role["qualification"]["image_digest"]
        profile = browser_profile(image, Limits.parse(role["registration"]["limits"]))
        receipt = contract.receipt_summary(
            self.observed(str(uuid4()), self.changed, self.changed)
        )
        payload = {
            "web": {
                "archive_digest": "a" * 64,
                "report_digest": "b" * 64,
                "receipt": receipt,
                "source_binding": {
                    "schema_version": 1,
                    "revision": self.workspace["commit_sha"],
                    "tree_sha": self.workspace["tree_sha"],
                    "source_digest": self.workspace_entry.payload["source_digest"],
                    "browser_image": image,
                    "application_image": image,
                },
                "worker_binding": {
                    **{
                        key: receipt[key]
                        for key in ("operation_id", "run_id", "execution_identity")
                    },
                    "profile_id": "browser-ui",
                    "profile_digest": profile.digest,
                },
            }
        }
        operation_id = uuid4()
        visual = {
            **routing.document,
            "operation_id": str(operation_id),
            "role": "visual",
            "payload": payload,
        }
        unavailable = "Qualify an offline browser verification setup"
        response = self.post(
            "runner_factory_artifacts",
            {
                "operation_id": str(operation_id),
                "claim_token": str(self.claim),
                "document": visual,
            },
        )
        self.assertContains(response, unavailable, status_code=409)
        self.assertFalse(self.run.factory_artifacts.filter(role="visual").exists())

        FactoryArtifact.objects.create(
            run=self.run,
            context=self.context,
            specification=self.plan,
            sequence=routing.sequence + 1,
            operation_id=operation_id,
            role="visual",
            round=routing.round,
            document=visual,
            digest=contract.digest(visual),
        )
        for role_name in ("reviewer-ui", "decision"):
            with self.subTest(role=role_name):
                intent = self.role_intent(
                    role_name,
                    specification=self.plan,
                    workspace=self.workspace_entry,
                    visual_digest=expected_visual_inputs(role_name, payload),
                )
                self.assertContains(
                    self.artifact("native_intent", intent), unavailable, status_code=409
                )
        self.assertFalse(
            self.run.evidence.filter(
                kind="native_intent",
                payload__data__factory__role__in=("reviewer-ui", "decision"),
            ).exists()
        )

    def test_followup_claim_reuses_original_obligations_and_requires_both_fresh_passes(
        self,
    ):
        Project.objects.filter(pk=self.project.pk).update(monitored=True)
        self.record_project_pass("builder")
        self.validation = self.record_project_pass("independent")
        self.complete_required_reviews(self.validation.operation_id)
        self.record_delivery()
        builder = self.run.evidence.get(
            kind="native_agent", payload__intent_id=str(self.agent_intent.operation_id)
        )
        self.evidence["runtime"]["session_id"] = builder.payload["session_id"]
        self.write("verified_delivery", self.evidence)
        self.terminate()
        original = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="succeeded",
            result_url=self.pull["url"],
            outcome="delivered",
        )
        original_history = self.client.get(
            reverse("runner_plan_detail", args=[original.pk])
        )
        self.assertContains(original_history, "Intake setup")
        self.assertContains(
            original_history, "<dt>Fresh downloads</dt><dd>1</dd>", html=True
        )
        prior_workspace = deepcopy(self.workspace)
        provider = Provider(prior_workspace, self.pull)
        provider.raw.update(
            draft=False,
            url=provider.raw["html_url"]
            .replace("github.com/", "api.github.com/repos/")
            .replace("/pull/", "/pulls/"),
        )
        provider.raw["base"]["sha"] = prior_workspace["base_revision"]
        for side in ("base", "head"):
            provider.raw[side]["repo"].setdefault("owner", {"id": provider.owner_id})
        event = {"kind": "review", "id": 255, "attempt": 1, "digest": "8" * 64}
        with (
            patch(
                "runner_control.publication_observations.MergeGitHub",
                return_value=provider,
            ),
            patch(
                "runner_control.publication_observations.feedback_events",
                return_value=[(event, "Clarify an edge case.")],
            ),
        ):
            observation = observe_run(original.pk)
        self.assertEqual(observation["status"], "awaiting_review", observation)
        self.item.refresh_from_db()
        self.assertEqual(self.item.followup["event"], event)

        claimed = self.client.post(
            reverse("runner_claim"),
            {"run_id": str(uuid4()), **claim_hints(self.runner, item_id=self.item.pk)},
            content_type="application/json",
        )
        self.assertEqual(claimed.status_code, 200, claimed.content)
        self.run = Run.objects.get(pk=claimed.json()["run"]["id"])
        self.item.refresh_from_db()
        self.claim = self.item.claim_token
        self.assertEqual(
            self.run.configuration_snapshot["project_setup_baseline"], self.baseline
        )
        self.assertEqual(
            self.run.configuration_snapshot["project_setup_baseline_run_id"],
            str(original.pk),
        )
        self.assertEqual(
            self.run.configuration_snapshot["project_setup_publication_run_id"],
            str(original.pk),
        )

        self.intent_ids, self.operations, self.publications = [], [], []
        self.original = self.changed
        self.changed = pack(
            {
                "requirements.txt": (0o644, b"example==1.0\n"),
                "file.py": (0o644, b"updated edge case\n"),
            }
        )
        context = self.context_document()
        context["repository"]["base_tree_sha"] = prior_workspace["tree_sha"]
        saved = self.post(
            "runner_contexts",
            {
                "claim_token": str(self.claim),
                "operation_id": str(uuid4()),
                "document": context,
                "base_commit": prior_workspace["base_revision"],
                "resolved_base_branch": "main",
                "reason": "Pin the reviewed branch.",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.context = self.run.contexts.get()
        invocation, result = self.record_role("intake")
        intake = self.bootstrap_artifact(
            "intake",
            {**self.intake, "project_setup": self.baseline},
            invocation,
            result,
        )
        accepted = self.post(
            "runner_factory_artifacts",
            {
                "operation_id": intake["operation_id"],
                "claim_token": str(self.claim),
                "document": intake,
            },
        )
        self.assertEqual(accepted.status_code, 200, accepted.content)
        inherited_history = self.client.get(
            reverse("runner_plan_detail", args=[self.run.pk])
        )
        self.assertContains(inherited_history, "Inherited intake checks")
        self.assertContains(
            inherited_history, "2 required checks frozen by the original intake."
        )
        self.assertNotContains(inherited_history, "Setup commands launched")
        self.assertNotContains(inherited_history, "Fresh downloads")
        specification = self.complete_role("specification", self.specification)
        self.plan = self.save_plan(self.plan_document(specification))
        self.complete_candidate(
            self.plan,
            review_plan=self.review_plan,
            tree_sha="6" * 40,
            commit_sha="7" * 40,
        )

        early = self.artifact("native_intent", self.intent("independent"))
        self.assertContains(early, "one passing builder check", status_code=409)
        builder = self.record_project_pass("builder")
        independent = self.record_project_pass("independent")
        for entry in (builder, independent):
            proof = entry.payload["project_setup"]
            self.assertEqual(proof["baseline_digest"], self.baseline["baseline_digest"])
            self.assertEqual(proof["commit_sha"], self.workspace["commit_sha"])
            self.assertEqual(entry.payload["source_digest"], digest(self.changed))
        self.assertNotEqual(
            builder.payload["project_setup"]["setup_operation_id"],
            independent.payload["project_setup"]["setup_operation_id"],
        )
        self.assertEqual(self.push(self.workspace).status_code, 409)
        self.complete_required_reviews(independent.operation_id)
        pushed = self.push(self.workspace)
        self.assertEqual(pushed.status_code, 200, pushed.content)

    def test_recovery_settles_original_verification_after_worker_recipe_changes(self):
        stale = int((timezone.now() - timedelta(minutes=2)).timestamp())
        self.assertEqual(project_health(self, checked_at=stale).status_code, 200)
        builder_id = uuid4()
        builder = self.intent("builder")
        self.assertEqual(
            self.artifact("native_intent", builder, builder_id).status_code, 200
        )
        self.intent_ids.append(str(builder_id))

        self.assertEqual(
            project_health(self, project_setup_recipe_digest="0" * 64).status_code, 200
        )
        blocked = self.artifact("native_intent", self.intent("independent"))
        self.assertContains(
            blocked, "qualified Automatic project setup worker", status_code=409
        )
        result = self.artifact("native_validation", self.result(builder_id, builder))
        self.assertEqual(result.status_code, 200, result.content)

        self.assertEqual(self.post("runner_recover", {}).status_code, 200)
        record = contract.termination_record(
            intent_ids=self.intent_ids,
            operations=self.operations,
            local_processes={},
            publications=[],
        )
        altered = deepcopy(record)
        verify_id = builder["data"]["operations"][0]["manifest"]["operation_id"]
        verifier = next(
            entry
            for entry in altered["operations"]
            if entry["operation_id"] == verify_id
        )
        verifier["receipt_digest"] = "0" * 64
        denied = self.artifact("native_termination", altered)
        self.assertContains(denied, "changed a protected result", status_code=409)
        accepted = self.artifact("native_termination", record)
        self.assertEqual(accepted.status_code, 200, accepted.content)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PrivateProjectPreviewApiTests(AutomaticFactoryFixture, TestCase):
    factory_for_test = False
    publish_prs = False
    artifact = ProjectVerificationApiTests.artifact
    intent = ProjectVerificationApiTests.intent
    result = ProjectVerificationApiTests.result
    record_project_pass = ProjectVerificationApiTests.record_project_pass
    push = ProjectVerificationApiTests.push

    def configure_before_claim(self, profile):
        self.project.require_independent_review = False
        self.project.save(update_fields=["require_independent_review"])
        health = project_health(self)
        self.assertEqual(health.status_code, 200, health.content)

    def prepare_candidate(self, paths, *, document=None, **candidate):
        self.save_context(document or self.context_document(intake_only=True))
        intake = self.project_intake(include_junit=True)
        self.save_role_document(intake)
        plan = validate_issue_intake(
            {
                "id": str(self.context.pk),
                "digest": self.context.digest,
                "document": self.context.document,
            },
            intake["payload"],
            intake_only=True,
        )
        self.plan = self.save_plan(plan)
        self.complete_candidate(self.plan, paths=paths, **candidate)

    def preview(self, validation):
        return self.artifact(
            KIND,
            {
                "schema_version": 1,
                "context_id": str(self.context.pk),
                "context_digest": self.context.digest,
                "workspace_id": str(self.workspace_entry.operation_id),
                "validation_id": str(validation.operation_id),
                "diff_status": "available",
                "diff": "diff --git a/file.py b/file.py\n+updated behavior\n",
            },
            private_fix_operation(self.run.pk),
        )

    def test_two_passing_checks_authorize_private_preview_but_no_push(self):
        self.prepare_candidate(["file.py"])
        builder = self.record_project_pass("builder")
        self.assertContains(
            self.preview(builder), "Independent validation must pass", status_code=409
        )
        independent = self.record_project_pass("independent")
        Project.objects.filter(pk=self.project.pk).update(
            require_independent_review=True
        )
        self.assertContains(
            self.preview(independent),
            "now requires independent review",
            status_code=409,
        )
        Project.objects.filter(pk=self.project.pk).update(
            require_independent_review=False
        )
        preview = self.preview(independent)
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertContains(
            self.push(self.workspace), "Private fixes cannot publish", status_code=409
        )
        self.terminate()
        completed = self.post(
            "runner_finish",
            {"claim_token": str(self.claim), "status": "succeeded", "outcome": OUTCOME},
        )
        self.assertEqual(completed.status_code, 200, completed.content)
        self.run.refresh_from_db()
        summary = private_fix_summary(self.run)
        self.assertEqual(summary["diff_status"], "available")
        self.assertFalse(self.run.result_url)
        self.assertFalse(
            self.run.evidence.filter(
                kind="native_intent", payload__kind="delivery"
            ).exists()
        )
        self.assert_promotion_requires_a_reviewed_profile()

    def test_archived_private_preview_expires_but_check_history_survives_purge(self):
        self.prepare_candidate(["file.py"])
        self.record_project_pass("builder")
        validation = self.record_project_pass("independent")
        self.assertEqual(self.preview(validation).status_code, 200)
        termination = self.terminate()
        completed = self.post(
            "runner_finish",
            {"claim_token": str(self.claim), "status": "succeeded", "outcome": OUTCOME},
        )
        self.assertEqual(completed.status_code, 200, completed.content)
        self.run.refresh_from_db()
        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        url = reverse("runner_plan_detail", args=[self.run.pk])
        with patch(
            "viberr_executor.validation_profile.recipe_digest",
            return_value=contract.digest("next recipe"),
        ):
            summary = private_fix_summary(self.run)
            self.assertEqual(summary["diff_status"], "available")
            self.assertIn("+updated behavior", summary["diff"])
            self.assertEqual(
                summary["checks"], [{"id": "project-verify", "exit_code": 0}]
            )

            broken = deepcopy(termination.payload)
            broken["operations"][0]["receipt_digest"] = "0" * 64
            self.run.evidence.filter(pk=termination.pk).update(payload=broken)
            self.assertEqual(
                private_fix_summary(self.run)["diff_status"], "unavailable"
            )
            self.run.evidence.filter(pk=termination.pk).update(
                payload=termination.payload
            )

            intent = self.run.evidence.get(operation_id=validation.payload["intent_id"])
            self.run.evidence.filter(pk=intent.pk).update(
                payload={**intent.payload, "attempt": 1}
            )
            self.assertEqual(
                private_fix_summary(self.run)["diff_status"], "unavailable"
            )
            self.run.evidence.filter(pk=intent.pk).update(payload=intent.payload)

            retention = purge_run(
                self.run.pk, now=self.run.finished_at + timedelta(days=1000)
            )
            self.run.refresh_from_db()
            self.assertIsNotNone(retention.documents_removed_at)
            self.assertFalse(self.run.contexts.exists())
            self.assertEqual(private_fix_summary(self.run)["diff_status"], "expired")
            with self.assertRaises(contract.NativeContractError):
                validate_saved_validation(self.run, validation.payload)
            history = self.client.get(url)
            summary = history.context["automatic_check_summary"]
            self.assertEqual(
                [(entry["purpose"], entry["state"]) for entry in summary["passes"]],
                [("builder", "passed"), ("independent", "passed")],
            )
            self.assertContains(history, "Independent verification")
            self.assertContains(history, "Download reuse was not recorded.")

            workspace = self.run.evidence.filter(pk=self.workspace_entry.pk)
            recorded = workspace.get().payload
            workspace.update(payload={**recorded, "context_digest": "0" * 64})
            summary = self.client.get(url).context["automatic_check_summary"]
            self.assertTrue(summary["unavailable"])
            workspace.update(payload=recorded)

            retention.documents_removed_at = None
            retention.save(update_fields=["documents_removed_at"])
            summary = self.client.get(url).context["automatic_check_summary"]
            self.assertTrue(summary["unavailable"])

    @skipUnless(
        shutil.which("git"), "Retained bundle coverage requires Docker Git tooling"
    )
    @override_settings(VIBERR_API_TOKEN=OPERATOR_TOKEN)
    def test_archived_private_bundle_download_does_not_authorize_publication(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            checkout = directory / "checkout"
            git(["init", "--initial-branch=main", str(checkout)])
            (checkout / "requirements.txt").write_text("example==1.0\n")
            (checkout / "file.py").write_text("before\n")
            RetainedCandidateFixture.commit(checkout, "Base")
            base = CandidateSource.from_git(
                checkout, git(["rev-parse", "HEAD"], checkout)
            )
            workspace = Workspace(
                str(self.run.pk),
                self.project.repository_url,
                "main",
                "main",
                base.commit_sha,
                self.item.branch_name,
                directory,
            )
            git(["checkout", "-b", workspace.branch_name], checkout)
            (checkout / "file.py").write_text("after\n")
            RetainedCandidateFixture.commit(
                checkout, candidate_commit_message(workspace, str(uuid4()))
            )
            head = CandidateSource.from_git(
                checkout, git(["rev-parse", "HEAD"], checkout)
            )
            self.original, self.changed = base.archive, head.archive
            document = self.context_document(intake_only=True)
            document["repository"].update(
                base_revision=base.commit_sha, base_tree_sha=base.tree_sha
            )
            self.prepare_candidate(
                ["file.py"],
                document=document,
                tree_sha=head.tree_sha,
                commit_sha=head.commit_sha,
            )
            self.record_project_pass("builder")
            validation = self.record_project_pass("independent")
            self.assertEqual(self.preview(validation).status_code, 200)
            self.run.refresh_from_db()
            binding = candidate_binding(self.run)
            bundle = capture_candidate(workspace, binding)

        uploaded = self.post(
            "runner_retained_fix",
            {
                "claim_token": str(self.claim),
                "binding": asdict(binding),
                "bundle": encode_bundle(bundle),
                "bundle_digest": digest(bundle),
            },
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.content)
        self.terminate()
        completed = self.post(
            "runner_finish",
            {"claim_token": str(self.claim), "status": "succeeded", "outcome": OUTCOME},
        )
        self.assertEqual(completed.status_code, 200, completed.content)
        self.run.refresh_from_db()
        self.assert_promotion_requires_a_reviewed_profile()
        detail = reverse("runner_plan_detail", args=[self.run.pk])
        download = reverse("operator_retained_fix", args=[self.run.pk])
        request = reverse("operator_retained_fix_request_pr", args=[self.run.pk])
        operator = {"HTTP_AUTHORIZATION": f"Bearer {OPERATOR_TOKEN}"}
        with patch(
            "viberr_executor.validation_profile.recipe_digest",
            return_value=contract.digest("next recipe"),
        ):
            self.assertEqual(self.client.get(download).status_code, 401)
            response = self.client.get(download, **operator)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.content, bundle)
            self.assertEqual(response["X-Viberr-Bundle-Digest"], digest(bundle))
            page = self.client.get(detail)
            self.assertContains(page, "Download bundle")
            self.assertNotContains(page, "Request PR</button>")
            with patch("runner_control.retained_selection.check_provider") as provider:
                self.assertEqual(
                    self.client.generic("POST", request, **operator).status_code, 409
                )
                provider.assert_not_called()

            retained = RetainedFix.objects.filter(original=self.run)
            self.assertIsNone(retained.get().request_id)
            retained.update(binding={**asdict(binding), "tree_sha": "0" * 40})
            self.assertEqual(self.client.get(download, **operator).status_code, 404)
            self.assertNotContains(self.client.get(detail), "Download bundle")
            retained.update(binding=asdict(binding), bundle=b"corrupted bundle")
            self.assertEqual(self.client.get(download, **operator).status_code, 404)
            retained.update(bundle=bundle)
            Run.objects.filter(pk=self.run.pk).update(
                finished_at=self.run.finished_at - timedelta(days=1000)
            )
            self.assertEqual(self.client.get(download, **operator).status_code, 404)
            self.assertNotContains(self.client.get(detail), "Download bundle")

    def assert_promotion_requires_a_reviewed_profile(self):
        profile = RunnerSettings.objects.get(pk=self.profile_id)
        profile.repository_credential = self.github
        profile.review_credential = self.backend
        profile.review_model = profile.implementation_model
        profile.save(
            update_fields=["repository_credential", "review_credential", "review_model"]
        )
        approve_test_project(
            self.project, profile, publish_prs=True, require_independent_review=False
        )
        with self.assertRaisesMessage(RunConflict, "independent review"):
            authorized_profiles(self.run, read_only=True)
        approve_test_project(
            self.project, profile, publish_prs=True, require_independent_review=True
        )
        self.assertIn(str(profile.pk), authorized_profiles(self.run, read_only=True))
        with self.assertRaisesMessage(
            RunConflict, "awaiting required independent factory review"
        ):
            validate_factory_workspace(self.run, self.workspace, self.context)

    def assert_preview_requires_review(self, paths):
        self.prepare_candidate(paths)
        self.record_project_pass("builder")
        independent = self.record_project_pass("independent")
        self.assertContains(
            self.preview(independent),
            "requires configured visual or security review",
            status_code=409,
        )
        self.assertFalse(self.run.evidence.filter(kind=KIND).exists())

    def test_private_preview_cannot_bypass_security_review(self):
        self.assert_preview_requires_review([".github/workflows/ci.yml"])

    def test_private_preview_cannot_bypass_visual_review(self):
        self.assert_preview_requires_review(["index.html"])
