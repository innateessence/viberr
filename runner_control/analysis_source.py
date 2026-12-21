"""Claim-scoped reads of pinned base-branch source for private analysis."""

import base64
from datetime import date
from time import monotonic
from urllib.parse import quote
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import selected_credential_values
from credentials.references import snapshot_redaction_credential_ids
from vibearr_app.api import read_body
from vibearr_executor.contracts import digest
from vibearr_runner import native_contract
from vibearr_runner.analysis_contract import (
    MAX_ANALYSIS_BLOB,
    MAX_ANALYSIS_FILES,
    MAX_ANALYSIS_TOTAL,
    AnalysisContractError,
    analysis_files,
    analysis_source,
    probe_source,
    validate_analysis_identity,
    validate_analysis_path,
    validate_analysis_report,
)
from vibearr_runner.review_contract import (
    CREDENTIAL,
    SOURCE_CREDENTIAL,
    blob_sha,
    git_sha,
    validate_review_profile,
)
from work_queue.github import GitHubAPIError, GitHubResponseTooLarge, github_read
from work_queue.services import (
    RepositoryOwnerChanged,
    repository_authority_state,
    revoke_observed_repository_owner,
    verify_observed_repository_owner,
)

from .analysis_authority import AnalysisPaused, authorize_analysis
from .api import run_response
from .auth import runner_api_view
from .native_services import lock_scope
from .secrets import analysis_source_credential
from .services import (
    RunConflict,
    append_evidence,
    lock_controller,
    owned_run,
    redact_payload,
    uuid_field,
    verify_active,
)

SOURCE_CHANGED = (
    "The upstream repository or base branch differs from the claimed revision."
)
SOURCE_UNAVAILABLE = "Fresh GitHub analysis source is unavailable."
SOURCE_RATE_LIMITED = "GitHub rate limited the analysis source request."
SOURCE_INCOMPLETE = "GitHub returned incomplete or inconsistent analysis source."
SOURCE_TOO_BIG = "The repository exceeds the supported analysis source limits."
SOURCE_EMPTY = "The pinned revision has no eligible Python application modules."
SOURCE_SECRET = "The analysis input contains protected credential material."
PROBE_INVALID = "A probe requires an eligible crash from the protected reviewer result."
MAX_TREE_BYTES = 4 * 1024 * 1024
MAX_TREE_ENTRIES = 20_000
MAX_METADATA_BYTES = 128 * 1024
TREE_MODES = {
    "tree": {"040000"},
    "commit": {"160000"},
    "blob": {"100644", "100755", "120000"},
}
REGULAR_MODES = {"100644", "100755"}
EXCLUDED_DIRECTORIES = {
    "__pycache__",
    "_vendor",
    "_vendored",
    "build",
    "dependencies",
    "deps",
    "dist",
    "fixture",
    "fixtures",
    "node_modules",
    "site-packages",
    "test",
    "testdata",
    "tests",
    "testing",
    "third-party",
    "third_party",
    "thirdparty",
    "vendor",
    "vendored",
    "vendors",
    "venv",
}


class AnalysisSourceInvalid(ValueError):
    """The current upstream input cannot support the requested analysis."""


def _locked_scope(runner, run_id, claim_token):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    verify_active(run, claim_token)
    return lock_scope(run, claim_token)


def _pinned_source(run):
    try:
        identity = validate_analysis_identity(run.configuration_snapshot["analysis"])
    except (KeyError, AnalysisContractError):
        raise RunConflict(
            "The active claim has no valid pinned analysis source."
        ) from None
    return identity, run.item.project.base_branch


@sensitive_variables()
def _branch_tip(read, upstream, identity, configured_branch, *, tree=False):
    repository = read(upstream, MAX_METADATA_BYTES)
    try:
        repo_id, owner_id = repository["id"], repository["owner"]["id"]
        verify_observed_repository_owner(
            repo_id, owner_id, identity["repository_id"], identity["owner_id"]
        )
        branch = configured_branch or repository["default_branch"]
    except (KeyError, TypeError):
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE) from None
    if (
        type(repo_id) is not int
        or type(owner_id) is not int
        or (repo_id, owner_id) != (identity["repository_id"], identity["owner_id"])
        or branch != identity["branch"]
    ):
        raise AnalysisSourceInvalid(SOURCE_CHANGED)

    ref = read(f"{upstream}/branches/{quote(branch, safe='')}", MAX_METADATA_BYTES)
    try:
        name, commit = ref["name"], ref["commit"]
        sha = commit["sha"]
        tree_sha = commit["commit"]["tree"]["sha"] if tree else None
    except (KeyError, TypeError):
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE) from None
    if name != branch or sha != identity["sha"]:
        raise AnalysisSourceInvalid(SOURCE_CHANGED)
    if tree and (not git_sha(tree_sha) or len(tree_sha) != len(sha)):
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
    return tree_sha


