from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from unittest import TestCase, skipUnless

from .recovery import ReconciliationRequired

SDK_AVAILABLE = find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.contracts import canonical, digest

    from .automatic_setup import conclusive_preparation_exit, sealed_result


@skipUnless(SDK_AVAILABLE, "Install the native-runtime extra for Automatic checks")
class PreparationReceiptTests(TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        self.manifest = {
            "run_id": "run",
            "operation_id": "setup",
            "deadline": (now + timedelta(seconds=30)).isoformat(),
        }
        self.identity = {"worker_boot": "boot"}
        self.entry = {"manifest": self.manifest, "execution_identity": self.identity}
        self.result = {
            "run_id": "run",
            "operation_id": "setup",
            "execution_identity": self.identity,
            "terminated": True,
            "canceled": False,
            "timed_out": False,
            "log_truncated": False,
            "exit_code": 0,
            "started_at": now.timestamp(),
            "ended_at": now.timestamp(),
        }

    def result_receipt(self):
        return {
            "result": dict(self.result),
            "descendants_terminated": True,
            "receipt_digest": digest(
                canonical(
                    {
                        "manifest": self.manifest,
                        "result": self.result,
                        "boot": self.identity["worker_boot"],
                    }
                )
            ),
        }

    def test_a_sealed_setup_result_must_preserve_worker_identity_and_result(self):
        observed = self.result_receipt()
        self.assertEqual(sealed_result(observed, self.entry), self.result)
        observed["result"]["exit_code"] = 1
        with self.assertRaisesRegex(ReconciliationRequired, "sealed worker receipt"):
            sealed_result(observed, self.entry)
        observed = self.result_receipt()
        observed["descendants_terminated"] = False
        with self.assertRaisesRegex(ReconciliationRequired, "sealed worker receipt"):
            sealed_result(observed, self.entry)

    def test_setup_completion_requires_an_observed_exit_inside_the_deadline(self):
        self.assertTrue(conclusive_preparation_exit(self.result, self.entry, 0))
        for change in (
            {"canceled": True},
            {"timed_out": True},
            {"log_truncated": True},
            {"exit_code": False},
            {"ended_at": datetime.fromisoformat(self.manifest["deadline"]).timestamp()},
        ):
            with self.subTest(change=change):
                self.assertFalse(
                    conclusive_preparation_exit(self.result | change, self.entry, 0)
                )
