from copy import deepcopy
import importlib.util
from unittest import TestCase, skipIf, skipUnless

from .automatic import (
    AutomaticChecksError,
    AutomaticEnvironmentError,
    baseline_digest,
    validate_automatic_checks,
)
from .native_contract import digest

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None


def proposed_checks():
    return {
        "schema_version": 1,
        "inputs": [{"path": "requirements.txt", "sha256": ""}],
        "packages": [],
        "checks": [
            {
                "cwd": ".",
                "argv": ["${TOOLS}/bin/test-runner", "test"],
                "evidence": [{"kind": "junit", "path": "source/reports/test.xml"}],
            },
            {
                "cwd": "module",
                "argv": ["fixture-tool", "lint"],
                "evidence": [{"kind": "lint", "path": "source/module/lint.xml"}],
            },
        ],
    }


class ArchivedAutomaticTests(TestCase):
    def test_readback_rejects_unknown_fields(self):
        with self.assertRaisesRegex(
            AutomaticChecksError, "Invalid archived Automatic checks document"
        ):
            validate_automatic_checks({**proposed_checks(), "future": True})

    @skipIf(SDK_AVAILABLE, "Use the base runner distribution without native-runtime")
    def test_archived_verification_requires_the_optional_parser(self):
        with self.assertRaisesRegex(
            AutomaticEnvironmentError, r"viberr-runner\[native-runtime\]"
        ):
            baseline_digest(proposed_checks())

    @skipUnless(SDK_AVAILABLE, "Install native-runtime for archived check validation")
    def test_recorded_baseline_has_its_original_identity(self):
        original = proposed_checks()
        self.assertEqual(validate_automatic_checks(original), original)
        self.assertEqual(baseline_digest(original), digest(original))

    @skipUnless(SDK_AVAILABLE, "Install native-runtime for archived check validation")
    def test_readback_rejects_unsafe_inputs_and_missing_checks(self):
        original = proposed_checks()
        for revised in (
            {**original, "inputs": [{"path": "../outside", "sha256": ""}]},
            {**original, "checks": []},
        ):
            with self.subTest(revised=revised), self.assertRaises(AutomaticChecksError):
                validate_automatic_checks(revised)

    @skipUnless(SDK_AVAILABLE, "Install native-runtime for archived check validation")
    def test_readback_keeps_receipt_identity_and_rejects_different_inventory(self):
        original = proposed_checks()
        packages = [{"name": "historic-fixture", "version": "1"}]
        original.update(
            {
                "packages": packages,
                "tools": [{"name": "historic-fixture", "version": "1"}],
                "tool_resolution": {
                    "operation_id": "00000000-0000-0000-0000-000000000001",
                    "source_digest": "a" * 64,
                    "catalog_digest": "b" * 64,
                    "receipt_digest": "c" * 64,
                    "packages_digest": digest(packages),
                },
            }
        )
        self.assertEqual(baseline_digest(original), digest(original))
        modified = deepcopy(original)
        modified["packages"][0]["version"] = "2"
        with self.assertRaises(AutomaticChecksError):
            validate_automatic_checks(modified)
