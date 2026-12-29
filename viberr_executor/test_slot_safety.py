import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from .contracts import Profile
from . import slot_safety
from .worker_resources import MIB, worker_limits


class ImmutableImageFactsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.mounts = root / "mountinfo"
        self.mounts.write_bytes(b"original worker mounts")
        self.code = root / "viberr_executor"
        self.code.mkdir()
        (self.code / "installed.py").write_text("fixture = 1\n")
        self.binary = root / "postgres"
        self.binary.write_bytes(b"installed postgres")
        limits = worker_limits()
        profile = Profile(
            "fixture", 1, "sha256:" + "a" * 64, "setup", ("fixed",), limits
        )
        self.postgres = {"postgresql_major": 15, "postgres_sha256": "a" * 64}
        database = SimpleNamespace(
            binary_directory=root,
            expected_major=15,
            provenance=Mock(return_value=self.postgres),
        )
        self.runtime = SimpleNamespace(
            work=root,
            scratch=root,
            profiles={profile.profile_id: profile},
            database=database,
            instance=str(uuid4()),
            boot=str(uuid4()),
        )
        self.live_resources = self.enterContext(
            patch.object(
                slot_safety, "resource_ceilings", return_value={"pids_max": "128"}
            )
        )
        self.enterContext(patch.object(slot_safety, "CODE_DIRECTORY", self.code))
        self.enterContext(patch.object(slot_safety, "MOUNT_TABLE", self.mounts))
        self.filesystem = SimpleNamespace(
            f_flag=os.ST_RDONLY, f_blocks=limits.workspace_mb, f_frsize=MIB
        )
        self.mount_flags = self.enterContext(
            patch.object(slot_safety.os, "statvfs", return_value=self.filesystem)
        )
        self.facts = slot_safety.ImageFacts()

    def test_cached_facts_match_fresh_binding_and_leave_live_observation_in_place(self):
        fresh = {
            **slot_safety.binding(self.runtime),
            "local_database": self.postgres,
        }
        with patch.object(
            slot_safety, "source_digest", wraps=slot_safety.source_digest
        ) as code:
            first = slot_safety.binding(self.runtime, image_facts=self.facts)
            self.assertEqual(first, fresh)
            first["local_database"].clear()
            self.runtime.boot = str(uuid4())
            self.live_resources.return_value = {"pids_max": "125"}
            observed = slot_safety.binding(self.runtime, image_facts=self.facts)
        self.runtime.database.provenance.assert_called_once()
        code.assert_called_once()
        self.assertEqual(self.live_resources.call_count, 3)
        self.assertEqual(observed["worker_boot"], self.runtime.boot)
        self.assertEqual(observed["resources"], {"pids_max": "125"})
        self.assertEqual(observed["local_database"], self.postgres)

    def test_mount_and_binary_identity_changes_reject_cached_facts(self):
        slot_safety.binding(self.runtime, image_facts=self.facts)
        self.mounts.write_bytes(b"different worker mounts")
        with self.assertRaisesRegex(RuntimeError, "mount or identity changed"):
            slot_safety.binding(self.runtime, image_facts=self.facts)
        self.mounts.write_bytes(b"original worker mounts")
        self.binary.unlink()
        self.binary.write_bytes(b"changed postgres binary")
        with self.assertRaisesRegex(RuntimeError, "mount or identity changed"):
            slot_safety.binding(self.runtime, image_facts=self.facts)
        self.runtime.database.provenance.assert_called_once()

    def test_writable_installed_tools_are_rejected_on_capture_and_cache_hits(self):
        slot_safety.binding(self.runtime, image_facts=self.facts)

        def mount_status(path):
            if path == self.binary:
                return SimpleNamespace(f_flag=0)
            return self.filesystem

        self.mount_flags.side_effect = mount_status
        for facts in (self.facts, slot_safety.ImageFacts()):
            with self.assertRaisesRegex(RuntimeError, "read-only mounts"):
                slot_safety.binding(self.runtime, image_facts=facts)
        self.runtime.database.provenance.assert_called_once()
