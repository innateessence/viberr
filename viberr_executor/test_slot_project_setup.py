"""Setup continuation only accepts original sealed worker operations."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path
import signal
from threading import Event
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from .artifacts import pack
from .build_plan import MAX_DOWNLOAD_BYTES
from .compact_profiles import profiles
from .compact_worker import CompactWorkerRuntime
from .contracts import BuildWaiting, Manifest, Rejected, canonical, digest
from .project_acquisition import PublisherInputs
from .project_setup import PROJECT_PROFILES, context_document, parse_request
from .project_setup_task import HANDOFF, PROVENANCE, SETUP_REPORT, _setup
from .slots import SlotRuntime
from .test_project_acquisition import Response


class ProjectSetupChainTests(TestCase):
    def setUp(self):
        # The Django checks themselves run under the worker's task UID.
        self.enterContext(patch("viberr_executor.slots.terminate_children"))
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        installed, _ = profiles("sha256:" + "a" * 64, "b" * 64)
        with patch.object(SlotRuntime, "reset"):
            self.worker = CompactWorkerRuntime(Path(temporary.name), installed)
        self.addCleanup(self.worker.close)
        boundary = patch.object(
            self.worker, "boundary", return_value={"fixture": "project-setup"}
        )
        boundary.start()
        self.addCleanup(boundary.stop)
        self.run_id = str(uuid4())
        source = pack({"README": (0o644, b"project source")})
        self.source_digest = digest(source)
        self.worker.upload("source", source, self.source_digest)
        self.deadline = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        self.first = {"url": "https://nodejs.org/dist/example.bin", "target": "tool"}
        self.second = {
            "url": "https://nodejs.org/dist/dependency.bin",
            "target": "dependency",
        }
        self.request = {
            "schema_version": 1,
            "inputs": [],
            "downloads": [self.first],
            "handoff": [],
            "setup": [
                {
                    "argv": ["sh", "prepare.sh"],
                    "cwd": ".",
                    "outputs": ["scratch/requests.json"],
                    "requests": "scratch/requests.json",
                }
            ],
            "checks": [
                {
                    "argv": ["sh", "verify.sh"],
                    "cwd": ".",
                    "evidence": [{"kind": "stdout", "exact": "ok"}],
                }
            ],
        }

    def prepare(self, mode, *, hosts=None, **kwargs):
        profile = self.worker.profiles[PROJECT_PROFILES[mode]]
        document = context_document(
            self.request,
            mode=mode,
            source_digest=self.source_digest,
            policy_digest="c" * 64,
            worker_binding=self.worker.execution_identity()["binding_digest"],
            **kwargs,
        )
        encoded = canonical(document)
        self.worker.upload("context", encoded, digest(encoded))
        operation = str(uuid4())
        if hosts is None:
            hosts = ["nodejs.org"] if mode == "acquire" else []
        self.worker.prepare(
            {
                "schema_version": 1,
                "profile_id": profile.profile_id,
                "profile_digest": profile.digest,
                "phase": profile.phase,
                "limits": profile.data()["limits"],
                "run_id": self.run_id,
                "operation_id": operation,
                "source_digest": self.source_digest,
                "context_digest": digest(encoded),
                "deadline": self.deadline,
                "network_hosts": hosts,
            }
        )
        return operation

    def seal(self, operation, inputs, *, launches=(), downloads=None, handoff=()):
        record = self.worker.record(operation)
        stamp = datetime.now(timezone.utc).timestamp()
        record.update(
            state="exited",
            descendants_terminated=True,
            result={
                "schema_version": 1,
                "run_id": self.run_id,
                "operation_id": operation,
                "execution_identity": self.worker.execution_identity(),
                "exit_code": 0,
                "started_at": stamp,
                "ended_at": stamp,
                "log_truncated": False,
                "terminated": True,
                "canceled": False,
                "timed_out": False,
                "project_setup": {
                    "inputs": inputs,
                    "launches": list(launches),
                    "next_downloads": downloads,
                    "handoff": list(handoff),
                },
            },
        )
        self.worker.seal(record)
        return {"operation_id": operation, "receipt_digest": record["receipt_digest"]}

    def discovery(self):
        row = {
            **self.first,
            "sha256": digest(b"first"),
            "provenance_digest": "a" * 64,
            "size": 5,
        }
        initial = self.seal(self.prepare("acquire"), [row])
        setup = self.prepare("setup", verified_inputs=[row], prior_receipts=[initial])
        content = canonical([self.second])
        file = {
            "path": "scratch/requests.json",
            "sha256": digest(content),
            "size": len(content),
        }
        pending = self.seal(
            setup,
            [row],
            launches=[
                {
                    "argv": ["sh", "prepare.sh"],
                    "cwd": ".",
                    "executable_sha256": "b" * 64,
                    "exit_code": 0,
                    "stdout_sha256": digest(b""),
                    "outputs": [file],
                }
            ],
            downloads={
                "path": file["path"],
                "sha256": file["sha256"],
                "downloads": [self.second],
            },
        )
        return initial, pending

    def test_supplemental_acquisition_requires_complete_ordered_receipt_prefix(self):
        initial, pending = self.discovery()
        self.prepare(
            "acquire", download_batch=[self.second], prior_receipts=[initial, pending]
        )
        for chain in ([pending], [pending, initial], [initial]):
            with self.subTest(chain=chain), self.assertRaises(Rejected):
                self.prepare(
                    "acquire", download_batch=[self.second], prior_receipts=chain
                )

    def test_tampered_receipt_and_ungranted_hosts_are_rejected(self):
        initial, pending = self.discovery()
        with self.assertRaisesRegex(Rejected, "owning source"):
            self.prepare(
                "acquire",
                download_batch=[self.second],
                prior_receipts=[initial, {**pending, "receipt_digest": "0" * 64}],
            )
        with self.assertRaisesRegex(Rejected, "approved public paths"):
            self.prepare("acquire", hosts=["repo.maven.apache.org"])

    def cache_input(self, operation, content):
        incoming = self.worker.directory / "cache-fixture"
        incoming.mkdir(exist_ok=True)
        package = SimpleNamespace(sha256=digest(content), size=len(content))
        (incoming / package.sha256).write_bytes(content)
        cache = self.worker.project_setup.cache
        cache.stage(incoming, {package.sha256: package}, set(), Event())
        cache.publish(operation)
        return cache.directory / operation / package.sha256

    def test_only_sealed_exact_url_candidates_survive_restart(self):
        operation = self.prepare("acquire")
        content = b"first verified version"
        blob = self.cache_input(operation, content)
        row = {
            **self.first,
            "sha256": blob.name,
            "size": len(content),
            "provenance_digest": "a" * 64,
        }
        receipt = self.seal(operation, [row])
        interrupted = self.cache_input(self.prepare("acquire"), b"unsealed version")
        worker = self.worker
        worker.close()
        with (
            patch.object(SlotRuntime, "reset"),
            patch.object(
                CompactWorkerRuntime,
                "boundary",
                return_value={"fixture": "project-setup"},
            ),
        ):
            self.worker = CompactWorkerRuntime(
                worker.directory, list(worker.profiles.values())
            )
            self.addCleanup(self.worker.close)
            self.assertNotEqual(self.worker.boot, worker.boot)
            with self.assertRaisesRegex(Rejected, "owning source and worker boot"):
                self.prepare("setup", verified_inputs=[row], prior_receipts=[receipt])
        self.assertTrue(blob.is_file())
        self.assertFalse(interrupted.parent.exists())
        self.worker.scratch = self.worker.directory / "scratch"
        project_setup = self.worker.project_setup
        project_setup.directory.mkdir(parents=True)
        previous_mask = os.umask(0o077)
        try:
            candidates = project_setup.stage_cached_inputs(
                [self.second, self.first], MAX_DOWNLOAD_BYTES, Event()
            )
        finally:
            os.umask(previous_mask)
        self.assertEqual(candidates, [None, "0"])
        cached = project_setup.directory / "cached"
        self.assertEqual(cached.stat().st_mode & 0o777, 0o711)
        self.assertEqual(project_setup.cache.directory.stat().st_mode & 0o777, 0o700)
        copy = cached / candidates[1]
        self.assertEqual(copy.read_bytes(), content)
        self.assertNotEqual(copy.stat().st_ino, blob.stat().st_ino)
        self.assertEqual(copy.stat().st_mode & 0o777, 0o444)

    def test_projects_reuse_exact_versions_and_recheck_changed_publisher_bytes(self):
        host, root = "nodejs.org", "/dist/"
        metadata = root + "release-checksums"
        first = root + "version-1.unknown-format"
        second = root + "version-2.unknown-format"
        bodies = {first: b"version one", second: b"version two"}
        requests = []
        generation_order = 0

        @contextmanager
        def respond(_endpoint, requested_host, path):
            self.assertEqual(requested_host, host)
            requests.append(path)
            if path == root:
                content = "".join(
                    f'<a href="{item.removeprefix(root)}">download</a>'
                    for item in (metadata, first, second)
                ).encode()
            elif path == metadata:
                content = "".join(
                    f"{digest(body)} {len(body)} {item.removeprefix(root)}\n"
                    for item, body in bodies.items()
                ).encode()
            else:
                content = bodies[path]
            with Response(content) as response:
                yield response

        projects = {}
        for path in (first, second):
            source = pack({"README": (0o644, f"Requires {path}".encode())})
            checksum = digest(source)
            self.worker.upload("source", source, checksum)
            projects[path] = str(uuid4()), checksum

        def acquire(path, *, reused, cached):
            nonlocal generation_order
            self.run_id, self.source_digest = projects[path]
            entry = {
                "url": f"https://{host}{path}",
                "metadata_url": f"https://{host}{metadata}",
                "target": "tools/compiler",
            }
            self.request["downloads"] = [entry]
            operation = self.prepare("acquire")
            project_setup = self.worker.project_setup
            cancel = Event()
            with TemporaryDirectory(dir=self.worker.directory) as scratch:
                self.worker.scratch = Path(scratch)
                project_setup.directory.mkdir()
                incoming = project_setup.directory / "incoming"
                incoming.mkdir()
                (name,) = project_setup.stage_cached_inputs(
                    [entry], MAX_DOWNLOAD_BYTES, cancel
                )
                self.assertEqual(name is not None, cached)
                candidate = project_setup.directory / "cached" / name if name else None
                publisher = PublisherInputs(None, [host], 8192, respond=respond)
                requests.clear()
                row, proof = publisher.fetch(entry, incoming, candidate)
                self.assertEqual(
                    requests, [root, metadata] + ([] if reused else [path])
                )
                self.assertEqual(publisher.reused_inputs, int(reused))
                expected = digest(bodies[path])
                self.assertEqual(
                    (row["sha256"], proof["checksum"]), (expected, expected)
                )
                self.assertEqual((incoming / row["sha256"]).read_bytes(), bodies[path])
                package = SimpleNamespace(sha256=expected, size=row["size"])
                project_setup.cache.stage(incoming, {expected: package}, set(), cancel)
                project_setup.cache.publish(operation)
                generation_order += 1
                os.utime(
                    project_setup.cache.directory / operation,
                    ns=(generation_order, generation_order),
                )
                self.seal(operation, [row])

        for path in (first, second):
            acquire(path, reused=False, cached=False)
        for path in (first, second):
            acquire(path, reused=True, cached=True)
        with self.assertRaisesRegex(Rejected, "approved public paths"):
            self.prepare("acquire", hosts=[])

        bodies[first] = b"version one rebuilt"
        acquire(first, reused=False, cached=True)
        acquire(first, reused=True, cached=True)
        acquire(second, reused=True, cached=True)

    def test_corrupted_cache_bytes_are_not_passed_to_the_downloader(self):
        operation = self.prepare("acquire")
        blob = self.cache_input(operation, b"correct")
        self.seal(
            operation,
            [
                {
                    **self.first,
                    "sha256": blob.name,
                    "size": 7,
                    "provenance_digest": "b" * 64,
                }
            ],
        )
        blob.chmod(0o600)
        blob.write_bytes(b"tamper!")
        blob.chmod(0o444)
        self.worker.scratch = self.worker.directory / "scratch"
        project_setup = self.worker.project_setup
        project_setup.directory.mkdir(parents=True)
        cancel = Event()
        cancel.set()
        with self.assertRaisesRegex(BuildWaiting, "stopped or expired"):
            project_setup.stage_cached_inputs([self.first], MAX_DOWNLOAD_BYTES, cancel)
        cancel.clear()
        self.assertEqual(
            project_setup.stage_cached_inputs([self.first], MAX_DOWNLOAD_BYTES, cancel),
            [None],
        )
        self.assertEqual(list((project_setup.directory / "cached").iterdir()), [])

    def test_earlier_setup_step_cannot_produce_later_download_batch_output(self):
        self.request["setup"].insert(
            0,
            {
                "cwd": ".",
                "argv": ["sh", "existing-output.sh"],
                "outputs": ["scratch/requests.json"],
            },
        )
        with self.assertRaisesRegex(Rejected, "one declared producer"):
            parse_request(self.request)

    def test_failed_setup_only_seals_conclusive_resource_exhaustion(self):
        self.request["downloads"] = []
        self.request["setup"] = [
            {"cwd": ".", "argv": ["sh", script], "outputs": []}
            for script in ("prepare.sh", "build.sh")
        ]
        operation = self.prepare("setup")
        record = self.worker.record(operation)
        context = self.worker.artifacts / record["manifest"]["context_digest"]
        root = self.worker.directory
        report = self.worker.path(operation) / SETUP_REPORT
        for code, events, blocks_before, blocks_after, expected in (
            (1, (6, 7), 1, 1, "memory_mb"),
            (1, (5, 8), 1, 1, "pids"),
            (1, (5, 7), 1, 0, "workspace_mb"),
            (1, (5, 7), 0, 0, None),
            (1, (5, 7), 1, 1, None),
            (1, (6, 8), 1, 1, None),
            (-signal.SIGXFSZ, (5, 7), 1, 1, None),
        ):
            with (
                self.subTest(
                    code=code, events=events, blocks=(blocks_before, blocks_after)
                ),
                patch("viberr_executor.project_setup_task.os.getuid", return_value=0),
                patch("viberr_executor.project_setup_task.ctypes.CDLL") as libc,
                patch(
                    "viberr_executor.project_setup_task._step",
                    side_effect=[
                        ({"exit_code": 0}, False),
                        ({"exit_code": code}, False),
                    ],
                ),
                patch(
                    "viberr_executor.project_setup_task.limit_events",
                    side_effect=[(5, 7), (5, 7), events],
                ),
                patch(
                    "viberr_executor.project_setup_task.os.statvfs",
                    side_effect=[
                        SimpleNamespace(f_bavail=blocks)
                        for blocks in (1, blocks_before, blocks_after)
                    ],
                ),
            ):
                libc.return_value.prctl.return_value = 0
                status = _setup(report, root, context, MAX_DOWNLOAD_BYTES)
                self.assertEqual(status, 1)
                result = {"exit_code": status}
                self.worker.project_setup.observe(record, result)
                self.assertEqual(result.get("project_setup_resource_limit"), expected)
                self.assertNotIn("resource_limit", result["project_setup"])
                if blocks_after == 0:
                    self.assertEqual(
                        result["wait_reason"],
                        "Offline project setup exhausted a worker resource limit.",
                    )

    def test_enospc_is_typed_only_for_a_trusted_workspace_write(self):
        self.request["downloads"] = []
        root = self.worker.directory
        (root / "source").mkdir()
        helper_step = {
            "cwd": ".",
            "argv": ["sh", "${SCRATCH}/prepare.sh"],
            "outputs": [],
            "helper": {"path": "scratch/prepare.sh", "text": "exit 0"},
        }
        for steps, writer, free_blocks, expected in (
            ([helper_step], "_stage_helper", 0, "workspace_mb"),
            ([helper_step], "_stage_helper", 1, None),
            ([], "_handoff", 0, None),
        ):
            with self.subTest(writer=writer, free_blocks=free_blocks):
                self.request["setup"] = steps
                operation = self.prepare("setup")
                record = self.worker.record(operation)
                context = self.worker.artifacts / record["manifest"]["context_digest"]
                report = self.worker.path(operation) / SETUP_REPORT
                with (
                    patch(
                        "viberr_executor.project_setup_task.os.getuid", return_value=0
                    ),
                    patch("viberr_executor.project_setup_task.ctypes.CDLL") as libc,
                    patch("viberr_executor.project_setup_task._seal_tools"),
                    patch(
                        "viberr_executor.project_setup_task.os.statvfs",
                        return_value=SimpleNamespace(f_bavail=free_blocks),
                    ),
                    patch(
                        f"viberr_executor.project_setup_task.{writer}",
                        side_effect=OSError(errno.ENOSPC, "full"),
                    ),
                ):
                    libc.return_value.prctl.return_value = 0
                    status = _setup(report, root, context, MAX_DOWNLOAD_BYTES)
                self.assertEqual(status, 1)
                result = {"exit_code": status}
                self.worker.project_setup.observe(record, result)
                self.assertEqual(result.get("project_setup_resource_limit"), expected)

    def test_transfer_budget_counts_prior_corrected_requests(self):
        first = self.prepare("acquire")
        record = self.worker.record(first)
        record.update(
            project_setup_started=True, project_setup_reserved=MAX_DOWNLOAD_BYTES
        )
        self.worker.save(record)
        self.request["setup"][0]["argv"] = ["sh", "adjusted-prepare.sh"]
        self.deadline = (
            datetime.fromisoformat(self.deadline)
            .astimezone(timezone(timedelta(hours=4)))
            .isoformat()
        )
        operation = self.prepare("acquire")
        current = self.worker.record(operation)
        data = current["manifest"]
        manifest = Manifest.parse(data, self.worker.profile_for(data))
        self.assertEqual(self.worker.project_setup.remaining(manifest), 0)
        with patch.object(SlotRuntime, "prepare_phase") as prepare:
            with self.assertRaisesRegex(BuildWaiting, "cumulative transfer allowance"):
                self.worker.prepare_phase(
                    operation, self.worker.profile_for(data), current
                )
            prepare.assert_not_called()

    def test_builder_consumes_both_handoff_files_without_staging_name_collisions(self):
        files = {
            "source/a.pending": (0o644, b"first"),
            "source/a.txt": (0o644, b"second"),
        }
        inventory = [
            {"path": path, "sha256": digest(content), "size": len(content)}
            for path, (_, content) in files.items()
        ]
        self.request["downloads"] = []
        self.request["setup"] = [
            {"argv": ["sh", "prepare.sh"], "cwd": ".", "outputs": list(files)}
        ]
        self.request["handoff"] = list(files)
        operation = self.prepare("setup")
        receipt = self.seal(
            operation,
            [],
            launches=[
                {
                    "argv": ["sh", "prepare.sh"],
                    "cwd": ".",
                    "executable_sha256": "b" * 64,
                    "exit_code": 0,
                    "stdout_sha256": digest(b""),
                    "outputs": inventory,
                }
            ],
            handoff=inventory,
        )
        attachment = {**receipt, "files": inventory}
        data = self.worker.record(operation)["manifest"]
        manifest = Manifest.parse(data, self.worker.profile_for(data))
        setup = self.worker.project_setup
        reviewer = self.worker.profiles["factory-reviewer-code"]
        with self.assertRaisesRegex(Rejected, "registered builder"):
            setup.handoff(manifest, reviewer, attachment, install=True)

        with self.assertRaisesRegex(Rejected, "registered builder"):
            setup.handoff(
                manifest,
                self.worker.profiles["factory-build"],
                attachment,
                install=True,
            )
        builder = self.worker.profiles["automatic-build"]
        self.worker.inputs = self.worker.directory / "fixture-input"
        self.worker.inputs.mkdir()
        handoff = self.worker.path(operation) / HANDOFF
        handoff.write_bytes(pack({**files, "source/a.txt": (0o644, b"tampered")}))
        with self.assertRaisesRegex(Rejected, "differ from the sealed"):
            setup.handoff(manifest, builder, attachment, install=True)
        self.assertEqual(list(self.worker.inputs.iterdir()), [])

        handoff.write_bytes(pack(files))
        setup.handoff(manifest, builder, attachment, install=True)
        directory = self.worker.inputs / "project-setup"
        self.assertEqual(
            {item.name: item.read_bytes() for item in directory.iterdir()},
            {
                "a.pending": b"first",
                "a.txt": b"second",
            },
        )
        self.assertEqual((directory / "a.pending").stat().st_mode & 0o777, 0o444)
        directory.chmod(0o755)

    def test_rejected_project_files_are_removed_on_cancel_purge_and_restart(self):
        for action in ("cancel", "purge", "restart"):
            with self.subTest(action=action):
                operation = self.prepare("acquire")
                record = self.worker.record(operation)
                paths = [
                    self.worker.path(operation) / name
                    for name in (SETUP_REPORT, HANDOFF, PROVENANCE)
                ]
                candidates = [*paths, *[path.with_suffix(".pending") for path in paths]]
                for candidate in candidates:
                    candidate.write_bytes(b"interrupted bytes")
                if action == "cancel":
                    self.worker.project_setup.finalize(
                        operation,
                        record,
                        {
                            "ended_at": datetime.now(timezone.utc).timestamp(),
                            "timed_out": False,
                            "canceled": True,
                            "terminated": True,
                        },
                    )
                elif action == "purge":
                    self.worker.project_setup.purge(operation)
                else:
                    record["state"] = "running"
                    self.worker.save(record)
                    self.worker.close()
                    with patch.object(SlotRuntime, "reset"):
                        reopened = CompactWorkerRuntime(
                            self.worker.directory, list(self.worker.profiles.values())
                        )
                    self.addCleanup(reopened.close)
                    self.assertTrue(
                        reopened.status(operation)["result"]["worker_restart"]
                    )
                self.assertFalse(any(candidate.exists() for candidate in candidates))