def _application_path(path):
    parts = path.casefold().split("/")
    name = parts[-1]
    return (
        path.endswith(".py")
        and not any(part.startswith(".") for part in parts)
        and not EXCLUDED_DIRECTORIES.intersection(parts[:-1])
        and not name.startswith("test_")
        and not name.endswith("_test.py")
        and name not in {"conftest.py", "setup.py", "test.py", "tests.py"}
    )


@sensitive_variables()
def _sample_tree(raw, tree_sha, day):
    if not isinstance(raw, dict) or raw.get("sha") != tree_sha:
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
    if raw.get("truncated") is True:
        raise AnalysisSourceInvalid(SOURCE_TOO_BIG)
    entries = raw.get("tree")
    if raw.get("truncated") is not False or not isinstance(entries, list):
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
    if len(entries) > MAX_TREE_ENTRIES:
        raise AnalysisSourceInvalid(SOURCE_TOO_BIG)

    candidates, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
        path, sha, kind, mode = (
            entry.get(key) for key in ("path", "sha", "type", "mode")
        )
        if (
            not isinstance(path, str)
            or not path
            or path in seen
            or not git_sha(sha)
            or len(sha) != len(tree_sha)
            or not isinstance(kind, str)
            or not isinstance(mode, str)
            or mode not in TREE_MODES.get(kind, ())
        ):
            raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
        seen.add(path)
        if kind != "blob":
            continue
        size = entry.get("size")
        if type(size) is not int or size < 0:
            raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
        if (
            mode not in REGULAR_MODES
            or not 0 < size <= MAX_ANALYSIS_BLOB
            or not _application_path(path)
        ):
            continue
        try:
            validate_analysis_path(path)
        except AnalysisContractError:
            continue
        candidates.append((path, sha, size))

    if not candidates:
        raise AnalysisSourceInvalid(SOURCE_EMPTY)
    candidates.sort()
    # Advance by the number of maximum-size files that always fit in one sample.
    stride = MAX_ANALYSIS_TOTAL // MAX_ANALYSIS_BLOB
    start = (date.fromisoformat(day).toordinal() * stride) % len(candidates)
    selected, total = [], 0
    for candidate in candidates[start:] + candidates[:start]:
        size = candidate[2]
        if total + size > MAX_ANALYSIS_TOTAL:
            break
        selected.append(candidate)
        total += size
        if len(selected) == MAX_ANALYSIS_FILES:
            break
    return sorted(selected)


@sensitive_variables()
def _read_blob(read, upstream, sha, size=None):
    raw = read(f"{upstream}/git/blobs/{sha}", 2 * MAX_ANALYSIS_BLOB + 8192)
    if not isinstance(raw, dict) or raw.get("sha") != sha:
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
    actual_size, encoded = raw.get("size"), raw.get("content")
    if (
        type(actual_size) is not int
        or not 0 < actual_size <= MAX_ANALYSIS_BLOB
        or (size is not None and size != actual_size)
        or raw.get("encoding") != "base64"
        or not isinstance(encoded, str)
    ):
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE)
    try:
        data = base64.b64decode(encoded.replace("\n", ""), validate=True)
        if len(data) != actual_size or blob_sha(data, len(sha)) != sha:
            raise ValueError
        content = data.decode("utf-8")
    except ValueError:
        raise AnalysisSourceInvalid(SOURCE_INCOMPLETE) from None
    if CREDENTIAL.search(content) or SOURCE_CREDENTIAL.search(content):
        raise AnalysisSourceInvalid(SOURCE_SECRET)
    return content


