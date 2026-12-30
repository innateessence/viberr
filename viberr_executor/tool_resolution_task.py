"""Discover and download publisher artifacts as the credential-free setup UID."""

from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys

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
from .build_plan import MAX_DOWNLOAD_BYTES, MAX_PACKAGE_BYTES, MAX_PLAN_BYTES, BuildPlan
from .contracts import Rejected, canonical
from .gradle_environment import JvmWaiting, read_gradle_wrapper
from .tool_resolution import (
    ToolUnavailable,
    check_tool_resolution_context,
    npm_tool_pin,
    package_pin,
    publisher_archive,
    publisher_pin,
    reviewed_tool_pins,
    tool_target,
    validate_resolved_pins,
)
from .tool_resolution_jvm_download import (
    acquire_maven_round,
    corretto_package,
    gradle_package,
    scoped_reader,
    validate_maven_pins,
)
from .tool_resolution_npm import (
    NpmRelease,
    NpmReleaseMissing,
    npm_release,
    stage_npm_release,
)

NODE_METADATA_LIMIT = 64 * 1024
GO_METADATA_LIMIT = 4 * 1024 * 1024
RESOLVED_PINS = "resolved-pins.json"
TOOL_METADATA_EXIT = 25
TOOL_LAUNCHER_EXIT = 26
TOOL_PLAN_EXIT = 27
TOOL_RELEASE_MISSING_EXIT = 28
TOOL_WAIT_REASONS = {
    TOOL_METADATA_EXIT: "An exact release could not be verified using approved publisher metadata.",
    TOOL_LAUNCHER_EXIT: "A required JUnit launcher is unavailable in the resolved Linux toolchain.",
    TOOL_PLAN_EXIT: "The resolved tool pins did not meet the worker's build plan limits.",
    TOOL_RELEASE_MISSING_EXIT: "The npm registry has no matching release for a requested tool.",
}


def _metadata(endpoint, host, path, limit):
    with publisher_response(endpoint, host, path) as response:
        length = response_length(response)
        if length is not None and not 0 < length <= limit:
            raise ToolUnavailable("Publisher metadata exceeds its byte limit.")
        data = response.read(limit + 1)
        if not data or len(data) > limit:
            raise ToolUnavailable("Publisher metadata exceeds its byte limit.")
        if length is not None and len(data) != length:
            raise ToolUnavailable("Publisher metadata is incomplete.")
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


def _release_pin(name, version, endpoint):
    try:
        checksum, size = publisher_metadata(name, version, endpoint)
        return publisher_pin(name, version, checksum, size)
    except (OSError, HTTPException, Rejected, ValueError, RecursionError):
        raise ToolUnavailable(
            f"The approved publisher could not verify {name} {version}."
        ) from None


def resolve_pins(requests, directory, proxy, *, source=None):
    endpoint = _proxy(proxy)
    prepared = []
    npm_requests = {}
    npm_releases = {}
    publisher_pins = {}
    jvm_pins = {}
    known_bytes = {}
    for row in requests:
        name, version = row["name"], row["version"]
        root = row.get("root", ".")
        if name.startswith("npm:"):
            key = name, version
            if key not in npm_requests:
                try:
                    release = npm_release(name[4:], version, endpoint)
                except NpmReleaseMissing:
                    raise
                except (OSError, HTTPException, ValueError, RecursionError):
                    raise ToolUnavailable(
                        f"The npm registry could not verify {name[4:]} {version}."
                    ) from None
                if npm_releases.setdefault(release.url, release) != release:
                    raise ToolUnavailable(
                        "The npm registry returned conflicting release metadata."
                    )
                npm_requests[key] = release
            prepared.append((root, npm_requests[key]))
        elif (
            name == "gradle"
            or name == "corretto"
            and not reviewed_tool_pins(name, version, root)
        ):
            reader = scoped_reader(endpoint)
            remaining = min(
                MAX_PACKAGE_BYTES, MAX_DOWNLOAD_BYTES - sum(known_bytes.values())
            )
            distribution = (
                read_gradle_wrapper((source or Path.cwd()) / root, version)
                if name == "gradle"
                else None
            )
            key = name, version, distribution.kind if distribution else ""
            pin = jvm_pins.get(key)
            if pin is None:
                package = (
                    gradle_package(distribution, directory, reader, limit=remaining)
                    if distribution
                    else corretto_package(version, directory, reader, limit=remaining)
                )
                pin = jvm_pins[key] = package_pin(package)
            if distribution and distribution.wrapper_sha256 not in {"", pin["sha256"]}:
                raise JvmWaiting(
                    "The wrapper SHA-256 conflicts with the verified Gradle archive."
                )
            known_bytes[pin["sha256"]] = pin["size"]
            prepared.append(
                (root, [{**pin, "target": tool_target(root, pin["target"])}])
            )
        else:
            known = reviewed_tool_pins(name, version, root)
            if not known:
                key = name, version
                if key not in publisher_pins:
                    publisher_pins[key] = _release_pin(name, version, endpoint)
                pin = publisher_pins[key]
                known = [{**pin, "target": tool_target(root, pin["target"])}]
            known_bytes.update((pin["sha256"], pin["size"]) for pin in known)
            prepared.append((root, known))
    remaining = MAX_DOWNLOAD_BYTES - sum(known_bytes.values())
    if (
        remaining < 0
        or sum(
            1 if isinstance(group, NpmRelease) else len(group) for _, group in prepared
        )
        > 512
    ):
        raise Rejected("Tool resolution exceeds the aggregate package budget.")

    pins = []
    staged = {}
    for root, group in prepared:
        if not isinstance(group, NpmRelease):
            pins.extend(group)
            continue
        if group.url not in staged:
            try:
                staged[group.url] = stage_npm_release(
                    group, directory, endpoint, remaining=remaining
                )
            except HTTPException:
                raise PackageError(
                    "The npm archive download was interrupted.",
                    setup_exit=DownloadExit.UNAVAILABLE,
                ) from None
            remaining -= staged[group.url][1]
        checksum, size = staged[group.url]
        pins.append(
            npm_tool_pin(
                group.name, group.version, checksum, group.sha512, size, root=root
            )
        )
    return pins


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
        directory = Path(environment["VIBERR_BUILD_PACKAGES"])
        if (round := document.get("maven_round")) is not None:
            packages = acquire_maven_round(
                round["requests"],
                directory,
                scoped_reader(_proxy(proxy)),
                remaining=round["remaining"],
            )
            pins = [package_pin(package) for package in packages]
            validate_maven_pins(round["requests"], pins, remaining=round["remaining"])
        else:
            pins = resolve_pins(document["requests"], directory, proxy)
            packages = validate_resolved_pins(pins, document["requests"])
        receipt = canonical(pins)
        if len(receipt) > MAX_PLAN_BYTES:
            raise Rejected("The verified tool pins exceed their receipt byte limit.")
        plan = BuildPlan((), packages, (), 2)
        download_packages(plan, directory, proxy)
        with (directory / RESOLVED_PINS).open("xb") as stream:
            stream.write(receipt)
        print("Requested tool artifacts verified.", flush=True)
        return 0
    except NpmReleaseMissing:
        return TOOL_RELEASE_MISSING_EXIT
    except (ToolUnavailable, JvmWaiting) as error:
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
