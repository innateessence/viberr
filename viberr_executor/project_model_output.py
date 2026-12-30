"""Keep native role results and usage without copying project tool data into logs."""

import json
import subprocess
import sys
from tempfile import TemporaryFile

from .contracts import MAX_ARCHIVE, Rejected
from .project_model import COMPLETION, FAILURE, SERVER, tool_names


def project_event(provider, names, event):
    kind = event.get("type")
    if provider == "codex":
        if kind in {"item.started", "item.updated", "item.completed"}:
            item = event["item"]
            category = item["type"]
            if category == "mcp_tool_call":
                if item.get("server") != SERVER or item.get("tool") not in names:
                    raise Rejected("Codex reported an unregistered project tool.")
                return False
            if category not in {"agent_message", "reasoning", "todo_list", "error"}:
                raise Rejected("Codex reported an unregistered project action.")
            return category == "agent_message" and kind == "item.completed"
        return True
    if provider == "claude":
        if kind == "assistant":
            allowed = {f"mcp__{SERVER}__{name}" for name in names}
            for block in event["message"]["content"]:
                if block.get("type") == "tool_use" and block.get("name") not in allowed:
                    raise Rejected("Claude reported an unregistered project tool.")
            return event.get("is_error") is True
        return kind in {"system", "result", "error"}
    if provider == "opencode" and kind == "tool_use":
        if event["part"].get("tool") not in {f"{SERVER}_{name}" for name in names}:
            raise Rejected("OpenCode reported an unregistered project tool.")
        return False
    return True


def forward_events(provider, role, source, target):
    names = tool_names(role)
    limit = 2 * MAX_ARCHIVE
    while line := source.readline(limit + 1):
        if len(line) > limit:
            raise Rejected("Project model event exceeds its byte limit.")
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise Rejected("Project model event must be an object.")
        if project_event(provider, names, event):
            target.write(line)
            target.flush()


def run_project_model(provider, role, arguments, prompt, directory):
    with TemporaryFile() as source:
        source.write(prompt)
        source.seek(0)
        process = subprocess.Popen(
            arguments,
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=directory,
        )
        assert process.stdout is not None
        try:
            with process.stdout:
                forward_events(provider, role, process.stdout, sys.stdout.buffer)
        except (ValueError, TypeError, KeyError, OSError, RecursionError):
            process.kill()
            process.wait(timeout=10)
            print(
                '{"type":"error","error":"The project model emitted an unsupported event or tool action."}',
                file=sys.stderr,
            )
            return 1
        status = process.wait()
    if status == 0 and (
        not COMPLETION.is_file() or COMPLETION.is_symlink() or FAILURE.exists()
    ):
        print(
            '{"type":"error","error":"The project data tools or required visual inputs were unavailable."}',
            file=sys.stderr,
        )
        return 1
    return status
