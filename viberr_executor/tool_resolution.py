"""Worker contract for resolving tool IDs without accepting artifact URLs."""

from dataclasses import asdict, replace
from functools import cache
from pathlib import Path
import re

from .build_plan import (
    MAX_DOWNLOAD_BYTES,
    MAX_EXPANDED_BYTES,
    MAX_PACKAGE_BYTES,
    MAX_PACKAGE_ENTRIES,
    PACKAGE_ORIGINS,
    junit_tool_path,
    package_host,
    parse_packages,
)
from .contracts import Profile, Rejected, canonical, digest, sha256
from .dynamic_build import SETUP_PROFILE_ID, VALIDATION_PROFILE_ID, BuildWaiting

TOOL_RESOLUTION_PROFILE_ID = "dynamic-tool-resolution"
TOOL_RESOLUTION_ARGV = (
    "/usr/local/bin/python",
    "-I",
    "-m",
    "viberr_executor.tool_resolution_task",
)
TOOL_RESOLUTION_HOSTS = (
    "corretto.aws",
    "deb.debian.org",
    "dl.google.com",
    "go.dev",
    "mirrors.huaweicloud.com",
    "nodejs.org",
    "repo.maven.apache.org",
)
TOOL_RESOLUTION_SCHEMA = 1
CATALOG_FILES = tuple(
    Path(__file__).with_name(name) for name in ("tool_release.lock", "tool_maven.lock")
)
MAVEN_ORIGINS = {
    "central": "https://repo.maven.apache.org/maven2/",
    "google": "https://dl.google.com/dl/android/maven2/",
}
PUBLISHERS = {"go": ("go.dev", "dl.google.com"), "node": ("nodejs.org",)}
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,3})(?:\.(?:0|[1-9][0-9]{0,3})){2}")
OPTIONS = (
    (
        "android",
        "4.1.3",
        "Pair with Corretto JDK. Launch org.gradle.launcher.GradleMain using "
        "gradle/lib/gradle-launcher-7.0.2.jar. Includes maven/, aapt2/aapt2, "
        "r8/r8.jar, sdk/usr/lib/android-sdk/platforms/android-23/android.jar "
        "and sdk/usr/share/java/apksigner.jar and apksig.jar.",
    ),
    ("corretto", "11.0.28.6.1", "Corretto JDK, jdk/bin/java"),
    ("go", "1.24.11", "Linux amd64 Go distribution, go/bin/go"),
    ("kotlin", "1.4.32", "Kotlin JVM compiler and its jars under compiler/"),
    ("node", "22.14.0", "Linux x64 Node.js distribution, node/bin/node"),
)


class ToolUnavailable(BuildWaiting):
    """An exact tool or its publisher metadata is unavailable to the worker."""


def tool_resolution_profile(image, limits):
    return Profile(
        TOOL_RESOLUTION_PROFILE_ID,
        1,
        image,
        "setup",
        TOOL_RESOLUTION_ARGV,
        limits,
        TOOL_RESOLUTION_HOSTS,
    )


def tool_resolution_catalog():
    return [
        {
            "name": name,
            "version": version,
            "exact_release": name in PUBLISHERS,
            "description": description,
        }
        for name, version, description in OPTIONS
    ]


@cache
def catalog_digest():
    return digest(
        canonical(
            {
                "schema_version": TOOL_RESOLUTION_SCHEMA,
                "supported_tools": [(name, version) for name, version, _ in OPTIONS],
                "publishers": PUBLISHERS,
                "origins": TOOL_RESOLUTION_HOSTS,
                "reviewed_metadata": [
                    digest(path.read_bytes()) for path in CATALOG_FILES
                ],
            }
        )
    )


