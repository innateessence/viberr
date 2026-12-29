"""Exercise scan filing and ordinary issue intake through the runner APIs."""

from copy import deepcopy
from datetime import timedelta
import json
from subprocess import Popen
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid5

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from credentials.models import APISettings, RunnerPreflightGrant
from projects.models import Project
from viberr_runner.client import AmbiguousRequest
from viberr_runner.journal import Journal
from viberr_runner.native_contract import digest
from viberr_runner.test_factory_spec_sessions import RoleExecutor
from work_queue.models import QueueItem
from work_queue.services import source_wait_reason
from work_queue.test_fixtures import assess_issue

from .findings import analysis_fingerprint, dismiss_finding
from .models import Run
from .test_analysis_integration import (
    BRANCH_URL,
    CRASH,
    PATH,
    PUBLICATION_TOKEN,
    REPOSITORY,
    AnalysisIntegrationFixture,
)
from .test_support import approve_test_project


ACTOR_ID = 28
ISSUE_ID = 712
ISSUE_NUMBER = 23
DISPATCH = "issue_filing_dispatch"
RESULT = "issue_filing_result"
FILING_PATH = "/analysis/filing/"


class LostIssueResponse(BaseException):
    """Interrupt the controller after GitHub stores its issue."""


class IntakeSourceConfirmed(BaseException):
    """Stop the fixture after the controller confirms the source for intake."""


