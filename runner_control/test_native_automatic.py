from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from django.test import TestCase

from projects.models import Project, ValidationChecks
from viberr_runner.automatic import baseline_digest
from viberr_runner.native_contract import digest
from work_queue.models import QueueItem

from .factory_services import bind_checks
from .models import Run, RunEvidence, RunnerIdentity
from .native_services import (
    passing_workspace_validation,
    validate_automatic_binding,
    validate_automatic_dispatch,
    validation_profile_binding,
)
from .retained_selection import retained_checks_digest
from .services import RunConflict


class AutomaticBindingTests(SimpleTestCase):
    def setUp(self):
        self.run = SimpleNamespace(pk=uuid4())
        self.context = SimpleNamespace(document={"runtime_binding_digest": "a" * 64})
        self.workspace = {
            "workspace": {"commit_sha": "b" * 40, "tree_sha": "c" * 40},
        }
        self.proposal = {
            "schema_version": 1,
            "inputs": [{"path": "PLAN.md", "sha256": "d" * 64}],
            "packages": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/bin/test-runner"],
                    "evidence": [{"kind": "junit", "path": "scratch/report.xml"}],
                },
                {
                    "cwd": "tools",
                    "argv": ["./assemble"],
                    "evidence": [{"kind": "file", "path": "scratch/build.bin"}],
                },
            ],
        }
        self.value = {
            "automatic": {
                **self.workspace["workspace"],
                "baseline_digest": baseline_digest(self.proposal),
                "checks_digest": digest(self.proposal["checks"]),
                "input_paths_digest": digest(["PLAN.md"]),
                "plan_digest": "e" * 64,
                "execution_identity": {
                    "runtime": "compact-worker-v1",
                    "protocol_version": 2,
                    "instance_id": str(uuid4()),
                    "worker_boot": str(uuid4()),
                    "binding_digest": "a" * 64,
                },
            },
            "automatic_checks": {
                "state": "passed",
                "checks": [
                    {**check, "state": "passed"} for check in self.proposal["checks"]
                ],
            },
        }

    def verify(self, value):
        with patch(
            "runner_control.factory_native.automatic_baseline",
            return_value=self.proposal,
        ):
            validate_automatic_binding(self.run, value, self.workspace, self.context)

    def test_accepts_exact_checks_and_rejects_stale_approved_baseline(self):
        self.verify(self.value)
        self.proposal["inputs"][0]["sha256"] = "0" * 64
        with self.assertRaisesMessage(RunConflict, "accepted baseline"):
            self.verify(self.value)

    def test_retained_delivery_validates_from_its_own_evidence_after_original_expires(
        self,
    ):
        binding = {"original_run_id": str(uuid4()), "request_id": str(uuid4())}
        self.run.configuration_snapshot = {
            "execution_policy": {"validation_profile": ValidationChecks.AUTOMATIC},
            "retained_fix": binding,
            "retained_checks_digest": retained_checks_digest(
                self.run.pk, binding, self.proposal
            ),
        }
        intake = SimpleNamespace(
            document={
                "payload": {"verdict": "accept", "automatic_checks": self.proposal}
            }
        )
        with patch(
            "runner_control.factory_native.latest_artifact", return_value=intake
        ):
            validate_automatic_binding(
                self.run, self.value, self.workspace, self.context
            )
            binding["request_id"] = str(uuid4())
            with self.assertRaisesMessage(
                RunConflict, "original verified Automatic checks"
            ):
                validate_automatic_binding(
                    self.run, self.value, self.workspace, self.context
                )
            self.run.configuration_snapshot["retained_checks_digest"] = (
                retained_checks_digest(self.run.pk, binding, self.proposal)
            )
            self.proposal["checks"].pop()
            with self.assertRaisesMessage(
                RunConflict, "original verified Automatic checks"
            ):
                validate_automatic_binding(
                    self.run, self.value, self.workspace, self.context
                )

    def test_rejects_changed_commit_worker_and_expected_outputs(self):
        for change in ("commit", "worker", "command", "output", "truncated"):
            altered = deepcopy(self.value)
            if change == "commit":
                altered["automatic"]["commit_sha"] = "0" * 40
            elif change == "worker":
                altered["automatic"]["execution_identity"]["binding_digest"] = "0" * 64
            elif change == "command":
                altered["automatic_checks"]["checks"][0]["argv"] = ["./different"]
            elif change == "output":
                altered["automatic_checks"]["checks"][1]["evidence"] = []
            else:
                altered["automatic_checks"]["checks"].pop()
            with self.subTest(change=change), self.assertRaises(RunConflict):
                self.verify(altered)


