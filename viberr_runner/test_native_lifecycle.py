import base64
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
from uuid import uuid4

from viberr_runner.client import (
    AmbiguousRequest,
    ConflictError,
    NotFoundError,
    SupersededSourceError,
)
from viberr_runner.controller import Controller
from viberr_runner.backend_registry import BackendRegistry
from viberr_runner.gates import (
    CodexWeeklyOnly,
    GateEvaluator,
    UsageReading,
    UsageWindow,
    WAIT_FOR_PROCESSING_CONTROLS,
)
from viberr_runner.journal import Journal
from viberr_runner.native_lifecycle import NativeFailure, NativeLifecycle
from viberr_runner.native_github import NativeGitHub
from viberr_runner.policy import ExecutionPolicy
from viberr_runner.private_fix import KIND as PRIVATE_FIX
from viberr_runner.recovery import ReconciliationRequired
from viberr_runner.workspaces import Workspace, git
from viberr_runner.workspaces import WorkspaceManager
from .test_native_delivery import GitHub
from .test_gates import CONFIG, NOW

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None
REPOSITORY_READ = NativeGitHub.repository
if SDK_AVAILABLE:
    from viberr_executor.compact_profiles import profiles as worker_profiles
    from viberr_executor import (
        SLOT_PROTOCOL_VERSION as PROTOCOL_VERSION,
        SLOT_QUALIFICATION_VERSION as QUALIFICATION_VERSION,
    )
    from viberr_executor.artifacts import pack, unpack, result_manifest
    from viberr_executor.client import ExecutorUnavailable
    from viberr_executor.contracts import canonical, digest
    from viberr_executor.validation_profile import STDLIB_PROFILE_ID, ValidationProfile


class Executor:
    compact = True

    def __init__(self, profile):
        self.instance, self.boot = str(uuid4()), str(uuid4())
        self.agent = worker_profiles(profile.image, profile.dependency_digest)[0][0]
        self.profiles = [
            self.agent,
            *profile.executor_profiles(),
            profile.setup_profile(),
        ]
        self.artifacts, self.manifests, self.states, self.outputs, self.logfiles = (
            {},
            {},
            {},
            {},
            {},
        )
        self.started = []
        self.no_change = False
        self.validation_failures = 0
        self.unknown = set()
        self.active = None
        self.fenced = False

    def capabilities(self):
        return {
            "schema_version": 1,
            "runtime": "compact-worker-v1",
            "protocol_version": PROTOCOL_VERSION,
            "qualification_version": QUALIFICATION_VERSION,
            "qualified": True,
            "accepting_work": self.active is None and not self.fenced,
            "active_operation_id": self.active,
            "fenced": self.fenced,
            "binding_digest": "e" * 64,
            "instance_id": self.instance,
            "worker_boot": self.boot,
            "profiles": [
                {**profile.data(), "profile_digest": profile.digest}
                for profile in self.profiles
            ],
        }

    def identity(self):
        return {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "instance_id": self.instance,
            "worker_boot": self.boot,
            "binding_digest": "e" * 64,
        }

    def request(self, path, data=None):
        if path.startswith("/v3/logins/"):
            return {"available": True, "login_digest": "d" * 64}
        raise AssertionError("Unexpected executor route: " + path)

    def upload(self, kind, content):
        self.artifacts[digest(content)] = content
        return {"sha256": digest(content)}

    def prepare(self, manifest):
        identity = manifest["operation_id"]
        if identity in self.manifests:
            assert self.manifests[identity] == manifest
        else:
            self.manifests[identity] = deepcopy(manifest)
            self.states[identity] = {
                "operation_id": identity,
                "state": "not-started",
                "execution_identity": self.identity(),
            }
        return self.status(identity)

    def supply_secret(self, *args):
        return {}

    def start(self, identity):
        if self.states[identity]["state"] != "not-started":
            return self.status(identity)
        self.started.append(identity)
        manifest = self.manifests[identity]
        source = self.artifacts[manifest["source_digest"]]
        output = source
        agent = manifest["profile_id"] == self.agent.profile_id
        if agent and not self.no_change:
            files = unpack(source)
            files["answer.py"] = (0o644, f"answer = {len(self.started) + 1}\n".encode())
            output = pack(files)
        logs = b""
        if agent:
            logs = (
                json.dumps({"type": "thread.started", "thread_id": str(uuid4())})
                + "\n"
                + json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                )
                + "\n"
            ).encode()
        failed = not agent and self.validation_failures > 0
        if failed:
            self.validation_failures -= 1
        self.logfiles[identity] = logs
        self.outputs[identity] = output
        now = datetime.now(timezone.utc).timestamp()
        self.states[identity] = {
            "operation_id": identity,
            "state": "exited",
            "descendants_terminated": True,
            "execution_identity": self.identity(),
            "result": {
                "run_id": manifest["run_id"],
                "operation_id": identity,
                "execution_identity": self.identity(),
                "terminated": True,
                "started_at": now,
                "ended_at": now,
                "exit_code": 1 if failed else 0,
                "timed_out": False,
                "canceled": False,
                "log_truncated": False,
                "log_digest": digest(logs),
                "artifact": result_manifest(source, output),
            },
        }
        return self.status(identity)

    def status(self, identity):
        if identity in self.unknown:
            return {"operation_id": identity, "state": "unknown"}
        value = deepcopy(self.states[identity])
        value.setdefault("execution_identity", self.identity())
        value.setdefault("worker_boot", self.boot)
        if "result" in value:
            value["result"].setdefault("execution_identity", self.identity())
        return value

    def termination_receipt(self, identity):
        observed = self.status(identity)
        return {
            "schema_version": 1,
            "instance_id": self.instance,
            "operation_id": identity,
            "run_id": self.manifests[identity]["run_id"],
            "manifest_digest": digest(canonical(self.manifests[identity])),
            "state": observed["state"],
            "resources_terminated": observed.get("descendants_terminated") is True,
            "receipt_digest": digest(canonical(observed.get("result", {}))),
        }

    def stop(self, identity):
        if self.states[identity]["state"] == "not-started":
            manifest = self.manifests[identity]
            self.states[identity] = {
                "operation_id": identity,
                "state": "exited",
                "descendants_terminated": True,
                "execution_identity": self.identity(),
                "result": {
                    "run_id": manifest["run_id"],
                    "operation_id": identity,
                    "terminated": True,
                    "exit_code": None,
                    "canceled": True,
                },
            }
        return self.status(identity)

    def logs(self, identity, offset=0, limit=65536):
        return self.logfiles.get(identity, b"")[offset : offset + limit]

    def export(self, identity, source):
        output = self.outputs[identity]
        return result_manifest(source, output), output

    def operation(self, identity, action):
        assert action == "result"
        source = self.artifacts[self.manifests[identity]["source_digest"]]
        output = self.outputs[identity]
        return {
            "manifest": result_manifest(source, output),
            "content": base64.b64encode(output).decode(),
        }


class Queue:
    def __init__(self, source):
        self.source = source
        self.artifacts = []
        self.finishes = []
        self.fail_source = False
        self.default_branch = "main"
        self.private_source_reader = False

    def request(self, method, path, payload=None):
        if path.endswith("/source/refresh/"):
            return {
                "eligible": not self.fail_source,
                "reason": "Source closed" if self.fail_source else "",
                "source_snapshot": self.source,
                "repository": {
                    "repository_id": 17,
                    "repository_url": "https://github.com/owner/repo.git",
                    "default_branch": self.default_branch,
                    "owner_id": 1,
                },
            }
        if path.endswith("/secrets/"):
            if self.private_source_reader and (payload or {}).get("purpose") == "issue":
                return {
                    "credential": {
                        "id": 2,
                        "provider": "github",
                        "kind": "token",
                        "version": 1,
                    },
                    "material": {"secret": "fixture-source-token"},
                    "access_mode": "source-read-only",
                }
            return {
                "credential": {
                    "id": 1,
                    "provider": "codex",
                    "kind": "login",
                    "version": 2,
                },
                "material": {"secret": "codex:1"},
            }
        if path.endswith("/contexts/") or path.endswith("/plans/"):
            name = "context" if path.endswith("/contexts/") else "plan"
            return {
                name: {
                    "id": payload["operation_id"],
                    "digest": digest(canonical(payload["document"])),
                    "document": payload["document"],
                }
            }
        if method == "GET" and "/operations/" in path:
            raise NotFoundError("Fixture operation does not exist")
        if path.endswith("/artifacts/"):
            self.artifacts.append(deepcopy(payload))
            return {
                "evidence": {
                    "operation_id": payload["operation_id"],
                    "kind": payload["kind"],
                    "data": payload["data"],
                }
            }
        if path.endswith("/finish/"):
            self.finishes.append(deepcopy(payload))
        return {}


