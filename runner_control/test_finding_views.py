from django.test import Client, TestCase, override_settings
from django.urls import reverse

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from projects.models import Project
from work_queue.test_review_queue import pull, review_project

from .deletion import delete_credential
from .models import RunnerIdentity, RunnerSettings
from .test_findings import completed_review, finding
from .test_review_claims import ReviewClaimFixture


class FindingViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = review_project(name="Audio Player")
        cls.runner = RunnerIdentity.objects.create(name="review-runner")

    def setUp(self):
        self.url = reverse("findings")
        self.filtered_url = f"{self.url}?project={self.project.pk}"

    def dismiss_url(self):
        response = self.client.get(self.filtered_url)
        review = response.context["projects"][0][0]
        return reverse(
            "dismiss_finding",
            args=[review["run_id"], review["findings"][0]["fingerprint"]],
        )

    def test_empty_state_and_active_navigation(self):
        response = self.client.get(self.url)
        self.assertContains(response, "No active findings")
        self.assertContains(response, f'href="{self.url}" aria-current="page"', count=1)
        self.assertIn("no-store", response["Cache-Control"])

    def test_findings_are_grouped_filterable_and_escaped(self):
        report = finding(
            impact="Empty input triggers a crash.",
            evidence='<img src="bad" onerror="alert(1)">\n[link](https://invalid.example/)',
            sensitive=True,
        )
        run = completed_review(self.project, self.runner, pull(17), [report])
        completed_review(
            self.project,
            self.runner,
            pull(23),
            [finding(impact="Repeat imports create another album.")],
        )
        other = review_project(
            name="Music Library",
            repository_url="https://github.com/example/library",
            github_repository_id=100,
        )
        completed_review(
            other,
            self.runner,
            pull(18, repository_id=other.github_repository_id),
            [finding(impact="Empty titles are discarded.")],
        )

        response = self.client.get(self.url)
        self.assertContains(response, "3 active findings")
        self.assertContains(response, "<h2>Audio Player</h2>", count=1)
        self.assertContains(response, "<h2>Music Library</h2>")

        response = self.client.get(self.filtered_url)
        self.assertContains(response, "2 active findings")
        self.assertContains(response, "Empty input triggers a crash.")
        self.assertContains(response, "Repeat imports create another album.")
        self.assertContains(response, "Sensitive finding")
        self.assertContains(response, "&lt;img")
        self.assertContains(response, "[link](https://invalid.example/)")
        self.assertNotContains(response, "<img src=")
        self.assertNotContains(response, 'href="https://invalid.example/')
        self.assertNotContains(response, "Empty titles are discarded.")
        self.assertContains(response, "https://github.com/example/project/pull/17")
        self.assertContains(response, "https://github.com/example/project/pull/23")
        self.assertContains(
            response,
            f"https://github.com/example/project/blob/{'b' * 40}/src/example.py#L12",
        )
        self.assertContains(response, reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(response, f'<option value="{self.project.pk}" selected>')

    def test_renamed_deletion_copy_source_uses_the_preimage_citation(self):
        completed_review(
            self.project,
            self.runner,
            pull(),
            [finding(path="new path.py", line=3)],
            lines={"new path.py": {"side": "left", "ranges": [[1, 3]]}},
            preimage_links={
                "merge_base_sha": "c" * 40,
                "paths": {"new path.py": "old path.py"},
            },
        )
        response = self.client.get(self.filtered_url)
        url = f"https://github.com/example/project/blob/{'c' * 40}/old%20path.py#L3"
        self.assertContains(response, f'href="{url}"')
        self.assertContains(response, "data-finding-code><code>old path.py:3</code>")
        self.assertNotContains(response, "new path.py:3")

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_project_names_redact_current_import_and_named_runner_credentials(self):
        import_secret = "current-import-material"
        runner_secret = "current-runner-material"
        imported = ReviewClaimFixture.review_credential(
            "Import account", "github", "token", import_secret
        )
        runner_read = ReviewClaimFixture.review_credential(
            "Runner read account", "github", "token", runner_secret
        )
        completed_review(self.project, self.runner, pull(), [finding()])
        APISettings.objects.create(pk=1, github_credential=imported)
        RunnerSettings.objects.create(
            identity=self.runner,
            name="Private review runner",
            issue_credential=runner_read,
        )
        Project.objects.filter(pk=self.project.pk).update(
            name=f"Audio Player {import_secret} {runner_secret}"
        )
        label = "Audio Player [redacted] [redacted]"

        projects = self.client.get(reverse("project_list"))
        self.assertContains(projects, f'href="{self.filtered_url}"')
        self.assertContains(projects, f'aria-label="1 active finding for {label}"')
        unfiltered = self.client.get(self.url)
        filtered = self.client.get(self.filtered_url)
        self.assertContains(
            unfiltered, f'<option value="{self.project.pk}">{label}</option>'
        )
        self.assertContains(
            filtered, f'<option value="{self.project.pk}" selected>{label}</option>'
        )
        self.assertContains(filtered, f"<h2>{label}</h2>")
        for response in (projects, unfiltered, filtered):
            self.assertNotContains(response, import_secret)
            self.assertNotContains(response, runner_secret)

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_project_names_redact_retained_material_independently_of_findings(self):
        secret = "historical-review-material"
        credential = ReviewClaimFixture.review_credential(
            "Former runner account", "github", "token", secret
        )
        run = completed_review(self.project, self.runner, pull(), [finding()])
        run.configuration_snapshot["effective"] = {"issue_credential_id": credential.pk}
        run.save(update_fields=["configuration_snapshot"])
        credential.set_secret("rotated-review-material")
        credential.save()
        delete_credential(credential.pk)
        Project.objects.filter(pk=self.project.pk).update(name=f"Audio Player {secret}")
        other = review_project(
            name="Music Library",
            repository_url="https://github.com/example/library",
            github_repository_id=100,
        )

        label = "Audio Player [redacted]"
        projects = self.client.get(reverse("project_list"))
        self.assertContains(projects, f'aria-label="1 active finding for {label}"')
        self.assertNotContains(projects, secret)
        for value in (other.pk, "invalid"):
            with self.subTest(value=value):
                response = self.client.get(self.url, {"project": value})
                self.assertContains(
                    response, f'<option value="{self.project.pk}">{label}</option>'
                )
                self.assertNotContains(response, secret)

        response = self.client.post(
            self.dismiss_url(), {"project": self.project.pk}, follow=True
        )
        self.assertContains(response, "Finding dismissed.")
        self.assertContains(response, "No active findings for this project")
        self.assertContains(
            response, f'<option value="{self.project.pk}" selected>{label}</option>'
        )
        self.assertNotContains(response, secret)

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_unreadable_unselected_credential_withholds_project_display(self):
        credential = ReviewClaimFixture.review_credential(
            "Unused account", "github", "token", "unselected-credential-material"
        )
        completed_review(self.project, self.runner, pull(), [finding()])

        response = self.client.get(reverse("project_list"))
        self.assertContains(response, self.project.repository_url)
        self.assertContains(response, self.project.name)
        Credential.objects.filter(pk=credential.pk).update(encrypted_payload="invalid")

        response = self.client.get(self.filtered_url)
        self.assertContains(response, f"<h2>Project #{self.project.pk}</h2>")
        self.assertContains(response, "Empty input triggers a crash.")
        response = self.client.get(reverse("project_list"))
        self.assertContains(
            response, f"1 active finding for Project #{self.project.pk}"
        )
        self.assertNotContains(response, self.project.repository_url)
        self.assertNotContains(response, self.project.name)

    def test_invalid_filters_keep_unrelated_findings_out_of_the_response(self):
        completed_review(
            self.project, self.runner, pull(), [finding(impact="Current finding.")]
        )
        for query in (
            "project=9999999",
            "project=9223372036854775808",
            "project=%2F%2Finvalid.example",
            f"project={self.project.pk}&project={self.project.pk}",
        ):
            with self.subTest(query=query):
                response = self.client.get(f"{self.url}?{query}")
                self.assertContains(response, "Project unavailable")
                self.assertNotContains(response, "Current finding.")

    def test_dismiss_requires_csrf_and_preserves_filter_and_history(self):
        run = completed_review(
            self.project, self.runner, pull(), [finding(impact="The file is dropped.")]
        )
        url = self.dismiss_url()
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(url).status_code, 405)
        client.get(self.filtered_url)
        fields = {"project": self.project.pk}
        self.assertEqual(client.post(url, fields).status_code, 403)
        self.assertContains(client.get(self.filtered_url), "The file is dropped.")

        fields["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
        response = client.post(url, fields)
        self.assertRedirects(response, self.filtered_url, fetch_redirect_response=False)
        self.assertIn("no-store", response["Cache-Control"])
        response = client.get(self.filtered_url)
        self.assertContains(response, "Finding dismissed.")
        self.assertContains(response, "No active findings for this project")
        self.assertNotContains(response, "The file is dropped.")

        detail = client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "The file is dropped.")

    def test_stale_dismiss_keeps_current_finding_and_drops_invalid_redirect_filter(
        self,
    ):
        completed_review(
            self.project, self.runner, pull(), [finding(impact="Current finding.")]
        )
        url = self.dismiss_url()
        completed_review(
            self.project,
            self.runner,
            pull(head_sha="c" * 40),
            [finding(impact="Current finding.")],
        )
        response = self.client.post(url, {"project": "//invalid.example"}, follow=True)
        self.assertRedirects(response, self.url)
        self.assertContains(response, "That finding is no longer active.")
        self.assertContains(response, "Current finding.")
