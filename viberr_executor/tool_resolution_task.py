"""Discover and download publisher artifacts as the credential-free setup UID."""

from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys

from .automatic_evidence import EvidenceError
from .automatic_task import verify_junit_tool
from .build_downloads import (
    STORAGE_ERRORS,
    DownloadExit,
    PackageError,
    _proxy,
    download_packages,
    publisher_response,
    read_package,
    response_length,
)
from .build_packages import materialize_packages
from .build_plan import MAX_PACKAGE_BYTES, MAX_PLAN_BYTES, BuildPlan
from .contracts import Rejected, canonical
from .dynamic_build import BuildWaiting
from .tool_resolution import (
    ToolUnavailable,
    check_tool_resolution_context,
    package_pin,
    publisher_archive,
    publisher_pin,
    reviewed_packages,
    validate_resolved_pins,
)

NODE_METADATA_LIMIT = 64 * 1024
GO_METADATA_LIMIT = 4 * 1024 * 1024
RESOLVED_PINS = "resolved-pins.json"
RESOLVED_TOOLS = "resolved-tools"
TOOL_METADATA_EXIT = 25
TOOL_LAUNCHER_EXIT = 26
TOOL_PLAN_EXIT = 27
TOOL_WAIT_REASONS = {
    TOOL_METADATA_EXIT: "An exact release could not be verified using approved publisher metadata.",
    TOOL_LAUNCHER_EXIT: "A required JUnit launcher is unavailable in the resolved Linux toolchain.",
    TOOL_PLAN_EXIT: "The resolved tool pins did not meet the worker's build plan limits.",
}


def _metadata(endpoint, host, path, limit):
    with publisher_response(endpoint, host, path) as response:
        data = response.read(limit + 1)
        if not data or len(data) > limit:
            raise ToolUnavailable("Publisher metadata exceeds its byte limit.")
        return data


def node_checksum(content, filename):
    matches = [
        fields[0]
        for line in content.decode("ascii").splitlines()
        if len(fields := line.split()) == 2 and fields[1] == filename
    ]
    if len(matches) != 1 or not re.fullmatch(r"[a-f0-9]{64}", matches[0]):
        raise ToolUnavailable(
            "Node.js did not publish one checksum for this release archive."
        )
    return matches[0]


def go_archive(content, version, filename):
    data = json.loads(content)
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise ToolUnavailable("Go did not publish a release index.")
    releases = [row for row in data if row.get("version") == "go" + version]
    if len(releases) != 1 or not isinstance(releases[0].get("files"), list):
        raise ToolUnavailable("Go did not publish one exact release record.")
    matches = [
        row
        for row in releases[0]["files"]
        if isinstance(row, dict) and row.get("filename") == filename
    ]
    if len(matches) != 1:
        raise ToolUnavailable("Go did not publish one matching release archive.")
    row = matches[0]
    if (
        row.get("os") != "linux"
        or row.get("arch") != "amd64"
        or row.get("kind") != "archive"
        or row.get("version") != "go" + version
        or not isinstance(row.get("sha256"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"])
        or type(row.get("size")) is not int
        or not 0 < row["size"] <= MAX_PACKAGE_BYTES
    ):
        raise ToolUnavailable(
            "Go release metadata does not verify the exact Linux archive."
        )
    return row["sha256"], row["size"]


def publisher_metadata(name, version, endpoint):
    url = publisher_archive(name, version)
    filename = url.rsplit("/", 1)[1]
    if name == "go":
        data = _metadata(
            endpoint, "go.dev", "/dl/?mode=json&include=all", GO_METADATA_LIMIT
        )
        return go_archive(data, version, filename)
    origin = "nodejs.org"
    data = _metadata(
        endpoint, origin, f"/dist/v{version}/SHASUMS256.txt", NODE_METADATA_LIMIT
    )
    checksum = node_checksum(data, filename)
    with publisher_response(
        endpoint, origin, url.removeprefix(f"https://{origin}"), "HEAD"
    ) as response:
        size = response_length(response)
    if size is None or not 0 < size <= MAX_PACKAGE_BYTES:
        raise ToolUnavailable("Node.js did not publish a bounded archive size.")
    return checksum, size


def _release_pin(name, version, proxy):
    try:
        checksum, size = publisher_metadata(name, version, _proxy(proxy))
        return publisher_pin(name, version, checksum, size)
    except (OSError, HTTPException, Rejected, ValueError, RecursionError):
        raise ToolUnavailable(
            f"The approved publisher could not verify {name} {version}."
        ) from None


def _read_json(path):
    with read_package(path) as stream:
        data = stream.read(MAX_PLAN_BYTES + 1)
    if len(data) > MAX_PLAN_BYTES:
        raise Rejected("Tool resolution data exceeds its byte limit.")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise Rejected("Tool resolution requires bounded JSON.") from None


def read_resolved_pins(directory):
    return _read_json(directory / RESOLVED_PINS)


def run(environment):
    try:
        if (
            environment.get("VIBERR_PHASE") != "setup"
            or os.getuid() != 1000
            or environment.get("VIBERR_BACKEND_SECRET_FILE")
            or environment.get("DATABASE_URL")
            or environment.get("VIBERR_DISPOSABLE_DATABASE_URL")
        ):
            raise Rejected("Tool resolution requires the credential-free setup phase.")
        document = _read_json(Path(environment["VIBERR_CONTEXT"]))
        document = check_tool_resolution_context(document, document["worker_binding"])
        proxy = environment.get("HTTPS_PROXY", "")
        pins = []
        for row in document["requests"]:
            name, version = row["name"], row["version"]
            known = reviewed_packages().get((name, version))
            if known is None:
                pins.append(_release_pin(name, version, proxy))
            else:
                pins.extend(package_pin(package) for package in known)
        plan = BuildPlan((), validate_resolved_pins(pins, document["requests"]), (), 2)
        directory = Path(environment["VIBERR_BUILD_PACKAGES"])
        download_packages(plan, directory, proxy)
        if document["junit_tools"]:
            validation = directory / RESOLVED_TOOLS
            validation.mkdir(mode=0o700)
            materialize_packages(plan, directory, validation / "tools")
            for path in document["junit_tools"]:
                try:
                    verify_junit_tool(validation, "${TOOLS}/" + path, sealed=False)
                except (EvidenceError, BuildWaiting):
                    print(f"Unavailable JUnit launcher: {path}", flush=True)
                    return TOOL_LAUNCHER_EXIT
        with (directory / RESOLVED_PINS).open("xb") as stream:
            stream.write(canonical(pins))
        print("Requested tool artifacts verified.", flush=True)
        return 0
    except ToolUnavailable as error:
        print(str(error), flush=True)
        return TOOL_METADATA_EXIT
    except Rejected as error:
        print(str(error), flush=True)
        return TOOL_PLAN_EXIT
    except PackageError as error:
        print(str(error), flush=True)
        return error.setup_exit or DownloadExit.INTEGRITY
    except OSError as error:
        return (
            DownloadExit.WORKSPACE
            if error.errno in STORAGE_ERRORS
            else DownloadExit.UNAVAILABLE
        )
    except (TypeError, KeyError):
        return TOOL_METADATA_EXIT


if __name__ == "__main__":
    sys.exit(run(os.environ))
