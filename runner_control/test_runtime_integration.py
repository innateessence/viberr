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
from .settings_models import RunnerSettings, TokenBudget
from .test_support import verify_fixture_subscription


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
        settings, _ = RunnerSettings.objects.get_or_create(pk=1)
        settings.enabled = True
        settings.implementation_backend = "codex"
        settings.implementation_credential = connection
        settings.save()
        client = Client(self.live_server_url, self.token)
        stop = Event()

        def ready(configuration, state, *, dispatch_checkpoint):
            self.assertFalse(
                dispatch_checkpoint(
                    selected_accounts=[
                        {"backend": "codex", "credential_id": connection.pk}
                    ]
                )
            )
            return False

        with Journal(self.state_path) as journal:
            with (
                patch.object(stop, "wait", side_effect=lambda delay: stop.set()),
                patch.object(Lifecycle, "ready", side_effect=ready),
            ):
                Controller(client, journal, stop).run()
            checkpoint = journal.load()["gates"]["checkpoint"]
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
