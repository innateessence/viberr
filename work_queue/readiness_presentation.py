from datetime import datetime
from collections import defaultdict

from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Case, F, JSONField, Q, Value, When
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import JSONObject
from django.urls import reverse

from projects.models import ProjectMode, ValidationChecks
from projects.validators import normalize_repository_url
from runner_control.automatic_presentation import (
    AUTOMATIC_PRODUCT_OUTCOME_LABEL,
    automatic_diagnostic,
)
from runner_control.configuration import UNSUPPORTED_CHECKS_MESSAGE
from runner_control.followup_services import followup_wait_reason
from runner_control.models import Run
from runner_control.plan_presentation import (
    AUTOMATIC_OUTCOME_LABELS,
    MIXED_RUNNER_WAITS,
    queued_profile_account_wait,
    queued_profile_gate_reports,
)
from runner_control.publication_services import (
    outstanding_project_counts,
    publication_facts,
)
from runner_control.services import is_triage_run
from runner_control.shared_selection import DocumentationCatalogChecks
from runner_control.task_routes import route, workflow_stages
from viberr_runner.automatic import ENVIRONMENT_BLOCKED
from viberr_runner.finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL, UNSAFE_DISPLAY

from .decisions import (
    HISTORY_LABELS,
    ISSUE_MONITORING_DISABLED,
    READINESS_LABELS,
    ClaimFacts,
    assessment_matches_issue,
    assessment_state,
    current_assessment,
    issue_coding_wait_reason,
    issue_dependencies,
    issue_readiness,
    issue_work_wait_reason,
    owned_review_pulls,
    readiness_actions,
    readiness_history,
    readiness_issue,
    review_wait_reason,
    terminal_assessment_event,
    triage_wait_reason,
    valid_assessment,
)
from .models import QueueItem
from .services import (
    REVIEW_WAIT_REASON,
    automatic_attempt,
    automatic_retry_reason,
    automatic_wait_attempt,
    automatic_wait_can_retry,
    item_capacity_wait_reason,
    source_wait_reason,
)

ROW_SALT = "queue-issue-readiness"
BULK_SALT = "queue-stale-issue-snapshot"


def apply_work_statuses(items):
    runs = Run.objects.in_bulk(
        {item.latest_run_id for item in items if item.latest_run_id}
    )
    published = set(
        publication_facts().filter(run_id__in=runs).values_list("run_id", flat=True)
    )
    for item in items:
        run = runs.get(item.latest_run_id)
        item.automatic_reason = ""
        item.automatic_wait = automatic_wait_attempt(item, run)
        item.automatic_retry = bool(
            item.automatic_wait and automatic_wait_can_retry(item, item.automatic_wait)
        )
        item.work_status, item.work_status_style = work_status(
            item, run, item.latest_run_id in published
        )


def automatic_blocker_reason(item, run):
    reason = automatic_diagnostic(
        run.error_summary or item.error_summary or run.wait_reason
    )
    if reason:
        return reason
    return {
        ENVIRONMENT_BLOCKED: "A required environment capability is unavailable.",
        "needs_info": "Intake needs a product decision.",
        "needs_input": "A project check or setup requirement needs input.",
        "waiting": "Review the saved attempt for the blocker.",
    }[run.native_outcome]


def work_status(item, run, published):
    if (
        run
        and published
        and (
            run.state == Run.State.ACTIVE
            or item.status in (QueueItem.Status.SUCCEEDED, QueueItem.Status.FAILED)
        )
    ):
        label = (
            "PR updated" if run.configuration_snapshot.get("followup") else "PR created"
        )
        return label, "succeeded"
    if run and run.state == Run.State.ACTIVE:
        if (
            run.stage in (Run.Stage.INTAKE, Run.Stage.VALIDATION)
            and run.native_status.get("detail") == "setup"
            and run.native_status.get("validation_status") == "running"
        ):
            return "Preparing environment", "running"
        if run.stage in (Run.Stage.REVIEW, Run.Stage.DECISION) and not is_triage_run(
            run
        ):
            return "In review", "running"
        if run.stage == Run.Stage.WAITING:
            return "Waiting", "blocked"
        return "Working", "running"
    if (
        item.status == QueueItem.Status.FAILED
        and run
        and automatic_attempt(run.configuration_snapshot)
    ):
        outcome = (
            AUTOMATIC_PRODUCT_OUTCOME_LABEL
            if run.native_outcome == "needs_info"
            else AUTOMATIC_OUTCOME_LABELS.get(run.native_outcome)
        )
        if outcome:
            item.automatic_blocked = True
            item.automatic_reason = automatic_blocker_reason(item, run)
            return outcome, "blocked"
    return item.get_status_display(), item.status


