from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from importlib.util import find_spec
import unittest
from unittest.mock import Mock

from .factory_acceptance import verify_native_receipts
from .native_contract import (
    digest,
    termination_record,
    validation_intent,
    validation_result,
    workspace_record,
)
from .native_validation import CandidateSource, ValidationRunner
from .policy import ExecutionPolicy
from .test_factory_acceptance import identity
from .test_native_automatic import AutomaticClient


SDK_AVAILABLE = find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import pack
    from viberr_executor.build_plan import PACKAGE_HOSTS
    from viberr_executor.validation_profile import (
        AUTOMATIC_DEPENDENCY_DIGEST,
        AUTOMATIC_PROFILE_ID,
        ValidationProfile,
    )


class ReceiptWorker(AutomaticClient):
    def __init__(self, profile):
        super().__init__(profile)
        self.time = int(datetime.now(timezone.utc).timestamp())
        self.fail_check = False

    def start(self, operation):
        super().start(operation)
        result = self.states[operation]["result"]
        result.update(started_at=self.time, ended_at=self.time + 1)
        self.time += 2
        if self.fail_check and "automatic_checks" in result:
            result["exit_code"] = 1
            report = result["automatic_checks"]
            report["state"] = "failed"
            report["checks"][0].update(state="failed", exit_code=1, evidence=[])
        self.seal(operation)

    def termination_receipt(self, operation):
        return {
            **super().termination_receipt(operation),
            "resources_terminated": self.states[operation]["descendants_terminated"],
            "receipt_digest": self.states[operation]["receipt_digest"],
        }


