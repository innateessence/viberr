from unittest.mock import patch

from django.test import LiveServerTestCase, override_settings

from credentials.test_models import TEST_KEY
from projects.models import Project
from viberr_runner.client import Client, ConflictError

from .auth import token_digest
from .configuration import shared_configuration
from .models import RunnerIdentity
from .settings_models import ProjectRunnerSettings, RunnerSettings
from .test_support import approve_test_project, provision_test_profile


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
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

    def test_unsafe_instruction_urls_are_removed_before_shared_paging_and_revision(
        self,
    ):
        token = "qJ15t7Gv39x6fM2nw"
        url = f"https://docs.python.org/3/{token}"
        profile = (
            RunnerSettings.objects.filter(identity=self.runner).order_by("pk").first()
        )
        profile.implementation_instructions = f"Use {url}."
        profile.save(update_fields=["implementation_instructions"])
        inherited, overridden, healthy = list(
            Project.objects.filter(name__startswith="Approved project").order_by("pk")[
                :3
            ]
        )
        safe_instructions = "Consult https://docs.python.org/3/library/pathlib.html."
        for project, instructions in (
            (overridden, f"See {url}/specific."),
            (healthy, safe_instructions),
        ):
            ProjectRunnerSettings.objects.create(
                project=project,
                overrides={
                    "implementation_instructions": {
                        "mode": "replace",
                        "value": instructions,
                    }
                },
            )
        before = shared_configuration(self.runner)
        self.assertIn(token, str(before))
        self.runner_client.max_bytes = 524288
        with self.settings(VIBERR_API_TOKEN=token):
            expected = shared_configuration(self.runner)
            first = self.runner_client.request(
                "GET", self.path, query={"limit": 524288}
            )
            self.assertEqual(first["offset"], 0)
            result = self.runner_client.configuration()
            self.assertEqual(result, expected)
            self.assertNotEqual(result["revision"], before["revision"])
            self.assertNotIn(token, str(result))
            self.assertNotIn("documentation_urls", str(result))
        before_profiles = {
            entry["runner_configuration_id"]: entry for entry in before["profiles"]
        }
        profiles = {
            entry["runner_configuration_id"]: entry for entry in result["profiles"]
        }
        guarded = profiles[profile.pk]
        self.assertEqual(guarded["global"]["implementation_instructions"], "")
        projects = {entry["project_id"]: entry for entry in guarded["projects"]}
        original = {
            entry["project_id"]: entry
            for entry in before_profiles[profile.pk]["projects"]
        }
        self.assertEqual(projects[healthy.pk], original[healthy.pk])
        self.assertEqual(
            projects[healthy.pk]["effective"]["implementation_instructions"],
            safe_instructions,
        )
        for project in (inherited, overridden):
            affected = projects[project.pk]
            self.assertFalse(affected["native_dispatch_available"])
            self.assertEqual(affected["effective"]["implementation_instructions"], "")
            self.assertIn(
                "unsafe_documentation_instructions",
                {error["code"] for error in affected["errors"]},
            )
            for workflow in ("review", "analysis", "triage"):
                field = f"{workflow}_dispatch_available"
                self.assertEqual(affected[field], original[project.pk][field])
        unrelated = next(key for key in profiles if key != profile.pk)
        self.assertEqual(
            profiles[unrelated]["global"]["implementation_instructions"],
            self.instructions,
        )