def readiness_version(item):
    return [item.pk, item.project_id, item.assessment_version]


def _presented_readiness_actions(item, attempt):
    actions = readiness_actions(item, blocked=attempt is not None)
    if attempt is not None and automatic_retry_reason(
        item, attempt.configuration_snapshot
    ):
        return tuple(action for action in actions if action not in ("reset", "restore"))
    return actions


def stale_reset_snapshot(project):
    items = (
        QueueItem.objects.filter(
            source=QueueItem.Source.GITHUB,
            issue_state=QueueItem.IssueState.OPEN,
            project__deleted_at__isnull=True,
            followup={},
        )
        .filter(
            Q(status=QueueItem.Status.QUEUED, claim_token__isnull=True)
            | Q(status=QueueItem.Status.FAILED)
        )
        .exclude(assessment={})
    )
    if project:
        items = items.filter(project_id=project)
    rows = []
    for item in (
        items.select_related("project")
        .only(
            "project_id",
            "project__validation_profile",
            "assessment_version",
            "assessment",
            "issue_revision",
            "github_issue_id",
            "github_repository_id",
            "issue_number",
            "status",
            "claim_token",
            "source",
            "followup",
            "result_url",
            "issue_state",
        )
        .iterator()
    ):
        if assessment_state(item)[0] != "stale":
            continue
        attempt = (
            automatic_wait_attempt(item)
            if item.status == QueueItem.Status.FAILED
            else None
        )
        if "reset" in _presented_readiness_actions(item, attempt):
            rows.append(readiness_version(item))
    if not rows:
        return None
    scope = project or "all"
    return {
        "project_id": scope,
        "count": len(rows),
        "snapshot": signing.dumps([scope, rows], salt=BULK_SALT, compress=True),
    }


def project_setup_reason(item, workflow, access, documentation=None):
    project = item.project
    if workflow == "native":
        if project.analyze_project and not project.fix_issues:
            return "Native coding requires Fix issues on this project."
        if project.review_prs and not project.fix_issues:
            return "Native coding is disabled for this review-only project."
        if project.validation_profile == ValidationChecks.UNSUPPORTED:
            return UNSUPPORTED_CHECKS_MESSAGE
        if item.followup and (
            project.mode != ProjectMode.CONTRIBUTE or not project.publish_prs
        ):
            return "Pull request repairs require GitHub pull request publication."
    if item.project_id in access[workflow]:
        return documentation.wait_reason(item, workflow) if documentation else ""
    if project.mode == ProjectMode.OBSERVE:
        return "Project is in Observe mode."
    if item.project_id not in access["approved"]:
        return "Confirm the runner, account and source access in Projects."
    if workflow == "review":
        return f"{REVIEW_WAIT_REASON} Check the model and GitHub read credential in Code Runners."
    if workflow == "analysis":
        return "Check the model and GitHub read access in Code Runners."
    if workflow == "triage":
        return "Check the intake model and GitHub read access in Code Runners."
    if project.mode != ProjectMode.CONTRIBUTE or not project.publish_prs:
        return "Check the implementation model, supported checks and GitHub read access in Code Runners."
    return "Check Code Runners and GitHub publication access in Projects."


def _issue_state(item, facts):
    state, reason = issue_readiness(item, facts=facts)
    if state == "awaiting_triage":
        if item.project.mode == ProjectMode.OBSERVE:
            wait = issue_coding_wait_reason(
                item, followup=None, facts=facts
            ) or issue_work_wait_reason(item, facts=facts)
        else:
            wait = triage_wait_reason(item, facts=facts)
        if wait and wait != "Issue assessment is in progress.":
            return "waiting", wait
    if state == "ready":
        wait = source_wait_reason(item, facts=facts)
        if wait:
            return "waiting", wait
        return state, item.assessment["reason"]
    if state == "needs_input" and valid_assessment(item.assessment):
        if (
            item.assessment["recommendation"] == "needs_input"
            and reason == item.assessment["reason"]
        ):
            return state, item.assessment["question"]
    return state, reason


