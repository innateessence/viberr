from dataclasses import asdict
from hashlib import sha256
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from viberr_runner.private_fix import KIND, OUTCOME, operation_id
from work_queue.services import enqueue_item

from .models import RetainedFix, Run, RunRetention
from .retained_fixes import candidate_binding
from .services import finish_run
from .settings_models import RunnerSettings
from .test_native_protocol import NativeProtocolMixin
from .test_support import approve_test_project


OPERATOR_TOKEN = "operator-history-test-token"
PRIVATE_BYTES = b"controlled-retained-history-bytes\x00\xff"


class RetainedHistoryFixture(NativeProtocolMixin):
    publish_prs = False

    def enqueue_native_task(self):
        return enqueue_item(
            project=self.project,
            title="Retained private candidate example",
            instructions="Verify a private candidate after a binary change.",
        )

    def complete_retained_fix(self):
        self.complete_validation()
        self.write(
            KIND,
            {
                "schema_version": 1,
                "context_id": str(self.context.pk),
                "context_digest": self.context.digest,
                "workspace_id": str(self.workspace_entry.operation_id),
                "validation_id": str(self.validation.operation_id),
                "diff_status": "binary",
                "diff": "",
            },
            operation_id(self.run.pk),
        )
        self.terminate()
        self.run = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="succeeded",
            outcome=OUTCOME,
        )
        return RetainedFix.objects.create(
            original=self.run,
            binding=asdict(candidate_binding(self.run)),
            bundle=PRIVATE_BYTES,
            bundle_digest=sha256(PRIVATE_BYTES).hexdigest(),
        )

    def allow_retained_publication(self):
        profile = RunnerSettings.objects.get(pk=self.profile_id)
        profile.repository_credential = self.github
        profile.save(update_fields=["repository_credential"])
        self.project.refresh_from_db()
        approve_test_project(
            self.project, profile, publish_prs=True, require_independent_review=True
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY, VIBERR_API_TOKEN=OPERATOR_TOKEN)
class RetainedHistoryTests(RetainedHistoryFixture, TestCase):
    def detail(self):
        return self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))

    def test_private_candidate_download_is_protected_and_wait_reason_is_visible(self):
        fix = self.complete_retained_fix()
        response = self.detail()
        self.assertContains(response, "Fixed privately")
        self.assertContains(response, "contains binary changes")
        self.assertContains(response, "Waiting to request a PR")
        self.assertContains(
            response, "Allow pull request publication on this project first."
        )
        self.assertContains(
            response, reverse("operator_retained_fix", args=[self.run.pk])
        )
        self.assertContains(response, 'type="password" data-private-token')
        self.assertNotContains(response, "Request PR</button>")
        self.assertNotContains(response, OPERATOR_TOKEN)
        self.assertNotContains(response, "controlled-retained-history-bytes")
        self.assertNotContains(response, fix.bundle_digest)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_locally_eligible_private_candidate_offers_explicit_request(self):
        fix = self.complete_retained_fix()
        self.allow_retained_publication()
        response = self.detail()
        self.assertContains(response, "fresh checks and independent review")
        self.assertContains(
            response, reverse("operator_retained_fix_request_pr", args=[self.run.pk])
        )
        self.assertContains(response, "Request PR</button>")
        fix.refresh_from_db()
        self.assertIsNone(fix.request_id)

    def test_requested_private_candidate_links_separate_attempt_even_after_expiry(self):
        fix = self.complete_retained_fix()
        fix.request_id = uuid4()
        fix.save(update_fields=["request_id"])
        response = self.detail()
        self.assertContains(response, "PR requested.")
        self.assertContains(
            response, "Publication authority changed after this request."
        )
        self.assertNotContains(response, "Request PR</button>")
        self.assertNotContains(response, str(fix.request_id))

        replay = Run.objects.create(
            item=self.item, runner=self.runner, state=Run.State.COMPLETED
        )
        fix.replay = replay
        fix.bundle = None
        fix.save(update_fields=["replay", "bundle"])
        RunRetention.objects.update_or_create(
            run=self.run, defaults={"documents_removed_at": timezone.now()}
        )
        response = self.detail()
        self.assertContains(response, "Fixed privately")
        self.assertContains(response, "PR requested.")
        self.assertContains(
            response, "The retained bundle expired under artifact retention.", count=1
        )
        self.assertContains(response, reverse("runner_plan_detail", args=[replay.pk]))
        self.assertNotContains(response, "Download bundle")
        self.assertNotContains(response, "Request PR</button>")

    def test_pending_and_closed_requests_show_bundle_expiry_once(self):
        fix = self.complete_retained_fix()
        fix.request_id = uuid4()
        fix.save(update_fields=["request_id"])
        RunRetention.objects.update_or_create(
            run=self.run, defaults={"documents_removed_at": timezone.now()}
        )
        expiry_reason = "The retained bundle expired under artifact retention."

        response = self.detail()
        self.assertContains(response, "PR requested.")
        self.assertContains(response, expiry_reason, count=1)

        fix.request_closed_reason = expiry_reason
        fix.save(update_fields=["request_closed_reason"])
        response = self.detail()
        self.assertContains(response, "PR request closed.")
        self.assertContains(response, expiry_reason, count=1)

    def test_api_disabled_or_missing_bundle_never_renders_secret_input(self):
        fix = self.complete_retained_fix()
        with self.settings(VIBERR_API_TOKEN=""):
            response = self.detail()
        self.assertContains(
            response, "Protected actions require a configured operator API token."
        )
        self.assertNotContains(response, "data-private-token")
        fix.delete()
        response = self.detail()
        self.assertContains(
            response, "A complete bundle is unavailable for this attempt."
        )
        self.assertNotContains(response, "data-private-token")
