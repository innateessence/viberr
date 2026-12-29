from dataclasses import asdict, replace
from datetime import timedelta
from hashlib import sha256
import json
import shutil
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode
from viberr_runner import native_contract as contract
from viberr_runner.client import ConflictError
from viberr_runner.private_fix import OUTCOME
from viberr_runner.retained_candidate import capture_candidate, encode_bundle
from viberr_runner.workspaces import git
from work_queue.models import QueueItem
from work_queue.services import claim_next, enqueue_item, requeue_items

from .api import response_data
from .deletion import delete_runner
from .models import RetainedFix, Run, RunEvidence, RunRetention
from .native_services import authorize, selected_account
from .plan_services import save_context
from .retained_fixes import candidate_binding, replay_snapshot
from .retained_selection import (
    UNPUBLISHED_FAILURE,
    request_publication,
    request_wait_reason,
)
from .services import RunConflict, claim_run, finish_run, record_evidence
from .settings_models import RunnerSettings
from .shared_selection import candidates
from .test_private_fix import PrivateFixFixture, PrivateFixWorker
from .test_support import approve_test_project, claim_hints


@skipUnless(shutil.which("git"), "Retained replay tests require Docker Git tooling")
@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class RetainedSelectionTests(PrivateFixFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.run_to("finish_private_fix")
        self.run.refresh_from_db()
        self.assertEqual(self.receipt().status_code, 200)
        binding = candidate_binding(self.run)
        bundle = capture_candidate(self.workspace, binding)
        response = self.post(
            "runner_retained_fix",
            {
                "claim_token": str(self.claim),
                "binding": asdict(binding),
                "bundle": encode_bundle(bundle),
                "bundle_digest": sha256(bundle).hexdigest(),
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.base = self.enterContext(
            patch(
                "viberr_runner.native_github.NativeGitHub.base_sha",
                return_value=binding.base_sha,
            )
        )

    def allow_publication(self, repository_credential=None):
        saved = RunnerSettings.objects.get(pk=1)
        saved.repository_credential = repository_credential or self.github
        saved.save(update_fields=["repository_credential"])
        self.project.refresh_from_db()
        approve_test_project(
            self.project, saved, publish_prs=True, require_independent_review=True
        )
        self.run.refresh_from_db()

    def claim_replay(self):
        return claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner, item_id=self.item.pk),
        )

    def retry_as_admin(self):
        operator = get_user_model().objects.create_user(
            username="work-queue-operator", is_staff=True
        )
        operator.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="work_queue", codename="change_queueitem"
            )
        )
        client = Client()
        client.force_login(operator)
        response = client.post(
            reverse("admin:work_queue_queueitem_changelist"),
            {"action": "requeue_stopped_work", "_selected_action": [self.item.pk]},
        )
        self.assertEqual(response.status_code, 302, response.content)

    def prior_delivery_intent(self):
        finished = self.run.created_at - timedelta(minutes=2)
        run = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.COMPLETED,
            finished_at=finished,
            result_status=QueueItem.Status.FAILED,
            finish_digest="e" * 64,
        )
        Run.objects.filter(pk=run.pk).update(created_at=finished)
        workspace = self.run.evidence.get(kind="native_workspace")
        return RunEvidence.objects.create(
            run=run,
            kind="native_intent",
            operation_id=uuid4(),
            payload=contract.delivery_intent(
                context_id=workspace.payload["context_id"],
                context_digest=workspace.payload["context_digest"],
                policy_digest=self.run.configuration_snapshot["policy_digest"],
                attempt=0,
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(workspace.operation_id),
                workspace=workspace.payload["workspace"],
            ),
        )

    def record_closed_replay(self, intent, *, tree_sha):
        original = Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.COMPLETED,
            result_status=QueueItem.Status.SUCCEEDED,
            native_outcome=OUTCOME,
        )
        Run.objects.filter(pk=original.pk).update(
            created_at=intent.run.finished_at - timedelta(minutes=1)
        )
        current = RetainedFix.objects.get(original=self.run)
        closed = RetainedFix.objects.create(
            original=original,
            replay=intent.run,
            binding={
                **current.binding,
                "workspace_id": str(original.pk),
                "tree_sha": tree_sha,
            },
            bundle_digest="f" * 64,
            request_id=uuid4(),
            request_closed_reason=UNPUBLISHED_FAILURE,
        )
        Run.objects.filter(pk=intent.run_id).update(
            configuration_snapshot={"retained_fix": replay_snapshot(closed)}
        )
        return closed

    def record_no_dispatch_proof(self, intent):
        RunEvidence.objects.create(
            run_id=intent.run_id,
            kind="native_termination",
            operation_id=uuid4(),
            payload=contract.termination_record(
                intent_ids=[str(intent.operation_id)],
                operations=[],
                local_processes=[],
                publications=[
                    {
                        "intent_id": str(intent.operation_id),
                        "publication_id": intent.payload["data"]["publication_id"],
                        "stage": "push",
                        "state": "not_started",
                        "pushed_sha": "",
                        "pull_request": None,
                    }
                ],
            ),
        )

    def test_distinct_private_candidate_can_request_after_closed_unstarted_replay(self):
        self.allow_publication()
        intent = self.prior_delivery_intent()
        closed = self.record_closed_replay(intent, tree_sha="a" * 40)
        self.record_no_dispatch_proof(intent)
        self.assertEqual(request_wait_reason(self.run), "")
        request = request_publication(self.run.pk)
        self.assertNotEqual(request.binding["tree_sha"], closed.binding["tree_sha"])
        self.assertEqual(request.binding["base_sha"], closed.binding["base_sha"])
        self.assertNotEqual(request.request_id, closed.request_id)
        closed.refresh_from_db()
        self.assertEqual(closed.request_closed_reason, UNPUBLISHED_FAILURE)
        self.assertTrue(RunEvidence.objects.filter(pk=intent.pk).exists())

    def test_closed_unstarted_replay_still_blocks_the_same_base_and_tree(self):
        self.allow_publication()
        current = RetainedFix.objects.get(original=self.run)
        intent = self.prior_delivery_intent()
        self.record_closed_replay(intent, tree_sha=current.binding["tree_sha"])
        self.record_no_dispatch_proof(intent)
        with self.assertRaisesMessage(RunConflict, "unpublished private result"):
            request_publication(self.run.pk)
        current.refresh_from_db()
        self.assertIsNone(current.request_id)
        self.base.assert_not_called()

    def test_unresolved_or_unrelated_prior_intent_blocks_a_distinct_candidate(self):
        self.allow_publication()
        intent = self.prior_delivery_intent()
        self.record_closed_replay(intent, tree_sha="a" * 40)
        with self.assertRaisesMessage(RunConflict, "unpublished private result"):
            request_publication(self.run.pk)
        self.record_no_dispatch_proof(intent)
        self.assertEqual(request_wait_reason(self.run), "")
        unrelated = self.prior_delivery_intent()
        self.record_no_dispatch_proof(unrelated)
        with self.assertRaisesMessage(RunConflict, "unpublished private result"):
            request_publication(self.run.pk)
        self.base.assert_not_called()

    def test_explicit_request_preserves_original_and_claims_the_existing_item_once(
        self,
    ):
        self.assert_publication_request_replays(self.github)

    def test_explicit_request_uses_shared_source_and_publication_credential(self):
        self.assert_publication_request_replays(self.source_read)

    def assert_publication_request_replays(self, repository_credential):
        self.allow_publication(repository_credential)
        original = Run.objects.values().get(pk=self.run.pk)
        self.assertEqual(request_wait_reason(self.run), "")
        self.assertEqual(candidates(self.runner)["items"], [])
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.SUCCEEDED)

        fix = request_publication(self.run.pk)
        self.assertEqual(request_publication(self.run.pk).request_id, fix.request_id)
        self.assertEqual(self.base.call_count, 1)
        self.assertIsNone(claim_next())
        self.assertEqual(candidates(self.runner, manual_only=True)["items"], [])
        hints = claim_hints(self.runner, item_id=self.item.pk)
        replay = claim_run(runner=self.runner, run_id=uuid4(), **hints)
        fix.refresh_from_db()
        self.assertEqual(fix.replay_id, replay.pk)
        self.assertEqual(replay.item_id, self.item.pk)
        self.assertEqual(replay.source_snapshot, original["source_snapshot"])
        self.assertEqual(
            replay.configuration_snapshot["retained_fix"], replay_snapshot(fix)
        )
        self.assertIs(replay.configuration_snapshot["fix_review_routing"], True)
        self.assertEqual(
            replay.configuration_snapshot["effective"]["repository_credential_id"],
            repository_credential.pk,
        )
        authorize(replay)
        with self.assertRaises(RunConflict):
            claim_run(runner=self.runner, run_id=uuid4(), **hints)
        self.assertEqual(Run.objects.values().get(pk=self.run.pk), original)
        self.assertEqual(Run.objects.filter(item=self.item).count(), 2)

    def test_explicit_request_fails_on_base_and_discussion_drift(self):
        self.allow_publication()
        original_base = self.base.return_value
        self.base.return_value = "0" * 40
        with self.assertRaisesMessage(RunConflict, "repository and base"):
            request_publication(self.run.pk)
        self.base.return_value = original_base
        with patch(
            "work_queue.github.issue_comments", return_value=[{"body": "Changed"}]
        ):
            with self.assertRaisesMessage(RunConflict, "issue source"):
                request_publication(self.run.pk)
        self.assertIsNone(RetainedFix.objects.get(original=self.run).request_id)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.SUCCEEDED)

    def test_replay_factory_bootstrap_binds_retained_source_and_tree_through_api(self):
        self.allow_publication()
        fix = request_publication(self.run.pk)
        replay = self.claim_replay()
        binding = fix.binding
        checkout = replace(
            self.workspace,
            workspace_id=str(replay.pk),
            directory=self.workspace.directory.parent / str(replay.pk),
        )
        checkout.directory.mkdir(mode=0o700)
        git(
            [
                "clone",
                "--no-hardlinks",
                "--single-branch",
                "--branch",
                "main",
                str(self.workspace.checkout),
                str(checkout.checkout),
            ],
            local=True,
        )
        git(["checkout", "--detach", binding["base_sha"]], checkout.checkout)
        (checkout.directory / "workspace.json").write_text(
            json.dumps({**asdict(checkout), "directory": str(checkout.directory)})
        )
        self.host.workspaces.prepare = lambda *args, **kwargs: checkout

        def read_retained(run_id, token, *, checkpoint):
            self.assertTrue(checkpoint())
            return request(
                "POST",
                reverse("runner_retained_fix_read", args=[run_id]),
                {"claim_token": token},
            )

        request = self.host.client.request
        bootstrap_roles = []

        def check_bootstrap(method, path, payload=None):
            if method == "POST" and path.endswith("/factory/artifacts/"):
                document = payload["document"]
                role = document["role"]
                for field, wrong in (
                    ("tree_sha", binding["base_tree_sha"]),
                    ("source_digest", "0" * 64),
                    ("base_sha", "1" * 40),
                    ("head_sha", binding["head_sha"]),
                ):
                    with self.subTest(role=role, altered=field):
                        operation = str(uuid4())
                        with self.assertRaisesMessage(
                            ConflictError,
                            "Factory source differs from its inspected context/base.",
                        ):
                            request(
                                method,
                                path,
                                {
                                    **payload,
                                    "operation_id": operation,
                                    "document": {
                                        **document,
                                        "operation_id": operation,
                                        field: wrong,
                                    },
                                },
                            )
                bootstrap_roles.append(role)
            return request(method, path, payload)

        self.host.client.read_retained_fix = read_retained
        self.host.client.request = check_bootstrap
        self.state = {
            "version": 1,
            "operation": None,
            "runner_id": self.runner.pk,
            "run": response_data(replay, include_claim=True),
        }
        self.journal.save(self.state)
        self.executor = PrivateFixWorker(self.profile)
        prior_plan = self.run.plans.get(pk=self.run.plan_reference)
        criteria = prior_plan.document["acceptance_criteria"]
        for role in ("intake", "specification"):
            self.executor.results[role]["criteria"] = [
                {"id": f"criterion-{index}", "description": criterion}
                for index, criterion in enumerate(criteria, 1)
            ]
        for _ in range(12):
            outcome = self.engine().step(self.state)
            self.assertNotEqual(outcome, "reporting_pending")
            if self.state["native"].get("factory", {}).get("stage") == "build":
                break
        self.assertEqual(bootstrap_roles, ["intake", "specification"])
        self.assertEqual(
            git(["rev-parse", "HEAD"], checkout.checkout), binding["head_sha"]
        )
        replay.refresh_from_db()
        context = replay.contexts.get(pk=replay.context_reference).document
        self.assertEqual(
            context["repository"]["base_tree_sha"], binding["base_tree_sha"]
        )
        self.assertEqual(context["source_digest"], binding["source_digest"])
        for artifact in replay.factory_artifacts.all():
            self.assertEqual(artifact.document["tree_sha"], binding["tree_sha"])
            self.assertEqual(
                artifact.document["source_digest"], binding["source_digest"]
            )
            self.assertEqual(artifact.document["head_sha"], "")
        self.assertEqual(
            replay.plans.get(pk=replay.plan_reference).document["acceptance_criteria"],
            criteria,
        )

    def test_mode_change_and_purge_cannot_turn_a_request_into_ordinary_work(self):
        self.allow_publication()
        fix = request_publication(self.run.pk)
        hints = claim_hints(self.runner, item_id=self.item.pk)
        self.project.mode = ProjectMode.PRIVATE
        self.project.save()
        self.assertEqual(candidates(self.runner)["items"], [])
        self.assertContains(
            self.client.get(reverse("runner_plan_detail", args=[self.run.pk])),
            "Publication authority changed after this request.",
        )
        self.allow_publication()
        self.assertEqual(candidates(self.runner)["items"], [])
        RetainedFix.objects.filter(pk=fix.pk).update(bundle=None)
        with self.assertRaises(RunConflict):
            request_publication(self.run.pk)
        with self.assertRaises(RunConflict):
            claim_run(
                runner=self.runner,
                run_id=uuid4(),
                **{
                    **hints,
                    "configuration_revision": candidates(self.runner)[
                        "configuration_revision"
                    ],
                },
            )
        self.assertIsNone(claim_next())
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=self.item.pk)), 0)
        self.retry_as_admin()
        ordinary = claim_run(
            runner=self.runner, run_id=uuid4(), **claim_hints(self.runner)
        )
        self.assertEqual(ordinary.item_id, self.item.pk)
        self.assertNotIn("retained_fix", ordinary.configuration_snapshot)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.COMPLETED)
        self.assertEqual(self.run.native_outcome, OUTCOME)
        self.assertEqual(Run.objects.filter(item=self.item).count(), 2)

    def test_expired_bundle_settles_pending_without_requeue(self):
        self.allow_publication()
        fix = request_publication(self.run.pk)
        RunRetention.objects.update_or_create(
            run=self.run, defaults={"documents_removed_at": timezone.now()}
        )
        self.assertEqual(candidates(self.runner)["items"], [])
        self.assertContains(
            self.client.get(reverse("runner_plan_detail", args=[self.run.pk])),
            "The retained bundle expired under artifact retention.",
        )
        fix.refresh_from_db()
        self.assertIsNotNone(fix.request_id)
        self.assertIsNone(fix.replay_id)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(candidates(self.runner)["items"], [])
        self.assertEqual(Run.objects.filter(item=self.item).count(), 1)

    def test_deleted_profile_can_be_retried_only_by_admin_without_runner_polling(self):
        self.allow_publication()
        profile = RunnerSettings.objects.get(pk=1)
        profile.pk = None
        profile._state.adding = True
        profile.name = "Publication only"
        profile.save(force_insert=True)
        self.project.refresh_from_db()
        self.project.runner_approvals = {}
        approve_test_project(
            self.project, profile, publish_prs=True, require_independent_review=True
        )
        fix = request_publication(self.run.pk)
        self.assertEqual(set(fix.request_authority["profiles"]), {str(profile.pk)})
        RunnerSettings.objects.filter(pk=profile.pk).update(paused=True)
        self.assertEqual(candidates(self.runner)["items"], [])
        fix.refresh_from_db()
        self.assertEqual(fix.request_closed_reason, "")
        delete_runner(profile.pk)
        history = reverse("runner_plan_detail", args=[self.run.pk])
        self.assertContains(
            self.client.get(history),
            "The runner profiles approved for this request were removed.",
        )
        self.assertNotContains(
            self.client.get(history),
            reverse("runner_operator_retry", args=[self.run.pk]),
        )
        original = Run.objects.values().get(pk=self.run.pk)
        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=self.item.pk)), 0)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        self.retry_as_admin()
        fix.refresh_from_db()
        self.assertEqual(
            fix.request_closed_reason,
            "The runner profiles approved for this request were removed.",
        )
        self.assertEqual(Run.objects.values().get(pk=self.run.pk), original)
        self.allow_publication()
        ordinary = claim_run(
            runner=self.runner, run_id=uuid4(), **claim_hints(self.runner)
        )
        self.assertEqual(ordinary.item_id, self.item.pk)
        self.assertNotIn("retained_fix", ordinary.configuration_snapshot)

    def test_changed_base_fails_the_preflight_and_releases_unrelated_work(self):
        self.allow_publication()
        other = enqueue_item(
            project=self.project, title="Independent work", priority="low"
        )
        request_publication(self.run.pk)
        self.assertEqual(
            [row["item_id"] for row in candidates(self.runner)["items"]],
            [self.item.pk, other.pk],
        )
        self.base.side_effect = AssertionError("The claim made a GitHub request.")
        replay = claim_run(
            runner=self.runner, run_id=uuid4(), **claim_hints(self.runner)
        )
        old_context = self.run.contexts.get(pk=self.run.context_reference)
        original_base = old_context.document["repository"]["base_revision"]
        document = {
            **old_context.document,
            "run_id": str(replay.pk),
            "policy_digest": replay.configuration_snapshot["policy_digest"],
            "account": selected_account(replay),
            "repository": {
                **old_context.document["repository"],
                "base_revision": "0" * 40,
            },
        }
        with self.assertRaisesMessage(RunConflict, "candidate and requirements"):
            save_context(
                runner=self.runner,
                run_id=replay.pk,
                claim_token=replay.item.claim_token,
                operation_id=uuid4(),
                document={
                    **document,
                    "repository": old_context.document["repository"],
                    "acceptance_criteria": ["A weaker requirement."],
                },
                base_commit=original_base,
                resolved_base_branch=replay.item.base_branch,
                reason="",
            )
        with self.assertRaisesMessage(RunConflict, "original base"):
            save_context(
                runner=self.runner,
                run_id=replay.pk,
                claim_token=replay.item.claim_token,
                operation_id=uuid4(),
                document=document,
                base_commit="0" * 40,
                resolved_base_branch=replay.item.base_branch,
                reason="",
            )
        failed = finish_run(
            runner=self.runner,
            run_id=replay.pk,
            claim_token=replay.item.claim_token,
            status="failed",
            error_summary="Publication base changed since the retained candidate was verified.",
        )
        self.assertFalse(failed.evidence.filter(kind="native_intent").exists())
        fresh = claim_run(
            runner=self.runner, run_id=uuid4(), **claim_hints(self.runner)
        )
        self.assertEqual(fresh.item_id, other.pk)
        self.assertNotIn("retained_fix", fresh.configuration_snapshot)
        finish_run(
            runner=self.runner,
            run_id=fresh.pk,
            claim_token=fresh.item.claim_token,
            status="failed",
            error_summary="Independent attempt failed.",
        )
        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=self.item.pk)), 0)
        self.retry_as_admin()
        fix = RetainedFix.objects.get(original=self.run)
        self.assertEqual(fix.replay_id, failed.pk)
        self.assertIsNotNone(fix.request_id)
        self.assertEqual(
            fix.request_closed_reason,
            "Publication ended before any write was dispatched.",
        )
        failed.refresh_from_db()
        self.assertEqual(failed.state, Run.State.COMPLETED)
        with self.assertRaisesMessage(RunConflict, "before any write"):
            request_publication(self.run.pk)
        ordinary = claim_run(
            runner=self.runner, run_id=uuid4(), **claim_hints(self.runner)
        )
        self.assertEqual(ordinary.item_id, self.item.pk)
        self.assertNotIn("retained_fix", ordinary.configuration_snapshot)

    def test_admin_cannot_retry_a_replay_with_a_registered_publication_intent(self):
        self.allow_publication()
        fix = request_publication(self.run.pk)
        replay = self.claim_replay()
        failed = finish_run(
            runner=self.runner,
            run_id=replay.pk,
            claim_token=replay.item.claim_token,
            status="failed",
            error_summary="Publication outcome requires reconciliation.",
        )
        RunEvidence.objects.create(
            run=failed,
            kind="native_intent",
            operation_id=uuid4(),
            payload={"kind": "delivery"},
        )
        self.retry_as_admin()
        fix.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(fix.request_closed_reason, "")
        self.assertEqual(candidates(self.runner)["items"], [])

    def test_admin_can_retry_when_accepted_termination_proves_no_dispatch(self):
        self.allow_publication()
        fix = request_publication(self.run.pk)
        replay = self.claim_replay()
        previous = self.run.evidence.get(kind="native_workspace")
        publication_id = str(uuid4())
        # Seed the intent as if fresh validation and review had authorized the push.
        intent = RunEvidence.objects.create(
            run=replay,
            kind="native_intent",
            operation_id=uuid4(),
            payload=contract.delivery_intent(
                context_id=previous.payload["context_id"],
                context_digest=previous.payload["context_digest"],
                policy_digest=replay.configuration_snapshot["policy_digest"],
                attempt=0,
                publication_id=publication_id,
                stage="push",
                workspace_id=str(previous.operation_id),
                workspace=previous.payload["workspace"],
            ),
        )

        def report_termination(publications):
            record_evidence(
                runner=self.runner,
                run_id=replay.pk,
                claim_token=replay.item.claim_token,
                operation_id=uuid4(),
                kind="native_termination",
                payload=contract.termination_record(
                    intent_ids=[str(intent.operation_id)],
                    operations=[],
                    local_processes=[],
                    publications=publications,
                ),
            )

        with self.assertRaisesMessage(RunConflict, "resolve every publication intent"):
            report_termination([])
        report_termination(
            [
                {
                    "intent_id": str(intent.operation_id),
                    "publication_id": publication_id,
                    "stage": "push",
                    "state": "not_started",
                    "pushed_sha": "",
                    "pull_request": None,
                }
            ]
        )
        failed = finish_run(
            runner=self.runner,
            run_id=replay.pk,
            claim_token=replay.item.claim_token,
            status="failed",
            error_summary="Publication stopped before dispatch.",
        )
        self.assertContains(
            self.client.get(reverse("runner_plan_detail", args=[failed.pk])),
            "Use the work queue admin to requeue",
        )
        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=self.item.pk)), 0)
        self.retry_as_admin()
        fix.refresh_from_db()
        self.assertEqual(fix.replay_id, failed.pk)
        self.assertIsNotNone(fix.request_id)
        self.assertEqual(
            fix.request_closed_reason,
            "Publication ended before any write was dispatched.",
        )
        self.assertTrue(failed.evidence.filter(pk=intent.pk).exists())
        ordinary = claim_run(
            runner=self.runner, run_id=uuid4(), **claim_hints(self.runner)
        )
        self.assertEqual(ordinary.item_id, self.item.pk)
        self.assertNotIn("retained_fix", ordinary.configuration_snapshot)

    def test_request_scans_the_retained_candidate_for_the_new_writer_secret(self):
        fix = RetainedFix.objects.get(original=self.run)
        self.assertNotIn(b"answer.py", bytes(fix.bundle))
        self.github.set_secret("answer.py")
        self.github.save(update_fields=["encrypted_payload"])
        self.allow_publication()
        with self.assertRaisesMessage(RunConflict, "sensitive material"):
            request_publication(self.run.pk)
        self.base.assert_not_called()
        self.assertIsNone(RetainedFix.objects.get(original=self.run).request_id)

    def test_request_pins_unresolved_fork_and_blocks_same_name_replacement(self):
        self.project.refresh_from_db()
        self.project.fork_url = "https://github.com/example/retained-fork.git"
        self.project.save(update_fields=["fork_url"])
        self.allow_publication()
        expected = {
            "repository": "example/retained-fork",
            "repository_id": 987,
            "owner_id": 654,
        }
        with patch(
            "viberr_runner.native_github.NativeGitHub.fork", return_value=expected
        ) as observe:
            fix = request_publication(self.run.pk)
            self.assertIsNone(observe.call_args.args[0]["repository_id"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_fork_repository_id, 987)
        self.assertEqual(self.project.github_fork_owner_id, 654)
        self.assertEqual(fix.request_authority["fork_repository_id"], 987)
        self.assertTrue(candidates(self.runner)["items"])
        Project.objects.filter(pk=self.project.pk).update(github_fork_repository_id=988)
        self.assertEqual(candidates(self.runner)["items"], [])

    def test_replay_rechecks_issue_before_launch_and_revocation_blocks_new_grants(self):
        self.allow_publication()
        request_publication(self.run.pk)
        replay = self.claim_replay()
        self.item.refresh_from_db()
        source_url = reverse("runner_refresh_source", args=[replay.pk])
        body = {"claim_token": str(self.item.claim_token), "mode": "initial"}
        response = self.client.post(source_url, body, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        plan = self.run.plans.get(pk=self.run.plan_reference)
        self.assertNotIn("retained_requirements", replay.configuration_snapshot)
        self.assertEqual(
            response.json()["retained_requirements"],
            {
                "acceptance_criteria": plan.document["acceptance_criteria"],
                "automatic_checks": None,
            },
        )
        with patch(
            "work_queue.github.issue_comments", return_value=[{"body": "Changed"}]
        ):
            response = self.client.post(
                source_url,
                body,
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 409, response.content)
        self.project.mode = ProjectMode.PRIVATE
        self.project.save()
        with self.assertRaises(RunConflict):
            authorize(replay)
