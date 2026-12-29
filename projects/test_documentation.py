from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from credentials.models import Credential
from credentials.test_models import TEST_KEY

from .models import Project, ProjectMode, ValidationChecks

URLS = [
    "https://developer.android.com/reference/android/os/Parcel",
    "https://docs.python.org/3/library/pathlib.html",
]


class DocumentationProjectTests(TestCase):
    def setUp(self):
        self.details = {
            "name": "Device project",
            "repository_url": "https://github.com/fixture/device.git",
        }

    def test_scopes_can_be_approved_and_revoked_without_changing_exact_urls(self):
        project = Project.objects.create(**self.details, documentation_urls=URLS)
        editor = reverse("edit_project", args=[project.pk])
        scopes = ["https://docs.zepp.com/docs/reference/", "https://example.org/"]
        updated_at = project.updated_at
        for version, value in enumerate((scopes, []), 1):
            response = self.client.post(
                editor,
                {
                    **self.details,
                    "edit_version": self.client.get(editor).context["edit_version"],
                    "documentation_scopes": "\n".join(value),
                },
            )
            self.assertRedirects(response, reverse("project_list"))
            project.refresh_from_db()
            self.assertEqual(project.documentation_scopes, value)
            self.assertEqual(project.documentation_urls, URLS)
            self.assertEqual(project.documentation_access_version, version)
            self.assertEqual(project.updated_at, updated_at)

    @override_settings(VIBERR_API_TOKEN="opaque-app-scope-fixture")
    def test_scope_editor_withholds_invalid_and_credential_bearing_inputs(self):
        projects = reverse("project_list")
        for scope in (
            "https://docs.zepp.com/reference",
            "https://docs.zepp.com/opaque-app-scope-fixture/",
            ["https://docs.zepp.com/", "https://docs.python.org/"],
        ):
            with self.subTest(scope=scope):
                response = self.client.post(
                    projects, {**self.details, "documentation_scopes": scope}
                )
                self.assertIn("documentation_scopes", response.context["form"].errors)
                self.assertContains(response, "Invalid documentation scopes")
                self.assertNotContains(response, "opaque-app-scope-fixture")
        self.assertFalse(Project.objects.exists())

    @override_settings(VIBERR_API_TOKEN="fixture-queue-token")
    def test_save_exact_order_then_clear_without_affecting_other_project_settings(self):
        projects = reverse("project_list")
        self.assertEqual(
            self.client.get(projects).context["form"]["documentation_urls"].value(), ""
        )
        response = self.client.post(
            projects, {**self.details, "documentation_urls": "\r\n".join(URLS)}
        )
        self.assertRedirects(response, projects)
        project = Project.objects.get()
        self.assertEqual(project.documentation_urls, URLS)
        self.assertEqual(project.mode, ProjectMode.OBSERVE)
        self.assertFalse(project.monitored)
        self.assertFalse(project.fix_issues)
        self.assertNotContains(self.client.get(projects), URLS[0])
        api = self.client.get(
            reverse("api_projects"), HTTP_AUTHORIZATION="Bearer fixture-queue-token"
        )
        self.assertNotContains(api, URLS[0])

        editor = reverse("edit_project", args=[project.pk])
        form = self.client.get(editor)
        self.assertEqual(
            form.context["form"]["documentation_urls"].value(), "\n".join(URLS)
        )
        response = self.client.post(
            editor, {**self.details, "edit_version": form.context["edit_version"]}
        )
        self.assertRedirects(response, projects)
        project.refresh_from_db()
        self.assertEqual(project.documentation_urls, URLS)

        current = self.client.get(editor)
        response = self.client.post(
            editor,
            {
                **self.details,
                "edit_version": current.context["edit_version"],
                "documentation_urls": "",
            },
        )
        self.assertRedirects(response, projects)
        project.refresh_from_db()
        self.assertEqual(project.documentation_urls, [])
        self.assertEqual(project.documentation_access_version, 1)
        self.assertEqual(project.access_version, 0)

    def test_documentation_only_edit_preserves_timestamp_but_renaming_advances_it(self):
        project = Project.objects.create(**self.details)
        editor = reverse("edit_project", args=[project.pk])
        original_timestamp = project.updated_at
        version = self.client.get(editor).context["edit_version"]
        first = self.client.post(
            editor,
            {**self.details, "edit_version": version, "documentation_urls": URLS[0]},
        )
        self.assertEqual(first.status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.updated_at, original_timestamp)
        self.assertEqual(project.documentation_urls, URLS[:1])
        version = self.client.get(editor).context["edit_version"]
        mixed = self.client.post(
            editor,
            {
                **self.details,
                "name": "Renamed device project",
                "edit_version": version,
                "documentation_urls": URLS[1],
            },
        )
        self.assertEqual(mixed.status_code, 302)
        project.refresh_from_db()
        self.assertGreater(project.updated_at, original_timestamp)
        self.assertEqual(project.name, "Renamed device project")
        self.assertEqual(project.documentation_urls, URLS[1:])
        renamed_at = project.updated_at
        version = self.client.get(editor).context["edit_version"]
        changed_overrides = self.client.post(
            editor,
            {
                **self.details,
                "name": project.name,
                "edit_version": version,
                "documentation_urls": URLS[0],
                "runner-implementation_instructions_mode": "replace",
                "runner-implementation_instructions": "Record the selected verification checks.",
            },
        )
        self.assertEqual(changed_overrides.status_code, 302)
        project.refresh_from_db()
        self.assertGreater(project.updated_at, renamed_at)

    def test_invalid_or_repeated_submission_is_withheld_without_replacing_approval(
        self,
    ):
        project = Project.objects.create(**self.details, documentation_urls=URLS)
        editor = reverse("edit_project", args=[project.pk])
        data = {
            **self.details,
            "edit_version": self.client.get(editor).context["edit_version"],
        }
        invalid = "https://device-password@docs.python.org/3/"
        for value in (
            invalid,
            "https://docs.python.org/3/?secret=device-password",
            "\n".join([URLS[0]] * 2),
            "\n".join(f"{URLS[0]}/{number}" for number in range(7)),
            [URLS[0], URLS[1]],
            "Invalid documentation URLs",
        ):
            with self.subTest(value=value):
                response = self.client.post(
                    editor, {**data, "documentation_urls": value}
                )
                self.assertIn("documentation_urls", response.context["form"].errors)
                self.assertNotContains(response, "device-password")
                self.assertContains(response, "Invalid documentation URLs")
        project.refresh_from_db()
        self.assertEqual(project.documentation_urls, URLS)
        self.assertEqual(project.documentation_access_version, 0)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_existing_credential_material_is_withheld_even_in_a_valid_path(self):
        credential = Credential(name="Fixture", provider="github", kind="token")
        credential.set_secret("fixture-documentation-credential")
        credential.save()
        url = "https://docs.python.org/3/fixture-documentation-credential"
        response = self.client.post(
            reverse("project_list"), {**self.details, "documentation_urls": url}
        )
        self.assertIn("documentation_urls", response.context["form"].errors)
        self.assertNotContains(response, "fixture-documentation-credential")
        self.assertFalse(Project.objects.exists())

    def test_opaque_app_credentials_are_withheld_on_input_and_after_rotation(self):
        token = "hh7SG4gzJpW2cU5tYx8fR6"
        fallback = "z4CKmgA7Y9qP82f5tTL8XG"
        base = "https://docs.python.org/3/"
        url = base + token
        project = Project.objects.create(**self.details, documentation_urls=[url])
        editor = reverse("edit_project", args=[project.pk])
        with self.settings(VIBERR_API_TOKEN=token, SECRET_KEY_FALLBACKS=[fallback]):
            response = self.client.get(editor)
            self.assertNotContains(response, token)
            self.assertContains(response, "The saved URLs are unavailable.")
            data = {**self.details, "edit_version": response.context["edit_version"]}
            for fields in (
                {},
                {"documentation_urls": url},
                {"documentation_urls": [URLS[0], url]},
                {"documentation_urls": [url, base + fallback]},
                {"name": "", "documentation_urls": base + fallback},
            ):
                with self.subTest(fields=fields):
                    failed = self.client.post(editor, {**data, **fields})
                    self.assertIn("documentation_urls", failed.context["form"].errors)
                    self.assertNotContains(failed, token)
                    self.assertNotContains(failed, fallback)
        project.refresh_from_db()
        self.assertEqual(project.documentation_urls, [url])
        self.assertEqual(project.documentation_access_version, 0)

    @override_settings(VIBERR_API_TOKEN="doc")
    def test_short_app_token_matches_a_whole_url_component(self):
        project = Project.objects.create(**self.details)
        editor = reverse("edit_project", args=[project.pk])
        version = self.client.get(editor).context["edit_version"]
        good = self.client.post(
            editor,
            {**self.details, "edit_version": version, "documentation_urls": URLS[1]},
        )
        self.assertEqual(good.status_code, 302)
        version = self.client.get(editor).context["edit_version"]
        for url in (
            "https://docs.python.org/3/doc",
            "https://doc.reference.example.com/guide",
        ):
            with self.subTest(url=url):
                bad = self.client.post(
                    editor,
                    {
                        **self.details,
                        "edit_version": version,
                        "documentation_urls": url,
                    },
                )
                self.assertIn("documentation_urls", bad.context["form"].errors)
                self.assertNotContains(bad, url)

    def test_stale_project_form_and_unrelated_model_save_cannot_restore_revoked_approval(
        self,
    ):
        project = Project.objects.create(**self.details, documentation_urls=URLS)
        stale = Project.objects.get(pk=project.pk)
        editor = reverse("edit_project", args=[project.pk])
        version = self.client.get(editor).context["edit_version"]
        project.documentation_urls.clear()
        project.save(update_fields=["documentation_urls"])
        stale.name = "Rename device project"
        stale.save()
        response = self.client.post(
            editor,
            {
                **self.details,
                "edit_version": version,
                "documentation_urls": "\n".join(URLS),
            },
            follow=True,
        )
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertEqual(project.documentation_urls, [])
        self.assertEqual(project.documentation_access_version, 1)


