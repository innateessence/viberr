import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4, uuid5

from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import APISettings, Credential
from projects.models import Project
from viberr_runner.native_contract import digest
from work_queue.models import QueueItem
from work_queue.services import finish_review_item
from work_queue.test_review_queue import pull, reconcile, review_project

from .auth import token_digest
from .configuration import configuration_document
from .findings import active_findings, dismiss_finding
from .models import Run, RunEvidence, RunnerIdentity, RunnerSchedule
from .retention import purge_run
from .services import REVIEW_FEEDBACK_DISPATCH, REVIEW_FEEDBACK_RESULT, complete_run
from .test_findings import finding as private_finding
from .test_review_claims import ReviewClaimFixture
from .test_support import CONTROLLER_SECRET, approve_test_project


def finding(**changes):
    return private_finding(**{"check": "empty_input", **changes})


class FeedbackFixture(ReviewClaimFixture):
    make_review_item = False
    publication_token = "runner-github-publication-token"

    def setUp(self):
        super().setUp()
        self.publication = self.review_credential(
            "Review publication", "github", "token", self.publication_token
        )
        self.settings.repository_credential = self.publication
        self.settings.save()
        approve_test_project(self.project, self.settings, publish_reviews=True)

    def review(self, *findings, revision=None, lines=None, preimage_links=None):
        if revision is not None:
            reconcile(self.project.pk, revision)
        run = self.claim_review()
        report = {"findings": list(findings)}
        source = {
            "source_digest": "f" * 64,
            "lines": lines
            or {f["path"]: {"side": "right", "ranges": [[1, 100]]} for f in findings},
        }
        if not source["lines"]:
            source["lines"] = {
                "src/example.py": {"side": "right", "ranges": [[1, 100]]}
            }
        if preimage_links is not None:
            source["preimage_links"] = preimage_links
        run.evidence.create(
            operation_id=uuid5(run.pk, "review_input"),
            kind="review_input",
            payload=source,
        )
        run.evidence.create(operation_id=uuid4(), kind="review_report", payload=report)
        run.evidence.create(
            operation_id=uuid4(),
            kind="native_agent",
            payload={"successful": True, "report_digest": digest(report)},
        )
        complete_run(run, QueueItem.Status.SUCCEEDED, "", "", "f" * 64, "reviewed")
        self.assertTrue(
            finish_review_item(
                item_id=run.item_id,
                claim_token=run.item.claim_token,
                status=run.result_status,
                runner_run=run,
            )
        )
        return run

    def request(self, run, action="prepare", client=None, **fields):
        client = client or self.client
        return client.post(
            reverse("runner_feedback", args=[run.pk]),
            {
                "claim_token": str(run.item.claim_token),
                "finish_digest": run.finish_digest,
                "action": action,
                **fields,
            },
            content_type="application/json",
        )

    def ready(self, run):
        response = self.request(run)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        prepared = response.json()
        self.assertEqual(
            prepared,
            {
                "status": "ready",
                "repository": "example/project",
                "pull": run.source_snapshot,
                "token": self.publication_token,
                "digest": prepared["digest"],
            },
        )
        return prepared

    def dispatch(self, run, prepared=None, client=None):
        prepared = prepared or self.ready(run)
        return self.request(
            run, "dispatch", client=client, digest=prepared["digest"], actor_id=155
        )

    def outcome(self, run):
        return run.evidence.get(kind=REVIEW_FEEDBACK_RESULT).payload

    def confirm(self, run, prepared, **changes):
        return self.request(
            run, "confirm", **{"digest": prepared["digest"], "actor_id": 155, **changes}
        )


