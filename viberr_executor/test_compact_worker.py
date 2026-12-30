import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import signal
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from .artifacts import pack
from .automatic_evidence import NATIVE_ARTIFACT, report_for
from .build_plan import parse_build_plan
from .client import Client, ExecutorUnavailable
from .compact_profiles import REQUIRED_BOUNDARY_CHECKS, RUNTIME, profiles
from .compact_worker import CompactHandler, CompactWorkerRuntime
from .contracts import Conflict, PhaseEvidenceRejected, Rejected, canonical, digest
from .private_review_qualification import (
    analysis_fixture_source,
    probe_source,
    triage_fixture_source,
)
from .private_review_task import (
    ANALYSIS_ISOLATION_CHECK,
    ANALYSIS_PROMPT,
    REVIEW_ISOLATION_CHECKS,
    REVIEW_PROMPT,
    TRIAGE_ISOLATION_CHECK,
    TRIAGE_PROMPT,
)
from .runtime import durable
from .slot_http import SlotServer
from .slots import SlotRuntime
from .test_automatic_evidence import NATIVE_CHECK, native_png, raw_plan
from .validation_profile import STDLIB_PROFILE_ID, ValidationProfile
from .worker import NATIVE_APP_UID, NATIVE_RENDER_UID
from .worker_resources import MIB
from viberr_runner.native_cli import NativeCLIAdapter
from viberr_runner.native_sessions import NativeSessionError
from viberr_runner.policy import ExecutionPolicy, default_execution_policy


class CompactWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        installed, validation = profiles("sha256:" + "a" * 64, "b" * 64)
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            self.runtime = CompactWorkerRuntime(
                self.root, installed, validation_profile=validation.data()
            )
        self.addCleanup(self.runtime.close)
        boundary = patch.object(
            self.runtime,
            "boundary",
            return_value={"runtime": RUNTIME, "fixture": "metadata-test-only"},
        )
        boundary.start()
        self.addCleanup(boundary.stop)
        self.profile = installed[0]
        self.source = pack({"candidate.txt": (0o644, b"source")})
        self.context = canonical({"adapter": "codex", "model": "fixture"})
        for kind, content in (("source", self.source), ("context", self.context)):
            self.runtime.upload(kind, content, digest(content))
        self.manifest = {
            "schema_version": 1,
            "run_id": str(uuid4()),
            "operation_id": str(uuid4()),
            "profile_id": self.profile.profile_id,
            "profile_digest": self.profile.digest,
            "source_digest": digest(self.source),
            "context_digest": digest(self.context),
            "phase": "agent",
            "limits": self.profile.data()["limits"],
            "deadline": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            "network_hosts": list(self.profile.network_hosts),
        }

    def report(self):
        value = {
            "schema_version": 1,
            "runtime": RUNTIME,
            "worker_boot": self.runtime.boot,
            "instance_id": self.runtime.instance,
            "image_digest": self.profile.image,
            "binding_digest": self.runtime.execution_identity()["binding_digest"],
            "passed": True,
            "checks": sorted(REQUIRED_BOUNDARY_CHECKS),
            "restart_receipt": "metadata-fixture",
            "receipts": ["metadata-fixture"],
            "resources": {
                "memory_max": str(self.profile.limits.memory_mb * MIB),
                "memory_swap_max": "0",
                "pids_max": str(self.profile.limits.pids),
            },
        }
        durable(self.root / "compact-qualification.json", canonical(value))
        return value

    def test_compact_identity_uses_one_actual_worker(self):
        prepared = self.runtime.prepare(self.manifest)
        self.assertEqual(prepared["execution_identity"]["runtime"], RUNTIME)
        self.assertEqual(
            prepared["execution_identity"]["instance_id"], self.runtime.instance
        )
        self.assertNotIn("workers", self.runtime.capabilities())

    def test_missing_qualification_cannot_accept_new_work(self):
        capabilities = self.runtime.capabilities()
        self.assertFalse(capabilities["qualified"])
        self.assertFalse(capabilities["accepting_work"])
        self.assertEqual(capabilities["factory_roles"], {})

    def test_capabilities_distinguish_idle_occupied_and_fenced_slot(self):
        self.report()
        capabilities = self.runtime.capabilities()
        self.assertTrue(capabilities["accepting_work"])
        self.assertIsNone(capabilities["active_operation_id"])
        self.assertFalse(capabilities["fenced"])

        operation_id = self.manifest["operation_id"]
        self.addCleanup(setattr, self.runtime, "active", self.runtime.active)
        self.addCleanup(setattr, self.runtime, "fenced", self.runtime.fenced)
        self.runtime.active = operation_id
        capabilities = self.runtime.capabilities()
        self.assertTrue(capabilities["qualified"])
        self.assertFalse(capabilities["accepting_work"])
        self.assertEqual(capabilities["active_operation_id"], operation_id)
        self.assertFalse(capabilities["fenced"])

        self.runtime.fenced = "Connection return is uncertain."
        capabilities = self.runtime.capabilities()
        self.assertTrue(capabilities["qualified"])
        self.assertFalse(capabilities["accepting_work"])
        self.assertEqual(capabilities["active_operation_id"], operation_id)
        self.assertTrue(capabilities["fenced"])

    def test_boot_change_invalidates_compact_qualification(self):
        self.report()
        self.assertTrue(self.runtime.capabilities()["qualified"])
        self.runtime.boot = str(uuid4())
        self.assertFalse(self.runtime.capabilities()["qualified"])

    def test_incomplete_boundary_checks_never_qualify(self):
        report = self.report()
        report["checks"].remove("production-network-denial")
        durable(self.root / "compact-qualification.json", canonical(report))
        self.assertFalse(self.runtime.capabilities()["qualified"])

    def test_stale_memory_proof_cannot_qualify_current_worker(self):
        report = self.report()
        report["resources"]["memory_max"] = str(3072 * MIB)
        durable(self.root / "compact-qualification.json", canonical(report))
        self.assertFalse(self.runtime.capabilities()["qualified"])

    def test_task_manifest_cannot_raise_worker_memory(self):
        self.manifest["limits"]["memory_mb"] += 1024
        with self.assertRaises(Rejected):
            self.runtime.prepare(self.manifest)

    def test_capabilities_publish_actual_validation_profile(self):
        capability = self.runtime.capabilities()
        self.assertEqual(capability["validation_profile"]["image"], self.profile.image)
        self.assertEqual(
            json.loads((self.root / "validation-profile.json").read_bytes()),
            capability["validation_profile"],
        )

    def test_stdlib_manifest_binds_the_installed_recipe_and_candidate_source(self):
        parent = ValidationProfile.parse(
            self.runtime.capabilities()["validation_profile"]
        )
        selected = parent.for_recipe(STDLIB_PROFILE_ID)
        (fixed,) = selected.executor_profiles()
        context = {
            "schema_version": 1,
            "kind": "validation",
            "tree_sha": "c" * 40,
            "source_digest": self.manifest["source_digest"],
            "validation_profile_digest": selected.digest,
        }
        manifest = {
            **self.manifest,
            "profile_id": fixed.profile_id,
            "profile_digest": fixed.digest,
            "phase": fixed.phase,
            "limits": fixed.data()["limits"],
            "network_hosts": [],
        }
        for changed in (
            {"validation_profile_digest": parent.digest},
            {"source_digest": "d" * 64},
            {"dependency_provenance": {}},
        ):
            with (
                self.subTest(changed=tuple(changed)),
                self.assertRaisesRegex(Rejected, "validation context differs"),
            ):
                content = canonical({**context, **changed})
                uploaded = self.runtime.upload("context", content, digest(content))
                self.runtime.prepare({**manifest, "context_digest": uploaded["sha256"]})
        content = canonical(context)
        uploaded = self.runtime.upload("context", content, digest(content))
        status = self.runtime.prepare(
            {**manifest, "context_digest": uploaded["sha256"]}
        )
        self.assertEqual(status["state"], "not-started")

    def test_connection_scope_cannot_move_to_a_new_boot(self):
        self.runtime.prepare(self.manifest)
        value = self.runtime.connection_binding(self.manifest["operation_id"])
        self.assertEqual(value["scope"]["source_digest"], digest(self.source))
        self.assertEqual(value["provider"], "codex")
        self.assertEqual(value["state"], "not-started")
        self.assertFalse(value["descendants_terminated"])
        self.runtime.boot = str(uuid4())
        with self.assertRaises(Conflict):
            self.runtime.connection_binding(self.manifest["operation_id"])

    def test_historical_connection_evidence_checks_the_sealed_original_operation(self):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        scope = self.runtime.connection_binding(operation)["scope"]
        self.runtime.boot = str(uuid4())
        with self.assertRaises(Conflict):
            self.runtime.connection_termination(operation)
        self.runtime.stop(operation)
        proof = self.runtime.connection_termination(operation)
        self.assertEqual(proof["scope"], scope)
        self.assertEqual(proof["current_boot"], self.runtime.boot)
        self.assertEqual(proof["receipt"], self.runtime.termination_receipt(operation))
        self.runtime.purge(operation, self.manifest["run_id"], ["source"])
        self.assertEqual(self.runtime.connection_termination(operation), proof)
        record = self.runtime.record(operation)
        record["receipt_digest"] = "f" * 64
        self.runtime.save(record)
        with self.assertRaises(Conflict):
            self.runtime.connection_termination(operation)

    def test_worker_restart_seals_original_prepared_connection_without_launch(self):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        scope = self.runtime.connection_binding(operation)["scope"]
        self.runtime.close()
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            restarted = CompactWorkerRuntime(
                self.root,
                list(self.runtime.profiles.values()),
                validation_profile=self.runtime.validation_profile,
            )
        self.addCleanup(restarted.close)
        result = restarted.status(operation)["result"]
        self.assertEqual(restarted.connection_termination(operation)["scope"], scope)
        self.assertTrue(result["canceled"])
        self.assertIsNone(result["started_at"])
        self.assertEqual(restarted.start(operation)["state"], "exited")
        self.assertIsNone(restarted.process)

    def test_worker_does_not_load_persistent_account_files(self):
        self.runtime.prepare(self.manifest)
        with self.assertRaisesRegex(Rejected, "mediation"):
            self.runtime.supply_secret(
                self.manifest["operation_id"], '{"provider":"codex"}'
            )

    def test_conflicting_duplicate_prepare_preserves_original_operation(self):
        original = self.runtime.prepare(self.manifest)
        altered = {**self.manifest, "run_id": str(uuid4())}
        with self.assertRaises(Conflict):
            self.runtime.prepare(altered)
        self.assertEqual(self.runtime.status(self.manifest["operation_id"]), original)

    def test_phase_lock_refuses_a_second_prepared_operation(self):
        self.runtime.prepare(self.manifest)
        self.runtime.active = str(uuid4())
        with self.assertRaisesRegex(Conflict, "phase"):
            self.runtime.start(self.manifest["operation_id"])
        self.runtime.active = ""

    def test_unknown_prepare_cleanup_fences_reuse(self):
        self.runtime.prepare(self.manifest)
        durable(
            self.runtime.path(self.manifest["operation_id"]) / "backend-secret",
            b"fixture",
        )
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(
                self.runtime, "capabilities", return_value={"qualified": True}
            ),
            patch.object(
                self.runtime,
                "prepare_phase",
                side_effect=RuntimeError("failed prepare"),
            ),
            patch.object(
                self.runtime, "reset", side_effect=RuntimeError("unknown cleanup")
            ),
        ):
            self.runtime.start(self.manifest["operation_id"])
            self.runtime.thread.join(timeout=2)
        self.assertIn("unknown", self.runtime.fenced)

    def test_browser_output_cannot_be_exported_for_an_agent_operation(self):
        self.runtime.prepare(self.manifest)
        with self.assertRaises(Conflict):
            self.runtime.browser_result(self.manifest["operation_id"])

    def visual_review_manifest(
        self, references, *, bound=None, role="reviewer-ux", prefix="factory-"
    ):
        profile = self.runtime.profiles[prefix + role]
        context = canonical({"factory_role": role, **references})
        self.runtime.upload("context", context, digest(context))
        manifest = {
            **self.manifest,
            "operation_id": str(uuid4()),
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "context_digest": digest(context),
        }
        if bound is not None:
            manifest["visual_inputs_digest"] = digest(canonical(bound))
        return manifest, profile

    def test_automatic_browser_evidence_requires_manifest_binding(self):
        browser = {
            "browser_capture": {
                "operation_id": str(uuid4()),
                "archive_digest": "a" * 64,
            }
        }
        for role in ("reviewer-ux", "reviewer-ui"):
            with self.subTest(role=role):
                manifest, _ = self.visual_review_manifest(
                    browser, role=role, prefix="automatic-"
                )
                with self.assertRaisesRegex(Rejected, "differ from the authorized"):
                    self.runtime.prepare(manifest)
                manifest, _ = self.visual_review_manifest(
                    browser, bound=browser, role=role, prefix="automatic-"
                )
                self.runtime.prepare(manifest)

    def test_visual_provenance_rejects_missing_different_and_unauthorized_references(
        self,
    ):
        browser = {
            "browser_capture": {
                "operation_id": str(uuid4()),
                "archive_digest": "a" * 64,
            }
        }
        native = {
            "native_capture": {
                "operation_id": str(uuid4()),
                "artifact_digest": "b" * 64,
            }
        }
        both = {**browser, **native}
        replaced = {
            "browser_capture": {
                **browser["browser_capture"],
                "archive_digest": "c" * 64,
            }
        }
        for supplied, bound, role, message in (
            ({}, browser, "reviewer-ux", "differ from the authorized"),
            (browser, both, "reviewer-ux", "differ from the authorized"),
            (both, native, "reviewer-ui", "differ from the authorized"),
            ({**replaced, **native}, both, "reviewer-ui", "differ from the authorized"),
            (native, None, "reviewer-ui", "requires authorized"),
            (browser, None, "reviewer-code", "Only registered visual reviewers"),
        ):
            with self.subTest(supplied=supplied, bound=bound, role=role):
                manifest, _ = self.visual_review_manifest(
                    supplied, bound=bound, role=role
                )
                with self.assertRaisesRegex(Rejected, message):
                    self.runtime.prepare(manifest)
                self.assertEqual(
                    self.runtime.record(manifest["operation_id"])["state"],
                    "not-started",
                )

    def test_visual_launch_mounts_exact_bound_inputs_and_allows_legacy_browser_only(
        self,
    ):
        record, content = self.native_operation()
        browser = {
            "browser_capture": {
                "operation_id": str(uuid4()),
                "archive_digest": "a" * 64,
            }
        }
        native = {
            "native_capture": {
                "operation_id": record["operation_id"],
                "artifact_digest": digest(content),
            }
        }
        both = {**browser, **native}

        def browser_mount(operation, profile, context):
            self.assertEqual(
                context["document"]["browser_capture"], browser["browser_capture"]
            )
            target = self.runtime.inputs / "browser"
            target.mkdir(mode=0o555)
            target.chmod(0o555)

        self.runtime.services = Mock()
        self.runtime.services.before_phase.side_effect = browser_mount
        for name, references, bound in (
            ("mixed", both, both),
            ("legacy", browser, None),
        ):
            with self.subTest(name=name):
                self.runtime.inputs = self.root / name
                self.runtime.inputs.mkdir()
                manifest, profile = self.visual_review_manifest(references, bound=bound)
                self.runtime.prepare(manifest)
                with patch.object(
                    self.runtime, "read_native_png", return_value=content
                ):
                    self.runtime.task_environment(manifest["operation_id"], profile, {})
                self.assertTrue((self.runtime.inputs / "browser").is_dir())
                self.assertEqual(
                    (self.runtime.inputs / "native" / "render.png").exists(),
                    name == "mixed",
                )

    def test_visual_launch_rechecks_context_and_refuses_a_missing_or_extra_mount(self):
        browser = {
            "browser_capture": {
                "operation_id": str(uuid4()),
                "archive_digest": "a" * 64,
            }
        }
        manifest, profile = self.visual_review_manifest(browser, bound=browser)
        self.runtime.prepare(manifest)
        operation = manifest["operation_id"]
        self.runtime.inputs = self.root / "dispatch-inputs"
        self.runtime.inputs.mkdir()
        with self.assertRaisesRegex(Rejected, "browser evidence mount is unavailable"):
            self.runtime.task_environment(operation, profile, {})
        self.runtime.services = Mock()
        with self.assertRaisesRegex(Rejected, "could not be mounted read-only"):
            self.runtime.task_environment(operation, profile, {})
        stale = self.runtime.inputs / "browser"
        stale.mkdir()
        with self.assertRaisesRegex(Rejected, "already exist"):
            self.runtime.task_environment(operation, profile, {})
        stale.rmdir()

        def mount_extra(*_args):
            for kind in ("browser", "native"):
                target = self.runtime.inputs / kind
                target.mkdir()
                target.chmod(0o555)

        self.runtime.services.before_phase.side_effect = mount_extra
        with self.assertRaisesRegex(Rejected, "lacks an authorized capture reference"):
            self.runtime.task_environment(operation, profile, {})
        artifact = self.runtime.artifacts / manifest["context_digest"]
        artifact.write_bytes(
            canonical({"factory_role": "reviewer-ux", "prompt": "different"})
        )
        self.runtime.services.before_phase.reset_mock()
        with self.assertRaisesRegex(Rejected, "context bytes differ"):
            self.runtime.task_environment(operation, profile, {})
        self.runtime.services.before_phase.assert_not_called()

    def native_operation(self):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        record = self.runtime.record(operation)
        content = native_png()
        evidence = {
            **NATIVE_CHECK["evidence"][0],
            "bytes": len(content),
            "sha256": digest(content),
            "width": 640,
            "height": 480,
            "repetitions": 2,
        }
        binding = {
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "baseline_digest": "c" * 64,
        }
        source_digest = record["manifest"]["source_digest"]
        plan = raw_plan()
        plan["checks"].append(NATIVE_CHECK)
        plan_digest = digest(canonical(plan))
        report = report_for(parse_build_plan(plan), source_digest, plan_digest)
        junit, native = plan["checks"]
        report["checks"] = [
            {
                **junit,
                "state": "passed",
                "exit_code": 0,
                "evidence": [
                    {
                        **junit["evidence"][0],
                        "bytes": 28,
                        "sha256": "1" * 64,
                        "tests": 1,
                        "skipped": 0,
                        "failures": 0,
                        "errors": 0,
                    }
                ],
            },
            {**native, "state": "passed", "exit_code": 0, "evidence": [evidence]},
        ]
        record["manifest"].update(
            profile_id="dynamic-build-validation", phase="validation"
        )
        record.update(
            native_build_binding=binding,
            build_plan_version=2,
            build_plan_digest=plan_digest,
            state="exited",
            descendants_terminated=True,
            result={
                "run_id": record["manifest"]["run_id"],
                "operation_id": operation,
                "execution_identity": record["execution_identity"],
                "exit_code": 0,
                "terminated": True,
                "timed_out": False,
                "canceled": False,
                "log_truncated": False,
                "automatic_checks": report,
                "native_render_binding": deepcopy(binding),
                "artifact": {
                    "source_digest": source_digest,
                    "result_digest": source_digest,
                },
            },
        )
        self.runtime.seal(record)
        return record, content

    def test_native_capture_requires_its_sealed_result_and_current_boot(self):
        record, content = self.native_operation()
        operation = record["operation_id"]
        with patch.object(self.runtime, "read_native_png", return_value=content):
            report, saved = self.runtime.native_capture(operation)
            self.assertEqual(saved, content)
            self.assertEqual(report["receipt_digest"], record["receipt_digest"])
            self.assertEqual(
                report["result_digest"], digest(canonical(record["result"]))
            )
            self.assertEqual(
                report["commit_sha"], record["native_build_binding"]["commit_sha"]
            )
            for key in ("commit_sha", "tree_sha"):
                tampered = deepcopy(record)
                tampered["native_build_binding"][key] = "f" * 40
                self.runtime.save(tampered)
                with self.assertRaisesRegex(Conflict, "successful sealed validation"):
                    self.runtime.native_capture(operation)
            tampered = deepcopy(record)
            tampered["result"]["automatic_checks"]["checks"][-1]["evidence"][0][
                "sha256"
            ] = ("f" * 64)
            self.runtime.save(tampered)
            with self.assertRaisesRegex(Conflict, "successful sealed validation"):
                self.runtime.native_capture(operation)
            self.runtime.save(record)
            self.runtime.boot = str(uuid4())
            with self.assertRaisesRegex(Conflict, "this worker boot"):
                self.runtime.native_capture(operation)

    def test_native_capture_can_only_mount_for_its_exact_run_source_and_digest(self):
        record, content = self.native_operation()
        self.runtime.inputs = self.root / "review-inputs"
        self.runtime.inputs.mkdir()
        reference = {
            "operation_id": record["operation_id"],
            "artifact_digest": digest(content),
        }
        review = {
            **record,
            "manifest": {**record["manifest"], "operation_id": str(uuid4())},
        }
        with patch.object(self.runtime, "read_native_png", return_value=content):
            for key, value in (("source_digest", "f" * 64), ("run_id", str(uuid4()))):
                different = {**review, "manifest": {**review["manifest"], key: value}}
                with self.assertRaisesRegex(Rejected, "source or run"):
                    self.runtime.native_review_inputs(different, reference)
            with self.assertRaisesRegex(Rejected, "source or run"):
                self.runtime.native_review_inputs(
                    review, {**reference, "artifact_digest": "f" * 64}
                )
            self.assertFalse((self.runtime.inputs / "native").exists())
            self.runtime.native_review_inputs(review, reference)
        root = self.runtime.inputs / "native"
        self.assertEqual((root / "render.png").read_bytes(), content)
        self.assertEqual((root / "render.png").stat().st_mode & 0o777, 0o444)
        self.assertEqual(
            json.loads((root / "render.json").read_bytes())["operation_id"],
            record["operation_id"],
        )

    def test_native_capture_file_is_removed_with_source_retention(self):
        record, content = self.native_operation()
        operation = record["operation_id"]
        path = self.runtime.path(operation) / NATIVE_ARTIFACT
        durable(path, content)
        self.runtime.purge(operation, record["manifest"]["run_id"], ["source"])
        self.assertFalse(path.exists())

    def test_factory_context_cannot_change_registered_role(self):
        profile = self.runtime.profiles["factory-intake"]
        context = canonical({"factory_role": "build"})
        self.runtime.upload("context", context, digest(context))
        altered = {
            **self.manifest,
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "context_digest": digest(context),
        }
        with self.assertRaisesRegex(Rejected, "role"):
            self.runtime.prepare(altered)

    def test_automatic_model_requires_the_selected_provider_isolation_proof(self):
        profile = self.runtime.profiles["automatic-intake"]
        context = canonical({"adapter": "claude", "factory_role": "intake"})
        self.runtime.upload("context", context, digest(context))
        manifest = {
            **self.manifest,
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "context_digest": digest(context),
        }
        self.runtime.prepare(manifest)
        roles = {
            "intake": {
                "qualification": {
                    "checks": {
                        "project_model_filesystem_v1": True,
                        "project_model_codex_v1": True,
                    }
                }
            }
        }
        with patch(
            "viberr_executor.compact_role_qualification.qualified_roles",
            return_value=roles,
        ):
            with self.assertRaisesRegex(
                Rejected, "data-only Automatic model isolation"
            ):
                self.runtime.start(manifest["operation_id"])
        self.assertEqual(
            self.runtime.status(manifest["operation_id"])["state"], "not-started"
        )

    def factory_manifest(self, context):
        profile = self.runtime.profiles["factory-intake"]
        content = canonical(context)
        self.runtime.upload("context", content, digest(content))
        return {
            **self.manifest,
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "context_digest": digest(content),
        }

    def test_factory_role_cannot_be_omitted_from_a_normal_context(self):
        with self.assertRaisesRegex(Rejected, "role"):
            self.runtime.prepare(self.factory_manifest({"adapter": "codex"}))

    def test_duplicate_factory_prepare_replays_the_original_binding(self):
        manifest = self.factory_manifest({"factory_role": "intake"})
        original = self.runtime.prepare(manifest)
        self.assertEqual(self.runtime.prepare(manifest), original)

    def test_factory_artifact_path_is_validated_before_access(self):
        manifest = self.factory_manifest({"factory_role": "intake"})
        manifest["context_digest"] = "../../private-token"
        with self.assertRaises(Rejected):
            self.runtime.prepare(manifest)

    def private_review_manifest(self, source, context, role="reviewer-code"):
        profile = self.runtime.profiles["factory-" + role]
        document = canonical(context)
        self.runtime.upload("source", source, digest(source))
        self.runtime.upload("context", document, digest(document))
        return {
            **self.manifest,
            "operation_id": str(uuid4()),
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "source_digest": digest(source),
            "context_digest": digest(document),
        }

    def test_private_review_rejects_tampered_context_and_noncanonical_source(self):
        source = probe_source()
        context = {
            "factory_role": "reviewer-code",
            "prompt": REVIEW_PROMPT,
            "private_review": True,
        }
        for archive, document, role in (
            (source, {**context, "prompt": "Changed instructions"}, "reviewer-code"),
            (
                source,
                {"factory_role": "reviewer-code", "prompt": REVIEW_PROMPT},
                "reviewer-code",
            ),
            (source, {**context, "factory_role": "build"}, "build"),
            (source + bytes(512), context, "reviewer-code"),
            (pack({"review.json": (0o755, b"{}")}), context, "reviewer-code"),
        ):
            with self.subTest(role=role, prompt=document["prompt"], size=len(archive)):
                manifest = self.private_review_manifest(archive, document, role)
                with self.assertRaisesRegex(Rejected, "Private review"):
                    self.runtime.prepare(manifest)
                self.assertEqual(
                    self.runtime.status(manifest["operation_id"])["state"],
                    "not-started",
                )

    def test_private_review_start_requires_current_role_probe(self):
        manifest = self.private_review_manifest(
            probe_source(),
            {
                "factory_role": "reviewer-code",
                "prompt": REVIEW_PROMPT,
                "private_review": True,
            },
        )
        self.runtime.prepare(manifest)
        self.report()
        with self.assertRaisesRegex(Rejected, "Qualify private review isolation"):
            self.runtime.start(manifest["operation_id"])

    def test_factory_review_source_does_not_select_private_review_mode(self):
        manifest = self.private_review_manifest(
            probe_source(),
            {"factory_role": "reviewer-code", "prompt": "Review the coding changes."},
        )
        self.assertEqual(self.runtime.prepare(manifest)["state"], "not-started")

    def test_analysis_uses_the_adapter_marker_and_requires_qualified_reviewer(self):
        context = NativeCLIAdapter(None, "codex").context(
            {"credential_id": 1, "model": "fixture"},
            ANALYSIS_PROMPT,
            "login",
            factory_role="reviewer-code",
        )
        self.assertIs(context["private_analysis"], True)
        manifest = self.private_review_manifest(analysis_fixture_source(), context)
        self.assertEqual(self.runtime.prepare(manifest)["state"], "not-started")
        self.report()
        with self.assertRaisesRegex(Rejected, "Qualify private analysis isolation"):
            self.runtime.start(manifest["operation_id"])

    def test_old_isolation_evidence_starts_review_but_cannot_start_analysis(self):
        review = self.private_review_manifest(
            probe_source(),
            {
                "factory_role": "reviewer-code",
                "prompt": REVIEW_PROMPT,
                "private_review": True,
            },
        )
        analysis = self.private_review_manifest(
            analysis_fixture_source(),
            {
                "factory_role": "reviewer-code",
                "prompt": ANALYSIS_PROMPT,
                "private_analysis": True,
            },
        )
        self.runtime.prepare(review)
        self.runtime.prepare(analysis)
        self.report()
        checks = dict.fromkeys(REVIEW_ISOLATION_CHECKS, True)
        roles = {"reviewer-code": {"qualification": {"checks": checks}}}
        with (
            patch(
                "viberr_executor.compact_role_qualification.qualified_roles",
                return_value=roles,
            ),
            patch.object(SlotRuntime, "start") as start,
        ):
            self.runtime.start(review["operation_id"])
            with self.assertRaisesRegex(Rejected, "Qualify private analysis isolation"):
                self.runtime.start(analysis["operation_id"])
            start.assert_called_once_with(review["operation_id"])
            checks[ANALYSIS_ISOLATION_CHECK] = True
            self.runtime.start(analysis["operation_id"])
            self.assertEqual(start.call_count, 2)
            start.assert_called_with(analysis["operation_id"])

    def test_analysis_rejects_a_mismatched_role_prompt_or_archive(self):
        source = analysis_fixture_source()
        context = {
            "factory_role": "reviewer-code",
            "prompt": ANALYSIS_PROMPT,
            "private_analysis": True,
        }
        for archive, document, role in (
            (source, {**context, "prompt": REVIEW_PROMPT}, "reviewer-code"),
            (source, {**context, "private_analysis": False}, "reviewer-code"),
            (source, {**context, "private_review": True}, "reviewer-code"),
            (source, {**context, "browser_capture": {}}, "reviewer-code"),
            (source, {**context, "factory_role": "build"}, "build"),
            (probe_source(), context, "reviewer-code"),
            (source + bytes(512), context, "reviewer-code"),
            (pack({"analysis.json": (0o755, b"{}")}), context, "reviewer-code"),
        ):
            with self.subTest(role=role, size=len(archive), keys=document.keys()):
                manifest = self.private_review_manifest(archive, document, role)
                with self.assertRaisesRegex(Rejected, "Private"):
                    self.runtime.prepare(manifest)
                self.assertEqual(
                    self.runtime.status(manifest["operation_id"])["state"],
                    "not-started",
                )

    def test_triage_rejects_unqualified_provider_role_or_source(self):
        context = NativeCLIAdapter(None, "codex").context(
            {"credential_id": 1, "model": "fixture"},
            TRIAGE_PROMPT,
            "login",
            factory_role="reviewer-code",
        )
        self.assertIs(context["private_triage"], True)
        source = triage_fixture_source()
        invalid = (
            (source, {**context, "adapter": "geminicli"}, "reviewer-code"),
            (source, {**context, "prompt": REVIEW_PROMPT}, "reviewer-code"),
            (source, {**context, "private_triage": False}, "reviewer-code"),
            (source, {**context, "private_review": True}, "reviewer-code"),
            (source, {**context, "factory_role": "build"}, "build"),
            (probe_source(), context, "reviewer-code"),
            (source + bytes(512), context, "reviewer-code"),
            (pack({"triage.json": (0o755, b"{}")}), context, "reviewer-code"),
        )
        for archive, document, role in invalid:
            with self.subTest(size=len(archive), role=role, context=document):
                manifest = self.private_review_manifest(archive, document, role)
                with self.assertRaisesRegex(Rejected, "Private"):
                    self.runtime.prepare(manifest)

    def test_triage_start_requires_current_tool_free_qualification(self):
        manifest = self.private_review_manifest(
            triage_fixture_source(),
            {
                "adapter": "codex",
                "factory_role": "reviewer-code",
                "prompt": TRIAGE_PROMPT,
                "private_triage": True,
            },
        )
        self.runtime.prepare(manifest)
        self.report()
        checks = dict.fromkeys(
            REVIEW_ISOLATION_CHECKS | {ANALYSIS_ISOLATION_CHECK}, True
        )
        roles = {"reviewer-code": {"qualification": {"checks": checks}}}
        with (
            patch(
                "viberr_executor.compact_role_qualification.qualified_roles",
                return_value=roles,
            ),
            patch.object(SlotRuntime, "start") as start,
        ):
            with self.assertRaisesRegex(Rejected, "Qualify private triage isolation"):
                self.runtime.start(manifest["operation_id"])
            start.assert_not_called()
            checks[TRIAGE_ISOLATION_CHECK] = True
            self.runtime.start(manifest["operation_id"])
            start.assert_called_once_with(manifest["operation_id"])

    def test_browser_result_rejects_a_nonzero_phase_even_with_output(self):
        self.runtime.prepare(self.manifest)
        record = self.runtime.record(self.manifest["operation_id"])
        record["manifest"]["profile_id"] = "browser-ui"
        record.update(
            state="exited",
            descendants_terminated=True,
            result={
                "exit_code": 1,
                "terminated": True,
                "timed_out": False,
                "canceled": False,
            },
        )
        self.runtime.save(record)
        with self.assertRaisesRegex(Conflict, "successful"):
            self.runtime.browser_result(self.manifest["operation_id"])

    def test_prepared_cancel_returns_credentials_after_revocation(self):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        self.runtime.connections = Mock()
        result = self.runtime.stop(operation)
        self.assertTrue(result["result"]["canceled"])
        self.runtime.connections.revoke.assert_called_once_with(operation)
        self.runtime.connections.finish.assert_called_once_with(
            operation, self.runtime.home, self.runtime.record(operation)
        )

    def test_unknown_revocation_still_stops_and_fences(self):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        self.runtime.connections = Mock()
        self.runtime.connections.revoke.side_effect = OSError("offline")
        result = self.runtime.stop(operation)
        self.assertTrue(result["descendants_terminated"])
        self.assertTrue(self.runtime.fenced)

    def test_browser_evidence_rejection_does_not_skip_database_cleanup(self):
        self.assert_cleanup_after_phase_error(
            PhaseEvidenceRejected("missing capture"), True
        )

    def test_unknown_service_stop_still_resets_database_but_keeps_fence(self):
        self.assert_cleanup_after_phase_error(RuntimeError("unknown app stop"), False)

    def assert_cleanup_after_phase_error(self, error, terminated):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        record = self.runtime.record(operation)
        record["database_url"] = "postgresql://task:private-password@localhost/task"
        self.runtime.save(record)
        exported = self.runtime.path(operation) / "source.tar"
        exported.write_bytes(b"candidate export")
        self.runtime.database = Mock()
        self.runtime.cancel.set()
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(self.runtime, "end_phase", side_effect=error),
            patch.object(self.runtime, "reset") as reset,
        ):
            self.runtime.run(operation, self.profile, {}, b"")
        self.runtime.database.reset.assert_called_once_with(operation)
        reset.assert_called_once_with()
        result = self.runtime.record(operation)["result"]
        self.assertEqual(result["terminated"], terminated)
        self.assertTrue(result["export_error"])
        self.assertEqual(bool(self.runtime.fenced), not terminated)
        if terminated:
            self.assertFalse(exported.exists())

    def test_pause_stops_task_uids_before_suspending_egress(self):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        record = self.runtime.record(operation)
        record["state"] = "running"
        self.runtime.save(record)
        self.runtime.active = operation
        self.runtime.process = SimpleNamespace(pid=123)
        self.runtime.connections = Mock()
        with (
            patch("os.killpg"),
            patch("viberr_executor.slot_processes.signal_tasks") as tasks,
        ):
            self.runtime.pause(operation)
        tasks.assert_called_once_with(
            signal.SIGSTOP, (1000, 10003, NATIVE_RENDER_UID, NATIVE_APP_UID)
        )
        self.runtime.connections.suspend.assert_called_once_with(operation)
        self.runtime.process = None
        self.runtime.active = ""


