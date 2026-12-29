import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote, urlsplit
from uuid import uuid5

from django.test import TestCase

from credentials.models import APISettings, RunnerPreflightGrant
from projects.models import ValidationChecks
from viberr_executor.artifacts import digest, unpack
from viberr_executor.contracts import canonical
from viberr_runner.analysis_contract import ANALYSIS_PROMPT
from viberr_runner.client import AmbiguousRequest
from viberr_runner.controller import Controller
from viberr_runner.journal import Journal
from viberr_runner.maintenance import Maintenance
from viberr_runner.native_contract import digest as evidence_digest
from viberr_runner.test_factory_spec_sessions import RoleExecutor
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem
from work_queue.services import enqueue_item
from work_queue.tasks import import_auto_issues

from .models import Run
from .test_review_claims import ReviewClaimFixture
from .test_review_integration import ReviewRunnerClient, ReviewWorker, github_blob


REPOSITORY = "/repositories/99"
BASE_BRANCH = "release/stable"
BRANCH_URL = f"{REPOSITORY}/branches/{quote(BASE_BRANCH, safe='')}"
BASE_SHA = "a" * 40
TREE_SHA = "b" * 40
PATH = "metrics.py"
CONTENT = b"def average(values):\n    return sum(values) / len(values)\n"
PUBLICATION_TOKEN = "analysis-unused-publication-fixture"
CRASH = {
    "finding": {
        "kind": "crash",
        "path": PATH,
        "line": 2,
        "impact": "Computing the average of an empty input interrupts the caller.",
        "evidence": "The function divides by the number of input values.",
        "expected": "Handle empty input without an unexpected exception.",
        "sensitive": False,
        "probe": {
            "function": "average",
            "control": [[1, 2]],
            "args": [[]],
            "error": "ZeroDivisionError",
        },
    }
}
OPTIMIZATION = {
    "finding": {
        "kind": "optimization",
        "path": PATH,
        "line": 2,
        "impact": "Computing the same aggregate repeatedly could slow the caller.",
        "evidence": "Each call sums all values in its input.",
        "expected": "Reduce repeated computation when inputs are unchanged.",
        "sensitive": False,
        "probe": None,
    }
}


class InterruptedAfterProbe(BaseException):
    """Simulate restart after the app registers the probe archive."""


class AnalysisWorker(ReviewWorker):
    def __init__(self, credential_id):
        super().__init__(credential_id)
        self.stdlib = self.profile.for_recipe(ValidationChecks.STDLIB)
        [self.probe_profile] = self.stdlib.executor_profiles()
        self.profiles.append(self.probe_profile)
        self.profiles.remove(self.role_profiles.pop("intake"))
        self.results["reviewer-code"] = deepcopy(CRASH)

    def start(self, operation):
        if self.manifests[operation]["profile_id"] == self.probe_profile.profile_id:
            return RoleExecutor.start(self, operation)
        return super().start(operation)


