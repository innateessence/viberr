from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from credentials.models import Credential
from projects.models import Project
from viberr_runner.merge_github import MergeGitHub
from work_queue.models import MergeEvidence, QueueItem
from work_queue.services import (
    ISSUE_CLOSED_CANCELLATION,
    accept_repository_observation,
    claim_next,
    enqueue_item,
    import_issue,
    repository_authority_state,
)
from work_queue.test_selection import source_issue

from .deletion import delete_project
from .factory_delivery import validate_factory_workspace
from .models import Run
from .shared_selection import candidates
from .publication_observations import (
    claim_observation,
    finish_observation,
    observe_delivered_publications,
    observe_provider,
    observe_run,
    provider,
    selected_credential,
)
from .publication_services import capacity_wait_reason, outstanding_pull_numbers
from .retention import acknowledge, purge_run
from .secrets import secret_document
from .services import RunConflict, claim_run, finish_run
from .settings_models import ProjectRunnerSettings, RunnerSettings
from .test_native_protocol import NativeProtocolMixin
from .test_support import approve_test_project, claim_hints


class Provider(MergeGitHub):
    def __init__(self, workspace, pull, *, merged=False, state="open"):
        self.workspace, self.reference = workspace, pull
        self.owner_id = 456
        self.calls = []
        self.raw = {
            "number": pull["number"],
            "html_url": pull["url"],
            "state": state,
            "head": {
                "repo": {"id": 123, "full_name": workspace["repository"]},
                "ref": workspace["branch"],
                "sha": workspace["commit_sha"],
            },
            "base": {
                "repo": {"id": 123, "full_name": workspace["repository"]},
                "ref": workspace["base_branch"],
            },
            "merged": merged,
            "merge_commit_sha": "e" * 40,
            "merged_at": "2026-11-22T12:00:00Z",
            "merged_by": {"id": 1234, "login": "human-reviewer", "type": "User"},
        }
        fork = workspace.get("fork")
        if fork:
            base = self.raw["base"]["repo"]
            base["owner"] = {"id": self.owner_id}
            self.raw["head"]["repo"] = {
                "id": fork["repository_id"],
                "full_name": fork["repository"],
                "owner": {"id": fork["owner_id"]},
            }
            self.fork_metadata = {
                **self.raw["head"]["repo"],
                "owner": {"id": fork["owner_id"]},
                "html_url": f"https://github.com/{fork['repository']}",
                "default_branch": "main",
                "fork": True,
                "archived": False,
                "disabled": False,
                "parent": deepcopy(base),
                "permissions": {"push": False},
            }

    def repository(self, **kwargs):
        self.calls.append(("GET", "/repositories/123"))
        return {
            "repository_id": 123,
            "repository": self.workspace["repository"],
            "owner_id": self.owner_id,
            "repository_url": f"https://github.com/{self.workspace['repository']}.git",
        }, {}

    def pull(self, repository, number):
        self.calls.append(("GET", f"/repos/{repository}/pulls/{number}"))
        return deepcopy(self.raw)

    def base_sha(self, workspace):
        self.calls.append(("GET", "/base"))
        return "f" * 40

    def request(self, method, path):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError("Observer attempted a provider write")
        fork = self.workspace.get("fork")
        if fork and path == f"/repositories/{fork['repository_id']}":
            return deepcopy(self.fork_metadata)
        before, _ = path.rsplit("/", 1)[1].split("...")
        return {
            "status": "ahead",
            "base_commit": {"sha": before},
            "merge_base_commit": {"sha": before},
        }


