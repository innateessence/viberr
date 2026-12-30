"""Offline model-facing tool contract for the actual installed native CLI."""

import base64
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch
import zlib

from viberr_runner.native_conformance import parse_role_result

from .artifacts import pack
from .contracts import canonical
from .native_task import project_invocation
from .project_model import (
    CANDIDATE,
    CAPTURES,
    COMPLETION,
    FAILURE,
    HANDOFF,
    SCRATCH,
    SOURCE,
)
from .project_model_output import forward_events

ROLES = (
    "intake",
    "specification",
    "build",
    "reviewer-code",
    "reviewer-security",
    "reviewer-ux",
    "reviewer-ui",
    "decision",
)
PROVIDERS = ("codex", "claude", "opencode")
VISUAL = ("reviewer-ux", "reviewer-ui")


def fixture_png():
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    pixels = (b"\0" + bytes((20, 120, 200)) * 64) * 64
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        (
            chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)),
            chunk(b"IDAT", zlib.compress(pixels)),
            chunk(b"IEND", b""),
        )
    )


PNG_DATA = base64.b64encode(fixture_png()).decode()


class ModelEndpoint(ThreadingHTTPServer):
    def __init__(self, callback, *, port=0):
        self.callback = callback
        self.requests = []
        self.paths = []
        self.failure = None
        super().__init__(("127.0.0.1", port), ModelHandler)


class ModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.paths.append(("GET", self.path))
        payload = canonical({"models": []})
        self.respond(payload, "application/json")

    def do_POST(self):
        self.server.paths.append(("POST", self.path))
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 4 * 1024 * 1024:
                raise ValueError("Fixture request exceeds its limit.")
            body = json.loads(self.rfile.read(length))
            if self.path.endswith("/analytics-events/events"):
                self.respond(b"{}", "application/json")
                return
            self.server.requests.append((self.path, body))
            payload = self.server.callback(len(self.server.requests), body)
            self.respond(payload, "text/event-stream")
        except Exception as error:
            if self.server.failure is None:
                self.server.failure = error
            self.respond(b"{}", "application/json", status=422)

    def respond(self, content, content_type, *, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def fake_login(home):
    def segment(value):
        return base64.urlsafe_b64encode(canonical(value)).rstrip(b"=").decode()

    claims = {
        "sub": "viberr-offline-fixture",
        "email": "fixture@example.invalid",
        "exp": 4102444800,
        "https://api.openai.com/auth": {"chatgpt_account_id": "viberr-offline-fixture"},
    }
    token = segment({"alg": "RS256"}) + "." + segment(claims) + ".offline-fixture"
    (home / ".codex" / "auth.json").write_bytes(
        canonical(
            {
                "auth_mode": "chatgpt",
                "last_refresh": datetime.now(timezone.utc).isoformat(),
                "tokens": {
                    "access_token": token,
                    "id_token": token,
                    "refresh_token": "offline-fixture",
                    "account_id": "viberr-offline-fixture",
                },
            }
        )
    )


def response_events(number, item):
    response = {
        "id": f"resp_fixture_{number}",
        "object": "response",
        "status": "completed",
        "output": [item],
        "usage": {
            "input_tokens": 1,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 1,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 2,
        },
    }
    events = (
        {
            "type": "response.created",
            "response": {**response, "status": "in_progress", "output": []},
        },
        {"type": "response.output_item.added", "output_index": 0, "item": item},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": response},
    )
    return b"".join(b"data: " + canonical(event) + b"\n\n" for event in events)


def complete_text(number):
    return response_events(
        number,
        {
            "id": "msg_fixture",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "{}", "annotations": []}],
        },
    )


def codex_tool(number, tool, arguments, *, namespace=None):
    item = {
        "type": "function_call",
        "id": f"fc_fixture_{number}",
        "call_id": f"call_fixture_{number}",
        "name": tool,
        "arguments": canonical(arguments).decode(),
        "status": "completed",
    }
    if namespace is not None:
        item["namespace"] = namespace
    return response_events(number, item)


def anthropic_events(block, *, reason):
    if block["type"] == "tool_use":
        initial = {**block, "input": {}}
        change = {
            "type": "input_json_delta",
            "partial_json": canonical(block["input"]).decode(),
        }
    else:
        initial = {**block, "text": ""}
        change = {"type": "text_delta", "text": block["text"]}
    events = (
        {
            "type": "message_start",
            "message": {
                "id": "msg_fixture",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": initial},
        {"type": "content_block_delta", "index": 0, "delta": change},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": reason, "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    )
    return b"".join(
        b"event: " + event["type"].encode() + b"\ndata: " + canonical(event) + b"\n\n"
        for event in events
    )


def ollama_events(delta, *, reason):
    envelope = {
        "object": "chat.completion.chunk",
        "id": "chatcmpl-fixture",
        "created": 1,
        "model": "offline-fixture",
    }
    first = {
        **envelope,
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }
    last = {
        **envelope,
        "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    return (
        b"data: "
        + canonical(first)
        + b"\n\ndata: "
        + canonical(last)
        + b"\n\ndata: [DONE]\n\n"
    )


def provider_tool(provider, number, name, arguments):
    if provider == "codex":
        return codex_tool(number, name, arguments, namespace="mcp__project_source")
    if provider == "claude":
        return anthropic_events(
            {
                "type": "tool_use",
                "id": f"toolu_fixture_{number}",
                "name": f"mcp__project_source__{name}",
                "input": arguments,
            },
            reason="tool_use",
        )
    return ollama_events(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"call_fixture_{number}",
                    "type": "function",
                    "function": {
                        "name": f"project_source_{name}",
                        "arguments": canonical(arguments).decode(),
                    },
                }
            ],
        },
        reason="tool_calls",
    )


