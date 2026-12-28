import hashlib
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from runner_control.auth import token_digest
from runner_control.models import Run, RunnerIdentity, RunEvidence
from runner_control.secrets import issue_source_credential
from runner_control.services import RunConflict, claim_run
from runner_control.test_support import (
    claim_hints,
    approve_test_project,
    provision_controller,
    provision_test_profile,
)

from .github import GitHubAPIError, issue_data, read_issue
from .models import IssueDecision, QueueItem
from .services import (
    claim_item,
    claim_next,
    enqueue_item,
    import_issue,
    reconcile_issue_selection,
    record_verified_merge,
    refresh_issue_for_launch,
    requeue_items,
    source_wait_reason,
)
from .test_fixtures import assess_issue


def source_issue(number=1, **changes):
    now = timezone.now().isoformat()
    issue = dict(
        number=number,
        title=f"Issue {number}",
        body="Acceptance: tests pass",
        state="open",
        issue_id=1000 + number,
        author_id=42,
        author_login="owner",
        labels=[],
        created_at=now,
        updated_at=now,
        revision=hashlib.sha256(str(number).encode()).hexdigest(),
    )
    issue.update(changes)
    return issue


def source_repository(**changes):
    values = dict(
        repository_id=99,
        owner_id=42,
        repository_url="https://github.com/example/repo.git",
        default_branch="main",
    )
    values.update(changes)
    return values


def selected_project(**changes):
    values = dict(
        name="Selected",
        repository_url="https://github.com/example/repo",
        monitored=True,
        fix_issues=True,
        github_repository_id=99,
        github_owner_id=42,
        github_default_branch="main",
        base_branch="main",
    )
    values.update(changes)
    return Project.objects.create(**values)


