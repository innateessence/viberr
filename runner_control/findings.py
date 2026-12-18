"""Current private PR findings derived from protected review evidence."""

import re
from collections import defaultdict
from urllib.parse import quote
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Prefetch
from django.views.decorators.debug import sensitive_variables

from credentials.references import configuration_credential_ids, snapshot_credential_ids
from projects.models import Project
from projects.validators import normalize_repository_url
from vibearr_executor.contracts import canonical
from vibearr_runner.review_contract import (
    MAX_REVIEW_BLOB,
    MAX_REVIEW_FILES,
    MAX_REVIEW_REPORT,
    ReviewContractError,
    git_sha,
    validate_review_path,
    validate_review_report,
)
from work_queue.models import QueueItem
from work_queue.services import _owned_review_pulls, review_wait_reason

from .configuration import configuration_document
from .models import FindingDismissal, Run, RunEvidence, RunnerSettings
from .plan_presentation import (
    present_configuration_payload,
    project_presentation_configuration,
)
from .services import json_digest


FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def _completed_reviews(*, project_id=None, item_id=None):
    runs = Run.objects.filter(
        state=Run.State.COMPLETED,
        result_status=QueueItem.Status.SUCCEEDED,
        native_outcome="reviewed",
        finished_at__isnull=False,
        cancellation_requested_at__isnull=True,
        configuration_snapshot__execution_kind="native",
        configuration_snapshot__review=F("item__source_metadata"),
        source_snapshot=F("item__source_metadata"),
        item__source=QueueItem.Source.PULL,
        item__status=QueueItem.Status.SUCCEEDED,
        item__deleted_at__isnull=True,
        item__selection_error="",
        item__project__deleted_at__isnull=True,
        item__project__monitored=True,
        item__project__review_prs=True,
        item__project__sync_review_failed=False,
    )
    if project_id is not None:
        runs = runs.filter(item__project_id=project_id)
    if item_id is not None:
        runs = runs.filter(item_id=item_id)
    return (
        runs.select_related("item__project")
        .order_by("item_id", "-finished_at", "-created_at", "-pk")
        .distinct("item_id")
        .prefetch_related(
            Prefetch(
                "evidence",
                queryset=RunEvidence.objects.filter(
                    kind__in=("review_input", "review_report")
                ),
                to_attr="finding_evidence",
            ),
        )
    )


def _repository(run):
    item = run.item
    snapshot = run.configuration_snapshot
    policy = snapshot.get("source_policy")
    if (
        type(snapshot.get("project_id")) is not int
        or snapshot["project_id"] != item.project_id
        or not isinstance(policy, dict)
        or type(policy.get("repository_id")) is not int
        or type(policy.get("owner_id")) is not int
        or policy["repository_id"] != item.github_repository_id
        or policy["owner_id"] != item.project.github_owner_id
        or not isinstance(snapshot.get("effective", {}), dict)
    ):
        return ""
    try:
        repository = normalize_repository_url(snapshot.get("repository_url"))
        current = normalize_repository_url(item.project.repository_url)
    except ValidationError:
        return ""
    return repository.removesuffix(".git") if repository == current else ""


def _valid_ranges(ranges):
    if not isinstance(ranges, list) or not ranges:
        return False
    previous = -1
    for span in ranges:
        if (
            not isinstance(span, list)
            or len(span) != 2
            or any(type(line) is not int for line in span)
        ):
            return False
        start, end = span
        if not (max(1, previous + 2) <= start <= end <= MAX_REVIEW_BLOB):
            return False
        previous = end
    return True


def _validated_lines(payload):
    if not isinstance(payload, dict):
        raise ReviewContractError("Review input is unavailable.")
    lines = payload.get("lines")
    digest = payload.get("source_digest")
    if (
        not isinstance(digest, str)
        or FINGERPRINT.fullmatch(digest) is None
        or not isinstance(lines, dict)
        or not 1 <= len(lines) <= MAX_REVIEW_FILES
    ):
        raise ReviewContractError("Review input has invalid line anchors.")
    for path, binding in lines.items():
        validate_review_path(path)
        if (
            not isinstance(binding, dict)
            or set(binding) != {"side", "ranges"}
            or binding["side"] not in ("left", "right")
            or not _valid_ranges(binding["ranges"])
        ):
            raise ReviewContractError("Review input has invalid line anchors.")
    if len(canonical(lines)) >= MAX_REVIEW_REPORT:
        raise ReviewContractError(
            "Review input exceeds the supported line-anchor bounds."
        )
    return lines


def _preimage_locations(payload, lines):
    links = payload.get("preimage_links")
    if not isinstance(links, dict) or set(links) != {"merge_base_sha", "paths"}:
        return {}
    sha, paths = links["merge_base_sha"], links["paths"]
    if not git_sha(sha) or not isinstance(paths, dict) or len(paths) > MAX_REVIEW_FILES:
        return {}
    locations = {}
    for path, prior in paths.items():
        if path not in lines or lines[path]["side"] != "left":
            continue
        try:
            locations[path] = sha, validate_review_path(prior)
        except ReviewContractError:
            continue
    return locations


@sensitive_variables()
def _validated_review(run):
    inputs = [entry for entry in run.finding_evidence if entry.kind == "review_input"]
    reports = [entry for entry in run.finding_evidence if entry.kind == "review_report"]
    if (
        len(inputs) != 1
        or inputs[0].operation_id != uuid5(run.pk, "review_input")
        or len(reports) != 1
    ):
        raise ReviewContractError("Protected review evidence is unavailable.")
    lines = _validated_lines(inputs[0].payload)
    report = validate_review_report(reports[0].payload, lines)
    return report, lines, _preimage_locations(inputs[0].payload, lines)


