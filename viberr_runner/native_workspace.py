"""Verified file import and recoverable commits in the trusted checkout."""

import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile
from uuid import UUID

from .workspaces import Workspace, WorkspaceError, git, private_directory


BUILD_STORAGE_INSTRUCTIONS = (
    "Make intended source edits in /work. Ensure new files are visible under both the base and "
    "candidate Git ignore rules. The worker rejects a candidate with an ignored new file. "
    "Keep generated files, caches, and credentials outside /work and use $VIBERR_BUILD_DIR for "
    "generated output. Repository build scripts run in the credential-free validation phase. "
    "Report any build or test you could not run."
)


class NoChange(WorkspaceError):
    pass


def atomic_bytes(path: Path, content: bytes):
    temporary = path.with_suffix(path.suffix + ".pending")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def artifact_file(workspace: Workspace, operation_id: str, name: str) -> Path:
    operation = str(UUID(operation_id))
    directory = private_directory(workspace.directory / "native" / operation)
    if name not in {
        "input.tar",
        "output.tar",
        "result.json",
        "events.json",
        "logs.bin",
        "review-manifest.json",
        "prompt.txt",
        "reference-1.txt",
        "reference-2.txt",
        "reference-3.txt",
    }:
        raise WorkspaceError("Unknown native artifact name.")
    return directory / name


def save_artifact(workspace, operation_id, name, content):
    path = artifact_file(workspace, operation_id, name)
    if path.exists() and path.read_bytes() != content:
        raise WorkspaceError("An immutable native artifact changed.")
    if not path.exists():
        atomic_bytes(path, content)
    return hashlib.sha256(content).hexdigest()


def read_review_manifest(workspace, operation_id, limit):
    path = artifact_file(workspace, operation_id, "review-manifest.json")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        details = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(details.st_mode)
            or details.st_nlink != 1
            or details.st_uid != os.getuid()
            or details.st_mode & 0o077
            or not 0 < details.st_size <= limit
        ):
            raise WorkspaceError(
                "Factory review manifest must be a bounded private regular file."
            )
        content = stream.read(limit + 1)
        if len(content) != details.st_size:
            raise WorkspaceError("Factory review manifest changed during read.")
        return content


