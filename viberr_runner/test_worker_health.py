from unittest import TestCase
from unittest.mock import patch

from viberr_executor import SLOT_PROTOCOL_VERSION, SLOT_QUALIFICATION_VERSION
from viberr_executor.client import ExecutorUnavailable

from .worker_health import WorkerHealth


class WorkerHealthTests(TestCase):
    @patch.dict(
        "os.environ",
        {
            "VIBERR_EXECUTOR_URL": "http://worker:8791",
            "VIBERR_EXECUTOR_TOKEN_FILE": "/private/token",
        },
    )
    @patch("viberr_runner.worker_health.read_control_token")
    @patch("viberr_runner.worker_health.Client")
    def test_observations_distinguish_unqualified_and_unreachable_worker(
        self, client, read_token
    ):
        capabilities = client.return_value.capabilities
        capabilities.return_value = {
            "schema_version": 1,
            "protocol_version": SLOT_PROTOCOL_VERSION,
            "qualification_version": SLOT_QUALIFICATION_VERSION,
            "qualified": True,
            "accepting_work": False,
            "worker_boot": "boot-value-omitted-from-report",
        }
        observer = WorkerHealth()
        report = observer()
        self.assertEqual(report["worker_qualification"], "qualified")
        self.assertEqual(
            set(report), {"worker_qualification", "worker_qualification_checked_at"}
        )
        self.assertEqual(observer(), report)
        capabilities.assert_called_once()
        capabilities.return_value["qualified"] = False
        self.assertEqual(WorkerHealth()()["worker_qualification"], "unqualified")
        capabilities.side_effect = ExecutorUnavailable("internal details")
        self.assertEqual(WorkerHealth()()["worker_qualification"], "unavailable")
