from unittest.mock import patch

from django.test import LiveServerTestCase, override_settings

from credentials.test_models import TEST_KEY
from projects.models import Project
from vibearr_runner.client import Client, ConflictError

from .auth import token_digest
from .configuration import shared_configuration
from .models import RunnerIdentity
from .settings_models import RunnerSettings
from .test_support import approve_test_project, provision_test_profile


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ConfigurationPagingTests(LiveServerTestCase):
    path = "/api/v1/runner/configuration/"

    def setUp(self):
        token = "fixture-configuration-token"
        self.runner = RunnerIdentity.objects.create(
            name="Paging fixture", token_digest=token_digest(token)
        )
        self.runner_client = Client(self.live_server_url, token)
        owner = provision_test_profile(self.runner)
        profiles = [owner]
        for number in range(1, 6):
            profiles.append(
                RunnerSettings.objects.create(
                    name=f"Paging profile {number}",
                    identity=self.runner,
                    enabled=True,
                    implementation_backend=owner.implementation_backend,
                    implementation_model=owner.implementation_model,
                    implementation_credential=owner.implementation_credential,
                    issue_credential=owner.issue_credential,
                    repository_credential=owner.repository_credential,
                )
            )
        self.instructions = ('Règle fixée 🧪 "example" \\ ' + "x" * 70) * 200
        RunnerSettings.objects.filter(
            pk__in=[profile.pk for profile in profiles]
        ).update(implementation_instructions=self.instructions)
        for number in range(10):
            project = Project.objects.create(
                name=f"Approved project {number}",
                repository_url=f"https://github.com/example/approved-{number}",
            )
            for profile in profiles:
                approve_test_project(project, profile)
        self.other_runner = RunnerIdentity.objects.create(
            name="Other fixture", token_digest=token_digest("other-fixture-token")
        )
        self.other_profile = provision_test_profile(self.other_runner)
        project = Project.objects.create(
            name="Foreign project", repository_url="https://github.com/example/foreign"
        )
        approve_test_project(project, self.other_profile)

    def test_large_snapshot_round_trips_over_http_with_only_approved_data(self):
        first = self.runner_client.request("GET", self.path)
        self.assertEqual(first["offset"], 0)
        self.assertGreater(first["size"], self.runner_client.max_bytes)

        expected = shared_configuration(self.runner)
        result = self.runner_client.configuration()
        self.assertEqual(result, expected)
        self.assertEqual(len(result["profiles"]), 6)
        for profile in result["profiles"]:
            self.assertNotEqual(
                profile["runner_configuration_id"], self.other_profile.pk
            )
            self.assertEqual(len(profile["projects"]), 10)
            self.assertEqual(
                profile["global"]["implementation_instructions"], self.instructions
            )
        self.assertNotIn("Foreign project", str(result))
        self.assertNotIn("managed-subscription-login", str(result))

    def test_configuration_change_between_real_http_requests_aborts_read(self):
        self.runner_client.max_bytes = 32768
        request = self.runner_client.request
        calls = []

        def request_then_reorder(*args, **kwargs):
            calls.append(kwargs.get("query", {}).copy())
            result = request(*args, **kwargs)
            RunnerSettings.objects.filter(identity=self.runner).update(priority=0)
            return result

        with patch.object(
            self.runner_client, "request", side_effect=request_then_reorder
        ):
            with self.assertRaises(ConflictError):
                self.runner_client.configuration()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], {"limit": 32768})
        self.assertEqual(calls[1]["limit"], 32768)
        self.assertGreater(calls[1]["offset"], 0)