class SubscriptionGate:
    def __init__(
        self, fixture, *, clock=lambda: datetime.now(timezone.utc), weekly_only=False
    ):
        from .test_runtime import shared_configuration

        self.weekly, self.five_hour = 90, 90
        self.weekly_only = weekly_only
        if weekly_only:
            self.five_hour = None
        self.configuration = deepcopy(CONFIG)
        self.configuration.update(
            schema_version=2, runner_configuration_id=1, credentials=[]
        )
        run = fixture.state["run"]["run"]
        snapshot = run["configuration_snapshot"]
        snapshot["runner_configuration_id"] = 1
        credential = snapshot["effective"].setdefault("implementation_credential_id", 1)
        account = {
            "backend": "codex",
            "credential_id": credential,
            "subscription_verified": True,
        }
        self.configuration["accounts"] = [account]
        account["token_budget"] = {
            "id": 1,
            "name": "Fixture budget",
            "weekly_remaining_percent": 40,
            "five_hour_remaining_percent": 0 if weekly_only else 30,
        }
        queue = fixture.queue
        queue.configuration = lambda: shared_configuration(deepcopy(self.configuration))
        queue.gate_report = Mock()
        queue.reconcile = lambda _run_id: {"run": deepcopy(fixture.state["run"]["run"])}
        run["state"] = "active"
        gates = GateEvaluator(
            fixture.journal, clock=clock, adapters={("codex", credential): self}
        )
        decision = gates.evaluate(self.configuration, fixture.state)
        gates.prepare_claim(fixture.state, fixture.run_id, decision)
        gates.record_claim(fixture.state, fixture.run_id)
        controller = Controller(
            queue,
            fixture.journal,
            stop=fixture.host.stop,
            gates=gates,
            backends=BackendRegistry({"codex": lambda: self}),
        )

        def checkpoint(**kwargs):
            controller.state = fixture.state
            return controller.checkpoint(**kwargs)

        fixture.host.checkpoint = checkpoint

    def bind(self, account):
        from .gates import SubscriptionBinding

        return SubscriptionBinding("f" * 64, (account["credential_id"],))

    def read_usage(self, account, now, *, binding=None):
        return UsageReading(
            True,
            tuple(
                UsageWindow(window, remaining, now, now + timedelta(hours=1))
                for window, remaining in (
                    ("weekly", self.weekly),
                    ("five_hour", self.five_hour),
                )
                if remaining is not None
            ),
            CodexWeeklyOnly(binding.key, now) if self.weekly_only else None,
        )


