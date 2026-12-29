"""Plan bounded review batches from complete, pinned candidate changes."""

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import tempfile
import time
from typing import Iterable

from .backends import BackendInterrupted
from .budgets import BudgetExceeded
from .finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY, git_sha
from .native_contract import canonical, digest
from .processes import current_execution
from .workspaces import clean_environment

REVIEW_COVERAGE_VERSION = 1
MAX_REVIEW_BATCHES = 16
MAX_REVIEW_BATCH_BYTES = 128 * 1024
MAX_REVIEW_MANIFEST_BYTES = 768 * 1024
MAX_REVIEW_DIFF_BYTES = MAX_REVIEW_BATCHES * MAX_REVIEW_BATCH_BYTES
MAX_REVIEW_SOURCE_BYTES = 32 * 1024 * 1024
MAX_REVIEW_SOURCE_FILES = 10000
MAX_REVIEW_TEXT_BYTES = 16 * 1024 * 1024
MAX_REVIEW_TEXT_LINES = 200000
MAX_INEXACT_RENAME_FILES = 64
MAX_INEXACT_RENAME_BYTES = 8 * 1024 * 1024
MAX_PATH_BYTES = 512
REGULAR_MODES = {"100644", "100755"}
HUNK_HEADER = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?\n")
NO_NEWLINE = b"\\ No newline at end of file\n"
EMPTY_BLOBS = {
    hashlib.new(algorithm, b"blob 0\x00").hexdigest()
    for algorithm in ("sha1", "sha256")
}
OPAQUE_SUFFIXES = {
    ".7z",
    ".apk",
    ".bin",
    ".class",
    ".dll",
    ".dylib",
    ".eot",
    ".exe",
    ".gif",
    ".gz",
    ".ico",
    ".jar",
    ".jpeg",
    ".jpg",
    ".keystore",
    ".otf",
    ".pdf",
    ".png",
    ".so",
    ".tar",
    ".ttf",
    ".webp",
    ".woff",
    ".woff2",
    ".xz",
    ".zip",
}


class ReviewBatchError(ValueError):
    """Review cannot establish complete coverage of the pinned source."""


@dataclass(frozen=True)
class Change:
    old_path: str | None
    new_path: str | None
    old_mode: str | None
    new_mode: str | None
    old_oid: str | None
    new_oid: str | None
    status: str

    @property
    def order(self):
        return self.new_path or self.old_path, self.old_path or "", self.new_path or ""


@dataclass(frozen=True)
class Hunk:
    old_index: int
    new_index: int
    lines: tuple[bytes, ...]


@dataclass(frozen=True)
class ReviewFile:
    """A changed file and its complete, independently verified hunks or binary evidence."""

    change: Change
    hunks: tuple[Hunk, ...]
    binary: dict | None = None


@dataclass(frozen=True)
class ReviewBatch:
    descriptor: dict
    diff: dict
    paths: tuple[str, ...]


@dataclass(frozen=True)
class ReviewPlan:
    manifest: dict
    batches: tuple[ReviewBatch, ...]

    @property
    def manifest_digest(self):
        return digest(self.manifest)

    @property
    def paths(self):
        return review_manifest_paths(self.manifest)

    @property
    def single_diff(self):
        return self.batches[0].diff if len(self.batches) == 1 else None


def _path(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8", errors="surrogatepass")) > MAX_PATH_BYTES
        or re.search(r"[\x00\\\ud800-\udfff]", value)
        or UNSAFE_DISPLAY.search(value)
        or "\u061c" in value
        or any(
            not part.strip() or part.casefold() in {".", "..", ".git"}
            for part in value.split("/")
        )
        or CREDENTIAL.search(value)
        or SOURCE_CREDENTIAL.search(value)
    ):
        raise ReviewBatchError("Changed source contains an unsafe or unsupported path.")
    return value


def _sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _git_ids(*values):
    return (
        all(git_sha(value) for value in values)
        and len({len(value) for value in values}) == 1
    )


