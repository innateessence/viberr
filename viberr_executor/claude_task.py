"""Image-owned Claude invocation; source permissions remain the worker's boundary."""

import json
import os

READ_ONLY_ROLES = {
    "intake",
    "specification",
    "reviewer-code",
    "reviewer-security",
    "reviewer-ux",
    "reviewer-ui",
    "decision",
}
ALTERNATE_AUTH = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def command(
    model, home, *, factory_role=None, private_review=False, project_model=False
):
    role = os.environ.get("VIBERR_FACTORY_ROLE")
    if factory_role is not None and factory_role != role:
        raise ValueError("Claude role differs from the registered worker profile.")
    if role is not None and role not in READ_ONLY_ROLES | {"build"}:
        raise ValueError("Unsupported registered Claude factory role.")
    if any(os.environ.get(name) for name in ALTERNATE_AUTH):
        raise ValueError(
            "Claude requires only the selected managed subscription login."
        )
    os.environ.update(
        CLAUDE_CONFIG_DIR=str(home / ".claude"),
        DISABLE_AUTOUPDATER="1",
        DISABLE_TELEMETRY="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
    )
    read_only = role in READ_ONLY_ROLES
    servers = "{}"
    if project_model:
        from .project_model import SERVER, tool_command, tool_names

        executable, *argv = tool_command(role)
        servers = json.dumps(
            {SERVER: {"type": "stdio", "command": executable, "args": argv}}
        )
        os.environ["ENABLE_TOOL_SEARCH"] = "false"
    arguments = [
        "/usr/local/bin/claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--permission-mode",
        "dontAsk" if read_only or project_model else "bypassPermissions",
        "--setting-sources",
        "user",
        "--settings",
        json.dumps({"disableAllHooks": True, "enabledPlugins": {}}),
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":' + servers + "}",
        "--disable-slash-commands",
        "--no-chrome",
        "--no-session-persistence",
    ]
    if project_model:
        allowed = ",".join(f"mcp__{SERVER}__{name}" for name in tool_names(role))
        arguments.extend(["--tools", "", "--agents", "{}", "--allowedTools", allowed])
    elif private_review:
        arguments.extend(["--tools", "", "--agents", "{}"])
    elif read_only:
        arguments.extend(
            ["--tools", "Read,Glob,Grep", "--allowedTools", "Read,Glob,Grep"]
        )
    return arguments
