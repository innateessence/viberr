from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from viberr_executor.artifacts import pack
from viberr_runner import native_contract as contract
from viberr_runner.automatic import baseline_digest
from viberr_runner.delivery import DeliveryReadUnavailable
from viberr_runner.private_fix import OUTCOME
from work_queue.models import MergeEvidence, QueueItem
from work_queue.services import claim_next, enqueue_item, import_issue
from work_queue.test_selection import source_issue

from .factory_models import FactoryArtifact
from .factory_native import bind_automatic_intake
from .followup_services import original_automatic_checks
from .models import RetainedFix, Run
from .publication_observations import claim_observation, finish_observation, observe_run
from .publication_services import outstanding_pull_numbers
from .retained_fixes import replay_snapshot
from .retained_selection import retained_checks_digest
from .recovery_services import request_cancellation
from .retention import acknowledge, purge_candidates, purge_run
from .secrets import secret_document
from .services import RunConflict, claim_run, finish_run, recover_claim
from .settings_models import RunnerSchedule, RunnerSettings
from .test_support import approve_test_project, claim_hints
from .test_factory_delivery import Provider, PublicationObservationMixin


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FollowupTests(PublicationObservationMixin, TestCase):
    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project.pk).update(
            monitored=True, fix_issues=True
        )
        self.project.refresh_from_db()
        self.event = {"kind": "review", "id": 255, "attempt": 1, "digest": "8" * 64}
        self.prepare_provider(self.provider)

    def complete_delivery(self):
        QueueItem.objects.filter(pk=self.item.pk).update(
            branch_name="task/bounded-change"
        )
        self.item.refresh_from_db()
        super().complete_delivery()

    def prepare_provider(self, provider):
        provider.raw.update(
            draft=False,
            url=provider.raw["html_url"]
            .replace("github.com/", "api.github.com/repos/")
            .replace("/pull/", "/pulls/"),
        )
        provider.raw["base"]["sha"] = self.workspace["base_revision"]
        for side in ("base", "head"):
            provider.raw[side]["repo"].setdefault("owner", {"id": provider.owner_id})

    def observe_events(self, *events, error=None):
        with patch(
            "runner_control.publication_observations.feedback_events",
            return_value=[(event, "Private review text") for event in events],
            side_effect=error,
        ):
            observed = self.observe()
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        return observed

    def claim_followup(self, *, manual_only=False):
        return claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner, manual_only=manual_only),
        )

    def finish_failed_followup(self, run):
        return finish_run(
            runner=self.runner,
            run_id=run.pk,
            claim_token=run.item.claim_token,
            status="failed",
            error_summary="Required checks did not pass.",
        )

    def mark_retained_request(self):
        original = Run.objects.create(
            item=self.item,
            runner=self.runner,
            state=Run.State.COMPLETED,
            result_status=QueueItem.Status.SUCCEEDED,
            native_outcome=OUTCOME,
        )
        return RetainedFix.objects.create(
            original=original, request_id=uuid4(), binding={}, bundle_digest="a" * 64
        )

    def test_only_the_delivered_replay_unblocks_feedback_and_later_feedback(self):
        request = self.mark_retained_request()
        self.observe_events(self.event)
        self.assertFalse(self.item.followup)
        self.assertEqual(self.claim_followup().state, Run.State.EMPTY)
        request.replay = self.run
        request.save(update_fields=["replay"])
        self.make_due()
        self.observe_events(self.event)
        self.assertEqual(self.item.followup["run_id"], str(self.run.pk))
        updated_pull = self.complete_followup_push()
        self.provider = Provider(self.workspace, updated_pull)
        self.prepare_provider(self.provider)
        second_event = {**self.event, "id": 256}
        self.observe_events(second_event)
        second = self.claim_followup()
        self.assertEqual(second.item_id, self.item.pk)
        self.assertEqual(
            second.configuration_snapshot["followup"]["run_id"], str(self.run.pk)
        )
        self.assertEqual(
            second.configuration_snapshot["followup"]["event"], second_event
        )
        self.assertNotIn("retained_fix", second.configuration_snapshot)

    def context_document(self, **kwargs):
        document = super().context_document(**kwargs)
        followup = self.run.configuration_snapshot.get("followup")
        if followup:
            document["repository"]["base_tree_sha"] = followup["workspace"]["tree_sha"]
        return document

    def write(self, kind, payload, operation_id=None):
        if kind == "native_workspace" and self.run.configuration_snapshot.get(
            "followup"
        ):
            self.workspace.update(tree_sha="6" * 40, commit_sha="7" * 40)
            payload = {**payload, "workspace": self.workspace}
        return super().write(kind, payload, operation_id)

    def test_feedback_claim_retains_source_and_original_pull_at_capacity(self):
        original_source = deepcopy(self.run.source_snapshot)
        self.assertEqual(self.observe_events(self.event)["status"], "awaiting_review")
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
        pending = self.item.followup
        self.assertEqual(pending["event"], self.event)
        self.assertEqual(pending["workspace"], self.workspace)
        self.assertNotIn("Private review text", repr(self.run.native_status))
        self.assertIsNone(claim_next())
        self.assertEqual(self.claim_followup(manual_only=True).state, Run.State.EMPTY)
        repair = self.claim_followup()
        self.assertEqual(repair.item_id, self.item.pk)
        self.assertEqual(repair.configuration_snapshot["followup"], pending)
        self.assertEqual(repair.source_snapshot, original_source)
        self.assertEqual(repair.item.result_url, self.pull["url"])
        self.assertNotEqual(repair.item.claim_token, self.claim)

    def test_automatic_followup_uses_verified_original_intake_and_blocks_a_dropped_check(
        self,
    ):
        request = self.mark_retained_request()
        request.replay = self.run
        request.save(update_fields=["replay"])
        self.run.configuration_snapshot["execution_policy"][
            "validation_profile"
        ] = ValidationChecks.AUTOMATIC
        proposal = {
            "schema_version": 1,
            "inputs": [{"path": "build.plan", "sha256": "", "dependency": False}],
            "packages": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${TOOLS}/bin/test-runner", suite],
                    "evidence": [
                        {"kind": "junit", "path": f"source/reports/{suite}.xml"}
                    ],
                }
                for suite in ("api", "watch")
            ],
        }
        binding = replay_snapshot(request)
        self.run.configuration_snapshot["retained_fix"] = binding
        self.run.configuration_snapshot["retained_checks_digest"] = (
            retained_checks_digest(self.run.pk, binding, proposal)
        )
        self.run.save(update_fields=["configuration_snapshot"])
        Project.objects.filter(pk=self.project.pk).update(
            validation_profile=ValidationChecks.AUTOMATIC
        )
        intake = {"verdict": "accept", "automatic_checks": proposal}
        document = {"payload": intake}
        FactoryArtifact.objects.create(
            run=self.run,
            context=self.context,
            operation_id=uuid4(),
            role="intake",
            sequence=1,
            round=1,
            document=document,
            digest=contract.digest(document),
        )
        validation = self.evidence["validation"]
        with (
            patch(
                "runner_control.native_services.passing_workspace_validation",
                return_value=validation,
            ),
            patch(
                "runner_control.followup_services.contract.validation_evidence",
                return_value=validation,
            ),
        ):
            self.observe_events(self.event)
            followup = self.item.followup
            pin = original_automatic_checks(self.item, self.run, followup)
            self.assertEqual(
                pin,
                {
                    "run_id": str(self.run.pk),
                    "digest": baseline_digest(proposal),
                    "proposal": proposal,
                },
            )
            current = self.claim_followup()
            self.assertEqual(current.item_id, self.item.pk)
            self.assertEqual(
                current.configuration_snapshot["automatic_followup_baseline"], pin
            )
            self.assertEqual(
                bind_automatic_intake(current, self.context, intake), proposal
            )
            downgraded = {
                **intake,
                "automatic_checks": {**proposal, "checks": proposal["checks"][:1]},
            }
            with self.assertRaisesMessage(
                RunConflict, "keep the original verified Automatic checks"
            ):
                bind_automatic_intake(current, self.context, downgraded)
            with (
                patch(
                    "runner_control.factory_native.latest_artifact",
                    side_effect=RunConflict("Original intake is unavailable."),
                ),
                self.assertRaisesMessage(
                    RunConflict, "Restore the original delivery evidence"
                ),
            ):
                original_automatic_checks(self.item, self.run, followup)

        history = reverse("runner_plan_detail", args=[current.pk])
        response = self.client.get(history)
        self.assertContains(response, pin["digest"])
        self.assertNotContains(response, "build.plan")
        recovered = recover_claim(runner=self.runner, run_id=current.pk)
        self.assertEqual(
            recovered.configuration_snapshot["automatic_followup_baseline"], pin
        )
        future = timezone.now() + timedelta(days=366)
        with self.assertRaisesMessage(RunConflict, "Active or unacknowledged"):
            purge_run(current.pk, future)
        completed = self.finish_failed_followup(current)
        with self.assertRaisesMessage(RunConflict, "Active or unacknowledged"):
            purge_run(completed.pk, future)
        acknowledge(
            self.runner, completed.pk, current.item.claim_token, completed.finish_digest
        )
        self.assertIn(
            completed.pk,
            purge_candidates(self.runner, future).values_list("pk", flat=True),
        )
        purge_run(completed.pk, future)
        completed.refresh_from_db()
        self.assertEqual(
            completed.configuration_snapshot["automatic_followup_baseline"],
            {"run_id": str(self.run.pk), "digest": pin["digest"]},
        )
        self.assertNotContains(self.client.get(history), "build.plan")

    def test_withdrawn_feedback_restores_terminal_status_and_cancels_active_work(self):
        self.observe_events(self.event)
        self.make_due()
        self.observe_events()
        self.assertEqual(self.item.followup, {})
        self.assertEqual(self.item.status, QueueItem.Status.SUCCEEDED)
        self.make_due()
        self.observe_events(self.event)
        repair = self.claim_followup()
        self.make_due()
        self.observe_events()
        repair.refresh_from_db()
        self.assertIsNotNone(repair.cancellation_requested_at)
        self.assertEqual(repair.state, Run.State.ACTIVE)

    def test_observations_keep_identical_pin_followup_queued_and_active_without_original_profile(
        self,
    ):
        original_profile_id = self.run.configuration_snapshot["runner_configuration_id"]
        values = RunnerSettings.objects.values().get(pk=original_profile_id)
        values.pop("id")
        values["name"] = "Fallback with original publication pins"
        alternate = RunnerSettings.objects.create(**values)
        approve_test_project(self.project, alternate, publish_prs=True)
        RunnerSettings.objects.filter(pk=original_profile_id).update(paused=True)

        original_request = self.provider.request
        pull_path = self.provider.raw["url"].removeprefix("https://api.github.com")
        reviews = [
            {
                "id": 255,
                "submitted_at": "2026-11-22T12:00:00Z",
                "state": "CHANGES_REQUESTED",
                "pull_request_url": self.provider.raw["url"],
                "commit_id": self.workspace["commit_sha"],
                "body": "Cover the empty input.",
                "user": {
                    "id": self.provider.owner_id,
                    "login": self.workspace["repository"].split("/")[0],
                    "type": "User",
                },
            }
        ]

        def request(method, path):
            self.assertEqual(method, "GET")
            if path.startswith(f"{pull_path}/reviews?"):
                return deepcopy(reviews)
            if path.startswith(f"/repos/{self.workspace['repository']}/actions/runs?"):
                return {"total_count": 0, "workflow_runs": []}
            return original_request(method, path)

        with (
            patch.object(self.provider, "request", side_effect=request) as reads,
            patch(
                "runner_control.publication_observations.MergeGitHub",
                return_value=self.provider,
            ) as client,
        ):
            observed = observe_run(self.run.pk)
            self.assertEqual(observed["followup_event"]["id"], 255)
            self.item.refresh_from_db()
            self.assertEqual(self.item.status, QueueItem.Status.QUEUED)
            pending = self.item.followup
            replacement = Credential(
                name="Different writer", provider="github", kind="token"
            )
            replacement.set_secret("different-writer-fixture-token")
            replacement.save()
            RunnerSettings.objects.filter(pk=original_profile_id).update(
                repository_credential=replacement
            )
            self.make_due()
            observe_run(self.run.pk)
            self.item.refresh_from_db()
            self.assertEqual(self.item.followup, pending)

            schedule = RunnerSchedule.objects.create(
                name="Original profile legacy schedule"
            )
            RunnerSchedule.objects.filter(pk=schedule.pk).update(
                schedule_mode="windows",
                windows={"invalid": True},
            )
            RunnerSettings.objects.filter(pk=original_profile_id).update(
                schedule_id=schedule.pk
            )
            self.make_due()
            observe_run(self.run.pk)
            self.item.refresh_from_db()
            self.assertEqual(self.item.followup, pending)

            repair = self.claim_followup()
            self.assertEqual(
                repair.configuration_snapshot["runner_configuration_id"], alternate.pk
            )
            RunnerSettings.objects.filter(pk=original_profile_id).delete()
            self.make_due()
            observe_run(self.run.pk)
            repair.refresh_from_db()
            self.assertIsNone(repair.cancellation_requested_at)
            self.assertEqual(repair.configuration_snapshot["followup"], pending)

            reviews.clear()
            self.make_due()
            observe_run(self.run.pk)
            repair.refresh_from_db()
            self.assertIsNotNone(repair.cancellation_requested_at)
            self.assertEqual(repair.state, Run.State.ACTIVE)

            self.project.refresh_from_db()
            self.project.runner_approvals.pop(str(alternate.pk))
            self.project.save(update_fields=["runner_approvals"])
            self.make_due()
            self.assertEqual(observe_run(self.run.pk)["status"], "blocked")

        self.assertEqual(
            [
                call.args[1].split("?")[0]
                for call in reads.call_args_list
                if "/reviews?" in call.args[1]
            ],
            [f"{pull_path}/reviews"] * 5,
        )
        self.assertEqual(
            [
                (call.args[0], call.kwargs["read_only"])
                for call in client.call_args_list
            ],
            [(self.github.get_secret()["secret"], True)] * 5,
        )

    def test_repository_grant_rechecks_monitoring_and_original_credentials_before_dispatch(
        self,
    ):
        self.observe_events(self.event)
        repair = self.claim_followup()
        grant = {
            "scope": "run",
            "run_id": str(repair.pk),
            "claim_token": str(repair.item.claim_token),
            "purpose": "repository",
        }
        self.assertEqual(
            secret_document(grant, self.runner)["credential"]["id"], self.github.pk
        )
        Project.objects.filter(pk=self.project.pk).update(monitored=False)
        with self.assertRaisesMessage(RunConflict, "publication authority"):
            secret_document(grant, self.runner)
        Project.objects.filter(pk=self.project.pk).update(monitored=True)
        type(self.github).objects.filter(pk=self.github.pk).update(
            revoked_at=timezone.now()
        )
        with self.assertRaisesMessage(RunConflict, "Project access changed"):
            secret_document(grant, self.runner)

    def test_late_competing_pull_blocks_followup_repository_grant_with_own_pull_exempt(
        self,
    ):
        self.project.documentation_urls = [
            "https://docs.python.org/3/library/pathlib.html"
        ]
        self.project.save(update_fields=["documentation_urls"])
        self.issue_source()
        Project.objects.filter(pk=self.project.pk).update(
            enabled_at=timezone.now() - timedelta(days=1)
        )
        fresh = source_issue(
            title=self.item.title, body=self.item.instructions, author_id=456
        )
        import_issue(project=self.project, repository_id=123, **fresh)
        self.item.refresh_from_db()
        source = {
            **self.run.source_snapshot,
            "revision": fresh["revision"],
            "metadata": self.item.source_metadata,
        }
        original_pull = self.pull["number"]
        QueueItem.objects.filter(pk=self.item.pk).update(
            source_snapshot=source,
            competing_pulls=[original_pull],
        )
        Run.objects.filter(pk=self.run.pk).update(source_snapshot=source)
        self.observe_events(self.event)
        repair = self.claim_followup()
        self.assertEqual(repair.item.source, QueueItem.Source.GITHUB)
        self.assertNotIn("documentation_urls", repair.configuration_snapshot)
        grant = {
            "scope": "run",
            "run_id": str(repair.pk),
            "claim_token": str(repair.item.claim_token),
            "purpose": "repository",
        }
        self.assertEqual(
            secret_document(grant, self.runner)["credential"]["id"], self.github.pk
        )
        QueueItem.objects.filter(pk=self.item.pk).update(
            competing_pulls=[original_pull, 27]
        )
        with self.assertRaisesMessage(RunConflict, "Open pull request #27"):
            secret_document(grant, self.runner)

    def test_replay_with_edited_text_does_not_retry_a_failed_event(self):
        self.observe_events(self.event)
        first = self.finish_failed_followup(self.claim_followup())
        self.assertEqual(first.result_url, self.pull["url"])
        self.make_due()
        self.observe_events({**self.event, "digest": "9" * 64})
        self.assertFalse(self.item.followup)
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        distinct = {**self.event, "id": 256}
        self.make_due()
        self.observe_events(distinct)
        second = self.finish_failed_followup(self.claim_followup())
        self.assertEqual(second.configuration_snapshot["followup"]["event"], distinct)
        self.make_due()
        self.observe_events({**self.event, "id": 257})
        self.assertFalse(self.item.followup)

    def test_forged_linkage_cannot_bypass_capacity(self):
        self.observe_events(self.event)
        QueueItem.objects.filter(pk=self.item.pk).update(
            followup={**self.item.followup, "pull_number": 10}
        )
        self.assertEqual(self.claim_followup().state, Run.State.EMPTY)
        additional = enqueue_item(
            project=self.project, title="Other", instructions="New work"
        )
        self.assertEqual(self.claim_followup().state, Run.State.EMPTY)
        additional.refresh_from_db()
        self.assertEqual(additional.status, QueueItem.Status.QUEUED)

    def test_missing_feedback_permission_leaves_closure_observation_live(self):
        self.observe_events(self.event)
        self.make_due()
        self.assertEqual(
            self.observe_events(error=DeliveryReadUnavailable("feedback unavailable"))[
                "status"
            ],
            "awaiting_review",
        )
        self.assertFalse(self.item.followup)
        self.make_due()
        self.provider.raw["state"] = "closed"
        self.assertEqual(
            self.observe_events(error=DeliveryReadUnavailable("feedback unavailable"))[
                "status"
            ],
            "closed_unmerged",
        )
        self.assertEqual(outstanding_pull_numbers({123}), {})

    def complete_followup_push(self, *, cancel=False):
        pull = self.pull
        self.run = self.claim_followup()
        self.claim = self.run.item.claim_token
        self.original = self.changed
        self.changed = pack(
            {
                "requirements.txt": (0o644, b"example==1.0\n"),
                "file.py": (0o644, b"fixed\n"),
            }
        )
        self.intent_ids, self.operations, self.publications = [], [], []
        self.complete_validation()
        data = {
            **self.common(),
            "publication_id": str(uuid4()),
            "workspace_id": str(self.workspace_entry.operation_id),
            "workspace": self.workspace,
        }
        with self.assertRaisesMessage(
            RunConflict, "only update its original pull request"
        ):
            self.write(
                "native_intent", contract.delivery_intent(stage="create_pr", **data)
            )
        push = self.write(
            "native_intent", contract.delivery_intent(stage="push", **data)
        )
        self.intent_ids.append(str(push.operation_id))
        updated_pull = {**pull, "head_sha": self.workspace["commit_sha"]}
        publication = {
            "intent_ids": [str(push.operation_id)],
            "workspace_id": data["workspace_id"],
            "publication_id": data["publication_id"],
            "workspace": self.workspace,
            "pushed_sha": self.workspace["commit_sha"],
        }
        with self.assertRaisesMessage(
            RunConflict, "cannot replace its owned pull request"
        ):
            self.write(
                "native_delivery",
                contract.delivery_record(
                    **publication,
                    pull_request={
                        **updated_pull,
                        "number": 10,
                        "url": updated_pull["url"][:-1] + "10",
                    },
                ),
            )
        if cancel:
            request_cancellation(self.run.pk)
        self.write(
            "native_delivery",
            contract.delivery_record(**publication, pull_request=updated_pull),
        )
        self.publications.append(
            {
                "intent_id": str(push.operation_id),
                "publication_id": data["publication_id"],
                "stage": "push",
                "state": "known_pr",
                "pushed_sha": self.workspace["commit_sha"],
                "pull_request": updated_pull,
            }
        )
        evidence = {
            **self.evidence,
            "run_id": str(self.run.pk),
            "operation_id": str(uuid4()),
            "configuration_revision": self.run.configuration_revision,
            "context": {"id": str(self.context.pk), "digest": self.context.digest},
            "workspace": self.workspace,
            "validation": contract.validation_evidence(self.validation.payload),
            "delivery": {
                "mode": "pull_request",
                "pull_request": updated_pull,
                "pushed_sha": updated_pull["head_sha"],
            },
        }
        if not cancel:
            self.write("verified_delivery", evidence)
        self.terminate()
        if cancel:
            response = self.post(
                "runner_cancellation",
                {"claim_token": str(self.claim), "termination_confirmed": True},
            )
            self.assertEqual(response.status_code, 200, response.content)
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="failed" if cancel else "succeeded",
            result_url=pull["url"],
        )
        return updated_pull

    def test_followup_delivery_requires_one_push_and_supersedes_stale_observation(self):
        original_run = self.run
        self.observe_events(self.event)
        self.make_due()
        _, old_token = claim_observation(original_run.pk, timezone.now())
        updated_pull = self.complete_followup_push()
        with self.assertRaisesMessage(RunConflict, "newer verified delivery"):
            finish_observation(
                original_run.pk, old_token, {"status": "closed_unmerged"}, self.auth
            )
        self.assertEqual(outstanding_pull_numbers({123}), {123: {9}})
        closed = Provider(self.workspace, updated_pull, state="closed")
        with patch(
            "runner_control.publication_observations.MergeGitHub", return_value=closed
        ):
            self.assertEqual(observe_run(self.run.pk)["status"], "closed_unmerged")
        self.assertEqual(outstanding_pull_numbers({123}), {})

    def observe_canceled_followup_merge(self, *, original_issue_number):
        original = self.run
        self.observe_events(self.event)
        updated_pull = self.complete_followup_push(cancel=True)
        self.assertFalse(self.run.evidence.filter(kind="verified_delivery").exists())
        self.issue_source()
        Run.objects.filter(pk=original.pk).update(
            source_snapshot={
                **original.source_snapshot,
                "issue_number": original_issue_number,
            }
        )
        self.provider = Provider(
            self.workspace, updated_pull, state="closed", merged=True
        )
        self.assertEqual(self.observe()["status"], "merged")

    def test_human_merge_of_confirmed_followup_push_after_cancellation_unlocks_issue(
        self,
    ):
        self.observe_canceled_followup_merge(original_issue_number=1)
        self.assertTrue(
            MergeEvidence.objects.filter(repository_id=123, issue_number=1).exists()
        )

    def test_canceled_followup_cannot_unlock_another_source_issue(self):
        self.observe_canceled_followup_merge(original_issue_number=2)
        self.assertFalse(MergeEvidence.objects.exists())


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class MixedCaseForkFollowupTests(PublicationObservationMixin, TestCase):
    fork_url = "https://github.com/Personal/Configured.git"
    fork_identity = {
        "repository": "personal/configured",
        "repository_id": 789,
        "owner_id": 987,
    }

    def test_configured_fork_casing_preserves_the_verified_canonical_route(self):
        Project.objects.filter(pk=self.project.pk).update(
            monitored=True, fix_issues=True
        )
        self.provider.fork_metadata["permissions"] = {"push": True}
        self.provider.raw.update(
            draft=False, url="https://api.github.com/repos/example/configured/pulls/9"
        )
        self.provider.raw["base"]["sha"] = self.workspace["base_revision"]
        event = {"kind": "review", "id": 1, "attempt": 1, "digest": "a" * 64}
        with patch(
            "runner_control.publication_observations.feedback_events",
            return_value=[(event, "Refine tests")],
        ):
            self.assertEqual(self.observe()["status"], "awaiting_review")
        self.item.refresh_from_db()
        self.assertEqual(self.item.followup["workspace"]["fork"], self.fork_identity)
        self.project.refresh_from_db()
        for url in ("https://github.com/personal/other.git", self.fork_url):
            self.project.fork_url = url
            self.project.save(update_fields=["fork_url"])
        Project.objects.filter(pk=self.project.pk).update(
            github_fork_repository_id=self.fork_identity["repository_id"],
            github_fork_owner_id=self.fork_identity["owner_id"],
        )
        run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.assertEqual(run.state, Run.State.EMPTY)
