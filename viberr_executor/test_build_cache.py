"""Keep verified project input bytes private across acquisition and offline setup."""

import errno
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from .build_cache import BuildCache, InvalidBlob, verified_copy
from .contracts import BuildWaiting, digest


class BuildCacheTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = BuildCache(self.root / "cache")
        self.incoming = self.root / "incoming"
        self.incoming.mkdir()
        self.cancel = Event()

    def stage(self, *blobs, protected=()):
        missing = {blob.sha256: blob for blob in blobs}
        self.cache.stage(
            self.incoming, missing, set(missing) | set(protected), self.cancel
        )

    def populate(self, content):
        blob = SimpleNamespace(sha256=digest(content), size=len(content))
        (self.incoming / blob.sha256).write_bytes(content)
        return blob

    def publish(self):
        operation = str(uuid4())
        self.cache.publish(operation)
        return self.cache.directory / operation

    def test_verified_cache_is_private_and_each_offline_copy_is_a_fresh_file(self):
        blob = self.populate(b"fixture")
        self.stage(blob)
        cached = self.publish() / blob.sha256
        first, second = self.root / "first", self.root / "second"
        for target in (first, second):
            verified_copy(cached, target, blob, self.cancel, cached=True)
        self.assertEqual(stat.S_IMODE(self.cache.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(cached.stat().st_mode), 0o444)
        self.assertEqual(
            len({path.stat().st_ino for path in (cached, first, second)}), 3
        )
        first.unlink()
        self.assertEqual(second.read_bytes(), b"fixture")

    def test_corrupt_or_linked_cache_bytes_cannot_be_copied(self):
        blob = self.populate(b"fixture")
        for kind in ("corruption", "symlink", "hardlink"):
            with self.subTest(kind=kind):
                self.stage(blob)
                cached = self.publish() / blob.sha256
                source = self.incoming / blob.sha256
                if kind == "corruption":
                    cached.chmod(0o600)
                    cached.write_bytes(b"badblob")
                    cached.chmod(0o444)
                else:
                    cached.unlink()
                    if kind == "symlink":
                        cached.symlink_to(source)
                    else:
                        os.link(source, cached)
                target = self.root / "offline"
                with self.assertRaises(InvalidBlob):
                    verified_copy(cached, target, blob, self.cancel, cached=True)
                self.assertFalse(target.exists())
                cached.unlink()

    def test_bad_blob_discards_other_staged_downloads(self):
        valid = self.populate(b"valid")
        invalid = self.populate(b"expect")
        (self.incoming / invalid.sha256).write_bytes(b"actual")
        with self.assertRaisesRegex(BuildWaiting, "size and digest"):
            self.stage(valid, invalid)
        self.assertEqual(list(self.cache.directory.iterdir()), [])

    def test_capacity_reclaims_old_blobs_without_evicting_current_inputs(self):
        old, keep, new = (
            self.populate(content) for content in (b"old", b"keep", b"new")
        )
        self.stage(old)
        first = self.publish() / old.sha256
        self.stage(keep)
        second = self.publish() / keep.sha256
        with patch("viberr_executor.build_cache.MAX_CACHE_FILES", 2):
            self.stage(new, protected={keep.sha256})
            third = self.publish() / new.sha256
            with self.assertRaisesRegex(BuildWaiting, "cache limit"):
                self.stage(old, protected={keep.sha256, new.sha256})
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), b"keep")
        self.assertEqual(third.read_bytes(), b"new")

    def test_cancellation_storage_failure_and_restart_remove_pending_downloads(self):
        blob = self.populate(b"fixture")
        self.cancel.set()
        with self.assertRaisesRegex(BuildWaiting, "stopped or expired"):
            self.stage(blob)
        self.assertFalse(self.cache.pending.exists())
        self.cancel.clear()
        with (
            patch(
                "viberr_executor.build_cache.verified_copy",
                side_effect=OSError(errno.ENOSPC, "full"),
            ),
            self.assertRaisesRegex(BuildWaiting, "could not store"),
        ):
            self.stage(blob)
        self.assertFalse(self.cache.pending.exists())
        self.stage(blob)
        BuildCache(self.cache.directory)
        self.assertEqual(list(self.cache.directory.iterdir()), [])

    def test_recovery_removes_unsealed_generations(self):
        blob = self.populate(b"fixture")
        self.stage(blob)
        sealed = self.publish()
        self.stage(blob)
        interrupted = self.publish()
        reopened = BuildCache(self.cache.directory)
        reopened.prune_unsealed(lambda operation: operation == sealed.name)
        self.assertTrue((sealed / blob.sha256).is_file())
        self.assertFalse(interrupted.exists())