def automatic_environment(profiles):
    relevant = []
    for profile_id in (
        TOOL_RESOLUTION_PROFILE_ID,
        SETUP_PROFILE_ID,
        VALIDATION_PROFILE_ID,
    ):
        profile = profiles.get(profile_id)
        if profile is None:
            return ""
        recipe = profile.data()
        recipe.pop("image")
        relevant.append(recipe)
    return digest(
        canonical(
            {
                "catalog_digest": catalog_digest(),
                "profiles": relevant,
                "package_origins": PACKAGE_ORIGINS,
                "package_bytes": MAX_PACKAGE_BYTES,
                "download_bytes": MAX_DOWNLOAD_BYTES,
                "expanded_bytes": MAX_EXPANDED_BYTES,
                "archive_entries": MAX_PACKAGE_ENTRIES,
            }
        )
    )


def parse_tool_requests(requests):
    if not isinstance(requests, list) or not 1 <= len(requests) <= len(OPTIONS):
        raise Rejected(
            "Tool resolution requires a bounded list of exact tool requests."
        )
    for row in requests:
        if (
            not isinstance(row, dict)
            or set(row) != {"name", "version"}
            or not (
                isinstance(row["name"], str)
                and re.fullmatch(r"[a-z0-9-]{1,32}", row["name"])
                and isinstance(row["version"], str)
                and re.fullmatch(r"[0-9][0-9.]{0,31}", row["version"])
            )
        ):
            raise Rejected("Tool requests accept only a name and an exact version.")
    if len({row["name"] for row in requests}) != len(requests):
        raise Rejected("Tool resolution accepts one version of each tool.")
    supported = {name: version for name, version, _ in OPTIONS}
    for row in requests:
        name, version = row["name"], row["version"]
        if version == supported.get(name) or (
            name in PUBLISHERS and VERSION.fullmatch(version)
        ):
            continue
        raise ToolUnavailable(f"The worker cannot resolve {name} {version}.")
    return sorted(requests, key=lambda row: row["name"])


def tool_resolution_context(requests, worker_binding, *, junit_tools=()):
    if not isinstance(junit_tools, (list, tuple)) or len(junit_tools) > 32:
        raise Rejected(
            "Tool resolution accepts a bounded list of JUnit launcher paths."
        )
    if not all(isinstance(path, str) for path in junit_tools):
        raise Rejected("Tool resolution requires exact JUnit launcher paths.")
    return {
        "schema_version": TOOL_RESOLUTION_SCHEMA,
        "kind": "tool-resolution",
        "catalog_digest": catalog_digest(),
        "worker_binding": sha256(worker_binding),
        "requests": parse_tool_requests(requests),
        "junit_tools": sorted(
            {junit_tool_path("${TOOLS}/" + path) for path in junit_tools}
        ),
    }


def check_tool_resolution_context(document, worker_binding):
    expected = tool_resolution_context(
        document.get("requests"),
        worker_binding,
        junit_tools=document.get("junit_tools"),
    )
    if canonical(document) != canonical(expected):
        raise Rejected(
            "Tool resolution context differs from its prepared worker binding."
        )
    return expected


def package_pin(package):
    pin = asdict(package)
    if not package.sha512:
        del pin["sha512"]
    return pin


def maven_package_pins():
    result = []
    for line in CATALOG_FILES[1].read_text(encoding="ascii").splitlines():
        origin, relative, size, checksum = line.split()
        group, artifact, version, _ = relative.rsplit("/", 3)
        result.append(
            {
                "name": group.replace("/", ".") + ":" + artifact,
                "version": version,
                "url": MAVEN_ORIGINS[origin] + relative,
                "sha256": checksum,
                "size": int(size),
                "format": "file",
                "target": "maven/" + relative,
                "strip_components": 0,
            }
        )
    return result


