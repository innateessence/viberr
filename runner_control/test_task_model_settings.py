from cryptography.fernet import Fernet
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from credentials.models import Credential

from .settings_models import RunnerSettings
from .test_multiple_runners import form_data


class TaskModelMigrationTests(TransactionTestCase):
    def test_upgrade_preserves_configured_runner_and_defaults_task_models(self):
        before = [("runner_control", "0004_tokenbudget_weekly_drain")]
        after = [("runner_control", "0005_runnersettings_task_models")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        legacy = executor.loader.project_state(before).apps
        settings = legacy.get_model("runner_control", "RunnerSettings")
        identities = legacy.get_model("runner_control", "RunnerIdentity")
        identity = identities.objects.create(
            name="upgrade-runner", token_digest="a" * 64
        )
        schedule = legacy.get_model("runner_control", "RunnerSchedule").objects.create(
            name="Night shift"
        )
        budget = legacy.get_model("runner_control", "TokenBudget").objects.create(
            name="Weekly reserve"
        )
        saved = settings.objects.create(
            name="Configured runner",
            identity=identity,
            schedule=schedule,
            token_budget=budget,
            enabled=True,
            paused=True,
            implementation_backend="codex",
            implementation_model="gpt-6.2-sol",
            implementation_instructions="Verify the acceptance criteria.",
        )
        original_settings = settings.objects.values().get(pk=saved.pk)
        original_identity = identities.objects.values().get(pk=identity.pk)

        executor = MigrationExecutor(connection)
        executor.migrate(after)
        upgraded = executor.loader.project_state(after).apps
        settings = upgraded.get_model("runner_control", "RunnerSettings")
        identities = upgraded.get_model("runner_control", "RunnerIdentity")
        self.assertEqual(
            settings.objects.values().get(pk=saved.pk),
            {**original_settings, "review_model": "", "analysis_model": ""},
        )
        self.assertEqual(
            identities.objects.values().get(pk=identity.pk), original_identity
        )


class TaskModelSettingsTests(TestCase):
    def test_review_and_analysis_models_default_to_blank(self):
        saved = RunnerSettings.objects.create(implementation_model="fixture-model")
        saved.refresh_from_db()
        self.assertEqual(saved.implementation_model, "fixture-model")
        self.assertEqual(saved.review_model, "")
        self.assertEqual(saved.analysis_model, "")

    def test_acceptable_model_ids_for_supported_backends(self):
        for backend, review, analysis in (
            ("codex", "gpt-6.3-astra", "custom_model.v2"),
            ("claude", "claude-opus-5-5", "claude-sonnet-5-5"),
            ("opencode", "qwen3-coder:30b", "my-team/local-model:32b"),
            ("", "gpt-6.3-astra", "my-team/local-model:32b"),
        ):
            with self.subTest(backend=backend):
                RunnerSettings(
                    implementation_backend=backend,
                    implementation_model=review,
                    review_model=review,
                    analysis_model=analysis,
                ).full_clean()

    def test_model_validation_rejects_unsafe_ids_for_each_task(self):
        for model in (
            "https://example.com/model",
            "gpt model",
            "gpt-model\n",
            "--model=custom",
            "model;extra",
            "model\x00extra",
            "a" * 201,
        ):
            with self.subTest(model=model):
                with self.assertRaises(ValidationError) as error:
                    RunnerSettings(
                        implementation_model=model,
                        review_model=model,
                        analysis_model=model,
                    ).save()
                self.assertEqual(
                    set(error.exception.message_dict),
                    {"implementation_model", "review_model", "analysis_model"},
                )


class CodingRunnerTaskModelsViewTests(TestCase):
    def setUp(self):
        self.saved = RunnerSettings.objects.create(
            name="Staged runner",
            implementation_backend="codex",
            implementation_model="gpt-6.2-sol",
        )
        self.url = reverse("coding_runner_edit", args=[self.saved.pk])

    def test_turns_can_be_set_and_cleared_on_a_disabled_runner(self):
        for value, expected in (("3", 3), ("", None)):
            with self.subTest(value=value):
                data = form_data(self.saved, tasks_per_turn=value)
                self.assertRedirects(self.client.post(self.url, data), self.url)
                self.saved.refresh_from_db()
                self.assertEqual(self.saved.tasks_per_turn, expected)
                self.assertFalse(self.saved.enabled)

    def test_turns_reject_non_positive_and_non_integer_input(self):
        for value in ("0", "-1", "1.5", "2.0", "1e2", "abc"):
            with self.subTest(value=value):
                response = self.client.post(
                    self.url, form_data(self.saved, tasks_per_turn=value)
                )
                self.assertContains(response, "Enter a positive whole number.")
                self.assertContains(response, 'aria-invalid="true"')
                self.assertContains(response, 'id="id_runner-tasks_per_turn_errors"')
                self.assertIn("tasks_per_turn", response.context["runner_form"].errors)
        self.saved.refresh_from_db()
        self.assertIsNone(self.saved.tasks_per_turn)

    def test_turns_reject_integer_wider_than_storage(self):
        response = self.client.post(
            self.url, form_data(self.saved, tasks_per_turn=str(2**31))
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("tasks_per_turn", response.context["runner_form"].errors)
        self.saved.refresh_from_db()
        self.assertIsNone(self.saved.tasks_per_turn)

    def test_three_model_inputs_offer_native_suggestions_and_help(self):
        response = self.client.get(self.url)
        self.assertContains(response, '<datalist id="runner-claude-models">')
        for example, backend in (
            ("gpt-6.2-sol", "codex"),
            ("gpt-6.3-astra", "codex"),
            ("claude-sonnet-5-5", "claude"),
        ):
            self.assertContains(response, f'value="{example}" data-backend="{backend}"')
        self.assertNotContains(response, 'data-backend="opencode"')
        for field in ("implementation_model", "review_model", "analysis_model"):
            with self.subTest(field=field):
                self.assertContains(response, f'name="runner-{field}"', count=1)
                self.assertContains(
                    response, f'aria-describedby="id_runner-{field}_helptext"'
                )
                self.assertContains(response, f'id="id_runner-{field}_helptext"')
        self.assertContains(response, 'list="runner-claude-models"', count=3)
        self.assertContains(
            response, 'data-model-blank="Use implementation model"', count=2
        )
        self.assertContains(
            response,
            "Execution requires a qualified worker and a verified account connection.",
        )
        self.assertContains(
            response, "Leave blank to use the implementation model.", count=2
        )

    def test_disabled_runner_can_save_distinct_task_models(self):
        response = self.client.post(
            self.url,
            form_data(
                self.saved,
                review_model="gpt-6.3-astra",
                analysis_model="custom-model.v2",
            ),
        )
        self.assertRedirects(response, self.url)
        self.saved.refresh_from_db()
        self.assertEqual(self.saved.implementation_model, "gpt-6.2-sol")
        self.assertEqual(self.saved.review_model, "gpt-6.3-astra")
        self.assertEqual(self.saved.analysis_model, "custom-model.v2")
        self.assertFalse(self.saved.enabled)

    def test_omitted_fields_preserve_saved_models_and_blank_clears_independently(self):
        self.saved.review_model = "gpt-6.3-astra"
        self.saved.analysis_model = "other-model"
        self.saved.save()

        data = form_data(self.saved, name="Renamed staged runner")
        data.pop("runner-review_model")
        data.pop("runner-analysis_model")
        self.assertRedirects(self.client.post(self.url, data), self.url)
        self.saved.refresh_from_db()
        self.assertEqual(self.saved.name, "Renamed staged runner")
        self.assertEqual(self.saved.review_model, "gpt-6.3-astra")
        self.assertEqual(self.saved.analysis_model, "other-model")

        data["runner-analysis_model"] = ""
        self.assertRedirects(self.client.post(self.url, data), self.url)
        self.saved.refresh_from_db()
        self.assertEqual(self.saved.review_model, "gpt-6.3-astra")
        self.assertEqual(self.saved.analysis_model, "")

    def test_invalid_old_form_keeps_unsubmitted_saved_models_in_the_inputs(self):
        self.saved.review_model = "gpt-6.3-astra"
        self.saved.analysis_model = "other-model"
        self.saved.save()
        data = form_data(self.saved, name="")
        data.pop("runner-review_model")
        data.pop("runner-analysis_model")
        response = self.client.post(self.url, data)

        self.assertEqual(response.status_code, 200)
        form = response.context["runner_form"]
        self.assertIn("name", form.errors)
        self.assertEqual(form["review_model"].value(), "gpt-6.3-astra")
        self.assertEqual(form["analysis_model"].value(), "other-model")

    def test_post_rejects_models_from_incompatible_providers(self):
        for backend, implementation, review, analysis in (
            ("codex", "gpt-6.2-sol", "claude-sonnet-5-5", "qwen3-coder:30b"),
            ("claude", "claude-sonnet-5-5", "gpt-6.3-astra", "sonnet"),
        ):
            with self.subTest(backend=backend):
                response = self.client.post(
                    self.url,
                    form_data(
                        self.saved,
                        implementation_backend=backend,
                        implementation_model=implementation,
                        review_model=review,
                        analysis_model=analysis,
                    ),
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    set(response.context["runner_form"].errors),
                    {"review_model", "analysis_model"},
                )
        self.saved.refresh_from_db()
        self.assertEqual(self.saved.implementation_backend, "codex")
        self.assertEqual(self.saved.review_model, "")
        self.assertEqual(self.saved.analysis_model, "")

    @override_settings(VIBEARR_CREDENTIAL_KEY=Fernet.generate_key().decode())
    def test_switching_providers_requires_updating_populated_models(self):
        claude = Credential(name="Claude subscription", provider="claude", kind="login")
        codex = Credential(name="Codex subscription", provider="codex", kind="login")
        for credential in (claude, codex):
            credential.set_secret("managed-subscription-login")
            credential.save()
        self.saved.implementation_backend = "claude"
        self.saved.implementation_credential = claude
        self.saved.implementation_model = "claude-sonnet-5-5"
        self.saved.review_model = "claude-opus-5-5"
        self.saved.analysis_model = "claude-haiku-5-5"
        self.saved.save()

        data = form_data(
            self.saved,
            implementation_backend="codex",
            implementation_credential=codex.pk,
        )
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.context["runner_form"].errors),
            {"implementation_model", "review_model", "analysis_model"},
        )
        self.saved.refresh_from_db()
        self.assertEqual(self.saved.implementation_backend, "claude")
        self.assertEqual(self.saved.implementation_credential, claude)

        data.update(
            {
                "runner-implementation_model": "custom-model.v2",
                "runner-review_model": "gpt-6.3-astra",
                "runner-analysis_model": "",
            }
        )
        self.assertRedirects(self.client.post(self.url, data), self.url)
        self.saved.refresh_from_db()
        self.assertEqual(self.saved.implementation_backend, "codex")
        self.assertEqual(self.saved.implementation_credential, codex)
        self.assertEqual(self.saved.implementation_model, "custom-model.v2")
        self.assertEqual(self.saved.review_model, "gpt-6.3-astra")
        self.assertEqual(self.saved.analysis_model, "")

    def test_post_rejects_whitespace_and_cli_arguments(self):
        response = self.client.post(
            self.url,
            form_data(
                self.saved,
                implementation_model="gpt-6.2-sol ",
                review_model=" gpt-6.3-astra",
                analysis_model="--model=custom",
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.context["runner_form"].errors),
            {"implementation_model", "review_model", "analysis_model"},
        )
