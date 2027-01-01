from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode, ValidationChecks
from runner_control.auth import token_digest
from runner_control.models import Run, RunnerIdentity, RunnerSettings
from runner_control.plan_presentation import documentation_catalog_is_safe
from runner_control.test_support import approve_test_project, provision_test_profile
from viberr_runner.triage import triage_context

from .decisions import (
    TRIAGE_FAILED_REASON,
    TRIAGE_STOPPED_REASON,
    assessment_state,
    triage_identity,
)
from .models import QueueItem
from .services import (
    change_issue_readiness,
    claim_item,
    delete_queue_item,
    finish_triage,
    import_issue,
    record_verified_merge,
    reserve_triage,
    reset_stale_issues,
)
from .test_fixtures import assess_issue
from .test_selection import selected_project, source_issue


def import_test_issue(project, number, **values):
    import_issue(project=project, **source_issue(number, **values))
    return project.items.get(issue_number=number)


def stale_test_issue(project, number):
    assess_issue(import_test_issue(project, number))
    return import_test_issue(project, number, revision="f" * 64)


class QueueReadinessTests(TestCase):
    def setUp(self):
        self.project = selected_project(mode=ProjectMode.PRIVATE)
        self.index = reverse("index")

    def row(self, item, **filters):
        response = self.client.get(self.index, {"q": item.title, **filters})
        return next(row for row in response.context["items"] if row.pk == item.pk)

    def action(self, item, action, *, token=None):
        if token is None:
            token = self.row(item).readiness["version"]
        return self.client.post(
            reverse("issue_readiness", args=[item.pk]),
            {"action": action, "version": token},
        )

    def bulk_reset(self, shown, **data):
        return self.client.post(
            reverse("reset_stale_issues"),
            {"scope": shown["project_id"], "snapshot": shown["snapshot"], **data},
        )

    def test_all_readiness_states_are_filterable_with_reasons(self):
        ready = assess_issue(import_test_issue(self.project, 1))
        waiting = assess_issue(
            import_test_issue(self.project, 2, body="Depends on: #1")
        )
        needs_input = assess_issue(import_test_issue(self.project, 3))
        needs_input.assessment.update(
            recommendation="needs_input", question="Which interface should be public?"
        )
        skipped = assess_issue(import_test_issue(self.project, 4))
        skipped.assessment.update(recommendation="skipped", reason="Duplicate of #1.")
        for item in (needs_input, skipped):
            QueueItem.objects.filter(pk=item.pk).update(assessment=item.assessment)
        stale = stale_test_issue(self.project, 5)
        ignored = import_test_issue(self.project, 6)
        self.assertEqual(self.action(ignored, "ignore").status_code, 302)
        awaiting = import_test_issue(self.project, 7)
        for state, item in {
            "ready": ready,
            "waiting": waiting,
            "needs_input": needs_input,
            "skipped": skipped,
            "stale": stale,
            "ignored": ignored,
            "awaiting_triage": awaiting,
        }.items():
            with self.subTest(state=state):
                response = self.client.get(self.index, {"readiness": state})
                self.assertEqual(
                    [row.pk for row in response.context["items"]], [item.pk]
                )
                self.assertTrue(response.context["items"][0].readiness["reason"])
                self.assertEqual(response.context["status_links"][1]["count"], 1)
        self.assertEqual(
            self.row(waiting).readiness["blockers"],
            [{"number": 1, "url": "https://github.com/example/repo/issues/1"}],
        )
        self.assertTrue(self.row(stale).readiness["assessment"]["previous"])
        self.assertEqual(
            self.row(stale).readiness["assessment"]["at"].isoformat(),
            stale.assessment["assessed_at"],
        )
        self.assertIn("Which interface", self.row(needs_input).readiness["reason"])

    def test_filter_applies_before_pagination_and_project_warning_is_unique(self):
        QueueItem.objects.bulk_create(
            QueueItem(project=self.project, title=f"Manual {index}")
            for index in range(27)
        )
        ready = [
            assess_issue(import_test_issue(self.project, number)) for number in (1, 2)
        ]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                self.index, {"readiness": "ready", "project": self.project.pk}
            )
        self.assertEqual(
            [row.pk for row in response.context["items"]], [item.pk for item in ready]
        )
        self.assertEqual(response.context["page"].paginator.count, 2)
        warnings = list(response.context["readiness_project_warnings"])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["url"], reverse("project_list"))
        self.assertEqual(response.context["queue_count"], 0)
        [candidate_query] = [
            query["sql"] for query in queries if 'AS "readiness_source"' in query["sql"]
        ]
        self.assertNotIn('"work_queue_queueitem"."instructions"', candidate_query)

    def test_project_notice_includes_distinct_workflow_problems(self):
        Project.objects.filter(pk=self.project.pk).update(
            validation_profile=ValidationChecks.UNSUPPORTED
        )
        import_test_issue(self.project, 1)
        assess_issue(import_test_issue(self.project, 2))
        assess_issue(import_test_issue(self.project, 3))
        response = self.client.get(self.index)
        [warning] = response.context["readiness_project_warnings"]
        self.assertIn("Confirm the runner", warning["reason"])
        self.assertEqual(warning["reason"].count("No supported checks"), 1)

    @override_settings(
        VIBERR_CREDENTIAL_KEY=TEST_KEY,
        VIBERR_API_TOKEN="fixture-queue-catalog-token",
    )
    def test_unsafe_documentation_appears_once_as_project_setup(self):
        url = "https://docs.example.com/fixture-queue-catalog-token"
        self.project.documentation_urls = [url]
        self.project.validation_profile = ValidationChecks.STDLIB
        runner = RunnerIdentity.objects.create(name="Documentation setup")
        approve_test_project(self.project, provision_test_profile(runner, writer=False))
        first = assess_issue(import_test_issue(self.project, 1))
        second = assess_issue(import_test_issue(self.project, 2))
        with patch(
            "runner_control.documentation_approvals.documentation_catalog_is_safe",
            wraps=documentation_catalog_is_safe,
        ) as check:
            response = self.client.get(self.index, {"readiness": "ready"})

        self.assertEqual(
            {row.pk for row in response.context["items"]}, {first.pk, second.pk}
        )
        check.assert_called_once()
        [warning] = response.context["readiness_project_warnings"]
        self.assertEqual(warning["url"], reverse("project_list"))
        self.assertContains(
            response,
            "Project documentation approval is unavailable; review Advanced settings.",
            count=1,
        )
        self.assertNotContains(response, "fixture-queue-catalog-token")

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_mixed_project_notice_keeps_analysis_wait_compact(self):
        self.project.analyze_project = True
        self.project.fix_issues = False
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save()
        Project.objects.filter(pk=self.project.pk).update(sync_analysis_failed=False)
        runner = RunnerIdentity.objects.create(name="Analysis setup")
        profile = provision_test_profile(runner, writer=False)
        approve_test_project(self.project, profile)
        RunnerSettings.objects.filter(pk=profile.pk).update(
            analysis_model="invalid model"
        )
        for title in ("Manual task", "Other manual task"):
            QueueItem.objects.create(project=self.project, title=title)
        QueueItem.objects.create(
            project=self.project,
            source=QueueItem.Source.ANALYSIS,
            title="Project analysis",
            github_repository_id=self.project.github_repository_id,
            source_metadata={
                "repository_id": self.project.github_repository_id,
                "owner_id": self.project.github_owner_id,
                "branch": self.project.base_branch,
                "sha": "a" * 40,
                "day": timezone.now().astimezone(UTC).date().isoformat(),
            },
        )
        response = self.client.get(self.index)
        [warning] = response.context["readiness_project_warnings"]
        self.assertEqual(
            warning["reason"], "Native coding requires Fix issues on this project."
        )
        self.assertEqual(
            warning["analysis_notes"],
            ["Check the model and GitHub read access in Code Runners."],
        )
        self.assertContains(response, warning["reason"], count=1)
        self.assertContains(
            response,
            '<span class="cell-note warning-text analysis-wait">'
            "Check the model and GitHub read access in Code Runners.</span>",
            count=1,
            html=True,
        )

    def test_filter_evaluates_issue_assignment_from_source(self):
        assigned = import_test_issue(self.project, 1, assigned=True)
        unassigned = import_test_issue(self.project, 2, assigned=False)
        for state, item in (("waiting", assigned), ("awaiting_triage", unassigned)):
            with self.subTest(state=state):
                response = self.client.get(self.index, {"readiness": state})
                self.assertEqual(
                    [row.pk for row in response.context["items"]], [item.pk]
                )

    def test_bulk_reset_uses_full_selected_project_scope_and_is_replay_safe(self):
        QueueItem.objects.bulk_create(
            QueueItem(project=self.project, title=f"Manual {index}")
            for index in range(25)
        )
        stale = [stale_test_issue(self.project, number) for number in (1, 2, 3)]
        other = selected_project(
            repository_url="https://github.com/example/other", github_repository_id=100
        )
        outside = stale_test_issue(other, 1)
        response = self.client.get(
            self.index, {"project": self.project.pk, "q": "Manual"}
        )
        self.assertEqual(response.context["page"].paginator.count, 25)
        snapshot = response.context["stale_reset"]
        self.assertEqual(snapshot["count"], 3)
        self.assertEqual(snapshot["scope"], self.project.name)
        self.assertEqual(self.bulk_reset(snapshot, scope="all").status_code, 400)
        self.assertEqual(
            self.bulk_reset(snapshot, snapshot="tampered").status_code, 400
        )
        self.assertEqual(self.bulk_reset(snapshot).status_code, 302)
        for item in stale:
            item.refresh_from_db()
            self.assertEqual(item.assessment, {})
            self.assertEqual(item.assessment_history[0]["event"], "reset")
            self.assertIsNone(claim_item(item))
        self.assertEqual(self.bulk_reset(snapshot).status_code, 302)
        outside.refresh_from_db()
        self.assertEqual(assessment_state(outside)[0], "stale")
        self.assertEqual(
            len(QueueItem.objects.get(pk=stale[0].pk).assessment_history), 3
        )

    def test_bulk_skips_later_edits_reopens_deletes_ignores_and_new_stale_issues(self):
        edited, reopened, deleted, ignored, closed, unchanged = [
            stale_test_issue(self.project, number) for number in range(1, 7)
        ]
        snapshot = self.client.get(self.index).context["stale_reset"]
        self.assertEqual(snapshot["count"], 6)
        import_test_issue(self.project, edited.issue_number, revision="e" * 64)
        import_test_issue(
            self.project, reopened.issue_number, revision="f" * 64, state="closed"
        )
        import_test_issue(self.project, reopened.issue_number, revision="f" * 64)
        delete_queue_item(deleted)
        self.action(ignored, "ignore")
        import_test_issue(
            self.project, closed.issue_number, revision="f" * 64, state="closed"
        )
        later = stale_test_issue(self.project, 7)
        self.assertEqual(self.bulk_reset(snapshot).status_code, 302)
        unchanged.refresh_from_db()
        self.assertEqual(unchanged.assessment, {})
        for item in (edited, reopened, deleted, ignored, closed, later):
            item.refresh_from_db()
            self.assertTrue(item.assessment)
        absent = self.client.get(self.index, {"project": "bogus"})
        self.assertIsNone(absent.context["stale_reset"])
        duplicate = self.client.get(f"{self.index}?project={self.project.pk}&project=")
        self.assertIsNone(duplicate.context["stale_reset"])

    def test_stale_snapshot_cannot_reset_reserved_issue(self):
        item = import_test_issue(self.project, 1)
        self.assertIsNotNone(reserve_triage(item, run_id=uuid4()))
        item = import_test_issue(self.project, 1, revision="f" * 64)
        self.assertIsNone(self.client.get(self.index).context["stale_reset"])
        self.assertEqual(self.row(item).readiness["action"], "ignore")
        self.assertEqual(
            reset_stale_issues([(item.pk, item.project_id, item.assessment_version)]), 0
        )
        item.refresh_from_db()
        self.assertIsNotNone(item.claim_token)
        self.assertEqual(assessment_state(item)[0], "stale")

    def test_single_reset_preserves_holds_and_rejects_stale_row_versions(self):
        item = stale_test_issue(self.project, 1)
        old_token = self.row(item).readiness["version"]
        held = import_test_issue(
            self.project, 1, revision="e" * 64, labels=["viberr:hold"]
        )
        self.assertEqual(self.action(held, "reset", token=old_token).status_code, 302)
        held.refresh_from_db()
        self.assertEqual(assessment_state(held)[0], "stale")
        self.assertEqual(self.action(held, "reset").status_code, 302)
        held.refresh_from_db()
        self.assertEqual(held.issue_labels, ["viberr:hold"])
        self.assertEqual(held.assessment, {})
        self.assertIsNone(reserve_triage(held, run_id=uuid4()))
        self.assertIsNone(claim_item(held))
        self.assertEqual(self.row(held).readiness["reason"], "Issue is held on GitHub.")

    def test_ignore_disposes_of_triage_receipt_without_releasing_ownership(self):
        item = import_test_issue(self.project, 1)
        runner = RunnerIdentity.objects.create(name="Readiness triage")
        run_id = uuid4()
        reserved = reserve_triage(item, run_id=run_id)
        run = Run.objects.create(
            id=run_id,
            runner=runner,
            item=reserved,
            state=Run.State.ACTIVE,
            active_slot=1,
            source_snapshot=triage_identity(reserved),
            configuration_snapshot={
                "workflow": "triage",
                "access_version": self.project.access_version,
            },
            claim_digest=token_digest(str(reserved.claim_token)),
        )
        self.assertEqual(self.action(item, "ignore").status_code, 302)
        item.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(item.claim_token, reserved.claim_token)
        self.assertEqual(run.active_slot, 1)
        self.assertIsNone(run.cancellation_requested_at)
        self.assertEqual(assessment_state(item)[0], "ignored")
        context = triage_context(
            number=1, title=item.title, body=item.instructions, comments=[], related=[]
        )
        self.assertTrue(
            finish_triage(
                item,
                claim_token=reserved.claim_token,
                run=run,
                context=context,
                assessment={
                    "recommendation": "ready",
                    "reason": "Clear scope",
                    "question": "",
                    "prerequisites": [],
                },
            )
        )
        item.refresh_from_db()
        self.assertIsNone(item.claim_token)
        self.assertEqual(item.assessment, {"ignored": True})

    def test_ignore_survives_closed_and_reopened_issue_until_restore(self):
        item = assess_issue(import_test_issue(self.project, 1))
        self.action(item, "ignore")
        closed = import_test_issue(self.project, 1, state="closed", revision="e" * 64)
        self.assertEqual(closed.status, QueueItem.Status.CLOSED)
        self.assertEqual(self.row(closed).readiness["state"], "ignored")
        item = import_test_issue(self.project, 1, revision="f" * 64)
        self.assertEqual(assessment_state(item)[0], "ignored")
        self.assertIsNone(claim_item(item))
        self.action(item, "restore")
        item.refresh_from_db()
        self.assertEqual(item.assessment, {})
        self.assertIsNone(claim_item(item))
        self.assertEqual(
            [row["event"] for row in item.assessment_history],
            ["restored", "ignored", "ready"],
        )

    def test_ignored_and_stale_dependencies_are_previous_evidence(self):
        prerequisite = {
            "number": 2,
            "evidence": "Explicit prerequisite from the previous issue text.",
        }
        ignored = assess_issue(
            import_test_issue(self.project, 1, body="Depends on: #2"),
            prerequisites=[prerequisite],
        )
        self.action(ignored, "ignore")
        stale = assess_issue(
            import_test_issue(self.project, 3, body="Depends on: #2"),
            prerequisites=[prerequisite],
        )
        stale = import_test_issue(
            self.project, 3, body="Depends on: #4", revision="e" * 64
        )
        record_verified_merge(
            repository_id=self.project.github_repository_id,
            issue_number=2,
            pull_number=100,
            merge_sha="a" * 40,
            merged_at=timezone.now(),
            provenance="github-pr-read",
            operation_id="queue-readiness-ignored-merge",
        )
        closed = import_test_issue(
            self.project, 1, body="Depends on: #4", revision="e" * 64, state="closed"
        )
        for item in (closed, stale):
            details = self.row(item).readiness
            self.assertTrue(details["assessment"]["previous"])
            self.assertEqual(details["blockers"], [])
            [entry] = details["assessment"]["prerequisites"]
            self.assertEqual(entry["number"], 2)
            self.assertEqual(entry["url"], "https://github.com/example/repo/issues/2")

    def test_foreign_and_malformed_prior_receipts_are_withheld(self):
        issues = [
            assess_issue(import_test_issue(self.project, number))
            for number in range(1, 3)
        ]
        for item, identity, ignored in (
            (
                issues[0],
                {**issues[0].assessment["identity"], "repository_id": 919},
                False,
            ),
            (
                issues[1],
                {**issues[1].assessment["identity"], "assessment_version": "1"},
                True,
            ),
        ):
            item.assessment.update(
                identity=identity, reason="Unrelated private context."
            )
            if ignored:
                item.assessment.update(ignored=True)
            QueueItem.objects.filter(pk=item.pk).update(assessment=item.assessment)
            self.assertIsNone(self.row(item).readiness["assessment"])
        self.assertNotContains(
            self.client.get(self.index), "Unrelated private context."
        )

    def test_ignore_cannot_mutate_active_fix_and_routes_require_csrf(self):
        item = assess_issue(import_test_issue(self.project, 1))
        token = self.row(item).readiness["version"]
        self.assertIsNotNone(claim_item(item))
        self.assertEqual(self.action(item, "ignore", token=token).status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.RUNNING)
        self.assertIsNotNone(item.claim_token)
        self.assertNotIn("ignored", item.assessment)
        other = import_test_issue(self.project, 2)
        self.assertEqual(self.action(other, "ignore", token=token).status_code, 400)
        browser = Client(enforce_csrf_checks=True)
        for url in (
            reverse("issue_readiness", args=[other.pk]),
            reverse("reset_stale_issues"),
        ):
            self.assertEqual(browser.get(url).status_code, 405)
            self.assertEqual(browser.post(url, {}).status_code, 403)

    def test_merge_releases_only_unchanged_assessment(self):
        import_test_issue(self.project, 1)
        waiting = assess_issue(
            import_test_issue(self.project, 2, body="Depends on: #1")
        )
        stale = assess_issue(import_test_issue(self.project, 3, body="Depends on: #1"))
        stale = import_test_issue(
            self.project, 3, body="Depends on: #1", revision="f" * 64
        )
        self.assertEqual(self.row(waiting).readiness["state"], "waiting")
        queued = self.client.get(self.index)
        self.assertContains(queued, "Waiting for dependency")
        self.assertContains(queued, "Waiting for verified merge of #1.")
        self.assertContains(queued, "A human must merge the prerequisite pull request.")
        record_verified_merge(
            repository_id=self.project.github_repository_id,
            issue_number=1,
            pull_number=100,
            merge_sha="a" * 40,
            merged_at=timezone.now(),
            provenance="github-pr-read",
            operation_id="queue-readiness-merge",
        )
        self.assertEqual(self.row(waiting).readiness["state"], "ready")
        self.assertEqual(self.row(waiting).readiness["blockers"], [])
        self.assertNotContains(self.client.get(self.index), "Waiting for dependency")
        self.assertEqual(self.row(stale).readiness["state"], "stale")
        self.assertIsNone(claim_item(stale))
        self.assertIsNotNone(claim_item(waiting))

    def test_sensitive_assessment_and_malformed_history_are_withheld(self):
        item = assess_issue(import_test_issue(self.project, 1))
        item.assessment["reason"] = "Authorization: Bearer madeupprivatecredential"
        item.assessment["prerequisites"] = [
            {"number": 2, "evidence": "<script>alert(1)</script>"}
        ]
        QueueItem.objects.filter(pk=item.pk).update(
            assessment=item.assessment,
            assessment_history=[
                {"event": "unsafe-provider-response", "at": "today"},
                {"event": []},
            ],
        )
        item = import_test_issue(self.project, 1, revision="f" * 64)
        row = self.row(item)
        self.assertEqual(
            row.readiness["assessment"]["reason"], "Assessment text withheld."
        )
        self.assertEqual(
            [event["label"] for event in row.readiness["history"]],
            ["Assessment became stale", "Recommended ready"],
        )
        response = self.client.get(self.index)
        self.assertNotContains(response, "madeupprivatecredential")
        self.assertNotContains(response, "unsafe-provider-response")
        self.assertNotContains(response, "<script>alert(1)</script>")

    def test_legacy_terminal_receipts_seed_safe_history_and_preserve_details(self):
        at = timezone.now().isoformat()
        for number, event, reason in (
            (1, "failed", TRIAGE_FAILED_REASON),
            (2, "stopped", TRIAGE_STOPPED_REASON),
            (3, "", "Private provider output"),
            (4, "", TRIAGE_FAILED_REASON),
        ):
            with self.subTest(number=number):
                item = import_test_issue(self.project, number)
                receipt = {
                    "identity": triage_identity(item),
                    "assessed_at": at,
                    "error": reason,
                }
                if number == 4:
                    receipt["extra"] = "Private provider output"
                QueueItem.objects.filter(pk=item.pk).update(assessment=receipt)
                stale = import_test_issue(self.project, number, revision="e" * 64)
                details = self.row(stale).readiness["assessment"]
                if event:
                    self.assertTrue(details["previous"])
                    self.assertEqual(details["reason"], reason)
                else:
                    self.assertIsNone(details)
                self.action(stale, "reset")
                stale.refresh_from_db()
                history = [{"event": event, "at": at}] if event else []
                self.assertEqual(stale.assessment_history[2:], history)


