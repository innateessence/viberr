from uuid import uuid4

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from projects.models import Project, ProjectMode
from runner_control.auth import token_digest
from runner_control.models import Run, RunnerIdentity
from viberr_runner.triage import triage_context, validate_triage

from .decisions import (
    TRIAGE_FAILED_REASON,
    TRIAGE_STOPPED_REASON,
    issue_readiness,
    triage_identity,
)
from .models import QueueItem
from .services import (
    change_issue_readiness,
    claim_item,
    claimable_items,
    finish_triage,
    import_issue,
    record_verified_merge,
    reset_stale_issues,
    reserve_triage,
)
from .test_fixtures import assess_issue
from .test_selection import selected_project, source_issue

PREREQUISITES = {
    1: (),
    2: (1,),
    3: (2,),
    4: (2,),
    5: (2,),
    6: (4,),
    7: (5,),
    8: (6, 7),
    9: (3, 8),
    10: (9,),
    11: (9,),
    12: (10, 11),
    13: (10,),
    14: (12,),
    15: (13, 14),
    16: (15,),
}
RECOMMENDATION = {
    "recommendation": "ready",
    "reason": "The work and expected tests are clear.",
    "question": "",
    "prerequisites": [],
}


class IssueTriageTests(TestCase):
    def setUp(self):
        self.project = selected_project(mode=ProjectMode.PRIVATE)
        self.runner = RunnerIdentity.objects.create(name="issue-assessment")

    def issue(self, number=1, **changes):
        data = source_issue(number, **changes)
        import_issue(project=self.project, **data)
        return self.project.items.get(issue_number=number), data

    def reserve(self, item):
        run_id = uuid4()
        reserved = reserve_triage(item, run_id=run_id)
        self.assertIsNotNone(reserved)
        self.assertEqual(reserved.status, QueueItem.Status.QUEUED)
        self.assertEqual(reserved.source_snapshot, {})
        self.assertEqual(reserved.branch_name, "")
        self.assertIsNone(reserved.started_at)
        run = Run.objects.create(
            id=run_id,
            runner=self.runner,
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
        return reserved, run

    def complete(self, item, run, assessment=RECOMMENDATION, **options):
        self.assertTrue(
            finish_triage(
                item,
                claim_token=item.claim_token,
                run=run,
                assessment=assessment,
                **options,
            )
        )
        self.assertFalse(
            finish_triage(
                item, claim_token=item.claim_token, run=run, assessment=assessment
            )
        )
        Run.objects.filter(pk=run.pk).update(
            state=Run.State.COMPLETED, active_slot=None
        )
        item.refresh_from_db()
        self.assertIsNone(item.claim_token)

    def merge(self, number, *, repository_id=99):
        record_verified_merge(
            repository_id=repository_id,
            issue_number=number,
            pull_number=100 + number,
            merge_sha="a" * 40,
            merged_at=timezone.now(),
            provenance="github-pr-read",
            operation_id=f"merge-{repository_id}-{number}",
        )

    def test_current_needs_input_can_be_reassessed_only_by_a_versioned_action(self):
        item, _ = self.issue()
        reserved, run = self.reserve(item)
        self.complete(
            reserved,
            run,
            {
                **RECOMMENDATION,
                "recommendation": "needs_input",
                "reason": "This dependency needs clarification.",
                "question": "Which project supplies the dependency?",
            },
            context=triage_context(
                number=item.issue_number,
                title=item.title,
                body=item.instructions,
                comments=[],
                related=[],
            ),
        )
        self.assertEqual(issue_readiness(reserved)[0], "needs_input")
        version = reserved.assessment_version
        self.assertEqual(
            reset_stale_issues([[reserved.pk, self.project.pk, version]]), 0
        )
        action = {
            "item_id": reserved.pk,
            "project_id": self.project.pk,
            "version": version,
            "action": "reassess",
        }
        self.assertTrue(change_issue_readiness(**action))
        self.assertFalse(change_issue_readiness(**action))
        reserved.refresh_from_db()
        self.assertEqual(issue_readiness(reserved)[0], "awaiting_triage")
        self.assertIsNone(reserved.claim_token)
        self.assertEqual(reserved.assessment_history[0]["event"], "reassess")
        self.assertEqual(Run.objects.filter(item=reserved).count(), 1)

    def test_sixteen_issue_graph_releases_only_verified_prerequisites(self):
        for number, prerequisites in PREREQUISITES.items():
            line = "Prerequisites " + ", ".join(f"#{dep}" for dep in prerequisites)
            if number == 2:
                line = (
                    "**Stack** · [Full review order](https://github.com/innateessence/TokenTock/issues/1)"
                    f" · {line}"
                )
            body = (
                f"{line}\n\nSee roadmap issue #1."
                if prerequisites
                else "| Future work | #2, #16 |"
            )
            item, data = self.issue(number, body=body)
            self.assertIsNone(claim_item(item))
            reserved, run = self.reserve(item)
            self.assertIsNone(reserve_triage(item, run_id=uuid4()))
            context = triage_context(
                number=number, title=item.title, body=body, comments=[], related=[]
            )
            assessment = validate_triage(
                {
                    **RECOMMENDATION,
                    "prerequisites": [
                        {"number": dep, "evidence": line} for dep in prerequisites
                    ],
                },
                context,
            )
            self.assertEqual(assessment["recommendation"], "ready")
            self.complete(reserved, run, assessment, context=context)
            self.assertEqual(reserved.dependencies, [])
            self.assertEqual(
                [p["number"] for p in reserved.assessment["prerequisites"]],
                list(prerequisites),
            )
            import_issue(project=self.project, **data)
            item.refresh_from_db()
            self.assertEqual(item.assessment, reserved.assessment)

        issue_two = self.project.items.get(issue_number=2)
        self.merge(1, repository_id=100)
        self.assertEqual(
            issue_readiness(issue_two), ("waiting", "Waiting for verified merge of #1.")
        )
        self.assertIsNone(claim_item(issue_two))

        merged = set()
        for number in (None, 1, 2, 5, 4, 7, 6, 8, 3, 9, 11, 10, 13, 12, 14):
            if number:
                self.merge(number)
                merged.add(number)
            candidates = list(claimable_items(native=True, include_triage=True))
            self.assertFalse(any(item.needs_triage for item in candidates))
            self.assertEqual(
                {item.issue_number for item in candidates},
                {
                    n
                    for n, prerequisites in PREREQUISITES.items()
                    if n not in merged and set(prerequisites) <= merged
                },
            )
        self.issue(15, state="closed")
        final = self.project.items.get(issue_number=16)
        self.assertEqual(
            issue_readiness(final), ("waiting", "Waiting for verified merge of #15.")
        )
        self.merge(15)
        self.assertEqual(
            claim_item(final).source_snapshot["assessment"], final.assessment
        )

    def test_explicit_and_inferred_graph_conflicts_need_input(self):
        first, _ = self.issue(1, body="Depends on: #2")
        second, _ = self.issue(2, body="Prerequisites #1")
        assess_issue(first)
        assess_issue(
            second, prerequisites=[{"number": 1, "evidence": "Prerequisites #1"}]
        )
        self.assertEqual(
            issue_readiness(first), ("needs_input", "Cyclic issue dependencies.")
        )
        self.assertIsNone(claim_item(first))
        third, _ = self.issue(3, body="Prerequisites #99")
        assess_issue(
            third, prerequisites=[{"number": 99, "evidence": "Prerequisites #99"}]
        )
        self.assertEqual(
            issue_readiness(third), ("needs_input", "Missing dependency #99.")
        )

    def test_late_results_cannot_replace_edited_ignored_or_revoked_assessments(self):
        for number, change in enumerate(("edit", "ignore", "revoke", "close"), 1):
            with self.subTest(change=change):
                self.project.refresh_from_db()
                prior, data = self.issue(number)
                item, run = self.reserve(prior)
                if change == "edit":
                    import_issue(
                        project=self.project,
                        **{**data, "body": "Changed", "revision": "c" * 64},
                    )
                elif change == "ignore":
                    QueueItem.objects.filter(pk=item.pk).update(
                        assessment={"ignored": True}
                    )
                elif change == "revoke":
                    Project.objects.filter(pk=self.project.pk).update(
                        access_version=self.project.access_version + 1
                    )
                else:
                    import_issue(project=self.project, **{**data, "state": "closed"})
                self.complete(item, run)
                self.assertIsNone(claim_item(item))
                expected = {
                    "edit": "stale",
                    "ignore": "ignored",
                    "revoke": "awaiting_triage",
                    "close": "stale",
                }
                self.assertEqual(issue_readiness(item)[0], expected[change])

    def test_failure_is_private_and_stops_automatic_retries(self):
        item, _ = self.issue()
        reserved, run = self.reserve(item)
        self.complete(reserved, run, discard=True, error="untrusted provider response")
        self.assertNotIn("untrusted provider response", str(reserved.assessment))
        self.assertEqual(issue_readiness(reserved)[0], "needs_input")
        self.assertEqual(list(claimable_items(native=True, include_triage=True)), [])

    def test_terminal_assessments_do_not_retry_after_reconciliation_recovers(self):
        for number, reason in enumerate(
            (TRIAGE_STOPPED_REASON, TRIAGE_FAILED_REASON), 1
        ):
            with self.subTest(reason=reason):
                item, _ = self.issue(number)
                reserved, run = self.reserve(item)
                Project.objects.filter(pk=self.project.pk).update(
                    sync_error="GitHub unavailable"
                )
                if reason == TRIAGE_STOPPED_REASON:
                    now = timezone.now()
                    Run.objects.filter(pk=run.pk).update(
                        cancellation_requested_at=now,
                        cancellation_confirmed_at=now,
                    )
                    run.refresh_from_db()
                    self.complete(reserved, run, assessment=None, discard=True)
                else:
                    self.complete(
                        reserved, run, assessment=None, error="Provider call failed"
                    )
                self.assertEqual(issue_readiness(reserved), ("needs_input", reason))
                Project.objects.filter(pk=self.project.pk).update(sync_error="")
                self.assertFalse(
                    claimable_items(native=True, include_triage=True).exists()
                )
                self.assertIsNone(reserve_triage(reserved, run_id=uuid4()))

    def test_successful_assessments_still_require_current_reconciliation(self):
        item, _ = self.issue()
        reserved, run = self.reserve(item)
        context = triage_context(
            number=item.issue_number,
            title=item.title,
            body=item.instructions,
            comments=[],
            related=[],
        )
        Project.objects.filter(pk=self.project.pk).update(
            sync_error="GitHub unavailable"
        )
        self.complete(reserved, run, context=context)
        self.assertEqual(reserved.assessment, {})
        self.assertIsNone(claim_item(reserved))

    def test_completed_recommendation_without_valid_source_receipt_is_blocked(self):
        item, _ = self.issue()
        reserved, run = self.reserve(item)
        self.complete(reserved, run)
        self.assertEqual(issue_readiness(reserved)[0], "needs_input")
        self.assertIsNone(claim_item(reserved))

    def test_malformed_directives_preserve_stale_and_ignored_readiness(self):
        ready, _ = self.issue(1)
        assess_issue(ready)
        ignored, _ = self.issue(2)
        QueueItem.objects.filter(pk=ignored.pk).update(assessment={"ignored": True})
        for number, expected in ((1, "stale"), (2, "ignored"), (3, "needs_input")):
            with self.subTest(number=number):
                item, _ = self.issue(
                    number, body="Depends on: elsewhere/repo#4", revision="f" * 64
                )
                self.assertTrue(item.selection_error)
                self.assertEqual(issue_readiness(item)[0], expected)
                self.assertIsNone(claim_item(item))
        self.assertEqual(list(claimable_items(native=True, include_triage=True)), [])

    def test_ready_uses_latest_assessment_and_observe_does_not_assess(self):
        ready, _ = self.issue()
        assess_issue(ready)
        pending, _ = self.issue(2, labels=["viberr:priority-high"])
        candidates = list(claimable_items(native=True, include_triage=True))
        self.assertEqual(
            [(row.pk, row.needs_triage) for row in candidates],
            [(ready.pk, False), (pending.pk, True)],
        )
        old_candidate, new_ready = ready, QueueItem.objects.get(pk=ready.pk)
        assess_issue(new_ready)
        self.assertIsNone(claim_item(old_candidate))
        for malformed in (
            {"recommendation": "ready"},
            {**new_ready.assessment, "input_digest": "invalid"},
            {**new_ready.assessment, "assessed_at": "yesterday"},
        ):
            QueueItem.objects.filter(pk=ready.pk).update(assessment=malformed)
            self.assertIsNone(claim_item(new_ready))
        self.project.mode = ProjectMode.OBSERVE
        self.project.save(update_fields=["mode"])
        self.assertFalse(claimable_items(native=True, include_triage=True).exists())
        self.assertIsNone(reserve_triage(pending, run_id=uuid4()))

    def test_candidate_query_count_does_not_grow_with_issue_rows(self):
        first, _ = self.issue(1)
        assess_issue(first)
        self.issue(2, body="Depends on: #1")

        def query_count():
            with CaptureQueriesContext(connection) as queries:
                list(claimable_items(native=True, include_triage=True))
            return len(queries)

        count = query_count()
        for number in range(3, 24):
            item, _ = self.issue(number, body="Depends on: #1")
            if number % 2:
                assess_issue(item)
        self.assertEqual(query_count(), count)


class IssueAssessmentMigrationTests(TransactionTestCase):
    def test_upgrade_preserves_queued_running_and_completed_items_and_owned_run(self):
        executor = MigrationExecutor(connection)
        after = executor.loader.graph.leaf_nodes()
        before = [
            (
                ("work_queue", "0006_importjob_sync_attempt_at")
                if app == "work_queue"
                else (app, name)
            )
            for app, name in after
        ]
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(after))
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        project = old.get_model("projects", "Project").objects.create(
            name="Old", repository_url="https://github.com/example/old.git"
        )
        items = old.get_model("work_queue", "QueueItem")
        runner = old.get_model("runner_control", "RunnerIdentity").objects.create(
            name="Old runner"
        )
        token = uuid4()
        snapshot = {"revision": "a" * 64}
        for number, status in enumerate(("queued", "running", "succeeded"), 1):
            item = items.objects.create(
                project=project,
                title=status,
                status=status,
                source="github",
                issue_number=number,
                github_repository_id=99,
                source_snapshot=snapshot if status == "running" else {},
                claim_token=token if status == "running" else None,
            )
            if status == "running":
                run = old.get_model("runner_control", "Run").objects.create(
                    runner=runner,
                    item=item,
                    source_snapshot=snapshot,
                    state="active",
                    active_slot=1,
                    claim_digest=token_digest(str(token)),
                )
        MigrationExecutor(connection).migrate(after)
        self.assertEqual(
            list(
                QueueItem.objects.values_list(
                    "status", "assessment", "assessment_version"
                )
            ),
            [
                ("queued", {}, 0),
                ("running", {}, 0),
                ("succeeded", {}, 0),
            ],
        )
        active = Run.objects.get(pk=run.pk)
        self.assertEqual(active.active_slot, 1)
        self.assertEqual(active.item.claim_token, token)
        self.assertEqual(active.source_snapshot, snapshot)