@sensitive_variables()
def _observe_github(identity, configured_branch, token, *, mode, subject_sha=None):
    # Leave time for the final authority check within the runner HTTP timeout.
    deadline = monotonic() + 11
    budget_exhausted = False

    @sensitive_variables()
    def read(path, max_bytes):
        nonlocal budget_exhausted
        remaining = deadline - monotonic()
        if remaining <= 0 or budget_exhausted:
            raise GitHubAPIError(SOURCE_UNAVAILABLE, rate_limited=budget_exhausted)
        value, headers = github_read(
            path,
            token,
            max_bytes=max_bytes,
            timeout=min(remaining, 3),
            deadline=deadline,
        )
        budget_exhausted = headers.get("x-ratelimit-remaining") == "0"
        if monotonic() >= deadline:
            raise GitHubAPIError(SOURCE_UNAVAILABLE, rate_limited=budget_exhausted)
        return value

    upstream = f"/repositories/{identity['repository_id']}"
    read_tree = mode == "source"
    tree_sha = _branch_tip(read, upstream, identity, configured_branch, tree=read_tree)
    if mode == "check":
        return None
    if read_tree:
        raw = read(f"{upstream}/git/trees/{tree_sha}?recursive=1", MAX_TREE_BYTES)
        files = [
            {"path": path, "sha": sha, "content": _read_blob(read, upstream, sha, size)}
            for path, sha, size in _sample_tree(raw, tree_sha, identity["day"])
        ]
        result = {"analysis": identity, "files": files}
    else:
        result = _read_blob(read, upstream, subject_sha)
    if (
        _branch_tip(read, upstream, identity, configured_branch, tree=read_tree)
        != tree_sha
    ):
        raise AnalysisSourceInvalid(SOURCE_CHANGED)
    return result


@sensitive_variables()
def _protected_probe(run, report, secrets):
    source = run.evidence.filter(
        operation_id=uuid5(run.pk, "analysis_input"), kind="analysis_input"
    ).first()
    agent = run.evidence.filter(kind="native_agent", payload__successful=True).first()
    if (
        source is None
        or agent is None
        or run.evidence.filter(kind="native_termination").exists()
    ):
        raise RunConflict(PROBE_INVALID)
    try:
        validated = validate_analysis_report(report, source.payload["files"])
    except AnalysisContractError:
        raise AnalysisSourceInvalid(PROBE_INVALID) from None
    finding = validated["finding"]
    if (
        finding is None
        or finding["kind"] != "crash"
        or finding["sensitive"]
        or finding["probe"] is None
    ):
        raise AnalysisSourceInvalid(PROBE_INVALID)
    if redact_payload(validated, secrets) != validated:
        raise AnalysisSourceInvalid(SOURCE_SECRET)
    report_digest = native_contract.digest(validated)
    source_digest = source.payload["source_digest"]
    receipt = agent.payload.get("receipt")
    if (
        agent.payload.get("report_digest") != report_digest
        or not isinstance(receipt, dict)
        or any(
            receipt.get(key) != source_digest
            for key in ("source_digest", "export_digest")
        )
    ):
        raise RunConflict(PROBE_INVALID)
    return source.payload["files"][finding["path"]]["sha"], report_digest


@sensitive_variables()
def _reject_selected(values, secrets):
    secrets = {secret.casefold() for secret in secrets if secret}
    for value in values:
        folded = value.casefold()
        if any(secret in folded for secret in secrets):
            raise AnalysisSourceInvalid(SOURCE_SECRET)