class ReviewFeedbackTests(FeedbackFixture, TestCase):
    def test_feedback_can_use_an_explicitly_shared_connection(self):
        APISettings.objects.create(github_credential=self.publication)
        self.settings.issue_credential = self.publication
        self.settings.save(update_fields=["issue_credential"])
        approve_test_project(self.project, self.settings, publish_reviews=True)

        run = self.review(finding(), revision=pull())
        self.assertEqual(
            run.configuration_snapshot["effective"]["issue_credential_id"],
            self.publication.pk,
        )
        prepared = self.ready(run)
        self.assertEqual(self.dispatch(run, prepared).json()["status"], "send")
        self.assertEqual(self.confirm(run, prepared).json()["status"], "confirmed")

    def test_trial_scope_prevents_feedback_writes_and_keeps_reconciliation(self):
        run = self.review(finding(), revision=pull())
        prepared = self.ready(run)
        with override_settings(VIBERR_TRIAL_SCOPE="99:1001,1002"):
            self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
            self.assertFalse(
                run.evidence.filter(kind=REVIEW_FEEDBACK_DISPATCH).exists()
            )
        self.assertEqual(self.dispatch(run, prepared).json()["status"], "send")
        with override_settings(VIBERR_TRIAL_SCOPE="99:1001,1002"):
            self.assertEqual(self.confirm(run, prepared).json(), {"status": "done"})
            self.assertEqual(self.request(run).json()["status"], "reconcile")

    def test_documentation_edit_does_not_invalidate_prepared_feedback(self):
        run = self.review(finding(), revision=pull())
        prepared = self.ready(run)
        self.project.documentation_urls = [
            "https://docs.python.org/3/library/pathlib.html"
        ]
        self.project.save()
        self.assertEqual(self.dispatch(run, prepared).json()["status"], "send")

    def test_dispatch_once_records_receipt_and_result_surviving_retention(self):
        removed = finding(
            path="src/moved.py", line=9, impact="Removing this lookup skips the retry."
        )
        run = self.review(
            finding(),
            removed,
            revision=pull(),
            lines={
                "src/example.py": {"side": "right", "ranges": [[10, 20]]},
                "src/moved.py": {"side": "left", "ranges": [[9, 9]]},
            },
            preimage_links={
                "merge_base_sha": "d" * 40,
                "paths": {"src/moved.py": "src/previous.py"},
            },
        )
        snapshot = run.configuration_snapshot
        self.assertEqual(
            snapshot["feedback"],
            {
                "project_updated_at": run.item.project.updated_at.isoformat(),
                "credential_id": self.publication.pk,
                "secret_version": self.publication.secret_version,
            },
        )
        self.assertNotIn("repository_credential_id", snapshot["effective"])
        self.assertNotIn(
            self.publication.pk,
            [row["id"] for row in snapshot["credential_references"]],
        )
        self.assertNotIn(self.publication_token, str(snapshot))
        prepared = self.ready(run)
        self.assertFalse(run.evidence.filter(kind=REVIEW_FEEDBACK_DISPATCH).exists())
        response = self.dispatch(run, prepared)
        self.assertEqual(response.status_code, 200, response.content)
        sent = response.json()
        self.assertEqual(set(sent), {"status", "body"})
        self.assertEqual(sent["status"], "send")
        self.assertEqual(
            hashlib.sha256(sent["body"].encode()).hexdigest(), prepared["digest"]
        )
        self.assertIn("src/previous.py:9 (deleted line)", sent["body"])
        self.assertNotIn("src/moved.py", sent["body"])
        self.assertNotIn(removed["impact"], sent["body"])
        self.assertNotIn(removed["evidence"], sent["body"])
        self.assertTrue(sent["body"].startswith("```text\n"))
        self.assertTrue(
            sent["body"].endswith(f"<!-- viberr-review:99:1:{'b' * 40} -->")
        )
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        receipt = run.evidence.get(kind=REVIEW_FEEDBACK_DISPATCH)
        self.assertEqual(receipt.operation_id, uuid5(run.pk, REVIEW_FEEDBACK_DISPATCH))
        self.assertEqual(
            set(receipt.payload),
            {
                "repository_id",
                "number",
                "head_sha",
                "digest",
                "actor_id",
                "fingerprints",
            },
        )
        self.assertEqual(len(receipt.payload["fingerprints"]), 2)
        self.assertEqual(
            self.request(run).json(),
            {**prepared, "status": "reconcile", "actor_id": 155},
        )
        self.assertEqual(
            self.confirm(run, prepared, actor_id=157).json(), {"status": "done"}
        )
        self.assertEqual(self.confirm(run, prepared).json(), {"status": "confirmed"})
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        self.assertEqual(
            self.request(run, "result", outcome="posted", review_id=201).json(),
            {"status": "done"},
        )
        self.assertEqual(
            self.request(run, "result", outcome="unknown").json(), {"status": "done"}
        )
        self.assertEqual(self.outcome(run), {"outcome": "posted", "review_id": 201})
        self.assertEqual(self.client.get("/").context["counts"]["review"], 1)
        ack = self.client.post(
            reverse("runner_retention_ack", args=[run.pk]),
            {
                "claim_token": str(run.item.claim_token),
                "finish_digest": run.finish_digest,
            },
            content_type="application/json",
        )
        self.assertEqual(ack.status_code, 200, ack.content)
        purge_run(run.pk, now=timezone.now() + timedelta(days=400))
        self.assertTrue(run.evidence.filter(pk=receipt.pk).exists())
        self.assertTrue(run.evidence.filter(kind="review_report").exists())
        self.assertEqual(self.outcome(run), {"outcome": "posted", "review_id": 201})
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.context["counts"]["review"], 1)
        self.assertContains(dashboard, "#pullrequestreview-201")
        self.assertEqual(self.request(run).json(), {"status": "done"})

    def test_switch_has_no_effect_on_older_claim_and_revision_ignores_sync_timestamp(
        self,
    ):
        self.project.publish_reviews = False
        self.project.save(update_fields=["publish_reviews", "updated_at"])
        run = self.review(finding(), revision=pull())
        before = configuration_document(self.runner)["revision"]
        self.project.publish_reviews = True
        self.project.save(update_fields=["publish_reviews", "updated_at"])
        enabled = configuration_document(self.runner)["revision"]
        self.assertNotEqual(enabled, before)
        Project.objects.filter(pk=self.project.pk).update(
            sync_success_at=timezone.now()
        )
        self.assertEqual(configuration_document(self.runner)["revision"], enabled)
        self.assertNotIn("feedback", run.configuration_snapshot)
        self.assertEqual(self.request(run).json(), {"status": "done"})
        self.assertFalse(
            run.evidence.filter(kind__startswith="review_feedback").exists()
        )

    def test_generic_evidence_cannot_create_or_reserve_feedback(self):
        reconcile(self.project.pk, pull())
        active = self.claim_review()
        for kind, operation in (
            (REVIEW_FEEDBACK_DISPATCH, uuid4()),
            (REVIEW_FEEDBACK_RESULT, uuid4()),
            ("native_agent", uuid5(active.pk, REVIEW_FEEDBACK_DISPATCH)),
        ):
            with self.subTest(kind=kind):
                response = self.client.post(
                    reverse("runner_artifact", args=[active.pk]),
                    {
                        "claim_token": str(active.item.claim_token),
                        "operation_id": str(operation),
                        "kind": kind,
                        "data": {},
                    },
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 409, response.content)
        response = self.request(active, finish_digest="f" * 64)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(active.evidence.exists())

    def test_feedback_requires_finish_and_claim_proof(self):
        run = self.review(finding(), revision=pull())
        for bad in ({"finish_digest": "a" * 64}, {"claim_token": str(uuid4())}):
            self.assertEqual(self.request(run, **bad).status_code, 409)
        malformed = self.request(run, token=self.publication_token)
        self.assertEqual(malformed.status_code, 400)
        self.assertNotIn(self.publication_token, malformed.content.decode())
        self.assertFalse(
            run.evidence.filter(kind__startswith="review_feedback").exists()
        )

    def test_feedback_rejects_missing_controller_proof_and_foreign_runner(self):
        run = self.review(finding(), revision=pull())
        client = Client(HTTP_AUTHORIZATION=self.client.defaults["HTTP_AUTHORIZATION"])
        self.assertEqual(self.request(run, client=client).status_code, 409)
        token = "unrelated-controller-runner"
        RunnerIdentity.objects.create(
            name="unrelated-runner",
            token_digest=token_digest(token),
            controller_digest=token_digest(CONTROLLER_SECRET),
        )
        client = Client(
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_X_VIBERR_CONTROLLER_SECRET=CONTROLLER_SECRET,
        )
        self.assertEqual(self.request(run, client=client).status_code, 404)

    def test_import_credential_cannot_publish(self):
        run = self.review(finding(), revision=pull())
        self.settings.repository_credential = self.import_token
        self.settings.save()
        self.assertEqual(self.request(run).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "unavailable"})
        self.assertFalse(run.evidence.filter(kind=REVIEW_FEEDBACK_DISPATCH).exists())

        private = self.review(finding(), revision=pull(2))
        self.assertNotIn("feedback", private.configuration_snapshot)
        self.assertEqual(self.request(private).json(), {"status": "done"})
        self.assertFalse(
            private.evidence.filter(kind=REVIEW_FEEDBACK_DISPATCH).exists()
        )

    def test_public_status_requires_dispatch_and_cannot_be_rewritten(self):
        run = self.review(finding(), revision=pull())
        self.assertEqual(
            self.request(run, "result", outcome="posted", review_id=201).status_code,
            409,
        )
        self.assertEqual(
            self.request(run, "result", outcome="permission").json(), {"status": "done"}
        )
        self.assertEqual(self.request(run).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "permission"})

    def test_acknowledgement_closes_an_unconsumed_preparation(self):
        run = self.review(finding(), revision=pull())
        prepared = self.ready(run)
        for _ in range(2):
            ack = self.client.post(
                reverse("runner_retention_ack", args=[run.pk]),
                {
                    "claim_token": str(run.item.claim_token),
                    "finish_digest": run.finish_digest,
                },
                content_type="application/json",
            )
            self.assertEqual(ack.status_code, 200, ack.content)
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        self.assertFalse(
            run.evidence.filter(kind__startswith="review_feedback").exists()
        )

    def test_schedule_change_blocks_dispatch_after_prepare(self):
        run = self.review(finding(), revision=pull())
        prepared = self.ready(run)
        now = timezone.now()
        self.settings.schedule = RunnerSchedule.objects.create(
            name="Tomorrow",
            schedule_mode="windows",
            timezone="UTC",
            windows=[
                {"days": [(now.weekday() + 1) % 7], "start": "12:00", "end": "13:00"}
            ],
        )
        self.settings.save()
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "paused"})

    def test_publication_rotation_and_revocation_disable_further_grants(self):
        run = self.review(finding(), revision=pull())
        prepared = self.ready(run)
        self.publication.set_secret("different-publish-token")
        self.publication.save()
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "unavailable"})

        private = self.review(finding(), revision=pull(2))
        self.assertNotIn("feedback", private.configuration_snapshot)
        approve_test_project(self.project, self.settings, publish_reviews=True)
        current = self.review(finding(), revision=pull(3))
        self.publication_token = "different-publish-token"
        prepared = self.ready(current)
        self.assertEqual(self.dispatch(current, prepared).json()["status"], "send")
        self.publication.revoke()
        self.assertEqual(self.request(current).json(), {"status": "done"})
        self.assertEqual(self.outcome(current), {"outcome": "unknown"})
        self.assertTrue(current.evidence.filter(kind="review_report").exists())

    def test_dispatch_rechecks_current_revision_and_timeout(self):
        stale = self.review(finding(), revision=pull())
        prepared = self.ready(stale)
        reconcile(self.project.pk, pull(head_sha="c" * 40))
        self.assertEqual(self.dispatch(stale, prepared).json(), {"status": "done"})
        self.assertEqual(self.outcome(stale), {"outcome": "stale"})

        expired = self.review(finding())
        prepared = self.ready(expired)
        Run.objects.filter(pk=expired.pk).update(
            finished_at=timezone.now() - timedelta(minutes=16)
        )
        self.assertEqual(self.dispatch(expired, prepared).json(), {"status": "done"})
        self.assertFalse(
            expired.evidence.filter(kind__startswith="review_feedback").exists()
        )

    def test_dismissed_sensitive_finding_suppresses_entire_report(self):
        run = self.review(
            finding(),
            finding(impact="The personal account data is copied.", sensitive=True),
            revision=pull(),
        )
        [group] = active_findings(project_id=self.project.pk)
        sensitive = group["findings"][1]
        self.assertTrue(dismiss_finding(run.pk, sensitive["fingerprint"]))
        self.assertEqual(self.request(run).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "sensitive"})
        self.assertEqual(
            len(run.evidence.get(kind="review_report").payload["findings"]), 2
        )

    def test_dispatch_rechecks_dismissals_and_novel_findings(self):
        run = self.review(
            finding(),
            finding(line=13, impact="The alternate lookup loses the final entry."),
            revision=pull(),
        )
        prepared = self.ready(run)
        [group] = active_findings(project_id=self.project.pk)
        self.assertTrue(dismiss_finding(run.pk, group["findings"][0]["fingerprint"]))
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "stale"})
        self.assertFalse(run.evidence.filter(kind=REVIEW_FEEDBACK_DISPATCH).exists())

    def test_dismissing_one_finding_suppresses_alternate_evidence_for_the_same_hint(
        self,
    ):
        run = self.review(
            finding(),
            finding(evidence="The empty input appears in a different trace."),
            revision=pull(),
        )
        prepared = self.ready(run)
        [group] = active_findings(project_id=self.project.pk)
        self.assertEqual(len(group["findings"]), 2)
        self.assertTrue(dismiss_finding(run.pk, group["findings"][0]["fingerprint"]))
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "duplicate"})
        self.assertFalse(run.evidence.filter(kind=REVIEW_FEEDBACK_DISPATCH).exists())

    def test_confirmation_requires_reserved_digest_and_current_dismissals(self):
        run = self.review(finding(), revision=pull())
        prepared = self.ready(run)
        self.assertEqual(self.confirm(run, prepared).json(), {"status": "done"})
        self.assertEqual(self.dispatch(run, prepared).json()["status"], "send")
        [group] = active_findings(project_id=self.project.pk)
        self.assertTrue(dismiss_finding(run.pk, group["findings"][0]["fingerprint"]))
        self.assertEqual(self.confirm(run, prepared).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "unknown"})
        self.assertTrue(run.evidence.filter(kind=REVIEW_FEEDBACK_DISPATCH).exists())

    def test_private_and_missing_checks_withhold_all_findings(self):
        for index, entry in enumerate(
            (private_finding(), finding(check="private")), start=1
        ):
            with self.subTest(entry=entry):
                run = self.review(finding(), entry, revision=pull(index))
                self.assertEqual(self.request(run).json(), {"status": "done"})
                self.assertEqual(self.outcome(run), {"outcome": "unavailable"})

    def test_fixed_hints_preserve_different_locations_and_deduplicate_at_same_location(
        self,
    ):
        private_text = "Fictional Customer QZ has account 0342 with a balance of 14238."
        entries = [
            finding(
                line=12, evidence=private_text, sensitive=False, check="empty_input"
            ),
            finding(
                line=13, evidence=private_text, sensitive=False, check="empty_input"
            ),
            finding(
                line=13,
                evidence="This call also reaches a second consumer.",
                check="empty_input",
            ),
            finding(
                line=13,
                evidence="The error path changes the output.",
                check="error_path",
            ),
        ]
        run = self.review(*entries, revision=pull())
        [group] = active_findings(project_id=self.project.pk)
        self.assertEqual(len(group["findings"]), 3)
        body = self.dispatch(run).json()["body"]
        self.assertEqual(
            body.count(
                "Check that the code handles empty input before accessing its contents."
            ),
            2,
        )
        self.assertEqual(
            body.count(
                "Check that failure paths return an error and leave state consistent."
            ),
            1,
        )
        self.assertIn("src/example.py:12", body)
        self.assertEqual(body.count("src/example.py:13"), 2)
        for entry in entries:
            self.assertNotIn(entry["impact"], body)
            self.assertNotIn(entry["evidence"], body)
        for fragment in ("Fictional Customer QZ", "0342", "14238"):
            self.assertNotIn(fragment, body)

    def test_public_filter_rejects_possible_private_data_and_unsafe_text(self):
        for index, evidence in enumerate(
            (
                "Current output is [redacted].",
                "Contact @release-engineering.",
                "Details are at https://example.com/private.",
                "Run rm -rf /tmp/scratch.",
                "Closing the block with ``` would change the rendering.",
            ),
            start=1,
        ):
            with self.subTest(evidence=evidence):
                run = self.review(finding(evidence=evidence), revision=pull(index))
                self.assertEqual(self.request(run).json(), {"status": "done"})
                self.assertEqual(self.outcome(run), {"outcome": "sensitive"})

    def test_older_credential_material_blocks_all_public_findings(self):
        credential = self.review_credential(
            "Another runner token", "github", "token", "opaque-retired-value-x8no"
        )
        credential.set_secret("newer-opaque-value-a2ti")
        credential.save()
        Credential.all_objects.filter(pk=credential.pk).update(
            deleted_at=timezone.now()
        )
        run = self.review(
            finding(),
            finding(
                impact="Displayed value is wrong.",
                evidence="Output contains opaque-retired-value-x8no.",
            ),
            revision=pull(),
        )
        self.assertEqual(self.request(run).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "sensitive"})

    def test_same_pr_duplicate_survives_new_project_head_and_evidence_wording(self):
        original = self.review(finding(), revision=pull())
        self.assertEqual(self.dispatch(original).json()["status"], "send")
        self.project = review_project(name="Second copy", credential=self.import_token)
        approve_test_project(self.project, self.settings, publish_reviews=True)
        same_head = self.review(
            finding(impact="A different behavior regressed."), revision=pull()
        )
        self.assertEqual(self.request(same_head).json(), {"status": "done"})
        self.assertEqual(self.outcome(same_head), {"outcome": "duplicate"})
        updated = self.review(
            finding(
                line=22,
                impact="EMPTY input triggers a crash!",
                evidence="The first lookup receives no items.",
            ),
            revision=pull(head_sha="c" * 40),
        )
        self.assertEqual(self.request(updated).json(), {"status": "done"})
        self.assertEqual(self.outcome(updated), {"outcome": "duplicate"})

    def test_clean_withdrawn_and_unbound_reports_stay_private(self):
        clean = self.review(revision=pull())
        self.assertEqual(self.request(clean).json(), {"status": "done"})
        self.assertEqual(self.outcome(clean), {"outcome": "clean"})
        unbound = self.review(finding(), revision=pull(2))
        unbound.evidence.filter(kind="native_agent").update(
            payload={"successful": True, "report_digest": "0" * 64}
        )
        self.assertEqual(self.request(unbound).json(), {"status": "done"})
        self.assertEqual(self.outcome(unbound), {"outcome": "unavailable"})
        withdrawn = self.review(finding(), revision=pull(3))
        reconcile(self.project.pk)
        self.assertEqual(self.request(withdrawn).json(), {"status": "done"})
        self.assertEqual(self.outcome(withdrawn), {"outcome": "stale"})

    def test_owned_pull_stays_private_and_historic_generic_record_is_ignored(self):
        run = self.review(finding(), revision=pull())
        run.evidence.create(
            kind=REVIEW_FEEDBACK_DISPATCH,
            operation_id=uuid4(),
            payload={
                "repository_id": 99,
                "number": 1,
                "head_sha": "b" * 40,
                "fingerprints": None,
            },
        )
        prepared = self.ready(run)
        run.evidence.create(
            operation_id=uuid4(),
            kind="native_delivery",
            payload={"workspace": {"repository_id": 99}, "pull_request": {"number": 1}},
        )
        self.assertEqual(self.dispatch(run, prepared).json(), {"status": "done"})
        self.assertEqual(self.outcome(run), {"outcome": "stale"})
        self.assertFalse(
            run.evidence.filter(
                kind=REVIEW_FEEDBACK_DISPATCH,
                operation_id=uuid5(run.pk, REVIEW_FEEDBACK_DISPATCH),
            ).exists()
        )


