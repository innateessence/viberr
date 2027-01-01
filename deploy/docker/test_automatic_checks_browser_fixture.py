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
    add_project_setup_history,
    add_queue_readiness,
    add_saved_check_selections,
)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY, VIBERR_API_TOKEN=OPERATOR_TOKEN)
class AutomaticChecksBrowserFixtureTests(TestCase):
    def test_setup_history_pairs_current_passes_and_leaves_archived_reuse_unknown(self):
        runner = RunnerIdentity.objects.create(name="browser-project-setup")
        project = Project.objects.create(
            name="Automatic setup example",
            repository_url="https://github.com/example/browser-project-setup",
            validation_profile=ValidationChecks.AUTOMATIC,
        )

        add_project_setup_history(project, runner)

        run = Run.objects.get(item__title="Verify the registry snapshot")
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        for label in ("Builder checks", "Independent verification", "Reused downloads"):
            self.assertContains(detail, label)
        archived = Run.objects.get(item__title="Verify the archived registry snapshot")
        detail = self.client.get(reverse("runner_plan_detail", args=[archived.pk]))
        self.assertContains(detail, "Independent verification")
        self.assertContains(detail, "Download reuse was not recorded.")
        self.assertNotContains(detail, "Reused downloads")

        failed = Run.objects.get(item__title="Catch a registry assertion failure")
        detail = self.client.get(reverse("runner_plan_detail", args=[failed.pk]))
        self.assertContains(detail, "A required project check command failed.")
        self.assertNotContains(detail, "Reused downloads")
        self.assertNotContains(detail, "secret registry value from the failed test")

    def test_queue_fixture_uses_the_saved_product_intake_separately_from_check_input(
        self,
    ):
        add_queue_readiness()
        project = Project.objects.get(name="Harbor API")
        queue = self.client.get(reverse("index"), {"project": project.pk})
        self.assertContains(queue, "Needs product input")
        self.assertContains(queue, "The issue leaves the cache fallback policy open.")
        self.assertContains(
            queue, "Choose the command that verifies cache precedence offline."
        )
        run = Run.objects.get(item__project=project, native_outcome="needs_info")
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "Intake questions")
        self.assertContains(
            detail,
            "Should the registry return cached data when an upstream request times out?",
        )
        self.assertContains(
            detail, "Answer the product question in the issue before retrying."
        )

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
