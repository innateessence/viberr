"""Freeze repository checks at intake and bind them to exact candidate bytes."""

from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
import json
import re

from .native_contract import NativeContractError, canonical, digest, identifier
from .native_workspace import atomic_bytes
from .workspaces import private_directory

MAX_PROPOSAL = 16 * 1024
MAX_FROZEN_PROPOSAL = 224 * 1024
MAX_MANIFEST = 256 * 1024
MAX_INPUTS = 128
MAX_TOOL_REQUESTS = 24
LEGACY_RECEIPT_FIELDS = {
    "operation_id",
    "source_digest",
    "catalog_digest",
    "receipt_digest",
    "packages_digest",
}
RESOLUTION_BINDING_FIELDS = {
    "source_digest",
    "operation_id",
    "policy_digest",
    "proposal_digest",
    "worker_boot",
}
RESOLUTION_RECEIPT_FIELDS = (
    LEGACY_RECEIPT_FIELDS
    | RESOLUTION_BINDING_FIELDS
    | {
        "schema_version",
        "request_digest",
    }
)
ENVIRONMENT_BLOCKED = "environment_blocked"
TERMINAL_OUTCOMES = {"needs_input", "waiting", ENVIRONMENT_BLOCKED}
DEPENDENCY_FILENAMES = {
    "cargo.toml",
    "composer.json",
    "deno.json",
    "deno.jsonc",
    "directory.packages.props",
    "gemfile",
    "go.mod",
    "go.sum",
    "go.work",
    "go.work.sum",
    "mix.exs",
    "package.json",
    "package.resolved",
    "pipfile",
    "podfile",
    "pom.xml",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "verification-metadata.xml",
    "gradle-wrapper.properties",
    "gradle-daemon-jvm.properties",
    ".java-version",
    "libs.versions.toml",
}
BUILD_FILENAMES = {
    "build.gradle",
    "build.gradle.kts",
    "gradle.properties",
    "settings.gradle",
    "settings.gradle.kts",
}
VERSION_FILENAMES = {
    ".go-version",
    ".java-version",
    ".node-version",
    ".nvmrc",
    ".python-version",
    ".ruby-version",
    ".sdkmanrc",
    ".tool-versions",
}
JVM_DEPENDENCY_FILENAMES = BUILD_FILENAMES | {
    "pom.xml",
    "gradle-wrapper.properties",
    "gradle-daemon-jvm.properties",
    ".java-version",
    "libs.versions.toml",
    "gradle.lockfile",
    "verification-metadata.xml",
}
LOCK_NAME = re.compile(
    r"(?:^|[._-])(?:lock|locks|lockfile|lockb)(?:\.(?:json|ya?ml|toml|xml|txt|hcl))?$"
)
NPM_LOCKS = {"npm-shrinkwrap.json", "package-lock.json"}
NPM_NAME = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
NPM_NUMBER = r"(?:0|[1-9][0-9]*)"
NPM_IDENTIFIER = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
NPM_VERSION = re.compile(
    rf"{NPM_NUMBER}\.{NPM_NUMBER}\.{NPM_NUMBER}(?:-{NPM_IDENTIFIER})?(?:\+{NPM_IDENTIFIER})?"
)
NPM_REQUEST_NUMBER = r"(?:0|[1-9][0-9]{0,3})"
NPM_REQUEST_VERSION = re.compile(
    rf"[\^~]?{NPM_REQUEST_NUMBER}(?:\.{NPM_REQUEST_NUMBER}){{2}}"
)
NPM_DIRECT_FIELDS = ("dependencies", "devDependencies")
NPM_UNSUPPORTED_FIELDS = (
    "bundleDependencies",
    "bundledDependencies",
    "optionalDependencies",
    "overrides",
    "peerDependencies",
    "peerDependenciesMeta",
    "workspaces",
)
PROMPT_SCHEMA = {
    "schema_version": 1,
    "inputs": [{"path": "repo-relative path", "sha256": "", "dependency": True}],
    "packages": [],
    "checks": [
        {
            "cwd": ".",
            "argv": ["${TOOLS}/bin/test-runner", "argument"],
            "evidence": [{"kind": "junit", "path": "source/results.xml"}],
        }
    ],
}


class AutomaticChecksError(ValueError):
    environment_blocker = False

    def __init__(self, message, outcome="needs_input", *, environment_blocker=False):
        self.outcome = outcome
        if environment_blocker:
            self.environment_blocker = True
        super().__init__(message)


class AutomaticEnvironmentError(AutomaticChecksError):
    environment_blocker = True

    def __init__(self, message):
        super().__init__(message, outcome="waiting")


class GradleResolutionRequired(AutomaticChecksError):
    def __init__(self):
        super().__init__(
            "Changed Gradle inputs require fresh offline dependency resolution.",
            "waiting",
        )


