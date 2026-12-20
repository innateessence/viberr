from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import sys
from ipaddress import IPv4Network
from time import monotonic
from threading import Event
from unittest import TestCase as UnitTestCase
from unittest.mock import MagicMock, patch

from django.core import signing
from django.db import connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from projects.models import Project
from runner_control.models import RunnerIdentity

from .connection_checks import check_connection
from .connection_probe import (
    CheckResult,
    check_github,
    check_ollama,
    inspect_json,
    ollama_tags,
)
from .connection_scopes import GRANT_AGE, GRANT_SALT, issue_grant
from .connection_views import ALLOW
from .models import APISettings, Credential, RunnerPreflightGrant
from .test_models import TEST_KEY


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ConnectionTests(TestCase):
    def setUp(self):
        self.account = self.credential("github", "token", "private-saved-token")

    def credential(self, provider, kind, secret):
        account = Credential(
            name=f"{provider}-{Credential.objects.count()}",
            provider=provider,
            kind=kind,
        )
        account.set_secret(secret)
        account.save()
        return account

    def edit(self, account=None, **query):
        return self.client.get(
            reverse("credential_edit", args=[(account or self.account).pk]), query
        )

    def post(self, action, grant, *, account=None, **data):
        return self.client.post(
            reverse(f"credential_{action}", args=[(account or self.account).pk]),
            {"grant": grant, **data},
        )

    @patch("credentials.connection_checks.external_check")
    def test_github_check_is_scoped_to_saved_repository_and_redacts_material(
        self, check
    ):
        check.return_value = CheckResult("Readable", ("GitHub returned metadata.",))
        project = Project.objects.create(
            name="Local project",
            repository_url="https://github.com/example/project",
            fork_url="https://github.com/other/project",
            credential=self.account,
        )
        APISettings.objects.create(github_credential=self.account)
        target = f"{project.pk}:fork"
        page = self.edit(target=target)
        self.assertContains(page, reverse("edit_project", args=[project.pk]))
        self.assertContains(page, "GitHub discovery")
        grant = next(
            grant for key, _, grant in page.context["repositories"] if key == target
        )
        response = self.post("check", grant)
        self.assertContains(response, "GitHub returned metadata.")
        self.assertNotContains(response, "private-saved-token")
        self.assertNotContains(response, self.account.encrypted_payload)
        check.assert_called_once_with(
            "github", "private-saved-token", "/repos/other/project"
        )
        self.assertEqual(
            self.post("check", grant, target=f"{project.pk}:source").status_code, 400
        )
        self.assertEqual(
            self.post(
                "check", grant, target=target, endpoint="http://internal"
            ).status_code,
            400,
        )
        project.fork_url = "https://github.com/other/new-project"
        project.save()
        self.assertEqual(self.post("check", grant).status_code, 400)
        check.assert_called_once()

    @patch("credentials.connection_checks.external_check")
    def test_wrong_scope_browser_version_expiry_and_revocation_fail_closed(self, check):
        grant = self.edit().context["check_grant"]
        other = self.credential("github", "token", "other-token")
        self.assertEqual(self.post("check", grant, account=other).status_code, 400)
        session = self.client.session
        wrong = issue_grant(session, self.account, ALLOW)
        self.assertEqual(self.post("check", wrong).status_code, 400)
        url = reverse("credential_check", args=[self.account.pk])
        self.assertEqual(Client().post(url, {"grant": grant}).status_code, 400)
        with patch(
            "django.core.signing.time.time",
            return_value=timezone.now().timestamp() + GRANT_AGE + 1,
        ):
            self.assertEqual(self.post("check", grant).status_code, 400)
        self.account.set_secret("rotated-saved-token")
        self.account.save()
        self.assertEqual(self.post("check", grant).status_code, 400)
        grant = self.edit().context["check_grant"]
        self.account.revoke()
        self.assertEqual(self.post("check", grant).status_code, 400)
        check.assert_not_called()

    @patch("credentials.connection_checks.external_check")
    def test_cross_origin_mutations_rejected_even_with_correct_csrf_token(self, check):
        self.client = Client(enforce_csrf_checks=True)
        RunnerIdentity.objects.create(name="runner", token_digest="fixture")
        page = self.edit()
        token = self.client.cookies["csrftoken"].value
        for action, grant in (
            ("check", page.context["check_grant"]),
            ("allow_preflight", page.context["runner_targets"][0][1]),
        ):
            url = reverse(f"credential_{action}", args=[self.account.pk])
            response = self.client.post(
                url,
                {"grant": grant},
                HTTP_X_CSRFTOKEN=token,
                HTTP_ORIGIN="https://offsite.example",
            )
            self.assertEqual(response.status_code, 403)
        self.assertFalse(RunnerPreflightGrant.objects.exists())
        check.assert_not_called()

    def test_preflight_permission_is_exact_and_stale_mutations_are_rejected(self):
        runner = RunnerIdentity.objects.create(
            name="checked-runner", token_digest="fixture"
        )
        other = RunnerIdentity.objects.create(
            name="other-runner", token_digest="fixture"
        )
        page = self.edit()
        allow = dict(page.context["runner_targets"])[runner.name]
        self.assertEqual(self.post("allow_preflight", allow).status_code, 302)
        grant = RunnerPreflightGrant.objects.get()
        self.assertEqual(
            (grant.runner_id, grant.credential_id), (runner.pk, self.account.pk)
        )
        self.assertNotEqual(grant.runner_id, other.pk)
        remove = self.edit().context["preflight_grants"][0][1]
        self.assertEqual(self.post("remove_preflight", remove).status_code, 302)
        self.assertEqual(self.post("allow_preflight", allow).status_code, 400)
        fresh = dict(self.edit().context["runner_targets"])[runner.name]
        self.assertEqual(self.post("allow_preflight", fresh).status_code, 302)
        self.assertEqual(self.post("remove_preflight", remove).status_code, 400)
        self.assertEqual(RunnerPreflightGrant.objects.get().runner_id, runner.pk)
        self.account.refresh_from_db()
        self.assertEqual(self.account.secret_version, 1)

    def test_admin_grant_changes_invalidate_stale_browser_forms(self):
        runner = RunnerIdentity.objects.create(
            name="check-runner", token_digest="fixture"
        )
        allow = self.edit().context["runner_targets"][0][1]
        grant = RunnerPreflightGrant.objects.create(
            runner=runner, credential=self.account
        )
        grant.delete()
        self.assertEqual(self.post("allow_preflight", allow).status_code, 400)

    def test_runner_key_rotation_invalidates_allow_grant(self):
        runner = RunnerIdentity.objects.create(
            name="check-runner", token_digest="fixture"
        )
        allow = self.edit().context["runner_targets"][0][1]
        RunnerIdentity.objects.filter(pk=runner.pk).update(token_digest="replacement")
        self.assertEqual(self.post("allow_preflight", allow).status_code, 400)
        self.assertFalse(RunnerPreflightGrant.objects.exists())

    def test_secret_copies_are_redacted_in_labels_and_repository_grant(self):
        secret = self.account.get_secret()["secret"]
        self.account.name = secret
        self.account.save()
        project = Project.objects.create(
            name=f"Project {secret}",
            repository_url=f"https://github.com/example/{secret}",
            credential=self.account,
        )
        RunnerIdentity.objects.create(name=secret, token_digest="fixture")
        self.assertNotContains(self.client.get(reverse("credential_list")), secret)
        page = self.edit(target=f"{project.pk}:source")
        self.assertNotContains(page, secret)
        decoded = signing.loads(
            next(
                grant
                for key, _, grant in page.context["repositories"]
                if key.endswith(":source")
            ),
            salt=GRANT_SALT,
        )
        self.assertNotIn(secret, repr(decoded))
        self.assertContains(page, "[redacted]")

    def test_disabled_runner_cannot_receive_preflight_from_earlier_page(self):
        runner = RunnerIdentity.objects.create(
            name="check-runner", token_digest="fixture"
        )
        allow = self.edit().context["runner_targets"][0][1]
        RunnerIdentity.objects.filter(pk=runner.pk).update(enabled=False)
        self.assertEqual(self.post("allow_preflight", allow).status_code, 400)
        self.assertFalse(RunnerPreflightGrant.objects.exists())

    @patch("credentials.connection_checks.external_check")
    def test_subscription_check_verifies_reference_without_provider_call(self, check):
        account = self.credential("claude", "login", "managed-subscription-login")
        page = self.edit(account)
        response = self.post("check", page.context["check_grant"], account=account)
        self.assertContains(response, "Reference verified")
        self.assertContains(response, "https://claude.ai/settings/usage")
        self.assertContains(
            response,
            "login, account identity, usage and model readiness are unverified",
        )
        self.assertNotContains(response, "managed-subscription-login")
        check.assert_not_called()

    @patch("credentials.connection_checks.external_check")
    def test_ollama_catalog_is_session_and_version_scoped_and_expires(self, check):
        account = self.credential(
            "opencode",
            "connection",
            '{"provider":"ollama","base_url":"http://private.example:11434"}',
        )
        check.return_value = CheckResult("Readable", (), ["fixture:latest"])
        page = self.edit(account)
        response = self.post("check", page.context["check_grant"], account=account)
        self.assertContains(response, "fixture:latest")
        self.assertNotContains(response, "private.example")
        url = reverse("coding_runner_edit", args=[1])
        choices = self.client.get(url)
        self.assertContains(choices, f'data-connection="{account.pk}"')
        self.assertContains(choices, "fixture:latest")
        self.assertNotContains(Client().get(url), "fixture:latest")
        later = timezone.now() + timedelta(minutes=11)
        with patch(
            "credentials.connection_scopes.time", return_value=later.timestamp()
        ):
            self.assertNotContains(self.client.get(url), "fixture:latest")
        account.set_secret(
            '{"provider":"ollama","base_url":"https://replacement.example"}'
        )
        account.save()
        self.assertNotContains(self.client.get(url), "fixture:latest")

    @patch("credentials.connection_checks.external_check")
    def test_cached_ollama_suggestion_is_redacted_after_secret_created(self, check):
        account = self.credential(
            "opencode",
            "connection",
            '{"provider":"ollama","base_url":"http://private.example:11434"}',
        )
        check.return_value = CheckResult("Readable", (), ["fixture:latest"])
        grant = self.edit(account).context["check_grant"]
        self.assertContains(
            self.post("check", grant, account=account), "fixture:latest"
        )
        self.credential("github", "token", "fixture:latest")
        response = self.client.get(reverse("coding_runner_edit", args=[1]))
        self.assertNotContains(response, "fixture:latest")
        self.assertContains(
            response, "Some Ollama model suggestions could not be displayed."
        )

    @patch("credentials.connection_checks.external_check")
    def test_ollama_check_explains_when_returned_names_cannot_be_displayed(self, check):
        account = self.credential(
            "opencode",
            "connection",
            '{"provider":"ollama","base_url":"http://private.example:11434"}',
        )
        check.return_value = CheckResult("Readable", (), ["fixture:latest"])
        self.credential("github", "token", "fixture:latest")
        response = self.post(
            "check", self.edit(account).context["check_grant"], account=account
        )
        self.assertNotContains(response, "fixture:latest")
        self.assertContains(response, "model suggestions could not be displayed")
        self.assertNotIn(str(account.pk), self.client.session["checked_ollama_models"])

    def test_invalid_endpoint_form_does_not_echo_url_or_user_info(self):
        response = self.client.post(
            reverse("credential_list"),
            {
                "name": "Bad endpoint",
                "provider": "opencode",
                "kind": "connection",
                "connection_endpoint": "http://private:password@example.com",
            },
        )
        self.assertContains(response, "without credentials")
        self.assertNotContains(response, "private:password")

        response = self.client.post(
            reverse("credential_list"),
            {
                "name": "Invalid port",
                "provider": "opencode",
                "kind": "connection",
                "connection_endpoint": "http://example.com:private-invalid-port",
            },
        )
        self.assertContains(response, "Enter a valid Ollama port")
        self.assertNotContains(response, "private-invalid-port")

    def test_invalid_edit_keeps_persisted_provider_in_check_context(self):
        response = self.client.post(
            reverse("credential_edit", args=[self.account.pk]),
            {"name": "Wrong type", "provider": "codex", "kind": "login"},
        )
        self.assertContains(
            response, "Create a new connection to change the provider or type."
        )
        self.assertContains(response, "GitHub token")
        self.assertNotContains(response, "Open Codex usage")
        self.account.refresh_from_db()
        self.assertEqual(self.account.provider, "github")

    def test_child_probe_deadline_bounds_stalled_request(self):
        account = self.credential(
            "opencode",
            "connection",
            '{"provider":"ollama","base_url":"http://example.com"}',
        )

        source = """
import os, pathlib, socket, sys, time
import credentials.connection_probe as probe

def stalled_dns(*args, **kwargs):
    pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))
    time.sleep(30)

socket.getaddrinfo = stalled_dns
probe.main()
"""
        run = subprocess.run
        with TemporaryDirectory() as directory:
            pid_file = Path(directory) / "probe-pid"

            def stalled_probe(command, **kwargs):
                return run([sys.executable, "-c", source, str(pid_file)], **kwargs)

            with (
                patch("credentials.connection_checks.PROBE_TIMEOUT", 1),
                patch(
                    "credentials.connection_checks.subprocess.run",
                    side_effect=stalled_probe,
                ),
            ):
                start = monotonic()
                result = check_connection(account)
            self.assertEqual(result.status, "Could not verify")
            self.assertLess(monotonic() - start, 4)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ConnectionContentionTests(TransactionTestCase):
    @patch("credentials.connection_checks.external_check")
    def test_check_releases_credential_when_project_locked_in_other_transaction(
        self, check
    ):
        credential = Credential(
            name="Saved GitHub access", provider="github", kind="token"
        )
        credential.set_secret("fixture-token")
        credential.save()
        project = Project.objects.create(
            name="Project", repository_url="https://github.com/example/repository"
        )
        page = self.client.get(reverse("credential_edit", args=[credential.pk]))
        grant = page.context["repositories"][0][2]
        ready, release = Event(), Event()

        def lock_project():
            try:
                with transaction.atomic():
                    Project.objects.select_for_update().get(pk=project.pk)
                    ready.set()
                    self.assertTrue(release.wait(5))
                    Credential.objects.select_for_update(nowait=True).get(
                        pk=credential.pk
                    )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            other = pool.submit(lock_project)
            try:
                self.assertTrue(ready.wait(5))
                response = self.client.post(
                    reverse("credential_check", args=[credential.pk]), {"grant": grant}
                )
                self.assertContains(response, "busy", status_code=409)
                check.assert_not_called()
            finally:
                release.set()
            other.result(timeout=5)