def queue_readiness_rows(
    items, access, followup_configurations, *, include_documentation_setup=True
):
    queued = [item for item in items if item.status == QueueItem.Status.QUEUED]
    facts = ClaimFacts(queued)
    outstanding = outstanding_project_counts(
        item.project for item in queued if item.followup or item.project.publish_prs
    )
    review_numbers = defaultdict(list)
    for item in queued:
        if item.source == QueueItem.Source.PULL:
            review_numbers[item.github_repository_id].append(item.pull_number)
    owned_reviews = {
        repository: owned_review_pulls(repository, numbers)
        for repository, numbers in review_numbers.items()
    }
    documentation = (
        DocumentationCatalogChecks() if include_documentation_setup else None
    )
    rows = {}
    for item in items:
        issue = readiness_issue(item)
        if item.status != QueueItem.Status.QUEUED:
            attempt = getattr(item, "automatic_wait", None)
            retry_hold = (
                automatic_retry_reason(item, attempt.configuration_snapshot)
                if attempt
                else ""
            )
            if issue and (item.status == QueueItem.Status.CLOSED or attempt):
                state, reason = assessment_state(item)
                if state == "ignored" or (state == "stale" and attempt):
                    rows[item.pk] = (state, retry_hold or reason, "", "")
                    continue
            if attempt:
                state = {
                    ENVIRONMENT_BLOCKED: "waiting_environment",
                    "waiting": "waiting",
                    "needs_input": "needs_input",
                }[attempt.native_outcome]
                rows[item.pk] = (
                    state,
                    retry_hold or getattr(item, "automatic_reason", ""),
                    "",
                    "",
                )
            continue
        workflow = {
            QueueItem.Source.PULL: "review",
            QueueItem.Source.ANALYSIS: "analysis",
        }.get(item.source, "native")
        configuration = None
        if item.followup:
            configuration = next(
                (
                    entry
                    for entry in followup_configurations.get(item.project_id, ())
                    if not source_wait_reason(
                        item, followup_configuration=entry, facts=facts
                    )
                ),
                None,
            )
        if issue:
            state, reason = _issue_state(item, facts)
            eligible = state in ("ready", "awaiting_triage")
            if state == "awaiting_triage":
                workflow = "triage"
        else:
            reason = (
                review_wait_reason(item, owned=owned_reviews[item.github_repository_id])
                if workflow == "review"
                else source_wait_reason(
                    item, followup_configuration=configuration, facts=facts
                )
            )
            eligible = not reason
            state = "ready" if eligible else "waiting"
        setup = (
            project_setup_reason(item, workflow, access, documentation)
            if eligible
            else ""
        )
        if reason == ISSUE_MONITORING_DISABLED:
            setup = reason
            reason = "Project setup is required."
        capacity = (
            item_capacity_wait_reason(
                item, outstanding, followup_configuration=configuration
            )
            if eligible and not setup
            else ""
        )
        if capacity or setup and not issue:
            state = "waiting"
            reason = capacity or "Project setup is required."
        legacy_wait = setup or capacity or (reason if state != "ready" else "")
        rows[item.pk] = (state, reason or "Eligible to run.", setup, legacy_wait)
    return rows, facts


