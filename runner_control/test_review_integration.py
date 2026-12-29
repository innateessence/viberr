import base64
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from uuid import uuid5

from django.test import Client as DjangoClient, TestCase
from django.urls import reverse
from django.utils import timezone

from credentials.models import APISettings
from projects.models import ValidationChecks
from viberr_executor.artifacts import digest, unpack
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner.backend_registry import BackendRegistry
from viberr_runner.client import (
    APIError,
    AmbiguousRequest,
    AuthenticationError,
    Client,
    ConflictError,
    NotFoundError,
    UnavailableError,
)
from viberr_runner.controller import Controller
from viberr_runner.delivery import DeliveryError
from viberr_runner.journal import Journal
from viberr_runner.maintenance import Maintenance
from viberr_runner.native_contract import digest as evidence_digest
from viberr_runner.recovery import ReconciliationRequired
from viberr_runner.review_contract import REVIEW_PROMPT
from viberr_runner.subscription_usage import SubscriptionUsage
from viberr_runner.test_factory_spec_sessions import RoleExecutor
from viberr_runner.test_review_contract import review_finding
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem
from work_queue.services import enqueue_item
from work_queue.tasks import import_auto_issues
from work_queue.test_review_sync import raw_pull

from .configuration import configuration_document
from .findings import active_findings, dismiss_finding
from .models import Run
from .test_review_claims import ReviewClaimFixture
from .test_support import approve_test_project


PATH = "scripts/check.sh"
CONTENT = b"printf '%s\\n' incompatible\n"
PREVIOUS_CONTENT = b"printf '%s\\n' compatible\n"
MERGE_BASE_SHA = "e" * 40
PATCH = "@@ -1 +1 @@\n-printf '%s\\n' compatible\n+printf '%s\\n' incompatible"
PUBLICATION_TOKEN = "fixture-review-publication-token"
PUBLICATION_ACTOR = 28
POSTED_REVIEW_ID = 723
FINDINGS = {
    "findings": [
        review_finding(
            path=PATH,
            impact="Consumers would no longer receive the compatible status.",
            evidence="The check prints a different status on the success path.",
            check="compatibility",
        )
    ]
}
MULTIPLE_FINDINGS = {
    "findings": [
        *FINDINGS["findings"],
        review_finding(
            path=PATH,
            impact="Callers would treat a failed check as successful.",
            evidence="The replacement status leaves the failure exit path unused.",
            check="error_path",
        ),
    ]
}


class LostReviewResponse(BaseException):
    """Interrupt the controller after an acknowledged server-side write."""


def github_blob(content):
    git_object = f"blob {len(content)}\0".encode() + content
    return {
        "sha": hashlib.sha1(git_object, usedforsecurity=False).hexdigest(),
        "size": len(content),
        "encoding": "base64",
        "content": base64.b64encode(content).decode(),
    }


def review_source_response(case, pull, url, *, diff=False, paths=(PATH,)):
    repository = f"/repositories/{pull['base']['repo']['id']}"
    blob = github_blob(CONTENT)
    base_sha, head_sha = (pull[side]["sha"] for side in ("base", "head"))
    if url == f"{repository}/pulls/{pull['number']}":
        return deepcopy(pull), {}
    if url == f"{repository}/compare/{base_sha}...{head_sha}?per_page=1":
        if diff:
            return (
                "".join(
                    f"diff --git a/{path} b/{path}\nindex 1234567..89abcde 100644\n"
                    f"--- a/{path}\n+++ b/{path}\n{PATCH}\n"
                    for path in paths
                ),
                {},
            )
        return {
            "base_commit": {"sha": base_sha},
            "merge_base_commit": {"sha": MERGE_BASE_SHA},
            "total_commits": 1,
            "files": [
                {
                    "filename": path,
                    "status": "modified",
                    "sha": blob["sha"],
                    "additions": 1,
                    "deletions": 1,
                    "changes": 2,
                    "patch": PATCH,
                }
                for path in paths
            ],
        }, {}
    if url == f"{repository}/git/blobs/{blob['sha']}":
        return blob, {}
    case.assertIn(
        url, [f"{repository}/contents/{path}?ref={MERGE_BASE_SHA}" for path in paths]
    )
    path = url.split("/contents/", 1)[1].split("?ref=", 1)[0]
    return {"type": "file", "path": path, **github_blob(PREVIOUS_CONTENT)}, {}


class ReviewRunnerClient(Client):
    """Replace HTTP transport while keeping real machine views and authentication."""

    def __init__(self, token, requests):
        super().__init__("http://queue.invalid", token)
        self.django = DjangoClient()
        self.requests = requests
        self.before_request = None
        self.after_response = None
        self.edit_response = None
        self.feedback_preparations = []

    def request(
        self, method, path, payload=None, *, timeout=None, checkpoint=None, query=None
    ):
        if checkpoint is not None and checkpoint() is not True:
            raise UnavailableError("Fixture request interrupted before transport.")
        self.requests.append((method, path, deepcopy(payload), deepcopy(query)))
        if self.before_request is not None:
            self.before_request(method, path, payload)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}
        if self.controller_secret:
            headers["HTTP_X_VIBERR_CONTROLLER_SECRET"] = self.controller_secret
        response = self.django.generic(
            method,
            f"{path}?{urlencode(query)}" if query else path,
            data=json.dumps(payload) if payload is not None else "",
            content_type="application/json",
            **headers,
        )
        if response.status_code != 200:
            error = {
                401: AuthenticationError,
                403: AuthenticationError,
                404: NotFoundError,
                409: ConflictError,
                503: AmbiguousRequest,
            }.get(response.status_code, APIError)
            raise error(
                f"Fixture runner API {path} returned HTTP {response.status_code}."
            )
        data = response.json()
        if path.endswith("/feedback/") and payload["action"] == "prepare":
            self.feedback_preparations.append(data["status"])
        if self.after_response is not None:
            self.after_response(method, path, payload)
        if self.edit_response is not None:
            self.edit_response(method, path, payload, data)
        return data