class WorkSelectionTests(TestCase):
    def setUp(self):
        repository = patch(
            "work_queue.github.repository_metadata", return_value=source_repository()
        )
        repository.start()
        self.addCleanup(repository.stop)
        comments = patch("work_queue.github.issue_comments", return_value=[])
        comments.start()
        self.addCleanup(comments.stop)
        self.project = selected_project()

    def issue(self, number=1, **changes):
        import_issue(project=self.project, **source_issue(number, **changes))
        item = QueueItem.objects.get(project=self.project, issue_number=number)
        return item if item.assessment else assess_issue(item)

    def ready_issue(self, issue):
        import_issue(project=self.project, **issue)
        return assess_issue(self.project.items.get(issue_number=issue["number"]))

    def merge(self, number):
        return record_verified_merge(
            repository_id=99,
            issue_number=number,
            pull_number=200 + number,
            merge_sha="a" * 40,
            merged_at=timezone.now(),
            provenance="github-pr-read",
            operation_id=f"merge-{number}",
        )

    def test_reviewed_owner_issue_is_claimed_without_ready_label(self):
        item = self.issue()
        self.assertEqual(claim_next().pk, item.pk)

    def test_foreign_author_remains_visible_and_unclaimable(self):
        self.issue(author_id=43)
        self.assertIsNone(claim_next())
        self.assertContains(
            self.client.get(reverse("index")), "author is not permitted"
        )

    def test_explicit_author_ids_replace_owner_default(self):
        self.project.permitted_author_ids = [43]
        self.project.save()
        owner = self.issue()
        permitted = self.issue(2, author_id=43)
        self.assertEqual(claim_next().pk, permitted.pk)
        self.assertIsNone(claim_item(owner))

    def test_old_issue_waits_until_backfill_is_enabled(self):
        item = self.issue(created_at=(timezone.now() - timedelta(days=1)).isoformat())
        self.assertIn("Historical", source_wait_reason(item))
        self.project.backfill_issues = True
        self.project.save()
        self.assertEqual(claim_next().pk, item.pk)

    def test_incomplete_legacy_import_is_not_execution_permission(self):
        import_issue(project=self.project, number=1, title="Old", body="", state="open")
        self.assertIsNone(claim_next())

    def test_held_issue_cannot_be_claimed_with_stale_candidate(self):
        item = self.issue()
        self.issue(labels=["viberr:hold"])
        self.assertIsNone(claim_item(item))

    def test_legacy_hold_label_blocks_work(self):
        self.issue(labels=["vibearr:hold"])
        self.assertIsNone(claim_next())

    def test_closed_dependency_does_not_satisfy_merge_requirement(self):
        self.issue(state="closed")
        dependent = self.issue(2, body="Depends on: #1")
        self.assertIn("verified merge", source_wait_reason(dependent))
        self.assertIsNone(claim_next())

    def test_verified_merge_unlocks_dependency(self):
        self.issue(state="closed")
        dependent = self.issue(2, body="Depends on: #1")
        self.merge(1)
        self.assertEqual(claim_next().pk, dependent.pk)

    def test_missing_dependency_has_visible_reason(self):
        self.assertIn(
            "Missing dependency #3",
            source_wait_reason(self.issue(body="Depends on: #3")),
        )

    def test_cross_repository_dependency_is_rejected(self):
        self.assertIn(
            "cross-repository",
            source_wait_reason(self.issue(body="Depends on: owner/repo#3")),
        )

    def test_malformed_dependency_is_rejected(self):
        self.assertIn(
            "Malformed", source_wait_reason(self.issue(body="Depends on: #1 and #2"))
        )

    def test_cycle_is_rejected(self):
        first = self.issue(body="Depends on: #2")
        self.issue(2, body="Depends on: #1")
        self.assertIn("Cyclic", source_wait_reason(first))

    def test_priority_labels_govern_claim_order(self):
        low = self.issue(labels=["viberr:priority-low"])
        normal = self.issue(2)
        high = self.issue(3, labels=["viberr:priority-high"])
        self.assertEqual(
            [claim_next().pk for _ in range(3)], [high.pk, normal.pk, low.pk]
        )

    def reconcile_selection(self, competing=None):
        with transaction.atomic():
            project = Project.objects.select_for_update().get(pk=self.project.pk)
            reconcile_issue_selection(project, competing or {})

    def test_base_selection_rules_take_precedence_over_work_in_progress(self):
        self.issue(1, labels=["viberr:hold", "duplicate"], assigned=True)
        self.issue(2, author_id=77, assigned=True)
        self.issue(3, body="Depends on: #4", assigned=True)
        self.reconcile_selection({1: {8}, 2: {8}, 3: {8}})
        for number, reason in ((1, "held"), (2, "author"), (3, "Missing dependency")):
            item = QueueItem.objects.get(issue_number=number)
            self.assertIn(reason, source_wait_reason(item))
        self.assertFalse(IssueDecision.objects.exists())

    def test_assigned_issue_without_dependencies_skips_dependency_graph_query(self):
        item = self.issue(assigned=True)
        with CaptureQueriesContext(connection) as queries:
            self.assertIn("assigned", source_wait_reason(item))
        self.assertFalse(any('"selection_error"' in query["sql"] for query in queries))

    def test_explicit_labels_are_reconsidered_after_an_issue_edit(self):
        for number, label in enumerate(("Duplicate", "question", "needs design"), 1):
            self.issue(number, labels=[label])
        self.reconcile_selection()
        self.assertEqual(IssueDecision.objects.count(), 3)
        self.assertIsNone(claim_next())
        fixed = self.issue(2, labels=["bug"], revision="f" * 64)
        self.reconcile_selection()
        self.assertIn("changed since assessment", source_wait_reason(fixed))
        assess_issue(fixed)
        self.assertEqual(claim_next().pk, fixed.pk)
        self.assertEqual(IssueDecision.objects.count(), 3)

    def finish_attempt(self, number, outcome):
        self.issue(number)
        item = claim_next()
        self.assertEqual(item.issue_number, number)
        runner, _ = RunnerIdentity.objects.get_or_create(name="intake-history")
        run = Run.objects.create(
            runner=runner,
            item=item,
            state=Run.State.COMPLETED,
            native_outcome=outcome,
            source_snapshot=item.source_snapshot,
            finished_at=timezone.now(),
        )
        QueueItem.objects.filter(pk=item.pk).update(status=QueueItem.Status.FAILED)
        return run

    def test_only_changed_unsettled_intake_attempts_are_reconsidered(self):
        earlier = self.finish_attempt(1, "needs_info")
        rejected = self.finish_attempt(2, "rejected")
        failed = self.finish_attempt(3, "failed")
        delivered = self.finish_attempt(4, "rejected")
        RunEvidence.objects.create(
            run=delivered, operation_id=uuid4(), kind="native_delivery", payload={}
        )
        self.reconcile_selection()
        self.assertIsNone(claim_next())
        for number in (1, 2, 3, 4):
            self.issue(number, body="New reproduction", revision="e" * 64)
        self.reconcile_selection({2: {9}})
        self.assertIsNone(claim_next())
        assess_issue(self.project.items.get(pk=earlier.item_id))
        self.assertEqual(claim_next().pk, earlier.item_id)
        self.assertIsNone(claim_next())
        self.reconcile_selection()
        assess_issue(self.project.items.get(pk=rejected.item_id))
        self.assertEqual(claim_next().pk, rejected.item_id)
        self.assertIsNone(claim_next())
        earlier.refresh_from_db()
        self.assertEqual(earlier.source_snapshot["body"], "Acceptance: tests pass")
        self.assertEqual(earlier.native_outcome, "needs_info")
        for run in [failed, delivered]:
            run.item.refresh_from_db()
            self.assertEqual(run.item.status, QueueItem.Status.FAILED)

    def test_retained_intake_revision_survives_document_purge(self):
        run = self.finish_attempt(1, "needs_info")
        snapshot = {
            "purged": True,
            "revision": run.source_snapshot["revision"],
            "revision_version": 2,
        }
        Run.objects.filter(pk=run.pk).update(source_snapshot=snapshot)
        QueueItem.objects.filter(pk=run.item_id).update(source_snapshot=snapshot)
        self.reconcile_selection()
        self.assertIsNone(claim_next())
        self.issue(1, body="Clarified", revision="d" * 64, revision_version=2)
        self.reconcile_selection()
        assess_issue(self.project.items.get(pk=run.item_id))
        self.assertEqual(claim_next().pk, run.item_id)

    def test_branch_template_is_frozen_and_retained_on_retry(self):
        item = self.issue(body="Branch: feat/example")
        claimed = claim_next()
        self.assertEqual(claimed.branch_name, "feat/example")
        self.issue(body="Branch: feat/changed")
        requeue_items(QueueItem.objects.filter(pk=item.pk))
        assess_issue(self.project.items.get(pk=item.pk))
        self.assertEqual(claim_next().branch_name, "feat/example")

    def test_invalid_branch_is_not_claimed(self):
        self.issue(body="Branch: bad..branch")
        self.assertIsNone(claim_next())

    def test_base_branch_cannot_be_claimed(self):
        self.project.base_branch = "main"
        self.project.save()
        self.issue(body="Branch: main")
        self.assertIsNone(claim_next())

    def test_branch_collision_prevents_second_claim(self):
        first = self.issue(body="Branch: feat/shared")
        self.issue(2, body="Branch: feat/shared")
        self.assertEqual(claim_next().pk, first.pk)
        self.assertIsNone(claim_next())

    def test_fallbacks_are_distinct_for_manual_and_imported_work(self):
        imported = self.issue()
        manual = enqueue_item(project=self.project, title="Manual")
        self.assertEqual(
            claim_next().branch_name, f"viberr/issue-{imported.issue_number}"
        )
        self.assertEqual(claim_next().branch_name, f"viberr/manual-{manual.pk}")

    def test_running_snapshot_does_not_change_on_sync(self):
        self.issue()
        item = claim_next()
        snapshot = item.source_snapshot
        self.issue(body="New instructions", title="Edited")
        item.refresh_from_db()
        self.assertEqual(item.source_snapshot, snapshot)
        self.assertEqual(item.instructions, "Acceptance: tests pass")

    @patch("work_queue.github.read_issue", side_effect=GitHubAPIError("offline"))
    def test_fresh_read_failure_blocks_launch(self, read):
        self.issue()
        item = claim_next()
        with self.assertRaises(GitHubAPIError):
            refresh_issue_for_launch(
                item_id=item.pk, claim_token=item.claim_token, token="test"
            )

    def test_fresh_competition_is_discarded_when_repository_namespace_changes(self):
        fresh = source_issue()
        self.ready_issue(fresh)
        claimed = claim_next()
        runner = RunnerIdentity.objects.create(name="rename-check")
        run = Run.objects.create(
            item=claimed,
            runner=runner,
            state=Run.State.ACTIVE,
            active_slot=1,
            claim_digest=token_digest(str(claimed.claim_token)),
            configuration_snapshot={"issue_intake_required": True},
        )
        renamed = source_repository(
            repository_url="https://github.com/owner/renamed.git"
        )
        with (
            patch("runner_control.native_services.native_policy"),
            patch(
                "work_queue.github.repository_metadata",
                side_effect=[source_repository(), renamed],
            ),
            patch("work_queue.github.read_issue", return_value=fresh),
            patch("work_queue.github.open_pull_references", return_value={1: {9}}),
        ):
            with self.assertRaisesMessage(GitHubAPIError, "namespace changed"):
                refresh_issue_for_launch(
                    item_id=claimed.pk,
                    claim_token=claimed.claim_token,
                    token="test",
                    runner=runner,
                    run_id=run.pk,
                    mode="initial",
                )
        claimed.refresh_from_db()
        self.assertEqual(claimed.competing_pulls, [])
        self.assertNotIn("comments", claimed.source_snapshot)
        self.assertFalse(IssueDecision.objects.exists())

    def test_stale_claim_cannot_refresh_context(self):
        self.issue()
        item = claim_next()
        with self.assertRaises(ValidationError):
            refresh_issue_for_launch(item_id=item.pk, claim_token="stale", token="test")

    @patch("work_queue.github.repository_metadata")
    def test_paused_project_blocks_automatic_launch_before_provider_requests(
        self, metadata
    ):
        self.issue()
        item = claim_next()
        self.project.fix_issues = False
        self.project.save(update_fields=["fix_issues"])
        with self.assertRaisesMessage(ValidationError, "issue monitoring is disabled"):
            refresh_issue_for_launch(
                item_id=item.pk, claim_token=item.claim_token, token="test"
            )
        metadata.assert_not_called()

    def test_pause_during_source_refresh_leaves_existing_source_unchanged(self):
        self.issue()
        item = claim_next()
        before = QueueItem.objects.values().get(pk=item.pk)

        def read_issue(*args, **kwargs):
            self.project.monitored = False
            self.project.save(update_fields=["monitored"])
            return source_issue(state="closed", title="Outdated reply")

        with patch("work_queue.github.read_issue", side_effect=read_issue):
            with self.assertRaisesMessage(
                ValidationError, "issue monitoring is disabled"
            ):
                refresh_issue_for_launch(
                    item_id=item.pk, claim_token=item.claim_token, token="test"
                )
        self.assertEqual(QueueItem.objects.values().get(pk=item.pk), before)
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_authority_version, 0)

    def test_changed_source_blocks_launch_without_rewriting_snapshot(self):
        self.issue()
        item = claim_next()
        with patch(
            "work_queue.github.read_issue", return_value=source_issue(revision="f" * 64)
        ):
            with self.assertRaisesMessage(ValidationError, "changed after claim"):
                refresh_issue_for_launch(
                    item_id=item.pk, claim_token=item.claim_token, token="test"
                )
        item.refresh_from_db()
        self.assertNotEqual(item.source_snapshot["revision"], "f" * 64)

    def test_unchanged_discussion_matches_assessment_and_is_frozen_for_intake(self):
        original = source_issue()
        issue = self.ready_issue(original)
        comments = [{"id": 1, "body": "Check the existing integration."}]
        assess_issue(issue, comments=comments)
        item = claim_next()
        with (
            patch("work_queue.github.read_issue", return_value=original),
            patch("work_queue.github.issue_comments", return_value=comments),
        ):
            snapshot = refresh_issue_for_launch(
                item_id=item.pk, claim_token=item.claim_token, token="test"
            )
        self.assertEqual(snapshot["comments"], comments)
        self.assertEqual(snapshot["assessment"], issue.assessment)

    def test_new_discussion_prerequisite_invalidates_current_assessment(self):
        original = source_issue()
        issue = self.ready_issue(original)
        item = claim_next()
        with (
            patch("work_queue.github.read_issue", return_value=original),
            patch(
                "work_queue.github.issue_comments",
                return_value=[{"body": "Prerequisites #9"}],
            ),
        ):
            with self.assertRaisesMessage(
                ValidationError, "discussion changed since assessment"
            ):
                refresh_issue_for_launch(
                    item_id=item.pk, claim_token=item.claim_token, token="test"
                )
        item.refresh_from_db()
        self.assertEqual(item.issue_revision, issue.issue_revision)
        self.assertEqual(item.assessment, issue.assessment)
        self.assertGreater(item.assessment_version, issue.assessment_version)
        self.assertNotIn("comments", item.source_snapshot)
        requeue_items(QueueItem.objects.filter(pk=item.pk))
        self.assertIsNone(claim_next())

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_new_discussion_prerequisite_blocks_registered_ordinary_implementation(
        self,
    ):
        self.assert_discussion_blocks_continuation({})

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_new_discussion_prerequisite_blocks_registered_factory_build(self):
        self.assert_discussion_blocks_continuation({"factory": {"role": "build"}})

    def assert_discussion_blocks_continuation(self, implementation):
        fresh = source_issue()
        item = self.ready_issue(fresh)
        runner = RunnerIdentity.objects.create(name="assessed-intake")
        self.project.validation_profile = ValidationChecks.STDLIB
        approve_test_project(
            self.project, provision_test_profile(runner), publish_prs=True
        )
        run = claim_run(runner=runner, run_id=uuid4(), **claim_hints(runner))
        claim_token = run.item.claim_token
        selected = issue_source_credential(runner, run.pk, claim_token)
        source = {
            "runner": runner,
            "run_id": run.pk,
            "item_id": item.pk,
            "claim_token": claim_token,
            "token": selected["material"]["secret"],
            "credential": selected["credential"],
        }
        with (
            patch("work_queue.github.read_issue", return_value=fresh),
            patch("work_queue.github.open_pull_references", return_value={}),
            patch("work_queue.github.issue_comments", return_value=[]) as comments,
        ):
            frozen = refresh_issue_for_launch(**source, mode="initial")
            RunEvidence.objects.create(
                run=run,
                operation_id=uuid4(),
                kind="native_intent",
                payload={"kind": "agent", "data": {"factory": {"role": "intake"}}},
            )
            self.assertEqual(
                refresh_issue_for_launch(**source, mode="continuation"), frozen
            )
            RunEvidence.objects.create(
                run=run,
                operation_id=uuid4(),
                kind="native_intent",
                payload={"kind": "agent", "data": implementation},
            )
            comments.return_value = [{"body": "Prerequisites #9"}]
            with self.assertRaisesMessage(
                ValidationError, "discussion changed since assessment"
            ):
                refresh_issue_for_launch(**source, mode="continuation")
            self.assertEqual(comments.call_count, 3)
        item.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(item.issue_revision, fresh["revision"])
        self.assertEqual(item.assessment, frozen["assessment"])
        self.assertGreater(
            item.assessment_version,
            frozen["assessment"]["identity"]["assessment_version"],
        )
        self.assertEqual(item.source_snapshot, frozen)
        self.assertEqual(run.source_snapshot, frozen)

    def test_merge_operation_is_idempotent_and_conflicts_are_rejected(self):
        now = timezone.now()
        values = dict(
            repository_id=99,
            issue_number=1,
            pull_number=201,
            merge_sha="a" * 40,
            merged_at=now,
            provenance="github-pr-read",
            operation_id="op",
        )
        self.assertEqual(
            record_verified_merge(**values).pk, record_verified_merge(**values).pk
        )
        with self.assertRaises(ValidationError):
            record_verified_merge(**{**values, "merge_sha": "b" * 40})

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_approved_runner_api_cannot_bypass_hold(self):
        held = self.issue(labels=["viberr:hold"])
        ready = self.issue(2)
        self.runner = RunnerIdentity.objects.create(
            name="hold-check", token_digest=token_digest("runner-token")
        )
        provision_controller(self)
        self.project.validation_profile = ValidationChecks.STDLIB
        approve_test_project(
            self.project, provision_test_profile(self.runner), publish_prs=True
        )
        response = self.client.post(
            reverse("runner_claim"),
            {
                "run_id": str(uuid4()),
                **claim_hints(self.runner),
            },
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer runner-token",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["item"]["id"], ready.pk)
        held.refresh_from_db()
        self.assertEqual(held.status, QueueItem.Status.QUEUED)
        self.assertIsNone(held.claim_token)

    def test_reopening_completed_issue_does_not_requeue(self):
        item = self.issue()
        QueueItem.objects.filter(pk=item.pk).update(status="succeeded")
        self.issue(state="closed")
        self.issue(state="open")
        self.assertIsNone(claim_next())

    def test_stale_closure_does_not_remove_newer_open_issue_from_queue(self):
        now = timezone.now()
        item = self.issue(updated_at=now.isoformat())
        self.issue(state="closed", updated_at=(now - timedelta(seconds=1)).isoformat())
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertEqual(item.issue_state, QueueItem.IssueState.OPEN)

    def test_stale_reopening_does_not_restore_closed_issue_to_queue(self):
        now = timezone.now()
        item = self.issue(state="closed", updated_at=now.isoformat())
        self.issue(updated_at=(now - timedelta(seconds=1)).isoformat())
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.CLOSED)
        self.assertEqual(item.issue_state, QueueItem.IssueState.CLOSED)

    def test_expired_sync_lease_cannot_mutate_source(self):
        import uuid

        item = self.issue()
        lease = uuid.uuid4()
        Project.objects.filter(pk=self.project.pk).update(
            sync_lock_token=lease, sync_lock_until=timezone.now() - timedelta(seconds=1)
        )
        with self.assertRaisesMessage(ValidationError, "lease expired"):
            import_issue(
                project=self.project,
                sync_lock_token=lease,
                **source_issue(title="Stale importer"),
            )
        item.refresh_from_db()
        self.assertEqual(item.title, "Issue 1")

    def test_imported_branch_cannot_reserve_manual_fallback_or_block_queue(self):
        manual = enqueue_item(project=self.project, title="Manual first")
        self.issue(
            body=f"Branch: viberr/manual-{manual.pk}", labels=["viberr:priority-high"]
        )
        later = enqueue_item(project=self.project, title="Manual second")
        self.assertEqual(claim_next().pk, manual.pk)
        self.assertEqual(claim_next().pk, later.pk)
        self.assertIsNone(claim_next())

    def test_stale_provider_reply_cannot_authorize_saved_newer_revision(self):
        original = source_issue()
        self.ready_issue(original)
        claimed = claim_next()
        updated = {
            **original,
            "revision": "b" * 64,
            "body": "New instructions",
            "updated_at": (timezone.now() + timedelta(seconds=1)).isoformat(),
        }
        import_issue(project=self.project, **updated)
        with patch("work_queue.github.read_issue", return_value=original):
            with self.assertRaisesMessage(ValidationError, "changed after claim"):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        claimed.refresh_from_db()
        self.assertEqual(claimed.issue_revision, "b" * 64)
        self.assertEqual(claimed.source_snapshot["revision"], original["revision"])

    def test_foreign_directive_cannot_reserve_owner_fallback(self):
        self.issue(1, author_id=1337, body="Branch: viberr/issue-100")
        owner = self.issue(100)
        self.assertEqual(claim_next().pk, owner.pk)
        self.assertIsNone(claim_next())

    def test_held_directive_cannot_reserve_another_issue_branch(self):
        self.issue(1, labels=["viberr:hold"], body="Branch: feat/owner")
        owner = self.issue(100, body="Branch: feat/owner")
        self.assertEqual(claim_next().pk, owner.pk)

    def test_unclaimed_directive_cannot_reserve_manual_branch(self):
        manual = enqueue_item(project=self.project, title="Manual")
        self.issue(author_id=1337, body=f"Branch: viberr/manual-{manual.pk}")
        self.assertEqual(claim_next().pk, manual.pk)

    def test_explicit_alternate_base_also_protects_remote_default(self):
        self.project.base_branch = "release"
        self.project.save()
        item = self.issue(body="Branch: main")
        self.assertIn("base branch", source_wait_reason(item))
        self.assertIsNone(claim_next())

    def test_fresh_default_change_blocks_already_claimed_task_branch(self):
        self.project.base_branch = "release"
        self.project.save()
        original = source_issue(body="Branch: feat/candidate")
        self.ready_issue(original)
        claimed = claim_next()
        with (
            patch(
                "work_queue.github.repository_metadata",
                return_value=source_repository(default_branch="feat/candidate"),
            ),
            patch("work_queue.github.read_issue", return_value=original),
        ):
            with self.assertRaisesMessage(ValidationError, "base branch"):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        claimed.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(claimed.base_branch, "release")
        self.assertEqual(claimed.branch_name, "feat/candidate")
        self.assertEqual(self.project.github_default_branch, "feat/candidate")
        self.assertNotIn("comments", claimed.source_snapshot)

    def test_fresh_owner_transfer_revokes_default_former_owner(self):
        original = source_issue()
        self.ready_issue(original)
        claimed = claim_next()
        with (
            patch(
                "work_queue.github.repository_metadata",
                return_value=source_repository(owner_id=777),
            ),
            patch("work_queue.github.read_issue") as read,
        ):
            with self.assertRaisesMessage(
                RunConflict, "transferred repository ownership"
            ):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        read.assert_not_called()
        self.project.refresh_from_db()
        claimed.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 777)
        self.assertNotIn("comments", claimed.source_snapshot)
        requeue_items(QueueItem.objects.filter(pk=claimed.pk))
        claimed.refresh_from_db()
        self.assertIn("author is not permitted", source_wait_reason(claimed))
        self.assertIsNone(claim_next())

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_transfer_preserves_explicit_author_permission(self):
        self.project.permitted_author_ids = [42]
        self.project.save()
        original = source_issue()
        self.ready_issue(original)
        claimed = claim_next()
        with (
            patch(
                "work_queue.github.repository_metadata",
                return_value=source_repository(owner_id=777),
            ),
            patch("work_queue.github.read_issue") as read,
        ):
            with self.assertRaisesMessage(
                RunConflict, "transferred repository ownership"
            ):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        read.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 777)
        self.assertEqual(self.project.permitted_author_ids, [42])
        requeue_items(QueueItem.objects.filter(pk=claimed.pk))
        runner = RunnerIdentity.objects.create(
            name="transfer-retry", token_digest=token_digest("runner-token")
        )
        profile = provision_test_profile(runner)
        self.project.validation_profile = ValidationChecks.STDLIB
        approve_test_project(self.project, profile, publish_prs=True)
        run = claim_run(
            runner=runner,
            run_id=uuid4(),
            **claim_hints(runner),
        )
        self.assertEqual(run.item_id, claimed.pk)
        self.assertNotEqual(run.item.claim_token, claimed.claim_token)
        selected = issue_source_credential(runner, run.pk, run.item.claim_token)
        with (
            patch(
                "work_queue.github.repository_metadata",
                return_value=source_repository(owner_id=777),
            ),
            patch("work_queue.github.read_issue", return_value=original),
            patch("work_queue.github.open_pull_references", return_value={}),
        ):
            snapshot = refresh_issue_for_launch(
                item_id=run.item_id,
                claim_token=run.item.claim_token,
                token=selected["material"]["secret"],
                credential=selected["credential"],
                runner=runner,
                run_id=run.pk,
                mode="initial",
            )
        self.assertEqual(snapshot["metadata"]["author_id"], 42)

    def test_source_refresh_fences_project_reassignment_during_fetch(self):
        original = source_issue()
        self.ready_issue(original)
        claimed = claim_next()
        replacement = selected_project(name="Replacement")
        expected = {}

        def provider(project, number, token, **kwargs):
            QueueItem.objects.filter(pk=claimed.pk).update(project=replacement)
            expected.update(QueueItem.objects.values().get(pk=claimed.pk))
            return {**original, "state": "closed", "revision": "c" * 64}

        with patch("work_queue.github.read_issue", side_effect=provider):
            with self.assertRaisesMessage(ValidationError, "Project changed"):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        self.assertEqual(QueueItem.objects.values().get(pk=claimed.pk), expected)

    def assert_stale_repository_reply_preserves_newer_authority(self, newer):
        original = source_issue()
        self.ready_issue(original)
        claimed = claim_next()
        expected = QueueItem.objects.values().get(pk=claimed.pk)
        requests = []

        def repository(*args, **kwargs):
            requests.append(True)
            if len(requests) == 2:
                Project.objects.filter(pk=self.project.pk).update(**newer)
            return source_repository()

        with (
            patch("work_queue.github.repository_metadata", side_effect=repository),
            patch("work_queue.github.read_issue", return_value=original),
        ):
            with self.assertRaisesMessage(
                ValidationError, "Repository authority changed"
            ):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        self.project.refresh_from_db()
        for field, value in newer.items():
            self.assertEqual(getattr(self.project, field), value)
        self.assertEqual(QueueItem.objects.values().get(pk=claimed.pk), expected)

    def test_stale_owner_reply_cannot_restore_former_authority(self):
        self.assert_stale_repository_reply_preserves_newer_authority(
            {"github_owner_id": 777}
        )

    def test_stale_default_reply_cannot_unprotect_new_default(self):
        self.assert_stale_repository_reply_preserves_newer_authority(
            {"github_default_branch": "viberr/issue-1"}
        )

    def test_stale_canonical_url_cannot_override_accepted_rename(self):
        self.assert_stale_repository_reply_preserves_newer_authority(
            {"repository_url": "https://github.com/new-owner/repo.git"}
        )

    def test_newer_identical_observation_fences_older_provider_reply(self):
        from .services import accept_repository_observation, repository_authority_state

        original = source_issue()
        self.ready_issue(original)
        claimed = claim_next()
        requests = []

        def repository(*args, **kwargs):
            requests.append(True)
            if len(requests) == 2:
                current = Project.objects.get(pk=self.project.pk)
                accept_repository_observation(
                    project=current,
                    repository=source_repository(),
                    expected=repository_authority_state(current),
                )
            return source_repository()

        with (
            patch("work_queue.github.repository_metadata", side_effect=repository),
            patch("work_queue.github.read_issue", return_value=original),
        ):
            with self.assertRaisesMessage(
                ValidationError, "Repository authority changed"
            ):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_authority_version, 1)
        self.assertEqual(self.project.github_owner_id, 42)


