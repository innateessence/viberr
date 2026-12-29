from datetime import timedelta
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from work_queue.models import QueueItem
from work_queue.services import import_issue
from work_queue.test_review_queue import pull
from work_queue.test_selection import source_issue

from .configuration import shared_configuration
from .gate_models import RunnerGateEvidence
from .models import Run, RunnerIdentity, RunnerSettings
from .plan_presentation import WEEKLY_ONLY_RESERVE_WAIT
from .settings_models import set_runner_token_budgets
from .task_routes import BUDGET_CONFLICT_WAIT
from .test_support import (
    approve_test_project,
    provision_test_profile,
    set_test_token_budgets,
    verify_fixture_subscription,
)


SCHEDULE_WAIT = "Outside the processing schedule."
RESERVE_WAIT = "Token reserve reached. New prompts are on hold."
USAGE_WAIT = "New prompts are on hold until usage readings are available."
MIXED_WAIT = "Enabled runners report different waits."
NO_RUNNER_WAIT = "Native work is waiting for an enabled runner."
PROJECT_ACCESS_WAIT = "Confirm the runner, account and source access in Projects."


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class WaitReasonsUITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.runner = RunnerIdentity.objects.create(
            name="wait-reasons-runner", token_digest="x" * 64
        )
        cls.settings = provision_test_profile(cls.runner)
        cls.project = Project.objects.create(
            name="Queue project",
            repository_url="https://github.com/example/wait-reasons",
            monitored=True,
            fix_issues=True,
            github_repository_id=71,
            github_owner_id=72,
            validation_profile=ValidationChecks.STDLIB,
        )
        approve_test_project(cls.project, cls.settings, publish_prs=True)
        cls.item = QueueItem.objects.create(project=cls.project, title="Queued work")

    def report(self, reasons, *, runner=None, checked=None, **changes):
        runner = runner or self.runner
        checked = checked or timezone.now()
        configuration = shared_configuration(runner)
        profile = next(iter(configuration["profiles"]), configuration)
        report = {
            "schema_version": 1,
            "allowed": not reasons,
            "reasons": reasons,
            "run_id": None,
            "checkpoint": "claim",
            "configuration_revision": profile["revision"],
            "checked_at": checked.isoformat(),
            "next_check_at": (checked + timedelta(seconds=60)).isoformat(),
            **changes,
        }
        RunnerGateEvidence.objects.update_or_create(
            runner=runner, defaults={"report": report, "checked_at": checked}
        )

    def active_run(self, **changes):
        item = QueueItem.objects.create(
            project=self.project, title="Active work", status=QueueItem.Status.RUNNING
        )
        return Run.objects.create(
            runner=self.runner,
            item=item,
            state=Run.State.ACTIVE,
            active_slot=1,
            stage=Run.Stage.IMPLEMENTATION,
            configuration_snapshot={"runner_configuration_id": self.settings.pk},
            **changes,
        )

    def queue(self):
        return self.client.get(reverse("index"))

    def activity(self):
        return self.client.get(reverse("runner_activity"))

    def test_current_claim_reports_explain_waits_without_changing_queue_counts(self):
        for reasons, label in (
            (["outside_window"], SCHEDULE_WAIT),
            (["usage_reserve"], RESERVE_WAIT),
            (["usage_missing"], USAGE_WAIT),
            (["usage_unavailable"], USAGE_WAIT),
            (["paused"], "Processing is paused."),
            (
                ["release_disabled", "usage_reserve"],
                "Execution is disabled pending release qualification.",
            ),
        ):
            with self.subTest(reasons=reasons):
                self.report(reasons)
                queue = self.queue()
                self.assertContains(queue, "1 eligible · 1 queued total")
                self.assertContains(
                    queue, "Eligibility reflects task and project rules."
                )
                self.assertContains(queue, "Runner waits reflect current availability.")
                self.assertContains(queue, f"Runner wait · {label}")
                self.assertEqual(queue.context["items"][0].runner_wait_reason, label)
                self.assertContains(self.activity(), f"Runner wait · {label}")

    def test_triage_only_backlog_shows_runner_wait_without_marking_issues_ready(self):
        self.item.delete()
        self.project.base_branch = "main"
        self.project.save(update_fields=["base_branch"])
        import_issue(project=self.project, **source_issue(author_id=72))
        import_issue(
            project=self.project,
            **source_issue(2, author_id=72, labels=["viberr:hold"]),
        )
        self.report(["outside_window"])
        queue = self.queue()
        self.assertEqual(queue.context["queue_count"], 0)
        self.assertEqual(queue.context["triage_count"], 1)
        pending, held = queue.context["items"]
        self.assertEqual(pending.readiness["state"], "awaiting_triage")
        self.assertEqual(pending.runner_wait_reason, SCHEDULE_WAIT)
        self.assertEqual(held.readiness["state"], "waiting")
        self.assertEqual(held.runner_wait_reason, "")
        self.assertContains(queue, "1 eligible for triage")
        self.assertContains(queue, f"Runner wait · {SCHEDULE_WAIT}", count=1)

    def test_budget_wait_follows_workflow_account_and_alternate_profiles(self):
        account = Credential(name="Independent account", provider="codex", kind="login")
        account.set_secret("managed-subscription-login")
        account.save()
        verify_fixture_subscription(account)
        self.project.base_branch = "main"
        self.project.review_prs = True
        self.settings.review_mode = RunnerSettings.RouteMode.EXPLICIT
        self.settings.review_credential = account
        self.settings.review_model = "fixture-review"
        self.settings.save()
        approve_test_project(self.project, self.settings, publish_prs=True)
        import_issue(project=self.project, **source_issue(author_id=72))
        review = QueueItem.objects.create(
            project=self.project,
            source=QueueItem.Source.PULL,
            title="Independent review",
            pull_number=42,
            github_repository_id=71,
            source_metadata=pull(42, repository_id=71, repository_owner_id=72),
        )
        self.report(
            ["usage_reserve"],
            readings=[
                {"backend": "codex", "credential_id": account.pk, "status": "reserve"}
            ],
        )
        queue = self.queue()
        rows = {item.pk: item for item in queue.context["items"]}
        self.assertEqual(rows[review.pk].runner_wait_reason, RESERVE_WAIT)
        self.assertEqual(rows[self.item.pk].runner_wait_reason, "")
        pending = next(item for item in rows.values() if item.issue_number == 1)
        self.assertEqual(pending.readiness["state"], "awaiting_triage")
        self.assertEqual(pending.runner_wait_reason, "")
        self.assertContains(queue, "See runner waits in Health")

        set_test_token_budgets(self.settings, five_hour=15)
        [profile] = shared_configuration(self.runner)["profiles"]
        selected = next(
            row for row in profile["accounts"] if row["credential_id"] == account.pk
        )
        checked = timezone.now()
        incompatible = {
            "backend": "codex",
            "credential_id": account.pk,
            "token_budget": selected["token_budget"],
            "status": "conflict",
            "window_capability": "weekly_only",
            "windows": [
                {
                    "window_id": "weekly",
                    "unit": "percent",
                    "status": "ready",
                    "remaining_percent": 64,
                    "observed_at": checked.isoformat(),
                    "reset_at": (checked + timedelta(days=2)).isoformat(),
                }
            ],
        }
        self.report(
            ["usage_reserve"],
            schema_version=2,
            readings=[incompatible],
            checked=checked,
        )
        queue = self.queue()
        rows = {item.pk: item for item in queue.context["items"]}
        self.assertEqual(
            rows[review.pk].runner_wait_reason,
            WEEKLY_ONLY_RESERVE_WAIT,
        )
        self.assertEqual(rows[self.item.pk].runner_wait_reason, "")
        self.assertEqual(rows[pending.pk].runner_wait_reason, "")

        assignment_conflict = {
            "backend": "codex",
            "credential_id": self.settings.implementation_credential_id,
            "token_budget": None,
            "status": "conflict",
            "windows": [],
        }
        self.report(
            ["usage_conflict", "usage_reserve"],
            schema_version=2,
            readings=[incompatible, assignment_conflict],
        )
        rows = {item.pk: item for item in self.queue().context["items"]}
        self.assertEqual(
            rows[review.pk].runner_wait_reason,
            WEEKLY_ONLY_RESERVE_WAIT,
        )
        self.assertEqual(
            rows[self.item.pk].runner_wait_reason,
            BUDGET_CONFLICT_WAIT,
        )

        alternate = RunnerSettings.objects.create(
            name="Alternate profile",
            identity=self.runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model="fixture-model",
            implementation_credential=account,
            issue_credential=self.settings.issue_credential,
            repository_credential=self.settings.repository_credential,
        )
        approve_test_project(self.project, alternate, publish_prs=True)
        self.report(
            ["usage_reserve"],
            readings=[
                {
                    "backend": "codex",
                    "credential_id": self.settings.implementation_credential_id,
                    "status": "reserve",
                }
            ],
        )
        queue = self.queue()
        self.assertNotContains(queue, f"Runner wait · {RESERVE_WAIT}")
        self.assertContains(queue, "See runner waits in Health")

    def test_runner_budget_conflict_holds_queued_work_until_resolved(self):
        RunnerSettings.objects.filter(pk=self.settings.pk).update(budget_conflict=True)
        self.assertContains(self.queue(), "0 eligible · 1 queued total")
        [profile] = shared_configuration(self.runner)["profiles"]
        [project] = profile["projects"]
        self.assertIn(
            BUDGET_CONFLICT_WAIT,
            [issue["message"] for issue in project["errors"]],
        )

        set_runner_token_budgets(self.settings, [], resolve_conflict=True)
        self.assertContains(self.queue(), "1 eligible · 1 queued total")

    def test_historical_window_limit_does_not_hold_queued_work(self):
        self.report(["window_limit"])
        queue = self.queue()
        self.assertContains(queue, "1 eligible · 1 queued total")
        self.assertEqual(queue.context["items"][0].runner_wait_reason, "")

    def test_schema_two_factory_wait_excludes_informational_opencode_usage(self):
        review_account = self.settings.implementation_credential
        set_test_token_budgets(self.settings)
        implementation = Credential(
            name="OpenCode", provider="opencode", kind="connection"
        )
        implementation.set_secret(
            '{"provider":"ollama","base_url":"http://ollama.example:11434"}'
        )
        implementation.save()
        self.settings.implementation_backend = "opencode"
        self.settings.implementation_model = "qwen3-coder:30b"
        self.settings.implementation_credential = implementation
        self.settings.review_mode = RunnerSettings.RouteMode.EXPLICIT
        self.settings.review_credential = review_account
        self.settings.review_model = "fixture-review"
        self.settings.save()
        self.project.base_branch = "main"
        self.project.review_prs = True
        approve_test_project(
            self.project,
            self.settings,
            publish_prs=True,
            require_independent_review=True,
        )
        import_issue(project=self.project, **source_issue(author_id=72))
        review = QueueItem.objects.create(
            project=self.project,
            source=QueueItem.Source.PULL,
            title="Review needs Codex",
            pull_number=42,
            github_repository_id=71,
            source_metadata=pull(42, repository_id=71, repository_owner_id=72),
        )
        [profile] = shared_configuration(self.runner)["profiles"]
        readings = [
            {
                "backend": account["backend"],
                "credential_id": account["credential_id"],
                "token_budget": account["token_budget"],
                "status": "unsupported",
                "windows": [],
            }
            for account in profile["accounts"]
        ]
        self.assertEqual(
            {reading["backend"] for reading in readings}, {"opencode", "codex"}
        )
        self.report(["usage_unsupported"], schema_version=2, readings=readings)
        queue = self.queue()
        rows = {item.pk: item for item in queue.context["items"]}
        pending = next(item for item in rows.values() if item.issue_number == 1)
        self.assertEqual(pending.readiness["state"], "awaiting_triage")
        self.assertEqual(pending.runner_wait_reason, "")
        self.assertEqual(rows[review.pk].runner_wait_reason, USAGE_WAIT)
        self.assertEqual(rows[self.item.pk].runner_wait_reason, USAGE_WAIT)
        self.assertContains(queue, "See runner waits in Health")

    def test_a_fresh_allowed_report_clears_the_wait(self):
        self.report(["usage_reserve"])
        self.assertContains(self.queue(), RESERVE_WAIT)
        self.assertContains(self.activity(), RESERVE_WAIT)
        self.report([])
        queue = self.queue()
        self.assertContains(queue, "1 eligible · 1 queued total")
        self.assertEqual(queue.context["items"][0].runner_wait_reason, "")
        self.assertNotContains(self.activity(), RESERVE_WAIT)

    def test_claim_evidence_must_be_fresh_current_and_for_a_claim(self):
        now = timezone.now()
        for options in (
            {"checked": now - timedelta(seconds=70)},
            {
                "checked": now - timedelta(seconds=70),
                "next_check_at": (now + timedelta(days=1)).isoformat(),
            },
            {"checked": now + timedelta(minutes=5)},
            {"checked_at": (now - timedelta(days=1)).isoformat()},
            {"configuration_revision": "previous-revision"},
            {"run_id": str(uuid4())},
            {"checkpoint": "stage"},
        ):
            with self.subTest(options=options):
                self.report(["outside_window"], **options)
                queue = self.queue()
                self.assertEqual(queue.context["items"][0].runner_wait_reason, "")
                self.assertContains(queue, "1 eligible · 1 queued total")
                self.assertNotContains(self.activity(), SCHEDULE_WAIT)

    def test_saved_configuration_change_invalidates_previous_pause(self):
        self.settings.paused = True
        self.settings.save()
        self.report(["paused"])
        self.assertContains(self.queue(), "Processing is paused.")
        self.settings.paused = False
        self.settings.save()
        self.assertNotContains(self.queue(), "Processing is paused.")
        self.assertNotContains(self.activity(), "Processing is paused.")

    def test_invalid_saved_policy_hides_claim_report_and_blocks_eligibility(self):
        self.report(["outside_window"])
        self.assertContains(self.queue(), f"Runner wait · {SCHEDULE_WAIT}")
        RunnerSettings.objects.filter(pk=self.settings.pk).update(execution_policy={})

        queue = self.queue()
        self.assertContains(queue, "0 eligible · 1 queued total")
        self.assertContains(queue, self.item.title)
        self.assertNotContains(queue, SCHEDULE_WAIT)
        activity = self.activity()
        self.assertContains(activity, "No active work")
        self.assertNotContains(activity, SCHEDULE_WAIT)

    def test_invalid_saved_policy_hides_active_report_and_preserves_task_status(self):
        run = self.active_run(wait_reason="Saved work-specific detail")
        self.report(["usage_reserve"], checkpoint="stage", run_id=str(run.pk))
        self.assertContains(self.activity(), f"Runner wait · {RESERVE_WAIT}")
        RunnerSettings.objects.filter(pk=self.settings.pk).update(execution_policy={})

        activity = self.activity()
        self.assertContains(activity, run.item.title)
        self.assertContains(activity, "Saved work-specific detail")
        self.assertNotContains(activity, RESERVE_WAIT)

    def test_alternative_enabled_runner_must_also_report_a_wait(self):
        other = RunnerIdentity.objects.create(
            name="other-runner", token_digest="y" * 64
        )
        alternate = provision_test_profile(other, writer=False)
        alternate.repository_credential = self.settings.repository_credential
        alternate.save(update_fields=["repository_credential"])
        approve_test_project(self.project, alternate, publish_prs=True)
        self.report(["outside_window"])
        self.assertEqual(self.queue().context["items"][0].runner_wait_reason, "")
        self.report([], runner=other)
        self.assertEqual(self.queue().context["items"][0].runner_wait_reason, "")
        activity = self.activity()
        self.assertNotContains(activity, f"Runner wait · {SCHEDULE_WAIT}")
        self.assertContains(activity, SCHEDULE_WAIT)

        self.report(["usage_reserve"], runner=other)
        queue = self.queue()
        self.assertEqual(queue.context["items"][0].waiting_reason, "")
        self.assertEqual(queue.context["items"][0].runner_wait_reason, MIXED_WAIT)
        self.assertContains(queue, "See runner waits in Health")
        self.assertContains(self.activity(), MIXED_WAIT)
        self.assertNotContains(self.activity(), f"Runner wait · {SCHEDULE_WAIT}")

        alternate.enabled = False
        alternate.save(update_fields=["enabled"])
        self.assertContains(self.queue(), SCHEDULE_WAIT)
        self.assertContains(self.activity(), SCHEDULE_WAIT)

    def test_disabled_identity_stale_evidence_yields_a_project_access_wait(self):
        self.report(["outside_window"])
        self.runner.enabled = False
        self.runner.save(update_fields=["enabled"])
        queue = self.queue()
        self.assertEqual(queue.context["items"][0].waiting_reason, PROJECT_ACCESS_WAIT)
        self.assertEqual(queue.context["items"][0].runner_wait_reason, "")
        self.assertNotContains(queue, SCHEDULE_WAIT)
        self.assertNotContains(self.activity(), SCHEDULE_WAIT)

    def test_disabled_profile_explains_workspace_waits(self):
        self.settings.enabled = False
        self.settings.save(update_fields=["enabled"])
        projects = self.client.get(reverse("project_list"))
        self.assertContains(projects, NO_RUNNER_WAIT)
        self.assertContains(
            projects,
            f'<a href="{reverse("coding_runner_list")}">Configure code runners</a>',
        )
        self.assertContains(self.queue(), PROJECT_ACCESS_WAIT)
        self.assertNotContains(self.activity(), NO_RUNNER_WAIT)
        self.item.status = QueueItem.Status.FAILED
        self.item.save(update_fields=["status"])
        self.assertNotContains(self.activity(), NO_RUNNER_WAIT)

    def test_active_slot_and_current_owned_model_gate_have_distinct_messages(self):
        run = self.active_run(wait_reason="Saved work-specific detail")
        self.report(["usage_reserve"], checkpoint="periodic", run_id=str(run.pk))
        queue = self.queue()
        self.assertContains(queue, "1 eligible · 1 queued total")
        self.assertContains(
            queue, "Runner wait · Waiting for the active task to finish."
        )
        self.assertNotContains(queue, RESERVE_WAIT)
        activity = self.activity()
        self.assertContains(activity, f"Runner wait · {RESERVE_WAIT}")
        self.assertContains(activity, "Saved work-specific detail")
        self.assertEqual(activity.context["runs"][0].stage, Run.Stage.IMPLEMENTATION)

        self.report(["usage_unavailable"], checkpoint="periodic", run_id=str(run.pk))
        activity = self.activity()
        self.assertContains(activity, f"Runner wait · {USAGE_WAIT}")
        self.assertEqual(activity.context["runs"][0].stage, Run.Stage.IMPLEMENTATION)

        self.report([], checkpoint="model", run_id=str(run.pk))
        self.assertNotContains(self.activity(), "Runner wait ·")

    def test_active_wait_rejects_reports_for_another_run_or_runner(self):
        run = self.active_run()
        self.report(["usage_reserve"], checkpoint="stage", run_id=str(uuid4()))
        other = RunnerIdentity.objects.create(name="other-owner", token_digest="y" * 64)
        self.report(
            ["usage_reserve"], runner=other, checkpoint="stage", run_id=str(run.pk)
        )
        self.assertNotContains(self.activity(), RESERVE_WAIT)

        self.report(
            ["usage_reserve"],
            checkpoint="stage",
            run_id=str(run.pk),
            checked=timezone.now() - timedelta(minutes=5),
        )
        self.assertNotContains(self.activity(), RESERVE_WAIT)

    def test_hidden_report_material_never_enters_wait_messages(self):
        self.report(
            ["outside_window", "private-provider-complaint"],
            readings=[{"credential_id": 72340560, "backend": "private-account-label"}],
            token_budget={"name": "private-budget-name"},
            claim_token="private-claim-token",
        )
        for response in (self.queue(), self.activity()):
            self.assertContains(response, SCHEDULE_WAIT)
            self.assertNotContains(response, "72340560")
            self.assertNotContains(response, "private-")

    def test_held_capacity_limited_and_unsupported_items_keep_specific_reasons(self):
        held = QueueItem.objects.create(
            project=self.project,
            title="Held issue",
            source=QueueItem.Source.GITHUB,
            issue_number=1,
            issue_state=QueueItem.IssueState.OPEN,
            issue_labels=["viberr:hold"],
        )
        limited = Project.objects.create(
            name="Limited project",
            repository_url="https://github.com/example/limited",
            github_repository_id=73,
            github_owner_id=72,
        )
        approve_test_project(limited, self.settings, publish_prs=True)
        item = QueueItem.objects.create(project=limited, title="At capacity")
        published = QueueItem.objects.create(
            project=limited, title="Published task", status=QueueItem.Status.SUCCEEDED
        )
        Run.objects.create(
            runner=self.runner,
            item=published,
            state=Run.State.COMPLETED,
            configuration_snapshot={"execution_kind": "native"},
        ).evidence.create(
            operation_id=uuid4(),
            kind="native_delivery",
            payload={"workspace": {"repository_id": 73}, "pull_request": {"number": 1}},
        )
        unsupported = Project.objects.create(
            name="Unsupported project",
            repository_url="https://github.com/example/unsupported",
            validation_profile=ValidationChecks.UNSUPPORTED,
        )
        unchecked = QueueItem.objects.create(project=unsupported, title="No checks")

        self.report(["outside_window"])
        queue = self.queue()
        self.assertContains(queue, "1 eligible · 4 queued total")
        rows = {item.pk: item for item in queue.context["items"]}
        self.assertEqual(rows[self.item.pk].runner_wait_reason, SCHEDULE_WAIT)
        self.assertEqual(rows[held.pk].waiting_reason, "Issue is held on GitHub.")
        self.assertIn("open pull request limit", rows[item.pk].waiting_reason)
        self.assertIn("No supported checks", rows[unchecked.pk].waiting_reason)
        for pk in (held.pk, item.pk, unchecked.pk):
            self.assertEqual(rows[pk].runner_wait_reason, "")

        self.item.delete()
        self.assertNotContains(self.activity(), f"Runner wait · {SCHEDULE_WAIT}")
