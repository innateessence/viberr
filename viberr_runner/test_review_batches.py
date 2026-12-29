from copy import deepcopy
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from . import review_batches
from .backends import BackendInterrupted
from .budgets import BudgetExceeded
from .native_contract import digest
from .processes import current_execution
from .review_batches import (
    MAX_REVIEW_BATCH_BYTES,
    ReviewBatchError,
    ordered_batch_digests,
    plan_review,
    review_plan_summary,
    validate_review_manifest,
    validate_review_plan_summary,
)
from .workspaces import clean_environment


class ReviewBatchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.checkout = Path(directory.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Review Fixture")
        self.git("config", "user.email", "review@fixture.invalid")
        self.git("config", "core.filemode", "true")

    def git(self, *args):
        return subprocess.check_output(
            ["/usr/bin/git", *args], cwd=self.checkout, env=clean_environment()
        )

    def write(self, name, content):
        target = self.checkout / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def commit(self):
        self.git("add", "-A", "--")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD").decode().strip()

    def test_ordered_batch_coverage_rejects_gaps_and_duplicate_digests(self):
        first = {"number": 1, "digest": "a" * 64}
        second = {"number": 2, "digest": "b" * 64}
        self.assertEqual(ordered_batch_digests([first, second]), ["a" * 64, "b" * 64])
        for malformed in (
            [],
            [second],
            [second, first],
            [first, {**second, "number": 3}],
            [first, {**second, "digest": first["digest"]}],
        ):
            with self.subTest(batches=malformed):
                with self.assertRaisesRegex(
                    ReviewBatchError, "coverage is missing or invalid"
                ):
                    ordered_batch_digests(malformed)

    def test_expired_execution_budget_blocks_git_before_launch(self):
        checkpoint = Mock(return_value=True)
        remote_checkpoint = Mock()
        token = current_execution.set(
            (time.monotonic() - 1, checkpoint, remote_checkpoint)
        )
        self.addCleanup(current_execution.reset, token)
        with patch.object(subprocess, "Popen") as launch:
            with self.assertRaisesRegex(BudgetExceeded, "exhausted its active budget"):
                review_batches.require_review_checkout(
                    self.checkout, "a" * 40, "b" * 40
                )
        launch.assert_not_called()
        checkpoint.assert_called_once_with()
        remote_checkpoint.assert_not_called()

    def test_local_shutdown_interrupts_silent_git_read_and_reaps_child(self):
        checkpoint = Mock(side_effect=(True, True, False))
        remote_checkpoint = Mock()
        token = current_execution.set(
            (time.monotonic() + 10, checkpoint, remote_checkpoint)
        )
        self.addCleanup(current_execution.reset, token)
        original_spawn = subprocess.Popen
        children = []

        def stalled_git(_command, **kwargs):
            child = original_spawn(
                [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs
            )
            children.append(child)
            return child

        with patch.object(subprocess, "Popen", side_effect=stalled_git):
            with self.assertRaisesRegex(
                BackendInterrupted, "interrupted by execution controls"
            ):
                review_batches.require_review_checkout(
                    self.checkout, "a" * 40, "b" * 40
                )
        self.assertEqual(len(children), 1)
        self.assertLess(children[0].returncode, 0)
        self.assertTrue(children[0].stdout.closed)
        remote_checkpoint.assert_not_called()

    def test_small_change_keeps_one_ordinary_review_with_exact_text(self):
        self.write("codec.kt", b"val one = 1\r\nval two = 2")
        base = self.commit()
        self.write("codec.kt", b"val one = 1\r\nval two = 3")
        head = self.commit()
        tree = self.git("rev-parse", "HEAD^{tree}").decode().strip()
        result = plan_review(self.checkout, base, head, tree_sha=tree)
        self.assertEqual(result.paths, ("codec.kt",))
        self.assertEqual(result.batches[0].paths, ("codec.kt",))
        self.assertEqual(result.single_diff, result.batches[0].diff)
        self.assertTrue(
            result.single_diff["patch"].startswith("diff --git a/codec.kt b/codec.kt\n")
        )
        self.assertIn(
            " val one = 1\r\n-val two = 2\n\\ No newline at end of file\n",
            result.single_diff["patch"],
        )
        self.assertIn(
            "+val two = 3\n\\ No newline at end of file\n", result.single_diff["patch"]
        )
        summary = review_plan_summary(result.manifest)
        self.assertFalse(summary["requires_synthesis"])
        self.assertEqual(summary["manifest_digest"], result.manifest_digest)
        self.assertEqual(summary["paths_digest"], digest(["codec.kt"]))
        self.assertEqual(validate_review_plan_summary(summary), summary)
        self.assertEqual(plan_review(self.checkout, base, head), result)

    def test_inventory_records_edits_renames_deletions_modes_and_quoted_paths(self):
        old_path = "scripts/old\tfile.txt"
        new_path = "renamed\nspace é.txt"
        lines = [f"unchanged line {index:02}\n".encode() for index in range(25)]
        self.write(old_path, b"".join(lines))
        removed = self.write(
            "removed.txt", b"This content must be reviewed on deletion.\n"
        )
        script = self.write("tool.sh", b"#!/bin/sh\nprintf hello\n")
        base = self.commit()
        (self.checkout / old_path).unlink()
        lines[10] = b"review-visible moved edit\n"
        self.write(new_path, b"".join(lines))
        removed.unlink()
        script.chmod(0o755)
        self.write("new empty.txt", b"")
        head = self.commit()
        result = plan_review(self.checkout, base, head)
        self.assertEqual(
            result.paths,
            ("new empty.txt", "removed.txt", new_path, old_path, "tool.sh"),
        )
        self.assertEqual(
            [entry["status"] for entry in result.manifest["files"]],
            ["A", "D", "R", "M"],
        )
        move = result.manifest["files"][2]
        self.assertEqual((move["old_path"], move["new_path"]), (old_path, new_path))
        self.assertNotEqual(move["old_oid"], move["new_oid"])
        patch_text = result.single_diff["patch"]
        self.assertIn('rename from "scripts/old\\tfile.txt"', patch_text)
        self.assertIn('rename to "renamed\\nspace \\u00e9.txt"', patch_text)
        self.assertIn("+review-visible moved edit", patch_text)
        self.assertIn("-This content must be reviewed on deletion.", patch_text)
        self.assertIn("old mode 100644\nnew mode 100755", patch_text)

    def test_attributes_and_external_diff_cannot_hide_candidate_text(self):
        self.write(".gitattributes", b"*.txt -diff\n*.data diff=fixture\n")
        self.write("hidden.txt", b"old\n")
        self.write("converted.data", b"old\n")
        base = self.commit()
        self.write("hidden.txt", b"new ignored by attributes\n")
        self.write("converted.data", b"new ignored by converter\n")
        head = self.commit()
        marker = self.checkout / "external-ran"
        command = self.write("external.sh", f"#!/bin/sh\ntouch '{marker}'\n".encode())
        command.chmod(0o755)
        self.git("config", "diff.external", str(command))
        self.git("config", "diff.fixture.command", str(command))
        self.git("config", "diff.fixture.textconv", str(command))
        with patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": str(command)}):
            result = plan_review(self.checkout, base, head)
        self.assertFalse(marker.exists())
        self.assertIn("+new ignored by attributes", result.single_diff["patch"])
        self.assertIn("+new ignored by converter", result.single_diff["patch"])

    def test_large_single_file_keeps_every_hunk_and_splits_an_oversized_hunk(self):
        before = [f"baseline-{index:04d}\n".encode() for index in range(920)]
        self.write("codec.kt", b"".join(before))
        base = self.commit()
        after = before.copy()
        changes = {}
        for index in (*range(100, 330), *range(440, 650), *range(860, 918, 15)):
            changes[index] = f"changed-{index:04d}-".encode() + b"x" * 840 + b"\n"
            after[index] = changes[index]
        self.write("codec.kt", b"".join(after))
        head = self.commit()
        result = plan_review(self.checkout, base, head)
        self.assertGreater(len(result.batches), 2)
        self.assertIsNone(result.single_diff)
        self.assertTrue(review_plan_summary(result.manifest)["requires_synthesis"])
        for batch in result.batches:
            self.assertLessEqual(
                len(batch.diff["patch"].encode()), MAX_REVIEW_BATCH_BYTES
            )
            self.assertEqual(batch.paths, ("codec.kt",))
        sections = result.manifest["files"][0]["sections"]
        distributed = [
            key for batch in result.batches for key in batch.descriptor["sections"]
        ]
        self.assertEqual(distributed, [section["id"] for section in sections])
        self.assertEqual(validate_review_manifest(result.manifest), result.manifest)
        patch_text = "".join(batch.diff["patch"] for batch in result.batches)
        for change in changes.values():
            self.assertEqual(patch_text.count("+" + change.decode()), 1)

    def test_verified_binary_move_delete_and_mode_change_use_only_base_evidence(self):
        wrapper = b"PK\x03\x04\x00wrapper-fixture-bytes"
        duplicate = b"\x00some-other-binary-content"
        old_wrapper = self.write("gradle/wrapper/gradle-wrapper.jar", wrapper)
        old_binary = self.write("removed.bin", duplicate)
        mode_change = self.write("tool.bin", b"\x00tool")
        base = self.commit()
        old_wrapper.unlink()
        self.write("shared/wrapper.cache", wrapper)
        old_binary.unlink()
        mode_change.chmod(0o755)
        head = self.commit()
        result = plan_review(self.checkout, base, head)
        self.assertEqual(len(result.batches), 1)
        entries = {entry["old_path"]: entry for entry in result.manifest["files"]}
        binary = entries["gradle/wrapper/gradle-wrapper.jar"]
        self.assertEqual(binary["new_path"], "shared/wrapper.cache")
        self.assertEqual(binary["old_oid"], binary["new_oid"])
        self.assertEqual(
            binary["binary"],
            {
                "sha256": hashlib.sha256(wrapper).hexdigest(),
                "size": len(wrapper),
                "provenance": "trusted-base-blob",
            },
        )
        self.assertEqual(entries["removed.bin"]["status"], "D")
        self.assertEqual(entries["tool.bin"]["new_mode"], "100755")
        self.assertIn(binary["binary"]["sha256"], result.single_diff["patch"])
        self.assertNotIn("wrapper-fixture-bytes", result.single_diff["patch"])

    def test_new_or_changed_wrapper_cannot_attest_its_own_checksum(self):
        self.write("readme.md", b"fixture\n")
        base = self.commit()
        wrapper = "gradle/wrapper/gradle-wrapper.jar"
        payload = b"PK\x03\x04\x00new-wrapper"
        self.write(wrapper, payload)
        self.write(
            "gradle/wrapper/gradle-wrapper.properties",
            (
                "distributionSha256Sum=" + hashlib.sha256(payload).hexdigest() + "\n"
            ).encode(),
        )
        head = self.commit()
        with self.assertRaisesRegex(
            ReviewBatchError, "gradle-wrapper.jar lacks trusted byte provenance"
        ):
            plan_review(self.checkout, base, head)
        self.write(wrapper, b"PK\x03\x04\x00changed-wrapper")
        changed = self.commit()
        with self.assertRaisesRegex(ReviewBatchError, "lacks trusted byte provenance"):
            plan_review(self.checkout, head, changed)

    def test_copy_of_opaque_bytes_requires_independent_provenance(self):
        content = b"PK\x03\x04\x00wrapper-fixture-bytes"
        self.write("gradle/wrapper/gradle-wrapper.jar", content)
        base = self.commit()
        self.write("other/wrapper.cache", content)
        head = self.commit()
        with self.assertRaisesRegex(
            ReviewBatchError, "wrapper.cache lacks trusted byte provenance"
        ):
            plan_review(self.checkout, base, head)

    def test_oversized_rename_candidates_use_exact_matching_and_keep_both_endpoints(
        self,
    ):
        old = self.write("moved-from.txt", b"baseline\n" * 1000)
        base = self.commit()
        old.unlink()
        self.write("moved-to.txt", b"baseline changed\n" + b"baseline\n" * 999)
        head = self.commit()
        with (
            patch.object(review_batches, "MAX_INEXACT_RENAME_BYTES", 1024),
            patch.object(review_batches, "_git", wraps=review_batches._git) as git,
        ):
            result = plan_review(self.checkout, base, head)
        diff_args = next(
            call.args for call in git.call_args_list if call.args[1] == "diff-tree"
        )
        self.assertIn("--find-renames=100%", diff_args)
        self.assertEqual(result.paths, ("moved-from.txt", "moved-to.txt"))
        self.assertEqual(
            [entry["status"] for entry in result.manifest["files"]], ["D", "A"]
        )
        self.assertEqual(result.single_diff["patch"].count("-baseline\n"), 1000)
        self.assertEqual(result.single_diff["patch"].count("+baseline\n"), 999)
        self.assertIn("+baseline changed\n", result.single_diff["patch"])

    def test_oversized_deleted_blob_is_rejected_before_loading_its_content(self):
        old = self.write("removed.txt", b"x" * 4096)
        base = self.commit()
        old_oid = self.git("rev-parse", "HEAD:removed.txt").decode().strip()
        old.unlink()
        self.write("replacement.txt", b"replacement\n")
        head = self.commit()
        with (
            patch.object(review_batches, "MAX_REVIEW_SOURCE_BYTES", 1024),
            patch.object(review_batches, "MAX_INEXACT_RENAME_BYTES", 1024),
            patch.object(review_batches, "_git", wraps=review_batches._git) as git,
        ):
            with self.assertRaisesRegex(
                ReviewBatchError, "exceeds the bounded review source limit"
            ):
                plan_review(self.checkout, base, head)
        commands = [call.args[1:] for call in git.call_args_list]
        self.assertIn(("cat-file", "-s", old_oid), commands)
        self.assertNotIn(("cat-file", "blob", old_oid), commands)
        diff_args = next(command for command in commands if command[0] == "diff-tree")
        self.assertIn("--find-renames=100%", diff_args)

    def test_split_sections_preserve_both_sides_and_no_final_newline(self):
        before = b"old first " + b"d" * 60000 + b"\nold final " + b"x" * 60000
        after = b"new first " + b"a" * 60000 + b"\nnew final " + b"y" * 60000
        self.write("codec.txt", before)
        base = self.commit()
        self.write("codec.txt", after)
        head = self.commit()
        result = plan_review(self.checkout, base, head)
        self.assertEqual(len(result.batches), 2)
        marker = review_batches.NO_NEWLINE
        self.assertTrue(result.batches[0].diff["patch"].encode().endswith(marker))
        sides = {b"-": [], b"+": []}
        for batch in result.batches:
            side = None
            for line in batch.diff["patch"].encode().splitlines(keepends=True):
                if line[:1] in sides and not line.startswith((b"--- ", b"+++ ")):
                    side = sides[line[:1]]
                    side.append(line[1:])
                elif line == marker:
                    self.assertIsNotNone(side)
                    side[-1] = side[-1][:-1]
        self.assertEqual(b"".join(sides[b"-"]), before)
        self.assertEqual(b"".join(sides[b"+"]), after)

    def test_multiline_credentials_in_original_old_and_new_text_block_review(self):
        self.write("text.txt", b"plain\n")
        clean = self.commit()
        self.write("text.txt", b"Authorization:\n  Bearer " + b"a" * 24 + b"\n")
        credential = self.commit()
        self.write("text.txt", b"removed\n")
        cleaned = self.commit()
        for base, head in ((clean, credential), (credential, cleaned)):
            with self.subTest(base=base, head=head):
                with self.assertRaisesRegex(
                    ReviewBatchError, "possible credential material"
                ):
                    plan_review(self.checkout, base, head)

    def test_whitespace_only_and_unsafe_display_paths_block_review(self):
        self.write("readme.md", b"fixture\n")
        base = self.commit()
        for name in (
            "dir/ \t\n",
            "modified\u202e.py",
            "modified\u0085.py",
            "modified\u061c.py",
        ):
            with self.subTest(name=name):
                path = self.write(name, b"fixture\n")
                head = self.commit()
                with self.assertRaisesRegex(
                    ReviewBatchError, "unsafe or unsupported path"
                ):
                    plan_review(self.checkout, base, head)
                path.unlink()

    def test_manifest_and_summary_tampering_cannot_remove_sections_or_reuse_a_candidate(
        self,
    ):
        self.write("old.txt", b"one\n")
        base = self.commit()
        self.write("old.txt", b"two\n")
        self.write("added.txt", b"added\n")
        head = self.commit()
        result = plan_review(self.checkout, base, head)
        tampered = deepcopy(result.manifest)
        tampered["files"].pop()
        with self.assertRaisesRegex(ReviewBatchError, "omit, duplicate or reorder"):
            validate_review_manifest(tampered)
        tampered = deepcopy(result.manifest)
        tampered["files"][1]["sections"][0]["old_range"] = None
        tampered["files"][1]["sections"][0]["new_range"] = None
        with self.assertRaisesRegex(ReviewBatchError, "ranges are missing"):
            validate_review_manifest(tampered)
        summary = review_plan_summary(result.manifest)
        summary["batches"][0]["number"] = True
        with self.assertRaisesRegex(ReviewBatchError, "summary is missing or invalid"):
            validate_review_plan_summary(summary)
        self.write("old.txt", b"three\n")
        changed = self.commit()
        with self.assertRaisesRegex(ReviewBatchError, "tree differs"):
            plan_review(
                self.checkout, base, changed, tree_sha=result.manifest["tree_sha"]
            )
        changed_plan = plan_review(self.checkout, base, changed)
        self.assertNotEqual(changed_plan.manifest_digest, result.manifest_digest)
        self.assertNotEqual(
            changed_plan.batches[0].descriptor["digest"],
            result.batches[0].descriptor["digest"],
        )

    def test_truncated_git_inventory_patch_or_blob_fail_closed(self):
        content = b"unchanged\n" * 30
        self.write("one.txt", b"old\n" + content + b"before\n")
        self.write("two.txt", b"remove\n")
        base = self.commit()
        self.write("one.txt", b"new\n" + content + b"after\n")
        (self.checkout / "two.txt").unlink()
        head = self.commit()
        original_git = review_batches._git
        for command, expected in (
            ("diff-tree", "inventory is empty, incomplete"),
            ("diff", "patch was incomplete"),
            ("cat-file", "blob differs"),
        ):
            with self.subTest(command=command):

                def incomplete(checkout, *args, **kwargs):
                    output = original_git(checkout, *args, **kwargs)
                    if args[0] != command:
                        return output
                    if command == "diff-tree":
                        return output[
                            : output.index(b"\x00", output.index(b"\x00") + 1) + 1
                        ]
                    if command == "diff":
                        return output[
                            : output.index(b"\n@@ -", output.index(b"\n@@ -") + 1) + 1
                        ]
                    return output[:-1] if args[1] == "blob" else output

                with patch.object(review_batches, "_git", side_effect=incomplete):
                    with self.assertRaisesRegex(ReviewBatchError, expected):
                        plan_review(self.checkout, base, head)

    def test_dense_text_and_credential_like_input_are_rejected_before_prompting(self):
        self.write("text.txt", b"plain\n")
        base = self.commit()
        self.write("text.txt", b"\n" * (review_batches.MAX_REVIEW_TEXT_LINES + 1))
        head = self.commit()
        with self.assertRaisesRegex(ReviewBatchError, "byte or line input limit"):
            plan_review(self.checkout, base, head)
        self.write("text.txt", b"test " + b"ghp_" + b"x" * 36 + b"\n")
        token = self.commit()
        with self.assertRaisesRegex(ReviewBatchError, "possible credential material"):
            plan_review(self.checkout, base, token)
