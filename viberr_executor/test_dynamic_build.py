from copy import deepcopy
from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from viberr_runner.automatic import AutomaticEnvironmentError
from viberr_runner.automatic_setup import resolution_observation
from viberr_runner.dynamic_build import DynamicBuild

from .artifacts import extract, pack, snapshot
from .automatic_evidence import inspect_output, report_for
from .build_cache import BuildCache, cache_key
from .build_downloads import SETUP_WAIT_REASONS, DownloadExit
from .build_plan import Package, parse_build_plan
from .build_task import project_environment
from .compact_profiles import profiles
from .compact_worker import CompactHandler, CompactWorkerRuntime
from .client import Client, ExecutorRejected
from .contracts import Rejected, canonical, digest
from .dynamic_build import (
    BUILD_WAITING_EXPORT_ERROR,
    PREPARATION_MAVEN_MISSING,
    SETUP_ARGV,
    SETUP_PROFILE_ID,
    VALIDATION_ARGV,
    VALIDATION_PROFILE_ID,
    BuildWaiting,
    context_document,
)
from .retention import compact_result
from .tool_resolution_jvm import MavenArtifact
from .server import Server
from .slot_child import descriptor_limit
from .slots import SlotRuntime
from .test_build_outputs import (
    SELECTION,
    malformed_utf8_package,
    package as output_package,
)
from .tool_resolution import (
    TOOL_RESOLUTION_PROFILE_ID,
    catalog_digest,
    package_pin,
    reviewed_tool_pins,
    tool_resolution_context,
)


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

    def test_project_path_uses_only_approved_runtime_origins_and_absolute_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            tools = base / "tools"
            for root in ("web", "watch", "colon:root", "unsafe"):
                (tools / "roots" / root / "node/bin").mkdir(parents=True)
            packages = parse_build_plan(
                {
                    "schema_version": 2,
                    "locks": [{"path": "lock", "sha256": "a" * 64}],
                    "packages": [
                        *reviewed_tool_pins("node", "22.14.0", "web"),
                        *reviewed_tool_pins("node", "22.14.0", "watch"),
                        *reviewed_tool_pins("node", "22.14.0", "colon:root"),
                        {
                            **reviewed_tool_pins("node", "22.14.0", "unsafe")[0],
                            "url": "https://registry.npmjs.org/node/-/node-22.14.0.tgz",
                        },
                    ],
                    "checks": [
                        {
                            "cwd": ".",
                            "argv": ["${TOOLS}/node/bin/node", "--test"],
                            "evidence": [{"kind": "junit", "path": "scratch/test.xml"}],
                        }
                    ],
                }
            ).packages
            for root in ("web", "watch", "colon:root", "unsafe"):
                env = project_environment(
                    base / "source", tools, base / "scratch", root, packages
                )
                expected = (
                    [str(tools / "roots" / root / "node/bin")]
                    if root in {"web", "watch"}
                    else []
                )
                self.assertEqual(
                    env["PATH"].split(os.pathsep),
                    [*expected, "/usr/local/bin", "/usr/bin", "/bin"],
                )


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

    def test_sealed_maven_rounds_publish_verified_blobs_and_survive_source_expiry(self):
        worker = object.__new__(CompactWorkerRuntime)
        worker.build_cache = self.cache
        worker.operations = self.root / "operations"
        worker.instance = str(uuid4())
        worker.boot = str(uuid4())
        run_id = str(uuid4())
        identity = {"instance_id": worker.instance, "worker_boot": worker.boot}
        published = []
        for round_number in range(2):
            operation_id = str(uuid4())
            content = f"verified Maven round {round_number}".encode()
            artifact = self.populate(f"artifact-{round_number}", content)
            worker.path(operation_id).mkdir(parents=True)
            self.stage([artifact])
            record = {
                "operation_id": operation_id,
                "state": "exited",
                "descendants_terminated": True,
                "worker_boot": worker.boot,
                "execution_identity": identity,
                "maven_acquisition": True,
                "tool_catalog_digest": catalog_digest(),
                "manifest": {
                    "operation_id": operation_id,
                    "run_id": run_id,
                    "phase": "setup",
                    "profile_id": TOOL_RESOLUTION_PROFILE_ID,
                    "deadline": (
                        datetime.now(timezone.utc) + timedelta(minutes=1)
                    ).isoformat(),
                },
            }
            result = {
                "operation_id": operation_id,
                "run_id": run_id,
                "execution_identity": identity,
                "exit_code": 0,
                "terminated": True,
                "canceled": False,
                "timed_out": False,
                "maven_resolution": {
                    "catalog_digest": catalog_digest(),
                    "packages": [artifact.name],
                },
            }
            worker.finalize_phase(operation_id, record, result)
            self.assertTrue(
                (self.cache.directory / operation_id / cache_key(artifact)).is_file()
            )
            record["result"] = result
            worker.seal(record)
            record["resources_removed"] = ["source"]
            record["verified_termination_digest"] = record["receipt_digest"]
            compact_result(record)
            worker.save(record)
            self.assertEqual(
                worker.record(operation_id)["result"]["maven_resolution"],
                {"catalog_digest": catalog_digest()},
            )
            published.append(artifact)
        self.cache.prune_unsealed(worker.successful_build_setup)
        directory, missing, seeded = self.seed(published)
        self.assertEqual(missing, {})
        self.assertEqual(seeded, {artifact.sha256 for artifact in published})
        self.assertTrue(
            all((directory / artifact.sha256).is_file() for artifact in published)
        )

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

    def test_next_maven_round_protects_the_preceding_plan_when_cache_is_full(self):
        previous = self.populate("required-before-new-maven-round", b"active package")
        unrelated = self.populate("unrelated", b"other generation")
        for artifact in (previous, unrelated):
            self.stage([artifact])
            self.cache.publish(str(uuid4()))
        worker = object.__new__(CompactWorkerRuntime)
        worker.build_cache = self.cache
        worker.cancel = self.cancel
        worker.build_keys = set()
        worker.build_missing = {}
        worker.scratch = self.root / "scratch"
        staged = worker.scratch / "verified-packages"
        staged.mkdir(parents=True)
        current = MavenArtifact("central", "fixture/library/1.0/library-1.0.pom")
        content = b"<project/>"
        artifact = Package(
            current.name,
            current.version,
            current.url,
            digest(content),
            len(content),
            "file",
            current.target(),
            0,
        )
        (staged / artifact.sha256).write_bytes(content)
        (staged / "resolved-pins.json").write_bytes(canonical([package_pin(artifact)]))
        round = {
            "operation_id": str(uuid4()),
            "receipt_digest": "6" * 64,
            "remaining": 100,
            "requests": [{"root": ".", "origin": current.origin, "path": current.path}],
        }
        binding = "7" * 64
        document = tool_resolution_context(
            [{"name": "gradle", "version": "8.14.3"}],
            binding,
            proposal={"policy_digest": "1" * 64, "proposal_digest": "2" * 64},
            maven_round=round,
        )
        existing_plan = {
            "schema_version": 2,
            "packages": [package_pin(previous)],
            "locks": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/fixture/bin/tool", "--test"],
                    "evidence": [{"kind": "junit", "path": "scratch/fixture.xml"}],
                }
            ],
        }
        result = {"exit_code": 0}
        with (
            patch.object(
                worker, "context", side_effect=(document, {"plan": existing_plan})
            ),
            patch.object(
                worker,
                "record",
                return_value={"receipt_digest": round["receipt_digest"]},
            ),
            patch("viberr_executor.build_cache.MAX_CACHE_FILES", 2),
        ):
            worker.complete_tool_resolution(
                {
                    "execution_identity": {"binding_digest": binding},
                    "manifest": {
                        "deadline": (
                            datetime.now(timezone.utc) + timedelta(minutes=1)
                        ).isoformat()
                    },
                },
                result,
            )
        self.assertIn("maven_resolution", result)
        self.cache.publish(str(uuid4()))
        self.seed([previous, artifact], download=False)
        _, missing, _ = self.seed([unrelated], download=True)
        self.assertEqual(set(missing), {cache_key(unrelated)})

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
            "packages": [
                {
                    key: value
                    for key, value in vars(package("artifact", b"fixture")).items()
                    if key != "sha512"
                }
            ],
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

    def tool_resolution_job(self):
        client = self.build.client
        capability = client.capabilities()
        profile = self.runtime.profiles[TOOL_RESOLUTION_PROFILE_ID]
        requests = [{"name": "node", "version": "22.14.0"}]
        context = tool_resolution_context(
            requests, capability["binding_digest"], junit_tools=["node/bin/node"]
        )
        operation_id = str(uuid4())
        client.upload("source", self.source)
        client.upload("context", canonical(context))
        manifest = {
            "schema_version": 1,
            "run_id": self.run_id,
            "operation_id": operation_id,
            "profile_id": profile.profile_id,
            "phase": "setup",
            "profile_digest": profile.digest,
            "source_digest": digest(self.source),
            "context_digest": digest(canonical(context)),
            "network_hosts": list(profile.network_hosts),
            "limits": profile.data()["limits"],
            "deadline": self.deadline,
        }
        return profile, manifest, context

    def test_maven_acquisition_rejects_expired_prior_setup_before_using_transfer_data(
        self,
    ):
        original = str(uuid4())
        preparation_id = str(uuid4())
        request = [
            {
                "root": ".",
                "origin": "central",
                "path": "fixture/library/1.0/library-1.0.pom",
            }
        ]
        policy = {"policy_digest": "1" * 64, "proposal_digest": "2" * 64}
        manifest = {
            "run_id": str(uuid4()),
            "source_digest": "4" * 64,
            "deadline": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
        }
        preparation = {
            "state": "exited",
            "descendants_terminated": True,
            "execution_identity": self.runtime.execution_identity(),
            "worker_boot": self.runtime.boot,
            "manifest": manifest,
            "result": {
                "exit_code": 21,
                "terminated": True,
                "canceled": False,
                "timed_out": False,
                "log_truncated": False,
                "ended_at": datetime.now(timezone.utc).timestamp(),
                "export_error": BUILD_WAITING_EXPORT_ERROR,
                "wait_reason": PREPARATION_MAVEN_MISSING,
                "environment_preparation": {
                    "state": "waiting",
                    "reason": PREPARATION_MAVEN_MISSING,
                    "binding": policy,
                    "maven_requests": request,
                },
            },
        }
        preparation["receipt_digest"] = self.runtime.receipt_digest(preparation)
        round = {
            "operation_id": preparation_id,
            "receipt_digest": preparation["receipt_digest"],
            "remaining": 100,
            "requests": request,
        }
        document = {"maven_round": round, "proposal": policy}
        compacted = {
            "resources_removed": ["source"],
            "result": {"tool_resolution": {"catalog_digest": "3" * 64}},
        }
        fresh = {"result": {"tool_resolution": {"downloaded_bytes": 0}}}
        context = {
            "environment_preparation": {"resolution_operation_id": original},
            "plan": {"packages": []},
            "setup_operation_id": str(uuid4()),
        }
        cases = (
            ([compacted], "original verified tool resolution"),
            ([fresh, compacted], "extra package setup is no longer available"),
        )
        for receipts, reason in cases:
            with (
                self.subTest(reason=reason),
                patch.object(self.runtime, "record", return_value=preparation),
                patch.object(self.runtime, "context", return_value=context),
                patch.object(
                    self.runtime, "successful_build_setup", side_effect=receipts
                ),
                self.assertRaisesRegex(Rejected, reason),
            ):
                self.runtime.require_maven_round(
                    document, {**manifest, "operation_id": str(uuid4())}
                )

    def test_tool_resolution_preparation_binds_exact_source_context_and_hosts(self):
        client = self.build.client
        capability = client.capabilities()
        profile, manifest, context = self.tool_resolution_job()
        operation_id = manifest["operation_id"]
        self.assertEqual(client.prepare(manifest)["state"], "not-started")
        binding = self.runtime.connection_binding(operation_id)
        self.assertEqual(
            binding["build_setup"],
            {"profile_id": profile.profile_id, "hosts": ["nodejs.org"]},
        )
        self.assertEqual(binding["scope"]["source_digest"], digest(self.source))
        self.assertEqual(binding["scope"]["context_digest"], digest(canonical(context)))
        self.assertEqual(binding["provider"], "")
        self.assertIsNone(binding["credential_id"])
        with self.assertRaises(ExecutorRejected):
            client.prepare({**manifest, "source_digest": "c" * 64})
        stale = canonical({**context, "worker_binding": "c" * 64})
        client.upload("context", stale)
        with self.assertRaises(ExecutorRejected):
            client.prepare(
                {
                    **manifest,
                    "operation_id": str(uuid4()),
                    "context_digest": digest(stale),
                }
            )
        self.reboot()
        result = client.start(operation_id)
        self.assertEqual(result["state"], "exited")
        self.assertEqual(result["worker_boot"], capability["worker_boot"])
        self.assertNotEqual(result["worker_boot"], self.runtime.boot)
        self.assertTrue(result["result"]["canceled"])
        self.assertFalse(self.runtime.active)
        with self.assertRaisesRegex(Rejected, "does not belong to this worker boot"):
            self.runtime.connection_binding(operation_id)

    def test_tool_resolution_receipt_classifies_bounded_workspace_exhaustion(self):
        profile, manifest, context = self.tool_resolution_job()
        client = self.build.client
        operation_id = manifest["operation_id"]
        prepared = client.prepare(manifest)
        self.runtime.work = self.root / "work"
        self.runtime.scratch = self.root / "scratch"
        extract(self.source, self.runtime.work)
        self.runtime.scratch.mkdir()
        with (
            tempfile.TemporaryFile() as stdout,
            patch("viberr_executor.slots.subprocess.Popen") as launch,
            patch("viberr_executor.slots.terminate_children"),
            patch.object(self.runtime, "reset"),
        ):
            launch.return_value = Mock(stdout=stdout)
            launch.return_value.wait.return_value = int(DownloadExit.WORKSPACE)
            self.runtime.run(operation_id, profile, environment={})

        observed = client.status(operation_id)
        result = observed["result"]
        self.assertEqual(observed["state"], "exited")
        self.assertEqual(result["export_error"], BUILD_WAITING_EXPORT_ERROR)
        self.assertNotIn("artifact", result)
        self.assertNotIn("tool_resolution", result)
        entry = {
            "manifest": manifest,
            "execution_identity": prepared["execution_identity"],
        }
        with self.assertRaises(AutomaticEnvironmentError) as waiting:
            resolution_observation(
                observed, entry, context["requests"], context["junit_tools"]
            )
        self.assertEqual(
            str(waiting.exception), SETUP_WAIT_REASONS[DownloadExit.WORKSPACE]
        )

    def test_preparation_requires_the_exact_sealed_resolution_and_offline_profile(self):
        client = self.build.client
        _, resolution, original = self.tool_resolution_job()
        proposal = {"policy_digest": "c" * 64, "proposal_digest": "d" * 64}
        original["proposal"] = proposal
        resolution["context_digest"] = digest(canonical(original))
        client.upload("context", canonical(original))
        client.prepare(resolution)
        profile = self.runtime.profiles[VALIDATION_PROFILE_ID]
        packages = reviewed_tool_pins("node", "22.14.0", ".")
        plan = {
            "schema_version": 2,
            "locks": [],
            "packages": packages,
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/node/bin/node", "--test"],
                    "evidence": [{"kind": "junit", "path": "scratch/test.xml"}],
                },
            ],
        }
        resolved_id = resolution["operation_id"]
        binding = {
            **proposal,
            "request_digest": digest(canonical(original["requests"])),
            "resolution_operation_id": resolved_id,
            "resolution_receipt_digest": "e" * 64,
        }
        preparation = context_document(
            plan,
            original["worker_binding"],
            resolved_id,
            environment_preparation=binding,
        )
        manifest = {
            **resolution,
            "operation_id": str(uuid4()),
            "phase": "validation",
            "network_hosts": [],
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "context_digest": digest(canonical(preparation)),
        }
        client.upload("context", canonical(preparation))
        with self.assertRaises(ExecutorRejected) as pending:
            client.prepare(manifest)
        self.assertEqual(pending.exception.http_status, 409)
        record = self.runtime.record(resolved_id)
        record.update(
            state="exited",
            receipt_digest="e" * 64,
            result={
                "tool_resolution": {
                    "schema_version": 1,
                    "requests": original["requests"],
                    "packages": packages,
                    "downloaded_bytes": 0,
                    "catalog_digest": catalog_digest(),
                    "junit_tools": original["junit_tools"],
                }
            },
        )
        with patch.object(self.runtime, "successful_build_setup", return_value=record):
            for change in (
                {"proposal_digest": "f" * 64},
                {"resolution_receipt_digest": "f" * 64},
            ):
                copy = deepcopy(preparation)
                copy["environment_preparation"].update(change)
                checksum = digest(canonical(copy))
                client.upload("context", canonical(copy))
                with self.subTest(change=change), self.assertRaises(ExecutorRejected):
                    client.prepare({**manifest, "context_digest": checksum})
            self.assertEqual(client.prepare(manifest)["state"], "not-started")
        operation = manifest["operation_id"]
        record = self.runtime.record(operation)
        for failure in ("canceled", "timed_out"):
            result = {
                "canceled": False,
                "timed_out": False,
                "terminated": True,
                "environment_preparation": {"state": "prepared"},
                "artifact": {},
            }
            result[failure] = True
            self.runtime.finalize_phase(operation, record, result)
            self.assertNotIn("environment_preparation", result)
            self.assertNotIn("artifact", result)

    def test_scoped_candidate_dependency_locks_cannot_extend_an_approved_runtime(self):
        client = self.build.client
        worker_binding = client.capabilities()["binding_digest"]
        tools = [
            *reviewed_tool_pins("node", "22.14.0", "."),
            *reviewed_tool_pins("corretto", "11.0.28.6.1", "."),
        ]
        dependency = {**self.plan["packages"][0], "target": "node/bin/extra"}
        lock = canonical({"schema_version": 1, "artifacts": [dependency]})
        source = pack({"candidate.lock.json": (0o644, lock)})
        client.upload("source", source)
        plan = {
            "schema_version": 2,
            "locks": [{"path": "candidate.lock.json", "sha256": digest(lock)}],
            "packages": [*tools, dependency],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/jdk/bin/java", "-version"],
                    "evidence": [{"kind": "junit", "path": "scratch/test.xml"}],
                }
            ],
        }
        native_binding = {
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "baseline_digest": "c" * 64,
        }
        for profile_id in (SETUP_PROFILE_ID, VALIDATION_PROFILE_ID):
            profile = self.runtime.profiles[profile_id]
            context = context_document(
                plan,
                worker_binding,
                str(uuid4()) if profile.phase == "validation" else None,
                native_binding=native_binding,
                scoped_tool_count=len(tools),
            )
            content = canonical(context)
            client.upload("context", content)
            manifest = {
                "schema_version": 1,
                "run_id": self.run_id,
                "operation_id": str(uuid4()),
                "profile_id": profile_id,
                "phase": profile.phase,
                "profile_digest": profile.digest,
                "source_digest": digest(source),
                "context_digest": digest(content),
                "network_hosts": list(profile.network_hosts),
                "limits": profile.data()["limits"],
                "deadline": self.deadline,
            }
            with (
                self.subTest(profile=profile_id),
                self.assertRaisesRegex(Rejected, "overlap verified tool targets"),
            ):
                self.runtime.prepare(manifest)

    def test_pinned_preparation_requires_the_original_successful_setup_and_tool_prefix(
        self,
    ):
        client = self.build.client
        _, setup, _ = self.tool_resolution_job()
        setup_profile = self.runtime.profiles[SETUP_PROFILE_ID]
        validation_profile = self.runtime.profiles[VALIDATION_PROFILE_ID]
        identity = client.capabilities()
        plan = {
            **self.plan,
            "schema_version": 2,
            "packages": reviewed_tool_pins("node", "22.14.0", "."),
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/node/bin/node", "--test"],
                    "evidence": [{"kind": "junit", "path": "scratch/tests.xml"}],
                },
            ],
        }
        native = {
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "baseline_digest": "c" * 64,
        }
        acquisition = context_document(
            plan, identity["binding_digest"], native_binding=native, scoped_tool_count=1
        )
        setup.update(
            profile_id=setup_profile.profile_id,
            profile_digest=setup_profile.digest,
            network_hosts=list(setup_profile.network_hosts),
            context_digest=client.upload("context", canonical(acquisition))["sha256"],
        )
        client.prepare(setup)
        setup_record = self.runtime.record(setup["operation_id"])
        preparation = {
            **setup,
            "operation_id": str(uuid4()),
            "profile_id": validation_profile.profile_id,
            "profile_digest": validation_profile.digest,
            "phase": "validation",
            "network_hosts": [],
        }

        def prepare(checksum, native_binding=native):
            context = context_document(
                plan,
                identity["binding_digest"],
                setup["operation_id"],
                native_binding=native_binding,
                environment_preparation={
                    "policy_digest": "d" * 64,
                    "proposal_digest": "e" * 64,
                    "package_setup_receipt_digest": checksum,
                },
            )
            return client.prepare(
                {
                    **preparation,
                    "context_digest": client.upload("context", canonical(context))[
                        "sha256"
                    ],
                }
            )

        with self.assertRaises(ExecutorRejected):
            prepare("1" * 64)
        setup_record.update(
            state="exited",
            descendants_terminated=True,
            result={
                "operation_id": setup["operation_id"],
                "run_id": setup["run_id"],
                "execution_identity": setup_record["execution_identity"],
                "terminated": True,
                "timed_out": False,
                "canceled": False,
                "exit_code": 0,
                "dynamic_build": {"plan_digest": digest(canonical(plan))},
            },
        )
        self.runtime.seal(setup_record)
        with self.assertRaises(ExecutorRejected):
            prepare("1" * 64)
        with self.assertRaises(ExecutorRejected):
            prepare(
                setup_record["receipt_digest"], {**native, "baseline_digest": "f" * 64}
            )
        self.assertEqual(
            prepare(setup_record["receipt_digest"])["state"], "not-started"
        )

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

    def automatic_plan(self):
        plan = deepcopy(self.plan)
        plan["schema_version"] = 2
        plan["checks"][0].update(
            argv=["${TOOLS}/bin/test-runner"],
            evidence=[{"kind": "junit", "path": "scratch/tests.xml"}],
        )
        return plan

    def test_build_output_policy_is_separate_from_the_plan_and_setup(self):
        binding = self.runtime.execution_identity()["binding_digest"]
        setup = str(uuid4())
        plan = self.automatic_plan()
        self.assertNotIn(
            "build_outputs", context_document(plan, binding, setup, build_outputs=[])
        )
        for raw, operation, selected in (
            (plan, None, [SELECTION]),
            (self.plan, setup, [SELECTION]),
            (plan, setup, ["scratch/.hidden.zip"]),
        ):
            with self.assertRaises(Rejected):
                context_document(raw, binding, operation, build_outputs=selected)

    def test_worker_transfers_only_sealed_selected_package_until_source_purge(self):
        selected = "scratch/release.jar"
        unavailable = "scratch/unavailable.zip"
        unselected = "scratch/unselected.zip"
        plan = self.automatic_plan()
        plan["checks"][0]["evidence"].extend(
            {"kind": "file", "path": path, "prefix": "504b0304"}
            for path in (selected, unavailable, unselected)
        )
        setup = self.setup(plan=plan)
        self.seal_setup(setup)
        identity = self.runtime.execution_identity()
        context = context_document(
            plan,
            identity["binding_digest"],
            setup,
            build_outputs=[unavailable, selected],
        )
        client = self.build.client
        context_digest = client.upload("context", canonical(context))["handle"]
        profile = self.runtime.profiles[VALIDATION_PROFILE_ID]
        operation = str(uuid4())
        client.prepare(
            {
                "schema_version": 1,
                "run_id": self.run_id,
                "operation_id": operation,
                "profile_id": profile.profile_id,
                "profile_digest": profile.digest,
                "source_digest": digest(self.source),
                "context_digest": context_digest,
                "phase": profile.phase,
                "deadline": self.deadline,
                "limits": profile.data()["limits"],
                "network_hosts": [],
            }
        )
        record = self.runtime.record(operation)
        validation = self.root / "validation"
        self.runtime.scratch = self.root
        (validation / "scratch").mkdir(parents=True)
        payload = output_package(
            {
                "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\n",
                "payload.txt": b"release",
            }
        )
        files = {
            selected: payload,
            unavailable: malformed_utf8_package(),
            unselected: payload,
            "scratch/tests.xml": b'<testsuite><testcase name="fixture"/></testsuite>',
        }
        for name, content in files.items():
            (validation / name).write_bytes(content)
        parsed = parse_build_plan(plan)
        report = report_for(parsed, digest(self.source), record["build_plan_digest"])
        report["checks"].append(
            {
                **plan["checks"][0],
                "state": "passed",
                "exit_code": 0,
                "evidence": [
                    inspect_output(validation, item)
                    for item in parsed.checks[0].evidence
                ],
            }
        )
        result = {
            "operation_id": operation,
            "run_id": self.run_id,
            "execution_identity": identity,
            "exit_code": 0,
            "terminated": True,
            "timed_out": False,
            "canceled": False,
            "log_truncated": False,
            "automatic_checks": report,
            "artifact": {
                "source_digest": digest(self.source),
                "result_digest": digest(self.source),
                "manifest": {},
            },
        }
        self.runtime.complete_phase(operation, profile, record, result)
        with self.assertRaises(ExecutorRejected) as error:
            client.build_output_chunk(operation, self.run_id, selected, 0, 10)
        self.assertEqual(error.exception.http_status, 404)
        (validation / selected).unlink()
        self.runtime.finalize_phase(operation, record, result)
        record.update(state="exited", descendants_terminated=True, result=result)
        self.runtime.seal(record)
        self.assertEqual(client.status(operation)["result"]["automatic_checks"], report)
        self.assertEqual(result["exit_code"], 0)
        for run, path in (
            (self.run_id, unavailable),
            (self.run_id, unselected),
            (str(uuid4()), selected),
        ):
            with self.subTest(path=path), self.assertRaises(ExecutorRejected) as error:
                client.build_output_chunk(operation, run, path, 0, 10)
            self.assertEqual(error.exception.http_status, 404)
        wrong_token = Client(client.url, "x" * 48)
        with self.assertRaises(ExecutorRejected) as error:
            wrong_token.build_output_chunk(operation, self.run_id, selected, 0, 10)
        self.assertEqual(error.exception.http_status, 401)
        reply = client.build_output_chunk(operation, self.run_id, selected, 10, 25)
        self.assertEqual(reply["content"], payload[10:35])
        self.assertEqual(reply["size"], len(payload))
        self.assertEqual(reply["next_offset"], 35)
        self.assertEqual(reply["sha256"], digest(payload))
        self.assertEqual(reply["execution_identity"], identity)
        self.assertEqual(
            len(list(self.runtime.build_output_store.directory.glob("*/*"))), 1
        )
        client.purge(operation, run_id=self.run_id, resources=("source",))
        with self.assertRaises(ExecutorRejected) as error:
            client.build_output_chunk(operation, self.run_id, selected, 0, 10)
        self.assertEqual(error.exception.http_status, 410)
        self.assertFalse(
            self.runtime.build_output_store.operation_path(
                self.run_id, operation
            ).exists()
        )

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

    def test_automatic_download_reasons_require_the_fixed_version_two_setup(self):
        setup = self.runtime.profiles[SETUP_PROFILE_ID]
        offline = next(
            profile for profile in self.installed if profile.argv == VALIDATION_ARGV
        )
        for code, reason in SETUP_WAIT_REASONS.items():
            with self.subTest(code=code):
                result = {"exit_code": code}
                automatic = {"build_plan_version": 2}
                with self.assertRaises(BuildWaiting) as error:
                    self.runtime.complete_phase("", setup, automatic, result)
                self.assertEqual(str(error.exception), reason)
                self.runtime.complete_phase("", setup, {}, result)
                self.runtime.complete_phase("", offline, automatic, result)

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

    def test_automatic_validation_can_be_prepared_but_start_requires_sealed_setup(self):
        plan = self.automatic_plan()
        setup = self.setup(plan=plan)
        changed = deepcopy(plan)
        changed["checks"][0]["evidence"][0]["path"] = "scratch/different.xml"
        for mismatch in ({"plan": changed}, {"run_id": str(uuid4())}):
            with self.assertRaises(ExecutorRejected) as error:
                self.validation(setup, **({"plan": plan} | mismatch))
            self.assertEqual(error.exception.http_status, 409)
        pending = self.validation(setup, plan=plan)
        operation = pending["operation_id"]
        self.assertEqual(pending["state"], "not-started")
        with self.assertRaises(ExecutorRejected) as error:
            self.build.client.start(operation)
        self.assertEqual(error.exception.http_status, 409)
        self.seal_setup(setup, {**self.setup_result(setup), "exit_code": 1})
        with self.assertRaises(ExecutorRejected) as error:
            self.build.client.start(operation)
        self.assertEqual(error.exception.http_status, 409)
        stopped = self.build.client.stop(operation)
        self.assertEqual(stopped["state"], "exited")
        self.assertTrue(stopped["result"]["canceled"])
        self.assertFalse(self.runtime.record(operation)["task_launch_intent"])

    def test_automatic_validation_does_not_read_report_from_command_logs(self):
        plan = self.automatic_plan()
        setup = self.setup(plan=plan)
        self.seal_setup(setup)
        operation = self.validation(setup, plan=plan)["operation_id"]
        record = self.runtime.record(operation)
        profile = self.runtime.profile_for(record["manifest"])
        (self.runtime.path(operation) / "logs.bin").write_text('{"state":"passed"}')
        result = {"exit_code": 0}
        with self.assertRaises(FileNotFoundError):
            self.runtime.observe_phase(operation, profile, record, result)
        self.assertNotIn("automatic_checks", result)

    def test_automatic_validation_expires_during_source_export(self):
        plan = self.automatic_plan()
        setup = self.setup(plan=plan)
        self.seal_setup(setup)
        operation = self.validation(setup, plan=plan)["operation_id"]
        record = self.runtime.record(operation)
        profile = self.runtime.profile_for(record["manifest"])
        self.runtime.work = self.root / "work"
        self.runtime.scratch = self.root / "scratch"
        extract(self.source, self.runtime.work)
        extract(self.source, self.runtime.scratch / "validation" / "source")
        parsed = parse_build_plan(plan)
        evidence = parsed.checks[0].evidence[0]
        output = self.root / evidence.path
        output.write_text('<testsuite><testcase name="fixture"/></testsuite>')
        report = report_for(parsed, digest(self.source), record["build_plan_digest"])
        report["checks"].append(
            {
                **plan["checks"][0],
                "state": "passed",
                "exit_code": 0,
                "evidence": [inspect_output(self.root, evidence)],
            }
        )
        path = self.runtime.path(operation)
        (path / "automatic-checks.json").write_bytes(canonical(report))
        deadline = datetime.fromisoformat(self.deadline).timestamp()
        clock = Mock(return_value=deadline - 1)

        def export(directory, *, exclude_git):
            clock.return_value = deadline
            return snapshot(directory, exclude_git=exclude_git)

        with (
            tempfile.TemporaryFile() as stdout,
            patch("viberr_executor.slots.subprocess.Popen") as launch,
            patch("viberr_executor.slots.terminate_children"),
            patch(
                "viberr_executor.slots.snapshot", side_effect=export
            ) as export_source,
            patch("viberr_executor.slots.time.time", clock),
            patch.object(
                self.runtime, "complete_phase", wraps=self.runtime.complete_phase
            ) as complete,
            patch.object(self.runtime, "reset"),
        ):
            launch.return_value = Mock(stdout=stdout)
            launch.return_value.wait.return_value = 0
            self.runtime.run(operation, profile, environment={})

        export_source.assert_called_once_with(self.runtime.work, exclude_git=False)
        complete.assert_called_once()
        observed = self.runtime.status(operation)
        self.assertEqual(observed["state"], "exited")
        result = observed["result"]
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["ended_at"], deadline)
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["terminated"])
        self.assertFalse(result["canceled"])
        self.assertNotIn("automatic_checks", result)
        self.assertNotIn("artifact", result)
        self.assertFalse((path / "source.tar").exists())
        self.assertFalse((path / "automatic-checks.json").exists())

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