class SourceMetadataTests(TestCase):
    def test_incomplete_provider_metadata_is_rejected(self):
        with self.assertRaises(GitHubAPIError):
            issue_data({"number": 1, "title": "Issue", "body": "", "state": "open"})


class FreshRepositoryAuthorityTests(TestCase):
    @patch("work_queue.github.github_read")
    def test_fresh_issue_requires_complete_assignee_evidence(self, read):
        project = selected_project()
        raw = dict(source_issue(), id=1001, user={"id": 42, "login": "owner"})
        read.return_value = (raw, {})
        with self.assertRaises(GitHubAPIError):
            read_issue(project, 1, "test", repository=source_repository())
        read.return_value = (dict(raw, assignees=[]), {})
        self.assertFalse(
            read_issue(project, 1, "test", repository=source_repository())["assigned"]
        )
        read.return_value = (dict(raw, assignees=[{"id": 12}]), {})
        self.assertTrue(
            read_issue(project, 1, "test", repository=source_repository())["assigned"]
        )

    def test_real_repository_response_transfer_is_applied_before_permission(self):
        project = selected_project()
        now = timezone.now().isoformat()
        raw = dict(
            number=1,
            id=1001,
            title="Owner work",
            body="Acceptance: pass",
            state="open",
            user={"id": 42, "login": "former-owner"},
            labels=[],
            assignees=[],
            created_at=now,
            updated_at=now,
        )
        import_issue(project=project, **issue_data(raw))
        assess_issue(project.items.get())
        claimed = claim_next()
        repository = dict(
            id=99,
            owner={"id": 777},
            html_url="https://github.com/new-owner/repo",
            default_branch="trunk",
        )

        def provider(path, token, etag=""):
            if path == "/repositories/99":
                return repository, {}
            if "/comments?" in path:
                return [], {}
            self.assertEqual(path, "/repos/new-owner/repo/issues/1")
            return raw, {}

        with patch("work_queue.github.github_read", side_effect=provider) as read:
            with self.assertRaisesMessage(
                RunConflict, "transferred repository ownership"
            ):
                refresh_issue_for_launch(
                    item_id=claimed.pk, claim_token=claimed.claim_token, token="test"
                )
        read.assert_called_once_with("/repositories/99", "test")
        project.refresh_from_db()
        self.assertEqual(project.github_owner_id, 777)
        self.assertEqual(project.github_default_branch, "trunk")
        self.assertEqual(
            project.repository_url, "https://github.com/new-owner/repo.git"
        )
        requeue_items(QueueItem.objects.filter(pk=claimed.pk))
        claimed.refresh_from_db()
        self.assertIn("author is not permitted", source_wait_reason(claimed))
