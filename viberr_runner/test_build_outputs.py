from base64 import b64encode
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
from io import BytesIO
import json
import threading
from types import SimpleNamespace
import unittest
from uuid import uuid4
from zipfile import ZipFile

from .client import Client


SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.build_outputs import (
        BUILD_OUTPUT_CHUNK_BYTES,
        MAX_BUILD_OUTPUT_BYTES,
    )
    from viberr_executor.client import Client as WorkerClient
    from viberr_executor.compact_protocol import PREFIX

    from .build_outputs import retain_build_outputs


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for build outputs"
)
class BuildOutputTransportTests(unittest.TestCase):
    def setUp(self):
        (
            self.run_id,
            self.validation_id,
            self.operation_id,
            self.claim,
            self.output_id,
        ) = (str(uuid4()) for _ in range(5))
        self.path = "scratch/package.zip"
        self.commit = "1" * 40
        self.source = "2" * 64
        self.identity = {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "instance_id": str(uuid4()),
            "worker_boot": str(uuid4()),
            "binding_digest": "3" * 64,
        }
        with BytesIO() as archive:
            with ZipFile(archive, "w") as package:
                package.writestr("example.bin", b"a" * BUILD_OUTPUT_CHUNK_BYTES)
            self.content = archive.getvalue()
        self.output = {
            "path": self.path,
            "kind": "zip",
            "bytes": len(self.content),
            "sha256": sha256(self.content).hexdigest(),
            "required_entries": ["example.bin"],
        }
        self.automatic = {
            "commit_sha": self.commit,
            "execution_identity": self.identity,
        }
        self.session = {
            "run_id": self.run_id,
            "source_digest": self.source,
            "purpose": "independent",
            "build_outputs": [self.path],
            "automatic": self.automatic,
            "operations": [
                {
                    "manifest": {
                        "operation_id": self.operation_id,
                        "source_digest": self.source,
                    }
                }
            ],
        }
        self.payload = {
            "state": "passed",
            "purpose": "independent",
            "run_id": self.run_id,
            "source_digest": self.source,
            "automatic": self.automatic,
            "checks": [
                {
                    "id": "automatic",
                    "receipt": {
                        "run_id": self.run_id,
                        "operation_id": self.operation_id,
                        "source_digest": self.source,
                        "execution_identity": self.identity,
                    },
                }
            ],
            "automatic_checks": {
                "state": "passed",
                "checks": [
                    {"state": "passed", "exit_code": 0, "evidence": [self.output]}
                ],
            },
        }
        self.worker_path = f"{PREFIX}/v2/operations/{self.operation_id}/build-output"
        self.app_path = f"/api/v1/runner/runs/{self.run_id}/build-outputs/{self.validation_id}/{self.operation_id}/"
        self.reads = []
        self.uploads = []
        self.saved = {}
        self.worker_issue = ""
        self.lose_response = False
        self.stop_after_read = False
        self.running = True
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == fixture.worker_path:
                    response = fixture.worker_response(self.headers, json.loads(body))
                elif self.path == fixture.app_path:
                    response = fixture.app_response(self.headers, body)
                else:
                    response = (404, {})
                if response is None:
                    return
                status, data = response
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if (
                    self.path == fixture.worker_path
                    and fixture.worker_issue == "truncated"
                ):
                    body = body[:32]
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        self.host = SimpleNamespace(
            client=Client(origin, "app-test-bearer", max_bytes=512),
            executor=WorkerClient(origin, "worker-test-token" * 3),
            local_checkpoint=lambda: self.running,
            run={"run": {"state": "active"}},
            run_id=self.run_id,
            snapshot={"build_outputs": [self.path]},
            token=self.claim,
        )
        self.host.client.controller_secret = "app-test-controller"

    def worker_response(self, headers, request):
        self.reads.append(request)
        if headers.get("Authorization") != "Bearer " + "worker-test-token" * 3:
            return 401, {}
        if self.worker_issue == "gone" or request["path"] != self.path:
            return 410, {}
        offset = request["offset"]
        chunk = self.content[offset : offset + request["limit"]]
        response = {
            "run_id": self.run_id,
            "operation_id": self.operation_id,
            "execution_identity": self.identity,
            "path": self.path,
            "size": len(self.content),
            "sha256": self.output["sha256"],
            "offset": offset,
            "next_offset": offset + len(chunk),
            "content": b64encode(chunk).decode(),
        }
        if self.worker_issue == "boot":
            response["execution_identity"] = {
                **self.identity,
                "worker_boot": str(uuid4()),
            }
        if self.worker_issue == "content":
            response["content"] = b64encode(b"b" + chunk[1:]).decode()
        if self.worker_issue == "range":
            response["next_offset"] += 1
        if self.worker_issue == "path":
            response["path"] = "scratch/other.zip"
        if self.stop_after_read:
            self.running = False
        return 200, response

    def app_response(self, headers, body):
        self.uploads.append((headers, body))
        if (
            headers.get("Authorization") != "Bearer app-test-bearer"
            or headers.get("X-Viberr-Controller-Secret") != "app-test-controller"
        ):
            return 403, {}
        if headers.get("X-Viberr-Claim-Token") != self.claim:
            return 409, {}
        key = (
            self.validation_id,
            self.operation_id,
            headers.get("X-Viberr-Evidence-Path"),
        )
        self.saved.setdefault(key, body)
        if self.lose_response:
            self.lose_response = False
            return None
        return 200, {"id": self.output_id}

    def relay(self):
        retain_build_outputs(
            self.host, self.session, self.payload, self.validation_id, self.commit
        )

    def test_real_ranged_reads_and_idempotent_binary_upload_after_lost_response(self):
        self.lose_response = True
        self.relay()
        self.assertEqual(
            self.reads,
            [
                {
                    "run_id": self.run_id,
                    "path": self.path,
                    "offset": offset,
                    "limit": min(
                        BUILD_OUTPUT_CHUNK_BYTES, self.output["bytes"] - offset
                    ),
                }
                for offset in (0, BUILD_OUTPUT_CHUNK_BYTES)
            ],
        )
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(
            self.saved,
            {(self.validation_id, self.operation_id, self.path): self.content},
        )
        for headers, body in self.uploads:
            self.assertEqual(headers["Content-Type"], "application/octet-stream")
            self.assertEqual(headers["Content-Length"], str(len(self.content)))
            self.assertEqual(headers["X-Viberr-Claim-Token"], self.claim)
            self.assertEqual(body, self.content)
        self.assertNotIn(self.claim, self.app_path)

    def test_ordinary_json_request_keeps_its_original_limit(self):
        with self.assertRaisesRegex(ValueError, "Request exceeds size limit"):
            self.host.client.request(
                "POST", "/api/v1/runner/artifacts/", {"data": "a" * 1024}
            )
        self.assertEqual(self.uploads, [])

    def test_incomplete_or_different_worker_reads_are_unavailable(self):
        for issue in ("boot", "content", "gone", "range", "path", "truncated"):
            with self.subTest(issue=issue):
                self.worker_issue = issue
                self.reads.clear()
                self.relay()
                self.assertTrue(self.reads)
                self.assertEqual(self.uploads, [])

    def test_unavailable_output_does_not_use_the_verified_sibling_byte_budget(self):
        unavailable = "scratch/unavailable.zip"
        for configuration in (self.host.snapshot, self.session):
            configuration["build_outputs"].insert(0, unavailable)
        report = self.payload["automatic_checks"]["checks"][0]
        report["evidence"].insert(
            0, {**self.output, "path": unavailable, "bytes": MAX_BUILD_OUTPUT_BYTES}
        )
        self.relay()
        self.assertEqual(
            [read["path"] for read in self.reads], [unavailable, self.path, self.path]
        )
        self.assertEqual(len(self.uploads), 1)

    def test_unapproved_failed_or_oversized_evidence_does_not_request_bytes(self):
        self.host.snapshot.clear()
        self.relay()
        self.host.snapshot["build_outputs"] = [self.path]
        self.payload["state"] = "failed"
        self.relay()
        self.payload["state"] = "passed"
        self.payload["purpose"] = "builder"
        self.relay()
        self.payload["purpose"] = "independent"
        self.output["bytes"] = MAX_BUILD_OUTPUT_BYTES + 1
        self.relay()
        self.assertEqual(self.reads, [])
        self.assertEqual(self.uploads, [])

    def test_stopped_transfer_and_stale_claim_cannot_store_an_output(self):
        self.host.run["run"]["state"] = "completed"
        self.relay()
        self.assertEqual(self.reads, [])
        self.host.run["run"]["state"] = "active"
        self.host.run["run"]["cancellation_requested_at"] = "requested"
        self.relay()
        self.assertEqual(self.reads, [])
        self.host.run["run"].pop("cancellation_requested_at")
        self.stop_after_read = True
        self.relay()
        self.assertEqual(len(self.reads), 1)
        self.assertEqual(self.uploads, [])
        self.stop_after_read = False
        self.running = True
        self.host.token = str(uuid4())
        self.relay()
        self.assertEqual(len(self.uploads), 1)
        self.assertEqual(self.saved, {})