class IssueFilingIntegrationFixture(AnalysisIntegrationFixture):
    def setUp(self):
        super().setUp()
        approve_test_project(self.project, self.settings, file_issues=True)
        self.settings.tasks_per_turn = 3
        self.settings.save(update_fields=["tasks_per_turn"])
        self.publication = self.settings.repository_credential
        self.repository_url = self.project.repository_url.removesuffix(".git")
        self.repository_name = urlsplit(self.repository_url).path.strip("/")
        self.repository_path = f"/repos/{self.repository_name}"
        self.issues_path = f"{self.repository_path}/issues"
        self.issue_url = f"{self.repository_url}/issues/{ISSUE_NUMBER}"
        self.issues = []
        self.posts = []
        self.lose_post_response = False
        self.github_delivery.side_effect = self.publication_request

    def discovery_read(self, url, token, etag="", **kwargs):
        path = urlsplit(url).path
        if path == self.issues_path:
            self.assertEqual(token, self.import_token.get_secret()["secret"])
            self.assertTrue(self.project.fix_issues)
            self.assertEqual(parse_qs(urlsplit(url).query)["state"], ["all"])
            return deepcopy(self.issues), {}
        if token == self.issue.get_secret()["secret"]:
            if path == f"{self.issues_path}/{ISSUE_NUMBER}":
                [issue] = self.issues
                return deepcopy(issue), {}
            if path in {
                f"{self.issues_path}/{ISSUE_NUMBER}/comments",
                f"{self.repository_path}/pulls",
            }:
                return [], {}
            self.assertEqual(path, REPOSITORY)
            return self.github_response(url), {}
        return super().discovery_read(url, token, **kwargs)

    def publication_request(
        self, client, method, url, payload=None, *, include_pagination=False
    ):
        self.assertEqual(client.token, PUBLICATION_TOKEN)
        if method == "GET":
            self.assertTrue(client.read_only)
            self.assertIsNone(payload)
            if url == "/user":
                return {"id": ACTOR_ID, "login": "fixture-author"}
            if url in {REPOSITORY, self.repository_path}:
                return {
                    **self.github_response(url),
                    "full_name": self.repository_name,
                    "has_issues": True,
                    "archived": False,
                    "disabled": False,
                    "permissions": {"push": True},
                }
            path = urlsplit(url).path
            if path == self.issues_path:
                query = parse_qs(urlsplit(url).query)
                self.assertEqual(query["state"], ["all"])
                self.assertEqual(query["page"], ["1"])
                self.assertTrue(include_pagination)
                return deepcopy(self.issues), ()
            canonical_branch = (
                f"{self.repository_path}{BRANCH_URL.removeprefix(REPOSITORY)}"
            )
            self.assertEqual(url, canonical_branch)
            return self.github_response(BRANCH_URL)

        self.assertEqual((method, url), ("POST", self.issues_path))
        self.assertFalse(client.read_only)
        self.assertEqual(set(payload), {"title", "body"})
        self.assertEqual(self.posts, [])
        dispatch = Run.objects.get(
            item__project=self.project, item__source=QueueItem.Source.ANALYSIS
        ).evidence.get(kind=DISPATCH)
        self.assertEqual(dispatch.operation_id, uuid5(dispatch.run_id, DISPATCH))
        self.assertEqual(dispatch.run.state, Run.State.COMPLETED)
        self.assertTrue(
            dispatch.run.evidence.get(kind="analysis_report").payload["verified"]
        )
        self.posts.append(deepcopy(payload))
        created = timezone.now().isoformat()
        issue = {
            **payload,
            "id": ISSUE_ID,
            "number": ISSUE_NUMBER,
            "user": {"id": ACTOR_ID, "login": "fixture-author"},
            "state": "open",
            "repository_url": f"https://api.github.com{self.repository_path}",
            "html_url": self.issue_url,
            "created_at": created,
            "updated_at": created,
            "assignees": [],
            "labels": [],
        }
        self.issues.append(issue)
        if self.lose_post_response:
            raise LostIssueResponse
        return deepcopy(issue)

    def assert_receipt(self, run, outcome, **fields):
        receipt = run.evidence.get(kind=RESULT)
        self.assertEqual(receipt.operation_id, uuid5(run.pk, RESULT))
        self.assertEqual(receipt.payload, {"outcome": outcome, **fields})
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)

    def assert_unreported_filing(self, run):
        self.assertTrue(run.evidence.filter(kind=DISPATCH).exists())
        self.assertFalse(run.evidence.filter(kind=RESULT).exists())
        self.assertEqual(self.requests_to("/retention/ack/"), [])
        self.assertFalse(
            Run.objects.filter(
                pk=run.pk, retention__reporting_acknowledged_at__isnull=False
            ).exists()
        )

    def assert_posted(self, run):
        self.assert_receipt(run, "posted", issue_number=ISSUE_NUMBER)
        [posted] = self.posts
        finding = CRASH["finding"]
        fingerprint = analysis_fingerprint(finding)
        body = posted["body"]
        self.assertIn(PATH, body)
        self.assertIn(finding["probe"]["function"], body)
        self.assertIn(finding["probe"]["error"], body)
        self.assertTrue(body.endswith(f"\n<!-- viberr-issue:99:{fingerprint} -->"))
        dispatch = run.evidence.get(kind=DISPATCH)
        self.assertEqual(dispatch.payload["digest"], digest(posted))
        self.assertEqual(dispatch.payload["fingerprint"], fingerprint)
        self.assertEqual(dispatch.payload["actor_id"], ACTOR_ID)
        self.assertNotIn(PUBLICATION_TOKEN, Journal(self.root).path.read_text())
        self.assertNotIn(PUBLICATION_TOKEN, json.dumps(self.worker.manifests))
        for artifact in self.worker.artifacts.values():
            self.assertNotIn(PUBLICATION_TOKEN.encode(), artifact)
        payloads = list(run.evidence.values_list("payload", flat=True))
        self.assertNotIn(
            PUBLICATION_TOKEN, json.dumps([run.configuration_snapshot, payloads])
        )

    def assert_private_receipt(self, run, outcome, *, dispatched=False):
        self.assert_receipt(run, outcome)
        self.assertEqual(run.evidence.filter(kind=DISPATCH).exists(), dispatched)
        self.assertEqual(self.posts, [])

    def next_sync(self):
        APISettings.objects.filter(pk=1).update(last_auto_sync_at=None)
        return self.discover()