def queue_runner_waits(items, rows, documents, *, active_slot):
    pending = {}
    repairs = {}
    for item in items:
        state, _, setup, _ = rows.get(item.pk, ("", "", "", ""))
        if (
            setup
            or state not in ("ready", "awaiting_triage")
            or state == "awaiting_triage"
            and item.claim_token
        ):
            continue
        workflow = (
            "triage"
            if state == "awaiting_triage"
            else {
                QueueItem.Source.PULL: "review",
                QueueItem.Source.ANALYSIS: "analysis",
            }.get(item.source, "native")
        )
        pending[item.pk] = (
            item.project_id,
            workflow,
            item.pk if item.followup else None,
        )
        if item.followup:
            repairs[item.pk] = item
    if active_slot:
        return {pk: "Waiting for the active task to finish." for pk in pending}, False
    if not pending:
        return {}, False
    profiles_by_workflow = {key: {} for key in pending.values()}
    for document in documents:
        projects = {project["project_id"]: project for project in document["projects"]}
        for (project_id, workflow, repair_id), profiles in profiles_by_workflow.items():
            project = projects.get(project_id)
            errors = "errors" if workflow == "native" else f"{workflow}_errors"
            if (
                project is None
                or not project[f"{workflow}_dispatch_available"]
                or project[errors]
            ):
                continue
            if repair_id is not None and (
                not project["publish_prs"]
                or followup_wait_reason(
                    repairs[repair_id],
                    {**project, "credential_references": document["credentials"]},
                )
            ):
                continue
            effective = project["effective"]
            accounts = []
            for stage in workflow_stages(effective, workflow):
                backend, _, reference = route(effective, stage)
                accounts.append((backend, reference))
            profiles[document["runner_configuration_id"]] = accounts
    reports = queued_profile_gate_reports(
        {
            profile_id
            for profiles in profiles_by_workflow.values()
            for profile_id in profiles
        }
    )
    reasons_by_workflow = {}
    ambiguous = False
    for key, profiles in profiles_by_workflow.items():
        reported = [
            queued_profile_account_wait(*reports[profile_id], accounts)
            for profile_id, accounts in profiles.items()
            if profile_id in reports
        ]
        if not reported:
            continue
        if len(reported) != len(profiles) or not all(reported):
            ambiguous = True
        elif len(set(reported)) > 1:
            ambiguous = True
            reasons_by_workflow[key] = MIXED_RUNNER_WAITS
        else:
            reasons_by_workflow[key] = reported[0]
    return {
        pk: reasons_by_workflow.get(key, "") for pk, key in pending.items()
    }, ambiguous


def matching_readiness_ids(items, readiness, access, followup_configurations):
    candidates = Q(status=QueueItem.Status.QUEUED)
    if readiness in (
        "ignored",
        "stale",
        "needs_input",
        "waiting",
        "waiting_environment",
    ):
        candidates |= Q(status=QueueItem.Status.FAILED)
    if readiness == "ignored":
        candidates |= Q(status=QueueItem.Status.CLOSED, assessment__ignored=True)
    if readiness not in ("ready", "waiting", "waiting_environment", "needs_input"):
        candidates &= Q(source=QueueItem.Source.GITHUB, followup={})
    # Selection only uses an issue's assignment flag and the frozen source of PR repairs.
    rows = list(
        items.filter(candidates)
        .annotate(
            readiness_source=Case(
                When(
                    source=QueueItem.Source.GITHUB,
                    then=JSONObject(
                        assigned=KeyTransform("assigned", "source_metadata")
                    ),
                ),
                default=F("source_metadata"),
                output_field=JSONField(),
            ),
            readiness_snapshot=Case(
                When(followup={}, then=Value({}, output_field=JSONField())),
                default=F("source_snapshot"),
                output_field=JSONField(),
            ),
        )
        .defer(
            "instructions",
            "title",
            "error_summary",
            "assessment_history",
            "source_metadata",
            "source_snapshot",
        )
        .order_by()
    )
    for item in rows:
        item.source_metadata = item.readiness_source
        item.source_snapshot = item.readiness_snapshot
        if item.status == QueueItem.Status.FAILED:
            item.automatic_wait = automatic_wait_attempt(item)
    # Project setup notices do not change the readiness state of assessed issues.
    decisions, _ = queue_readiness_rows(
        rows, access, followup_configurations, include_documentation_setup=False
    )
    return [pk for pk, row in decisions.items() if row[0] == readiness]


