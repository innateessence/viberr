import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from credentials.models import APISettings, Credential
from projects.models import Project

from .configuration import (
    configuration_document,
    effective_project_configuration,
    locked_configuration_snapshot,
)
from .models import RunnerIdentity
from .settings_forms import (
    ProjectRunnerSettingsForm,
    RunnerScheduleForm,
)
from .settings_models import ProjectRunnerSettings, RunnerSettings, RunnerSchedule
from .test_support import approve_test_project


class RunnerSettingsTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(
            name="Example", repository_url="https://github.com/example/repo"
        )

    def test_default_execution_is_disabled_and_release_gated(self):
        document = configuration_document()
        self.assertFalse(document["global"]["enabled"])
        self.assertFalse(document["execution_ready"])
        self.assertFalse(document["projects"][0]["structurally_valid"])

    def test_sync_interval_does_not_change_configuration_revision(self):
        original = configuration_document()
        APISettings.objects.create(auto_sync_interval_seconds=43200)
        updated = configuration_document()
        self.assertEqual(original, updated)

    def test_model_rejects_invalid_timezone(self):
        with self.assertRaises(ValidationError):
            RunnerSchedule(name="Invalid", timezone="Not/A_Timezone").full_clean()

    def test_model_rejects_stage_timeout_exceeding_task_timeout(self):
        with self.assertRaises(ValidationError):
            RunnerSettings(task_timeout_seconds=10).full_clean()

    def test_model_rejects_invalid_window_days(self):
        with self.assertRaises(ValidationError):
            RunnerSchedule(
                name="Invalid",
                windows=[{"days": [7], "start": "22:00", "end": "06:00"}],
            ).full_clean()

    def test_model_rejects_empty_object_windows(self):
        with self.assertRaisesMessage(ValidationError, "list of at most 32 windows"):
            RunnerSchedule(name="Invalid", windows={}).full_clean()

    def test_model_rejects_empty_object_commands(self):
        with self.assertRaisesMessage(ValidationError, "list of at most 100 commands"):
            RunnerSettings(setup_commands={}).full_clean()

    def test_model_rejects_empty_list_overrides(self):
        with self.assertRaisesMessage(ValidationError, "supported project override"):
            ProjectRunnerSettings(project=self.project, overrides=[]).save()
        self.assertFalse(ProjectRunnerSettings.objects.exists())
        self.assertEqual(
            configuration_document()["projects"][0]["project_id"], self.project.pk
        )

    def test_model_rejects_invalid_setup_commands_before_saving(self):
        saved = RunnerSettings.objects.get(pk=1)
        for value, message in (
            (None, "Enter a list of at most 100 commands."),
            (["echo \x00"], "Text cannot contain null characters."),
            (["echo \ud800"], "Enter valid Unicode text."),
        ):
            with (
                self.subTest(value=value),
                self.assertRaisesMessage(ValidationError, message),
            ):
                saved.setup_commands = value
                saved.save()
        saved.refresh_from_db()
        self.assertEqual(saved.setup_commands, [])

    def test_model_preserves_unicode_and_literal_escapes(self):
        commands = ["echo \U0001f600 \u00e9", r"echo \u0000"]
        saved = RunnerSettings.objects.get(pk=1)
        saved.setup_commands = commands
        saved.save()
        saved.refresh_from_db()
        self.assertEqual(saved.setup_commands, commands)

    def test_model_rejects_null_override_instructions(self):
        overrides = {
            "implementation_instructions": {
                "mode": "replace",
                "value": "research\x00instructions",
            }
        }
        with self.assertRaisesMessage(ValidationError, "null characters"):
            ProjectRunnerSettings(project=self.project, overrides=overrides).save()
        self.assertFalse(ProjectRunnerSettings.objects.exists())

    def test_model_rejects_unpaired_override_command_surrogates(self):
        overrides = {"setup_commands": {"mode": "replace", "value": ["echo \ud800"]}}
        with self.assertRaisesMessage(ValidationError, "valid Unicode text"):
            ProjectRunnerSettings(project=self.project, overrides=overrides).save()
        self.assertFalse(ProjectRunnerSettings.objects.exists())

    def test_project_post_rejects_unpaired_command_surrogates(self):
        response = self.client.post(
            "/projects/",
            {
                "name": "Invalid commands",
                "repository_url": "https://github.com/example/invalid",
                "runner-setup_commands_mode": "replace",
                "runner-setup_commands": json.dumps(["echo \ud800"]),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter valid Unicode text.")
        self.assertFalse(Project.objects.filter(name="Invalid commands").exists())

    def test_form_accepts_overnight_windows(self):
        form = RunnerScheduleForm(
            {
                "name": "Overnight",
                "timezone": "UTC",
                "schedule_mode": "windows",
                "windows": '[{"days":[0,1],"start":"22:00","end":"06:00"}]',
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_form_accepts_single_range_as_plain_form_data(self):
        form = RunnerScheduleForm(
            {
                "name": "Overnight",
                "timezone": "UTC",
                "schedule_mode": "windows",
                "windows-editor": "1",
                "windows-row": "10",
                "windows-10-days": "4",
                "windows-10-start": "22:00",
                "windows-10-end": "06:00",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.cleaned_data["windows"],
            [{"days": [4], "start": "22:00", "end": "06:00"}],
        )

    def test_override_inheritance_replace_and_clear(self):
        saved = RunnerSettings.objects.get(pk=1)
        saved.implementation_model = "global-model"
        saved.implementation_instructions = "global instructions"
        saved.save()
        overrides = {
            "implementation_model": {"mode": "replace", "value": "project-model"},
            "implementation_instructions": {"mode": "clear"},
        }
        ProjectRunnerSettings.objects.create(project=self.project, overrides=overrides)
        effective = effective_project_configuration(self.project)
        self.assertEqual(
            effective["effective"]["implementation_model"], "project-model"
        )
        self.assertEqual(effective["effective"]["implementation_instructions"], "")
        self.assertEqual(effective["sources"]["implementation_backend"], "global")

    def test_blank_project_inputs_inherit(self):
        form = ProjectRunnerSettingsForm({})
        self.assertTrue(form.is_valid(), form.errors)
        form.save(self.project)
        self.assertTrue(
            all(
                entry == {"mode": "inherit"}
                for entry in self.project.runner_settings.overrides.values()
            )
        )

    def test_replace_requires_value(self):
        form = ProjectRunnerSettingsForm(
            {"implementation_model_mode": "replace", "implementation_model": ""}
        )
        self.assertFalse(form.is_valid())
        self.assertIn("implementation_model", form.errors)

    def test_override_rejects_unknown_fields(self):
        with self.assertRaises(ValidationError):
            ProjectRunnerSettings(
                project=self.project,
                overrides={"enabled": {"mode": "replace", "value": True}},
            ).full_clean()

    def test_snapshot_rejects_stale_configuration_revision(self):
        original = configuration_document()["revision"]
        saved = RunnerSettings.objects.get(pk=1)
        saved.paused = True
        saved.save()
        with transaction.atomic(), self.assertRaises(ValidationError):
            locked_configuration_snapshot(self.project, original)

    def test_snapshot_rejects_missing_configuration(self):
        with transaction.atomic(), self.assertRaises(ValidationError):
            locked_configuration_snapshot(
                self.project, configuration_document()["revision"]
            )

    def test_selected_credentials_serialize_metadata_only(self):
        credential = Credential.objects.create(
            name="Selected",
            provider="github",
            kind="token",
            encrypted_payload="ciphertext-hidden",
        )
        saved = RunnerSettings.objects.get(pk=1)
        saved.issue_credential = credential
        saved.save()
        document = configuration_document()
        self.assertEqual(document["credentials"][0]["id"], credential.pk)
        self.assertNotIn("encrypted_payload", str(document))
        self.assertNotIn("ciphertext-hidden", str(document))

    def test_project_create_accepts_runner_overrides(self):
        response = self.client.post(
            "/projects/",
            {
                "name": "New",
                "repository_url": "https://github.com/example/new",
                "runner-implementation_model_mode": "replace",
                "runner-implementation_model": "project-model",
            },
        )
        self.assertEqual(response.status_code, 302)
        project = Project.objects.get(name="New")
        self.assertEqual(
            project.runner_settings.overrides["implementation_model"]["value"],
            "project-model",
        )

    def test_settings_page_shows_runner_controls(self):
        response = self.client.get("/coding-runners/1/")
        self.assertContains(response, "Code runner")
        self.assertContains(response, 'id="token-budgets"')
        self.assertContains(response, 'name="runner-tasks_per_turn"')
        self.assertContains(response, 'placeholder="Disabled"')
        self.assertContains(response, "Leave blank for unlimited work while eligible.")
        self.assertContains(response, "The former task cap per window was removed.")
        self.assertNotContains(response, 'name="runner-identity"')
        self.assertContains(response, "Enabling can start eligible work.")
        self.assertContains(
            response,
            "Leave disabled until the worker, connection and model pass acceptance.",
        )
        self.assertContains(response, "Queue polling interval (seconds)")
        self.assertContains(
            response, "GitHub discovery uses its own interval in Settings."
        )

    def test_settings_post_does_not_modify_import_settings(self):
        APISettings.objects.create(auto_sync_interval_seconds=43200)
        response = self.client.post(
            "/coding-runners/1/",
            {
                "runner-name": "Default runner",
                "runner-schedule": 1,
                "runner-paused": "on",
                "runner-polling_interval_seconds": 60,
                "runner-tasks_per_turn": 1,
                "runner-minimum_remaining_usage_percent": 40,
                "runner-workspace_retention_days": 14,
                "runner-plan_retention_days": 90,
                "runner-log_retention_days": 30,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(RunnerSettings.objects.get(pk=1).paused)
        self.assertEqual(
            APISettings.objects.get(pk=1).auto_sync_interval_seconds, 43200
        )


class CodeRunnerOrderViewTests(TestCase):
    def setUp(self):
        runner = RunnerIdentity.objects.create(name="synthetic-machine-name")
        self.default = RunnerSettings.objects.get(pk=1)
        self.default.identity = runner
        self.default.priority = 0
        self.default.save()
        self.second = RunnerSettings.objects.create(name="Build", priority=1)
        self.third = RunnerSettings.objects.create(
            name="Review", priority=2, tasks_per_turn=4
        )
        self.index_url = reverse("coding_runner_list")
        self.reorder_url = reverse("coding_runner_reorder")
        self.original = f"{self.default.pk},{self.second.pk},{self.third.pk}"

    def order(self):
        return list(
            RunnerSettings.objects.order_by("priority", "pk").values_list(
                "pk", flat=True
            )
        )

    def test_list_shows_priority_turns_and_labels_without_machine_identity(self):
        response = self.client.get(self.index_url)
        self.assertEqual(
            [row["pk"] for row in response.context["runners"]], self.order()
        )
        self.assertContains(response, 'aria-label="Runners in priority order"')
        self.assertContains(response, 'aria-label="Move Build up"')
        self.assertContains(response, "<span>4</span>", html=True)
        self.assertNotContains(response, "synthetic-machine-name")
        response = self.client.get(
            reverse("coding_runner_edit", args=[self.default.pk])
        )
        self.assertNotContains(response, "synthetic-machine-name")
        self.assertContains(response, reverse("runner_system") + "#runner-gates")

    def test_priority_list_reads_profiles_and_projects_in_constant_queries(self):
        with CaptureQueriesContext(connection) as baseline:
            self.client.get(self.index_url)
        for number in range(8):
            RunnerSettings.objects.create(name=f"Saved profile {number}")
            Project.objects.create(
                name=f"Project {number}",
                repository_url=f"https://github.com/example/preview-{number}",
            )
        with self.assertNumQueries(len(baseline)) as queries:
            response = self.client.get(self.index_url)
        self.assertContains(response, "Saved profile 7")
        self.assertFalse(any("FOR UPDATE" in query["sql"] for query in queries))

    def test_move_and_drag_save_order_without_changing_turns(self):
        response = self.client.post(
            self.reorder_url,
            {"expected_order": self.original, "move": f"{self.third.pk}:up"},
            follow=True,
        )
        self.assertContains(response, "Priority order saved. Runner is now 2 of 3.")
        self.assertEqual(self.order(), [self.default.pk, self.third.pk, self.second.pk])
        response = self.client.post(
            self.reorder_url,
            {
                "expected_order": ",".join(map(str, self.order())),
                "order": f"{self.second.pk},{self.third.pk},{self.default.pk}",
                "moved": self.second.pk,
            },
            follow=True,
        )
        self.assertContains(response, "Priority order saved. Runner is now 1 of 3.")
        self.assertEqual(self.order(), [self.second.pk, self.third.pk, self.default.pk])
        self.third.refresh_from_db()
        self.assertEqual(self.third.tasks_per_turn, 4)

    def test_rejects_stale_order_and_renders_current_list(self):
        self.client.post(
            self.reorder_url,
            {"expected_order": self.original, "move": f"{self.third.pk}:up"},
        )
        response = self.client.post(
            self.reorder_url,
            {"expected_order": self.original, "move": f"{self.default.pk}:down"},
        )
        self.assertContains(response, "The runner list changed", status_code=409)
        self.assertEqual(self.order(), [self.default.pk, self.third.pk, self.second.pk])
        self.assertEqual(
            response.context["expected_order"], ",".join(map(str, self.order()))
        )

    def test_rejects_invalid_moves_without_changes(self):
        for invalid in (
            {"move": f"{self.default.pk}:up"},
            {"move": "90000:down"},
            {"move": f"{self.second.pk}:left"},
            {
                "order": f"{self.default.pk},{self.second.pk},90000",
                "moved": self.second.pk,
            },
            {
                "order": f"{self.default.pk},{self.second.pk},{self.second.pk}",
                "moved": self.second.pk,
            },
        ):
            with self.subTest(invalid=invalid):
                response = self.client.post(
                    self.reorder_url, {"expected_order": self.original, **invalid}
                )
                self.assertContains(response, "Invalid priority order", status_code=400)
                self.assertEqual(
                    self.order(), [self.default.pk, self.second.pk, self.third.pk]
                )

    def test_reorder_requires_post_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(self.reorder_url).status_code, 405)
        self.assertEqual(client.post(self.reorder_url).status_code, 403)


class ConfiguredProjectMixin:
    profile_id = 1

    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(
            name="Configured",
            repository_url="https://github.com/example/configured",
            require_independent_review=False,
        )
        self.github = Credential.objects.create(
            name="Repository",
            provider="github",
            kind="token",
            encrypted_payload="encrypted-reference",
        )
        self.source_read = Credential.objects.create(
            name="Source read",
            provider="github",
            kind="token",
            encrypted_payload="source-encrypted-reference",
        )
        self.backend = Credential(
            name="Backend",
            provider="codex",
            kind="login",
            encrypted_payload="backend-encrypted-reference",
        )
        Credential.objects.bulk_create([self.backend])
        from .test_support import verify_fixture_subscription

        verify_fixture_subscription(self.backend)
        saved = RunnerSettings.objects.get(pk=self.profile_id)
        saved.implementation_backend = "codex"
        saved.implementation_model = "implementation-model"
        saved.implementation_credential = self.backend
        saved.issue_credential = self.source_read
        saved.repository_credential = self.github
        saved.validation_commands = ["python -m unittest"]
        saved.save()

    def approve_configured_project(self):
        saved = RunnerSettings.objects.get(pk=1)
        if saved.identity_id is None:
            saved.identity = RunnerIdentity.objects.create(
                name="fixture-owner", token_digest="f" * 64
            )
            saved.save(update_fields=["identity"])
        approve_test_project(self.project, saved, publish_prs=True)
        return saved


class ConfiguredProjectTestCase(ConfiguredProjectMixin, TestCase):
    pass


class ConfigurationWriteConcurrencyTests(ConfiguredProjectMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.approve_configured_project()

    def test_schedule_write_waits_for_claim_snapshot(self):
        def writer():
            saved = RunnerSchedule.objects.get(pk=1)
            saved.timezone = "Europe/London"
            saved.save()

        snapshot = self.assert_write_waits_for_snapshot(writer)
        self.assertEqual(snapshot["global"]["timezone"], "UTC")
        self.assertEqual(
            configuration_document()["global"]["timezone"], "Europe/London"
        )

    def assert_write_waits_for_snapshot(self, writer):
        started = Event()

        def write_configuration():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                started.set()
                writer()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                revision, snapshot = locked_configuration_snapshot(
                    self.project, configuration_document()["revision"]
                )
                pending = pool.submit(write_configuration)
                self.assertTrue(started.wait(timeout=5))
                with self.assertRaises(TimeoutError):
                    pending.result(timeout=0.2)
                self.assertEqual(configuration_document()["revision"], revision)
            pending.result(timeout=5)
        self.assertNotEqual(configuration_document()["revision"], revision)
        return snapshot

    def test_global_write_waits_for_claim_snapshot(self):
        def writer():
            saved = RunnerSettings.objects.get(pk=1)
            saved.implementation_model = "future-model"
            saved.save()

        snapshot = self.assert_write_waits_for_snapshot(writer)
        self.assertEqual(
            snapshot["effective"]["implementation_model"], "implementation-model"
        )
        self.assertEqual(
            configuration_document()["global"]["implementation_model"], "future-model"
        )

    def test_override_write_waits_for_claim_snapshot(self):
        def writer():
            ProjectRunnerSettings.objects.create(
                project=self.project,
                overrides={
                    "implementation_model": {"mode": "replace", "value": "future-model"}
                },
            )

        snapshot = self.assert_write_waits_for_snapshot(writer)
        self.assertEqual(
            snapshot["effective"]["implementation_model"], "implementation-model"
        )
        effective = effective_project_configuration(self.project)
        self.assertEqual(effective["effective"]["implementation_model"], "future-model")

    def test_project_write_waits_for_claim_snapshot(self):
        def writer():
            project = Project.objects.get(pk=self.project.pk)
            project.base_branch = "future-branch"
            project.save()

        snapshot = self.assert_write_waits_for_snapshot(writer)
        self.assertEqual(snapshot["base_branch"], "")
        self.assertEqual(
            configuration_document()["projects"][0]["base_branch"], "future-branch"
        )

    def test_credential_rotation_waits_for_claim_snapshot(self):
        def writer():
            credential = Credential.objects.get(pk=self.github.pk)
            credential.encrypted_payload = "future-encrypted-reference"
            credential.save()

        snapshot = self.assert_write_waits_for_snapshot(writer)
        self.assertEqual(
            snapshot["effective"]["repository_credential_id"], self.github.pk
        )
        self.assertEqual(
            Credential.objects.get(pk=self.github.pk).encrypted_payload,
            "future-encrypted-reference",
        )


class EffectiveConfigurationTests(ConfiguredProjectTestCase):
    def test_snapshot_preserves_task_settings_after_edits(self):
        self.approve_configured_project()
        with transaction.atomic():
            revision, snapshot = locked_configuration_snapshot(
                self.project, configuration_document()["revision"]
            )
        saved = RunnerSettings.objects.get(pk=1)
        saved.implementation_model = "next-model"
        saved.paused = True
        saved.save()
        self.assertEqual(
            snapshot["effective"]["implementation_model"], "implementation-model"
        )
        self.assertFalse(snapshot["global"]["paused"])
        self.assertNotEqual(revision, configuration_document()["revision"])
        self.assertTrue(configuration_document()["global"]["paused"])

    def test_inventory_includes_project_only_accounts(self):
        other = Credential(
            name="Project backend",
            provider="claude",
            kind="login",
            encrypted_payload="other-encrypted-reference",
        )
        Credential.objects.bulk_create([other])
        from .test_support import verify_fixture_subscription

        verify_fixture_subscription(other)
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                "implementation_backend": {"mode": "replace", "value": "claude"},
                "implementation_credential_id": {"mode": "replace", "value": other.pk},
                "implementation_model": {
                    "mode": "replace",
                    "value": "claude-sonnet-5-5",
                },
            },
        )
        self.approve_configured_project()
        accounts = configuration_document()["accounts"]
        self.assertIn(
            {
                "backend": "claude",
                "credential_id": other.pk,
                "project_ids": [self.project.pk],
                "token_budget": {
                    "weekly": {"reserve": None, "drains": []},
                    "five_hour": {"reserve": None, "drains": []},
                },
                "budget_conflict": False,
                "subscription_verified": True,
            },
            accounts,
        )
        self.assertNotIn(
            self.backend.pk, {entry["credential_id"] for entry in accounts}
        )

    def test_structural_validity_does_not_establish_execution_readiness(self):
        document = configuration_document()
        self.assertTrue(document["projects"][0]["structurally_valid"])
        self.assertFalse(document["execution_ready"])
        self.assertFalse(document["projects"][0]["execution_ready"])

    def test_missing_override_credential_fails_closed(self):
        other = Credential.objects.create(
            name="Temporary",
            provider="github",
            kind="token",
            encrypted_payload="temporary-encrypted-reference",
        )
        reference = other.pk
        other.delete()
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={"issue_credential_id": {"mode": "replace", "value": reference}},
        )
        errors = effective_project_configuration(self.project)["errors"]
        self.assertTrue(any(error["code"] == "missing_credential" for error in errors))

    def test_unselected_credential_changes_do_not_change_revision(self):
        original = configuration_document()["revision"]
        Credential.objects.create(
            name="Unrelated",
            provider="github",
            kind="token",
            encrypted_payload="unrelated-reference",
        )
        self.assertEqual(original, configuration_document()["revision"])

    def test_credential_rotation_changes_revision_without_secret_serialization(self):
        original = configuration_document()["revision"]
        self.github.encrypted_payload = "rotated-ciphertext"
        self.github.save()
        document = configuration_document()
        self.assertNotEqual(original, document["revision"])
        self.assertNotIn("rotated-ciphertext", str(document))
