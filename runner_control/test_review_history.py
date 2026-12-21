from uuid import uuid4, uuid5

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from work_queue.models import QueueItem
from work_queue.test_review_queue import pull, reconcile, review_project

from .models import Run, RunEvidence, RunnerIdentity
from .test_review_claims import ReviewClaimFixture


class ReviewHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = review_project()
        cls.revision = pull(17)
        reconcile(cls.project.pk, cls.revision)
        cls.item = QueueItem.objects.get(project=cls.project)
        cls.runner = RunnerIdentity.objects.create(name="history-runner")

    def review_run(
        self,
        *,
        revision=None,
        outcome="reviewed",
        active=False,
        feedback=False,
        **overrides,
    ):
        revision = revision or self.revision
        snapshot = {
            "execution_kind": "native",
            "project_name": self.project.name,
            "repository_url": self.project.repository_url,
            "source_policy": {
                "repository_id": self.project.github_repository_id,
                "owner_id": self.project.github_owner_id,
            },
            "review": revision,
        }
        if feedback:
            snapshot["feedback"] = {
                "project_updated_at": self.project.updated_at.isoformat(),
                "credential_id": 1,
                "secret_version": 1,
            }
        values = {
            "state": Run.State.ACTIVE if active else Run.State.COMPLETED,
            "active_slot": 1 if active else None,
            "stage": Run.Stage.REVIEW if active else Run.Stage.FINISHED,
            "finished_at": None if active else timezone.now(),
            "configuration_snapshot": snapshot,
            "source_snapshot": revision,
            "result_status": (
                "" if active else "succeeded" if outcome == "reviewed" else "failed"
            ),
            "native_outcome": "" if active else outcome,
        }
        return Run.objects.create(
            item=self.item, runner=self.runner, **{**values, **overrides}
        )

    @staticmethod
    def record_report(run, *findings):
        return RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="review_report",
            payload={"findings": list(findings)},
        )

    def detail(self, run):
        return self.client.get(reverse("runner_plan_detail", args=[run.pk]))

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_history_shows_the_frozen_review_connection_and_model(self):
        from credentials.models import Credential

        account = Credential(name="Renamed reviewer", provider="codex", kind="login")
        account.set_secret("managed-subscription-login")
        account.save()
        run = self.review_run()
        run.configuration_snapshot.update(
            effective={
                "implementation_backend": "codex",
                "implementation_credential_id": account.pk,
                "implementation_model": "gpt-6.3-astra",
            },
            credential_references=[
                {"id": account.pk, "provider": "codex", "name": "Personal review"}
            ],
        )
        run.save(update_fields=["configuration_snapshot"])
        for response in (
            self.client.get(reverse("runner_plan_history")),
            self.detail(run),
        ):
            self.assertContains(response, "Codex · Personal review · gpt-6.3-astra")
            self.assertNotContains(response, "Renamed reviewer")

    @staticmethod
    def feedback_evidence(run, suffix, payload, *, protected=True):
        kind = f"review_feedback_{suffix}"
        return RunEvidence.objects.create(
            run=run,
            operation_id=uuid5(run.pk, kind) if protected else uuid4(),
            kind=kind,
            payload=payload,
        )

    def feedback_dispatch(self, run, **changes):
        self.feedback_evidence(
            run,
            "dispatch",
            {
                "repository_id": self.revision["repository_id"],
                "number": self.revision["number"],
                "head_sha": self.revision["head_sha"],
                "actor_id": 48,
                "digest": "c" * 64,
                "fingerprints": ["f" * 64],
                **changes,
            },
        )

    def test_review_feedback_links_to_verified_posted_review_and_keeps_report(self):
        run = self.review_run(
            feedback=True, result_url="https://example.invalid/untrusted"
        )
        self.record_report(run, {"impact": "Saved finding."})
        self.feedback_dispatch(run)
        self.feedback_evidence(run, "result", {"outcome": "posted", "review_id": 152})

        response = self.detail(run)
        self.assertContains(response, "Posted on GitHub")
        self.assertContains(
            response,
            'href="https://github.com/example/project/pull/17#pullrequestreview-152"',
        )
        self.assertContains(response, "Saved finding.")
        self.assertNotContains(response, "example.invalid")
        self.assertNotContains(response, "c" * 64)
        self.assertNotContains(response, "f" * 64)

    def test_review_feedback_requires_opt_in_and_protected_evidence(self):
        private = self.review_run()
        self.feedback_dispatch(private)
        self.feedback_evidence(
            private, "result", {"outcome": "posted", "review_id": 152}
        )
        self.assertNotContains(self.detail(private), "GitHub feedback")

        run = self.review_run(feedback=True)
        self.feedback_dispatch(run)
        self.feedback_evidence(
            run, "result", {"outcome": "posted", "review_id": 152}, protected=False
        )
        response = self.detail(run)
        self.assertContains(response, "Delivery could not be confirmed.")
        self.assertNotContains(response, "Posted on GitHub")

    def test_review_feedback_shows_fixed_reasons_and_checks_dispatch_identity(self):
        run = self.review_run(feedback=True)
        self.record_report(run, {"impact": "Still saved privately."})
        self.feedback_evidence(run, "result", {"outcome": "sensitive"})
        response = self.detail(run)
        self.assertContains(response, "Feedback held")
        self.assertContains(
            response, "The report contains sensitive or potentially private content."
        )
        self.assertContains(response, "Still saved privately.")

        different_head = self.review_run(feedback=True)
        self.feedback_dispatch(different_head, head_sha="d" * 40)
        self.feedback_evidence(
            different_head, "result", {"outcome": "posted", "review_id": 152}
        )
        response = self.detail(different_head)
        self.assertContains(response, "Check the upstream pull request on GitHub.")
        self.assertNotContains(response, "Posted on GitHub")
        self.assertNotContains(response, "pullrequestreview-152")

    def test_review_feedback_handles_missing_safe_url(self):
        run = self.review_run(feedback=True)
        run.configuration_snapshot["repository_url"] = "https://example.invalid/project"
        run.save(update_fields=["configuration_snapshot"])
        self.feedback_dispatch(run)
        self.feedback_evidence(run, "result", {"outcome": "posted", "review_id": 152})

        response = self.detail(run)
        self.assertContains(response, "Posted on GitHub")
        self.assertContains(response, "Review #152")
        self.assertNotContains(response, "pullrequestreview-152")
        self.assertNotContains(response, "example.invalid")

    def test_held_review_explains_supported_check_requirement(self):
        run = self.review_run(feedback=True)
        self.record_report(run, {"impact": "Private finding.", "check": "private"})
        self.feedback_evidence(run, "result", {"outcome": "unavailable"})

        response = self.detail(run)
        self.assertContains(response, "Feedback held")
        self.assertContains(
            response, "Posting requires a supported check for every finding."
        )
        self.assertContains(response, "Private finding.")

    def test_history_keeps_each_review_on_its_claimed_commits(self):
        first = self.review_run()
        self.record_report(first)
        advanced = pull(17, base_sha="c" * 40, head_sha="d" * 40)
        reconcile(self.project.pk, advanced)
        latest = self.review_run(
            revision=advanced,
            outcome="failed",
            error_summary="The diff was incomplete.",
        )
        response = self.client.get(reverse("runner_plan_history"))
        self.assertEqual(
            [run.pk for run in response.context["runs"]], [latest.pk, first.pk]
        )
        self.assertContains(response, "Private review", count=2)
        self.assertContains(response, "No findings")
        self.assertContains(response, "Failed")
        for run, head in ((first, "b"), (latest, "d")):
            response = self.detail(run)
            self.assertContains(response, "Review PR #17")
            self.assertContains(response, f"<code>{head * 40}</code>", html=True)
            self.assertContains(response, "https://github.com/example/project/pull/17")
        self.assertNotContains(self.detail(first), "d" * 40)
        self.assertContains(self.detail(latest), "The diff was incomplete.")

    def test_history_accepts_full_sha256_commit_ids(self):
        revision = pull(17, base_sha="c" * 64, head_sha="d" * 64)
        reconcile(self.project.pk, revision)
        run = self.review_run(revision=revision)

        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(
            history, f"<code>{revision['head_sha'][:12]}</code>", html=True
        )
        response = self.detail(run)
        for key in ("base_sha", "head_sha"):
            self.assertContains(response, f"<code>{revision[key]}</code>", html=True)
        self.assertContains(response, "https://github.com/example/project/pull/17")

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_review_detail_renders_only_escaped_report_and_protected_identity(self):
        credential = ReviewClaimFixture.review_credential(
            "Read account", "github", "token", "retained-review-secret"
        )
        run = self.review_run(
            native_status={"detail": "raw-model-output"},
            result_url="https://example.invalid/untrusted-result",
        )
        run.configuration_snapshot["effective"] = {"issue_credential_id": credential.pk}
        run.save(update_fields=["configuration_snapshot"])
        self.record_report(
            run,
            {
                "path": "src/example.py",
                "line": 12,
                "impact": "Empty input triggers a crash.",
                "evidence": '<img src="bad" onerror="alert(1)"> retained-review-secret',
                "sensitive": True,
            },
        )
        RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="review_input",
            payload={"lines": "private-input"},
        )
        response = self.detail(run)
        self.assertContains(response, "1 finding")
        self.assertContains(response, "src/example.py:12")
        self.assertContains(response, "Empty input triggers a crash.")
        self.assertContains(response, "Sensitive finding")
        self.assertContains(response, "&lt;img")
        self.assertEqual(response["Cache-Control"], "no-store")
        for private in (
            "<img src=",
            "private-input",
            "raw-model-output",
            "retained-review-secret",
            "untrusted-result",
        ):
            self.assertNotContains(response, private)

    def test_failed_and_canceled_reviews_never_show_reports(self):
        for outcome in ("failed", "canceled"):
            with self.subTest(outcome=outcome):
                run = self.review_run(outcome=outcome)
                self.record_report(run, {"impact": "Hidden from incomplete review."})
                response = self.detail(run)
                self.assertContains(response, outcome.title())
                self.assertNotContains(response, "Hidden from incomplete review.")
                self.assertNotContains(response, "1 finding")
                self.assertNotContains(response, "No findings")

    def test_retry_control_requeues_only_the_latest_eligible_failed_review(self):
        previous = self.review_run(outcome="failed")
        latest = self.review_run(outcome="failed")
        QueueItem.objects.filter(pk=self.item.pk).update(
            status=QueueItem.Status.FAILED, source_snapshot=self.revision
        )

        self.assertNotContains(self.detail(previous), "Retry review")
        retry_url = reverse("runner_operator_retry", args=[latest.pk])
        response = self.detail(latest)
        self.assertContains(response, "Retry review")
        self.assertContains(
            response,
            "A new attempt uses the project’s current GitHub feedback setting.",
        )
        self.assertContains(response, f'action="{retry_url}"')
        self.assertRedirects(
            self.client.post(retry_url), reverse("runner_plan_detail", args=[latest.pk])
        )
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        self.assertNotContains(self.detail(latest), "Retry review")
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(history, "Queued again.", count=1)
        self.assertNotContains(history, "recovery must complete before another attempt")

    def test_active_review_can_be_canceled_and_ignores_untrusted_links(self):
        run = self.review_run(active=True, native_status={"detail": "raw-model-output"})
        run.configuration_snapshot["repository_url"] = (
            "https://example.invalid/malicious"
        )
        run.save(update_fields=["configuration_snapshot"])
        response = self.detail(run)
        self.assertContains(response, "Request cancellation")
        self.assertContains(response, reverse("runner_operator_cancel", args=[run.pk]))
        self.assertNotContains(response, "example.invalid")
        self.assertNotContains(response, "Retry review")
        self.assertNotContains(response, "raw-model-output")
        activity = self.client.get(reverse("runner_activity"))
        self.assertContains(activity, "Private review")
        self.assertNotContains(activity, "raw-model-output")
