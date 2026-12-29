from datetime import UTC, timedelta
from uuid import uuid4, uuid5

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from runner_control.configuration import shared_configuration
from runner_control.models import Run, RunEvidence, RunnerGateEvidence, RunnerIdentity
from runner_control.plan_presentation import queued_gate_wait_reason
from runner_control.services import ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT
from runner_control.settings_models import RunnerSettings
from runner_control.test_support import verify_fixture_subscription
from work_queue.models import IssueDecision, QueueItem
from work_queue.services import import_issue, record_verified_merge
from work_queue.test_fixtures import assess_issue
from work_queue.test_review_queue import pull, review_project
from work_queue.test_selection import source_issue

from .access import approved_recipients, runner_choices
from .models import Project, ProjectMode, ValidationChecks


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ProjectOverviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.runner = RunnerIdentity.objects.create(name="overview-runner")
        login = Credential(
            name="Overview model login",
            provider=Credential.Provider.CODEX,
            kind=Credential.Kind.LOGIN,
        )
        login.set_secret("managed-subscription-login")
        login.save()
        verify_fixture_subscription(login)
        cls.reader = Credential(
            name="Overview GitHub reader", kind=Credential.Kind.TOKEN
        )
        cls.reader.set_secret("overview-reader")
        cls.reader.save()
        writer = Credential(name="Overview GitHub writer", kind=Credential.Kind.TOKEN)
        writer.set_secret("overview-writer")
        writer.save()
        RunnerSettings.objects.filter(pk=1).update(
            identity=cls.runner,
            implementation_backend="codex",
            implementation_model="test-model",
            implementation_credential=login,
            issue_credential=cls.reader,
            repository_credential=writer,
        )

    def project(self, name, **kwargs):
        url = f"https://github.com/example/{name.lower().replace(' ', '-')}"
        kwargs.setdefault("repository_url", url)
        return Project.objects.create(name=name, **kwargs)

    def run_for(self, item, **kwargs):
        kwargs.setdefault("state", Run.State.COMPLETED)
        kwargs.setdefault("result_status", QueueItem.Status.SUCCEEDED)
        return Run.objects.create(runner=self.runner, item=item, **kwargs)

    def publication(self, project, number, repository_id=None):
        item = QueueItem.objects.create(project=project, title="Private issue title")
        run = self.run_for(item, configuration_snapshot={"execution_kind": "native"})
        RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="native_delivery",
            payload={
                "workspace": {
                    "repository_id": repository_id or project.github_repository_id
                },
                "pull_request": {
                    "number": number,
                    "url": "https://invalid.example/untrusted",
                },
            },
        )
        return run

    def rows(self, **filters):
        response = self.client.get(reverse("project_list"), filters)
        return response, {row.pk: row for row in response.context["projects"]}

    def issue_project(self, name):
        project = self.project(
            name,
            mode=ProjectMode.CONTRIBUTE,
            monitored=True,
            fix_issues=True,
            publish_prs=True,
            github_repository_id=99,
            github_owner_id=42,
            base_branch="main",
        )
        self.approve_runner(project)
        return project

    def approve_runner(self, project):
        project.runner_approvals = approved_recipients(runner_choices(project), ["1"])
        project.save(update_fields=["runner_approvals"])

    def issue(self, project, number=1, **changes):
        import_issue(project=project, **source_issue(number, **changes))
        return QueueItem.objects.get(project=project, issue_number=number)

    def enable_read_only_runner(self):
        RunnerSettings.objects.filter(pk=1).update(
            enabled=True, repository_credential=None
        )
        return self.reader

    def test_filter_options_search_order_and_paused_workflows(self):
        zulu = self.project("Zulu", monitored=True, fix_issues=True)
        upper = self.project("Echo", monitored=False, review_prs=True)
        lower = self.project("echo", monitored=True, analyze_project=True)
        response, rows = self.rows()
        self.assertEqual(list(rows), [upper.pk, lower.pk, zulu.pk])
        self.assertEqual(response.context["project_total"], 3)
        response, rows = self.rows(
            search="EXAMPLE/ECHO", workflow="review", view="paused"
        )
        self.assertEqual(list(rows), [upper.pk])
        self.assertEqual(response.context["search"], "EXAMPLE/ECHO")
        self.assertTrue(response.context["filters_active"])

        response = self.client.get(
            "/projects/?workflow=invalid&view=paused&view=waiting"
        )
        self.assertEqual(response.context["workflow"], "")
        self.assertEqual(response.context["view"], "")
        self.assertFalse(response.context["filters_active"])
        self.assertEqual(len(response.context["projects"]), 3)

    def test_empty_library_preserves_valid_filter_selections(self):
        response, rows = self.rows(workflow="analyze", view="findings")
        self.assertFalse(rows)
        self.assertEqual(response.context["project_total"], 0)
        self.assertTrue(response.context["filters_active"])
        self.assertEqual(response.context["workflow"], "analyze")

    def test_monitoring_restores_only_valid_overview_filters(self):
        project = self.project("Music", monitored=True, review_prs=True)
        _, rows = self.rows()
        url = reverse("set_monitoring", args=[project.pk])
        response = self.client.post(
            url,
            {
                "search": "Music & archive",
                "workflow": "review",
                "view": "paused",
                "q": "legacy queue",
                "next": "https://invalid.example",
                "monitored": "off",
                "edit_version": rows[project.pk].edit_version,
            },
        )
        self.assertRedirects(
            response, "/projects/?search=Music+%26+archive&workflow=review&view=paused"
        )
        project.refresh_from_db()
        self.assertFalse(project.monitored)

    def test_legacy_queue_redirect_drops_overview_parameters(self):
        response = self.client.get(
            "/?q=music&status=queued&theme=dark&search=private-input&workflow=fix&view=attention"
        )
        self.assertRedirects(response, "/queue/?q=music&status=queued&theme=dark")
        self.assertNotIn("private-input", response["Location"])

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_redacts_search_and_complete_pull_urls(self):
        credential = Credential(name="Saved GitHub access", kind=Credential.Kind.TOKEN)
        credential.set_secret("pull/36")
        credential.save()
        project = self.project(
            "Audio pull/36",
            repository_url="https://github.com/example/audio",
            github_repository_id=44,
            github_owner_id=45,
        )
        self.publication(project, 36)
        response, rows = self.rows(search="pull/36")
        self.assertEqual(response.context["search"], "[redacted]")
        self.assertEqual(list(rows), [project.pk])
        row = rows[project.pk]
        self.assertEqual(row.name, "Audio [redacted]")
        self.assertEqual(row.outstanding_count, 1)
        self.assertEqual(row.outstanding_pulls, [])
        self.assertNotContains(response, "pull/36")

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_corrupt_unused_credential_does_not_expose_other_unused_material(self):
        credential = Credential(name="Unused access", kind=Credential.Kind.TOKEN)
        credential.set_secret("unused-reference")
        credential.save()
        corrupt = Credential(name="Corrupt access", kind=Credential.Kind.TOKEN)
        corrupt.set_secret("corrupt-reference")
        corrupt.save()
        Credential.objects.filter(pk=corrupt.pk).update(encrypted_payload="invalid")
        project = self.project(
            "Music",
            repository_url="https://github.com/example/unused-reference",
            base_branch="unused-reference",
        )
        response, rows = self.rows(search="unused-reference")
        row = rows[project.pk]
        self.assertEqual(response.context["search"], "")
        self.assertEqual(row.name, f"Project #{project.pk}")
        self.assertEqual(row.repository_url, "")
        self.assertEqual(row.base_branch, "Branch unavailable")
        self.assertNotContains(response, "unused-reference")

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_corrupt_credential_may_be_the_material_in_the_repository_slug(self):
        credential = Credential(name="Unused access", kind=Credential.Kind.TOKEN)
        credential.set_secret("corrupt-reference")
        credential.save()
        Credential.objects.filter(pk=credential.pk).update(encrypted_payload="invalid")
        project = self.project(
            "Music",
            repository_url="https://github.com/example/corrupt-reference",
            base_branch="corrupt-reference",
            github_repository_id=44,
            github_owner_id=45,
        )
        self.publication(project, 36)
        response, rows = self.rows(search="corrupt-reference")
        row = rows[project.pk]
        self.assertEqual(response.context["search"], "")
        self.assertEqual(row.name, f"Project #{project.pk}")
        self.assertEqual(row.repository_url, "")
        self.assertEqual(row.outstanding_count, 1)
        self.assertEqual(row.outstanding_pulls, [])
        self.assertNotContains(response, "corrupt-reference")

    def test_outstanding_counts_use_current_observations_and_links_need_a_binding(self):
        bound = self.project("Music", github_repository_id=90, github_owner_id=91)
        alias = self.project("Alias", repository_url=bound.repository_url)
        self.publication(bound, 22)
        merged = self.publication(bound, 24)
        RunEvidence.objects.create(
            run=merged,
            operation_id=uuid4(),
            kind="publication_observation",
            payload={"repository_id": 90, "pull_number": 24, "status": "merged"},
        )
        response, rows = self.rows(view="prs")
        self.assertEqual(list(rows), [alias.pk, bound.pk])
        for row in rows.values():
            self.assertEqual(row.outstanding_count, 1)
            self.assertTrue(row.needs_attention)
        self.assertEqual(rows[alias.pk].outstanding_pulls, [])
        self.assertEqual(
            rows[bound.pk].outstanding_pulls,
            [{"number": 22, "url": "https://github.com/example/music/pull/22"}],
        )
        self.assertNotContains(response, "https://invalid.example/untrusted")

        ambiguous = self.project(
            "Other Music",
            repository_url=bound.repository_url,
            github_repository_id=92,
            github_owner_id=93,
        )
        self.publication(ambiguous, 22)
        _, rows = self.rows()
        self.assertEqual(rows[alias.pk].outstanding_count, 2)
        self.assertEqual(rows[alias.pk].outstanding_pulls, [])

    def test_missing_owner_and_malformed_numbers_produce_no_pull_links(self):
        unowned = self.project("Unowned", github_repository_id=50)
        self.publication(unowned, 15)
        malformed = self.project(
            "Malformed", github_repository_id=51, github_owner_id=52
        )
        self.publication(malformed, "15")
        _, rows = self.rows(view="prs")
        for row in rows.values():
            self.assertEqual(row.outstanding_count, 1)
            self.assertEqual(row.outstanding_pulls, [])
        self.assertEqual(len(rows), 2)

    def test_activity_uses_the_latest_row_without_raw_details(self):
        project = self.project("Music", monitored=True, fix_issues=True)
        item = QueueItem.objects.create(
            project=project,
            title="private work title",
            issue_number=21,
            issue_state=QueueItem.IssueState.OPEN,
            source=QueueItem.Source.GITHUB,
            status=QueueItem.Status.FAILED,
        )
        earlier = self.run_for(item)
        before = timezone.now() - timedelta(days=1)
        Run.objects.filter(pk=earlier.pk).update(updated_at=before)
        decision = IssueDecision.objects.create(item=item, reason="raw selection error")
        response, rows = self.rows()
        history = reverse("runner_plan_history")
        self.assertEqual(
            rows[project.pk].last_activity,
            {
                "label": "Issue selection recorded",
                "at": decision.created_at,
                "url": f"{history}?decision={decision.pk}#issue-selection",
            },
        )
        self.assertNotContains(response, "raw selection error")

        run = self.run_for(
            item,
            result_status=QueueItem.Status.FAILED,
            error_summary="secret failure",
            result_url="https://invalid.example/secret",
        )
        response, rows = self.rows(view="attention")
        row = rows[project.pk]
        self.assertEqual(
            row.last_activity,
            {
                "label": "Issue #21 failed",
                "at": run.updated_at,
                "url": reverse("runner_plan_detail", args=[run.pk]),
            },
        )
        self.assertTrue(row.needs_attention)
        self.assertEqual(row.attention_reason, "")
        self.assertNotContains(response, "private work title")
        self.assertNotContains(response, "secret failure")
        self.assertNotContains(response, "https://invalid.example/secret")

        QueueItem.objects.filter(pk=item.pk).update(deleted_at=timezone.now())
        _, rows = self.rows()
        self.assertIsNone(rows[project.pk].last_activity)
        self.assertFalse(rows[project.pk].needs_attention)

    def test_observation_update_does_not_make_an_older_delivery_latest(self):
        project = self.project("Music")
        item = QueueItem.objects.create(project=project, title="Work")
        now = timezone.now()
        older = self.run_for(
            item, native_outcome="delivered", finished_at=now - timedelta(days=2)
        )
        latest = self.run_for(item, finished_at=now - timedelta(days=1))
        Run.objects.filter(pk=older.pk).update(updated_at=now + timedelta(hours=1))
        _, rows = self.rows()
        self.assertEqual(
            rows[project.pk].last_activity["url"],
            reverse("runner_plan_detail", args=[latest.pk]),
        )

    def test_assessment_activity_does_not_claim_a_fix_completed(self):
        project = self.issue_project("Music")
        item = self.issue(project, 3)
        run = self.run_for(
            item,
            configuration_snapshot={"workflow": "triage"},
            native_outcome="triaged",
        )
        _, rows = self.rows()
        self.assertEqual(
            rows[project.pk].last_activity["label"], "Issue #3 assessment completed"
        )
        self.assertEqual(
            rows[project.pk].last_activity["url"],
            reverse("runner_plan_detail", args=[run.pk]),
        )

    def test_unconfirmed_dispatch_or_receipt_stays_in_attention(self):
        project = self.project("Music", analyze_project=True)
        item = QueueItem.objects.create(
            project=project, title="Analysis", source=QueueItem.Source.ANALYSIS
        )
        run = self.run_for(item, native_outcome="analyzed")
        RunEvidence.objects.create(
            run=run,
            kind=ISSUE_FILING_DISPATCH,
            operation_id=uuid5(run.pk, ISSUE_FILING_DISPATCH),
            payload={"repository_id": 90},
        )
        _, rows = self.rows(view="attention")
        self.assertIn(
            "posting outcome is unconfirmed", rows[project.pk].attention_reason
        )
        receipt = RunEvidence.objects.create(
            run=run,
            kind=ISSUE_FILING_RESULT,
            operation_id=uuid5(run.pk, ISSUE_FILING_RESULT),
            payload={"outcome": "posted", "issue_number": 33},
        )
        _, rows = self.rows(view="attention")
        self.assertNotIn(project.pk, rows)
        receipt.payload = {"outcome": "unknown"}
        receipt.save(update_fields=["payload"])
        _, rows = self.rows(view="attention")
        self.assertIn(project.pk, rows)

    def test_active_pr_wait_requires_an_unresolved_protected_creation_intent(self):
        project = self.issue_project("Music")
        item = QueueItem.objects.create(
            project=project, title="Coding work", status=QueueItem.Status.RUNNING
        )
        run = self.run_for(
            item,
            state=Run.State.ACTIVE,
            active_slot=1,
            stage=Run.Stage.DELIVERY,
            configuration_snapshot={"execution_kind": "native"},
        )
        intent = RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="native_intent",
            payload={"kind": "delivery", "data": {"stage": "create_pr"}},
        )
        _, rows = self.rows(view="attention")
        self.assertFalse(rows)

        for reason in (
            "PR creation outcome requires lookup of the same branch and commit.",
            "Retain the original PR publication and reconcile its outcome before retrying.",
            "PR creation outcome is unknown; cancellation retains its claim and slot.",
        ):
            with self.subTest(reason=reason):
                Run.objects.filter(pk=run.pk).update(
                    stage=Run.Stage.WAITING,
                    wait_reason=reason,
                    native_status={"stage": "waiting", "validation_status": "passed"},
                )
                response, rows = self.rows(view="attention")
                self.assertIn(
                    "publication is unconfirmed", rows[project.pk].attention_reason
                )
                self.assertNotContains(response, reason)

        delivery = RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="native_delivery",
            payload={
                "intent_ids": [str(intent.operation_id)],
                "workspace": {"repository_id": 99},
                "pull_request": {"number": 22},
            },
        )
        _, rows = self.rows(view="attention")
        self.assertEqual(rows[project.pk].outstanding_count, 1)
        self.assertEqual(rows[project.pk].attention_reason, "")
        delivery.delete()

        RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="native_termination",
            payload={
                "publications": [
                    {
                        "intent_id": str(intent.operation_id),
                        "stage": "create_pr",
                        "state": "not_started",
                    }
                ]
            },
        )
        _, rows = self.rows(view="attention")
        self.assertFalse(rows)

    def test_current_runner_waits_are_scoped_and_stale_reports_are_ignored(self):
        waiting = self.issue_project("Waiting")
        empty = self.project("Empty", monitored=True, fix_issues=True)
        item = QueueItem.objects.create(project=waiting, title="Manual work")
        settings = RunnerSettings.objects.get(pk=1)
        settings.enabled = True
        settings.save()
        checked = timezone.now()
        report = {
            "schema_version": 1,
            "allowed": False,
            "reasons": ["outside_window"],
            "run_id": None,
            "checkpoint": "claim",
            "configuration_revision": shared_configuration(self.runner)["profiles"][0][
                "revision"
            ],
            "checked_at": checked.isoformat(),
            "next_check_at": (checked + timedelta(seconds=60)).isoformat(),
        }
        evidence = RunnerGateEvidence.objects.create(
            runner=self.runner, report=report, checked_at=checked
        )
        _, rows = self.rows(view="waiting")
        self.assertEqual(list(rows), [waiting.pk])
        self.assertEqual(
            rows[waiting.pk].wait_reason, "Outside the processing schedule."
        )
        report["configuration_revision"] = "stale"
        evidence.save(update_fields=["report"])
        _, rows = self.rows(view="waiting")
        self.assertEqual(rows, {})

        active = self.run_for(
            item,
            state=Run.State.ACTIVE,
            active_slot=1,
            stage=Run.Stage.WAITING,
            wait_reason="untrusted runner detail",
        )
        response, rows = self.rows(view="waiting")
        self.assertNotIn(empty.pk, rows)
        self.assertEqual(
            rows[waiting.pk].wait_reason,
            "Active work is waiting. See Activity for details.",
        )
        self.assertEqual(
            rows[waiting.pk].last_activity["url"],
            reverse("runner_plan_detail", args=[active.pk]),
        )
        self.assertNotContains(response, "untrusted runner detail")

    def test_queued_native_work_waits_when_no_runner_is_enabled(self):
        project = self.issue_project("Music")
        QueueItem.objects.create(project=project, title="Queued work")
        self.assertEqual(queued_gate_wait_reason(), "")
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[project.pk].wait_reason,
            "Native work is waiting for an enabled runner.",
        )

        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)
        RunnerIdentity.objects.filter(pk=self.runner.pk).update(enabled=False)
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[project.pk].wait_reason,
            "Native work is waiting for an enabled runner.",
        )

    def test_held_issue_and_analysis_sync_appear_in_waiting_and_attention(self):
        held = self.issue_project("Held")
        scan = self.project(
            "Scan",
            monitored=True,
            analyze_project=True,
            validation_profile=ValidationChecks.STDLIB,
        )
        Project.objects.filter(pk=scan.pk).update(sync_analysis_failed=True)
        QueueItem.objects.create(
            project=held,
            source=QueueItem.Source.GITHUB,
            title="Private issue",
            issue_state=QueueItem.IssueState.OPEN,
            issue_labels=["viberr:hold"],
        )
        _, rows = self.rows(view="waiting")
        self.assertEqual(list(rows), [held.pk, scan.pk])
        self.assertEqual(rows[held.pk].wait_reason, "A queued issue is held on GitHub.")
        self.assertTrue(rows[scan.pk].analysis_sync_wait)
        _, rows = self.rows(view="attention")
        self.assertEqual(list(rows), [held.pk, scan.pk])

    def test_awaiting_assessment_keeps_project_setup_reasons_visible(self):
        project = self.issue_project("Music")
        self.issue(project)
        QueueItem.objects.create(project=project, title="Manual work")
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[project.pk].wait_reason,
            "Native work is waiting for an enabled runner.",
        )

        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        Project.objects.filter(pk=project.pk).update(
            validation_profile=ValidationChecks.UNSUPPORTED
        )
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[project.pk].wait_reason, "Queued coding work needs supported checks."
        )

    def test_closed_competing_pr_clears_wait_without_changing_issue_revision(self):
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        project = self.issue_project("Music")
        item = self.issue(project)
        assess_issue(item)
        QueueItem.objects.filter(pk=item.pk).update(competing_pulls=[22])
        IssueDecision.objects.create(
            item=item, revision=item.issue_revision, reason="Historical decision"
        )
        _, rows = self.rows(view="attention")
        self.assertIn("competing pull request", rows[project.pk].wait_reason)

        QueueItem.objects.filter(pk=item.pk).update(competing_pulls=[])
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)
        _, rows = self.rows()
        self.assertFalse(rows[project.pk].needs_attention)
        self.assertEqual(
            rows[project.pk].last_activity["label"], "Issue selection recorded"
        )

    def test_assignment_wait_clears_when_github_unassigns_the_issue(self):
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        project = self.issue_project("Music")
        item = self.issue(project, assigned=True)
        assess_issue(item)
        _, rows = self.rows(view="attention")
        self.assertEqual(
            rows[project.pk].wait_reason, "Issue is already assigned on GitHub."
        )

        self.issue(project, assigned=False)
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)
        _, rows = self.rows(view="attention")
        self.assertNotIn(project.pk, rows)

    def test_issue_label_wait_explains_the_decision_without_raw_source(self):
        project = self.issue_project("Music")
        self.issue(
            project,
            labels=["needs-design", "private-fixture-label"],
            title="Private fixture issue title",
            body="Private fixture issue body",
        )
        response, rows = self.rows(view="attention")
        self.assertEqual(rows[project.pk].wait_reason, "Issue needs a design decision.")
        self.assertNotContains(response, "private-fixture-label")
        self.assertNotContains(response, "Private fixture issue title")
        self.assertNotContains(response, "Private fixture issue body")

    def test_verified_merge_clears_dependency_wait(self):
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        project = self.issue_project("Music")
        self.issue(project, 1, state="closed")
        self.issue(project, 2, state="closed")
        body = "Depends on: #1\n\nPrerequisites #2"
        item = self.issue(project, 3, body=body)
        assess_issue(
            item, prerequisites=[{"number": 2, "evidence": "Prerequisites #2"}]
        )
        QueueItem.objects.filter(pk=item.pk).update(
            source_metadata=item.source_metadata | {"assigned": True}
        )
        _, rows = self.rows(view="attention")
        self.assertEqual(
            rows[project.pk].wait_reason, "Issue is already assigned on GitHub."
        )
        QueueItem.objects.filter(pk=item.pk).update(
            source_metadata=item.source_metadata
        )
        response, rows = self.rows(view="waiting")
        self.assertIn("waiting on dependencies", rows[project.pk].wait_reason)
        self.assertNotContains(response, "Prerequisites #2")
        self.assertNotContains(response, item.assessment["reason"])

        for number in (1, 2):
            _, rows = self.rows(view="waiting")
            self.assertIn("waiting on dependencies", rows[project.pk].wait_reason)
            record_verified_merge(
                repository_id=99,
                issue_number=number,
                pull_number=20 + number,
                merge_sha="a" * 40,
                merged_at=timezone.now(),
                provenance="github-pr-read",
                operation_id=f"overview-merge-{number}",
            )
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)

        self.issue(project, 3, body=body + "\nEdited.", revision="b" * 64)
        _, rows = self.rows(view="attention")
        self.assertIn("changed since assessment", rows[project.pk].wait_reason)

    def test_issue_followup_keeps_its_existing_eligibility_without_assessment(self):
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        project = self.issue_project("Music")
        item = self.issue(project)
        QueueItem.objects.filter(pk=item.pk).update(
            followup={"pull_number": 22}, competing_pulls=[22]
        )
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)

    def test_malformed_directive_preserves_stale_and_ignored_assessment_states(self):
        project = self.issue_project("Music")
        item = assess_issue(self.issue(project))
        edited = self.issue(project, body="Depends on: other/repo#1", revision="b" * 64)
        self.assertTrue(edited.selection_error)
        _, rows = self.rows(view="attention")
        self.assertEqual(
            rows[project.pk].wait_reason,
            "A queued issue changed since assessment. See Queue.",
        )

        QueueItem.objects.filter(pk=item.pk).update(assessment={"ignored": True})
        self.issue(project, body="Depends on: #1 or #2", revision="c" * 64)
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[project.pk].wait_reason, "A queued issue was ignored. See Queue."
        )

        QueueItem.objects.filter(pk=item.pk).update(followup={"pull_number": 22})
        _, rows = self.rows(view="attention")
        self.assertEqual(
            rows[project.pk].wait_reason,
            "A queued issue needs selection review. See Queue.",
        )

    def test_author_restriction_explains_the_wait(self):
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        project = self.issue_project("Music")
        item = self.issue(project, author_id=73)
        assess_issue(item)
        _, rows = self.rows(view="attention")
        self.assertEqual(rows[project.pk].wait_reason, "Issue author is not permitted.")

        Project.objects.filter(pk=project.pk).update(permitted_author_ids=[73])
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_daily_analysis_wait_uses_the_current_queue_reason(self):
        reader = self.enable_read_only_runner()
        project = self.project(
            "Scan",
            mode=ProjectMode.PRIVATE,
            monitored=True,
            analyze_project=True,
            validation_profile=ValidationChecks.STDLIB,
            github_repository_id=80,
            github_owner_id=81,
            base_branch="main",
        )
        self.approve_runner(project)
        today = timezone.now().astimezone(UTC).date()
        item = QueueItem.objects.create(
            project=project,
            source=QueueItem.Source.ANALYSIS,
            title="Scan",
            github_repository_id=80,
            source_metadata={
                "repository_id": 80,
                "owner_id": 81,
                "branch": "main",
                "sha": "a" * 40,
                "day": today.isoformat(),
            },
            analysis_last_claim_day=today,
        )
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[project.pk].wait_reason,
            "Waiting for the next scheduled project analysis.",
        )
        QueueItem.objects.filter(pk=item.pk).update(analysis_last_claim_day=None)
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)

        Credential.objects.filter(pk=reader.pk).update(revoked_at=timezone.now())
        _, rows = self.rows(view="waiting")
        self.assertIn("model and GitHub read access", rows[project.pk].wait_reason)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_queued_review_waits_on_revoked_reader_or_disabled_review_workflow(self):
        reader = self.enable_read_only_runner()
        project = review_project(fix_issues=True, mode=ProjectMode.PRIVATE)
        self.approve_runner(project)
        QueueItem.objects.create(
            project=project,
            source=QueueItem.Source.PULL,
            pull_number=1,
            github_repository_id=99,
            source_metadata=pull(),
            title="Review",
        )
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)

        Credential.objects.filter(pk=reader.pk).update(revoked_at=timezone.now())
        _, rows = self.rows(view="waiting")
        self.assertIn("model and GitHub read credential", rows[project.pk].wait_reason)

        project.review_prs = False
        project.save(update_fields=["review_prs"])
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[project.pk].wait_reason, "Project pull request review is disabled."
        )

    def test_capacity_wait_applies_to_ordinary_coding_and_excludes_followups(self):
        RunnerSettings.objects.filter(pk=1).update(enabled=True)
        project = self.project(
            "Music",
            mode=ProjectMode.CONTRIBUTE,
            monitored=True,
            fix_issues=True,
            publish_prs=True,
            github_repository_id=50,
            github_owner_id=51,
        )
        self.approve_runner(project)
        run = self.publication(project, 22)
        QueueItem.objects.filter(pk=run.item_id).update(
            status=QueueItem.Status.SUCCEEDED
        )
        QueueItem.objects.create(
            project=project, title="Follow-up", followup={"pull_number": 22}
        )
        _, rows = self.rows(view="waiting")
        self.assertNotIn(project.pk, rows)
        QueueItem.objects.create(project=project, title="New work")
        _, rows = self.rows(view="waiting")
        self.assertIn("open pull request limit (1)", rows[project.pk].wait_reason)

    def test_disabled_fix_workflow_explains_queued_coding_waits(self):
        paused = self.project("Paused", mode=ProjectMode.PRIVATE, review_prs=True)
        QueueItem.objects.create(project=paused, title="Manual work")
        review = self.project(
            "Review", mode=ProjectMode.PRIVATE, monitored=True, review_prs=True
        )
        QueueItem.objects.create(
            project=review,
            source=QueueItem.Source.GITHUB,
            title="Queued issue",
            issue_state=QueueItem.IssueState.OPEN,
        )
        _, rows = self.rows(view="waiting")
        self.assertEqual(
            rows[paused.pk].wait_reason,
            "Native coding requires Fix issues on this project.",
        )
        self.assertEqual(
            rows[review.pk].wait_reason,
            "Queued issues wait until Fix issues is enabled.",
        )

    def test_query_count_stays_bounded_as_projects_and_runs_accumulate(self):
        def add_project_with_runs(index):
            project = self.issue_project(f"Library {index}")
            self.issue(project, 1, state="closed")
            item = self.issue(project, 2, body="Prerequisites #1")
            assess_issue(
                item, prerequisites=[{"number": 1, "evidence": "Prerequisites #1"}]
            )
            self.run_for(item)
            self.run_for(item)

        add_project_with_runs(0)
        with CaptureQueriesContext(connection) as single:
            response, _ = self.rows()
        self.assertEqual(response.context["project_total"], 1)

        for index in range(1, 10):
            add_project_with_runs(index)
        with CaptureQueriesContext(connection) as full:
            response, rows = self.rows()
        self.assertEqual(response.context["project_total"], 10)
        self.assertTrue(all(row.last_activity for row in rows.values()))
        self.assertEqual(len(full), len(single))
