"""Current private findings derived from protected run evidence."""

import re
from collections import defaultdict
from urllib.parse import quote
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Subquery
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential
from credentials.references import (
    configuration_credential_ids,
    snapshot_redaction_credential_ids,
)
from projects.models import Project
from projects.validators import normalize_repository_url
from viberr_executor.contracts import canonical
from viberr_runner.review_contract import (
    MAX_INCOMING_REVIEW_FILES,
    MAX_REVIEW_BLOB,
    MAX_REVIEW_REPORT,
    ReviewContractError,
    git_sha,
    validate_review_path,
    validate_review_report,
)
from work_queue.models import QueueItem
from work_queue.services import (
    _owned_review_pulls,
    analysis_wait_reason,
    review_wait_reason,
)

from .configuration import configuration_document
from .models import FindingDismissal, Run, RunEvidence, RunnerSettings
from .plan_presentation import (
    analysis_filing,
    analysis_identity,
    analysis_report,
    analysis_report_evidence,
    present_analysis_finding,
    present_configuration_payload,
    project_presentation_configuration,
    safe_analysis_filing,
)
from .services import json_digest


FINGERPRINT = re.compile(r"[0-9a-f]{64}")
MAX_ANALYSIS_REPORTS_PER_PROJECT = 10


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


def _completed_analysis(*, project_id=None, item_id=None):
    reports = RunEvidence.objects.filter(
        run_id=OuterRef("pk"),
        kind="analysis_report",
        payload__finding__kind__in=("crash", "optimization"),
    )
    runs = Run.objects.filter(
        Exists(reports),
        state=Run.State.COMPLETED,
        result_status=QueueItem.Status.SUCCEEDED,
        native_outcome="analyzed",
        finished_at__isnull=False,
        cancellation_requested_at__isnull=True,
        configuration_snapshot__execution_kind="native",
        configuration_snapshot__analysis__repository_id=F(
            "item__source_metadata__repository_id"
        ),
        configuration_snapshot__analysis__owner_id=F("item__source_metadata__owner_id"),
        configuration_snapshot__analysis__branch=F("item__source_metadata__branch"),
        configuration_snapshot__analysis__sha=F("item__source_metadata__sha"),
        item__source=QueueItem.Source.ANALYSIS,
        item__deleted_at__isnull=True,
        item__project__deleted_at__isnull=True,
        item__project__monitored=True,
        item__project__analyze_project=True,
    )
    if project_id is not None:
        runs = runs.filter(item__project_id=project_id)
    if item_id is not None:
        runs = runs.filter(item_id=item_id)
    runs = runs.annotate(
        verified_analysis=Exists(reports.filter(payload__verified=True))
    )
    latest = runs.filter(item_id=OuterRef("item_id")).order_by(
        "-verified_analysis", "-finished_at", "-pk"
    )
    return (
        runs.filter(
            pk__in=Subquery(latest.values("pk")[:MAX_ANALYSIS_REPORTS_PER_PROJECT])
        )
        .select_related("item__project")
        .order_by("item_id", "-verified_analysis", "-finished_at", "-pk")
        .prefetch_related(analysis_report_evidence())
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
        or not 1 <= len(lines) <= MAX_INCOMING_REVIEW_FILES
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
    if (
        not git_sha(sha)
        or not isinstance(paths, dict)
        or len(paths) > MAX_INCOMING_REVIEW_FILES
    ):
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
    source = inputs[0].payload
    lines = _validated_lines(source)
    report = validate_review_report(reports[0].payload, lines)
    return report, source, _preimage_locations(source, lines)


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
def analysis_prose_fingerprint(finding):
    """Identify a report by its path and normalized prose."""
    details = [
        " ".join(finding[key].casefold().split())
        for key in ("impact", "evidence", "expected")
    ]
    return json_digest([finding["kind"], finding["path"], *details])


@sensitive_variables()
def analysis_fingerprint(finding):
    """Identify the named calculation when available, using prose as a fallback."""
    probe = finding.get("probe")
    if finding["kind"] == "crash" and probe:
        return json_digest(
            [finding["kind"], finding["path"], probe["function"], probe["error"]]
        )
    return analysis_prose_fingerprint(finding)


@sensitive_variables()
def analysis_dismissal_fingerprints(finding, *, record=False):
    """Return dismissal lookups, or the fingerprints to persist on dismissal."""
    fingerprint = analysis_fingerprint(finding)
    if finding["kind"] != "crash":
        return (fingerprint,)
    prose = analysis_prose_fingerprint(finding)
    # A named dismissal's prose alias applies only to a report without a probe.
    prose_alias = json_digest(["analysis_prose_only", prose])
    if fingerprint == prose:
        return (prose,) if record else (prose, prose_alias)
    return (fingerprint, prose_alias if record else prose)


@sensitive_variables()
def _run_findings(run, repository, head_sha, dismissed):
    try:
        report, source, preimages = _validated_review(run)
        lines = source["lines"]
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
def _analysis_group(run, dismissed):
    item = run.item
    if analysis_wait_reason(item, check_schedule=False):
        return None
    identity = analysis_identity(run)
    if not identity or not _repository(run):
        return None
    report = analysis_report(run)
    if not report or report["finding"] is None:
        return None
    finding = report["finding"]
    fingerprint = analysis_fingerprint(finding)
    if dismissed.intersection(analysis_dismissal_fingerprints(finding)):
        return None
    return {
        "project_id": item.project_id,
        "project_name": item.project.name,
        "run_id": run.pk,
        "analysis": True,
        "filing": analysis_filing(run, identity),
        "prose_fingerprint": analysis_prose_fingerprint(finding),
        "dismissal_fingerprints": analysis_dismissal_fingerprints(finding, record=True),
        "branch": identity["branch"],
        "sha": identity["sha"],
        "findings": [
            {
                **present_analysis_finding(finding, report["verified"], identity),
                "fingerprint": fingerprint,
            }
        ],
    }


@sensitive_variables()
def _redacted_group(group, safe):
    identity_fields = (
        ("branch", "sha") if group.get("analysis") else ("url", "head_sha")
    )
    if any(safe.get(field) != group[field] for field in identity_fields):
        return None
    shown = [
        entry
        for entry, original in zip(safe.get("findings", ()), group["findings"])
        if entry.keys() == original.keys()
        and all(
            entry.get(field) == original.get(field)
            for field in ("path", "code_path", "code_url", "fingerprint")
        )
    ]
    if not shown:
        return None
    visible = {
        **group,
        "project_name": safe.get("project_name", f"Project {group['project_id']}"),
        "findings": shown,
    }
    if group.get("analysis"):
        visible["filing"] = safe_analysis_filing(group["filing"], safe.get("filing"))
    return visible


@sensitive_variables()
def _redacted_groups(candidates, *, read_only=False, configuration=None):
    if not candidates:
        return []
    if configuration is not None:
        configuration = project_presentation_configuration(configuration)
    elif read_only:
        references = Credential.all_objects.values_list("pk", flat=True).order_by()
        configuration = {"credentials": [{"id": pk} for pk in references]}
    else:
        configuration = project_presentation_configuration(configuration_document())
    current_references = configuration_credential_ids(configuration)
    buckets = defaultdict(list)
    for run, group in candidates:
        references = (
            snapshot_redaction_credential_ids(run.configuration_snapshot)
            - current_references
        )
        buckets[frozenset(references)].append((run, group))
    groups = {}
    for bucket in buckets.values():
        runs, originals = zip(*bucket)
        safe, _ = present_configuration_payload(
            configuration, list(originals), runs=runs, lock_credentials=not read_only
        )
        if safe is None:
            continue
        for original, redacted in zip(originals, safe):
            visible = _redacted_group(original, redacted)
            if visible is not None:
                groups[original["run_id"]] = visible
    return [groups[run.pk] for run, _ in candidates if run.pk in groups]


@transaction.atomic
@sensitive_variables()
def _active_findings(
    *, project_id=None, item_id=None, read_only=False, configuration=None
):
    runs = list(_completed_reviews(project_id=project_id, item_id=item_id))
    analysis_runs = list(_completed_analysis(project_id=project_id, item_id=item_id))
    if not runs and not analysis_runs:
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
        item_id__in={run.item_id for run in (*runs, *analysis_runs)}
    ).values_list("item_id", "fingerprint"):
        dismissed[key].add(fingerprint)
    candidates = []
    for run in runs:
        group = _finding_group(
            run, owned[run.item.github_repository_id], dismissed[run.item_id]
        )
        if group is not None:
            candidates.append((run, group))
    for run in analysis_runs:
        group = _analysis_group(run, dismissed[run.item_id])
        if group is not None:
            candidates.append((run, group))
    ordered = sorted(
        _redacted_groups(candidates, read_only=read_only, configuration=configuration),
        key=lambda group: (
            group["project_name"].casefold(),
            group["project_id"],
            group.get("number", 0),
            not group["findings"][0].get("verified", False),
        ),
    )
    named_prose = set()
    named_dismissals = defaultdict(set)
    for group in ordered:
        if not group.get("analysis"):
            continue
        fingerprint = group["findings"][0]["fingerprint"]
        prose = group["prose_fingerprint"]
        if fingerprint != prose:
            project_id = group["project_id"]
            named_prose.add((project_id, prose))
            named_dismissals[project_id, fingerprint].update(
                group["dismissal_fingerprints"]
            )
    seen = set()
    visible = []
    for group in ordered:
        if group.get("analysis"):
            key = (group["project_id"], group["findings"][0]["fingerprint"])
            if key in seen or key in named_prose:
                continue
            seen.add(key)
            if key in named_dismissals:
                group["dismissal_fingerprints"] = sorted(named_dismissals[key])
        visible.append(group)
    return visible


def active_findings(*, project_id=None, read_only=False, configuration=None):
    """Return current private findings grouped by project and reviewed source."""
    return _active_findings(
        project_id=project_id, read_only=read_only, configuration=configuration
    )


@transaction.atomic
def dismiss_finding(run_id, fingerprint):
    """Dismiss a finding while its report is visible in the active list."""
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
            for key in group.get("dismissal_fingerprints", (fingerprint,)):
                FindingDismissal.objects.get_or_create(item_id=item_id, fingerprint=key)
            return True
    return False