class ReviewFeedbackRaceTests(FeedbackFixture, TransactionTestCase):
    def test_repository_cap_serializes_two_prepared_reviews(self):
        for number in (1, 2):
            run = self.review(finding(), revision=pull(number))
            self.assertEqual(self.dispatch(run).json()["status"], "send")

        reconcile(self.project.pk, pull(3), pull(4))
        runs = [self.review(finding()), self.review(finding())]
        prepared = [self.ready(run) for run in runs]
        barrier = Barrier(2, timeout=10)

        def dispatch(index):
            try:
                client = Client(**self.client.defaults)
                barrier.wait()
                response = self.dispatch(runs[index], prepared[index], client)
                return response.status_code, response.json()["status"]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as threads:
            results = list(threads.map(dispatch, range(2)))
        self.assertCountEqual(results, [(200, "send"), (200, "done")])
        self.assertEqual(
            RunEvidence.objects.filter(kind=REVIEW_FEEDBACK_DISPATCH).count(), 3
        )
        self.assertEqual(
            RunEvidence.objects.get(kind=REVIEW_FEEDBACK_RESULT).payload,
            {"outcome": "limit"},
        )
        winner = results.index((200, "send"))
        self.assertEqual(
            self.confirm(runs[winner], prepared[winner]).json(), {"status": "confirmed"}
        )
