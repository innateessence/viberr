"""Claim-scoped GitHub reads for private pull request reviews."""

import base64
import hashlib
import re
from time import monotonic
from urllib.parse import quote
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import selected_credential_values
from credentials.references import snapshot_credential_ids
from viberr_app.api import read_body
from viberr_runner.review_contract import (
    FILE_STATUSES,
    MAX_INCOMING_REVIEW_FILES,
    MAX_REVIEW_BLOB,
    MAX_REVIEW_BUNDLE,
    MAX_REVIEW_FILES,
    MAX_REVIEW_PATCH,
    PULL_FIELDS,
    ReviewContractError,
    blob_sha,
    git_sha,
    incoming_batches,
    review_lines,
    review_source,
    validate_review_identity,
    validate_review_path,
    validate_review_profile,
)
from work_queue.github import GitHubAPIError, GitHubResponseTooLarge, github_read
from work_queue.services import (
    RepositoryOwnerChanged,
    repository_authority_state,
    revoke_observed_repository_owner,
    verify_observed_repository_owner,
)

from .api import run_response
from .auth import runner_api_view
from .native_services import lock_scope
from .review_authority import authorize_review
from .secrets import review_source_credential
from .services import (
    RunConflict,
    append_evidence,
    lock_controller,
    owned_run,
    uuid_field,
    verify_active,
)

SOURCE_CHANGED = (
    "The pull request is closed, a draft, or differs from the claimed revision."
)
SOURCE_UNAVAILABLE = "Fresh GitHub review source is unavailable. Try again after GitHub access is restored."
SOURCE_INCOMPLETE = "GitHub returned an incomplete or inconsistent pull request diff."
SOURCE_TOO_BIG = "The pull request exceeds the supported private review source limits."
SOURCE_MODE = "Private reviews require regular text files with unchanged file modes."
INDEX_MODE = re.compile(r"index [0-9a-f]{4,64}\.\.[0-9a-f]{4,64}(?: ([0-7]{6}))?")


class ReviewSourceInvalid(ValueError):
    """The current upstream input cannot be reviewed completely."""


@sensitive_variables()
def _verify_file_modes(diff, files):
    if not isinstance(diff, str) or not diff.startswith("diff --git "):
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
    sections = diff.split("\ndiff --git ")
    if len(sections) != len(files):
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
    statuses = []
    for section in sections:
        header, hunk, _ = section.partition("\n@@ ")
        if not hunk:
            raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
        proofs = []
        for line in header.split("\n")[1:]:
            if line.startswith(("old mode", "new mode")):
                raise ReviewSourceInvalid(SOURCE_MODE)
            if line.startswith("new file mode "):
                proofs.append(("added", line.removeprefix("new file mode ")))
            elif line.startswith("deleted file mode "):
                proofs.append(("removed", line.removeprefix("deleted file mode ")))
            elif line.startswith("index "):
                index = INDEX_MODE.fullmatch(line)
                if index is None:
                    raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
                if index[1] is not None:
                    proofs.append(("existing", index[1]))
        if len(proofs) != 1:
            raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
        status, mode = proofs[0]
        if mode not in ("100644", "100755"):
            raise ReviewSourceInvalid(SOURCE_MODE)
        statuses.append(status)
    if sorted(statuses) != sorted(
        file["status"] if file["status"] in ("added", "removed") else "existing"
        for file in files
    ):
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)


def _locked_scope(runner, run_id, claim_token):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    verify_active(run, claim_token)
    return lock_scope(run, claim_token)


def _pinned_identity(run):
    try:
        saved = run.configuration_snapshot["review"]
        refs = saved["base_ref"], saved["head_ref"]
        if any(not isinstance(ref, str) or not 1 <= len(ref) <= 1024 for ref in refs):
            raise ValueError
        return validate_review_identity({key: saved[key] for key in PULL_FIELDS}), refs
    except (KeyError, TypeError, ValueError):
        raise RunConflict(
            "The active review has no valid pinned pull request identity."
        ) from None


