from runner_control.configuration import configuration_document
from runner_control.settings_models import RunnerSettings
from runner_control.test_settings import ConfiguredProjectTestCase
from viberr_executor.build_plan import PACKAGE_HOSTS
from viberr_runner.policy import ExecutionPolicy

from .models import ValidationChecks


class AutomaticChecksConfigurationTests(ConfiguredProjectTestCase):
    def test_explicit_choice_adds_setup_hosts_to_the_frozen_policy(self):
        settings = self.approve_configured_project()
        original_hosts = settings.execution_policy["network_hosts"]
        settings.execution_policy["network_hosts"] = [*original_hosts, PACKAGE_HOSTS[0]]
        settings.save()
        [inherited] = configuration_document()["projects"]
        self.project.validation_profile = ValidationChecks.AUTOMATIC
        self.project.save(update_fields=["validation_profile"])

        [selected] = configuration_document()["projects"]
        policy = ExecutionPolicy.from_data(selected["execution_policy"])
        self.assertEqual(selected["validation_profile"], ValidationChecks.AUTOMATIC)
        self.assertTrue(selected["native_dispatch_available"])
        self.assertEqual(
            policy.network_hosts,
            tuple(dict.fromkeys((*original_hosts, *PACKAGE_HOSTS))),
        )
        self.assertEqual(selected["policy_digest"], policy.digest)
        self.assertNotEqual(inherited["policy_digest"], policy.digest)
        self.assertEqual(
            inherited["execution_policy"]["network_hosts"],
            [*original_hosts, PACKAGE_HOSTS[0]],
        )
        settings.refresh_from_db()
        self.assertEqual(settings.execution_policy, inherited["execution_policy"])

    def test_runner_policy_cannot_opt_in_an_inheriting_project(self):
        settings = RunnerSettings.objects.get(pk=1)
        settings.execution_policy["validation_profile"] = ValidationChecks.AUTOMATIC
        settings.save()

        [configured] = configuration_document()["projects"]
        self.assertEqual(configured["validation_profile"], ValidationChecks.UNSUPPORTED)
        self.assertFalse(configured["native_dispatch_available"])
        self.assertEqual(configured["errors"][0]["code"], "unsupported_checks")
        self.assertEqual(
            configured["execution_policy"],
            {
                **settings.execution_policy,
                "validation_profile": ValidationChecks.UNSUPPORTED,
            },
        )
        settings.refresh_from_db()
        self.assertEqual(
            settings.execution_policy["validation_profile"], ValidationChecks.AUTOMATIC
        )

    def test_expanded_setup_hosts_respect_the_existing_policy_limit(self):
        settings = RunnerSettings.objects.get(pk=1)
        hosts = [f"packages-{index}.example.com" for index in range(64)]
        settings.execution_policy["network_hosts"] = hosts
        settings.save()
        self.project.validation_profile = ValidationChecks.AUTOMATIC
        self.project.save(update_fields=["validation_profile"])

        [configured] = configuration_document()["projects"]
        self.assertFalse(configured["native_dispatch_available"])
        self.assertFalse(configured["structurally_valid"])
        self.assertIn(
            "automatic_setup_hosts_exceed_policy",
            [error["code"] for error in configured["errors"]],
        )
        self.assertEqual(configured["execution_policy"]["network_hosts"], hosts)

    def test_automatic_checks_keep_review_dispatch_available_and_analysis_blocked(self):
        self.project.monitored = True
        self.project.review_prs = True
        self.project.analyze_project = True
        self.project.validation_profile = ValidationChecks.AUTOMATIC
        self.project.save()
        type(self.project).objects.filter(pk=self.project.pk).update(
            github_repository_id=73,
            github_owner_id=27,
            github_default_branch="main",
        )
        self.project.refresh_from_db()
        self.approve_configured_project()

        [configured] = configuration_document()["projects"]
        self.assertTrue(
            configured["review_dispatch_available"], configured["review_errors"]
        )
        self.assertFalse(configured["analysis_dispatch_available"])
        self.assertEqual(
            [error["code"] for error in configured["analysis_errors"]],
            ["unsupported_analysis_checks"],
        )
