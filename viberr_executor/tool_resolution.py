"""Worker contract for resolving bounded tool requests."""

from dataclasses import asdict, replace
from functools import cache
from pathlib import Path, PurePosixPath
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
    relative_path,
)
from .contracts import Profile, Rejected, canonical, digest, identifier, sha256
from .dynamic_build import (
    PINNED_PREPARATION_SCHEMA,
    PREPARATION_SCHEMA,
    SETUP_PROFILE_ID,
    VALIDATION_PROFILE_ID,
    BuildWaiting,
)
from .gradle_environment import (
    CORRETTO_VERSION,
    GradleDistribution,
    JvmWaiting,
    corretto_url,
    package_distribution,
    require_android_sdk,
)
from .tool_resolution_jvm import maven_requests
from .tool_resolution_npm import (
    NPM_HOST,
    matches_npm_release,
    npm_tarball_url,
    valid_npm_constraint,
    valid_npm_name,
)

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
    NPM_HOST,
    "repo.maven.apache.org",
)
TOOL_RESOLUTION_SCHEMA = 1
MAX_TOOL_REQUESTS = 24
CATALOG_FILES = tuple(
    Path(__file__).with_name(name) for name in ("tool_release.lock", "tool_maven.lock")
)
MAVEN_ORIGINS = {
    "central": "https://repo.maven.apache.org/maven2/",
    "google": "https://dl.google.com/dl/android/maven2/",
}
PUBLISHERS = {
    "go": ("go.dev", "dl.google.com"),
    "node": ("nodejs.org",),
    "gradle": ("mirrors.huaweicloud.com",),
    "corretto": ("corretto.aws",),
}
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
    ("gradle", "8.14.3", "Gradle distribution selected by the source wrapper"),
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
                "environment_preparation": PREPARATION_SCHEMA,
                "pinned_preparation": PINNED_PREPARATION_SCHEMA,
                "package_origins": PACKAGE_ORIGINS,
                "package_bytes": MAX_PACKAGE_BYTES,
                "download_bytes": MAX_DOWNLOAD_BYTES,
                "expanded_bytes": MAX_EXPANDED_BYTES,
                "archive_entries": MAX_PACKAGE_ENTRIES,
            }
        )
    )


def parse_tool_requests(requests):
    if not isinstance(requests, list) or not 1 <= len(requests) <= MAX_TOOL_REQUESTS:
        raise Rejected("Tool resolution requires a bounded list of tool requests.")
    supported = {name: version for name, version, _ in OPTIONS}
    normalized = {}
    target_roots = {}
    for row in requests:
        if (
            not isinstance(row, dict)
            or not {"name", "version"} <= row.keys() <= {"name", "version", "root"}
            or not isinstance(row["name"], str)
            or not isinstance(row["version"], str)
        ):
            raise Rejected("Tool requests accept a name, version, and optional root.")
        name, version = row["name"], row["version"]
        root = relative_path(row.get("root", "."), root=True)
        if (root, name) in normalized:
            raise Rejected("Tool resolution accepts one version of each tool per root.")
        if name == "android-sdk":
            try:
                require_android_sdk([version])
            except JvmWaiting as exc:
                raise ToolUnavailable(str(exc)) from None
        if name.startswith("npm:"):
            package = name[4:]
            if not valid_npm_name(package) or not valid_npm_constraint(version):
                raise Rejected(
                    "npm tool requests require a package and stable version constraint."
                )
            targets = (f"npm/{package}",)
        else:
            if (
                not re.fullmatch(r"[a-z0-9-]{1,32}", name)
                or len(version) > 32
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version)
            ):
                raise Rejected(
                    "Built-in tool requests require a name and exact version."
                )
            if name == "gradle":
                try:
                    GradleDistribution(version)
                except JvmWaiting as exc:
                    raise ToolUnavailable(str(exc)) from None
            known_jvm = (
                name == "gradle"
                or name == "corretto"
                and CORRETTO_VERSION.fullmatch(version)
            )
            if version != supported.get(name) and not (
                known_jvm or name in {"go", "node"} and VERSION.fullmatch(version)
            ):
                raise ToolUnavailable(f"The worker cannot resolve {name} {version}.")
            targets = tuple(
                package.target
                for package in reviewed_packages().get((name, version), ())
            ) or (("jdk" if name == "corretto" else name),)
        for target in targets:
            scoped = tool_target(root, target)
            if target_roots.setdefault(scoped, root) != root:
                raise Rejected("Tool install paths overlap across project roots.")
        normalized[root, name] = {"name": name, "version": version}
        if root != ".":
            normalized[root, name]["root"] = root
    for target, root in target_roots.items():
        if any(
            target_roots.get(parent.as_posix(), root) != root
            for parent in PurePosixPath(target).parents
        ):
            raise Rejected("Tool install paths overlap across project roots.")
    return [normalized[key] for key in sorted(normalized)]