def _read_pull(read, path, identity, refs):
    pull, _ = read(path, 256 * 1024)
    try:
        base = pull["base"]
        if (
            type(pull["number"]) is int
            and pull["number"] == identity["number"]
            and type(pull["id"]) is int
            and pull["id"] == identity["pull_id"]
        ):
            verify_observed_repository_owner(
                base["repo"]["id"],
                base["repo"]["owner"]["id"],
                identity["repository_id"],
                identity["repository_owner_id"],
            )
        if (
            pull["state"] != "open"
            or pull["draft"] is not False
            or pull["head"]["repo"] is None
        ):
            raise ReviewSourceInvalid(SOURCE_CHANGED)
        head = pull["head"]
        if (base["ref"], head["ref"]) != refs:
            raise ReviewSourceInvalid(SOURCE_CHANGED)
        observed = validate_review_identity(
            {
                "repository_id": base["repo"]["id"],
                "repository_owner_id": base["repo"]["owner"]["id"],
                "base_sha": base["sha"],
                "number": pull["number"],
                "pull_id": pull["id"],
                "head_repository_id": head["repo"]["id"],
                "head_owner_id": head["repo"]["owner"]["id"],
                "head_sha": head["sha"],
                "draft": pull["draft"],
            }
        )
    except ReviewSourceInvalid:
        raise
    except (KeyError, TypeError, ValueError):
        raise ReviewSourceInvalid(
            "GitHub returned an incomplete pull request identity."
        ) from None
    if observed != identity:
        raise ReviewSourceInvalid(SOURCE_CHANGED)
    return pull


def _line_counts(value, fields):
    counts = tuple(value.get(field) for field in fields)
    if any(type(count) is not int or count < 0 for count in counts):
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
    return counts


@sensitive_variables()
def _blob_content(raw, *, expected_sha=None, path=None):
    sha = raw.get("sha") if isinstance(raw, dict) else None
    if not git_sha(sha) or expected_sha is not None and sha != expected_sha:
        raise ReviewSourceInvalid("A changed file does not match the pinned Git blob.")
    if path is not None and (
        raw.get("type") != "file"
        or raw.get("path") != path
        or "submodule_git_url" in raw
    ):
        raise ReviewSourceInvalid(
            "A changed file is unavailable at the pinned comparison base."
        )
    size = raw.get("size")
    if type(size) is not int or not 0 <= size <= MAX_REVIEW_BLOB:
        raise ReviewSourceInvalid("A changed file exceeds the supported source size.")
    encoded = raw.get("content")
    if raw.get("encoding") != "base64" or not isinstance(encoded, str):
        raise ReviewSourceInvalid("A changed file is missing complete encoded source.")
    try:
        content = base64.b64decode(encoded.replace("\n", ""), validate=True)
        if len(content) != size:
            raise ValueError
        text = content.decode("utf-8")
    except (ValueError, UnicodeError):
        raise ReviewSourceInvalid(
            "A changed file is truncated or is not UTF-8 text."
        ) from None
    if blob_sha(content, len(sha)) != sha:
        raise ReviewSourceInvalid("A changed file differs from its verified Git blob.")
    return text


@sensitive_variables()
def _file_metadata(data):
    if not isinstance(data, dict) or data.get("status") not in FILE_STATUSES:
        raise ReviewSourceInvalid(
            "The pull request includes an unsupported changed-file type."
        )
    path = validate_review_path(data.get("filename"))
    status, patch, sha = data["status"], data.get("patch"), data.get("sha")
    if (
        not git_sha(sha)
        or not isinstance(patch, str)
        or not 0 < len(patch) <= MAX_REVIEW_PATCH
    ):
        raise ReviewSourceInvalid(
            "A changed file is missing a complete supported text patch."
        )
    previous_path = ""
    if status == "renamed":
        previous_path = validate_review_path(data.get("previous_filename"))
    elif "previous_filename" in data:
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
    additions, deletions, changes = _line_counts(
        data, ("additions", "deletions", "changes")
    )
    if not 0 < changes == additions + deletions <= MAX_REVIEW_PATCH:
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
    return {
        "path": path,
        "previous_path": previous_path,
        "status": status,
        "blob_sha": sha,
        "patch": patch,
        "additions": additions,
        "deletions": deletions,
    }


