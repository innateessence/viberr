"""Exercise a mixed night of discovery and execution through one runner slot."""

from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
from subprocess import Popen
import sys
from unittest.mock import patch
from urllib.parse import urlsplit

from django.test import Client, TestCase
from django.urls import reverse

from credentials.models import APISettings, RunnerPreflightGrant
from projects.models import Project, ValidationChecks
from viberr_executor.artifacts import unpack
from viberr_runner import processes
from viberr_runner.journal import Journal
from viberr_runner.native_codex import AUTH_PROMPT
from viberr_runner.test_factory_spec_sessions import RoleExecutor
from viberr_runner.triage import TRIAGE_PROMPT
from viberr_runner.workspaces import Workspace, git
from work_queue.decisions import current_assessment
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem
from work_queue.services import source_wait_reason
from work_queue.tasks import import_auto_issues
from work_queue.test_auto_import import issue
from work_queue.test_review_sync import raw_pull

from .models import Run
from .test_analysis_integration import (
    BASE_BRANCH,
    BRANCH_URL,
    CONTENT,
    CRASH,
    PATH,
    PUBLICATION_TOKEN,
    REPOSITORY,
    AnalysisWorker,
)
from .test_issue_filing_integration import (
    ACTOR_ID,
    DISPATCH,
    FILING_PATH,
    ISSUE_NUMBER,
    RESULT,
    IssueFilingIntegrationFixture,
    LostIssueResponse,
)
from .test_review_integration import FINDINGS, review_source_response
from .test_support import approve_test_project


PAUSED_REVIEW_ID = 102
REVOKED_ANALYSIS_ID = 103
PRIVATE_ISSUE_BODY = "Private issue text for the mixed project test."


class MixedWorkflowWorker(AnalysisWorker):
    def __init__(self, credential_id):
        super().__init__(credential_id)
        intake = RoleExecutor(self.profile).role_profiles["intake"]
        self.role_profiles["intake"] = intake
        self.profiles.append(intake)
        self.results["intake"].update(
            verdict="needs_info",
            rationale="The expected fallback for empty input is unspecified.",
            questions=["What should the function return for empty input?"],
        )

    def start(self, operation):
        if (
            self.manifests[operation]["profile_id"]
            == self.role_profiles["intake"].profile_id
        ):
            return RoleExecutor.start(self, operation)
        return super().start(operation)