class DocumentationUpgradeTests(TransactionTestCase):
    def test_scopes_start_empty_with_exact_approval_unchanged(self):
        before = [("projects", "0015_project_build_outputs")]
        after = [("projects", "0016_project_documentation_scopes")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        previous = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        project = previous.objects.create(
            name="Existing project",
            repository_url="https://github.com/fixture/existing.git",
            documentation_urls=URLS,
            documentation_access_version=3,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        current = Project.objects.get(pk=project.pk)
        self.assertEqual(current.documentation_scopes, [])
        self.assertEqual(current.documentation_urls, URLS)
        self.assertEqual(current.documentation_access_version, 3)

    def test_existing_project_keeps_its_settings_with_an_empty_approval(self):
        before = [("projects", "0013_automatic_validation_profile")]
        after = [("projects", "0014_project_documentation_urls")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        previous = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        fields = {
            "name": "Existing device project",
            "repository_url": "https://github.com/fixture/existing-device.git",
            "monitored": True,
            "fix_issues": True,
            "mode": ProjectMode.PRIVATE,
            "validation_profile": ValidationChecks.AUTOMATIC,
            "access_version": 3,
            "max_open_prs": 2,
        }
        project = previous.objects.create(**fields)

        executor = MigrationExecutor(connection)
        executor.migrate(after)
        upgraded = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        self.assertEqual(
            upgraded.objects.filter(pk=project.pk)
            .values(*fields, "documentation_urls", "documentation_access_version")
            .get(),
            {**fields, "documentation_urls": [], "documentation_access_version": 0},
        )