class ProbeTests(UnitTestCase):
    @patch("credentials.connection_probe.github_get")
    def test_permissions_feedback_is_curated(self, read):
        read.return_value = (403, {"X-GitHub-SSO": "private-authorization-url"}, {})
        repository_path = "/repos/example/repository"
        result = check_github("token", repository_path)
        self.assertIn("single sign-on", result.details[0])
        self.assertNotIn("authorization-url", repr(result))
        read.assert_called_once_with(repository_path, "token")
        read.reset_mock()
        read.return_value = (
            200,
            {"X-OAuth-Scopes": "repo, arbitrary-secret"},
            {"id": 3},
        )
        result = check_github("token", repository_path)
        self.assertIn("classic repo scope", repr(result))
        self.assertNotIn("arbitrary-secret", repr(result))
        read.assert_called_once_with(repository_path, "token")

    @patch("credentials.connection_probe.inspect_json")
    def test_rejects_metadata_internal_and_service_addresses(self, request):
        with patch(
            "credentials.connection_probe.connected_ipv4_networks",
            return_value=[IPv4Network("172.19.0.0/16")],
        ):
            for address in (
                "127.0.0.1",
                "169.254.169.254",
                "172.19.0.1",
                "172.19.0.4",
                "100.100.100.200",
                "168.63.129.16",
            ):
                with self.subTest(address=address), self.assertRaises(ValueError):
                    ollama_tags(f"http://{address}:11434")
        request.assert_not_called()

    @patch("credentials.connection_probe.inspect_json")
    @patch("credentials.connection_probe.connected_ipv4_networks", return_value=[])
    def test_pins_external_address_and_allows_only_tags(self, networks, request):
        request.return_value = (
            200,
            {},
            {
                "models": [
                    {"name": "fixture:latest"},
                    {"model": "fixture:latest"},
                    {"name": "<invalid>"},
                    None,
                ]
            },
        )
        result = check_ollama(
            '{"provider":"ollama","base_url":"http://192.168.1.20:11434"}'
        )
        self.assertEqual(result.models, ["fixture:latest"])
        connection, path, headers = request.call_args.args
        self.assertEqual(connection.host, "192.168.1.20")
        self.assertEqual(path, "/api/tags")
        self.assertEqual(headers, {"Host": "192.168.1.20:11434"})

    def test_transport_get_redirect_and_size_limits(self):
        connection = MagicMock()
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 302
        response.headers = {"Location": "http://private.example"}
        self.assertEqual(
            inspect_json(connection, "/api/tags", {}), (302, response.headers, {})
        )
        connection.request.assert_called_once_with("GET", "/api/tags", headers={})
        response.read.assert_not_called()
        response.status = 200
        response.getheader.side_effect = ("identity", str(2**20))
        with self.assertRaises(ValueError):
            inspect_json(connection, "/api/tags", {})
        response.read.assert_not_called()
