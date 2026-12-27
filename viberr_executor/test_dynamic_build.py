from copy import deepcopy
from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from viberr_runner.dynamic_build import DynamicBuild

from .artifacts import pack
from .build_cache import BuildCache, cache_key
from .build_plan import Package
from .compact_profiles import profiles
from .compact_worker import CompactHandler, CompactWorkerRuntime
from .client import Client, ExecutorRejected
from .contracts import digest
from .dynamic_build import SETUP_ARGV, SETUP_PROFILE_ID, VALIDATION_ARGV, BuildWaiting
from .server import Server
from .slot_child import descriptor_limit
from .slots import SlotRuntime


def package(name, content):
    return Package(
        name,
        "1.0.0",
        f"https://repo.maven.apache.org/maven2/demo/{name}.jar",
        digest(content),
        len(content),
        "file",
        f"lib/{name}.jar",
        0,
    )


class BuildProfileLimitTests(unittest.TestCase):
    def test_only_the_exact_offline_recipe_uses_the_larger_descriptor_limit(self):
        self.assertEqual(descriptor_limit(VALIDATION_ARGV), 512)
        self.assertEqual(descriptor_limit(SETUP_ARGV), 128)
        self.assertEqual(descriptor_limit((*VALIDATION_ARGV, "another-argument")), 128)
        self.assertEqual(descriptor_limit(("/usr/bin/false",)), 128)


class BuildCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = BuildCache(self.root / "cache")
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.cancel = threading.Event()

    def stage(self, packages, *, protected=()):
        missing = {cache_key(value): value for value in packages}
        self.cache.stage(
            self.downloads, missing, set(missing) | set(protected), self.cancel
        )

    def populate(self, name, content):
        value = package(name, content)
        (self.downloads / value.sha256).write_bytes(content)
        return value

    def seed(self, packages, *, download=False):
        directory = self.root / str(uuid4())
        directory.mkdir()
        missing, seeded = self.cache.seed(
            directory, packages, self.cancel, download=download
        )
        return directory, missing, seeded

    def test_verified_cache_is_private_and_each_seed_is_a_fresh_file(self):
        value = self.populate("artifact", b"fixture")
        self.stage([value])
        self.cache.publish(str(uuid4()))
        first, _, _ = self.seed([value])
        second, missing, seeded = self.seed([value])
        self.assertEqual(missing, {})
        self.assertEqual(seeded, {value.sha256})
        cached = next(self.cache.directory.glob(f"*/{cache_key(value)}"))
        self.assertEqual(stat.S_IMODE(self.cache.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(cached.stat().st_mode), 0o444)
        self.assertEqual(
            len(
                {
                    (first / value.sha256).stat().st_ino,
                    (second / value.sha256).stat().st_ino,
                    cached.stat().st_ino,
                }
            ),
            3,
        )
        (first / value.sha256).unlink()
        self.assertEqual((second / value.sha256).read_bytes(), b"fixture")

    def test_corrupt_and_linked_cache_entries_are_not_warm_hits(self):
        value = self.populate("artifact", b"fixture")
        for kind in ("same-size corruption", "symlink", "hardlink"):
            with self.subTest(kind=kind):
                self.stage([value])
                self.cache.publish(str(uuid4()))
                cached = next(self.cache.directory.glob(f"*/{cache_key(value)}"))
                if kind == "same-size corruption":
                    cached.chmod(0o644)
                    cached.write_bytes(b"badblob")
                    cached.chmod(0o444)
                else:
                    cached.unlink()
                    if kind == "symlink":
                        cached.symlink_to(self.downloads / value.sha256)
                    else:
                        os.link(self.downloads / value.sha256, cached)
                with self.assertRaisesRegex(BuildWaiting, "missing or corrupt"):
                    self.seed([value])
                self.assertFalse(cached.exists())

    def test_bad_blob_discards_other_staged_downloads(self):
        valid = self.populate("valid", b"valid")
        invalid = self.populate("invalid", b"expect")
        (self.downloads / invalid.sha256).write_bytes(b"actual")
        with self.assertRaisesRegex(BuildWaiting, "size and digest"):
            self.stage([valid, invalid])
        self.assertEqual(list(self.cache.directory.iterdir()), [])

    def test_capacity_reclaims_old_blobs_and_never_evicts_current_inputs(self):
        old = self.populate("old", b"old")
        keep = self.populate("keep", b"keep")
        new = self.populate("new", b"new")
        for value in (old, keep):
            self.stage([value])
            self.cache.publish(str(uuid4()))
        with patch("viberr_executor.build_cache.MAX_CACHE_FILES", 2):
            self.stage([new], protected={cache_key(keep)})
            self.cache.publish(str(uuid4()))
            with self.assertRaisesRegex(BuildWaiting, "cache limit"):
                self.stage([old], protected={cache_key(keep), cache_key(new)})
        self.seed([keep, new])
        _, missing, _ = self.seed([old], download=True)
        self.assertEqual(set(missing), {cache_key(old)})

    def test_stop_disk_failure_and_restart_remove_pending_downloads(self):
        value = self.populate("artifact", b"fixture")
        self.cancel.set()
        with self.assertRaisesRegex(BuildWaiting, "stopped or expired"):
            self.stage([value])
        self.assertFalse(self.cache.pending.exists())
        self.cancel.clear()
        with (
            patch(
                "viberr_executor.build_cache.verified_copy",
                side_effect=OSError(errno.ENOSPC, "full"),
            ),
            self.assertRaisesRegex(BuildWaiting, "could not store"),
        ):
            self.stage([value])
        self.assertFalse(self.cache.pending.exists())
        self.stage([value])
        BuildCache(self.cache.directory)
        self.assertEqual(list(self.cache.directory.iterdir()), [])


class DynamicBuildContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.installed, _ = profiles("sha256:" + "a" * 64, "b" * 64)
        self.runtime = self.open_runtime()
        self.addCleanup(lambda: self.runtime.close())
        self.server = server = Server(("127.0.0.1", 0), CompactHandler)
        server.runtime, server.token = self.runtime, "fixture-control-token-" + "1" * 40
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = Client(f"http://127.0.0.1:{server.server_port}", server.token)
        self.build = DynamicBuild(client)
        self.run_id = str(uuid4())
        self.source = pack({"fixture.lock": (0o644, b"pinned")})
        self.plan = {
            "schema_version": 1,
            "locks": [{"path": "fixture.lock", "sha256": digest(b"pinned")}],
            "packages": [vars(package("artifact", b"fixture"))],
            "checks": [{"cwd": ".", "argv": ["./check"]}],
        }
        self.deadline = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()

    def open_runtime(self):
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            runtime = CompactWorkerRuntime(self.root, self.installed)
        self.enterContext(
            patch.object(runtime, "boundary", return_value={"fixture": "dynamic-build"})
        )
        get_capabilities = runtime.capabilities
        self.enterContext(
            patch.object(
                runtime,
                "capabilities",
                side_effect=lambda: {**get_capabilities(), "qualified": True},
            )
        )
        return runtime

    def reboot(self):
        self.runtime.close()
        self.server.runtime = self.runtime = self.open_runtime()

    def setup(self, source=None, plan=None):
        operation_id = str(uuid4())
        self.build.prepare_setup(
            self.run_id,
            source or self.source,
            plan or self.plan,
            operation_id=operation_id,
            deadline=self.deadline,
        )
        return operation_id

    def validation(self, setup_operation_id, *, source=None, plan=None, run_id=None):
        return self.build.prepare_validation(
            run_id or self.run_id,
            source or self.source,
            plan or self.plan,
            setup_operation_id=setup_operation_id,
            operation_id=str(uuid4()),
            deadline=self.deadline,
        )

    def setup_result(self, operation_id):
        record = self.runtime.record(operation_id)
        return {
            "operation_id": operation_id,
            "run_id": record["manifest"]["run_id"],
            "execution_identity": record["execution_identity"],
            "exit_code": 0,
            "terminated": True,
            "timed_out": False,
            "canceled": False,
            "dynamic_build": {
                "plan_digest": record["build_plan_digest"],
                "downloaded_bytes": len(b"fixture"),
            },
        }

    def seal_setup(self, operation_id, result=None):
        record = self.runtime.record(operation_id)
        record.update(
            state="exited",
            descendants_terminated=True,
            result=result if result is not None else self.setup_result(operation_id),
        )
        self.runtime.seal(record)

    def stage_generation(self):
        value = Package(**self.plan["packages"][0])
        downloads = self.root / "downloads"
        downloads.mkdir(exist_ok=True)
        (downloads / value.sha256).write_bytes(b"fixture")
        key = cache_key(value)
        self.runtime.build_cache.stage(
            downloads, {key: value}, {key}, threading.Event()
        )
        return value

    def test_setup_checks_locks_and_exposes_only_derived_hosts(self):
        source = pack({"fixture.lock": (0o644, b"changed")})
        with self.assertRaises(ExecutorRejected) as error:
            self.setup(source=source)
        self.assertEqual(error.exception.http_status, 400)
        bad = deepcopy(self.plan)
        bad["packages"][0]["url"] = "https://example.org/artifact"
        with self.assertRaisesRegex(ValueError, "outside the approved"):
            self.setup(plan=bad)
        operation_id = self.setup()
        self.assertEqual(
            self.runtime.connection_binding(operation_id)["build_setup"]["hosts"],
            ["repo.maven.apache.org"],
        )

    def test_missing_runner_mediation_is_a_recoverable_build_wait(self):
        setup = self.runtime.profiles[SETUP_PROFILE_ID]
        with self.assertRaisesRegex(BuildWaiting, "mediation is unavailable"):
            self.runtime.network(setup)

    def test_offline_validation_binds_successful_setup_run_source_plan_and_boot(self):
        setup_operation_id = self.setup()
        with self.assertRaises(ExecutorRejected) as error:
            self.validation(setup_operation_id)
        self.assertEqual(error.exception.http_status, 409)
        self.seal_setup(setup_operation_id)
        self.assertEqual(self.validation(setup_operation_id)["state"], "not-started")
        changed = deepcopy(self.plan)
        changed["checks"][0]["argv"] = ["./different-check"]
        other = pack({"fixture.lock": (0o644, b"pinned"), "main": (0o644, b"changed")})
        for change in ({"plan": changed}, {"source": other}, {"run_id": str(uuid4())}):
            with (
                self.subTest(changed=tuple(change)),
                self.assertRaises(ExecutorRejected) as error,
            ):
                self.validation(setup_operation_id, **change)
            self.assertEqual(error.exception.http_status, 409)
        self.runtime.boot = str(uuid4())
        with self.assertRaises(ExecutorRejected) as error:
            self.validation(setup_operation_id)
        self.assertEqual(error.exception.http_status, 409)

    def test_late_stop_discards_a_complete_pending_cache_generation(self):
        operation_id = self.setup()
        record = self.runtime.record(operation_id)
        cache = self.runtime.build_cache
        cache.pending.mkdir(mode=0o700)
        (cache.pending / "complete").write_bytes(b"verified fixture")
        result = {
            "exit_code": 0,
            "terminated": True,
            "timed_out": False,
            "canceled": True,
            "dynamic_build": {"plan_digest": record["build_plan_digest"]},
        }
        self.runtime.finalize_phase(operation_id, record, result)
        self.assertNotIn("dynamic_build", result)
        self.assertEqual(list(cache.directory.iterdir()), [])

    def test_reboot_discards_a_generation_published_before_setup_receipt_was_sealed(
        self,
    ):
        operation_id = self.setup()
        record = self.runtime.record(operation_id)
        record["state"] = "running"
        self.runtime.save(record)
        value = self.stage_generation()
        self.runtime.build_cache.publish(operation_id)
        generation = self.runtime.build_cache.directory / operation_id
        self.assertTrue((generation / cache_key(value)).is_file())
        self.reboot()
        self.assertTrue(
            self.build.client.status(operation_id)["result"]["worker_restart"]
        )
        self.assertFalse(generation.exists())

    def test_prior_boot_keeps_generations_from_successful_and_compacted_setups(self):
        complete = self.setup()
        compacted = self.setup()
        for operation_id in (complete, compacted):
            record = self.runtime.record(operation_id)
            self.stage_generation()
            result = self.setup_result(operation_id)
            self.runtime.finalize_phase(operation_id, record, result)
            self.seal_setup(operation_id, result)
        self.build.client.purge(compacted, run_id=self.run_id)
        self.reboot()
        for operation_id in (complete, compacted):
            self.assertTrue(
                (self.runtime.build_cache.directory / operation_id).is_dir()
            )
            with self.assertRaises(ExecutorRejected) as error:
                self.validation(operation_id)
            self.assertEqual(error.exception.http_status, 409)
        marker = self.build.client.status(compacted)["result"]["dynamic_build"]
        self.assertEqual(set(marker), {"plan_digest"})

    def test_cache_publish_enospc_cannot_seed_validation_or_survive_retention(self):
        operation_id = self.setup()
        record = self.runtime.record(operation_id)
        self.stage_generation()
        result = self.setup_result(operation_id)
        with patch.object(
            self.runtime.build_cache,
            "publish",
            side_effect=OSError(errno.ENOSPC, "full"),
        ):
            self.runtime.finalize_phase(operation_id, record, result)
        self.seal_setup(operation_id, result)
        observed = self.build.client.status(operation_id)["result"]
        self.assertIn("could not publish", observed["wait_reason"])
        self.assertNotIn("dynamic_build", observed)
        self.assertEqual(list(self.runtime.build_cache.directory.iterdir()), [])
        with self.assertRaises(ExecutorRejected) as error:
            self.validation(operation_id)
        self.assertEqual(error.exception.http_status, 409)
        self.build.client.purge(operation_id, run_id=self.run_id)
        self.stage_generation()
        self.runtime.build_cache.publish(operation_id)
        self.reboot()
        self.assertFalse((self.runtime.build_cache.directory / operation_id).exists())

    def test_terminal_receipt_write_failure_fences_the_original_slot(self):
        operation_id = self.setup()
        record = self.runtime.record(operation_id)
        record["state"] = "launching"
        self.runtime.save(record)
        self.runtime.active = operation_id
        with (
            patch("viberr_executor.slots.terminate_children"),
            patch.object(
                self.runtime,
                "prepare_phase",
                side_effect=BuildWaiting("test preparation"),
            ),
            patch.object(self.runtime, "reset"),
            patch.object(
                self.runtime, "seal", side_effect=OSError(errno.ENOSPC, "full")
            ),
            self.assertRaises(OSError),
        ):
            self.runtime.run(operation_id, self.runtime.profiles[SETUP_PROFILE_ID])
        self.assertEqual(self.runtime.active, operation_id)
        self.assertIn("receipt could not be sealed", self.runtime.fenced)
        self.assertEqual(self.build.client.status(operation_id)["state"], "running")