class CompactClientTests(unittest.TestCase):
    def test_private_registered_worker_origin_is_allowed(self):
        with (
            patch.dict("os.environ", {"VIBERR_RUNTIME_PROTOCOL": RUNTIME}),
            patch(
                "socket.getaddrinfo", return_value=[(2, 1, 6, "", ("172.20.0.4", 8791))]
            ),
        ):
            client = Client("http://worker:8791", "a" * 48)
        self.assertEqual(client.expected_runtime, RUNTIME)

    def test_an_arbitrary_private_executor_is_not_registered(self):
        with patch.dict("os.environ", {"VIBERR_RUNTIME_PROTOCOL": RUNTIME}):
            with self.assertRaises(Rejected):
                Client("http://another-service:8791", "a" * 48)

    def test_https_does_not_authorize_an_unregistered_compact_origin(self):
        with patch.dict("os.environ", {"VIBERR_RUNTIME_PROTOCOL": RUNTIME}):
            with self.assertRaisesRegex(Rejected, "registered"):
                Client("https://arbitrary.example", "a" * 48)

    def test_public_resolution_of_registered_worker_is_rejected(self):
        with (
            patch.dict("os.environ", {"VIBERR_RUNTIME_PROTOCOL": RUNTIME}),
            patch(
                "socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 8791))]
            ),
        ):
            with self.assertRaises(Rejected):
                Client("http://worker:8791", "a" * 48)

    def test_mixed_boundary_cannot_be_used_for_a_new_prepare(self):
        with patch.dict("os.environ", {"VIBERR_RUNTIME_PROTOCOL": RUNTIME}):
            client = Client("http://127.0.0.1:8791", "a" * 48)
        with patch.object(
            client,
            "request",
            return_value={"execution_identity": {"runtime": "integrated-runner-v1"}},
        ):
            with self.assertRaises(ExecutorUnavailable):
                client.prepare({})

    def test_browser_transport_rejects_tampered_bytes(self):
        client = Client("http://127.0.0.1:8791", "a" * 48)
        response = {
            "content": base64.b64encode(b"png archive").decode(),
            "bytes": 11,
            "sha256": "a" * 64,
        }
        with patch.object(client, "request", return_value=response):
            with self.assertRaises(ExecutorUnavailable):
                client.browser_result(str(uuid4()))


