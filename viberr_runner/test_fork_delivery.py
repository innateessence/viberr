from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .delivery import DeliveryError, DeliveryUnknown, SupervisorGit
from .journal import Journal
from .merge_github import MergeGitHub, exact_pull, merged_observation
from .native_contract import (
    NativeContractError,
    profile_reference,
    validation_intent,
    validation_result,
    workspace_identity,
)
from .native_delivery import NativeDelivery
from .native_evidence import validate_native_evidence
from .native_github import NativeGitHub, preflight_repository
from .native_lifecycle import NativeLifecycle
from .native_validation import CandidateSource, ValidationRunner
from .native_workspace import candidate_commit_message
from .processes import ProcessTracker, current_tracker
from .publication_acceptance import (
    frozen_upstream_owner,
    observe_pull,
    pulls_for_branch,
)
from .recovery import ReconciliationRequired
from .test_native_delivery import Host
from .test_native_lifecycle import Executor
from .workspaces import WorkspaceManager, git


UPSTREAM = "https://github.com/owner/repo.git"
FORK = "https://github.com/contributor/repo-fork.git"
SELECTION = {"repository": "contributor/repo-fork", "repository_id": 23, "owner_id": 7}


class LocalGit(SupervisorGit):
    def __init__(self, routes, commands, *, token, read_only=False, read=None):
        super().__init__(
            token=token, trusted_local=True, read_only=read_only, read=read
        )
        self.routes = routes
        self.commands = commands

    def command(
        self, arguments, repository_url, directory, cwd=None, *, on_launch=None
    ):
        self.commands.append((repository_url, arguments, self.read_only))
        target = self.routes[repository_url].as_uri()
        arguments = [
            target if value == repository_url else value for value in arguments
        ]
        return super().command(
            arguments, repository_url, directory, cwd, on_launch=on_launch
        )


