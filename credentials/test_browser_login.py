from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from runner_control.auth import token_digest
from runner_control.configuration import configuration_document
from runner_control.deletion import delete_credential
from runner_control.models import Run, RunnerIdentity
from runner_control.secrets import validate_credential
from runner_control.services import RunConflict, claim_run
from runner_control.settings_models import RunnerSettings
from vibearr_executor.contracts import Conflict
from vibearr_executor.managed_login import remove_login, save_login
from vibearr_executor.test_browser_login import LoginFixture, USER_CODE
from vibearr_runner.compact_connections import MediationClient
from vibearr_runner.login_protocol import LIFETIME, authorization_key
from work_queue.models import QueueItem
from projects.models import Project

from .browser_login import retry_cleanup
from .models import Credential, SubscriptionLogin
from .test_models import TEST_KEY


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class BrowserLoginTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.runner_token = "r" * 64
        self.runner = RunnerIdentity.objects.create(
            name="fixture-runner",
            token_digest=token_digest(self.runner_token),
            controller_digest=token_digest("c" * 64),
        )
        self.runner.controller_proven = True
        token_file = self.root / "api-token"
        token_file.write_text(self.runner_token)
        token_file.chmod(0o600)
        self.enterContext(
            patch.dict("os.environ", {"VIBEARR_RUNNER_NAME": self.runner.name})
        )
        self.enterContext(patch("credentials.browser_login.TOKEN_FILE", token_file))
        self.use_service_token_owner(token_file)
        self.enterContext(patch("vibearr_runner.browser_login.os.chown"))
        self.fixture = None
        self.addCleanup(self.stop_runner)
        self.start_runner()
        self.lose_response = False
        self.enterContext(
            patch("credentials.browser_login.MediationClient", side_effect=self.channel)
        )

    def use_service_token_owner(self, token_file):
        import os
        from types import SimpleNamespace

        from vibearr_executor import control_token

        if os.geteuid() in {0, 10001}:
            return
        # Candidate validation runs as the task UID. Model the app service's
        # ownership only for this token, without replacing the real file reader.
        fixture = token_file.stat()

        def stat_token(descriptor):
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) != (fixture.st_dev, fixture.st_ino):
                return info
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_nlink=info.st_nlink,
                st_size=info.st_size,
                st_uid=10001,
                st_gid=info.st_gid,
            )

        service_os = SimpleNamespace(
            **dict(vars(os), fstat=stat_token, geteuid=lambda: 10001)
        )
        self.enterContext(patch.object(control_token, "os", service_os))

    def start_runner(self):
        self.fixture = LoginFixture(self.root / "runner")
        self.fixture.start_server(
            authorization_key(
                self.runner_token, self.runner.pk, self.runner.controller_digest
            )
        )

    def stop_runner(self):
        if self.fixture is not None:
            self.fixture.close()
            self.fixture = None

    def channel(self, origin, key, *, timeout):
        self.assertEqual(origin, "http://runner:8792")
        real = MediationClient(self.fixture.origin, key, timeout=timeout)
        request = real.request

        def bridge(path, data):
            result = request(path, data)
            if (
                self.lose_response
                and result["state"] == "connected"
                and path.endswith("/status")
            ):
                self.lose_response = False
                raise Conflict("Fixture lost the commit acknowledgement.")
            return result

        real.request = bridge
        return real

    def connection(self, provider="codex"):
        credential = Credential(
            name=f"Test {provider} subscription",
            provider=provider,
            kind=Credential.Kind.LOGIN,
        )
        credential.set_secret("managed-subscription-login")
        credential.save()
        return credential

    def actions(self, credential):
        return self.client.get(
            reverse("credential_edit", args=[credential.pk])
        ).context["login_actions"]

    def action(self, credential, purpose, grant, *, browser=None, **data):
        return (browser or self.client).post(
            reverse("credential_login", args=[credential.pk, purpose]),
            {"grant": grant, **data},
        )

    def until(self, credential, response, state):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if response.context["result"]["state"] == state:
                return response
            response = self.action(
                credential, "status", response.context["grants"]["status"]
            )
            time.sleep(0.02)
        self.fail(f"Provider fixture never reached {state}.")

    def begin(self, credential):
        action = self.actions(credential)["start"]
        return self.until(
            credential, self.action(credential, "start", action), "challenge"
        )

    def test_device_challenge_is_bound_and_success_survives_lost_ack_and_restart(self):
        credential = self.connection()
        original = self.actions(credential)["start"]
        challenge = self.until(
            credential, self.action(credential, "start", original), "challenge"
        )
        status = challenge.context["grants"]["status"]
        self.assertContains(challenge, "ABCD-EFGHI")
        self.assertIn("no-store", challenge["Cache-Control"])
        self.assertEqual(challenge["Referrer-Policy"], "same-origin")
        self.assertNotContains(challenge, "private-fake-access")
        second = Client()
        self.assertContains(
            self.action(credential, "status", status, browser=second), "expired"
        )
        self.assertContains(self.action(credential, "start", original), "expired")
        self.assertEqual(
            Client(enforce_csrf_checks=True)
            .post(
                reverse("credential_login", args=[credential.pk, "start"]),
                {"grant": original},
            )
            .status_code,
            403,
        )
        self.fixture.control.write_text("approve")
        self.lose_response = True
        uncertain = self.until(credential, challenge, "retry")
        self.stop_runner()
        self.start_runner()
        succeeded = self.action(
            credential, "status", uncertain.context["grants"]["status"]
        )
        self.assertContains(succeeded, "Subscription login saved.")
        self.assertNotContains(succeeded, "private-fake-access")
        self.assertTrue(
            SubscriptionLogin.objects.get(credential_id=credential.pk).account
        )
        self.assertContains(self.action(credential, "status", status), "expired")

    def test_claude_denial_wrong_account_reconnect_and_successful_reconnect(self):
        credential = self.connection("claude")
        first = self.begin(credential)
        denied = self.action(
            credential,
            "submit",
            first.context["grants"]["submit"],
            code=USER_CODE.replace("one-time", "decline"),
        )
        self.assertContains(
            self.until(credential, denied, "failed"), "failed or was denied"
        )
        first = self.begin(credential)
        self.until(
            credential,
            self.action(
                credential, "submit", first.context["grants"]["submit"], code=USER_CODE
            ),
            "connected",
        )
        prior = self.fixture.manager.status("claude", credential.pk)
        self.fixture.account = "another-user"
        second = self.begin(credential)
        wrong = self.action(
            credential, "submit", second.context["grants"]["submit"], code=USER_CODE
        )
        self.assertContains(
            self.until(credential, wrong, "wrong_account"), "same account"
        )
        self.assertEqual(self.fixture.manager.status("claude", credential.pk), prior)
        self.fixture.account = "fixture-account"
        third = self.begin(credential)
        self.until(
            credential,
            self.action(
                credential, "submit", third.context["grants"]["submit"], code=USER_CODE
            ),
            "connected",
        )

    def test_disconnect_denies_use_before_cleanup_and_supports_new_cli_login(self):
        credential = self.connection()
        challenge = self.begin(credential)
        self.fixture.control.write_text("approve")
        self.until(credential, challenge, "connected")
        files = self.fixture.manager._login("codex", credential.pk)
        disconnect = self.actions(credential)["disconnect"]
        # The database revocation succeeds even if the runner channel is unavailable.
        with patch("credentials.browser_login.MediationClient") as unavailable:
            unavailable.return_value.request.side_effect = Conflict("offline")
            self.assertContains(
                self.action(credential, "disconnect", disconnect), "cleanup is pending"
            )
        with self.assertRaisesMessage(ValidationError, "disconnected"):
            validate_credential(credential, "codex")
        self.assertTrue(
            self.fixture.manager.status("codex", credential.pk)["available"]
        )
        retry_cleanup()
        self.assertFalse(
            self.fixture.manager.status("codex", credential.pk)["available"]
        )
        fresh = self.actions(credential)["recover"]
        self.assertContains(
            self.action(credential, "recover", fresh), "no usable login"
        )
        save_login("codex", credential.pk, files, root=self.fixture.manager.login_root)
        self.assertContains(
            self.action(credential, "recover", fresh), "stored subscription login"
        )
        validate_credential(credential, "codex")

    def test_cancel_expiry_runner_restart_and_active_work(self):
        credential = self.connection()
        challenge = self.begin(credential)
        with self.assertRaisesMessage(RunConflict, "subscription sign-in"):
            claim_run(runner=self.runner, run_id=uuid4())
        cancelled = self.action(
            credential, "cancel", challenge.context["grants"]["cancel"]
        )
        self.assertContains(cancelled, "Sign-in cancelled.")
        challenge = self.begin(credential)
        self.fixture.offset = LIFETIME + 1
        expired = self.action(
            credential, "status", challenge.context["grants"]["status"]
        )
        self.assertContains(expired, "expired or the runner restarted")
        self.fixture.offset = 0
        challenge = self.begin(credential)
        self.stop_runner()
        self.start_runner()
        self.assertContains(
            self.action(credential, "status", challenge.context["grants"]["status"]),
            "runner restarted",
        )
        project = Project.objects.create(
            name="Task fixture", repository_url="https://github.com/example/project"
        )
        item = QueueItem.objects.create(project=project, title="Active task")
        Run.objects.create(
            runner=self.runner, item=item, state=Run.State.ACTIVE, active_slot=1
        )
        self.assertContains(
            self.action(credential, "start", self.actions(credential)["start"]),
            "active work",
        )
        self.assertIsNone(self.fixture.manager.browser_login.lease)

    def test_revoke_and_hard_delete_survive_offline_cleanup(self):
        credential = self.connection()
        challenge = self.begin(credential)
        credential.revoke()
        self.assertContains(
            self.action(credential, "status", challenge.context["grants"]["status"]),
            "expired",
        )
        delete_credential(credential.pk)
        self.assertFalse(Credential.all_objects.filter(pk=credential.pk).exists())
        self.assertTrue(
            SubscriptionLogin.objects.get(credential_id=credential.pk).cleanup_pending
        )
        retry_cleanup()
        self.assertIsNone(self.fixture.manager.browser_login.lease)
        self.assertFalse(
            SubscriptionLogin.objects.filter(credential_id=credential.pk).exists()
        )

    def test_offline_cancel_cannot_commit_an_authorized_candidate(self):
        credential = self.connection()
        challenge = self.begin(credential)
        with patch("credentials.browser_login.MediationClient") as unavailable:
            unavailable.return_value.request.side_effect = Conflict("offline")
            uncertain = self.action(
                credential, "cancel", challenge.context["grants"]["cancel"]
            )
        self.assertContains(uncertain, "has not confirmed the outcome")
        self.fixture.control.write_text("approve")
        checked = self.action(
            credential, "status", uncertain.context["grants"]["status"]
        )
        self.assertContains(checked, "Sign-in cancelled.")
        self.assertFalse(
            self.fixture.manager.status("codex", credential.pk)["available"]
        )

    def test_disconnect_fences_affected_active_run_and_defers_cleanup(self):
        credential = self.connection()
        challenge = self.begin(credential)
        self.fixture.control.write_text("approve")
        self.until(credential, challenge, "connected")
        RunnerSettings.objects.filter(pk=1).update(
            implementation_backend="codex", implementation_credential_id=credential.pk
        )
        project = Project.objects.create(
            name="Active fixture", repository_url="https://github.com/example/active"
        )
        item = QueueItem.objects.create(project=project, title="Active fixture")
        run = Run.objects.create(
            runner=self.runner,
            item=item,
            state=Run.State.ACTIVE,
            active_slot=1,
            configuration_snapshot={
                "effective": {"implementation_credential_id": credential.pk}
            },
        )
        unrelated = self.connection("claude")
        self.assertContains(
            self.action(unrelated, "disconnect", self.actions(unrelated)["disconnect"]),
            "cleanup is pending",
        )
        run.refresh_from_db()
        self.assertIsNone(run.cancellation_requested_at)
        response = self.action(
            credential, "disconnect", self.actions(credential)["disconnect"]
        )
        self.assertContains(response, "cleanup is pending")
        credential.refresh_from_db()
        self.assertIsNone(credential.revoked_at)
        [selected] = configuration_document(self.runner)["credentials"]
        self.assertIsNotNone(selected["revoked_at"])
        run.refresh_from_db()
        self.assertIsNotNone(run.cancellation_requested_at)
        self.assertFalse(
            self.fixture.manager.status("codex", credential.pk)["available"]
        )
        self.assertTrue(self.fixture.manager._login("codex", credential.pk))
        with self.assertRaisesMessage(ValidationError, "disconnected"):
            validate_credential(credential, "codex")
        self.assertContains(
            self.action(credential, "start", self.actions(credential)["start"]),
            "active work",
        )

    def test_expired_offline_attempt_can_be_abandoned(self):
        credential = self.connection()
        challenge = self.begin(credential)
        SubscriptionLogin.objects.filter(credential_id=credential.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with patch("credentials.browser_login.MediationClient") as unavailable:
            unavailable.return_value.request.side_effect = Conflict("offline")
            response = self.action(
                credential, "status", challenge.context["grants"]["status"]
            )
        self.assertContains(response, "expired")
        self.assertIsNone(
            SubscriptionLogin.objects.get(credential_id=credential.pk).attempt
        )

    def test_runner_inspection_detects_docker_logout_and_preserves_account_pin(self):
        credential = self.connection()
        challenge = self.begin(credential)
        self.fixture.control.write_text("approve")
        self.until(credential, challenge, "connected")
        remove_login(self.fixture.manager._login_path("codex", credential.pk), "codex")
        response = self.action(
            credential, "inspect", self.actions(credential)["inspect"]
        )
        self.assertContains(response, "no usable login")
        page = self.client.get(reverse("credential_edit", args=[credential.pk]))
        self.assertFalse(page.context["login_saved"])
        self.assertTrue(
            SubscriptionLogin.objects.get(credential_id=credential.pk).account
        )
