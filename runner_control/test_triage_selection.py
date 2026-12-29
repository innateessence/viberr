from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode, ValidationChecks
from work_queue.decisions import triage_identity
from work_queue.models import QueueItem
from work_queue.services import enqueue_item, import_issue
from work_queue.test_selection import source_issue

from .auth import token_digest
from .configuration import authorize_project_access, configuration_for_run
from .models import Run, RunnerIdentity
from .run_diagnostics import execution_diagnostics
from .services import RunConflict
from .settings_models import ProjectRunnerSettings, RunnerSettings
from .test_support import (
    CONTROLLER_SECRET,
    approve_test_project,
    provision_test_profile,
)


class TriageSelectionFixture:
    def setUp(self):
        super().setUp()
        self.runner = RunnerIdentity.objects.create(
            name="triage-selection",
            token_digest=token_digest("synthetic-triage-selection"),
            controller_digest=token_digest(CONTROLLER_SECRET),
            ordinary_turn={"profile_id": 100, "claimed": 2},
        )
        self.client = self.runner_client()
        self.profile = provision_test_profile(self.runner)
        self.project = Project.objects.create(
            name="Assess issues",
            repository_url="https://github.com/fixture/triage",
            github_repository_id=99,
            github_owner_id=42,
            github_default_branch="main",
            monitored=True,
            fix_issues=True,
            validation_profile=ValidationChecks.STDLIB,
        )
        approve_test_project(self.project, self.profile)
        import_issue(project=self.project, **source_issue())
        self.issue = QueueItem.objects.get(project=self.project, issue_number=1)

    @staticmethod
    def runner_client():
        return Client(
            HTTP_AUTHORIZATION="Bearer synthetic-triage-selection",
            HTTP_X_VIBERR_CONTROLLER_SECRET=CONTROLLER_SECRET,
        )

    def candidates(self):
        response = self.client.get(reverse("runner_candidates"))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def claim_data(self, page):
        return {
            "run_id": str(uuid4()),
            "item_id": self.issue.pk,
            "profile_id": self.profile.pk,
            "configuration_revision": page["configuration_revision"],
            "selection_revision": page["selection_revision"],
        }

    def claim(self, data, client=None):
        return (client or self.client).post(
            reverse("runner_claim"), data, content_type="application/json"
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class TriageSelectionTests(TriageSelectionFixture, TestCase):
    def test_ready_work_precedes_unassessed_issues(self):
        QueueItem.objects.filter(pk=self.issue.pk).update(
            priority=QueueItem.Priority.HIGH
        )
        ready = enqueue_item(project=self.project, title="Ready manual task")
        self.assertEqual(
            [(row["item_id"], row["workflow"]) for row in self.candidates()["items"]],
            [(ready.pk, "native"), (self.issue.pk, "triage")],
        )

    def test_claim_pins_intake_route_and_recovers_without_advancing_turn(self):
        self.project.documentation_urls = [
            "https://docs.python.org/3/library/pathlib.html"
        ]
        self.project.save(update_fields=["documentation_urls"])
        self.profile.review_mode = RunnerSettings.RouteMode.DISABLED
        self.profile.save()
        approve_test_project(
            self.project,
            self.profile,
            publish_prs=True,
            require_independent_review=True,
        )
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                "factory": {
                    "mode": "replace",
                    "value": {
                        "roles": {"intake": {"model": "fixture-intake"}},
                    },
                }
            },
        )
        page = self.candidates()
        self.assertEqual([row["workflow"] for row in page["items"]], ["triage"])
        data = self.claim_data(page)
        response = self.claim(data)
        self.assertEqual(response.status_code, 200, response.content)
        token = response.json()["item"]["claim_token"]
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.status, QueueItem.Status.QUEUED)
        self.assertEqual(self.issue.branch_name, "")
        self.assertEqual(self.issue.source_snapshot, {})
        run = Run.objects.get(pk=data["run_id"])
        snapshot = run.configuration_snapshot
        self.assertNotIn("documentation_urls", snapshot)
        self.assertEqual(run.source_snapshot, triage_identity(self.issue))
        self.assertEqual(snapshot["triage"], run.source_snapshot)
        self.assertEqual(
            snapshot["effective"]["implementation_model"], "fixture-intake"
        )
        self.assertEqual(
            {row["id"] for row in snapshot["credential_references"]},
            {
                self.profile.implementation_credential_id,
                self.profile.issue_credential_id,
            },
        )
        self.assertNotIn("repository_credential_id", snapshot["effective"])
        self.assertNotIn("review_credential_id", snapshot["effective"])
        status = self.client.post(
            reverse("runner_native_status", args=[run.pk]),
            {"claim_token": token, "sequence": 1, "stage": "review"},
            content_type="application/json",
        )
        self.assertEqual(status.status_code, 200, status.content)
        run.refresh_from_db()
        diagnostics = execution_diagnostics(run)
        self.assertEqual(diagnostics["profile"], self.profile.name)
        account = self.profile.implementation_credential.name
        self.assertEqual(
            diagnostics["routes"],
            [
                {
                    "role": "triage",
                    "label": "Issue assessment",
                    "model": "fixture-intake",
                    "provider": "Codex",
                    "account": account,
                }
            ],
        )
        self.assertEqual(
            diagnostics["current_models"],
            [{"models": ["fixture-intake"], "provider": "Codex", "account": account}],
        )
        self.assertEqual(self.candidates()["items"], [])
        self.runner.refresh_from_db()
        self.assertEqual(self.runner.ordinary_turn, {"profile_id": 100, "claimed": 2})
        self.assertEqual(self.runner.drain_turn, {})

        recovered = self.client.post(
            reverse("runner_recover", args=[run.pk]),
            {},
            content_type="application/json",
        )
        self.assertEqual(recovered.status_code, 200, recovered.content)
        self.assertEqual(recovered.json()["item"]["claim_token"], token)
        self.assertEqual(self.claim(data).json()["item"]["claim_token"], token)
        evidence = self.client.post(
            reverse("runner_artifact", args=[run.pk]),
            {
                "claim_token": token,
                "operation_id": str(uuid4()),
                "kind": "triage_report",
            },
            content_type="application/json",
        )
        self.assertEqual(evidence.status_code, 409)
        self.assertFalse(run.evidence.exists())

    def test_observe_and_pause_hide_issue_assessments(self):
        self.assertEqual(self.candidates()["items"][0]["workflow"], "triage")
        self.profile.paused = True
        self.profile.save()
        self.assertEqual(self.candidates()["items"], [])
        self.profile.paused = False
        self.profile.save()
        self.project.mode = ProjectMode.OBSERVE
        self.project.save()
        self.assertEqual(self.candidates()["items"], [])
        self.assertFalse(Run.objects.exists())

    def test_assessment_version_change_invalidates_a_pending_selection(self):
        old_page = self.candidates()
        QueueItem.objects.filter(pk=self.issue.pk).update(assessment_version=1)
        new_page = self.candidates()
        self.assertEqual(new_page["items"], old_page["items"])
        self.assertEqual(self.claim(self.claim_data(old_page)).status_code, 409)
        self.assertEqual(self.claim(self.claim_data(new_page)).status_code, 200)

    def test_revoked_source_access_rejects_assessment_but_keeps_recovery(self):
        data = self.claim_data(self.candidates())
        claimed = self.claim(data)
        self.assertEqual(claimed.status_code, 200, claimed.content)
        run = Run.objects.select_related("item__project").get(pk=data["run_id"])
        authorize_project_access(run, configuration_for_run(run), "triage")
        self.profile.issue_credential.revoke()
        with self.assertRaises(RunConflict):
            authorize_project_access(run, configuration_for_run(run), "triage")
        response = self.client.post(
            reverse("runner_recover", args=[run.pk]),
            {},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["item"]["claim_token"],
            claimed.json()["item"]["claim_token"],
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class TriageClaimRaceTests(TriageSelectionFixture, TransactionTestCase):
    def test_only_one_triage_claim_can_reserve_the_active_slot(self):
        page = self.candidates()
        barrier = Barrier(2)

        def claim(data):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return self.claim(data, self.runner_client()).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(2) as workers:
            responses = list(
                workers.map(claim, [self.claim_data(page), self.claim_data(page)])
            )
        self.assertCountEqual(responses, [200, 409])
        run = Run.objects.get(state=Run.State.ACTIVE)
        self.issue.refresh_from_db()
        self.assertEqual(run.item_id, self.issue.pk)
        self.assertEqual(self.issue.status, QueueItem.Status.QUEUED)
        self.assertEqual(run.claim_digest, token_digest(str(self.issue.claim_token)))
