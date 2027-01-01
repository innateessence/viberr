from functools import partial
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from viberr_runner.maintenance import MINIMUM_FREE_BYTES
from viberr_runner.worker_health import PROJECT_SETUP_RECIPE

from .trial_builds import rehearsal_runner


class RehearsalClaimTests(TestCase):
    def test_rehearsal_reports_current_worker_recipe_before_shared_selection(self):
        recipe = "a" * 64
        disk_usage = Mock(return_value=SimpleNamespace(free=MINIMUM_FREE_BYTES))
        queue = Mock()
        queue.identity.return_value = {"schema_version": 1, "runner": {"id": 1}}
        queue.configuration.return_value = {
            "schema_version": 5,
            "revision": "b" * 64,
            "global": {},
            "profiles": [],
        }
        queue.active.return_value = {"run": None}
        queue.request.side_effect = [
            {},
            {"schema_version": 1, "workspaces": [], "logs": []},
            {"received": True},
        ]

        def select(*_args):
            method, path, report = queue.request.call_args.args
            self.assertEqual((method, path), ("POST", "/api/v1/runner/health/"))
            self.assertEqual(report["worker_qualification"], "qualified")
            self.assertEqual(report[PROJECT_SETUP_RECIPE], recipe)
            self.assertGreater(report["worker_qualification_checked_at"], 0)
            self.assertEqual(report["free_bytes"], MINIMUM_FREE_BYTES)
            self.assertEqual(report["blocking_reason"], "")
            return "empty"

        with TemporaryDirectory() as temporary:
            rehearsal = SimpleNamespace(
                journal_directory=Path(temporary) / "controller",
                generation=0,
                claims={},
                faults=rehearsal_runner.Interruptions(),
                usage=None,
                stage=(None, None, ""),
                create_lifecycle=Mock(),
                worker_health=rehearsal_runner.WorkerHealth(),
            )
            with (
                patch.dict(
                    os.environ, {"VIBERR_EXECUTOR_URL": rehearsal_runner.WORKER}
                ),
                patch.object(rehearsal_runner, "QueueClient", return_value=queue),
                patch.object(
                    rehearsal_runner,
                    "Maintenance",
                    partial(rehearsal_runner.Maintenance, disk_usage=disk_usage),
                ),
                patch.object(
                    rehearsal.worker_health,
                    "qualification",
                    return_value=("qualified", {PROJECT_SETUP_RECIPE: recipe}),
                ),
                patch.object(
                    rehearsal_runner.Controller,
                    "select_shared_task",
                    side_effect=select,
                ),
            ):
                self.assertEqual(rehearsal_runner.Rehearsal.cycle(rehearsal), "empty")
            disk_usage.assert_called_once_with(rehearsal.journal_directory)


class RehearsalWatchdogTests(TestCase):
    def setUp(self):
        self.rehearsal = rehearsal_runner.Rehearsal.__new__(rehearsal_runner.Rehearsal)
        self.rehearsal.stage = ("delivery", "delivered-ready", "sensitive readiness")
        self.rehearsal.claims = {}
        self.rehearsal.provider = SimpleNamespace(started={})
        self.rehearsal.interruptions = []
        self.rehearsal.completed = []
        self.capabilities = Mock(return_value={"active_operation_id": None})
        self.rehearsal.worker = SimpleNamespace(capabilities=self.capabilities)
        self.elapsed = 0
        self.cycles = 0

    def drive(self, cycles, *, seconds=1200):
        steps = iter(cycles)

        def cycle():
            duration, native, result = next(steps)
            self.cycles += 1
            self.elapsed += duration
            self.rehearsal.publication = rehearsal_runner.publication_progress(native)
            if result == "completed":
                self.rehearsal.completed.append({"issue": 2})
            return result

        with (
            patch.object(self.rehearsal, "cycle", side_effect=cycle),
            patch.object(rehearsal_runner, "monotonic", lambda: self.elapsed),
        ):
            self.rehearsal.until(
                lambda: bool(self.rehearsal.completed),
                "dependent publication",
                seconds=seconds,
            )

    def test_slow_publication_advances_without_worker_activity(self):
        pushed = {
            "push_dispatched": True,
            "pushed_sha": "commit",
            "checkpoint": "pushed",
        }
        created = {**pushed, "create_dispatched": True, "pull_request": {"number": 19}}
        verified = {**created, "checkpoint": "pr_verified"}
        evidence = {"verified-delivery": {"acknowledged": True}}
        stopping = {**evidence, "termination": {"acknowledged": False}}
        terminated = {**evidence, "termination": {"acknowledged": True}}
        reporting = {**verified, "checkpoint": "reporting_pending"}
        report = {"delivery": reporting, "metadata": terminated}
        self.drive(
            [
                (0, {}, "continue"),
                (31, {}, "continue"),
                (31, {"delivery": {"push_dispatched": True}}, "continue"),
                (31, {"delivery": pushed}, "continue"),
                (31, {"delivery": {**pushed, "create_dispatched": True}}, "continue"),
                (31, {"delivery": created}, "continue"),
                (31, {"delivery": verified, "metadata": evidence}, "continue"),
                (31, {"delivery": verified, "metadata": stopping}, "continue"),
                (31, {"delivery": verified, "metadata": terminated}, "continue"),
                (31, report, "reporting_pending"),
                (31, {}, "completed"),
            ]
        )
        self.capabilities.assert_not_called()

    def test_idle_stall_requires_follow_up_cycle_and_omits_sensitive_fields(self):
        delivery = {"checkpoint": "pushed", "pushed_sha": "private revision"}
        steps = [
            {"delivery": delivery, "status_sequence": sequence} for sequence in range(3)
        ]
        with self.assertRaisesRegex(
            RuntimeError, "No controller progress.*idle worker"
        ) as error:
            self.drive(
                [
                    (seconds, native, "continue")
                    for seconds, native in zip((0, 30, 0), steps, strict=True)
                ]
            )
        self.assertEqual(self.cycles, 3)
        self.capabilities.assert_called_once_with()
        self.assertIn('"checkpoint": "pushed"', str(error.exception))
        self.assertNotIn("private revision", str(error.exception))
        self.assertNotIn("sensitive readiness", str(error.exception))

    def test_busy_worker_cannot_extend_absolute_deadline(self):
        self.capabilities.return_value = {"active_operation_id": "operation"}
        with self.assertRaisesRegex(
            TimeoutError, "exceeded its deadline during dependent publication"
        ):
            self.drive(
                [
                    (0, {}, "continue"),
                    (30, {}, "continue"),
                    (1, {}, "continue"),
                    (30, {}, "completed"),
                ],
                seconds=60,
            )
        self.capabilities.assert_called_once_with()
