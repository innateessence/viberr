from .test_support import provision_controller
import json
import uuid

from django.test import override_settings
from django.urls import reverse

from projects.models import ValidationChecks
from vibearr_runner.policy import ExecutionPolicy
from work_queue.models import QueueItem
from work_queue.services import enqueue_item

from .auth import token_digest
from .configuration import configuration_document
from .models import Run, RunnerIdentity
from .settings_models import RunnerSettings
from .test_settings import ConfiguredProjectTestCase


@override_settings(VIBEARR_API_TOKEN="generic-token")
class RunnerConfigurationAPITests(ConfiguredProjectTestCase):
    def setUp(self):
        super().setUp()
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        self.token = "runner-settings-token-" + "a" * 32
        self.runner = RunnerIdentity.objects.create(
            name="configuration-test", token_digest=token_digest(self.token)
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {self.token}"
        provision_controller(self)

    def claim(self, revision):
        return self.client.post(
            reverse("runner_claim"),
            json.dumps(
                {"run_id": str(uuid.uuid4()), "configuration_revision": revision}
            ),
            content_type="application/json",
        )

    def edit_checks(self, checks):
        url = reverse("edit_project", args=[self.project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        response = self.client.post(
            url,
            {
                "name": self.project.name,
                "repository_url": self.project.repository_url,
                "edit_version": edit_version,
                "monitored": "on",
                "fix_issues": "on",
                "validation_profile": checks,
            },
        )
        self.assertRedirects(response, reverse("project_list"))

    def test_configuration_authenticates_runner(self):
        response = self.client.get(reverse("runner_configuration"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["schema_version"], 1)
        self.assertEqual(
            response.json()["revision"], configuration_document()["revision"]
        )
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertNotIn("encrypted-reference", response.content.decode())

    def test_generic_queue_token_cannot_read_configuration(self):
        response = self.client.get(
            reverse("runner_configuration"), HTTP_AUTHORIZATION="Bearer generic-token"
        )
        self.assertEqual(response.status_code, 401)

    def test_configuration_rejects_writes(self):
        self.assertEqual(
            self.client.post(reverse("runner_configuration"), {}).status_code, 405
        )

    def test_claim_saves_effective_snapshot_atomically(self):
        self.project.monitored = self.project.fix_issues = True
        self.project.save()
        item = enqueue_item(project=self.project, title="Configured task")
        revision = configuration_document()["revision"]
        response = self.claim(revision)
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(item=item)
        self.assertEqual(run.configuration_revision, revision)
        self.assertEqual(
            run.configuration_snapshot["effective"]["implementation_model"],
            "implementation-model",
        )
        self.assertFalse(run.configuration_snapshot["execution_ready"])
        self.assertTrue(run.configuration_snapshot["monitored"])
        self.assertTrue(run.configuration_snapshot["fix_issues"])
        self.assertTrue(run.configuration_snapshot["autonomous"])
        self.project.monitored = False
        self.project.save(update_fields=["monitored"])
        saved = RunnerSettings.objects.get(pk=1)
        saved.implementation_model = "future-model"
        saved.save()
        run.refresh_from_db()
        self.assertEqual(
            run.configuration_snapshot["effective"]["implementation_model"],
            "implementation-model",
        )
        self.assertTrue(run.configuration_snapshot["monitored"])

    def test_project_checks_flow_from_editor_to_frozen_claim_policy(self):
        saved = RunnerSettings.objects.get(pk=1)
        saved.execution_policy["cpu_limit"] = 4
        saved.save()
        original = configuration_document()
        item = enqueue_item(project=self.project, title="Run the project tests")
        self.edit_checks(ValidationChecks.STDLIB)

        document = self.client.get(reverse("runner_configuration")).json()
        effective = document["projects"][0]
        policy = ExecutionPolicy.from_data(effective["execution_policy"])
        self.assertEqual(effective["validation_profile"], ValidationChecks.STDLIB)
        self.assertEqual(effective["effective"]["execution_policy"], policy.to_data())
        self.assertEqual(policy.validation_profile, ValidationChecks.STDLIB)
        self.assertEqual(policy.cpu_limit, 4)
        self.assertEqual(effective["policy_digest"], policy.digest)
        self.assertNotEqual(original["revision"], document["revision"])

        self.assertEqual(self.claim(original["revision"]).status_code, 400)
        selection = self.client.get(reverse("runner_candidates")).json()
        self.assertEqual(selection["project_ids"], [self.project.pk])
        response = self.claim(selection["configuration_revision"])
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(item=item)
        self.assertEqual(
            run.configuration_snapshot["execution_policy"], policy.to_data()
        )
        self.assertEqual(run.configuration_snapshot["policy_digest"], policy.digest)

    def test_unsupported_checks_leave_only_generic_manual_work_claimable(self):
        self.edit_checks(ValidationChecks.UNSUPPORTED)
        item = enqueue_item(project=self.project, title="Work to run manually")
        configuration = self.client.get(reverse("runner_configuration")).json()
        effective = configuration["projects"][0]
        self.assertTrue(effective["monitored"])
        self.assertTrue(effective["fix_issues"])
        self.assertFalse(effective["autonomous"])
        self.assertFalse(effective["native_dispatch_available"])
        self.assertFalse(effective["structurally_valid"])
        self.assertEqual(effective["required_capabilities"], [])
        self.assertEqual(effective["errors"][0]["code"], "unsupported_checks")
        self.assertEqual(
            self.client.get(reverse("runner_candidates")).json()["project_ids"], []
        )
        response = self.claim(configuration["revision"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["item"])
        queue = self.client.get(reverse("index"))
        self.assertEqual(queue.context["queue_count"], 0)
        self.assertContains(queue, "No supported checks selected for this project.")

        response = self.client.post(
            reverse("api_claim"),
            "{}",
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer generic-token",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["item"]["id"], item.pk)

    def test_unchanged_legacy_checks_keep_assigned_runner_policy(self):
        assigned = RunnerSettings.objects.create(name="Assigned", identity=self.runner)
        assigned.execution_policy["validation_profile"] = ValidationChecks.STDLIB
        assigned.save()
        url = reverse("edit_project", args=[self.project.pk])
        response = self.client.get(url)
        field = response.context["form"]["validation_profile"]
        self.assertEqual(field.value(), "")
        self.assertIn(("", "Use runner settings"), field.field.choices)
        self.assertIn("The default runner selection is Vibearr.", field.help_text)
        self.edit_checks("")
        self.project.refresh_from_db()
        self.assertEqual(self.project.validation_profile, "")
        self.assertEqual(
            configuration_document()["projects"][0]["validation_profile"],
            ValidationChecks.VIBEARR,
        )
        self.assertEqual(
            configuration_document(self.runner)["projects"][0]["validation_profile"],
            ValidationChecks.STDLIB,
        )
        self.edit_checks(ValidationChecks.VIBEARR)
        self.project.refresh_from_db()
        self.assertEqual(self.project.validation_profile, ValidationChecks.VIBEARR)
        self.assertEqual(
            configuration_document(self.runner)["projects"][0]["validation_profile"],
            ValidationChecks.VIBEARR,
        )
        response = self.client.get(url)
        field = response.context["form"]["validation_profile"]
        self.assertEqual(field.value(), ValidationChecks.VIBEARR)
        self.assertEqual(list(field.field.choices), ValidationChecks.choices)

    def test_legacy_preview_of_unsupported_checks_can_pin_unsupported_for_other_runners(
        self,
    ):
        default = RunnerSettings.objects.get(pk=1)
        default.execution_policy["validation_profile"] = "unavailable-legacy-recipe"
        default.save()
        RunnerSettings.objects.create(
            name="Assigned",
            identity=self.runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model=default.implementation_model,
            implementation_credential=self.backend,
            issue_credential=self.github,
            repository_credential=self.github,
            execution_policy={
                **default.execution_policy,
                "validation_profile": ValidationChecks.STDLIB,
            },
        )
        self.project.monitored = self.project.fix_issues = True
        self.project.save()
        enqueue_item(project=self.project, title="Work for the assigned runner")
        home = self.client.get(reverse("home"))
        self.assertContains(
            home, '<span class="cell-note">Checks from runner</span>', html=True
        )
        self.assertContains(home, "Pull requests if authorized")
        queue = self.client.get(reverse("index"))
        self.assertEqual(queue.context["queue_count"], 1)
        self.assertNotContains(queue, "No supported checks selected for this project.")
        self.assertEqual(
            self.client.get(reverse("runner_candidates")).json()["project_ids"],
            [self.project.pk],
        )

        self.edit_checks(ValidationChecks.UNSUPPORTED)
        self.project.refresh_from_db()
        self.assertEqual(self.project.validation_profile, ValidationChecks.UNSUPPORTED)
        self.assertFalse(
            configuration_document(self.runner)["projects"][0][
                "native_dispatch_available"
            ]
        )

    def test_each_monitoring_switch_invalidates_previous_configuration_revision(self):
        item = enqueue_item(
            project=self.project, title="Wait for current configuration"
        )
        original = configuration_document()
        self.project.monitored = True
        self.project.save(update_fields=["monitored"])
        monitored = configuration_document()
        self.assertNotEqual(original["revision"], monitored["revision"])
        self.assertFalse(monitored["projects"][0]["autonomous"])
        self.assertEqual(self.claim(original["revision"]).status_code, 400)

        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        fixing = configuration_document()
        self.assertNotEqual(monitored["revision"], fixing["revision"])
        self.assertTrue(fixing["projects"][0]["autonomous"])
        self.assertEqual(self.claim(monitored["revision"]).status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)

    def test_stale_preflight_never_claims_item_or_creates_run(self):
        item = enqueue_item(project=self.project, title="Wait for preflight")
        revision = configuration_document()["revision"]
        saved = RunnerSettings.objects.get(pk=1)
        saved.paused = True
        saved.save()
        response = self.claim(revision)
        self.assertEqual(response.status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertFalse(Run.objects.exists())

    def test_missing_configuration_never_claims_item(self):
        item = enqueue_item(project=self.project, title="Incomplete configuration")
        saved = RunnerSettings.objects.get(pk=1)
        saved.implementation_model = ""
        saved.save()
        response = self.claim(configuration_document()["revision"])
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertIsNone(response.json()["item"])

    def test_invalid_project_does_not_starve_valid_manual_work(self):
        from projects.models import Project
        from .settings_models import ProjectRunnerSettings

        invalid = Project.objects.create(
            name="Invalid", repository_url="https://github.com/example/invalid"
        )
        ProjectRunnerSettings.objects.create(
            project=invalid, overrides={"implementation_model": {"mode": "clear"}}
        )
        waiting = enqueue_item(project=invalid, title="Invalid first")
        valid = enqueue_item(project=self.project, title="Valid second")
        response = self.claim(configuration_document()["revision"])
        self.assertEqual(response.json()["item"]["id"], valid.pk)
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, "queued")

    def test_disabled_native_execution_does_not_claim_manual_work(self):
        enqueue_item(project=self.project, title="Wait")
        RunnerSettings.objects.filter(pk=1).update(enabled=False)
        self.assertIsNone(
            self.claim(configuration_document()["revision"]).json()["item"]
        )
