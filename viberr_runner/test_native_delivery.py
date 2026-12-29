from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from viberr_runner.client import AmbiguousRequest
from viberr_runner.delivery import (
    DeliveryError,
    DeliveryRejected,
    DeliveryUnknown,
    SupervisorGit,
)
from viberr_runner.merge_github import MergeGitHub
from viberr_runner.native_delivery import NativeDelivery
from viberr_runner.native_sessions import NativeSession
from viberr_runner.native_reads import read, NativeReadWait
from viberr_runner.policy import ExecutionPolicy
from viberr_runner.recovery import ReconciliationRequired
from viberr_runner.workspaces import Workspace


class GitHub(MergeGitHub):
    repository = MergeGitHub.repository

    def __init__(self):
        self.pull_request = None
        self.creates = 0
        self.lose_create = False
        self.reject_create = False
        self.repository_id = 17
        self.repository_name = "owner/repo"
        self.owner_id = 1
        self.permissions = {"push": True}
        self.archived = False
        self.disabled = False
        self.base_revision = "a" * 40
        self.pull_state = "open"
        self.contents = None

    def base_sha(self, workspace):
        return self.base_revision

    def request(self, method, path, payload=None):
        if method == "GET" and path == f"/repositories/{self.repository_id}":
            return {
                "id": self.repository_id,
                "full_name": self.repository_name,
                "html_url": f"https://github.com/{self.repository_name}",
                "owner": {"id": self.owner_id},
                "archived": self.archived,
                "disabled": self.disabled,
                "default_branch": "main",
                "permissions": self.permissions,
            }
        if method == "GET" and path.startswith(f"/repos/{self.repository_name}/pulls?"):
            return [self.raw_pull()] if self.pull_request else []
        assert method == "POST" and path == f"/repos/{self.repository_name}/pulls"
        assert self.transport and self.transport.remote
        self.creates += 1
        if self.reject_create:
            raise DeliveryRejected(403)
        self.contents = deepcopy(payload)
        self.pull_request = {
            "repository_id": self.repository_id,
            "number": 19,
            "url": f"https://github.com/{self.repository_name}/pull/19",
            "base": payload["base"],
            "head": payload["head"],
            "head_sha": self.transport.remote,
        }
        if self.lose_create:
            self.lose_create = False
            raise DeliveryUnknown("lost PR response")
        return self.raw_pull()

    def raw_pull(self):
        value = self.pull_request
        repository = {"id": value["repository_id"], "full_name": self.repository_name}
        return {
            "number": value["number"],
            "html_url": value["url"],
            "state": self.pull_state,
            "body": self.contents["body"],
            "head": {
                "repo": repository,
                "ref": value["head"],
                "sha": value["head_sha"],
            },
            "base": {"repo": repository, "ref": value["base"]},
        }


class Transport:
    def __init__(self):
        self.remote = ""
        self.pushes = 0
        self.lose_push = False

    def observed_remote(self, workspace):
        return self.remote

    def push_once(self, workspace, commit, *, expected_head, on_launch=None):
        assert self.remote == expected_head
        if on_launch is not None:
            on_launch()
        self.pushes += 1
        self.remote = commit
        if self.lose_push:
            self.lose_push = False
            raise DeliveryUnknown("lost push response")