class MissingAutomaticVerificationInputs(AutomaticChecksError):
    def __init__(self, paths):
        self.paths = sorted(paths)
        super().__init__(
            f"Restore the required verification inputs: {', '.join(self.paths)}",
            "waiting",
        )


def is_automatic_profile(profile_id):
    if not profile_id:
        return False
    try:
        from viberr_executor.validation_profile import AUTOMATIC_PROFILE_ID
    except ModuleNotFoundError as exc:
        if exc.name != "viberr_executor":
            raise
        return False
    return profile_id == AUTOMATIC_PROFILE_ID


def automatic_project(snapshot):
    return is_automatic_profile(
        snapshot.get("execution_policy", {}).get("validation_profile")
    )


def build_plan(proposal, locks, packages):
    return {
        "schema_version": 2,
        "locks": locks,
        "packages": packages,
        "checks": proposal["checks"],
    }


def check_plan(plan, *, resolved=False):
    from viberr_executor.build_plan import BuildPlanError, parse_build_plan

    try:
        return parse_build_plan(plan)
    except BuildPlanError as exc:
        outcome = (
            "waiting" if resolved or "package" in str(exc).lower() else "needs_input"
        )
        raise AutomaticChecksError(str(exc), outcome) from None


def parse_tool_request_rows(requests):
    from viberr_executor.build_plan import BuildPlanError, relative_path

    if not isinstance(requests, list) or not requests:
        raise AutomaticChecksError("Supply a nonempty list of tool requests.")
    if len(requests) > MAX_TOOL_REQUESTS:
        raise AutomaticEnvironmentError(
            f"Automatic intake can prepare at most {MAX_TOOL_REQUESTS} tool requests."
        )
    parsed = {}
    for request in requests:
        if (
            not isinstance(request, dict)
            or not {"name", "version"} <= request.keys() <= {"name", "version", "root"}
            or not isinstance(request["name"], str)
            or not isinstance(request["version"], str)
        ):
            raise AutomaticChecksError(
                "Tool requests accept only a name, version and optional root."
            )
        name, version = request["name"], request["version"]
        target = name
        if name.startswith("npm:"):
            package = name.removeprefix("npm:")
            if len(package) > 128 or not re.fullmatch(NPM_NAME, package):
                raise AutomaticChecksError("Use a bounded npm registry package name.")
            if not NPM_REQUEST_VERSION.fullmatch(version):
                raise AutomaticChecksError(
                    "Request a stable npm release or a bounded ^ or ~ version range."
                )
            target = f"npm/{package}"
        elif name == "android-sdk" and re.fullmatch(
            r"(?:[0-9]+|platforms;android-[0-9]+|build-tools;[0-9.]+|platform-tools|emulator)",
            version,
        ):
            target = "android-sdk"
        elif (
            not re.fullmatch(r"[a-z0-9-]{1,32}", name)
            or len(version) > 32
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version)
        ):
            raise AutomaticChecksError(
                "Request an exact release for each named build tool."
            )
        try:
            root = relative_path(request.get("root", "."), root=True)
            if root != ".":
                relative_path(f"roots/{root}/{target}")
        except BuildPlanError:
            raise AutomaticChecksError(
                "Use canonical repository-relative tool roots."
            ) from None
        if (root, name) in parsed:
            raise AutomaticChecksError(
                "Choose one version requirement per tool in each project root."
            )
        parsed[root, name] = {"name": name, "version": version}
        if root != ".":
            parsed[root, name]["root"] = root
    return [parsed[key] for key in sorted(parsed)]


def proposed_tool_requests(proposal):
    """Validate draft requests without admitting them to the accepted plan."""
    if not isinstance(proposal, dict) or "tool_requests" not in proposal:
        return []
    draft = {key: value for key, value in proposal.items() if key != "tool_requests"}
    if "tool_resolution" in draft or "jvm_resolution" in draft:
        raise AutomaticChecksError("Only the worker records tool resolution receipts.")
    if draft.get("packages") or "tools" in draft:
        raise AutomaticChecksError(
            "Use either resolver tool requests or previously verified tool pins."
        )
    requests = parse_tool_request_rows(proposal["tool_requests"])
    validate_automatic_checks(draft)
    if len(canonical(proposal)) > MAX_PROPOSAL:
        raise AutomaticChecksError(
            "The Automatic checks proposal exceeds its byte limit."
        )
    return requests


