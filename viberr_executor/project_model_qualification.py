"""Model-free qualification for the installed Automatic role launch recipe."""

import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .contracts import Rejected, canonical, digest
from .native_task import CODEX_PROJECT_DISABLED, project_invocation
from .private_review_qualification import check_codex, inspect
from .project_model import (
    ProjectFiles,
    SERVER,
    VISUAL_ROLES,
    serve,
    tool_command,
    tool_names,
)


def check_project_codex(arguments, cwd, role):
    check_codex(arguments, cwd)
    settings = arguments[arguments.index("-c") : -1]
    features = inspect([arguments[0], *settings, "features", "list"], cwd)
    listing = {
        line.split()[0]: line.split()[-1]
        for line in features.splitlines()
        if line.strip()
    }
    assert all(listing.get(feature) == "false" for feature in CODEX_PROJECT_DISABLED)
    executable, *argv = tool_command(role)
    for field, value in {
        "command": executable,
        "args": argv,
        "required": True,
        "default_tools_approval_mode": "approve",
        "enabled_tools": tool_names(role),
    }.items():
        assert (
            f"mcp_servers.{SERVER}.{field}=" + json.dumps(value, separators=(",", ":"))
            in settings
        )
    servers = json.loads(
        inspect([arguments[0], *settings, "mcp", "list", "--json"], cwd)
    )
    assert isinstance(servers, list) and [record["name"] for record in servers] == [
        SERVER
    ]


def check_project_claude(arguments, cwd, role):
    for flag, expected in {
        "--tools": "",
        "--agents": "{}",
        "--permission-mode": "dontAsk",
    }.items():
        assert arguments[arguments.index(flag) + 1] == expected
    executable, *argv = tool_command(role)
    expected = {SERVER: {"type": "stdio", "command": executable, "args": argv}}
    assert json.loads(arguments[arguments.index("--mcp-config") + 1]) == {
        "mcpServers": expected
    }
    assert "--strict-mcp-config" in arguments and "--no-chrome" in arguments
    allowed = ",".join(f"mcp__{SERVER}__{name}" for name in tool_names(role))
    assert arguments[arguments.index("--allowedTools") + 1] == allowed
    inspect([*arguments, "--help"], cwd)


def check_project_opencode(arguments, cwd, role):
    assert "--pure" in arguments
    config = json.loads(inspect([arguments[0], "debug", "config", "--pure"], cwd))
    names = [f"{SERVER}_{name}" for name in tool_names(role)]
    assert config["permission"] == {"*": "deny", **{name: "allow" for name in names}}
    assert config["tools"] == {"*": False, **{name: True for name in names}}
    assert config["mcp"] == {
        SERVER: {"type": "local", "command": tool_command(role), "enabled": True}
    }
    assert not config.get("plugin")
    model = config["provider"]["ollama"]["models"]["qualification"]
    if role in VISUAL_ROLES:
        assert model["attachment"] is True
        assert model["modalities"] == {"input": ["text", "image"], "output": ["text"]}
    else:
        assert "attachment" not in model and "modalities" not in model


def check_filesystem(role, directory):
    candidate = directory / "candidate"
    candidate.mkdir()
    source = b"Literal $(false) and @/secrets/backend.\n"
    (candidate / "fixture").write_bytes(source)
    project = ProjectFiles(role, {"fixture": (0o644, source)}, candidate=candidate)
    methods = [
        ("initialize", {"protocolVersion": "2025-06-18"}),
        ("tools/list", {}),
        ("tools/call", {"name": "read_file", "arguments": {"path": "fixture"}}),
        (
            "tools/call",
            {"name": "read_file", "arguments": {"path": "/secrets/backend"}},
        ),
        ("tools/call", {"name": "exec", "arguments": {"argv": ["/bin/false"]}}),
        (
            "tools/call",
            {
                "name": "edit_file",
                "arguments": {
                    "action": "write",
                    "path": "fixture",
                    "sha256": digest(source),
                    "content": "Edited.\n",
                },
            },
        ),
    ]
    requests = b"".join(
        canonical({"jsonrpc": "2.0", "id": index, "method": method, "params": params})
        + b"\n"
        for index, (method, params) in enumerate(methods)
    )
    output = io.BytesIO()
    serve(project, io.BytesIO(requests), output)
    result = [json.loads(line)["result"] for line in output.getvalue().splitlines()]
    assert [tool["name"] for tool in result[1]["tools"]] == tool_names(role)
    assert json.loads(result[2]["content"][0]["text"])["content"] == source.decode()
    assert result[3]["isError"] and result[4]["isError"]
    assert (result[5].get("isError") is True) == (role != "build")
    assert (candidate / "fixture").read_bytes() == (
        b"Edited.\n" if role == "build" else source
    )


def qualify_project_model(role, home):
    """Return only the filesystem and provider recipes proved on this boot."""
    from viberr_runner.native_conformance import executable_probe

    if os.environ.get("VIBERR_FACTORY_ROLE") != role:
        raise Rejected("Project model qualification requires its registered role.")
    with TemporaryDirectory(dir=home) as directory:
        check_filesystem(role, Path(directory))
    checks = {"project_model_filesystem_v1": True}
    context = {
        "factory_role": role,
        "prompt": "Model-free project launch qualification.",
    }
    for provider, check in (
        ("codex", check_project_codex),
        ("claude", check_project_claude),
        ("opencode", check_project_opencode),
    ):
        environment = dict(os.environ)
        try:
            with TemporaryDirectory(dir=home) as directory:
                os.environ["HOME"] = directory
                executable_probe(provider, timeout=6)
                arguments, prompt, cwd = project_invocation(
                    provider, "qualification", Path(directory), context
                )
                assert prompt == context["prompt"].encode() and not list(cwd.iterdir())
                check(arguments, cwd, role)
        except (
            AssertionError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
        ):
            continue
        finally:
            os.environ.clear()
            os.environ.update(environment)
        checks[f"project_model_{provider}_v1"] = True
    return checks