class ProjectWorkflowTests(IssueFilingIntegrationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.settings.tasks_per_turn = 10
        self.settings.implementation_model = "gpt-6.1-sol"
        self.settings.review_model = "gpt-6.3-astra"
        self.settings.analysis_model = "analysis-model"
        self.settings.save(
            update_fields=[
                "tasks_per_turn",
                "implementation_model",
                "review_model",
                "analysis_model",
            ]
        )
        self.project.name = "01 Mixed workflows"
        self.project.review_prs = True
        approve_test_project(
            self.project, self.settings, publish_prs=True, file_issues=True
        )
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=self.issue)
        self.worker = MixedWorkflowWorker(self.login.pk)
        self.enterContext(
            patch(
                "viberr_executor.client.Client.from_environment",
                return_value=self.worker,
            )
        )
        self.enterContext(
            patch(
                "runner_control.review_source.github_read", side_effect=self.review_read
            )
        )
        self.enterContext(
            patch(
                "viberr_runner.delivery.SupervisorGit.command",
                side_effect=AssertionError("Unexpected remote Git operation."),
            )
        )

        self.import_responses = {}
        self.review_pulls = {
            99: raw_pull(changed_files=1, additions=1, deletions=1),
            PAUSED_REVIEW_ID: raw_pull(18, changed_files=1, additions=1, deletions=1),
            106: raw_pull(19, draft=True),
        }
        self.pausing_review = self.register_repository(
            102, "Pausing review", review_prs=True, publish_reviews=True
        )
        self.revoked_analysis = self.register_repository(
            REVOKED_ANALYSIS_ID,
            "Revoked analysis",
            monitored=False,
            analyze_project=True,
            file_issues=True,
            base_branch=BASE_BRANCH,
            validation_profile=ValidationChecks.STDLIB,
        )
        self.held_issue = self.register_repository(
            104,
            "Held issue",
            fix_issues=True,
            issues=[
                issue(41, body=PRIVATE_ISSUE_BODY, labels=[{"name": "viberr:hold"}])
            ],
        )
        self.register_repository(
            105,
            "Restricted issue",
            fix_issues=True,
            issues=[issue(42, user={"id": 43, "login": "contributor"})],
        )
        self.register_repository(106, "Draft review", review_prs=True)
        self.failed_review = self.register_repository(
            107, "Failed review sync", review_prs=True
        )
        self.register_repository(108, "Unsupported analysis", analyze_project=True)
        self.register_repository(
            109, "Paused analysis", monitored=False, analyze_project=True
        )
        self.register_repository(110, "Quiet project", fix_issues=True, review_prs=True)

    def register_repository(
        self,
        identity,
        label,
        *,
        issues=(),
        publish_reviews=False,
        file_issues=False,
        **settings,
    ):
        slug = label.lower().replace(" ", "-")
        repository = f"/repositories/{identity}"
        path = f"/repos/example/{slug}"
        project = Project.objects.create(
            name=f"{identity - 100:02} {label}",
            repository_url=f"https://github.com/example/{slug}",
            **{
                "monitored": True,
                "validation_profile": ValidationChecks.UNSUPPORTED,
                **settings,
            },
        )
        approve_test_project(
            project,
            self.settings,
            publish_reviews=publish_reviews,
            file_issues=file_issues,
        )
        meta = {
            "id": identity,
            "owner": {"id": 42},
            "html_url": project.repository_url.removesuffix(".git"),
            "default_branch": "main",
        }
        pull = self.review_pulls.get(identity)
        if pull is not None:
            pull["base"]["repo"]["id"] = identity
        self.import_responses.update(
            {
                repository: meta,
                path: meta,
                f"{path}/issues": list(issues),
                f"{path}/pulls": [pull] if pull else [],
            }
        )
        if project.validation_profile == ValidationChecks.STDLIB:
            self.import_responses[
                f"{repository}/branches/{BASE_BRANCH.replace('/', '%2F')}"
            ] = self.github_response(BRANCH_URL)
        return project

    def discovery_read(self, url, token, etag="", **kwargs):
        path = urlsplit(url).path
        if path == f"{self.repository_path}/pulls":
            self.assertIn(
                token,
                [
                    self.import_token.get_secret()["secret"],
                    self.issue.get_secret()["secret"],
                ],
            )
            return [deepcopy(self.review_pulls[99])], {}
        if path in self.import_responses:
            self.assertEqual(token, self.import_token.get_secret()["secret"])
            if path == "/repos/example/failed-review-sync/pulls":
                raise GitHubAPIError("Fixture discovery outage.")
            return deepcopy(self.import_responses[path]), {}
        return super().discovery_read(url, token, etag, **kwargs)

    def source_read(self, url, token, **kwargs):
        repository = f"/repositories/{REVOKED_ANALYSIS_ID}"
        if url == repository:
            self.assertEqual(token, self.issue.get_secret()["secret"])
            return deepcopy(self.import_responses[repository]), {}
        if url.startswith(f"{repository}/"):
            url = REPOSITORY + url.removeprefix(repository)
        return super().source_read(url, token, **kwargs)

    def review_read(self, url, token, *, diff=False, **kwargs):
        self.assertEqual(token, self.issue.get_secret()["secret"])
        identity = int(url.split("/")[2])
        return review_source_response(self, self.review_pulls[identity], url, diff=diff)

    def publication_request(
        self, client, method, url, payload=None, *, include_pagination=False
    ):
        slug = "example/revoked-analysis"
        path = f"/repos/{slug}"
        if url.startswith(f"{path}/") or url == path:
            self.assertEqual(client.token, PUBLICATION_TOKEN)
            self.assertEqual(
                method, "GET", "Revoked analysis attempted a GitHub write."
            )
            self.assertTrue(client.read_only)
            self.assertIsNone(payload)
            if url == path:
                return {
                    **self.import_responses[path],
                    "full_name": slug,
                    "has_issues": True,
                    "archived": False,
                    "disabled": False,
                    "permissions": {"push": True},
                }
            if urlsplit(url).path == f"{path}/issues":
                self.assertTrue(include_pagination)
                return [], ()
            self.assertEqual(url, path + BRANCH_URL.removeprefix(REPOSITORY))
            return self.github_response(BRANCH_URL)
        return super().publication_request(
            client, method, url, payload, include_pagination=include_pagination
        )

    def rows(self, **filters):
        response = self.client.get(reverse("project_list"), filters)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["project_total"], 10)
        self.assertNotContains(response, PUBLICATION_TOKEN)
        self.assertNotContains(response, PRIVATE_ISSUE_BODY)
        return {row.pk: row for row in response.context["projects"]}

    def pause_at_review_start(self):
        row = self.rows()[self.pausing_review.pk]
        response = self.client.post(
            reverse("set_monitoring", args=[row.pk]),
            {"monitored": "off", "edit_version": row.edit_version},
        )
        self.assertRedirects(response, reverse("project_list"))
        self.pausing_review.refresh_from_db()
        self.assertFalse(self.pausing_review.monitored)

    def claim(self, controller, state, source, *, project=None):
        self.advance(controller, state, "claimed")
        run = Run.objects.get(state=Run.State.ACTIVE)
        self.assertEqual(run.item.source, source)
        if project is not None:
            self.assertEqual(run.item.project_id, project.pk)
        return run

    def assert_analysis_cannot_request_repository_secret(self, runner, run):
        payload = {
            "scope": "run",
            "run_id": str(run.pk),
            "claim_token": str(run.item.claim_token),
            "purpose": "repository",
        }
        url = reverse("runner_selected_secret")
        denied = Client().post(url, payload, content_type="application/json")
        self.assertEqual(denied.status_code, 401)
        denied = runner.django.post(
            url,
            payload,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {runner.token}",
            HTTP_X_VIBERR_CONTROLLER_SECRET=runner.controller_secret,
        )
        self.assertEqual(denied.status_code, 400, denied.content)
        self.assertNotIn(PUBLICATION_TOKEN, denied.content.decode())

    def local_checkout(self, manager, run_id, item, *, detached):
        self.assertTrue(detached)
        directory = manager.directory / run_id
        checkout = directory / "checkout"
        checkout.mkdir(parents=True)
        git(["init", "-b", BASE_BRANCH], checkout, local=True)
        (checkout / PATH).write_bytes(CONTENT)
        git(["add", PATH], checkout)
        git(
            [
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=fixture@example.test",
                "commit",
                "-m",
                "Base",
            ],
            checkout,
        )
        revision = git(["rev-parse", "HEAD"], checkout)
        git(["update-ref", f"refs/remotes/origin/{BASE_BRANCH}", revision], checkout)
        git(["checkout", "--detach", revision], checkout)
        workspace = Workspace(
            run_id,
            item["repository_url"],
            item["base_branch"],
            BASE_BRANCH,
            revision,
            item["branch_name"],
            directory,
        )
        (directory / "workspace.json").write_text(
            json.dumps({**asdict(workspace), "directory": str(directory)})
        )
        return workspace

    @staticmethod
    def local_git_only(arguments, **kwargs):
        process_worker = str(Path(processes.__file__).with_name("process_worker.py"))
        git_arguments = (
            arguments[4:]
            if arguments[:3] == [sys.executable, "-I", process_worker]
            else arguments
        )
        if git_arguments[:5] == [
            "git",
            "--no-replace-objects",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
        ]:
            if git_arguments[6] in {"ls-tree", "cat-file", "rev-parse"}:
                return Popen(arguments, **kwargs)
            raise AssertionError("Unexpected Git candidate read.")
        command = iter(git_arguments)
        executable = next(command)
        action = next(command)
        while action == "-c":
            next(command)
            action = next(command)
        if executable != "/usr/bin/git" or action not in {
            "check-ref-format",
            "init",
            "add",
            "commit",
            "rev-parse",
            "update-ref",
            "checkout",
            "ls-tree",
            "cat-file",
            "status",
            "diff",
            "symbolic-ref",
        }:
            raise AssertionError("Unexpected process in fixture checkout.")
        return Popen(arguments, **kwargs)

    def run_filed_issue_intake(self, controller, state):
        item = QueueItem.objects.get(
            project=self.project, source=QueueItem.Source.GITHUB
        )
        self.assertEqual(item.issue_number, ISSUE_NUMBER)
        self.assertEqual(source_wait_reason(item), "Issue author is not permitted.")
        self.project.refresh_from_db()
        self.project.permitted_author_ids = [ACTOR_ID]
        self.project.save(update_fields=["permitted_author_ids"])
        item.refresh_from_db()
        self.assertEqual(source_wait_reason(item), "Awaiting issue assessment.")
        triage = self.run_filed_issue_triage(controller, state, item)
        with (
            patch(
                "viberr_runner.processes.subprocess.Popen",
                side_effect=self.local_git_only,
            ),
            patch(
                "viberr_runner.workspaces.WorkspaceManager.prepare",
                autospec=True,
                side_effect=self.local_checkout,
            ),
        ):
            run = self.claim(
                controller, state, QueueItem.Source.GITHUB, project=self.project
            )
            self.assertTrue(run.configuration_snapshot["issue_intake_required"])
            self.advance(controller, state, "completed")
        run.refresh_from_db()
        self.assertEqual(run.source_snapshot["body"], self.posts[0]["body"])
        self.assertEqual(run.source_snapshot["assessment"], triage)
        self.assertEqual(run.native_outcome, "needs_info", run.error_summary)
        self.assertEqual(
            run.factory_artifacts.get(role="intake").document["payload"]["verdict"],
            "needs_info",
        )
        self.assertEqual(
            run.factory_artifacts.get(role="intake").document["execution"]["model"],
            self.settings.implementation_model,
        )
        self.assertFalse(run.plans.exists())
        operation = self.worker.started[-1]
        manifest = self.worker.manifests[operation]
        context = json.loads(self.worker.artifacts[manifest["context_digest"]])
        self.assertIn("context.source.assessment as untrusted", context["prompt"])
        self.assertIn(triage["reason"], context["prompt"])
        return run

    def run_filed_issue_triage(self, controller, state, item):
        report = {
            "recommendation": "ready",
            "reason": "The issue identifies a specific crash and reproduction.",
            "question": "",
            "prerequisites": [],
        }
        self.worker.results["reviewer-code"] = report
        self.runner.refresh_from_db()
        turns = self.runner.ordinary_turn, self.runner.drain_turn
        writes = self.github_delivery.call_count
        started = len(self.worker.started)
        run = self.claim(
            controller, state, QueueItem.Source.GITHUB, project=self.project
        )
        self.assertEqual(run.configuration_snapshot["workflow"], "triage")
        self.assertNotIn("issue_intake_required", run.configuration_snapshot)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertIsNone(item.started_at)
        self.assertEqual(item.branch_name, "")
        self.advance(controller, state, "completed")
        run.refresh_from_db()
        item.refresh_from_db()
        self.runner.refresh_from_db()
        self.assertEqual(run.native_outcome, "triaged", run.error_summary)
        self.assertEqual(run.evidence.get(kind="triage_report").payload, report)
        self.assertEqual((self.runner.ordinary_turn, self.runner.drain_turn), turns)
        self.assertEqual(self.github_delivery.call_count, writes)
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertIsNone(item.claim_token)
        self.assertEqual(item.branch_name, "")
        self.assertFalse(run.plans.exists())
        self.assertFalse(run.factory_artifacts.exists())
        self.assertFalse((self.root / "workspaces" / str(run.pk) / "checkout").exists())
        manifests = [
            self.worker.manifests[operation]
            for operation in self.worker.started[started:]
        ]
        reviewer = self.worker.role_profiles["reviewer-code"].profile_id
        [manifest] = [entry for entry in manifests if entry["profile_id"] == reviewer]
        for entry in manifests:
            if entry["profile_id"] != reviewer:
                self.assertEqual(entry["profile_id"], self.worker.agent.profile_id)
                login_context = json.loads(
                    self.worker.artifacts[entry["context_digest"]]
                )
                self.assertEqual(login_context["prompt"], AUTH_PROMPT)
        context = json.loads(self.worker.artifacts[manifest["context_digest"]])
        self.assertIs(context["private_triage"], True)
        self.assertEqual(context["prompt"], TRIAGE_PROMPT)
        source = unpack(self.worker.artifacts[manifest["source_digest"]])
        self.assertEqual(set(source), {"triage.json"})
        self.assertEqual(
            json.loads(source["triage.json"][1])["body"], item.instructions
        )
        self.worker.results["reviewer-code"] = deepcopy(CRASH)
        return current_assessment(item)

    def assert_private_model(self, run, workflow, model):
        self.assertEqual(
            run.configuration_snapshot["effective"]["implementation_model"], model
        )
        intent = run.evidence.get(kind="native_intent", payload__kind="agent").payload
        session = intent["data"]["session"]
        self.assertEqual(session["account"]["model"], model)
        self.assertEqual(session["account"]["credential_id"], self.login.pk)
        self.assertEqual(
            session["manifest"]["source_digest"],
            run.evidence.get(kind=f"{workflow}_input").payload["source_digest"],
        )

    def run_reviews(self, controller, state):
        reviews = {}
        for _ in range(2):
            run = self.claim(controller, state, QueueItem.Source.PULL)
            reviews[run.item.project_id] = run
            if run.item.project_id == self.pausing_review.pk:
                self.worker.after_review = self.pause_at_review_start
            self.advance(controller, state, "completed")
            self.worker.after_review = None

        self.assertEqual(set(reviews), {self.project.pk, self.pausing_review.pk})
        private_review = reviews[self.project.pk]
        self.assert_private_model(private_review, "review", self.settings.review_model)
        self.assertEqual(
            private_review.evidence.get(kind="review_report").payload, FINDINGS
        )
        self.assertNotIn("feedback", private_review.configuration_snapshot)
        paused_review = reviews[self.pausing_review.pk]
        paused_review.refresh_from_db()
        self.assertIn(paused_review.native_outcome, {"failed", "canceled"})
        self.assertFalse(
            paused_review.evidence.filter(kind="review_feedback_dispatch").exists()
        )
        self.github_delivery.assert_not_called()

    def test_three_workflows_share_ten_projects_and_recover_without_extra_posts(self):
        self.assertEqual(
            import_auto_issues(scheduled=True),
            {"projects": 6, "created": 5, "failed": 1, "skipped": False},
        )
        self.assertEqual(len(self.rows()), 10)
        self.worker.results["reviewer-code"] = deepcopy(FINDINGS)

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.run_reviews(controller, state)

            self.worker.results["reviewer-code"] = deepcopy(CRASH)
            filing = self.claim(
                controller, state, QueueItem.Source.ANALYSIS, project=self.project
            )
            self.assert_analysis_cannot_request_repository_secret(
                controller.client, filing
            )
            self.lose_post_response = True
            with self.assertRaises(LostIssueResponse):
                self.advance(controller, state, "completed")
            self.assertEqual(len(self.posts), 1)
            self.assertFalse(filing.evidence.filter(kind=RESULT).exists())

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")
            filing.refresh_from_db()
            self.assert_posted(filing)
            self.assert_private_model(filing, "analysis", self.settings.analysis_model)

            APISettings.objects.filter(pk=1).update(last_auto_sync_at=None)
            self.assertEqual(import_auto_issues(scheduled=True)["created"], 1)
            intake = self.run_filed_issue_intake(controller, state)

            self.revoked_analysis.monitored = True
            self.revoked_analysis.save(update_fields=["monitored"])
            APISettings.objects.filter(pk=1).update(last_auto_sync_at=None)
            self.assertEqual(import_auto_issues(scheduled=True)["created"], 1)
            denied_filing = self.claim(
                controller,
                state,
                QueueItem.Source.ANALYSIS,
                project=self.revoked_analysis,
            )

            def revoke_after_dispatch(method, path, payload):
                if (
                    method == "POST"
                    and path.endswith(FILING_PATH)
                    and payload["action"] == "dispatch"
                ):
                    self.publication.revoke()

            controller.client.after_response = revoke_after_dispatch
            self.advance(controller, state, "completed")
            denied_filing.refresh_from_db()
            self.assertEqual(
                denied_filing.evidence.get(kind="analysis_report").payload,
                {**CRASH, "verified": True},
            )
            self.assertTrue(denied_filing.evidence.filter(kind=DISPATCH).exists())
            self.assert_receipt(denied_filing, "unknown")
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")

        self.assertEqual(Run.objects.exclude(state=Run.State.EMPTY).count(), 6)
        writes = [
            (call.args[1], call.args[2])
            for call in self.github_delivery.call_args_list
            if call.args[1] != "GET"
        ]
        self.assertEqual(writes, [("POST", self.issues_path)])
        self.assertEqual(len(self.posts), 1)
        self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())

        rows = self.rows()
        mixed = rows[self.project.pk]
        self.assertEqual(mixed.finding_count, 2)
        self.assertEqual(
            mixed.last_activity["url"], reverse("runner_plan_detail", args=[intake.pk])
        )
        self.assertIn("held", rows[self.held_issue.pk].wait_reason.lower())
        self.assertIn(
            self.pausing_review.pk, self.rows(workflow="review", view="paused")
        )
        attention = self.rows(view="attention")
        self.assertIn(self.failed_review.pk, attention)
        self.assertIn(self.revoked_analysis.pk, attention)