class QueueReadinessConcurrencyTests(TransactionTestCase):
    def test_reset_queued_behind_sync_rechecks_the_locked_issue_version(self):
        project = selected_project(mode=ProjectMode.PRIVATE)
        item = stale_test_issue(project, 1)
        waiting_on_project = Event()
        snapshot = [(item.pk, project.pk, item.assessment_version)]

        def signal_lock(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and "projects_project" in sql:
                waiting_on_project.set()
            return execute(sql, params, many, context)

        def reset():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                with connection.execute_wrapper(signal_lock):
                    return reset_stale_issues(snapshot)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                changed = import_test_issue(project, 1, revision="e" * 64)
                future = pool.submit(reset)
                self.assertTrue(waiting_on_project.wait(5))
                self.assertFalse(future.done())
            self.assertEqual(future.result(timeout=5), 0)
        item.refresh_from_db()
        self.assertEqual(item.assessment_version, changed.assessment_version)
        self.assertEqual(assessment_state(item)[0], "stale")


class QueueReadinessMigrationTests(TransactionTestCase):
    def test_history_upgrade_preserves_existing_receipt_and_version(self):
        executor = MigrationExecutor(connection)
        after = executor.loader.graph.leaf_nodes()
        before = [
            (
                ("work_queue", "0007_queueitem_assessment")
                if app == "work_queue"
                else (app, name)
            )
            for app, name in after
        ]
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(after))
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        project = old.get_model("projects", "Project").objects.create(
            name="Existing project",
            repository_url="https://github.com/example/existing.git",
        )
        version = 9
        at = timezone.now().isoformat()
        assessment = {
            "identity": {
                "repository_id": 99,
                "issue_id": 1001,
                "number": 1,
                "revision": "a" * 64,
                "assessment_version": version,
            },
            "assessed_at": at,
            "input_digest": "b" * 64,
            "recommendation": "ready",
            "reason": "Existing private assessment.",
            "question": "",
            "prerequisites": [],
        }
        item_id = (
            old.get_model("work_queue", "QueueItem")
            .objects.create(
                project=project,
                title="Existing issue",
                source="github",
                issue_number=1,
                issue_state="open",
                issue_revision="a" * 64,
                github_repository_id=99,
                github_issue_id=1001,
                assessment=assessment,
                assessment_version=version,
            )
            .pk
        )
        MigrationExecutor(connection).migrate(after)
        item = QueueItem.objects.get(pk=item_id)
        self.assertEqual(item.assessment, assessment)
        self.assertEqual(item.assessment_version, version)
        self.assertEqual(item.assessment_history, [])
        self.assertTrue(
            change_issue_readiness(
                item_id=item_id,
                project_id=project.pk,
                version=version,
                action="ignore",
            )
        )
        item.refresh_from_db()
        self.assertEqual(item.assessment_history[0]["event"], "ignored")
        self.assertEqual(item.assessment_history[1:], [{"event": "ready", "at": at}])
