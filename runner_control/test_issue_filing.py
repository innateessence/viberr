"""Issue filing requires a current opted-in, completed, offline-verified analysis."""

from copy import deepcopy
from datetime import UTC, timedelta
from uuid import uuid4, uuid5

from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import APISettings
from projects.models import Project
from viberr_executor.contracts import digest as byte_digest
from viberr_runner import native_contract as native
from viberr_runner.analysis_contract import probe_source
from work_queue.models import QueueItem

from .auth import token_digest
from .findings import analysis_dismissal_fingerprints
from .models import FindingDismissal, Run, RunnerIdentity, RunnerSchedule
from .retention import acknowledge, purge_run
from .services import ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT
from .settings_models import ProjectRunnerSettings, RunnerSettings
from .test_analysis_control import AnalysisEvidenceFixture
from .test_native_protocol import NativeProtocolMixin
from .test_support import approve_test_project


class FilingFixture(AnalysisEvidenceFixture):
    def filing(self, action="prepare", **changes):
        return self.post(
            "runner_issue_filing",
            **{"finish_digest": self.run.finish_digest, "action": action, **changes},
        )

    def complete(self, *, verified=True):
        self.start_agent()
        response = self.record_agent()
        self.assertEqual(response.status_code, 200, response.content)
        if verified:
            self.record_probe()
        self.terminate()
        response = self.finish()
        self.assertEqual(response.status_code, 200, response.content)
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "analyzed")

    def record_probe(self):
        archive = probe_source(self.report, self.content)
        self.run.evidence.create(
            operation_id=uuid5(self.run.pk, "analysis_probe"),
            kind="analysis_probe",
            payload={
                "source_digest": byte_digest(archive),
                "report_digest": native.digest(self.report),
            },
        )
        intent = self.prepare_validation(archive)
        intent_id = str(uuid4())
        response = self.artifact("native_intent", intent, intent_id)
        self.assertEqual(response.status_code, 200, response.content)
        self.intents.append(intent_id)
        operation = intent["data"]["operations"][0]["manifest"]["operation_id"]
        observed = NativeProtocolMixin.observed(self, operation, archive, archive)
        result = {
            "schema_version": 1,
            "intent_id": intent_id,
            "state": "passed",
            "checks": [{"id": "unittest", "receipt": native.receipt_summary(observed)}],
            **{
                key: intent["data"][key]
                for key in (
                    "run_id",
                    "tree_sha",
                    "source_digest",
                    "profile",
                    "provenance",
                )
            },
        }
        response = self.artifact("native_validation", result)
        self.assertEqual(response.status_code, 200, response.content)
        self.operations.append(observed)

    def assert_done(self, response, outcome=None):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response.json(), {"status": "done"})
        recorded = self.run.evidence.filter(kind=ISSUE_FILING_RESULT).first()
        if outcome is None:
            self.assertIsNone(recorded)
        else:
            self.assertEqual(
                recorded.operation_id, uuid5(self.run.pk, ISSUE_FILING_RESULT)
            )
            self.assertEqual(recorded.payload, {"outcome": outcome})


class PrivateFilingClaimTests(FilingFixture, TestCase):
    def test_opt_in_after_claim_does_not_authorize_filing(self):
        self.assertNotIn("filing", self.run.configuration_snapshot)
        approve_test_project(self.project, self.settings, file_issues=True)
        self.complete()
        self.assert_done(self.filing())
        self.assertFalse(self.run.evidence.filter(kind=ISSUE_FILING_DISPATCH).exists())


class SharedConnectionIssueFilingTests(FilingFixture, TestCase):
    def prepare_analysis_claim(self):
        APISettings.objects.create(github_credential=self.repository)
        self.settings.issue_credential = self.repository
        self.settings.save(update_fields=["issue_credential"])
        approve_test_project(self.project, self.settings, file_issues=True)

    def test_filing_can_use_an_explicitly_shared_connection(self):
        self.complete()
        prepared = self.filing().json()
        self.assertEqual(prepared["status"], "ready")
        self.assertEqual(prepared["token"], "analysis-publication-test-secret")
        dispatched = self.filing("dispatch", digest=prepared["digest"], actor_id=155)
        self.assertEqual(dispatched.json()["status"], "send")