def save_review_manifest(workspace, operation_id, content, limit):
    """Persist the immutable plan while the caller holds the workspace lock."""
    if not 0 < len(content) <= limit:
        raise WorkspaceError("Factory review manifest exceeds its storage limit.")
    path = artifact_file(workspace, operation_id, "review-manifest.json")
    try:
        original = read_review_manifest(workspace, operation_id, limit)
    except FileNotFoundError:
        descriptor, temporary = tempfile.mkstemp(
            prefix=".review-manifest-", dir=path.parent
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                read_review_manifest(workspace, operation_id, limit)
            except FileNotFoundError:
                os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        original = read_review_manifest(workspace, operation_id, limit)
    if original != content:
        raise WorkspaceError("An immutable factory review manifest changed.")
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def require_visible_additions(checkout: Path, paths: set[str]) -> None:
    if paths and git(
        ["check-ignore", "--no-index", "-z", "--stdin"],
        checkout,
        input=b"".join(path.encode() + b"\0" for path in sorted(paths)),
        success_codes=(0, 1),
    ):
        raise WorkspaceError(
            "New source matches repository ignore rules. Keep generated files and secrets "
            "in disposable storage. Intended additions must be visible under both the base "
            "and candidate ignore rules."
        )


def import_files(workspace, source, result, inventory, operation_id, journal, state):
    from viberr_executor.artifacts import extract, result_manifest, snapshot, unpack
    from viberr_executor.contracts import canonical

    if canonical(result_manifest(source, result)) != canonical(inventory):
        raise WorkspaceError("Native export differs from its verified file inventory.")
    save_artifact(workspace, operation_id, "input.tar", source)
    save_artifact(workspace, operation_id, "output.tar", result)
    intent = {
        "operation_id": str(UUID(operation_id)),
        "source_digest": hashlib.sha256(source).hexdigest(),
        "result_digest": hashlib.sha256(result).hexdigest(),
    }
    previous = state["native"].get("import")
    if previous and previous != intent:
        raise WorkspaceError("Another native import still requires reconciliation.")
    root = private_directory(workspace.directory / "imports" / intent["operation_id"])
    target = root / "checkout"
    marker = root / "ready.json"
    if not marker.exists():
        if snapshot(workspace.checkout) != source:
            raise WorkspaceError("Trusted checkout changed before native import.")
        additions = set(unpack(result)) - set(unpack(source))
        require_visible_additions(workspace.checkout, additions)
        if target.exists():
            shutil.rmtree(target)
        extract(result, target)
        shutil.copytree(workspace.checkout / ".git", target / ".git")
        if snapshot(target) != result:
            raise WorkspaceError("Prepared native import did not match its artifact.")
        try:
            require_visible_additions(target, additions)
        except WorkspaceError:
            shutil.rmtree(target)
            raise
        state["native"]["import"] = intent
        journal.save(state)
        atomic_bytes(marker, canonical(intent))
    elif previous is None:
        state["native"]["import"] = intent
        journal.save(state)
    recover_import(workspace.directory, journal, state)


def recover_import(directory: Path, journal, state):
    from viberr_executor.artifacts import snapshot
    from viberr_executor.contracts import canonical

    intent = state.get("native", {}).get("import")
    if not intent:
        return
    operation = str(UUID(intent["operation_id"]))
    root = private_directory(directory / "imports" / operation)
    target, old, checkout = root / "checkout", root / "previous", directory / "checkout"
    marker = root / "ready.json"
    if not marker.exists():
        return
    if marker.read_bytes() != canonical(intent):
        raise WorkspaceError("Native import recovery binding changed.")
    expected = intent["result_digest"]
    if checkout.exists() and hashlib.sha256(snapshot(checkout)).hexdigest() == expected:
        state["native"].pop("import", None)
        journal.save(state)
        return
    if not target.is_dir() or hashlib.sha256(snapshot(target)).hexdigest() != expected:
        raise WorkspaceError("Prepared native import is unavailable or changed.")
    if checkout.exists():
        if (
            old.exists()
            or hashlib.sha256(snapshot(checkout)).hexdigest() != intent["source_digest"]
        ):
            raise WorkspaceError(
                "Unexpected trusted checkout during native import recovery."
            )
        os.rename(checkout, old)
    elif not old.is_dir():
        raise WorkspaceError("Original native checkout is unavailable.")
    os.rename(target, checkout)
    descriptor = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    state["native"].pop("import", None)
    journal.save(state)


def candidate_commit_message(workspace, operation_id, *, brand="Viberr"):
    return f"Apply validated changes\n\n{brand}-Run: {workspace.workspace_id}\n{brand}-Operation: {operation_id}"


def verify_candidate_history(workspace, base, commit):
    entries = (
        git(
            [
                "--no-replace-objects",
                "log",
                "--max-count=4",
                "--format=%an%n%ae%n%cn%n%ce%n%B%x00",
                f"{base}..{commit}",
            ],
            workspace.checkout,
        )
        .strip("\0\n")
        .split("\0")
    )
    if not 1 <= len(entries) <= 3:
        raise WorkspaceError(
            "Publication requires the bounded candidate commit history."
        )
    for entry in entries:
        entry = entry.strip()
        brand = "Vibearr" if entry.startswith("vibearr\n") else "Viberr"
        author = brand.lower()
        authorship = f"{author}\nrunner@localhost\n{author}\nrunner@localhost\n"
        message = entry.removeprefix(authorship)
        _, _, operation = message.rpartition(f"\n{brand}-Operation: ")
        try:
            valid_id = str(UUID(operation)) == operation
        except ValueError:
            valid_id = False
        if (
            not entry.startswith(authorship)
            or not valid_id
            or message != candidate_commit_message(workspace, operation, brand=brand)
        ):
            raise WorkspaceError(
                "Candidate commit metadata is not safe for publication. Retry with a fresh task."
            )


def commit_candidate(
    workspace, *, base_tree, operation_id, journal, state, source, expected_parent=None
):
    native = state["native"]
    record = native.get("commit")
    if record and record["operation_id"] != operation_id:
        raise WorkspaceError("Previous candidate commit requires reconciliation.")
    head = git(["rev-parse", "HEAD"], workspace.checkout)
    parent = record["parent"] if record is not None else head
    if expected_parent is not None and parent != expected_parent:
        raise WorkspaceError(
            "The repair candidate does not start from the validated pull request head."
        )
    if record is None:
        record = {"operation_id": operation_id, "parent": head, "phase": "staging"}
        native["commit"] = record
        journal.save(state)
    message = candidate_commit_message(workspace, operation_id)
    if head != record["parent"]:
        valid = record.get("tree") == git(
            ["rev-parse", "HEAD^{tree}"], workspace.checkout
        )
        valid = (
            valid
            and git(["rev-parse", "HEAD^"], workspace.checkout) == record["parent"]
        )
        valid = (
            valid and git(["log", "-1", "--format=%B"], workspace.checkout) == message
        )
        if not valid:
            raise WorkspaceError("Candidate commit identity requires reconciliation.")
    else:
        if any(
            value.get("status") != "stopped"
            for value in state.get("processes", {}).values()
        ):
            raise WorkspaceError("A trusted Git process still owns the checkout.")
        for name in ("index.lock", f"refs/heads/{workspace.branch_name}.lock"):
            lock = workspace.checkout / ".git" / name
            if lock.is_symlink():
                raise WorkspaceError("Linked Git lock file is forbidden.")
            lock.unlink(missing_ok=True)
        stage_source(workspace.checkout, source)
        tree = git(["write-tree"], workspace.checkout)
        if tree == base_tree:
            raise NoChange("The native task produced no changed committed tree.")
        record.update(tree=tree, phase="commit_pending")
        journal.save(state)
        if tree != git(["rev-parse", "HEAD^{tree}"], workspace.checkout):
            git(
                [
                    "-c",
                    "user.name=viberr",
                    "-c",
                    "user.email=runner@localhost",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "--no-verify",
                    "--message",
                    message,
                ],
                workspace.checkout,
            )
        head = git(["rev-parse", "HEAD"], workspace.checkout)
    git(["clean", "-ffdx", "--", "."], workspace.checkout)
    record.update(commit_sha=head, phase="committed")
    journal.save(state)
    return head


def stage_source(checkout: Path, source: bytes) -> None:
    from viberr_executor.artifacts import snapshot, unpack

    if snapshot(checkout) != source:
        raise WorkspaceError("Trusted checkout differs from the verified candidate.")
    files = unpack(source)
    entries = git(["ls-tree", "-rz", "HEAD"], checkout).split("\0")
    tracked = {entry.split("\t", 1)[1] for entry in entries if entry}
    require_visible_additions(checkout, set(files) - tracked)
    paths = list(files)
    index = bytearray()
    # Git's normal file staging lets repository ignore rules and attribute filters alter the export.
    for offset in range(0, len(paths), 128):
        batch = paths[offset : offset + 128]
        hashes = git(["hash-object", "-w", "--no-filters", "--", *batch], checkout)
        for name, blob in zip(batch, hashes.splitlines(), strict=True):
            mode, _ = files[name]
            index.extend(f"{0o100000 | mode:o} {blob}\t{name}\0".encode())
    git(["read-tree", "--empty"], checkout)
    git(["update-index", "-z", "--index-info"], checkout, input=bytes(index))
