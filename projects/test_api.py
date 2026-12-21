import json

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from runner_control.models import RunnerIdentity
from runner_control.settings_models import RunnerSettings
from runner_control.test_support import approve_test_project, provision_test_profile

from .models import Project, ProjectMode, ValidationChecks


@override_settings(VIBEARR_API_TOKEN="test-token")
class ProjectAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = Project.objects.create(
            name="Example",
            repository_url="https://github.com/example/repo",
            base_branch="develop",
        )

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token"

    def post(self, name, data):
        url = reverse(name)
        body = json.dumps(data)
        return self.client.post(url, body, content_type="application/json")

    def test_project_listing_requires_a_token(self):
        response = Client().get(reverse("api_projects"))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Bearer")

    def test_browser_session_does_not_grant_api_access(self):
        user = get_user_model().objects.create_user(username="browser")
        browser = Client()
        browser.force_login(user)
        response = browser.get(reverse("api_projects"))
        self.assertEqual(response.status_code, 401)

    def test_wrong_token_is_rejected(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer wrong-token"
        response = self.client.get(reverse("api_projects"))
        self.assertEqual(response.status_code, 401)

    def test_wrong_authentication_scheme_is_rejected(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Basic test-token"
        response = self.client.get(reverse("api_projects"))
        self.assertEqual(response.status_code, 401)

    def test_malformed_authorization_is_rejected(self):
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer test-token extra"
        response = self.client.get(reverse("api_projects"))
        self.assertEqual(response.status_code, 401)

    @override_settings(VIBEARR_API_TOKEN="")
    def test_missing_server_token_disables_api(self):
        response = self.client.get(reverse("api_projects"))
        self.assertEqual(response.status_code, 503)

    def test_project_listing_includes_checkout_settings(self):
        expected = {
            "id": self.project.pk,
            "name": "Example",
            "repository_url": "https://github.com/example/repo.git",
            "fork_url": None,
            "base_branch": "develop",
            "autonomous": False,
            "monitored": False,
            "mode": ProjectMode.OBSERVE,
            "fix_issues": False,
            "require_independent_review": True,
            "publish_prs": False,
            "review_prs": False,
            "publish_reviews": False,
            "analyze_project": False,
            "file_issues": False,
            "validation_profile": None,
            "max_open_prs": 1,
            "github_repository_id": None,
            "github_owner_id": None,
            "permitted_author_ids": [],
            "enabled_at": None,
            "backfill_issues": False,
        }
        response = self.client.get(reverse("api_projects"))
        self.assertEqual(response.json()["projects"], [expected])

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_project_listing_distinguishes_analysis_filing_from_issue_monitoring(self):
        profile = provision_test_profile(
            RunnerIdentity.objects.create(name="analysis-api-profile")
        )
        self.project.monitored = True
        self.project.analyze_project = True
        approve_test_project(self.project, profile, file_issues=True)
        project = self.client.get(reverse("api_projects")).json()["projects"][0]
        self.assertEqual(project["mode"], ProjectMode.CONTRIBUTE)
        self.assertIs(project["analyze_project"], True)
        self.assertIs(project["file_issues"], True)
        self.assertIs(project["fix_issues"], False)
        self.assertIs(project["require_independent_review"], False)
        self.assertIs(project["autonomous"], False)

    def test_project_listing_exposes_fork_url_and_keeps_fork_identity_private(self):
        self.project.fork_url = "https://github.com/member/repo/"
        self.project.save()
        Project.objects.filter(pk=self.project.pk).update(
            github_fork_repository_id=99, github_fork_owner_id=42
        )
        row = self.client.get(reverse("api_projects")).json()["projects"][0]
        self.assertEqual(row["repository_url"], "https://github.com/example/repo.git")
        self.assertEqual(row["fork_url"], "https://github.com/member/repo.git")
        self.assertNotIn("github_fork_repository_id", row)
        self.assertNotIn("github_fork_owner_id", row)
        self.assertNotIn("github_fork_authority_version", row)

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_project_listing_withholds_fork_url_containing_selected_credentials(self):
        credential = Credential(name="Publication", provider="github", kind="token")
        credential.set_secret("private-token")
        credential.save()
        saved = RunnerSettings.objects.get(pk=1)
        saved.repository_credential = credential
        saved.save()
        self.project.fork_url = "https://github.com/member/private-token"
        self.project.save()
        response = self.client.get(reverse("api_projects"))
        self.assertNotContains(response, "private-token")
        self.assertIsNone(response.json()["projects"][0]["fork_url"])

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_project_listing_withholds_fork_urls_containing_import_only_credentials(
        self,
    ):
        local = Credential(name="Project import", provider="github", kind="token")
        local.set_secret("private-project-import")
        local.save()
        default = Credential(name="Default import", provider="github", kind="token")
        default.set_secret("private-default-import")
        default.save()
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": default}
        )
        self.project.credential = local
        self.project.fork_url = "https://github.com/member/private-project-import"
        self.project.save()
        Project.objects.create(
            name="Second project",
            repository_url="https://github.com/example/second",
            fork_url="https://github.com/member/private-default-import",
        )
        response = self.client.get(reverse("api_projects"))
        self.assertNotContains(response, "private-project-import")
        self.assertNotContains(response, "private-default-import")
        self.assertEqual(
            [row["fork_url"] for row in response.json()["projects"]], [None, None]
        )

    def test_project_listing_exposes_explicit_checks(self):
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save()
        unsupported = Project.objects.create(
            name="Unsupported",
            repository_url="https://github.com/example/unsupported",
            validation_profile=ValidationChecks.UNSUPPORTED,
        )
        response = self.client.get(reverse("api_projects"))
        projects = {
            row["id"]: row["validation_profile"] for row in response.json()["projects"]
        }
        self.assertEqual(
            projects,
            {
                self.project.pk: ValidationChecks.STDLIB,
                unsupported.pk: ValidationChecks.UNSUPPORTED,
            },
        )

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_project_listing_includes_monitoring_switches_and_legacy_value(self):
        profile = provision_test_profile(
            RunnerIdentity.objects.create(name="review-api-profile")
        )
        self.project.monitored = True
        self.project.review_prs = True
        approve_test_project(self.project, profile, publish_reviews=True)
        project = self.client.get(reverse("api_projects")).json()["projects"][0]
        self.assertIs(project["monitored"], True)
        self.assertIs(project["fix_issues"], False)
        self.assertIs(project["review_prs"], True)
        self.assertIs(project["publish_reviews"], True)
        self.assertIs(project["publish_prs"], False)
        self.assertIs(project["autonomous"], False)
        self.assertNotIn("runner_approvals", project)
        approve_test_project(
            self.project, profile, publish_prs=True, publish_reviews=True
        )
        response = self.client.get(reverse("api_projects"))
        self.assertIs(response.json()["projects"][0]["autonomous"], True)
        self.assertIs(response.json()["projects"][0]["publish_prs"], True)

    def test_project_listing_requires_get(self):
        response = self.post("api_projects", {})
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "GET")