@unittest.skipUnless(
    SDK_AVAILABLE and shutil.which("git"),
    "Native lifecycle tests require the runtime extra and Git",
)
class NativeLifecycleTests(unittest.TestCase):
    def setUp(self, *, stdlib=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.journal = Journal(self.root / "journal")
        self.journal.__enter__()
        self.addCleanup(self.journal.__exit__)
        self.run_id = getattr(self, "supervision_run_id", str(uuid4()))
        directory = self.root / "workspaces" / self.run_id
        checkout = directory / "checkout"
        checkout.mkdir(parents=True)
        git(["init", "-b", "main", str(checkout)], local=True)
        if stdlib:
            (checkout / "tests").mkdir()
            (checkout / "tests" / "test_answer.py").write_text(
                "from unittest import TestCase\n"
                "from answer import answer\n\n"
                "class AnswerTests(TestCase):\n"
                "    def test_answer(self):\n"
                "        self.assertGreater(answer, 1)\n"
            )
        else:
            (checkout / "requirements.txt").write_bytes(b"")
        (checkout / "answer.py").write_text("answer = 1\n")
        git(["add", "."], checkout)
        git(
            [
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=fixture@example.test",
                "commit",
                "-m",
                "Base",
            ],
            checkout,
        )
        revision = git(["rev-parse", "HEAD"], checkout)
        git(["update-ref", "refs/remotes/origin/main", revision], checkout)
        git(["checkout", "-b", "task/native"], checkout)
        self.workspace = Workspace(
            self.run_id,
            "https://github.com/owner/repo.git",
            "main",
            "main",
            revision,
            "task/native",
            directory,
        )
        (directory / "workspace.json").write_text(
            json.dumps({**asdict(self.workspace), "directory": str(directory)})
        )
        self.profile = ValidationProfile(
            "sha256:" + "b" * 64, "sha256:" + "c" * 64, hashlib.sha256(b"").hexdigest()
        )
        self.executor = Executor(self.profile)
        selected = (
            self.profile.for_recipe(STDLIB_PROFILE_ID) if stdlib else self.profile
        )
        if stdlib:
            self.executor.profiles.extend(selected.executor_profiles())
        policy = replace(
            ExecutionPolicy(),
            runtime_profile=self.executor.agent.profile_id,
            validation_profile=selected.profile_id,
            network_hosts=self.executor.agent.network_hosts,
        )
        item = {
            "title": "Update the answer",
            "instructions": "Improve answer.py",
            "source": "manual",
            "repository_url": self.workspace.repository_url,
            "base_branch": "main",
            "branch_name": "task/native",
            "claim_token": str(uuid4()),
        }
        self.queue = Queue(
            {
                "schema_version": 1,
                "source": "manual",
                "title": item["title"],
                "instructions": item["instructions"],
                "issue": None,
                "comments": [],
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "checkout": {
                    key: item[key]
                    for key in ("repository_url", "base_branch", "branch_name")
                },
            }
        )

        def allow_checkpoint(*, verify_authority=None, **_):
            if verify_authority is not None and not self.state["run"]["run"].get(
                "cancellation_requested_at"
            ):
                verify_authority()
            return True

        self.host = SimpleNamespace(
            client=self.queue,
            journal=self.journal,
            stop=threading.Event(),
            checkpoint=allow_checkpoint,
            workspaces=SimpleNamespace(
                directory=directory.parent,
                prepare=lambda *args, **kwargs: self.workspace,
            ),
        )
        self.state = self.journal.load()
        self.state.update(
            runner_id=1,
            run={
                "run": {
                    "id": self.run_id,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "configuration_revision": "f" * 64,
                    "configuration_snapshot": {
                        "execution_kind": "native",
                        "execution_policy": policy.to_data(),
                        "global": {
                            "task_timeout_seconds": 3600,
                            "implementation_timeout_seconds": 1200,
                            "validation_timeout_seconds": 1200,
                        },
                        "effective": {
                            "implementation_backend": "codex",
                            "implementation_model": "gpt-6.1-sol",
                        },
                    },
                },
                "item": item,
            },
        )
        github = patch(
            "viberr_runner.native_github.NativeGitHub.repository",
            return_value=(
                {
                    "repository_id": 17,
                    "repository": "owner/repo",
                    "repository_url": self.workspace.repository_url,
                    "owner_id": 1,
                    "default_branch": "main",
                },
                {},
            ),
        )
        github.start()
        self.addCleanup(github.stop)

    def engine(self):
        return NativeLifecycle(
            self.host, executor=self.executor, validation_profile=self.profile
        )

    def test_final_model_checkpoint_waits_after_source_refresh_and_reuses_request(self):
        self.advance("agent")
        usage = SubscriptionGate(self)
        original = self.queue.request

        def refresh(method, path, payload=None):
            if path.endswith("/source/refresh/") and self.state["native"].get(
                "agent", {}
            ).get("intent_id"):
                usage.weekly = 40
            return original(method, path, payload)

        with patch.object(self.queue, "request", side_effect=refresh):
            self.assertEqual(self.engine().step(self.state), "wait")
        self.assertEqual(self.executor.started, [])
        self.state = self.journal.load()
        operation = self.state["native"]["agent"]["request"]["operation_id"]
        self.assertEqual(self.state["gates"]["checkpoint"]["checkpoint"], "model")
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_reserve"]
        )
        self.assertEqual(self.executor.status(operation)["state"], "not-started")

        usage.weekly, usage.five_hour = 41, 30
        self.assertEqual(self.engine().step(self.state), "wait")
        self.assertEqual(self.executor.started, [])
        usage.five_hour = 31
        self.assertEqual(self.engine().step(self.state), "running")
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(sum(self.state["gates"]["counts"].values()), 1)

    def test_running_prompt_reaches_its_receipt_with_a_missing_window(self):
        self.advance("agent")
        usage = SubscriptionGate(self)
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        complete = self.executor.status(operation)
        self.occupied_worker(operation)
        self.executor.pause = Mock()
        self.executor.resume = Mock()
        self.state = self.journal.load()
        usage.five_hour = None
        self.assertEqual(self.engine().step(self.state), "running")
        self.executor.pause.assert_not_called()
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_missing"]
        )

        usage.configuration["global"]["paused"] = True
        self.assertEqual(self.engine().step(self.state), "wait")
        self.executor.pause.assert_called_once_with(operation)
        usage.configuration["global"]["paused"] = False
        self.assertEqual(self.engine().step(self.state), "running")
        self.executor.resume.assert_called_once_with(operation)

        self.executor.states[operation] = complete
        self.executor.active = None
        self.assertEqual(self.engine().step(self.state), "continue")
        self.assertEqual(self.state["native"]["phase"], "import_candidate")
        self.assertEqual(self.executor.started, [operation])

    def test_weekly_only_reserve_edit_lets_active_prompt_continue(self):
        self.advance("agent")
        usage = SubscriptionGate(self, weekly_only=True)
        [account] = usage.configuration["accounts"]
        budget = account["token_budget"]
        budget["five_hour_remaining_percent"] = 30
        usage.configuration["revision"] = "nonzero-reserve"
        self.assertEqual(self.engine().step(self.state), "wait")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_reserve"]
        )

        budget["five_hour_remaining_percent"] = 0
        usage.configuration["revision"] = "zero-reserve"
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        self.occupied_worker(operation)
        self.executor.pause = Mock()

        budget["five_hour_remaining_percent"] = 30
        usage.configuration["revision"] = "edited-reserve"
        self.assertEqual(self.engine().step(self.state), "running")
        self.executor.pause.assert_not_called()
        checkpoint = self.state["gates"]["checkpoint"]
        self.assertEqual(checkpoint["checkpoint"], "periodic")
        self.assertEqual(checkpoint["reasons"], ["usage_reserve"])
        self.assertEqual(checkpoint["readings"][0]["status"], "conflict")

        account["budget_conflict"] = True
        usage.configuration["revision"] = "conflicting-assignment"
        self.assertEqual(self.engine().step(self.state), "wait")
        self.executor.pause.assert_called_once_with(operation)
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_conflict"]
        )
        self.assertEqual(self.executor.started, [operation])

    def occupied_worker(self, operation):
        self.executor.active = operation
        self.executor.states[operation] = {
            "operation_id": operation,
            "state": "running",
            "execution_identity": self.executor.identity(),
        }

    def test_busy_worker_supervision_cannot_admit_a_new_dispatch(self):
        self.advance("agent")
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        self.occupied_worker(operation)
        engine = self.engine()
        engine.state = self.state
        engine.native["source_checked_at"] = 0
        self.assertTrue(engine.checkpoint(active_prompt=True))
        with self.assertRaisesRegex(NativeFailure, "capacity blocks validation"):
            engine.model_dispatch_checkpoint(
                engine.native["agent"]["request"]["deadline"]
            )
        self.assertEqual(self.executor.started, [operation])

    def test_busy_worker_checks_owner_qualification_profiles_binding_and_fence(self):
        self.advance("agent")
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        self.occupied_worker(operation)
        qualified = self.executor.capabilities()
        engine = self.engine()
        engine.state = self.state
        engine.native["source_checked_at"] = 0
        other_operation = str(uuid4())
        manifest = {
            **self.executor.manifests[operation],
            "operation_id": other_operation,
        }
        self.executor.prepare(manifest)
        engine.resources.operation(self.run_id, manifest, kind="agent")
        engine.resources.dispatch(self.run_id, other_operation)
        self.executor.states[other_operation]["state"] = "running"

        for field, value in (
            ("active_operation_id", str(uuid4())),
            ("active_operation_id", other_operation),
            ("active_operation_id", None),
            ("fenced", True),
            ("fenced", None),
            ("qualified", False),
            ("profiles", []),
        ):
            with (
                self.subTest(field=field, value=value),
                patch.object(
                    self.executor,
                    "capabilities",
                    return_value={**qualified, field: value},
                ),
                self.assertRaises(NativeFailure),
            ):
                engine.checkpoint(active_prompt=True)

        for field, value in (
            ("instance_id", str(uuid4())),
            ("instance_id", None),
            ("worker_boot", str(uuid4())),
            ("worker_boot", None),
            ("binding_digest", "a" * 64),
            ("binding_digest", None),
        ):
            with (
                self.subTest(field=field, value=value),
                patch.object(
                    self.executor,
                    "capabilities",
                    return_value={**qualified, field: value},
                ),
                self.assertRaises(ReconciliationRequired),
            ):
                engine.checkpoint(active_prompt=True)

        proof = self.executor.states[operation]["execution_identity"]
        proof["worker_boot"] = str(uuid4())
        with self.assertRaisesRegex(
            ReconciliationRequired, "status and presence proof"
        ):
            engine.checkpoint(active_prompt=True)
        self.assertEqual(self.executor.started, [operation])

    def test_recent_source_refresh_does_not_allow_unqualified_or_replaced_resume(self):
        self.advance("agent")
        usage = SubscriptionGate(self)
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        self.occupied_worker(operation)
        self.executor.pause = Mock()
        self.executor.resume = Mock()
        usage.configuration["global"]["paused"] = True
        self.assertEqual(self.engine().step(self.state), "wait")
        self.executor.pause.assert_called_once_with(operation)

        usage.configuration["global"]["paused"] = False
        engine = self.engine()
        engine.state = self.journal.load()
        engine.native["source_checked_at"] = time.time()
        qualified = self.executor.capabilities()
        for fields, error in (
            ({"qualified": False}, NativeFailure),
            ({"worker_boot": str(uuid4())}, ReconciliationRequired),
        ):
            with (
                self.subTest(fields=fields),
                patch.object(
                    self.executor,
                    "capabilities",
                    return_value={**qualified, **fields},
                ),
                self.assertRaises(error),
            ):
                engine.checkpoint(active_prompt=True)
            self.assertTrue(engine.native["paused"])
        self.executor.resume.assert_not_called()

    def test_resume_gate_can_reconcile_exact_operation_finishing_in_the_same_slot(self):
        self.advance("agent")
        usage = SubscriptionGate(self)
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        terminal = self.executor.status(operation)
        self.occupied_worker(operation)
        self.executor.pause = Mock()
        self.executor.resume = Mock(return_value=terminal)
        usage.configuration["global"]["paused"] = True
        self.assertEqual(self.engine().step(self.state), "wait")
        usage.configuration["global"]["paused"] = False
        checkpoint = self.host.checkpoint

        def complete_after_gate(**kwargs):
            allowed = checkpoint(**kwargs)
            if allowed and kwargs.get("resume"):
                self.executor.states[operation] = terminal
                self.executor.active = None
            return allowed

        with patch.object(self.host, "checkpoint", side_effect=complete_after_gate):
            self.assertEqual(self.engine().step(self.state), "continue")
        self.executor.resume.assert_called_once_with(operation)
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(self.state["native"]["phase"], "import_candidate")

    def test_waiting_status_survives_lost_implementation_and_wait_responses(self):
        self.advance("agent")
        usage = SubscriptionGate(self)
        original = self.queue.request
        sent, accepted = [], {}

        def request(method, path, payload=None):
            if path.endswith("/native/status/"):
                document = deepcopy(payload)
                sent.append(document)
                sequence = document["sequence"]
                if sequence not in accepted:
                    accepted[sequence] = document
                    raise AmbiguousRequest("Fixture lost the accepted native status.")
                self.assertEqual(accepted[sequence], document)
            return original(method, path, payload)

        with patch.object(self.queue, "request", side_effect=request):
            with self.assertRaises(AmbiguousRequest):
                self.engine().step(self.state)
            [operation] = self.executor.started
            self.occupied_worker(operation)
            self.executor.pause = Mock()
            usage.configuration["global"]["paused"] = True
            self.state = self.journal.load()
            with self.assertRaises(AmbiguousRequest):
                self.engine().step(self.state)
            self.state = self.journal.load()
            self.assertTrue(self.state["native"]["paused"])
            self.assertEqual(self.state["native"]["status_request"]["stage"], "waiting")
            self.assertEqual(self.engine().step(self.state), "wait")

        implementation, waiting = accepted.values()
        self.assertEqual(implementation["stage"], "implementation")
        self.assertEqual(waiting["stage"], "waiting")
        self.assertEqual(waiting["wait_reason"], WAIT_FOR_PROCESSING_CONTROLS)
        self.assertEqual(waiting["sequence"], implementation["sequence"] + 1)
        self.assertEqual(sent, [implementation, implementation, waiting, waiting])
        self.assertNotIn("status_request", self.state["native"])
        self.assertEqual(self.state["native"]["last_status"]["stage"], "waiting")
        self.assertEqual(self.executor.started, [operation])

    def test_controls_close_during_worker_prepare_and_the_waiting_prompt_expires(self):
        self.advance("agent")
        usage = SubscriptionGate(self)
        original = self.executor.prepare
        observations = []

        def prepare(manifest):
            result = original(manifest)
            observations.append(manifest["operation_id"])
            if len(observations) == 3:
                usage.weekly = 40
            return result

        with patch.object(self.executor, "prepare", side_effect=prepare):
            self.assertEqual(self.engine().step(self.state), "wait")
        self.assertEqual(len(observations), 3)
        self.assertEqual(self.executor.started, [])
        self.state = self.journal.load()
        request = self.state["native"]["agent"]["request"]
        expired = datetime.fromisoformat(request["deadline"]) + timedelta(seconds=1)
        with patch("viberr_runner.native_lifecycle.utcnow", return_value=expired):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertIn("deadline", self.queue.finishes[0]["error_summary"])
        self.assertEqual(self.executor.started, [])
        self.assertEqual(sum(self.state["gates"]["counts"].values()), 1)

    def test_dispatched_but_unstarted_prompt_expires_while_usage_blocks_restart(self):
        self.advance("agent")
        usage = SubscriptionGate(self)
        with patch.object(self.executor, "start", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.engine().step(self.state)
        self.state = self.journal.load()
        request = self.state["native"]["agent"]["request"]
        operation = request["operation_id"]
        self.assertIn(
            operation, self.engine().resources.load(self.run_id)["dispatched"]
        )
        self.assertEqual(
            self.executor.termination_receipt(operation)["state"], "not-started"
        )

        usage.weekly = None
        expired = datetime.fromisoformat(request["deadline"]) + timedelta(seconds=1)
        with patch("viberr_runner.native_lifecycle.utcnow", return_value=expired):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertIn("deadline", self.queue.finishes[0]["error_summary"])
        self.assertEqual(self.executor.started, [])
        self.assertEqual(sum(self.state["gates"]["counts"].values()), 1)

    def test_paused_prompt_does_not_resume_if_window_closes_during_source_read(self):
        self.advance("agent")
        now = NOW
        usage = SubscriptionGate(self, clock=lambda: now)
        controls = usage.configuration["global"]
        controls.update(
            schedule_mode="windows",
            windows=[{"days": [0], "start": "22:00", "end": "23:01"}],
        )
        self.assertEqual(self.engine().step(self.state), "running")
        [operation] = self.executor.started
        self.occupied_worker(operation)
        self.executor.pause = Mock()
        self.executor.resume = Mock()
        controls["paused"] = True
        self.assertEqual(self.engine().step(self.state), "wait")
        self.executor.pause.assert_called_once_with(operation)
        controls["paused"] = False
        usage.five_hour = None
        self.state["native"]["source_checked_at"] = 0
        original = self.queue.request
        statuses = []

        def refresh(method, path, payload=None):
            nonlocal now
            if path.endswith("/source/refresh/"):
                now = NOW + timedelta(minutes=1)
            if path.endswith("/native/status/"):
                statuses.append(payload)
            return original(method, path, payload)

        with patch.object(self.queue, "request", side_effect=refresh):
            self.assertEqual(self.engine().step(self.state), "wait")
        self.executor.resume.assert_not_called()
        self.assertEqual(
            self.state["gates"]["checkpoint"]["reasons"], ["usage_missing"]
        )
        self.assertEqual(
            statuses[-1]["wait_reason"],
            "Waiting for processing controls to allow this operation.",
        )
        self.assertTrue(self.state["native"]["paused"])
        self.assertEqual(self.executor.started, [operation])

    def superseded_source(self):
        original = self.queue.request

        def request(method, path, payload=None):
            if path.endswith("/source/refresh/"):
                raise SupersededSourceError("Newer observation")
            return original(method, path, payload)

        return patch.object(self.queue, "request", side_effect=request)

    def test_superseded_source_pauses_and_resumes_same_agent_after_restart(self):
        self.advance("agent")
        self.assertEqual(self.engine().step(self.state), "running")
        operation = self.executor.started[0]
        self.occupied_worker(operation)
        self.executor.states[operation]["container_id"] = "same-container"
        self.executor.pause = Mock(return_value={"paused": True})
        self.executor.resume = Mock(return_value={"paused": False})
        self.state["native"]["source_checked_at"] = 0
        deadline = self.state["native"]["deadline"]
        agent_deadline = self.state["native"]["agent"]["session"]["manifest"][
            "deadline"
        ]
        with self.superseded_source():
            self.assertEqual(self.engine().step(self.state), "wait")
            self.state = self.journal.load()
            self.assertEqual(self.engine().step(self.state), "wait")
        self.assertTrue(self.state["native"]["paused"])
        reads = self.state["native"]["transport_reads"]
        self.assertEqual(next(iter(reads.values()))["attempts"], 1)
        next(iter(reads.values()))["retry_at"] = 0
        self.journal.save(self.state)
        self.state = self.journal.load()
        self.assertEqual(self.engine().step(self.state), "running")
        self.executor.pause.assert_called_with(operation)
        self.executor.resume.assert_called_once_with(operation)
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(
            self.executor.states[operation]["container_id"], "same-container"
        )
        self.assertEqual(self.state["native"]["deadline"], deadline)
        self.assertEqual(
            self.state["native"]["agent"]["session"]["manifest"]["deadline"],
            agent_deadline,
        )
        self.assertFalse(self.state["native"]["paused"])
        self.assertEqual(self.state["native"]["transport_reads"], {})
        self.assertEqual(self.queue.finishes, [])

    def test_superseded_source_exhausts_without_relaunching_completed_work(self):
        self.advance("delivery")
        starts = list(self.executor.started)
        self.state["native"]["source_checked_at"] = 0
        with self.superseded_source():
            for _ in range(2):
                self.assertEqual(self.engine().step(self.state), "wait")
                self.state = self.journal.load()
                for record in self.state["native"]["transport_reads"].values():
                    record["retry_at"] = 0
                self.journal.save(self.state)
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.executor.started, starts)
        self.assertEqual(len(self.queue.finishes), 1)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertIn("three bounded attempts", self.queue.finishes[0]["error_summary"])

    def test_lost_source_pause_response_preserves_resume_after_restart(self):
        from viberr_executor.client import ExecutorUnavailable

        self.advance("agent")
        self.engine().step(self.state)
        operation = self.executor.started[0]
        self.occupied_worker(operation)
        self.executor.pause = Mock(side_effect=ExecutorUnavailable("Lost pause reply"))
        self.executor.resume = Mock(return_value={"paused": False})
        self.state["native"]["source_checked_at"] = 0
        with self.superseded_source():
            with self.assertRaises(ReconciliationRequired):
                self.engine().step(self.state)
        self.state = self.journal.load()
        self.assertTrue(self.state["native"]["paused"])
        for record in self.state["native"]["transport_reads"].values():
            record["retry_at"] = 0
        self.assertEqual(self.engine().step(self.state), "running")
        self.executor.resume.assert_called_once_with(operation)
        self.assertEqual(self.executor.started, [operation])

    def test_cancel_during_source_recollection_stops_without_another_read(self):
        self.advance("delivery")
        starts = list(self.executor.started)
        self.state["native"]["source_checked_at"] = 0
        with self.superseded_source() as requests:
            self.assertEqual(self.engine().step(self.state), "wait")
            self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
                timezone.utc
            ).isoformat()
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        source_calls = [
            entry
            for entry in requests.call_args_list
            if entry.args[1].endswith("/source/refresh/")
        ]
        self.assertEqual(len(source_calls), 1)
        self.assertEqual(self.executor.started, starts)
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")

    def test_generic_source_conflict_is_terminal_without_recollection(self):
        self.advance("agent")
        self.state["native"]["source_checked_at"] = 0
        original = self.queue.request

        def request(method, path, payload=None):
            if path.endswith("/source/refresh/"):
                raise ConflictError("Different source authority")
            return original(method, path, payload)

        with patch.object(self.queue, "request", side_effect=request):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")

    def test_deadline_stops_source_recollection_without_a_new_agent(self):
        self.advance("agent")
        self.state["native"]["source_checked_at"] = 0
        with self.superseded_source():
            self.assertEqual(self.engine().step(self.state), "wait")
        self.state["native"]["deadline"] = "2000-01-01T00:00:00+00:00"
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.executor.started, [])
        self.assertIn("deadline", self.queue.finishes[0]["error_summary"])

    def transient_repository_read(self):
        with patch.object(NativeGitHub, "repository", REPOSITORY_READ):
            with patch(
                "urllib.request.OpenerDirector.open",
                side_effect=URLError("Temporary DNS failure"),
            ):
                return self.engine().step(self.state)

    def test_transient_repository_read_preserves_run_before_dispatch(self):
        self.assertEqual(self.transient_repository_read(), "wait")
        self.assertEqual(self.queue.finishes, [])
        self.assertEqual(self.executor.started, [])
        self.state = self.journal.load()
        self.assertEqual(self.transient_repository_read(), "wait")
        record = next(iter(self.state["native"]["transport_reads"].values()))
        self.assertEqual(record["attempts"], 1)

    def test_transient_repository_read_preserves_completed_agent_and_validation(self):
        self.advance("delivery")
        started = list(self.executor.started)
        self.assertEqual(self.transient_repository_read(), "wait")
        self.assertEqual(self.queue.finishes, [])
        self.assertEqual(self.executor.started, started)
        self.assertEqual(len(started), len(self.profile.executor_profiles()) + 1)

    def test_cancel_during_read_backoff_finishes_without_agent_dispatch(self):
        self.transient_repository_read()
        self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
            timezone.utc
        ).isoformat()
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")
        self.assertEqual(self.executor.started, [])

    def test_exhausted_repository_read_finishes_without_replacement_work(self):
        for _ in range(2):
            self.assertEqual(self.transient_repository_read(), "wait")
            for record in self.state["native"]["transport_reads"].values():
                record["retry_at"] = 0
        self.assertEqual(self.transient_repository_read(), "reporting_pending")
        self.assertEqual(len(self.queue.finishes), 1)
        self.assertIn("three bounded attempts", self.queue.finishes[0]["error_summary"])
        self.assertEqual(self.executor.started, [])

    def test_exhausted_failure_reconciliation_preserves_claim_fence(self):
        from viberr_runner.native_reads import NativeReadExhausted

        self.transient_repository_read()
        self.state["native"]["failure"] = "Canceled by operator."
        self.state["native"]["outcome"] = "canceled"
        with patch(
            "viberr_runner.native_delivery.NativeDelivery.reconcile_publications",
            side_effect=NativeReadExhausted("Read exhausted"),
        ):
            with self.assertRaises(ReconciliationRequired):
                self.engine().step(self.state)
        self.assertEqual(self.queue.finishes, [])

    def test_deadline_during_read_backoff_finishes_without_agent_dispatch(self):
        self.transient_repository_read()
        self.state["native"]["deadline"] = "2000-01-01T00:00:00+00:00"
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.executor.started, [])

    def test_pause_during_read_backoff_prevents_another_attempt(self):
        self.transient_repository_read()
        self.host.checkpoint = lambda: False
        self.assertEqual(self.engine().step(self.state), "wait")
        self.assertTrue(self.state["native"]["paused"])
        record = next(iter(self.state["native"]["transport_reads"].values()))
        self.assertEqual(record["attempts"], 1)

    def test_partial_failed_clone_restarts_with_the_same_read_budget(self):
        from viberr_runner import processes

        self.host.workspaces = WorkspaceManager(self.root / "fresh-workspaces")
        original = processes.run
        attempts = []

        def clone(arguments, **kwargs):
            if "clone" not in arguments:
                return original(arguments, **kwargs)
            attempts.append(arguments)
            checkout = Path(arguments[-1])
            if len(attempts) == 1:
                checkout.mkdir()
                (checkout / "partial").write_text("incomplete")
                return subprocess.CompletedProcess(
                    arguments, 128, b"", b"Could not resolve host: github.com"
                )
            self.assertFalse(checkout.exists())
            local = [
                "/usr/bin/git",
                "-c",
                "protocol.file.allow=always",
                "clone",
                "--no-checkout",
                "--no-local",
                "--single-branch",
                "--branch",
                "main",
                "--",
                str(self.workspace.checkout),
                str(checkout),
            ]
            return original(local, **kwargs)

        with patch("viberr_runner.delivery.processes.run", side_effect=clone):
            self.assertEqual(self.engine().step(self.state), "wait")
            record = next(iter(self.state["native"]["transport_reads"].values()))
            self.assertEqual(record["attempts"], 1)
            record["retry_at"] = 0
            self.journal.save(self.state)
            self.state = self.journal.load()
            self.assertEqual(self.engine().step(self.state), "continue")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.state["native"]["phase"], "agent")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes, [])

    def test_completed_clone_restart_finishes_checkout_without_recloning(self):
        from viberr_runner import processes
        from viberr_runner import workspaces

        self.host.workspaces = WorkspaceManager(self.root / "fresh-workspaces")
        original, original_git = processes.run, workspaces.git
        attempts = []

        def clone(arguments, **kwargs):
            if "clone" not in arguments:
                return original(arguments, **kwargs)
            attempts.append(arguments)
            local = [
                "/usr/bin/git",
                "-c",
                "protocol.file.allow=always",
                "clone",
                "--no-checkout",
                "--no-local",
                "--single-branch",
                "--branch",
                "main",
                "--",
                str(self.workspace.checkout),
                arguments[-1],
            ]
            return original(local, **kwargs)

        def interrupt(arguments, *args, **kwargs):
            if arguments[:2] == ["symbolic-ref", "--short"]:
                raise KeyboardInterrupt("supervisor restart")
            return original_git(arguments, *args, **kwargs)

        with patch("viberr_runner.delivery.processes.run", side_effect=clone):
            with patch("viberr_runner.workspaces.git", side_effect=interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.engine().step(self.state)
            self.state = self.journal.load()
            self.assertEqual(self.state["native"]["clone"]["state"], "completed")
            self.assertEqual(self.engine().step(self.state), "continue")
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.state["native"]["phase"], "agent")
        self.assertEqual(self.executor.started, [])

    def test_cancel_after_pause_inside_push_preflight_finishes_without_publication(
        self,
    ):
        from viberr_runner import processes
        from viberr_runner.delivery import SupervisorGit
        from viberr_runner.native_delivery import NativeDelivery

        self.advance("delivery")
        transport = SupervisorGit(token="fixture-token")
        paused = []
        original = processes.run

        def run(arguments, **kwargs):
            if "push" in arguments:
                paused.append(True)
            return original(arguments, **kwargs)

        self.host.checkpoint = lambda: not paused
        github = GitHub()
        github.base_revision = self.state["native"]["candidate"]["workspace"][
            "base_revision"
        ]
        with patch.object(NativeDelivery, "clients", return_value=(github, transport)):
            with patch.object(transport, "observed_remote", return_value=""):
                with patch.object(processes, "run", side_effect=run):
                    self.assertEqual(self.engine().step(self.state), "wait")
                self.state = self.journal.load()
                self.assertFalse(
                    self.state["native"]["delivery"].get("push_dispatched")
                )
                self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
                    timezone.utc
                ).isoformat()
                self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(len(paused), 1)
        self.assertEqual(len(self.queue.finishes), 1)
        self.assertEqual(self.queue.finishes[0]["outcome"], "canceled")

    def advance(self, phase):
        for _ in range(50):
            if (
                self.state.get("native", {}).get("phase") == phase
                or self.queue.finishes
            ):
                return
            self.engine().step(self.state)
        self.fail("Native fixture did not reach " + phase)

    def test_restart_after_agent_completion_validates_exact_commit_without_relaunch(
        self,
    ):
        self.advance("import_candidate")
        starts = list(self.executor.started)
        self.state = self.journal.load()
        self.advance("delivery")
        self.assertEqual(self.executor.started[:1], starts)
        self.assertEqual(
            len(self.executor.started), len(self.profile.executor_profiles()) + 1
        )
        self.assertEqual(
            git(["rev-parse", "HEAD^{tree}"], self.workspace.checkout),
            self.state["native"]["validation"]["evidence"]["tree_sha"],
        )

    def test_resolved_fork_is_frozen_before_checkout_and_retained_after_restart(self):
        fork = {"repository": "contributor/fork", "repository_id": 23, "owner_id": 7}
        selection = {
            "repository": "Contributor/Fork",
            "repository_id": None,
            "owner_id": None,
        }
        snapshot = self.state["run"]["run"]["configuration_snapshot"]
        snapshot["fork"] = selection
        with (
            patch.object(NativeGitHub, "fork", return_value=fork) as verify,
            patch.object(NativeLifecycle, "require_new_fork_branch") as empty_fork,
            patch.object(
                self.host.workspaces, "prepare", return_value=self.workspace
            ) as checkout,
        ):
            self.advance("import_candidate")
        self.assertEqual(checkout.call_args.kwargs, {"start_from_base": True})
        self.assertEqual(empty_fork.call_args.args[1:3], (fork, "task/native"))
        checks = verify.call_args_list
        self.assertEqual(len(checks), 2)
        self.assertEqual(checks[0].args[0], selection)
        self.assertIs(checks[0].kwargs["exact_name"], False)
        self.assertEqual(checks[1].args[0], fork)
        self.assertIs(checks[1].kwargs["exact_name"], True)
        self.state = self.journal.load()
        self.advance("delivery")
        native = self.state["native"]
        repository = native["context"]["document"]["repository"]
        self.assertEqual(repository["repository_id"], 17)
        self.assertEqual(repository["repository_url"], self.workspace.repository_url)
        self.assertEqual(repository["fork"], fork)
        self.assertEqual(native["candidate"]["workspace"]["fork"], fork)

    def test_failed_validation_repairs_once_after_every_prior_operation_terminated(
        self,
    ):
        self.executor.validation_failures = 1
        self.advance("delivery")
        self.assertEqual(self.state["native"]["attempt"], 1)
        agents = [
            entry for entry in self.queue.artifacts if entry["kind"] == "native_agent"
        ]
        self.assertEqual(len(agents), 2)
        self.assertTrue(
            all(value["state"] == "exited" for value in self.executor.states.values())
        )

    def test_unknown_agent_never_selects_a_replacement_session(self):
        self.advance("agent")
        self.engine().step(self.state)
        operation = self.executor.started[0]
        self.executor.unknown.add(operation)
        with self.assertRaises(ReconciliationRequired):
            self.engine().step(self.state)
        self.assertEqual(self.executor.started, [operation])

    def test_no_change_finishes_with_explanation_and_no_commit(self):
        self.executor.no_change = True
        self.advance("delivery")
        self.assertEqual(self.queue.finishes[0]["outcome"], "no_change")
        self.assertEqual(
            git(["rev-list", "--count", "HEAD"], self.workspace.checkout), "1"
        )

    def test_source_closure_stops_owned_native_work_before_finish(self):
        self.advance("import_candidate")
        self.queue.fail_source = True
        self.state["native"]["source_checked_at"] = 0
        self.engine().step(self.state)
        self.assertEqual(self.queue.finishes[0]["status"], "failed")
        termination = [
            value
            for value in self.queue.artifacts
            if value["kind"] == "native_termination"
        ]
        self.assertEqual(len(termination), 1)

    def test_repair_allowance_is_bounded_to_two_new_sessions(self):
        self.executor.validation_failures = 3
        self.advance("delivery")
        self.assertEqual(self.state["native"]["attempt"], 2)
        self.assertEqual(
            len(
                [
                    value
                    for value in self.queue.artifacts
                    if value["kind"] == "native_agent"
                ]
            ),
            3,
        )
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")

    def test_cancel_with_unknown_executor_retains_claim_without_finish(self):
        self.advance("import_candidate")
        operation = self.executor.started[0]
        self.executor.unknown.add(operation)
        self.state["run"]["run"]["cancellation_requested_at"] = datetime.now(
            timezone.utc
        ).isoformat()
        with self.assertRaises(ReconciliationRequired):
            self.engine().step(self.state)
        self.assertEqual(self.queue.finishes, [])

    def test_confirmed_expired_session_without_export_finishes_failed(self):
        self.advance("agent")
        self.engine().step(self.state)
        operation = self.executor.started[0]
        result = self.executor.states[operation]["result"]
        result.update(exit_code=None, timed_out=True, canceled=True)
        result.pop("artifact")
        self.engine().step(self.state)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.state["native"]["phase"], "agent")
        self.assertEqual(
            git(["rev-list", "--count", "HEAD"], self.workspace.checkout), "1"
        )

    def test_default_branch_change_stops_before_importing_the_candidate(self):
        self.advance("import_candidate")
        self.queue.default_branch = "next"
        self.state["native"]["source_checked_at"] = 0
        self.engine().step(self.state)
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertIn("default branch changed", self.queue.finishes[0]["error_summary"])

    def test_lost_prepare_response_reuses_the_frozen_prompt_after_supervisor_upgrade(
        self,
    ):
        from viberr_executor.client import ExecutorUnavailable

        self.advance("agent")
        original = self.executor.prepare
        lost = False

        def prepare(manifest):
            nonlocal lost
            result = original(manifest)
            if not lost and manifest["profile_id"] == self.executor.agent.profile_id:
                lost = True
                raise ExecutorUnavailable("Fixture lost the prepared response")
            return result

        with patch.object(self.executor, "prepare", side_effect=prepare):
            with self.assertRaises(ReconciliationRequired):
                self.engine().step(self.state)
            frozen = self.state["native"]["agent"]["request"]["prompt"]
            with patch.object(
                NativeLifecycle,
                "agent_prompt",
                return_value="Changed supervisor header",
            ) as prompt:
                self.assertEqual(self.engine().step(self.state), "running")
                prompt.assert_not_called()
        self.assertEqual(self.state["native"]["agent"]["request"]["prompt"], frozen)
        self.assertEqual(len(self.executor.started), 1)


