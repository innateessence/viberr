from datetime import datetime, timedelta, timezone
import subprocess
import threading
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from viberr_runner.journal import Journal
from viberr_runner.native_resources import NativeResources, suspend_owned

from .client import ExecutorRejected, ExecutorUnavailable
from .compact_worker import CompactHandler, CompactWorkerRuntime
from .contracts import Rejected
from .runtime import durable
from . import test_compact_protocol as protocol_tests


class SlotStartupTests(unittest.TestCase):
    endpoint = protocol_tests.CompactWriteProtocolTests.endpoint

    def setUp(self):
        # The shared fixture registers runtime.close, which may join an active phase.
        self.enterContext(patch("viberr_executor.slots.terminate_children"))
        self.enterContext(patch.object(CompactWorkerRuntime, "reset"))
        protocol_tests.CompactWriteProtocolTests.setUp(self)

    def prepare_operation(self):
        runtime = self.compact
        operation = self.manifest["operation_id"]
        original = runtime.prepare(self.manifest)
        durable(
            runtime.path(operation) / "backend-secret", b"metadata-only test credential"
        )
        return operation, original

    def hold_preparation(self, entered):
        def prepare(operation, profile, record):
            entered.set()
            if not self.compact.cancel.wait(5):
                raise RuntimeError("Test preparation was not canceled.")
            raise Rejected("Preparation canceled before candidate launch.")

        return prepare

    def test_http_controls_remain_responsive_and_wrong_stop_preserves_owner(self):
        runtime = self.compact
        operation, original = self.prepare_operation()
        other = str(uuid4())
        runtime.prepare({**self.manifest, "operation_id": other})
        entered = threading.Event()
        with (
            patch.object(runtime, "capabilities", return_value={"qualified": True}),
            patch.object(
                runtime, "prepare_phase", side_effect=self.hold_preparation(entered)
            ) as prepare,
            patch("viberr_executor.slots.subprocess.Popen") as process,
            self.endpoint(runtime, CompactHandler) as client,
        ):
            client.timeout = 1
            started = client.start(operation)
            self.assertEqual(
                started["execution_identity"], original["execution_identity"]
            )
            self.assertTrue(entered.wait(1))
            self.assertEqual(client.status(operation)["operation_id"], operation)
            self.assertEqual(client.start(operation), started)
            with self.assertRaises(ExecutorRejected):
                client.start(other)
            stopped_other = client.stop(other)
            self.assertEqual(stopped_other["operation_id"], other)
            self.assertTrue(stopped_other["result"]["canceled"])
            self.assertFalse(runtime.cancel.is_set())
            self.assertEqual(runtime.active, operation)
            with self.assertRaises(ExecutorRejected):
                client.start(str(uuid4()))
            stopped = client.stop(operation)
            self.assertEqual(stopped["state"], "exited")
            self.assertTrue(stopped["result"]["canceled"])
            self.assertTrue(stopped["descendants_terminated"])
            self.assertEqual(
                stopped["execution_identity"], original["execution_identity"]
            )
            self.assertEqual(client.start(operation), stopped)
            prepare.assert_called_once()
            process.assert_not_called()
        self.assertEqual(runtime.active, "")
        self.assertFalse(runtime.fenced)
        self.assertIs(runtime.record(operation)["task_launch_intent"], False)

    def test_preparation_deadline_seals_original_operation_without_launch(self):
        runtime = self.compact
        self.manifest["deadline"] = (
            datetime.now(timezone.utc) + timedelta(seconds=0.3)
        ).isoformat()
        operation, original = self.prepare_operation()

        def prepare(selected, profile, record):
            while True:
                runtime.check_preparation(record)
                time.sleep(0.01)

        with (
            patch.object(runtime, "capabilities", return_value={"qualified": True}),
            patch.object(runtime, "prepare_phase", side_effect=prepare),
            patch("viberr_executor.slots.subprocess.Popen") as process,
        ):
            runtime.start(operation)
            runtime.thread.join(timeout=2)
            process.assert_not_called()
        result = runtime.status(operation)
        self.assertEqual(result["state"], "exited")
        self.assertTrue(result["result"]["timed_out"])
        self.assertFalse(result["result"]["canceled"])
        self.assertEqual(result["execution_identity"], original["execution_identity"])
        self.assertFalse(runtime.fenced)

    def test_lost_start_response_reuses_the_original_preparation(self):
        runtime = self.compact
        operation, original = self.prepare_operation()
        entered = threading.Event()
        with (
            patch.object(runtime, "capabilities", return_value={"qualified": True}),
            patch.object(
                runtime, "prepare_phase", side_effect=self.hold_preparation(entered)
            ) as prepare,
            self.endpoint(runtime, CompactHandler) as client,
        ):
            request = client.request

            def lose_response(path, data=None):
                request(path, data)
                raise ExecutorUnavailable("Response lost after accepted start.")

            with patch.object(client, "request", side_effect=lose_response):
                with self.assertRaises(ExecutorUnavailable):
                    client.start(operation)
            self.assertTrue(entered.wait(1))
            self.assertEqual(
                client.start(operation)["execution_identity"],
                original["execution_identity"],
            )
            self.assertTrue(client.stop(operation)["descendants_terminated"])
            prepare.assert_called_once()

    def test_lost_launch_response_holds_same_operation_across_controller_restart(self):
        runtime = self.compact
        operation, original = self.prepare_operation()
        run_id = self.manifest["run_id"]
        other = str(uuid4())
        runtime.prepare({**self.manifest, "operation_id": other})
        controller_directory = self.root / "controller"
        runtime.work = self.root / "work"
        runtime.work.mkdir()
        (runtime.work / "candidate.txt").write_bytes(b"source")
        runtime.connections = Mock()
        runtime.connections.network.return_value = []
        runtime.connections.protected_material.return_value = b""
        entered, release = threading.Event(), threading.Event()
        waiting, network_ready = threading.Event(), threading.Event()
        release_to_launch = threading.Event()
        wait_for_launch = runtime.wait_for_launch
        popen = subprocess.Popen

        def prepare(_operation, profile, record):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Fixture did not release trusted preparation.")
            runtime.network(profile)
            network_ready.set()
            if not release_to_launch.wait(5):
                raise RuntimeError("Fixture did not release the launch checkpoint.")
            runtime.save_preparation(record)
            return {}, b""

        def observe_wait(record, deadline):
            if runtime.record(operation)["paused"]:
                waiting.set()
            return wait_for_launch(record, deadline)

        def launch_fixture(_command, **options):
            options["cwd"] = self.root
            process = popen(
                ["/usr/bin/printf", "fixture model-free execution\n"], **options
            )
            assert process.stdout is not None
            self.addCleanup(process.stdout.close)
            return process

        with (
            patch("viberr_executor.compact_worker.configure"),
            patch.object(
                runtime,
                "capabilities",
                return_value={"qualified": True, **runtime.execution_identity()},
            ),
            patch.object(runtime, "prepare_phase", side_effect=prepare),
            patch.object(runtime, "wait_for_launch", side_effect=observe_wait),
            patch(
                "viberr_executor.slots.subprocess.Popen", side_effect=launch_fixture
            ) as launch,
            self.endpoint(runtime, CompactHandler) as client,
        ):
            request = client.request

            def lose_response(path, data=None):
                request(path, data)
                raise ExecutorUnavailable("Fixture lost the accepted start response.")

            with Journal(controller_directory) as journal:
                resources = NativeResources(journal.directory)
                resources.bind(run_id, client)
                resources.operation(run_id, self.manifest, kind="agent")
                resources.dispatch(run_id, operation)
                state = journal.load()
                state["native"] = {"run_id": run_id, "phase": "agent"}
                with patch.object(client, "request", side_effect=lose_response):
                    with self.assertRaises(ExecutorUnavailable):
                        client.start(operation)
                self.assertTrue(entered.wait(1))
                suspend_owned(journal, state, ownership_lost=False, executor=client)
                self.assertTrue(client.status(operation)["paused"])

            release.set()
            self.assertTrue(waiting.wait(1))
            runtime.connections.network.assert_not_called()
            launch.assert_not_called()
            with Journal(controller_directory) as journal:
                resources = NativeResources(journal.directory)
                self.assertTrue(journal.load()["native"]["paused"])
                resources.verify_dispatched(run_id, client)
                with self.assertRaises(ExecutorRejected):
                    client.start(other)
                with self.assertRaises(ExecutorRejected):
                    client.resume(other)
                self.assertIsNone(
                    resources.controls(
                        run_id, client, pause=False, before_resume=lambda: False
                    )
                )
                self.assertTrue(client.status(operation)["paused"])
                resumed = resources.controls(
                    run_id, client, pause=False, before_resume=lambda: True
                )
                self.assertFalse(resumed[0]["paused"])
                self.assertTrue(network_ready.wait(1))
                runtime.connections.network.assert_called_once()

                resources.controls(run_id, client, pause=True)
                runtime.connections.suspend.assert_called_once_with(operation)
                waiting.clear()
                release_to_launch.set()
                self.assertTrue(waiting.wait(1))
                launch.assert_not_called()
                resources.controls(
                    run_id, client, pause=False, before_resume=lambda: True
                )
                runtime.connections.resume.assert_called_once_with(operation)
                runtime.thread.join(timeout=3)
                launch.assert_called_once()
                result = client.status(operation)
                self.assertEqual(
                    result["execution_identity"], original["execution_identity"]
                )
                self.assertEqual(result["result"]["run_id"], run_id)
                self.assertTrue(result["descendants_terminated"])
                self.assertEqual(result["result"]["exit_code"], 0)
                self.assertEqual(client.start(operation), result)
                self.assertEqual(client.pause(operation), result)
                self.assertEqual(client.resume(operation), result)

    def test_pause_held_launch_expires_without_starting_candidate(self):
        runtime = self.compact
        self.manifest["deadline"] = (
            datetime.now(timezone.utc) + timedelta(seconds=1.5)
        ).isoformat()
        operation, _ = self.prepare_operation()
        entered, release = threading.Event(), threading.Event()

        def prepare(*_args):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("Fixture did not reach startup pause.")
            return {}, b""

        with (
            patch.object(runtime, "capabilities", return_value={"qualified": True}),
            patch.object(runtime, "prepare_phase", side_effect=prepare),
            patch("viberr_executor.slots.subprocess.Popen") as launch,
        ):
            runtime.start(operation)
            self.assertTrue(entered.wait(1))
            self.assertTrue(runtime.pause(operation)["paused"])
            release.set()
            runtime.thread.join(timeout=3)
            launch.assert_not_called()
        result = runtime.status(operation)
        self.assertTrue(result["descendants_terminated"])
        self.assertTrue(result["result"]["timed_out"])
        self.assertFalse(result["result"]["canceled"])
        self.assertFalse(runtime.active)
        self.assertFalse(runtime.fenced)

    def test_changed_prepared_boundary_cannot_claim_preparation(self):
        runtime = self.compact
        operation, _ = self.prepare_operation()
        record = runtime.record(operation)
        record["execution_identity"]["binding_digest"] = "f" * 64
        runtime.save(record)
        with (
            patch.object(runtime, "capabilities", return_value={"qualified": True}),
            patch.object(runtime, "prepare_phase") as prepare,
        ):
            with self.assertRaises(Rejected):
                runtime.start(operation)
        prepare.assert_not_called()
        self.assertEqual(runtime.record(operation)["state"], "prepared")
        self.assertEqual(runtime.active, "")

    def test_preparation_failure_is_terminal_and_retry_does_not_launch_again(self):
        runtime = self.compact
        operation, original = self.prepare_operation()
        with (
            patch.object(runtime, "capabilities", return_value={"qualified": True}),
            patch.object(
                runtime, "prepare_phase", side_effect=RuntimeError("failed startup")
            ) as prepare,
        ):
            runtime.start(operation)
            runtime.thread.join(timeout=2)
            terminal = runtime.status(operation)
            self.assertEqual(runtime.start(operation), terminal)
            prepare.assert_called_once()
        self.assertEqual(terminal["state"], "exited")
        self.assertTrue(terminal["result"]["export_error"])
        self.assertEqual(terminal["execution_identity"], original["execution_identity"])

    def test_thread_start_failure_fences_without_preparation_or_relaunch(self):
        runtime = self.compact
        operation, _ = self.prepare_operation()
        with (
            patch.object(runtime, "capabilities", return_value={"qualified": True}),
            patch("threading.Thread.start", side_effect=RuntimeError("PID limit")),
        ):
            with self.assertRaises(Rejected):
                runtime.start(operation)
        self.assertEqual(runtime.status(operation)["state"], "unknown")
        self.assertTrue(runtime.fenced)
        self.assertIsNone(runtime.thread)

    def test_database_preparation_observes_cancel_and_operation_deadline(self):
        runtime = self.compact
        runtime.database = Mock()
        future = time.time() + 10
        runtime.prepare_database(str(uuid4()), future)
        cancel = runtime.database.prepare.call_args.kwargs["cancel"]
        self.assertFalse(cancel.is_set())
        runtime.cancel.set()
        self.assertTrue(cancel.is_set())
        runtime.cancel.clear()
        runtime.prepare_database(str(uuid4()), time.time() - 1)
        self.assertTrue(runtime.database.prepare.call_args.kwargs["cancel"].is_set())
