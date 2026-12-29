from dataclasses import asdict, replace
from hashlib import sha256
import importlib.util
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import time
import unittest
from uuid import uuid4

from .native_validation import CandidateSource
from .native_workspace import candidate_commit_message
from .retained_candidate import (
    MAX_BUNDLE_BYTES,
    MAX_ENCODED_BUNDLE_BYTES,
    RetainedCandidate,
    RetainedCandidateError,
    _read_bundle,
    capture_candidate,
    decode_bundle,
    encode_bundle,
    require_restored_candidate,
    replay_candidate,
    restore_candidate,
    validate_bundle,
)
from .workspaces import Workspace, git


class RetainedCandidateFixture(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        original = root / "original"
        original.mkdir()
        checkout = original / "checkout"
        git(["init", "--initial-branch=main", str(checkout)])
        historical = checkout / "historical.txt"
        historical.write_text("previously tracked\n")
        self.commit(checkout, "Earlier history")
        historical.unlink()
        (checkout / "data.bin").write_bytes(b"before\0\xff")
        (checkout / "obsolete.txt").write_text("old file\n")
        (checkout / "script").write_text("#!/bin/sh\nexit 0\n")
        (checkout / "nested").mkdir()
        (checkout / "nested" / "unchanged.txt").write_text("inherited input\n")
        self.commit(checkout, "Base")
        base = git(["rev-parse", "HEAD"], checkout)
        base_tree = git(["rev-parse", "HEAD^{tree}"], checkout)
        self.original = Workspace(
            str(uuid4()),
            "https://github.com/owner/repo.git",
            "main",
            "main",
            base,
            "viberr/issue-1",
            original,
        )
        replay = root / "replay"
        replay.mkdir()
        self.replay = replace(
            self.original, workspace_id=str(uuid4()), directory=replay
        )
        git(
            ["clone", "--no-hardlinks", str(checkout), str(self.replay.checkout)],
            local=True,
        )
        git(["checkout", "--detach", base], self.replay.checkout)
        git(["checkout", "-b", self.original.branch_name], checkout)
        (checkout / "data.bin").write_bytes(b"after\0\xfd\xfe")
        (checkout / "obsolete.txt").unlink()
        self.commit_candidate()
        script = checkout / "script"
        script.write_text("#!/bin/sh\nexit 1\n")
        script.chmod(0o755)
        (checkout / "new source.txt").write_text("source content\n")
        historical.write_text("previously tracked\n")
        self.commit_candidate()
        self.binding = RetainedCandidate(
            self.original.workspace_id,
            base,
            base_tree,
            git(["rev-parse", "HEAD"], checkout),
            git(["rev-parse", "HEAD^{tree}"], checkout),
            "0" * 64,
        )

    @staticmethod
    def commit(checkout, message):
        git(["add", "-A"], checkout)
        git(
            [
                "-c",
                "user.name=viberr",
                "-c",
                "user.email=runner@localhost",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                message,
            ],
            checkout,
        )

    def commit_candidate(self):
        self.commit(
            self.original.checkout,
            candidate_commit_message(self.original, str(uuid4())),
        )


class RetainedBundleTests(RetainedCandidateFixture):
    def pack_candidate(self, binding):
        commits = git(
            ["rev-list", "--reverse", f"{binding.base_sha}..{binding.head_sha}"],
            self.original.checkout,
        ).splitlines()
        return _read_bundle(self.original, binding, commits, time.monotonic() + 30)

    def test_requires_bounded_canonical_encoding(self):
        payload = b"retained bundle"
        digest = sha256(payload).hexdigest()
        self.assertEqual(decode_bundle(encode_bundle(payload), digest), payload)
        with self.assertRaises(RetainedCandidateError):
            encode_bundle(b"x" * (MAX_BUNDLE_BYTES + 1))
        with self.assertRaises(RetainedCandidateError):
            decode_bundle("A" * (MAX_ENCODED_BUNDLE_BYTES + 1), "0" * 64)
        with self.assertRaises(RetainedCandidateError):
            decode_bundle("YQ=!", "0" * 64)
        with self.assertRaises(RetainedCandidateError):
            decode_bundle(encode_bundle(payload), "0" * 64)

    def test_replay_binding_owns_the_original_run(self):
        replay_run_id = self.replay.workspace_id
        replay = {
            "schema_version": 1,
            "original_run_id": self.original.workspace_id,
            "request_id": str(uuid4()),
            "binding": asdict(self.binding),
            "bundle_digest": "1" * 64,
        }
        self.assertEqual(replay_candidate(replay, replay_run_id), self.binding)
        with self.assertRaises(RetainedCandidateError):
            replay_candidate(replay, self.original.workspace_id)
        with self.assertRaises(RetainedCandidateError):
            replay_candidate({**replay, "original_run_id": str(uuid4())}, replay_run_id)

    def test_rejects_corrupt_pack_or_unexpected_ref(self):
        payload = self.pack_candidate(self.binding)
        validate_bundle(payload, self.binding)
        corrupt = payload[:-1] + bytes([payload[-1] ^ 1])
        unexpected_ref = payload.replace(b" HEAD\n\n", b" refs/heads/remote\n\n", 1)
        for data in (corrupt, unexpected_ref):
            with self.assertRaises(RetainedCandidateError):
                validate_bundle(data, self.binding)

    def test_rejects_slash_credentials_in_shared_intermediate_paths(self):
        checkout = self.original.checkout
        secret = "fixture-path-prefix/fixture-path-suffix"
        git(["reset", "--hard", self.binding.base_sha], checkout)
        for prefix in ("zz-benign-prefix", "fixture-path-prefix"):
            directory = checkout / "nested" / prefix / "fixture-path-suffix"
            directory.mkdir(parents=True)
            (directory / "contents.txt").write_text("Ordinary source content.\n")
        self.commit_candidate()
        (checkout / "data.bin").write_bytes(b"after\0\xfd\xfe")
        for directory in (checkout / "nested").glob("*-prefix/fixture-path-suffix"):
            (directory / "contents.txt").unlink()
            directory.rmdir()
            directory.parent.rmdir()
        self.commit_candidate()
        binding = replace(
            self.binding,
            head_sha=git(["rev-parse", "HEAD"], checkout),
            tree_sha=git(["rev-parse", "HEAD^{tree}"], checkout),
        )
        bundle = self.pack_candidate(binding)
        validate_bundle(bundle, binding)
        for value in (secret, "nested/unchanged.txt"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(
                    RetainedCandidateError, "contains sensitive material"
                ),
            ):
                validate_bundle(bundle, binding, secrets=(value,))


@unittest.skipUnless(
    importlib.util.find_spec("viberr_executor"),
    "Install the native-runtime extra for retained checkout tests.",
)
class RetainedCandidateTests(RetainedCandidateFixture):
    def setUp(self):
        super().setUp()
        checkout = self.original.checkout
        source = CandidateSource.from_git(checkout, self.binding.head_sha)
        self.binding = replace(self.binding, source_digest=source.digest)

    def test_restores_exact_binary_mode_paths_and_history_without_importing_refs(self):
        original_refs = git(["show-ref"], self.original.checkout)
        replay_refs = git(["show-ref"], self.replay.checkout)
        payload = capture_candidate(self.original, self.binding)
        git(["repack", "-a", "-d"], self.original.checkout)
        self.assertEqual(capture_candidate(self.original, self.binding), payload)
        digest = sha256(payload).hexdigest()
        self.assertEqual(payload, decode_bundle(encode_bundle(payload), digest))
        source = restore_candidate(self.replay, self.binding, payload, digest)
        self.assertEqual(source.digest, self.binding.source_digest)
        checkout = self.replay.checkout
        self.assertEqual(git(["rev-parse", "HEAD"], checkout), self.binding.head_sha)
        self.assertEqual(
            git(["rev-list", "--count", f"{self.binding.base_sha}..HEAD"], checkout),
            "2",
        )
        self.assertEqual((checkout / "data.bin").read_bytes(), b"after\0\xfd\xfe")
        self.assertEqual(
            git(
                ["ls-tree", "--format=%(objectmode)", "HEAD", "--", "script"], checkout
            ),
            "100755",
        )
        # Git creates executable files with mode 0777 before the umask is applied.
        probe = self.replay.directory / "executable-probe"
        os.close(os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o777))
        self.assertEqual(
            stat.S_IMODE((checkout / "script").stat().st_mode),
            stat.S_IMODE(probe.stat().st_mode),
        )
        self.assertEqual((checkout / "new source.txt").read_text(), "source content\n")
        self.assertEqual(
            (checkout / "historical.txt").read_text(), "previously tracked\n"
        )
        self.assertEqual(
            (checkout / "nested" / "unchanged.txt").read_text(), "inherited input\n"
        )
        self.assertFalse((checkout / "obsolete.txt").exists())
        self.assertEqual(git(["show-ref"], checkout), replay_refs)
        self.assertEqual(git(["show-ref"], self.original.checkout), original_refs)
        self.assertEqual(git(["status", "--porcelain"], self.original.checkout), "")
        recovered = restore_candidate(self.replay, self.binding, payload, digest)
        self.assertEqual(source, recovered)

    def test_rejects_corrupt_payload_or_unexpected_ref_before_checkout(self):
        payload = capture_candidate(self.original, self.binding)
        digest = sha256(payload).hexdigest()
        unexpected_ref = payload.replace(b" HEAD\n\n", b" refs/heads/remote\n\n", 1)
        corrupt = payload[:-1] + bytes([payload[-1] ^ 1])
        cases = (
            (corrupt, digest),
            (corrupt, sha256(corrupt).hexdigest()),
            (unexpected_ref, sha256(unexpected_ref).hexdigest()),
        )
        for data, sha in cases:
            with self.subTest(digest=sha):
                with self.assertRaises(RetainedCandidateError):
                    restore_candidate(self.replay, self.binding, data, sha)
                self.assertEqual(
                    git(["rev-parse", "HEAD"], self.replay.checkout),
                    self.binding.base_sha,
                )

    def test_rejects_wrong_base_source_or_original_workspace(self):
        payload = capture_candidate(self.original, self.binding)
        digest = sha256(payload).hexdigest()
        for changed in (
            replace(self.binding, base_tree_sha="1" * 40),
            replace(self.binding, source_digest="1" * 64),
            replace(self.binding, workspace_id=str(uuid4())),
        ):
            with self.subTest(binding=changed):
                with self.assertRaises(RetainedCandidateError):
                    restore_candidate(self.replay, changed, payload, digest)
        with self.assertRaises(RetainedCandidateError):
            restore_candidate(self.original, self.binding, payload, digest)
        self.assertEqual(
            git(["rev-parse", "HEAD"], self.replay.checkout), self.binding.base_sha
        )

    def test_capture_requires_the_exact_tree(self):
        with self.assertRaises(RetainedCandidateError):
            capture_candidate(self.original, replace(self.binding, tree_sha="1" * 40))

    def test_rejects_binary_credentials_in_an_intermediate_commit(self):
        secret = "fixture-intermediate-credential"
        location = self.original.checkout / "data.bin"
        content = location.read_bytes()
        # Rebuild the fixture's bounded chain with a transient binary credential.
        git(["reset", "--hard", self.binding.base_sha], self.original.checkout)
        location.write_bytes(b"before\x00" + secret.encode() + b"\xffafter")
        self.commit_candidate()
        location.write_bytes(content)
        self.commit_candidate()
        head = git(["rev-parse", "HEAD"], self.original.checkout)
        source = CandidateSource.from_git(self.original.checkout, head)
        binding = replace(
            self.binding,
            head_sha=head,
            tree_sha=source.tree_sha,
            source_digest=source.digest,
        )
        with self.assertRaisesRegex(
            RetainedCandidateError, "contains sensitive material"
        ):
            capture_candidate(self.original, binding, secrets=[secret])

    def test_rejects_dirty_resume(self):
        bundle = capture_candidate(self.original, self.binding)
        digest = sha256(bundle).hexdigest()
        restore_candidate(self.replay, self.binding, bundle, digest)
        (self.replay.checkout / "data.bin").write_bytes(b"uncommitted drift")
        with self.assertRaisesRegex(RetainedCandidateError, "contains changes"):
            require_restored_candidate(self.replay, self.binding)
        with self.assertRaises(RetainedCandidateError):
            restore_candidate(self.replay, self.binding, bundle, digest)
