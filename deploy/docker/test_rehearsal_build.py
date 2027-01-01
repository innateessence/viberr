from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call
from uuid import uuid4

from viberr_executor.artifacts import extract, pack
from viberr_executor.contracts import canonical, digest
from viberr_executor.project_setup import PROJECT_PROFILES
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner.automatic import AutomaticChecksError
from viberr_runner.factory_roles import prompt
from viberr_runner.native_validation import CandidateSource
from viberr_runner.project_setup import (
    freeze_project_setup,
    protected_project_inputs,
    rebind_project_setup,
)

from .trial_builds import rehearsal_build, rehearsal_runner


class RehearsalBuildTests(TestCase):
    def source(self, files):
        return CandidateSource("1" * 40, "2" * 40, pack(files))

    def freeze(self, issue_number, source):
        proposal = rehearsal_build.automatic_proposal(issue_number, source.archive)
        request = freeze_project_setup(proposal, source, allow_anticipated=True)
        return {
            "request": request,
            "protected_inputs": protected_project_inputs(request, source),
        }

    def test_plan_only_intake_requires_candidate_sources_and_behavior(self):
        source = self.source(rehearsal_build.base_files())
        frozen = self.freeze(1, source)
        request = frozen["request"]
        self.assertEqual(request["downloads"], [])
        self.assertEqual(frozen["protected_inputs"], [])
        self.assertEqual(
            {item["path"] for item in request["inputs"] if not item["sha256"]},
            {"frame-reader.sh", "frame-test.sh", "package-frame.py"},
        )
        with self.assertRaises(AutomaticChecksError):
            rebind_project_setup(frozen, source)
        candidate = self.source(rehearsal_build.candidate_files(1))
        rebound = rebind_project_setup(frozen, candidate)
        self.assertTrue(all(item["sha256"] for item in rebound["inputs"]))
        self.assertEqual(rebound["checks"], request["checks"])
        self.assertEqual(sum("behavior" in check for check in rebound["checks"]), 1)

    def test_followup_preserves_existing_verifiers_and_adds_new_behavior(self):
        base = rehearsal_build.candidate_files(1)
        source = self.source(base)
        frozen = self.freeze(2, source)
        self.assertEqual(
            [item["path"] for item in frozen["protected_inputs"]],
            ["frame-test.sh", "package-frame.py"],
        )
        candidate = rehearsal_build.candidate_files(2)
        rebound = rebind_project_setup(frozen, self.source(candidate))
        self.assertEqual(sum("behavior" in check for check in rebound["checks"]), 2)
        self.assertEqual(set(base) & set(candidate), set(base))
        for path in base:
            self.assertEqual(candidate[path], base[path])

        changed = {**candidate, "frame-test.sh": (0o755, b"substituted\n")}
        with self.assertRaisesRegex(AutomaticChecksError, "verifier input"):
            rebind_project_setup(frozen, self.source(changed))

    def test_frozen_rehearsal_suite_checks_application_and_writes_its_own_junit(self):
        frozen = self.freeze(1, self.source(rehearsal_build.base_files()))
        check = frozen["request"]["checks"][0]
        files = rehearsal_build.candidate_files(1)
        for name, additions in (
            ("working", {}),
            (
                "broken application",
                {"frame-reader.sh": (0o755, b"#!/bin/sh\nprintf 'frame=0\\n'\n")},
            ),
            (
                "forged report",
                {
                    "frame-test.sh": (
                        0o755,
                        b"#!/bin/sh\nprintf '<testsuite tests=\"2\"/>\\n'\n",
                    )
                },
            ),
            ("skipped suite", {"frame-test.sh": (0o755, b"#!/bin/sh\nexit 0\n")}),
        ):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                root = Path(directory)
                source, scratch = root / "source", root / "scratch"
                extract(pack({**files, **additions}), source)
                scratch.mkdir()
                helper = root / check["helper"]["path"]
                helper.write_text(check["helper"]["text"])
                helper.chmod(0o755)
                argv = [
                    value.replace("${VERIFIERS}", str(root))
                    .replace("${SOURCE}", str(source))
                    .replace("${SCRATCH}", str(scratch))
                    for value in check["argv"]
                ]
                result = subprocess.run(
                    argv, cwd=source, capture_output=True, timeout=3
                )
                report = scratch / Path(rehearsal_build.SUITE).name
                self.assertEqual(result.returncode, 0 if name == "working" else 1)
                if name == "working":
                    self.assertIn(b'tests="2"', report.read_bytes())
                else:
                    self.assertFalse(report.exists())

    def provider(self):
        worker = Mock()
        worker.capabilities.return_value = {
            "instance_id": "worker",
            "worker_boot": "boot",
            "binding_digest": "a" * 64,
            "profiles": [],
        }
        worker.upload.side_effect = lambda kind, data: {"sha256": digest(data)}
        return (
            rehearsal_runner.Provider(
                worker,
                ValidationProfile("sha256:" + "a" * 64, "sha256:" + "b" * 64, "c" * 64),
                rehearsal_runner.Interruptions(),
                rehearsal_build,
            ),
            worker,
        )

    def test_lost_model_start_requires_status_recovery_without_another_start(self):
        provider, _ = self.provider()
        provider.instance, provider.boot = str(uuid4()), str(uuid4())
        run_id, operation = str(uuid4()), str(uuid4())
        provider.current_run = (run_id, 1, False)
        source = pack({"triage.json": (0o644, canonical({"number": 1}))})
        context = canonical(
            {
                "adapter": "codex",
                "prompt": "Assess the selected issue.",
                "factory_role": "reviewer-code",
                "private_triage": True,
            }
        )
        provider.prepare(
            {
                "profile_id": "factory-reviewer-code",
                "phase": "agent",
                "run_id": run_id,
                "operation_id": operation,
                "source_digest": provider.upload("source", source)["sha256"],
                "context_digest": provider.upload("context", context)["sha256"],
            }
        )
        with self.assertRaises(rehearsal_runner.ExecutorUnavailable):
            provider.start(operation)
        with self.assertRaisesRegex(RuntimeError, "status readback"):
            provider.verify_model_recovery(operation)

        self.assertEqual(provider.status(operation)["state"], "exited")
        provider.verify_model_recovery(operation)

        self.assertEqual(provider.start(operation)["state"], "exited")
        self.assertEqual(provider.started, [operation])
        self.assertEqual(provider.model_start_attempts[operation], 2)
        with self.assertRaisesRegex(RuntimeError, "repeated a start request"):
            provider.verify_model_recovery(operation)

    def test_provider_delegates_exact_offline_setup_and_rejects_other_scope(self):
        provider, worker = self.provider()
        source = pack(rehearsal_build.base_files())
        context = canonical({"mode": "setup"})
        manifest = {
            "profile_id": PROJECT_PROFILES["setup"],
            "phase": "setup",
            "run_id": "run",
            "operation_id": "prepare",
            "source_digest": provider.upload("source", source)["sha256"],
            "context_digest": provider.upload("context", context)["sha256"],
            "network_hosts": [],
        }
        with self.assertRaisesRegex(RuntimeError, "scoped claim"):
            provider.prepare(manifest)
        provider.current_run = ("run", 1, False)
        with self.assertRaisesRegex(RuntimeError, "offline authority"):
            provider.prepare({**manifest, "network_hosts": ["registry.example.org"]})
        worker.upload.assert_not_called()

        self.assertIs(provider.prepare(manifest), worker.prepare.return_value)
        self.assertEqual(
            worker.upload.call_args_list,
            [call("source", source), call("context", context)],
        )
        worker.prepare.assert_called_once_with(manifest)
        self.assertIs(provider.start("prepare"), worker.start.return_value)
        worker.start.assert_called_once_with("prepare")
        self.assertIs(provider.status("prepare"), worker.status.return_value)
        self.assertIs(
            provider.termination_receipt("prepare"),
            worker.termination_receipt.return_value,
        )
        self.assertNotIn("prepare", provider.manifests)

    def test_provider_delegates_verification_only_for_its_prepared_candidate(self):
        provider, worker = self.provider()
        provider.current_run = ("run", 1, True)
        candidate = rehearsal_build.candidate_files(1)
        source = pack(candidate)
        source_digest = provider.upload("source", source)["sha256"]
        setup_context = canonical({"mode": "setup"})
        setup = {
            "profile_id": PROJECT_PROFILES["setup"],
            "phase": "setup",
            "run_id": "run",
            "operation_id": "setup",
            "source_digest": source_digest,
            "context_digest": provider.upload("context", setup_context)["sha256"],
            "deadline": "deadline",
            "network_hosts": [],
        }
        context = canonical(
            {"mode": "verify", "verification": {"setup_operation_id": "setup"}}
        )
        verification = {
            **setup,
            "profile_id": PROJECT_PROFILES["verify"],
            "phase": "validation",
            "operation_id": "verify",
            "context_digest": provider.upload("context", context)["sha256"],
        }
        with self.assertRaisesRegex(
            RuntimeError, "requires setup for this exact rehearsal candidate"
        ):
            provider.prepare(verification)
        provider.prepare(setup)
        worker.reset_mock()
        base = pack(rehearsal_build.base_files())
        changed_mode = pack(
            {**candidate, "frame-reader.sh": (0o644, candidate["frame-reader.sh"][1])}
        )
        for changes in (
            {"phase": "setup"},
            {"profile_id": PROJECT_PROFILES["setup"]},
            {"run_id": "different-run"},
            {"source_digest": provider.upload("source", base)["sha256"]},
            {"source_digest": provider.upload("source", changed_mode)["sha256"]},
            {"network_hosts": ["registry.example.org"]},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(RuntimeError, "offline authority"),
            ):
                provider.prepare({**verification, **changes})
        with self.assertRaisesRegex(
            RuntimeError, "requires setup for this exact rehearsal candidate"
        ):
            provider.prepare({**verification, "deadline": "different-deadline"})
        worker.prepare.assert_not_called()
        worker.upload.assert_not_called()

        self.assertIs(provider.prepare(verification), worker.prepare.return_value)
        self.assertEqual(
            worker.upload.call_args_list,
            [call("source", source), call("context", context)],
        )
        worker.prepare.assert_called_once_with(verification)
        self.assertEqual(provider.setup_operations, {"setup": setup})
        self.assertIs(provider.start("verify"), worker.start.return_value)
        worker.start.assert_called_once_with("verify")

    def test_retained_builder_prompt_requires_the_actual_unchanged_candidate_instruction(
        self,
    ):
        config = {"roles": {"build": {}}}
        context = {
            "source": {
                "body": "Inspect the complete retained candidate and attest to. Keep every file byte and mode unchanged."
            }
        }
        for retained in (False, True):
            text, _, _ = prompt(
                "build", context, config, retained_replay=retained, project_setup={}
            )
            rehearsal_runner.require_retained_builder_prompt(text, retained)
            with self.assertRaisesRegex(RuntimeError, "build authorization"):
                rehearsal_runner.require_retained_builder_prompt(text, not retained)
