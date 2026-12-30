"""Verify legacy Automatic npm pins supplied in scoped package manifests."""

import re

from viberr_executor.npm_locks import NPM_LOCKS, parse_integrity, tarball_url

from .automatic import AutomaticChecksError, NPM_NAME, filename, resolution_file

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
    url = tarball_url(name, version)
    integrity = data.get("integrity")
    if data.get("resolved") != url:
        raise AutomaticChecksError(
            f"Use the canonical npm registry artifact for {name}: {path}", "waiting"
        )
    try:
        algorithm, checksum = parse_integrity(integrity, sha256_allowed=True)
    except ValueError:
        raise AutomaticChecksError(
            f"Provide canonical SHA-256 or SHA-512 npm lock integrity for {name}: {path}",
            "waiting",
        ) from None
    return url, (name, version, algorithm, checksum)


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


def project_npm_inputs(proposal, paths):
    """Choose npm roots for a proposal whose Node packages the worker resolved."""
    if (
        proposal.get("package_manifest")
        or proposal.get("tool_resolution", {}).get("schema_version") != 2
    ):
        return []
    node_targets = {
        pin["target"]
        for pin in proposal["packages"]
        if pin["name"] == "node" and pin["url"].startswith("https://nodejs.org/dist/")
    }
    if not node_targets:
        return []
    projects = []
    for lock in sorted(paths):
        if filename(lock) not in NPM_LOCKS:
            continue
        prefix = lock.removesuffix(filename(lock))
        manifest = prefix + "package.json"
        if manifest not in paths:
            continue
        root = prefix.rstrip("/") or "."
        node = (
            f"roots/{prefix}node"
            if prefix and f"roots/{prefix}node" in node_targets
            else "node"
        )
        if node in node_targets:
            projects.append(
                {"root": root, "manifest": manifest, "lock": lock, "node": node}
            )
    return projects
