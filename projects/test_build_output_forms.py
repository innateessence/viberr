from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Project, ValidationChecks


class BuildOutputFormTests(TestCase):
    details = {
        "name": "Package example",
        "repository_url": "https://github.com/fixture/package.git",
        "validation_profile": ValidationChecks.AUTOMATIC,
    }
    paths = ["scratch/app.apk", "source/dist/site.zip", "scratch/lib.jar"]

    def test_save_exact_paths_and_clear(self):
        projects = reverse("project_list")
        response = self.client.get(projects)
        self.assertEqual(response.context["form"]["build_outputs"].value(), "")
        self.assertContains(response, "already declared in the accepted checks")
        self.assertContains(response, "Signed debug APKs are withheld.")
        response = self.client.post(
            projects, {**self.details, "build_outputs": "\r\n".join(self.paths)}
        )
        self.assertRedirects(response, projects)
        project = Project.objects.get()
        self.assertEqual(project.build_outputs, self.paths)
        editor = reverse("edit_project", args=[project.pk])
        response = self.client.get(editor)
        self.assertEqual(
            response.context["form"]["build_outputs"].value(), "\n".join(self.paths)
        )
        response = self.client.post(
            editor, {**self.details, "edit_version": response.context["edit_version"]}
        )
        self.assertRedirects(response, projects)
        project.refresh_from_db()
        self.assertEqual(project.build_outputs, self.paths)
        version = self.client.get(editor).context["edit_version"]
        response = self.client.post(
            editor, {**self.details, "edit_version": version, "build_outputs": ""}
        )
        self.assertRedirects(response, projects)
        project.refresh_from_db()
        self.assertEqual(project.build_outputs, [])

    @override_settings(VIBERR_API_TOKEN="hh7SG4gzJpW2cU5tYx8fR6")
    def test_invalid_or_secret_paths_are_withheld_without_changing_selection(self):
        project = Project.objects.create(**self.details, build_outputs=self.paths)
        editor = reverse("edit_project", args=[project.pk])
        version = self.client.get(editor).context["edit_version"]
        for paths in (
            "scratch/dist/*.apk",
            "scratch/../../hh7SG4gzJpW2cU5tYx8fR6.zip",
            "scratch/hh7SG4gzJpW2cU5tYx8fR6.zip",
            "\n".join(self.paths + ["scratch/extra.zip"]),
            "\n".join([self.paths[0], self.paths[0]]),
            [self.paths[0], self.paths[1]],
        ):
            with self.subTest(paths=paths):
                response = self.client.post(
                    editor,
                    {**self.details, "edit_version": version, "build_outputs": paths},
                )
                self.assertIn("build_outputs", response.context["form"].errors)
                self.assertContains(response, "Invalid build output paths")
                self.assertNotContains(response, "hh7SG4gzJpW2cU5tYx8fR6")
        project.refresh_from_db()
        self.assertEqual(project.build_outputs, self.paths)

    def test_stale_editor_cannot_restore_a_cleared_path(self):
        project = Project.objects.create(**self.details, build_outputs=self.paths)
        editor = reverse("edit_project", args=[project.pk])
        version = self.client.get(editor).context["edit_version"]
        project.build_outputs = []
        project.save(update_fields=["build_outputs"])
        response = self.client.post(
            editor,
            {
                **self.details,
                "edit_version": version,
                "build_outputs": "\n".join(self.paths),
            },
            follow=True,
        )
        self.assertContains(response, "This project edit is out of date.")
        project.refresh_from_db()
        self.assertEqual(project.build_outputs, [])