class PublicationObservationMixin(NativeProtocolMixin):
    def setUp(self):
        super().setUp()
        self.complete_delivery()
        self.write("verified_delivery", self.evidence)
        self.terminate()
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="succeeded",
            result_url=self.pull["url"],
            outcome="delivered",
        )
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.current_credential = self.github
        _, self.auth = selected_credential(self.run)
        self.provider = Provider(self.workspace, self.pull)

    def observe(self):
        with patch(
            "runner_control.publication_observations.MergeGitHub",
            return_value=self.provider,
        ):
            return observe_run(self.run.pk)

    def make_due(self):
        self.run.refresh_from_db()
        status = self.run.native_status
        status.get("publication_observation", {}).pop("next_attempt_at", None)
        Run.objects.filter(pk=self.run.pk).update(native_status=status)

    def issue_source(self):
        QueueItem.objects.filter(pk=self.item.pk).update(
            source="github", issue_number=1, github_repository_id=123
        )
        snapshot = {**self.run.source_snapshot, "repository_id": 123, "issue_number": 1}
        Run.objects.filter(pk=self.run.pk).update(source_snapshot=snapshot)
        self.run.refresh_from_db()
        self.item.refresh_from_db()


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ForkObservationTests(PublicationObservationMixin, TestCase):
    fork_url = "https://github.com/personal/configured.git"
    fork_identity: dict[str, int | str] = {
        "repository": "personal/configured",
        "repository_id": 789,
        "owner_id": 987,
    }

    def test_original_fork_human_merge_after_project_switch_releases_upstream(self):
        self.issue_source()
        self.project.fork_url = "https://github.com/personal/replacement.git"
        self.project.save(update_fields=["fork_url"])
        self.assertEqual(outstanding_pull_numbers({123, 789}), {123: {9}})
        self.assertEqual(self.observe()["status"], "awaiting_review")
        self.make_due()
        self.provider.raw.update(merged=True, state="closed")
        self.assertEqual(self.observe()["status"], "merged")
        self.assertEqual(outstanding_pull_numbers({123, 789}), {})
        observation = (
            self.run.evidence.filter(kind="publication_observation").last().payload
        )
        self.assertEqual(observation["fork"], self.fork_identity)
        self.assertEqual(MergeEvidence.objects.get().repository_id, 123)
        self.assertIn(("GET", "/repositories/789"), self.provider.calls)
        self.assertIn(("GET", "/repos/example/configured/pulls/9"), self.provider.calls)

    def test_wrong_pull_fork_owner_cannot_unlock_upstream_dependencies(self):
        self.issue_source()
        self.provider.raw.update(merged=True, state="closed")
        self.provider.raw["head"]["repo"]["owner"]["id"] = 988
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertFalse(MergeEvidence.objects.exists())
        self.assertEqual(outstanding_pull_numbers({123}), {123: {9}})

    def test_missing_head_fork_cannot_be_replaced_by_the_upstream(self):
        self.provider.raw["head"]["repo"] = self.provider.raw["base"]["repo"]
        self.provider.raw.update(merged=True, state="closed")
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_fork_transfer_blocks_the_original_route(self):
        self.provider.fork_metadata["owner"]["id"] += 1
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertNotIn(
            ("GET", "/repos/example/configured/pulls/9"), self.provider.calls
        )

    def test_fork_cannot_be_omitted_from_the_committed_observation(self):
        claimed, token = claim_observation(self.run.pk, timezone.now())
        observation = observe_provider(claimed, self.provider, self.auth)
        del observation["fork"]
        with self.assertRaisesMessage(RunConflict, "original publication"):
            finish_observation(self.run.pk, token, observation, self.auth)
        self.assertFalse(
            self.run.evidence.filter(kind="publication_observation").exists()
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PublicationObservationTests(PublicationObservationMixin, TestCase):
    def test_provider_owner_change_revokes_consent_without_replacing_delivery_evidence(
        self,
    ):
        initial_receipts = list(
            self.run.evidence.values("kind", "operation_id", "payload")
        )
        original_repository = self.provider.repository

        def transfer_during_confirmation(**kwargs):
            if self.provider.calls:
                self.provider.owner_id = 789
            return original_repository(**kwargs)

        self.provider.repository = transfer_during_confirmation
        self.assertEqual(self.observe()["status"], "blocked")
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_repository_id, 123)
        self.assertIsNone(self.project.github_owner_id)
        self.assertEqual(self.project.runner_approvals, {})
        self.assertEqual(
            list(self.run.evidence.values("kind", "operation_id", "payload")),
            initial_receipts,
        )
        self.provider.repository = original_repository
        self.provider.owner_id = 456
        self.make_due()
        self.assertEqual(self.observe()["status"], "blocked")

    def test_delivery_releases_claim_and_independent_task_can_be_claimed(self):
        self.assertEqual(self.item.status, QueueItem.Status.SUCCEEDED)
        self.assertIsNone(self.run.active_slot)
        self.project.max_open_prs = 2
        self.project.save(update_fields=["max_open_prs"])
        independent = enqueue_item(
            project=self.project, title="Independent", instructions="Other work"
        )
        next_run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.assertEqual(next_run.item_id, independent.pk)
        self.assertEqual(next_run.state, Run.State.ACTIVE)

    def test_default_open_limit_skips_manual_and_automatic_native_work(self):
        self.project.monitored = self.project.fix_issues = True
        self.project.save()
        import_issue(
            project=self.project,
            repository_id=123,
            **source_issue(author_id=456, labels=["viberr:priority-high"]),
        )
        manual = enqueue_item(project=self.project, title="Manual", priority="high")
        other = Project.objects.create(
            name="Independent", repository_url="https://github.com/example/independent"
        )
        approve_test_project(
            other, RunnerSettings.objects.get(identity=self.runner), publish_prs=True
        )
        independent = enqueue_item(project=other, title="Independent")
        self.assertContains(
            self.client.get(reverse("index")), "open pull request limit (1)"
        )
        result = candidates(self.runner)
        self.assertEqual([row["project_id"] for row in result["items"]], [other.pk])
        self.assertEqual(
            [
                row["project_id"]
                for row in candidates(self.runner, manual_only=True)["items"]
            ],
            [other.pk],
        )
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.assertEqual(run.item_id, independent.pk)
        self.assertEqual(claim_next(source=QueueItem.Source.MANUAL).pk, manual.pk)

    def test_limit_counts_one_pr_after_retention_and_project_deletion(self):
        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        purge_run(self.run.pk, now=timezone.now() + timedelta(days=365))
        delete_project(self.project.pk)
        replacement = Project.objects.create(
            name="Replacement",
            repository_url=self.project.repository_url,
        )
        approve_test_project(
            replacement,
            RunnerSettings.objects.get(identity=self.runner),
            publish_prs=True,
        )
        self.assertEqual(outstanding_pull_numbers({123}), {123: {9}})
        self.assertIn("open pull request limit", capacity_wait_reason(replacement))
        enqueue_item(project=replacement, title="Replacement work")
        self.assertEqual(
            [row["project_id"] for row in candidates(self.runner)["items"]], []
        )
        self.assertIsNone(replacement.github_repository_id)

    def test_verified_replacement_grant_observes_after_project_deletion_and_rename(
        self,
    ):
        delete_project(self.project.pk)
        replacement = Project.objects.create(
            name="Replacement", repository_url="https://github.com/example/renamed"
        )
        credential = Credential(name="New read grant", provider="github", kind="token")
        credential.set_secret("replacement-token")
        credential.save()
        ProjectRunnerSettings.objects.create(
            project=replacement,
            overrides={
                "repository_credential_id": {"mode": "replace", "value": credential.pk}
            },
        )
        profile = RunnerSettings.objects.get(identity=self.runner)
        approve_test_project(replacement, profile)
        self.github.revoke()
        self.assertEqual(self.observe()["status"], "blocked")
        replacement.runner_approvals = {}
        replacement.save(update_fields=["runner_approvals"])
        accept_repository_observation(
            project=replacement,
            expected=repository_authority_state(replacement),
            repository={
                "repository_id": 123,
                "owner_id": 456,
                "repository_url": replacement.repository_url,
                "default_branch": "main",
            },
        )
        replacement.refresh_from_db()
        self.make_due()
        namespace = "example/renamed"
        self.provider.workspace = {**self.workspace, "repository": namespace}
        self.provider.raw["html_url"] = f"https://github.com/{namespace}/pull/9"
        for side in ("base", "head"):
            self.provider.raw[side]["repo"]["full_name"] = namespace
        self.provider.raw["state"] = "closed"
        self.assertEqual(self.observe()["status"], "blocked")
        self.make_due()
        approve_test_project(replacement, profile)
        selected, auth = selected_credential(self.run)
        self.assertEqual(selected.pk, credential.pk)
        self.assertEqual(auth["project_id"], replacement.pk)
        self.assertEqual(self.observe()["status"], "closed_unmerged")
        self.assertEqual(capacity_wait_reason(replacement), "")

    def test_current_read_provider_works_after_completion_without_claim(self):
        selected, _ = provider(self.run)
        self.assertTrue(selected.read_only)
        with self.assertRaises(RunConflict):
            secret_document(
                {
                    "scope": "run",
                    "run_id": str(self.run.pk),
                    "claim_token": str(self.claim),
                    "purpose": "repository",
                },
                self.runner,
            )

    def test_open_pr_records_awaiting_human_review_without_merge_evidence(self):
        repository = self.workspace["repository"]
        metadata = {
            "id": 123,
            "full_name": repository,
            "owner": {"id": 456},
            "html_url": f"https://github.com/{repository}",
            "default_branch": "main",
        }
        responses = {
            ("GET", "/repositories/123"): metadata,
            ("GET", f"/repos/{repository}/pulls/9"): self.provider.raw,
        }

        def read(method, path):
            return deepcopy(responses[method, path])

        with (
            patch.object(MergeGitHub, "request", side_effect=read),
            patch("viberr_runner.processes.run", side_effect=FileNotFoundError) as run,
        ):
            self.assertEqual(observe_run(self.run.pk)["status"], "awaiting_review")
        run.assert_not_called()
        self.assertFalse(MergeEvidence.objects.exists())
        observation = self.run.evidence.get(kind="publication_observation").payload
        self.assertIsNone(observation["merged_by"])

    def test_closed_unmerged_pr_does_not_unlock_dependency(self):
        self.issue_source()
        self.provider.raw["state"] = "closed"
        self.assertEqual(self.observe()["status"], "closed_unmerged")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_closed_pull_releases_capacity_until_reopened(self):
        self.assertIn("open pull request limit", capacity_wait_reason(self.project))
        self.provider.raw["state"] = "closed"
        self.assertEqual(self.observe()["status"], "closed_unmerged")
        self.assertEqual(capacity_wait_reason(self.project), "")
        self.make_due()
        self.provider.raw["state"] = "open"
        self.assertEqual(self.observe()["status"], "awaiting_review")
        self.assertIn("open pull request limit", capacity_wait_reason(self.project))

    def test_unknown_merge_flag_keeps_capacity_occupied(self):
        self.provider.raw["state"] = "closed"
        self.assertEqual(self.observe()["status"], "closed_unmerged")
        self.make_due()
        del self.provider.raw["merged"]
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertIn("open pull request limit", capacity_wait_reason(self.project))

    def test_human_merge_records_actor_time_and_verified_ancestry_once(self):
        self.issue_source()
        self.provider.raw.update(merged=True, state="closed")
        self.assertEqual(self.observe()["status"], "merged")
        record = MergeEvidence.objects.get(repository_id=123, issue_number=1)
        self.assertEqual(record.merge_sha, "e" * 40)
        observation = self.run.evidence.get(kind="publication_observation").payload
        self.assertEqual(observation["merged_by"]["id"], 1234)
        self.assertEqual(observation["merged_at"], "2026-11-22T12:00:00+00:00")
        self.assertEqual(len(observation["ancestry_proof"]), 2)
        self.assertIsNone(self.observe())
        self.assertEqual(
            self.run.evidence.filter(kind="publication_observation").count(), 1
        )

    def test_bot_merge_does_not_unlock_dependency(self):
        self.issue_source()
        self.provider.raw.update(merged=True, state="closed")
        self.provider.raw["merged_by"]["type"] = "Bot"
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_changed_head_is_not_the_delivered_publication(self):
        self.provider.raw["head"]["sha"] = "9" * 40
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertFalse(
            self.run.evidence.filter(kind="publication_observation").exists()
        )

    def test_unverified_ancestry_does_not_record_human_merge(self):
        self.issue_source()
        self.provider.raw.update(merged=True, state="closed")
        self.provider.request = lambda *args: {
            "status": "diverged",
            "base_commit": {"sha": "a" * 40},
        }
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_null_merge_ancestry_is_reported_as_blocked(self):
        self.provider.raw.update(merged=True, state="closed")
        self.provider.request = lambda *args: {
            "status": "ahead",
            "merge_base_commit": None,
        }
        self.assertEqual(self.observe()["status"], "blocked")

    def test_current_credential_revocation_blocks_finished_claim_observation(self):
        type(self.github).objects.filter(pk=self.github.pk).update(
            revoked_at=timezone.now()
        )
        self.assertEqual(observe_run(self.run.pk)["status"], "blocked")
        self.assertFalse(
            self.run.evidence.filter(kind="publication_observation").exists()
        )

    def test_authorization_changed_during_provider_read_cannot_commit_observation(self):
        claimed, token = claim_observation(self.run.pk, timezone.now())
        observed = observe_provider(claimed, self.provider, self.auth)
        type(self.github).objects.filter(pk=self.github.pk).update(
            secret_version=self.github.secret_version + 1
        )
        with self.assertRaises(RunConflict):
            finish_observation(self.run.pk, token, observed, self.auth)
        self.assertFalse(
            self.run.evidence.filter(kind="publication_observation").exists()
        )

    def test_observer_resumes_after_lost_lease_without_rebuilding_delivery(self):
        claimed, _ = claim_observation(
            self.run.pk, timezone.now() - timedelta(minutes=3)
        )
        self.assertIsNotNone(claimed)
        self.assertEqual(self.observe()["status"], "awaiting_review")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "delivered")
        self.assertIsNone(self.run.active_slot)

    def test_unchanged_provider_observation_does_not_append_duplicate_event(self):
        self.observe()
        self.make_due()
        self.observe()
        self.assertEqual(
            self.run.evidence.filter(kind="publication_observation").count(), 1
        )

    def test_observer_batch_uses_existing_scheduler_and_paused_processing_is_irrelevant(
        self,
    ):
        RunnerSettings.objects.filter(pk=1).update(paused=True)
        with patch(
            "runner_control.publication_observations.provider",
            return_value=(self.provider, self.auth),
        ):
            self.assertEqual(
                observe_delivered_publications()[0]["status"], "awaiting_review"
            )

    def test_observer_batch_prioritizes_new_deliveries_and_skips_live_leases(self):
        now = timezone.now()
        Run.objects.filter(pk=self.run.pk).update(
            native_status={
                "publication_observation": {
                    "next_attempt_at": (now - timedelta(seconds=5)).isoformat()
                }
            }
        )
        newer = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.COMPLETED,
            result_status="succeeded",
            native_outcome="delivered",
            configuration_snapshot=self.run.configuration_snapshot,
            finished_at=now,
        )
        newer.evidence.create(
            kind="verified_delivery",
            operation_id=uuid4(),
            payload=self.evidence,
        )
        with patch("runner_control.publication_observations.observe_run") as observe:
            observe_delivered_publications(limit=1)
            observe.assert_called_once_with(newer.pk)
            observe.reset_mock()
            self.assertIsNotNone(claim_observation(newer.pk, now))
            observe_delivered_publications(limit=1)
            observe.assert_called_once_with(self.run.pk)

    def test_cancelled_publication_is_observed_without_unlocking_dependents(self):
        Run.objects.filter(pk=self.run.pk).update(
            native_outcome="canceled", result_status="failed"
        )
        self.run.evidence.filter(kind="verified_delivery").delete()
        self.issue_source()
        self.provider.raw["state"] = "closed"
        self.assertEqual(self.observe()["status"], "closed_unmerged")
        self.assertEqual(capacity_wait_reason(self.project), "")
        self.make_due()
        self.provider.raw["merged"] = True
        self.assertEqual(self.observe()["status"], "merged")
        self.assertFalse(MergeEvidence.objects.exists())
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")

    def test_verified_merge_after_issue_closure_cancels_publication_reporting(self):
        now = timezone.now()
        self.issue_source()
        self.run.evidence.filter(kind="verified_delivery").delete()
        QueueItem.objects.filter(pk=self.item.pk).update(
            issue_state="closed", issue_synced_at=now
        )
        Run.objects.filter(pk=self.run.pk).update(
            native_outcome="canceled",
            result_status="failed",
            cancellation_requested_at=now,
            cancellation_reason=ISSUE_CLOSED_CANCELLATION,
        )
        self.provider.raw.update(merged=True, state="closed", merged_at=now.isoformat())
        self.assertEqual(self.observe()["status"], "merged")
        self.assertEqual(MergeEvidence.objects.get().pull_number, 9)
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")

    def test_operator_cancel_before_later_merge_does_not_unlock_dependents(self):
        now = timezone.now()
        self.issue_source()
        self.run.evidence.filter(kind="verified_delivery").delete()
        QueueItem.objects.filter(pk=self.item.pk).update(
            issue_state="closed", issue_synced_at=now
        )
        Run.objects.filter(pk=self.run.pk).update(
            native_outcome="canceled",
            result_status="failed",
            cancellation_requested_at=now - timedelta(seconds=15),
            cancellation_reason="Operator requested cancellation",
        )
        self.provider.raw.update(merged=True, state="closed", merged_at=now.isoformat())
        self.assertEqual(self.observe()["status"], "merged")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_stale_observer_cannot_overwrite_reclaimed_lease(self):
        _, old = claim_observation(self.run.pk, timezone.now() - timedelta(minutes=3))
        _, current = claim_observation(self.run.pk, timezone.now())
        self.assertNotEqual(old, current)
        with self.assertRaises(RunConflict):
            finish_observation(self.run.pk, old)

    def test_expired_observer_cannot_commit_a_successful_read(self):
        claimed, token = claim_observation(
            self.run.pk, timezone.now() - timedelta(minutes=3)
        )
        observed = observe_provider(claimed, self.provider, self.auth)
        with self.assertRaises(RunConflict):
            finish_observation(self.run.pk, token, observed, self.auth)

    def test_foreign_repository_cannot_unlock_dependencies(self):
        self.provider.raw["base"]["repo"]["id"] = 999
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_issue_closure_alone_cannot_unlock_dependencies(self):
        self.issue_source()
        QueueItem.objects.filter(pk=self.item.pk).update(issue_state="closed")
        self.assertEqual(self.observe()["status"], "awaiting_review")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_late_merge_after_closed_unmerged_pr_is_observed_without_new_claim(self):
        self.issue_source()
        self.provider.raw["state"] = "closed"
        self.assertEqual(self.observe()["status"], "closed_unmerged")
        self.make_due()
        self.provider.raw["merged"] = True
        self.assertEqual(self.observe()["status"], "merged")
        self.run.refresh_from_db()
        self.assertIsNone(self.run.active_slot)
        self.assertEqual(self.run.native_outcome, "delivered")
        self.assertEqual(
            self.run.evidence.filter(kind="publication_observation").count(), 2
        )

    def test_provider_merge_changed_during_confirmation_is_not_committed(self):
        self.issue_source()
        self.provider.raw.update(merged=True, state="closed")
        original = self.provider.pull
        calls = []

        def changed(repository, number):
            result = original(repository, number)
            calls.append(number)
            if len(calls) == 2:
                result["merge_commit_sha"] = "9" * 40
            return result

        self.provider.pull = changed
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertFalse(MergeEvidence.objects.exists())

    def test_observation_conflict_preserves_the_previous_verified_merge(self):
        from work_queue.services import record_verified_merge

        self.issue_source()
        now = timezone.now()
        record_verified_merge(
            repository_id=123,
            issue_number=1,
            pull_number=99,
            merge_sha="9" * 40,
            merged_at=now,
            provenance="prior",
            operation_id="prior",
        )
        self.provider.raw.update(merged=True, state="closed")
        self.assertEqual(self.observe()["status"], "blocked")
        self.assertEqual(MergeEvidence.objects.get().pull_number, 99)
        self.assertFalse(
            self.run.evidence.filter(kind="publication_observation").exists()
        )

    def test_new_current_project_credential_is_used_after_completed_claim(self):
        RunnerSettings.objects.filter(pk=1).update(repository_credential_id=None)
        self.assertEqual(observe_run(self.run.pk)["status"], "blocked")
        self.assertFalse(
            self.run.evidence.filter(kind="publication_observation").exists()
        )

    def test_dependency_stays_blocked_until_verified_human_merge(self):
        from work_queue.services import dependency_wait_reason

        self.issue_source()
        dependent = enqueue_item(
            project=self.project, title="Dependent", instructions="Needs issue one"
        )
        QueueItem.objects.filter(pk=dependent.pk).update(
            source="github", issue_number=2, github_repository_id=123, dependencies=[1]
        )
        dependent.refresh_from_db()
        self.assertTrue(dependency_wait_reason(dependent))
        self.observe()
        self.assertTrue(dependency_wait_reason(dependent))
        self.make_due()
        self.provider.raw.update(merged=True, state="closed")
        self.assertEqual(self.observe()["status"], "merged")
        self.assertEqual(dependency_wait_reason(dependent), "")

    def test_active_runner_cannot_forge_trusted_observation(self):
        self.project.max_open_prs = 2
        self.project.save(update_fields=["max_open_prs"])
        other = enqueue_item(
            project=self.project, title="Second", instructions="Other work"
        )
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        other.refresh_from_db()
        from .services import record_evidence

        with self.assertRaises(RunConflict):
            record_evidence(
                runner=self.runner,
                run_id=run.pk,
                claim_token=other.claim_token,
                operation_id=uuid4(),
                kind="publication_observation",
                payload={"status": "merged"},
            )

    def test_enabled_factory_without_saved_review_chain_cannot_finish_delivery(self):
        self.run.configuration_snapshot["effective"]["factory"] = {"enabled": True}
        with self.assertRaisesMessage(
            RunConflict, "current saved factory specification"
        ):
            validate_factory_workspace(self.run, self.workspace, self.context)