class ReviewWorker(RoleExecutor):
    def __init__(self, credential_id):
        self.profile = ValidationProfile(
            "sha256:" + "a" * 64, "sha256:" + "b" * 64, digest(b"")
        )
        super().__init__(self.profile)
        self.credential_id = credential_id
        self.subscription = hashlib.sha256(
            f"fixture:{credential_id}".encode()
        ).hexdigest()
        self.no_change = True
        self.usage_supported = True
        self.results["reviewer-code"] = deepcopy(FINDINGS)
        self.after_review = None

    def request(self, path, payload=None):
        if path == "/v4/usage/read":
            if payload != {
                "provider": "codex",
                "credential_id": self.credential_id,
                "account": self.subscription,
            }:
                raise AssertionError("Usage requested a different subscription.")
            if not self.usage_supported:
                return {"supported": False}
            now = timezone.now()
            return {
                "supported": True,
                "windows": [
                    {
                        "window_id": window,
                        "remaining_percent": 80,
                        "observed_at": now.isoformat(),
                        "reset_at": (now + duration).isoformat(),
                    }
                    for window, duration in (
                        ("weekly", timedelta(days=2)),
                        ("five_hour", timedelta(hours=2)),
                    )
                ],
            }
        if path != f"/v3/logins/codex/{self.credential_id}":
            raise AssertionError("Worker requested an unrelated login or endpoint.")
        if payload is not None and payload != {"account": self.subscription}:
            raise AssertionError("Worker requested a different subscription.")
        return super().request(path)

    def usage_registry(self, client):
        return BackendRegistry(
            factories={"codex": lambda: SubscriptionUsage(self, queue_client=client)}
        )

    def supply_secret(self, operation, secret):
        if json.loads(secret) != {
            "provider": "codex",
            "credential_id": self.credential_id,
            "login_digest": "d" * 64,
        }:
            raise AssertionError("Worker received material outside its selected login.")

    def start(self, operation):
        profile = self.manifests[operation]["profile_id"]
        reviewer = profile == self.role_profiles["reviewer-code"].profile_id
        if not reviewer and profile != self.agent.profile_id:
            raise AssertionError("Private review used a coding or validation profile.")
        first_start = operation not in self.started
        result = super().start(operation)
        if reviewer and first_start and self.after_review is not None:
            self.after_review()
        return result


