import base64
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from vibearr_runner.compact_connections import (
    CompactConnections,
    ConnectionServer,
    MediationClient,
)
from vibearr_runner.login_protocol import (
    CLAUDE_PARAMETERS,
    CLAUDE_SCOPES,
    CLAUDE_URL,
    CODEX_URL,
    LIFETIME,
    PREFIX,
)

from .managed_login import save_login
from .provider_login import ProviderLogin


BROWSER_KEY = "b" * 64
STATE = "s" * 43
MANUAL_URL = (
    CLAUDE_URL
    + "?"
    + urlencode(
        {
            **CLAUDE_PARAMETERS,
            "scope": " ".join(sorted(CLAUDE_SCOPES)),
            "state": STATE,
            "code_challenge": "c" * 43,
        }
    )
)
USER_CODE = "one-time-code#" + STATE
CODEX_TEST_ID = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlLXVzZXIifQ.fixture-signature"
FIXTURE = """
import json
from pathlib import Path
import sys
import time

provider, url, account, control = sys.argv[1:]
home = Path.cwd()

def save_codex():
    (home / ".codex/auth.json").write_text(json.dumps({
        "auth_mode": "chatgpt", "tokens": {
            "access_token": "private-fake-access", "refresh_token": "private-fake-refresh",
            "id_token": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlLXVzZXIifQ.fixture-signature",
            "account_id": account,
        }
    }))

def send(request_id, subtype="success", **body):
    print(json.dumps({"type": "control_response", "response": {
        "subtype": subtype, "request_id": request_id, "response": body,
    }}), flush=True)

if provider == "codex":
    print("  \\x1b[4m" + url + "\\x1b[0m  ", flush=True)
    print("  \\x1b[1mABCD-EFGHI\\x1b[0m  ", flush=True)
    while not Path(control).exists():
        time.sleep(.02)
    if Path(control).read_text() == "deny":
        sys.exit(1)
    save_codex()
    sys.exit(0)

for line in sys.stdin:
    event = json.loads(line)
    assert event["type"] == "control_request"
    request = event["request"]
    request_id = event["request_id"]
    if request_id == "initialize":
        assert request == {"subtype": "initialize"}
        send(request_id)
    elif request_id == "authorize":
        assert request == {"subtype": "claude_authenticate", "loginWithClaudeAi": True}
        send(request_id, manualUrl=url, automaticUrl="http://localhost:9000", secret="private-fake-output")
    else:
        assert request_id == "complete" and request["subtype"] == "claude_oauth_callback"
        assert request["state"] == "s" * 43
        if request["authorizationCode"] != "one-time-code":
            send(request_id, subtype="error", error="private-fake-denial")
            continue
        (home / ".claude").mkdir()
        (home / ".claude/.credentials.json").write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "private-fake-access", "refreshToken": "private-fake-refresh",
                "scopes": ["user:profile", "user:inference"],
            }
        }))
        (home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"accountUuid": account, "organizationUuid": "fixture-org", "emailAddress": "private-email"}
        }))
        send(request_id, account={"email": "private-email"})
"""


@contextmanager
def idle_login_processes():
    # These fixture runners share the test task's process namespace.
    with (
        patch("vibearr_runner.browser_login.task_pids", return_value=[]),
        patch("vibearr_runner.compact_connections.task_pids", return_value=[]),
        patch("vibearr_executor.provider_login.task_pids", return_value=[]),
    ):
        yield


