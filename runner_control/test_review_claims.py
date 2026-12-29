from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from credentials.models import Credential, RunnerPreflightGrant
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks
from work_queue.models import QueueItem
from work_queue.services import (
    claim_next,
    enqueue_item,
    requeue_items,
    review_retry_available,
)
from work_queue.test_review_queue import pull, reconcile, review_project

from .auth import token_digest
from .configuration import configuration_document
from .models import Run, RunnerIdentity
from .native_services import authorize, lock_scope
from .recovery_services import record_cancellation_request, request_cancellation
from .secrets import review_source_credential
from .services import RunConflict, append_evidence, lock_controller
from .settings_models import RunnerSettings
from .shared_selection import candidates
from .test_support import approve_test_project, claim_hints, provision_controller


class ReviewClaimFixture:
    make_review_item = True

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY))
        self.runner_token = "review-runner-token"
        self.runner = RunnerIdentity.objects.create(
            name="review-runner", token_digest=token_digest(self.runner_token)
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {self.runner_token}"
        provision_controller(self)
        self.login = self.review_credential(
            "Review model", "codex", "login", "managed-subscription-login"
        )
        self.issue = self.review_credential(
            "Review read", "github", "token", "review-issue-read-secret"
        )
        self.import_token = self.review_credential(
            "Review import", "github", "token", "review-import-secret"
        )
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=self.login)
        self.settings = RunnerSettings.objects.get(pk=1)
        self.settings.identity = self.runner
        self.settings.enabled = True
        self.settings.implementation_backend = "codex"
        self.settings.implementation_model = "test-model"
        self.settings.implementation_credential = self.login
        self.settings.issue_credential = self.issue
        self.settings.save()
        self.project = review_project(
            credential=self.import_token,
            validation_profile=ValidationChecks.UNSUPPORTED,
            require_independent_review=False,
        )
        approve_test_project(self.project, self.settings)
        if self.make_review_item:
            reconcile(self.project.pk, pull())
            self.item = QueueItem.objects.get(
                project=self.project, source=QueueItem.Source.PULL
            )

    @staticmethod
    def review_credential(name, provider, kind, secret):
        credential = Credential(name=name, provider=provider, kind=kind)
        credential.set_secret(secret)
        credential.save()
        if kind == "login":
            from .test_support import verify_fixture_subscription

            verify_fixture_subscription(credential)
        return credential

    def configured_review_claim(
        self, run_id=None, *, manual_only=False, item_id=None, **fields
    ):
        if run_id is None:
            selectors = claim_hints(
                self.runner, manual_only=manual_only, item_id=item_id
            )
        else:
            selectors = {"project_ids": [], "review_project_ids": [self.project.pk]}
        if fields.get("settle_empty"):
            selectors = {}
        return self.client.post(
            reverse("runner_claim"),
            {
                "run_id": str(run_id or uuid4()),
                **selectors,
                **fields,
            },
            content_type="application/json",
        )

    def claim_review(self):
        reviews = [
            row["item_id"]
            for row in candidates(self.runner)["items"]
            if row["project_id"] == self.project.pk and row["workflow"] == "review"
        ]
        self.assertTrue(reviews, "Expected an eligible review for this project.")
        item_id = reviews[0]
        response = self.configured_review_claim(item_id=item_id)
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(pk=response.json()["run"]["id"])
        self.assertEqual(run.state, Run.State.ACTIVE)
        self.assertEqual(run.item_id, item_id)
        return run


