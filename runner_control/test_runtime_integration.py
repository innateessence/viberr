from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from django.test import LiveServerTestCase, override_settings

from credentials.models import Credential
from credentials.test_models import TEST_KEY
from vibearr_runner.client import AuthenticationError, Client
from vibearr_runner.controller import Controller
from vibearr_runner.journal import Journal
from vibearr_runner.lifecycle import Lifecycle
from projects.models import Project
from work_queue.services import enqueue_item

from .auth import token_digest
from .models import Run, RunnerIdentity
from .gate_models import RunnerGateEvidence
from .settings_models import TokenBudget
from .test_support import (
    approve_test_project,
    provision_test_profile,
    verify_fixture_subscription,
)


class RunnerStartupIntegrationTests(LiveServerTestCase):
    def setUp(self):
        self.token = "startup-test-runner-token-" + "a" * 32
        self.runner = RunnerIdentity.objects.create(
            name="startup-test", token_digest=token_digest(self.token)
        )
        project = Project.objects.create(
            name="Startup test", repository_url="https://github.com/example/repo"
        )
        self.item = enqueue_item(project=project, title="Must remain queued")
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state_path = Path(self.directory.name) / "journal"

    def test_real_http_startup_authenticates_without_claiming(self):
        client = Client(self.live_server_url, self.token)
        with Journal(self.state_path) as journal:
            Controller(client, journal).run(check=True)
            self.assertEqual(journal.load()["runner_id"], self.runner.pk)
            self.assertIsNone(journal.load()["remote_active_run_id"])
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "queued")
        self.assertEqual(Run.objects.count(), 0)

    def test_real_http_rejects_wrong_token_without_claiming(self):
        client = Client(self.live_server_url, "wrong-token")
        with Journal(self.state_path) as journal:
            with self.assertRaises(AuthenticationError):
                Controller(client, journal).run(check=True)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "queued")
        self.assertEqual(Run.objects.count(), 0)

    @override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
    def test_real_http_poll_publishes_fail_closed_gates_without_claiming(self):
        connection = Credential(
            name="Synthetic subscription",
            provider="codex",
            kind="login",
            token_budget=TokenBudget.objects.create(name="Weekly policy"),
        )
        connection.set_secret("managed-subscription-login")
        connection.save()
        verify_fixture_subscription(connection)
        settings = provision_test_profile(self.runner, account=connection)
        approve_test_project(self.item.project, settings, publish_prs=True)
        client = Client(self.live_server_url, self.token)
        stop = Event()

        with Journal(self.state_path) as journal:
            with (
                patch.object(stop, "wait", side_effect=lambda delay: stop.set()),
                patch.object(Lifecycle, "candidate_mode", return_value=True),
                patch.object(Lifecycle, "ready") as ready,
                patch.object(client, "request", wraps=client.request) as request,
            ):
                Controller(client, journal, stop).run()
            ready.assert_not_called()
            checkpoint = journal.load()["gates"]["checkpoint"]
        paths = [call.args[1] for call in request.call_args_list]
        self.assertIn("/api/v1/runner/candidates/", paths)
        self.assertNotIn("/api/v1/runner/runs/claim/", paths)
        evidence = RunnerGateEvidence.objects.get(runner=self.runner)
        self.assertEqual(
            {
                key: value
                for key, value in evidence.report.items()
                if key != "account_readings"
            },
            checkpoint,
        )
        self.assertEqual(evidence.report["reasons"], ["usage_missing"])
        self.assertEqual(
            evidence.report["account_readings"][0]["reading"]["credential_id"],
            connection.pk,
        )
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "queued")
        self.assertEqual(Run.objects.count(), 0)