def _change_from_record(record, oid_length):
    change = Change(**{key: record[key] for key in Change.__dataclass_fields__})
    old_absent = (change.old_path, change.old_mode, change.old_oid) == (
        None,
        None,
        None,
    )
    new_absent = (change.new_path, change.new_mode, change.new_oid) == (
        None,
        None,
        None,
    )
    for path, mode, oid, absent in (
        (change.old_path, change.old_mode, change.old_oid, old_absent),
        (change.new_path, change.new_mode, change.new_oid, new_absent),
    ):
        if not absent:
            _path(path)
            if not isinstance(mode, str) or mode not in REGULAR_MODES:
                raise ReviewBatchError(
                    "Changed source includes an unsupported Git file mode."
                )
            if not git_sha(oid) or len(oid) != oid_length or oid == "0" * oid_length:
                raise ReviewBatchError(
                    "Changed source has an invalid Git object identity."
                )
    status = change.status
    if not (
        (status == "A" and old_absent and not new_absent)
        or (status == "D" and new_absent and not old_absent)
        or (
            status == "R"
            and not old_absent
            and not new_absent
            and change.old_path != change.new_path
        )
        or (
            status == "M"
            and not old_absent
            and not new_absent
            and change.old_path == change.new_path
            and (change.old_mode, change.old_oid) != (change.new_mode, change.new_oid)
        )
    ):
        raise ReviewBatchError("Changed source has an invalid Git path transition.")
    return change


