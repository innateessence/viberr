"""Invoke one pinned CLI with image-owned configuration and no API-key fallback."""

import json
import os
from pathlib import Path
import subprocess
import sys

from .geminicli_task import UNAVAILABLE as GEMINICLI_UNAVAILABLE
from .integrated_profiles import VERSIONS
from .managed_login import install_login
from .private_review_task import TRIAGE_PROVIDERS, private_stdin, private_workflow


CODEX_DISABLED = (
    "plugins",
    "hooks",
    "plugin_hooks",
    "apps",
    "skill_mcp_dependency_install",
)
CODEX_REVIEW_DISABLED = (
    "shell_tool",
    "shell_snapshot",
    "unified_exec_tty",
    "code_mode_host",
    "code_mode",
    "multi_agent",
    "multi_agent_v2",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "in_app_browser",
    "in_app_local_automation",
    "mcp_2026_07_28",
    "remote_plugin",
    "plugin_sharing",
    "skill_search",
    "view_image",
    "image_generation",
    "workspace_dependencies",
    "daemon_auto_start",
)


def codex_configuration(home, private_review):
    directory = home / ".codex"
    os.environ["CODEX_HOME"] = str(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    (directory / "config.toml").write_text(
        'forced_login_method = "chatgpt"\ncli_auth_credentials_store = "file"\nweb_search = "disabled"\n'
    )
    overrides = {
        "forced_login_method": "chatgpt",
        "cli_auth_credentials_store": "file",
        "mcp_servers": {},
        "plugins._default.enabled": False,
        "cloud.skills.enabled": False,
        "skills.include_instructions": False,
        "web_search": "disabled",
    }
    project = json.dumps(str(Path("/work").resolve()))
    arguments = ["-c", f'projects={{{project}={{trust_level="untrusted"}}}}']
    for key, value in overrides.items():
        arguments.extend(["-c", key + "=" + json.dumps(value, separators=(",", ":"))])
    disabled = (
        CODEX_DISABLED + CODEX_REVIEW_DISABLED if private_review else CODEX_DISABLED
    )
    for feature in disabled:
        arguments.extend(["--disable", feature])
    return arguments


def command(provider, model, home, *, factory_role=None, private_review=False):
    if provider == "geminicli":
        raise ValueError(GEMINICLI_UNAVAILABLE)
    if provider == "codex":
        approval = ["--ask-for-approval", "never"] if private_review else []
        sandbox = (
            ["--sandbox", "read-only", "--ephemeral"]
            if private_review
            else [
                "--dangerously-bypass-approvals-and-sandbox",
                "--enable",
                "code_mode_host",
            ]
        )
        return [
            "/usr/local/bin/codex",
            *approval,
            "exec",
            "--json",
            "--model",
            model,
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--strict-config",
            *sandbox,
            *codex_configuration(home, private_review),
            "-",
        ]
    if provider == "claude":
        from .claude_task import command as claude_command

        return claude_command(
            model, home, factory_role=factory_role, private_review=private_review
        )
    if provider != "opencode":
        raise ValueError("Unsupported coding agent.")
    from .opencode_task import command as opencode_command

    return opencode_command(
        model, home, factory_role=factory_role, private_review=private_review
    )


def private_invocation(provider, model, home, context, source):
    role = os.environ.get("VIBERR_FACTORY_ROLE")
    workflow = private_workflow(context, role)
    if workflow is None:
        raise ValueError("Private reviewer context is required.")
    if workflow == "triage" and provider not in TRIAGE_PROVIDERS:
        raise ValueError("Private triage requires a qualified tool-free provider.")
    prompt = private_stdin(source, workflow)
    directory = home / f"private-{workflow}"
    directory.mkdir(mode=0o700)
    arguments = command(provider, model, home, factory_role=role, private_review=True)
    return arguments, prompt, directory


def main():
    context_path = Path(os.environ["VIBERR_CONTEXT"])
    context = json.loads(context_path.read_bytes())
    provider = context["adapter"]
    if provider == "geminicli":
        print(
            json.dumps({"type": "error", "error": GEMINICLI_UNAVAILABLE}),
            file=sys.stderr,
        )
        return 1
    workflow = private_workflow(context, os.environ.get("VIBERR_FACTORY_ROLE"))
    model = context["model"]
    if (
        provider not in VERSIONS
        or not isinstance(model, str)
        or not model
        or len(model) > 200
    ):
        raise ValueError("Unsupported native agent or model.")
    connection = json.loads(Path(os.environ["VIBERR_BACKEND_SECRET_FILE"]).read_bytes())
    if connection.get("schema_version") == 1 and "scope" in connection:
        connection = connection["connection"]
    if connection["provider"] != provider:
        raise ValueError("Selected connection differs from the task provider.")
    if any(
        name in os.environ
        for name in (
            "OPENAI_API_KEY",
            "CODEX_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENROUTER_API_KEY",
        )
    ):
        raise ValueError(
            "Model API keys are forbidden in subscription/local execution."
        )
    home = Path(os.environ["HOME"])
    if provider != "opencode":
        install_login(provider, connection["files"], home)
    from urllib.parse import urlsplit

    bypass = "127.0.0.1,localhost"
    if os.environ.get("VIBERR_OLLAMA_URL"):
        bypass += "," + (urlsplit(os.environ["VIBERR_OLLAMA_URL"]).hostname or "")
    os.environ.update(
        NO_PROXY=bypass,
        no_proxy=bypass,
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"),
        XDG_CACHE_HOME=str(home / ".cache"),
    )
    if os.environ.get("DATABASE_URL"):
        from urllib.parse import urlsplit

        database = urlsplit(os.environ["DATABASE_URL"])
        os.environ.update(
            VIBERR_POSTGRES_HOST=database.hostname or "",
            VIBERR_POSTGRES_PORT=str(database.port or 5432),
            VIBERR_POSTGRES_DB="task",
            VIBERR_POSTGRES_USER="task",
            VIBERR_POSTGRES_PASSWORD=database.password or "",
        )
    if workflow is not None:
        arguments, prompt, directory = private_invocation(
            provider, model, home, context, context_path.with_name("source.tar")
        )
    else:
        arguments = command(
            provider, model, home, factory_role=context.get("factory_role")
        )
        prompt = context["prompt"].encode()
        directory = None
    process = subprocess.Popen(arguments, stdin=subprocess.PIPE, cwd=directory)
    assert process.stdin is not None
    process.stdin.write(prompt)
    process.stdin.close()
    return process.wait()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError):
        print(
            '{"type":"error","error":"Selected native login, model or connection is unavailable."}',
            file=sys.stderr,
        )
        raise SystemExit(1)
