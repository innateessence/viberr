from copy import deepcopy
from dataclasses import asdict, replace
import json
import shutil
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from vibearr_runner.test_native_delivery import GitHub, Transport
from vibearr_runner import test_native_lifecycle as lifecycle_fixture
from credentials.test_models import TEST_KEY
from projects.models import Project
from vibearr_runner.client import (
    APIError,
    AmbiguousRequest,
    ConflictError,
    NotFoundError,
)
from vibearr_runner.native_delivery import NativeDelivery
from vibearr_runner.delivery import SupervisorGit
from vibearr_runner import processes
from vibearr_runner.native_lifecycle import NativeLifecycle
from vibearr_runner.recovery import ReconciliationRequired
from vibearr_runner.workspaces import git
from work_queue.models import MergeEvidence

from .api import response_data
from .models import Run
from .publication_observations import observe_run
from .test_factory_delivery import Provider
from .test_native_protocol import NativeProtocolMixin
from .test_support import claim_hints


class APIBridge:
    def __init__(self, client):
        self.client = client

    def request(self, method, path, payload=None):
        response = self.client.generic(
            method,
            path,
            data=json.dumps(payload) if payload else "",
            content_type="application/json",
        )
        if response.status_code != 200:
            error = {404: NotFoundError, 409: ConflictError}.get(
                response.status_code, APIError
            )
            raise error(str(response.json()))
        return response.json()

    def reconcile(self, identity):
        return self.request("GET", f"/api/v1/runner/runs/{identity}/")


class NativeSupervisionFixture(NativeProtocolMixin):
    def setUp(self):
        super().setUp()
        self.supervision_run_id = str(self.run.pk)
        lifecycle_fixture.NativeLifecycleTests.setUp(self)
        branch = self.item.branch_name
        git(["branch", "-m", branch], self.workspace.checkout)
        self.workspace = replace(
            self.workspace,
            repository_url=self.item.repository_url,
            branch_name=branch,
            requested_base_branch=self.item.base_branch,
            resolved_base_branch="main",
        )
        self.state["run"] = response_data(self.run, include_claim=True)
        self.state["runner_id"] = self.runner.pk
        self.host.client = APIBridge(self.client)
        self.host.workspaces.prepare = lambda *args, **kwargs: self.workspace
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.item.repository_url,
            "default_branch": "main",
        }
        repository = patch(
            "work_queue.github.repository_metadata", return_value=observation
        )
        repository.start()
        self.addCleanup(repository.stop)
        open_pulls = patch("work_queue.github.github_read", return_value=([], {}))
        open_pulls.start()
        self.addCleanup(open_pulls.stop)
        native_repository = patch(
            "vibearr_runner.native_github.NativeGitHub.repository",
            return_value=(
                {
                    **observation,
                    "repository": self.item.repository_url.removeprefix(
                        "https://github.com/"
                    ).removesuffix(".git"),
                },
                {},
            ),
        )
        native_repository.start()
        self.addCleanup(native_repository.stop)
        self.journal.save(self.state)

    def engine(self):
        return NativeLifecycle(
            self.host, executor=self.executor, validation_profile=self.profile
        )

    def run_to(self, phase):
        for _ in range(50):
            if self.state.get("native", {}).get("phase") == phase:
                return
            self.engine().step(self.state)
        self.fail("Native supervisor did not reach " + phase)


