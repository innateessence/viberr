"""Narrow wire contract shared by the application and the trusted runner."""

import hmac
import re
from urllib.parse import parse_qsl, urlsplit

PREFIX = "/v5/browser-login/"
LIFETIME = 300
CODEX_URL = "https://auth.openai.com/codex/device"
CLAUDE_URL = "https://claude.com/cai/oauth/authorize"
CLAUDE_PARAMETERS = {
    "client_id": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
    "redirect_uri": "https://platform.claude.com/oauth/code/callback",
    "code": "true",
    "response_type": "code",
    "code_challenge_method": "S256",
}
CLAUDE_SCOPES = {
    "org:create_api_key",
    "user:profile",
    "user:inference",
    "user:sessions:claude_code",
    "user:mcp_servers",
    "user:file_upload",
}
DEVICE_CODE = re.compile(r"[A-Z0-9]{4,6}-[A-Z0-9]{4,6}")
STATE = re.compile(r"[A-Za-z0-9_-]{43}")
CALLBACK = re.compile(r"([A-Za-z0-9_-]{8,512})#([A-Za-z0-9_-]{43})")
FINGERPRINT = re.compile(r"[a-f0-9]{64}")


def authorization_key(token, runner_id, controller_digest):
    if (
        type(runner_id) is not int
        or runner_id < 1
        or not FINGERPRINT.fullmatch(controller_digest)
    ):
        raise ValueError("Browser login requires a bound runner volume.")
    purpose = f"vibearr:browser-login:v1:{runner_id}:{controller_digest}"
    return hmac.digest(token.encode(), purpose.encode(), "sha256").hex()


def challenge(provider, url, code=""):
    if not isinstance(url, str) or not url.isascii() or len(url) > 1024:
        raise ValueError("Invalid authorization challenge.")
    if provider == "codex" and url == CODEX_URL and DEVICE_CODE.fullmatch(code):
        return {"url": CODEX_URL, "code": code}
    if provider != "claude" or code or not url.startswith(CLAUDE_URL + "?"):
        raise ValueError("Invalid authorization challenge.")
    url_parts = urlsplit(url)
    parameters = parse_qsl(url_parts.query, strict_parsing=True, max_num_fields=8)
    values = dict(parameters)
    if (
        url_parts.fragment
        or len(parameters) != 8
        or set(values) != {*CLAUDE_PARAMETERS, "scope", "state", "code_challenge"}
        or any(values.get(key) != value for key, value in CLAUDE_PARAMETERS.items())
        or not STATE.fullmatch(values["state"])
        or not STATE.fullmatch(values["code_challenge"])
        or len(values["scope"].split()) != len(CLAUDE_SCOPES)
        or set(values["scope"].split()) != CLAUDE_SCOPES
    ):
        raise ValueError("Invalid authorization challenge.")
    return {"url": url}


def claude_state(url):
    return dict(parse_qsl(urlsplit(url).query))["state"]
