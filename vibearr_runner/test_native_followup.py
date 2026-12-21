from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from . import test_native_lifecycle as fixture
from .client import ConflictError
from .delivery import (
    DeliveryReadUnavailable,
    DeliveryRejected,
    DeliveryUnknown,
    GitHubDeliveryClient,
    SupervisorGit,
)
from .factory_roles import prompt
from .followup import feedback_events
from .native_contract import digest
from .native_github import NativeGitHub
from .native_workspace import candidate_commit_message
from .recovery import ReconciliationRequired
from .workspaces import WorkspaceManager, git


UPSTREAM = "https://github.com/owner/repo.git"
FORK = "https://github.com/contributor/fork.git"
PULL_PATH = "/repos/owner/repo/pulls/19"
PULL_URL = "https://github.com/owner/repo/pull/19"
REF = "refs/heads/task/native"
FEEDBACK = "Preserve the original behavior and include the edge case."


@unittest.skipUnless(
    fixture.SDK_AVAILABLE and shutil.which("git"),
    "Native follow-ups require Git and the runtime extra",
)
class NativeFollowupTests(unittest.TestCase):
    setUp = fixture.NativeLifecycleTests.setUp
    engine = fixture.NativeLifecycleTests.engine
    advance = fixture.NativeLifecycleTests.advance

    def prepare_followup(self, *, fork=False):
        seed = self.workspace.checkout
        self.base = self.workspace.base_revision
        (seed / "original-change.txt").write_text("Retain the original fix.\n")
        git(["add", "original-change.txt"], seed)
        git(
            [
                "-c",
                "user.name=vibearr",
                "-c",
                "user.email=runner@localhost",
                "commit",
                "-m",
                candidate_commit_message(self.workspace, str(uuid4())),
            ],
            seed,
        )
        self.previous = git(["rev-parse", "HEAD"], seed)
        self.upstream = self.root / "upstream.git"
        git(["clone", "--bare", str(seed), str(self.upstream)], local=True)
        git(["symbolic-ref", "HEAD", "refs/heads/main"], self.upstream)
        self.destination = self.upstream
        self.destination_url = UPSTREAM
        self.repository = self.metadata(17, "owner/repo", 1, push=not fork)
        self.head_repository = self.repository
        prior = {
            "repository_id": 17,
            "repository": "owner/repo",
            "branch": "task/native",
            "base_branch": "main",
            "base_revision": self.base,
            "tree_sha": git(["rev-parse", "HEAD^{tree}"], seed),
            "commit_sha": self.previous,
        }
        snapshot = self.state["run"]["run"]["configuration_snapshot"]
        if fork:
            self.destination = self.root / "fork.git"
            self.destination_url = FORK
            git(
                ["clone", "--bare", str(self.upstream), str(self.destination)],
                local=True,
            )
            git(["update-ref", REF, self.base], self.upstream)
            prior["fork"] = {
                "repository": "contributor/fork",
                "repository_id": 23,
                "owner_id": 7,
            }
            snapshot["fork"] = {**prior["fork"], "repository": "Contributor/Fork"}
            self.head_repository = self.metadata(23, "contributor/fork", 7, push=True)
            self.head_repository.update(fork=True, parent=deepcopy(self.repository))
        self.host.workspaces = WorkspaceManager(self.root / "repair-workspaces")
        self.queue.reconcile = lambda run_id: {"run": {"state": "active"}}
        snapshot["effective"]["repository_credential_id"] = 1
        snapshot["credential_references"] = [{"id": 1, "secret_version": 2}]
        self.provider_reads = []
        self.git_commands = []
        self.lose_push = False
        self.reported_head = None
        self.pull_error = None
        self.pull_retry_at = None
        self.on_feedback_read = lambda: None
        self.pull_state, self.draft, self.review_state = (
            "open",
            False,
            "CHANGES_REQUESTED",
        )
        command = SupervisorGit._command

        def transport(client, arguments, repository_url, directory, cwd, **kwargs):
            self.git_commands.append((repository_url, arguments, client.read_only))
            target = {UPSTREAM: self.upstream, self.destination_url: self.destination}[
                repository_url
            ]
            translated = [
                target.as_uri() if item == repository_url else item
                for item in arguments
            ]
            client.trusted_local = True
            result = command(
                client, translated, repository_url, directory, cwd, **kwargs
            )
            if arguments[0] == "push" and self.lose_push:
                raise DeliveryUnknown("Fixture lost the push acknowledgement")
            return result

        for patcher in (
            patch.object(
                GitHubDeliveryClient,
                "request",
                autospec=True,
                side_effect=self.provider,
            ),
            patch.object(NativeGitHub, "repository", fixture.REPOSITORY_READ),
            patch.object(SupervisorGit, "_command", transport),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        [(event, _)] = feedback_events(
            NativeGitHub("fixture", read_only=True), prior, 19, 1
        )
        snapshot["followup"] = {
            "run_id": str(uuid4()),
            "workspace": prior,
            "pull_number": 19,
            "owner_id": 1,
            "event": event,
        }

    @staticmethod
    def metadata(identity, name, owner, *, push):
        return {
            "id": identity,
            "full_name": name,
            "owner": {"id": owner},
            "html_url": f"https://github.com/{name}",
            "default_branch": "main",
            "permissions": {"push": push},
            "archived": False,
            "disabled": False,
        }

    def provider(self, client, method, url, payload=None):
        self.assertEqual((method, payload), ("GET", None))
        path = urlsplit(url).path
        self.provider_reads.append(path)
        if path == "/repositories/17":
            return deepcopy(self.repository)
        if path == "/repositories/23":
            return deepcopy(self.head_repository)
        if path == "/repos/owner/repo/git/ref/heads/main":
            return {
                "ref": "refs/heads/main",
                "object": {"type": "commit", "sha": self.base},
            }
        if path == "/repos/owner/repo/actions/runs":
            return {"total_count": 0, "workflow_runs": []}
        if path == PULL_PATH + "/reviews":
            self.on_feedback_read()
            return [
                {
                    "id": 71,
                    "user": {"id": 1, "login": "owner", "type": "User"},
                    "state": self.review_state,
                    "body": FEEDBACK,
                    "submitted_at": "2026-01-01T00:00:00Z",
                    "commit_id": self.previous,
                    "pull_request_url": "https://api.github.com" + PULL_PATH,
                }
            ]
        self.assertEqual(path, PULL_PATH)
        if self.pull_retry_at is not None:
            raise DeliveryReadUnavailable(
                "The fixture PR read is unavailable.", retry_at=self.pull_retry_at
            )
        if self.pull_error is not None:
            raise DeliveryRejected(self.pull_error)
        return {
            "number": 19,
            "url": "https://api.github.com" + PULL_PATH,
            "html_url": PULL_URL,
            "state": self.pull_state,
            "draft": self.draft,
            "merged": False,
            "head": {
                "repo": self.head_repository,
                "ref": "task/native",
                "sha": self.reported_head or self.remote_head(),
            },
            "base": {"repo": self.repository, "ref": "main", "sha": self.base},
        }

    def remote_head(self):
        return git(["rev-parse", REF], self.destination)

    def push_commands(self):
        return [
            (url, args, read_only)
            for url, args, read_only in self.git_commands
            if args[0] == "push"
        ]

    def evidence(self, kind):
        return [
            record["data"] for record in self.queue.artifacts if record["kind"] == kind
        ]

    def test_same_repository_updates_existing_pull_after_independent_validation(self):
        self.prepare_followup()
        self.advance("delivery")
        native = self.state["native"]
        context = native["context"]["document"]
        checkout = Path(native["workspace"]["directory"]) / "checkout"
        self.assertEqual(context["repository"]["base_revision"], self.base)
        self.assertEqual(native["agent"]["request"]["source_commit"], self.previous)
        self.assertIn(FEEDBACK, native["agent"]["request"]["prompt"])
        self.assertNotIn(FEEDBACK, str(context))
        self.assertEqual(git(["rev-parse", "HEAD^"], checkout), self.previous)
        self.assertEqual(
            (checkout / "original-change.txt").read_text(), "Retain the original fix.\n"
        )
        self.advance("unused")
        [verified] = self.evidence("verified_delivery")
        self.assertEqual(verified["delivery"]["pull_request"]["number"], 19)
        self.assertEqual(verified["delivery"]["pushed_sha"], self.remote_head())
        [_, delivered] = self.evidence("native_delivery")
        self.assertEqual(len(delivered["intent_ids"]), 1)
        [(url, arguments, read_only)] = self.push_commands()
        self.assertEqual((url, read_only), (UPSTREAM, False))
        self.assertIn(f"--force-with-lease={REF}:{self.previous}", arguments)

    def test_fork_lost_push_acknowledgement_reconciles_during_late_cancellation(self):
        self.prepare_followup(fork=True)
        self.advance("delivery")
        self.lose_push = True
        with self.assertRaisesRegex(ReconciliationRequired, "Push outcome"):
            self.engine().step(self.state)
        self.state = self.journal.load()
        self.pull_state = "closed"
        self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
            timezone.utc
        ).isoformat()
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        [termination] = self.evidence("native_termination")
        [effect] = termination["publications"]
        self.assertEqual((effect["stage"], effect["state"]), ("push", "known_pr"))
        self.assertEqual(effect["pushed_sha"], self.remote_head())
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")
        self.assertEqual(self.queue.finishes[0]["result_url"], PULL_URL)
        self.assertEqual(git(["rev-parse", REF], self.upstream), self.base)
        self.assertEqual(
            [(url, readonly) for url, _, readonly in self.push_commands()],
            [(FORK, False)],
        )
        [(url, _, readonly)] = [
            entry for entry in self.git_commands if entry[1][0] == "fetch"
        ]
        self.assertEqual((url, readonly), (FORK, True))

    def test_deleted_ref_after_an_uncertain_push_retains_ownership(self):
        self.prepare_followup(fork=True)
        self.advance("delivery")
        self.lose_push = True
        with self.assertRaisesRegex(ReconciliationRequired, "Push outcome"):
            self.engine().step(self.state)
        git(["update-ref", "-d", REF], self.destination)
        self.state = self.journal.load()
        self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
            timezone.utc
        ).isoformat()
        with self.assertRaisesRegex(ReconciliationRequired, "not visible"):
            self.engine().step(self.state)
        self.assertEqual(len(self.push_commands()), 1)
        self.assertEqual(self.queue.finishes, [])
        self.assertEqual(self.evidence("native_delivery"), [])

    def test_cancel_after_confirmed_push_waits_for_exact_pr_read_without_writing(self):
        self.prepare_followup()
        self.advance("delivery")
        self.assertEqual(self.engine().step(self.state), "continue")
        self.state = self.journal.load()
        self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
            timezone.utc
        ).isoformat()
        for status in (403, 404):
            self.pull_error = status
            with (
                self.subTest(status=status),
                self.assertRaisesRegex(ReconciliationRequired, "not verified"),
            ):
                self.engine().step(self.state)
            self.assertEqual(self.queue.finishes, [])
            self.assertEqual(len(self.evidence("native_delivery")), 1)
        self.pull_error = None
        self.reported_head = self.previous
        for _ in range(2):
            self.assertEqual(self.engine().step(self.state), "wait")
            for record in self.state["native"]["transport_reads"].values():
                record["retry_at"] = 0
        with self.assertRaisesRegex(ReconciliationRequired, "not verified"):
            self.engine().step(self.state)
        self.reported_head = None
        self.pull_state = "closed"
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")
        self.assertEqual(len(self.push_commands()), 1)
        self.assertEqual(len(self.evidence("native_delivery")), 2)

    def test_dispatched_pr_read_recovers_after_cooldown_and_restart(self):
        self.prepare_followup(fork=True)
        self.advance("delivery")
        self.assertEqual(self.engine().step(self.state), "continue")
        [pushed] = self.evidence("native_delivery")
        prior_reads = self.provider_reads.count(PULL_PATH)
        now = 100
        clock = SimpleNamespace(time=lambda: now)
        with patch("vibearr_runner.native_reads.time", clock):
            for now in (100, 101, 103):
                self.pull_retry_at = 200 if now == 103 else 0
                self.assertEqual(self.engine().step(self.state), "wait")
            self.assertEqual(self.provider_reads.count(PULL_PATH), prior_reads + 3)
            self.state = self.journal.load()
            self.pull_retry_at = None
            now = 199
            self.assertEqual(self.engine().step(self.state), "wait")
            self.assertEqual(self.provider_reads.count(PULL_PATH), prior_reads + 3)
            self.assertEqual(self.queue.finishes, [])
            now = 200
            self.advance("unused")
        self.assertEqual(self.provider_reads.count(PULL_PATH), prior_reads + 4)
        self.assertEqual(len(self.push_commands()), 1)
        [_, delivered] = self.evidence("native_delivery")
        self.assertEqual(delivered["intent_ids"], pushed["intent_ids"])
        self.assertEqual(delivered["pull_request"]["number"], 19)
        self.assertEqual(delivered["pushed_sha"], self.remote_head())
        self.assertEqual(self.queue.finishes[0]["outcome"], "delivered")

    def test_cancellation_during_final_feedback_check_prevents_push_dispatch(self):
        self.prepare_followup()
        self.advance("delivery")

        def cancel():
            self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
                timezone.utc
            ).isoformat()

        self.on_feedback_read = cancel
        self.assertEqual(self.engine().step(self.state), "wait")
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")
        self.assertFalse(self.state["native"]["delivery"].get("push_dispatched"))
        self.assertEqual(self.remote_head(), self.previous)

    def revoke_during_feedback(self):
        revoked = False

        def revoke():
            nonlocal revoked
            revoked = True

        self.on_feedback_read = revoke
        request = self.queue.request

        def deny(method, path, payload=None):
            if (
                revoked
                and path.endswith("/secrets/")
                and payload["purpose"] == "repository"
                and payload["scope"] == "run"
            ):
                raise ConflictError("Fixture revoked the publication credential")
            return request(method, path, payload)

        return patch.object(self.queue, "request", side_effect=deny)

    def test_revoked_grant_during_final_feedback_check_prevents_push_dispatch(self):
        self.prepare_followup()
        self.advance("delivery")
        with self.revoke_during_feedback():
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertFalse(self.state["native"]["delivery"].get("push_dispatched"))
        self.assertEqual(self.remote_head(), self.previous)

    def test_revoked_grant_during_model_feedback_check_prevents_builder_dispatch(self):
        self.prepare_followup()
        self.advance("agent")
        with self.revoke_during_feedback():
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.push_commands(), [])

    def test_budget_exhausted_during_feedback_waits_on_same_repair(self):
        self.prepare_followup()
        self.advance("agent")
        usage = fixture.SubscriptionGate(self)

        engine = self.engine()
        verify = engine.verify_followup

        def reserve_reached():
            feedback = verify()
            usage.five_hour = 30
            return feedback

        with patch.object(engine, "verify_followup", side_effect=reserve_reached):
            self.assertEqual(engine.step(self.state), "wait")
        self.assertEqual(self.executor.started, [])
        self.state = self.journal.load()
        operation = self.state["native"]["agent"]["request"]["operation_id"]
        self.assertEqual(self.state["gates"]["checkpoint"]["checkpoint"], "model")
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_reserve"]
        )

        usage.five_hour = 31
        self.assertEqual(self.engine().step(self.state), "running")
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(self.push_commands(), [])

    def test_final_repository_grant_is_checked_after_usage_reads(self):
        self.prepare_followup()
        self.advance("agent")
        usage = fixture.SubscriptionGate(self)
        engine = self.engine()
        original_feedback = engine.verify_followup
        original_usage = usage.read_usage
        original_request = self.queue.request
        feedback_read = False
        revoked = False

        def read_feedback():
            nonlocal feedback_read
            feedback = original_feedback()
            feedback_read = True
            return feedback

        def read_usage(account, now, *, binding=None):
            nonlocal revoked
            if feedback_read:
                revoked = True
            return original_usage(account, now, binding=binding)

        def request(method, path, payload=None):
            if (
                revoked
                and path.endswith("/secrets/")
                and payload["purpose"] == "repository"
                and payload["scope"] == "run"
            ):
                raise ConflictError(
                    "Fixture withdrew repository authority during usage read"
                )
            return original_request(method, path, payload)

        with (
            patch.object(engine, "verify_followup", side_effect=read_feedback),
            patch.object(usage, "read_usage", side_effect=read_usage),
            patch.object(self.queue, "request", side_effect=request),
        ):
            self.assertEqual(engine.step(self.state), "reporting_pending")
        self.assertTrue(revoked)
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")

    def test_paused_repair_uses_periodic_grants_and_fresh_control_check_to_resume(self):
        self.prepare_followup()
        self.advance("agent")
        usage = fixture.SubscriptionGate(self)
        snapshot = self.state["run"]["run"]["configuration_snapshot"]
        snapshot.update(
            project_id=1,
            runner_configuration_id=1,
            access_version=4,
            pr_access_version=2,
        )
        credentials = [{"id": 1, "provider": "codex", "secret_version": 2}]
        snapshot["credential_references"] = credentials
        usage.configuration.update(
            runner_configuration_id=1,
            credentials=credentials,
            projects=[
                {
                    "project_id": 1,
                    "access_version": 4,
                    "pr_access_version": 2,
                    "native_dispatch_available": True,
                    "route_approved": {"implementation": True},
                    "effective": deepcopy(snapshot["effective"]),
                }
            ],
        )
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        self.executor.states[operation] = {
            "operation_id": operation,
            "state": "running",
        }
        self.executor.pause = Mock()
        self.executor.resume = Mock()
        controls = usage.configuration["global"]
        controls["paused"] = True
        self.assertEqual(self.engine().step(self.state), "wait")
        self.executor.pause.assert_called_once_with(operation)
        controls["paused"] = False
        original_request = self.queue.request
        original_status = self.executor.status
        grants = []

        def request(method, path, payload=None):
            if path.endswith("/secrets/"):
                grants.append(payload["purpose"])
                if controls["paused"] and payload["purpose"] == "repository":
                    raise ConflictError("Fixture paused repository grants again")
            return original_request(method, path, payload)

        def status(operation_id):
            if grants:
                controls["paused"] = True
            return original_status(operation_id)

        with (
            patch.object(self.queue, "request", side_effect=request),
            patch.object(self.executor, "status", side_effect=status),
        ):
            self.assertEqual(self.engine().step(self.state), "wait")
        self.assertTrue(controls["paused"])
        self.assertEqual(grants, ["repository", "implementation"])
        self.executor.resume.assert_not_called()
        self.assertTrue(self.state["native"]["paused"])

        controls["paused"] = False
        grants.clear()
        with patch.object(self.queue, "request", side_effect=request):
            self.assertEqual(self.engine().step(self.state), "running")
        self.assertEqual(grants, ["repository", "implementation"])
        self.executor.resume.assert_called_once_with(operation)
        self.assertFalse(self.state["native"]["paused"])
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(self.queue.finishes, [])

    def test_draft_before_launch_stops_work(self):
        self.prepare_followup()
        self.draft = True
        self.advance("agent")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.git_commands, [])

    def test_owner_change_before_launch_stops_work(self):
        self.prepare_followup(fork=True)
        self.head_repository["owner"]["id"] = 8
        self.advance("agent")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.git_commands, [])

    def test_superseded_review_during_final_dispatch_stops_push(self):
        self.prepare_followup()
        self.advance("delivery")
        self.review_state = "APPROVED"
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertFalse(self.state["native"]["delivery"].get("push_dispatched"))
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.remote_head(), self.previous)
        self.assertEqual(self.evidence("native_delivery"), [])

    def test_closed_pull_after_validation_stops_push(self):
        self.prepare_followup()
        self.advance("delivery")
        self.pull_state = "closed"
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertFalse(self.state["native"]["delivery"].get("push_dispatched"))
        self.assertEqual(self.remote_head(), self.previous)

    def test_changed_task_ref_stops_push(self):
        self.prepare_followup()
        self.advance("delivery")
        git(["update-ref", REF, self.base], self.destination)
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.remote_head(), self.base)
        self.assertEqual(self.push_commands(), [])

    def test_validation_failure_never_starts_a_second_builder(self):
        self.prepare_followup()
        self.executor.validation_failures = 1
        self.advance("delivery")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(len(self.evidence("native_agent")), 1)
        self.assertEqual(self.state["native"]["attempt"], 0)
        self.assertEqual(self.remote_head(), self.previous)
        self.assertEqual(self.push_commands(), [])

    def test_unchanged_repair_keeps_the_previous_tested_tree(self):
        self.prepare_followup()
        self.executor.no_change = True
        self.advance("delivery")
        self.assertEqual(self.queue.finishes[0]["outcome"], "no_change")
        self.assertEqual(self.remote_head(), self.previous)
        self.assertEqual(self.push_commands(), [])


class FactoryFollowupPromptTests(unittest.TestCase):
    def test_intake_assesses_frozen_feedback_and_keeps_own_pr_as_repair_target(self):
        context = {"source": {"title": "Original issue"}}
        configuration = {"roles": {"intake": {}}}
        ordinary = prompt("intake", context, configuration, issue_fix=True)
        repair = prompt(
            "intake",
            context,
            configuration,
            issue_fix=True,
            pull_request_feedback=FEEDBACK,
        )
        self.assertIn("issues already being addressed", ordinary[0])
        self.assertNotIn("issues already being addressed", repair[0])
        self.assertIn("use the existing pull request as the repair target", repair[0])
        self.assertIn(FEEDBACK, repair[0])
        self.assertNotEqual(ordinary[1], repair[1])
        self.assertEqual(
            repair[2],
            digest(
                {
                    "context": context,
                    "previous_artifacts": {},
                    "pull_request_feedback": FEEDBACK,
                }
            ),
        )
