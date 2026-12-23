"""Offline launch recipe for a future qualified GeminiCLI worker."""

from ipaddress import IPv4Address
import json
import re

from .contracts import Rejected, canonical, sha256
from .private_review_task import ROLE, private_stdin, private_workflow


UNAVAILABLE = (
    "GeminiCLI requires a qualified worker, account and model before execution."
)
MODELS = frozenset(
    {
        "gemini-helium-low",
        "gemini-helium-medium",
        "gemini-helium-high",
        "gemini-helium-xhigh",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
    }
)
CONTEXT_KEYS = {
    "schema_version",
    "adapter",
    "model",
    "prompt",
    "auth_kind",
    "account_digest",
    "credential_id",
}
PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


def _stdin(context, source, role):
    from vibearr_runner.native_codex import AUTH_PROMPT, auth_source

    workflow = private_workflow(context, role)
    if workflow == "review" and set(context) == CONTEXT_KEYS | {
        "factory_role",
        "private_review",
    }:
        content = private_stdin(source, workflow).decode("utf-8")
    elif (
        workflow is None
        and role is None
        and set(context) == CONTEXT_KEYS
        and context["prompt"] == AUTH_PROMPT
    ):
        expected = auth_source()
        with source.open("rb") as stream:
            if stream.read(len(expected) + 1) != expected:
                raise Rejected("GeminiCLI authentication probe source differs.")
        content = AUTH_PROMPT
    else:
        raise Rejected(
            "GeminiCLI requires a private PR review or the fixed authentication probe."
        )
    return canonical({"event": "user", "message": {"content": content}}) + b"\n"


def _proxy(environment):
    proxy = environment.get("HTTPS_PROXY", "")
    matched = re.fullmatch(r"http://grant:[A-Za-z0-9_-]{32,128}@([0-9.]+):3128", proxy)
    if matched and all(environment.get(key) == proxy for key in PROXY_KEYS):
        try:
            address = IPv4Address(matched[1])
        except ValueError:
            pass
        else:
            if address.is_private and not (
                address.is_loopback or address.is_link_local or address.is_unspecified
            ):
                return proxy
    raise Rejected("GeminiCLI requires the scoped worker proxy.")


def _arguments(model):
    # Strict permissions and action denies still need current-boot proof of tool isolation.
    settings = {
        "agentMode": "",
        "agentViewOnStart": False,
        "sharedServer": "off",
        "modelProvider": "",
        "useG1Credits": False,
        "toolPermission": "strict",
        "allowNonWorkspaceAccess": False,
        "enableTerminalSandbox": True,
        "trustedWorkspaces": [],
        "historySize": 0,
        "permissions": {
            "allow": [],
            "ask": [],
            "deny": [
                "command(*)",
                "read_file(*)",
                "write_file(*)",
                "read_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ],
        },
    }
    return [
        "/usr/local/bin/agy",
        "--no-server",
        "--remote-agent=false",
        "--remote-control=false",
        "--model",
        model,
        "--disable-slash-commands",
        "--settings",
        json.dumps(settings, separators=(",", ":")),
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--print-timeout",
        "2m",
    ]


def invocation(home, context, source, environment):
    """Build one stdin event and isolated process inputs without starting the CLI."""
    model = context.get("model")
    if (
        context.get("adapter") != "geminicli"
        or type(context.get("schema_version")) is not int
        or context["schema_version"] != 1
        or context.get("auth_kind") != "login"
        or type(context.get("credential_id")) is not int
        or context["credential_id"] < 1
        or not isinstance(model, str)
        or model not in MODELS
    ):
        raise Rejected(
            "GeminiCLI requires a supported model and selected subscription login."
        )
    sha256(context.get("account_digest"))
    role = environment.get("VIBEARR_FACTORY_ROLE")
    if role not in (None, ROLE):
        raise Rejected("GeminiCLI does not support the registered worker role.")
    proxy = _proxy(environment)
    prompt = _stdin(context, source, role)

    isolated = home / "geminicli"
    isolated.mkdir(mode=0o700)
    cli_home = isolated / "home"
    cwd = isolated / "work"
    temporary = isolated / "tmp"
    runtime = cli_home / ".runtime"
    for directory in (cli_home, cwd, temporary, runtime):
        directory.mkdir(mode=0o700)
    child_environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": str(cli_home),
        "TMPDIR": str(temporary),
        "XDG_CONFIG_HOME": str(cli_home / ".config"),
        "XDG_DATA_HOME": str(cli_home / ".local/share"),
        "XDG_STATE_HOME": str(cli_home / ".local/state"),
        "XDG_CACHE_HOME": str(cli_home / ".cache"),
        "XDG_RUNTIME_DIR": str(runtime),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        **dict.fromkeys(PROXY_KEYS, proxy),
    }
    return _arguments(model), prompt, cwd, child_environment
