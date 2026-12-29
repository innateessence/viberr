from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Subquery, When
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Coalesce
from django.urls import reverse

from runner_control.models import Run, RunEvidence
from runner_control.plan_presentation import (
    AUTOMATIC_OUTCOME_LABELS,
    NO_ENABLED_RUNNER,
    analysis_queue_project_ids,
    gate_wait_reason,
    queued_gate_wait_reason,
    review_queue_project_ids,
)
from runner_control.publication_services import (
    capacity_wait_reason,
    outstanding_project_pulls,
)
from runner_control.services import (
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
)
from work_queue.decisions import (
    dependency_wait_reason,
    issue_dependencies,
    issue_dependency_rows,
    issue_readiness,
)
from work_queue.models import IssueDecision, MergeEvidence, QueueItem
from work_queue.services import (
    ISSUE_AUTHOR_NOT_PERMITTED,
    ISSUE_HOLD_LABELS,
    REVIEW_WAIT_REASON,
    REVIEW_WITHDRAWN,
    analysis_wait_reason,
    issue_selection_wait_reason,
    issue_source_wait_reason,
)

from .models import Project, ProjectMode, ValidationChecks
from .validators import normalize_repository_url


WORKFLOW_OPTIONS = (
    ("", "All workflows"),
    ("fix", "Fix issues"),
    ("review", "Review PRs"),
    ("analyze", "Analyze project"),
)
VIEW_OPTIONS = (
    ("", "All projects"),
    ("attention", "Needs attention"),
    ("waiting", "Waiting"),
    ("paused", "Paused"),
    ("prs", "Outstanding PRs"),
    ("findings", "Active findings"),
)
WORKFLOW_FIELDS = {
    "fix": "fix_issues",
    "review": "review_prs",
    "analyze": "analyze_project",
}
VIEW_FIELDS = {
    "attention": "needs_attention",
    "prs": "outstanding_count",
    "findings": "finding_count",
}
AWAITING_ASSESSMENT = "A queued issue is awaiting assessment. See Queue."
ISSUE_READINESS_WAITS = {
    "awaiting_triage": (AWAITING_ASSESSMENT, False),
    "waiting": ("A queued issue is waiting on dependencies. See Queue.", False),
    "needs_input": ("A queued issue needs selection review. See Queue.", True),
    "stale": ("A queued issue changed since assessment. See Queue.", True),
    "skipped": ("A queued issue was skipped during assessment. See Queue.", False),
    "ignored": ("A queued issue was ignored. See Queue.", False),
}
# These supervisor statuses describe a create request that may have reached GitHub.
PULL_RECONCILIATION_WAITS = (
    "PR creation outcome requires lookup of the same branch and commit.",
    "Retain the original PR publication and reconcile its outcome before retrying.",
    "PR creation outcome is unknown; cancellation retains its claim and slot.",
)
PULL_RECONCILIATION_WAIT = Q(
    stage=Run.Stage.WAITING,
    configuration_snapshot__execution_kind="native",
    native_status__stage=Run.Stage.WAITING,
    native_status__validation_status="passed",
    wait_reason__in=PULL_RECONCILIATION_WAITS,
)


@dataclass(frozen=True)
class ProjectFilters:
    search: str
    workflow: str
    view: str

    @classmethod
    def from_query(cls, params):
        def value(key):
            values = params.getlist(key)
            if len(values) != 1:
                return ""
            return values[0].strip()

        search = value("search")
        if len(search) > 200 or any(not char.isprintable() for char in search):
            search = ""
        workflow = value("workflow")
        view = value("view")
        return cls(
            search,
            workflow if workflow in dict(WORKFLOW_OPTIONS) else "",
            view if view in dict(VIEW_OPTIONS) else "",
        )

    def query_string(self):
        return urlencode(
            {
                key: value
                for key, value in (
                    ("search", self.search),
                    ("workflow", self.workflow),
                    ("view", self.view),
                )
                if value
            }
        )

    def includes(self, row):
        term = self.search.casefold()
        if term and not any(
            term in text.casefold()
            for text in (row.name, row.repository_url, row.fork_url)
        ):
            return False
        if self.workflow and not getattr(row, WORKFLOW_FIELDS[self.workflow]):
            return False
        if self.view == "paused":
            return not row.monitored
        if self.view == "waiting":
            return bool(row.wait_reason or row.analysis_sync_wait or row.sync_error)
        return not self.view or bool(getattr(row, VIEW_FIELDS[self.view]))