def _git(checkout, *arguments, limit, deadline, success=(0,)):
    execution = current_execution.get()

    def remaining():
        if execution and not execution[1]():
            raise BackendInterrupted(
                "Review source collection interrupted by execution controls."
            )
        now = time.monotonic()
        if execution and now >= execution[0]:
            raise BudgetExceeded(
                "Review source collection exhausted its active budget."
            )
        if now >= deadline:
            raise ReviewBatchError(
                "Complete review source collection exceeded its deadline."
            )
        expires = min(deadline, execution[0]) if execution else deadline
        return expires - now

    remaining()
    try:
        with (
            subprocess.Popen(
                [
                    "/usr/bin/git",
                    "--no-replace-objects",
                    "-c",
                    "protocol.allow=never",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "diff.orderFile=/dev/null",
                    "-C",
                    str(checkout),
                    *arguments,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                env={
                    **clean_environment(),
                    "GIT_NO_LAZY_FETCH": "1",
                    "LC_ALL": "C",
                    "GIT_CEILING_DIRECTORIES": str(checkout.resolve().parent),
                },
            ) as process,
            selectors.DefaultSelector() as selector,
        ):
            try:
                assert process.stdout is not None
                selector.register(process.stdout, selectors.EVENT_READ)
                output = bytearray()
                while selector.get_map():
                    for key, _ in selector.select(min(0.1, remaining())):
                        chunk = os.read(key.fd, min(65536, limit - len(output) + 1))
                        if not chunk:
                            selector.unregister(key.fileobj)
                        output.extend(chunk)
                        if len(output) > limit:
                            raise ReviewBatchError(
                                "Complete review source exceeds its bounded input limit."
                            )
                while True:
                    try:
                        status = process.wait(timeout=min(0.1, remaining()))
                        break
                    except subprocess.TimeoutExpired:
                        continue
                remaining()
                if status not in success:
                    raise ReviewBatchError(
                        "A required Git object or diff is unavailable for review."
                    )
                return bytes(output)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    except OSError:
        raise ReviewBatchError(
            "A required Git read did not complete for review."
        ) from None


def review_checkout_identity(checkout, *, deadline=None):
    """Read the checkout's commit and tree with the bounded review Git reader."""
    if deadline is None:
        deadline = time.monotonic() + 60
    raw = _git(
        checkout, "rev-parse", "HEAD", "HEAD^{tree}", limit=130, deadline=deadline
    )
    identities = raw.decode("ascii", errors="replace").splitlines()
    if len(identities) != 2 or not _git_ids(*identities):
        raise ReviewBatchError(
            "Review checkout does not have an exact commit and tree."
        )
    head, tree = identities
    if raw != f"{head}\n{tree}\n".encode():
        raise ReviewBatchError(
            "Review checkout has an incomplete commit or tree identity."
        )
    return head, tree


def require_review_checkout(checkout, head_sha, tree_sha, *, ancestor_sha=None):
    """Verify the live checkout and optional pinned base ancestry."""
    ids = (
        (head_sha, tree_sha)
        if ancestor_sha is None
        else (head_sha, tree_sha, ancestor_sha)
    )
    if not _git_ids(*ids):
        raise ReviewBatchError(
            "Review checkout requires exact commit and tree identities."
        )
    deadline = time.monotonic() + 60
    if review_checkout_identity(checkout, deadline=deadline) != (head_sha, tree_sha):
        raise ReviewBatchError(
            "Current checkout differs from the factory review candidate."
        )
    if ancestor_sha is not None:
        _git(
            checkout,
            "merge-base",
            "--is-ancestor",
            ancestor_sha,
            head_sha,
            limit=0,
            deadline=deadline,
        )


def _nul_fields(raw):
    fields = raw.split(b"\0")
    if fields.pop() or any(not field for field in fields):
        raise ReviewBatchError("Git changed-file inventory was incomplete or invalid.")
    return fields


def _tree_entries(read, commit):
    fields = _nul_fields(
        read(
            "ls-tree", "-rz", "--full-tree", commit, limit=MAX_REVIEW_SOURCE_FILES * 640
        )
    )
    if len(fields) > MAX_REVIEW_SOURCE_FILES:
        raise ReviewBatchError("Review source tree exceeds its file limit.")
    result = {}
    for entry in fields:
        try:
            metadata, path = entry.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split(" ")
        except (ValueError, UnicodeError):
            raise ReviewBatchError("Git source tree inventory was invalid.") from None
        if (
            path in result
            or not path
            or len(path) > MAX_PATH_BYTES
            or not git_sha(oid)
            or len(oid) != len(commit)
            or (mode, kind)
            not in {
                ("100644", "blob"),
                ("100755", "blob"),
                ("120000", "blob"),
                ("160000", "commit"),
            }
        ):
            raise ReviewBatchError("Git source tree inventory was invalid.")
        result[path] = mode, oid
    return result


def _rename_threshold(read, base_tree, head_tree):
    removed = base_tree.keys() - head_tree.keys()
    added = head_tree.keys() - base_tree.keys()
    if (
        not removed
        or not added
        or max(len(removed), len(added)) > MAX_INEXACT_RENAME_FILES
    ):
        return "100%"
    candidates = sorted(
        [base_tree[path] for path in removed] + [head_tree[path] for path in added]
    )
    remaining = MAX_INEXACT_RENAME_BYTES
    sizes = {}
    for mode, oid in candidates:
        if mode not in REGULAR_MODES:
            return "100%"
        if oid not in sizes:
            sizes[oid] = _blob_size(read, oid)
        remaining -= sizes[oid]
        if remaining < 0:
            return "100%"
    return "50%"


def _changes(raw, base_tree, head_tree, oid_length):
    fields = iter(_nul_fields(raw))
    changed = {
        path
        for path in base_tree.keys() | head_tree.keys()
        if base_tree.get(path) != head_tree.get(path)
    }
    old_tree = {path: base_tree[path] for path in changed & base_tree.keys()}
    new_tree = {path: head_tree[path] for path in changed & head_tree.keys()}
    result = []
    for raw_record in fields:
        try:
            old_mode, new_mode, old_oid, new_oid, status = raw_record.decode(
                "ascii"
            ).split(" ")
            if not old_mode.startswith(":"):
                raise ValueError
            old_mode = old_mode[1:]
            first_path = next(fields)
            new_path = (
                next(fields) if re.fullmatch(r"R[0-9]{1,3}", status) else first_path
            )
            status = "R" if new_path != first_path else status
            old_path = first_path if status != "A" else None
            new_path = new_path if status != "D" else None
            old = (
                ("000000", "0" * oid_length)
                if old_path is None
                else old_tree.pop(old_path)
            )
            new = (
                ("000000", "0" * oid_length)
                if new_path is None
                else new_tree.pop(new_path)
            )
            if (old_mode, old_oid) != old or (new_mode, new_oid) != new:
                raise ValueError
            change = Change(
                old_path.decode() if old_path is not None else None,
                new_path.decode() if new_path is not None else None,
                old_mode if old_path is not None else None,
                new_mode if new_path is not None else None,
                old_oid if old_path is not None else None,
                new_oid if new_path is not None else None,
                status,
            )
        except (ValueError, UnicodeError, StopIteration, KeyError):
            raise ReviewBatchError(
                "Git changed-file inventory disagrees with the pinned trees."
            ) from None
        result.append(_change_from_record(asdict(change), oid_length))
    if old_tree or new_tree or not result or len(result) > MAX_REVIEW_SOURCE_FILES:
        raise ReviewBatchError(
            "Git changed-file inventory is empty, incomplete or too large."
        )
    return sorted(result, key=lambda change: change.order)


def _blob_size(read, oid):
    size = read("cat-file", "-s", oid, limit=32)
    if not re.fullmatch(rb"[0-9]{1,18}\n", size):
        raise ReviewBatchError("A required Git blob has an invalid declared size.")
    return int(size)


def _blob(read, oid, limit):
    size = _blob_size(read, oid)
    if size > limit:
        raise ReviewBatchError(
            "A required changed Git blob exceeds the bounded review source limit."
        )
    content = read("cat-file", "blob", oid, limit=size)
    algorithm = "sha1" if len(oid) == 40 else "sha256"
    object_header = f"blob {len(content)}\x00".encode()
    checksum = hashlib.new(algorithm, object_header)
    checksum.update(content)
    if len(content) != size or checksum.hexdigest() != oid:
        raise ReviewBatchError(
            "A required review blob differs from its pinned Git identity."
        )
    return content


def _scan_source_text(content, path):
    if re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", content):
        return False
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return False
    if (
        len(content) > MAX_REVIEW_TEXT_BYTES
        or content.count(b"\n") > MAX_REVIEW_TEXT_LINES
    ):
        raise ReviewBatchError(
            f"Changed text in {_display_path(path)} exceeds its bounded byte or line input limit."
        )
    if SOURCE_CREDENTIAL.search(text):
        raise ReviewBatchError("Changed source contains possible credential material.")
    return True


def _binary(change, before, after, old_text, new_text):
    opaque = (
        not old_text
        or not new_text
        or any(
            Path(path).suffix.lower() in OPAQUE_SUFFIXES
            for path in (change.old_path, change.new_path)
            if path is not None
        )
    )
    if not opaque:
        return None
    if change.old_path is None or (change.new_path is not None and before != after):
        path = _display_path(change.new_path or change.old_path)
        raise ReviewBatchError(
            f"Required binary file {path} lacks trusted byte provenance."
        )
    return {
        "sha256": hashlib.sha256(before).hexdigest(),
        "size": len(before),
        "provenance": "trusted-base-blob",
    }


def _lines(data):
    if data.count(b"\n") > 2 * MAX_REVIEW_TEXT_LINES + 1:
        raise ReviewBatchError("Review patch exceeds its line limit.")
    parts = data.split(b"\n")
    last = parts.pop()
    for index, line in enumerate(parts):
        parts[index] = line + b"\n"
    if last:
        parts.append(last)
    return parts


def _range_index(start, count):
    return start - 1 if count else start


def _parse_patch(output, before, after):
    invalid = "Git text patch was incomplete or disagrees with the pinned blobs."
    if before == after:
        if output:
            raise ReviewBatchError(invalid)
        return ()
    lines = _lines(output)
    if (
        len(lines) < 6
        or lines[0] != b"diff --git a/before b/after\n"
        or not re.fullmatch(rb"index [0-9a-f]+\.\.[0-9a-f]+ 100644\n", lines[1])
        or lines[2:4] != [b"--- a/before\n", b"+++ b/after\n"]
    ):
        raise ReviewBatchError(invalid)
    old_lines, new_lines = _lines(before), _lines(after)
    old_end = new_end = 0
    hunks = []
    cursor = 4
    while cursor < len(lines):
        header = HUNK_HEADER.fullmatch(lines[cursor])
        if header is None or any(group and len(group) > 9 for group in header.groups()):
            raise ReviewBatchError(invalid)
        old_start, old_count, new_start, new_count = (
            int(group or b"1") for group in header.groups()
        )
        old_at, new_at = _range_index(old_start, old_count), _range_index(
            new_start, new_count
        )
        if (
            not old_end <= old_at <= len(old_lines)
            or not new_end <= new_at <= len(new_lines)
            or old_lines[old_end:old_at] != new_lines[new_end:new_at]
        ):
            raise ReviewBatchError(invalid)
        cursor += 1
        body = []
        old_body = []
        new_body = []
        changed = False
        while cursor < len(lines) and not lines[cursor].startswith(b"@@ "):
            line = lines[cursor]
            if line[:1] not in (b" ", b"+", b"-") or not line.endswith(b"\n"):
                raise ReviewBatchError(invalid)
            cursor += 1
            source = line[1:]
            if cursor < len(lines) and lines[cursor] == NO_NEWLINE:
                line += NO_NEWLINE
                source = source[:-1]
                cursor += 1
            body.append(line)
            if line[:1] != b"+":
                old_body.append(source)
            if line[:1] != b"-":
                new_body.append(source)
            changed |= line[:1] != b" "
        old_end, new_end = old_at + old_count, new_at + new_count
        if (
            not changed
            or len(old_body) != old_count
            or len(new_body) != new_count
            or old_lines[old_at:old_end] != old_body
            or new_lines[new_at:new_end] != new_body
        ):
            raise ReviewBatchError(invalid)
        hunks.append(Hunk(old_at, new_at, tuple(body)))
    if old_lines[old_end:] != new_lines[new_end:]:
        raise ReviewBatchError(invalid)
    return tuple(hunks)


def _review_files(read, changes, deadline):
    remaining = 2 * MAX_REVIEW_SOURCE_BYTES
    with tempfile.TemporaryDirectory(prefix="viberr-review-") as name:
        directory = Path(name)
        for change in changes:
            before = (
                _blob(read, change.old_oid, min(MAX_REVIEW_SOURCE_BYTES, remaining))
                if change.old_oid
                else b""
            )
            remaining -= len(before)
            if change.new_oid == change.old_oid:
                after = before
            else:
                after = (
                    _blob(read, change.new_oid, min(MAX_REVIEW_SOURCE_BYTES, remaining))
                    if change.new_oid
                    else b""
                )
                remaining -= len(after)
            old_text = (
                _scan_source_text(before, change.old_path) if change.old_oid else True
            )
            new_text = old_text
            if change.new_oid != change.old_oid:
                new_text = (
                    _scan_source_text(after, change.new_path)
                    if change.new_oid
                    else True
                )
            binary = _binary(change, before, after, old_text, new_text)
            hunks = ()
            if binary is None and before != after:
                (directory / "before").write_bytes(before)
                (directory / "after").write_bytes(after)
                output = _git(
                    directory,
                    "diff",
                    "--no-index",
                    "--text",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    "--no-renames",
                    "--diff-algorithm=histogram",
                    "--no-indent-heuristic",
                    "--unified=3",
                    "--src-prefix=a/",
                    "--dst-prefix=b/",
                    "--",
                    "before",
                    "after",
                    limit=MAX_REVIEW_DIFF_BYTES,
                    deadline=deadline,
                    success=(1,),
                )
                hunks = _parse_patch(output, before, after)
            yield ReviewFile(change, hunks, binary)


def _display_path(path):
    return (
        path
        if re.fullmatch(r"[A-Za-z0-9_./@+-]+", path)
        else json.dumps(path, ensure_ascii=True)
    )


def _patch_header(file):
    change = file.change
    old = _display_path("a/" + (change.old_path or change.new_path))
    new = _display_path("b/" + (change.new_path or change.old_path))
    lines = [f"diff --git {old} {new}"]
    if change.status == "A":
        lines.append(f"new file mode {change.new_mode}")
    elif change.status == "D":
        lines.append(f"deleted file mode {change.old_mode}")
    elif change.old_mode != change.new_mode:
        lines.extend((f"old mode {change.old_mode}", f"new mode {change.new_mode}"))
    if change.status == "R":
        lines.extend(
            (
                f"rename from {_display_path(change.old_path)}",
                f"rename to {_display_path(change.new_path)}",
            )
        )
    if change.old_oid != change.new_oid:
        old_oid = change.old_oid or "0" * len(change.new_oid)
        new_oid = change.new_oid or "0" * len(change.old_oid)
        lines.append(f"index {old_oid}..{new_oid}")
    if file.binary is not None:
        lines.append("Verified binary metadata " + canonical(file.binary).decode())
    elif file.hunks or change.status in {"A", "D", "R"}:
        lines.extend(
            (
                f"--- {old if change.old_path else '/dev/null'}",
                f"+++ {new if change.new_path else '/dev/null'}",
            )
        )
    return ("\n".join(lines) + "\n").encode()


def _hunk_part(old_index, new_index, old_count, new_count, body):
    header = f"@@ -{old_index + bool(old_count)},{old_count} +{new_index + bool(new_count)},{new_count} @@\n"
    return header.encode() + b"".join(body), (
        old_index,
        old_count,
        new_index,
        new_count,
    )


def _hunk_parts(hunk, limit):
    old_index, new_index = hunk.old_index, hunk.new_index
    old_count = new_count = size = 0
    body = []
    # The header reserve covers four decimal coordinates within the committed source limit.
    for line in hunk.lines:
        if len(line) > limit:
            raise ReviewBatchError(
                "An individual changed source line exceeds the bounded review input limit."
            )
        if body and size + len(line) > limit:
            yield _hunk_part(old_index, new_index, old_count, new_count, body)
            old_index += old_count
            new_index += new_count
            old_count = new_count = size = 0
            body = []
        body.append(line)
        size += len(line)
        old_count += line[:1] != b"+"
        new_count += line[:1] != b"-"
    if body:
        yield _hunk_part(old_index, new_index, old_count, new_count, body)


def _sections(file):
    header = _patch_header(file)
    pieces = []
    size = len(header)
    first = last = None
    for hunk in file.hunks:
        for patch, span in _hunk_parts(hunk, MAX_REVIEW_BATCH_BYTES - len(header) - 64):
            if size + len(patch) > MAX_REVIEW_BATCH_BYTES:
                yield header + b"".join(pieces), first, last
                pieces = []
                size = len(header)
                first = None
            pieces.append(patch)
            size += len(patch)
            first = first or span
            last = span
    yield header + b"".join(pieces), first, last


def _section_descriptor(identifier, content, first, last):
    if first is None:
        old_range = new_range = None
    else:
        old_range = [first[0], last[0] + last[1] - first[0]]
        new_range = [first[2], last[2] + last[3] - first[2]]
    return {
        "id": identifier,
        "size": len(content),
        "digest": hashlib.sha256(content).hexdigest(),
        "old_range": old_range,
        "new_range": new_range,
    }


def _batch_groups(sections):
    groups = []
    pending = []
    size = 0
    for section in sections:
        if size + section["size"] > MAX_REVIEW_BATCH_BYTES:
            groups.append(pending)
            pending = []
            size = 0
        pending.append(section)
        size += section["size"]
    if pending:
        groups.append(pending)
    return groups


def _batch_descriptor(number, sections):
    return {
        "number": number,
        "digest": digest(sections),
        "sections": [section["id"] for section in sections],
    }


def partition_review(*, base_sha, head_sha, tree_sha, files: Iterable[ReviewFile]):
    """Partition a canonical, verified change inventory without any repository access."""
    if not _git_ids(base_sha, head_sha, tree_sha) or base_sha == head_sha:
        raise ReviewBatchError(
            "Review requires distinct, exact base and candidate commits."
        )
    manifest = {
        "schema_version": REVIEW_COVERAGE_VERSION,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "tree_sha": tree_sha,
        "files": [],
        "batches": [],
    }
    sections = []
    patches = {}
    paths = {}
    total = 0
    for file_number, file in enumerate(files, 1):
        if file_number > MAX_REVIEW_SOURCE_FILES:
            raise ReviewBatchError("Changed source exceeds the review file limit.")
        record = asdict(file.change)
        _change_from_record(record, len(head_sha))
        if file.binary is not None:
            _validate_binary(file.change, file.binary)
        record.update(binary=file.binary, sections=[])
        for index, (content, first, last) in enumerate(_sections(file), 1):
            identifier = f"{file_number}.{index}"
            description = _section_descriptor(identifier, content, first, last)
            try:
                text = content.decode()
            except UnicodeDecodeError:
                raise ReviewBatchError(
                    "A review section is not valid UTF-8 text."
                ) from None
            if SOURCE_CREDENTIAL.search(text):
                raise ReviewBatchError(
                    "A review section contains possible credential material."
                )
            patches[identifier] = text
            paths[identifier] = tuple(
                path
                for path in (file.change.old_path, file.change.new_path)
                if path is not None
            )
            total += len(content)
            if total > MAX_REVIEW_DIFF_BYTES:
                raise ReviewBatchError(
                    "Complete review exceeds its bounded number of batches."
                )
            record["sections"].append(description)
            sections.append(description)
        manifest["files"].append(record)
    batches = []
    for number, group in enumerate(_batch_groups(sections), 1):
        descriptor = _batch_descriptor(number, group)
        manifest["batches"].append(descriptor)
        identifiers = descriptor["sections"]
        batches.append(
            ReviewBatch(
                descriptor,
                {
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "patch": "".join(patches[identifier] for identifier in identifiers),
                },
                tuple(
                    sorted(
                        {
                            path
                            for identifier in identifiers
                            for path in paths[identifier]
                        }
                    )
                ),
            )
        )
    validate_review_manifest(manifest)
    return ReviewPlan(manifest, tuple(batches))


def plan_review(checkout, base_sha, head_sha, *, tree_sha=None):
    """Read pinned Git objects and build the complete, reproducible candidate plan."""
    if not _git_ids(base_sha, head_sha) or base_sha == head_sha:
        raise ReviewBatchError(
            "Review requires distinct, exact base and candidate commits."
        )
    deadline = time.monotonic() + 60

    def read(*arguments, limit):
        return _git(checkout, *arguments, limit=limit, deadline=deadline)

    for commit in (base_sha, head_sha):
        if (
            read("rev-parse", "--verify", commit + "^{commit}", limit=80)
            != commit.encode() + b"\n"
        ):
            raise ReviewBatchError("Review source is not an exact pinned Git commit.")
    raw_tree_sha = read("rev-parse", "--verify", head_sha + "^{tree}", limit=80)
    if re.fullmatch(rb"[a-f0-9]{40}\n|[a-f0-9]{64}\n", raw_tree_sha) is None:
        raise ReviewBatchError("The pinned candidate tree identity is invalid.")
    head_tree_sha = raw_tree_sha[:-1].decode()
    if not _git_ids(base_sha, head_tree_sha) or (
        tree_sha is not None and tree_sha != head_tree_sha
    ):
        raise ReviewBatchError(
            "Review candidate tree differs from its pinned identity."
        )
    base_tree = _tree_entries(read, base_sha)
    head_tree = _tree_entries(read, head_sha)
    rename_threshold = _rename_threshold(read, base_tree, head_tree)
    raw = read(
        "diff-tree",
        "-r",
        "--raw",
        "-z",
        "--no-commit-id",
        "--no-abbrev",
        "--no-ext-diff",
        "--no-textconv",
        "--text",
        "--ignore-submodules=none",
        "--find-renames=" + rename_threshold,
        f"-l{MAX_INEXACT_RENAME_FILES}",
        base_sha,
        head_sha,
        "--",
        limit=2 * MAX_REVIEW_SOURCE_FILES * 640,
    )
    changes = _changes(raw, base_tree, head_tree, len(head_sha))
    try:
        return partition_review(
            base_sha=base_sha,
            head_sha=head_sha,
            tree_sha=head_tree_sha,
            files=_review_files(read, changes, deadline),
        )
    except OSError:
        raise ReviewBatchError("A trusted review diff could not be prepared.") from None


def _validate_binary(change, binary):
    if (
        not isinstance(binary, dict)
        or set(binary) != {"sha256", "size", "provenance"}
        or not _sha256(binary["sha256"])
        or type(binary["size"]) is not int
        or not 0 <= binary["size"] <= MAX_REVIEW_SOURCE_BYTES
        or binary["provenance"] != "trusted-base-blob"
        or change.old_oid is None
        or change.new_oid not in {None, change.old_oid}
    ):
        raise ReviewBatchError(
            "Review binary evidence differs from its pinned base provenance."
        )


def _validate_sections(sections, file_number, *, metadata_only):
    if (
        not isinstance(sections, list)
        or not sections
        or len(sections) > MAX_REVIEW_BATCHES * 2
    ):
        raise ReviewBatchError("Changed file lacks complete bounded review sections.")
    if metadata_only and len(sections) != 1:
        raise ReviewBatchError("File metadata must occupy one complete review section.")
    old_end = new_end = 0
    for number, section in enumerate(sections, 1):
        if (
            not isinstance(section, dict)
            or set(section) != {"id", "size", "digest", "old_range", "new_range"}
            or section["id"] != f"{file_number}.{number}"
            or not _sha256(section["digest"])
            or type(section["size"]) is not int
            or not 0 < section["size"] <= MAX_REVIEW_BATCH_BYTES
        ):
            raise ReviewBatchError("Review section identity or bounds are invalid.")
        old_range, new_range = section["old_range"], section["new_range"]
        if metadata_only and old_range is None and new_range is None:
            continue
        if (
            metadata_only
            or any(
                not isinstance(span, list)
                or len(span) != 2
                or any(
                    type(value) is not int
                    or not 0 <= value <= MAX_REVIEW_TEXT_LINES + 1
                    for value in span
                )
                or span[0] < end
                or sum(span) > MAX_REVIEW_TEXT_LINES + 1
                for span, end in ((old_range, old_end), (new_range, new_end))
            )
            or old_range[1] == new_range[1] == 0
        ):
            raise ReviewBatchError("Review text section ranges are missing or overlap.")
        old_end, new_end = sum(old_range), sum(new_range)
    return sections


def review_manifest_paths(manifest):
    return tuple(
        sorted(
            {
                path
                for entry in manifest["files"]
                for path in (entry["old_path"], entry["new_path"])
                if path is not None
            }
        )
    )


def validate_review_manifest(manifest):
    """Require canonical endpoint identities and complete, reproducible section partitioning."""
    if (
        not isinstance(manifest, dict)
        or set(manifest)
        != {"schema_version", "base_sha", "head_sha", "tree_sha", "files", "batches"}
        or type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != REVIEW_COVERAGE_VERSION
        or not _git_ids(
            manifest["base_sha"], manifest["head_sha"], manifest["tree_sha"]
        )
        or manifest["base_sha"] == manifest["head_sha"]
        or not isinstance(manifest["files"], list)
        or not 1 <= len(manifest["files"]) <= MAX_REVIEW_SOURCE_FILES
        or not isinstance(manifest["batches"], list)
        or not 1 <= len(manifest["batches"]) <= MAX_REVIEW_BATCHES
    ):
        raise ReviewBatchError(
            "Review manifest lacks a bounded pinned source and complete batches."
        )
    sections = []
    old_paths = set()
    new_paths = set()
    retained_paths = set()
    previous = None
    for number, record in enumerate(manifest["files"], 1):
        if not isinstance(record, dict) or set(record) != {
            *Change.__dataclass_fields__,
            "binary",
            "sections",
        }:
            raise ReviewBatchError("Review manifest has an invalid changed-file entry.")
        change = _change_from_record(record, len(manifest["head_sha"]))
        if (
            (previous is not None and change.order <= previous)
            or change.old_path in old_paths
            or change.new_path in new_paths
        ):
            raise ReviewBatchError(
                "Review manifest changed paths are duplicated or unordered."
            )
        previous = change.order
        if change.old_path is not None:
            old_paths.add(change.old_path)
        if change.new_path is not None:
            new_paths.add(change.new_path)
        if change.status == "M":
            retained_paths.add(change.new_path)
        binary = record["binary"]
        if binary is not None:
            _validate_binary(change, binary)
        metadata_only = (
            binary is not None
            or change.old_oid == change.new_oid
            or (change.old_oid is None and change.new_oid in EMPTY_BLOBS)
            or (change.new_oid is None and change.old_oid in EMPTY_BLOBS)
        )
        sections.extend(
            _validate_sections(record["sections"], number, metadata_only=metadata_only)
        )
    if (
        len(old_paths | new_paths) > MAX_REVIEW_SOURCE_FILES
        or old_paths & new_paths != retained_paths
    ):
        raise ReviewBatchError(
            "Review manifest has conflicting changed-path transitions or exceeds its path limit."
        )
    expected = [
        _batch_descriptor(number, group)
        for number, group in enumerate(_batch_groups(sections), 1)
    ]
    if (
        len(expected) > MAX_REVIEW_BATCHES
        or manifest["batches"] != expected
        or any(type(batch["number"]) is not int for batch in manifest["batches"])
    ):
        raise ReviewBatchError(
            "Review manifest batches omit, duplicate or reorder changed sections."
        )
    if len(canonical(manifest)) > MAX_REVIEW_MANIFEST_BYTES:
        raise ReviewBatchError("Complete review manifest exceeds its byte limit.")
    return manifest


def review_plan_summary(manifest):
    validate_review_manifest(manifest)
    return {
        "schema_version": REVIEW_COVERAGE_VERSION,
        "manifest_digest": digest(manifest),
        "inventory_digest": digest(manifest["files"]),
        "paths_digest": digest(list(review_manifest_paths(manifest))),
        "batches": [
            {"number": batch["number"], "digest": batch["digest"]}
            for batch in manifest["batches"]
        ],
        "requires_synthesis": len(manifest["batches"]) > 1,
    }


def ordered_batch_digests(batches):
    """Read the exact ordered, unique batch digests from a coverage record."""
    if not isinstance(batches, list) or not 1 <= len(batches) <= MAX_REVIEW_BATCHES:
        raise ReviewBatchError("Review batch coverage is missing or invalid.")
    digests = []
    for number, batch in enumerate(batches, 1):
        if (
            not isinstance(batch, dict)
            or set(batch) != {"number", "digest"}
            or type(batch["number"]) is not int
            or batch["number"] != number
            or not _sha256(batch["digest"])
            or batch["digest"] in digests
        ):
            raise ReviewBatchError("Review batch coverage is missing or invalid.")
        digests.append(batch["digest"])
    return digests


def validate_review_plan_summary(summary):
    if (
        not isinstance(summary, dict)
        or set(summary)
        != {
            "schema_version",
            "manifest_digest",
            "inventory_digest",
            "paths_digest",
            "batches",
            "requires_synthesis",
        }
        or type(summary["schema_version"]) is not int
        or summary["schema_version"] != REVIEW_COVERAGE_VERSION
        or not all(
            _sha256(summary[key])
            for key in ("manifest_digest", "inventory_digest", "paths_digest")
        )
    ):
        raise ReviewBatchError("Review plan summary is missing or invalid.")
    try:
        digests = ordered_batch_digests(summary["batches"])
    except ReviewBatchError:
        raise ReviewBatchError("Review plan summary is missing or invalid.") from None
    if summary["requires_synthesis"] is not (len(digests) > 1):
        raise ReviewBatchError("Review plan summary is missing or invalid.")
    return summary