@sensitive_variables()
def _comparison_files(read, upstream, identity, count):
    # The first comparison page contains the file list, independent of commit pagination.
    path = (
        f"{upstream}/compare/{identity['base_sha']}...{identity['head_sha']}?per_page=1"
    )
    comparison, _ = read(path, MAX_REVIEW_BUNDLE)
    try:
        data = comparison["files"]
        total_commits = comparison["total_commits"]
        merge_base = comparison["merge_base_commit"]["sha"]
        if (
            comparison["base_commit"]["sha"] != identity["base_sha"]
            or not git_sha(merge_base)
            or type(total_commits) is not int
            or total_commits < 1
            or not isinstance(data, list)
            or len(data) != count
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE) from None
    files = [_file_metadata(file) for file in data]
    diff, _ = read(path, MAX_REVIEW_BUNDLE, diff=True)
    _verify_file_modes(diff, files)
    return files, merge_base


@sensitive_variables()
def _observe_github(identity, refs, token, *, bundle):
    # Leave time in the runner's 15-second request for HTTP and lock overhead.
    deadline = monotonic() + 11

    @sensitive_variables()
    def read(path, max_bytes, *, diff=False):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise GitHubAPIError(SOURCE_UNAVAILABLE)
        result = github_read(
            path,
            token,
            max_bytes=max_bytes,
            timeout=min(remaining, 3),
            deadline=deadline,
            diff=diff,
        )
        if monotonic() >= deadline:
            raise GitHubAPIError(SOURCE_UNAVAILABLE)
        return result

    upstream = f"/repositories/{identity['repository_id']}"
    pull_path = f"{upstream}/pulls/{identity['number']}"
    pull = _read_pull(read, pull_path, identity, refs)
    if not bundle:
        return None, {}
    stats = _line_counts(pull, ("changed_files", "additions", "deletions"))
    count, additions, deletions = stats
    if count == 0 or additions + deletions == 0:
        raise ReviewSourceInvalid(
            "The pull request has no changed text lines to review."
        )
    if count > MAX_INCOMING_REVIEW_FILES or additions + deletions > MAX_REVIEW_BUNDLE:
        raise ReviewSourceInvalid(SOURCE_TOO_BIG)
    files, merge_base = _comparison_files(read, upstream, identity, count)
    if len({file["path"] for file in files}) != count or (
        sum(file["additions"] for file in files),
        sum(file["deletions"] for file in files),
    ) != (additions, deletions):
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
    preimages = {}
    for file in files:
        status, path, sha = file["status"], file["path"], file["blob_sha"]
        limit = 2 * MAX_REVIEW_BLOB + 8192
        if status != "added":
            prior_path = file["previous_path"] or path
            encoded_path = quote(prior_path, safe="/")
            raw, _ = read(f"{upstream}/contents/{encoded_path}?ref={merge_base}", limit)
            prior = _blob_content(
                raw, path=prior_path, expected_sha=sha if status == "removed" else None
            )
            if status == "removed":
                file["content"] = prior
                continue
            preimages[path] = prior
        raw, _ = read(f"{upstream}/git/blobs/{sha}", limit)
        file["content"] = _blob_content(raw, expected_sha=sha)
    confirmed = _read_pull(read, pull_path, identity, refs)
    if _line_counts(confirmed, ("changed_files", "additions", "deletions")) != stats:
        raise ReviewSourceInvalid(SOURCE_INCOMPLETE)
    source = {"pull": identity, "files": sorted(files, key=lambda file: file["path"])}
    lines = review_lines(source, preimages=preimages, allow_batches=True)
    paths = {
        file["path"]: file["previous_path"] or file["path"]
        for file in files
        if lines[file["path"]]["side"] == "left"
    }
    anchors = {"lines": lines}
    if paths:
        anchors["preimage_links"] = {"merge_base_sha": merge_base, "paths": paths}
    return source, anchors


@sensitive_variables()
def _reject_source_secrets(run, bundle, request_secrets):
    secrets = selected_credential_values(
        snapshot_credential_ids(run.configuration_snapshot)
    )
    secrets.extend(request_secrets)
    for file in bundle["files"]:
        for key in ("path", "previous_path", "patch", "content"):
            text = file[key].casefold()
            if any(secret and secret.casefold() in text for secret in secrets):
                raise ReviewSourceInvalid(
                    "The pull request source contains protected credential material."
                )


