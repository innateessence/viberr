"""Private fix evidence from the exact locally inspected Git candidate."""

import os
import json
import selectors
import subprocess
import time
from uuid import UUID, uuid5
from urllib.parse import quote

from . import processes
from .backends import BackendInterrupted
from .finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY
from .native_contract import NativeContractError, fields, identifier, sha
from .workspaces import clean_environment


KIND = "native_private_fix"
OUTCOME = "fixed_privately"
MAX_DIFF_BYTES = 16 * 1024
DIFF_STATUSES = {"available", "binary", "oversize", "withheld", "unavailable"}
BINDING_FIELDS = {
    "schema_version",
    "workspace_id",
    "validation_id",
    "context_id",
    "context_digest",
}


def operation_id(run_id):
    return uuid5(UUID(str(run_id)), KIND)


def validate_receipt(value):
    fields(value, BINDING_FIELDS | {"diff", "diff_status"})
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise NativeContractError("Use version 1 private fix evidence.")
    for name in ("workspace_id", "validation_id", "context_id"):
        identifier(value[name])
    sha(value["context_digest"])
    diff, status = value["diff"], value["diff_status"]
    message = (
        "Private fix requires a bounded plain-text Git diff or an omission status."
    )
    if (
        not isinstance(diff, str)
        or not isinstance(status, str)
        or len(diff) > MAX_DIFF_BYTES
    ):
        raise NativeContractError(message)
    try:
        size = len(diff.encode("utf-8"))
    except UnicodeError:
        raise NativeContractError(message) from None
    if (
        size > MAX_DIFF_BYTES
        or status not in DIFF_STATUSES
        or (status == "available") != bool(diff)
        or UNSAFE_DISPLAY.search(diff)
        or (diff and not diff.startswith("diff --git "))
    ):
        raise NativeContractError(message)


def safe_diff(diff, secrets=()):
    if CREDENTIAL.search(diff) or SOURCE_CREDENTIAL.search(diff):
        return False
    folded = diff.casefold()
    return not any(
        variant.casefold() in folded
        for secret in secrets
        if secret
        for variant in (
            secret,
            json.dumps(secret, ensure_ascii=False)[1:-1],
            quote(secret, safe=""),
        )
    )


def candidate_diff(checkout, base, commit):
    sha(base, git=True)
    sha(commit, git=True)
    command = [
        "/usr/bin/git",
        "--no-replace-objects",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.quotePath=false",
        "-c",
        "protocol.allow=never",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "--unified=0",
        base,
        commit,
        "--",
    ]
    execution = processes.current_execution.get()
    process, timeout = processes.launch_process(
        command,
        execution,
        30,
        {
            "cwd": checkout,
            "env": {**clean_environment(), "GIT_NO_LAZY_FETCH": "1"},
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
        },
        None,
        None,
    )
    deadline = time.monotonic() + timeout
    output = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                if execution and not execution[1]():
                    raise BackendInterrupted(
                        "Private diff collection interrupted by execution controls."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "", "unavailable"
                for key, _ in selector.select(min(0.1, remaining)):
                    chunk = os.read(key.fd, MAX_DIFF_BYTES + 1 - len(output))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    if len(output) > MAX_DIFF_BYTES:
                        return "", "oversize"
        if process.wait(timeout=max(0.1, deadline - time.monotonic())):
            return "", "unavailable"
    except subprocess.TimeoutExpired:
        return "", "unavailable"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()
        processes.reaped(process)
    try:
        diff = output.decode("utf-8")
    except UnicodeError:
        return "", "binary"
    if any(line.startswith("Binary files ") for line in diff.split("\n")):
        return "", "binary"
    if UNSAFE_DISPLAY.search(diff) or not safe_diff(diff):
        return "", "withheld"
    if not diff.startswith("diff --git "):
        return "", "unavailable"
    return diff, "available"