class IssueFilingAPITests(FilingFixture, TestCase):
    def prepare_analysis_claim(self):
        approve_test_project(self.project, self.settings, file_issues=True)
        Project.objects.filter(pk=self.project.pk).update(
            base_branch="", github_default_branch="main"
        )
        self.project.refresh_from_db()

    def ready(self):
        response = self.filing()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        prepared = response.json()
        self.assertEqual(
            prepared,
            {
                "status": "ready",
                "repository": "example/project",
                "analysis": self.revision,
                "token": "analysis-publication-test-secret",
                "digest": prepared["digest"],
                "fingerprint": prepared["fingerprint"],
                "match": {
                    "path": "example.py",
                    "function": "average",
                    "error": "ZeroDivisionError",
                },
            },
        )
        return prepared

    def dispatch(self, prepared):
        return self.filing("dispatch", digest=prepared["digest"], actor_id=155)

    def test_trial_scope_prevents_issue_filing_and_keeps_reconciliation(self):
        self.complete()
        prepared = self.ready()
        with override_settings(VIBERR_TRIAL_SCOPE="99:1001,1002"):
            self.assert_done(self.dispatch(prepared))
            self.assertFalse(
                self.run.evidence.filter(kind=ISSUE_FILING_DISPATCH).exists()
            )
        self.assertEqual(self.dispatch(prepared).json()["status"], "send")
        with override_settings(VIBERR_TRIAL_SCOPE="99:1001,1002"):
            self.assert_done(
                self.filing("confirm", digest=prepared["digest"], actor_id=155)
            )
            self.assertEqual(self.filing().json()["status"], "reconcile")

    def test_documentation_edit_does_not_invalidate_prepared_filing(self):
        self.complete()
        prepared = self.ready()
        self.project.documentation_urls = [
            "https://docs.python.org/3/library/pathlib.html"
        ]
        self.project.save(update_fields=["documentation_urls"])
        self.assertEqual(self.dispatch(prepared).json()["status"], "send")

    def test_verified_run_keeps_private_result_and_records_one_dispatch(self):
        snapshot = self.run.configuration_snapshot
        self.assertEqual(
            snapshot["filing"],
            {
                "project_updated_at": self.project.updated_at.isoformat(),
                "credential_id": self.repository.pk,
                "secret_version": self.repository.secret_version,
                "uses_default_branch": True,
            },
        )
        self.assertNotIn("repository_credential_id", snapshot["effective"])
        self.assertNotIn(
            self.repository.pk,
            [entry["id"] for entry in snapshot["credential_references"]],
        )
        grant = self.grant(self.run, "repository")
        self.assertEqual(grant.status_code, 400, grant.content)
        self.assertEqual(
            grant.json(),
            {
                "errors": {
                    "credential": [
                        "Private analysis grants permit the implementation purpose only."
                    ]
                }
            },
        )
        self.complete()

        prepared = self.ready()
        response = self.dispatch(prepared)
        self.assertEqual(response.status_code, 200, response.content)
        send = response.json()
        self.assertEqual(set(send), {"status", "title", "body"})
        self.assertEqual(send["status"], "send")
        issue = {key: send[key] for key in ("title", "body")}
        self.assertEqual(native.digest(issue), prepared["digest"])
        self.assertEqual(
            issue["title"], "average raises ZeroDivisionError for empty input"
        )
        self.assertIn("`example.py:2`", issue["body"])
        self.assertIn(self.revision["sha"], issue["body"])
        self.assertIn("raised `ZeroDivisionError` twice", issue["body"])
        for key in ("evidence", "impact", "expected"):
            self.assertNotIn(self.report["finding"][key], issue["body"])
        self.assertNotIn(prepared["token"], str(issue))
        self.assertTrue(
            issue["body"].endswith(
                f"<!-- viberr-issue:99:{prepared['fingerprint']} -->"
            )
        )
        self.assert_done(self.dispatch(prepared))
        prepared.pop("match")
        self.assertEqual(
            self.filing().json(), {**prepared, "status": "reconcile", "actor_id": 155}
        )
        self.assert_done(
            self.filing("confirm", digest=prepared["digest"], actor_id=156)
        )
        self.assertEqual(
            self.filing("confirm", digest=prepared["digest"], actor_id=155).json(),
            {"status": "confirmed"},
        )
        self.assertEqual(
            self.filing("result", outcome="posted", issue_number=27).json(),
            {"status": "done"},
        )
        self.assertEqual(
            self.run.evidence.get(kind=ISSUE_FILING_RESULT).payload,
            {"outcome": "posted", "issue_number": 27},
        )
        self.assertEqual(
            self.run.evidence.get(kind="analysis_report").payload,
            {**self.report, "verified": True},
        )
        self.assertEqual(self.run.result_url, "")
        self.assertEqual(self.client.get("/").context["counts"]["issue"], 1)
        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        purge_run(self.run.pk, timezone.now() + timedelta(days=1000))
        for kind in (ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT):
            self.assertTrue(
                self.run.evidence.filter(
                    kind=kind, operation_id=uuid5(self.run.pk, kind)
                ).exists()
            )
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.context["counts"]["issue"], 1)
        self.assertContains(dashboard, "/issues/27")

    def test_only_controller_with_completed_proof_and_bounded_fields_can_file(self):
        for kind in (ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT):
            grant = self.artifact(kind, {})
            self.assertEqual(grant.status_code, 409, grant.content)
            collision = self.artifact("native_agent", {}, str(uuid5(self.run.pk, kind)))
            self.assertEqual(collision.status_code, 409, collision.content)
        self.complete()
        request = Client(HTTP_AUTHORIZATION=f"Bearer {self.runner_token}").post(
            reverse("runner_issue_filing", args=[self.run.pk]),
            {
                "claim_token": str(self.claim),
                "finish_digest": self.run.finish_digest,
                "action": "prepare",
            },
            content_type="application/json",
        )
        self.assertEqual(request.status_code, 409)
        for changed in ({"finish_digest": "d" * 64}, {"claim_token": str(uuid4())}):
            self.assertEqual(self.filing(**changed).status_code, 409)
        self.assertEqual(self.filing(issue_number=27).status_code, 400)
        self.assertEqual(
            self.filing("result", outcome="posted", issue_number=True).status_code, 400
        )
        self.assertEqual(
            self.filing("result", outcome="posted", issue_number=27).status_code, 409
        )
        self.assertFalse(
            self.run.evidence.filter(
                kind__in=[ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT]
            ).exists()
        )

    def test_clean_report_has_a_private_only_receipt(self):
        self.report = {"finding": None}
        self.complete(verified=False)
        self.assert_done(self.filing(), "clean")

    def test_unverified_report_has_a_private_only_receipt(self):
        self.complete(verified=False)
        self.assert_done(self.filing(), "unverified")

    def test_checks_retired_credential_material_in_unused_prose(self):
        unused = self.review_credential(
            "Former token", "github", "token", 'retired-filing-"fixture-value"'
        )
        self.report["finding"][
            "expected"
        ] = 'Consider retired-filing-"fixture-value" in the error handling.'
        unused.set_secret("current-filing-fixture-value")
        unused.save()
        self.complete()
        self.assert_done(self.filing(), "sensitive")

    def test_rejects_missing_or_modified_verification(self):
        self.complete()
        for kind, change in (
            ("native_agent", lambda p: p["receipt"].update(export_digest="e" * 64)),
            (
                "native_validation",
                lambda p: p["checks"][0]["receipt"].pop("execution_identity"),
            ),
            ("analysis_probe", lambda p: p.update(report_digest="e" * 64)),
            (
                "analysis_report",
                lambda p: p["finding"].update(impact="Edited after completion."),
            ),
        ):
            with self.subTest(kind=kind), transaction.atomic():
                entry = self.run.evidence.get(kind=kind)
                payload = deepcopy(entry.payload)
                change(payload)
                self.run.evidence.filter(pk=entry.pk).update(payload=payload)
                self.assert_done(self.filing(), "unavailable")
                self.assertFalse(
                    self.run.evidence.filter(kind=ISSUE_FILING_DISPATCH).exists()
                )
                transaction.set_rollback(True)

    def test_late_pause_persists_unknown_and_prevents_reissuing_a_grant(self):
        self.complete()
        prepared = self.ready()
        self.assertEqual(self.dispatch(prepared).json()["status"], "send")
        self.set_pause(True)
        self.assert_done(
            self.filing("confirm", digest=prepared["digest"], actor_id=155), "unknown"
        )
        self.set_pause(False)
        self.assertEqual(self.filing().json(), {"status": "done"})
        self.assertEqual(
            self.run.evidence.filter(kind=ISSUE_FILING_DISPATCH).count(), 1
        )

    def test_selecting_publisher_for_import_requires_fresh_approval(self):
        self.complete()
        APISettings.objects.create(github_credential=self.repository)
        self.assert_done(self.filing(), "unavailable")

    def test_import_credential_with_identical_material_receives_no_grant(self):
        self.complete()
        import_copy = self.review_credential(
            "Import copy", "github", "token", "analysis-publication-test-secret"
        )
        APISettings.objects.create(github_credential=import_copy)
        self.assert_done(self.filing(), "unavailable")

    def test_issue_read_override_for_another_repository_cannot_share_publication_material(
        self,
    ):
        self.complete()
        read_copy = self.review_credential(
            "Issue read copy", "github", "token", "analysis-publication-test-secret"
        )
        other = Project.objects.create(
            name="Other upstream",
            repository_url="https://github.com/example/other",
            github_repository_id=100,
            github_owner_id=self.revision["owner_id"],
            monitored=True,
            fix_issues=True,
        )
        ProjectRunnerSettings.objects.create(
            project=other,
            overrides={
                "issue_credential_id": {"mode": "replace", "value": read_copy.pk}
            },
        )
        self.assert_done(self.filing(), "unavailable")

    def test_import_credential_on_unsynchronized_alias_cannot_publish(self):
        self.complete()
        Project.objects.create(
            name="Unsynchronized alias",
            repository_url="https://github.com/EXAMPLE/PROJECT",
            credential=self.repository,
            monitored=True,
            fix_issues=True,
        )
        self.assert_done(self.filing(), "unavailable")

    def test_selecting_publisher_as_another_runners_reader_requires_fresh_approval(
        self,
    ):
        self.complete()
        other = RunnerIdentity.objects.create(
            name="Other runner", token_digest=token_digest("other-runner-test-token")
        )
        RunnerSettings.objects.create(
            name="Other runner defaults",
            identity=other,
            issue_credential=self.repository,
        )
        self.assert_done(self.filing(), "unavailable")

    def test_current_credential_must_not_be_revoked(self):
        self.complete()
        self.repository.revoke()
        self.assert_done(self.filing(), "unavailable")

    def test_opt_out_and_back_in_invalidates_old_launch_authority(self):
        self.complete()
        for choice in (False, True):
            self.project.file_issues = choice
            self.project.save(update_fields=["file_issues"])
        self.assert_done(self.filing(), "stale")

    def test_results_outside_the_dispatch_window_do_not_receive_grants(self):
        self.complete()
        Run.objects.filter(pk=self.run.pk).update(
            finished_at=timezone.now() - timedelta(minutes=16)
        )
        self.assert_done(self.filing())

    def test_leaving_the_authorized_schedule_between_prepare_and_dispatch_blocks_filing(
        self,
    ):
        self.complete()
        prepared = self.ready()
        tomorrow = (timezone.now().astimezone(UTC).weekday() + 1) % 7
        self.settings.schedule = RunnerSchedule.objects.create(
            name="Tomorrow only",
            schedule_mode="windows",
            windows=[{"days": [tomorrow], "start": "12:00", "end": "13:00"}],
        )
        self.settings.save(update_fields=["schedule"])
        self.assert_done(self.dispatch(prepared), "paused")
        self.assertFalse(self.run.evidence.filter(kind=ISSUE_FILING_DISPATCH).exists())

    def test_dismissal_by_another_project_for_same_repository_blocks_filing(self):
        self.complete()
        alias = Project.objects.create(
            name="Alias", repository_url="https://github.com/EXAMPLE/PROJECT"
        )
        item = QueueItem.objects.create(
            project=alias,
            source=QueueItem.Source.ANALYSIS,
            title="Analysis",
            github_repository_id=self.revision["repository_id"],
            source_metadata=self.revision,
        )
        finding = {**self.report["finding"], "probe": None}
        fingerprint = analysis_dismissal_fingerprints(finding, record=True)[0]
        FindingDismissal.objects.create(item=item, fingerprint=fingerprint)
        self.assert_done(self.filing(), "dismissed")

    def test_repository_limit_and_dispatched_fingerprint_survive_other_projects(self):
        self.complete()
        prepared = self.ready()
        alias = Project.objects.create(
            name="Alias", repository_url="https://github.com/EXAMPLE/PROJECT"
        )
        item = QueueItem.objects.create(
            project=alias, source=QueueItem.Source.ANALYSIS, title="Analysis"
        )
        run = Run.objects.create(
            runner=self.runner,
            item=item,
            state=Run.State.COMPLETED,
            native_outcome="analyzed",
            configuration_snapshot=self.run.configuration_snapshot,
        )
        receipt = run.evidence.create(
            kind=ISSUE_FILING_DISPATCH,
            operation_id=uuid5(run.pk, ISSUE_FILING_DISPATCH),
            payload={
                "repository_id": self.revision["repository_id"],
                "fingerprint": "e" * 64,
            },
        )
        with transaction.atomic():
            self.assert_done(self.dispatch(prepared), "limit")
            transaction.set_rollback(True)
        run.evidence.filter(pk=receipt.pk).update(
            created_at=timezone.now() - timedelta(hours=25),
            payload={
                "repository_id": self.revision["repository_id"],
                "fingerprint": prepared["fingerprint"],
            },
        )
        self.assert_done(self.dispatch(prepared), "duplicate")
