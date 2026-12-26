import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from unittest import skipUnless
from uuid import uuid4

from django.db import connection, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from credentials.models import APISettings
from projects.models import Project
from viberr_runner.gates import schedule
from viberr_runner.policy import default_execution_policy
from work_queue.services import enqueue_item

from .auth import token_digest
from .configuration import (
    configuration_document,
    configuration_for_settings,
    runner_settings,
    settings_values,
)
from .models import Run, RunnerIdentity
from .native_services import authorize, lock_scope
from .services import RunConflict, claim_run
from .settings_forms import RunnerSettingsForm
from .settings_models import RunnerSettings, RunnerSchedule
from .test_settings import ConfiguredProjectTestCase
from .test_support import claim_hints, approve_test_project, provision_controller


def form_data(saved, **changes):
    data = {}
    for field in RunnerSettingsForm(instance=saved, prefix="runner"):
        value = field.value()
        data[field.html_name] = "" if value is None else value
    data.update({f"runner-{key}": value for key, value in changes.items()})
    return data


class CodingRunnerConfigurationViewsTests(TestCase):
    execution_settings = {
        "execution_policy": {**default_execution_policy(), "repair_limit": 1},
        "setup_commands": ["echo setup"],
        "validation_commands": ["echo validation"],
        "task_timeout_seconds": 1200,
        "implementation_timeout_seconds": 900,
        "validation_timeout_seconds": 300,
    }

    def assert_execution_controls_absent(self, response):
        self.assertNotContains(response, "Execution & delivery")
        self.assertNotContains(response, 'href="#execution"')
        self.assertNotContains(response, 'id="execution"')
        for field in self.execution_settings:
            self.assertNotContains(response, f'name="runner-{field}"')
            self.assertNotIn(field, response.context["runner_form"].fields)

    def test_add_and_edit_omit_execution_controls(self):
        for url in (
            reverse("coding_runner_add"),
            reverse("coding_runner_edit", args=[1]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, "Save code runner settings")
                self.assert_execution_controls_absent(response)

    def test_create_uses_model_defaults_when_execution_fields_are_submitted(self):
        injected = {
            name: json.dumps(value) for name, value in self.execution_settings.items()
        }
        defaults = RunnerSettings(name="New runner")
        response = self.client.post(
            reverse("coding_runner_add"), form_data(defaults, **injected)
        )
        saved = RunnerSettings.objects.get(name=defaults.name)
        self.assertRedirects(response, reverse("coding_runner_edit", args=[saved.pk]))
        self.assertFalse(saved.enabled)
        for field in self.execution_settings:
            with self.subTest(field=field):
                self.assertEqual(getattr(saved, field), getattr(defaults, field))

    def test_edit_preserves_saved_execution_settings_when_fields_are_submitted(self):
        saved = RunnerSettings.objects.create(
            name="Custom runner", **self.execution_settings
        )
        defaults = RunnerSettings()
        injected = {
            name: json.dumps(getattr(defaults, name))
            for name in self.execution_settings
        }
        response = self.client.post(
            reverse("coding_runner_edit", args=[saved.pk]),
            form_data(saved, paused="on", **injected),
        )
        self.assertRedirects(response, reverse("coding_runner_edit", args=[saved.pk]))
        saved.refresh_from_db()
        self.assertTrue(saved.paused)
        global_settings = configuration_for_settings(saved)["global"]
        for field, value in self.execution_settings.items():
            with self.subTest(field=field):
                self.assertEqual(getattr(saved, field), value)
                self.assertEqual(global_settings[field], value)

    def test_invalid_visible_fields_reject_create_and_edit(self):
        saved = RunnerSettings.objects.create(
            name="Custom runner", **self.execution_settings
        )
        for url in (
            reverse("coding_runner_add"),
            reverse("coding_runner_edit", args=[saved.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.post(
                    url,
                    form_data(saved, name="", paused="on", setup_commands='["unclosed'),
                )
                self.assertFormError(
                    response.context["runner_form"], "name", "This field is required."
                )
                self.assert_execution_controls_absent(response)
                self.assertNotContains(response, "unclosed")
                saved.refresh_from_db()
                self.assertFalse(saved.paused)
                self.assertEqual(
                    saved.setup_commands, self.execution_settings["setup_commands"]
                )
        self.assertEqual(RunnerSettings.objects.count(), 2)

    def test_edit_reports_invalid_saved_execution_settings(self):
        for changes, message in (
            (
                {"task_timeout_seconds": 10},
                "Stage timeout cannot exceed the task timeout.",
            ),
            ({"setup_commands": [""]}, "Commands must be nonempty strings"),
        ):
            with self.subTest(changes=changes):
                saved = RunnerSettings.objects.create(name="Custom runner")
                RunnerSettings.objects.filter(pk=saved.pk).update(**changes)
                response = self.client.post(
                    reverse("coding_runner_edit", args=[saved.pk]),
                    form_data(saved, paused="on"),
                )
                self.assertContains(response, message)
                self.assert_execution_controls_absent(response)
                saved.refresh_from_db()
                self.assertFalse(saved.paused)
                for field, value in changes.items():
                    self.assertEqual(getattr(saved, field), value)

    def test_edit_with_invalid_policy_reports_configuration_unavailable(self):
        saved = RunnerSettings.objects.create(name="Custom runner")
        Project.objects.create(
            name="Project", repository_url="https://github.com/example/project"
        )
        RunnerSettings.objects.filter(pk=saved.pk).update(execution_policy={})
        url = reverse("coding_runner_edit", args=[saved.pk])
        for response in (
            self.client.get(url),
            self.client.post(url, form_data(saved, paused="on")),
        ):
            self.assertContains(response, "A saved execution policy is invalid.")
            self.assertNotContains(response, "Save code runner settings")
        saved.refresh_from_db()
        self.assertFalse(saved.paused)
        self.assertEqual(saved.execution_policy, {})

    def test_list_hides_metadata_for_runner_with_invalid_policy(self):
        saved = RunnerSettings.objects.create(name="Invalid runner private name")
        Project.objects.create(
            name="Project", repository_url="https://github.com/example/project"
        )
        RunnerSettings.objects.filter(pk=saved.pk).update(
            execution_policy={"private": "Invalid policy private content"}
        )

        response = self.client.get(reverse("coding_runner_list"))

        self.assertContains(response, "A saved execution policy is invalid.")
        self.assertContains(response, ">Default runner</a>")
        self.assertNotContains(response, "Invalid runner private name")
        self.assertNotContains(response, "Invalid policy private content")
        self.assertIn("no-store", response["Cache-Control"])

    def test_configuration_navigation_links_to_runner_section(self):
        response = self.client.get(reverse("api_settings"))
        self.assertContains(response, f'href="{reverse("coding_runner_list")}"')
        self.assertNotContains(response, 'name="runner-schedule_mode"')

    def test_create_multiple_runners_with_independent_schedules(self):
        APISettings.objects.create(auto_sync_interval_seconds=3600)
        for name, start, zone in [
            ("Morning", "08:00", "UTC"),
            ("Evening", "22:00", "America/Los_Angeles"),
        ]:
            windows = [{"days": [0, 1, 2, 3, 4], "start": start, "end": "23:00"}]
            schedule = RunnerSchedule.objects.create(
                name=f"{name} schedule",
                schedule_mode="windows",
                windows=windows,
                timezone=zone,
            )
            data = form_data(
                RunnerSettings(name=name),
                schedule=schedule.pk,
            )
            response = self.client.post(reverse("coding_runner_add"), data)
            saved = RunnerSettings.objects.get(name=name)
            self.assertRedirects(
                response, reverse("coding_runner_edit", args=[saved.pk])
            )
            self.assertEqual(saved.schedule.windows, windows)
            self.assertEqual(saved.schedule.timezone, zone)
        self.assertEqual(RunnerSettings.objects.count(), 3)
        self.assertEqual(APISettings.objects.get().auto_sync_interval_seconds, 3600)
        response = self.client.get(reverse("coding_runner_list"))
        self.assertContains(response, "Morning")
        self.assertContains(response, "Evening")

    def test_editing_one_schedule_preserves_other_schedules(self):
        original = RunnerSchedule.objects.create(
            name="Original", timezone="Europe/London"
        )
        replacement = RunnerSchedule.objects.create(
            name="Replacement", timezone="America/New_York"
        )
        other = RunnerSettings.objects.create(name="Other", schedule=original)
        data = form_data(other, schedule=replacement.pk, tasks_per_turn=5)
        response = self.client.post(
            reverse("coding_runner_edit", args=[other.pk]), data
        )
        self.assertEqual(response.status_code, 302)
        other.refresh_from_db()
        self.assertEqual(other.schedule.timezone, "America/New_York")
        self.assertEqual(other.tasks_per_turn, 5)
        self.assertEqual(RunnerSettings.objects.get(pk=1).schedule.timezone, "UTC")

    def test_invalid_schedule_does_not_create_runner(self):
        data = {
            "name": "Invalid",
            "schedule_mode": "windows",
            "windows": "[]",
            "timezone": "UTC",
        }
        response = self.client.post(reverse("runner_schedule_add"), data)
        self.assertFormError(
            response.context["form"], "windows", "Add at least one processing window."
        )
        self.assertFalse(RunnerSchedule.objects.filter(name="Invalid").exists())

    def test_machine_enrollment_is_shared_and_ignores_submitted_identity(self):
        identity = RunnerIdentity.objects.create(
            name="controller", token_digest="a" * 64
        )
        RunnerSettings.objects.create(name="First", identity=identity)
        data = form_data(RunnerSettings(name="Second"), identity=identity.pk + 10)
        response = self.client.post(reverse("coding_runner_add"), data)
        saved = RunnerSettings.objects.get(name="Second")
        self.assertRedirects(response, reverse("coding_runner_edit", args=[saved.pk]))
        self.assertEqual(saved.identity_id, identity.pk)
        editor = self.client.get(reverse("coding_runner_edit", args=[saved.pk]))
        self.assertNotIn("identity", editor.context["runner_form"].fields)

    def test_unassigned_runner_can_be_deleted(self):
        saved = RunnerSettings.objects.create(name="Unused")
        response = self.client.post(reverse("coding_runner_delete", args=[saved.pk]))
        self.assertRedirects(response, reverse("coding_runner_list"))
        self.assertFalse(RunnerSettings.objects.filter(pk=saved.pk).exists())

    def test_default_runner_cannot_be_deleted(self):
        response = self.client.post(reverse("coding_runner_delete", args=[1]))
        self.assertEqual(response.status_code, 409)
        self.assertTrue(RunnerSettings.objects.filter(pk=1).exists())

    def test_deleting_profile_leaves_shared_runner_and_other_profiles_enabled(self):
        identity = RunnerIdentity.objects.create(name="night", token_digest="a" * 64)
        saved = RunnerSettings.objects.create(name="Assigned", identity=identity)
        remaining = RunnerSettings.objects.create(
            name="Another profile", identity=identity, enabled=True
        )
        response = self.client.post(reverse("coding_runner_delete", args=[saved.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(RunnerSettings.objects.filter(pk=saved.pk).exists())
        identity.refresh_from_db()
        self.assertTrue(identity.enabled)
        remaining.refresh_from_db()
        self.assertTrue(remaining.enabled)
        self.assertEqual(remaining.identity_id, identity.pk)


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class CodingRunnerConfigurationConcurrencyTests(TransactionTestCase):
    def test_edit_preserves_execution_settings_written_while_waiting_for_lock(self):
        saved = runner_settings()
        url = reverse("coding_runner_edit", args=[saved.pk])
        data = form_data(saved, paused="on")
        execution_settings = CodingRunnerConfigurationViewsTests.execution_settings
        lock_attempted = Event()

        def notify_configuration_lock(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and RunnerSettings._meta.db_table in sql:
                lock_attempted.set()
            return execute(sql, params, many, context)

        def edit_runner():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                with connection.execute_wrapper(notify_configuration_lock):
                    return Client().post(url, data)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                writer = RunnerSettings.objects.select_for_update().get(pk=saved.pk)
                for field, value in execution_settings.items():
                    setattr(writer, field, value)
                writer.save(update_fields=execution_settings)
                pending = pool.submit(edit_runner)
                self.assertTrue(lock_attempted.wait(timeout=5))
            response = pending.result(timeout=5)

        self.assertRedirects(response, url, fetch_redirect_response=False)
        saved.refresh_from_db()
        self.assertTrue(saved.paused)
        for field, value in execution_settings.items():
            with self.subTest(field=field):
                self.assertEqual(getattr(saved, field), value)


class MultipleRunnerExecutionTests(ConfiguredProjectTestCase):
    def setUp(self):
        super().setUp()
        self.token = "night-runner-token-" + "a" * 32
        self.runner = RunnerIdentity.objects.create(
            name="night", token_digest=token_digest(self.token)
        )
        provision_controller(self)
        self.client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {self.token}"
        values = settings_values(RunnerSettings.objects.get(pk=1))
        fields = {field.attname for field in RunnerSettings._meta.concrete_fields}
        values = {key: value for key, value in values.items() if key in fields}
        schedule = RunnerSchedule.objects.create(
            name="Night schedule", timezone="America/Los_Angeles"
        )
        values.update(
            enabled=True,
            implementation_model="night-model",
            schedule_id=schedule.pk,
        )
        self.settings = RunnerSettings.objects.create(
            name="Night", identity=self.runner, **values
        )
        approve_test_project(self.project, self.settings, publish_prs=True)

    def test_machine_configuration_selects_authenticated_identity(self):
        response = self.client.get(reverse("runner_configuration"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["profiles"][0]["runner_configuration_id"], self.settings.pk
        )
        self.assertEqual(
            response.json()["profiles"][0]["global"]["timezone"], "America/Los_Angeles"
        )
        self.assertEqual(
            response.json()["profiles"][0]["projects"][0]["effective"][
                "implementation_model"
            ],
            "night-model",
        )
        self.assertFalse(configuration_document()["global"]["enabled"])

    def test_unassigned_identity_has_no_machine_profiles(self):
        RunnerIdentity.objects.create(
            name="legacy", token_digest=token_digest("legacy-token")
        )
        result = self.client.get(
            reverse("runner_configuration"), HTTP_AUTHORIZATION="Bearer legacy-token"
        )
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["profiles"], [])
        self.assertEqual(result.json()["credentials"], [])

    def test_claim_snapshots_selected_configuration_while_default_disabled(self):
        item = enqueue_item(project=self.project, title="Night work")
        hints = claim_hints(self.runner)
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **hints,
        )
        self.assertEqual(run.item_id, item.pk)
        self.assertEqual(
            run.configuration_snapshot["runner_configuration_id"], self.settings.pk
        )
        self.assertEqual(
            run.configuration_snapshot["effective"]["implementation_model"],
            "night-model",
        )

    def test_other_runner_edit_does_not_invalidate_preflight(self):
        enqueue_item(project=self.project, title="Night work")
        hints = claim_hints(self.runner)
        default = RunnerSettings.objects.get(pk=1)
        default.schedule.timezone = "Europe/London"
        default.schedule.save()
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **hints,
        )
        self.assertEqual(run.state, Run.State.ACTIVE)

    def test_selected_runner_edit_invalidates_preflight(self):
        item = enqueue_item(project=self.project, title="Wait")
        hints = claim_hints(self.runner)
        self.settings.paused = True
        self.settings.save()
        response = self.client.post(
            reverse("runner_claim"),
            {"run_id": str(uuid4()), **hints},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.status, "queued")

    def test_schedules_open_independently_for_each_identity(self):
        self.settings.schedule.schedule_mode = "windows"
        self.settings.schedule.windows = [
            {"days": [0], "start": "22:00", "end": "06:00"}
        ]
        self.settings.schedule.save()
        now = datetime(2026, 11, 16, 20, tzinfo=timezone.utc)
        night_interval, _ = schedule(configuration_document(self.runner)["global"], now)
        default_interval, _ = schedule(configuration_document()["global"], now)
        self.assertIsNone(night_interval)
        self.assertIsNotNone(default_interval)

    def test_submitted_machine_assignment_is_ignored_during_active_work(self):
        enqueue_item(project=self.project, title="Active")
        claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        data = form_data(self.settings, identity="")
        response = self.client.post(
            reverse("coding_runner_edit", args=[self.settings.pk]), data
        )
        self.assertRedirects(
            response, reverse("coding_runner_edit", args=[self.settings.pk])
        )
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.identity, self.runner)

    def test_native_authorization_uses_assigned_controls(self):
        enqueue_item(project=self.project, title="Active")
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.assertEqual(
            authorize(*lock_scope(run, run.item.claim_token)).digest,
            run.configuration_snapshot["policy_digest"],
        )
        self.settings.paused = True
        self.settings.save()
        with self.assertRaisesMessage(RunConflict, "disabled or paused"):
            authorize(*lock_scope(run, run.item.claim_token))

    def test_assignment_change_fences_native_execution(self):
        enqueue_item(project=self.project, title="Active")
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.settings.identity = None
        self.settings.save()
        with self.assertRaisesMessage(RunConflict, "assignment changed"):
            authorize(*lock_scope(run, run.item.claim_token))
