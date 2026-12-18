"""The immutable private-review input and the only accepted report format."""

import hashlib
import re

from vibearr_executor.artifacts import pack, safe_path
from vibearr_executor.compact_profiles import profiles
from vibearr_executor.contracts import Rejected, canonical
from vibearr_executor.private_review_task import REVIEW_CHECKS
from vibearr_executor.private_review_task import REVIEW_PROMPT as REVIEW_PROMPT

from .native_conformance import validate_role_binding
from .native_sessions import NativeSessionError


MAX_REVIEW_FILES = 8
MAX_REVIEW_BLOB = 96 * 1024
MAX_REVIEW_PATCH = 128 * 1024
MAX_REVIEW_BUNDLE = 768 * 1024
MAX_REVIEW_REPORT = 48 * 1024

PULL_IDS = (
    "repository_id",
    "repository_owner_id",
    "number",
    "pull_id",
    "head_repository_id",
    "head_owner_id",
)
PULL_FIELDS = {*PULL_IDS, "base_sha", "head_sha", "draft"}
FILE_FIELDS = {
    "path",
    "previous_path",
    "status",
    "blob_sha",
    "patch",
    "additions",
    "deletions",
    "content",
}
PROFILE_FIELDS = {"profile_id", "profile_digest", "source_access", "qualification"}
PROOF_FIELDS = {
    "schema_version",
    "kind",
    "role",
    "source_access",
    "profile_digest",
    "image_digest",
    "runtime_binding_digest",
    "instance_id",
    "worker_boot",
    "passed",
    "checks",
    "proof_digest",
}
PROFILE_CHECKS = {
    "control_paths_denied",
    "credentials_scoped",
    "descendants_terminated",
    "private_review_no_execution",
    "source_write_denied",
}
FILE_STATUSES = ("added", "modified", "removed", "renamed")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
HUNK = re.compile(
    r"@@ -(\d{1,6})(?:,(\d{1,6}))? \+(\d{1,6})(?:,(\d{1,6}))? @@(?: .*)?", re.ASCII
)
NO_NEWLINE = "\\ No newline at end of file"
UNSAFE_DISPLAY = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
CREDENTIAL = re.compile(
    r"-----BEGIN [\w ]*PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{12,}|"
    r"AKIA[A-Z0-9]{16}|ASIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]+|"
    r"AIza[A-Za-z0-9_-]{35}|ya29\.[\w-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"(?:Bearer|Basic)\s+[A-Za-z0-9=+/_-]{8,})\b|"
    r"https?://[^/\s:@]+:[^/\s@]+@|"
    r"\b(?:password|passphrase|secret|(?:access[_-]?)?token|api[_-]?key)\b[\"']?\s*[:=]\s*"
    r"(?:\"[^\"\n]+\"|'[^'\n]+'|[A-Za-z0-9_.+/-]{8,})",
    re.IGNORECASE,
)
SOURCE_CREDENTIAL = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,}|"
    r"sk-(?:[A-Za-z0-9]{32,}|(?:proj|svcacct|admin|ant-api\d{2})-[A-Za-z0-9_-]{24,})|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{35}|"
    r"xox[baprs]-[A-Za-z0-9-]{20,}|ya29\.[A-Za-z0-9_-]{24,}|"
    r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{34,}|npm_[A-Za-z0-9]{36,}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{16,})\b|"
    r"(?i:\bauthorization[\"']?\s*[:=]\s*[\"']?"
    r"(?:basic[ \t]+[a-z0-9+/]{8,}|bearer[ \t]+[a-z0-9._~+/-]{12,})={0,2})"
    r"(?![A-Za-z0-9._~+/=-])|"
    r"\b[A-Za-z][A-Za-z0-9+.-]{1,19}://"
    r"(?:[A-Za-z0-9_~.!&()*+,;=-]|%[0-9A-Fa-f]{2})+:"
    r"(?:[A-Za-z0-9_~.!&()*+,;=:-]|%[0-9A-Fa-f]{2})+@[A-Za-z0-9\[{]",
    re.ASCII,
)


class ReviewContractError(ValueError):
    """An invalid review document with a message safe to display."""


