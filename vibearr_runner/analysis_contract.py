"""The pinned base-branch sample and the model's private analysis report."""

import re

from vibearr_executor.artifacts import pack
from vibearr_executor.contracts import canonical
from vibearr_executor.private_review_task import ANALYSIS_PROMPT as ANALYSIS_PROMPT

from .analysis_probe import AnalysisContractError as AnalysisContractError
from .analysis_probe import probe_source as probe_source
from .analysis_probe import validate_probe
from .finding_metadata import (
    CREDENTIAL,
    SOURCE_CREDENTIAL,
    UNSAFE_DISPLAY,
    git_sha,
)
from .finding_metadata import IDENTITY_FIELDS as IDENTITY_FIELDS
from .finding_metadata import validate_analysis_identity as validate_analysis_identity
from .finding_metadata import validate_analysis_path as validate_analysis_path
from .review_contract import blob_sha


MAX_ANALYSIS_FILES = 8
MAX_ANALYSIS_BLOB = 64 * 1024
MAX_ANALYSIS_TOTAL = 384 * 1024
MAX_ANALYSIS_BUNDLE = 896 * 1024
FINDING_FIELDS = {
    "kind",
    "path",
    "line",
    "impact",
    "evidence",
    "expected",
    "sensitive",
    "probe",
}
URL = re.compile(r"\b(?:[a-z][a-z0-9+.-]*://|www\.)", re.IGNORECASE)


def _text_bytes(value, limit, message):
    if not isinstance(value, str) or len(value) > limit:
        raise AnalysisContractError(message)
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise AnalysisContractError(message) from None
    if len(encoded) > limit:
        raise AnalysisContractError(message)
    return encoded


def analysis_files(bundle):
    if not isinstance(bundle, dict) or set(bundle) != {"analysis", "files"}:
        raise AnalysisContractError("Project analysis source has an invalid shape.")
    validate_analysis_identity(bundle["analysis"])
    files = bundle["files"]
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_ANALYSIS_FILES:
        raise AnalysisContractError("Project analysis source exceeds its file bounds.")
    bindings = {}
    total = 0
    previous_path = ""
    for file in files:
        if not isinstance(file, dict) or set(file) != {"path", "sha", "content"}:
            raise AnalysisContractError("Project analysis source has an invalid file.")
        path = validate_analysis_path(file["path"])
        if path <= previous_path:
            raise AnalysisContractError(
                "Project analysis files must be unique and sorted by path."
            )
        previous_path = path
        content = file["content"]
        sha = file["sha"]
        message = "Project analysis requires bounded UTF-8 source without recognizable credentials."
        encoded = _text_bytes(content, MAX_ANALYSIS_BLOB, message)
        lines = content.replace("\r\n", "\n").replace("\r", "\n")
        if (
            UNSAFE_DISPLAY.search(lines)
            or CREDENTIAL.search(content)
            or SOURCE_CREDENTIAL.search(content)
        ):
            raise AnalysisContractError(message)
        if not git_sha(sha) or blob_sha(encoded, len(sha)) != sha:
            raise AnalysisContractError(
                "Project analysis source differs from its verified Git blob."
            )
        total += len(encoded)
        if total > MAX_ANALYSIS_TOTAL:
            raise AnalysisContractError(
                "Project analysis source exceeds its byte limit."
            )
        bindings[path] = {
            "sha": sha,
            "lines": lines.count("\n") + int(bool(lines) and not lines.endswith("\n")),
        }
    return bindings


def analysis_source(bundle):
    analysis_files(bundle)
    content = canonical(bundle)
    if len(content) > MAX_ANALYSIS_BUNDLE:
        raise AnalysisContractError(
            "Project analysis source exceeds its encoded byte limit."
        )
    return pack({"analysis.json": (0o644, content)})


def validate_analysis_report(report, files):
    if not isinstance(report, dict) or set(report) != {"finding"}:
        raise AnalysisContractError(
            "Project analysis report must contain only a finding."
        )
    finding = report["finding"]
    if finding is None:
        return {"finding": None}
    if not isinstance(finding, dict) or set(finding) != FINDING_FIELDS:
        raise AnalysisContractError("Project analysis finding has an invalid shape.")
    kind, line, sensitive, probe = (
        finding[key] for key in ("kind", "line", "sensitive", "probe")
    )
    if (
        kind not in ("crash", "optimization")
        or type(line) is not int
        or type(sensitive) is not bool
    ):
        raise AnalysisContractError(
            "Project analysis finding has an invalid kind, line or sensitivity flag."
        )
    path = validate_analysis_path(finding["path"])
    binding = files.get(path)
    if (
        not isinstance(binding, dict)
        or type(binding.get("lines")) is not int
        or not 1 <= line <= binding["lines"]
    ):
        raise AnalysisContractError(
            "Project analysis finding must cite a verified source line."
        )
    for field, limit in (("impact", 512), ("evidence", 2048), ("expected", 512)):
        value = finding[field]
        message = "Project analysis findings require bounded plain prose without links or credentials."
        _text_bytes(value, limit, message)
        if (
            not value.strip()
            or any(char in value for char in "\n\t`")
            or UNSAFE_DISPLAY.search(value)
            or CREDENTIAL.search(value)
            or SOURCE_CREDENTIAL.search(value)
            or URL.search(value)
        ):
            raise AnalysisContractError(message)
    result = dict(finding)
    if probe is not None:
        if kind != "crash" or sensitive:
            raise AnalysisContractError(
                "A probe requires a non-sensitive crash finding."
            )
        result["probe"] = validate_probe(probe)
    return {"finding": result}
