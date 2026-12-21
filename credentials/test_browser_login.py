from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from runner_control.auth import token_digest
from runner_control.configuration import configuration_document
from runner_control.deletion import delete_credential
from runner_control.models import Run, RunnerIdentity
from runner_control.secrets import secret_document, validate_credential
from runner_control.services import RunConflict, claim_run
from runner_control.settings_models import RunnerSettings, TokenBudget
from runner_control.test_support import (
    claim_hints,
    approve_test_project,
    provision_test_profile,
)
from vibearr_executor.contracts import Conflict
from vibearr_executor.managed_login import remove_login, save_login
from vibearr_executor.test_browser_login import CODEX_TEST_ID, LoginFixture, USER_CODE
from vibearr_runner.compact_connections import MediationClient
from vibearr_runner.login_protocol import LIFETIME, authorization_key
from work_queue.models import QueueItem
from work_queue.services import enqueue_item
from projects.models import Project

from .browser_login import retry_cleanup
from .models import Credential, RunnerPreflightGrant, SubscriptionLogin
from .test_models import TEST_KEY


class BrowserLoginFixture:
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
                and path.endswith("/commit")
            ):
                self.lose_response = False
                raise Conflict("Fixture lost the commit acknowledgement.")
            return result

        real.request = bridge
        return real

    def connection(self, provider="codex", name=None):
        credential = Credential(
            name=name or f"Test {provider} subscription",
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

    def legacy_login(
        self, credential, account="legacy-provider-account", token=CODEX_TEST_ID
    ):
        path = self.fixture.manager._login_path(credential.provider, credential.pk)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    ".codex/auth.json": {
                        "tokens": {
                            "access_token": "fixture-access",
                            "refresh_token": "fixture-refresh",
                            "id_token": token,
                            "account_id": account,
                        }
                    }
                }
            )
        )
        return path


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class BrowserLoginTests(BrowserLoginFixture, TestCase):

    def test_duplicate_sign_in_points_to_original_without_saving_second_login(self):
        budget = TokenBudget.objects.create(name="Original reserve")
        original = self.connection()
        original.token_budget = budget
        original.save(update_fields=["token_budget"])
        challenge = self.begin(original)
        self.fixture.control.write_text("approve")
        self.until(original, challenge, "connected")
        before = self.fixture.manager.status("codex", original.pk)
        duplicate = self.connection(name="Duplicate subscription")
        self.fixture.control.unlink()
        challenge = self.begin(duplicate)
        self.fixture.control.write_text("approve")
        response = self.until(duplicate, challenge, "duplicate_account")
        owner = SubscriptionLogin.objects.get(credential_id=original.pk)
        self.assertContains(response, reverse("credential_edit", args=[original.pk]))
        self.assertNotContains(response, owner.account)
        self.assertNotContains(response, "fixture-account")
        self.assertTrue(owner.account_owner)
        self.assertFalse(
            SubscriptionLogin.objects.get(credential_id=duplicate.pk).account_owner
        )
        self.assertFalse(
            self.fixture.manager.status("codex", duplicate.pk)["available"]
        )
        self.assertEqual(self.fixture.manager.status("codex", original.pk), before)
        original.refresh_from_db()
        self.assertEqual(original.token_budget_id, budget.pk)

    def test_verify_legacy_login_offline_and_reject_restored_duplicate(self):
        original = self.connection()
        path = self.legacy_login(original)
        saved = path.read_bytes()
        response = self.action(original, "inspect", self.actions(original)["inspect"])
        self.assertContains(response, "stored subscription login")
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.fixture.commands, [])
        owner = SubscriptionLogin.objects.get(credential_id=original.pk)
        self.assertTrue(owner.account_owner)
        duplicate = self.connection(name="Restored subscription")
        self.legacy_login(duplicate)
        response = self.action(duplicate, "recover", self.actions(duplicate)["recover"])
        self.assertContains(response, reverse("credential_edit", args=[original.pk]))
        self.assertFalse(
            SubscriptionLogin.objects.filter(
                credential_id=duplicate.pk, account_owner=True
            ).exists()
        )
        self.assertEqual(self.fixture.commands, [])

    def test_unverified_and_ambiguous_legacy_logins_remain_held(self):
        original = self.connection()
        path = self.legacy_login(original, token="unverified-token")
        response = self.action(original, "inspect", self.actions(original)["inspect"])
        self.assertContains(response, "no verified account identity")
        self.assertFalse(
            SubscriptionLogin.objects.filter(
                credential_id=original.pk, account_owner=True
            ).exists()
        )
        path.unlink()
        self.legacy_login(original)
        duplicate = self.connection(name="Other restored connection")
        self.legacy_login(duplicate)
        for connection in (original, duplicate):
            response = self.action(
                connection, "recover", self.actions(connection)["recover"]
            )
            self.assertContains(response, "More than one saved connection")
        self.assertFalse(SubscriptionLogin.objects.filter(account_owner=True).exists())
        self.assertEqual(self.fixture.commands, [])

    def test_permanent_delete_preserves_history_alias_for_verified_subscription(self):
        original = self.connection()
        self.legacy_login(original)
        self.action(original, "inspect", self.actions(original)["inspect"])
        owner = SubscriptionLogin.objects.get(credential_id=original.pk)
        delete_credential(original.pk)
        retry_cleanup()
        retired = SubscriptionLogin.objects.get(credential_id=original.pk)
        self.assertFalse(retired.account_owner)
        self.assertFalse(retired.cleanup_pending)
        replacement = self.connection(name="Replacement subscription")
        self.legacy_login(replacement)
        response = self.action(
            replacement, "inspect", self.actions(replacement)["inspect"]
        )
        self.assertContains(response, "stored subscription login")
        self.assertEqual(
            SubscriptionLogin.objects.get(credential_id=replacement.pk).account,
            owner.account,
        )

    def test_ambiguous_legacy_recovery_carries_conflicts_and_history_to_the_survivor(
        self,
    ):
        self.assert_legacy_duplicate_history(browser=False)

    def test_browser_login_confirms_legacy_aliases_and_conflicts_before_revocation(
        self,
    ):
        self.assert_legacy_duplicate_history(browser=True)

    def assert_legacy_duplicate_history(self, *, browser):
        original = self.connection()
        redundant = self.connection(name="Redundant recovered connection")
        stored = {}
        for connection, name in (
            (original, "Original reserve"),
            (redundant, "Other reserve"),
        ):
            connection.token_budget = TokenBudget.objects.create(name=name)
            connection.save(update_fields=["token_budget"])
            path = self.legacy_login(connection, account=self.fixture.account)
            stored[path] = path.read_bytes()

        if browser:
            challenge = self.begin(original)
            self.fixture.control.write_text("approve")
            response = self.until(original, challenge, "ambiguous_account")
        else:
            response = self.action(
                original, "recover", self.actions(original)["recover"]
            )
        self.assertContains(response, "More than one saved connection")
        self.assertContains(response, "Revoke the extra connections")
        self.assertEqual({path: path.read_bytes() for path in stored}, stored)
        aliases = SubscriptionLogin.objects.filter(
            credential_id__in=[original.pk, redundant.pk]
        )
        self.assertEqual(aliases.count(), 2)
        self.assertFalse(aliases.filter(account_owner=True).exists())
        self.assertFalse(aliases.filter(attempt__isnull=False).exists())
        account = aliases.get(credential_id=original.pk).account
        self.assertTrue(account)
        self.assertEqual(aliases.get(credential_id=redundant.pk).account, account)
        for connection in (original, redundant):
            connection.refresh_from_db()
            self.assertTrue(connection.budget_conflict)

        delete_credential(redundant.pk)
        retry_cleanup()
        response = self.action(original, "recover", self.actions(original)["recover"])
        self.assertContains(response, "stored subscription login")
        original.refresh_from_db()
        self.assertTrue(original.budget_conflict)
        with self.assertRaisesMessage(ValidationError, "resolve conflicting policies"):
            validate_credential(original, "codex")
        response = self.client.post(
            reverse("credential_budget", args=[original.pk]),
            {"token_budget": original.token_budget_id},
        )
        self.assertEqual(response.status_code, 302)
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=original)
        preflight = {
            "scope": "preflight",
            "backend": "codex",
            "credential_id": original.pk,
        }
        profile = provision_test_profile(self.runner, account=original)
        with self.assertRaisesMessage(
            ValidationError, "not selected for runner preflight"
        ):
            secret_document(preflight, self.runner)
        approve_test_project(
            Project.objects.create(
                name="Authorized fixture",
                repository_url="https://github.com/example/approved",
            ),
            profile,
            publish_prs=True,
        )
        grant = secret_document(preflight, self.runner)
        self.assertEqual(grant["subscription_account"], account)
        self.assertEqual(
            grant["subscription_credential_ids"], [original.pk, redundant.pk]
        )
        expected_commands = [["codex", "login", "--device-auth"]] if browser else []
        self.assertEqual(self.fixture.commands, expected_commands)

    def test_candidate_without_a_stored_login_cannot_approve_aliases_or_revocation(
        self,
    ):
        first = self.connection()
        second = self.connection(name="Another stored connection")
        candidate = self.connection(name="New connection")
        for connection in (first, second):
            self.legacy_login(connection, account=self.fixture.account)
        challenge = self.begin(candidate)
        self.fixture.control.write_text("approve")
        response = self.until(candidate, challenge, "verify_ambiguity")
        self.assertContains(response, "Test connection or Verify Docker login")
        self.assertNotContains(response, "Revoke the extra connections")
        self.assertFalse(SubscriptionLogin.objects.exclude(account="").exists())
        self.assertFalse(
            SubscriptionLogin.objects.filter(attempt__isnull=False).exists()
        )
        self.assertFalse(
            self.fixture.manager.status("codex", candidate.pk)["available"]
        )

    def test_offline_duplicate_inspection_preserves_a_different_saved_account_pin(self):
        original = self.connection()
        other = self.connection(name="Connection pinned to a different account")
        self.legacy_login(original)
        self.legacy_login(other)
        previous = SubscriptionLogin.objects.create(
            credential_id=other.pk, provider="codex", account="b" * 64
        )
        response = self.action(original, "inspect", self.actions(original)["inspect"])
        self.assertContains(response, "Test connection or Verify Docker login")
        self.assertNotContains(response, "Revoke the extra connections")
        previous.refresh_from_db()
        self.assertEqual(previous.account, "b" * 64)
        self.assertFalse(previous.account_owner)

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
        project = Project.objects.create(
            name="Login gate", repository_url="https://github.com/example/gate"
        )
        approve_test_project(
            project, provision_test_profile(self.runner), publish_prs=True
        )
        item = enqueue_item(project=project, title="Hold while signing in")
        hints = claim_hints(self.runner, item_id=item.pk)
        challenge = self.begin(credential)
        with self.assertRaisesMessage(RunConflict, "subscription sign-in"):
            claim_run(runner=self.runner, run_id=uuid4(), **hints)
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
            identity=self.runner,
            implementation_backend="codex",
            implementation_credential_id=credential.pk,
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


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class BrowserLoginConcurrencyTests(BrowserLoginFixture, TransactionTestCase):
    def test_simultaneous_reconnects_share_one_login_attempt(self):
        credential = self.connection()
        self.legacy_login(credential)
        self.action(credential, "inspect", self.actions(credential)["inspect"])
        browsers = (Client(), Client())
        url = reverse("credential_edit", args=[credential.pk])
        grants = [
            browser.get(url).context["login_actions"]["start"] for browser in browsers
        ]
        barrier = Barrier(2)

        def reconnect(browser, grant):
            try:
                barrier.wait(timeout=5)
                response = self.action(credential, "start", grant, browser=browser)
                return response.content.decode()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(reconnect, browser, grant)
                for browser, grant in zip(browsers, grants)
            ]
            pages = [future.result(timeout=10) for future in futures]
        self.assertEqual(
            sum("Waiting for the runner to prepare sign-in" in page for page in pages),
            1,
        )
        self.assertEqual(
            sum(
                "This sign-in expired or the runner restarted" in page for page in pages
            ),
            1,
        )
        self.assertEqual(
            SubscriptionLogin.objects.filter(account_owner=True).count(), 1
        )
