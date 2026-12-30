import fcntl
from importlib.util import find_spec
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from .client import InvalidResponse
from .journal import Journal
from .maintenance import Maintenance, MINIMUM_FREE_BYTES

HAS_EXECUTOR = find_spec("viberr_executor") is not None


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.directory = self.root / "state"
        self.directory.mkdir(mode=0o700)
        self.journal = Journal(self.directory)
        self.journal.__enter__()
        self.addCleanup(self.journal.__exit__)
        self.state = self.journal.load()
        self.run_id = str(uuid4())
        self.workspaces = self.directory / "workspaces"
        self.workspaces.mkdir(mode=0o700)
        self.client = Mock()
        self.client.request.return_value = {
            "schema_version": 1,
            "workspaces": [self.run_id],
            "logs": [],
        }
        self.maintenance = Maintenance(
            self.client,
            self.journal,
            self.workspaces,
            disk_usage=lambda path: SimpleNamespace(free=MINIMUM_FREE_BYTES + 1),
        )

    def workspace(self):
        directory = self.workspaces / self.run_id
        directory.mkdir(mode=0o700)
        (directory / "changes.txt").write_text("recoverable")
        return directory

    def project_baseline(self, run_id):
        path = self.directory / "project-baselines" / run_id
        path.mkdir(mode=0o700, parents=True)
        path.parent.chmod(0o700)
        (path / "private.json").write_text("protected")
        return path

    def test_baseline_waits_for_document_receipt_even_after_workspace_removal(self):
        baseline = self.project_baseline(self.run_id)
        workspace = self.workspace()
        self.client.request.return_value["project_baseline_receipts"] = {}
        self.maintenance(self.state, {})
        self.assertFalse(workspace.exists())
        self.assertTrue(baseline.exists())
        self.client.request.return_value["project_baseline_receipts"] = {
            self.run_id: "f" * 64
        }
        self.maintenance(self.state, {})
        self.assertFalse(baseline.exists())
        self.client.request.assert_any_call(
            "POST",
            "/api/v1/runner/retention/",
            {"project_baseline_run_ids": [self.run_id]},
        )

    def test_baseline_preserves_the_original_owner_of_an_active_nested_followup(self):
        baseline = self.project_baseline(self.run_id)
        self.state["run"] = {
            "run": {
                "id": str(uuid4()),
                "configuration_snapshot": {
                    "followup": {"run_id": str(uuid4())},
                    "project_setup_baseline_run_id": self.run_id,
                },
            }
        }
        self.maintenance(self.state, {})
        self.assertTrue(baseline.exists())
        self.client.request.assert_any_call("POST", "/api/v1/runner/retention/", {})

    def test_bad_baseline_receipts_preserve_every_record(self):
        baseline = self.project_baseline(self.run_id)
        for receipts in [
            None,
            {self.run_id: "bad"},
            {self.run_id: "f" * 64, str(uuid4()): "f" * 64},
        ]:
            with self.subTest(receipts=receipts):
                self.client.request.return_value["project_baseline_receipts"] = receipts
                with self.assertRaises(InvalidResponse):
                    self.maintenance(self.state, {})
                self.assertTrue(baseline.exists())

    def test_baseline_cleanup_rejects_a_run_directory_replaced_by_a_symlink(self):
        baseline = self.project_baseline(self.run_id)
        outside = self.root / "outside"

        def redirected(_method, _path, _body):
            baseline.rename(outside)
            baseline.symlink_to(outside)
            return {
                "schema_version": 1,
                "workspaces": [],
                "project_baseline_receipts": {self.run_id: "f" * 64},
            }

        self.client.request.side_effect = redirected
        with self.assertRaisesRegex(InvalidResponse, "private run directory"):
            self.maintenance(self.state, {})
        self.assertEqual((outside / "private.json").read_text(), "protected")

    def test_baseline_candidates_advance_past_preserved_records(self):
        other = str(uuid4())
        self.project_baseline(self.run_id)
        self.project_baseline(other)
        with patch("viberr_runner.maintenance.PROJECT_BASELINE_BATCH", 1):
            first = self.maintenance.project_baseline_candidates(set())
            second = self.maintenance.project_baseline_candidates(set())
            self.assertEqual(set(first + second), {self.run_id, other})
            self.assertEqual(self.maintenance.project_baseline_candidates(set()), [])

    def test_worker_health_is_included_in_idle_and_blocked_reports(self):
        worker = {
            "worker_qualification": "qualified",
            "worker_qualification_checked_at": 1800000000,
        }
        self.maintenance.worker_health = lambda: worker
        self.maintenance(self.state, {})
        self.assertEqual(
            self.client.request.call_args.args[:2], ("POST", "/api/v1/runner/health/")
        )
        self.assertEqual(
            self.client.request.call_args.args[2]["worker_qualification"], "qualified"
        )
        self.assertNotIn("worker_qualification", self.state["maintenance"])
        self.maintenance.blocked(self.state, "Reconcile the prior operation.")
        self.assertEqual(
            self.client.request.call_args.args[2]["worker_qualification_checked_at"],
            1800000000,
        )

    def test_eligible_workspace_is_removed_and_acknowledged(self):
        directory = self.workspace()
        self.assertTrue(self.maintenance(self.state, {}))
        self.assertFalse(directory.exists())
        self.assertEqual(self.state["maintenance"]["removed"], 1)

    def test_remote_active_workspace_is_never_removed(self):
        directory = self.workspace()
        self.state["remote_active_run_id"] = self.run_id
        self.maintenance(self.state, {})
        self.assertTrue(directory.exists())

    def test_pending_operation_workspace_is_never_removed(self):
        directory = self.workspace()
        self.state["operation"] = {"run_id": self.run_id}
        self.maintenance(self.state, {})
        self.assertTrue(directory.exists())

    def test_locked_workspace_is_preserved(self):
        directory = self.workspace()
        with (directory / "workspace.lock").open("w") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.maintenance(self.state, {})
        self.assertTrue(directory.exists())
        self.assertEqual(self.state["maintenance"]["busy"], 1)

    def test_missing_volume_workspace_becomes_history_tombstone(self):
        self.maintenance(self.state, {})
        self.assertEqual(self.state["maintenance"]["missing"], 1)

    def test_symbolic_link_cannot_redirect_retention(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.workspaces / self.run_id).symlink_to(outside)
        with self.assertRaises(InvalidResponse):
            self.maintenance(self.state, {})
        self.assertTrue(outside.exists())

    def test_invalid_server_path_is_rejected(self):
        self.client.request.return_value["workspaces"] = ["../outside"]
        with self.assertRaises(ValueError):
            self.maintenance(self.state, {})

    def test_disk_pressure_blocks_new_claims_without_deleting_protected_work(self):
        directory = self.workspace()
        self.state["remote_active_run_id"] = self.run_id
        self.maintenance.disk_usage = lambda path: SimpleNamespace(free=1)
        self.assertFalse(self.maintenance(self.state, {}))
        self.assertTrue(directory.exists())
        self.assertIn("Disk pressure", self.state["maintenance"]["blocking_reason"])

    def test_retention_never_reaches_unlisted_workspace(self):
        directory = self.workspace()
        self.client.request.return_value["workspaces"] = []
        self.maintenance(self.state, {})
        self.assertTrue(directory.exists())

    def test_acknowledgement_compacts_bulk_state_after_durable_confirmation(self):
        other = str(uuid4())
        for key in ("budgets",):
            self.state[key] = {
                self.run_id: {"large": "x" * 1000000},
                other: {"active": True},
            }
        self.state["gates"] = {
            "attempts": {self.run_id: "current", other: "current"},
            "counts": {"current": 2, "old": 9},
            "interval_ends": {
                "current": "2999-01-01T00:00:00+00:00",
                "old": "2000-01-01T00:00:00+00:00",
            },
            "pending_claim": {"run_id": other, "interval_id": "current"},
        }
        self.maintenance.acknowledge(self.state, self.run_id, str(uuid4()), "f" * 64)
        recovered = self.journal.load()
        self.assertNotIn(self.run_id, recovered["budgets"])
        self.assertTrue(recovered["budgets"][other]["active"])
        self.assertEqual(recovered["gates"]["counts"], {"current": 2})
        self.assertEqual(recovered["gates"]["pending_claim"]["run_id"], other)
        self.assertLess(self.journal.path.stat().st_size, 10000)

    def test_failed_acknowledgement_preserves_bulk_recovery_state(self):
        self.state["budgets"] = {self.run_id: {"pending_model": "preserve"}}
        self.client.request.side_effect = InvalidResponse("Lost acknowledgement")
        with self.assertRaises(InvalidResponse):
            self.maintenance.acknowledge(
                self.state, self.run_id, str(uuid4()), "f" * 64
            )
        self.assertEqual(
            self.state["budgets"][self.run_id]["pending_model"], "preserve"
        )

    @unittest.skipUnless(HAS_EXECUTOR, "Requires the executor SDK.")
    def test_maintenance_retires_only_confirmed_unprotected_runs_and_reports_progress(
        self,
    ):
        from .connection_retention import CAPACITY_REASON

        self.state["remote_active_run_id"] = self.run_id
        acknowledged_id = str(uuid4())
        cursor = str(uuid4())
        receipt = {acknowledged_id: "f" * 64}
        mediation = self.maintenance.mediation = Mock()
        mediation.request.side_effect = [
            {"run_ids": [self.run_id, acknowledged_id], "next_cursor": cursor},
            {
                "connection_records": 1000,
                "connection_finished": 999,
                "connection_unresolved": 1,
                "connection_removed": 2,
                "connection_blocked": 2,
                "connection_limit": 1000,
                "connection_checked_at": 1234,
                "connection_blocking_reason": CAPACITY_REASON,
                "connection_recovery_reason": "Confirm termination for the original operation.",
            },
        ]
        self.client.request.side_effect = [
            {"receipts": receipt},
            {"schema_version": 1, "workspaces": [], "logs": []},
            {},
        ]

        self.assertTrue(self.maintenance(self.state, {}))
        self.client.request.assert_any_call(
            "POST",
            "/api/v1/runner/retention/connections/",
            {"run_ids": [acknowledged_id]},
        )
        mediation.request.assert_called_with(
            "/v4/connections/retention/compact", {"after": "", "receipts": receipt}
        )
        persisted = self.journal.load()
        self.assertEqual(persisted["connection_retention_cursor"], cursor)
        counters = persisted["maintenance"]
        self.assertEqual(counters["connection_last_cleanup_at"], 1234)
        self.assertEqual(counters["connection_blocking_reason"], CAPACITY_REASON)
        self.client.request.assert_called_with(
            "POST", "/api/v1/runner/health/", counters
        )

    @unittest.skipUnless(HAS_EXECUTOR, "Requires the executor SDK.")
    def test_unlisted_connection_receipt_cannot_advance_or_compact(self):
        self.maintenance.mediation = Mock()
        self.maintenance.mediation.request.return_value = {
            "run_ids": [self.run_id],
            "next_cursor": "",
        }
        self.client.request.return_value = {"receipts": {str(uuid4()): "f" * 64}}
        with self.assertRaises(InvalidResponse):
            self.maintenance(self.state, {})
        self.maintenance.mediation.request.assert_called_once()
        self.assertNotIn("connection_retention_cursor", self.state)

    @unittest.skipUnless(HAS_EXECUTOR, "Requires the executor SDK.")
    def test_occupied_work_can_continue_when_cleanup_cannot_verify_acknowledgement(
        self,
    ):
        self.maintenance.mediation = Mock()
        self.maintenance.mediation.request.return_value = {
            "run_ids": [self.run_id],
            "next_cursor": "",
        }
        self.client.request.side_effect = InvalidResponse("Receipt unavailable")
        self.maintenance.occupied_connections(self.state)
        self.maintenance.occupied_connections(self.state)
        self.maintenance.mediation.request.assert_called_once()
        self.assertNotIn("connection_retention_cursor", self.state)
        self.assertIn(
            "could not verify", self.state["maintenance"]["connection_blocking_reason"]
        )