def with_resolved_tools(proposal, packages, receipt, *, binding=None):
    requests = proposed_tool_requests(proposal)
    if not requests:
        raise AutomaticChecksError("Verified tools require the original tool requests.")
    if not isinstance(packages, list) or not packages:
        raise AutomaticChecksError(
            "The worker did not resolve the requested tools.", "waiting"
        )
    resolved = {key: value for key, value in proposal.items() if key != "tool_requests"}
    resolved.update(packages=packages, tools=requests, tool_resolution=receipt)
    validate_automatic_checks(resolved)
    if binding is not None or set(receipt) == RESOLUTION_RECEIPT_FIELDS:
        if (
            set(receipt) != RESOLUTION_RECEIPT_FIELDS
            or binding != {key: receipt[key] for key in RESOLUTION_BINDING_FIELDS}
            or receipt["proposal_digest"] != digest(proposal)
        ):
            raise AutomaticChecksError(
                "Tool resolution differs from the authenticated setup operation.",
                "waiting",
            )
    return resolved


def validate_resolution_receipt(receipt, packages, tools):
    if not isinstance(receipt, dict) or receipt.keys() not in (
        LEGACY_RECEIPT_FIELDS,
        RESOLUTION_RECEIPT_FIELDS,
    ):
        raise AutomaticChecksError(
            "Verified tool pins require a sealed resolution receipt."
        )
    bound = receipt.keys() == RESOLUTION_RECEIPT_FIELDS
    if bound and (
        type(receipt["schema_version"]) is not int or receipt["schema_version"] != 2
    ):
        raise AutomaticChecksError("Unsupported tool resolution receipt version.")
    identifiers = {"operation_id", "worker_boot"} if bound else {"operation_id"}
    try:
        for field in identifiers:
            identifier(receipt[field])
        if any(
            not isinstance(receipt[field], str)
            or not re.fullmatch("[a-f0-9]{64}", receipt[field])
            for field in receipt.keys() - identifiers - {"schema_version"}
        ):
            raise AutomaticChecksError(
                "Verified tool pins require a sealed resolution receipt."
            )
        if not packages or receipt["packages_digest"] != digest(packages) or not tools:
            raise AutomaticChecksError(
                "Verified tool pins differ from the setup receipt."
            )
        if bound and (
            tools != parse_tool_request_rows(tools)
            or receipt["request_digest"] != digest(tools)
        ):
            raise AutomaticChecksError(
                "Verified tool requests differ from the setup receipt."
            )
    except NativeContractError as exc:
        raise AutomaticChecksError(str(exc)) from None
    return bound