def readiness_content(item, state, reason, facts):
    details = {"state": state, "reason": reason, "blockers": [], "assessment": None}
    if not readiness_issue(item):
        return details
    current = current_assessment(item)
    if (
        current
        and current["recommendation"] == "ready"
        and state in ("waiting", "needs_input")
        and reason.startswith(
            (
                "Waiting for verified merge",
                "Missing dependency #",
                "Cyclic issue dependencies.",
            )
        )
    ):
        merges = facts.merges[item.github_repository_id]
        details["blockers"] = [
            {"number": number}
            for number in issue_dependencies(item)
            if type(number) is int and number > 0 and number not in merges
        ]
    receipt = item.assessment
    if not assessment_matches_issue(item, receipt):
        return details
    if state == "ignored" and isinstance(receipt, dict):
        receipt = {key: value for key, value in receipt.items() if key != "ignored"}
    if valid_assessment(receipt):
        assessment = {
            "label": READINESS_LABELS[receipt["recommendation"]],
            "reason": receipt["reason"],
            "question": receipt["question"],
            "at": receipt["assessed_at"],
            "previous": state in ("stale", "ignored"),
            "prerequisites": (
                [
                    {"number": number, "source": "Issue directive", "evidence": ""}
                    for number in item.dependencies
                    if type(number) is int and number > 0
                ]
                if state not in ("stale", "ignored")
                else []
            ),
        }
        assessment["prerequisites"].extend(
            {**entry, "source": "Assessment"} for entry in receipt["prerequisites"]
        )
        details["assessment"] = assessment
    elif terminal_assessment_event(item, receipt):
        details["assessment"] = {
            "label": READINESS_LABELS["needs_input"],
            "reason": receipt["error"],
            "question": "",
            "at": receipt["assessed_at"],
            "previous": state in ("stale", "ignored"),
            "prerequisites": [],
        }
    return details


def readiness_text(details):
    if not details:
        return None
    assessment = details["assessment"]
    texts = [details["reason"]]
    if assessment:
        texts.extend([assessment["reason"], assessment["question"]])
        texts.extend(row["evidence"] for row in assessment["prerequisites"])
    return [
        (
            "Assessment text withheld."
            if UNSAFE_DISPLAY.search(text)
            or CREDENTIAL.search(text)
            or SOURCE_CREDENTIAL.search(text)
            else text
        )
        for text in texts
    ]


def apply_readiness_text(details, texts):
    if not texts:
        return {}
    details["reason"] = texts[0]
    if assessment := details["assessment"]:
        assessment["reason"], assessment["question"] = texts[1:3]
        for row, evidence in zip(assessment["prerequisites"], texts[3:], strict=True):
            row["evidence"] = evidence
    return details


def finish_readiness_content(item, details, state):
    actions = _presented_readiness_actions(item, getattr(item, "automatic_wait", None))
    details.update(
        state=state,
        label=(
            "Waiting for dependency"
            if state == "waiting" and details.get("blockers")
            else READINESS_LABELS[state]
        ),
        verified_merge=state == "waiting" and bool(details.get("blockers")),
        reason=details.get("reason"),
        history=(
            [
                {
                    "label": HISTORY_LABELS[row["event"]],
                    "at": datetime.fromisoformat(row["at"]),
                }
                for row in readiness_history(item)
            ]
            if readiness_issue(item)
            else []
        ),
        action=actions[0] if actions else "",
        can_ignore=len(actions) > 1 and "ignore" in actions,
        version=(
            signing.dumps(readiness_version(item), salt=ROW_SALT) if actions else ""
        ),
    )
    repository = ""
    if (
        item.github_repository_id
        and item.github_repository_id == item.project.github_repository_id
        and item.project.github_owner_id
    ):
        try:
            repository = normalize_repository_url(
                item.project.repository_url
            ).removesuffix(".git")
        except ValidationError:
            pass
    references = details.get("blockers", [])
    if assessment := details.get("assessment"):
        assessment["at"] = datetime.fromisoformat(assessment["at"])
        assessment["issue_updated_at"] = item.issue_updated_at
        references = [*references, *assessment["prerequisites"]]
    for reference in references:
        reference["url"] = (
            f"{repository}/issues/{reference['number']}" if repository else ""
        )
    return details


def readiness_project_warnings(rows, items):
    reasons_by_project = {}
    for item in items:
        _, _, reason, _ = rows.get(item.pk, ("", "", "", ""))
        if reason:
            _, reasons = reasons_by_project.setdefault(
                item.project_id, (item.project, {})
            )
            reasons[reason] = (
                reasons.get(reason, True) and item.source == QueueItem.Source.ANALYSIS
            )
    return [
        {
            "name": project.name,
            "reason": " ".join(
                note for note, analysis in reasons.items() if not analysis
            ),
            "analysis_notes": [note for note, analysis in reasons.items() if analysis],
            "url": reverse("project_list"),
        }
        for project, reasons in reasons_by_project.values()
    ]