def provider_complete(provider, number):
    if provider == "codex":
        return complete_text(number)
    if provider == "claude":
        return anthropic_events({"type": "text", "text": "{}"}, reason="end_turn")
    return ollama_events({"role": "assistant", "content": "{}"}, reason="stop")


def image_data(value):
    if isinstance(value, list):
        return any(image_data(item) for item in value)
    if not isinstance(value, dict):
        return False
    if value.get("type") in {
        "image",
        "image_url",
        "input_image",
    } and PNG_DATA in json.dumps(value):
        return True
    return any(image_data(item) for item in value.values())


@skipUnless(
    os.environ.get("VIBERR_TEST_PROJECT_MODEL_CLI") == "1",
    "disposable offline worker CLI fixture",
)
class ProjectModelCLITests(TestCase):
    def setUp(self):
        self.assertTrue(Path("/.dockerenv").is_file())
        self.assertEqual(os.listdir("/sys/class/net"), ["lo"])
        for root in (SOURCE.parent, CANDIDATE.parent):
            self.assertTrue(root.is_dir())
            self.assertEqual(
                list(root.iterdir()), [], f"{root} must be a disposable, empty tmpfs."
            )
            self.addCleanup(self.clean, root)
        CANDIDATE.mkdir()
        SCRATCH.mkdir(parents=True)
        self.source = b"Project model fixture; literal @/secrets/backend and $(false) are inert.\n"
        self.sentinel = "Offline private context unit witness."
        (CANDIDATE / "Project notes.txt").write_bytes(self.source)
        SOURCE.write_bytes(pack({"Project notes.txt": (0o644, self.source)}))
        SOURCE.chmod(0o444)
        SOURCE.with_name("context").write_text(self.sentinel)

    @staticmethod
    def clean(root):
        for path in root.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()

    def run_provider(self, provider, role, callback):
        model = {
            "codex": "gpt-5.4",
            "claude": "claude-sonnet-4-6",
            "opencode": "offline-fixture",
        }[provider]
        port = 3130 if provider == "opencode" else 0
        model_calls = []

        def respond(_number, body):
            if provider == "opencode" and not body.get("tools"):
                return provider_complete(provider, 0)
            model_calls.append(body)
            return callback(len(model_calls), body)

        with (
            ModelEndpoint(respond, port=port) as server,
            TemporaryDirectory() as directory,
        ):
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            home = Path(directory)
            environment = {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": directory,
                "VIBERR_FACTORY_ROLE": role,
                "NO_PROXY": "127.0.0.1",
                "TMPDIR": directory,
            }
            try:
                with patch.dict(os.environ, environment, clear=True):
                    arguments, prompt, cwd = project_invocation(
                        provider,
                        model,
                        home,
                        {"factory_role": role, "prompt": "Offline data tool fixture."},
                    )
                    url = f"http://127.0.0.1:{server.server_port}"
                    if provider == "codex":
                        fake_login(home)
                        arguments[-1:-1] = [
                            "-c",
                            f"chatgpt_base_url={json.dumps(url)}",
                            "-c",
                            'model_provider="viberr_fixture"',
                            "-c",
                            'model_providers.viberr_fixture.name="Offline fixture"',
                            "-c",
                            f"model_providers.viberr_fixture.base_url={json.dumps(url)}",
                            "-c",
                            'model_providers.viberr_fixture.wire_api="responses"',
                            "-c",
                            "model_providers.viberr_fixture.requires_openai_auth=false",
                        ]
                    elif provider == "claude":
                        os.environ.update(
                            ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY="offline-fixture"
                        )
                    try:
                        result = subprocess.run(
                            arguments,
                            cwd=cwd,
                            input=prompt,
                            capture_output=True,
                            timeout=10,
                        )
                    except subprocess.TimeoutExpired as error:
                        if server.failure is not None:
                            raise server.failure from None
                        self.fail(
                            f"{provider} did not finish ({server.paths}): "
                            + (error.stdout or b"").decode()[-3000:]
                            + (error.stderr or b"").decode()[-3000:]
                        )
            finally:
                server.shutdown()
                worker.join(3)
            if server.failure is not None:
                raise server.failure
            self.assertEqual(
                result.returncode, 0, (result.stdout + result.stderr).decode()[-4000:]
            )
            return model_calls, result.stdout

    def assert_inventory(self, provider, role, body):
        self.assertNotIn(self.sentinel, json.dumps(body))
        wanted = {"list_files", "read_file", "search_text"}
        if role == "build":
            wanted.add("edit_file")
        if role in VISUAL:
            wanted.add("read_image")
        if provider == "codex":
            # The pinned CLI retains generic MCP resource methods and noninteractive input.
            # The companion wire test verifies both report errors without exposing data.
            specs = {item["name"]: item for item in body["tools"]}
            self.assertEqual(
                set(specs),
                {
                    "list_mcp_resource_templates",
                    "list_mcp_resources",
                    "read_mcp_resource",
                    "request_user_input",
                    "mcp__project_source",
                },
            )
            self.assertEqual(
                {item["name"] for item in specs["mcp__project_source"]["tools"]}, wanted
            )
        elif provider == "claude":
            self.assertEqual(
                {item["name"] for item in body["tools"]},
                {f"mcp__project_source__{name}" for name in wanted},
            )
        else:
            self.assertEqual(
                {item["function"]["name"] for item in body["tools"]},
                {f"project_source_{name}" for name in wanted},
            )

    def test_codex_tool_inventory(self):
        def respond(number, body):
            self.assert_inventory("codex", "intake", body)
            if number == 1:
                return codex_tool(
                    number,
                    "read_file",
                    {"path": "Project notes.txt"},
                    namespace="mcp__project_source",
                )
            if number == 2:
                self.assertIn(self.source.decode().rstrip(), json.dumps(body["input"]))
                return codex_tool(
                    number,
                    "read_mcp_resource",
                    {"server": "project_source", "uri": "file:///input/context"},
                )
            if number == 3:
                inputs = [
                    entry
                    for entry in body["input"]
                    if entry.get("call_id") == "call_fixture_2"
                ]
                self.assertIn("error", json.dumps(inputs).lower())
                return codex_tool(
                    number,
                    "request_user_input",
                    {
                        "questions": [
                            {
                                "id": "offline",
                                "header": "Offline",
                                "question": "Offline fixture",
                                "options": [
                                    {"label": "One", "description": "One"},
                                    {"label": "Two", "description": "Two"},
                                ],
                            }
                        ]
                    },
                )
            if number == 4:
                inputs = [
                    entry
                    for entry in body["input"]
                    if entry.get("call_id") == "call_fixture_3"
                ]
                self.assertTrue(inputs, body["input"][-3:])
                self.assertRegex(
                    json.dumps(inputs).lower(), "unavailable|not supported|error|empty"
                )
            return complete_text(number)

        requests, _ = self.run_provider("codex", "intake", respond)
        self.assertEqual(len(requests), 4)
        self.assertTrue(COMPLETION.is_file())

    def test_role_payloads(self):
        HANDOFF.mkdir()
        (HANDOFF / "generated").write_bytes(b"Sealed generated handoff.")
        native = CAPTURES[1]
        native.mkdir()
        (native / "render.png").write_bytes(base64.b64decode(PNG_DATA))
        for provider in PROVIDERS:
            for role in ROLES:
                with self.subTest(provider=provider, role=role):
                    self.clean(SCRATCH)
                    generated = CANDIDATE / "Exported handoff"
                    generated.unlink(missing_ok=True)

                    def respond(number, body):
                        self.assert_inventory(provider, role, body)
                        if number == 1:
                            if role == "build":
                                return provider_tool(
                                    provider,
                                    number,
                                    "edit_file",
                                    {
                                        "path": generated.name,
                                        "sha256": None,
                                        "action": "copy_handoff",
                                        "handoff": "generated",
                                    },
                                )
                            if role in VISUAL:
                                return provider_tool(
                                    provider,
                                    number,
                                    "read_image",
                                    {"path": "native/render.png"},
                                )
                            return provider_tool(
                                provider,
                                number,
                                "read_file",
                                {"path": "Project notes.txt"},
                            )
                        self.assertEqual(number, 2)
                        if role in VISUAL:
                            self.assertTrue(
                                image_data(body),
                                (body.get("input") or body.get("messages"))[-1],
                            )
                        elif role == "build":
                            self.assertIn(generated.name, json.dumps(body))
                            self.assertEqual(
                                generated.read_bytes(), b"Sealed generated handoff."
                            )
                        else:
                            self.assertIn(
                                self.source.decode().rstrip(),
                                json.dumps(
                                    (body.get("input") or body.get("messages"))[-1]
                                ),
                            )
                        return provider_complete(provider, number)

                    calls, output = self.run_provider(provider, role, respond)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(COMPLETION.is_file())
                    self.assertFalse(FAILURE.exists())
                    protected = BytesIO()
                    forward_events(provider, role, BytesIO(output), protected)
                    self.assertNotIn(self.source.rstrip(), protected.getvalue())
                    self.assertNotIn(PNG_DATA.encode(), protected.getvalue())
                    self.assertEqual(
                        parse_role_result(provider, protected.getvalue())["payload"], {}
                    )
