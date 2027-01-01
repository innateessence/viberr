from collections import Counter
from copy import deepcopy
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
                claim_posts=Counter(),
                delivery_finish_posts=Counter(),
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

    def test_lost_delivery_finish_is_counted_and_cannot_be_reposted(self):
        faults = rehearsal_runner.Interruptions()
        finish_posts = Counter()
        identity = "77cc902c-6a3a-4ac3-9d5f-25c8166400fa"
        path = f"/api/v1/runner/runs/{identity}/finish/"
        payload = {"outcome": "delivered"}

        with patch.object(
            rehearsal_runner.Client, "request", return_value={}
        ) as request:
            for exception in (rehearsal_runner.AmbiguousRequest, RuntimeError):
                queue = rehearsal_runner.QueueClient(faults, Counter(), finish_posts)
                with self.assertRaises(exception):
                    queue.request("POST", path, payload)

        request.assert_called_once_with("POST", path, payload)
        self.assertEqual(finish_posts, {identity: 2})
        self.assertEqual(faults.last, {"event": "finish", "operation": identity})


class RehearsalReviewerTests(TestCase):
    def test_every_reviewer_must_prove_the_actual_candidate_and_controlled_receipts(
        self,
    ):
        run = {"id": "review-run", "number": 2, "factory_proof": {}}
        candidate = {
            "base_sha": "base",
            "commit_sha": "candidate",
            "tree_sha": "tree",
            "source_sha256": "source",
        }
        authority = {"context_id": "context", "specification_id": "specification"}
        run["factory_proof"]["build"] = authority
        calls = []
        for role in (
            "reviewer-code",
            "reviewer-security",
            "reviewer-ui",
            "reviewer-ux",
        ):
            operation = f"{role}-operation"
            receipt = {
                "operation_id": operation,
                "run_id": run["id"],
                "receipt_digest": f"{role}-receipt",
                "source_digest": candidate["source_sha256"],
                "export_digest": candidate["source_sha256"],
            }
            calls.append({**receipt, "issue": run["number"], "role": role})
            run["factory_proof"][role] = {
                **authority,
                "run_id": run["id"],
                "verdict": "pass",
                "base_sha": candidate["base_sha"],
                "head_sha": candidate["commit_sha"],
                "tree_sha": candidate["tree_sha"],
                "source_digest": candidate["source_sha256"],
                "execution_operation_id": operation,
                "receipts": [receipt],
            }
        rehearsal_runner.verify_reviewers(run, candidate, calls)

        missing = deepcopy(run)
        del missing["factory_proof"]["reviewer-ui"]
        with self.assertRaisesRegex(RuntimeError, "reviewer-ui approval"):
            rehearsal_runner.verify_reviewers(missing, candidate, calls)

        for field in ("base_sha", "head_sha", "tree_sha", "source_digest"):
            with self.subTest(binding=field):
                changed = deepcopy(run)
                changed["factory_proof"]["reviewer-ux"][field] = "different candidate"
                with self.assertRaisesRegex(RuntimeError, "reviewer-ux approval"):
                    rehearsal_runner.verify_reviewers(changed, candidate, calls)

        for field in ("run_id", "operation_id", "receipt_digest", "export_digest"):
            with self.subTest(receipt=field):
                changed = deepcopy(run)
                review = changed["factory_proof"]["reviewer-ux"]
                review["receipts"][0][field] = "different evidence"
                with self.assertRaisesRegex(
                    RuntimeError, "controlled reviewer-ux receipt"
                ):
                    rehearsal_runner.verify_reviewers(changed, candidate, calls)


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