class AnalysisIntegrationFixture(ReviewClaimFixture):
    make_review_item = False

    def setUp(self):
        super().setUp()
        self.runner.controller_digest = ""
        self.runner.save(update_fields=["controller_digest"])
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": self.import_token}
        )
        self.project.credential = None
        self.project.base_branch = BASE_BRANCH
        self.project.review_prs = False
        self.project.analyze_project = True
        self.project.validation_profile = ValidationChecks.STDLIB
        self.project.save(
            update_fields=[
                "credential",
                "base_branch",
                "review_prs",
                "analyze_project",
                "validation_profile",
            ]
        )
        repository = self.review_credential(
            "Publication", "github", "token", PUBLICATION_TOKEN
        )
        self.settings.repository_credential = repository
        self.settings.save(update_fields=["repository_credential"])
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=repository)
        self.worker = AnalysisWorker(self.login.pk)
        self.requests = []
        self.source_reads = []
        self.tip = BASE_SHA
        self.blob = github_blob(CONTENT)
        self.blob_url = f"{REPOSITORY}/git/blobs/{self.blob['sha']}"
        self.tree_url = f"{REPOSITORY}/git/trees/{TREE_SHA}?recursive=1"
        self.root = Path(self.enterContext(TemporaryDirectory())) / "runner"
        self.enterContext(
            patch("work_queue.github.github_read", side_effect=self.discovery_read)
        )
        self.source_transport = self.enterContext(
            patch(
                "runner_control.analysis_source.github_read",
                side_effect=self.source_read,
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
        self.github_delivery = self.enterContext(
            patch(
                "viberr_runner.delivery.GitHubDeliveryClient.request",
                autospec=True,
                side_effect=AssertionError(
                    "Analysis attempted a runner GitHub request."
                ),
            )
        )
        self.enterContext(
            patch(
                "viberr_runner.processes.subprocess.Popen",
                side_effect=AssertionError("Analysis started a local process."),
            )
        )

    def github_response(self, url):
        repository_url = self.project.repository_url.removesuffix(".git")
        if url in {REPOSITORY, f"/repos{urlsplit(repository_url).path}"}:
            return {
                "id": 99,
                "owner": {"id": 42},
                "html_url": repository_url,
                "default_branch": "main",
            }
        if url == BRANCH_URL:
            return {
                "name": BASE_BRANCH,
                "commit": {"sha": self.tip, "commit": {"tree": {"sha": TREE_SHA}}},
            }
        if url == self.tree_url:
            return {
                "sha": TREE_SHA,
                "truncated": False,
                "tree": [
                    {
                        "path": PATH,
                        "type": "blob",
                        "mode": "100644",
                        "sha": self.blob["sha"],
                        "size": len(CONTENT),
                    }
                ],
            }
        self.assertEqual(url, self.blob_url)
        return deepcopy(self.blob)

    def discovery_read(self, url, token, **kwargs):
        self.assertEqual(token, self.import_token.get_secret()["secret"])
        self.assertNotIn("/git/", url)
        return self.github_response(url), {}

    def source_read(self, url, token, **kwargs):
        self.assertEqual(token, self.issue.get_secret()["secret"])
        self.assertTrue(url == REPOSITORY or url.startswith(f"{REPOSITORY}/"), url)
        self.source_reads.append(url)
        return self.github_response(url), {}

    def discover(self):
        result = import_auto_issues(scheduled=True)
        self.assertEqual((result["projects"], result["failed"]), (1, 0))
        item = QueueItem.objects.get(
            project=self.project, source=QueueItem.Source.ANALYSIS
        )
        self.assertEqual(item.priority, QueueItem.Priority.LOW)
        return item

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
            if controller.cycle(state, controller.probe(state)) == target:
                return
        self.fail(
            f"Controller did not reach {target}. {state.get('native_readiness_error', '')}"
        )

    def completed_scan(self, item):
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")
        return Run.objects.get(item=item, state=Run.State.COMPLETED)

    def requests_to(self, suffix):
        return [
            payload
            for method, path, payload, _ in self.requests
            if method == "POST" and path.endswith(suffix)
        ]

    def started_profiles(self):
        return [
            self.worker.manifests[operation]["profile_id"]
            for operation in self.worker.started
        ]

    def assert_private_run(self, run):
        self.assertIsNone(run.active_slot)
        self.assertEqual(run.result_url, "")
        self.assertFalse(run.contexts.exists())
        self.assertFalse(run.plans.exists())
        self.assertFalse(run.factory_artifacts.exists())
        self.assertFalse((self.root / "workspaces" / str(run.pk) / "checkout").exists())
        self.assertEqual(
            {
                reference["id"]
                for reference in run.configuration_snapshot["credential_references"]
            },
            {self.login.pk, self.issue.pk},
        )
        self.assertFalse(
            run.evidence.filter(
                kind__in={"native_workspace", "native_delivery", "verified_delivery"}
            ).exists()
        )
        self.assertEqual(self.requests_to("/feedback/"), [])
        grants = self.requests_to("/secrets/")
        self.assertTrue(grants)
        for grant in grants:
            if grant["scope"] == "preflight":
                self.assertEqual(
                    (grant["backend"], grant["credential_id"]), ("codex", self.login.pk)
                )
            else:
                self.assertEqual(grant["purpose"], "implementation")

    def assert_report(self, run, report, *, verified):
        self.assertEqual(run.result_status, QueueItem.Status.SUCCEEDED)
        self.assertEqual(run.native_outcome, "analyzed")
        evidence = run.evidence.get(kind="analysis_report")
        self.assertEqual(evidence.operation_id, uuid5(run.pk, "analysis_report"))
        self.assertEqual(evidence.payload, {**report, "verified": verified})
        self.assertEqual(
            run.evidence.get(kind="native_agent").payload["report_digest"],
            evidence_digest(report),
        )
        [finish] = self.requests_to("/finish/")
        self.assertEqual(finish["analysis_report"], report)
        self.assertNotIn("verified", finish)
        self.assert_private_run(run)


class AnalysisIntegrationTests(AnalysisIntegrationFixture, TestCase):
    def test_scheduled_crash_is_verified_and_committed_finish_recovers(self):
        self.project.documentation_urls = [
            "https://docs.python.org/3/library/pathlib.html"
        ]
        self.project.save(update_fields=["documentation_urls"])
        old_task = enqueue_item(
            project=self.project,
            title="Existing coding task",
            priority=QueueItem.Priority.HIGH,
        )
        item = self.discover()

        def lose_finish(method, path, payload):
            if method == "POST" and path.endswith("/finish/"):
                raise AmbiguousRequest("Fixture lost the committed finish response.")

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = lose_finish
            with self.assertRaises(AmbiguousRequest):
                self.advance(controller, state, "completed")
            self.assertNotIn("return sum(values)", journal.path.read_text())
            self.assertNotIn(PUBLICATION_TOKEN, journal.path.read_text())

        run = Run.objects.get(item=item, state=Run.State.COMPLETED)
        self.assert_report(run, CRASH, verified=True)
        [claim] = self.requests_to("/runs/claim/")
        self.assertEqual(claim["item_id"], item.pk)
        self.assertEqual(claim["profile_id"], self.settings.pk)
        self.assertIs(claim["manual_only"], True)
        candidate_queries = [
            query
            for _, path, _, query in self.requests
            if path.endswith("/candidates/")
        ]
        self.assertTrue(candidate_queries)
        self.assertTrue(
            all(query.get("manual_only") == "true" for query in candidate_queries)
        )
        old_task.refresh_from_db()
        self.assertEqual(old_task.status, QueueItem.Status.QUEUED)
        self.assertFalse(Run.objects.filter(item=old_task).exists())
        self.assertEqual(run.source_snapshot, item.source_metadata)
        self.assertEqual(run.item.source_snapshot, run.source_snapshot)
        self.assertEqual(run.configuration_snapshot["analysis"], run.source_snapshot)
        self.assertNotIn("documentation_urls", run.configuration_snapshot)
        self.assertEqual(run.source_snapshot["branch"], BASE_BRANCH)
        self.assertEqual(run.source_snapshot["sha"], BASE_SHA)

        reviewer_profile = self.worker.role_profiles["reviewer-code"].profile_id
        self.assertEqual(
            self.started_profiles(),
            [
                self.worker.agent.profile_id,
                reviewer_profile,
                self.worker.probe_profile.profile_id,
            ],
        )
        _, reviewer, probe = [
            self.worker.manifests[operation] for operation in self.worker.started
        ]
        source = unpack(self.worker.artifacts[reviewer["source_digest"]])
        self.assertEqual(set(source), {"analysis.json"})
        self.assertEqual(
            json.loads(source["analysis.json"][1]),
            {
                "analysis": run.source_snapshot,
                "files": [
                    {"path": PATH, "sha": self.blob["sha"], "content": CONTENT.decode()}
                ],
            },
        )
        context = json.loads(self.worker.artifacts[reviewer["context_digest"]])
        self.assertEqual(context["prompt"], ANALYSIS_PROMPT)
        self.assertIs(context["private_analysis"], True)
        self.assertEqual(context["model"], self.settings.implementation_model)
        recorded_source = run.evidence.get(kind="analysis_input").payload
        self.assertEqual(recorded_source["source_digest"], reviewer["source_digest"])
        self.assertEqual(
            recorded_source["files"], {PATH: {"sha": self.blob["sha"], "lines": 2}}
        )

        archive = self.worker.artifacts[probe["source_digest"]]
        files = unpack(archive)
        self.assertEqual(
            set(files),
            {"subject.txt", "probe.json", "tests/test_viberr_probe.py"},
        )
        self.assertEqual(files["subject.txt"][1], CONTENT)
        self.assertEqual(
            files["probe.json"][1],
            canonical(
                {
                    "path": PATH,
                    "line": 2,
                    "function": "average",
                    "control": [[1, 2]],
                    "args": [[]],
                    "error": "ZeroDivisionError",
                }
            ),
        )
        self.assertEqual(probe["network_hosts"], [])
        self.assertEqual(
            probe["operation_id"],
            str(uuid5(uuid5(run.pk, "analysis-probe"), "unittest")),
        )
        registered = run.evidence.get(kind="analysis_probe").payload
        self.assertEqual(registered["report_digest"], evidence_digest(CRASH))
        self.assertEqual(registered["source_digest"], digest(archive))
        validation = run.evidence.get(kind="native_validation").payload
        self.assertEqual(validation["state"], "passed")
        self.assertEqual(validation["source_digest"], registered["source_digest"])
        self.assertEqual(validation["tree_sha"], registered["source_digest"])
        self.assertEqual(
            validation["profile"]["profile_id"], self.worker.stdlib.profile_id
        )
        self.assertIn(self.tree_url, self.source_reads)
        self.assertGreaterEqual(self.source_reads.count(self.blob_url), 2)
        self.assertNotIn(
            "return sum(values)",
            json.dumps(list(run.evidence.values_list("payload", flat=True))),
        )

        reads = list(self.source_reads)
        self.tip = "c" * 40
        with Journal(self.root) as journal:
            restarted, state = self.controller(journal)
            self.advance(restarted, state, "completed")
            self.assertNotIn("run", state)
        self.assertEqual(self.source_reads, reads)
        self.assertEqual(len(self.worker.started), 3)
        self.assertEqual(Run.objects.filter(item=item).count(), 1)
        self.assertIsNotNone(run.retention.reporting_acknowledged_at)

    def test_temporary_probe_read_failure_retries_with_the_original_model_result(self):
        item = self.discover()

        def fail_first_probe_blob(url, token, **kwargs):
            response = self.source_read(url, token, **kwargs)
            if url == self.blob_url and self.source_reads.count(self.blob_url) == 2:
                raise GitHubAPIError("Temporary fixture GitHub failure.")
            return response

        self.source_transport.side_effect = fail_first_probe_blob
        now = 100
        clock = SimpleNamespace(time=lambda: now)
        with (
            Journal(self.root) as journal,
            patch("viberr_runner.native_reads.time", clock),
        ):
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")

            run = Run.objects.get(item=item, state=Run.State.ACTIVE)
            agent = run.evidence.get(kind="native_agent")
            self.assertEqual(agent.payload["report_digest"], evidence_digest(CRASH))
            self.assertFalse(
                run.evidence.filter(
                    kind__in={"analysis_probe", "native_validation", "analysis_report"}
                ).exists()
            )
            original_starts = list(self.worker.started)
            self.assertEqual(len(original_starts), 2)
            self.assertEqual(self.source_reads.count(self.blob_url), 2)
            self.assertEqual(controller.cycle(state, controller.probe(state)), "wait")
            self.assertEqual(self.source_reads.count(self.blob_url), 2)
            self.assertEqual(self.worker.started, original_starts)
            self.assertEqual(self.requests_to("/finish/"), [])

            now = 101
            self.advance(controller, state, "completed")

        run.refresh_from_db()
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assert_report(run, CRASH, verified=True)
        self.assertEqual(
            run.evidence.get(kind="native_agent").operation_id, agent.operation_id
        )
        self.assertEqual(self.source_reads.count(self.blob_url), 3)
        self.assertEqual(self.worker.started[:-1], original_starts)
        self.assertEqual(
            self.started_profiles()[-1], self.worker.probe_profile.profile_id
        )
        self.assertEqual(Run.objects.filter(item=item).count(), 1)

    def test_global_pause_during_blob_read_holds_the_original_claim_until_resumed(self):
        item = self.discover()

        def pause_during_first_three_blob_reads(url, token, **kwargs):
            response = self.source_read(url, token, **kwargs)
            if url == self.blob_url and self.source_reads.count(self.blob_url) <= 3:
                self.settings.paused = True
                self.settings.save(update_fields=["paused"])
            return response

        self.source_transport.side_effect = pause_during_first_three_blob_reads
        now = 100
        clock = SimpleNamespace(time=lambda: now)
        with (
            Journal(self.root) as journal,
            patch("viberr_runner.native_reads.time", clock),
        ):
            controller, state = self.controller(journal)
            self.advance(controller, state, "claimed")
            run = Run.objects.get(item=item, state=Run.State.ACTIVE)
            for blob_reads in range(1, 4):
                self.assertEqual(
                    controller.cycle(state, controller.probe(state)), "wait"
                )
                self.assertEqual(self.source_reads.count(self.blob_url), blob_reads)
                reads = list(self.source_reads)

                now += 2
                for _ in range(2):
                    self.assertEqual(
                        controller.cycle(state, controller.probe(state)), "wait"
                    )
                run.refresh_from_db()
                self.assertEqual(run.state, Run.State.ACTIVE)
                self.assertEqual(self.source_reads, reads)
                self.assertFalse(run.evidence.exists())
                self.assertEqual(
                    self.started_profiles(), [self.worker.agent.profile_id]
                )
                self.assertEqual(self.requests_to("/finish/"), [])

                self.settings.paused = False
                self.settings.save(update_fields=["paused"])

            self.advance(controller, state, "completed")

        run.refresh_from_db()
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assert_report(run, CRASH, verified=True)
        source_requests = [
            payload
            for payload in self.requests_to("/analysis/source/")
            if payload["mode"] == "source"
        ]
        self.assertEqual(source_requests, [source_requests[0]] * 4)
        self.assertEqual(Run.objects.filter(item=item).count(), 1)

    def test_failed_probe_leaves_crash_unverified(self):
        self.worker.validation_failures = 1
        run = self.completed_scan(self.discover())
        self.assert_report(run, CRASH, verified=False)
        validation = run.evidence.get(kind="native_validation").payload
        self.assertEqual(validation["state"], "failed")
        self.assertEqual(
            self.started_profiles().count(self.worker.probe_profile.profile_id), 1
        )

    def test_unmeasured_optimization_has_no_probe_or_verified_report(self):
        self.worker.results["reviewer-code"] = deepcopy(OPTIMIZATION)
        run = self.completed_scan(self.discover())
        self.assert_report(run, OPTIMIZATION, verified=False)
        self.assert_no_probe(run)

    def test_clean_scan_finishes_without_probe(self):
        clean = {"finding": None}
        self.worker.results["reviewer-code"] = clean
        run = self.completed_scan(self.discover())
        self.assert_report(run, clean, verified=False)
        self.assert_no_probe(run)

    def assert_no_probe(self, run):
        self.assertFalse(
            run.evidence.filter(
                kind__in={"analysis_probe", "native_validation"}
            ).exists()
        )
        self.assertNotIn(self.worker.probe_profile.profile_id, self.started_profiles())
        self.assertNotIn(
            "probe",
            [payload["mode"] for payload in self.requests_to("/analysis/source/")],
        )

    def test_changed_base_after_passing_probe_blocks_report(self):
        item = self.discover()

        def replace_tip(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/artifacts/")
                and payload["kind"] == "native_validation"
            ):
                self.tip = "c" * 40

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = replace_tip
            self.advance(controller, state, "completed")

        run = Run.objects.get(item=item, state=Run.State.COMPLETED)
        self.assertEqual(run.source_snapshot["sha"], BASE_SHA)
        self.assertEqual(
            run.evidence.get(kind="native_validation").payload["state"], "passed"
        )
        self.assertIn(run.native_outcome, {"failed", "canceled"})
        self.assertFalse(run.evidence.filter(kind="analysis_report").exists())
        self.assert_private_run(run)

    def test_restart_with_revoked_analysis_cannot_start_registered_probe(self):
        item = self.discover()

        def stop_after_registration(method, path, payload):
            if (
                method == "POST"
                and path.endswith("/analysis/source/")
                and payload["mode"] == "probe"
            ):
                raise InterruptedAfterProbe

        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            controller.client.after_response = stop_after_registration
            with self.assertRaises(InterruptedAfterProbe):
                self.advance(controller, state, "completed")

        run = Run.objects.get(item=item, state=Run.State.ACTIVE)
        self.assertTrue(run.evidence.filter(kind="analysis_probe").exists())
        self.project.analyze_project = False
        self.project.save(update_fields=["analyze_project"])
        with Journal(self.root) as journal:
            controller, state = self.controller(journal)
            self.advance(controller, state, "completed")

        run.refresh_from_db()
        self.assertEqual(run.state, Run.State.COMPLETED)
        self.assertIn(run.native_outcome, {"failed", "canceled"})
        self.assertFalse(
            run.evidence.filter(
                kind__in={"analysis_report", "native_validation"}
            ).exists()
        )
        self.assertEqual(
            self.started_profiles(),
            [
                self.worker.agent.profile_id,
                self.worker.role_profiles["reviewer-code"].profile_id,
            ],
        )
        self.assertTrue(run.evidence.filter(kind="native_termination").exists())
        self.assertEqual(Run.objects.filter(item=item).count(), 1)
        self.assert_private_run(run)