def uncertain_publication(runs):
    # Only the trusted publication workflows can write these receipt kinds.
    uncertain = Q()
    for source, dispatch_kind, result_kind in (
        (QueueItem.Source.PULL, REVIEW_FEEDBACK_DISPATCH, REVIEW_FEEDBACK_RESULT),
        (QueueItem.Source.ANALYSIS, ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT),
    ):
        evidence = RunEvidence.objects.filter(run_id=OuterRef("pk"))
        result = evidence.filter(kind=result_kind)
        uncertain |= Q(item__source=source) & (
            Exists(result.filter(payload__outcome="unknown"))
            | (Exists(evidence.filter(kind=dispatch_kind)) & ~Exists(result))
        )
    return runs.filter(uncertain, state=Run.State.COMPLETED)


def overview_projects():
    items = QueueItem.objects.filter(project_id=OuterRef("pk"))
    queued = items.filter(status=QueueItem.Status.QUEUED)
    issues = queued.filter(
        source=QueueItem.Source.GITHUB, issue_state=QueueItem.IssueState.OPEN
    )
    reviews = queued.filter(source=QueueItem.Source.PULL)
    runs = Run.objects.filter(
        item__project_id=OuterRef("pk"),
        item__deleted_at__isnull=True,
        state__in=(Run.State.ACTIVE, Run.State.COMPLETED, Run.State.OBSOLETE),
    )
    latest_run = runs.annotate(
        activity_at=Case(
            When(state=Run.State.COMPLETED, then=Coalesce("finished_at", "updated_at")),
            default=F("updated_at"),
        )
    ).order_by("-activity_at", "-pk")
    decisions = IssueDecision.objects.filter(
        item__project_id=OuterRef("pk"), item__deleted_at__isnull=True
    ).order_by("-created_at", "-pk")
    return (
        Project.objects.select_related("credential")
        .defer("credential__encrypted_payload")
        .annotate(
            pending_count=Count(
                "items",
                filter=Q(
                    items__status=QueueItem.Status.QUEUED,
                    items__deleted_at__isnull=True,
                ),
            ),
            pending_manual=Exists(queued.filter(source=QueueItem.Source.MANUAL)),
            pending_manual_coding=Exists(
                queued.filter(source=QueueItem.Source.MANUAL, followup={})
            ),
            pending_issue_coding=Exists(issues.filter(followup={})),
            pending_issues=Exists(issues),
            pending_review=Exists(reviews),
            pending_review_unwithdrawn=Exists(reviews.filter(selection_error="")),
            pending_analysis_id=Subquery(
                queued.filter(source=QueueItem.Source.ANALYSIS)
                .order_by()
                .values("pk")[:1]
            ),
            issue_on_hold=Exists(
                issues.filter(
                    Q(issue_labels__contains=[ISSUE_HOLD_LABELS[0]])
                    | Q(issue_labels__contains=[ISSUE_HOLD_LABELS[1]])
                )
            ),
            failed_work=Exists(items.filter(status=QueueItem.Status.FAILED)),
            uncertain_post=Subquery(
                uncertain_publication(runs)
                .order_by("-created_at", "-pk")
                .values("pk")[:1]
            ),
            active_run_id=Subquery(
                runs.filter(active_slot=1).order_by().values("pk")[:1]
            ),
            latest_run_id=Subquery(latest_run.values("pk")[:1]),
            latest_decision_id=Subquery(decisions.values("pk")[:1]),
            latest_decision_at=Subquery(decisions.values("created_at")[:1]),
        )
    )