@cache
def reviewed_packages():
    releases = []
    for line in CATALOG_FILES[0].read_text(encoding="ascii").splitlines():
        name, version, url, checksum, size, archive, target, strip = line.split()
        releases.append(
            {
                "name": name,
                "version": version,
                "url": url,
                "sha256": checksum,
                "size": int(size),
                "format": archive,
                "target": target,
                "strip_components": int(strip),
            }
        )
    packages = parse_packages(releases)
    maven = parse_packages(maven_package_pins())
    android = (
        tuple(
            package
            for package in packages
            if package.name not in {"corretto", "node", "go"}
        )
        + maven
    )
    kotlin = tuple(
        replace(package, target="compiler/" + package.target.rsplit("/", 1)[1])
        for package in maven
        if package.target.endswith(".jar")
        and (package.name, package.version)
        in {
            ("org.jetbrains.kotlin:kotlin-compiler-embeddable", "1.4.32"),
            ("org.jetbrains.kotlin:kotlin-daemon-embeddable", "1.4.32"),
            ("org.jetbrains.kotlin:kotlin-reflect", "1.4.32"),
            ("org.jetbrains.kotlin:kotlin-script-runtime", "1.4.32"),
            ("org.jetbrains.kotlin:kotlin-stdlib", "1.4.32"),
            ("org.jetbrains:annotations", "13.0"),
            ("org.jetbrains.intellij.deps:trove4j", "1.0.20181211"),
        }
    )
    return {
        **{
            (package.name, package.version): (package,)
            for package in packages
            if package.name in {"corretto", "go", "node"}
        },
        ("android", "4.1.3"): android,
        ("kotlin", "1.4.32"): kotlin,
    }


def tool_resolution_hosts(requests):
    hosts = set()
    for row in parse_tool_requests(requests):
        tool = row["name"], row["version"]
        reviewed = reviewed_packages().get(tool)
        if reviewed is None:
            hosts.update(PUBLISHERS[tool[0]])
        else:
            hosts.update(package_host(package) for package in reviewed)
    return sorted(hosts)


def publisher_archive(name, version):
    if not VERSION.fullmatch(version):
        raise ToolUnavailable("The publisher requires an exact release version.")
    if name == "node":
        return f"https://nodejs.org/dist/v{version}/node-v{version}-linux-x64.tar.xz"
    if name == "go":
        return f"https://dl.google.com/go/go{version}.linux-amd64.tar.gz"
    raise ToolUnavailable("The worker has no publisher for this tool.")


def publisher_pin(name, version, checksum, size):
    return {
        "name": name,
        "version": version,
        "url": publisher_archive(name, version),
        "sha256": sha256(checksum),
        "size": size,
        "format": "tar",
        "target": name,
        "strip_components": 1,
    }


def validate_resolved_pins(pins, requests):
    packages = parse_packages(pins)
    expected = []
    for row in requests:
        name, version = row["name"], row["version"]
        known = reviewed_packages().get((name, version))
        if known is not None:
            expected.extend(package_pin(package) for package in known)
            continue
        if len(expected) >= len(packages):
            raise Rejected("The tool resolver did not report a requested release.")
        package = packages[len(expected)]
        expected.append(publisher_pin(name, version, package.sha256, package.size))
    if pins != expected:
        raise Rejected("Tool resolution pins differ from the requested tool releases.")
    return packages


def validate_tool_resolution(result, requests, *, junit_tools=()):
    expected = tool_resolution_context(requests, "0" * 64, junit_tools=junit_tools)
    if (
        not isinstance(result, dict)
        or set(result)
        != {
            "schema_version",
            "requests",
            "packages",
            "downloaded_bytes",
            "catalog_digest",
            "junit_tools",
        }
        or type(result["schema_version"]) is not int
        or result["schema_version"] != TOOL_RESOLUTION_SCHEMA
        or result["requests"] != expected["requests"]
        or result["junit_tools"] != expected["junit_tools"]
        or result["catalog_digest"] != catalog_digest()
        or type(result["downloaded_bytes"]) is not int
    ):
        raise Rejected(
            "The worker did not report the requested verified tool resolution."
        )
    packages = validate_resolved_pins(result["packages"], expected["requests"])
    if (
        not 0
        <= result["downloaded_bytes"]
        <= sum({package.sha256: package.size for package in packages}.values())
    ):
        raise Rejected("Tool resolution reported an invalid download byte count.")
    return result["packages"]