@sensitive_variables()
def _analysis_observation(
    runner, run_id, claim_token, *, mode, profile=None, report=None, request_secrets=()
):
    with transaction.atomic():
        run, document = _locked_scope(runner, run_id, claim_token)
        selected = analysis_source_credential(run, document)
        token = selected["material"]["secret"]
        identity, configured_branch = _pinned_source(run)
        expected_repository = repository_authority_state(run.item.project)
        secrets = selected_credential_values(
            snapshot_redaction_credential_ids(run.configuration_snapshot)
        )
        secrets.extend([token, *request_secrets])
        _reject_selected([identity["branch"]], secrets)
        if CREDENTIAL.search(identity["branch"]) or SOURCE_CREDENTIAL.search(
            identity["branch"]
        ):
            raise AnalysisSourceInvalid(SOURCE_SECRET)
        subject = None
        if mode == "probe":
            subject = _protected_probe(run, report, secrets)

    failure, observation, evidence = None, None, None
    try:
        observation = _observe_github(
            identity,
            configured_branch,
            token,
            mode=mode,
            subject_sha=subject[0] if subject else None,
        )
        if mode == "source":
            _reject_selected(
                (
                    file[key]
                    for file in observation["files"]
                    for key in ("path", "content")
                ),
                secrets,
            )
            evidence = {
                "source_digest": digest(analysis_source(observation)),
                "role_profile": profile,
                "files": analysis_files(observation),
            }
        elif subject is not None:
            _reject_selected([observation], secrets)
            evidence = {
                "source_digest": digest(probe_source(report, observation)),
                "report_digest": subject[1],
            }
    except GitHubResponseTooLarge:
        failure = AnalysisSourceInvalid(SOURCE_TOO_BIG)
    except RepositoryOwnerChanged as exc:
        failure = exc
    except AnalysisContractError:
        failure = AnalysisSourceInvalid(
            PROBE_INVALID if mode == "probe" else SOURCE_INCOMPLETE
        )
    except GitHubAPIError as exc:
        failure = (
            AnalysisSourceInvalid(SOURCE_RATE_LIMITED) if exc.rate_limited else exc
        )
    except AnalysisSourceInvalid as exc:
        failure = exc

    with transaction.atomic():
        current, document = _locked_scope(runner, run_id, claim_token)
        authorize_analysis(current, document)
        if _pinned_source(current) != (identity, configured_branch):
            raise RunConflict(
                "The pinned analysis source changed during the GitHub read."
            )
        if isinstance(failure, RepositoryOwnerChanged):
            revoke_observed_repository_owner(current.item.project, expected_repository)
            return {"eligible": False, "reason": SOURCE_CHANGED}
        if failure is not None:
            raise failure
        if mode == "check":
            return {"eligible": True}
        if mode == "probe":
            if _protected_probe(current, report, secrets) != subject:
                raise RunConflict(
                    "The protected reviewer result changed during the GitHub read."
                )
            append_evidence(
                current, uuid5(current.pk, "analysis_probe"), "analysis_probe", evidence
            )
            return {"eligible": True, "source_digest": evidence["source_digest"]}
        append_evidence(
            current, uuid5(current.pk, "analysis_input"), "analysis_input", evidence
        )
    return {
        "eligible": True,
        "source_digest": evidence["source_digest"],
        "bundle": observation,
    }


@sensitive_variables()
def verify_analysis_source(runner, run_id, claim_token):
    try:
        result = _analysis_observation(runner, run_id, claim_token, mode="check")
    except AnalysisSourceInvalid as exc:
        raise RunConflict(str(exc)) from None
    if not result["eligible"]:
        raise RunConflict(result["reason"])


@runner_api_view("POST")
@sensitive_variables()
def analysis_source_view(request, run_id):
    data = read_body(
        request, ["claim_token", "mode", "role_profile", "analysis_report"]
    )
    claim_token = uuid_field(data, "claim_token")
    mode = data.get("mode")
    expected = {"mode", "claim_token"}
    if mode == "source":
        expected.add("role_profile")
    elif mode == "probe":
        expected.add("analysis_report")
    if mode not in ("source", "check", "probe") or set(data) != expected:
        raise ValidationError(
            {
                "mode": "Use source with a qualified role, check, or probe with a protected report."
            }
        )
    profile = None
    if mode == "source":
        try:
            profile = validate_review_profile(data["role_profile"], analysis=True)
        except ValueError:
            raise ValidationError(
                {
                    "role_profile": "Analysis requires a worker qualified for private analysis."
                }
            ) from None

    @sensitive_variables()
    def operation():
        request_secrets = (
            request.headers["Authorization"].split()[1],
            request.headers.get("X-Vibearr-Controller-Secret", ""),
            str(claim_token),
        )
        try:
            result = _analysis_observation(
                request.runner_identity,
                run_id,
                claim_token,
                mode=mode,
                profile=profile,
                report=data.get("analysis_report"),
                request_secrets=request_secrets,
            )
        except AnalysisPaused as exc:
            return JsonResponse({"eligible": False, "code": exc.code})
        except AnalysisSourceInvalid as exc:
            return JsonResponse({"eligible": False, "reason": str(exc)})
        return JsonResponse(
            result, json_dumps_params={"separators": (",", ":"), "ensure_ascii": False}
        )

    return run_response(operation, github_error=SOURCE_UNAVAILABLE)