def tool_target(root, target):
    if root == ".":
        return target
    return relative_path(f"roots/{root}/{target}")


def tool_resolution_context(
    requests, worker_binding, *, junit_tools=(), proposal=None, maven_round=None
):
    if not isinstance(junit_tools, (list, tuple)) or len(junit_tools) > 32:
        raise Rejected(
            "Tool resolution accepts a bounded list of JUnit launcher paths."
        )
    if not all(isinstance(path, str) for path in junit_tools):
        raise Rejected("Tool resolution requires exact JUnit launcher paths.")
    document = {
        "schema_version": TOOL_RESOLUTION_SCHEMA,
        "kind": "tool-resolution",
        "catalog_digest": catalog_digest(),
        "worker_binding": sha256(worker_binding),
        "requests": parse_tool_requests(requests),
        "junit_tools": sorted(
            {junit_tool_path("${TOOLS}/" + path) for path in junit_tools}
        ),
    }
    if proposal is not None:
        if not isinstance(proposal, dict) or proposal.keys() != {
            "proposal_digest",
            "policy_digest",
        }:
            raise Rejected("Tool resolution requires the original proposal and policy.")
        document["proposal"] = {key: sha256(value) for key, value in proposal.items()}
    if maven_round is not None:
        if (
            proposal is None
            or not isinstance(maven_round, dict)
            or maven_round.keys()
            != {"operation_id", "receipt_digest", "remaining", "requests"}
            or type(maven_round["remaining"]) is not int
            or not 0 <= maven_round["remaining"] <= MAX_DOWNLOAD_BYTES
        ):
            raise Rejected(
                "Maven acquisition requires a bounded offline preparation receipt."
            )
        document["maven_round"] = {
            "operation_id": identifier(maven_round["operation_id"]),
            "receipt_digest": sha256(maven_round["receipt_digest"]),
            "remaining": maven_round["remaining"],
            "requests": maven_requests(maven_round["requests"]),
        }
    return document


def check_tool_resolution_context(document, worker_binding):
    expected = tool_resolution_context(
        document.get("requests"),
        worker_binding,
        junit_tools=document.get("junit_tools"),
        proposal=document.get("proposal"),
        maven_round=document.get("maven_round"),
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
        if row["name"].startswith("npm:"):
            hosts.add(NPM_HOST)
            continue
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


def publisher_pin(name, version, checksum, size, *, root="."):
    return {
        "name": name,
        "version": version,
        "url": publisher_archive(name, version),
        "sha256": sha256(checksum),
        "size": size,
        "format": "tar",
        "target": tool_target(root, name),
        "strip_components": 1,
    }


def reviewed_tool_pins(name, version, root):
    return [
        {**package_pin(package), "target": tool_target(root, package.target)}
        for package in reviewed_packages().get((name, version), ())
    ]


def npm_tool_pin(name, version, checksum, integrity, size, *, root="."):
    return {
        "name": name,
        "version": version,
        "url": npm_tarball_url(name, version),
        "sha256": checksum,
        "sha512": integrity,
        "size": size,
        "format": "tar",
        "target": tool_target(root, f"npm/{name}"),
        "strip_components": 1,
    }


def validate_resolved_pins(pins, requests):
    packages = parse_packages(pins)
    expected = []
    by_url = {}
    for package in packages:
        integrity = (package.sha256, package.sha512, package.size)
        if by_url.setdefault(package.url, integrity) != integrity:
            raise Rejected("The tool resolver reported conflicting pins for a release.")
    for row in parse_tool_requests(requests):
        name, version = row["name"], row["version"]
        root = row.get("root", ".")
        known = reviewed_tool_pins(name, version, root)
        if known:
            expected.extend(known)
            continue
        if len(expected) >= len(packages):
            raise Rejected("The tool resolver did not report a requested release.")
        package = packages[len(expected)]
        if name in {"gradle", "corretto"}:
            try:
                matched = (
                    package_distribution(package) is not None
                    and package.target == tool_target(root, "gradle")
                    if name == "gradle"
                    else package.url == corretto_url(version)
                    and package.target == tool_target(root, "jdk")
                    and package.format == "tar"
                    and package.strip_components == 1
                )
            except JvmWaiting as exc:
                raise Rejected(str(exc)) from None
            if not matched or (package.name, package.version) != (name, version):
                raise Rejected(
                    "The JVM archive differs from the requested Linux tool release."
                )
            expected.append(package_pin(package))
            continue
        if name.startswith("npm:"):
            if not package.sha512 or not matches_npm_release(package.version, version):
                raise Rejected(
                    "The npm release does not verify the requested constraint."
                )
            expected.append(
                npm_tool_pin(
                    name[4:],
                    package.version,
                    package.sha256,
                    package.sha512,
                    package.size,
                    root=root,
                )
            )
        else:
            expected.append(
                publisher_pin(name, version, package.sha256, package.size, root=root)
            )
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