class ReviewIntegrationTests(ReviewClaimFixture, TestCase):
    make_review_item = False

    def setUp(self):
        super().setUp()
        self.runner.controller_digest = ""
        self.runner.save(update_fields=["controller_digest"])
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": self.import_token}
        )
        self.project.credential = None
        self.project.validation_profile = ValidationChecks.UNSUPPORTED
        self.project.save(update_fields=["credential", "validation_profile"])
        self.worker = ReviewWorker(self.login.pk)
        self.requests = []
        self.review_reads = []
        self.review_unavailable = False
        self.review_paths = (PATH,)
        self.pull = raw_pull(changed_files=1, additions=1, deletions=1)
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary) / "runner"
        self.enterContext(
            patch("work_queue.github.github_read", side_effect=self.discovery_read)
        )
        self.enterContext(
            patch(
                "runner_control.review_source.github_read", side_effect=self.review_read
            )
        )
        self.enterContext(
            patch(
                "viberr_executor.client.Client.from_environment",
                return_value=self.worker,
            )
        )
        self.enterContext(
            patch(
                "viberr_runner.native_validation.load_validation_profile",
                return_value=self.worker.profile,
            )
        )
        self.github_feedback = self.enterContext(
            patch(
                "viberr_runner.delivery.GitHubDeliveryClient.request",
                autospec=True,
                side_effect=AssertionError(
                    "Private review attempted a runner GitHub request."
                ),
            )
        )
        self.enterContext(
            patch(
                "viberr_runner.processes.subprocess.Popen",
                side_effect=AssertionError("Private review started a local process."),
            )
        )

    def discovery_read(self, url, token, etag=""):
        self.assertEqual(token, self.import_token.get_secret()["secret"])
        repository_url = self.project.repository_url.removesuffix(".git")
        slug = urlsplit(repository_url).path
        path = urlsplit(url).path
        if path in ("/repositories/99", f"/repos{slug}"):
            return {
                "id": 99,
                "owner": {"id": 42},
                "html_url": repository_url,
                "default_branch": "main",
            }, {}
        self.assertEqual(path, f"/repos{slug}/pulls")
        return [deepcopy(self.pull)], {}

    def review_read(self, url, token, **limits):
        self.assertEqual(token, self.issue.get_secret()["secret"])
        self.assertTrue(url.startswith("/repositories/99/"), url)
        self.review_reads.append(url)
        if self.review_unavailable:
            raise GitHubAPIError("Fixture GitHub outage.")
        return review_source_response(
            self, self.pull, url, diff=limits.get("diff"), paths=self.review_paths
        )

    def discover(self):
        result = import_auto_issues()
        self.assertEqual(result["projects"], 1)
        return QueueItem.objects.get(
            project=self.project,
            source=QueueItem.Source.PULL,
            pull_number=self.pull["number"],
        )

    def controller(self, journal):
        state = journal.load()
        client = ReviewRunnerClient(self.runner_token, self.requests)
        client.controller_secret = state.get("controller_secret")
        maintenance = Maintenance(client, journal, journal.directory / "workspaces")
        controller = Controller(
            client,
            journal,
            backends=self.worker.usage_registry(client),
            completed=maintenance.acknowledge,
        )
        return controller, state

    def advance(self, controller, state, target):
        for _ in range(24):
            result = controller.cycle(state, controller.probe(state))
            if result == target:
                return
        self.fail(
            f"Controller did not reach {target}: {state.get('native_readiness_error', '')}"
        )

    def verify_no_coding(self, run):
        self.assertFalse(run.contexts.exists())
        self.assertFalse(run.plans.exists())
        self.assertFalse(run.factory_artifacts.exists())
        self.assertEqual(run.result_url, "")
        self.assertNotIn(
            "repository_credential_id", run.configuration_snapshot["effective"]
        )
        self.assertFalse(
            run.evidence.filter(
                kind__in=["verified_delivery", "native_delivery", "native_workspace"]
            ).exists()
        )
        grants = [
            payload
            for _, path, payload, _ in self.requests
            if path.endswith("/secrets/")
        ]
        self.assertTrue(grants)
        self.assertTrue(
            all(
                request.get("backend") == "codex"
                for request in grants
                if request["scope"] == "preflight"
            )
        )
        self.assertTrue(
            all(
                request.get("purpose") == "implementation"
                for request in grants
                if request["scope"] != "preflight"
            )
        )
        self.assertFalse((self.root / "workspaces" / str(run.pk) / "checkout").exists())

    def enable_feedback(
        self, item, *, before_dispatch=None, before_confirm=None, after_post=None
    ):
        credential = self.review_credential(
            "Review publication", "github", "token", PUBLICATION_TOKEN
        )
        self.settings.repository_credential = credential
        self.settings.save(update_fields=["repository_credential"])
        approve_test_project(self.project, self.settings, publish_reviews=True)

        repository_url = self.project.repository_url.removesuffix(".git")
        repository = urlsplit(repository_url).path.strip("/")
        repository_path = f"/repos/{repository}"
        pull_path = f"{repository_path}/pulls/{self.pull['number']}"
        pull_url = f"{repository_url}/pull/{self.pull['number']}"
        reviews_path = f"{pull_path}/reviews"
        head_sha = self.pull["head"]["sha"]
        repository_data = {
            **self.pull["base"]["repo"],
            "full_name": repository,
            "html_url": repository_url,
        }
        remote_reviews = []
        pull_reads = 0

        def request(client, method, path, payload=None):
            nonlocal pull_reads
            self.assertEqual(client.token, PUBLICATION_TOKEN)
            if method == "GET":
                self.assertIsNone(payload)
                if path == "/user":
                    return {"id": PUBLICATION_ACTOR}
                if path == repository_path:
                    return {
                        **repository_data,
                        "archived": False,
                        "disabled": False,
                        "permissions": {"push": True},
                    }
                if path == pull_path:
                    pull_reads += 1
                    if pull_reads == 1 and before_dispatch is not None:
                        before_dispatch()
                    if pull_reads == 2 and before_confirm is not None:
                        before_confirm()
                    remote_pull = deepcopy(self.pull)
                    remote_pull.update(locked=False, html_url=pull_url)
                    remote_pull["base"]["repo"].update(repository_data)
                    remote_pull["head"]["repo"].update(
                        full_name="contributor/project",
                        html_url="https://github.com/contributor/project",
                    )
                    return remote_pull
                if path == f"{reviews_path}?per_page=100":
                    return deepcopy(remote_reviews)

            self.assertEqual((method, path), ("POST", reviews_path))
            self.assertEqual(set(payload), {"body", "commit_id", "event"})
            self.assertEqual(payload["event"], "COMMENT")
            self.assertEqual(payload["commit_id"], head_sha)
            run = Run.objects.get(item=item, state=Run.State.COMPLETED)
            self.assertTrue(
                run.evidence.filter(kind="review_feedback_dispatch").exists()
            )
            self.assertFalse(remote_reviews, "The controller attempted a second POST.")
            review = {
                "id": POSTED_REVIEW_ID,
                "user": {"id": PUBLICATION_ACTOR},
                "state": "COMMENTED",
                "commit_id": head_sha,
                "body": payload["body"],
                "html_url": f"{pull_url}#pullrequestreview-{POSTED_REVIEW_ID}",
            }
            remote_reviews.append(review)
            if after_post is not None:
                after_post()
            return deepcopy(review)

        self.github_feedback.side_effect = request
        return remote_reviews

    def feedback_actions(self):
        return [
            payload["action"]
            for method, path, payload, _ in self.requests
            if method == "POST" and path.endswith("/feedback/")
        ]

    def nine_file_review(self):
        self.review_paths = tuple(f"scripts/check-{i}.sh" for i in reversed(range(9)))
        self.pull.update(changed_files=9, additions=9, deletions=9)
        self.worker.results["reviewer-code"] = {"findings": []}
        return self.discover()

    def operation_requests(self, entry):
        lookup = reverse("runner_operation", args=[entry.run_id, entry.operation_id])
        return [
            method
            for method, path, payload, _ in self.requests
            if path == lookup
            or (
                path.endswith("/artifacts/")
                and payload["operation_id"] == str(entry.operation_id)
            )
        ]

    def test_nine_file_review_recovers_empty_batch_and_posts_one_last_file_finding(
        self,
    ):
        item = self.nine_file_review()
        last_path = max(self.review_paths)
        report = {"findings": [{**FINDINGS["findings"][0], "path": last_path}]}
        posted = self.enable_feedback(item)

        def next_report():
            self.worker.results["reviewer-code"] = report

        def lose_first_result(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/artifacts/")
                and payload["kind"] == "native_agent"
            ):
                raise LostReviewResponse

        self.worker.after_review = next_report
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = lose_first_result
            with self.assertRaises(LostReviewResponse):
                self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assertEqual(run.state, Run.State.ACTIVE)
        self.assertEqual(
            run.evidence.get(kind="native_agent").payload["report_digest"],
            evidence_digest({"findings": []}),
        )
        self.assertFalse(run.evidence.filter(kind="review_report").exists())

        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")
            self.assertNotIn("run", state)

        run.refresh_from_db()
        self.assertEqual(run.native_outcome, "reviewed")
        self.assertEqual(run.evidence.get(kind="review_report").payload, report)
        source = run.evidence.get(kind="review_input").payload
        self.assertEqual(set(source["lines"]), set(self.review_paths))
        self.assertNotIn(CONTENT.decode().strip(), str(source))
        self.assertEqual(len(self.worker.started), 3)
        manifests = [
            self.worker.manifests[operation] for operation in self.worker.started[1:]
        ]
        batch_digests = [manifest["source_digest"] for manifest in manifests]
        self.assertNotIn(source["source_digest"], batch_digests)
        self.assertEqual(
            source["batches"],
            [
                {"number": number, "digest": value}
                for number, value in enumerate(batch_digests, 1)
            ],
        )
        self.assertEqual(
            [
                entry.payload["context_digest"]
                for entry in run.evidence.filter(kind="native_intent")
            ],
            batch_digests,
        )
        reviewed_paths = [
            [
                file["path"]
                for file in json.loads(
                    unpack(self.worker.artifacts[value])["review.json"][1]
                )["files"]
            ]
            for value in batch_digests
        ]
        self.assertEqual(reviewed_paths, [sorted(self.review_paths)[:8], [last_path]])
        termination = run.evidence.get(kind="native_termination").payload
        self.assertCountEqual(
            [receipt["operation_id"] for receipt in termination["operations"]],
            self.worker.started[1:],
        )
        self.assertGreaterEqual(
            sum(
                request["mode"] == "check"
                for _, path, request, _ in self.requests
                if path.endswith("/review/source/")
            ),
            2,
        )
        [publication] = posted
        self.assertIn(f"{last_path}:1", publication["body"])
        self.assertNotIn(report["findings"][0]["impact"], publication["body"])
        self.assertEqual(
            run.evidence.get(kind="review_feedback_result").payload,
            {"outcome": "posted", "review_id": POSTED_REVIEW_ID},
        )
        [group] = active_findings(project_id=self.project.pk)
        self.assertEqual(
            [finding["path"] for finding in group["findings"]], [last_path]
        )
        self.assertContains(
            self.client.get(reverse("runner_plan_detail", args=[run.pk])), last_path
        )

    def test_review_recovers_first_batch_after_repeated_acknowledgement_mismatches(
        self,
    ):
        item = self.nine_file_review()
        last_path = max(self.review_paths)
        report = {"findings": [{**FINDINGS["findings"][0], "path": last_path}]}
        posted = self.enable_feedback(item)

        def next_report():
            self.worker.results["reviewer-code"] = report

        def partial_result(method, path, payload, response):
            if path.endswith("/artifacts/") and payload["kind"] == "native_agent":
                del response["evidence"]["data"]

        self.worker.after_review = next_report
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.edit_response = partial_result
            with self.assertRaises(ReconciliationRequired):
                self.advance(controller, state, "completed")

        run = Run.objects.get(item=item, state=Run.State.ACTIVE)
        first_result = run.evidence.get(kind="native_agent")
        stale_intent = run.evidence.get(kind="native_intent")
        lookup = reverse("runner_operation", args=[run.pk, first_result.operation_id])

        def mismatched_lookup(method, path, payload, response):
            if path == lookup:
                response["response"]["evidence"].update(mismatch)

        for mismatch in (
            {"operation_id": str(stale_intent.operation_id)},
            {"data": {**first_result.payload, "schema_version": True}},
        ):
            with self.subTest(mismatch=mismatch), Journal(self.root) as journal:
                controller, state = self.controller(journal)
                controller.client.edit_response = mismatched_lookup
                with self.assertRaises(ReconciliationRequired):
                    self.advance(controller, state, "completed")
                self.assertFalse(
                    state["native"]["metadata"]["review-agent"]["acknowledged"]
                )
                self.assertEqual(state["native"]["review"]["batch_index"], 0)
                self.assertEqual(len(self.worker.started), 2)
                self.assertFalse(run.evidence.filter(kind="review_report").exists())
                self.assertEqual(posted, [])

        def missing_lookup(method, path, payload):
            if path == lookup:
                raise NotFoundError("Fixture could not find the original result.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.before_request = missing_lookup
            with self.assertRaises(ReconciliationRequired):
                self.advance(controller, state, "completed")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        run.refresh_from_db()
        self.assertEqual(run.native_outcome, "reviewed")
        self.assertEqual(run.evidence.get(kind="review_report").payload, report)
        self.assertEqual(self.operation_requests(first_result), ["POST"] + ["GET"] * 4)
        self.assertEqual(run.evidence.filter(kind="native_agent").count(), 2)
        self.assertEqual(len(self.worker.started), 3)
        [publication] = posted
        self.assertIn(f"{last_path}:1", publication["body"])

    def test_cancellation_recovers_later_intent_with_a_partial_acknowledgement(self):
        item = self.nine_file_review()
        posted = self.enable_feedback(item)

        def partial_intent(method, path, payload, response):
            if path.endswith("/artifacts/") and payload["kind"] == "native_intent":
                response["evidence"]["data"] = {}

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "continue")
            controller.client.edit_response = partial_intent
            with self.assertRaises(ReconciliationRequired):
                self.advance(controller, state, "completed")
            run = Run.objects.get(item=item, state=Run.State.ACTIVE)
            controller.client.request(
                "POST",
                reverse("runner_cancellation", args=[run.pk]),
                {
                    "claim_token": state["run"]["item"]["claim_token"],
                    "reason": "Stop review.",
                },
            )

        later_intent = run.evidence.get(
            operation_id=state["native"]["metadata"]["review-intent-2"]["operation_id"]
        )
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        run.refresh_from_db()
        self.assertEqual(run.native_outcome, "canceled")
        self.assertIsNotNone(run.cancellation_confirmed_at)
        self.assertEqual(self.operation_requests(later_intent), ["POST", "GET"])
        termination = run.evidence.get(kind="native_termination").payload
        self.assertIn(str(later_intent.operation_id), termination["intent_ids"])
        operation = later_intent.payload["data"]["session"]["manifest"]["operation_id"]
        self.assertNotIn(operation, self.worker.started)
        self.assertEqual(len(self.worker.started), 2)
        self.assertFalse(run.evidence.filter(kind="review_report").exists())
        self.assertEqual(posted, [])

    def test_lost_result_stays_read_only_after_incomplete_operation_lookup(self):
        item = self.nine_file_review()

        def lose_result(method, path, payload):
            if path.endswith("/artifacts/") and payload["kind"] == "native_agent":
                raise AmbiguousRequest("Fixture lost the committed result response.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = lose_result
            with self.assertRaises(AmbiguousRequest):
                self.advance(controller, state, "completed")

        run = Run.objects.get(item=item, state=Run.State.ACTIVE)
        result = run.evidence.get(kind="native_agent")
        lookup = reverse("runner_operation", args=[run.pk, result.operation_id])

        def incomplete_lookup(method, path, payload, response):
            if path == lookup:
                response.clear()

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.edit_response = incomplete_lookup
            with self.assertRaises(ReconciliationRequired):
                self.advance(controller, state, "completed")

        def missing_lookup(method, path, payload):
            if path == lookup:
                raise NotFoundError("Fixture could not find the original result.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.before_request = missing_lookup
            with self.assertRaises(ReconciliationRequired):
                self.advance(controller, state, "completed")
        self.assertEqual(len(self.worker.started), 2)
        self.assertFalse(run.evidence.filter(kind="review_report").exists())

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        self.assertEqual(self.operation_requests(result), ["POST", "GET", "GET", "GET"])
        self.assertEqual(
            run.evidence.get(kind="review_report").payload, {"findings": []}
        )
        self.assertEqual(run.evidence.filter(kind="native_agent").count(), 2)
        self.assertEqual(len(self.worker.started), 3)

    def test_nine_file_review_invalidates_first_batch_when_head_changes_before_second(
        self,
    ):
        item = self.nine_file_review()
        posted = self.enable_feedback(item)

        def replace_head_after_first_result(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/artifacts/")
                and payload["kind"] == "native_agent"
            ):
                self.pull["head"]["sha"] = "d" * 40

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = replace_head_after_first_result
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assert_failed_private_review(run, expected_starts=2)
        self.assertEqual(run.evidence.filter(kind="native_agent").count(), 1)
        self.assertEqual(posted, [])
        self.assertIn("differs from the claimed revision", run.error_summary)

    def test_nine_file_feedback_requires_both_protected_result_hashes(self):
        item = self.nine_file_review()
        report = {
            "findings": [{**FINDINGS["findings"][0], "path": max(self.review_paths)}]
        }
        posted = self.enable_feedback(item)

        def next_report():
            self.worker.results["reviewer-code"] = report

        def corrupt_first_result(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/feedback/")
                and payload["action"] == "prepare"
            ):
                run = Run.objects.get(item=item, state=Run.State.COMPLETED)
                first = run.evidence.filter(kind="native_agent").first()
                first.payload["report_digest"] = evidence_digest(report)
                first.save(update_fields=["payload"])

        self.worker.after_review = next_report
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.before_request = corrupt_first_result
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assertEqual(run.native_outcome, "reviewed")
        self.assertEqual(run.evidence.get(kind="review_report").payload, report)
        self.assertEqual(posted, [])
        self.assertFalse(run.evidence.filter(kind="review_feedback_dispatch").exists())
        self.assertEqual(
            run.evidence.get(kind="review_feedback_result").payload,
            {"outcome": "unavailable"},
        )

    def test_fork_review_recovers_committed_finish_and_shows_private_history(self):
        manual = enqueue_item(
            project=self.project,
            title="Old coding task",
            priority=QueueItem.Priority.HIGH,
        )
        old_item = self.discover()
        self.pull["head"]["sha"] = "c" * 40
        item = self.discover()
        self.assertEqual(item.pk, old_item.pk)
        finish_requests = []

        def lose_finish(method, path, payload):
            if method == "POST" and path.endswith("/finish/"):
                finish_requests.append((path, deepcopy(payload)))
                raise AmbiguousRequest("Fixture lost the committed finish response.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            controller.client.after_response = lose_finish
            with self.assertRaises(AmbiguousRequest):
                self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assertEqual(run.result_status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(run.native_outcome, "reviewed")
        self.assertIsNone(run.active_slot)
        self.assertEqual(run.source_snapshot["head_sha"], "c" * 40)
        self.assertEqual(run.source_snapshot["head_repository_id"], 101)
        self.assertEqual(run.configuration_snapshot["review"], run.source_snapshot)
        self.assertEqual(run.evidence.get(kind="review_report").payload, FINDINGS)
        self.assertEqual(run.evidence.filter(kind="native_intent").count(), 1)
        result = run.evidence.get(kind="native_agent").payload
        self.assertEqual(result["report_digest"], evidence_digest(FINDINGS))
        self.assertEqual(run.evidence.filter(kind="native_termination").count(), 1)
        self.assertEqual(len(finish_requests), 1)

        claim_requests = [
            payload
            for _, path, payload, _ in self.requests
            if path.endswith("/runs/claim/")
        ]
        self.assertEqual(len(claim_requests), 1)
        self.assertEqual(claim_requests[0]["item_id"], item.pk)
        self.assertEqual(claim_requests[0]["profile_id"], self.settings.pk)
        candidate_queries = [
            query
            for _, path, _, query in self.requests
            if path.endswith("/candidates/")
        ]
        self.assertTrue(candidate_queries)
        manual_only = "true" if claim_requests[0].get("manual_only") else "false"
        self.assertTrue(
            all(
                query and query.get("manual_only") == manual_only
                for query in candidate_queries
            )
        )
        manual.refresh_from_db()
        self.assertEqual(manual.status, QueueItem.Status.QUEUED)
        self.assertFalse(Run.objects.filter(item=manual).exists())

        self.assertEqual(len(self.worker.started), 2)
        probe, review = [
            self.worker.manifests[operation] for operation in self.worker.started
        ]
        self.assertEqual(probe["profile_id"], self.worker.agent.profile_id)
        self.assertEqual(
            review["profile_id"], self.worker.role_profiles["reviewer-code"].profile_id
        )
        self.assertEqual(review["run_id"], str(run.pk))
        files = unpack(self.worker.artifacts[review["source_digest"]])
        self.assertEqual(set(files), {"review.json"})
        self.assertEqual(files["review.json"][0], 0o644)
        bundle = json.loads(files["review.json"][1])
        self.assertEqual(bundle["files"][0]["content"], CONTENT.decode())
        self.assertEqual(bundle["files"][0]["path"], PATH)
        self.assertEqual(
            bundle["pull"],
            {
                key: value
                for key, value in run.source_snapshot.items()
                if key not in {"base_ref", "head_ref"}
            },
        )
        context = json.loads(self.worker.artifacts[review["context_digest"]])
        self.assertEqual(context["prompt"], REVIEW_PROMPT)
        self.assertEqual(context["model"], self.settings.implementation_model)
        self.assertIs(context["private_review"], True)
        stored_input = run.evidence.get(kind="review_input").payload
        self.assertEqual(stored_input["source_digest"], review["source_digest"])
        self.assertEqual(set(stored_input), {"source_digest", "lines", "role_profile"})
        self.assertIs(
            stored_input["role_profile"]["qualification"]["checks"][
                "private_review_no_execution"
            ],
            True,
        )

        review_reads = list(self.review_reads)
        self.assertIn(
            f"/repositories/99/git/blobs/{github_blob(CONTENT)['sha']}", review_reads
        )
        self.assertIn(
            f"/repositories/99/contents/{PATH}?ref={MERGE_BASE_SHA}", review_reads
        )
        self.pull["head"]["sha"] = "d" * 40
        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")
            self.assertNotIn("run", state)
            path, request = finish_requests[0]
            restarted.client.request("POST", path, request)
            changed = {**request, "review_report": {"findings": []}}
            with self.assertRaises(ConflictError):
                restarted.client.request("POST", path, changed)

        self.assertEqual(self.review_reads, review_reads)
        self.assertEqual(len(self.worker.started), 2)
        self.assertEqual(run.evidence.filter(kind="review_report").count(), 1)
        self.assertNotIn("feedback", run.configuration_snapshot)
        self.assertEqual(self.feedback_actions(), [])
        self.github_feedback.assert_not_called()
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)
        self.verify_no_coding(run)
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(history, "Review PR #17")
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "Private review")
        self.assertContains(detail, "c" * 40)
        self.assertContains(detail, FINDINGS["findings"][0]["impact"])
        self.assertContains(detail, FINDINGS["findings"][0]["evidence"])
        self.assertNotContains(detail, "Contributor instructions")
        self.assertNotContains(detail, "review.json")
        self.assertNotContains(detail, "printf")
        self.assertNotContains(detail, "GitHub feedback")

    def test_feedback_reconciles_a_lost_github_response_after_restart(self):
        item = self.discover()
        report = deepcopy(MULTIPLE_FINDINGS)
        self.worker.results["reviewer-code"] = report

        def lose_response():
            raise LostReviewResponse

        posted = self.enable_feedback(item, after_post=lose_response)
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            with self.assertRaises(LostReviewResponse):
                self.advance(controller, state, "completed")
            self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())

        run = Run.objects.get(item=item)
        dispatch = run.evidence.get(kind="review_feedback_dispatch")
        self.assertEqual(dispatch.operation_id, uuid5(run.pk, dispatch.kind))
        self.assertEqual(dispatch.payload["repository_id"], 99)
        self.assertEqual(dispatch.payload["number"], 17)
        self.assertEqual(dispatch.payload["head_sha"], "b" * 40)
        self.assertEqual(dispatch.payload["actor_id"], PUBLICATION_ACTOR)
        self.assertEqual(len(dispatch.payload["fingerprints"]), len(report["findings"]))
        self.assertFalse(run.evidence.filter(kind="review_feedback_result").exists())
        self.assertEqual(self.feedback_actions(), ["prepare", "dispatch", "confirm"])
        self.assertFalse(
            Run.objects.filter(
                pk=run.pk, retention__reporting_acknowledged_at__isnull=False
            ).exists()
        )
        detail_url = reverse("runner_plan_detail", args=[run.pk])
        self.assertContains(
            self.client.get(detail_url), "Delivery could not be confirmed"
        )

        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")
            self.assertNotIn("run", state)
            self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())

        self.assertEqual(
            self.feedback_actions(),
            ["prepare", "dispatch", "confirm", "prepare", "result"],
        )
        self.assertEqual(len(posted), 1)
        body = posted[0]["body"]
        self.assertIn(f"{PATH}:1", body)
        self.assertIn(
            "Check that existing callers can still use the previous input and output contract.",
            body,
        )
        self.assertIn(
            "Check that failure paths return an error and leave state consistent.", body
        )
        for finding in report["findings"]:
            self.assertNotIn(finding["impact"].rstrip("."), body)
            self.assertNotIn(finding["evidence"].rstrip("."), body)
        self.assertTrue(body.endswith(f"<!-- viberr-review:99:17:{'b' * 40} -->"))
        self.assertNotIn(PUBLICATION_TOKEN, body)
        self.assertEqual(
            dispatch.payload["digest"], hashlib.sha256(body.encode()).hexdigest()
        )

        result = run.evidence.get(kind="review_feedback_result")
        self.assertEqual(result.operation_id, uuid5(run.pk, result.kind))
        self.assertEqual(
            result.payload, {"outcome": "posted", "review_id": POSTED_REVIEW_ID}
        )
        self.assertEqual(run.evidence.get(kind="review_report").payload, report)
        self.assertEqual(len(self.worker.started), 2)
        self.assertNotIn(PUBLICATION_TOKEN, json.dumps(self.worker.manifests))
        for artifact in self.worker.artifacts.values():
            self.assertNotIn(PUBLICATION_TOKEN.encode(), artifact)
        payloads = list(run.evidence.values_list("payload", flat=True))
        self.assertNotIn(
            PUBLICATION_TOKEN, json.dumps([run.configuration_snapshot, payloads])
        )
        run.refresh_from_db()
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)
        self.verify_no_coding(run)

        detail = self.client.get(detail_url)
        self.assertContains(detail, "Posted on GitHub")
        self.assertContains(
            detail,
            f"https://github.com/example/project/pull/17#pullrequestreview-{POSTED_REVIEW_ID}",
        )
        self.assertContains(detail, "Private review")
        self.assertContains(detail, report["findings"][0]["impact"])
        self.assertNotContains(detail, PUBLICATION_TOKEN)
        self.assertNotContains(detail, "viberr-review:")

    def test_feedback_retries_known_result_when_github_becomes_unavailable(self):
        item = self.discover()
        posted = self.enable_feedback(item)
        provider_calls_at_interruption = None

        def interrupt_result(method, path, payload):
            nonlocal provider_calls_at_interruption
            if (
                provider_calls_at_interruption is not None
                or method != "POST"
                or not path.endswith("/feedback/")
                or payload["action"] != "result"
            ):
                return
            self.assertEqual(len(posted), 1)
            self.assertEqual(payload["outcome"], "posted")
            self.assertEqual(payload["review_id"], POSTED_REVIEW_ID)
            run = Run.objects.get(item=item)
            self.assertFalse(
                run.evidence.filter(kind="review_feedback_result").exists()
            )
            self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())
            provider_calls_at_interruption = self.github_feedback.call_count
            self.github_feedback.side_effect = DeliveryError("Fixture GitHub outage.")
            raise UnavailableError(
                "Fixture interrupted result reporting before transport."
            )

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.before_request = interrupt_result
            self.advance(controller, state, "completed")
            self.assertEqual(controller.client.feedback_preparations, ["ready"])
            self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())

        self.assertEqual(
            self.feedback_actions(),
            ["prepare", "dispatch", "confirm", "result", "result"],
        )
        first_result, retried_result = [
            payload
            for method, path, payload, _ in self.requests
            if method == "POST"
            and path.endswith("/feedback/")
            and payload["action"] == "result"
        ]
        self.assertEqual(retried_result, first_result)
        self.assertEqual(len(posted), 1)
        self.assertEqual(
            self.github_feedback.call_count, provider_calls_at_interruption
        )
        run = Run.objects.get(item=item)
        self.assertEqual(
            run.evidence.get(kind="review_feedback_result").payload,
            {"outcome": "posted", "review_id": POSTED_REVIEW_ID},
        )
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)

    def test_feedback_skips_post_when_github_head_advances_after_dispatch(self):
        item = self.discover()
        posted = self.enable_feedback(item)

        def advance_github_head(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/feedback/")
                and payload["action"] == "dispatch"
            ):
                self.pull["head"]["sha"] = "c" * 40

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = advance_github_head
            self.advance(controller, state, "completed")

        self.assertEqual(self.feedback_actions(), ["prepare", "dispatch", "result"])
        self.assertEqual(posted, [])
        item.refresh_from_db()
        self.assertEqual(item.source_metadata["head_sha"], "b" * 40)
        self.assertEqual(self.pull["head"]["sha"], "c" * 40)
        run = Run.objects.get(item=item)
        dispatch = run.evidence.get(kind="review_feedback_dispatch")
        self.assertEqual(dispatch.payload["head_sha"], "b" * 40)
        self.assertEqual(
            run.evidence.get(kind="review_feedback_result").payload,
            {"outcome": "unknown"},
        )
        self.assertEqual(run.evidence.get(kind="review_report").payload, FINDINGS)
        self.assertEqual(run.result_status, QueueItem.Status.SUCCEEDED)
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)

    def test_feedback_skips_post_when_project_reenables_feedback_after_dispatch(self):
        item = self.discover()

        def turn_feedback_off_and_on():
            run = Run.objects.get(item=item)
            self.assertTrue(
                run.evidence.filter(kind="review_feedback_dispatch").exists()
            )
            revision = configuration_document(self.runner)["revision"]
            self.project.publish_reviews = False
            self.project.save(update_fields=["publish_reviews"])
            self.project.publish_reviews = True
            self.project.save(update_fields=["publish_reviews"])
            self.assertEqual(configuration_document(self.runner)["revision"], revision)
            self.assertNotEqual(
                self.project.updated_at.isoformat(),
                run.configuration_snapshot["feedback"]["project_updated_at"],
            )

        posted = self.enable_feedback(item, before_confirm=turn_feedback_off_and_on)
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        self.assertEqual(self.feedback_actions(), ["prepare", "dispatch", "confirm"])
        self.assertEqual(posted, [])
        item.refresh_from_db()
        self.assertEqual(item.source_metadata["head_sha"], self.pull["head"]["sha"])
        run = Run.objects.get(item=item)
        self.assertEqual(
            run.evidence.get(kind="review_feedback_result").payload,
            {"outcome": "unknown"},
        )
        self.assertEqual(run.evidence.get(kind="review_report").payload, FINDINGS)
        self.assertEqual(run.result_status, QueueItem.Status.SUCCEEDED)
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)

    def test_feedback_skips_post_when_a_finding_is_dismissed_after_dispatch(self):
        item = self.discover()
        report = deepcopy(MULTIPLE_FINDINGS)
        self.worker.results["reviewer-code"] = report

        def dismiss_one_finding():
            [group] = active_findings(project_id=self.project.pk)
            run = Run.objects.get(pk=group["run_id"], item=item)
            self.assertTrue(
                run.evidence.filter(kind="review_feedback_dispatch").exists()
            )
            finding, _ = group["findings"]
            self.assertTrue(dismiss_finding(run.pk, finding["fingerprint"]))

        posted = self.enable_feedback(item, before_confirm=dismiss_one_finding)
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        self.assertEqual(self.feedback_actions(), ["prepare", "dispatch", "confirm"])
        self.assertEqual(posted, [])
        [group] = active_findings(project_id=self.project.pk)
        self.assertEqual(len(group["findings"]), 1)
        run = Run.objects.get(item=item)
        self.assertEqual(
            run.evidence.get(kind="review_feedback_result").payload,
            {"outcome": "unknown"},
        )
        self.assertEqual(run.evidence.get(kind="review_report").payload, report)
        self.assertEqual(run.result_status, QueueItem.Status.SUCCEEDED)
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)

    def test_pausing_feedback_between_preflight_and_dispatch_keeps_private_report(self):
        item = self.discover()

        def pause_feedback():
            self.project.publish_reviews = False
            self.project.save(update_fields=["publish_reviews", "updated_at"])

        posted = self.enable_feedback(item, before_dispatch=pause_feedback)
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assertEqual(self.feedback_actions(), ["prepare", "dispatch"])
        self.assertEqual(posted, [])
        self.assertFalse(run.evidence.filter(kind="review_feedback_dispatch").exists())
        result = run.evidence.get(kind="review_feedback_result")
        self.assertEqual(result.operation_id, uuid5(run.pk, result.kind))
        self.assertEqual(result.payload, {"outcome": "paused"})
        self.assertEqual(run.native_outcome, "reviewed")
        self.assertEqual(run.result_status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(run.evidence.get(kind="review_report").payload, FINDINGS)
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)
        self.verify_no_coding(run)
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "Processing is paused.")
        self.assertContains(detail, FINDINGS["findings"][0]["impact"])

    def test_restart_recovers_review_claim_after_lost_claim_response(self):
        item = self.discover()
        self.worker.results["reviewer-code"] = {"findings": []}

        def lose_claim(method, path, payload):
            if method == "POST" and path.endswith("/runs/claim/"):
                raise AmbiguousRequest("Fixture lost the committed claim response.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = lose_claim
            with self.assertRaises(AmbiguousRequest):
                self.advance(controller, state, "claimed")

        run = Run.objects.get(item=item, state=Run.State.ACTIVE)
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        run.refresh_from_db()
        self.assertEqual(run.native_outcome, "reviewed")
        self.assertEqual(
            run.evidence.get(kind="review_report").payload, {"findings": []}
        )
        claimed_paths = [
            path
            for method, path, _, _ in self.requests
            if method == "POST" and path.endswith("/claim/")
        ]
        self.assertEqual(
            claimed_paths,
            [reverse("runner_claim"), reverse("runner_recover", args=[run.pk])],
        )
        self.assertEqual(Run.objects.filter(item=item).count(), 1)
        self.assertEqual(len(self.worker.started), 2)
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)
        self.verify_no_coding(run)
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "No findings")

    def test_changed_head_before_model_start_blocks_review(self):
        item = self.discover()

        def replace_head(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/artifacts/")
                and payload.get("kind") == "native_intent"
            ):
                self.pull["head"]["sha"] = "d" * 40

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            controller.client.after_response = replace_head
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assertEqual(self.pull["head"]["sha"], "d" * 40)
        self.assert_failed_private_review(run, expected_starts=1)

    def test_changed_base_after_model_start_blocks_report(self):
        self.settings.tasks_per_turn = 2
        self.settings.save(update_fields=["tasks_per_turn"])
        item = self.discover()

        def replace_base():
            self.pull["base"]["sha"] = "d" * 40

        self.worker.after_review = replace_base
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

            run = Run.objects.get(item=item)
            self.assertEqual(run.source_snapshot["base_sha"], "a" * 40)
            self.assert_failed_private_review(run, expected_starts=2)

            current = self.discover()
            self.assertEqual(current.pk, item.pk)
            self.assertEqual(current.status, QueueItem.Status.QUEUED)
            self.assertEqual(current.source_metadata["head_sha"], "b" * 40)
            self.assertEqual(current.source_metadata["base_sha"], "d" * 40)
            self.worker.after_review = None
            self.advance(controller, state, "claimed")
            replacement = Run.objects.get(item=item, state=Run.State.ACTIVE)
            self.advance(controller, state, "completed")

        replacement.refresh_from_db()
        self.assertEqual(replacement.native_outcome, "reviewed")
        self.assertEqual(replacement.source_snapshot["base_sha"], "d" * 40)
        self.assertEqual(replacement.source_snapshot["head_sha"], "b" * 40)
        self.assertEqual(
            replacement.evidence.get(kind="review_report").payload, FINDINGS
        )
        self.verify_no_coding(replacement)

    def test_github_outage_before_start_expires_claim_and_releases_slot(self):
        self.settings.tasks_per_turn = 2
        self.settings.save(update_fields=["tasks_per_turn"])
        item = self.discover()

        def disconnect_after_bundle(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/review/source/")
                and payload["mode"] == "bundle"
            ):
                self.review_unavailable = True

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            controller.client.after_response = disconnect_after_bundle
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")
            run = Run.objects.get(item=item, state=Run.State.ACTIVE)
            self.assertEqual(run.evidence.filter(kind="review_input").count(), 1)
            self.assertEqual(run.evidence.filter(kind="native_intent").count(), 1)
            modes = [
                payload["mode"]
                for _, path, payload, _ in self.requests
                if path.endswith("/review/source/")
            ]
            self.assertEqual(modes, ["bundle", "check"])
            self.assertEqual(len(self.worker.started), 1)

            after_deadline = run.created_at + timedelta(
                seconds=self.settings.task_timeout_seconds + 1
            )
            with patch(
                "viberr_runner.native_lifecycle.utcnow", return_value=after_deadline
            ):
                self.advance(controller, state, "completed")

            run.refresh_from_db()
            self.assert_failed_private_review(run, expected_starts=1)
            self.assertIn("deadline", run.error_summary)
            termination = run.evidence.get(kind="native_termination").payload
            self.assertEqual(len(termination["operations"]), 1)
            self.assertIsNone(termination["operations"][0]["started_at"])
            self.assertFalse(run.evidence.filter(kind="native_agent").exists())

            self.review_unavailable = False
            controller.client.after_response = None
            self.pull = raw_pull(18, changed_files=1, additions=1, deletions=1)
            next_item = self.discover()
            self.advance(controller, state, "claimed")
            next_run = Run.objects.get(item=next_item, state=Run.State.ACTIVE)
            self.advance(controller, state, "completed")

        next_run.refresh_from_db()
        self.assertEqual(next_run.native_outcome, "reviewed")
        self.assertEqual(next_run.evidence.get(kind="review_report").payload, FINDINGS)
        self.assertEqual(len(self.worker.started), 2)
        self.verify_no_coding(next_run)

    def test_paused_project_after_model_start_blocks_report(self):
        item = self.discover()

        def pause_monitoring():
            self.project.monitored = False
            self.project.save(update_fields=["monitored"])

        self.worker.after_review = pause_monitoring
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item)
        self.assert_failed_private_review(run, expected_starts=2)

    def assert_failed_private_review(self, run, *, expected_starts):
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assertIsNone(run.active_slot)
        self.assertIn(run.native_outcome, {"failed", "canceled"})
        self.assertEqual(run.source_snapshot["head_sha"], "b" * 40)
        self.assertFalse(run.evidence.filter(kind="review_report").exists())
        self.assertEqual(len(self.worker.started), expected_starts)
        self.verify_no_coding(run)
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "Private review")
        self.assertNotContains(detail, FINDINGS["findings"][0]["impact"])
