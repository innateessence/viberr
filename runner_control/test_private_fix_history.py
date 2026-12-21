from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from vibearr_runner.private_fix import KIND, OUTCOME, operation_id

from .models import Run, RunEvidence, RunRetention
from .services import finish_run
from .test_native_protocol import NativeProtocolMixin


DIFF = (
    "diff --git a/player.py b/player.py\n"
    "--- a/player.py\n"
    "+++ b/player.py\n"
    "@@ -24,2 +24,4 @@ def duration(playlist):\n"
    "-    return sum(playlist) / len(playlist)\n"
    "+    if not playlist:\n"
    "+        return 0\n"
    "+    return sum(playlist) / len(playlist)\n"
    '+# Render the literal <img src="preview" onerror="alert(1)"> safely.\n'
    "+# " + "An intentionally long line tests scrolling in the diff viewer. " * 5 + "\n"
)


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class PrivateFixHistoryTests(NativeProtocolMixin, TestCase):
    publish_prs = False

    def complete_private_fix(self, diff=DIFF, diff_status="available"):
        self.complete_validation()
        result = self.write(
            KIND,
            {
                "schema_version": 1,
                "context_id": str(self.context.pk),
                "context_digest": self.context.digest,
                "workspace_id": str(self.workspace_entry.operation_id),
                "validation_id": str(self.validation.operation_id),
                "diff_status": diff_status,
                "diff": diff,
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
        return result

    def detail(self, run=None):
        return self.client.get(
            reverse("runner_plan_detail", args=[(run or self.run).pk])
        )

    def test_history_links_to_escaped_private_candidate_and_trusted_checks(self):
        self.complete_private_fix()
        queue = self.client.get(reverse("index"), {"status": "succeeded"})
        self.assertContains(queue, "Latest private fix attempt")
        history = self.client.get(
            reverse("runner_plan_history"), {"state": Run.State.COMPLETED}
        )
        self.assertContains(history, "Fixed privately")
        self.assertContains(history, "View private result")
        self.assertNotContains(history, self.workspace["commit_sha"][:12])
        self.assertNotContains(history, "diff --git")
        self.assertNotContains(history, "View pull request")
        response = self.detail()
        self.assertContains(response, "Candidate commit")
        self.assertContains(response, self.workspace["commit_sha"])
        self.assertContains(response, "Trusted checks")
        self.assertContains(response, "Passed")
        self.assertContains(response, "&lt;img src=")
        self.assertNotContains(response, "<img src=")
        self.assertNotContains(response, KIND)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_history_select_count_stays_constant_as_private_attempts_accumulate(self):
        self.complete_private_fix()
        url = reverse("runner_plan_history")
        filters = {"state": Run.State.COMPLETED}
        with CaptureQueriesContext(connection) as single:
            response = self.client.get(url, filters)
        self.assertContains(response, "Fixed privately", count=1)

        for _ in range(15):
            Run.objects.create(
                item=self.item,
                runner=self.runner,
                state=Run.State.COMPLETED,
                configuration_snapshot={"fix_intent": "private"},
                result_status="succeeded",
                native_outcome=OUTCOME,
            )
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(url, filters)
        self.assertContains(response, "Fixed privately", count=16)
        self.assertEqual(
            sum(statement["sql"].startswith("SELECT") for statement in many),
            sum(statement["sql"].startswith("SELECT") for statement in single),
        )

    def test_history_keeps_saved_validation_status_and_repairs_after_diff_expiry(self):
        self.complete_private_fix()
        Run.objects.filter(pk=self.run.pk).update(
            native_status={"validation_status": "passed", "repair_count": 1}
        )
        Run.objects.create(
            item=self.item,
            runner=self.runner,
            state=Run.State.COMPLETED,
            configuration_snapshot={"fix_intent": "private"},
            result_status="failed",
            native_outcome="failed",
            native_status={"validation_status": "failed", "repair_count": 2},
        )
        url = reverse("runner_plan_history")
        for expired in (False, True):
            with self.subTest(expired=expired):
                if expired:
                    RunRetention.objects.update_or_create(
                        run=self.run,
                        defaults={"documents_removed_at": timezone.now()},
                    )
                history = self.client.get(url, {"state": Run.State.COMPLETED})
                self.assertContains(
                    history, 'passed<span class="cell-note">Repairs: 1</span>'
                )
                self.assertContains(
                    history, 'failed<span class="cell-note">Repairs: 2</span>'
                )
                self.assertEqual("Diff expired" in history.content.decode(), expired)

    def test_diff_omissions_and_retention_have_distinct_messages(self):
        entry = self.complete_private_fix()
        for status, message in (
            ("binary", "contains binary changes"),
            ("oversize", "exceeds the size limit"),
            ("withheld", "was withheld"),
            ("unavailable", "diff evidence is unavailable"),
        ):
            with self.subTest(status=status):
                entry.payload = {**entry.payload, "diff_status": status, "diff": ""}
                entry.save(update_fields=["payload"])
                response = self.detail()
                self.assertContains(response, message)
                self.assertNotContains(response, "diff --git")
        RunRetention.objects.update_or_create(
            run=self.run, defaults={"documents_removed_at": timezone.now()}
        )
        response = self.detail()
        self.assertContains(response, "diff expired under artifact retention")
        self.assertNotContains(response, "diff --git")

    def test_failed_and_legacy_attempts_hide_unbound_diff_evidence(self):
        for private in (True, False):
            with self.subTest(private=private):
                run = Run.objects.create(
                    item=self.item,
                    runner=self.runner,
                    state=Run.State.COMPLETED,
                    result_status="failed",
                    native_outcome="failed",
                    configuration_snapshot={"fix_intent": "private"} if private else {},
                )
                RunEvidence.objects.create(
                    run=run, kind=KIND, operation_id=uuid4(), payload={"diff": DIFF}
                )
                response = self.detail(run)
                self.assertNotContains(response, "diff --git")
                self.assertNotContains(response, "Fixed privately")
                self.assertNotContains(response, "Trusted checks")
                if private:
                    self.assertContains(
                        response, "A completed private candidate is unavailable"
                    )

    def test_conflicting_publication_url_cannot_add_a_private_result_or_link(self):
        self.complete_private_fix()
        Run.objects.filter(pk=self.run.pk).update(
            result_url="https://example.invalid/conflicting-result"
        )
        response = self.detail()
        self.assertContains(response, "Private result unavailable")
        self.assertNotContains(response, "Fixed privately")
        self.assertNotContains(response, "conflicting-result")
        self.assertNotContains(response, "diff --git")