def _activity(project, run):
    if run is not None:
        at = (
            run.finished_at
            if run.state == Run.State.COMPLETED and run.finished_at
            else run.updated_at
        )
        if project.latest_decision_at is None or at >= project.latest_decision_at:
            workflow = {
                QueueItem.Source.PULL: "PR review",
                QueueItem.Source.ANALYSIS: "Project analysis",
                QueueItem.Source.GITHUB: "Issue work",
                QueueItem.Source.MANUAL: "Manual work",
            }.get(run.item.source, "Work")
            number = (
                run.item.pull_number
                if run.item.source == QueueItem.Source.PULL
                else (
                    run.item.issue_number
                    if run.item.source == QueueItem.Source.GITHUB
                    else None
                )
            )
            if number and number > 0:
                workflow = (
                    f"PR #{number} review"
                    if run.item.source == QueueItem.Source.PULL
                    else f"Issue #{number}"
                )
            if run.is_issue_assessment:
                workflow = (
                    f"Issue #{number} assessment" if number else "Issue assessment"
                )
            if run.state == Run.State.ACTIVE:
                status = "active"
            elif run.state == Run.State.OBSOLETE:
                status = "ownership obsolete"
            else:
                status = {
                    "canceled": "canceled",
                    "failed": "failed",
                    "needs_info": "needs information",
                    "rejected": "declined",
                    "no_change": "made no changes",
                    "fixed_privately": "fixed privately",
                }.get(run.native_outcome)
                if run.native_outcome in AUTOMATIC_OUTCOME_LABELS:
                    status = AUTOMATIC_OUTCOME_LABELS[run.native_outcome].lower()
                if not status:
                    status = (
                        "failed"
                        if run.result_status == QueueItem.Status.FAILED
                        else "completed"
                    )
            label = (
                "Run ownership obsolete"
                if run.state == Run.State.OBSOLETE
                else f"{workflow} {status}"
            )
            return (
                {
                    "label": label,
                    "at": at,
                    "url": reverse("runner_plan_detail", args=[run.pk]),
                },
                not run.is_issue_assessment
                and run.item.status == QueueItem.Status.FAILED
                and (
                    status == "failed" or run.native_outcome in AUTOMATIC_OUTCOME_LABELS
                ),
            )
    if project.latest_decision_at is not None:
        history = reverse("runner_plan_history")
        return (
            {
                "label": "Issue selection recorded",
                "at": project.latest_decision_at,
                "url": f"{history}?decision={project.latest_decision_id}#issue-selection",
            },
            False,
        )
    return None, False


def _pull_links(project, repositories):
    if not project.github_repository_id or not project.github_owner_id:
        return []
    numbers = repositories.get(project.github_repository_id, ())
    if any(type(number) is not int or not 0 < number < 2**63 for number in numbers):
        return []
    try:
        repository = normalize_repository_url(project.repository_url).removesuffix(
            ".git"
        )
    except ValidationError:
        return []
    return [
        {"number": number, "url": f"{repository}/pull/{number}"}
        for number in sorted(numbers)
    ]


def _read_only_wait(row, analysis_wait, review_ids, analysis_ids):
    if analysis_wait:
        return row.analysis_sync_wait or analysis_wait
    if row.pending_analysis_id and row.pk not in analysis_ids:
        return "Check the model and GitHub read access in Code Runners."
    if not row.pending_review:
        return ""
    if not row.review_monitoring_enabled:
        return "Project pull request review is disabled."
    if not row.pending_review_unwithdrawn:
        return REVIEW_WITHDRAWN
    if row.sync_review_failed:
        return "Waiting for successful pull request reconciliation."
    if row.pk not in review_ids:
        return f"{REVIEW_WAIT_REASON} Check the model and GitHub read credential in Code Runners."
    return ""


