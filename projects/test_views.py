from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from runner_control.models import RunnerIdentity
from runner_control.settings_models import RunnerSettings
from runner_control.test_findings import completed_review, finding
from work_queue.models import QueueItem
from work_queue.services import (
    claim_next,
    enqueue_item,
    import_issue,
    source_wait_reason,
)
from work_queue.test_fixtures import assess_issue
from work_queue.test_review_queue import pull, review_project
from work_queue.test_selection import source_issue

from .models import MAX_OPEN_PRS, Project, ProjectMode, ValidationChecks


class ProjectViewTests(TestCase):
    def setUp(self):
        self.data = {
            "name": "Nightly",
            "repository_url": "https://github.com/example/viberr",
            "base_branch": "develop",
        }
        self.url = reverse("project_list")

    def create_project(self):
        return Project.objects.create(**self.data)

    def create_with_reviewed_access(self, **settings):
        data = {**self.data, **settings}
        review = self.client.post(self.url, data)
        self.assertContains(review, "Review project access")
        self.assertFalse(Project.objects.exists())
        return self.client.post(
            self.url,
            {
                **data,
                "access_confirmation": review.context["access_review"]["confirmation"],
            },
            follow=True,
        )

    def submit_edit(self, project, **kwargs):
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        return self.client.post(
            url, {**self.data, "edit_version": edit_version}, **kwargs
        )

    def monitoring_data(self, project, state):
        rows = self.client.get(self.url).context["projects"]
        row = next(row for row in rows if row.pk == project.pk)
        return {"monitored": state, "edit_version": row.edit_version}

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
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
        self.assertEqual(project.max_open_prs, 1)
        self.assertEqual(project.validation_profile, ValidationChecks.UNSUPPORTED)
        self.assertContains(response, "Project created.")

    def test_fork_control_is_optional_and_distinguishes_upstream_from_fork(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'name="fork_url"', count=1)
        self.assertContains(response, "Upstream GitHub repository URL")
        self.assertEqual(response.context["form"]["fork_url"].value(), "")
        self.data.update(
            fork_url="https://github.com/member/viberr/",
            github_fork_repository_id="99",
            github_fork_owner_id="42",
        )
        response = self.client.post(self.url, self.data, follow=True)
        self.assertRedirects(response, self.url)
        project = Project.objects.get()
        self.assertEqual(project.fork_url, "https://github.com/member/viberr.git")
        self.assertIsNone(project.github_fork_repository_id)
        self.assertIsNone(project.github_fork_owner_id)
        self.assertContains(response, f'Upstream <a href="{project.repository_url}"')
        self.assertContains(response, f'Fork <a href="{project.fork_url}"')

    def test_invalid_fork_is_withheld_and_resubmission_cannot_clear_saved_fork(self):
        project = Project.objects.create(
            **self.data, fork_url="https://github.com/member/viberr.git"
        )
        self.data["fork_url"] = "https://embedded-secret@github.com/member/viberr"
        response = self.submit_edit(project)
        self.assertIn("fork_url", response.context["form"].errors)
        self.assertNotContains(response, "embedded-secret")
        self.data["fork_url"] = response.context["form"]["fork_url"].value()
        self.assertTrue(self.data["fork_url"])
        response = self.submit_edit(project)
        self.assertIn("fork_url", response.context["form"].errors)
        project.refresh_from_db()
        self.assertEqual(project.fork_url, "https://github.com/member/viberr.git")

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_credential_content_in_fork_url_remains_withheld_after_deselection(self):
        credential = self.create_credential()
        saved = RunnerSettings.objects.get(pk=1)
        saved.repository_credential = credential
        saved.save()
        project = Project.objects.create(
            **self.data, fork_url="https://github.com/member/private-token.git"
        )
        for url in (self.url, reverse("edit_project", args=[project.pk])):
            with self.subTest(url=url):
                self.assertNotContains(self.client.get(url), "private-token")
        saved.repository_credential = None
        saved.save()
        response = self.client.get(self.url)
        self.assertNotContains(response, "private-token")
        self.assertContains(response, "Fork URL unavailable")
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertNotContains(response, "private-token")
        self.assertContains(response, "The saved fork URL is unavailable.")
        response = self.client.post(
            self.url, {**self.data, "fork_url": project.fork_url}
        )
        self.assertNotContains(response, "private-token")
        self.assertIn("fork_url", response.context["form"].errors)
        self.assertEqual(Project.objects.count(), 1)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_stored_import_credential_in_fork_url_can_be_corrected(self):
        credential = self.create_credential()
        project = Project.objects.create(
            **self.data,
            credential=credential,
            fork_url="https://github.com/member/private-token.git",
        )
        projects = self.client.get(self.url)
        self.assertNotContains(projects, "private-token")
        self.assertContains(projects, "Fork URL unavailable")
        url = reverse("edit_project", args=[project.pk])
        response = self.client.get(url)
        self.assertNotContains(response, "private-token")
        self.assertContains(response, 'name="fork_url"')
        self.assertContains(response, "The saved fork URL is unavailable.")
        self.data.update(
            credential=credential.pk, fork_url="https://github.com/member/repaired"
        )
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertEqual(project.credential_id, credential.pk)
        self.assertEqual(project.fork_url, "https://github.com/member/repaired.git")

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_fork_url_containing_newly_selected_import_credential_is_hidden_and_rejected(
        self,
    ):
        credential = self.create_credential()
        self.data.update(
            credential=credential.pk, fork_url="https://github.com/member/private-token"
        )
        for name in ("", "Otherwise valid"):
            with self.subTest(name=name):
                response = self.client.post(self.url, {**self.data, "name": name})
                self.assertNotContains(response, "private-token")
                self.assertContains(
                    response,
                    "Enter a GitHub repository URL without credential material.",
                )
                self.assertContains(response, 'name="fork_url"')
                self.assertFalse(Project.objects.exists())

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_fork_url_containing_new_runner_override_credential_is_rejected(self):
        credential = self.create_credential()
        response = self.client.post(
            self.url,
            {
                **self.data,
                "fork_url": "https://github.com/member/private-token",
                "runner-repository_credential_id_mode": "replace",
                "runner-repository_credential_id": credential.pk,
            },
        )
        self.assertNotContains(response, "private-token")
        self.assertIn("fork_url", response.context["form"].errors)
        self.assertFalse(Project.objects.exists())

    def test_omitted_fork_is_preserved_and_explicit_blank_removes_it(self):
        project = Project.objects.create(
            **self.data, fork_url="https://github.com/member/viberr.git"
        )
        Project.objects.filter(pk=project.pk).update(
            github_fork_repository_id=99, github_fork_owner_id=42
        )
        self.data["name"] = ""
        response = self.submit_edit(project)
        self.assertEqual(response.context["form"]["fork_url"].value(), project.fork_url)
        self.data["name"] = "Edited name"
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertEqual(project.github_fork_repository_id, 99)
        self.assertEqual(project.github_fork_owner_id, 42)
        self.assertEqual(project.fork_url, "https://github.com/member/viberr.git")
        self.data["fork_url"] = ""
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertEqual(project.fork_url, "")
        self.assertIsNone(project.github_fork_repository_id)
        self.assertIsNone(project.github_fork_owner_id)

    def test_stale_fork_edit_cannot_restore_removed_fork(self):
        project = Project.objects.create(
            **self.data, fork_url="https://github.com/member/viberr.git"
        )
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(fork_url="")
        response = self.client.post(
            url,
            {
                **self.data,
                "edit_version": edit_version,
                "fork_url": project.fork_url,
            },
            follow=True,
        )
        self.assertRedirects(response, url)
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertEqual(project.fork_url, "")

    def test_create_shows_the_default_and_saves_an_explicit_open_pull_request_limit(
        self,
    ):
        response = self.client.get(self.url)
        self.assertEqual(response.context["form"]["max_open_prs"].value(), 1)
        self.data["max_open_prs"] = "2"
        response = self.client.post(self.url, self.data, follow=True)
        self.assertRedirects(response, self.url)
        self.assertEqual(Project.objects.get().max_open_prs, 2)
        self.assertContains(response, "Limit of 2 open Viberr PRs")

    def test_invalid_open_pull_request_limits_are_rejected(self):
        for invalid in ("0", "-1", "1.5", str(MAX_OPEN_PRS + 1)):
            with self.subTest(limit=invalid):
                self.assert_invalid_field("max_open_prs", invalid)

    def test_checks_selector_offers_automatic_and_keeps_the_safe_default(self):
        response = self.client.get(self.url)
        field = response.context["form"]["validation_profile"]
        self.assertEqual(list(field.field.choices), ValidationChecks.choices)
        self.assertEqual(field.value(), ValidationChecks.UNSUPPORTED)
        self.assertContains(
            response, '<option value="automatic-v1">Automatic</option>', html=True
        )
        self.assertContains(response, "Python 3.12 unittest")
        self.assertContains(
            response, "runs tests in tests/ without third-party packages"
        )

    def test_automatic_checks_can_be_selected_and_persist_on_edit(self):
        self.data["validation_profile"] = ValidationChecks.AUTOMATIC
        response = self.client.post(self.url, self.data, follow=True)
        self.assertRedirects(response, self.url)
        project = Project.objects.get()
        self.assertEqual(project.validation_profile, ValidationChecks.AUTOMATIC)
        self.assertEqual(response.context["projects"][0].checks_label, "Automatic")
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertContains(
            response,
            '<option value="automatic-v1" selected>Automatic</option>',
            html=True,
        )
        del self.data["validation_profile"]
        self.submit_edit(project)
        project.refresh_from_db()
        self.assertEqual(project.validation_profile, ValidationChecks.AUTOMATIC)

    def test_unknown_checks_cannot_be_saved(self):
        self.assert_invalid_field("validation_profile", "custom-python")

    def test_saved_unavailable_checks_round_trip_until_explicitly_replaced(self):
        project = self.create_project()
        Project.objects.filter(pk=project.pk).update(
            validation_profile="retired-checks"
        )
        editor = reverse("edit_project", args=[project.pk])
        response = self.client.get(editor)
        placeholder = '<option value="__keep_saved_checks__" selected>Keep saved checks (unavailable)</option>'
        self.assertContains(response, placeholder, html=True)
        self.assertNotIn(
            "retired-checks", str(response.context["form"]["validation_profile"])
        )

        self.data.update(
            name="Renamed project", validation_profile="__keep_saved_checks__"
        )
        self.assertEqual(self.submit_edit(project).status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.name, "Renamed project")
        self.assertEqual(project.validation_profile, "retired-checks")

        self.data["validation_profile"] = "different-retired-checks"
        invalid = self.submit_edit(project)
        self.assertIn("validation_profile", invalid.context["form"].errors)
        project.refresh_from_db()
        self.assertEqual(project.validation_profile, "retired-checks")

        self.data["validation_profile"] = ValidationChecks.VIBERR
        self.assertEqual(self.submit_edit(project).status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.validation_profile, ValidationChecks.VIBERR)
        response = self.client.get(editor)
        self.assertNotContains(response, "Keep saved checks (unavailable)")
        self.assertContains(
            response,
            '<option value="viberr-python312-v1" selected>Viberr</option>',
            html=True,
        )

    def test_keep_unavailable_option_cannot_introduce_a_selection_on_create(self):
        self.assert_invalid_field("validation_profile", "__keep_saved_checks__")

    def test_legacy_project_editor_previews_default_runner_checks(self):
        project = self.create_project()
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertContains(
            response,
            '<option value="" selected>Use runner settings</option>',
            html=True,
        )
        self.assertContains(response, "The default runner selection is Viberr.")
        self.data.update(name="Renamed legacy project", validation_profile="")
        self.assertEqual(self.submit_edit(project).status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.name, "Renamed legacy project")
        self.assertEqual(project.validation_profile, "")

    def test_unsupported_project_can_monitor_and_omits_automatic_publication(self):
        self.data.update(monitored="on", fix_issues="on")
        response = self.client.post(self.url, self.data, follow=True)
        project = Project.objects.get()
        self.assertTrue(project.issue_monitoring_enabled)
        self.assertTrue(project.enabled_at)
        self.assertEqual(
            response.context["projects"][0].checks_label, "No supported checks"
        )
        self.assertContains(response, "No automatic PRs")
        self.assertNotContains(response, "Pull requests if authorized")
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertEqual(
            response.context["form"]["validation_profile"].value(),
            ValidationChecks.UNSUPPORTED,
        )
        self.assertContains(response, "No supported checks selected for this project.")

    def test_legacy_home_post_can_create_a_project(self):
        response = self.client.get("/")
        self.assertTemplateUsed(response, "projects/dashboard.html")
        self.assertContains(response, 'class="brand" href="/"')
        self.assertContains(response, 'href="/" aria-current="page"')
        self.assertContains(response, 'href="/projects/"')
        self.assertContains(response, 'href="/queue/"')
        response = self.client.post("/", self.data, follow=True)
        self.assertRedirects(response, "/")
        self.assertContains(response, "Project created.")
        self.assertFalse(Project.objects.get().monitored)
        queue = self.client.get("/queue/")
        self.assertTemplateUsed(queue, "work_queue/index.html")
        self.assertContains(queue, 'href="/queue/" aria-current="page"')

    def test_home_preserves_legacy_project_bookmarks(self):
        query = "search=nightly&workflow=fix&view=paused&theme=light"
        self.assertRedirects(self.client.get(f"/?{query}"), f"/projects/?{query}")
        self.assertRedirects(
            self.client.get("/?search=test&q=queue"), "/queue/?q=queue"
        )
        response = self.client.post("/", {})
        self.assertTemplateUsed(response, "projects/index.html")
        self.assertIn("name", response.context["form"].errors)

    def test_home_preserves_legacy_queue_bookmarks(self):
        for key in ("q", "status", "project", "priority"):
            with self.subTest(key=key):
                self.assertRedirects(self.client.get(f"/?{key}="), f"/queue/?{key}=")
        project = self.create_project()
        query = f"q=review+%26+test&status=queued&project={project.pk}&priority=high&theme=light"
        response = self.client.get(f"/?{query}", follow=True)
        self.assertRedirects(response, f"/queue/?{query}")
        self.assertEqual(response.context["query"], "review & test")
        self.assertEqual(response.context["project"], str(project.pk))
        self.assertEqual(response.context["priority"], "high")
        self.assertEqual(response.context["status"], "queued")

    def test_obsolete_theme_parameter_keeps_each_page(self):
        self.assertTemplateUsed(
            self.client.get("/?theme=light"), "projects/dashboard.html"
        )
        self.assertTemplateUsed(
            self.client.get("/projects/?status=queued&theme=dark"),
            "projects/index.html",
        )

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
        for field in (
            "monitored",
            "fix_issues",
            "publish_prs",
            "review_prs",
            "publish_reviews",
            "analyze_project",
            "file_issues",
        ):
            with self.subTest(field=field):
                self.assertFalse(response.context["form"][field].value())
                self.assertContains(response, f'type="checkbox" name="{field}"')
        self.assertContains(
            response,
            "You can still submit manual tasks.",
        )
        self.assertContains(
            response,
            "Private fixes and their checks appear in History.",
        )

    def test_create_without_monitoring_controls_saves_unmonitored_project(self):
        self.client.post(self.url, self.data)
        project = Project.objects.get()
        self.assertIs(project.monitored, False)
        self.assertIs(project.fix_issues, False)
        self.assertIs(project.publish_prs, False)
        self.assertIs(project.review_prs, False)
        self.assertIs(project.publish_reviews, False)
        self.assertIs(project.analyze_project, False)
        self.assertIs(project.file_issues, False)

    def test_create_with_both_controls_enables_issue_monitoring(self):
        self.data.update(monitored="on", fix_issues="on")
        response = self.client.post(self.url, self.data)
        self.assertRedirects(response, self.url)
        self.assertTrue(Project.objects.get().issue_monitoring_enabled)

    def test_independent_review_defaults_on_without_enabling_pr_monitoring(self):
        response = self.client.get(self.url)
        self.assertTrue(response.context["form"]["require_independent_review"].value())
        self.assertContains(response, "when incoming PR monitoring is off")

        data = {
            **self.data,
            "fix_issues": "on",
            "require_independent_review": ["off", "on"],
        }
        self.assertRedirects(self.client.post(self.url, data), self.url)
        project = Project.objects.get()
        self.assertTrue(project.require_independent_review)
        self.assertFalse(project.review_prs)

    def test_independent_review_can_be_turned_off_and_preserved_on_unrelated_edit(self):
        data = {**self.data, "fix_issues": "on", "require_independent_review": "off"}
        self.assertRedirects(self.client.post(self.url, data), self.url)
        project = Project.objects.get()
        self.assertFalse(project.require_independent_review)
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertFalse(project.require_independent_review)

    def test_forged_independent_review_values_are_rejected(self):
        self.assert_invalid_field("require_independent_review", ["on", "off"])

    def test_stale_project_edit_cannot_weaken_independent_review(self):
        project = self.create_project()
        Project.objects.filter(pk=project.pk).update(require_independent_review=False)
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(require_independent_review=True)
        response = self.client.post(
            url,
            {
                **self.data,
                "edit_version": edit_version,
                "require_independent_review": "off",
            },
        )
        self.assertRedirects(response, url)
        project.refresh_from_db()
        self.assertTrue(project.require_independent_review)

    def test_invalid_form_preserves_monitoring_controls(self):
        self.data.update(monitored="on", fix_issues="on", review_prs="on", name="")
        response = self.client.post(self.url, self.data)
        self.assertTrue(response.context["form"]["monitored"].value())
        self.assertTrue(response.context["form"]["fix_issues"].value())
        self.assertTrue(response.context["form"]["review_prs"].value())
        self.assertFalse(Project.objects.exists())

    def test_review_only_project_shows_private_reviews_without_coding_errors(self):
        response = self.create_with_reviewed_access(
            mode=ProjectMode.PRIVATE, monitored="on", review_prs="on"
        )
        project = Project.objects.get()
        self.assertTrue(project.review_monitoring_enabled)
        self.assertFalse(project.issue_monitoring_enabled)
        self.assertIsNone(project.enabled_at)
        self.assertContains(response, "Review PRs on")
        self.assertContains(response, "Private PR reviews")
        self.assertContains(response, "No automatic PRs")
        self.assertNotContains(response, "No supported checks</span>")
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertTrue(response.context["form"]["review_prs"].value())
        self.assertContains(
            response, "Wait for GitHub synchronization to verify the repository."
        )
        self.assertNotContains(
            response, "No supported checks selected for this project."
        )

    def test_opted_in_review_feedback_is_visible_and_pause_preserves_opt_in(self):
        self.data.update(
            mode=ProjectMode.CONTRIBUTE,
            monitored="on",
            review_prs="on",
            publish_reviews="on",
        )
        response = self.create_with_reviewed_access()
        project = Project.objects.get()
        self.assertTrue(project.publish_reviews)
        self.assertContains(response, "GitHub reviews if eligible")
        self.assertNotContains(response, "Private PR reviews")
        editor = reverse("edit_project", args=[project.pk])
        response = self.client.get(editor)
        self.assertTrue(response.context["form"]["publish_reviews"].value())
        self.assertContains(response, "Post reviews on GitHub")

        pause = reverse("set_monitoring", args=[project.pk])
        response = self.client.post(
            pause, self.monitoring_data(project, "off"), follow=True
        )
        self.assertContains(response, "GitHub reviews paused")
        project.refresh_from_db()
        self.assertTrue(project.publish_reviews)

        self.data.pop("review_prs")
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertFalse(project.review_prs)
        self.assertFalse(project.publish_reviews)

    def test_analysis_workflow_defaults_to_private_and_leaves_issue_fixes_off(self):
        self.data.update(
            mode=ProjectMode.PRIVATE,
            monitored="on",
            analyze_project="on",
            validation_profile=ValidationChecks.STDLIB,
        )
        response = self.create_with_reviewed_access()
        project = Project.objects.get()
        self.assertTrue(project.analysis_monitoring_enabled)
        self.assertFalse(project.file_issues)
        self.assertFalse(project.issue_monitoring_enabled)
        self.assertIsNone(project.enabled_at)
        self.assertContains(response, "Analyze project on")
        self.assertContains(response, "Private analysis</span>")
        self.assertContains(response, "No automatic PRs")

    def test_issue_filing_requires_analysis_even_on_direct_form_submission(self):
        response = self.client.post(self.url, {**self.data, "file_issues": "on"})
        self.assertRedirects(response, self.url)
        project = Project.objects.get()
        self.assertFalse(project.analyze_project)
        self.assertFalse(project.file_issues)

    def test_workflow_switches_reject_malformed_and_duplicate_values_on_create(self):
        workflows = {
            "monitored": {},
            "fix_issues": {"publish_prs": "on"},
            "publish_prs": {"fix_issues": "on"},
            "review_prs": {"publish_reviews": "on"},
            "analyze_project": {"file_issues": "on"},
            "publish_reviews": {"review_prs": "on"},
            "file_issues": {"analyze_project": "on"},
        }
        for field, controls in workflows.items():
            for value in ("maybe", ["off", "on"], ["on", "on"]):
                with self.subTest(field=field, value=value):
                    response = self.client.post(
                        self.url, {**self.data, **controls, field: value}
                    )
                    form = response.context["form"]
                    self.assertIn(field, form.errors)
                    self.assertIs(form[field].value(), False)
                    for publication in (
                        "publish_prs",
                        "publish_reviews",
                        "file_issues",
                    ):
                        self.assertIs(form[publication].value(), False)
                    self.assertFalse(Project.objects.exists())

    def test_false_switch_values_keep_publication_off(self):
        response = self.client.post(
            self.url,
            {
                **self.data,
                "monitored": "0",
                "fix_issues": "false",
                "review_prs": "on",
                "publish_reviews": "off",
                "analyze_project": "on",
                "file_issues": "0",
            },
        )
        self.assertRedirects(response, self.url)
        project = Project.objects.get()
        self.assertTrue(project.review_prs)
        self.assertTrue(project.analyze_project)
        self.assertFalse(project.monitored)
        self.assertFalse(project.fix_issues)
        self.assertFalse(project.publish_reviews)
        self.assertFalse(project.file_issues)

    def test_publication_switch_error_is_visible_in_the_form_summary_once(self):
        controls = (
            ("publish_prs", "fix_issues", "Open and maintain Viberr pull requests"),
            ("publish_reviews", "review_prs", "Post reviews on GitHub"),
            ("file_issues", "analyze_project", "File verified issues on GitHub"),
        )
        for field, parent, label in controls:
            for parent_checked in (False, True):
                with self.subTest(field=field, parent_checked=parent_checked):
                    data = {**self.data, field: "maybe"}
                    if parent_checked:
                        data[parent] = "on"
                    response = self.client.post(self.url, data)
                    self.assertContains(
                        response,
                        '<div class="form-errors" role="alert">'
                        "<p>Please check your project details.</p>"
                        f'<p class="field-error"><strong>{label}</strong> · Submit a single on or off value.</p>'
                        "</div>",
                        html=True,
                    )
                    self.assertContains(
                        response, "Submit a single on or off value.", count=1
                    )

    def test_issue_filing_opt_in_and_pause_state_are_visible(self):
        self.data.update(
            mode=ProjectMode.CONTRIBUTE,
            monitored="on",
            analyze_project="on",
            file_issues="on",
            validation_profile=ValidationChecks.STDLIB,
        )
        response = self.create_with_reviewed_access()
        project = Project.objects.get()
        self.assertTrue(project.file_issues)
        self.assertContains(response, "GitHub issues if eligible")
        editor = reverse("edit_project", args=[project.pk])
        response = self.client.get(editor)
        self.assertTrue(response.context["form"]["file_issues"].value())
        self.assertContains(response, "File verified issues on GitHub")
        self.assertContains(response, "Report eligible verified calculation failures")
        self.assertContains(response, "Requires runner publication access.")
        self.assertContains(response, "Up to 1 issue per repository in any 24 hours.")

        pause = reverse("set_monitoring", args=[project.pk])
        response = self.client.post(
            pause, self.monitoring_data(project, "off"), follow=True
        )
        self.assertContains(response, "GitHub issue filing paused")
        project.refresh_from_db()
        self.assertTrue(project.file_issues)
        self.assertFalse(project.analysis_monitoring_enabled)

        self.data.pop("monitored")
        self.data.pop("file_issues")
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertTrue(project.analyze_project)
        self.assertFalse(project.file_issues)

    def test_analysis_with_unsupported_checks_explains_why_it_is_waiting(self):
        response = self.create_with_reviewed_access(
            mode=ProjectMode.CONTRIBUTE,
            monitored="on",
            analyze_project="on",
            file_issues="on",
        )
        project = Project.objects.get()
        self.assertContains(response, "GitHub issue filing waiting")
        self.assertContains(
            response, "Select Python 3.12 unittest checks to run analysis."
        )
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertContains(
            response, "Private analysis requires the Python 3.12 unittest checks."
        )

    def test_list_shows_active_issue_monitoring(self):
        project = self.create_project()
        project.mode = ProjectMode.CONTRIBUTE
        project.monitored = True
        project.fix_issues = True
        project.publish_prs = True
        project.save()
        response = self.client.get(self.url)
        self.assertContains(
            response, '<span class="status-pill status-active">On</span>'
        )
        self.assertContains(response, "Fix issues on</span>")
        self.assertContains(response, "Last sync")
        self.assertContains(response, "Never")
        self.assertContains(response, "Pull requests if authorized")
        self.assertContains(
            response,
            "passing checks and required reviews, plus runner publication access",
        )
        self.assertContains(response, 'aria-label="Pause monitoring for Nightly"')

    def test_list_shows_paused_issue_monitoring(self):
        self.create_project()
        response = self.client.get(self.url)
        self.assertContains(response, '<span class="status-pill">Paused</span>')
        self.assertContains(response, "Fix issues off</span>")
        self.assertContains(response, "No automatic PRs")
        self.assertContains(response, 'aria-label="Resume monitoring for Nightly"')

    def test_sync_failure_hint_does_not_disclose_import_credentials(self):
        credential = self.create_credential()
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": credential}
        )
        project = Project.objects.create(**self.data, monitored=True, fix_issues=True)
        Project.objects.filter(pk=project.pk).update(
            sync_error="GitHub import secret private-token"
        )
        response = self.client.get(self.url)
        self.assertContains(
            response,
            "GitHub issue sync failed. Check issue import access and retry from Queue.",
        )
        self.assertNotContains(response, "private-token")
        self.assertNotContains(response, "GitHub import secret")

    def test_sync_hints_use_current_workflows_and_hide_provider_text(self):
        project = Project.objects.create(**self.data, monitored=True, review_prs=True)
        provider_detail = "GitHub metadata failure with private-token"
        review_hint = "GitHub PR discovery failed. The next sync will retry."
        issue_hint = (
            "GitHub issue sync failed. Check issue import access and retry from Queue."
        )
        Project.objects.filter(pk=project.pk).update(
            sync_error=provider_detail, sync_review_failed=True
        )

        response = self.client.get(self.url)
        self.assertContains(response, review_hint)
        self.assertNotContains(response, issue_hint)
        self.assertNotContains(response, provider_detail)
        self.assertNotContains(response, "private-token")

        project.fix_issues = True
        project.save(update_fields=["fix_issues"])
        response = self.client.get(self.url)
        self.assertContains(response, issue_hint)
        self.assertNotContains(response, review_hint)
        self.assertNotContains(response, "private-token")

        project.monitored = False
        project.save(update_fields=["monitored"])
        response = self.client.get(self.url)
        self.assertNotContains(response, issue_hint)
        self.assertNotContains(response, review_hint)
        self.assertNotContains(response, "private-token")

    def test_pending_links_include_only_queued_live_items_for_each_project(self):
        project = self.create_project()
        other = Project.objects.create(
            name="Other", repository_url="https://github.com/example/other"
        )
        unqueued = Project.objects.create(
            name="No work", repository_url="https://github.com/example/empty"
        )
        queued = enqueue_item(project=project, title="Manual work")
        imported = QueueItem.objects.create(
            project=project, title="Imported work", source=QueueItem.Source.GITHUB
        )
        failed = QueueItem.objects.create(
            project=project, title="Finished attempt", status=QueueItem.Status.FAILED
        )
        QueueItem.objects.create(
            project=project, title="Deleted work", deleted_at=timezone.now()
        )
        enqueue_item(project=other, title="Unrelated work")

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)
        queue_queries = [
            query["sql"]
            for query in queries
            if QueueItem._meta.db_table in query["sql"]
        ]
        self.assertEqual(len(queue_queries), 1)
        counts = {row.pk: row.pending_count for row in response.context["projects"]}
        self.assertEqual(counts, {project.pk: 2, other.pk: 1, unqueued.pk: 0})
        all_work = f"/queue/?project={project.pk}"
        pending = all_work + "&status=queued"
        self.assertContains(response, f'href="{all_work}"')
        self.assertContains(response, f'href="{pending.replace("&", "&amp;")}"')
        self.assertEqual(self.client.get(pending).context["items"], [queued, imported])
        self.assertEqual(
            self.client.get(all_work).context["items"], [queued, imported, failed]
        )

    def test_findings_count_matches_filtered_work_and_updates_after_dismissal(self):
        project = review_project()
        other = self.create_project()
        runner = RunnerIdentity.objects.create(name="review-runner")
        run = completed_review(
            project, runner, pull(), [finding(impact="Empty input is lost.")]
        )
        response = self.client.get(self.url)
        counts = {row.pk: row.finding_count for row in response.context["projects"]}
        self.assertEqual(counts, {project.pk: 1, other.pk: 0})
        url = f"{reverse('findings')}?project={project.pk}"
        self.assertContains(response, f'href="{url}"')
        self.assertNotContains(response, "Empty input is lost.")
        filtered = self.client.get(url)
        self.assertContains(filtered, "Empty input is lost.")
        selected = filtered.context["projects"][0][0]["findings"][0]
        self.assertRedirects(
            self.client.post(
                reverse("dismiss_finding", args=[run.pk, selected["fingerprint"]]),
                {"project": project.pk},
            ),
            url,
        )
        response = self.client.get(self.url)
        self.assertContains(response, "0 findings", count=2)

    def test_row_control_preserves_workflow_and_sync_history_across_pause_and_resume(
        self,
    ):
        project = Project.objects.create(**self.data, fix_issues=True)
        url = reverse("set_monitoring", args=[project.pk])
        self.assertIsNone(project.enabled_at)
        self.assertRedirects(
            self.client.post(url, self.monitoring_data(project, "on")), self.url
        )
        project.refresh_from_db()
        enabled_at = project.enabled_at
        self.assertIsNotNone(enabled_at)
        self.assertTrue(project.issue_monitoring_enabled)

        now = timezone.now().replace(microsecond=0)
        Project.objects.filter(pk=project.pk).update(
            sync_lock_token=uuid4(),
            sync_lock_until=now,
            sync_success_at=now,
            sync_attempt_at=now,
        )
        response = self.client.post(
            url, self.monitoring_data(project, "off"), follow=True
        )
        self.assertRedirects(response, self.url)
        project.refresh_from_db()
        self.assertFalse(project.monitored)
        self.assertTrue(project.fix_issues)
        self.assertIsNone(project.sync_lock_token)
        self.assertIsNone(project.sync_lock_until)
        self.assertEqual(project.sync_success_at, now)
        self.assertContains(
            response, f'<time datetime="{now.isoformat(timespec="seconds")}">'
        )
        self.assertContains(response, "Fix issues on")
        self.assertContains(response, "Monitoring paused.")

        self.assertRedirects(
            self.client.post(url, self.monitoring_data(project, "on")), self.url
        )
        project.refresh_from_db()
        self.assertTrue(project.issue_monitoring_enabled)
        self.assertEqual(project.enabled_at, enabled_at)

    def test_pause_still_allows_manual_claims(self):
        project = Project.objects.create(
            **self.data,
            monitored=True,
            fix_issues=True,
            github_repository_id=99,
            github_owner_id=42,
        )
        manual = enqueue_item(project=project, title="Manual work")
        import_issue(project=project, **source_issue())
        imported = QueueItem.objects.get(
            project=project, source=QueueItem.Source.GITHUB
        )
        self.assertEqual(source_wait_reason(imported), "Awaiting issue assessment.")
        assess_issue(imported)
        self.assertEqual(source_wait_reason(imported), "")
        url = reverse("set_monitoring", args=[project.pk])
        self.client.post(url, self.monitoring_data(project, "off"))
        self.assertEqual(claim_next(), manual)
        self.assertIsNone(claim_next())
        imported.refresh_from_db()
        self.assertEqual(imported.status, QueueItem.Status.QUEUED)

    def test_repeated_and_stale_monitoring_requests_do_not_change_current_state(self):
        project = self.create_project()
        url = reverse("set_monitoring", args=[project.pk])
        resume = self.monitoring_data(project, "on")
        self.client.post(url, resume)
        project.refresh_from_db()
        self.assertTrue(project.monitored)
        self.assertFalse(project.fix_issues)
        updated_at = project.updated_at
        self.client.post(url, resume)
        project.refresh_from_db()
        self.assertEqual(project.updated_at, updated_at)

        self.client.post(url, self.monitoring_data(project, "off"))
        response = self.client.post(url, resume, follow=True)
        self.assertContains(response, "This monitoring change is out of date.")
        project.refresh_from_db()
        self.assertFalse(project.monitored)

    def test_revoked_credentials_invalidate_monitoring_requests(self):
        for selection in ("global", "project"):
            with self.subTest(selection=selection):
                credential = self.create_credential(name=selection)
                project = self.create_project()
                if selection == "global":
                    APISettings.objects.update_or_create(
                        pk=1, defaults={"github_credential": credential}
                    )
                else:
                    project.credential = credential
                    project.save()
                resume = self.monitoring_data(project, "on")
                credential.revoke()
                response = self.client.post(
                    reverse("set_monitoring", args=[project.pk]), resume, follow=True
                )
                self.assertContains(response, "This monitoring change is out of date.")
                project.refresh_from_db()
                self.assertFalse(project.monitored)

    def test_monitoring_control_rejects_invalid_states_methods_and_csrf(self):
        project = self.create_project()
        url = reverse("set_monitoring", args=[project.pk])
        data = self.monitoring_data(project, "on")
        self.assertEqual(self.client.get(url, data).status_code, 405)
        self.assertEqual(
            Client(enforce_csrf_checks=True).post(url, data).status_code, 403
        )
        for invalid in ("", "toggle", ["on", "off"]):
            with self.subTest(invalid=invalid):
                response = self.client.post(url, {**data, "monitored": invalid})
                self.assertEqual(response.status_code, 400)
        response = self.client.post(url, {"monitored": "on"}, follow=True)
        self.assertRedirects(response, self.url)
        self.assertContains(response, "This monitoring change is out of date.")
        project.refresh_from_db()
        self.assertFalse(project.monitored)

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
        self.assertContains(self.client.get(self.url), "No automatic PRs")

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
        url = "https://github.com/example/viberr/issues"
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

    def test_edit_saves_and_reloads_the_open_pull_request_limit(self):
        project = self.create_project()
        self.data["max_open_prs"] = "3"
        self.assertRedirects(self.submit_edit(project), self.url)
        url = reverse("edit_project", args=[project.pk])
        response = self.client.get(url)
        self.assertEqual(response.context["form"]["max_open_prs"].value(), 3)

    def test_omitted_or_blank_open_pull_request_limit_preserves_the_saved_value(self):
        project = Project.objects.create(**self.data, max_open_prs=3)
        self.data["name"] = "Renamed"
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertEqual(project.name, "Renamed")
        self.assertEqual(project.max_open_prs, 3)

        self.data["max_open_prs"] = ""
        self.assertRedirects(self.submit_edit(project), self.url)
        project.refresh_from_db()
        self.assertEqual(project.max_open_prs, 3)

    def test_stale_edit_cannot_restore_an_older_open_pull_request_limit(self):
        project = Project.objects.create(**self.data, max_open_prs=3)
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(max_open_prs=1)
        response = self.client.post(
            url,
            {**self.data, "edit_version": edit_version, "max_open_prs": "3"},
            follow=True,
        )
        self.assertRedirects(response, url)
        self.assertContains(response, "This project edit is out of date.")
        self.assertEqual(response.context["form"]["max_open_prs"].value(), 1)
        project.refresh_from_db()
        self.assertEqual(project.max_open_prs, 1)

    def test_stale_edit_cannot_restore_an_older_validation_recipe(self):
        project = self.create_project()
        url = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(
            validation_profile=ValidationChecks.UNSUPPORTED
        )
        response = self.client.post(
            url,
            {
                **self.data,
                "edit_version": edit_version,
                "validation_profile": ValidationChecks.VIBERR,
            },
            follow=True,
        )
        self.assertRedirects(response, url)
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertEqual(project.validation_profile, ValidationChecks.UNSUPPORTED)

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

    def test_stale_form_cannot_erase_current_review_switch(self):
        project = Project.objects.create(**self.data, monitored=True)
        editor = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(editor).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(review_prs=True)

        response = self.client.post(
            editor,
            {**self.data, "monitored": "on", "edit_version": edit_version},
            follow=True,
        )
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertTrue(project.review_monitoring_enabled)

        pause_data = self.monitoring_data(project, "off")
        self.assertRedirects(
            self.client.post(reverse("set_monitoring", args=[project.pk]), pause_data),
            self.url,
        )
        project.refresh_from_db()
        self.assertTrue(project.review_prs)
        self.assertFalse(project.review_monitoring_enabled)

    def test_stale_form_cannot_restore_revoked_review_publication(self):
        project = Project.objects.create(
            **self.data,
            mode=ProjectMode.CONTRIBUTE,
            monitored=True,
            review_prs=True,
            publish_reviews=True,
        )
        editor = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(editor).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(publish_reviews=False)

        response = self.client.post(
            editor,
            {
                **self.data,
                "edit_version": edit_version,
                "monitored": "on",
                "review_prs": "on",
                "publish_reviews": "on",
            },
            follow=True,
        )
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertFalse(project.publish_reviews)

    def test_stale_form_cannot_restore_revoked_issue_filing(self):
        project = Project.objects.create(
            **self.data,
            mode=ProjectMode.CONTRIBUTE,
            monitored=True,
            analyze_project=True,
            file_issues=True,
        )
        editor = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(editor).context["edit_version"]
        Project.objects.filter(pk=project.pk).update(file_issues=False)

        response = self.client.post(
            editor,
            {
                **self.data,
                "edit_version": edit_version,
                "monitored": "on",
                "analyze_project": "on",
                "file_issues": "on",
            },
            follow=True,
        )
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertTrue(project.analyze_project)
        self.assertFalse(project.file_issues)

    def test_invalid_publication_switches_leave_saved_project_unchanged(self):
        project = Project.objects.create(
            **self.data,
            mode=ProjectMode.CONTRIBUTE,
            monitored=True,
            review_prs=True,
            publish_reviews=True,
            analyze_project=True,
        )
        editor = reverse("edit_project", args=[project.pk])
        edit_version = self.client.get(editor).context["edit_version"]
        for field in ("publish_reviews", "file_issues"):
            for value in ("maybe", ["off", "on"]):
                with self.subTest(field=field, value=value):
                    response = self.client.post(
                        editor,
                        {
                            **self.data,
                            "name": "Unsaved name",
                            "edit_version": edit_version,
                            "monitored": "on",
                            "review_prs": "on",
                            "analyze_project": "on",
                            field: value,
                        },
                    )
                    form = response.context["form"]
                    self.assertIn(field, form.errors)
                    self.assertIs(form[field].value(), False)
                    project.refresh_from_db()
                    self.assertEqual(project.name, self.data["name"])
                    self.assertTrue(project.publish_reviews)
                    self.assertFalse(project.file_issues)

    def test_monitoring_and_publication_controls_are_read_only_in_django_admin(self):
        project = self.create_project()
        self.client.force_login(
            get_user_model().objects.create_superuser(username="admin")
        )
        url = reverse("admin:projects_project_change", args=[project.pk])
        response = self.client.get(url)
        fields = response.context["adminform"].form.fields
        self.assertNotIn("monitored", fields)
        self.assertNotIn("fix_issues", fields)
        self.assertNotIn("require_independent_review", fields)
        self.assertNotIn("review_prs", fields)
        self.assertNotIn("publish_reviews", fields)
        self.assertNotIn("analyze_project", fields)
        self.assertNotIn("file_issues", fields)
        self.assertNotContains(response, "Review PRs")
        self.assertNotIn("max_open_prs", fields)
        self.assertNotIn("validation_profile", fields)
        self.assertTrue(fields["fork_url"].disabled)
        self.assertNotIn("github_fork_repository_id", fields)
        self.assertNotIn("github_fork_owner_id", fields)

    def test_admin_cannot_clear_fork_or_set_it_as_upstream(self):
        project = Project.objects.create(
            **self.data, fork_url="https://github.com/member/viberr.git"
        )
        self.client.force_login(
            get_user_model().objects.create_superuser(username="admin")
        )
        url = reverse("admin:projects_project_change", args=[project.pk])
        response = self.client.get(url)
        self.assertContains(response, 'value="Configured"')
        self.assertNotContains(response, project.fork_url)
        response = self.client.post(
            url,
            {
                **self.data,
                "repository_url": project.fork_url,
                "fork_url": "",
                "permitted_author_ids": "[]",
                "_save": "Save",
            },
        )
        self.assertContains(response, "Choose a fork of the upstream repository.")
        project.refresh_from_db()
        self.assertEqual(
            project.repository_url, "https://github.com/example/viberr.git"
        )
        self.assertEqual(project.fork_url, "https://github.com/member/viberr.git")

    def test_project_added_in_django_admin_defaults_to_unsupported_checks(self):
        self.client.force_login(
            get_user_model().objects.create_superuser(username="admin")
        )
        response = self.client.post(
            reverse("admin:projects_project_add"),
            {
                **self.data,
                "permitted_author_ids": "[]",
                "review_prs": "on",
                "analyze_project": "on",
                "file_issues": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        project = Project.objects.get()
        self.assertEqual(project.validation_profile, ValidationChecks.UNSUPPORTED)
        self.assertFalse(project.review_prs)
        self.assertFalse(project.analyze_project)
        self.assertFalse(project.file_issues)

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