class Host:
    def __init__(self):
        self.run_id = str(uuid4())
        self.token = str(uuid4())
        self.workspace_value = Workspace(
            self.run_id,
            "https://github.com/owner/repo.git",
            "main",
            "main",
            "a" * 40,
            "task/native",
            Path("/tmp/unused-native-delivery-fixture"),
        )
        self.workspace_id = str(uuid4())
        self.policy = ExecutionPolicy()
        self.snapshot = {
            "effective": {"repository_credential_id": 1},
            "credential_references": [{"id": 1, "secret_version": 1}],
        }
        self.state = {"runner_id": 1}
        self.run = {
            "run": {"configuration_revision": "c" * 64},
            "item": {"source": "manual"},
        }
        self.host = SimpleNamespace(stop=threading.Event())
        session = NativeSession(
            "codex",
            "test",
            {
                "backend": "codex",
                "credential_id": 1,
                "credential_version": 1,
                "model": "test",
            },
            "login",
            "sha256:" + "d" * 64,
            "e" * 64,
            {
                "run_id": self.run_id,
                "operation_id": str(uuid4()),
                "source_digest": "f" * 64,
                "context_digest": "a" * 64,
                "profile_digest": "b" * 64,
                "profile_id": "native-default",
            },
            {
                "runtime": "compact-worker-v1",
                "protocol_version": 2,
                "instance_id": str(uuid4()),
                "worker_boot": str(uuid4()),
                "binding_digest": "e" * 64,
            },
        )
        workspace = {
            "repository_id": 17,
            "repository": "owner/repo",
            "branch": "task/native",
            "base_branch": "main",
            "base_revision": "a" * 40,
            "tree_sha": "b" * 40,
            "commit_sha": "c" * 40,
        }
        self.native = {
            "attempt": 0,
            "workspace_id": self.workspace_id,
            "candidate": {"workspace": workspace},
            "repository": {
                "repository_url": self.workspace_value.repository_url,
                "owner_id": 1,
            },
            "context": {
                "id": str(uuid4()),
                "digest": "a" * 64,
                "document": {
                    "repository": {"base_branch": "main"},
                    "source": {"title": "Native fixture"},
                },
            },
            "agent": {
                "session": session.to_data(),
                "session_id": "provider-session",
                "agent_version": "test",
            },
            "validation": {
                "evidence": {"tree_sha": "b" * 40, "checks": [{"id": "fixture"}]}
            },
            "intents": {},
        }
        self.records = {}
        self.finishes = 0
        self.fail_finish = False
        self.client = SimpleNamespace(
            request=self.request,
            reconcile=lambda identity: {"run": {"state": "active"}},
        )

    def save(self):
        pass

    def context_binding(self):
        return {
            "context_id": self.native["context"]["id"],
            "context_digest": "a" * 64,
            "policy_digest": self.policy.digest,
            "attempt": 0,
        }

    def intent(self, payload, key):
        identity = self.artifact("native_intent", payload, key)
        self.native["intents"][identity] = payload
        return identity

    def artifact(self, kind, payload, key):
        if key in self.records:
            assert self.records[key][1] == payload
        else:
            self.records[key] = (str(uuid4()), deepcopy(payload))
        self.native.setdefault("metadata", {})[key] = {
            "kind": kind,
            "operation_id": self.records[key][0],
            "payload": deepcopy(payload),
            "acknowledged": True,
        }
        return self.records[key][0]

    def workspace(self):
        return self.workspace_value

    def checkpoint(self, **kwargs):
        return True

    def local_checkpoint(self):
        return True

    def secret(self, purpose, *, reconciliation=False):
        if purpose != "repository":
            raise AssertionError(f"Unexpected credential purpose {purpose}")
        return {
            "credential": {"id": 1, "version": 1},
            "material": {"secret": "fixture"},
        }

    def publication_dispatch_checkpoint(self):
        return True

    def status(self, *args, **kwargs):
        pass

    def terminate(self):
        pass

    def request(self, method, path, payload):
        self.finishes += 1
        if self.fail_finish:
            self.fail_finish = False
            raise AmbiguousRequest("lost finish response")
        return {}