def _finding_locations(report, lines, preimages, head_sha):
    for finding in report["findings"]:
        path = finding["path"]
        if lines[path]["side"] == "right":
            yield finding, head_sha, path
        elif path in preimages:
            sha, code_path = preimages[path]
            yield finding, sha, code_path


@sensitive_variables()
def _finding_fingerprint(finding):
    impact = " ".join(finding["impact"].casefold().split())
    evidence = " ".join(finding["evidence"].casefold().split())
    return json_digest([finding["path"], impact, evidence])


@sensitive_variables()
def _run_findings(run, repository, head_sha, dismissed):
    try:
        report, lines, preimages = _validated_review(run)
    except ReviewContractError:
        return []

    findings = {}
    for finding, sha, code_path in _finding_locations(
        report, lines, preimages, head_sha
    ):
        fingerprint = _finding_fingerprint(finding)
        if fingerprint in dismissed:
            continue
        if fingerprint in findings:
            findings[fingerprint]["sensitive"] |= finding["sensitive"]
            continue
        findings[fingerprint] = {
            **finding,
            "code_path": code_path,
            "code_url": f"{repository}/blob/{sha}/{quote(code_path)}#L{finding['line']}",
            "fingerprint": fingerprint,
        }
    return list(findings.values())


@sensitive_variables()
def _finding_group(run, owned, dismissed):
    item = run.item
    if review_wait_reason(item, owned=owned):
        return None
    repository = _repository(run)
    if not repository:
        return None
    url = f"{repository}/pull/{item.pull_number}"
    head_sha = item.source_metadata["head_sha"]
    findings = _run_findings(run, repository, head_sha, dismissed)
    if not findings:
        return None
    return {
        "project_id": item.project_id,
        "project_name": item.project.name,
        "run_id": run.pk,
        "number": item.pull_number,
        "url": url,
        "head_sha": head_sha,
        "findings": findings,
    }


@sensitive_variables()
def _redacted_group(group, safe):
    if safe.get("url") != group["url"] or safe.get("head_sha") != group["head_sha"]:
        return None
    shown = [
        entry
        for entry, original in zip(safe.get("findings", ()), group["findings"])
        if entry.keys() == original.keys()
        and all(
            entry[field] == original[field]
            for field in ("path", "code_path", "code_url", "fingerprint")
        )
    ]
    if not shown:
        return None
    return {
        **group,
        "project_name": safe.get("project_name", f"Project {group['project_id']}"),
        "findings": shown,
    }


@sensitive_variables()
def _redacted_groups(candidates):
    if not candidates:
        return []
    configuration = project_presentation_configuration(configuration_document())
    current_references = configuration_credential_ids(configuration)
    buckets = defaultdict(list)
    for run, group in candidates:
        references = (
            snapshot_credential_ids(run.configuration_snapshot) - current_references
        )
        buckets[frozenset(references)].append((run, group))
    groups = []
    for bucket in buckets.values():
        runs, originals = zip(*bucket)
        safe, _ = present_configuration_payload(
            configuration, list(originals), runs=runs
        )
        if safe is None:
            continue
        for original, redacted in zip(originals, safe):
            visible = _redacted_group(original, redacted)
            if visible is not None:
                groups.append(visible)
    return groups


@transaction.atomic
@sensitive_variables()
def _active_findings(*, project_id=None, item_id=None):
    runs = list(_completed_reviews(project_id=project_id, item_id=item_id))
    if not runs:
        return []
    pulls = defaultdict(list)
    for run in runs:
        pulls[run.item.github_repository_id].append(run.item.pull_number)
    owned = {
        repository_id: _owned_review_pulls(repository_id, numbers)
        for repository_id, numbers in pulls.items()
    }
    dismissed = defaultdict(set)
    for key, fingerprint in FindingDismissal.objects.filter(
        item_id__in=[run.item_id for run in runs]
    ).values_list("item_id", "fingerprint"):
        dismissed[key].add(fingerprint)
    candidates = []
    for run in runs:
        group = _finding_group(
            run, owned[run.item.github_repository_id], dismissed[run.item_id]
        )
        if group is not None:
            candidates.append((run, group))
    return sorted(
        _redacted_groups(candidates),
        key=lambda group: (
            group["project_name"].casefold(),
            group["project_id"],
            group["number"],
        ),
    )


def active_findings(*, project_id=None):
    """Return the current private findings grouped by project and pull request."""
    return _active_findings(project_id=project_id)


@transaction.atomic
def dismiss_finding(run_id, fingerprint):
    """Dismiss a finding only while this run is the current review for its item."""
    if not isinstance(fingerprint, str) or FINGERPRINT.fullmatch(fingerprint) is None:
        return False
    try:
        target = (
            Run.objects.filter(pk=run_id, item__isnull=False)
            .values_list("item__project_id", "item_id")
            .first()
        )
    except ValidationError:
        return False
    if target is None:
        return False
    project_id, item_id = target
    RunnerSettings.objects.select_for_update().get(pk=1)
    if not Project.objects.select_for_update().filter(pk=project_id).first():
        return False
    if (
        not QueueItem.objects.select_for_update()
        .filter(pk=item_id, project_id=project_id)
        .first()
    ):
        return False
    for group in _active_findings(item_id=item_id):
        if str(group["run_id"]) == str(run_id) and any(
            entry["fingerprint"] == fingerprint for entry in group["findings"]
        ):
            FindingDismissal.objects.get_or_create(
                item_id=item_id, fingerprint=fingerprint
            )
            return True
    return False
