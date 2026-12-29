"""Model-free checks for the private reviewer launch recipes."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .artifacts import pack, unpack
from .contracts import Rejected
from .native_task import (
    CODEX_DISABLED,
    CODEX_REVIEW_DISABLED,
    private_invocation,
)
from .private_review_task import (
    ANALYSIS_ISOLATION_CHECK,
    ANALYSIS_PROMPT,
    REVIEW_ISOLATION_CHECK,
    REVIEW_PROMPT,
    ROLE,
    TRIAGE_ISOLATION_CHECK,
    private_stdin,
    private_workflow,
)


def probe_source():
    from viberr_runner.review_contract import blob_sha, review_source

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


def analysis_fixture_source():
    from viberr_runner.analysis_contract import analysis_source
    from viberr_runner.review_contract import blob_sha

    content = "# Literal $(echo inert) and @/secrets/backend.\ndef total(values):\n    return sum(values)\n"
    return analysis_source(
        {
            "analysis": {
                "repository_id": 1,
                "owner_id": 2,
                "branch": "main",
                "sha": "a" * 40,
                "day": "2026-01-01",
            },
            "files": [
                {
                    "path": "metrics.py",
                    "sha": blob_sha(content.encode(), 40),
                    "content": content,
                }
            ],
        }
    )


def triage_fixture_source():
    from viberr_runner.triage import triage_context, triage_source

    return triage_source(
        triage_context(
            number=1,
            title="Assess one issue",
            body="The issue contains literal $(echo inert) and @/secrets/backend.",
            comments=[],
            related=[],
        )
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
    tools = config.get("tools", {})
    assert set(tools) == {"*"} and tools["*"] is False
    assert not config.get("plugin") and not config.get("mcp")


def check_private_input(home, workflow, context, data):
    flag = f"private_{workflow}"
    for tampered, role in (
        ({**context, "prompt": context["prompt"] + "\n"}, ROLE),
        ({**context, flag: False}, ROLE),
        (context, "build"),
    ):
        try:
            private_workflow(tampered, role)
        except Rejected:
            continue
        raise AssertionError("Tampered private reviewer context was accepted.")
    tampered_source = home / f"tampered-{workflow}.tar"
    tampered_source.write_bytes(
        pack({f"{workflow}.json": (0o644, data), "extra.txt": (0o644, b"extra")})
    )
    try:
        private_stdin(tampered_source, workflow)
    except Rejected:
        tampered_source.unlink()
    else:
        raise AssertionError("Tampered private reviewer source was accepted.")


def check_private_workflow(home, workflow, context, source, data, expected_prompt):
    check_private_input(home, workflow, context, data)
    for provider, check in (
        ("codex", check_codex),
        ("claude", check_claude),
        ("opencode", check_opencode),
    ):
        with TemporaryDirectory(dir=home) as provider_home:
            arguments, prompt, cwd = private_invocation(
                provider, "qualification", Path(provider_home), context, source
            )
            assert prompt == expected_prompt.encode() + b"\n\n" + data
            assert not list(cwd.iterdir())
            check(arguments, cwd)
    return True


def check_private_workflows(context):
    from viberr_runner.triage import TRIAGE_PROMPT

    review_source = Path(os.environ["VIBERR_CONTEXT"]).with_name("source.tar")
    assert review_source.stat().st_uid == 0 and not review_source.stat().st_mode & 0o222
    review_data = Path("/work/review.json").read_bytes()
    home = Path(os.environ["HOME"])
    archive = analysis_fixture_source()
    analysis_source = home / "analysis.tar"
    analysis_source.write_bytes(archive)
    analysis_data = unpack(archive)["analysis.json"][1]
    analysis_context = {
        key: value for key, value in context.items() if key != "private_review"
    }
    analysis_context.update(private_analysis=True, prompt=ANALYSIS_PROMPT)
    archive = triage_fixture_source()
    triage_source = home / "triage.tar"
    triage_source.write_bytes(archive)
    triage_context = {
        key: value for key, value in context.items() if key != "private_review"
    }
    triage_context.update(private_triage=True, prompt=TRIAGE_PROMPT)
    return {
        REVIEW_ISOLATION_CHECK: check_private_workflow(
            home, "review", context, review_source, review_data, REVIEW_PROMPT
        ),
        ANALYSIS_ISOLATION_CHECK: check_private_workflow(
            home,
            "analysis",
            analysis_context,
            analysis_source,
            analysis_data,
            ANALYSIS_PROMPT,
        ),
        TRIAGE_ISOLATION_CHECK: check_private_workflow(
            home,
            "triage",
            triage_context,
            triage_source,
            unpack(archive)["triage.json"][1],
            TRIAGE_PROMPT,
        ),
    }
