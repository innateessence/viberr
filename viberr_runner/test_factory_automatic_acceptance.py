from dataclasses import replace
from datetime import datetime, timezone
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
from .test_native_automatic import ProjectVerificationClient, project_profile

SDK_AVAILABLE = find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import pack
    from viberr_executor.validation_profile import (
        AUTOMATIC_PROFILE_ID,
        PROJECT_SETUP_DEPENDENCY_DIGEST,
    )


@unittest.skipUnless(SDK_AVAILABLE, "Executor SDK is required for Automatic receipts.")
class AutomaticReceiptTests(unittest.TestCase):
    def setUp(self):
        self.profile = project_profile()
        self.worker = ProjectVerificationClient(self.profile)
        self.deadline = datetime.fromtimestamp(
            self.worker.time + 420, timezone.utc
        ).isoformat()
        self.runner = ValidationRunner(self.worker)
        self.policy = replace(
            ExecutionPolicy(),
            validation_profile=AUTOMATIC_PROFILE_ID,
        )
        self.run = {
            "id": identity(1),
            "created_at": self.worker.time - 10,
            "configuration_snapshot": {
                "global": {"task_timeout_seconds": 600},
                "project_setup_version": 1,
                "project_setup_recipe_digest": self.profile.digest,
            },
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
        self.source = CandidateSource(
            "b" * 40, "c" * 40, pack({"subject": (0o755, b"candidate behavior")})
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
                requirements_digest=PROJECT_SETUP_DEPENDENCY_DIGEST,
                **inventory,
            ),
        )

    def validate(self, purpose, *, fail=False, baseline="d" * 64):
        session = self.worker.prepare_session(
            run_id=self.run["id"],
            attempt_id=identity(200 + len(self.entries)),
            source=self.source,
            policy=self.policy,
            deadline=self.deadline,
            baseline=baseline,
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

    def test_failed_check_can_be_repaired_on_a_new_exact_candidate(self):
        failure = self.validate("builder", fail=True)
        self.checks(validation_id=failure["operation_id"], state="failed")
        self.source = CandidateSource(
            "d" * 40,
            "e" * 40,
            pack({"subject": (0o755, b"updated candidate behavior")}),
        )
        self.workspace = self.add_workspace(self.source, attempt=1)
        self.validate("builder")
        independent = self.validate("independent")
        checks = self.checks(validation_id=independent["operation_id"], state="passed")
        self.assertEqual(self.verify(), sorted(self.worker.started))
        checks["document"]["head_sha"] = "b" * 40
        with self.assertRaisesRegex(ValueError, "repair attempt or candidate"):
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

    def test_followup_requires_fresh_builder_and_independent_validation(self):
        self.run["configuration_snapshot"]["followup"] = {"pull_number": 20}
        self.validate("builder")
        independent = self.validate("independent")
        self.checks(validation_id=independent["operation_id"], state="passed")
        self.assertEqual(self.verify(), sorted(self.worker.started))

    def test_project_proof_cannot_replace_an_archived_route(self):
        self.validate("builder")
        self.run["configuration_snapshot"].pop("project_setup_version")
        with self.assertRaisesRegex(ValueError, "frozen project setup route"):
            self.verify()