class NativePublicationTests(unittest.TestCase):
    def setUp(self):
        self.host, self.github, self.git = Host(), GitHub(), Transport()
        self.github.transport = self.git
        self.scoped_clients = NativeDelivery.clients
        clients = patch.object(
            NativeDelivery, "clients", return_value=(self.github, self.git)
        )
        verify = patch.object(NativeDelivery, "verify", return_value=(None, None))
        contents = patch.object(
            NativeDelivery,
            "pull_contents",
            autospec=True,
            side_effect=lambda delivery, *_: (
                "Test title",
                delivery.publication_marker(),
            ),
        )
        clients.start()
        verify.start()
        contents.start()
        self.addCleanup(clients.stop)
        self.addCleanup(verify.stop)
        self.addCleanup(contents.stop)

    def complete(self):
        for _ in range(8):
            result = NativeDelivery(self.host).step()
            if result == "reporting_pending":
                return result
        self.fail("Publication did not reach completion reporting")

    def exercise_transient_transport(self, failing_read):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.host.workspace_value = replace(
            self.host.workspace_value, directory=Path(temporary.name)
        )
        self.host.read = lambda key, operation: read(self.host, key, operation)
        transport = SupervisorGit(token="fixture-token", read=self.host.read)
        calls = []
        remote, reads = "", 0
        commit = self.host.native["candidate"]["workspace"]["commit_sha"]

        def execute(arguments, **kwargs):
            nonlocal remote, reads
            if "check-ref-format" in arguments:
                return subprocess.CompletedProcess(arguments, 0, b"main\n", b"")
            if "push" in arguments:
                self.assertIn("--force-with-lease=refs/heads/task/native:", arguments)
                kwargs["on_launch"]()
                calls.append("push")
                remote = commit
                self.git.remote = commit
                return subprocess.CompletedProcess(arguments, 0, b"", b"")
            calls.append("read")
            reads += 1
            if reads == failing_read:
                return subprocess.CompletedProcess(
                    arguments, 128, b"", b"Could not resolve host: github.com"
                )
            output = (remote + "\trefs/heads/task/native\n").encode() if remote else b""
            return subprocess.CompletedProcess(arguments, 0, output, b"")

        with patch.object(
            NativeDelivery, "clients", return_value=(self.github, transport)
        ):
            with patch("viberr_runner.delivery.processes.run", side_effect=execute):
                with self.assertRaises(NativeReadWait):
                    NativeDelivery(self.host).step()
                dispatched = bool(self.host.native["delivery"].get("push_dispatched"))
                for record in self.host.native["transport_reads"].values():
                    record["retry_at"] = 0
                self.complete()
        return calls, dispatched

    def test_pre_push_read_failure_preserves_undispatched_publication(self):
        calls, dispatched = self.exercise_transient_transport(1)
        self.assertFalse(dispatched)
        self.assertEqual(calls.count("push"), 1)
        self.assertEqual(self.github.creates, 1)

    def test_post_push_read_failure_reconciles_without_repeating_push(self):
        calls, dispatched = self.exercise_transient_transport(3)
        self.assertTrue(dispatched)
        self.assertEqual(calls.count("push"), 1)
        self.assertEqual(self.github.creates, 1)

    def test_lost_push_response_reconciles_the_same_ref_without_another_push(self):
        self.git.lose_push = True
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        publication = self.host.native["delivery"]["publication_id"]
        self.assertEqual(self.complete(), "reporting_pending")
        self.assertEqual(self.git.pushes, 1)
        self.assertEqual(self.github.creates, 1)
        self.assertEqual(self.host.native["delivery"]["publication_id"], publication)

    def test_changed_base_cannot_publish_or_trigger_legacy_revision(self):
        self.github.base_revision = "9" * 40
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        self.assertEqual(self.git.pushes, 0)
        self.assertEqual(self.github.creates, 0)
        self.assertNotIn("publication_revision", self.host.native)

    def test_factory_base_change_hands_exact_provider_identities_to_bounded_recovery(
        self,
    ):
        from viberr_runner.factory_delivery import PublicationBaseChanged

        self.host.snapshot = {"effective": {"factory": {"enabled": True}}}
        self.host.native["factory"] = {"round": 1}
        self.github.base_revision = "9" * 40
        with patch("viberr_runner.factory_recovery.FactoryRecovery") as recovery:
            recovery.return_value.base_changed.return_value = "continue"
            with patch.object(
                NativeDelivery, "clients", return_value=(self.github, self.git)
            ):
                self.assertEqual(NativeDelivery(self.host).step(), "continue")
        observation = recovery.return_value.base_changed.call_args.args[0]
        self.assertIsInstance(observation, PublicationBaseChanged)
        self.assertEqual(observation.old_base, "a" * 40)
        self.assertEqual(observation.new_base, "9" * 40)
        self.assertEqual(
            observation.workspace, self.host.native["candidate"]["workspace"]
        )
        self.assertEqual(self.git.pushes, 0)
        self.assertEqual(self.github.creates, 0)

    def test_lost_pr_response_reconciles_the_same_pr_without_another_create(self):
        self.github.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        self.assertEqual(self.complete(), "reporting_pending")
        self.assertEqual(self.github.creates, 1)
        self.assertEqual(self.git.pushes, 1)

    def test_invisible_unknown_pr_keeps_claim_ownership(self):
        self.github.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        self.github.pull_request = None
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        with self.assertRaises(ReconciliationRequired):
            NativeDelivery(self.host).reconcile_publications()
        self.assertEqual(self.github.creates, 1)
        self.assertEqual(self.host.finishes, 0)

    def test_ambiguous_create_cannot_adopt_external_pr_at_same_head(self):
        self.github.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        self.github.contents["body"] = f"Run: `{self.host.run_id}`"
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        with self.assertRaises(ReconciliationRequired):
            NativeDelivery(self.host).reconcile_publications()
        self.assertEqual(self.github.creates, 1)
        self.assertEqual(self.host.finishes, 0)
        self.assertNotIn("publication-fact:pr", self.host.records)

    def test_legacy_dispatched_create_reconciles_original_run_marker(self):
        self.github.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        self.host.native["delivery"].pop("marker_required")
        self.github.contents["body"] = f"Run: `{self.host.run_id}`"
        self.assertEqual(self.complete(), "reporting_pending")
        self.assertEqual(self.github.creates, 1)

    def test_cancel_after_lost_pr_response_records_provider_facts_before_termination(
        self,
    ):
        self.github.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        result = NativeDelivery(self.host).reconcile_publications()
        self.assertTrue(all(value["state"] == "known_pr" for value in result))
        fact = self.host.records["publication-fact:pr"][1]
        self.assertEqual(fact["pull_request"], self.github.pull_request)
        metadata = self.host.native["metadata"]
        self.host.native["metadata"] = dict(sorted(metadata.items()))
        self.assertEqual(NativeDelivery(self.host).reconcile_publications(), result)
        self.assertEqual(self.github.creates, 1)

    def test_lost_pr_response_is_reported_after_human_closes_and_deletes_branch(self):
        self.github.lose_create = True
        with self.assertRaises(ReconciliationRequired):
            self.complete()
        self.github.pull_state = "closed"
        self.github.base_revision = "9" * 40
        self.github.permissions.clear()
        self.git.remote = ""
        with patch.object(
            self.host, "checkpoint", side_effect=AssertionError("write check")
        ):
            self.assertEqual(self.complete(), "reporting_pending")
        self.assertEqual(self.github.creates, 1)
        self.assertEqual(self.git.pushes, 1)

    def test_create_intent_without_dispatch_does_not_authorize_pr_adoption(self):
        NativeDelivery(self.host).step()
        with patch.object(self.host, "checkpoint", return_value=False):
            self.assertEqual(NativeDelivery(self.host).step(), "wait")
        self.github.create_native(
            17, "owner/repo", "task/native", "main", "c" * 40, "External", ""
        )
        with self.assertRaisesRegex(ReconciliationRequired, "unowned"):
            NativeDelivery(self.host).step()
        observed = NativeDelivery(self.host).reconcile_publications()
        self.assertEqual(
            {entry["state"] for entry in observed}, {"known_push", "not_started"}
        )
        self.assertNotIn("publication-fact:pr", self.host.records)

    def test_definite_pr_rejection_does_not_authorize_pr_adoption(self):
        NativeDelivery(self.host).step()
        self.github.reject_create = True
        with self.assertRaises(DeliveryRejected):
            NativeDelivery(self.host).step()
        self.github.reject_create = False
        self.github.create_native(
            17, "owner/repo", "task/native", "main", "c" * 40, "External", ""
        )
        observed = NativeDelivery(self.host).reconcile_publications()
        self.assertEqual(
            {entry["state"] for entry in observed}, {"known_push", "not_started"}
        )
        self.assertNotIn("publication-fact:pr", self.host.records)

    def test_preexisting_exact_branch_without_dispatch_is_not_adopted(self):
        self.git.remote = "c" * 40
        with self.assertRaisesRegex(ReconciliationRequired, "unowned"):
            NativeDelivery(self.host).step()
        self.assertEqual(self.git.pushes, 0)
        self.assertEqual(self.github.creates, 0)

    def test_changed_publication_permissions_or_repository_state_blocks_pr(self):
        NativeDelivery(self.host).step()
        for field, value in (
            ("permissions", {}),
            ("permissions", {"push": False}),
            ("permissions", {"push": 1}),
            ("archived", True),
            ("disabled", True),
        ):
            with (
                self.subTest(field=field, value=value),
                patch.object(self.github, field, value),
            ):
                with self.assertRaises(DeliveryError):
                    NativeDelivery(self.host).step()
                self.assertFalse(self.host.native["delivery"].get("create_dispatched"))
        self.assertEqual(self.github.creates, 0)

    def test_revoked_repository_grant_blocks_push_at_launch(self):
        with patch.object(
            self.host,
            "secret",
            side_effect=DeliveryError("Publication access revoked."),
        ):
            with self.assertRaisesRegex(DeliveryError, "Git push could not start"):
                NativeDelivery(self.host).step()
        self.assertFalse(self.host.native["delivery"].get("push_dispatched"))
        self.assertEqual(self.git.pushes, 0)

    def test_repository_transfer_after_write_checkpoint_leaves_no_pr(self):
        NativeDelivery(self.host).step()

        def checkpoint(*, publication_intent):
            self.github.owner_id = 2
            return True

        with patch.object(self.host, "checkpoint", side_effect=checkpoint):
            with self.assertRaisesRegex(ReconciliationRequired, "owner changed"):
                NativeDelivery(self.host).step()
        self.assertEqual(self.github.creates, 0)

    def test_remote_branch_changed_after_write_checkpoint_leaves_no_pr(self):
        NativeDelivery(self.host).step()

        def checkpoint(*, publication_intent):
            self.git.remote = "9" * 40
            return True

        with patch.object(self.host, "checkpoint", side_effect=checkpoint):
            with self.assertRaisesRegex(DeliveryError, "no longer points"):
                NativeDelivery(self.host).step()
        self.assertFalse(self.host.native["delivery"].get("create_dispatched"))
        self.assertEqual(self.github.creates, 0)

    def test_push_rejects_credential_rotation_during_final_ref_read(self):
        self.host.snapshot = {
            "effective": {"repository_credential_id": 7},
            "credential_references": [{"id": 7, "secret_version": 1}],
        }
        credential = {"id": 7, "version": 1}
        self.host.secret = lambda *args, **kwargs: {
            "credential": credential,
            "material": {"secret": "selected-token"},
        }
        self.host.read = lambda key, operation: operation()
        reads = []

        def observe(workspace):
            reads.append(workspace.branch_name)
            if len(reads) == 2:
                credential["version"] = 2
            return ""

        def clients(delivery, *, reconciliation=False):
            self.scoped_clients(delivery, reconciliation=reconciliation)
            return self.github, self.git

        with (
            patch.object(NativeDelivery, "clients", clients),
            patch.object(self.git, "observed_remote", side_effect=observe),
        ):
            with self.assertRaisesRegex(DeliveryError, "credential changed"):
                NativeDelivery(self.host).step()
        self.assertEqual(len(reads), 2)
        self.assertEqual(self.git.pushes, 0)
        self.assertFalse(self.host.native["delivery"].get("push_dispatched"))

    def test_lost_finish_response_does_not_repeat_publication(self):
        self.host.fail_finish = True
        with self.assertRaises(AmbiguousRequest):
            self.complete()
        self.assertEqual(self.complete(), "reporting_pending")
        self.assertEqual(self.github.creates, 1)
        self.assertEqual(self.git.pushes, 1)

    def test_journal_key_order_does_not_change_an_acknowledged_pr_fact(self):
        self.assertEqual(NativeDelivery(self.host).step(), "continue")
        self.assertEqual(NativeDelivery(self.host).step(), "continue")
        publication = self.host.native["delivery"]
        publication["intents"] = dict(sorted(publication["intents"].items()))
        self.assertEqual(self.complete(), "reporting_pending")
        self.assertEqual(self.github.creates, 1)

    def test_existing_unowned_pull_request_is_not_adopted(self):
        NativeDelivery(self.host).step()
        self.assertEqual(self.git.pushes, 1)
        self.github.create_native(
            17, "owner/repo", "task/native", "main", "c" * 40, "External", ""
        )
        with self.assertRaisesRegex(ReconciliationRequired, "unowned"):
            self.complete()
        self.assertEqual(self.host.finishes, 0)

    def test_explicit_base_branch_can_differ_from_the_repository_default(self):
        self.host.native["repository_at_checkout"] = {"default_branch": "main"}
        self.host.native["candidate"]["workspace"]["base_branch"] = "release"
        document = self.host.native["context"]["document"]
        document["repository"]["base_branch"] = "release"
        document["source"].update(repository_id=17, issue_number=42)
        self.host.run["item"].update(
            source="github", github_repository_id=17, issue_number=42
        )
        self.host.workspace_value = replace(
            self.host.workspace_value, resolved_base_branch="release"
        )
        self.assertEqual(self.complete(), "reporting_pending")
        self.assertEqual(self.github.pull_request["base"], "release")