def validated_jvm_packages(proposal):
    from viberr_executor.build_plan import BuildPlanError, parse_packages
    from viberr_executor.contracts import Rejected
    from viberr_executor.dynamic_build import preparation_binding
    from viberr_executor.gradle_environment import JvmWaiting
    from viberr_executor.tool_resolution_jvm import MavenArtifact

    receipt = proposal.get("jvm_resolution")
    if receipt is None:
        return []
    tool_receipt = proposal.get("tool_resolution", {})
    if (
        not isinstance(receipt, dict)
        or receipt.keys()
        != {
            "packages",
            "packages_digest",
            "receipt_digest",
            "source_digest",
            "operation_id",
            "plan_digest",
            "policy_digest",
            "proposal_digest",
            "worker_boot",
            "maven_operations",
        }
        or tool_receipt.get("schema_version") != 2
        or receipt["source_digest"] != tool_receipt.get("source_digest")
        or any(
            receipt[key] != tool_receipt.get(key)
            for key in ("policy_digest", "proposal_digest", "worker_boot")
        )
        or not isinstance(receipt["plan_digest"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", receipt["plan_digest"])
        or not isinstance(receipt["receipt_digest"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", receipt["receipt_digest"])
        or not isinstance(receipt["packages"], list)
        or not receipt["packages"]
        or receipt["packages_digest"] != digest(receipt["packages"])
    ):
        raise AutomaticChecksError(
            "JVM packages require the sealed preparation for the original source.",
            "waiting",
        )
    try:
        identifier(receipt["operation_id"])
        preparation_binding(
            {
                "resolution_operation_id": tool_receipt["operation_id"],
                "resolution_receipt_digest": tool_receipt["receipt_digest"],
                "request_digest": tool_receipt["request_digest"],
                "proposal_digest": receipt["proposal_digest"],
                "policy_digest": receipt["policy_digest"],
                "maven_operations": receipt["maven_operations"],
            }
        )
    except (NativeContractError, Rejected) as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None
    roots = {
        row.get("root", ".")
        for row in proposal.get("tools", ())
        if row["name"] == "gradle"
    }
    try:
        for package in parse_packages(receipt["packages"]):
            separators = sorted(roots, key=len, reverse=True)
            for root in separators:
                prefix = "maven/" if root == "." else f"roots/{root}/maven/"
                if package.target.startswith(prefix):
                    break
            else:
                raise AutomaticChecksError(
                    "JVM packages require a prepared Gradle root.", "waiting"
                )
            origin, separator, path = package.target.removeprefix(prefix).partition("/")
            if not separator:
                raise AutomaticChecksError(
                    "JVM package paths require the approved Maven layout.", "waiting"
                )
            artifact = MavenArtifact(origin, path)
            if (package.name, package.version, package.url) != (
                artifact.name,
                artifact.version,
                artifact.url,
            ) or (package.format, package.strip_components) != ("file", 0):
                raise AutomaticChecksError(
                    "JVM packages differ from their approved Maven identities.",
                    "waiting",
                )
    except (BuildPlanError, JvmWaiting) as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None
    return receipt["packages"]


def jvm_dependency_changes(proposal, paths):
    if not uses_bound_resolution(proposal):
        return False
    roots = [
        row.get("root", ".") for row in proposal["tools"] if row["name"] == "gradle"
    ]
    return bool(roots) and all(
        (
            filename(path) in JVM_DEPENDENCY_FILENAMES
            or path.endswith(".gradle.lockfile")
            or "gradle/dependency-locks/" in path
            and path.endswith(".lockfile")
        )
        and any(root == "." or path.startswith(root + "/") for root in roots)
        for path in paths
    )


def validate_automatic_checks(proposal):
    from viberr_executor.build_plan import BuildPlanError, relative_path

    required = {"schema_version", "inputs", "packages", "checks"}
    if (
        not isinstance(proposal, dict)
        or not required
        <= proposal.keys()
        <= required | {"package_manifest", "tools", "tool_resolution", "jvm_resolution"}
        or type(proposal["schema_version"]) is not int
        or proposal["schema_version"] != 1
    ):
        raise AutomaticChecksError(
            "Intake must supply the versioned Automatic checks proposal."
        )
    inputs = proposal["inputs"]
    packages = proposal["packages"]
    tools = proposal.get("tools", [])
    has_resolution = "tool_resolution" in proposal
    bound_resolution = has_resolution and validate_resolution_receipt(
        proposal["tool_resolution"], packages, tools
    )
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS:
        raise AutomaticChecksError("Identify the build and verification input paths.")
    if not isinstance(packages, list) or len(packages) > (
        512 if has_resolution else 24
    ):
        raise AutomaticChecksError(
            "Supply up to 24 tool pins and use a committed package manifest for larger closures."
        )
    if not bound_resolution and any(
        isinstance(pin, dict) and "sha512" in pin for pin in packages
    ):
        raise AutomaticChecksError("Supply SHA-256 tool pins for Automatic checks.")
    locks = []
    try:
        for entry in inputs:
            if (
                not isinstance(entry, dict)
                or not {"path", "sha256"}
                <= entry.keys()
                <= {"path", "sha256", "dependency"}
                or type(entry.get("dependency", True)) is not bool
                or not isinstance(entry["sha256"], str)
                or (
                    entry["sha256"]
                    and not re.fullmatch("[0-9a-f]{64}", entry["sha256"])
                )
            ):
                raise AutomaticChecksError(
                    "Each Automatic input needs a path and SHA-256 or an empty hash for discovery."
                )
            locks.append(
                {
                    "path": relative_path(entry["path"]),
                    "sha256": entry["sha256"] or "0" * 64,
                }
            )
        if "package_manifest" in proposal:
            manifest = relative_path(proposal["package_manifest"])
            if manifest not in {lock["path"] for lock in locks}:
                raise AutomaticChecksError(
                    "Include the package manifest among the frozen input paths."
                )
            if (
                dependency_path(manifest, version_selectors=bound_resolution)
                or filename(manifest) in BUILD_FILENAMES
            ):
                raise AutomaticChecksError(
                    "Give the package manifest a separate path from dependency and build inputs."
                )
        if len(canonical(proposal)) > (
            MAX_FROZEN_PROPOSAL if has_resolution else MAX_PROPOSAL
        ):
            raise AutomaticChecksError(
                "The Automatic checks proposal exceeds its byte limit."
            )
    except (BuildPlanError, NativeContractError) as exc:
        raise AutomaticChecksError(str(exc)) from None
    if not bound_resolution and (
        not isinstance(tools, list)
        or len(tools) > MAX_TOOL_REQUESTS
        or any(
            not isinstance(tool, dict)
            or set(tool) != {"name", "version"}
            or any(
                not isinstance(value, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+~-]{0,127}", value)
                for value in tool.values()
            )
            for tool in tools
        )
    ):
        raise AutomaticChecksError(
            "Use bounded names and exact versions for detected tools."
        )
    check_plan(
        build_plan(proposal, locks, [*packages, *validated_jvm_packages(proposal)])
    )
    return proposal


def automatic_prompt_view(proposal, *, include_tool_layout=False):
    if "tool_resolution" not in proposal:
        return proposal
    view = {
        key: value
        for key, value in proposal.items()
        if key not in {"packages", "jvm_resolution"}
    }
    if include_tool_layout:
        view["tool_layout"] = [
            {key: package[key] for key in ("name", "version", "target")}
            for package in proposal["packages"]
        ]
    return view


def filename(path):
    return path.rsplit("/", 1)[-1]


def dependency_path(path, *, version_selectors=False):
    *directories, name = path.lower().split("/")
    return (
        name in DEPENDENCY_FILENAMES
        or (version_selectors and name in VERSION_FILENAMES)
        or bool(LOCK_NAME.search(name))
        or name == "npm-shrinkwrap.json"
        or (
            name.endswith((".txt", ".in"))
            and (
                name.startswith(("requirements", "constraints"))
                or any(part in {"requirements", "constraints"} for part in directories)
            )
        )
    )


def uses_bound_resolution(proposal):
    return proposal.get("tool_resolution", {}).get("schema_version") == 2


def source_inputs(proposal, files):
    from viberr_executor.build_plan import BuildPlanError, relative_path

    entries = proposal["inputs"]
    known = {entry["path"] for entry in entries}
    # Older baselines did not record these files and cannot distinguish them from candidate additions.
    version_selectors = uses_bound_resolution(proposal)
    try:
        extra = [
            {"path": relative_path(path), "sha256": "", "dependency": True}
            for path in sorted(files.keys() - known)
            if dependency_path(path, version_selectors=version_selectors)
            or filename(path).lower() in BUILD_FILENAMES
        ]
    except BuildPlanError as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None
    if len(entries) + len(extra) > MAX_INPUTS:
        raise AutomaticChecksError(
            "Automatic build inputs exceed their limit.", "waiting"
        )
    return entries + extra


def dependency_inputs(proposal, entries):
    manifest = proposal.get("package_manifest")
    version_selectors = uses_bound_resolution(proposal)
    return {
        entry["path"]
        for entry in entries
        if entry["path"] != manifest
        and (
            entry.get("dependency", True)
            or dependency_path(entry["path"], version_selectors=version_selectors)
        )
    }


def verification_inputs(proposal):
    version_selectors = uses_bound_resolution(proposal)
    return {
        entry["path"]
        for entry in proposal["inputs"]
        if entry.get("dependency") is False
        and entry["path"] != proposal.get("package_manifest")
        and not dependency_path(entry["path"], version_selectors=version_selectors)
    }


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError("Invalid JSON constant.")


def resolution_file(path, files):
    content = files[path][1]
    try:
        if len(content) <= MAX_MANIFEST:
            data = json.loads(
                content.decode("utf-8"),
                object_pairs_hook=unique_fields,
                parse_constant=reject_constant,
            )
            if isinstance(data, dict):
                return data
    except (ValueError, RecursionError):
        pass
    raise AutomaticChecksError(f"Invalid dependency resolution JSON: {path}", "waiting")


def artifact_lock(path, files):
    data = resolution_file(path, files)
    if (
        data.keys() != {"schema_version", "artifacts"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or not isinstance(data["artifacts"], list)
        or any(isinstance(pin, dict) and "sha512" in pin for pin in data["artifacts"])
    ):
        raise AutomaticChecksError(f"Invalid exact artifact lock: {path}", "waiting")
    return data["artifacts"]


def committed_tool_pins(proposal, source):
    from viberr_executor.artifacts import unpack

    validate_automatic_checks(proposal)
    if "tool_resolution" in proposal:
        raise AutomaticChecksError("Only the worker records tool resolution receipts.")
    if not proposal["packages"]:
        raise AutomaticChecksError(
            "Request the exact releases needed to launch the required JUnit tests."
        )
    files = unpack(source.archive)
    verified = []
    for entry in source_inputs(proposal, files):
        path = entry["path"]
        if path in files and path.endswith(".lock.json"):
            verified.extend(artifact_lock(path, files))
    if any(pin not in verified for pin in proposal["packages"]):
        raise AutomaticChecksError(
            "Request exact tools from the resolver or select the tool pins already committed in an exact artifact lock."
        )


def npm_artifact(path, name, version, data):
    if (
        not isinstance(data, dict)
        or data.get("version") != version
        or data.get("name", name) != name
    ):
        raise AutomaticChecksError(
            f"Regenerate the npm lock for {name} at its exact declared version: {path}",
            "waiting",
        )
    if any(
        data.get(field)
        for field in (*NPM_DIRECT_FIELDS, *NPM_UNSUPPORTED_FIELDS, "inBundle", "link")
    ):
        raise AutomaticChecksError(
            f"Automatic npm resolution cannot verify transitive, bundled or linked packages: {path}",
            "waiting",
        )
    url = f"https://registry.npmjs.org/{name}/-/{filename(name)}-{version}.tgz"
    integrity = data.get("integrity")
    if data.get("resolved") != url:
        raise AutomaticChecksError(
            f"Use the canonical npm registry artifact for {name}: {path}", "waiting"
        )
    try:
        algorithm, _, encoded = (
            integrity.partition("-") if isinstance(integrity, str) else ("", "", "")
        )
        size = {"sha256": 32, "sha512": 64}.get(algorithm)
        if size is None or len(encoded) != 4 * ((size + 2) // 3):
            raise ValueError
        checksum = b64decode(encoded, validate=True)
        if len(checksum) != size or b64encode(checksum).decode() != encoded:
            raise ValueError
    except ValueError:
        raise AutomaticChecksError(
            f"Provide canonical SHA-256 or SHA-512 npm lock integrity for {name}: {path}",
            "waiting",
        ) from None
    return url, (name, version, algorithm, checksum.hex())


def npm_artifacts(path, manifest, files):
    data = resolution_file(path, files)
    declarations = resolution_file(manifest, files)
    locked = data.get("packages")
    root = locked.get("") if isinstance(locked, dict) else None
    if (
        type(data.get("lockfileVersion")) is not int
        or data["lockfileVersion"] != 3
        or not isinstance(root, dict)
        or "dependencies" in data
        or any(root.get(key) != declarations.get(key) for key in ("name", "version"))
        or any(
            key in data and data[key] != declarations.get(key)
            for key in ("name", "version")
        )
    ):
        raise AutomaticChecksError(
            f"Regenerate an npm v3 lock that matches its package.json: {path}",
            "waiting",
        )
    if any(
        declarations.get(field) or root.get(field) for field in NPM_UNSUPPORTED_FIELDS
    ):
        raise AutomaticChecksError(
            f"Automatic npm resolution supports direct registry dependencies only: {path}",
            "waiting",
        )

    required = {}
    for field in NPM_DIRECT_FIELDS:
        direct = declarations.get(field, {})
        if not isinstance(direct, dict) or direct != root.get(field, {}):
            raise AutomaticChecksError(
                f"Regenerate the npm lock from the current package.json dependencies: {path}",
                "waiting",
            )
        for name, version in direct.items():
            if (
                not re.fullmatch(NPM_NAME, name)
                or not isinstance(version, str)
                or not NPM_VERSION.fullmatch(version)
                or required.setdefault(name, version) != version
            ):
                raise AutomaticChecksError(
                    f"Use one exact registry version per direct dependency in {manifest}.",
                    "waiting",
                )

    locations = {f"node_modules/{name}" for name in required}
    if locked.keys() != locations | {""}:
        raise AutomaticChecksError(
            f"Regenerate the npm lock with exactly the declared direct packages: {path}",
            "waiting",
        )
    return dict(
        npm_artifact(path, name, version, locked[f"node_modules/{name}"])
        for name, version in required.items()
    )


def scoped_packages(path, files, hashes, dependencies):
    data = resolution_file(path, files)
    if (
        data.keys() != {"schema_version", "inputs", "packages"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or not isinstance(data["inputs"], list)
        or not isinstance(data["packages"], list)
    ):
        raise AutomaticChecksError(
            f"Invalid scoped package manifest: {path}", "waiting"
        )
    bound = set()
    for entry in data["inputs"]:
        if not isinstance(entry, dict) or entry.keys() != {"path", "sha256"}:
            raise AutomaticChecksError(
                f"Invalid package manifest input: {path}", "waiting"
            )
        source = entry["path"]
        if not isinstance(source, str) or source not in dependencies or source in bound:
            raise AutomaticChecksError(
                f"Invalid package manifest input: {path}", "waiting"
            )
        if not hashes.get(source) or hashes[source] != entry["sha256"]:
            raise AutomaticChecksError(
                f"Package manifest does not bind the exact input: {source}", "waiting"
            )
        bound.add(source)

    expected = {}
    verified = set()
    for lock in sorted(bound):
        if filename(lock) not in NPM_LOCKS:
            continue
        directory = lock.removesuffix(filename(lock))
        manifest = directory + "package.json"
        if manifest not in bound or any(
            alternate != filename(lock) and directory + alternate in files
            for alternate in NPM_LOCKS
        ):
            raise AutomaticChecksError(
                f"Bind one npm lock and its package.json: {lock}", "waiting"
            )
        for url, identity in npm_artifacts(lock, manifest, files).items():
            if expected.setdefault(url, identity) != identity:
                raise AutomaticChecksError(
                    f"Conflicting locked npm artifact: {lock}", "waiting"
                )
        verified.update((lock, manifest))
    if verified != bound:
        missing = next(iter(sorted(bound - verified)))
        raise AutomaticChecksError(
            f"Cannot verify dependency input: {missing}", "waiting"
        )

    pins = []
    seen = set()
    for package in data["packages"]:
        url = package.get("url") if isinstance(package, dict) else None
        identity = expected.get(url) if isinstance(url, str) else None
        if identity is None or url in seen:
            raise AutomaticChecksError(
                f"Package manifest contains an unrelated or duplicate pin: {path}",
                "waiting",
            )
        name, version, algorithm, checksum = identity
        if (
            (package.get("name"), package.get("version")) != (name, version)
            or (algorithm == "sha256" and package.get("sha256") != checksum)
            or "sha512" in package
        ):
            raise AutomaticChecksError(
                f"Package pin differs from its locked npm artifact: {path}", "waiting"
            )
        pins.append(
            {**package, "sha512": checksum} if algorithm == "sha512" else package
        )
        seen.add(url)
    if seen != expected.keys():
        raise AutomaticChecksError(
            f"Supply verified URL, byte size and SHA-256 pins for all locked npm artifacts: {path}",
            "waiting",
        )
    return pins, verified


def resolve_packages(proposal, files, hashes, dependencies, changed):
    from viberr_executor.build_plan import BuildPlanError, parse_packages

    packages = [*proposal["packages"], *validated_jvm_packages(proposal)]
    verified = set()
    manifest = proposal.get("package_manifest")
    if manifest in hashes:
        scoped, verified = scoped_packages(manifest, files, hashes, dependencies)
        packages.extend(scoped)
        changed = changed | {
            path for path in dependencies & hashes.keys() if filename(path) in NPM_LOCKS
        }
    for path in sorted(dependencies & hashes.keys()):
        if path.endswith(".lock.json"):
            pins = artifact_lock(path, files)
            try:
                parse_packages(pins)
            except BuildPlanError as exc:
                raise AutomaticChecksError(str(exc), "waiting") from None
            packages.extend(pin for pin in pins if pin not in proposal["packages"])
            verified.add(path)
    unresolved = sorted(changed - verified)
    if unresolved and jvm_dependency_changes(proposal, unresolved):
        raise GradleResolutionRequired()
    if unresolved:
        raise AutomaticChecksError(
            f"Resolve changed or new dependencies from exact lock inputs: {', '.join(unresolved[:3])}",
            "waiting",
        )
    return packages


def resolved_plan(proposal, locks, packages):
    from viberr_executor.gradle_environment import checked_gradle_roots
    from viberr_executor.tool_resolution_jvm import maven_repository_overlap

    plan = build_plan(proposal, locks, packages)
    parsed = check_plan(plan, resolved=True)
    junit_arguments = [
        argument
        for check in parsed.checks
        if any(evidence.kind == "junit" for evidence in check.evidence)
        for argument in check.argv
        if "${TOOLS}/" in argument
    ]
    approved_count = len(proposal["packages"]) + len(validated_jvm_packages(proposal))
    gradle_roots = checked_gradle_roots(
        parsed.packages[: len(proposal["packages"])],
        [check.argv for check in parsed.checks],
    )
    for package in parsed.packages[approved_count:]:
        if maven_repository_overlap(package.target, gradle_roots):
            raise AutomaticChecksError(
                "Maven repository paths require sealed JVM acquisition receipts.",
                "waiting",
            )
        root = package.target.split("/", 1)[0]
        if root == "roots" and uses_bound_resolution(proposal):
            raise AutomaticChecksError(
                "Rooted tool targets are reserved for verified setup packages.",
                "waiting",
            )
        if root == ".":
            raise AutomaticChecksError(
                "Resolved dependency packages must use a dedicated tools subdirectory.",
                "waiting",
            )
        reference = re.escape("${TOOLS}/" + root) + r"(?=$|[/:;,=])"
        if any(re.search(reference, argument) for argument in junit_arguments):
            raise AutomaticChecksError(
                f"Resolved dependency package target overlaps a frozen JUnit tool directory: {package.target}",
                "waiting",
            )
    return plan


def freeze_automatic_checks(proposal, source):
    from viberr_executor.artifacts import unpack

    proposal = deepcopy(validate_automatic_checks(proposal))
    files = unpack(source.archive)
    entries = source_inputs(proposal, files)
    proposal["inputs"] = entries
    hashes = {}
    for entry in entries:
        path = entry["path"]
        sha = sha256(files[path][1]).hexdigest() if path in files else ""
        if entry["sha256"] and entry["sha256"] != sha:
            raise AutomaticChecksError(
                f"Proposed input hash differs from the inspected source: {path}"
            )
        entry["sha256"] = sha
        if sha:
            hashes[path] = sha
    dependencies = dependency_inputs(proposal, entries)
    packages = resolve_packages(proposal, files, hashes, dependencies, set())
    locks = [
        {"path": entry["path"], "sha256": entry["sha256"] or "0" * 64}
        for entry in entries
    ]
    resolved_plan(proposal, locks, packages)
    return validate_automatic_checks(proposal)


def append_native_visual_check(baseline, proposed):
    from viberr_executor.build_plan import NATIVE_EVIDENCE, native_entrypoint

    if proposed is None or proposed == baseline:
        return baseline
    if (
        "tool_resolution" in baseline
        and isinstance(proposed, dict)
        and set(proposed) == {"native_check"}
    ):
        check = proposed["native_check"]
        proposed = {**baseline, "checks": [*baseline["checks"], check]}
        validate_automatic_checks(proposed)
        try:
            entrypoint = native_entrypoint(tuple(check["argv"]))
        except ValueError as exc:
            raise AutomaticChecksError(str(exc)) from None
        if entrypoint not in {entry["path"] for entry in baseline["inputs"]}:
            proposed["inputs"] = [
                *baseline["inputs"],
                {"path": entrypoint, "sha256": "", "dependency": False},
            ]
    validate_automatic_checks(proposed)
    existing = baseline["checks"]
    if (
        len(proposed["checks"]) != len(existing) + 1
        or proposed["checks"][:-1] != existing
        or {
            key: value
            for key, value in proposed.items()
            if key not in {"checks", "inputs"}
        }
        != {
            key: value
            for key, value in baseline.items()
            if key not in {"checks", "inputs"}
        }
    ):
        raise AutomaticChecksError(
            "Keep the verified Automatic baseline and append only one native visual check."
        )
    added = proposed["checks"][-1]
    if len(added["evidence"]) != 1 or added["evidence"][0]["kind"] != NATIVE_EVIDENCE:
        raise AutomaticChecksError(
            "The added Automatic check must be a native-x11 capture."
        )
    entrypoint = native_entrypoint(tuple(added["argv"]))
    inputs = baseline["inputs"]
    if entrypoint not in {entry["path"] for entry in inputs}:
        inputs = [*inputs, {"path": entrypoint, "sha256": "", "dependency": False}]
    if proposed["inputs"] != inputs:
        raise AutomaticChecksError(
            "Keep the verified inputs and add only the native capture entrypoint."
        )
    return proposed


def baseline_digest(proposal):
    return digest(validate_automatic_checks(proposal))


def resolve_automatic_checks(proposal, source, *, candidate_feedback=False):
    from viberr_executor.artifacts import unpack

    proposal = validate_automatic_checks(proposal)
    files = unpack(source.archive)
    entries = source_inputs(proposal, files)
    dependencies = dependency_inputs(proposal, entries)
    repairable = verification_inputs(proposal) if candidate_feedback else set()
    missing = []
    hashes = {}
    changed = set()
    for entry in entries:
        path = entry["path"]
        if path not in files:
            if path in repairable:
                missing.append(path)
                continue
            raise AutomaticChecksError(
                f"Required build input is missing: {path}", "waiting"
            )
        sha = sha256(files[path][1]).hexdigest()
        hashes[path] = sha
        if path in dependencies and entry["sha256"] != sha:
            changed.add(path)
    packages = resolve_packages(proposal, files, hashes, dependencies, changed)
    if missing:
        raise MissingAutomaticVerificationInputs(missing)
    # Discovered candidate inputs are bound by the source digest. Plan lock
    # entries also have to match the paths recorded in accepted intake.
    locks = [
        {"path": entry["path"], "sha256": hashes[entry["path"]]}
        for entry in proposal["inputs"]
    ]
    return resolved_plan(proposal, locks, packages)


def candidate_plan(host, source, *, candidate_feedback=False):
    proposal = host.automatic_checks
    return (
        resolve_automatic_checks(
            proposal, source, candidate_feedback=candidate_feedback
        ),
        baseline_digest(proposal),
    )


def cache_binding(context, source, *, project_id):
    from viberr_executor.artifacts import unpack

    repo = context["repository"]
    return {
        "project": project_id,
        "repository": repo["repository_id"],
        "branch": repo["base_branch"],
        "policy_digest": context["policy_digest"],
        "profile_digest": context["validation_profile"]["profile_digest"],
        "runtime_binding_digest": context["runtime_binding_digest"],
        "paths_digest": digest(sorted(unpack(source.archive))),
    }


def load_baseline(directory, binding, source):
    path = directory / "automatic" / str(binding["project"])
    try:
        with path.open("rb") as stream:
            saved = json.loads(stream.read(MAX_FROZEN_PROPOSAL + MAX_PROPOSAL + 1))
        if saved["binding"] != binding:
            return None
        proposal = saved["proposal"]
        if freeze_automatic_checks(proposal, source) == proposal:
            return proposal
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    return None


def save_baseline(directory, binding, proposal):
    path = private_directory(directory / "automatic") / str(binding["project"])
    atomic_bytes(path, canonical({"binding": binding, "proposal": proposal}))