def validate_review_identity(pull):
    if (
        not isinstance(pull, dict)
        or set(pull) != PULL_FIELDS
        or pull["draft"] is not False
        or any(
            type(pull[key]) is not int or not 0 < pull[key] < 2**63 for key in PULL_IDS
        )
        or not git_sha(pull["base_sha"])
        or not git_sha(pull["head_sha"])
        or (
            pull["repository_id"] == pull["head_repository_id"]
            and pull["repository_owner_id"] != pull["head_owner_id"]
        )
    ):
        raise ReviewContractError(
            "Pull request review identity is incomplete or invalid."
        )
    return dict(pull)


def validate_review_profile(profile):
    message = "Review requires a qualified read-only reviewer-code worker profile."
    if (
        not isinstance(profile, dict)
        or set(profile) != PROFILE_FIELDS
        or profile["profile_id"] != "factory-reviewer-code"
    ):
        raise ReviewContractError(message)
    proof = profile["qualification"]
    if not isinstance(proof, dict) or set(proof) != PROOF_FIELDS:
        raise ReviewContractError(message)
    checks = proof["checks"]
    if (
        not isinstance(checks, dict)
        or set(checks) != PROFILE_CHECKS
        or any(value is not True for value in checks.values())
    ):
        raise ReviewContractError(message)
    try:
        selected = validate_role_binding(
            profile,
            "reviewer-code",
            runtime_binding_digest=proof["runtime_binding_digest"],
        )
    except NativeSessionError:
        raise ReviewContractError(message) from None
    installed = next(
        entry
        for entry in profiles(proof["image_digest"], "0" * 64)[0]
        if entry.profile_id == selected["profile_id"]
    )
    if installed.digest != selected["profile_digest"]:
        raise ReviewContractError(message)
    return selected


def git_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def blob_sha(content, size):
    blob = f"blob {len(content)}\0".encode("ascii") + content
    if size == 40:
        # GitHub's SHA-1 identifies the provider's Git object, not a credential.
        return hashlib.sha1(blob, usedforsecurity=False).hexdigest()
    return hashlib.sha256(blob).hexdigest()


def validate_review_path(path):
    message = "A changed file has an unsupported path."
    if (
        not isinstance(path, str)
        or not 1 <= len(path) <= 512
        or any(part.casefold() in {"", ".", "..", ".git"} for part in path.split("/"))
        or UNSAFE_DISPLAY.search(path)
        or CREDENTIAL.search(path)
        or SOURCE_CREDENTIAL.search(path)
        or "\n" in path
        or "\t" in path
    ):
        raise ReviewContractError(message)
    try:
        return safe_path(path)
    except (Rejected, UnicodeError):
        raise ReviewContractError(message) from None


def _text_bytes(value, limit, message):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ReviewContractError(message)
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise ReviewContractError(message) from None
    if len(encoded) > limit:
        raise ReviewContractError(message)
    return encoded


def _source_lines(content):
    if not content:
        return []
    return content.removesuffix("\n").split("\n")


def _coordinates(start, count):
    first = int(start)
    size = int(count) if count is not None else 1
    return (first - 1 if size else first), size


def _add_range(ranges, start, end):
    if ranges and start <= ranges[-1][1] + 1:
        ranges[-1][1] = max(ranges[-1][1], end)
    else:
        ranges.append([start, end])


def _hunk_rows(patch):
    header, rows = None, []
    for line in patch.removesuffix("\n").split("\n"):
        if line.startswith("@@ "):
            if header is not None:
                yield header, rows
            header, rows = HUNK.fullmatch(line), []
            if header is None:
                raise ReviewContractError("A changed file has an invalid patch hunk.")
        elif header is None or not line or line[0] not in " +-\\":
            raise ReviewContractError("A changed file has an invalid patch hunk.")
        else:
            rows.append(line)
    if header is None:
        raise ReviewContractError("A changed file is missing a complete text patch.")
    yield header, rows


def _check_patch_line(source, line, value, marker):
    lines, ends_in_newline = source
    if lines[line] != value:
        raise ReviewContractError(
            "A changed file patch differs from its verified source."
        )
    if marker != (line == len(lines) - 1 and not ends_in_newline):
        raise ReviewContractError(
            "A changed file patch has inconsistent newline evidence."
        )