class AutomaticDispatchTests(TestCase):
    def setUp(self):
        runner = RunnerIdentity.objects.create(name="Fixture", token_digest="a" * 64)
        project = Project.objects.create(
            name="Fixture",
            validation_profile=ValidationChecks.AUTOMATIC,
            repository_url="https://github.com/example/automatic.git",
        )
        item = QueueItem.objects.create(project=project, title="Verify the first build")
        self.run = Run.objects.create(
            runner=runner,
            item=item,
            state=Run.State.ACTIVE,
            active_slot=1,
        )
        self.workspace = self.record("native_workspace", {})
        self.builder = {
            "kind": "validation",
            "context_id": str(uuid4()),
            "context_digest": "b" * 64,
            "attempt": 0,
            "data": {
                "purpose": "builder",
                "workspace_id": str(self.workspace.operation_id),
                "source_digest": "c" * 64,
                "automatic": {
                    "commit_sha": "d" * 40,
                    "execution_identity": {"worker_boot": str(uuid4())},
                },
            },
        }
        self.independent = deepcopy(self.builder)
        self.independent["data"]["purpose"] = "independent"

    def record(self, kind, payload):
        return RunEvidence.objects.create(
            run=self.run, operation_id=uuid4(), kind=kind, payload=payload
        )

    def test_builder_receipt_cannot_authorize_completion_or_a_second_checkpoint(self):
        validate_automatic_dispatch(self.run, self.builder)
        builder = self.record("native_intent", self.builder)
        self.record(
            "native_validation",
            {
                "intent_id": str(builder.operation_id),
                "state": "passed",
                "purpose": "builder",
            },
        )
        with self.assertRaisesMessage(RunConflict, "Independent validation must pass"):
            passing_workspace_validation(
                self.run, None, str(self.workspace.operation_id), {}
            )
        with self.assertRaisesMessage(RunConflict, "Reconcile the registered"):
            validate_automatic_dispatch(self.run, self.builder)

    def test_missing_input_failure_only_references_the_current_inspected_workspace(
        self,
    ):
        marked = self.record(
            "native_workspace", {"attempt": 0, "missing_automatic_inputs": ["check.sh"]}
        )
        failure = {
            "round": 1,
            "payload": {"workspace_id": str(marked.operation_id), "state": "failed"},
        }
        bind_checks(self.run, failure)
        with self.assertRaisesMessage(
            RunConflict, "Restore the missing verification inputs"
        ):
            validation_profile_binding(self.run, {}, marked.payload, None)
        self.record("native_workspace", {"attempt": 1})
        with self.assertRaisesMessage(RunConflict, "current inspected missing inputs"):
            bind_checks(self.run, failure)

    def test_independent_dispatch_requires_current_exact_passing_builder_checkpoint(
        self,
    ):
        with self.assertRaisesMessage(RunConflict, "requires passing builder checks"):
            validate_automatic_dispatch(self.run, self.independent)
        builder = self.record("native_intent", self.builder)
        receipt = self.record(
            "native_validation",
            {
                "intent_id": str(builder.operation_id),
                "state": "failed",
                "purpose": "builder",
            },
        )
        with self.assertRaisesMessage(RunConflict, "same passing builder checkpoint"):
            validate_automatic_dispatch(self.run, self.independent)
        receipt.payload["state"] = "passed"
        receipt.save(update_fields=["payload"])
        validate_automatic_dispatch(self.run, self.independent)
        different_worker = deepcopy(self.independent)
        different_worker["data"]["automatic"]["execution_identity"]["worker_boot"] = (
            str(uuid4())
        )
        with self.assertRaisesMessage(RunConflict, "same passing builder checkpoint"):
            validate_automatic_dispatch(self.run, different_worker)
        self.record("native_intent", self.independent)
        with self.assertRaisesMessage(RunConflict, "same passing builder checkpoint"):
            validate_automatic_dispatch(self.run, self.independent)
        self.record("native_workspace", {})
        with self.assertRaisesMessage(RunConflict, "current candidate"):
            validate_automatic_dispatch(self.run, self.independent)
