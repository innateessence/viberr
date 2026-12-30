"""Setup continuation only accepts original sealed worker operations."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from .artifacts import pack
from .build_plan import MAX_DOWNLOAD_BYTES
from .compact_profiles import profiles
from .compact_worker import CompactWorkerRuntime
from .contracts import BuildWaiting, Manifest, Rejected, canonical, digest
from .project_setup import PROJECT_PROFILES, context_document, parse_request
from .project_setup_task import HANDOFF, PROVENANCE, SETUP_REPORT
from .slots import SlotRuntime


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
