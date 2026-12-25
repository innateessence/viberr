"""Queue eligibility and ordering without queue mutations."""

from datetime import UTC

from django.core.exceptions import ValidationError
from django.db.models import Case, F, IntegerField, OuterRef, Q, Subquery, When
from django.utils import timezone

from projects.models import ValidationChecks
from projects.validators import validate_branch
from viberr_runner.analysis_contract import (
    AnalysisContractError,
    validate_analysis_identity,
)

from .github import pull_revision
from .models import MergeEvidence, QueueItem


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


def issue_priority(labels):
    if "viberr:priority-high" in labels or "vibearr:priority-high" in labels:
        return QueueItem.Priority.HIGH
    if "viberr:priority-low" in labels or "vibearr:priority-low" in labels:
        return QueueItem.Priority.LOW
    return QueueItem.Priority.NORMAL


def dependency_wait_reason(item, *, evidence=None, issues=None):
    if not item.dependencies:
        return ""
    if evidence is None:
        evidence = set(
            MergeEvidence.objects.filter(
                repository_id=item.github_repository_id
            ).values_list("issue_number", flat=True)
        )
    if issues is None:
        issues = {
            number: (error, dependencies)
            for number, error, dependencies in QueueItem.objects.filter(
                project=item.project, github_repository_id=item.github_repository_id
            ).values_list("issue_number", "selection_error", "dependencies")
        }
    visited = set()
    pending = [(item.issue_number, ())]
    while pending:
        number, ancestors = pending.pop()
        if number in ancestors:
            return "Cyclic issue dependencies."
        if number in visited:
            continue
        visited.add(number)
        if number not in issues:
            return f"Missing dependency #{number}."
        error, dependencies = issues[number]
        if error:
            return error
        for dependency in dependencies:
            if dependency not in issues and dependency not in evidence:
                return f"Missing dependency #{dependency}."
            if dependency not in evidence:
                pending.append((dependency, (*ancestors, number)))
    unmet = [number for number in item.dependencies if number not in evidence]
    return f"Waiting for verified merge of #{unmet[0]}." if unmet else ""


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


def branch_wait_reason(item):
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
    others = (
        QueueItem.all_objects.filter(project=project)
        .exclude(pk=item.pk)
        .exclude(branch_name="")
    )
    if others.filter(branch_name=branch).exists():
        return "Requested branch collides with another work item."
    return ""


def issue_source_wait_reason(item):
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
    if project.sync_error and item.status != QueueItem.Status.RUNNING:
        return "Waiting for successful GitHub reconciliation."
    permitted = project.permitted_author_ids or [project.github_owner_id]
    if item.author_id not in permitted:
        return ISSUE_AUTHOR_NOT_PERMITTED
    if not project.backfill_issues and item.issue_created_at < project.enabled_at:
        return "Historical issue; project backfill is disabled."
    return ""


def coding_source_wait_reason(item, *, followup, check_issue_work):
    project = item.project
    if item.source == QueueItem.Source.MANUAL:
        if followup and not project.issue_monitoring_enabled:
            return ISSUE_MONITORING_DISABLED
        return branch_wait_reason(item)
    reason = issue_source_wait_reason(item)
    if reason:
        return reason
    if (item.result_url and not followup) or MergeEvidence.objects.filter(
        repository_id=item.github_repository_id, issue_number=item.issue_number
    ).exists():
        return "Issue already has delivery or merge evidence."
    if item.status == QueueItem.Status.QUEUED and not followup:
        from runner_control.models import RunEvidence

        if RunEvidence.objects.filter(
            run__item=item, kind="verified_delivery"
        ).exists():
            return "Prior delivery requires reconciliation before another execution."
    if item.selection_error:
        return item.selection_error
    reason = branch_wait_reason(item) or dependency_wait_reason(item)
    if reason:
        return reason
    if check_issue_work is None:
        check_issue_work = item.status == QueueItem.Status.QUEUED
    if not check_issue_work:
        return ""
    return issue_work_wait_reason(
        item, owned_pull=followup["pull_number"] if followup else None
    )


def issue_work_wait_reason(item, *, competing_pulls=None, owned_pull=None):
    if (
        QueueItem.objects.filter(
            github_repository_id=item.github_repository_id,
            issue_number=item.issue_number,
            status=QueueItem.Status.RUNNING,
        )
        .exclude(pk=item.pk)
        .exists()
    ):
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
):
    # Preview uses the same checks without the claim-only follow-up lock.
    from .services import source_wait_reason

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
    queued = QueueItem.objects.filter(
        selection, status=QueueItem.Status.QUEUED
    ).select_related("project")
    if source is not None:
        queued = queued.filter(source=source)
    if item_ids is not None:
        queued = queued.filter(pk__in=item_ids)
    items = list(queued)
    reviews = [item for item in items if item.source == QueueItem.Source.PULL]
    scans = [item for item in items if item.source == QueueItem.Source.ANALYSIS]
    items = [item for item in items if item.source not in READ_ONLY_SOURCES]
    outstanding = None
    if native:
        from runner_control.publication_services import outstanding_project_counts

        outstanding = outstanding_project_counts(
            item.project for item in items if item.followup or item.project.publish_prs
        )
    eligible_ids = []
    for item in items:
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
            and not source_wait_reason(item, followup_configuration=configuration)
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
    return _order_candidates(queued.filter(pk__in=eligible_ids), native=native)


def _order_candidates(eligible, *, native):
    priority = Case(
        When(priority=QueueItem.Priority.HIGH, then=0),
        When(priority=QueueItem.Priority.NORMAL, then=1),
        default=2,
        output_field=IntegerField(),
    )
    if not native:
        return eligible.order_by(priority, "created_at", "pk")

    from runner_control.models import Run

    last_claim = (
        Run.objects.filter(item__project_id=OuterRef("project_id"))
        .exclude(state=Run.State.EMPTY)
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    followup = Case(When(followup={}, then=1), default=0, output_field=IntegerField())
    return eligible.alias(last_project_claim=Subquery(last_claim)).order_by(
        priority,
        followup,
        F("last_project_claim").asc(nulls_first=True),
        "created_at",
        "pk",
    )


def native_delivery_exists(item):
    from runner_control.models import RunEvidence

    return (
        RunEvidence.objects.filter(run__item_id=item.pk)
        .filter(
            Q(kind="native_delivery")
            | Q(kind="verified_delivery", payload__execution_kind="native")
        )
        .exists()
    )