@unittest.skipUnless(SDK_AVAILABLE, "Executor SDK is required for Automatic receipts.")
class AutomaticReceiptTests(unittest.TestCase):
    def setUp(self):
        self.profile = ValidationProfile(
            "sha256:" + "a" * 64, "", AUTOMATIC_DEPENDENCY_DIGEST, AUTOMATIC_PROFILE_ID
        )
        self.worker = ReceiptWorker(self.profile)
        self.deadline = datetime.fromtimestamp(
            self.worker.time + 420, timezone.utc
        ).isoformat()
        self.runner = ValidationRunner(self.worker)
        self.policy = replace(
            ExecutionPolicy(),
            validation_profile=AUTOMATIC_PROFILE_ID,
            network_hosts=PACKAGE_HOSTS,
        )
        self.run = {
            "id": identity(1),
            "created_at": self.worker.time - 10,
            "configuration_snapshot": {"global": {"task_timeout_seconds": 600}},
        }
        self.context_id = identity(2)
        context = {
            "run_id": self.run["id"],
            "policy_digest": self.policy.digest,
            "runtime_binding_digest": self.worker.identity["binding_digest"],
        }
        self.context = {
            "id": self.context_id,
            "document": context,
            "digest": digest(context),
        }
        self.documents = {"contexts": {self.context_id: self.context}}
        self.entries = []
        self.artifacts = []
        lock = b"Frozen verification inputs\n"
        self.plan = {
            "schema_version": 2,
            "locks": [{"path": "PLAN.md", "sha256": sha256(lock).hexdigest()}],
            "packages": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/bin/test-runner"],
                    "evidence": [{"kind": "junit", "path": "scratch/results.xml"}],
                }
            ],
        }
        self.source = CandidateSource(
            "b" * 40, "c" * 40, pack({"PLAN.md": (0o644, lock)})
        )
        self.workspace = self.add_workspace(self.source, attempt=0)

    def add_entry(self, kind, data):
        number = 100 + len(self.entries)
        entry = {
            "id": number,
            "kind": kind,
            "operation_id": identity(number),
            "data": data,
        }
        self.entries.append(entry)
        return entry

    def add_workspace(self, source, *, attempt, **inventory):
        return self.add_entry(
            "native_workspace",
            workspace_record(
                context_id=self.context_id,
                context_digest=self.context["digest"],
                attempt=attempt,
                workspace={
                    "repository_id": 7,
                    "repository": "example/project",
                    "branch": "feature/first",
                    "base_branch": "main",
                    "base_revision": "a" * 40,
                    "commit_sha": source.commit_sha,
                    "tree_sha": source.tree_sha,
                },
                agent_intent_id=identity(3),
                source_digest=source.digest,
                export_digest=source.digest,
                requirements_digest=AUTOMATIC_DEPENDENCY_DIGEST,
                **inventory,
            ),
        )

    def validate(self, purpose, *, fail=False, baseline="d" * 64):
        session = self.runner.prepare(
            run_id=self.run["id"],
            attempt_id=identity(200 + len(self.entries)),
            source=self.source,
            profile=self.profile,
            policy=self.policy,
            deadline=self.deadline,
            automatic_plan=self.plan,
            automatic_baseline=baseline,
            purpose=purpose,
        )
        intent = self.add_entry(
            "native_intent",
            validation_intent(
                context_id=self.context_id,
                context_digest=self.context["digest"],
                policy_digest=self.policy.digest,
                attempt=self.workspace["data"]["attempt"],
                session=session,
                workspace_id=self.workspace["operation_id"],
            ),
        )
        self.worker.fail_check = fail
        self.runner.start(session)
        observed = self.runner.start(session)
        self.assertEqual(observed["state"], "failed" if fail else "passed")
        return self.add_entry(
            "native_validation",
            validation_result(
                intent_id=intent["operation_id"],
                session=session,
                operations=self.runner.reconcile(session)["operations"],
                result=observed,
            ),
        )

    def checks(self, **payload):
        artifact = {
            "document": {
                "role": "checks",
                "run_id": self.run["id"],
                "context_id": self.context_id,
                "context_digest": self.context["digest"],
                "round": self.workspace["data"]["attempt"] + 1,
                "source_digest": self.source.digest,
                "tree_sha": self.source.tree_sha,
                "head_sha": self.source.commit_sha,
                "base_sha": self.workspace["data"]["workspace"]["base_revision"],
                "payload": payload,
            }
        }
        self.artifacts.append(artifact)
        return artifact

    def verify(self):
        termination = {
            "kind": "native_termination",
            "data": termination_record(
                intent_ids=[
                    entry["operation_id"]
                    for entry in self.entries
                    if entry["kind"] == "native_intent"
                ],
                operations=list(self.worker.states.values()),
                local_processes=[],
                publications=[],
            ),
        }
        return verify_native_receipts(
            [*self.entries, termination],
            self.worker,
            run=self.run,
            documents=self.documents,
            artifacts=self.artifacts,
        )

    def test_successful_builder_and_independent_checks_are_both_authenticated(self):
        self.validate("builder")
        independent = self.validate("independent")
        self.checks(validation_id=independent["operation_id"], state="passed")
        self.worker.termination_receipt = Mock(wraps=self.worker.termination_receipt)
        operation_ids = self.verify()
        self.assertEqual(operation_ids, sorted(self.worker.started))
        self.assertSetEqual(
            {call.args[0] for call in self.worker.termination_receipt.call_args_list},
            set(operation_ids),
        )

    def repair_missing_verification_inputs(self):
        repaired_source = replace(self.source, commit_sha="d" * 40, tree_sha="e" * 40)
        self.source = replace(
            self.source, archive=pack({"README.md": (0o644, b"old candidate\n")})
        )
        self.entries.clear()
        missing_workspace = self.workspace = self.add_workspace(
            self.source, attempt=0, missing_automatic_inputs=["PLAN.md"]
        )
        missing_checks = self.checks(
            workspace_id=self.workspace["operation_id"], state="failed"
        )
        self.source = repaired_source
        self.workspace = self.add_workspace(self.source, attempt=1)
        self.validate("builder")
        independent = self.validate("independent")
        self.checks(validation_id=independent["operation_id"], state="passed")
        return missing_workspace, missing_checks["document"]

    def test_missing_verification_inputs_can_precede_a_successful_repair(self):
        _, document = self.repair_missing_verification_inputs()
        self.assertEqual(self.verify(), sorted(self.worker.started))
        document["payload"]["state"] = "passed"
        with self.assertRaisesRegex(ValueError, "missing verification inputs"):
            self.verify()

    def test_missing_verification_inputs_require_the_inspected_workspace(self):
        workspace, document = self.repair_missing_verification_inputs()
        payload = document["payload"]
        for reference in (identity(9999), self.workspace["operation_id"]):
            with self.subTest(workspace=reference):
                payload["workspace_id"] = reference
                with self.assertRaisesRegex(ValueError, "inspected workspace"):
                    self.verify()
        payload["workspace_id"] = workspace["operation_id"]
        for key, value in (
            ("head_sha", "f" * 40),
            ("tree_sha", "a" * 40),
            ("source_digest", "e" * 64),
            ("context_id", identity(999)),
            ("context_digest", "e" * 64),
            ("round", 2),
        ):
            with self.subTest(field=key):
                original = document[key]
                document[key] = value
                with self.assertRaisesRegex(ValueError, "inspected workspace"):
                    self.verify()
                document[key] = original
        workspace["data"].pop("missing_automatic_inputs")
        with self.assertRaisesRegex(ValueError, "missing verification inputs"):
            self.verify()

    def test_builder_checkpoint_cannot_authorize_passing_factory_checks(self):
        builder = self.validate("builder")
        self.validate("independent")
        self.checks(validation_id=builder["operation_id"], state="passed")
        with self.assertRaisesRegex(ValueError, "cannot authorize a factory check"):
            self.verify()

    def test_failed_builder_requires_the_actual_failed_factory_checks(self):
        failed = self.validate("builder", fail=True)
        with self.assertRaisesRegex(ValueError, "exact saved factory checks"):
            self.verify()
        checks = self.checks(validation_id=failed["operation_id"], state="failed")
        self.assertEqual(self.verify(), sorted(self.worker.started))
        checks["document"]["payload"]["state"] = "passed"
        with self.assertRaisesRegex(
            ValueError, "context, policy, repair attempt or candidate"
        ):
            self.verify()

    def test_independent_checks_require_an_ordered_matching_builder_checkpoint(self):
        independent = self.validate("independent")
        self.checks(validation_id=independent["operation_id"], state="passed")
        with self.assertRaisesRegex(ValueError, "passing builder checkpoint"):
            self.verify()
        self.validate("builder")
        with self.assertRaisesRegex(ValueError, "passing builder checkpoint"):
            self.verify()

    def test_independent_checks_cannot_use_a_different_frozen_plan_binding(self):
        self.validate("builder")
        independent = self.validate("independent", baseline="e" * 64)
        self.checks(validation_id=independent["operation_id"], state="passed")
        with self.assertRaisesRegex(ValueError, "preceding builder checkpoint"):
            self.verify()

    def test_independent_dispatch_cannot_precede_the_builder_result(self):
        builder = self.validate("builder")
        independent = self.validate("independent")
        self.checks(validation_id=independent["operation_id"], state="passed")
        independent_intent = self.entries[3]
        builder["id"], independent_intent["id"] = (
            independent_intent["id"],
            builder["id"],
        )
        self.entries.sort(key=lambda entry: entry["id"])
        with self.assertRaisesRegex(ValueError, "preceding builder checkpoint"):
            self.verify()

    def test_candidate_head_and_validation_dispatch_are_bound_to_the_current_workspace(
        self,
    ):
        self.validate("builder")
        independent = self.validate("independent")
        checks = self.checks(validation_id=independent["operation_id"], state="passed")
        checks["document"]["head_sha"] = "e" * 40
        with self.assertRaisesRegex(ValueError, "repair attempt or candidate"):
            self.verify()
        checks["document"]["head_sha"] = self.source.commit_sha
        independent_intent = self.entries[3]["data"]
        for key, value in (
            ("attempt", 1),
            ("policy_digest", "f" * 64),
            ("context_digest", "e" * 64),
        ):
            with self.subTest(key=key):
                original = independent_intent[key]
                independent_intent[key] = value
                with self.assertRaisesRegex(ValueError, "committed candidate"):
                    self.verify()
                independent_intent[key] = original

    def test_replaced_authenticated_builder_manifest_is_rejected(self):
        self.validate("builder")
        independent = self.validate("independent")
        self.checks(validation_id=independent["operation_id"], state="passed")
        self.worker.manifests[self.worker.started[0]][
            "deadline"
        ] = "2027-01-15T08:06:00+00:00"
        with self.assertRaisesRegex(ValueError, "original worker manifest"):
            self.verify()

    def test_followup_preserves_its_independent_only_validation(self):
        self.run["configuration_snapshot"]["followup"] = {"pull_number": 20}
        independent = self.validate("independent")
        self.checks(validation_id=independent["operation_id"], state="passed")
        self.assertEqual(self.verify(), sorted(self.worker.started))
