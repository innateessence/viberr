import copy
import importlib.util
import unittest
from unittest.mock import patch


from viberr_runner.native_runtime import runtime_diagnostics
from viberr_runner.policy import default_execution_policy

if importlib.util.find_spec("viberr_executor"):
    from viberr_executor import SLOT_QUALIFICATION_VERSION as QUALIFICATION_VERSION
    from viberr_executor.validation_profile import STDLIB_PROFILE_ID, ValidationProfile
else:
    QUALIFICATION_VERSION = 0


class ExecutorFixture:
    def __init__(self):
        limits = {
            "cpu": 2,
            "memory_mb": default_execution_policy()["memory_mb"],
            "pids": 128,
            "workspace_mb": 2048,
        }
        agent = {
            "profile_id": "native-default",
            "profile_digest": "a" * 64,
            "phase": "agent",
            "limits": limits,
            "network_hosts": ["api.openai.com"],
            "backend_secret_env": "OPENAI_API_KEY",
        }
        self.profile = None
        checks = []
        if QUALIFICATION_VERSION:
            self.profile = ValidationProfile(
                "sha256:" + "d" * 64, "sha256:" + "e" * 64, "f" * 64
            )
            checks = [
                {**profile.data(), "profile_digest": profile.digest}
                for profile in self.profile.executor_profiles()
            ]
        self.document = {
            "schema_version": 1,
            "protocol_version": 2,
            "qualification_version": QUALIFICATION_VERSION,
            "runtime": "compact-worker-v1",
            "qualified": True,
            "accepting_work": True,
            "binding_digest": "c" * 64,
            "profiles": [agent, *checks],
        }

    def capabilities(self):
        return copy.deepcopy(self.document)


class NativeRuntimeTests(unittest.TestCase):
    def diagnostics(self, client=None, *, policy=None):
        client = client or ExecutorFixture()
        return runtime_diagnostics(
            policy or default_execution_policy(),
            client,
            validation_profile=client.profile,
        )

    @unittest.skipUnless(
        importlib.util.find_spec("viberr_executor"),
        "Install the native-runtime extra for executor capability tests",
    )
    def test_runtime_readiness_needs_no_production_delivery_or_backend_proof(self):
        result = self.diagnostics()
        self.assertTrue(result["runtime_ready"])
        self.assertFalse(result["native_agent_ready"])
        self.assertEqual(result["binding_digest"], "c" * 64)

    def test_missing_optional_sdk_has_an_actionable_diagnostic(self):
        original_import = __import__

        def without_sdk(name, *args, **kwargs):
            if name.startswith("viberr_executor"):
                raise ModuleNotFoundError("Executor SDK is intentionally absent")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=without_sdk):
            result = self.diagnostics()
        self.assertFalse(result["runtime_ready"])
        self.assertIn("viberr-runner[native-runtime]", result["reason"])

    def test_stale_runtime_qualification_blocks_readiness(self):
        client = ExecutorFixture()
        client.document["qualified"] = False
        self.assertFalse(self.diagnostics(client)["runtime_ready"])

    def test_previous_qualification_version_blocks_readiness(self):
        client = ExecutorFixture()
        client.document["qualification_version"] = QUALIFICATION_VERSION - 1
        self.assertFalse(self.diagnostics(client)["runtime_ready"])

    def test_missing_selected_profile_blocks_readiness(self):
        client = ExecutorFixture()
        client.document["profiles"].pop()
        self.assertFalse(self.diagnostics(client)["runtime_ready"])

    def test_host_executor_proof_cannot_qualify_a_docker_worker(self):
        client = ExecutorFixture()
        client.document["runtime"] = "docker-oci-v1"
        client.document["protocol_version"] = 1
        self.assertFalse(self.diagnostics(client)["runtime_ready"])

    def test_disk_pressure_blocks_readiness(self):
        client = ExecutorFixture()
        client.document["accepting_work"] = False
        self.assertFalse(self.diagnostics(client)["runtime_ready"])

    def test_undersized_profile_blocks_readiness(self):
        client = ExecutorFixture()
        client.document["profiles"][0]["limits"]["memory_mb"] = 512
        self.assertFalse(self.diagnostics(client)["runtime_ready"])

    @unittest.skipUnless(QUALIFICATION_VERSION, "Install the native-runtime extra")
    def test_worker_ceiling_does_not_raise_a_stricter_project_policy(self):
        with patch.dict("os.environ", {"VIBERR_WORKER_MEMORY_LIMIT": "32g"}):
            client = ExecutorFixture()
            policy = {**default_execution_policy(), "memory_mb": 4096}
            result = self.diagnostics(client, policy=policy)
        self.assertFalse(result["runtime_ready"])
        self.assertIn("cannot enforce", result["reason"])

    def test_credentialed_validation_profile_blocks_readiness(self):
        client = ExecutorFixture()
        client.document["profiles"][-1]["backend_secret_env"] = "OPENAI_API_KEY"
        self.assertFalse(self.diagnostics(client)["runtime_ready"])

    @unittest.skipUnless(QUALIFICATION_VERSION, "Install the native-runtime extra")
    def test_runtime_uses_the_registered_project_recipe(self):
        client = ExecutorFixture()
        policy = default_execution_policy()
        policy["validation_profile"] = STDLIB_PROFILE_ID
        self.assertFalse(self.diagnostics(client, policy=policy)["runtime_ready"])
        profile = client.profile.for_recipe(STDLIB_PROFILE_ID)
        for check in profile.executor_profiles():
            client.document["profiles"].append(
                {**check.data(), "profile_digest": check.digest}
            )
        result = self.diagnostics(client, policy=policy)
        self.assertTrue(result["runtime_ready"], result["reason"])
        self.assertEqual(result["validation_profile"], profile.data())