class IssueFilingIntegrationTests(IssueFilingIntegrationFixture, TestCase):
    def test_analysis_only_stops_at_issue_and_rescan_skips_dispatched_finding(self):
        item = self.discover()
        run = self.completed_scan(item)
        self.assert_report(run, CRASH, verified=True)
        self.assert_posted(run)
        [dispatch] = [
            payload
            for payload in self.requests_to(FILING_PATH)
            if payload["action"] == "dispatch"
        ]
        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.assertEqual(
                restarted.client.request(
                    "POST", reverse("runner_issue_filing", args=[run.pk]), dispatch
                ),
                {"status": "done"},
            )
            self.assertEqual(restarted.cycle(state, restarted.probe(state)), "wait")
        self.assertFalse(
            QueueItem.objects.filter(project=self.project).exclude(pk=item.pk).exists()
        )

        # Move the first scan and dispatch outside their daily limits so a repeat
        # would have been permitted without the finding's durable identity.
        before_yesterday = timezone.now() - timedelta(days=2)
        QueueItem.objects.filter(pk=item.pk).update(
            analysis_last_claim_day=before_yesterday.date()
        )
        run.evidence.filter(kind=DISPATCH).update(created_at=before_yesterday)
        self.tip = "c" * 40
        self.worker.results["reviewer-code"]["finding"][
            "impact"
        ] = "The caller stops when the data set is empty."
        self.issues[0].update(
            state="closed", title="Archived report", body="Edited after filing."
        )
        self.assertEqual(self.next_sync().pk, item.pk)
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        rescan = Run.objects.exclude(pk=run.pk).get(
            item=item, state=Run.State.COMPLETED
        )
        self.assertEqual(rescan.source_snapshot["sha"], self.tip)
        self.assertTrue(rescan.evidence.get(kind="analysis_report").payload["verified"])
        self.assert_receipt(rescan, "duplicate")
        self.assertFalse(rescan.evidence.filter(kind=DISPATCH).exists())
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(
            QueueItem.objects.filter(project=self.project).exclude(pk=item.pk).exists()
        )

    def test_lost_issue_response_recovers_from_github_after_restart(self):
        item = self.discover()
        self.lose_post_response = True
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            with self.assertRaises(LostIssueResponse):
                self.advance(controller, state, "completed")
            self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())
        run = Run.objects.get(item=item, state=Run.State.COMPLETED)
        self.assert_unreported_filing(run)

        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")
            self.assertNotIn("run", state)
        self.assert_report(run, CRASH, verified=True)
        self.assert_posted(Run.objects.get(pk=run.pk))
        actions = [payload["action"] for payload in self.requests_to(FILING_PATH)]
        self.assertEqual(
            actions, ["prepare", "dispatch", "confirm", "prepare", "result"]
        )

    def test_retains_run_until_unreported_post_can_be_reconciled_after_restart(self):
        item = self.discover()

        def fail_result_transport(method, path, payload):
            if (
                method == "POST"
                and path.endswith(FILING_PATH)
                and payload["action"] == "result"
            ):
                raise AmbiguousRequest("Fixture did not deliver the result to the app.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.before_request = fail_result_transport
            self.advance(controller, state, "publication_pending")
            run = Run.objects.get(item=item, state=Run.State.COMPLETED)
            local = journal.load()["run"]
            self.assertEqual(local["run"]["id"], str(run.pk))
            self.assertEqual(local["run"]["finish_digest"], run.finish_digest)
            self.assertEqual(local["item"]["claim_token"], str(run.item.claim_token))
            self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())

        self.assert_unreported_filing(run)
        results = [
            payload
            for payload in self.requests_to(FILING_PATH)
            if payload["action"] == "result"
        ]
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]["issue_number"], ISSUE_NUMBER)
        self.assertEqual(len(self.posts), 1)
        before_restart = self.github_delivery.call_count

        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")
            self.assertNotIn("run", state)

        recovery_reads = self.github_delivery.call_args_list[before_restart:]
        self.assertTrue(
            any(
                urlsplit(call.args[2]).path == self.issues_path
                for call in recovery_reads
            )
        )
        self.assertTrue(all(call.args[1] == "GET" for call in recovery_reads))
        self.assert_report(run, CRASH, verified=True)
        self.assert_posted(Run.objects.get(pk=run.pk))

    def test_filed_issue_obeys_ordinary_fix_issue_eligibility_and_intake(self):
        approve_test_project(
            self.project, self.settings, publish_prs=True, file_issues=True
        )
        run = self.completed_scan(self.discover())
        self.assert_posted(run)
        self.assertFalse(
            QueueItem.objects.filter(source=QueueItem.Source.GITHUB).exists()
        )

        # Keep scheduled issue discovery running across UTC midnight without a second scan.
        Project.objects.filter(pk=self.project.pk).update(
            sync_analysis_not_before=timezone.now() + timedelta(days=1)
        )
        self.next_sync()
        issue = QueueItem.objects.get(
            project=self.project, source=QueueItem.Source.GITHUB
        )
        [posted] = self.posts
        self.assertEqual(
            (issue.github_issue_id, issue.issue_number), (ISSUE_ID, ISSUE_NUMBER)
        )
        self.assertEqual(
            (issue.title, issue.instructions), (posted["title"], posted["body"])
        )
        self.assertEqual(issue.author_id, ACTOR_ID)
        self.assertEqual(source_wait_reason(issue), "Issue author is not permitted.")

        intake = RoleExecutor(self.worker.profile).role_profiles["intake"]
        self.worker.role_profiles["intake"] = intake
        self.worker.profiles.append(intake)
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=self.issue)

        def check_preflight_branch(arguments, **kwargs):
            self.assertEqual(arguments[0], "/usr/bin/git")
            self.assertEqual(arguments[-3:], ["check-ref-format", "--branch", "main"])
            self.assertIsNone(kwargs["cwd"])
            return Popen(arguments, **kwargs)

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")
            self.assertFalse(Run.objects.filter(item=issue).exists())

            self.project.permitted_author_ids = [ACTOR_ID]
            self.project.save(update_fields=["permitted_author_ids"])
            issue.refresh_from_db()
            self.assertEqual(source_wait_reason(issue), "Awaiting issue assessment.")
            assess_issue(issue)
            with patch(
                "viberr_runner.processes.subprocess.Popen",
                side_effect=check_preflight_branch,
            ):
                self.advance(controller, state, "claimed")
            coding = Run.objects.get(item=issue, state=Run.State.ACTIVE)
            self.assertIs(coding.configuration_snapshot["issue_intake_required"], True)
            self.assertNotIn("filing", coding.configuration_snapshot)

            def stop_after_source(method, path, payload):
                if method == "POST" and path == reverse(
                    "runner_refresh_source", args=[coding.pk]
                ):
                    self.assertEqual(payload["mode"], "initial")
                    raise IntakeSourceConfirmed

            controller.client.after_response = stop_after_source
            with self.assertRaises(IntakeSourceConfirmed):
                self.advance(controller, state, "completed")

        coding.refresh_from_db()
        self.assertEqual(coding.source_snapshot["body"], posted["body"])
        self.assertEqual(coding.source_snapshot["comments"], [])
        self.assertFalse(coding.plans.exists())
        self.assertFalse(
            (self.root / "workspaces" / str(coding.pk) / "checkout").exists()
        )
        self.assertEqual(len(self.posts), 1)

    def test_unverified_scan_never_receives_a_publication_grant(self):
        self.worker.validation_failures = 1
        run = self.completed_scan(self.discover())
        self.assert_report(run, CRASH, verified=False)
        self.assert_private_receipt(run, "unverified")
        self.github_delivery.assert_not_called()

    def test_sensitive_scan_never_receives_a_publication_grant(self):
        report = self.worker.results["reviewer-code"]
        report["finding"].update(sensitive=True, probe=None)
        run = self.completed_scan(self.discover())
        self.assert_report(run, report, verified=False)
        self.assert_private_receipt(run, "sensitive")
        self.github_delivery.assert_not_called()

    def test_opt_in_after_claim_does_not_publish_the_existing_scan(self):
        self.project.file_issues = False
        self.project.save(update_fields=["file_issues"])
        item = self.discover()
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            self.project.file_issues = True
            self.project.save(update_fields=["file_issues"])
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assert_report(run, CRASH, verified=True)
        self.assertNotIn("filing", run.configuration_snapshot)
        self.assertEqual(self.requests_to(FILING_PATH), [])
        self.github_delivery.assert_not_called()

    def test_dismissing_the_completed_finding_prevents_filing(self):
        item = self.discover()

        def dismiss_after_finish(method, path, payload):
            if method == "POST" and path.endswith("/finish/"):
                run = Run.objects.get(item=item, state=Run.State.COMPLETED)
                self.assertTrue(
                    dismiss_finding(run.pk, analysis_fingerprint(CRASH["finding"]))
                )

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = dismiss_after_finish
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assert_report(run, CRASH, verified=True)
        self.assert_private_receipt(run, "dismissed")
        self.github_delivery.assert_not_called()

    def test_pause_after_private_finish_prevents_filing(self):
        item = self.discover()

        def pause_after_finish(method, path, payload):
            if method == "POST" and path.endswith("/finish/"):
                self.settings.paused = True
                self.settings.save(update_fields=["paused"])

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = pause_after_finish
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assert_report(run, CRASH, verified=True)
        self.assert_private_receipt(run, "paused")
        self.github_delivery.assert_not_called()

    def test_revocation_after_dispatch_prevents_github_post(self):
        item = self.discover()

        def revoke_after_dispatch(method, path, payload):
            if (
                method == "POST"
                and path.endswith(FILING_PATH)
                and payload["action"] == "dispatch"
            ):
                self.publication.revoke()

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = revoke_after_dispatch
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assert_report(run, CRASH, verified=True)
        self.assert_private_receipt(run, "unknown", dispatched=True)
