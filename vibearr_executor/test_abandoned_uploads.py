from concurrent.futures import ThreadPoolExecutor
import os
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from . import test_compact_worker as worker_tests
from .compact_worker import CompactWorkerRuntime
from .contracts import canonical, digest
from .slots import ABANDONED_UPLOAD_MAX_AGE, SlotRuntime


class AbandonedUploadTests(unittest.TestCase):
    setUp = worker_tests.CompactWorkerTests.setUp

    def artifact(self, key):
        return self.runtime.artifacts / self.manifest[key]

    @staticmethod
    def age(path):
        timestamp = time.time() - ABANDONED_UPLOAD_MAX_AGE - 60
        os.utime(path, (timestamp, timestamp))

    def upload_context(self, content):
        handle = self.runtime.upload("context", content, digest(content))["handle"]
        return self.runtime.artifacts / handle

    def test_boot_removes_aged_unbound_uploads_and_pending_writes(self):
        source = self.artifact("source_digest")
        context = self.artifact("context_digest")
        pending = context.with_suffix(".pending")
        pending.write_bytes(b"partial private context")
        unrelated = self.runtime.artifacts / "unrelated.pending"
        unrelated.write_bytes(b"fixture")
        fresh = self.upload_context(b"fresh upload")
        for path in (source, context, pending, unrelated):
            self.age(path)

        self.runtime.close()
        with (
            patch("vibearr_executor.slots.terminate_children"),
            patch.object(SlotRuntime, "reset"),
        ):
            restarted = CompactWorkerRuntime(
                self.root, list(self.runtime.profiles.values())
            )
        self.addCleanup(restarted.close)
        self.assertEqual(set(restarted.artifacts.iterdir()), {fresh, unrelated})

    def test_polling_sweep_preserves_prepared_and_retained_shared_inputs(self):
        source = self.artifact("source_digest")
        prepared_context = self.artifact("context_digest")
        retained_context = self.upload_context(
            canonical({"adapter": "codex", "model": "retained-fixture"})
        )
        abandoned = self.upload_context(b"abandoned context")
        prepared = self.manifest["operation_id"]
        retained = str(uuid4())
        self.runtime.prepare(self.manifest)
        self.runtime.prepare(
            {
                **self.manifest,
                "operation_id": retained,
                "context_digest": retained_context.name,
            }
        )
        self.runtime.stop(retained)
        for path in (source, prepared_context, retained_context, abandoned):
            self.age(path)

        with patch(
            "vibearr_executor.slots.time.monotonic",
            return_value=self.runtime.next_upload_sweep,
        ):
            self.runtime.capabilities()
            self.assertFalse(abandoned.exists())
            self.assertTrue(
                all(
                    path.is_file()
                    for path in (source, prepared_context, retained_context)
                )
            )
            with patch.object(
                self.runtime, "record", wraps=self.runtime.record
            ) as record:
                self.runtime.capabilities()
                record.assert_not_called()

        self.runtime.stop(prepared)
        self.runtime.purge(prepared, self.manifest["run_id"], ["source"])
        self.assertFalse(prepared_context.exists())
        self.assertTrue(source.exists())
        self.runtime.purge(retained, self.manifest["run_id"], ["source"])
        self.assertFalse(retained_context.exists())
        self.assertFalse(source.exists())

    def test_deduplicated_upload_refreshes_eligibility_for_prepare(self):
        source = self.artifact("source_digest")
        context = self.artifact("context_digest")
        self.age(source)
        self.age(context)
        with patch("vibearr_executor.slots.MAX_ARTIFACT_STORAGE", 0):
            self.runtime.upload("source", self.source, source.name)
            self.runtime.upload("context", self.context, context.name)
        with patch(
            "vibearr_executor.slots.time.monotonic",
            return_value=self.runtime.next_upload_sweep,
        ):
            self.runtime.capabilities()
        self.runtime.prepare(self.manifest)
        self.assertEqual(
            self.runtime.record(self.manifest["operation_id"])["state"], "prepared"
        )

    def test_polling_defers_when_upload_or_prepare_owns_the_lock(self):
        old_upload = self.artifact("source_digest")
        self.age(old_upload)
        with (
            patch(
                "vibearr_executor.slots.time.monotonic",
                return_value=self.runtime.next_upload_sweep,
            ),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            with self.runtime.lock:
                pool.submit(self.runtime.capabilities).result(timeout=3)
                self.assertTrue(old_upload.exists())
            self.runtime.capabilities()
        self.assertFalse(old_upload.exists())