def _wait_reason(row, issue_wait, read_only_wait, outstanding, active_wait, queue_wait):
    if active_wait:
        return active_wait
    if not row.pending_count:
        return ""
    if not row.monitored and not row.pending_manual:
        return "Automatic work is paused for this project."
    if row.mode == ProjectMode.OBSERVE:
        return "Observe discovers work. Change project access to allow agent work."
    if row.issue_monitoring_enabled and row.issue_on_hold:
        return "A queued issue is held on GitHub."
    if issue_wait and issue_wait != AWAITING_ASSESSMENT:
        return issue_wait
    read_only_work = (row.pending_review and row.review_monitoring_enabled) or (
        row.pending_analysis_id and row.analysis_monitoring_enabled
    )
    if read_only_work and not row.runner_approvals:
        return "Allow a Code Runner in project settings to start agent work."
    if read_only_wait:
        return read_only_wait
    native_coding_disabled = (
        row.review_prs or row.analyze_project
    ) and not row.fix_issues
    if not read_only_work:
        if row.pending_manual and native_coding_disabled:
            return "Native coding requires Fix issues on this project."
        if (
            row.pending_issues
            and not row.issue_monitoring_enabled
            and not row.pending_manual
        ):
            return "Queued issues wait until Fix issues is enabled."
    ordinary_coding = row.pending_manual_coding or (
        row.issue_monitoring_enabled and row.pending_issue_coding
    )
    publishes_prs = row.mode == ProjectMode.CONTRIBUTE and row.publish_prs
    if ordinary_coding:
        if row.validation_profile == ValidationChecks.UNSUPPORTED:
            return "Queued coding work needs supported checks."
        if publishes_prs and not native_coding_disabled:
            capacity_wait = capacity_wait_reason(row, outstanding)
            if capacity_wait:
                return capacity_wait
    if queue_wait == NO_ENABLED_RUNNER:
        return queue_wait
    if not row.runner_approvals:
        return "Allow a Code Runner in project settings to start agent work."
    if not row.source_access_approved:
        return "Review the current Code Runner access in project settings."
    if ordinary_coding and publishes_prs and row.missing_write_approval:
        return "Review GitHub publication access in project settings."
    return queue_wait or issue_wait


def _active_wait(run):
    if run is None:
        return ""
    if run.cancellation_requested_at:
        return (
            "Waiting for active work to finish cancellation."
            if run.cancellation_confirmed_at
            else "Waiting for confirmation that active work has stopped."
        )
    reason = gate_wait_reason(run.runner, run_id=str(run.pk))
    if reason:
        return reason
    if run.stage == Run.Stage.WAITING or run.recorded_wait:
        return "Active work is waiting. See Activity for details."
    return ""


def unconfirmed_active_pull(run):
    if run is None or not run.pull_reconciliation_wait:
        return False
    evidence = run.evidence.filter(
        Q(
            kind="native_intent",
            payload__kind="delivery",
            payload__data__stage="create_pr",
        )
        | Q(kind="native_delivery", payload__pull_request__number__isnull=False)
        | Q(kind="native_termination")
    ).values_list(
        "kind", "operation_id", "payload__intent_ids", "payload__publications"
    )
    pending = set()
    resolved = set()
    for kind, operation_id, intent_ids, publications in evidence:
        if kind == "native_intent":
            pending.add(str(operation_id))
        elif kind == "native_delivery" and isinstance(intent_ids, list):
            resolved.update(
                identity for identity in intent_ids if isinstance(identity, str)
            )
        elif kind == "native_termination" and isinstance(publications, list):
            resolved.update(
                receipt["intent_id"]
                for receipt in publications
                if isinstance(receipt, dict)
                and receipt.get("stage") == "create_pr"
                and receipt.get("state") in ("not_started", "known_pr")
                and isinstance(receipt.get("intent_id"), str)
            )
    return bool(pending - resolved)


