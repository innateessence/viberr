"""Queue eligibility and ordering without queue mutations."""

import re
from collections import defaultdict
from datetime import UTC, datetime

from django.core.exceptions import ValidationError
from django.db.models import (
    BooleanField,
    Case,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.utils import timezone

from projects.models import ProjectMode, ValidationChecks
from projects.validators import validate_branch
from viberr_runner.analysis_contract import (
    AnalysisContractError,
    validate_analysis_identity,
)
from viberr_runner.native_contract import digest
from viberr_runner.triage import MAX_PREREQUISITES, triage_context

from .github import pull_revision
from .models import MergeEvidence, QueueItem
from .trial_scope import current_trial_scope, restrict_trial_items

ISSUE_MONITORING_DISABLED = "Project issue monitoring is disabled."
ISSUE_HOLD_LABELS = ("viberr:hold", "vibearr:hold")
ISSUE_AUTHOR_NOT_PERMITTED = "Issue author is not permitted."
READ_ONLY_SOURCES = (QueueItem.Source.PULL, QueueItem.Source.ANALYSIS)
REVIEW_WITHDRAWN = "Pull request is no longer eligible for review."
REVIEW_ID_FIELDS = (
    "repository_id",
    "repository_owner_id",
    "number",
    "pull_id",
    "head_repository_id",
    "head_owner_id",
)
REVIEW_PULL_FIELDS = (
    "repository_id",
    "repository_owner_id",
    "number",
    "pull_id",
    "base_ref",
    "base_sha",
    "head_repository_id",
    "head_owner_id",
    "head_ref",
    "head_sha",
    "draft",
)
ISSUE_LABEL_REASONS = (
    ({"duplicate"}, "Issue is labeled as a duplicate."),
    ({"question"}, "Issue is labeled as a question."),
    ({"design", "needs design", "needs-design"}, "Issue needs a design decision."),
)
TRIAGE_FAILED_REASON = "Issue assessment failed. Review the issue before retrying."
TRIAGE_STOPPED_REASON = (
    "Issue assessment was stopped. Review the issue before retrying."
)
ASSESSMENT_FIELDS = {
    "identity",
    "assessed_at",
    "input_digest",
    "recommendation",
    "reason",
    "question",
    "prerequisites",
}
READINESS_CHOICES = (
    ("awaiting_triage", "Awaiting triage"),
    ("waiting", "Waiting"),
    ("waiting_environment", "Waiting for environment"),
    ("needs_input", "Needs input"),
    ("skipped", "Skipped"),
    ("stale", "Stale"),
    ("ignored", "Ignored"),
    ("ready", "Ready"),
)
READINESS_LABELS = dict(READINESS_CHOICES)
HISTORY_LABELS = {
    "ready": "Recommended ready",
    "needs_input": "Requested input",
    "skipped": "Recommended skipping",
    "failed": "Assessment failed",
    "stopped": "Assessment stopped",
    "stale": "Assessment became stale",
    "reset": "Reset for assessment",
    "reassess": "Reassessment requested",
    "ignored": "Ignored by operator",
    "restored": "Restored by operator",
}
HISTORY_LIMIT = 5


def triage_identity(item):
    return {
        "repository_id": item.github_repository_id,
        "issue_id": item.github_issue_id,
        "number": item.issue_number,
        "revision": item.issue_revision,
        "assessment_version": item.assessment_version,
    }


def assessment_input_digest(issue, comments):
    source = triage_context(
        number=issue["number"],
        title=issue["title"],
        body=issue["body"],
        comments=comments,
        related=[],
    )
    del source["related"]
    return digest(source)


def valid_recommendation(value):
    if not isinstance(value, dict):
        return False
    recommendation = value.get("recommendation")
    reason = value.get("reason")
    question = value.get("question")
    prerequisites = value.get("prerequisites")
    if (
        recommendation not in ("ready", "needs_input", "skipped")
        or not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > 320
        or not isinstance(question, str)
        or len(question) > 320
        or not isinstance(prerequisites, list)
        or len(prerequisites) > MAX_PREREQUISITES
    ):
        return False
    seen = set()
    for claim in prerequisites:
        if not isinstance(claim, dict) or set(claim) != {"number", "evidence"}:
            return False
        number, evidence = claim["number"], claim["evidence"]
        if (
            type(number) is not int
            or not 0 < number < 2**63
            or number in seen
            or not isinstance(evidence, str)
            or not evidence.strip()
            or len(evidence) > 512
        ):
            return False
        seen.add(number)
    return bool(question.strip()) == (recommendation == "needs_input")


def assessment_timestamp(value):
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def readiness_history(item):
    history = item.assessment_history
    if not isinstance(history, list):
        return []
    return [
        {"event": row["event"], "at": row["at"]}
        for row in history[:HISTORY_LIMIT]
        if isinstance(row, dict)
        and isinstance(row.get("event"), str)
        and row["event"] in HISTORY_LABELS
        and assessment_timestamp(row.get("at"))
    ]


def valid_assessment(value):
    return (
        isinstance(value, dict)
        and set(value) == ASSESSMENT_FIELDS
        and isinstance(value["identity"], dict)
        and assessment_timestamp(value["assessed_at"])
        and isinstance(value["input_digest"], str)
        and re.fullmatch(r"[0-9a-f]{64}", value["input_digest"]) is not None
        and valid_recommendation(value)
    )


def current_assessment(item):
    value = item.assessment
    expected = triage_identity(item)
    return (
        value
        if valid_assessment(value)
        and value["identity"] == expected
        and all(
            type(value["identity"][key]) is type(field)
            for key, field in expected.items()
        )
        else None
    )


def assessment_matches_issue(item, receipt):
    if not isinstance(receipt, dict) or not isinstance(receipt.get("identity"), dict):
        return False
    identity = receipt["identity"]
    expected = triage_identity(item)
    return identity.keys() == expected.keys() and all(
        type(identity[key]) is type(value)
        and (identity[key] == value or key in ("revision", "assessment_version"))
        for key, value in expected.items()
    )


def terminal_assessment_event(item, receipt):
    if (
        assessment_matches_issue(item, receipt)
        and set(receipt) == {"identity", "assessed_at", "error"}
        and assessment_timestamp(receipt["assessed_at"])
    ):
        if receipt["error"] == TRIAGE_FAILED_REASON:
            return "failed"
        if receipt["error"] == TRIAGE_STOPPED_REASON:
            return "stopped"
    return ""


def assessment_state(item):
    value = item.assessment
    if value == {}:
        if item.claim_token and item.status == QueueItem.Status.QUEUED:
            return "awaiting_triage", "Issue assessment is in progress."
        return "awaiting_triage", "Awaiting issue assessment."
    if isinstance(value, dict):
        if value.get("ignored") is True:
            return "ignored", "Issue was ignored by an operator."
        if "identity" in value and value["identity"] != triage_identity(item):
            return "stale", "Issue changed since assessment."
        if current_assessment(item):
            return value["recommendation"], value["reason"]
        if value.get("error") == TRIAGE_STOPPED_REASON:
            return "needs_input", TRIAGE_STOPPED_REASON
    return "needs_input", TRIAGE_FAILED_REASON


def issue_dependencies(item):
    dependencies = item.dependencies
    assessment = current_assessment(item)
    if assessment:
        dependencies = (
            *dependencies,
            *(row["number"] for row in assessment["prerequisites"]),
        )
    return tuple(dict.fromkeys(dependencies))


def readiness_issue(item):
    return item.source == QueueItem.Source.GITHUB and not item.followup


def readiness_actions(item, *, blocked=False):
    if not readiness_issue(item):
        return ()
    state, _ = assessment_state(item)
    if state == "ignored" and (
        item.status in (QueueItem.Status.QUEUED, QueueItem.Status.CLOSED) or blocked
    ):
        return ("restore",)
    if (
        item.status != QueueItem.Status.QUEUED and not blocked
    ) or item.issue_state != QueueItem.IssueState.OPEN:
        return ()
    if state == "stale" and (not item.claim_token or blocked):
        return ("reset", "ignore")
    if (
        item.status == QueueItem.Status.QUEUED
        and not item.claim_token
        and state == "needs_input"
        and current_assessment(item)
    ):
        return ("reassess", "ignore")
    return ("ignore",)


def issue_priority(labels):
    if "viberr:priority-high" in labels or "vibearr:priority-high" in labels:
        return QueueItem.Priority.HIGH
    if "viberr:priority-low" in labels or "vibearr:priority-low" in labels:
        return QueueItem.Priority.LOW
    return QueueItem.Priority.NORMAL


def dependency_wait_reason(item, *, evidence=None, issues=None):
    direct = issue_dependencies(item)
    if not direct:
        return ""
    if evidence is None:
        evidence = set(
            MergeEvidence.objects.filter(
                repository_id=item.github_repository_id
            ).values_list("issue_number", flat=True)
        )
    if issues is None:
        issues = issue_dependency_rows(
            QueueItem.objects.filter(
                project_id=item.project_id,
                github_repository_id=item.github_repository_id,
            )
        )[(item.project_id, item.github_repository_id)]
    visited = set()
    pending = [(item.issue_number, ())]
    while pending:
        number, ancestors = pending.pop()
        if number in ancestors:
            return "Cyclic issue dependencies."
        if number in visited:
            continue
        visited.add(number)
        if number == item.issue_number:
            error, dependencies = item.selection_error, direct
        elif number in issues:
            error, dependencies = issues[number]
        else:
            return f"Missing dependency #{number}."
        if error:
            return error
        for dependency in dependencies:
            if dependency not in issues and dependency not in evidence:
                return f"Missing dependency #{dependency}."
            if dependency not in evidence:
                pending.append((dependency, (*ancestors, number)))
    unmet = [number for number in direct if number not in evidence]
    return f"Waiting for verified merge of #{unmet[0]}." if unmet else ""


def issue_dependency_rows(query):
    issues = defaultdict(dict)
    for item in (
        query.filter(source=QueueItem.Source.GITHUB)
        .only(
            "project_id",
            "github_repository_id",
            "github_issue_id",
            "issue_number",
            "issue_revision",
            "assessment_version",
            "assessment",
            "selection_error",
            "dependencies",
        )
        .iterator()
    ):
        issues[item.project_id, item.github_repository_id][item.issue_number] = (
            item.selection_error,
            issue_dependencies(item),
        )
    return issues


def issue_readiness(item, *, facts=None):
    state, reason = assessment_state(item)
    if state in ("stale", "ignored"):
        return state, reason
    if item.selection_error:
        return "needs_input", item.selection_error
    if state != "ready":
        return state, reason
    reason = dependency_wait_reason(item, **dependency_facts(item, facts))
    if reason:
        state = (
            "waiting"
            if reason.startswith("Waiting for verified merge")
            else "needs_input"
        )
        return state, reason
    return "ready", ""


def coding_attempts(item_ids):
    from runner_control.models import Run

    return (
        Run.objects.filter(item_id__in=item_ids)
        .filter(
            Q(configuration_snapshot__workflow__isnull=True)
            | ~Q(configuration_snapshot__workflow="triage")
        )
        .order_by("item_id", "-created_at", "-pk")
    )


class ClaimFacts:
    def __init__(self, items):
        from runner_control.models import RunEvidence

        projects = {item.project_id for item in items}
        repositories = {
            item.github_repository_id
            for item in items
            if item.source == QueueItem.Source.GITHUB
        }
        related = [
            item
            for item in items
            if item.source == QueueItem.Source.GITHUB and issue_dependencies(item)
        ]
        self.issues = issue_dependency_rows(
            QueueItem.objects.filter(
                project_id__in={item.project_id for item in related},
                github_repository_id__in={
                    item.github_repository_id for item in related
                },
            )
        )
        self.merges = defaultdict(set)
        for repository, number in MergeEvidence.objects.filter(
            repository_id__in=repositories
        ).values_list("repository_id", "issue_number"):
            self.merges[repository].add(number)
        self.active = set(
            QueueItem.objects.filter(
                source=QueueItem.Source.GITHUB,
                github_repository_id__in=repositories,
                status=QueueItem.Status.RUNNING,
            ).values_list("github_repository_id", "issue_number")
        )
        self.branches = {
            (project, branch): pk
            for project, branch, pk in QueueItem.all_objects.filter(
                project_id__in=projects
            )
            .exclude(branch_name="")
            .values_list("project_id", "branch_name", "pk")
        }
        self.verified = set()
        self.native = set()
        self.coding_snapshots = dict(
            coding_attempts([item.pk for item in items])
            .distinct("item_id")
            .values_list("item_id", "configuration_snapshot")
        )
        for item_id, kind, execution_kind in RunEvidence.objects.filter(
            run__item_id__in=[item.pk for item in items],
            kind__in=["verified_delivery", "native_delivery"],
        ).values_list("run__item_id", "kind", "payload__execution_kind"):
            if kind == "verified_delivery":
                self.verified.add(item_id)
            if kind == "native_delivery" or execution_kind == "native":
                self.native.add(item_id)


def dependency_facts(item, facts):
    if facts is None:
        return {}
    return {
        "evidence": facts.merges[item.github_repository_id],
        "issues": facts.issues[item.project_id, item.github_repository_id],
    }


def work_branch(item):
    if item.source in READ_ONLY_SOURCES:
        return ""
    if item.branch_name or item.requested_branch:
        return item.branch_name or item.requested_branch
    return (
        f"viberr/issue-{item.issue_number}"
        if item.source == QueueItem.Source.GITHUB
        else f"viberr/manual-{item.pk}"
    )


def branch_wait_reason(item, *, facts=None):
    branch = work_branch(item)
    if not branch:
        return ""
    try:
        validate_branch(branch)
    except ValidationError:
        return "Invalid work branch."
    project = item.project
    if branch in {project.base_branch, project.github_default_branch, "HEAD"}:
        return "Requested branch is the repository base branch."
    if item.source == QueueItem.Source.GITHUB and branch.startswith(
        ("viberr/manual-", "vibearr/manual-")
    ):
        return "Requested branch collides with the reserved manual work namespace."
    if facts is None:
        clash = (
            QueueItem.all_objects.filter(project=project, branch_name=branch)
            .exclude(pk=item.pk)
            .exists()
        )
    else:
        clash = facts.branches.get((project.pk, branch)) not in (None, item.pk)
    if clash:
        return "Requested branch collides with another work item."
    return ""


def issue_source_wait_reason(item, *, check_reconciliation=True):
    project = item.project
    if not project.issue_monitoring_enabled:
        return ISSUE_MONITORING_DISABLED
    if item.issue_state != QueueItem.IssueState.OPEN:
        return "Issue is closed."
    if any(label in item.issue_labels for label in ISSUE_HOLD_LABELS):
        return "Issue is held on GitHub."
    complete = (
        item.github_repository_id
        and item.github_issue_id
        and item.author_id
        and item.issue_created_at
        and item.issue_updated_at
        and item.issue_revision
        and project.github_owner_id
        and project.enabled_at
        and (project.base_branch or project.github_default_branch)
    )
    if not complete or item.github_repository_id != project.github_repository_id:
        return "Waiting for complete GitHub source context."
    if (
        check_reconciliation
        and project.sync_error
        and item.status != QueueItem.Status.RUNNING
    ):
        return "Waiting for successful GitHub reconciliation."
    permitted = project.permitted_author_ids or [project.github_owner_id]
    if item.author_id not in permitted:
        return ISSUE_AUTHOR_NOT_PERMITTED
    if not project.backfill_issues and item.issue_created_at < project.enabled_at:
        return "Historical issue; project backfill is disabled."
    return ""


def issue_coding_wait_reason(item, *, followup, facts=None, check_reconciliation=True):
    reason = issue_source_wait_reason(item, check_reconciliation=check_reconciliation)
    if reason:
        return reason
    if (item.result_url and not followup) or (
        item.issue_number in facts.merges[item.github_repository_id]
        if facts is not None
        else MergeEvidence.objects.filter(
            repository_id=item.github_repository_id, issue_number=item.issue_number
        ).exists()
    ):
        return "Issue already has delivery or merge evidence."
    if item.status == QueueItem.Status.QUEUED and not followup:
        from runner_control.models import RunEvidence

        verified = (
            item.pk in facts.verified
            if facts is not None
            else RunEvidence.objects.filter(
                run__item=item, kind="verified_delivery"
            ).exists()
        )
        if verified:
            return "Prior delivery requires reconciliation before another execution."
    if item.selection_error:
        return item.selection_error
    return branch_wait_reason(item, facts=facts)


def triage_wait_reason(
    item, *, claim_token=None, facts=None, check_reconciliation=True
):
    if (
        item.source != QueueItem.Source.GITHUB
        or item.status != QueueItem.Status.QUEUED
        or item.followup
    ):
        return "Issue is ineligible for assessment."
    if item.deleted_at or item.project.deleted_at:
        return "This work item or project was deleted."
    if item.project.mode not in (ProjectMode.PRIVATE, ProjectMode.CONTRIBUTE):
        return "Project mode does not allow issue assessment."
    if item.assessment != {}:
        return assessment_state(item)[1] or "Issue has already been assessed."
    if item.claim_token and str(item.claim_token) != str(claim_token):
        return "Issue assessment is in progress."
    if native_delivery_exists(item, facts=facts):
        return "Prior native delivery requires reconciliation before another execution."
    return issue_coding_wait_reason(
        item, followup=None, facts=facts, check_reconciliation=check_reconciliation
    ) or issue_work_wait_reason(item, facts=facts)


def coding_source_wait_reason(
    item, *, followup, check_issue_work, check_assessment, facts=None
):
    if item.source == QueueItem.Source.MANUAL:
        if followup and not item.project.issue_monitoring_enabled:
            return ISSUE_MONITORING_DISABLED
        return branch_wait_reason(item, facts=facts)
    reason = issue_coding_wait_reason(item, followup=followup, facts=facts)
    if reason:
        return reason
    if (
        check_assessment
        and not followup
        and (
            item.status == QueueItem.Status.QUEUED
            or "assessment" in item.source_snapshot
        )
    ):
        if item.status == QueueItem.Status.QUEUED and item.claim_token:
            return "Issue assessment is in progress."
        if item.status == QueueItem.Status.RUNNING:
            if item.issue_revision != item.source_snapshot.get("revision"):
                return "Issue instructions changed after claim; retry explicitly with refreshed context."
            if item.source_snapshot["assessment"] != current_assessment(item):
                return "Issue assessment changed after claim."
        state, reason = issue_readiness(item, facts=facts)
        if reason and state != "awaiting_triage":
            return reason
    else:
        reason = dependency_wait_reason(item, **dependency_facts(item, facts))
        if reason:
            return reason
    if check_issue_work is None:
        check_issue_work = item.status == QueueItem.Status.QUEUED
    if check_issue_work:
        return (
            issue_work_wait_reason(
                item,
                owned_pull=followup["pull_number"] if followup else None,
                facts=facts,
            )
            or reason
        )
    return reason


def issue_work_wait_reason(item, *, competing_pulls=None, owned_pull=None, facts=None):
    active = (
        (item.github_repository_id, item.issue_number) in facts.active
        if facts is not None
        else (
            QueueItem.objects.filter(
                github_repository_id=item.github_repository_id,
                issue_number=item.issue_number,
                status=QueueItem.Status.RUNNING,
            )
            .exclude(pk=item.pk)
            .exists()
        )
    )
    if active:
        return "This issue already has active work in Viberr."
    return issue_selection_wait_reason(
        item, competing_pulls=competing_pulls, owned_pull=owned_pull
    )


def issue_selection_wait_reason(
    item, *, competing_pulls=None, owned_pull=None, assigned=None
):
    labels = {label.strip().lower() for label in item.issue_labels}
    if labels & {"in progress", "in-progress"}:
        return "Issue is labeled as work in progress."
    if assigned is None:
        assigned = bool(item.source_metadata.get("assigned"))
    if assigned:
        return "Issue is already assigned on GitHub."
    for names, reason in ISSUE_LABEL_REASONS:
        if labels & names:
            return reason
    pulls = item.competing_pulls if competing_pulls is None else competing_pulls
    competing = next((number for number in pulls if number != owned_pull), None)
    if competing is not None:
        return f"Open pull request #{competing} already references this issue."
    return ""


def owned_review_pulls(repository_id, numbers):
    from runner_control.publication_services import publication_facts

    facts = (
        publication_facts()
        .filter(payload__workspace__repository_id=repository_id)
        .filter(
            Q(payload__pull_request__number__in=numbers)
            | Q(payload__delivery__pull_request__number__in=numbers)
        )
        .order_by()
        .values_list(
            "payload__pull_request__number", "payload__delivery__pull_request__number"
        )
    )
    return {native or verified for native, verified in facts}


def review_wait_reason(item, *, owned=None):
    project = item.project
    if item.deleted_at or project.deleted_at:
        return "This work item or project was deleted."
    if not project.review_monitoring_enabled:
        return "Project pull request review is disabled."
    if item.selection_error:
        return REVIEW_WITHDRAWN
    if project.sync_review_failed:
        return "Waiting for successful pull request reconciliation."
    pull = item.source_metadata
    if (
        not isinstance(pull, dict)
        or set(pull) != set(REVIEW_PULL_FIELDS)
        or pull["draft"] is not False
        or any(
            type(pull[key]) is not int or not 0 < pull[key] < 2**63
            for key in REVIEW_ID_FIELDS
        )
        or pull["repository_id"] != item.github_repository_id
        or pull["repository_id"] != project.github_repository_id
        or pull["repository_owner_id"] != project.github_owner_id
        or pull["number"] != item.pull_number
        or item.followup
        or (
            pull["head_repository_id"] == pull["repository_id"]
            and pull["head_owner_id"] != pull["repository_owner_id"]
        )
    ):
        return "Waiting for complete pull request source context."
    try:
        for side in ("base", "head"):
            pull_revision({"ref": pull[f"{side}_ref"], "sha": pull[f"{side}_sha"]})
    except (ValueError, ValidationError):
        return "Waiting for complete pull request source context."
    if owned is None:
        owned = owned_review_pulls(item.github_repository_id, [item.pull_number])
    return REVIEW_WITHDRAWN if item.pull_number in owned else ""


def analysis_revision_matches(project, revision):
    return (
        revision["repository_id"] == project.github_repository_id
        and revision["owner_id"] == project.github_owner_id
        and revision["branch"] == (project.base_branch or project.github_default_branch)
    )


def analysis_wait_reason(item, *, check_schedule=True, now=None):
    project = item.project
    if item.deleted_at or project.deleted_at:
        return "This work item or project was deleted."
    if not project.analysis_monitoring_enabled:
        return "Project analysis is disabled."
    if project.validation_profile != ValidationChecks.STDLIB:
        return "Project analysis requires the Python 3.12 unittest checks."
    if project.sync_analysis_failed:
        return "Waiting for successful base branch reconciliation."
    try:
        revision = validate_analysis_identity(item.source_metadata)
    except AnalysisContractError:
        return "Waiting for verified base branch source."
    if (
        not analysis_revision_matches(project, revision)
        or item.github_repository_id != revision["repository_id"]
        or item.followup
    ):
        return "Waiting for verified base branch source."
    if check_schedule and item.status == QueueItem.Status.QUEUED:
        today = (now or timezone.now()).astimezone(UTC).date()
        if item.analysis_last_claim_day and item.analysis_last_claim_day >= today:
            return "Waiting for the next scheduled project analysis."
        if revision["day"] != today.isoformat():
            return "Waiting for today's scheduled base branch reconciliation."
    return ""


def item_capacity_wait_reason(item, outstanding=None, *, followup_configuration=None):
    if item.source in READ_ONLY_SOURCES or not (
        item.followup or item.project.publish_prs
    ):
        return ""
    from runner_control.publication_services import capacity_wait_reason

    reason = capacity_wait_reason(item.project, outstanding)
    if not reason or not item.followup:
        return reason
    if (
        outstanding is not None
        and outstanding[item.project_id] > item.project.max_open_prs
    ):
        return reason

    from runner_control.followup_services import owned_followup_pull

    pull = owned_followup_pull(item, followup_configuration)
    return (
        capacity_wait_reason(item.project, outstanding, exempt_pull=pull)
        if pull
        else reason
    )


def claimable_items(
    *,
    source=None,
    native=False,
    project_ids=None,
    manual_only=False,
    review_project_ids=None,
    analysis_project_ids=None,
    followup_configurations=None,
    item_ids=None,
    include_triage=False,
    triage_project_ids=None,
    include_retained=False,
    environment_retry_ids=(),
):
    # Preview uses the same checks without the claim-only follow-up lock.
    from .services import source_wait_reason
    from runner_control.retained_selection import requested_fixes

    coding = ~Q(source__in=READ_ONLY_SOURCES)
    if not native or manual_only:
        coding &= Q(followup={})
    if manual_only:
        coding &= Q(source=QueueItem.Source.MANUAL)
    if native:
        read_only_projects = Q(project__review_prs=True) | Q(
            project__analyze_project=True
        )
        coding &= ~(read_only_projects & Q(project__fix_issues=False))
    if project_ids is not None:
        coding &= Q(project_id__in=project_ids)
    selection = coding
    if native and review_project_ids:
        selection |= Q(source=QueueItem.Source.PULL, project_id__in=review_project_ids)
    if native and analysis_project_ids:
        selection |= Q(
            source=QueueItem.Source.ANALYSIS, project_id__in=analysis_project_ids
        )
    if include_triage and not manual_only:
        triage = Q(source=QueueItem.Source.GITHUB, followup={})
        ids = triage_project_ids if triage_project_ids is not None else project_ids
        if ids is not None:
            triage &= Q(project_id__in=ids)
        selection |= triage
    available = Q(status=QueueItem.Status.QUEUED)
    if environment_retry_ids:
        available |= Q(status=QueueItem.Status.FAILED, pk__in=environment_retry_ids)
    queued = QueueItem.objects.filter(selection, available).select_related("project")
    queued = restrict_trial_items(queued, current_trial_scope())
    if not include_retained:
        queued = queued.exclude(
            pk__in=requested_fixes(without_followup=True).values("original__item_id")
        )
    if source is not None:
        queued = queued.filter(source=source)
    if item_ids is not None:
        queued = queued.filter(pk__in=item_ids)
    items = list(queued)
    reviews = [item for item in items if item.source == QueueItem.Source.PULL]
    scans = [item for item in items if item.source == QueueItem.Source.ANALYSIS]
    items = [item for item in items if item.source not in READ_ONLY_SOURCES]
    facts = ClaimFacts(items)
    outstanding = None
    if native:
        from runner_control.publication_services import outstanding_project_counts

        outstanding = outstanding_project_counts(
            item.project for item in items if item.followup or item.project.publish_prs
        )
    eligible_ids = []
    triage_ids = []
    retained_ids = (
        set(
            requested_fixes()
            .filter(original__item_id__in=[item.pk for item in items])
            .values_list("original__item_id", flat=True)
        )
        if include_retained
        else set()
    )
    for item in items:
        if (
            include_triage
            and item.pk not in retained_ids
            and not manual_only
            and (triage_project_ids is None or item.project_id in triage_project_ids)
            and item.source == QueueItem.Source.GITHUB
            and item.assessment == {}
            and not triage_wait_reason(item, facts=facts)
            and not item_capacity_wait_reason(item, outstanding)
        ):
            triage_ids.append(item.pk)
            continue
        if project_ids is not None and item.project_id not in project_ids:
            continue
        configurations = (
            followup_configurations.get(item.project_id, ())
            if item.followup and followup_configurations is not None
            else (None,)
        )
        if any(
            (
                not native
                or not item_capacity_wait_reason(
                    item, outstanding, followup_configuration=configuration
                )
            )
            and not source_wait_reason(
                item, followup_configuration=configuration, facts=facts
            )
            for configuration in configurations
        ):
            eligible_ids.append(item.pk)
    eligible_ids.extend(item.pk for item in scans if not analysis_wait_reason(item))
    reviews_by_repository = {}
    for item in reviews:
        reviews_by_repository.setdefault(item.github_repository_id, []).append(
            item.pull_number
        )
    owned = {
        repo: owned_review_pulls(repo, numbers)
        for repo, numbers in reviews_by_repository.items()
    }
    eligible_ids.extend(
        item.pk
        for item in reviews
        if not review_wait_reason(item, owned=owned[item.github_repository_id])
    )
    needs_triage = (
        Case(
            When(pk__in=triage_ids, then=True),
            default=False,
            output_field=BooleanField(),
        )
        if triage_ids
        else Value(False)
    )
    eligible = queued.filter(pk__in=eligible_ids + triage_ids).annotate(
        needs_triage=needs_triage
    )
    return _order_candidates(eligible, native=native, has_triage=bool(triage_ids))


def _order_candidates(eligible, *, native, has_triage=False):
    priority = Case(
        When(priority=QueueItem.Priority.HIGH, then=0),
        When(priority=QueueItem.Priority.NORMAL, then=1),
        default=2,
        output_field=IntegerField(),
    )
    triage_order = ("needs_triage",) if has_triage else ()
    if not native:
        return eligible.order_by(*triage_order, priority, "created_at", "pk")

    from runner_control.models import Run

    last_claim = (
        Run.objects.filter(item__project_id=OuterRef("project_id"))
        .exclude(state=Run.State.EMPTY)
        .filter(
            Q(configuration_snapshot__workflow__isnull=True)
            | ~Q(configuration_snapshot__workflow="triage")
        )
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    followup = Case(When(followup={}, then=1), default=0, output_field=IntegerField())
    return eligible.alias(last_project_claim=Subquery(last_claim)).order_by(
        *triage_order,
        priority,
        followup,
        F("last_project_claim").asc(nulls_first=True),
        "created_at",
        "pk",
    )


def native_delivery_exists(item, *, facts=None):
    from runner_control.models import RunEvidence

    if facts is not None:
        return item.pk in facts.native
    return (
        RunEvidence.objects.filter(run__item_id=item.pk)
        .filter(
            Q(kind="native_delivery")
            | Q(kind="verified_delivery", payload__execution_kind="native")
        )
        .exists()
    )