@skipUnless(
    shutil.which("git"),
    "Native supervisor integration requires the runner Git boundary",
)
@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class NativeSupervisionTests(NativeSupervisionFixture, TestCase):
    def publication_clients(self):
        github, transport = GitHub(), Transport()
        github.base_revision = self.state["native"]["candidate"]["workspace"][
            "base_revision"
        ]
        github.repository_name = self.item.repository_url.removeprefix(
            "https://github.com/"
        ).removesuffix(".git")
        github.repository_id = 123
        github.owner_id = 456
        github.transport = transport
        return github, transport

    def test_supervisor_receipts_finish_through_real_machine_api(self):
        self.run_to("delivery")
        github, transport = self.publication_clients()
        with patch.object(NativeDelivery, "clients", return_value=(github, transport)):
            for _ in range(4):
                self.state = self.journal.load()
                result = self.engine().step(self.state)
            self.assertEqual(result, "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.result_status, "succeeded")
        self.assertEqual(self.run.native_outcome, "delivered")
        self.assertEqual(github.creates, 1)
        self.assertEqual(self.run.evidence.filter(kind="verified_delivery").count(), 1)
        response = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Native session")
        self.assertNotContains(response, "Every command still requires")

    def test_dashboard_counts_the_one_pull_confirmed_after_lost_provider_response(self):
        self.run_to("delivery")
        github, transport = self.publication_clients()
        github.lose_create = True
        starts = list(self.executor.started)
        with (
            patch.object(NativeDelivery, "clients", return_value=(github, transport)),
            patch.object(github, "request", wraps=github.request) as requests,
        ):
            with self.assertRaises(ReconciliationRequired):
                for _ in range(4):
                    self.state = self.journal.load()
                    self.engine().step(self.state)
            self.assertEqual(github.creates, 1)
            dashboard = self.client.get("/")
            self.assertEqual(dashboard.context["counts"]["pr"], 0)
            self.assertContains(dashboard, "Pull request publication is unconfirmed.")

            for _ in range(4):
                self.state = self.journal.load()
                if self.engine().step(self.state) == "reporting_pending":
                    break
            else:
                self.fail("Publication did not reconcile")
            self.state = self.journal.load()
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
            self.assertEqual(
                [
                    call.args[:2]
                    for call in requests.call_args_list
                    if call.args[0] != "GET"
                ],
                [("POST", f"/repos/{github.repository_name}/pulls")],
            )

        self.assertEqual(self.executor.started, starts)
        self.assertEqual(transport.pushes, 1)
        self.assertFalse(MergeEvidence.objects.exists())
        self.assertEqual(self.run.evidence.filter(kind="verified_delivery").count(), 1)
        pull = github.raw_pull()
        self.assertEqual(pull["state"], "open")
        for period in ("24h", "7d", "30d"):
            with self.subTest(period=period):
                dashboard = self.client.get("/", {"period": period})
                self.assertEqual(dict(dashboard.context["counts"]), {"pr": 1})
                self.assertContains(dashboard, pull["html_url"])
                self.assertNotContains(
                    dashboard, "Pull request publication is unconfirmed."
                )

    def test_supervisor_updates_the_previous_tested_pull_through_machine_api(self):
        self.run_to("delivery")
        github, transport = self.publication_clients()
        with patch.object(NativeDelivery, "clients", return_value=(github, transport)):
            for _ in range(4):
                self.engine().step(self.state)
        prior = self.run.evidence.get(kind="verified_delivery").payload
        self.assertEqual(github.creates, 1)
        workspace = prior["workspace"]
        pull = prior["delivery"]["pull_request"]
        Project.objects.filter(pk=self.project.pk).update(
            monitored=True, fix_issues=True
        )
        provider = Provider(workspace, pull)
        provider.raw.update(
            draft=False,
            url=f"https://api.github.com/repos/{workspace['repository']}/pulls/{pull['number']}",
        )
        provider.raw["base"]["sha"] = workspace["base_revision"]
        for side in ("base", "head"):
            provider.raw[side]["repo"]["owner"] = {"id": provider.owner_id}
        event = {"kind": "review", "id": 22, "attempt": 1, "digest": "9" * 64}
        diagnostic = "Adjust the answer and keep the check passing."
        with (
            patch(
                "runner_control.publication_observations.MergeGitHub",
                return_value=provider,
            ),
            patch(
                "runner_control.publication_observations.feedback_events",
                return_value=[(event, diagnostic)],
            ),
        ):
            self.assertEqual(observe_run(self.run.pk)["status"], "awaiting_review")
        repair_id = uuid4()
        run = self.host.client.request(
            "POST",
            reverse("runner_claim"),
            {
                "run_id": str(repair_id),
                **claim_hints(self.runner),
            },
        )
        self.assertEqual(
            run["run"]["configuration_snapshot"]["followup"]["workspace"], workspace
        )
        repair = replace(
            self.workspace,
            workspace_id=str(repair_id),
            directory=self.workspace.directory.parent / str(repair_id),
        )
        repair.directory.mkdir(mode=0o700)
        git(
            [
                "clone",
                "--no-hardlinks",
                "--branch",
                self.workspace.branch_name,
                str(self.workspace.checkout),
                str(repair.checkout),
            ],
            local=True,
        )
        (repair.directory / "workspace.json").write_text(
            json.dumps({**asdict(repair), "directory": str(repair.directory)})
        )

        def prepare(run_id, item, *, followup, fetch_followup):
            self.assertEqual(run_id, str(repair_id))
            self.assertEqual(item["branch_name"], workspace["branch"])
            self.assertEqual(followup, workspace)
            self.assertEqual(
                git(["rev-parse", "HEAD"], repair.checkout), workspace["commit_sha"]
            )
            return repair

        def read_pull(repository, number):
            self.assertEqual(
                (repository, number), (workspace["repository"], pull["number"])
            )
            raw = deepcopy(provider.raw)
            raw["head"]["sha"] = transport.remote
            return raw

        self.host.workspaces.prepare = prepare
        self.state = {
            "version": 1,
            "operation": None,
            "runner_id": self.runner.pk,
            "run": run,
        }
        self.journal.save(self.state)
        with (
            patch(
                "vibearr_runner.followup.require_feedback", return_value=diagnostic
            ) as verify_feedback,
            patch.object(NativeDelivery, "clients", return_value=(github, transport)),
            patch.object(github, "pull", side_effect=read_pull),
        ):
            self.run_to("delivery")
            for _ in range(4):
                self.engine().step(self.state)
        self.assertGreaterEqual(verify_feedback.call_count, 2)
        saved = Run.objects.get(pk=repair_id)
        self.assertEqual(saved.native_outcome, "delivered")
        self.assertEqual(saved.result_url, pull["url"])
        self.assertEqual(github.creates, 1)
        self.assertEqual(transport.pushes, 2)
        self.assertEqual(
            git(["rev-parse", "HEAD^"], repair.checkout), workspace["commit_sha"]
        )
        self.assertNotIn(diagnostic, repr(saved.configuration_snapshot))
        self.assertNotIn(
            diagnostic, repr(list(saved.evidence.values_list("payload", flat=True)))
        )

    def test_restart_after_lost_finish_response_reuses_frozen_termination(self):
        self.run_to("delivery")
        github, transport = self.publication_clients()
        with patch.object(NativeDelivery, "clients", return_value=(github, transport)):
            for _ in range(3):
                self.engine().step(self.state)
        self.assertEqual(
            self.state["native"]["delivery"]["checkpoint"], "reporting_pending"
        )
        frozen = self.state["native"]["metadata"]["termination"]["payload"]
        processes = len(self.state.get("processes", {}))
        original = self.host.client.request

        def lose_finish(method, path, payload=None):
            result = original(method, path, payload)
            if path.endswith("/finish/"):
                raise AmbiguousRequest("Fixture lost committed finish response")
            return result

        self.state = self.journal.load()
        with patch.object(self.host.client, "request", side_effect=lose_finish):
            with self.assertRaises(AmbiguousRequest):
                self.engine().step(self.state)
        self.state = self.journal.load()
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.assertEqual(
            self.state["native"]["metadata"]["termination"]["payload"], frozen
        )
        self.assertEqual(len(self.state.get("processes", {})), processes)
        self.assertEqual(github.creates, 1)
        self.assertEqual(self.run.evidence.filter(kind="native_termination").count(), 1)

    def test_unknown_cancellation_cannot_release_claim_through_api(self):
        self.run_to("import_candidate")
        self.executor.unknown.add(self.executor.started[0])
        self.run.cancellation_requested_at = self.run.created_at
        self.run.save(update_fields=["cancellation_requested_at"])
        self.state["run"]["run"][
            "cancellation_requested_at"
        ] = self.run.created_at.isoformat()
        with self.assertRaises(ReconciliationRequired):
            self.engine().step(self.state)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, "active")
        self.assertEqual(self.run.active_slot, 1)

    def test_cancel_after_push_prelaunch_pause_releases_claim_through_api(self):
        self.run_to("delivery")
        github, _ = self.publication_clients()
        transport = SupervisorGit(token="fixture-token")
        paused = []
        original = processes.run

        def run(arguments, **kwargs):
            if "push" in arguments:
                paused.append(True)
            return original(arguments, **kwargs)

        self.host.checkpoint = lambda: not paused
        with patch.object(NativeDelivery, "clients", return_value=(github, transport)):
            with patch.object(transport, "observed_remote", return_value=""):
                with patch.object(processes, "run", side_effect=run):
                    self.assertEqual(self.engine().step(self.state), "wait")
                self.state = self.journal.load()
                self.run.cancellation_requested_at = self.run.created_at
                self.run.save(update_fields=["cancellation_requested_at"])
                self.state["run"]["run"][
                    "cancellation_requested_at"
                ] = self.run.created_at.isoformat()
                self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, "completed")
        self.assertEqual(self.run.native_outcome, "canceled")
        self.assertIsNone(self.run.active_slot)
        termination = self.run.evidence.get(kind="native_termination").payload
        self.assertEqual(termination["publications"][0]["state"], "not_started")

    def test_definitively_rejected_dispatch_metadata_terminates_without_a_model_call(
        self,
    ):
        self.run_to("agent")
        with patch(
            "runner_control.native_services.validate_intent_binding",
            side_effect=ValidationError("Rejected fixture intent"),
        ):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, "completed")
        self.assertEqual(self.run.result_status, "failed")
        self.assertEqual(self.executor.started, [])
        self.assertEqual(len(self.state["native"]["rejected_metadata"]), 1)
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())

    def test_confirmed_expired_native_session_can_finish_without_an_export(self):
        self.run_to("agent")
        self.engine().step(self.state)
        result = self.executor.states[self.executor.started[0]]["result"]
        result.update(exit_code=None, timed_out=True, canceled=True)
        result.pop("artifact")
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.result_status, "failed")
        self.assertEqual(self.run.evidence.filter(kind="native_termination").count(), 1)
        self.assertEqual(self.state["native"].get("rejected_metadata", {}), {})

    def cancel_after_delivery_intent_interruption(self, interruption):
        self.run_to("delivery")
        github, transport = self.publication_clients()
        with patch.object(NativeDelivery, "clients", return_value=(github, transport)):
            with interruption:
                with self.assertRaises(AmbiguousRequest):
                    self.engine().step(self.state)
            self.state = self.journal.load()
            self.assertFalse(self.state["native"]["delivery"].get("intents"))
            intent = self.run.evidence.get(
                kind="native_intent", payload__kind="delivery"
            )
            self.run.cancellation_requested_at = self.run.created_at
            self.run.save(update_fields=["cancellation_requested_at"])
            self.state["run"] = response_data(self.run, include_claim=True)
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")
        self.assertIsNone(self.run.active_slot)
        termination = self.run.evidence.get(kind="native_termination").payload
        publication = termination["publications"][0]
        self.assertEqual(publication["intent_id"], str(intent.operation_id))
        self.assertEqual(publication["state"], "not_started")
        self.assertEqual(transport.pushes, 0)
        self.assertEqual(github.creates, 0)

    def test_cancel_after_lost_delivery_intent_ack_records_owned_unstarted_intent(self):
        original = self.host.client.request

        def lose_ack(method, path, payload=None):
            result = original(method, path, payload)
            if (
                path.endswith("/artifacts/")
                and payload.get("data", {}).get("kind") == "delivery"
            ):
                raise AmbiguousRequest(
                    "Fixture lost accepted publication intent response"
                )
            return result

        self.cancel_after_delivery_intent_interruption(
            patch.object(self.host.client, "request", side_effect=lose_ack)
        )

    def test_cancel_after_global_intent_save_repairs_missing_publication_map(self):
        original = NativeLifecycle.intent

        def interrupt(lifecycle, payload, key):
            identity = original(lifecycle, payload, key)
            if payload["kind"] == "delivery":
                raise AmbiguousRequest(
                    "Fixture stopped after saving the global intent map"
                )
            return identity

        self.cancel_after_delivery_intent_interruption(
            patch.object(NativeLifecycle, "intent", interrupt)
        )

    def test_cancel_after_lost_push_fact_ack_needs_no_provider_read(self):
        self.run_to("delivery")
        github, transport = self.publication_clients()
        original = self.host.client.request

        def lose_fact(method, path, payload=None):
            result = original(method, path, payload)
            if (
                path.endswith("/artifacts/")
                and payload.get("kind") == "native_delivery"
            ):
                raise AmbiguousRequest("Fixture lost accepted push fact response")
            return result

        with (
            patch.object(NativeDelivery, "clients", return_value=(github, transport)),
            patch.object(self.host.client, "request", side_effect=lose_fact),
        ):
            with self.assertRaises(AmbiguousRequest):
                self.engine().step(self.state)
        self.state = self.journal.load()
        self.assertFalse(
            self.state["native"]["metadata"]["publication-fact:push"]["acknowledged"]
        )
        transport.remote = ""
        self.run.cancellation_requested_at = self.run.created_at
        self.run.save(update_fields=["cancellation_requested_at"])
        self.state["run"] = response_data(self.run, include_claim=True)
        with patch.object(
            NativeDelivery,
            "clients",
            side_effect=AssertionError("No provider read expected"),
        ):
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")
        self.assertIsNone(self.run.active_slot)
        termination = self.run.evidence.get(kind="native_termination").payload
        publication = termination["publications"][0]
        self.assertEqual(publication["state"], "known_push")
        self.assertEqual(
            publication["pushed_sha"],
            self.state["native"]["candidate"]["workspace"]["commit_sha"],
        )
        self.assertEqual(transport.pushes, 1)
        self.assertEqual(github.creates, 0)

    def test_cancel_after_failed_publication_source_refresh_reconciles_outcome(self):
        self.run_to("delivery")
        github, transport = self.publication_clients()
        original = self.host.client.request

        def cancel_in_source_refresh(method, path, payload=None):
            if (
                path.endswith("/source/refresh/")
                and payload.get("mode") == "publication"
            ):
                self.run.cancellation_requested_at = self.run.created_at
                self.run.save(update_fields=["cancellation_requested_at"])
            return original(method, path, payload)

        with patch.object(NativeDelivery, "clients", return_value=(github, transport)):
            self.assertEqual(self.engine().step(self.state), "continue")
            with patch.object(
                self.host.client, "request", side_effect=cancel_in_source_refresh
            ):
                with self.assertRaises(ConflictError):
                    self.engine().step(self.state)
            self.state = self.journal.load()
            self.assertEqual(self.state["native"]["outcome"], "failed")
            self.state["run"] = response_data(self.run, include_claim=True)
            self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_outcome, "canceled")
        self.assertIsNone(self.run.active_slot)
        self.assertEqual(transport.pushes, 1)
        self.assertEqual(github.creates, 0)
