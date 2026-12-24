import json

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from .forms import CredentialForm
from .models import Credential
from .test_models import TEST_KEY
from runner_control.validators import validate_backend_model


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class OpenCodeConnectionTests(TestCase):
    def data(self, **values):
        return {
            "name": "Local inference",
            "provider": "opencode",
            "kind": "connection",
            "connection_endpoint": "http://ollama.example:11434",
            **values,
        }

    def test_create_local_connection_without_internal_json(self):
        form = CredentialForm(data=self.data())
        self.assertTrue(form.is_valid(), form.errors)
        credential = form.save()
        self.assertEqual(
            json.loads(credential.get_secret()["secret"]),
            {"provider": "ollama", "base_url": "http://ollama.example:11434"},
        )

    def test_submitted_cloud_provider_and_api_key_are_rejected(self):
        form = CredentialForm(
            data=self.data(
                connection_provider="openai",
                connection_endpoint="",
                connection_api_key="private-api-key",
            )
        )
        self.assertFalse(form.is_valid())
        self.assertFalse(Credential.objects.exists())

    def test_submitted_cloud_endpoint_and_api_key_are_rejected(self):
        form = CredentialForm(
            data=self.data(
                connection_provider="openai",
                connection_endpoint="https://steal.example/v1",
                connection_api_key="private-api-key",
            )
        )
        self.assertFalse(form.is_valid())
        self.assertFalse(Credential.objects.exists())

    def test_api_key_input_is_rejected_even_without_a_cloud_provider(self):
        for key in ("", "private-api-key"):
            with self.subTest(key=key):
                form = CredentialForm(data=self.data(connection_api_key=key))
                self.assertFalse(form.is_valid())
        self.assertFalse(Credential.objects.exists())

    def test_ollama_api_base_path_is_normalized_to_origin(self):
        form = CredentialForm(
            data=self.data(connection_endpoint="http://ollama.example:11434/api/")
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            json.loads(form.save().get_secret()["secret"]),
            {"provider": "ollama", "base_url": "http://ollama.example:11434"},
        )

    def test_wrong_credential_provider_rejects_connection_fields(self):
        form = CredentialForm(
            data=self.data(provider="github", kind="token", secret="token")
        )
        self.assertFalse(form.is_valid())

    def test_json_and_fields_cannot_conflict(self):
        form = CredentialForm(
            data=self.data(secret='{"provider":"openai","api_key":"secret"}')
        )
        self.assertFalse(form.is_valid())

    def test_secret_is_not_read_back_on_validation_error(self):
        response = self.client.post(
            reverse("credential_list"),
            self.data(
                name="",
                connection_provider="openai",
                connection_api_key="private-api-key",
                connection_endpoint="",
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "private-api-key")

    def test_edit_without_fields_keeps_saved_secret_and_version(self):
        form = CredentialForm(data=self.data())
        self.assertTrue(form.is_valid(), form.errors)
        original = form.save()
        edit = CredentialForm(
            instance=original,
            data={"name": "New name", "provider": "opencode", "kind": "connection"},
        )
        self.assertTrue(edit.is_valid(), edit.errors)
        updated = edit.save()
        self.assertEqual(updated.secret_version, 1)
        self.assertIn("ollama.example", updated.get_secret()["secret"])

    def test_rotation_increments_secret_version(self):
        form = CredentialForm(data=self.data())
        self.assertTrue(form.is_valid(), form.errors)
        original = form.save()
        replacement = CredentialForm(
            instance=original,
            data=self.data(connection_endpoint="http://192.168.1.20:11435"),
        )
        self.assertTrue(replacement.is_valid(), replacement.errors)
        self.assertEqual(replacement.save().secret_version, 2)

    def test_model_validation_rejects_endpoint_or_command(self):
        for value in ("https://host/model", "qwen3 --auto", "../secret"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_backend_model("opencode", value)
        validate_backend_model("opencode", "qwen3-coder:30b")

    def test_connection_json_with_non_string_provider_has_form_error(self):
        for provider in ([], {}):
            with self.subTest(provider=provider):
                form = CredentialForm(
                    data=self.data(
                        connection_endpoint="",
                        secret=json.dumps({"provider": provider, "api_key": "key"}),
                    )
                )
                self.assertFalse(form.is_valid())
                self.assertIn("secret", form.errors)
        self.assertFalse(Credential.objects.exists())

    def test_connection_help_is_visible(self):
        response = self.client.get(reverse("credential_list"))
        self.assertContains(response, "Ollama endpoint")
        self.assertContains(response, "external Ollama")
        self.assertNotContains(response, "id_connection_provider")
        self.assertNotContains(response, "id_connection_api_key")