def _check_hunk(rows, *, old, new):
    old_line, old_length, before = old
    new_line, new_length, after = new
    for index, row in enumerate(rows):
        if row == NO_NEWLINE:
            if index == 0 or rows[index - 1] == NO_NEWLINE:
                raise ReviewContractError(
                    "A changed file has a misplaced patch newline marker."
                )
            continue
        if row[0] == "\\":
            raise ReviewContractError(
                "A changed file has an invalid patch newline marker."
            )
        on_left = row[0] != "+"
        on_right = row[0] != "-"
        no_newline = index + 1 < len(rows) and rows[index + 1] == NO_NEWLINE
        if no_newline and (
            on_left
            and old_line != old_length - 1
            or on_right
            and new_line != new_length - 1
        ):
            raise ReviewContractError(
                "A changed file has a misplaced patch newline marker."
            )
        if on_left and before is not None:
            _check_patch_line(before, old_line, row[1:], no_newline)
        if on_right:
            _check_patch_line(after, new_line, row[1:], no_newline)
        old_line += int(on_left)
        new_line += int(on_right)


def _patch_lines(file, preimage):
    patch = file["patch"]
    _text_bytes(
        patch, MAX_REVIEW_PATCH, "A changed file lacks a supported complete text patch."
    )
    content = file["content"]
    encoded = _text_bytes(
        content, MAX_REVIEW_BLOB, "A changed file is too large or is not UTF-8 text."
    )
    if SOURCE_CREDENTIAL.search(patch) or SOURCE_CREDENTIAL.search(content):
        raise ReviewContractError(
            "The pull request source contains a recognizable credential or private key."
        )
    if (
        not git_sha(file["blob_sha"])
        or blob_sha(encoded, len(file["blob_sha"])) != file["blob_sha"]
    ):
        raise ReviewContractError("A changed file differs from its verified Git blob.")
    if file["status"] == "removed":
        preimage, content = content, ""
    elif file["status"] == "added":
        preimage = ""
    previous = None
    if preimage is not None:
        _text_bytes(
            preimage,
            MAX_REVIEW_BLOB,
            "A comparison base file is too large or is not UTF-8 text.",
        )
        previous = _source_lines(preimage)
    current = _source_lines(content)
    new_length = len(current)
    old_length = new_length - file["additions"] + file["deletions"]
    if old_length < 0 or previous is not None and old_length != len(previous):
        raise ReviewContractError("A changed file has inconsistent patch line totals.")
    before = (previous, preimage.endswith("\n")) if preimage is not None else None
    after = current, content.endswith("\n")
    previous_old, previous_new, adds, deletes = 0, 0, 0, 0
    ranges = []
    for header, rows in _hunk_rows(patch):
        old_start, old_size = _coordinates(header[1], header[2])
        new_start, new_size = _coordinates(header[3], header[4])
        if (
            old_start < previous_old
            or new_start < previous_new
            or old_start - previous_old != new_start - previous_new
            or old_start + old_size > old_length
            or new_start + new_size > new_length
        ):
            raise ReviewContractError(
                "A changed file has inconsistent patch coordinates."
            )
        if (
            previous is not None
            and previous[previous_old:old_start] != current[previous_new:new_start]
        ):
            raise ReviewContractError(
                "A changed file patch omits differences between hunks."
            )
        added = sum(row.startswith("+") for row in rows)
        deleted = sum(row.startswith("-") for row in rows)
        context = sum(row.startswith(" ") for row in rows)
        if not (added or deleted) or (old_size, new_size) != (
            deleted + context,
            added + context,
        ):
            raise ReviewContractError(
                "A changed file has incomplete patch line counts."
            )
        _check_hunk(
            rows,
            old=(old_start, old_length, before),
            new=(new_start, new_length, after),
        )
        previous_old, previous_new = old_start + old_size, new_start + new_size
        adds += added
        deletes += deleted
        if not new_length:
            _add_range(ranges, old_start + 1, previous_old)
        elif new_size:
            _add_range(ranges, new_start + 1, previous_new)
        else:
            anchor = min(new_length, new_start + 1)
            _add_range(ranges, anchor, anchor)
    if (adds, deletes) != (file["additions"], file["deletions"]):
        raise ReviewContractError("A changed file patch is incomplete or truncated.")
    if previous is not None and (
        previous[previous_old:] != current[previous_new:]
        or previous_new < new_length
        and before[1] != after[1]
    ):
        raise ReviewContractError(
            "A changed file patch omits differences after its final hunk."
        )
    return {"side": "right" if new_length else "left", "ranges": ranges}


