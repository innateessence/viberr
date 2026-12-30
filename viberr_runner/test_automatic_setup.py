from importlib.util import find_spec
from unittest import TestCase, skipUnless

from .automatic import AutomaticChecksError
from .recovery import ReconciliationRequired

SDK_AVAILABLE = find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.build_downloads import SETUP_WAIT_REASONS, DownloadExit
    from viberr_executor.contracts import canonical, digest
    from viberr_executor.dynamic_build import BUILD_WAITING_EXPORT_ERROR

    from .automatic_setup import resolution_observation


@skipUnless(SDK_AVAILABLE, "Install the native-runtime extra for Automatic checks")
class ResolutionReceiptTests(TestCase):
    def setUp(self):
        self.manifest = {"run_id": "run", "operation_id": "setup"}
        self.identity = {"worker_boot": "boot"}
        self.entry = {"manifest": self.manifest, "execution_identity": self.identity}

    def observed(self, **details):
        result = {
            **self.manifest,
            "execution_identity": self.identity,
            "terminated": True,
            "canceled": False,
            "timed_out": False,
            **details,
        }
        seal = {
            "manifest": self.manifest,
            "result": result,
            "boot": self.identity["worker_boot"],
        }
        return {
            "result": result,
            "descendants_terminated": True,
            "receipt_digest": digest(canonical(seal)),
        }

    def test_a_waiting_receipt_must_bind_the_original_operation(self):
        observed = self.observed(
            exit_code=25, wait_reason="The exact publisher release is unavailable."
        )
        with self.assertRaisesRegex(
            AutomaticChecksError, "publisher release is unavailable"
        ) as waiting:
            resolution_observation(observed, self.entry, [], [])
        self.assertFalse(getattr(waiting.exception, "environment_blocker", False))

        observed["receipt_digest"] = "0" * 64
        with self.assertRaisesRegex(ReconciliationRequired, "sealed worker receipt"):
            resolution_observation(observed, self.entry, [], [])

    def test_only_the_exact_workspace_failure_is_an_environment_blocker(self):
        valid = {
            "exit_code": int(DownloadExit.WORKSPACE),
            "wait_reason": SETUP_WAIT_REASONS[DownloadExit.WORKSPACE],
            "export_error": BUILD_WAITING_EXPORT_ERROR,
        }
        for change in (
            {"canceled": True},
            {"timed_out": True},
            {
                "exit_code": int(DownloadExit.UNAVAILABLE),
                "wait_reason": SETUP_WAIT_REASONS[DownloadExit.UNAVAILABLE],
            },
            {
                "exit_code": int(DownloadExit.INTEGRITY),
                "wait_reason": SETUP_WAIT_REASONS[DownloadExit.INTEGRITY],
            },
            {
                "exit_code": 0,
                "wait_reason": "The worker could not publish its verified build cache.",
            },
            {"exit_code": float(DownloadExit.WORKSPACE)},
            {"wait_reason": "Private cache error."},
            {"export_error": "Worker task failed."},
            {"export_error": None},
            {"error": "Worker reported an unrelated failure."},
            {"tool_resolution": {}},
        ):
            with self.subTest(change=change):
                observed = self.observed(**(valid | change))
                with self.assertRaises(AutomaticChecksError) as waiting:
                    resolution_observation(observed, self.entry, [], [])
                self.assertEqual(waiting.exception.outcome, "waiting")
                self.assertFalse(
                    getattr(waiting.exception, "environment_blocker", False)
                )