class CompactHTTPTests(unittest.TestCase):
    setUp = CompactWorkerTests.setUp

    def test_authenticated_direct_prepare_and_replay_use_the_real_handler(self):
        with SlotServer(("127.0.0.1", 0), CompactHandler) as server:
            server.runtime, server.token = self.runtime, "a" * 48
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.dict("os.environ", {"VIBERR_RUNTIME_PROTOCOL": RUNTIME}):
                    client = Client(
                        f"http://127.0.0.1:{server.server_port}", server.token
                    )
                observed = client.prepare(self.manifest)
                self.assertEqual(client.prepare(self.manifest), observed)
                self.assertEqual(client.status(self.manifest["operation_id"]), observed)
                self.assertEqual(client.capabilities()["runtime"], RUNTIME)
            finally:
                server.shutdown()
                thread.join(timeout=5)


class CompactAdapterTests(unittest.TestCase):
    def setUp(self):
        installed, _ = profiles("sha256:" + "a" * 64, "b" * 64)
        self.profile = installed[0]
        self.identity = {
            "runtime": RUNTIME,
            "protocol_version": 2,
            "instance_id": str(uuid4()),
            "worker_boot": str(uuid4()),
            "binding_digest": "b" * 64,
        }
        self.capabilities = {
            **self.identity,
            "schema_version": 1,
            "qualification_version": 1,
            "qualified": True,
            "profiles": [
                {**self.profile.data(), "profile_digest": self.profile.digest}
            ],
        }

    def test_actual_compact_profiles_pass_validation_diagnostics(self):
        from viberr_runner.native_validation import validation_diagnostics

        installed, validation = profiles(self.profile.image, "b" * 64)
        capabilities = {
            **self.capabilities,
            "schema_version": 1,
            "protocol_version": 2,
            "qualification_version": 1,
            "accepting_work": True,
            "profiles": [
                {**profile.data(), "profile_digest": profile.digest}
                for profile in installed
            ],
        }
        result = validation_diagnostics(
            default_execution_policy(), profile=validation, capabilities=capabilities
        )
        self.assertTrue(result["ready"], result)
        capabilities["qualification_version"] = 0
        result = validation_diagnostics(
            default_execution_policy(), profile=validation, capabilities=capabilities
        )
        self.assertFalse(result["ready"])

    def test_actual_native_adapter_prepares_a_compact_codex_session(self):
        capabilities = self.capabilities
        identity = self.identity
        uploads = {}

        class RecordedClient:
            def capabilities(self):
                return deepcopy(capabilities)

            def request(self, path):
                return {"available": True, "login_digest": "d" * 64}

            def upload(self, kind, content):
                uploads[kind] = content
                return {"sha256": digest(content)}

            def prepare(self, manifest):
                return {"execution_identity": identity}

            def supply_secret(self, operation_id, secret):
                self.secret = secret

        adapter = NativeCLIAdapter(RecordedClient(), "codex")
        session = adapter.prepare(
            run_id=str(uuid4()),
            operation_id=str(uuid4()),
            source=pack({"answer.py": (0o644, b"answer=1\n")}),
            prompt="Inspect the candidate.",
            model="fixture-model",
            policy=default_execution_policy(),
            deadline=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            credential={
                "credential": {
                    "provider": "codex",
                    "kind": "login",
                    "id": 1,
                    "version": 1,
                }
            },
        )
        self.assertEqual(session.execution_identity, identity)
        self.assertEqual(session.manifest["profile_digest"], self.profile.digest)
        self.assertEqual(json.loads(uploads["context"])["adapter"], "codex")

    def test_truthy_qualification_text_cannot_authorize_native_dispatch(self):
        client = SimpleNamespace(
            capabilities=lambda: {**self.capabilities, "qualified": "false"}
        )
        with self.assertRaisesRegex(NativeSessionError, "Qualify"):
            NativeCLIAdapter(client, "codex").selected_profile(
                ExecutionPolicy(), "login"
            )

    def test_incorrect_registered_profile_digest_cannot_authorize_dispatch(self):
        value = deepcopy(self.capabilities)
        value["profiles"][0]["profile_digest"] = "c" * 64
        client = SimpleNamespace(capabilities=lambda: value)
        with self.assertRaisesRegex(NativeSessionError, "digest"):
            NativeCLIAdapter(client, "codex").selected_profile(
                ExecutionPolicy(), "login"
            )
