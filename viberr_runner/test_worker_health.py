import subprocess
import sys
from importlib.util import find_spec

from unittest import TestCase, skipUnless
from unittest.mock import patch


from .worker_health import (
    PROJECT_SETUP_CAPABILITIES,
    WorkerHealth,
    project_setup_capabilities,
)


class WorkerHealthTests(TestCase):
    @skipUnless(
        find_spec("viberr_executor") is not None, "Executor SDK is not installed"
    )
    @patch.dict(
        "os.environ",
        {
            "VIBERR_EXECUTOR_URL": "http://worker:8791",
            "VIBERR_EXECUTOR_TOKEN_FILE": "/private/token",
        },
    )
    @patch("viberr_executor.control_token.read_control_token")
    @patch("viberr_executor.client.Client")
    def test_observations_distinguish_unqualified_and_unreachable_worker(
        self, client, read_token
    ):
        from viberr_executor import SLOT_PROTOCOL_VERSION, SLOT_QUALIFICATION_VERSION
        from viberr_executor.client import ExecutorUnavailable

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
        capabilities.return_value["automatic_environment"] = "a" * 64
        self.assertEqual(WorkerHealth()()["automatic_environment"], "a" * 64)
        capabilities.return_value["project_setup_recipe_digest"] = "c" * 64
        report = WorkerHealth()()
        self.assertEqual(report["project_setup_recipe_digest"], "c" * 64)
        self.assertNotIn(PROJECT_SETUP_CAPABILITIES, report)
        capabilities.return_value["qualified"] = False
        unqualified = WorkerHealth()()
        self.assertEqual(unqualified["worker_qualification"], "unqualified")
        self.assertNotIn("automatic_environment", unqualified)
        self.assertNotIn("project_setup_recipe_digest", unqualified)
        capabilities.side_effect = ExecutorUnavailable("internal details")
        self.assertEqual(WorkerHealth()()["worker_qualification"], "unavailable")

    def test_runner_works_without_optional_executor_package(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import os
import sys
sys.modules["viberr_executor"] = None
from viberr_runner.__main__ import main
from viberr_runner.worker_health import WorkerHealth

os.environ.pop("VIBERR_EXECUTOR_URL", None)
assert WorkerHealth()() == {}
os.environ["VIBERR_EXECUTOR_URL"] = "http://worker:8791"
assert WorkerHealth()()["worker_qualification"] == "unavailable"

sys.argv = ["viberr_runner", "--help"]
main()
""",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Recoverable native queue supervisor", result.stdout)

    @skipUnless(
        find_spec("viberr_executor") is not None, "Executor SDK is not installed"
    )
    def test_project_capabilities_require_matching_registered_profiles(self):
        from viberr_executor.compact_profiles import RUNTIME, profiles
        from viberr_executor.validation_profile import AUTOMATIC_PROFILE_ID

        image = "sha256:" + "a" * 64
        installed, validation = profiles(image, "b" * 64)
        recipe = validation.for_recipe(AUTOMATIC_PROFILE_ID)
        registrations = [
            {**profile.data(), "profile_digest": profile.digest}
            for profile in installed
        ]
        capabilities = {
            "runtime": RUNTIME,
            "qualified": True,
            "image_digest": image,
            "validation_profile": validation.data(),
            "profiles": registrations,
        }
        result = project_setup_capabilities(capabilities, recipe.digest)
        self.assertEqual(
            result["limits"], recipe.executor_profiles()[0].data()["limits"]
        )
        self.assertTrue(result["acquisition_hosts"])
        self.assertIsNone(project_setup_capabilities(capabilities, "f" * 64))
        capabilities["profiles"] = [
            row for row in registrations if row["profile_id"] != "project-acquire"
        ]
        self.assertIsNone(project_setup_capabilities(capabilities, recipe.digest))
