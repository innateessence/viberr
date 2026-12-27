from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from .artifacts import pack, snapshot
from .contracts import Conflict, Profile, Rejected, canonical, digest
from .local_services import browser_profile
from .runtime import durable
from .slot_qualification import check_restart
from .slots import SlotRuntime
from .validation_profile import STDLIB_PROFILE_ID, ValidationProfile
from .worker_resources import worker_limits


class SlotManifestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.profile = Profile(
            "fixed",
            1,
            "sha256:" + "a" * 64,
            "validation",
            ("/trusted/check",),
            worker_limits(),
        )
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            self.runtime = SlotRuntime(Path(self.temporary.name), [self.profile])
        self.addCleanup(self.runtime.close)
        binding = patch(
            "viberr_executor.slot_safety.binding",
            return_value={"fixture": "metadata-only"},
        )
        binding.start()
        self.addCleanup(binding.stop)
        source = pack({"test.txt": (0o644, b"candidate")})
        context = b"context"
        for kind, value in [("source", source), ("context", context)]:
            self.runtime.upload(kind, value, digest(value))
        self.manifest = {
            "schema_version": 1,
            "run_id": str(uuid4()),
            "operation_id": str(uuid4()),
            "profile_id": self.profile.profile_id,
            "profile_digest": self.profile.digest,
            "source_digest": digest(source),
            "context_digest": digest(context),
            "phase": "validation",
            "limits": self.profile.limits.__dict__,
            "network_hosts": [],
            "deadline": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        }

    def test_lower_requested_memory_is_rejected_instead_of_falsely_reported(self):
        self.manifest["limits"] = replace(self.profile.limits, memory_mb=3072).__dict__
        with self.assertRaisesRegex(Rejected, "fixed slot"):
            self.runtime.prepare(self.manifest)

    def test_operation_identity_cannot_be_rebound(self):
        self.runtime.prepare(self.manifest)
        self.manifest["run_id"] = str(uuid4())
        with self.assertRaises(Conflict):
            self.runtime.prepare(self.manifest)

    def test_repeated_prepare_returns_the_same_saved_operation(self):
        first = self.runtime.prepare(self.manifest)
        self.assertEqual(self.runtime.prepare(self.manifest), first)

    def test_repeated_upload_is_available_when_artifact_storage_is_full(self):
        with patch("viberr_executor.slots.MAX_ARTIFACT_STORAGE", 0):
            repeated = self.runtime.upload("context", b"context", digest(b"context"))
        self.assertEqual(repeated["sha256"], self.manifest["context_digest"])

    def test_validation_rejects_backend_credentials(self):
        self.runtime.prepare(self.manifest)
        with self.assertRaisesRegex(Rejected, "agent operation"):
            self.runtime.supply_secret(
                self.manifest["operation_id"], "private-model-key"
            )

    def test_validation_profiles_prepare_their_source_and_dependencies(self):
        root = Path(self.temporary.name)
        baseline = root / "baseline-requirements.txt"
        baseline.write_text("six==1.16.0\n")
        requirements = b"six==1.17.0\n"
        source = pack({"requirements.txt": (0o644, requirements)})
        self.runtime.upload("source", source, digest(source))
        parent = ValidationProfile(
            self.profile.image, self.profile.image, digest(baseline.read_bytes())
        )
        browser = browser_profile(parent.image, self.profile.limits)
        runner = parent.executor_profiles()[parent.check_ids.index("runner")]
        (stdlib,) = parent.for_recipe(STDLIB_PROFILE_ID).executor_profiles()
        artifact = {"sha256": "b" * 64, "requirements_digest": digest(requirements)}
        self.runtime.database = Mock()
        self.runtime.database.prepare.return_value = "postgresql://fixture/database"
        for profile, dependency in (
            (browser, artifact),
            (runner, artifact),
            (stdlib, None),
        ):
            with self.subTest(profile=profile.profile_id):
                self.runtime.profiles[profile.profile_id] = profile
                self.runtime.work = root / (profile.profile_id + "-work")
                self.runtime.inputs = root / (profile.profile_id + "-input")
                self.runtime.scratch = root / (profile.profile_id + "-scratch")
                self.runtime.work.mkdir()
                self.runtime.inputs.mkdir()
                operation = str(uuid4())
                self.runtime.prepare(
                    {
                        **self.manifest,
                        "operation_id": operation,
                        "profile_id": profile.profile_id,
                        "profile_digest": profile.digest,
                        "source_digest": digest(source),
                    }
                )
                with (
                    patch.object(self.runtime, "reset"),
                    patch("viberr_executor.slots.os.chown"),
                    patch("viberr_executor.slots.BASELINE_REQUIREMENTS", baseline),
                    patch.object(
                        self.runtime.dependency_artifacts,
                        "install",
                        return_value=artifact,
                    ) as install,
                ):
                    environment, _ = self.runtime.prepare_phase(
                        operation, profile, self.runtime.record(operation)
                    )
                if dependency is not None:
                    install.assert_called_once_with(
                        self.manifest["run_id"], digest(requirements)
                    )
                else:
                    install.assert_not_called()
                self.assertEqual("DATABASE_URL" in environment, profile == browser)
                disposable = self.runtime.scratch / "validation" / "source"
                self.assertEqual(snapshot(self.runtime.work), source)
                if profile == browser:
                    self.assertFalse(disposable.exists())
                else:
                    self.assertEqual(snapshot(disposable), source)
                self.assertEqual(
                    self.runtime.record(operation)["dependency_artifact"], dependency
                )

    def test_start_requires_current_boot_qualification(self):
        self.runtime.prepare(self.manifest)
        with patch.object(
            self.runtime, "capabilities", return_value={"qualified": False}
        ):
            with self.assertRaisesRegex(Rejected, "Qualify"):
                self.runtime.start(self.manifest["operation_id"])
        self.assertEqual(
            self.runtime.status(self.manifest["operation_id"])["state"], "not-started"
        )

    def test_prepared_work_cannot_be_started_under_a_new_worker_boot(self):
        self.runtime.prepare(self.manifest)
        self.runtime.boot = str(uuid4())
        with self.assertRaisesRegex(Conflict, "earlier worker boot"):
            self.runtime.start(self.manifest["operation_id"])
        self.assertIsNone(self.runtime.process)

    def test_active_or_prepared_data_cannot_be_removed_by_retention(self):
        self.runtime.prepare(self.manifest)
        with self.assertRaises(Conflict):
            self.runtime.purge(
                self.manifest["operation_id"], self.manifest["run_id"], ["source"]
            )

    def test_stop_of_prepared_work_never_launches_a_process(self):
        self.runtime.prepare(self.manifest)
        status = self.runtime.stop(self.manifest["operation_id"])
        self.assertEqual(status["state"], "exited")
        self.assertTrue(status["descendants_terminated"])
        self.assertIsNone(self.runtime.process)

    def test_stopped_prepared_work_has_a_complete_native_termination_receipt(self):
        prepared = self.runtime.prepare(self.manifest)
        receipt = self.runtime.stop(self.manifest["operation_id"])["result"]
        self.assertEqual(receipt["run_id"], self.manifest["run_id"])
        self.assertEqual(receipt["operation_id"], self.manifest["operation_id"])
        self.assertEqual(receipt["execution_identity"], prepared["execution_identity"])
        self.assertTrue(receipt["canceled"])
        self.assertTrue(receipt["terminated"])

    def test_worker_restart_preserves_the_original_operation_identity_in_its_failure(
        self,
    ):
        prepared = self.runtime.prepare(self.manifest)
        record = self.runtime.record(self.manifest["operation_id"])
        record["state"] = "running"
        self.runtime.save(record)
        self.runtime.close()
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            restarted = SlotRuntime(Path(self.temporary.name), [self.profile])
        self.addCleanup(restarted.close)
        receipt = restarted.status(self.manifest["operation_id"])["result"]
        self.assertEqual(receipt["execution_identity"], prepared["execution_identity"])
        self.assertTrue(receipt["export_error"])
        self.assertIsNone(receipt["exit_code"])
        self.assertEqual(receipt["reconciled_boot"], restarted.boot)

    def test_later_boot_does_not_reuse_an_already_reconciled_restart(self):
        self.runtime.prepare(self.manifest)
        record = self.runtime.record(self.manifest["operation_id"])
        record["state"] = "running"
        self.runtime.save(record)
        self.runtime.close()
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            restarted = SlotRuntime(Path(self.temporary.name), [self.profile])
            receipt = restarted.status(self.manifest["operation_id"])
            restarted.close()
            later = SlotRuntime(Path(self.temporary.name), [self.profile])
        self.addCleanup(later.close)
        self.assertEqual(later.status(self.manifest["operation_id"]), receipt)
        self.assertNotEqual(receipt["result"]["reconciled_boot"], later.boot)

    def test_restart_witness_cannot_qualify_a_different_memory_ceiling(self):
        operation = self.manifest["operation_id"]
        self.runtime.prepare(self.manifest)
        record = self.runtime.record(operation)
        record["state"] = "running"
        self.runtime.save(record)
        durable(
            self.runtime.directory / "restart-witness.json",
            canonical(
                {
                    "operation_id": operation,
                    "worker_boot": self.runtime.boot,
                    "instance_id": self.runtime.instance,
                }
            ),
        )
        self.runtime.close()
        memory_mb = 8192 if self.profile.limits.memory_mb == 32768 else 32768
        upgraded = replace(
            self.profile, limits=replace(self.profile.limits, memory_mb=memory_mb)
        )
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            restarted = SlotRuntime(self.runtime.directory, [upgraded])
        self.addCleanup(restarted.close)
        with self.assertRaisesRegex(Rejected, "different worker resource ceilings"):
            check_restart(restarted)

    def test_task_cannot_select_a_command_in_its_manifest(self):
        self.manifest["argv"] = ["untrusted"]
        with self.assertRaisesRegex(Rejected, "commands and mounts"):
            self.runtime.prepare(self.manifest)
