from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from .native_contract import NativeContractError, validate_native_artifact
from .private_fix import KIND, MAX_DIFF_BYTES, candidate_diff
from .workspaces import git


class PrivateFixContractTests(unittest.TestCase):
    def test_malformed_or_unbounded_patch_is_rejected(self):
        receipt = {
            "schema_version": 1,
            "context_id": str(uuid4()),
            "context_digest": "1" * 64,
            "workspace_id": str(uuid4()),
            "validation_id": str(uuid4()),
            "diff_status": "available",
            "diff": "diff --git a/example b/example\n",
        }
        for changes in (
            {"diff_status": []},
            {"diff_status": "binary"},
            {"diff": ""},
            {"diff": "diff --git \ud800"},
            {"diff": "diff --git " + "é" * MAX_DIFF_BYTES},
            {"diff": "diff --git \u202e"},
        ):
            with self.subTest(changes=changes), self.assertRaises(NativeContractError):
                validate_native_artifact(KIND, {**receipt, **changes})


@unittest.skipUnless(shutil.which("git"), "Private diff requires Docker Git tooling")
class PrivateFixDiffTests(unittest.TestCase):
    def setUp(self):
        self.checkout = Path(self.enterContext(TemporaryDirectory()))
        git(["init", "-b", "main"], self.checkout)
        self.file = self.checkout / "example.txt"
        self.file.write_bytes(b"initial\n")
        self.base = self.commit()

    def commit(self):
        git(["add", "--all"], self.checkout)
        git(
            [
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=fixture@example.test",
                "commit",
                "-m",
                "Commit",
            ],
            self.checkout,
        )
        return git(["rev-parse", "HEAD"], self.checkout)

    def test_binary_oversize_and_recognizable_secret_withhold_patch_content(self):
        for content, status in (
            (b"before\x00after", "binary"),
            (b"a" * (MAX_DIFF_BYTES + 1), "oversize"),
            (b"Authorization: Bearer synthetic-private-token\n", "withheld"),
        ):
            with self.subTest(status=status):
                self.file.write_bytes(content)
                self.assertEqual(
                    candidate_diff(self.checkout, self.base, self.commit()),
                    ("", status),
                )