def review_lines(bundle, *, preimages=None):
    """The app verifies both sides; the worker can recheck the bundled side."""
    if not isinstance(bundle, dict) or set(bundle) != {"pull", "files"}:
        raise ReviewContractError("The review input has an invalid shape.")
    validate_review_identity(bundle["pull"])
    files = bundle["files"]
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_REVIEW_FILES:
        raise ReviewContractError(
            "The pull request exceeds the supported changed-file bounds."
        )
    lines = {}
    for file in files:
        if (
            not isinstance(file, dict)
            or set(file) != FILE_FIELDS
            or file["status"] not in FILE_STATUSES
        ):
            raise ReviewContractError(
                "The pull request includes an unsupported changed file."
            )
        path = validate_review_path(file["path"])
        if path in lines:
            raise ReviewContractError(
                "The pull request includes a duplicate changed file."
            )
        if file["status"] == "renamed":
            if validate_review_path(file["previous_path"]) == path:
                raise ReviewContractError(
                    "A renamed file has an invalid previous path."
                )
        elif file["previous_path"] != "":
            raise ReviewContractError("A changed file has an unexpected previous path.")
        if any(
            type(file[key]) is not int or not 0 <= file[key] <= MAX_REVIEW_PATCH
            for key in ("additions", "deletions")
        ):
            raise ReviewContractError("A changed file has invalid patch line counts.")
        preimage = None
        if preimages is not None and file["status"] in ("modified", "renamed"):
            preimage = preimages.get(path)
            if not isinstance(preimage, str):
                raise ReviewContractError(
                    "A changed file is missing its comparison base."
                )
        lines[path] = _patch_lines(file, preimage)
    if len(canonical(lines)) >= MAX_REVIEW_REPORT:
        raise ReviewContractError(
            "The pull request exceeds the supported line-anchor bounds."
        )
    return lines


def review_source(bundle):
    content = canonical(bundle)
    if len(content) > MAX_REVIEW_BUNDLE:
        raise ReviewContractError(
            "The complete pull request source exceeds the supported byte limit."
        )
    return pack({"review.json": (0o644, content)})


def validate_review_report(report, lines):
    if not isinstance(report, dict) or set(report) != {"findings"}:
        raise ReviewContractError("Review report must contain only findings.")
    findings = report["findings"]
    if not isinstance(findings, list) or len(findings) > 10:
        raise ReviewContractError("Review report must contain at most ten findings.")
    validated = []
    fields = {"path", "line", "impact", "evidence", "sensitive"}
    for finding in findings:
        if not isinstance(finding, dict) or finding.keys() not in (
            fields,
            fields | {"check"},
        ):
            raise ReviewContractError("Review finding has an invalid shape.")
        if finding.get("check", "private") not in REVIEW_CHECKS:
            raise ReviewContractError("Review finding uses an unsupported check.")
        path = validate_review_path(finding["path"])
        line = finding["line"]
        if type(line) is not int or line < 1 or type(finding["sensitive"]) is not bool:
            raise ReviewContractError(
                "Review finding must use an integer line and a boolean sensitivity flag."
            )
        binding = lines.get(path)
        if not binding or not any(
            start <= line <= end for start, end in binding["ranges"]
        ):
            raise ReviewContractError(
                "Review finding does not cite a verified changed-file line."
            )
        for field, limit in (("impact", 512), ("evidence", 2048)):
            value = finding[field]
            message = "Review finding must use bounded, readable prose without credential values."
            _text_bytes(value, limit, message)
            if (
                not value.strip()
                or UNSAFE_DISPLAY.search(value)
                or CREDENTIAL.search(value)
                or SOURCE_CREDENTIAL.search(value)
            ):
                raise ReviewContractError(message)
        validated.append(dict(finding))
    result = {"findings": validated}
    if len(canonical(result)) >= MAX_REVIEW_REPORT:
        raise ReviewContractError(
            "Review report exceeds the supported serialized size."
        )
    return result
