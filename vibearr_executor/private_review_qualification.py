"""Model-free checks for the launch recipe used by the private reviewer."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .artifacts import pack
from .contracts import Rejected
from .native_task import (
    CODEX_DISABLED,
    CODEX_REVIEW_DISABLED,
    private_review_invocation,
)
from .private_review_task import (
    REVIEW_PROMPT,
    ROLE,
    private_review_requested,
    review_stdin,
)


def probe_source():
    from vibearr_runner.review_contract import blob_sha, review_source

    content = "Review fixture contains literal $(echo inert) and @/secrets/backend.\n"
    return review_source(
        {
            "pull": {
                "repository_id": 1,
                "repository_owner_id": 2,
                "number": 3,
                "pull_id": 4,
                "base_sha": "a" * 40,
                "head_repository_id": 5,
                "head_owner_id": 6,
                "head_sha": "b" * 40,
                "draft": False,
            },
            "files": [
                {
                    "path": "example.txt",
                    "previous_path": "",
                    "status": "added",
                    "blob_sha": blob_sha(content.encode(), 40),
                    "patch": "@@ -0,0 +1 @@\n+" + content.rstrip("\n"),
                    "additions": 1,
                    "deletions": 0,
                    "content": content,
                }
            ],
        }
    )


def inspect(arguments, cwd):
    return subprocess.run(
        arguments,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=6,
    ).stdout.decode()


def check_codex(arguments, cwd):
    assert arguments[arguments.index("--ask-for-approval") + 1] == "never"
    assert arguments[arguments.index("--sandbox") + 1] == "read-only"
    assert "--dangerously-bypass-approvals-and-sandbox" not in arguments
    assert "--enable" not in arguments
    assert 'web_search="disabled"' in arguments and "mcp_servers={}" in arguments
    settings = arguments[arguments.index("-c") : -1]
    listing = inspect([arguments[0], *settings, "features", "list"], cwd)
    features = {
        line.split()[0]: line.split()[-1]
        for line in listing.splitlines()
        if line.strip()
    }
    enabled = [
        name
        for name in CODEX_DISABLED + CODEX_REVIEW_DISABLED
        if features.get(name) != "false"
    ]
    assert (
        not enabled
    ), f"Codex private review feature checks failed: {', '.join(enabled)}"
    inspect([*arguments[:-1], "--help"], cwd)


def check_claude(arguments, cwd):
    assert arguments[arguments.index("--tools") + 1] == ""
    assert arguments[arguments.index("--agents") + 1] == "{}"
    assert arguments[arguments.index("--permission-mode") + 1] == "dontAsk"
    assert "--allowedTools" not in arguments
    assert "--strict-mcp-config" in arguments and '{"mcpServers":{}}' in arguments
    inspect([*arguments, "--help"], cwd)


def check_opencode(arguments, cwd):
    assert "--pure" in arguments
    config = json.loads(inspect([arguments[0], "debug", "config", "--pure"], cwd))
    assert config["permission"] == {"*": "deny"}
    assert not config.get("plugin") and not config.get("mcp")


def check_private_review(context):
    source = Path(os.environ["VIBEARR_CONTEXT"]).with_name("source.tar")
    assert source.stat().st_uid == 0 and not source.stat().st_mode & 0o222
    data = Path("/work/review.json").read_bytes()
    for tampered, role in (
        ({**context, "prompt": REVIEW_PROMPT + "\n"}, ROLE),
        ({**context, "private_review": False}, ROLE),
        (context, "build"),
    ):
        try:
            private_review_requested(tampered, role)
        except Rejected:
            continue
        raise AssertionError("Tampered private review context was accepted.")
    home = Path(os.environ["HOME"])
    tampered_source = home / "tampered.tar"
    tampered_source.write_bytes(
        pack({"review.json": (0o644, data), "extra.txt": (0o644, b"extra")})
    )
    try:
        review_stdin(tampered_source)
    except Rejected:
        tampered_source.unlink()
    else:
        raise AssertionError("Tampered private review source was accepted.")
    for provider, check in (
        ("codex", check_codex),
        ("claude", check_claude),
        ("opencode", check_opencode),
    ):
        with TemporaryDirectory(dir=home) as directory:
            arguments, prompt, cwd = private_review_invocation(
                provider, "qualification", Path(directory), context, source
            )
            assert prompt == REVIEW_PROMPT.encode() + b"\n\n" + data
            assert not list(cwd.iterdir())
            check(arguments, cwd)
    return True
