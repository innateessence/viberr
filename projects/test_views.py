from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from work_queue.services import claim_next, enqueue_item

from .models import Project


class ProjectViewTests(TestCase):
    def setUp(self):
        self.data = {
            "name": "Nightly",
            "repository_url": "https://github.com/example/vibearr",
            "base_branch": "develop",
        }
        self.url = reverse("project_list")

    def create_project(self):
        return Project.objects.create(**self.data)

    def submit_edit(self, project, **kwargs):
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        return self.client.post(
            url, {**self.data, "edit_version": edit_version}, **kwargs
        )

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def create_credential(self, name="GitHub work account"):
        credential = Credential(name=name, kind=Credential.Kind.TOKEN)
        credential.set_secret("private-token")
        credential.save()
        return credential

    def assert_invalid_field(self, field, value):
        self.data[field] = value
        response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, 200)
        self.assertIn(field, response.context["form"].errors)
        self.assertContains(response, "Please check your project details.")
        self.assertFalse(Project.objects.exists())

    def test_empty_list_explains_how_to_add_project(self):
        response = self.client.get(self.url)
        self.assertContains(response, "No projects yet.")
        self.assertContains(response, "Create project")

    def test_list_shows_project_details_and_edit_link(self):
        project = self.create_project()
        response = self.client.get(self.url)
        self.assertContains(response, project.name)
        self.assertContains(response, project.repository_url)
        self.assertContains(response, "<code>develop</code>")
        self.assertContains(response, f"Project #{project.pk}")
        self.assertContains(response, reverse("edit_project", args=[project.pk]))

    def test_blank_branch_displays_repository_default(self):
        self.data["base_branch"] = ""
        self.create_project()
        response = self.client.get(self.url)
        self.assertContains(response, "<code>Repository default</code>")

    def test_create_normalizes_repository_and_redirects(self):
        response = self.client.post(self.url, self.data, follow=True)
        self.assertRedirects(response, self.url)
        project = Project.objects.get()
        self.assertEqual(project.name, "Nightly")
        self.assertEqual(project.repository_url, self.data["repository_url"] + ".git")
        self.assertEqual(project.base_branch, "develop")
        self.assertContains(response, "Project created.")

    def test_base_branch_is_optional(self):
        del self.data["base_branch"]
        self.client.post(self.url, self.data)
        self.assertEqual(Project.objects.get().base_branch, "")

    def test_create_form_lists_credential_names_without_secrets(self):
        credential = self.create_credential()
        response = self.client.get(self.url)
        self.assertContains(response, 'name="credential"')
        option = f'<option value="{credential.pk}">{credential.name}</option>'
        self.assertContains(response, option, html=True)
        self.assertNotContains(response, "private-token")
        self.assertNotContains(response, credential.encrypted_payload)

    def test_create_assigns_selected_credential(self):
        credential = self.create_credential()
        self.data["credential"] = credential.pk
        response = self.client.post(self.url, self.data)
        self.assertRedirects(response, self.url)
        self.assertEqual(Project.objects.get().credential, credential)

    def test_create_without_credential_is_allowed(self):
        self.create_credential()
        self.client.post(self.url, self.data)
        self.assertIsNone(Project.objects.get().credential)

    def test_create_with_blank_credential_is_allowed(self):
        self.data["credential"] = ""
        self.client.post(self.url, self.data)
        self.assertIsNone(Project.objects.get().credential)

    def test_unknown_credential_is_rejected(self):
        self.assert_invalid_field("credential", 999)

    def test_invalid_form_preserves_selected_credential(self):
        credential = self.create_credential()
        self.data.update(credential=credential.pk, name="")
        response = self.client.post(self.url, self.data)
        option = f'<option value="{credential.pk}" selected>{credential.name}</option>'
        self.assertContains(response, option, html=True)
        self.assertFalse(Project.objects.exists())

    def test_edit_form_selects_saved_credential(self):
        project = self.create_project()
        project.credential = self.create_credential()
        project.save()
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertEqual(
            response.context["form"]["credential"].value(), project.credential_id
        )

    def test_edit_changes_credential(self):
        project = self.create_project()
        project.credential = self.create_credential()
        project.save()
        credential = self.create_credential("Other account")
        self.data["credential"] = credential.pk
        response = self.submit_edit(project)
        self.assertRedirects(response, self.url)
        project.refresh_from_db()
        self.assertEqual(project.credential, credential)

    def test_edit_clears_credential(self):
        project = self.create_project()
        project.credential = self.create_credential()
        project.save()
        self.data["credential"] = ""
        response = self.submit_edit(project)
        self.assertRedirects(response, self.url)
        project.refresh_from_db()
        self.assertIsNone(project.credential)

    def test_monitoring_controls_default_to_off(self):
        response = self.client.get(self.url)
        for field in ("monitored", "fix_issues"):
            with self.subTest(field=field):
                self.assertFalse(response.context["form"][field].value())
                self.assertContains(response, f'type="checkbox" name="{field}"')
        self.assertContains(
            response,
            "You can still submit manual tasks.",
        )
        self.assertContains(
            response,
            "Vibearr can open a pull request if the fix passes checks and the runner has publication access.",
        )

    def test_create_without_monitoring_controls_saves_unmonitored_project(self):
        self.client.post(self.url, self.data)
        project = Project.objects.get()
        self.assertIs(project.monitored, False)
        self.assertIs(project.fix_issues, False)

    def test_create_with_both_controls_enables_issue_monitoring(self):
        self.data.update(monitored="on", fix_issues="on")
        response = self.client.post(self.url, self.data)
        self.assertRedirects(response, self.url)
        self.assertTrue(Project.objects.get().issue_monitoring_enabled)

    def test_invalid_form_preserves_monitoring_controls(self):
        self.data.update(monitored="on", fix_issues="on", name="")
        response = self.client.post(self.url, self.data)
        self.assertTrue(response.context["form"]["monitored"].value())
        self.assertTrue(response.context["form"]["fix_issues"].value())
        self.assertFalse(Project.objects.exists())

    def test_list_shows_active_issue_monitoring(self):
        project = self.create_project()
        project.monitored = True
        project.fix_issues = True
        project.save()
        response = self.client.get(self.url)
        self.assertContains(
            response, '<span class="status-pill status-active">On</span>'
        )
        self.assertContains(response, "Fix issues on</span>")
        self.assertContains(response, "Last successful: Never")

    def test_list_shows_paused_issue_monitoring(self):
        self.create_project()
        response = self.client.get(self.url)
        self.assertContains(response, '<span class="status-pill">Off</span>')
        self.assertContains(response, "Fix issues off</span>")
        self.assertContains(response, "Paused</span>")

    def test_edit_form_shows_independent_monitoring_controls(self):
        project = self.create_project()
        project.fix_issues = True
        project.save()
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertFalse(response.context["form"]["monitored"].value())
        self.assertTrue(response.context["form"]["fix_issues"].value())

    def test_edit_enables_monitoring_without_enabling_fixes(self):
        project = self.create_project()
        self.data["monitored"] = "on"
        self.submit_edit(project)
        project.refresh_from_db()
        self.assertIs(project.monitored, True)
        self.assertIs(project.fix_issues, False)
        self.assertContains(self.client.get(self.url), "Paused</span>")

    def test_edit_pauses_monitoring_without_clearing_fix_issues(self):
        project = self.create_project()
        project.monitored = True
        project.fix_issues = True
        project.save()
        self.data["fix_issues"] = "on"
        self.submit_edit(project)
        project.refresh_from_db()
        self.assertIs(project.monitored, False)
        self.assertIs(project.fix_issues, True)
        self.assertContains(self.client.get(self.url), "Paused</span>")

    def test_blank_name_is_rejected(self):
        self.assert_invalid_field("name", "   ")

    def test_non_github_url_is_rejected(self):
        self.assert_invalid_field("repository_url", "https://example.com/owner/repo")

    def test_repository_subpage_is_rejected(self):
        url = "https://github.com/example/vibearr/issues"
        self.assert_invalid_field("repository_url", url)

    def test_invalid_branch_is_rejected(self):
        self.assert_invalid_field("base_branch", "feature/../main")

    def test_invalid_form_keeps_entered_values(self):
        self.data["base_branch"] = "bad branch"
        response = self.client.post(self.url, self.data)
        self.assertContains(response, 'value="Nightly"')
        self.assertContains(response, 'value="bad branch"')

    def test_edit_form_contains_saved_details(self):
        project = self.create_project()
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertContains(response, 'value="Nightly"')
        self.assertContains(response, 'value="develop"')
        self.assertContains(response, project.repository_url)
        edit_version = response.context["edit_version"]
        self.assertTrue(edit_version)
        self.assertContains(
            response,
            f'<input type="hidden" name="edit_version" value="{edit_version}">',
            html=True,
        )

    def test_edit_updates_existing_project(self):
        project = self.create_project()
        self.data.update(
            name="Renamed",
            base_branch="",
            repository_url="https://github.com/example/new",
        )
        response = self.submit_edit(project, follow=True)
        self.assertRedirects(response, self.url)
        project.refresh_from_db()
        self.assertEqual(project.name, "Renamed")
        self.assertEqual(project.repository_url, "https://github.com/example/new.git")
        self.assertEqual(project.base_branch, "")
        self.assertEqual(Project.objects.count(), 1)
        self.assertContains(response, "Project updated.")

    def test_invalid_edit_leaves_project_unchanged(self):
        project = self.create_project()
        self.data["base_branch"] = "bad branch"
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        response = self.client.post(url, {**self.data, "edit_version": edit_version})
        self.assertIn("base_branch", response.context["form"].errors)
        self.assertEqual(response.context["edit_version"], edit_version)
        project.refresh_from_db()
        self.assertEqual(project.base_branch, "develop")
        response = self.client.post(
            url, {**self.data, "edit_version": edit_version, "base_branch": "release"}
        )
        self.assertRedirects(response, self.url)
        project.refresh_from_db()
        self.assertEqual(project.base_branch, "release")

    def test_edit_without_version_reloads_project(self):
        project = self.create_project()
        url = reverse("edit_project", args=[project.pk])
        response = self.client.post(url, {**self.data, "name": "Changed"}, follow=True)
        self.assertRedirects(response, url)
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertEqual(project.name, "Nightly")

    def test_stale_edit_cannot_resume_paused_monitoring_or_change_overrides(self):
        project = Project.objects.create(**self.data, monitored=True, fix_issues=True)
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        self.assertRedirects(
            self.client.post(
                url, {**self.data, "edit_version": edit_version, "fix_issues": "on"}
            ),
            self.url,
        )
        saved_overrides = project.runner_settings.overrides
        stale_data = {
            **self.data,
            "edit_version": edit_version,
            "name": "Changed",
            "monitored": "on",
            "fix_issues": "on",
            "runner-factory_mode": "replace",
            "runner-factory": '{"enabled": false}',
        }
        response = self.client.post(url, stale_data, follow=True)
        self.assertRedirects(response, url)
        self.assertContains(response, "This project edit is out of date.")
        self.assertFalse(response.context["form"]["monitored"].value())
        self.assertNotEqual(response.context["edit_version"], edit_version)
        project.refresh_from_db()
        self.assertEqual(project.name, "Nightly")
        self.assertFalse(project.monitored)
        self.assertTrue(project.fix_issues)
        self.assertEqual(project.runner_settings.overrides, saved_overrides)

    def test_monitoring_change_without_timestamp_invalidates_edit_version(self):
        project = Project.objects.create(**self.data, monitored=True, fix_issues=True)
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(monitored=False)
        response = self.client.post(
            url,
            {
                **self.data,
                "edit_version": edit_version,
                "monitored": "on",
                "fix_issues": "on",
            },
            follow=True,
        )
        self.assertRedirects(response, url)
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertFalse(project.monitored)

    def test_monitoring_controls_are_read_only_in_django_admin(self):
        project = self.create_project()
        self.client.force_login(
            get_user_model().objects.create_superuser(username="admin")
        )
        url = reverse("admin:projects_project_change", args=[project.pk])
        response = self.client.get(url)
        fields = response.context["adminform"].form.fields
        self.assertNotIn("monitored", fields)
        self.assertNotIn("fix_issues", fields)

    def test_edit_preserves_claimed_checkout(self):
        project = self.create_project()
        item = enqueue_item(project=project, title="Work")
        claim_next()
        self.data["repository_url"] = "https://github.com/example/new"
        self.submit_edit(project)
        item.refresh_from_db()
        self.assertEqual(item.project_id, project.pk)
        self.assertEqual(item.repository_url, project.repository_url)

    def test_missing_edit_returns_not_found(self):
        response = self.client.get(reverse("edit_project", args=[999]))
        self.assertEqual(response.status_code, 404)

    def test_create_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post(self.url, self.data)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Project.objects.exists())

    def test_edit_requires_csrf(self):
        project = self.create_project()
        client = Client(enforce_csrf_checks=True)
        self.data["name"] = "Changed"
        url = reverse("edit_project", args=[project.pk])
        response = client.post(url, self.data)
        self.assertEqual(response.status_code, 403)
        project.refresh_from_db()
        self.assertEqual(project.name, "Nightly")

    def test_get_does_not_create_projects(self):
        self.client.get(self.url, self.data)
        self.assertFalse(Project.objects.exists())

    def test_unsupported_method_is_rejected(self):
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, 405)

    def test_project_name_is_escaped(self):
        self.data["name"] = "<script>alert('project')</script>"
        self.create_project()
        response = self.client.get(self.url)
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, self.data["name"])

    def test_created_project_is_available_in_queue(self):
        self.client.post(self.url, self.data)
        response = self.client.get(reverse("index"))
        project = Project.objects.get()
        self.assertContains(
            response, f'<option value="{project.pk}">{project}</option>', html=True
        )

    def test_queue_links_to_projects(self):
        response = self.client.get(reverse("index"))
        self.assertContains(response, f'href="{self.url}"')
        self.assertNotContains(response, reverse("admin:projects_project_add"))
