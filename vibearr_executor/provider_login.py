"""Run the pinned providers' authentication commands in a clean private home."""

import json
import os
import re
import signal
import subprocess
import time

from vibearr_runner.login_protocol import (
    CALLBACK,
    CODEX_URL,
    DEVICE_CODE,
    challenge,
    claude_state,
)
from .worker import task_pids

COLOR = re.compile(r"\x1b\[[0-9;]*m")


class ProviderLogin:
    def __init__(self, provider, home, proxy):
        self.provider = provider
        self.response = {}
        self.outcome = None
        self.buffer = b""
        self.device_url_seen = False
        self.submitted = False
        environment = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "NO_COLOR": "1",
            "HTTPS_PROXY": proxy,
            "HTTP_PROXY": proxy,
            "NO_PROXY": "localhost,127.0.0.1",
        }
        if provider == "codex":
            directory = home / ".codex"
            directory.mkdir(mode=0o700)
            os.chown(directory, 1000, 1000)
            config = directory / "config.toml"
            config.write_text(
                'forced_login_method = "chatgpt"\ncli_auth_credentials_store = "file"\n'
            )
            config.chmod(0o644)
            command = ["codex", "login", "--device-auth"]
        else:
            # Claude's stand-alone auth subcommand only handles loopback completion.
            # The pinned SDK control channel accepts its manual OAuth callback.
            command = [
                "claude",
                "--print",
                "--verbose",
                "--input-format=stream-json",
                "--output-format=stream-json",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--tools",
                "",
                "--disable-slash-commands",
                "--no-session-persistence",
                "--setting-sources",
                "",
            ]
        self.process = subprocess.Popen(
            command,
            env=environment,
            cwd=home,
            user=1000,
            group=1000,
            extra_groups=[],
            start_new_session=True,
            stdin=subprocess.PIPE if provider == "claude" else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if provider == "claude" else subprocess.STDOUT,
        )
        try:
            os.set_blocking(self.process.stdout.fileno(), False)
            if self.provider == "claude":
                self._send("initialize", {"subtype": "initialize"})
                self._send(
                    "authorize",
                    {"subtype": "claude_authenticate", "loginWithClaudeAi": True},
                )
        except (OSError, ValueError):
            self.close()
            raise

    def _send(self, request_id, request):
        self.process.stdin.write(
            json.dumps(
                {
                    "type": "control_request",
                    "request_id": request_id,
                    "request": request,
                }
            ).encode()
            + b"\n"
        )
        self.process.stdin.flush()

    def submit(self, code):
        match = CALLBACK.fullmatch(code)
        if (
            self.provider != "claude"
            or not self.response
            or self.submitted
            or not match
            or match[2] != claude_state(self.response["url"])
        ):
            raise ValueError("The authorization code does not match this sign-in.")
        self.submitted = True
        self._send(
            "complete",
            {
                "subtype": "claude_oauth_callback",
                "authorizationCode": match[1],
                "state": match[2],
            },
        )

    def _line(self, line):
        if self.provider == "codex":
            line = COLOR.sub("", line).strip()
            if line == CODEX_URL:
                self.device_url_seen = True
            if self.device_url_seen and DEVICE_CODE.fullmatch(line):
                self.response = challenge(self.provider, CODEX_URL, line)
            return
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict) or message.get("type") != "control_response":
            return
        control = message.get("response")
        if not isinstance(control, dict) or control.get("request_id") not in {
            "authorize",
            "complete",
        }:
            return
        if control.get("subtype") != "success":
            self.outcome = False
        elif control["request_id"] == "authorize":
            self.response = challenge(self.provider, control["response"]["manualUrl"])
        elif self.submitted:
            self.outcome = True

    def update(self):
        if self.outcome is not None:
            return
        try:
            chunk = os.read(self.process.stdout.fileno(), 32768)
        except BlockingIOError:
            return
        if not chunk:
            result = self.process.poll()
            if result is not None:
                self.outcome = (
                    self.provider == "codex" and result == 0 and bool(self.response)
                )
            return
        self.buffer += chunk
        lines = self.buffer.split(b"\n")
        self.buffer = lines.pop()
        for line in lines:
            self._line(line.decode("utf-8", "replace").strip())
        if len(self.buffer) > 32768:
            self.outcome = False

    def close(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait(timeout=2)
        # Under the runner's exclusive login lease, UID 1000 belongs to this sign-in.
        deadline = time.monotonic() + 2
        while children := task_pids():
            for child in children:
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(child, os.WNOHANG)
                except ChildProcessError:
                    pass
            if time.monotonic() >= deadline:
                raise OSError("Login descendants are still present.")
            time.sleep(0.01)
        for stream in (self.process.stdin, self.process.stdout):
            if stream:
                stream.close()
