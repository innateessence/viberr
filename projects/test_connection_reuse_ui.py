from django.test import TestCase, override_settings
from django.urls import reverse

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from runner_control.models import RunnerIdentity
from runner_control.settings_models import RunnerSettings
from runner_control.test_multiple_runners import form_data
from runner_control.test_support import (
    approve_test_project,
    verify_fixture_subscription,
)

from .models import Project, ProjectMode


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ConnectionReuseUITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.github = Credential(name="Shared GitHub", kind=Credential.Kind.TOKEN)
        cls.github.set_secret("github-shared-ui-fixture-secret")
        cls.github.save()
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": cls.github}
        )
        account = Credential(
            name="Shared project review account",
            provider=Credential.Provider.CODEX,
            kind=Credential.Kind.LOGIN,
        )
        account.set_secret("managed-subscription-login")
        account.save()
        verify_fixture_subscription(account)
        cls.profile = RunnerSettings.objects.create(
            name="Team profile",
            identity=RunnerIdentity.objects.create(name="connection-reuse-ui"),
            implementation_backend=Credential.Provider.CODEX,
            implementation_model="gpt-5.4",
            review_model="gpt-5.4-mini",
            implementation_credential=account,
            issue_credential=cls.github,
        )
        cls.project, cls.other = [
            approve_test_project(
                Project.objects.create(
                    name=name,
                    repository_url=f"https://github.com/example/{name.lower()}.git",
                    github_repository_id=repository_id,
                    github_owner_id=10,
                    review_prs=True,
                ),
                cls.profile,
            )
            for repository_id, name in enumerate(("Library", "Charts"), start=11)
        ]

    def test_connection_shows_where_its_roles_are_selected(self):
        self.select_publication()
        RunnerSettings.objects.create(
            name="Read-only profile", issue_credential=self.github
        )
        response = self.client.get(reverse("credential_edit", args=[self.github.pk]))
        self.assertContains(response, "Settings · GitHub discovery")
        self.assertContains(response, "Team profile · source read and publication")
        self.assertContains(response, "Read-only profile · source read")
        self.assertNotContains(response, "github-shared-ui-fixture-secret")

    def select_publication(self):
        url = reverse("coding_runner_edit", args=[self.profile.pk])
        result = self.client.post(
            url, form_data(self.profile, repository_credential=self.github.pk)
        )
        self.assertRedirects(result, url)
        self.profile.refresh_from_db()

    def review_proposal(self):
        url = reverse("edit_project", args=[self.project.pk])
        edit = self.client.get(url)
        proposed = {
            "edit_version": edit.context["edit_version"],
            "name": self.project.name,
            "repository_url": self.project.repository_url,
            "mode": ProjectMode.CONTRIBUTE,
            "allowed_runners": [self.profile.pk],
            "review_prs": "on",
            "publish_reviews": "on",
        }
        return url, proposed, self.client.post(url, proposed)

    def test_project_reviews_each_role_and_confirms_only_the_selected_write(self):
        self.assertEqual(APISettings.objects.get(pk=1).github_credential, self.github)
        self.assertIsNone(self.profile.repository_credential_id)
        self.select_publication()
        self.assertEqual(self.profile.repository_credential, self.github)
        url, proposed, preview = self.review_proposal()
        self.assertContains(preview, "Review project access")
        summary = preview.context["access_review"]
        self.assertEqual(summary["import_name"], self.github.name)
        runner = summary["runners"][0]
        self.assertEqual(runner["source_name"], self.github.name)
        self.assertEqual(runner["publication_name"], self.github.name)
        self.assertEqual(summary["writes"], ["Post reviews on GitHub"])
        self.assertContains(preview, "Also selected for discovery or source reads")
        self.assertNotContains(preview, "github-shared-ui-fixture-secret")
        self.project.refresh_from_db()
        self.assertEqual(self.project.mode, ProjectMode.PRIVATE)
        self.assertFalse(self.project.publish_reviews)

        confirmed = self.client.post(
            url, {**proposed, "access_confirmation": summary["confirmation"]}
        )
        self.assertRedirects(confirmed, reverse("project_list"))
        self.project.refresh_from_db()
        self.assertEqual(self.project.mode, ProjectMode.CONTRIBUTE)
        self.assertTrue(self.project.publish_reviews)
        self.assertFalse(self.project.publish_prs or self.project.file_issues)
        self.other.refresh_from_db()
        self.assertEqual(self.other.mode, ProjectMode.PRIVATE)
        self.assertFalse(self.other.publish_reviews)
        self.assertIsNone(
            self.other.runner_approvals[str(self.profile.pk)]["publication"]
        )

    def test_review_explains_missing_and_reserved_publication(self):
        _, _, missing = self.review_proposal()
        self.assertContains(missing, "Review project access")
        self.assertContains(
            missing, "GitHub writes wait for an available Repository credential"
        )

        self.select_publication()
        Project.objects.filter(pk=self.other.pk).update(credential=self.github)
        _, _, reserved = self.review_proposal()
        self.assertContains(reserved, "Review project access")
        self.assertContains(
            reserved, "GitHub writes wait while the selected connection is reserved"
        )
        used_by = self.client.get(reverse("credential_edit", args=[self.github.pk]))
        self.assertContains(used_by, "Charts · reserved from publication")
