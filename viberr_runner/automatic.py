"""Freeze repository checks at intake and bind them to exact candidate bytes."""

from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
import json
import re

from .native_contract import NativeContractError, canonical, digest
from .native_workspace import atomic_bytes
from .workspaces import private_directory


MAX_PROPOSAL = 16 * 1024
MAX_MANIFEST = 256 * 1024
MAX_INPUTS = 128
TERMINAL_OUTCOMES = {"needs_input", "waiting"}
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
}
BUILD_FILENAMES = {
    "build.gradle",
    "build.gradle.kts",
    "gradle.properties",
    "settings.gradle",
    "settings.gradle.kts",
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
    def __init__(self, message, outcome="needs_input"):
        self.outcome = outcome
        super().__init__(message)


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


def validate_automatic_checks(proposal):
    from viberr_executor.build_plan import BuildPlanError, relative_path

    required = {"schema_version", "inputs", "packages", "checks"}
    if (
        not isinstance(proposal, dict)
        or not required <= proposal.keys() <= required | {"package_manifest", "tools"}
        or type(proposal["schema_version"]) is not int
        or proposal["schema_version"] != 1
    ):
        raise AutomaticChecksError(
            "Intake must supply the versioned Automatic checks proposal."
        )
    inputs = proposal["inputs"]
    packages = proposal["packages"]
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS:
        raise AutomaticChecksError("Identify the build and verification input paths.")
    if not isinstance(packages, list) or len(packages) > 24:
        raise AutomaticChecksError(
            "Supply up to 24 tool pins and use a committed package manifest for larger closures."
        )
    if any(isinstance(pin, dict) and "sha512" in pin for pin in packages):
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
            if dependency_path(manifest) or filename(manifest) in BUILD_FILENAMES:
                raise AutomaticChecksError(
                    "Give the package manifest a separate path from dependency and build inputs."
                )
        if len(canonical(proposal)) > MAX_PROPOSAL:
            raise AutomaticChecksError(
                "The Automatic checks proposal exceeds its byte limit."
            )
    except (BuildPlanError, NativeContractError) as exc:
        raise AutomaticChecksError(str(exc)) from None
    tools = proposal.get("tools", [])
    if (
        not isinstance(tools, list)
        or len(tools) > 24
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
    check_plan(build_plan(proposal, locks, packages))
    return proposal


def filename(path):
    return path.rsplit("/", 1)[-1]


def dependency_path(path):
    *directories, name = path.lower().split("/")
    return (
        name in DEPENDENCY_FILENAMES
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


def source_inputs(proposal, files):
    from viberr_executor.build_plan import BuildPlanError, relative_path

    entries = proposal["inputs"]
    known = {entry["path"] for entry in entries}
    try:
        extra = [
            {"path": relative_path(path), "sha256": "", "dependency": True}
            for path in sorted(files.keys() - known)
            if dependency_path(path) or filename(path).lower() in BUILD_FILENAMES
        ]
    except BuildPlanError as exc:
        raise AutomaticChecksError(str(exc), "waiting") from None
    if len(entries) + len(extra) > MAX_INPUTS:
        raise AutomaticChecksError(
            "Automatic build inputs exceed their limit.", "waiting"
        )
    return entries + extra


def dependency_inputs(entries, manifest):
    return {
        entry["path"]
        for entry in entries
        if entry["path"] != manifest
        and (entry.get("dependency", True) or dependency_path(entry["path"]))
    }


def verification_inputs(proposal):
    return {
        entry["path"]
        for entry in proposal["inputs"]
        if entry.get("dependency") is False
        and entry["path"] != proposal.get("package_manifest")
        and not dependency_path(entry["path"])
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
    packages = list(proposal["packages"])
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
            packages.extend(artifact_lock(path, files))
            verified.add(path)
    unresolved = sorted(changed - verified)
    if unresolved:
        raise AutomaticChecksError(
            f"Resolve changed or new dependencies from exact lock inputs: {', '.join(unresolved[:3])}",
            "waiting",
        )
    return packages


def resolved_plan(proposal, locks, packages):
    plan = build_plan(proposal, locks, packages)
    parsed = check_plan(plan, resolved=True)
    junit_arguments = [
        argument
        for check in parsed.checks
        if any(evidence.kind == "junit" for evidence in check.evidence)
        for argument in check.argv
        if "${TOOLS}/" in argument
    ]
    for package in parsed.packages[len(proposal["packages"]) :]:
        root = package.target.split("/", 1)[0]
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
    dependencies = dependency_inputs(entries, proposal.get("package_manifest"))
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
    dependencies = dependency_inputs(entries, proposal.get("package_manifest"))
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
            saved = json.loads(stream.read(MAX_PROPOSAL * 2 + 1))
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
