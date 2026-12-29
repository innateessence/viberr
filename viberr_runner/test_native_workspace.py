from pathlib import Path
import importlib.util
import tempfile
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from viberr_runner.journal import Journal
from viberr_runner.delivery import DeliveryError
from viberr_runner.native_delivery import NativeDelivery
from viberr_runner.native_validation import CandidateSource
from viberr_runner.policy import ExecutionPolicy
from viberr_runner.native_workspace import (
    NoChange,
    commit_candidate,
    import_files,
    recover_import,
)
from viberr_runner.workspaces import WorkspaceError, WorkspaceManager, git

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import pack, result_manifest, snapshot
    from viberr_executor.contracts import Rejected


@unittest.skipUnless(
    SDK_AVAILABLE and shutil.which("git"),
    "Native workspace tests require the runtime extra and Git",
)
class NativeWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        git(["init", "-b", "main", str(self.source)], local=True)
        (self.source / "old.py").write_text("answer = 1\n")
        (self.source / "obsolete.txt").write_text("tracked deletion\n")
        git(["add", "."], self.source)
        git(
            [
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.test",
                "commit",
                "-m",
                "base",
            ],
            self.source,
        )
        self.run_id = str(uuid4())
        self.manager = WorkspaceManager(
            self.root / "workspaces", trusted_local_root=self.root
        )
        self.workspace = self.manager.prepare(
            self.run_id,
            {
                "repository_url": str(self.source),
                "base_branch": "main",
                "branch_name": "task/example",
            },
        )
        self.journal = Journal(self.root / "journal")
        self.journal.__enter__()
        self.state = self.journal.load()
        self.state["native"] = {}
        self.original = snapshot(self.workspace.checkout)

    def tearDown(self):
        self.journal.__exit__()
        self.temporary.cleanup()

    def test_verified_import_adds_deletes_and_keeps_trusted_git(self):
        result = pack({"new.sh": (0o755, b"#!/bin/sh\nexit 0\n")})
        import_files(
            self.workspace,
            self.original,
            result,
            result_manifest(self.original, result),
            str(uuid4()),
            self.journal,
            self.state,
        )
        self.assertFalse((self.workspace.checkout / "old.py").exists())
        self.assertEqual(
            (self.workspace.checkout / "new.sh").stat().st_mode & 0o777, 0o755
        )
        self.assertEqual(
            git(["rev-parse", "HEAD"], self.workspace.checkout),
            self.workspace.base_revision,
        )

    def test_import_recovers_missing_checkout_between_directory_renames(self):
        result = pack({"new.py": (0o644, b"answer = 2\n")})
        operation = str(uuid4())
        original_rename = __import__("os").rename

        def fail_second(source, target):
            if Path(target) == self.workspace.checkout:
                raise OSError("simulated controller restart")
            original_rename(source, target)

        with patch("viberr_runner.native_workspace.os.rename", side_effect=fail_second):
            with self.assertRaises(OSError):
                import_files(
                    self.workspace,
                    self.original,
                    result,
                    result_manifest(self.original, result),
                    operation,
                    self.journal,
                    self.state,
                )
        self.assertFalse(self.workspace.checkout.exists())
        recover_import(self.workspace.directory, self.journal, self.state)
        self.assertEqual(snapshot(self.workspace.checkout), result)
        self.assertNotIn("import", self.state["native"])

    def test_commit_reconciles_a_lost_response_without_another_commit(self):
        (self.workspace.checkout / "old.py").write_text("answer = 2\n")
        source = snapshot(self.workspace.checkout)
        base_tree = git(["rev-parse", "HEAD^{tree}"], self.workspace.checkout)
        operation = str(uuid4())
        first = commit_candidate(
            self.workspace,
            base_tree=base_tree,
            operation_id=operation,
            journal=self.journal,
            state=self.state,
            source=source,
        )
        second = commit_candidate(
            self.workspace,
            base_tree=base_tree,
            operation_id=operation,
            journal=self.journal,
            state=self.state,
            source=source,
        )
        self.assertEqual(first, second)
        self.assertEqual(
            git(["rev-list", "--count", "HEAD"], self.workspace.checkout), "2"
        )

    def test_empty_tree_never_creates_a_commit(self):
        base_tree = git(["rev-parse", "HEAD^{tree}"], self.workspace.checkout)
        with self.assertRaises(NoChange):
            commit_candidate(
                self.workspace,
                base_tree=base_tree,
                operation_id=str(uuid4()),
                journal=self.journal,
                state=self.state,
                source=self.original,
            )
        self.assertEqual(
            git(["rev-list", "--count", "HEAD"], self.workspace.checkout), "1"
        )

    def test_commit_stages_exact_files_without_ignore_or_filters(self):
        operation = str(uuid4())
        result = pack(
            {
                ".gitignore": (
                    0o644,
                    b"*\n!.gitignore\n!.gitattributes\n!package.lock\n!run*build.sh\n",
                ),
                ".gitattributes": (0o644, b"old.py text eol=lf\n"),
                "old.py": (0o644, b"answer = 2\r\n"),
                "package.lock": (0o644, b"pinned\n"),
                "run\tbuild.sh": (0o755, b"#!/bin/sh\nexit 0\n"),
            }
        )
        import_files(
            self.workspace,
            self.original,
            result,
            result_manifest(self.original, result),
            operation,
            self.journal,
            self.state,
        )
        base_tree = git(["rev-parse", "HEAD^{tree}"], self.workspace.checkout)
        checkout = self.workspace.checkout
        (checkout / ".ignored-secret").write_text("unverified local data")
        with self.assertRaisesRegex(WorkspaceError, "verified candidate"):
            commit_candidate(
                self.workspace,
                base_tree=base_tree,
                operation_id=operation,
                journal=self.journal,
                state=self.state,
                source=result,
            )
        (checkout / ".ignored-secret").unlink()
        commit = commit_candidate(
            self.workspace,
            base_tree=base_tree,
            operation_id=operation,
            journal=self.journal,
            state=self.state,
            source=result,
        )
        exact = CandidateSource.from_git(checkout, commit)
        self.assertEqual(exact.archive, result)
        host = SimpleNamespace(
            workspace=lambda: self.workspace,
            policy=ExecutionPolicy(),
            native={
                "candidate": {
                    "source_digest": exact.digest,
                    "workspace": {
                        "commit_sha": commit,
                        "base_revision": self.workspace.base_revision,
                    },
                },
            },
        )
        delivery = NativeDelivery(host)
        with patch("viberr_runner.native_delivery.verified_validation") as validation:
            with self.assertRaisesRegex(DeliveryError, "Publication tree differs"):
                delivery.verify()
            validation.assert_not_called()

            host.native["candidate"]["workspace"]["tree_sha"] = exact.tree_sha
            delivery.verify()
            validation.assert_called_once_with(host, exact)
            stray = checkout / "ignored-untracked"
            stray.touch()
            with self.assertRaisesRegex(DeliveryError, "uncommitted changes"):
                delivery.verify()
            stray.unlink()
            git(["update-index", "--force-remove", "old.py"], checkout)
            with self.assertRaisesRegex(DeliveryError, "uncommitted changes"):
                delivery.verify()

    def test_import_rejects_a_new_path_ignored_by_either_tree(self):
        from viberr_executor.artifacts import unpack

        checkout = self.workspace.checkout
        files = unpack(self.original)
        for base_ignore, new_ignore in ((b"", b"private.*\n"), (b"private.*\n", b"")):
            with self.subTest(base=base_ignore, candidate=new_ignore):
                (checkout / ".gitignore").write_bytes(base_ignore)
                git(["add", ".gitignore"], checkout)
                old = snapshot(checkout)
                new = pack(
                    {
                        **files,
                        ".gitignore": (0o644, new_ignore),
                        "private.local": (0o644, b"must never be silently committed"),
                    }
                )
                with self.assertRaisesRegex(
                    WorkspaceError, "New source matches"
                ) as error:
                    import_files(
                        self.workspace,
                        old,
                        new,
                        result_manifest(old, new),
                        str(uuid4()),
                        self.journal,
                        self.state,
                    )
                self.assertNotIn("private.local", str(error.exception))
                self.assertNotIn("import", self.state["native"])
                self.assertEqual(snapshot(checkout), old)

    def test_new_native_workspace_refuses_unrelated_remote_branch(self):
        git(["branch", "task/existing"], self.source)
        manager = WorkspaceManager(
            self.root / "strict", trusted_local_root=self.root, require_new_branch=True
        )
        with self.assertRaisesRegex(WorkspaceError, "existing remote task branch"):
            manager.prepare(
                str(uuid4()),
                {
                    "repository_url": str(self.source),
                    "base_branch": "main",
                    "branch_name": "task/existing",
                },
            )

    def test_detached_checkout_creates_task_branch_only_on_acceptance(self):
        run_id = str(uuid4())
        item = {
            "repository_url": str(self.source),
            "base_branch": "main",
            "branch_name": "task/pending",
        }
        workspace = self.manager.prepare(run_id, item, detached=True)
        checkout = workspace.checkout
        self.assertEqual(
            git(["rev-parse", "--symbolic-full-name", "HEAD"], checkout), "HEAD"
        )
        self.assertEqual(git(["branch", "--list", item["branch_name"]], checkout), "")
        self.assertEqual(self.manager.prepare(run_id, item, detached=True), workspace)

        with workspace.locked():
            workspace.start_task_branch()
            workspace.start_task_branch()
        self.assertEqual(
            git(["symbolic-ref", "--short", "HEAD"], checkout), item["branch_name"]
        )
        self.assertEqual(git(["rev-parse", "HEAD"], checkout), workspace.base_revision)

    def test_inventory_mismatch_preserves_original_checkout(self):
        result = pack({"new.py": (0o644, b"answer = 2\n")})
        with self.assertRaises(WorkspaceError):
            import_files(
                self.workspace,
                self.original,
                result,
                {},
                str(uuid4()),
                self.journal,
                self.state,
            )
        self.assertEqual(snapshot(self.workspace.checkout), self.original)

    def test_import_rejects_a_symlink_parent_without_writing_outside_checkout(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.workspace.checkout / "linked").symlink_to(
            outside, target_is_directory=True
        )
        result = pack({"linked/file": (0o644, b"new")})
        with self.assertRaises(Rejected):
            import_files(
                self.workspace,
                self.original,
                result,
                result_manifest(self.original, result),
                str(uuid4()),
                self.journal,
                self.state,
            )
        self.assertFalse((outside / "file").exists())
        self.assertTrue((self.workspace.checkout / "linked").is_symlink())

    def test_import_preserves_a_conflicting_untracked_file(self):
        extra = self.workspace.checkout / "extra"
        extra.write_bytes(b"unrelated")
        result = pack({"extra": (0o644, b"new")})
        with self.assertRaisesRegex(WorkspaceError, "checkout changed"):
            import_files(
                self.workspace,
                self.original,
                result,
                result_manifest(self.original, result),
                str(uuid4()),
                self.journal,
                self.state,
            )
        self.assertEqual(extra.read_bytes(), b"unrelated")
        self.assertEqual(
            (self.workspace.checkout / "old.py").read_bytes(), b"answer = 1\n"
        )

    def test_import_preserves_a_file_to_directory_transition(self):
        result = pack({"old.py/nested": (0o644, b"new")})
        import_files(
            self.workspace,
            self.original,
            result,
            result_manifest(self.original, result),
            str(uuid4()),
            self.journal,
            self.state,
        )
        self.assertEqual(snapshot(self.workspace.checkout), result)

    def test_import_preserves_a_directory_to_file_transition(self):
        path = self.workspace.checkout / "old.py"
        path.unlink()
        path.mkdir()
        (path / "nested").write_bytes(b"old")
        source = snapshot(self.workspace.checkout)
        result = pack({"old.py": (0o644, b"new")})
        import_files(
            self.workspace,
            source,
            result,
            result_manifest(source, result),
            str(uuid4()),
            self.journal,
            self.state,
        )
        self.assertEqual(snapshot(self.workspace.checkout), result)
