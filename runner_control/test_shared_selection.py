from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential, RunnerPreflightGrant
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from viberr_runner.native_contract import termination_record
from viberr_runner.controller import Controller
from viberr_runner.journal import Journal
from work_queue.models import QueueItem
from work_queue.services import (
    enqueue_item,
    finish_item,
    import_issue,
    source_wait_reason,
)
from work_queue.test_fixtures import assess_issue
from work_queue.test_selection import selected_project, source_issue

from .auth import token_digest
from .configuration import configuration_for_run
from .configuration_order import update_runner_order
from .deletion import delete_runner
from .models import Run, RunnerIdentity
from .plan_presentation import documentation_catalog_is_safe
from .settings_models import RunnerSchedule, RunnerSettings, TokenBudget
from .test_support import (
    CONTROLLER_SECRET,
    approve_test_project,
    provision_test_profile,
    verify_fixture_subscription,
)


class SelectionFixture:
    def setUp(self):
        super().setUp()
        self.runner, self.client = self.actor("fixture-controller")
        self.first = provision_test_profile(self.runner, writer=False)
        self.second = self.additional_profile("Secondary")
        self.project = Project.objects.create(
            name="Repo",
            repository_url="https://github.com/fixture/shared",
            validation_profile=ValidationChecks.STDLIB,
        )
        for profile in (self.first, self.second):
            approve_test_project(self.project, profile)

    def actor(self, name):
        token = f"synthetic-{name}"
        runner = RunnerIdentity.objects.create(
            name=name,
            token_digest=token_digest(token),
            controller_digest=token_digest(CONTROLLER_SECRET),
        )
        return runner, self.actor_client(token)

    def additional_profile(self, name):
        account = Credential(name=f"{name} account", provider="codex", kind="login")
        account.set_secret("managed-subscription-login")
        account.save()
        verify_fixture_subscription(account)
        return RunnerSettings.objects.create(
            name=name,
            identity=self.runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model="fixture-model",
            implementation_credential=account,
            issue_credential=self.first.issue_credential,
        )

    @staticmethod
    def actor_client(token):
        return Client(
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_X_VIBERR_CONTROLLER_SECRET=CONTROLLER_SECRET,
        )

    def enqueue(self, title="Queued change", **kwargs):
        return enqueue_item(project=self.project, title=title, **kwargs)

    def page(self, **query):
        response = self.client.get(reverse("runner_candidates"), query)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def payload(self, page=None, profile=None, *, drain=False):
        page = page if page is not None else self.page()
        candidate = page["items"][0]
        return {
            "run_id": str(uuid4()),
            "configuration_revision": page["configuration_revision"],
            "selection_revision": page["selection_revision"],
            "item_id": candidate["item_id"],
            "profile_id": profile.pk if profile else candidate["profile_ids"][0],
            "drain": drain,
        }

    def claim(self, payload):
        return self.client.post(
            reverse("runner_claim"), payload, content_type="application/json"
        )

    def complete_fixture(self, run):
        self.assertEqual(
            finish_item(
                item_id=run.item_id,
                claim_token=run.item.claim_token,
                status=QueueItem.Status.FAILED,
                runner_run=run,
            ),
            1,
        )
        Run.objects.filter(pk=run.pk).update(
            state=Run.State.COMPLETED,
            active_slot=None,
            finished_at=timezone.now(),
        )

    def identity_fixture(self):
        self.runner.refresh_from_db()
        return self.runner


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class SharedSelectionTests(SelectionFixture, TestCase):
    def test_unsafe_catalog_skips_initial_fixes_and_offers_next_project(self):
        token = "fixture-rotated-documentation-token"
        unsafe_url = f"https://docs.example.com/{token}"
        public_url = "https://docs.python.org/3/library/pathlib.html"
        rotating = Credential(
            name="Rotating unrelated token", kind=Credential.Kind.TOKEN
        )
        rotating.set_secret("fixture-original-token")
        rotating.save()
        Project.objects.filter(pk=self.project.pk).update(
            github_repository_id=99, github_owner_id=42, github_default_branch="main"
        )
        self.project.refresh_from_db()
        self.project.monitored = self.project.fix_issues = True
        self.project.documentation_urls = [unsafe_url]
        for profile in (self.first, self.second):
            approve_test_project(self.project, profile)
        other = selected_project(
            repository_url="https://github.com/fixture/next",
            github_repository_id=100,
            validation_profile=ValidationChecks.STDLIB,
            documentation_urls=[public_url],
        )
        approve_test_project(other, self.first)
        for number in (1, 2, 3):
            import_issue(project=self.project, **source_issue(number))
        first = assess_issue(self.project.items.get(issue_number=1))
        second = assess_issue(self.project.items.get(issue_number=2))
        triage = self.project.items.get(issue_number=3)
        self.project.items.filter(pk__in=(first.pk, second.pk)).update(
            priority=QueueItem.Priority.HIGH
        )
        import_issue(project=other, **source_issue(4))
        next_issue = assess_issue(other.items.get(issue_number=4))
        manual = self.enqueue()
        original = self.page()
        self.assertEqual(original["items"][0]["item_id"], first.pk)

        rotating.set_secret(token)
        rotating.save()
        with patch(
            "runner_control.shared_selection.documentation_catalog_is_safe",
            wraps=documentation_catalog_is_safe,
        ) as check:
            page = self.page()
        self.assertEqual(
            [(row["item_id"], row["workflow"]) for row in page["items"]],
            [(next_issue.pk, "native"), (manual.pk, "native"), (triage.pk, "triage")],
        )
        self.assertEqual(
            [call.args[0] for call in check.call_args_list],
            [[unsafe_url], [public_url]],
        )
        self.assertIs(
            check.call_args_list[0].kwargs["redaction"],
            check.call_args_list[1].kwargs["redaction"],
        )
        self.assertNotIn(token, str(page))
        self.assertNotIn(public_url, str(page))
        stale = self.claim(self.payload(original))
        self.assertContains(stale, "Candidate selection changed", status_code=409)
        self.assertNotContains(stale, token, status_code=409)
        response = self.claim(self.payload(page))
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(pk=response.json()["run"]["id"])
        self.assertEqual(run.item_id, next_issue.pk)
        self.assertEqual(run.configuration_snapshot["documentation_urls"], [public_url])

    @override_settings(VIBERR_API_TOKEN="fixture-unavailable-catalog-token")
    def test_invalid_or_unsafe_catalog_can_leave_an_empty_selection(self):
        project = selected_project(
            validation_profile=ValidationChecks.STDLIB,
            documentation_urls=[
                "https://docs.example.com/fixture-unavailable-catalog-token"
            ],
        )
        approve_test_project(project, self.first)
        import_issue(project=project, **source_issue())
        assess_issue(project.items.get(issue_number=1))
        unsafe = self.page()
        self.assertEqual(unsafe["items"], [])
        self.assertIsNone(unsafe["next_after"])
        self.assertNotIn("automatic_intake_blocked", self.page(manual_only="true"))

        Project.objects.filter(pk=project.pk).update(documentation_urls=["invalid"])
        self.assertEqual(self.page()["items"], [])
        settled = self.claim({"run_id": str(uuid4()), "settle_empty": True})
        self.assertEqual(settled.status_code, 200, settled.content)
        self.assertEqual(settled.json()["run"]["state"], Run.State.EMPTY)

    def test_manual_only_marks_eligible_automatic_imports_and_excludes_them_from_claims(
        self,
    ):
        Project.objects.filter(pk=self.project.pk).update(
            github_repository_id=99, github_owner_id=42, github_default_branch="main"
        )
        self.project.refresh_from_db()
        self.project.validation_profile = ValidationChecks.AUTOMATIC
        self.project.monitored = self.project.fix_issues = True
        for profile in (self.first, self.second):
            approve_test_project(self.project, profile)
        import_issue(project=self.project, **source_issue(1, labels=["in progress"]))
        self.assertEqual(self.page()["items"], [])
        self.assertNotIn("automatic_intake_blocked", self.page(manual_only="true"))

        self.assertTrue(import_issue(project=self.project, **source_issue(2)))
        issue = QueueItem.objects.get(project=self.project, issue_number=2)
        assess_issue(issue)
        self.assertEqual(source_wait_reason(issue), "")
        [item] = self.page()["items"]
        self.assertEqual(item["item_id"], issue.pk)
        blocked = self.page(manual_only="true")
        self.assertIs(blocked["automatic_intake_blocked"], True)
        self.assertEqual(blocked["items"], [])
        claim = self.claim(
            {
                "run_id": str(uuid4()),
                "configuration_revision": blocked["configuration_revision"],
                "selection_revision": blocked["selection_revision"],
                "item_id": issue.pk,
                "profile_id": self.first.pk,
                "manual_only": True,
            }
        )
        self.assertEqual(claim.status_code, 409)
        self.assertFalse(Run.objects.exists())

    def test_manual_only_reports_filtered_automatic_work_and_preserves_other_candidates(
        self,
    ):
        self.project.validation_profile = ValidationChecks.AUTOMATIC
        self.project.save(update_fields=["validation_profile"])
        for profile in (self.first, self.second):
            approve_test_project(self.project, profile)
        self.assertNotIn("automatic_intake_blocked", self.page(manual_only="true"))
        automatic = self.enqueue()
        RunnerPreflightGrant.objects.create(
            runner=self.runner, credential=self.first.implementation_credential
        )
        blocked = self.page(manual_only="true")
        self.assertIs(blocked["automatic_intake_blocked"], True)
        self.assertEqual(blocked["items"], [])
        self.assertEqual(
            blocked["usage_credential_ids"], [self.first.implementation_credential_id]
        )

        _, outsider = self.actor("isolated-controller")
        response = outsider.get(reverse("runner_candidates"), {"manual_only": "true"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("automatic_intake_blocked", response.json())

        ordinary = Project.objects.create(
            name="Ordinary",
            repository_url="https://github.com/fixture/ordinary",
            validation_profile=ValidationChecks.STDLIB,
        )
        approve_test_project(ordinary, self.first)
        manual = enqueue_item(project=ordinary, title="Ordinary change")
        filtered = self.page(manual_only="true")
        self.assertIs(filtered["automatic_intake_blocked"], True)
        self.assertEqual([row["item_id"] for row in filtered["items"]], [manual.pk])
        unfiltered = self.page()
        self.assertNotIn("automatic_intake_blocked", unfiltered)
        self.assertEqual(
            {row["item_id"] for row in unfiltered["items"]}, {automatic.pk, manual.pk}
        )

    def test_numeric_turns_restart_and_replay_once(self):
        self.first.tasks_per_turn = 2
        self.first.save()
        self.second.tasks_per_turn = 1
        self.second.save()
        expected = [self.first, self.first, self.second, self.first]
        for profile in expected:
            item = self.enqueue()
            payload = self.payload()
            self.assertEqual(payload["profile_id"], profile.pk)
            response = self.claim(payload)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["run"]["item_id"], item.pk)
            self.assertEqual(
                response.json()["run"]["configuration_snapshot"][
                    "runner_configuration_id"
                ],
                profile.pk,
            )
            self.assertEqual(self.claim(payload).json(), response.json())
            current = Run.objects.get(pk=payload["run_id"])
            self.assertEqual(
                configuration_for_run(current)["runner_configuration_id"], profile.pk
            )
            self.complete_fixture(current)
            self.client = self.actor_client("synthetic-fixture-controller")
        self.assertEqual(
            self.identity_fixture().ordinary_turn,
            {"profile_id": self.first.pk, "claimed": 1},
        )

    def test_paused_middle_turn_skips_forward_without_losing_active_pin(self):
        third = self.additional_profile("Third")
        approve_test_project(self.project, third)
        for profile in (self.first, self.second, third):
            profile.tasks_per_turn = 2
            profile.save()
        self.enqueue()
        payload = self.payload(profile=self.second)
        self.assertEqual(self.claim(payload).status_code, 200)
        self.second.paused = True
        self.second.save()
        run = Run.objects.get(pk=payload["run_id"])
        self.assertEqual(
            configuration_for_run(run)["runner_configuration_id"], self.second.pk
        )
        self.complete_fixture(run)
        self.enqueue()
        self.assertEqual(
            self.page()["items"][0]["profile_ids"], [third.pk, self.first.pk]
        )

    def test_default_priority_returns_to_top_after_using_a_backup(self):
        self.first.paused = True
        self.first.save()
        self.enqueue()
        payload = self.payload()
        self.assertEqual(payload["profile_id"], self.second.pk)
        self.assertEqual(self.claim(payload).status_code, 200)
        self.complete_fixture(Run.objects.get(pk=payload["run_id"]))
        self.first.paused = False
        self.first.save()
        self.enqueue()
        self.assertEqual(self.payload()["profile_id"], self.first.pk)

    def test_unlimited_profile_keeps_its_turn_after_numeric_profile_yields(self):
        self.first.tasks_per_turn = 1
        self.first.save()
        for profile in (self.first, self.second, self.second):
            self.enqueue()
            payload = self.payload()
            self.assertEqual(payload["profile_id"], profile.pk)
            self.assertEqual(self.claim(payload).status_code, 200)
            self.complete_fixture(Run.objects.get(pk=payload["run_id"]))

    def test_rejects_stale_item_identity_even_when_profile_configuration_matches(self):
        item = self.enqueue()
        payload = self.payload()
        QueueItem.objects.filter(pk=item.pk).update(instructions="Changed source")
        response = self.claim(payload)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Candidate selection changed", status_code=409)
        self.assertEqual(self.identity_fixture().ordinary_turn, {})
        self.assertEqual(self.claim(self.payload()).status_code, 200)

    def test_window_closing_after_candidate_read_rolls_back_claim_and_turn(self):
        self.first.schedule = RunnerSchedule.objects.create(
            name="Monday window",
            schedule_mode="windows",
            windows=[{"days": [0], "start": "03:00", "end": "10:00"}],
        )
        self.first.save()
        item = self.enqueue()
        with patch.object(
            timezone, "now", return_value=datetime(2026, 4, 6, 9, 59, tzinfo=UTC)
        ):
            payload = self.payload()
        with patch.object(
            timezone, "now", return_value=datetime(2026, 4, 6, 10, tzinfo=UTC)
        ):
            rejected = self.claim(payload)
            self.assertContains(rejected, "processing window closed", status_code=409)
            item.refresh_from_db()
            self.assertEqual(item.status, QueueItem.Status.QUEUED)
            self.assertFalse(Run.objects.exists())
            self.assertEqual(self.identity_fixture().ordinary_turn, {})
            self.assertEqual(
                self.claim(self.payload(profile=self.second)).status_code, 200
            )

    def test_owned_source_refresh_uses_the_pinned_secondary_profile(self):
        selected_read = Credential(
            name="Secondary GitHub read", provider="github", kind="token"
        )
        selected_read.set_secret("fixture-secondary-github-read")
        selected_read.save()
        self.second.issue_credential = selected_read
        self.second.save()
        Project.objects.filter(pk=self.project.pk).update(
            github_repository_id=103,
            github_owner_id=104,
            github_default_branch="main",
        )
        self.project.refresh_from_db()
        for profile in (self.first, self.second):
            approve_test_project(self.project, profile)
        self.enqueue()
        payload = self.payload(profile=self.second)
        response = self.claim(payload)
        self.assertEqual(response.status_code, 200, response.content)
        repository = {
            "repository_id": self.project.github_repository_id,
            "owner_id": self.project.github_owner_id,
            "repository_url": self.project.repository_url,
            "default_branch": self.project.github_default_branch,
        }
        with patch(
            "work_queue.github.repository_metadata", return_value=repository
        ) as read:
            refreshed = self.client.post(
                reverse("runner_refresh_source", args=[payload["run_id"]]),
                {
                    "claim_token": response.json()["item"]["claim_token"],
                    "mode": "initial",
                },
                content_type="application/json",
            )
        self.assertEqual(refreshed.status_code, 200, refreshed.content)
        read.assert_called_once_with(
            self.project.repository_url, "fixture-secondary-github-read", 103
        )
        run = Run.objects.get(pk=payload["run_id"])
        self.assertEqual(
            run.configuration_snapshot["runner_configuration_id"], self.second.pk
        )
        self.assertEqual(
            run.configuration_revision, response.json()["run"]["configuration_revision"]
        )

    def test_invalid_policy_on_one_profile_leaves_the_other_profile_available(self):
        RunnerSettings.objects.filter(pk=self.first.pk).update(
            execution_policy={"invalid": True}
        )
        self.enqueue()
        configuration = self.client.get(reverse("runner_configuration")).json()
        self.assertEqual(
            [entry["runner_configuration_id"] for entry in configuration["profiles"]],
            [self.second.pk],
        )
        payload = self.payload()
        self.assertEqual(payload["profile_id"], self.second.pk)
        self.assertEqual(self.claim(payload).status_code, 200)

    def test_invalid_schedule_fails_closed_on_active_profile_without_hiding_healthy_profile(
        self,
    ):
        self.first.schedule = RunnerSchedule.objects.create(name="Private schedule")
        self.first.save()
        self.enqueue()
        payload = self.payload()
        response = self.claim(payload)
        self.assertEqual(response.status_code, 200, response.content)
        RunnerSchedule.objects.filter(pk=self.first.schedule_id).update(
            schedule_mode="windows",
            windows={"malformed": True},
        )
        configuration = self.client.get(reverse("runner_configuration")).json()
        self.assertEqual(
            [entry["runner_configuration_id"] for entry in configuration["profiles"]],
            [self.second.pk],
        )
        active_credential = self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": "run",
                "purpose": "implementation",
                "run_id": payload["run_id"],
                "claim_token": response.json()["item"]["claim_token"],
            },
            content_type="application/json",
        )
        self.assertContains(
            active_credential, "invalid schedule or execution policy", status_code=409
        )
        self.assertTrue(
            Run.objects.filter(pk=payload["run_id"], state=Run.State.ACTIVE).exists()
        )
        claim_token = response.json()["item"]["claim_token"]
        run_args = [payload["run_id"]]
        cancel = reverse("runner_cancellation", args=run_args)
        finish = reverse("runner_finish", args=run_args)
        body = {"claim_token": claim_token, "status": "failed", "outcome": "canceled"}
        self.assertEqual(
            self.client.post(
                cancel,
                {"claim_token": claim_token, "reason": "Invalid schedule"},
                content_type="application/json",
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(finish, body, content_type="application/json").status_code,
            409,
        )
        termination = self.client.post(
            reverse("runner_artifact", args=run_args),
            {
                "claim_token": claim_token,
                "operation_id": str(uuid4()),
                "kind": "native_termination",
                "data": termination_record(
                    intent_ids=[], operations=[], local_processes={}, publications=[]
                ),
            },
            content_type="application/json",
        )
        self.assertEqual(termination.status_code, 200, termination.content)
        self.assertEqual(
            self.client.post(
                cancel,
                {"claim_token": claim_token, "termination_confirmed": True},
                content_type="application/json",
            ).status_code,
            200,
        )
        completed = self.client.post(finish, body, content_type="application/json")
        self.assertEqual(completed.status_code, 200, completed.content)
        self.assertFalse(Run.objects.filter(state=Run.State.ACTIVE).exists())

    def test_reorder_resets_next_selection_and_preserves_active_attempt(self):
        self.enqueue()
        original = self.payload()
        self.assertEqual(self.claim(original).status_code, 200)
        order = list(
            RunnerSettings.objects.order_by("priority", "pk").values_list(
                "pk", flat=True
            )
        )
        update_runner_order(order, [self.second.pk, self.first.pk, 1])
        run = Run.objects.get(pk=original["run_id"])
        self.assertEqual(
            run.configuration_snapshot["runner_configuration_id"], self.first.pk
        )
        self.assertEqual(self.identity_fixture().ordinary_turn, {})
        with self.assertRaises(ValidationError):
            delete_runner(self.first.pk)
        self.complete_fixture(run)
        self.enqueue()
        self.assertEqual(self.payload()["profile_id"], self.second.pk)
        delete_runner(self.first.pk)
        self.assertTrue(self.identity_fixture().enabled)

    def test_queue_priority_and_forged_actor_or_drain_are_fenced(self):
        foreign, outsider = self.actor("outsider")
        unauthorized = provision_test_profile(foreign, writer=False)
        self.enqueue(priority=QueueItem.Priority.LOW)
        high = self.enqueue(priority=QueueItem.Priority.HIGH)
        page = self.page()
        self.assertEqual(page["items"][0]["item_id"], high.pk)
        self.assertEqual(page["items"][0]["drain_profile_ids"], [])
        self.assertEqual(
            self.claim(self.payload(page, profile=unauthorized)).status_code, 409
        )
        self.assertEqual(self.claim(self.payload(page, drain=True)).status_code, 409)
        self.assertEqual(outsider.get(reverse("runner_candidates")).json()["items"], [])
        outsider_view = outsider.get(reverse("runner_configuration")).json()
        self.assertEqual(outsider_view["credentials"], [])
        self.assertEqual(outsider_view["profiles"][0]["projects"], [])
        self.assertFalse(Run.objects.exists())
        self.assertEqual(self.identity_fixture().ordinary_turn, {})

    def test_exact_preflight_cannot_use_another_profile_account_or_stale_page(self):
        self.enqueue()
        for profile in (self.first, self.second):
            RunnerPreflightGrant.objects.create(
                runner=self.runner,
                credential_id=profile.implementation_credential_id,
            )
        payload = self.payload()
        fields = ("item_id", "profile_id", "selection_revision")
        grant = {
            "scope": "preflight",
            "backend": "codex",
            "credential_id": self.second.implementation_credential_id,
            **{key: payload[key] for key in fields},
        }
        url = reverse("runner_selected_secret")
        self.assertEqual(
            self.client.post(url, grant, content_type="application/json").status_code,
            400,
        )
        grant["credential_id"] = self.first.implementation_credential_id
        self.assertEqual(
            self.client.post(url, grant, content_type="application/json").status_code,
            200,
        )
        RunnerPreflightGrant.objects.filter(
            runner=self.runner, credential_id=self.first.implementation_credential_id
        ).delete()
        self.assertEqual(self.claim(payload).status_code, 400)
        payload = self.payload()
        self.first.implementation_credential.revoke()
        self.assertEqual(self.claim(payload).status_code, 400)
        self.assertIn(
            self.client.post(url, grant, content_type="application/json").status_code,
            (400, 409),
        )
        self.assertEqual(self.identity_fixture().ordinary_turn, {})

    def test_empty_settlement_prevents_later_claim_with_same_uuid(self):
        self.enqueue()
        payload = self.payload()
        seal = {"run_id": payload["run_id"], "settle_empty": True}
        self.assertEqual(self.claim(seal).json()["run"]["state"], Run.State.EMPTY)
        self.assertEqual(self.claim(payload).json()["run"]["state"], Run.State.EMPTY)
        self.assertEqual(self.identity_fixture().ordinary_turn, {})
        self.assertEqual(self.claim({"run_id": str(uuid4())}).status_code, 400)

    def test_operator_reassignment_requires_one_enrolled_identity_and_fresh_approvals(
        self,
    ):
        legacy, _ = self.actor("retired-controller")
        profile = provision_test_profile(legacy, writer=False)
        approve_test_project(self.project, profile)
        self.project.refresh_from_db()
        previous = self.project.runner_approvals[str(profile.pk)]
        profile.enabled = False
        profile.save()
        with self.assertRaises(CommandError):
            call_command(
                "provision_runner",
                self.runner.name,
                assign_profile=profile.pk,
                verbosity=0,
            )
        legacy.enabled = False
        legacy.save(update_fields=["enabled"])
        self.enqueue()
        payload = self.payload()
        self.assertEqual(self.claim(payload).status_code, 200)
        with self.assertRaises(CommandError):
            call_command(
                "provision_runner",
                self.runner.name,
                assign_profile=profile.pk,
                verbosity=0,
            )
        self.complete_fixture(Run.objects.get(pk=payload["run_id"]))
        call_command(
            "provision_runner", self.runner.name, assign_profile=profile.pk, verbosity=0
        )
        profile.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(profile.identity_id, self.runner.pk)
        self.assertFalse(profile.enabled)
        self.assertEqual(self.project.runner_approvals[str(profile.pk)], previous)
        self.assertEqual(
            self.identity_fixture().token_digest,
            token_digest("synthetic-fixture-controller"),
        )
        self.assertFalse(
            RunnerPreflightGrant.objects.filter(runner=self.runner).exists()
        )
        profile.enabled = True
        profile.save()
        self.enqueue()
        self.assertNotIn(profile.pk, self.page()["items"][0]["profile_ids"])

    def test_candidate_pagination_can_offer_work_beyond_blocked_first_page(self):
        for index in range(33):
            self.enqueue(title=f"Item {index}")
        first = self.page()
        self.assertEqual(len(first["items"]), 32)
        response = self.client.get(
            reverse("runner_candidates"), {"after": first["next_after"]}
        )
        next_page = response.json()
        self.assertEqual(len(next_page["items"]), 1)
        self.assertEqual(first["selection_revision"], next_page["selection_revision"])
        self.assertEqual(self.claim(self.payload(next_page)).status_code, 200)

    def test_supervisor_claims_drain_without_moving_ordinary_turn_and_skips_no_capacity(
        self,
    ):
        class DjangoMachineClient:
            def request(inner, method, path, payload=None, query=None):
                response = (
                    self.client.get(path, query or {})
                    if method == "GET"
                    else self.client.post(
                        path, payload, content_type="application/json"
                    )
                )
                self.assertEqual(response.status_code, 200, response.content)
                return response.json()

            def configuration(inner):
                return inner.request("GET", "/api/v1/runner/configuration/")

        self.second.implementation_credential.token_budget = TokenBudget.objects.create(
            name="Fixture weekly drain"
        )
        self.second.implementation_credential.save()
        self.enqueue()
        client = DjangoMachineClient()
        lifecycle = Mock()
        lifecycle.candidate_mode.return_value = False
        lifecycle.ready.return_value = True
        gates = Mock()
        gates.current.return_value = True
        recovery = Mock()

        def capacity(profile, state, *, selected_accounts, **kwargs):
            allowed = allow_work
            draining = (
                selected_accounts
                and selected_accounts[0]["credential_id"]
                == self.second.implementation_credential_id
            )
            return SimpleNamespace(
                allowed=allowed,
                permits_active_prompt=allowed,
                readings=[{"weekly_drain": {"active": bool(draining)}}],
            )

        with TemporaryDirectory() as directory, Journal(Path(directory)) as journal:
            gates.abandon_claim.side_effect = lambda state, run_id: journal.save(state)
            controller = Controller(client, journal, gates=gates)
            with patch.object(controller, "gate", side_effect=capacity):
                allow_work = False
                self.assertEqual(
                    controller.select_shared_task(
                        journal.load(), client.configuration(), lifecycle, recovery
                    ),
                    "wait",
                )
                lifecycle.ready.assert_not_called()
                lifecycle.claim_ready.assert_not_called()
                self.assertFalse(Run.objects.exists())
                allow_work = True
                lifecycle.claim_ready.return_value = False
                self.assertEqual(
                    controller.select_shared_task(
                        journal.load(), client.configuration(), lifecycle, recovery
                    ),
                    "wait",
                )
                self.assertFalse(Run.objects.exists())
                self.assertIsNone(journal.load()["operation"])
                lifecycle.claim_ready.return_value = True
                controller.select_shared_task(
                    journal.load(), client.configuration(), lifecycle, recovery
                )
                self.assertEqual(lifecycle.claim_ready.call_count, 2)
        run = Run.objects.get(state=Run.State.ACTIVE)
        self.assertEqual(
            run.configuration_snapshot["runner_configuration_id"], self.second.pk
        )
        self.assertEqual(run.configuration_snapshot["turn"], "drain")
        self.assertEqual(self.identity_fixture().ordinary_turn, {})
        self.assertEqual(
            self.runner.drain_turn, {"profile_id": self.second.pk, "claimed": 1}
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class SharedClaimRaceTests(SelectionFixture, TransactionTestCase):
    def test_two_profiles_cannot_both_claim_one_controller_slot(self):
        self.enqueue()
        page = self.page()
        intents = [self.payload(page, profile) for profile in (self.first, self.second)]
        barrier = Barrier(2)

        def claim(intent):
            close_old_connections()
            try:
                client = self.actor_client("synthetic-fixture-controller")
                barrier.wait(timeout=5)
                return client.post(
                    reverse("runner_claim"), intent, content_type="application/json"
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(2) as workers:
            result = list(workers.map(claim, intents))
        self.assertCountEqual(result, [200, 409])
        run = Run.objects.get(state=Run.State.ACTIVE)
        self.assertEqual(
            self.identity_fixture().ordinary_turn,
            {
                "profile_id": run.configuration_snapshot["runner_configuration_id"],
                "claimed": 1,
            },
        )
