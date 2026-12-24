"""Shared validation for frozen review and analysis metadata."""

from datetime import date
import re

from .analysis_probe import AnalysisContractError
from .native_contract import branch


SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
IDENTITY_FIELDS = {"repository_id", "owner_id", "branch", "sha", "day"}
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


def git_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def review_text_bytes(value, limit, message):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ReviewContractError(message)
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise ReviewContractError(message) from None
    if len(encoded) > limit:
        raise ReviewContractError(message)
    return encoded


def validate_review_path(path):
    message = "A changed file has an unsupported path."
    review_text_bytes(path, 512, message)
    if (
        any(part.casefold() in {"", ".", "..", ".git"} for part in path.split("/"))
        or UNSAFE_DISPLAY.search(path)
        or CREDENTIAL.search(path)
        or SOURCE_CREDENTIAL.search(path)
        or "\\" in path
        or "\n" in path
        or "\t" in path
    ):
        raise ReviewContractError(message)
    return path


def validate_analysis_identity(analysis):
    message = (
        "Project analysis requires a pinned repository, branch, commit and UTC day."
    )
    if (
        not isinstance(analysis, dict)
        or set(analysis) != IDENTITY_FIELDS
        or any(
            type(analysis[key]) is not int or not 0 < analysis[key] < 2**63
            for key in ("repository_id", "owner_id")
        )
        or not git_sha(analysis["sha"])
    ):
        raise AnalysisContractError(message)
    try:
        ref = branch(analysis["branch"])
        if date.fromisoformat(analysis["day"]).isoformat() != analysis["day"]:
            raise ValueError
    except (TypeError, ValueError):
        raise AnalysisContractError(message) from None
    if (
        UNSAFE_DISPLAY.search(ref)
        or CREDENTIAL.search(ref)
        or SOURCE_CREDENTIAL.search(ref)
    ):
        raise AnalysisContractError(message)
    return dict(analysis)


def validate_analysis_path(path):
    message = "Project analysis requires a supported Python module path."
    if not isinstance(path, str) or not path.endswith(".py"):
        raise AnalysisContractError(message)
    try:
        return validate_review_path(path)
    except ReviewContractError:
        raise AnalysisContractError(message) from None
