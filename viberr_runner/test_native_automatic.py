import importlib.util
import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from .native_contract import NativeContractError
from .native_contract import (
    validate_native_artifact,
    validation_evidence,
    validation_intent,
    validation_result,
)
from .native_resources import NativeResources
from .native_validation import CandidateSource, ValidationRunner
from .policy import ExecutionPolicy
from .test_native_validation import ClientFixture

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import pack
    from viberr_executor.build_downloads import SETUP_WAIT_REASONS, DownloadExit
    from viberr_executor.build_plan import PACKAGE_HOSTS
    from viberr_executor.contracts import Rejected, canonical, digest
    from viberr_executor.dynamic_build import BUILD_WAITING_EXPORT_ERROR
    from viberr_executor.validation_profile import (
        AUTOMATIC_DEPENDENCY_DIGEST,
        AUTOMATIC_PROFILE_ID,
        ValidationProfile,
    )
    from .automatic import AutomaticChecksError
    from .native_automatic import corrected_tool_requests
    from .test_automatic import proposed_checks


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for Automatic checks"
)
class IntakeSetupCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.initial = {
            "verdict": "accept",
            "scope": "Exercise the original checks.",
            "criteria": [
                {"id": "original", "description": "Keep every original check."}
            ],
            "automatic_checks": {
                **proposed_checks(),
                "tool_requests": [{"name": "node", "version": "22.14.0"}],
            },
        }
        self.revised = deepcopy(self.initial)
        self.revised["automatic_checks"]["tool_requests"].append(
            {"name": "npm:uglify-js", "version": "3.19.3"}
        )

    def test_correction_adds_an_eligible_tool_with_all_requirements_intact(self):
        self.assertEqual(
            corrected_tool_requests(self.initial, self.revised),
            self.revised["automatic_checks"]["tool_requests"],
        )
        with self.assertRaisesRegex(AutomaticChecksError, "must revise"):
            corrected_tool_requests(self.initial, self.initial)

    def test_revision_cannot_drop_checks_inputs_or_issue_criteria(self):
        for section, key in (
            (None, "criteria"),
            ("automatic_checks", "inputs"),
            ("automatic_checks", "checks"),
        ):
            with self.subTest(key=key):
                revised = deepcopy(self.revised)
                (revised[section] if section else revised)[key].pop()
                with self.assertRaisesRegex(
                    AutomaticChecksError, "original intake requirements"
                ):
                    corrected_tool_requests(self.initial, revised)