class LoginFixture:
    def __init__(self, root):
        self.root = root
        self.control = root / "fixture-control"
        self.account = "fixture-account"
        self.codex_url = CODEX_URL
        self.claude_url = MANUAL_URL
        self.offset = 0
        self.commands = []
        work = root / "work"
        work.mkdir(parents=True, exist_ok=True)
        with ExitStack() as fixtures:
            fixtures.enter_context(idle_login_processes())
            self.manager = CompactConnections(
                root / "state", None, login_root=root / "logins", now=self.now
            )
            self.fixtures = fixtures.pop_all()
        self.manager.browser_login.work = work
        self.manager.browser_login.launch = self.launch

    def now(self):
        return time.time() + self.offset

    def launch(self, provider, home, proxy):
        popen = subprocess.Popen

        def start(command, **settings):
            self.commands.append(command)
            for key in ("user", "group", "extra_groups"):
                settings.pop(key)
            url = self.codex_url if provider == "codex" else self.claude_url
            return popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    FIXTURE,
                    provider,
                    url,
                    self.account,
                    str(self.control),
                ],
                **settings,
            )

        with patch(
            "vibearr_executor.provider_login.subprocess.Popen", side_effect=start
        ):
            return ProviderLogin(provider, home, proxy)

    def start_server(self, key=BROWSER_KEY):
        self.server = ConnectionServer(
            ("127.0.0.1", 0), self.manager, "c" * 64, "w" * 64, browser_key=lambda: key
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        with self.fixtures:
            if hasattr(self, "server"):
                self.server.shutdown()
                self.thread.join()
                self.server.server_close()
            self.manager.close()


class RunnerBrowserLoginTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary)
        self.fixture = LoginFixture(self.root / "fixture")
        self.addCleanup(self.fixture.close)
        self.enterContext(patch("vibearr_runner.browser_login.os.chown"))
        self.fixture.start_server()
        self.client = MediationClient(self.fixture.origin, BROWSER_KEY, timeout=2)

    def intent(self, provider):
        return {
            "provider": provider,
            "credential_id": 1,
            "operation": str(uuid4()),
            "session": "f" * 64,
            "runner": 1,
            "version": 1,
            "expires_at": self.fixture.now() + LIFETIME,
            "account": "",
        }

    def request(self, action, payload):
        return self.client.request(PREFIX + action, payload)

    def until(self, payload, state):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            result = self.request("status", payload)
            if state == "connected" and result["state"] == "candidate":
                result = self.request(
                    "commit", {**payload, "approved_account": result["account"]}
                )
            if result["state"] == state:
                return result
            time.sleep(0.02)
        self.fail(f"Provider fixture never reached {state}.")

    def test_codex_device_flow_and_same_scope_receipt(self):
        intent = self.intent("codex")
        self.assertEqual(self.request("start", intent), {"state": "starting"})
        observed = self.until(intent, "challenge")
        self.assertEqual(
            observed, {"state": "challenge", "url": CODEX_URL, "code": "ABCD-EFGHI"}
        )
        other = {**intent, "session": "a" * 64}
        self.assertEqual(self.request("status", other), {"state": "expired"})
        self.fixture.control.write_text("approve")
        candidate = self.until(intent, "candidate")
        self.assertFalse(self.fixture.manager.status("codex", 1)["available"])
        with self.assertRaises(ValueError):
            self.request("commit", {**intent, "approved_account": "1" * 64})
        succeeded = self.request(
            "commit", {**intent, "approved_account": candidate["account"]}
        )
        self.assertEqual(self.request("status", intent), succeeded)
        self.assertEqual(self.request("status", other), {"state": "expired"})
        self.assertEqual(self.fixture.commands, [["codex", "login", "--device-auth"]])
        self.assertTrue(self.fixture.manager.status("codex", 1)["available"])

    def test_claude_accepts_one_matched_callback_and_curates_result(self):
        intent = self.intent("claude")
        self.request("start", intent)
        self.assertEqual(
            self.until(intent, "challenge"), {"state": "challenge", "url": MANUAL_URL}
        )
        grant = self.fixture.manager.browser_login.grant["token"]
        self.assertEqual(
            self.fixture.manager.grant(grant, host="platform.claude.com"),
            {"provider": "claude"},
        )
        with self.assertRaises(ValueError):
            self.fixture.manager.grant(grant, host="api.anthropic.com")
        with self.assertRaises(ValueError):
            self.request("submit", {**intent, "code": "one-time-code#" + "x" * 43})
        self.assertEqual(
            self.request("submit", {**intent, "code": USER_CODE}),
            {"state": "authorizing"},
        )
        with self.assertRaises(ValueError):
            self.request("submit", {**intent, "code": USER_CODE})
        self.until(intent, "connected")
        files = self.fixture.manager._login("claude", 1)
        self.assertNotIn("private-email", json.dumps(files))
        self.assertNotIn("receipt", files)
        self.assertIn("--tools", self.fixture.commands[0])

    def test_expiry_releases_process_and_rejects_unapproved_url(self):
        intent = self.intent("claude")
        self.fixture.claude_url = "https://claude.com.evil/cai/oauth/authorize"
        self.request("start", intent)
        self.until(intent, "failed")
        self.fixture.claude_url = MANUAL_URL
        intent = self.intent("claude")
        self.request("start", intent)
        self.until(intent, "challenge")
        self.fixture.offset = LIFETIME + 1
        self.assertEqual(self.request("status", intent), {"state": "expired"})
        self.assertFalse(self.fixture.manager.status("claude", 1)["available"])
        self.assertFalse(list(self.fixture.manager.browser_login.work.iterdir()))

    def test_only_the_browser_key_can_reach_the_browser_channel(self):
        for wrong in ("c" * 64, "w" * 64, "r" * 64):
            with self.assertRaises(ValueError):
                MediationClient(self.fixture.origin, wrong).request(
                    PREFIX + "inspect", {"provider": "codex", "credential_id": 1}
                )

    def test_residual_login_uid_blocks_start_execution_and_usage(self):
        manager = self.fixture.manager
        with (
            patch("vibearr_runner.browser_login.task_pids", return_value=[123]),
            patch("vibearr_runner.compact_connections.task_pids", return_value=[123]),
        ):
            with self.assertRaises(ValueError):
                self.request("start", self.intent("codex"))
            with self.assertRaisesRegex(ValueError, "prior login process"):
                manager._lock_login()
            with self.assertRaisesRegex(ValueError, "login lease"):
                manager.usage("codex", 1)
        self.request("start", self.intent("codex"))

    def test_oversized_cli_replacement_preserves_previous_login(self):
        root = self.fixture.manager.login_root
        files = {
            ".codex/auth.json": {
                "tokens": dict(
                    access_token="access",
                    refresh_token="refresh",
                    id_token=CODEX_TEST_ID,
                    account_id="acct",
                )
            }
        }
        save_login("codex", 1, files, root=root)
        files[".codex/auth.json"]["tokens"]["access_token"] = "x" * 13000
        with self.assertRaises(ValueError):
            save_login("codex", 1, files, root=root)
        self.assertTrue(self.fixture.manager.status("codex", 1)["available"])

    def test_reconnect_rejects_another_user_of_the_same_chatgpt_workspace(self):
        intent = self.intent("codex")
        self.request("start", intent)
        self.until(intent, "challenge")
        self.fixture.control.write_text("approve")
        self.until(intent, "connected")
        manager = self.fixture.manager
        files = manager._login("codex", 1)
        selected = manager.status("codex", 1)
        other_user = (
            base64.urlsafe_b64encode(json.dumps({"sub": "other-user"}).encode())
            .decode()
            .rstrip("=")
        )
        for token in (
            f"eyJhbGciOiJSUzI1NiJ9.{other_user}.fixture-signature",
            "legacy-incomplete-id",
        ):
            files[".codex/auth.json"]["tokens"]["id_token"] = token
            with self.assertRaises(ValueError):
                save_login("codex", 1, files, root=manager.login_root)
            self.assertEqual(manager.status("codex", 1), selected)

    def test_wrong_app_account_cannot_use_replaced_runner_login(self):
        intent = self.intent("codex")
        self.request("start", intent)
        self.until(intent, "challenge")
        self.fixture.control.write_text("approve")
        receipt = self.until(intent, "connected")
        manager = self.fixture.manager
        path = manager._login_path("codex", 1)
        files = manager._login("codex", 1)
        path.unlink()
        files[".codex/auth.json"]["tokens"]["account_id"] = "unrelated-account"
        save_login("codex", 1, files, root=manager.login_root)
        controller = MediationClient(self.fixture.origin, "c" * 64)
        data = {"provider": "codex", "credential_id": 1, "account": receipt["account"]}
        self.assertEqual(
            controller.request("/v4/connections/status", data), {"available": False}
        )
        with self.assertRaises(ValueError):
            controller.request("/v4/usage/read", data)

    def test_permanent_cleanup_erases_corrupt_record_and_interrupted_write(self):
        path = self.fixture.manager._login_path("codex", 1)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 16385)
        path.with_suffix(".pending").write_bytes(b"interrupted private write")
        self.assertEqual(
            self.request(
                "disconnect",
                {
                    "provider": "codex",
                    "credential_id": 1,
                    "before": 0,
                    "permanent": True,
                },
            ),
            {"state": "disconnected"},
        )
        self.assertFalse(path.exists())
        self.assertFalse(path.with_suffix(".pending").exists())

    def test_disconnect_cleanup_removes_an_older_attempt_committed_after_cutoff(self):
        intent = self.intent("codex")
        self.request("start", intent)
        self.until(intent, "challenge")
        before = self.fixture.now()
        self.fixture.control.write_text("approve")
        self.until(intent, "connected")
        manager = self.fixture.manager
        files = manager._login("codex", 1)
        self.request(
            "disconnect",
            {
                "provider": "codex",
                "credential_id": 1,
                "before": before,
                "permanent": False,
            },
        )
        self.assertFalse(manager.status("codex", 1)["available"])
        with self.assertRaisesRegex(ValueError, "predates"):
            save_login(
                "codex", 1, files, root=manager.login_root, started_at=before - 1
            )
        self.request(
            "disconnect",
            {
                "provider": "codex",
                "credential_id": 1,
                "before": before,
                "permanent": False,
            },
        )
        self.assertFalse(manager.status("codex", 1)["available"])
        save_login("codex", 1, files, root=manager.login_root, started_at=before + 1)
        self.request(
            "disconnect",
            {
                "provider": "codex",
                "credential_id": 1,
                "before": before,
                "permanent": False,
            },
        )
        self.assertTrue(manager.status("codex", 1)["available"])

    def test_invalid_provider_challenge_preserves_the_previous_login(self):
        intent = self.intent("claude")
        self.request("start", intent)
        self.until(intent, "challenge")
        self.request("submit", {**intent, "code": USER_CODE})
        self.until(intent, "connected")
        selected = self.fixture.manager.status("claude", 1)
        self.fixture.claude_url = "https://claude.com.invalid/cai/oauth/authorize"
        second = self.intent("claude")
        self.request("start", second)
        self.until(second, "failed")
        self.assertEqual(self.fixture.manager.status("claude", 1), selected)
