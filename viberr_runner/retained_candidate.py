"""Retain and restore an exact, bounded private Git candidate."""

from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from dataclasses import dataclass, replace
from hashlib import sha256
import os
import re
import selectors
import signal
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
import time
from uuid import UUID

from . import processes
from .backends import BackendInterrupted
from .native_validation import CandidateSource
from .native_workspace import verify_candidate_history
from .workspaces import Workspace, WorkspaceError, clean_environment, git


# The runner HTTP client allows 1 MiB of JSON, including Base64 and metadata.
MAX_BUNDLE_BYTES = 700 * 1024
MAX_ENCODED_BUNDLE_BYTES = 4 * ((MAX_BUNDLE_BYTES + 2) // 3)
LOCAL_GIT = ["--no-replace-objects", "-c", "protocol.https.allow=never"]


class RetainedCandidateError(WorkspaceError):
    pass


@dataclass(frozen=True)
class RetainedCandidate:
    workspace_id: str
    base_sha: str
    base_tree_sha: str
    head_sha: str
    tree_sha: str
    source_digest: str

    def __post_init__(self):
        try:
            valid_id = str(UUID(self.workspace_id)) == self.workspace_id
        except (AttributeError, TypeError, ValueError):
            valid_id = False
        hashes = (self.base_sha, self.base_tree_sha, self.head_sha, self.tree_sha)
        if (
            not valid_id
            or not isinstance(self.base_sha, str)
            or len(self.base_sha) not in (40, 64)
            or not all(_hex(value, len(self.base_sha)) for value in hashes)
            or not _hex(self.source_digest, 64)
            or self.base_sha == self.head_sha
            or self.base_tree_sha == self.tree_sha
        ):
            raise RetainedCandidateError("Invalid retained candidate binding.")


def _hex(value, length):
    return (
        isinstance(value, str)
        and len(value) == length
        and re.fullmatch("[0-9a-f]+", value) is not None
    )


def replay_candidate(value, run_id):
    try:
        if (
            set(value)
            != {
                "schema_version",
                "original_run_id",
                "request_id",
                "binding",
                "bundle_digest",
            }
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
            or not _hex(value["bundle_digest"], 64)
            or str(UUID(value["request_id"])) != value["request_id"]
        ):
            raise ValueError
        candidate = RetainedCandidate(**value["binding"])
        if (
            candidate.workspace_id != value["original_run_id"]
            or candidate.workspace_id == run_id
        ):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RetainedCandidateError("Invalid retained replay binding.") from None
    return candidate


def encode_bundle(bundle):
    _check_size(bundle)
    return b64encode(bundle).decode("ascii")


def decode_bundle(value, digest):
    if not isinstance(value, str) or not 0 < len(value) <= MAX_ENCODED_BUNDLE_BYTES:
        raise RetainedCandidateError(
            "Retained candidate exceeds its encoded byte limit."
        )
    try:
        bundle = b64decode(value, validate=True)
    except (Base64Error, ValueError):
        raise RetainedCandidateError("Invalid retained candidate encoding.") from None
    if (
        encode_bundle(bundle) != value
        or not _hex(digest, 64)
        or sha256(bundle).hexdigest() != digest
    ):
        raise RetainedCandidateError("Retained candidate digest or encoding differs.")
    return bundle


def _check_size(bundle):
    if not isinstance(bundle, bytes) or not 0 < len(bundle) <= MAX_BUNDLE_BYTES:
        raise RetainedCandidateError("Retained candidate exceeds its byte limit.")


def _bundle_header(candidate):
    algorithm = b"sha1" if len(candidate.head_sha) == 40 else b"sha256"
    return (
        b"# v3 git bundle\n@object-format=" + algorithm + b"\n"
        b"-"
        + candidate.base_sha.encode("ascii")
        + b" Retained base\n"
        + candidate.head_sha.encode("ascii")
        + b" HEAD\n\n"
    )


def validate_bundle(bundle, candidate, *, secrets=()):
    from .retained_pack import RetainedPackError, verify_pack

    _check_size(bundle)
    header = _bundle_header(candidate)
    if not bundle.startswith(header + b"PACK"):
        raise RetainedCandidateError(
            "Retained Git bundle differs from its bound base and head."
        )
    try:
        verify_pack(
            bundle[len(header) :],
            base_sha=candidate.base_sha,
            base_tree_sha=candidate.base_tree_sha,
            head_sha=candidate.head_sha,
            tree_sha=candidate.tree_sha,
            secrets=secrets,
        )
    except RetainedPackError as exc:
        raise RetainedCandidateError(str(exc)) from None


def _git(workspace, *args):
    try:
        return git([*LOCAL_GIT, *args], workspace.checkout)
    except (OSError, UnicodeError, subprocess.TimeoutExpired, WorkspaceError):
        raise RetainedCandidateError(
            "Unable to verify retained candidate Git data."
        ) from None


def _read_git(workspace, args, deadline, *, limit, stdin=None):
    execution = processes.current_execution.get()
    command = [
        "/usr/bin/git",
        *LOCAL_GIT,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "protocol.allow=never",
        *args,
    ]
    options = {
        "cwd": workspace.checkout,
        "env": {**clean_environment(), "GIT_NO_LAZY_FETCH": "1"},
        "start_new_session": True,
        "stdin": stdin if stdin is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
    }
    try:
        allowance = deadline - time.monotonic()
        if allowance <= 0:
            raise RetainedCandidateError("Retained candidate capture timed out.")
        process, timeout = processes.launch_process(
            command, execution, allowance, options, None, None
        )
    except OSError:
        raise RetainedCandidateError(
            "Unable to start retained candidate capture."
        ) from None
    deadline = time.monotonic() + timeout
    output = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            assert process.stdout is not None
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                if execution and not execution[1]():
                    raise BackendInterrupted(
                        "Retained candidate capture was interrupted."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RetainedCandidateError(
                        "Retained candidate capture timed out."
                    )
                for key, _ in selector.select(min(0.1, remaining)):
                    chunk = os.read(key.fd, min(65536, limit + 1 - len(output)))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    if len(output) > limit:
                        raise RetainedCandidateError(
                            "Retained candidate exceeds its byte limit."
                        )
        if process.wait(timeout=max(0.1, deadline - time.monotonic())):
            raise RetainedCandidateError(
                "Unable to capture retained candidate Git data."
            )
    except BaseException as exc:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            process.wait()
        if isinstance(exc, (OSError, subprocess.TimeoutExpired)):
            raise RetainedCandidateError(
                "Unable to capture retained candidate Git data."
            ) from None
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()
        processes.reaped(process)
    return bytes(output)


def _tree_objects(workspace, tree, deadline, object_length):
    from .retained_pack import MAX_TREE_ENTRIES

    entries = _read_git(
        workspace,
        [
            "ls-tree",
            "-r",
            "-t",
            "--full-tree",
            "--format=%(objecttype) %(objectname)",
            tree,
        ],
        deadline,
        limit=MAX_TREE_ENTRIES * (object_length + len("tree \n")),
    ).splitlines()
    trees = {tree.encode("ascii")}
    blobs = set()
    for entry in entries:
        kind, _, identity = entry.partition(b" ")
        if kind == b"tree":
            trees.add(identity)
        elif kind == b"blob":
            blobs.add(identity)
        else:
            raise RetainedCandidateError(
                "Retained candidate contains an unsupported Git object."
            )
    return trees, blobs


def _read_bundle(workspace, candidate, commits, deadline):
    from .retained_pack import MAX_PACK_OBJECTS

    object_length = len(candidate.head_sha)
    # Witness the exact base tree so blobs referenced only by older history are included.
    objects, base_blobs = _tree_objects(
        workspace, candidate.base_tree_sha, deadline, object_length
    )
    for commit in commits:
        tree = _git(workspace, "rev-parse", "--verify", commit + "^{tree}")
        trees, blobs = _tree_objects(workspace, tree, deadline, object_length)
        objects.update(trees, blobs - base_blobs, [commit.encode("ascii")])
    if len(objects) > MAX_PACK_OBJECTS:
        raise RetainedCandidateError("Retained candidate exceeds its Git object limit.")
    header = _bundle_header(candidate)
    # Sorting explicit object IDs gives retries the same pack irrespective of checkout refs.
    with TemporaryFile(dir=workspace.directory) as source:
        source.write(b"\n".join(sorted(objects)) + b"\n")
        source.seek(0)
        pack = _read_git(
            workspace,
            [
                "pack-objects",
                "--stdout",
                "--window=0",
                "--threads=1",
                "--compression=6",
                "--no-reuse-delta",
                "--no-reuse-object",
            ],
            deadline,
            limit=MAX_BUNDLE_BYTES - len(header),
            stdin=source,
        )
    return header + pack


def _check_base(workspace, candidate):
    if (
        workspace.base_revision != candidate.base_sha
        or _git(workspace, "rev-parse", "--verify", candidate.base_sha + "^{tree}")
        != candidate.base_tree_sha
    ):
        raise RetainedCandidateError("Retained candidate base changed.")


def _check_history(workspace, candidate):
    history = _git(
        workspace,
        "rev-list",
        "--parents",
        "--reverse",
        "--max-count=4",
        f"{candidate.base_sha}..{candidate.head_sha}",
    ).splitlines()
    if not 1 <= len(history) <= 3:
        raise RetainedCandidateError(
            "Retained candidate history exceeds its commit limit."
        )
    parent = candidate.base_sha
    commits = []
    for entry in history:
        commit = entry.split()
        if len(commit) != 2 or commit[1] != parent:
            raise RetainedCandidateError(
                "Retained candidate history is not linear from the base."
            )
        parent = commit[0]
        commits.append(parent)
    if parent != candidate.head_sha:
        raise RetainedCandidateError(
            "Retained candidate history differs from its bound head."
        )
    try:
        verify_candidate_history(
            replace(workspace, workspace_id=candidate.workspace_id),
            candidate.base_sha,
            candidate.head_sha,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError, WorkspaceError):
        raise RetainedCandidateError(
            "Retained candidate commit provenance differs."
        ) from None
    return commits


def _read_source(workspace, commit, *, deadline=None):
    from viberr_executor.contracts import Rejected

    try:
        return CandidateSource.from_git(workspace.checkout, commit, deadline=deadline)
    except (OSError, Rejected, UnicodeError):
        raise RetainedCandidateError(
            "Unable to inspect exact retained candidate source."
        ) from None


def _check_source(source, candidate):
    if (
        source.commit_sha != candidate.head_sha
        or source.tree_sha != candidate.tree_sha
        or source.digest != candidate.source_digest
    ):
        raise RetainedCandidateError(
            "Retained candidate tree or source digest differs."
        )


def capture_candidate(
    workspace: Workspace, candidate: RetainedCandidate, *, secrets=(), deadline=None
) -> bytes:
    """Capture the tested commit chain without changing the original checkout."""
    deadline = (
        min(time.monotonic() + 30, deadline)
        if deadline is not None
        else time.monotonic() + 30
    )
    if (
        workspace.workspace_id != candidate.workspace_id
        or _git(workspace, "rev-parse", "--verify", "HEAD") != candidate.head_sha
    ):
        raise RetainedCandidateError(
            "Retained candidate differs from the original workspace."
        )
    _check_base(workspace, candidate)
    commits = _check_history(workspace, candidate)
    source = _read_source(workspace, candidate.head_sha, deadline=deadline)
    _check_source(source, candidate)
    bundle = _read_bundle(workspace, candidate, commits, deadline)
    validate_bundle(bundle, candidate, secrets=secrets)
    return bundle


def require_restored_candidate(workspace, candidate, *, source=None):
    from viberr_executor.artifacts import snapshot
    from viberr_executor.contracts import Rejected

    _check_base(workspace, candidate)
    _check_history(workspace, candidate)
    if (
        workspace.workspace_id == candidate.workspace_id
        or _git(workspace, "rev-parse", "--verify", "HEAD") != candidate.head_sha
        or _git(workspace, "rev-parse", "--symbolic-full-name", "HEAD") != "HEAD"
        or _git(workspace, "write-tree") != candidate.tree_sha
    ):
        raise RetainedCandidateError(
            "Restored checkout differs from the tested candidate."
        )
    if source is None:
        source = _read_source(workspace, candidate.head_sha)
    _check_source(source, candidate)
    try:
        clean = snapshot(workspace.checkout) == source.archive
    except (OSError, Rejected, UnicodeError):
        clean = False
    if not clean:
        raise RetainedCandidateError(
            "Restored checkout contains changes outside the tested candidate."
        )
    return source


def restore_candidate(
    workspace: Workspace, candidate: RetainedCandidate, bundle: bytes, digest: str
) -> CandidateSource:
    """Verify objects and detach the new clean checkout at the original tested commit."""
    validate_bundle(bundle, candidate)
    if not _hex(digest, 64) or sha256(bundle).hexdigest() != digest:
        raise RetainedCandidateError("Retained candidate digest differs.")
    _check_base(workspace, candidate)
    if (
        workspace.workspace_id == candidate.workspace_id
        or _git(workspace, "rev-parse", "--verify", "HEAD")
        not in {candidate.base_sha, candidate.head_sha}
        or _git(
            workspace,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignored=matching",
        )
    ):
        raise RetainedCandidateError(
            "Restore requires a new clean checkout on the frozen base."
        )
    with TemporaryDirectory(prefix="retained-", dir=workspace.directory) as directory:
        location = os.path.join(directory, "candidate.bundle")
        with open(location, "wb") as artifact:
            artifact.write(bundle)
        _git(workspace, "bundle", "unbundle", location)
    _check_history(workspace, candidate)
    source = _read_source(workspace, candidate.head_sha)
    _check_source(source, candidate)
    _git(workspace, "checkout", "--detach", candidate.head_sha)
    return require_restored_candidate(workspace, candidate, source=source)