class AutomaticClient(ClientFixture):
    def __init__(self, profile):
        super().__init__(profile)
        self.contexts = {}
        self.identity = {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "instance_id": str(uuid4()),
            "worker_boot": str(uuid4()),
            "binding_digest": "c" * 64,
        }
        self.fail_setup = False

    def capabilities(self):
        return {**super().capabilities(), **self.identity}

    def upload(self, kind, content):
        response = super().upload(kind, content)
        if kind == "context":
            self.contexts[response["sha256"]] = json.loads(content)
        return response

    def prepare(self, manifest):
        context = self.contexts[manifest["context_digest"]]
        if manifest["phase"] == "validation":
            setup = self.manifests[context["setup_operation_id"]]
            setup_context = self.contexts[setup["context_digest"]]
            assert setup["source_digest"] == manifest["source_digest"]
            assert setup["run_id"] == manifest["run_id"]
            assert setup_context["native_binding"] == context["native_binding"]
            assert setup_context["plan"] == context["plan"]
        super().prepare(manifest)
        self.states[manifest["operation_id"]].update(
            execution_identity=self.identity,
            worker_boot=self.identity["worker_boot"],
        )
        return self.states[manifest["operation_id"]]

    def start(self, operation):
        manifest = self.manifests[operation]
        context = self.contexts[manifest["context_digest"]]
        plan_digest = digest(canonical(context["plan"]))
        if manifest["phase"] == "validation":
            setup = self.states[context["setup_operation_id"]]["result"]
            assert setup["dynamic_build"]["plan_digest"] == plan_digest
        super().start(operation)
        result = self.states[operation]["result"]
        if self.fail_setup and manifest["phase"] == "setup":
            result.update(
                exit_code=20,
                wait_reason="A pinned build package was unavailable.",
                export_error=BUILD_WAITING_EXPORT_ERROR,
            )
            result.pop("artifact")
        elif manifest["phase"] == "setup":
            result["dynamic_build"] = {
                "plan_digest": plan_digest,
                "downloaded_bytes": 0,
            }
        else:
            result["automatic_checks"] = {
                "schema_version": 1,
                "plan_digest": plan_digest,
                "source_digest": manifest["source_digest"],
                "state": "passed",
                "tools": [],
                "checks": [
                    {
                        "cwd": ".",
                        "argv": ["${TOOLS}/bin/test-runner"],
                        "state": "passed",
                        "exit_code": 0,
                        "evidence": [
                            {
                                "kind": "junit",
                                "path": "scratch/results.xml",
                                "sha256": "e" * 64,
                                "bytes": 173,
                                "tests": 1,
                                "skipped": 0,
                                "failures": 0,
                                "errors": 0,
                            }
                        ],
                    }
                ],
            }
        self.seal(operation)

    def seal(self, operation):
        value = self.states[operation]
        result = value["result"]
        value.update(
            execution_identity=self.identity, worker_boot=self.identity["worker_boot"]
        )
        result.update(terminated=True, execution_identity=self.identity)
        value["receipt_digest"] = digest(
            canonical(
                {
                    "manifest": self.manifests[operation],
                    "result": result,
                    "boot": value["worker_boot"],
                }
            )
        )

    def stop(self, operation):
        if self.states[operation]["state"] != "exited":
            super().stop(operation)
            self.states[operation]["result"].update(
                operation_id=operation,
                run_id=self.manifests[operation]["run_id"],
                canceled=True,
            )
            self.seal(operation)
        return self.states[operation]

    def termination_receipt(self, operation):
        return {
            "schema_version": 1,
            "instance_id": self.identity["instance_id"],
            "operation_id": operation,
            "run_id": self.manifests[operation]["run_id"],
            "manifest_digest": digest(canonical(self.manifests[operation])),
            "state": self.states[operation]["state"],
        }


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for Automatic checks"
)
class NativeAutomaticTests(unittest.TestCase):
    def setUp(self):
        self.profile = ValidationProfile(
            "sha256:" + "a" * 64, "", AUTOMATIC_DEPENDENCY_DIGEST, AUTOMATIC_PROFILE_ID
        )
        self.policy = replace(
            ExecutionPolicy(),
            validation_profile=AUTOMATIC_PROFILE_ID,
            network_hosts=PACKAGE_HOSTS,
        )
        lock = b"immutable baseline input\n"
        self.source = CandidateSource(
            "b" * 40, "d" * 40, pack({"PLAN.md": (0o644, lock)})
        )
        self.plan = {
            "schema_version": 2,
            "locks": [{"path": "PLAN.md", "sha256": digest(lock)}],
            "packages": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/bin/test-runner"],
                    "evidence": [{"kind": "junit", "path": "scratch/results.xml"}],
                },
            ],
        }
        self.run_id = str(uuid4())
        self.client = AutomaticClient(self.profile)
        self.runner = ValidationRunner(self.client)

    def prepare(self, **overrides):
        return self.runner.prepare(
            **{
                "run_id": self.run_id,
                "attempt_id": str(uuid4()),
                "source": self.source,
                "profile": self.profile,
                "policy": self.policy,
                "deadline": (
                    datetime.now(timezone.utc) + timedelta(minutes=10)
                ).isoformat(),
                "automatic_plan": self.plan,
                "automatic_baseline": "e" * 64,
                "purpose": "independent",
                **overrides,
            }
        )

    def result(self, session, observed):
        return validation_result(
            intent_id=str(uuid4()),
            session=session,
            operations=self.runner.reconcile(session)["operations"],
            result=observed,
        )

    def test_build_output_selection_stays_in_the_independent_worker_context(self):
        paths = ["scratch/package.zip"]
        for purpose in ("builder", "independent"):
            with self.subTest(purpose=purpose):
                session = self.prepare(purpose=purpose, build_outputs=paths)
                setup, verification = (
                    self.client.contexts[entry["manifest"]["context_digest"]]
                    for entry in ValidationRunner.checked(session)
                )
                self.assertNotIn("build_outputs", setup)
                if purpose == "builder":
                    self.assertNotIn("build_outputs", verification)
                    self.assertNotIn("build_outputs", session)
                    continue
                self.assertEqual(verification["build_outputs"], paths)
                intent = validation_intent(
                    context_id=str(uuid4()),
                    context_digest="1" * 64,
                    policy_digest=self.policy.digest,
                    attempt=0,
                    session=session,
                    workspace_id=str(uuid4()),
                )
                self.assertNotIn("build_outputs", intent["data"])
                with self.assertRaises(Rejected):
                    ValidationRunner.checked(
                        {**session, "build_outputs": ["scratch/other.zip"]}
                    )

    def test_invalid_optional_selection_does_not_change_verification(self):
        session = self.prepare(build_outputs=["scratch/.cache/package.zip"])
        self.assertNotIn("build_outputs", session)
        self.runner.start(session)
        self.assertEqual(self.runner.start(session)["state"], "passed")

    def test_native_visual_review_reopens_the_exact_protected_validation_capture(self):
        from .factory_visual import VisualEvidenceError, native_reference

        command = {"cwd": ".", "argv": ["python", "-I", "${SOURCE}/render.py"]}
        output = {
            "kind": "native-x11",
            "path": "scratch/render.png",
            "sha256": "2" * 64,
            "bytes": 768,
            "width": 640,
            "height": 480,
            "repetitions": 2,
        }
        self.plan["checks"].append(
            {**command, "evidence": [{"kind": output["kind"], "path": output["path"]}]}
        )
        original_start = self.client.start

        def start(operation):
            original_start(operation)
            if self.client.manifests[operation]["phase"] == "validation":
                result = self.client.states[operation]["result"]
                result["automatic_checks"]["checks"].append(
                    {**command, "state": "passed", "exit_code": 0, "evidence": [output]}
                )
                self.client.seal(operation)

        with patch.object(self.client, "start", side_effect=start):
            session = self.prepare()
            self.runner.start(session)
            outcome = self.runner.start(session)
        self.assertEqual(outcome["state"], "passed")
        result = self.result(session, outcome)
        binding = {
            "head_sha": self.source.commit_sha,
            "tree_sha": self.source.tree_sha,
            "source_digest": self.source.digest,
            "run_id": self.run_id,
        }
        operation = session["operations"][-1]["manifest"]["operation_id"]
        receipt = result["checks"][-1]["receipt"]
        worker_report = {
            "operation_id": operation,
            "run_id": self.run_id,
            "tree_sha": self.source.tree_sha,
            "source_digest": self.source.digest,
            "commit_sha": self.source.commit_sha,
            "execution_identity": self.client.identity,
            "evidence": output,
            "result_digest": receipt["receipt_digest"],
            "receipt_digest": self.client.states[operation]["receipt_digest"],
        }
        worker = Mock()
        worker.native_result.return_value = (worker_report, b"validated by the client")
        self.assertEqual(
            native_reference(result, binding, client=worker),
            {"operation_id": operation, "artifact_digest": output["sha256"]},
        )
        worker.native_result.assert_called_once_with(operation)
        with self.assertRaisesRegex(VisualEvidenceError, "exact candidate"):
            native_reference(result, {**binding, "head_sha": "e" * 40})
        worker_report["execution_identity"] = {
            **self.client.identity,
            "worker_boot": str(uuid4()),
        }
        with self.assertRaisesRegex(VisualEvidenceError, "protected candidate receipt"):
            native_reference(result, binding, client=worker)

    def test_recovery_runs_setup_then_same_boot_offline_checks(self):
        session = self.prepare()
        entries = ValidationRunner.checked(session)
        setup, verification = [entry["manifest"]["operation_id"] for entry in entries]
        self.assertEqual(self.client.started, [])
        self.runner.start(session)
        self.assertEqual(self.client.started, [setup])
        recovered = ValidationRunner(self.client)
        outcome = recovered.start(session)
        self.assertEqual(self.client.started, [setup, verification])
        self.assertEqual(outcome["state"], "passed")
        self.assertEqual(
            outcome["automatic_checks"]["checks"][0]["evidence"][0]["tests"], 1
        )

        intent = validation_intent(
            context_id=str(uuid4()),
            context_digest="1" * 64,
            policy_digest=self.policy.digest,
            attempt=0,
            session=session,
            workspace_id=str(uuid4()),
        )
        self.assertNotIn("automatic_plan", intent["data"])
        evidence = self.result(session, outcome)
        self.assertEqual(evidence["automatic"], intent["data"]["automatic"])
        self.assertEqual(evidence["automatic_checks"], outcome["automatic_checks"])
        for change in ("missing", "wrong-plan", "wrong-candidate", "all-skipped"):
            with self.subTest(change=change):
                altered = deepcopy(evidence)
                report = altered["automatic_checks"]
                if change == "missing":
                    del altered["automatic_checks"]
                elif change == "wrong-plan":
                    report["plan_digest"] = "0" * 64
                elif change == "wrong-candidate":
                    report["source_digest"] = "0" * 64
                else:
                    report["checks"][0]["evidence"][0].update(tests=0, skipped=1)
                with self.assertRaises((NativeContractError, Rejected)):
                    validate_native_artifact("native_validation", altered)

    def test_passing_builder_checks_are_valid_results_only(self):
        session = self.prepare(purpose="builder")
        self.runner.start(session)
        outcome = self.runner.start(session)
        result = self.result(session, outcome)
        self.assertEqual(result["purpose"], "builder")
        validate_native_artifact("native_validation", result)
        with self.assertRaisesRegex(NativeContractError, "cannot authorize completion"):
            validation_evidence(result)

    def test_setup_wait_stops_offline_slot_without_launching_it(self):
        self.client.fail_setup = True
        session = self.prepare()
        with tempfile.TemporaryDirectory() as directory:
            resources = NativeResources(Path(directory))
            resources.bind(self.run_id, self.client)
            for entry in session["operations"]:
                resources.operation(self.run_id, entry["manifest"], kind="validation")
            setup, verification = self.runner.identities(session)
            resources.dispatch(self.run_id, setup)
            observed = self.runner.start(session)
            self.assertEqual(observed["state"], "waiting")
            self.assertEqual(self.client.started, [setup])
            operations = resources.reconcile(self.run_id, self.client, stop=True)[
                "operations"
            ]
            self.assertEqual(
                {entry["operation_id"] for entry in operations}, {setup, verification}
            )
            self.assertTrue(self.client.status(verification)["result"]["canceled"])
            evidence = self.result(session, observed)
            self.assertEqual(
                evidence["automatic_blocker"], "A pinned build package was unavailable."
            )
            self.assertEqual(evidence["state"], "waiting")

    def test_setup_environment_recovery_requires_a_typed_protected_result(self):
        self.client.fail_setup = True
        session = self.prepare()
        self.runner.start(session)
        setup = self.client.started[0]
        saved = self.client.status(setup)["result"]
        for exit_code in DownloadExit:
            with self.subTest(exit_code=exit_code):
                saved.update(
                    exit_code=int(exit_code),
                    wait_reason=SETUP_WAIT_REASONS[exit_code],
                    export_error=BUILD_WAITING_EXPORT_ERROR,
                )
                self.client.seal(setup)
                observed = self.runner.status(session)
                self.assertEqual(observed["state"], "waiting")
                self.assertEqual(
                    observed["automatic_blocker"], SETUP_WAIT_REASONS[exit_code]
                )
                self.assertEqual(
                    observed["environment_blocker"], exit_code != DownloadExit.INTEGRITY
                )

    def test_setup_environment_recovery_rejects_contradictory_receipts(self):
        self.client.fail_setup = True
        session = self.prepare()
        self.runner.start(session)
        setup = self.client.started[0]
        saved = self.client.status(setup)["result"]
        environment_receipt = {
            **saved,
            "exit_code": int(DownloadExit.WORKSPACE),
            "wait_reason": SETUP_WAIT_REASONS[DownloadExit.WORKSPACE],
            "export_error": BUILD_WAITING_EXPORT_ERROR,
        }
        deadline = datetime.fromisoformat(
            self.client.manifests[setup]["deadline"]
        ).timestamp()
        for overrides in (
            {"exit_code": str(DownloadExit.WORKSPACE)},
            {"wait_reason": SETUP_WAIT_REASONS[DownloadExit.UNAVAILABLE]},
            {"wait_reason": ""},
            {
                "export_error": "Worker task failed; inspect bounded redacted diagnostics."
            },
            {
                "export_error": "Phase evidence was rejected after confirmed process cleanup."
            },
            {"export_error": ""},
            {"canceled": True},
            {"timed_out": True},
            {"log_truncated": True},
            {"ended_at": deadline},
            {"started_at": saved["ended_at"] + 1},
            {"error": "Unknown failure"},
            {"artifact": {}},
            {"dynamic_build": None},
            {"automatic_checks": {}},
            {"tool_resolution": {}},
        ):
            with self.subTest(overrides=overrides):
                saved.clear()
                saved.update(environment_receipt, **overrides)
                self.client.seal(setup)
                observed = self.runner.status(session)
                self.assertEqual(observed["state"], "waiting")
                self.assertFalse(observed["environment_blocker"])

        saved.clear()
        saved.update(environment_receipt)
        with self.assertRaisesRegex(Rejected, "sealed worker receipt"):
            self.runner.status(session)

    def test_zero_exit_cannot_cover_missing_or_changed_protected_report(self):
        session = self.prepare()
        self.runner.start(session)
        self.runner.start(session)
        operation = self.client.started[-1]
        result = self.client.status(operation)["result"]
        report = result.pop("automatic_checks")
        self.client.seal(operation)
        observed = self.runner.status(session)
        self.assertEqual(observed["state"], "failed")
        self.assertEqual(self.result(session, observed)["state"], "failed")
        result["automatic_checks"] = report
        report["checks"][0]["argv"] = ["${TOOLS}/bin/other-test"]
        self.client.seal(operation)
        self.assertEqual(self.runner.status(session)["state"], "failed")

    def test_offline_timeout_waits_only_for_a_sealed_uncanceled_result(self):
        session = self.prepare()
        self.runner.start(session)
        self.runner.start(session)
        operation = self.client.started[-1]
        result = self.client.status(operation)["result"]
        del result["automatic_checks"]
        del result["artifact"]
        result.update(exit_code=-15, timed_out=True)
        with self.assertRaisesRegex(Rejected, "sealed worker receipt"):
            self.runner.status(session)

        self.client.seal(operation)
        observed = self.runner.status(session)
        self.assertEqual(observed["state"], "waiting")
        self.assertNotIn("automatic_checks", observed)
        evidence = self.result(session, observed)
        self.assertEqual(evidence["state"], "waiting")
        self.assertIn("deadline expired", evidence["automatic_blocker"])

        result.update(canceled=True, wait_reason="The stage expired.")
        self.client.seal(operation)
        observed = self.runner.status(session)
        self.assertEqual(observed["state"], "failed")
        self.assertIn("canceled", observed["automatic_blocker"])

    def test_revalidation_never_accepts_passing_evidence_after_the_deadline(self):
        session = self.prepare()
        self.runner.start(session)
        self.assertEqual(self.runner.start(session)["state"], "passed")
        manifest = session["operations"][-1]["manifest"]
        operation = manifest["operation_id"]
        deadline = datetime.fromisoformat(manifest["deadline"]).timestamp()
        status = self.client.status(operation)
        result = status["result"]
        result.update(ended_at=deadline + 1, timed_out=False)
        with self.assertRaisesRegex(Rejected, "sealed worker receipt"):
            self.runner.status(session)

        self.client.seal(operation)
        observed = self.runner.status(session)
        self.assertEqual(observed["state"], "waiting")
        self.assertNotIn("automatic_checks", observed)
        self.assertEqual(self.result(session, observed)["state"], "waiting")

        status["state"] = "unknown"
        status["descendants_terminated"] = False
        self.assertEqual(self.runner.status(session)["state"], "unknown")

    def test_reject_supplied_v1_or_unbound_candidate_or_policy(self):
        for change in ("v1", "lock", "hosts"):
            with self.subTest(change=change):
                plan = deepcopy(self.plan)
                policy = self.policy
                if change == "v1":
                    plan["schema_version"] = 1
                elif change == "lock":
                    plan["locks"][0]["sha256"] = "0" * 64
                else:
                    policy = replace(policy, network_hosts=())
                with self.assertRaises(Rejected):
                    self.prepare(automatic_plan=plan, policy=policy)
        self.assertEqual(self.client.started, [])

    def test_recovery_rejects_changed_commit_or_boot(self):
        session = self.prepare()
        changed = deepcopy(session)
        changed["automatic"]["commit_sha"] = "c" * 40
        with self.assertRaises(Rejected):
            self.runner.status(changed)
        changed = deepcopy(session)
        changed["automatic"]["execution_identity"]["worker_boot"] = str(uuid4())
        with self.assertRaises(Rejected):
            self.runner.status(changed)
        self.assertEqual(self.client.started, [])