@unittest.skipUnless(
    SDK_AVAILABLE and shutil.which("git"),
    "Native lifecycle tests require the runtime extra and Git",
)
class StdlibLifecycleTests(unittest.TestCase):
    engine = NativeLifecycleTests.engine
    advance = NativeLifecycleTests.advance

    def setUp(self):
        NativeLifecycleTests.setUp(self, stdlib=True)
        self.stdlib = self.profile.for_recipe(STDLIB_PROFILE_ID)

    def check_artifacts(self):
        return [
            entry["data"]
            for entry in self.queue.artifacts
            if entry["kind"] == "native_validation"
        ]

    def test_exact_external_candidate_reaches_delivery_after_restart(self):
        self.advance("validation")
        self.assertEqual(self.engine().step(self.state), "running")
        self.state = self.journal.load()
        self.advance("delivery")

        self.assertEqual(self.state["native"]["phase"], "delivery")
        candidate = self.state["native"]["candidate"]
        self.assertEqual(
            candidate["requirements_digest"], self.stdlib.dependency_digest
        )
        (validation,) = self.check_artifacts()
        self.assertEqual(validation["state"], "passed")
        self.assertEqual(validation["profile"]["profile_digest"], self.stdlib.digest)
        self.assertEqual(
            validation["tree_sha"],
            git(["rev-parse", "HEAD^{tree}"], self.workspace.checkout),
        )
        (check,) = validation["checks"]
        self.assertEqual(check["id"], "unittest")
        receipt = check["receipt"]
        self.assertEqual(receipt["source_digest"], candidate["source_digest"])
        manifest = self.executor.manifests[receipt["operation_id"]]
        (fixed,) = self.stdlib.executor_profiles()
        self.assertEqual(manifest["profile_digest"], fixed.digest)
        self.assertEqual(manifest["network_hosts"], [])
        self.assertEqual(fixed.database_image, "")
        self.assertEqual(fixed.backend_secret_env, "")
        self.assertEqual(len(self.executor.started), 2)

    def test_failed_unittest_repairs_with_a_new_receipt_for_the_same_recipe(self):
        self.executor.validation_failures = 1
        self.advance("delivery")
        self.assertEqual(self.state["native"]["phase"], "delivery")
        self.assertEqual(self.state["native"]["attempt"], 1)
        failed, passed = self.check_artifacts()
        self.assertEqual([failed["state"], passed["state"]], ["failed", "passed"])
        self.assertEqual(failed["profile"], passed["profile"])
        self.assertNotEqual(failed["source_digest"], passed["source_digest"])
        self.assertNotEqual(
            failed["checks"][0]["receipt"]["operation_id"],
            passed["checks"][0]["receipt"]["operation_id"],
        )

    def test_private_fix_resumes_interrupted_validation_then_repairs_once(self):
        snapshot = self.state["run"]["run"]["configuration_snapshot"]
        snapshot["fix_intent"] = "private"
        snapshot["effective"]["issue_credential_id"] = 2
        snapshot["credential_references"] = [{"id": 2, "secret_version": 1}]
        self.queue.private_source_reader = True
        self.executor.validation_failures = 1
        self.advance("import_candidate")
        self.state = self.journal.load()
        self.assertEqual(self.state["native"]["schema_version"], 1)
        self.assertEqual(self.state["native"]["phase"], "import_candidate")
        self.advance("validation")
        launch = self.executor.start

        def start_then_disconnect(identity):
            launch(identity)
            raise ExecutorUnavailable("Fixture lost the validation start response")

        with patch.object(
            self.executor, "start", side_effect=start_then_disconnect
        ) as start:
            with self.assertRaises(ReconciliationRequired):
                self.engine().step(self.state)
        failed_operation = start.call_args.args[0]
        self.state = self.journal.load()
        self.assertEqual(self.state["native"]["phase"], "validation")
        deadline = self.state["native"]["deadline:validation_timeout_seconds"]
        self.assertEqual(self.engine().step(self.state), "continue")
        self.state = self.journal.load()
        self.assertEqual(self.state["native"]["phase"], "agent")
        self.assertEqual(self.state["native"]["attempt"], 1)
        self.advance("finish_private_fix")
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(
            self.state["native"]["deadline:validation_timeout_seconds"], deadline
        )
        self.assertEqual(
            [
                (
                    entry["data"]["kind"] + "-intent"
                    if entry["kind"] == "native_intent"
                    else entry["kind"]
                )
                for entry in self.queue.artifacts
            ],
            [
                "agent-intent",
                "native_agent",
                "native_workspace",
                "validation-intent",
                "native_validation",
                "agent-intent",
                "native_agent",
                "native_workspace",
                "validation-intent",
                "native_validation",
                PRIVATE_FIX,
                "native_termination",
            ],
        )
        failed, passed = self.check_artifacts()
        self.assertEqual([failed["state"], passed["state"]], ["failed", "passed"])
        self.assertEqual(len(self.executor.started), 4)
        self.assertEqual(len(set(self.executor.started)), 4)
        self.assertEqual(
            [
                entry["checks"][0]["receipt"]["operation_id"]
                for entry in (failed, passed)
            ],
            [failed_operation, self.executor.started[-1]],
        )
        self.assertEqual(
            [entry["outcome"] for entry in self.queue.finishes], ["fixed_privately"]
        )

    def prepare_private_retention(self):
        snapshot = self.state["run"]["run"]["configuration_snapshot"]
        snapshot["fix_intent"] = "private"
        snapshot["effective"]["issue_credential_id"] = 2
        snapshot["credential_references"] = [{"id": 2, "secret_version": 1}]
        self.queue.private_source_reader = True
        self.advance("finish_private_fix")

    def assert_confirmed_private_retention(self, submitted):
        from hashlib import sha256

        from viberr_runner.retained_candidate import (
            RetainedCandidate,
            decode_bundle,
            validate_bundle,
        )

        self.assertEqual(self.queue.finishes[-1]["outcome"], "fixed_privately")
        binding = RetainedCandidate(**submitted["binding"])
        self.assertEqual(binding.workspace_id, self.run_id)
        self.assertEqual(
            binding.head_sha, git(["rev-parse", "HEAD"], self.workspace.checkout)
        )
        bundle = decode_bundle(submitted["bundle"], submitted["bundle_digest"])
        self.assertEqual(sha256(bundle).hexdigest(), submitted["bundle_digest"])
        validate_bundle(bundle, binding)
        self.state = self.journal.load()
        self.assertNotIn(submitted["bundle"], json.dumps(self.state))
        self.assertEqual(
            self.state["native"]["retention"],
            {
                "state": "confirmed",
                "attempts": 2,
                "bundle_digest": submitted["bundle_digest"],
            },
        )
        recovered = self.engine()
        recovered.state = self.state
        self.assertEqual(recovered.retain_private_candidate(), "confirmed")

    def test_retention_restarts_after_interruption_before_upload(self):
        self.prepare_private_retention()
        uploads = []

        def upload(run_id, payload, *, checkpoint):
            self.assertEqual(run_id, self.run_id)
            self.assertTrue(checkpoint())
            self.assertEqual(self.queue.artifacts[-1]["kind"], PRIVATE_FIX)
            uploads.append(deepcopy(payload))
            if len(uploads) == 1:
                raise KeyboardInterrupt(
                    "Fixture stopped before sending the first upload."
                )
            return {"bundle_digest": payload["bundle_digest"]}

        self.queue.upload_retained_fix = upload
        with self.assertRaises(KeyboardInterrupt):
            self.engine().step(self.state)
        self.state = self.journal.load()
        self.assertEqual(self.state["native"]["retention"]["state"], "pending")
        self.assertFalse(self.queue.finishes)
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        first, second = uploads
        self.assertEqual(first, second)
        self.assert_confirmed_private_retention(second)
        self.assertEqual(len(uploads), 2)

    def test_retention_restarts_and_reads_idempotent_receipt_after_commit(self):
        self.prepare_private_retention()
        stored = []
        uploads = []

        def upload(run_id, payload, *, checkpoint):
            self.assertEqual(run_id, self.run_id)
            self.assertTrue(checkpoint())
            uploads.append(deepcopy(payload))
            if not stored:
                stored.append(deepcopy(payload))
                raise AmbiguousRequest(
                    "Fixture lost the response after storing the bundle."
                )
            self.assertEqual(payload, stored[0])
            return {"bundle_digest": payload["bundle_digest"]}

        self.queue.upload_retained_fix = upload
        self.assertEqual(self.engine().step(self.state), "continue")
        self.state = self.journal.load()
        self.assertEqual(self.state["native"]["retention"]["state"], "pending")
        self.assertNotIn(stored[0]["bundle"], json.dumps(self.state))
        self.assertFalse(self.queue.finishes)
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assert_confirmed_private_retention(stored[0])
        self.assertEqual(len(uploads), 2)
        self.assertEqual(len(stored), 1)

    def test_private_result_finishes_after_invalid_retention_receipts(self):
        self.prepare_private_retention()
        uploads = []

        def upload(run_id, payload, *, checkpoint):
            uploads.append(deepcopy(payload))
            return {"bundle_digest": "1" * 64}

        self.queue.upload_retained_fix = upload
        self.assertEqual(self.engine().step(self.state), "continue")
        self.assertEqual(self.engine().step(self.state), "continue")
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[-1]["outcome"], "fixed_privately")
        self.assertEqual(self.state["native"]["retention"]["state"], "unavailable")
        self.assertEqual(len(uploads), 3)
        self.assertTrue(all(payload == uploads[0] for payload in uploads))

    def test_withheld_private_manual_instructions_stop_paused_worker_after_restart(
        self,
    ):
        from viberr_runner.native_contract import digest as native_digest
        from viberr_runner.recovery import verify_claim_identity
        from viberr_runner.reference_docs import withheld_catalog_snapshot

        run, item = self.state["run"]["run"], self.state["run"]["item"]
        run["item_id"] = item["id"] = 41
        snapshot = run["configuration_snapshot"]
        snapshot["fix_intent"] = "private"
        snapshot["effective"].update(
            issue_credential_id=2,
            implementation_instructions="Consult https://docs.example.net/fixture-control-token.",
        )
        snapshot["credential_references"] = [{"id": 2, "secret_version": 1}]
        self.queue.private_source_reader = True
        self.advance("agent")
        self.assertEqual(self.engine().step(self.state), "running")
        (operation,) = self.executor.started
        terminal = deepcopy(self.executor.states[operation])
        NativeLifecycleTests.occupied_worker(self, operation)
        self.executor.pause = Mock()
        self.executor.resume = Mock()
        self.host.checkpoint = lambda **_: False
        self.assertEqual(self.engine().step(self.state), "wait")
        self.executor.pause.assert_called_once_with(operation)
        self.assertTrue(self.state["native"]["paused"])

        incoming = {
            **run,
            "configuration_snapshot": withheld_catalog_snapshot(snapshot),
            "documentation_catalog_withheld": native_digest(snapshot),
        }
        self.state["run"]["run"] = verify_claim_identity(
            run, incoming, saved_item=item, current_item=item
        )
        self.journal.save(self.state)
        self.state = self.journal.load()

        def stop(identity):
            self.assertEqual(identity, operation)
            self.executor.states[identity] = terminal
            self.executor.active = None
            return self.executor.status(identity)

        with patch.object(self.executor, "stop", side_effect=stop) as stop_worker:
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        stop_worker.assert_called_once_with(operation)
        self.executor.resume.assert_not_called()
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.queue.finishes[0]["result_url"], "")
        self.assertIn(
            "Frozen project instructions are unavailable",
            self.queue.finishes[0]["error_summary"],
        )
        termination = self.state["native"]["metadata"]["termination"]
        self.assertTrue(termination["acknowledged"])
        self.assertEqual(
            [
                receipt["operation_id"]
                for receipt in termination["payload"]["operations"]
            ],
            [operation],
        )

    def test_lost_private_claim_reply_and_instruction_rotation_release_without_worker(
        self,
    ):
        from viberr_runner.native_contract import digest as native_digest
        from viberr_runner.recovery import RecoveryCoordinator
        from viberr_runner.reference_docs import withheld_catalog_snapshot
        from viberr_runner.shared_dispatch import TaskSelection

        owned = self.state.pop("run")
        run, item = owned["run"], owned["item"]
        run.update(state="active", runner_id=1, item_id=41)
        item.update(
            id=41,
            status="running",
            execution_ref=f"runner:{self.run_id}",
            project={"id": 2},
        )
        frozen = run["configuration_snapshot"]
        account = {
            "backend": "codex",
            "credential_id": 1,
            "credential_version": 2,
            "model": "gpt-6.1-sol",
        }
        selection = TaskSelection(
            41,
            2,
            "native",
            7,
            run["configuration_revision"],
            "c" * 64,
            "d" * 64,
            True,
            None,
            account,
        )
        frozen.update(
            fix_intent="private",
            project_id=2,
            runner_configuration_id=7,
            revision=selection.profile_revision,
            turn="ordinary",
            credential_references=[{"id": 1, "provider": "codex", "secret_version": 2}],
        )
        frozen["effective"].update(
            implementation_credential_id=1,
            implementation_instructions="Read the retired credential guide.",
        )
        self.state.update(
            runner_id=1, controller_secret="a" * 64, remote_active_run_id=self.run_id
        )
        self.state["gates"] = {
            "attempts": {},
            "counts": {},
            "waits": {},
            "pending_claim": {
                "run_id": self.run_id,
                "interval_id": "fixture",
                "configuration_revision": selection.profile_revision,
                "accounts": [{"backend": "codex", "credential_id": 1}],
                "selection": selection.data(),
            },
        }
        self.journal.prepare(
            self.state,
            self.run_id,
            "claim",
            {"run_id": self.run_id, **selection.claim_data(), "drain": False},
        )
        masked = {
            **run,
            "configuration_snapshot": withheld_catalog_snapshot(frozen),
            "documentation_catalog_withheld": native_digest(frozen),
        }
        readback = {
            "run": masked,
            "item": {key: value for key, value in item.items() if key != "claim_token"},
        }
        reconciler = RecoveryCoordinator(
            self.queue, self.journal, GateEvaluator(self.journal)
        )
        self.state = self.journal.load()
        for changed in (
            {**masked, "runner_id": 9},
            {**masked, "documentation_catalog_withheld": "invalid"},
            {
                **masked,
                "configuration_snapshot": {
                    **masked["configuration_snapshot"],
                    "runner_configuration_id": 8,
                },
            },
        ):
            with (
                self.subTest(changed=changed),
                self.assertRaises(ReconciliationRequired),
            ):
                reconciler.accept_claim(self.state, {**readback, "run": changed})
        self.assertNotIn("run", self.state)
        changed_marker = {**masked, "documentation_catalog_withheld": "0" * 64}
        with (
            patch.object(
                self.queue,
                "request",
                return_value={"run": changed_marker, "item": item},
            ),
            self.assertRaises(ReconciliationRequired),
        ):
            reconciler.accept_claim(self.state, readback)
        self.assertNotIn("run", self.state)
        self.assertEqual(self.state["gates"]["counts"], {})

        send = self.queue.request

        def request(method, path, payload=None):
            if path.endswith(f"/{self.run_id}/claim/"):
                self.assertEqual(method, "POST")
                return {"run": masked, "item": item}
            return send(method, path, payload)

        with (
            patch.object(self.queue, "request", side_effect=request) as recover_claim,
            patch.object(self.queue, "reconcile", create=True, return_value=readback),
            patch.object(
                self.executor,
                "capabilities",
                side_effect=AssertionError("Contacted worker"),
            ),
            patch.object(
                self.executor, "prepare", side_effect=AssertionError("Prepared worker")
            ),
        ):
            reconciler.reconcile(self.state)
            self.assertIsNone(self.state["operation"])
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(
            sum(
                call.args[1].endswith("/claim/")
                for call in recover_claim.call_args_list
            ),
            1,
        )
        self.assertEqual(self.executor.started, [])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.queue.finishes[0]["result_url"], "")
        self.assertEqual(self.state["gates"]["counts"], {"fixture": 1})
        finished = {**readback, "run": {**masked, "state": "completed"}}
        with patch.object(self.queue, "reconcile", create=True, return_value=finished):
            reconciler.reconcile(self.state)
        self.assertIsNone(self.state["gates"]["owned_run_id"])
        self.assertIsNone(self.state["remote_active_run_id"])

    def test_private_agent_acknowledgement_racing_rotation_stays_fenced(self):
        from viberr_runner.native_contract import digest as native_digest
        from viberr_runner.reference_docs import withheld_catalog_snapshot

        run, item = self.state["run"]["run"], self.state["run"]["item"]
        run.update(state="active", item_id=41)
        item["id"] = 41
        snapshot = run["configuration_snapshot"]
        snapshot["fix_intent"] = "private"
        snapshot["effective"].update(
            issue_credential_id=2,
            implementation_instructions="Read the exited state guide.",
        )
        snapshot["credential_references"] = [{"id": 2, "secret_version": 1}]
        self.queue.private_source_reader = True
        self.advance("agent")
        self.assertEqual(self.engine().step(self.state), "running")
        (operation,) = self.executor.started
        visible = withheld_catalog_snapshot(snapshot)
        remote = {
            "run": {
                **run,
                "configuration_snapshot": visible,
                "documentation_catalog_withheld": native_digest(snapshot),
            },
            "item": item,
        }
        send = self.queue.request

        def acknowledge_during_rotation(method, path, payload=None):
            response = send(method, path, payload)
            if (payload or {}).get("kind") == "native_agent":
                evidence = response["evidence"]
                return {
                    "evidence": {
                        **evidence,
                        "data": None,
                        "withheld_digest": native_digest(evidence["data"]),
                    }
                }
            return response

        with (
            patch.object(
                self.queue, "request", side_effect=acknowledge_during_rotation
            ),
            patch.object(
                self.queue, "reconcile", create=True, return_value=remote
            ) as refresh,
            self.assertRaisesRegex(
                ReconciliationRequired, "Frozen project instructions became unavailable"
            ),
        ):
            self.engine().step(self.state)
        refresh.assert_called_once_with(self.run_id)
        self.state = self.journal.load()
        self.assertEqual(self.state["run"]["run"]["configuration_snapshot"], visible)
        self.assertTrue(
            self.state["native"]["metadata"][f"agent-result:{operation}"][
                "acknowledged"
            ]
        )
        self.assertNotIn("candidate", self.state["native"])
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.executor.started, [operation])
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")

    def test_missing_checks_in_saved_session_block_delivery(self):
        self.advance("validation")
        self.engine().step(self.state)
        self.state["native"]["validation"]["session"]["operations"] = []
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(self.queue.finishes[0]["outcome"], "failed")
        self.assertEqual(self.check_artifacts(), [])

    def test_profile_substitution_in_saved_session_blocks_delivery(self):
        self.advance("validation")
        self.engine().step(self.state)
        self.state["native"]["validation"]["session"][
            "profile_digest"
        ] = self.profile.digest
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertIn("frozen recipe", self.queue.finishes[0]["error_summary"])
        self.assertEqual(self.check_artifacts(), [])

    def test_stale_receipt_fences_the_original_claim(self):
        self.advance("validation")
        self.engine().step(self.state)
        operation = self.executor.started[-1]
        receipt = self.executor.termination_receipt

        def stale(identity):
            observed = receipt(identity)
            if identity == operation:
                observed["manifest_digest"] = "f" * 64
            return observed

        with patch.object(self.executor, "termination_receipt", side_effect=stale):
            with self.assertRaisesRegex(
                ReconciliationRequired, "presence receipt differs"
            ):
                self.engine().step(self.state)
        self.assertEqual(self.check_artifacts(), [])
        self.assertEqual(self.queue.finishes, [])