@sensitive_variables()
def _review_observation(
    runner, run_id, claim_token, *, profile=None, request_secrets=()
):
    with transaction.atomic():
        run, document = _locked_scope(runner, run_id, claim_token)
        selected = review_source_credential(run, document)
        identity, refs = _pinned_identity(run)
        expected_repository = repository_authority_state(run.item.project)
    failure, bundle, evidence = None, None, None
    try:
        bundle, anchors = _observe_github(
            identity, refs, selected["material"]["secret"], bundle=profile is not None
        )
        if bundle is not None:
            source_digest = hashlib.sha256(review_source(bundle)).hexdigest()
            evidence = {
                "source_digest": source_digest,
                "role_profile": profile,
                **anchors,
            }
            if len(bundle["files"]) > MAX_REVIEW_FILES:
                evidence["batches"] = [
                    {
                        "number": number,
                        "digest": hashlib.sha256(review_source(batch)).hexdigest(),
                    }
                    for number, batch in enumerate(incoming_batches(bundle), 1)
                ]
    except GitHubResponseTooLarge:
        failure = ReviewSourceInvalid(SOURCE_TOO_BIG)
    except RepositoryOwnerChanged as exc:
        failure = exc
    except (ReviewSourceInvalid, ReviewContractError) as exc:
        failure = ReviewSourceInvalid(str(exc))
    except GitHubAPIError as exc:
        failure = exc
    with transaction.atomic():
        current, document = _locked_scope(runner, run_id, claim_token)
        authorize_review(current, document)
        if _pinned_identity(current) != (identity, refs):
            raise RunConflict(
                "The pinned review revision changed during the GitHub read."
            )
        if isinstance(failure, RepositoryOwnerChanged):
            revoke_observed_repository_owner(current.item.project, expected_repository)
            return {"eligible": False, "reason": SOURCE_CHANGED}
        if failure is not None:
            raise failure
        if bundle is None or evidence is None:
            return {"eligible": True}
        _reject_source_secrets(current, bundle, request_secrets)
        operation_id = uuid5(current.pk, "review_input")
        if "preimage_links" in evidence:
            legacy = {
                key: value for key, value in evidence.items() if key != "preimage_links"
            }
            if current.evidence.filter(
                operation_id=operation_id, kind="review_input", payload=legacy
            ).exists():
                evidence = legacy
        append_evidence(current, operation_id, "review_input", evidence)
    return {
        "eligible": True,
        "source_digest": evidence["source_digest"],
        "bundle": bundle,
    }


@sensitive_variables()
def verify_review_source(runner, run_id, claim_token):
    try:
        result = _review_observation(runner, run_id, claim_token)
    except ReviewSourceInvalid as exc:
        raise RunConflict(str(exc)) from None
    if not result["eligible"]:
        raise RunConflict(result["reason"])


@runner_api_view("POST")
@sensitive_variables()
def review_source_view(request, run_id):
    data = read_body(request, ["claim_token", "mode", "role_profile"])
    claim_token = uuid_field(data, "claim_token")
    mode = data.get("mode")
    expected = {"mode", "claim_token"}
    if mode == "bundle":
        expected.add("role_profile")
    if mode not in ("bundle", "check") or set(data) != expected:
        raise ValidationError(
            {
                "mode": "Use bundle with a qualified role profile, or check with the claim token."
            }
        )
    profile = None
    if mode == "bundle":
        try:
            profile = validate_review_profile(data["role_profile"])
        except ValueError as exc:
            raise ValidationError({"role_profile": str(exc)}) from None

    @sensitive_variables()
    def operation():
        _, bearer = request.headers["Authorization"].split()
        request_secrets = (
            bearer,
            request.headers.get("X-Viberr-Controller-Secret", ""),
            str(claim_token),
        )
        try:
            result = _review_observation(
                request.runner_identity,
                run_id,
                claim_token,
                profile=profile,
                request_secrets=request_secrets,
            )
        except ReviewSourceInvalid as exc:
            return JsonResponse({"eligible": False, "reason": str(exc)})
        except GitHubAPIError:
            return JsonResponse({"error": SOURCE_UNAVAILABLE}, status=503)
        return JsonResponse(result, json_dumps_params={"separators": (",", ":")})

    return run_response(operation)
