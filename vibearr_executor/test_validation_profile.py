import unittest
from dataclasses import replace
from unittest.mock import patch

from . import validation_app, validation_task
from .contracts import Rejected
from .integrated_profiles import profiles
from .validation_profile import (
    CHECK_IDS,
    PROFILE_ID,
    STDLIB_ARGV,
    STDLIB_DEPENDENCY_DIGEST,
    STDLIB_PROFILE_ID,
    ValidationProfile,
    validate_dependency_provenance,
)


class ValidationProfileTests(unittest.TestCase):
    def setUp(self):
        self.profile = ValidationProfile(
            "sha256:" + "a" * 64, "sha256:" + "b" * 64, "c" * 64
        )

    def test_every_required_check_has_fixed_offline_credential_free_recipe(self):
        profiles = self.profile.executor_profiles()
        self.assertEqual(len(profiles), len(CHECK_IDS))
        for check, profile in zip(CHECK_IDS, profiles):
            self.assertEqual(profile.argv[-1], check)
            self.assertEqual(profile.phase, "validation")
            self.assertEqual(profile.network_hosts, ())
            self.assertEqual(profile.backend_secret_env, "")

    def test_profile_round_trip_does_not_need_engine_access(self):
        self.assertEqual(ValidationProfile.parse(self.profile.data()), self.profile)

    def test_candidate_cannot_remove_required_checks(self):
        data = self.profile.data()
        data["required_checks"] = []
        with self.assertRaises(Rejected):
            ValidationProfile.parse(data)

    def test_retired_cli_check_cannot_be_added_to_the_profile(self):
        data = self.profile.data()
        self.assertNotIn("cli", data["required_checks"])
        data["required_checks"].append("cli")
        with self.assertRaises(Rejected):
            ValidationProfile.parse(data)

    def test_candidate_cannot_replace_command_arguments(self):
        data = self.profile.data()
        data["executor_profiles"][0]["argv"] = ["/bin/true"]
        with self.assertRaises(Rejected):
            ValidationProfile.parse(data)

    def test_other_image_has_distinct_executor_profile_identity(self):
        changed = replace(self.profile, image="sha256:" + "d" * 64)
        self.assertNotEqual(
            self.profile.executor_profiles()[0].profile_id,
            changed.executor_profiles()[0].profile_id,
        )

    def test_validation_requires_a_pinned_disposable_database(self):
        with self.assertRaises(Rejected):
            replace(self.profile, database_image="")

    def test_image_build_provenance_cannot_replace_dependency_artifact_provenance(self):
        with self.assertRaises(Rejected):
            validate_dependency_provenance(
                {"schema_version": 1, "derived_image": self.profile.image}, self.profile
            )

    def test_stdlib_recipe_is_installed_with_one_offline_check_and_no_setup(self):
        installed, parent = profiles(self.profile.image, self.profile.dependency_digest)
        selected = parent.for_recipe(STDLIB_PROFILE_ID)
        self.assertEqual(parent.profile_id, PROFILE_ID)
        self.assertEqual(parent.check_ids, CHECK_IDS)
        self.assertTrue(parent.requires_dependencies)
        self.assertEqual(selected.check_ids, ("unittest",))
        self.assertEqual(selected.image, parent.image)
        self.assertFalse(selected.requires_dependencies)
        self.assertEqual(selected.dependency_digest, STDLIB_DEPENDENCY_DIGEST)
        self.assertNotEqual(selected.digest, parent.digest)
        self.assertEqual(ValidationProfile.parse(selected.data()), selected)
        (executor,) = selected.executor_profiles()
        self.assertIn(executor, installed)
        self.assertEqual(executor.argv, STDLIB_ARGV)
        self.assertEqual(executor.phase, "validation")
        self.assertEqual(executor.database_image, "")
        self.assertEqual(executor.network_hosts, ())
        self.assertEqual(executor.backend_secret_env, "")
        with self.assertRaises(Rejected):
            selected.setup_profile()

    def test_stdlib_document_rejects_missing_or_forged_checks_and_resources(self):
        selected = self.profile.for_recipe(STDLIB_PROFILE_ID)
        for changed in (
            {"required_checks": []},
            {"executor_profiles": []},
            {"executor_profiles": self.profile.data()["executor_profiles"]},
            {"database_image": self.profile.database_image},
            {"dependency_digest": self.profile.dependency_digest},
            {"recipe_digest": self.profile.data()["recipe_digest"]},
        ):
            with self.subTest(changed=tuple(changed)), self.assertRaises(Rejected):
                ValidationProfile.parse({**selected.data(), **changed})

    def test_unknown_recipe_cannot_select_a_fallback(self):
        with self.assertRaises(Rejected):
            self.profile.for_recipe("unsupported")


class ValidationEntrypointTests(unittest.TestCase):
    def test_retired_cli_task_is_rejected_before_setup(self):
        with patch("sys.argv", ["trusted-validation", "cli"]):
            with self.assertRaisesRegex(RuntimeError, "registered validation check"):
                validation_task.main()

    def test_retired_cli_application_check_is_rejected_before_setup(self):
        with patch("sys.argv", ["trusted-validation", "cli"]):
            with self.assertRaisesRegex(RuntimeError, "fixed application validation"):
                validation_app.main()

    def test_retired_cli_suite_cannot_alias_git_acceptance(self):
        with self.assertRaisesRegex(RuntimeError, "fixed runtime validation suite"):
            validation_app.suite("cli")