def project_publications(projects):
    project_pulls = outstanding_project_pulls(projects)
    return {
        project.pk: (
            sum(map(len, project_pulls[project.pk].values())),
            _pull_links(project, project_pulls[project.pk]),
        )
        for project in projects
    }


class IssueDependencyFacts:
    def __init__(self, items):
        dependent = [item for item in items if issue_dependencies(item)]
        projects = {item.project_id for item in dependent}
        repositories = {item.github_repository_id for item in dependent}
        self.issues = issue_dependency_rows(
            QueueItem.objects.filter(
                project_id__in=projects, github_repository_id__in=repositories
            )
        )
        numbers = {
            number
            for issues in self.issues.values()
            for _, dependencies in issues.values()
            for number in dependencies
        }
        self.merges = defaultdict(set)
        for repository_id, number in MergeEvidence.objects.filter(
            repository_id__in=repositories, issue_number__in=numbers
        ).values_list("repository_id", "issue_number"):
            self.merges[repository_id].add(number)


def _issue_wait(item, facts):
    source_wait = issue_source_wait_reason(item)
    if source_wait:
        return source_wait, source_wait == ISSUE_AUTHOR_NOT_PERMITTED
    if item.selection_error:
        state = (
            "needs_input" if item.followup else issue_readiness(item, facts=facts)[0]
        )
        return ISSUE_READINESS_WAITS[state]
    owned_pull = (
        item.followup.get("pull_number") if isinstance(item.followup, dict) else None
    )
    selection_wait = issue_selection_wait_reason(
        item, owned_pull=owned_pull, assigned=bool(item.current_assignment)
    )
    if selection_wait.startswith("Open pull request #"):
        return "A queued issue already has a competing pull request. See Queue.", True
    if selection_wait:
        return selection_wait, True
    if item.followup:
        reason = dependency_wait_reason(
            item,
            issues=facts.issues[item.project_id, item.github_repository_id],
            evidence=facts.merges[item.github_repository_id],
        )
        if reason:
            return ISSUE_READINESS_WAITS["waiting"]
        return "", False
    state, _ = issue_readiness(item, facts=facts)
    return ISSUE_READINESS_WAITS.get(state, ("", False))


def _current_issue_waits(rows):
    projects = {
        row.pk: row
        for row in rows
        if row.issue_monitoring_enabled and row.pending_issues
    }
    items = list(
        QueueItem.objects.filter(
            project_id__in=projects,
            status=QueueItem.Status.QUEUED,
            source=QueueItem.Source.GITHUB,
            issue_state=QueueItem.IssueState.OPEN,
        )
        .annotate(current_assignment=KeyTransform("assigned", "source_metadata"))
        .only(
            "project",
            "status",
            "issue_state",
            "issue_labels",
            "github_repository_id",
            "github_issue_id",
            "issue_number",
            "author_id",
            "issue_created_at",
            "issue_updated_at",
            "issue_revision",
            "assessment_version",
            "assessment",
            "claim_token",
            "selection_error",
            "dependencies",
            "followup",
            "competing_pulls",
        )
    )
    facts = IssueDependencyFacts(items)
    waits = {}
    for item in items:
        item.project = projects[item.project_id]
        reason, attention = _issue_wait(item, facts)
        previous_reason, previous_attention = waits.get(item.project_id, ("", False))
        if reason and (
            not previous_reason
            or (attention, reason != AWAITING_ASSESSMENT)
            > (previous_attention, previous_reason != AWAITING_ASSESSMENT)
        ):
            waits[item.project_id] = reason, attention
    return waits


