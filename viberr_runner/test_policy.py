import unittest
from unittest.mock import Mock

from .policy import ExecutionPolicy, PolicyError, default_execution_policy
from .lifecycle import Lifecycle
from .recovery import ReconciliationRequired


class ExecutionPolicyTests(unittest.TestCase):
    def test_policy_round_trip_preserves_digest(self):
        original = ExecutionPolicy()
        recovered = ExecutionPolicy.from_data(original.to_data())
        self.assertEqual(recovered, original)
        self.assertEqual(recovered.digest, original.digest)

    def test_blank_project_keeps_fixed_runner_checks_but_needs_opt_in_for_automatic(
        self,
    ):
        for inherited, expected in (
            ("viberr-python312-v1", "viberr-python312-v1"),
            ("python312-unittest-v1", "python312-unittest-v1"),
            ("automatic-v1", "unsupported"),
        ):
            with self.subTest(inherited=inherited):
                saved = ExecutionPolicy(validation_profile=inherited)
                original_digest = saved.digest
                selected = saved.for_project_checks("")
                self.assertEqual(selected.validation_profile, expected)
                self.assertEqual(saved.digest, original_digest)
                self.assertEqual(saved.validation_profile, inherited)

    def test_explicit_project_checks_replace_only_the_selected_recipe(self):
        runner = ExecutionPolicy(
            network_hosts=("downloads.example.org",), repair_limit=1
        )
        for selection in ("automatic-v1", "python312-unittest-v1", "unsupported"):
            with self.subTest(selection=selection):
                selected = runner.for_project_checks(selection)
                self.assertEqual(
                    selected.to_data(),
                    {**runner.to_data(), "validation_profile": selection},
                )

    def test_unknown_policy_version_is_rejected(self):
        value = default_execution_policy()
        value["schema_version"] = 2
        with self.assertRaises(PolicyError):
            ExecutionPolicy.from_data(value)

    def test_host_mount_capability_is_rejected(self):
        value = default_execution_policy()
        value["mounts"] = ["/"]
        with self.assertRaises(PolicyError):
            ExecutionPolicy.from_data(value)

    def test_resource_boolean_is_not_a_numeric_limit(self):
        value = default_execution_policy()
        value["cpu_limit"] = True
        with self.assertRaises(PolicyError):
            ExecutionPolicy.from_data(value)

    def test_network_policy_does_not_accept_url_or_wildcard(self):
        for host in [
            "https://example.com",
            "*.example.com",
            "127.0.0.1",
            "foo.internal",
        ]:
            with self.subTest(host=host), self.assertRaises(PolicyError):
                ExecutionPolicy.from_data(
                    {**default_execution_policy(), "network_hosts": [host]}
                )

    def test_legacy_execution_kind_is_rejected(self):
        value = default_execution_policy()
        value["execution_kind"] = "structured_proposals"
        with self.assertRaises(PolicyError):
            ExecutionPolicy.from_data(value)

    def test_legacy_release_proof_cannot_reactivate_proposal_execution(self):
        lifecycle = Lifecycle(Mock(), Mock(), Mock(), workspace_manager=Mock())
        self.assertFalse(
            lifecycle.ready(
                {"execution_ready": True, "release_verification": {"qualified": True}}
            )
        )

    def test_native_claim_cannot_fall_through_to_legacy_dispatch(self):
        checkpoint = Mock(return_value=True)
        lifecycle = Lifecycle(Mock(), Mock(), checkpoint, workspace_manager=Mock())
        state = {
            "run": {"run": {"configuration_snapshot": {"execution_kind": "native"}}}
        }
        with self.assertRaisesRegex(ReconciliationRequired, "Native task dispatch"):
            lifecycle.step(state)
        checkpoint.assert_not_called()