@unittest.skipUnless(
    importlib.util.find_spec("viberr_executor"),
    "executor SDK required for independent validation evidence",
)
class ForkDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        seed = self.root / "seed"
        git(["init", "--initial-branch=main", str(seed)])
        workflows = seed / ".github/workflows"
        workflows.mkdir(parents=True)
        (workflows / "existing.yml").write_text("name: Fixture\n")
        (seed / "test_private_old.py").write_text("# Fixture\n")
        (seed / "private_notes.md").write_text("Ignored in public prose.\n")
        git(["add", ".github", "test_private_old.py", "private_notes.md"], seed)
        self.commit(seed, "Base", "base\n")
        self.upstream = self.root / "upstream.git"
        self.fork = self.root / "fork.git"
        git(["clone", "--bare", str(seed), str(self.upstream)], local=True)
        git(["clone", "--bare", str(self.upstream), str(self.fork)], local=True)
        git(["checkout", "-b", "task/native"], seed)
        self.commit(seed, "Unrelated upstream branch", "unrelated upstream change\n")
        git(["push", str(self.upstream), "refs/heads/task/native"], seed, local=True)
        receive = self.upstream / "hooks" / "pre-receive"
        receive.write_text("#!/bin/sh\nexit 1\n")
        receive.chmod(0o700)
        self.base = git(["rev-parse", "HEAD"], self.upstream)
        git(["update-ref", "refs/heads/fork-default", self.base], self.fork)
        git(["symbolic-ref", "HEAD", "refs/heads/fork-default"], self.fork)
        self.original_upstream = self.refs(self.upstream)
        self.original_fork = self.refs(self.fork)
        self.commands = []
        self.requests = []
        self.pulls = []
        self.lose_create = False
        self.upstream_metadata = {
            "id": 17,
            "full_name": "owner/repo",
            "html_url": UPSTREAM.removesuffix(".git"),
            "owner": {"id": 1},
            "default_branch": "main",
            "archived": False,
            "disabled": False,
            "permissions": {"push": False},
        }
        self.fork_metadata = {
            "id": 23,
            "full_name": SELECTION["repository"],
            "html_url": FORK.removesuffix(".git"),
            "owner": {"id": 7},
            "default_branch": "fork-default",
            "archived": False,
            "disabled": False,
            "permissions": {"push": True},
            "fork": True,
            "parent": deepcopy(self.upstream_metadata),
        }
        self.host = Host()
        self.host.read = lambda key, operation: operation()
        self.grant = {
            "credential": {"id": 5, "version": 4},
            "material": {"secret": "fixture-token"},
        }
        self.host.secret = Mock(return_value=self.grant)
        self.host.snapshot = {
            "fork": {**SELECTION, "repository_id": None, "owner_id": None},
            "effective": {"repository_credential_id": 5},
            "credential_references": [{"id": 5, "secret_version": 4}],
        }
        checkout_transport = self.transport(token="fixture-token", read_only=True)
        manager = WorkspaceManager(self.root / "workspaces", require_new_branch=True)
        NativeLifecycle.require_new_fork_branch(
            checkout_transport, SELECTION, "task/native", manager.directory
        )
        manager.remote_git = lambda arguments: checkout_transport.command(
            arguments, UPSTREAM, self.root
        )
        self.host.workspace_value = manager.prepare(
            self.host.run_id,
            {
                "repository_url": UPSTREAM,
                "base_branch": "main",
                "branch_name": "task/native",
            },
            start_from_base=True,
        )
        self.assertEqual(
            git(["rev-parse", "HEAD"], self.host.workspace().checkout), self.base
        )
        git(
            ["mv", "test_private_old.py", "test_private_new.py"],
            self.host.workspace().checkout,
        )
        git(["rm", "private_notes.md"], self.host.workspace().checkout)
        self.commit(
            self.host.workspace().checkout,
            candidate_commit_message(self.host.workspace(), str(uuid4())),
            "tested change\n",
        )
        self.head = git(["rev-parse", "HEAD"], self.host.workspace().checkout)
        candidate = CandidateSource.from_git(self.host.workspace().checkout, self.head)
        self.workspace = self.host.native["candidate"]["workspace"]
        self.workspace.update(
            base_revision=self.base,
            commit_sha=self.head,
            tree_sha=candidate.tree_sha,
            fork=deepcopy(SELECTION),
        )
        self.host.native["candidate"]["source_digest"] = candidate.digest
        self.host.native["context"]["document"]["repository"]["fork"] = deepcopy(
            SELECTION
        )
        self.host.native["repository_at_checkout"] = {"default_branch": "main"}
        self.save_validation(candidate)
        provider = patch.object(
            NativeGitHub, "request", autospec=True, side_effect=self.provider_request
        )
        transport = patch(
            "viberr_runner.native_delivery.SupervisorGit", side_effect=self.transport
        )
        provider.start()
        transport.start()
        self.addCleanup(provider.stop)
        self.addCleanup(transport.stop)
        journal = Journal(self.root / "journal")
        journal.__enter__()
        self.addCleanup(journal.__exit__)
        self.host.state.update(journal.load(), native=self.host.native, runner_id=1)
        self.host.save = lambda: journal.save(self.host.state)
        token = current_tracker.set(ProcessTracker(journal, self.host.state))
        self.addCleanup(current_tracker.reset, token)

    def save_validation(self, candidate):
        from viberr_executor.validation_profile import (
            STDLIB_PROFILE_ID,
            ValidationProfile,
        )

        full = ValidationProfile("sha256:" + "b" * 64, "sha256:" + "c" * 64, "a" * 64)
        profile = full.for_recipe(STDLIB_PROFILE_ID)
        executor = Executor(full)
        executor.profiles.extend(profile.executor_profiles())
        self.host.policy = replace(
            self.host.policy, validation_profile=profile.profile_id
        )
        self.host.native["context"]["document"].update(
            validation_profile=profile_reference(profile),
            runtime_binding_digest=executor.identity()["binding_digest"],
        )
        validator = ValidationRunner(executor)
        attempt = str(uuid4())
        session = validator.prepare(
            run_id=self.host.run_id,
            attempt_id=attempt,
            source=candidate,
            profile=profile,
            policy=self.host.policy,
            deadline=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
        )
        intent = validation_intent(
            **self.host.context_binding(),
            session=session,
            workspace_id=self.host.workspace_id,
        )
        intent_id = self.host.intent(intent, f"validation-intent:{attempt}")
        validator.start(session)
        observed = validator.status(session)
        result = validation_result(
            intent_id=intent_id,
            session=session,
            operations=validator.reconcile(session)["operations"],
            result=observed,
        )
        result_id = self.host.artifact(
            "native_validation", result, f"validation-result:{attempt}"
        )
        self.host.native["validation"] = {
            "session": session,
            "intent_id": intent_id,
            "result_id": result_id,
            "evidence": observed["validation"],
        }

    def transport(self, **kwargs):
        self.assertEqual(kwargs["token"], "fixture-token")
        return LocalGit(
            {UPSTREAM: self.upstream, FORK: self.fork}, self.commands, **kwargs
        )

    def commit(self, checkout, message, content):
        (checkout / "answer.txt").write_text(content)
        git(["add", "answer.txt"], checkout)
        git(
            [
                "-c",
                "user.name=viberr",
                "-c",
                "user.email=runner@localhost",
                "commit",
                "-m",
                message,
            ],
            checkout,
        )

    def refs(self, repository):
        return git(
            ["for-each-ref", "--format=%(refname) %(objectname)"], repository
        ).splitlines()

    def provider_request(self, client, method, endpoint, payload=None):
        self.requests.append((method, endpoint, payload))
        path = urlsplit(endpoint)
        if method == "GET":
            if path.path == "/repositories/17":
                return deepcopy(self.upstream_metadata)
            if path.path.casefold() in {
                "/repositories/23",
                "/repos/contributor/repo-fork",
            }:
                return deepcopy(self.fork_metadata)
            if path.path == "/repos/owner/repo/git/ref/heads/main":
                return {
                    "ref": "refs/heads/main",
                    "object": {"type": "commit", "sha": self.base},
                }
            if path.path == "/repos/owner/repo/pulls":
                self.assertEqual(
                    parse_qs(path.query),
                    {
                        "state": ["all"],
                        "head": ["contributor:task/native"],
                        "base": ["main"],
                        "per_page": ["100"],
                    },
                )
                return deepcopy(self.pulls)
            if path.path == "/repos/owner/repo/pulls/19":
                return deepcopy(self.pulls[0])
        self.assertFalse(client.read_only)
        self.assertEqual((method, path.path), ("POST", "/repos/owner/repo/pulls"))
        self.assertEqual(payload["head"], "contributor:task/native")
        self.assertEqual(payload["head_repo"], "repo-fork")
        self.assertEqual(payload["base"], "main")
        self.pulls.append(
            {
                "number": 19,
                "html_url": "https://github.com/owner/repo/pull/19",
                "state": "open",
                "draft": False,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "body": payload["body"],
                "base": {
                    "repo": deepcopy(self.upstream_metadata),
                    "ref": payload["base"],
                },
                "head": {
                    "repo": deepcopy(self.fork_metadata),
                    "ref": "task/native",
                    "sha": git(["rev-parse", "refs/heads/task/native"], self.fork),
                },
            }
        )
        if self.lose_create:
            raise DeliveryUnknown("Lost controlled PR response")
        return deepcopy(self.pulls[-1])

    def step(self):
        return NativeDelivery(self.host).step()

    def assert_upstream_unchanged(self):
        self.assertEqual(self.refs(self.upstream), self.original_upstream)
        self.assertEqual(
            [
                (args[0], read_only)
                for url, args, read_only in self.commands
                if url == UPSTREAM
            ],
            [("clone", True)],
        )

    def test_fork_ref_and_upstream_pr_reconcile_after_both_acknowledgements_are_lost(
        self,
    ):
        push = LocalGit.push_once

        def lose_push(transport, *args, **kwargs):
            push(transport, *args, **kwargs)
            raise DeliveryUnknown("Lost controlled push response")

        with (
            patch.object(LocalGit, "push_once", lose_push),
            self.assertRaises(ReconciliationRequired),
        ):
            self.step()
        self.assertEqual(self.step(), "continue")
        self.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.step()
        publication = deepcopy(self.host.native["delivery"])
        self.pulls[0]["state"] = "closed"
        self.fork_metadata.update(archived=True, permissions={})
        self.upstream_metadata.update(archived=True)
        attempt = self.host.native["validation"]["session"]["attempt_id"]
        self.host.native["metadata"][f"validation-result:{attempt}"][
            "acknowledged"
        ] = False
        git(["update-ref", "-d", "refs/heads/task/native"], self.fork)
        with patch.object(
            self.host, "checkpoint", side_effect=AssertionError("unexpected write")
        ):
            self.assertEqual(self.step(), "continue")
            self.assertEqual(self.step(), "continue")
        verified = self.host.records["verified-delivery"][1]
        self.assertEqual(
            validate_native_evidence(verified)["workspace"]["fork"], SELECTION
        )
        self.assertEqual(verified["delivery"]["pull_request"]["repository_id"], 17)
        self.assertEqual(verified["delivery"]["pushed_sha"], self.head)
        self.assertEqual(
            self.host.native["delivery"]["publication_id"],
            publication["publication_id"],
        )
        self.assertEqual(len(self.pulls), 1)
        body = self.pulls[0]["body"]
        self.assertIn("Python unittest suite", body)
        self.assertIn(
            "Added 1 Python test file. Removed 1 documentation file and 1 Python test file.",
            body,
        )
        self.assertNotIn("test_private_", body)
        self.assertNotIn("private_notes", body)
        self.assertIn("GitHub Actions workflows exist on the pinned base", body)
        self.assertIn("No GitHub Actions result was verified", body)
        self.assertEqual(body.count("<!-- viberr-publication:"), 1)
        self.assertEqual(self.refs(self.fork), self.original_fork)
        self.assertEqual(
            [url for url, args, _ in self.commands if args[0] == "push"], [FORK]
        )
        self.assert_upstream_unchanged()

    def test_missing_or_mismatched_fixed_check_blocks_push_and_pr_creation(self):
        native = self.host.native
        attempt = native["validation"]["session"]["attempt_id"]
        result = native["metadata"][f"validation-result:{attempt}"]
        payload = result["payload"]
        for record, change in (
            (result, {"acknowledged": False}),
            (payload, {"checks": []}),
            (payload, {"source_digest": "0" * 64}),
            (payload["checks"][0]["receipt"], {"operation_id": str(uuid4())}),
            (native["context"]["document"], {"validation_profile": {}}),
        ):
            with (
                self.subTest(fields=list(change)),
                patch.dict(record, change),
                self.assertRaisesRegex(
                    DeliveryError, "complete independent validation"
                ),
            ):
                self.step()
        self.assertEqual(self.refs(self.fork), self.original_fork)
        self.assertFalse(self.pulls)
        self.assertEqual(self.step(), "continue")
        with (
            patch.dict(payload, tree_sha=self.base),
            self.assertRaisesRegex(DeliveryError, "complete independent validation"),
        ):
            self.step()
        self.assertFalse(self.pulls)
        self.assertFalse(native["delivery"].get("create_dispatched"))
        self.assertEqual(self.step(), "continue")
        self.assertEqual(len(self.pulls), 1)

    def test_issue_without_confirmed_scope_uses_safe_non_closing_reference(self):
        self.host.run["item"].update(
            source="github", issue_number=42, github_repository_id=17
        )
        self.host.native["context"]["document"]["source"].update(
            issue_number=42,
            repository_id=17,
            title="Close #99 @outsiders",
            url="https://example.invalid/private",
        )
        self.assertEqual(self.step(), "continue")
        self.assertEqual(self.step(), "continue")
        body = self.pulls[0]["body"]
        self.assertEqual(body.splitlines()[0], "Refs #42")
        self.assertIn(
            "Confirm that the change satisfies the complete issue scope.", body
        )
        for value in ("#99", "@outsiders", "https://", "answer.txt", "Fixes #"):
            self.assertNotIn(value, body)

    def test_fork_preflight_accepts_read_only_upstream_and_rejects_wrong_authority(
        self,
    ):
        project = {
            "repository_url": UPSTREAM,
            "source_policy": {"repository_id": 17, "owner_id": 1},
            "fork": {
                "repository": "Contributor/Repo-Fork",
                "repository_id": None,
                "owner_id": None,
            },
        }
        self.assertEqual(preflight_repository(self.grant, project)["fork"], SELECTION)
        for invalid in (
            {"fork": False},
            {"owner": {"id": 9}},
            {"full_name": "other/repo"},
            {"parent": {"id": 27, "full_name": "owner/repo", "owner": {"id": 1}}},
            {"parent": {"id": 17, "full_name": "owner/repo", "owner": {"id": 9}}},
            {"default_branch": "task/native"},
            {"archived": True},
            {"disabled": True},
            {"permissions": {"push": 1}},
        ):
            with (
                self.subTest(invalid=invalid),
                patch.dict(self.fork_metadata, invalid),
                self.assertRaises(DeliveryError),
            ):
                self.step()
        self.assertEqual(self.refs(self.fork), self.original_fork)
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()

    def test_upstream_default_and_unavailable_upstream_block_publication(self):
        self.host.native["repository_at_checkout"] = {
            "default_branch": "task/native",
            "owner_id": 1,
        }
        with (
            patch.dict(self.upstream_metadata, default_branch="task/native"),
            self.assertRaisesRegex(DeliveryError, "upstream default"),
        ):
            self.step()
        self.host.native.pop("repository_at_checkout")
        with (
            patch.dict(self.upstream_metadata, archived=True),
            self.assertRaisesRegex(DeliveryError, "unavailable"),
        ):
            self.step()
        self.assertEqual(self.refs(self.fork), self.original_fork)
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()

    def test_task_ref_lease_rejects_concurrent_fork_head_without_touching_upstream(
        self,
    ):
        def replace_ref():
            git(["update-ref", "refs/heads/task/native", self.base], self.fork)
            return True

        with patch.object(
            self.host, "publication_dispatch_checkpoint", side_effect=replace_ref
        ):
            with self.assertRaisesRegex(ReconciliationRequired, "Push outcome"):
                self.step()
        self.assertEqual(
            git(["rev-parse", "refs/heads/task/native"], self.fork), self.base
        )
        self.assertIn(
            "--force-with-lease=refs/heads/task/native:", self.commands[-1][1]
        )
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()

    def test_create_requires_fork_ref_at_tested_sha_and_current_publication_credential(
        self,
    ):
        self.assertEqual(self.step(), "continue")
        with (
            patch.dict(self.grant["credential"], version=5),
            self.assertRaisesRegex(DeliveryError, "credential changed"),
        ):
            self.step()
        git(["update-ref", "refs/heads/task/native", self.base], self.fork)
        with self.assertRaisesRegex(DeliveryError, "no longer points"):
            self.step()
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()

    def test_recovery_and_human_merge_reject_wrong_exact_fork_or_upstream_facts(self):
        self.assertEqual(self.step(), "continue")
        self.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.step()
        raw = self.pulls[0]
        for side, invalid in (
            ("head", {"repo": {**self.fork_metadata, "owner": {"id": 8}}}),
            ("head", {"repo": self.upstream_metadata}),
            ("head", {"repo": None}),
            ("head", {"ref": "task/wrong"}),
            ("head", {"sha": self.base}),
            ("base", {"repo": self.fork_metadata}),
            ("base", {"repo": {**self.upstream_metadata, "owner": {"id": 8}}}),
            ("base", {"ref": "other"}),
        ):
            with (
                self.subTest(side=side, invalid=invalid),
                patch.dict(raw[side], invalid),
            ):
                with self.assertRaises(DeliveryError):
                    self.step()
                with self.assertRaises(DeliveryError):
                    exact_pull(raw, self.workspace, 19, upstream_owner_id=1)
        with (
            patch.dict(raw, body="Missing publication marker"),
            self.assertRaises(ReconciliationRequired),
        ):
            self.step()
        raw.update(
            state="closed",
            merged=True,
            merged_at="2026-01-01T00:00:00Z",
            merge_commit_sha="d" * 40,
        )
        self.assertEqual(
            merged_observation(raw, self.workspace, 19, upstream_owner_id=1)[
                "head_sha"
            ],
            self.head,
        )
        self.assertEqual(self.step(), "continue")
        self.assertEqual(len(self.pulls), 1)
        self.assert_upstream_unchanged()

    def test_existing_fork_task_ref_blocks_checkout_and_publication(self):
        git(["update-ref", "refs/heads/task/native", self.base], self.fork)
        transport = self.transport(token="fixture-token", read_only=True)
        with self.assertRaisesRegex(
            DeliveryError, "already exists in the authorized GitHub fork"
        ):
            NativeLifecycle.require_new_fork_branch(
                transport, SELECTION, "task/native", self.root
            )
        with self.assertRaisesRegex(ReconciliationRequired, "unexpected remote commit"):
            self.step()
        self.assertNotIn("push", [args[0] for _, args, _ in self.commands])
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()

    def test_rechecks_fork_identity_after_push_and_pr_dispatch_checkpoints(self):
        def change_route():
            self.fork_metadata["owner"] = {"id": 8}
            return True

        with (
            patch.object(
                self.host, "publication_dispatch_checkpoint", side_effect=change_route
            ),
            self.assertRaisesRegex(DeliveryError, "fork identity"),
        ):
            self.step()
        self.assertNotIn("push", [args[0] for _, args, _ in self.commands])
        self.fork_metadata["owner"] = {"id": 7}
        self.assertEqual(self.step(), "continue")
        with (
            patch.object(
                self.host, "publication_dispatch_checkpoint", side_effect=change_route
            ),
            self.assertRaisesRegex(DeliveryError, "fork identity"),
        ):
            self.step()
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()

    def test_post_push_drift_cannot_record_verified_push(self):
        push = LocalGit.push_once

        def change_route(transport, *args, **kwargs):
            push(transport, *args, **kwargs)
            self.fork_metadata["owner"] = {"id": 8}

        with (
            patch.object(LocalGit, "push_once", change_route),
            self.assertRaisesRegex(ReconciliationRequired, "original repository"),
        ):
            self.step()
        self.assertNotIn("publication-fact:push", self.host.records)
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()

    def test_read_only_acceptance_observes_fork_head_and_upstream_pr(self):
        for _ in range(3):
            self.assertEqual(self.step(), "continue")
        verified = self.host.records["verified-delivery"][1]
        github = NativeGitHub("fixture-token", read_only=True)
        self.host.snapshot["source_policy"] = {"owner_id": 1}
        owner = frozen_upstream_owner({"configuration_snapshot": self.host.snapshot})
        raw, original, _ = observe_pull(github, verified, upstream_owner_id=owner)
        self.assertEqual(raw["number"], 19)
        self.assertEqual(original["head_sha"], self.head)
        pulls = pulls_for_branch(
            github, "owner/repo", "task/native", "main", fork=SELECTION
        )
        self.assertEqual([pull["number"] for pull in pulls], [19])
        with (
            patch.dict(self.upstream_metadata, owner={"id": 9}),
            patch.dict(self.fork_metadata["parent"], owner={"id": 9}),
            patch.dict(self.pulls[0]["base"]["repo"], owner={"id": 9}),
            self.assertRaisesRegex(ValueError, "frozen owner changed"),
        ):
            observe_pull(github, verified, upstream_owner_id=owner)
        self.pulls[0]["head"]["repo"] = self.upstream_metadata
        with self.assertRaises(DeliveryError):
            observe_pull(github, verified, upstream_owner_id=owner)
        self.assert_upstream_unchanged()

    def test_workflow_provenance_requires_frozen_upstream_and_fork_owners(self):
        github = MergeGitHub("fixture-token", read_only=True)
        workflow = {"workflow_id": 41, "workflow_path": ".github/workflows/checks.yml"}
        raw = {
            "workflow_id": 41,
            "path": workflow["workflow_path"],
            "event": "pull_request",
            "head_sha": self.head,
            "repository": deepcopy(self.upstream_metadata),
            "head_repository": deepcopy(self.fork_metadata),
            "pull_requests": [
                {
                    "number": 19,
                    "base": {"ref": "main", "sha": self.base, "repo": {"id": 17}},
                    "head": {
                        "ref": "task/native",
                        "sha": self.head,
                        "repo": {"id": 23},
                    },
                }
            ],
        }
        github.workflow_binding(raw, workflow, self.workspace, 19, upstream_owner_id=1)
        for side in ("repository", "head_repository"):
            with (
                self.subTest(side=side),
                patch.dict(raw[side], owner={"id": 9}),
                self.assertRaisesRegex(DeliveryError, "repository identities"),
            ):
                github.workflow_binding(
                    raw, workflow, self.workspace, 19, upstream_owner_id=1
                )

    def test_missing_fork_cannot_use_same_repo_after_checkout(self):
        self.assertEqual(workspace_identity(self.workspace)["fork"], SELECTION)
        with (
            patch.dict(self.workspace, fork=None),
            self.assertRaises(NativeContractError),
        ):
            workspace_identity(self.workspace)
        self.workspace.pop("fork")
        with self.assertRaisesRegex(ReconciliationRequired, "frozen checkout"):
            self.step()
        self.assertEqual(self.refs(self.fork), self.original_fork)
        self.assertFalse(self.pulls)
        self.assert_upstream_unchanged()
