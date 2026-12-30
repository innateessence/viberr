from django.test import TestCase, override_settings
from django.urls import reverse

from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from runner_control.build_outputs import build_output_metadata
from runner_control.models import Run, RunBuildOutput, RunnerIdentity
from runner_control.test_build_outputs import OPERATOR_TOKEN
from runner_control.test_support import provision_test_profile

from .automatic_checks_browser_fixture import (
    add_build_outputs,
    add_saved_check_selections,
)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY, VIBERR_API_TOKEN=OPERATOR_TOKEN)
class AutomaticChecksBrowserFixtureTests(TestCase):
    def test_build_download_uses_saved_independent_project_verification(self):
        runner = RunnerIdentity.objects.create(name="browser-builds")
        profile = provision_test_profile(runner)
        profile.name = "Weekly subscription"
        profile.save(update_fields=["name"])

        add_build_outputs()

        run = Run.objects.get(item__title="Build the example package")
        output = run.build_outputs.get()
        binding = output.validation.payload["project_setup"]
        self.assertEqual(output.tested_commit, binding["commit_sha"])
        self.assertEqual(build_output_metadata(run)[0]["tested_commit"], "4" * 40)
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "Independent verification")
        self.assertContains(detail, "site.zip")

        RunBuildOutput.objects.filter(pk=output.pk).update(tested_commit="5" * 40)
        self.assertEqual(build_output_metadata(run), [])

    def test_retired_choice_is_seeded_only_when_the_fixture_project_is_created(self):
        add_saved_check_selections()
        desktop = Project.objects.get(name="Saved unavailable checks desktop")
        mobile = Project.objects.get(name="Saved unavailable checks mobile")
        self.assertEqual(desktop.validation_profile, "archived-browser-fixture-recipe")
        self.assertEqual(mobile.validation_profile, "archived-browser-fixture-recipe")

        desktop.validation_profile = ValidationChecks.STDLIB
        desktop.save(update_fields=["validation_profile"])
        add_saved_check_selections()

        desktop.refresh_from_db()
        mobile.refresh_from_db()
        self.assertEqual(desktop.validation_profile, ValidationChecks.STDLIB)
        self.assertEqual(mobile.validation_profile, "archived-browser-fixture-recipe")