def fill_overview(rows, projects):
    if not rows:
        return
    outstanding = {row.pk: row.outstanding_count for row in rows}
    run_ids = {
        run_id
        for row in rows
        for run_id in (row.active_run_id, row.latest_run_id)
        if run_id is not None
    }
    runs = {
        run.pk: run
        for run in Run.objects.filter(pk__in=run_ids)
        .select_related("item", "runner__gate_evidence")
        .only(
            "state",
            "result_status",
            "stage",
            "native_outcome",
            "created_at",
            "updated_at",
            "finished_at",
            "cancellation_requested_at",
            "cancellation_confirmed_at",
            "item__source",
            "item__pull_number",
            "item__issue_number",
            "item__status",
            "runner__enabled",
            "runner__gate_evidence__report",
            "runner__gate_evidence__checked_at",
        )
        .annotate(
            recorded_wait=~Q(wait_reason=""),
            pull_reconciliation_wait=PULL_RECONCILIATION_WAIT,
            is_issue_assessment=Q(configuration_snapshot__workflow="triage"),
        )
    }
    analysis_items = QueueItem.objects.filter(
        pk__in={row.pending_analysis_id for row in rows if row.pending_analysis_id}
    ).only(
        "project",
        "deleted_at",
        "status",
        "source_metadata",
        "github_repository_id",
        "followup",
        "analysis_last_claim_day",
    )
    pending_analysis = {item.pk: item for item in analysis_items}
    review_ids = (
        review_queue_project_ids()
        if any(
            row.pending_review_unwithdrawn and row.review_monitoring_enabled
            for row in rows
        )
        else set()
    )
    analysis_ids = (
        analysis_queue_project_ids()
        if any(
            row.pending_analysis_id and row.analysis_monitoring_enabled for row in rows
        )
        else set()
    )
    queue_wait = ""
    if any(row.pending_count for row in rows):
        queue_wait = (
            "Waiting for the active task to finish."
            if Run.objects.filter(active_slot=1).exists()
            else queued_gate_wait_reason(no_runners=NO_ENABLED_RUNNER)
        )
    active = next(
        (runs[row.active_run_id] for row in rows if row.active_run_id in runs), None
    )
    active_wait = _active_wait(active)
    active_pull_unconfirmed = unconfirmed_active_pull(active)
    issue_waits = _current_issue_waits(projects)
    original_projects = {project.pk: project for project in projects}
    for row in rows:
        row.last_activity, current_failure_shown = _activity(
            row, runs.get(row.latest_run_id)
        )
        analysis_wait = ""
        scan = pending_analysis.get(row.pending_analysis_id)
        if scan is not None:
            scan.project = original_projects[row.pk]
            analysis_wait = analysis_wait_reason(scan)
        issue_wait, issue_attention = issue_waits.get(row.pk, ("", False))
        row.wait_reason = _wait_reason(
            row,
            issue_wait,
            _read_only_wait(row, analysis_wait, review_ids, analysis_ids),
            outstanding,
            active_wait if active and row.active_run_id == active.pk else "",
            queue_wait,
        )
        row.attention_reason = ""
        if active_pull_unconfirmed and row.active_run_id == active.pk:
            row.attention_reason = (
                "Pull request publication is unconfirmed. See Activity."
            )
        elif row.uncertain_post:
            row.attention_reason = (
                "A GitHub posting outcome is unconfirmed. See History."
            )
        elif row.failed_work and not current_failure_shown:
            row.attention_reason = "A work item failed. See Queue."
        elif row.issue_on_hold and not row.issue_monitoring_enabled:
            row.attention_reason = "An issue is held on GitHub."
        elif issue_attention and issue_wait != row.wait_reason:
            row.attention_reason = issue_wait
        row.needs_attention = bool(
            row.outstanding_count
            or row.finding_count
            or row.attention_reason
            or row.failed_work
            or row.sync_error
            or (row.review_monitoring_enabled and row.sync_review_failed)
            or (row.analysis_monitoring_enabled and row.sync_analysis_failed)
            or row.issue_on_hold
            or issue_attention
        )
