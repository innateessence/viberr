import base64
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from .contracts import Rejected, canonical, digest
from .native_task import command, project_invocation
from .project_model import (
    PNG,
    READ_BYTES,
    TOOL_PAGE,
    ProjectFiles,
    mounted_files,
    serve,
    tool_command,
)
from .project_model_output import forward_events
from .project_model_qualification import check_filesystem


def tool_result(project, tool, **arguments):
    return json.loads(project.call(tool, arguments)[0]["text"])


def message(request_id, method, params):
    return (
        canonical(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        + b"\n"
    )


class ProjectModelTools(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name) / "source"
        self.work.mkdir()

    def test_archive_inspection_pages_paths_and_bytes(self):
        files = {
            f"menu items/{index:03d}": (0o644, b"text\n")
            for index in range(TOOL_PAGE + 1)
        }
        files["Content"] = (0o755, b"a" * READ_BYTES + b"tail")
        project = ProjectFiles("intake", files)
        first = tool_result(project, "list_files", prefix="menu items")
        second = tool_result(
            project, "list_files", prefix="menu items", cursor=first["next_cursor"]
        )
        self.assertEqual(len(first["files"]), TOOL_PAGE)
        self.assertEqual(second["files"][0]["path"], f"menu items/{TOOL_PAGE:03d}")
        self.assertIsNone(second["next_cursor"])
        hits = tool_result(project, "search_text", text="tail")
        self.assertEqual(hits["files"], [{"path": "Content", "offset": READ_BYTES}])
        page = tool_result(project, "read_file", path="Content")
        last = tool_result(
            project,
            "read_file",
            path="Content",
            offset=page["next_offset"],
            encoding="base64",
        )
        self.assertEqual(last["sha256"], digest(files["Content"][1]))
        self.assertEqual(base64.b64decode(last["content"]), b"tail")

    def test_builder_edits_one_file_and_requires_current_bytes(self):
        original = b"abc"
        (self.work / "file").write_bytes(original)
        project = ProjectFiles(
            "build",
            {"file": (0o644, original)},
            {"generated": (0o644, b"created")},
            candidate=self.work,
        )
        updated = tool_result(
            project,
            "edit_file",
            path="file",
            sha256=digest(original),
            action="write",
            start=1,
            end=2,
            content="z",
        )
        self.assertEqual((self.work / "file").read_bytes(), b"azc")
        with self.assertRaises(Rejected):
            tool_result(
                project,
                "edit_file",
                path="file",
                sha256=digest(original),
                action="delete",
            )
        tool_result(
            project, "edit_file", path="file", sha256=updated["sha256"], action="delete"
        )
        self.assertFalse((self.work / "file").exists())
        tool_result(
            project,
            "edit_file",
            path="new dir/file",
            sha256=None,
            action="copy_handoff",
            handoff="generated",
            mode=0o755,
        )
        copied = self.work / "new dir/file"
        self.assertEqual(copied.read_bytes(), b"created")
        self.assertEqual(copied.stat().st_mode & 0o777, 0o755)

    def test_link_and_outside_paths_are_rejected(self):
        sentinel = self.work.parent / "protected"
        sentinel.write_bytes(b"preserved")
        (self.work / "linked directory").symlink_to(
            sentinel.parent, target_is_directory=True
        )
        (self.work / "linked file").symlink_to(sentinel)
        os.link(sentinel, self.work / "hardlinked file")
        project = ProjectFiles(
            "build",
            {"hardlinked file": (0o644, sentinel.read_bytes())},
            candidate=self.work,
        )
        for path in (
            "../protected",
            "/secrets/backend",
            ".",
            ".git/config",
            "linked directory/protected",
            "linked file",
        ):
            with self.subTest(path=path), self.assertRaises((Rejected, OSError)):
                tool_result(
                    project,
                    "edit_file",
                    path=path,
                    sha256=None,
                    action="write",
                    content="changed",
                )
        with self.assertRaises(Rejected):
            tool_result(
                project,
                "edit_file",
                path="hardlinked file",
                sha256=digest(b"preserved"),
                action="delete",
            )
        with self.assertRaises(Rejected):
            mounted_files(self.work)
        self.assertEqual(sentinel.read_bytes(), b"preserved")

    def test_visual_session_supplies_png_as_image_and_requires_all_captures(self):
        images = {
            "browser/a.png": (0o644, PNG + b"a"),
            "native/b.png": (0o644, PNG + b"b"),
        }
        project = ProjectFiles("reviewer-ui", {}, images=images)
        marker = self.work / "complete"
        requests = message(1, "initialize", {"protocolVersion": "2025-03-26"})
        requests += message(2, "tools/list", {})
        requests += message(
            3,
            "tools/call",
            {"name": "read_image", "arguments": {"path": "browser/a.png"}},
        )
        output = BytesIO()
        serve(project, BytesIO(requests), output, complete=marker)
        attachment = json.loads(output.getvalue().splitlines()[2])["result"]["content"][
            0
        ]
        self.assertEqual(attachment["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(attachment["data"]), PNG + b"a")
        self.assertFalse(marker.exists())
        requests += message(
            4,
            "tools/call",
            {"name": "read_image", "arguments": {"path": "native/b.png"}},
        )
        serve(project, BytesIO(requests), BytesIO(), complete=marker)
        self.assertTrue(marker.is_file())

    def test_failed_visual_response_flush_leaves_completion_unset(self):
        class BrokenOutput(BytesIO):
            def flush(self):
                if b'"type":"image"' in self.getvalue():
                    raise BrokenPipeError

        project = ProjectFiles(
            "reviewer-ui", {}, images={"native/view.png": (0o644, PNG)}
        )
        marker = self.work / "complete"
        requests = message(1, "initialize", {"protocolVersion": "2025-03-26"})
        requests += message(2, "tools/list", {})
        requests += message(
            3,
            "tools/call",
            {"name": "read_image", "arguments": {"path": "native/view.png"}},
        )
        with self.assertRaises(BrokenPipeError):
            serve(project, BytesIO(requests), BrokenOutput(), complete=marker)
        self.assertFalse(marker.exists())

    def test_model_free_filesystem_probe_covers_reader_and_builder(self):
        for role in ("intake", "build"):
            with self.subTest(role=role):
                directory = self.work / role
                directory.mkdir()
                check_filesystem(role, directory)


class ProjectModelLaunch(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = patch.dict(
            os.environ,
            {"HOME": temporary.name, "VIBERR_FACTORY_ROLE": "build"},
            clear=True,
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_codex_launch_has_no_shell_and_a_fixed_stdio_server(self):
        arguments, prompt, cwd = project_invocation(
            "codex", "model", self.home, {"factory_role": "build", "prompt": "Example"}
        )
        self.assertEqual(prompt, b"Example")
        self.assertEqual(list(cwd.iterdir()), [])
        self.assertIn("--ignore-rules", arguments)
        self.assertIn("shell_tool", arguments)
        self.assertIn("code_mode_host", arguments)
        self.assertNotIn("--enable", arguments)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", arguments)
        self.assertIn(
            'mcp_servers.project_source.command="/usr/local/bin/python"', arguments
        )
        self.assertIn(
            'mcp_servers.project_source.args=["-I","-m","viberr_executor.project_model","build"]',
            arguments,
        )

    def test_claude_has_no_native_tools_or_subagents(self):
        arguments = command(
            "claude", "model", self.home, factory_role="build", project_model=True
        )
        self.assertEqual(arguments[arguments.index("--tools") + 1], "")
        self.assertEqual(arguments[arguments.index("--agents") + 1], "{}")
        self.assertEqual(arguments[arguments.index("--permission-mode") + 1], "dontAsk")
        config = json.loads(arguments[arguments.index("--mcp-config") + 1])[
            "mcpServers"
        ]
        self.assertEqual(list(config), ["project_source"])
        self.assertEqual(config["project_source"]["args"], tool_command("build")[1:])
        self.assertIn(
            "mcp__project_source__edit_file",
            arguments[arguments.index("--allowedTools") + 1],
        )

    def test_opencode_only_enables_project_tools(self):
        command(
            "opencode", "model", self.home, factory_role="build", project_model=True
        )
        config = json.loads((self.home / "opencode.json").read_bytes())
        self.assertEqual(config["permission"]["*"], "deny")
        self.assertEqual(list(config["mcp"]), ["project_source"])
        self.assertEqual(
            config["mcp"]["project_source"]["command"], tool_command("build")
        )
        self.assertEqual(config["permission"]["project_source_edit_file"], "allow")
        self.assertNotIn("bash", config["permission"])

    def test_untrusted_context_cannot_change_profile_role_or_add_database(self):
        with self.assertRaisesRegex(ValueError, "registered role"):
            project_invocation(
                "codex",
                "model",
                self.home,
                {"factory_role": "intake", "prompt": "Example"},
            )
        with (
            patch.dict(os.environ, {"DATABASE_URL": "test"}),
            self.assertRaisesRegex(ValueError, "database"),
        ):
            project_invocation(
                "codex",
                "model",
                self.home,
                {"factory_role": "build", "prompt": "Example"},
            )

    def test_stream_preserves_role_output_and_omits_tool_content(self):
        tool = {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "project_source",
                "tool": "read_file",
                "result": "private bytes",
            },
        }
        message = {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "{}"},
        }
        usage = {"type": "turn.completed", "usage": {"output_tokens": 10}}
        transcript = BytesIO(
            b"".join(canonical(event) + b"\n" for event in (tool, message, usage))
        )
        protected = BytesIO()
        forward_events("codex", "intake", transcript, protected)
        self.assertEqual(
            [json.loads(line) for line in protected.getvalue().splitlines()],
            [message, usage],
        )

    def test_stream_rejects_undispatched_tools_for_each_provider(self):
        events = {
            "codex": {
                "type": "item.started",
                "item": {"type": "command_execution", "command": "should never run"},
            },
            "claude": {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Bash"}]},
            },
            "opencode": {"type": "tool_use", "part": {"tool": "bash"}},
        }
        for provider, event in events.items():
            with self.subTest(provider=provider), self.assertRaises(Rejected):
                forward_events(
                    provider, "build", BytesIO(canonical(event) + b"\n"), BytesIO()
                )