class ReviewClaimTests(ReviewClaimFixture, TestCase):
    def candidates(self, **params):
        response = self.client.get(reverse("runner_candidates"), params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def selected_secret(self, **body):
        return self.client.post(
            reverse("runner_selected_secret"), body, content_type="application/json"
        )

    def finish_review_failure(self, run, outcome="failed"):
        body = {"claim_token": str(run.item.claim_token)}
        if outcome == "canceled":
            confirmation = self.client.post(
                reverse("runner_cancellation", args=[run.pk]),
                {**body, "termination_confirmed": True},
                content_type="application/json",
            )
            self.assertEqual(confirmation.status_code, 200, confirmation.content)
        response = self.client.post(
            reverse("runner_finish", args=[run.pk]),
            {**body, "status": "failed", "outcome": outcome},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        run.refresh_from_db()

    def grant(self, run, purpose, scope="run"):
        return self.selected_secret(
            scope=scope,
            run_id=str(run.pk),
            claim_token=str(run.item.claim_token),
            purpose=purpose,
        )

    def enable_coding_requirements(self):
        repository = self.review_credential(
            "Publication", "github", "token", "publication-test-secret"
        )
        self.settings.repository_credential = repository
        self.settings.save(update_fields=["repository_credential"])
        self.project.validation_profile = ValidationChecks.VIBERR
        self.project.save(update_fields=["validation_profile"])
        return repository

    @override_settings(VIBERR_API_TOKEN="fixture-review-catalog-token")
    def test_explicit_candidate_claim_pins_the_fork_review(self):
        self.project.documentation_urls = [
            "https://docs.example.com/fixture-review-catalog-token"
        ]
        self.project.save(update_fields=["documentation_urls"])
        document = configuration_document(self.runner)
        [project] = document["projects"]
        self.assertEqual(project["errors"][0]["code"], "unsupported_checks")
        self.assertEqual(project["review_errors"], [])
        self.assertTrue(project["review_dispatch_available"])
        self.assertFalse(project["native_dispatch_available"])
        self.assertEqual(document["accounts"][0]["project_ids"], [self.project.pk])
        for selection in (self.candidates(), self.candidates(manual_only="true")):
            [ready] = selection["items"]
            self.assertEqual(
                (ready["item_id"], ready["project_id"], ready["workflow"]),
                (self.item.pk, self.project.pk, "review"),
            )
        response = self.configured_review_claim(settle_empty=True)
        self.assertEqual(response.json()["run"]["state"], Run.State.EMPTY)

        run = self.claim_review()
        snapshot = run.configuration_snapshot
        self.assertNotIn("documentation_urls", snapshot)
        self.assertEqual(snapshot["review"], pull())
        self.assertEqual(run.source_snapshot, pull())
        self.assertEqual(run.item.source_snapshot, pull())
        self.assertEqual(run.item.branch_name, "")
        self.assertEqual(run.item.base_branch, "")
        self.assertEqual(run.item.result_url, "")
        self.assertEqual(
            {entry["id"] for entry in snapshot["credential_references"]},
            {self.login.pk, self.issue.pk},
        )
        self.assertNotIn("base_branch", snapshot)
        self.assertNotIn("fork", snapshot)
        self.assertNotIn("repository_credential_id", snapshot["global"])
        self.assertNotIn("factory", snapshot["effective"])
        self.assertEqual(
            self.configured_review_claim(run.pk).json()["run"]["id"], str(run.pk)
        )
        self.assertEqual(
            self.configured_review_claim(run.pk, review_project_ids=[]).status_code, 409
        )
        self.assertEqual(
            self.configured_review_claim(
                run.pk, review_project_ids=[self.project.pk + 1]
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                reverse("runner_recover", args=[run.pk]),
                {},
                content_type="application/json",
            ).status_code,
            200,
        )

    def test_item_and_profile_ids_are_required_positive_integers(self):
        hints = claim_hints(self.runner)
        for selector in ("item_id", "profile_id"):
            for invalid in (None, True, "1", 0, 2**63, [1, 1]):
                with self.subTest(selector=selector, invalid=invalid):
                    response = self.client.post(
                        reverse("runner_claim"),
                        {"run_id": str(uuid4()), **hints, selector: invalid},
                        content_type="application/json",
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("claim", response.json()["errors"])
        self.assertFalse(Run.objects.exists())

    def test_failed_review_scan_blocks_reviews_until_reconciled(self):
        Project.objects.filter(pk=self.project.pk).update(sync_review_failed=True)
        self.assertEqual(
            [
                row["project_id"]
                for row in self.candidates()["items"]
                if row["workflow"] == "review"
            ],
            [],
        )
        self.assertEqual(
            self.configured_review_claim().json()["run"]["state"], Run.State.EMPTY
        )
        reconcile(self.project.pk, pull(head_sha="c" * 40))
        Project.objects.filter(pk=self.project.pk).update(
            sync_review_failed=False, sync_error="Failed issue scan"
        )
        self.assertEqual(self.claim_review().source_snapshot["head_sha"], "c" * 40)

    def test_review_and_coding_share_the_same_project_turn_order(self):
        self.enable_coding_requirements()
        coding_project = Project.objects.create(
            name="Coding", repository_url="https://github.com/example/coding"
        )
        approve_test_project(coding_project, self.settings, publish_prs=True)
        manual = enqueue_item(project=coding_project, title="Manual task")
        first = self.configured_review_claim().json()
        self.assertEqual(first["item"]["id"], self.item.pk)
        response = self.client.post(
            reverse("runner_finish", args=[first["run"]["id"]]),
            {
                "claim_token": first["item"]["claim_token"],
                "status": "failed",
                "outcome": "failed",
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        reconcile(self.project.pk, pull(head_sha="c" * 40))
        self.assertEqual(
            [
                row["project_id"]
                for row in self.candidates()["items"]
                if row["workflow"] == "review"
            ],
            [self.project.pk],
        )
        self.assertEqual(self.configured_review_claim().json()["item"]["id"], manual.pk)

    def test_operator_cancellation_stays_held_on_the_same_revision(self):
        run = self.claim_review()
        request_cancellation(run.pk, "Pull request revision changed.")
        self.finish_review_failure(run, "canceled")
        self.assertFalse(run.evidence.filter(kind="cancellation").exists())
        reconcile(self.project.pk, pull())
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertFalse(review_retry_available(self.item, run))
        self.assertEqual(
            self.configured_review_claim().json()["run"]["state"], Run.State.EMPTY
        )
        reconcile(self.project.pk, pull(head_sha="c" * 40))
        self.assertEqual(self.claim_review().source_snapshot["head_sha"], "c" * 40)

    def test_discovery_cancellation_allows_same_revision_when_pull_is_ready_again(self):
        run = self.claim_review()
        self.assertEqual(reconcile(self.project.pk, pull(draft=True)), 0)
        self.assertEqual(reconcile(self.project.pk), 0)
        self.assertEqual(run.evidence.filter(kind="cancellation").count(), 1)
        self.finish_review_failure(run, "canceled")
        reconcile(self.project.pk, pull())
        self.assertEqual(self.claim_review().source_snapshot, pull())

    def test_explicit_failed_review_retry_survives_sync_and_keeps_old_history(self):
        run = self.claim_review()
        original_claim = run.item.claim_token
        reviews = QueueItem.objects.filter(pk=self.item.pk)
        self.assertEqual(requeue_items(reviews, expected_run_id=run.pk), 0)
        self.finish_review_failure(run)
        reconcile(self.project.pk, pull())
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertTrue(review_retry_available(self.item, run))
        self.assertEqual(requeue_items(reviews), 0)
        self.assertEqual(requeue_items(reviews, expected_run_id=run.pk), 1)
        run.refresh_from_db()
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assertIsNotNone(run.retry_requested_at)
        self.assertEqual(requeue_items(reviews, expected_run_id=run.pk), 0)
        reconcile(self.project.pk, pull())
        new = self.claim_review()
        self.assertEqual(new.source_snapshot, run.source_snapshot)
        self.assertNotEqual(new.item.claim_token, original_claim)
        with self.assertRaises(RunConflict):
            requeue_items(reviews, expected_run_id=run.pk)

    def test_retry_follows_failed_revision_after_force_push_back(self):
        first = self.claim_review()
        self.finish_review_failure(first)
        changed = pull(head_sha="c" * 40)
        reconcile(self.project.pk, changed)
        second = self.claim_review()
        self.finish_review_failure(second)
        reconcile(self.project.pk, pull())
        reviews = QueueItem.objects.filter(pk=self.item.pk)
        self.assertContains(
            self.client.get(reverse("runner_plan_detail", args=[first.pk])),
            "Retry review",
        )
        self.assertNotContains(
            self.client.get(reverse("runner_plan_detail", args=[second.pk])),
            "Retry review",
        )
        with self.assertRaises(RunConflict):
            requeue_items(reviews, expected_run_id=second.pk)
        self.assertEqual(requeue_items(reviews, expected_run_id=first.pk), 1)
        reconcile(self.project.pk, pull())
        self.assertEqual(self.claim_review().source_snapshot, pull())

    def test_review_only_blocks_native_coding_when_monitored_or_paused(self):
        repository = self.enable_coding_requirements()
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=repository)
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=self.issue)
        manual = enqueue_item(project=self.project, title="Existing manual task")
        for monitored in (True, False):
            with self.subTest(monitored=monitored):
                self.project.monitored = monitored
                self.project.save(update_fields=["monitored"])
                ready = self.candidates()["items"]
                self.assertEqual(
                    [row for row in ready if row["workflow"] == "native"], []
                )
                self.assertEqual(
                    [row["project_id"] for row in ready if row["workflow"] == "review"],
                    [self.project.pk] if monitored else [],
                )
                selection = self.candidates()
                response = self.client.post(
                    reverse("runner_claim"),
                    {
                        "run_id": str(uuid4()),
                        "item_id": manual.pk,
                        "profile_id": self.settings.pk,
                        "configuration_revision": selection["configuration_revision"],
                        "selection_revision": selection["selection_revision"],
                    },
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 409, response.content)
                self.assertFalse(Run.objects.filter(item=manual).exists())
                for credential in (repository, self.issue):
                    response = self.selected_secret(
                        scope="preflight",
                        backend="github",
                        credential_id=credential.pk,
                        project_id=self.project.pk,
                    )
                    self.assertEqual(response.status_code, 400)
        self.assertEqual(claim_next(source=QueueItem.Source.MANUAL).pk, manual.pk)

    def test_switch_from_mixed_project_closes_old_coding_launch_and_grants(self):
        self.enable_coding_requirements()
        approve_test_project(self.project, self.settings, publish_prs=True)
        manual = enqueue_item(project=self.project, title="Existing manual task")
        response = self.configured_review_claim(item_id=manual.pk)
        self.assertEqual(response.json()["item"]["id"], manual.pk)
        run = Run.objects.get(pk=response.json()["run"]["id"])
        self.assertEqual(self.grant(run, "implementation").status_code, 200)
        self.project.fix_issues = False
        self.project.save(update_fields=["fix_issues"])
        self.assertEqual(self.grant(run, "repository").status_code, 409)
        with transaction.atomic(), self.assertRaises(RunConflict):
            lock_controller(self.runner)
            locked, document = lock_scope(run, run.item.claim_token)
            authorize(locked, document)

    def test_review_secret_is_selected_and_current(self):
        repository = self.enable_coding_requirements()
        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        run = self.claim_review()
        self.assertEqual(
            self.grant(run, "implementation").json()["credential"]["id"], self.login.pk
        )
        for purpose in ("issue", "repository"):
            for scope in ("run", "reconciliation"):
                response = self.grant(run, purpose, scope)
                self.assertEqual(response.status_code, 400)
        self.assertNotIn(
            repository.pk,
            [
                entry["id"]
                for entry in run.configuration_snapshot["credential_references"]
            ],
        )
        with transaction.atomic():
            lock_controller(self.runner)
            locked, document = lock_scope(run, run.item.claim_token)
            data = review_source_credential(locked, document)
        self.assertEqual(data["credential"]["id"], self.issue.pk)
        self.assertEqual(data["material"], {"secret": "review-issue-read-secret"})
        self.issue.set_secret("new-review-issue-secret")
        self.issue.save()
        self.assertEqual(self.grant(run, "implementation").status_code, 409)

    def test_discovery_push_keeps_claim_pinned_and_denies_new_model_grant(self):
        run = self.claim_review()
        newest = pull(base_sha="c" * 40, head_sha="d" * 40)
        reconcile(self.project.pk, newest)
        run.refresh_from_db()
        self.assertEqual(run.source_snapshot, pull())
        self.assertEqual(run.item.source_snapshot, pull())
        self.assertEqual(run.item.source_metadata, newest)
        self.assertIsNotNone(run.cancellation_requested_at)
        self.assertEqual(self.grant(run, "implementation").status_code, 409)


class ReviewCancellationConcurrencyTests(ReviewClaimFixture, TransactionTestCase):
    @skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
    def test_operation_lookup_waits_for_pending_review_intent(self):
        run = self.claim_review()
        operation_id = uuid4()
        path = reverse("runner_operation", args=[run.pk, operation_id])
        lookup_pids = Queue()

        def lookup():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '10s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    lookup_pids.put(cursor.fetchone()[0])
                return self.client.get(path)
            finally:
                connections.close_all()

        payload = {"kind": "agent"}
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                lock_controller(self.runner)
                intent, _ = append_evidence(run, operation_id, "native_intent", payload)
                lookup_result = pool.submit(lookup)
                pid = lookup_pids.get(timeout=5)
                deadline = monotonic() + 5
                with connection.cursor() as cursor:
                    while monotonic() < deadline:
                        cursor.execute(
                            "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid]
                        )
                        if cursor.fetchone()[0]:
                            break
                        if lookup_result.done():
                            self.fail(
                                f"Lookup returned {lookup_result.result().status_code} before the intent committed."
                            )
                        sleep(0.01)
                    else:
                        self.fail("Lookup did not wait for the intent transaction.")
            response = lookup_result.result(timeout=10)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["response"]["evidence"],
            {
                "id": intent.pk,
                "operation_id": str(operation_id),
                "kind": "native_intent",
                "data": payload,
                "created_at": intent.created_at.isoformat(),
            },
        )

    def test_discovery_wins_over_an_operator_with_a_stale_run_read(self):
        run = self.claim_review()
        operator_read, discovery_saved = Event(), Event()

        def scan():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                self.assertTrue(operator_read.wait(5))
                reconcile(self.project.pk, pull(head_sha="c" * 40))
            finally:
                discovery_saved.set()
                connections.close_all()

        def delayed_request(stale, reason):
            self.assertIsNone(stale.cancellation_requested_at)
            operator_read.set()
            self.assertTrue(discovery_saved.wait(5))
            record_cancellation_request(stale, reason)

        with ThreadPoolExecutor(max_workers=1) as pool:
            scan_result = pool.submit(scan)
            with patch(
                "runner_control.recovery_services.record_cancellation_request",
                side_effect=delayed_request,
            ):
                canceled = request_cancellation(
                    run.pk, "Operator requested cancellation"
                )
            scan_result.result(timeout=10)

        fact = run.evidence.get(kind="cancellation")
        self.assertEqual(canceled.cancellation_reason, "Pull request revision changed.")
        self.assertEqual(
            canceled.cancellation_requested_at.isoformat(), fact.payload["requested_at"]
        )
        self.assertEqual(fact.payload["source"], "review_discovery")
