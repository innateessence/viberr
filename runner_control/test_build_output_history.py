from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from projects.models import Project, ValidationChecks
from work_queue.models import QueueItem

from .models import Run, RunnerIdentity


class BuildOutputHistoryTests(TestCase):
    def setUp(self):
        project = Project.objects.create(
            name="Package example",
            repository_url="https://github.com/example/package",
            validation_profile=ValidationChecks.AUTOMATIC,
        )
        item = QueueItem.objects.create(project=project, title="Build a package")
        runner = RunnerIdentity.objects.create(
            name="package-fixture", enabled=False, token_digest="d" * 64
        )
        self.run = Run.objects.create(
            runner=runner,
            item=item,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            finished_at=timezone.now(),
            configuration_snapshot={
                "execution_kind": "native",
                "execution_policy": {"validation_profile": ValidationChecks.AUTOMATIC},
            },
        )
        self.url = reverse("runner_plan_detail", args=[self.run.pk])

    def enable_outputs(self, *paths):
        self.run.configuration_snapshot["build_outputs"] = (
            list(paths) if paths else ["scratch/private/site.zip"]
        )
        self.run.save(update_fields=["configuration_snapshot"])

    def output_metadata(self, display_name, sha256="a" * 64):
        return {
            "id": uuid4(),
            "filename": "site.zip",
            "display_name": display_name,
            "size": 342,
            "sha256": sha256,
            "tested_commit": "b" * 40,
            "verification_status": "passed",
            "expires_at": timezone.now() + timedelta(days=1),
        }

    def test_default_off_omits_section_and_controls(self):
        with patch("runner_control.plan_views.build_output_metadata") as metadata:
            response = self.client.get(self.url)
        metadata.assert_not_called()
        self.assertNotContains(response, 'id="build-outputs"')
        self.assertNotContains(response, "private_actions.js")

    def test_unavailable_output_has_no_token_field_or_download_button(self):
        self.enable_outputs()
        response = self.client.get(self.url)
        self.assertContains(response, "No verified build outputs are available")
        self.assertNotContains(response, "data-private-download")
        self.assertNotContains(response, "build-output-token")
        self.assertNotContains(response, "scratch/private/site.zip")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_verified_output_shows_metadata_and_hidden_protected_controls(self):
        self.enable_outputs()
        output = self.output_metadata("site.zip")
        download_url = reverse(
            "runner_build_output_download",
            kwargs={"run_id": self.run.pk, "output_id": output["id"]},
        )
        with patch(
            "runner_control.plan_views.build_output_metadata", return_value=[output]
        ):
            response = self.client.get(self.url)
        self.assertContains(response, "Download site.zip")
        self.assertContains(response, "342 bytes")
        self.assertContains(response, output["tested_commit"])
        self.assertContains(response, output["sha256"])
        self.assertContains(response, "Passed")
        self.assertContains(response, output["expires_at"].strftime("%Y-%m-%d"))
        self.assertContains(response, f'data-private-download="{download_url}"')
        self.assertContains(response, 'data-download-size="342"')
        self.assertContains(response, f'data-download-sha256="{output["sha256"]}"')
        self.assertContains(response, 'method="post" autocomplete="off" hidden')
        self.assertNotContains(response, f'href="{download_url}"')
        self.assertNotContains(response, "scratch/private/site.zip")

    def test_same_named_outputs_show_distinct_actions_and_keep_the_basename(self):
        paths = ["scratch/browser/site.zip", "source/desktop/site.zip"]
        self.enable_outputs(*paths)
        outputs = [
            self.output_metadata(paths[0]),
            self.output_metadata(paths[1], sha256="c" * 64),
        ]
        with patch(
            "runner_control.plan_views.build_output_metadata", return_value=outputs
        ):
            response = self.client.get(self.url)
        for output in outputs:
            path = output["display_name"]
            download_url = reverse(
                "runner_build_output_download",
                kwargs={"run_id": self.run.pk, "output_id": output["id"]},
            )
            self.assertContains(response, f"<h3><code>{path}</code></h3>", html=True)
            self.assertContains(
                response,
                '<button class="button-filter build-output-download" type="submit" '
                f'data-private-download="{download_url}" data-download-name="site.zip" '
                f'data-download-size="342" data-download-sha256="{output["sha256"]}" '
                f'data-digest-header="X-Viberr-Sha256"><span>Download {path}</span></button>',
                html=True,
            )
