import json
import re
from urllib.parse import urlencode

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Case, Exists, OuterRef, When, prefetch_related_objects
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET
from viberr_app.workspace_navigation import return_link, return_query
from viberr_runner.private_fix import KIND as PRIVATE_FIX_EVIDENCE

from work_queue.models import IssueDecision, QueueItem
from work_queue.services import (
    automatic_retry_reason,
    automatic_wait_attempt,
    automatic_wait_can_retry,
    review_retry_available,
)
from viberr_runner.automatic import ENVIRONMENT_BLOCKED

from .build_outputs import build_output_metadata
from .configuration import (
    without_automatic_followup_proposal,
    without_documentation_catalog,
)
from .models import RetainedFix, Run, RunRetention
from .health_presentation import diagnostics
from .dispatch_presentation import (
    current_configurations,
    current_profiles,
    dispatch_overview,
    saved_profiles,
)
from .gate_models import RunnerGateEvidence
from .plan_api import document_data
from .plan_presentation import (
    MIXED_RUNNER_WAITS,
    WorkspaceRedaction,
    analysis_report_evidence,
    automatic_check_summary,
    gate_wait_reason,
    is_analysis_run,
    is_review_run,
    present_run,
    present_delivery_evidence,
    present_evidence,
    present_gates,
    present_project_names,
    review_feedback,
    review_report_evidence,
    visible_factory_documents,
)
from .private_fix_evidence import private_fix_summary
from .retained_fixes import available_fix, downloadable_fix, fix_expired
from .retained_selection import (
    BUNDLE_EXPIRED,
    failed_replay_without_dispatch,
    is_replay,
    pending_request_status,
    request_wait_reason,
)
from .services import is_triage_run
from .factory_presentation import (
    ARTIFACT_PAGE_SIZE,
    artifact_data,
    prepare_factory_runs,
    present_artifact,
)


@require_GET
def activity(request):
    runs = Run.objects.select_related("item", "runner__gate_evidence").filter(
        state=Run.State.ACTIVE
    )
    page = Paginator(runs, 25).get_page(request.GET.get("page"))
    active_runs = []
    redaction = WorkspaceRedaction()
    for run in prepare_factory_runs(page):
        safe = present_run(run, redaction=redaction)
        if not run.cancellation_requested_at:
            safe.gate_wait_reason = gate_wait_reason(run.runner, run_id=str(run.pk))
        active_runs.append(safe)
    page.object_list = active_runs
    settings = list(saved_profiles())
    configurations = current_configurations(settings)
    evidence = list(
        RunnerGateEvidence.objects.filter(runner__enabled=True)
        .select_related("runner")
        .order_by("-checked_at", "-pk")
    )
    drain_reports = present_gates(
        evidence,
        configurations=configurations,
        for_activity=True,
    )
    now = timezone.now()
    dispatch = dispatch_overview(
        now,
        settings=settings,
        configurations=configurations,
        evidence=evidence,
        run=active_runs[0] if active_runs else None,
    )
    current = current_profiles(dispatch)
    no_enabled_runner = not any(
        profile.enabled and profile.identity and profile.identity.enabled
        for profile in settings
    )
    queue_wait = ""
    if (
        not active_runs
        and current
        and dispatch["item_eligibility"] is True
        and all(
            row["kind"] in {"schedule", "checkpoint"}
            and (not dispatch["workflows_truncated"] or row.get("global_wait"))
            for row in current
        )
    ):
        waits = {row["text"] for row in current}
        queue_wait = waits.pop() if len(waits) == 1 else MIXED_RUNNER_WAITS
    response = render(
        request,
        "runner_control/activity.html",
        {
            "runs": page.object_list,
            "page": page,
            "back_query": return_query(
                "runner_activity",
                urlencode({"page": page.number}) if page.number > 1 else "",
            ),
            "queue_wait_reason": queue_wait,
            "no_enabled_runner": no_enabled_runner,
            "drain_reports": [
                report for report in drain_reports if report.budget_configured
            ],
            **dispatch,
            **diagnostics(now, settings, redaction),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


def _decision_id(values):
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,19}", values[0]):
        return None
    decision_id = int(values[0])
    return decision_id if 0 < decision_id < 2**63 else None


@require_GET
def history(request):
    runs = (
        Run.objects.select_related("item", "runner")
        .annotate(
            private_fix_diff_expired=Exists(
                RunRetention.objects.filter(
                    run_id=OuterRef("pk"), documents_removed_at__isnull=False
                )
            )
        )
        .prefetch_related(review_report_evidence(), analysis_report_evidence())
        .order_by("-created_at", "-pk")
    )
    status = request.GET.get("state", "")
    if status not in Run.State.values:
        status = ""
    if status in Run.State.values:
        runs = runs.filter(state=status)
    page = Paginator(runs, 25).get_page(request.GET.get("page"))
    redaction = WorkspaceRedaction()
    page.object_list = [
        present_run(run, redaction=redaction) for run in prepare_factory_runs(page)
    ]
    selection = request.GET.getlist("decision")
    issue_page = request.GET.get("issue_page")
    decisions = IssueDecision.objects.none()
    if selection or issue_page or not status:
        decisions = IssueDecision.objects.select_related("item__project").only(
            "reason",
            "created_at",
            "item__project_id",
            "item__project__name",
            "item__issue_number",
        )
    if selection:
        decision_id = _decision_id(selection)
        decisions = (
            decisions.filter(
                pk=decision_id,
                item__deleted_at__isnull=True,
                item__project__deleted_at__isnull=True,
            )
            if decision_id is not None
            else decisions.none()
        )
        issue_page = 1
    decision_page = Paginator(decisions, 5).get_page(issue_page)
    names = present_project_names(
        {
            decision.item.project_id: decision.item.project.name
            for decision in decision_page
        },
        redaction=redaction,
    )
    for decision in decision_page:
        decision.project_name = names[decision.item.project_id]
    run_filters = {}
    if status:
        run_filters["state"] = status
    if selection and decision_id is not None:
        run_filters["decision"] = str(decision_id)
    elif issue_page:
        run_filters["issue_page"] = str(decision_page.number)
    history_query = urlencode(run_filters)
    if page.number > 1:
        run_filters["page"] = str(page.number)
    response = render(
        request,
        "runner_control/plan_history.html",
        {
            "runs": page,
            "page": page,
            "decision_page": decision_page,
            "decision_selected": bool(selection),
            "state_filter": status,
            "states": Run.State.choices,
            "history_query": history_query,
            "back_query": (
                return_query("runner_plan_history", urlencode(run_filters))
                if run_filters
                else ""
            ),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def system(request):
    from credentials.models import APISettings, Credential

    settings = list(saved_profiles())
    configurations = current_configurations(settings)
    evidence = list(
        RunnerGateEvidence.objects.select_related("runner").order_by(
            "-checked_at", "-pk"
        )
    )
    reports = present_gates(evidence, configurations=configurations)
    now = timezone.now()
    response = render(
        request,
        "runner_control/system.html",
        {
            "runner_gate_evidence": reports,
            **diagnostics(now, settings, WorkspaceRedaction()),
            "connection_count": Credential.objects.filter(
                revoked_at__isnull=True
            ).count(),
            "sync": APISettings.objects.filter(pk=1).first() or APISettings(),
            **dispatch_overview(
                now,
                settings=settings,
                configurations=configurations,
                evidence=evidence,
            ),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


def _retained_fix_detail(run):
    publishable = available_fix(run)
    fix = publishable or downloadable_fix(run)
    marker = fix or RetainedFix.objects.defer("bundle").filter(original=run).first()
    publication = (
        {
            "request_id": marker.request_id,
            "replay_id": marker.replay_id,
            "request_closed_reason": marker.request_closed_reason,
        }
        if marker is not None
        else {}
    )
    can_download = fix is not None and bool(settings.VIBERR_API_TOKEN)
    can_request = (
        publishable is not None and can_download and not publication.get("request_id")
    )
    retry_admin = False
    if marker and marker.request_id and not marker.replay_id:
        wait_reason, retry_admin = pending_request_status(run, marker)
    else:
        wait_reason = request_wait_reason(run) if can_request else ""
    expired = fix is None and marker is not None and fix_expired(run)
    expiry_notice = ""
    if expired and BUNDLE_EXPIRED not in (
        wait_reason,
        publication.get("request_closed_reason"),
    ):
        expiry_notice = BUNDLE_EXPIRED
    return {
        **publication,
        "available": fix is not None,
        "expired": expired,
        "expiry_notice": expiry_notice,
        "can_download": can_download,
        "can_request": can_request and not wait_reason,
        "wait_reason": wait_reason,
        "retry_admin": retry_admin,
    }


@require_GET
def detail(request, run_id):
    run = get_object_or_404(
        Run.objects.select_related("item__project", "runner"), pk=run_id
    )
    back_url, back_label, back_query = return_link(
        request,
        "runner_plan_history",
        "index",
        "runner_activity",
        "findings",
        "project_list",
    )
    return_context = {
        "back_url": back_url,
        "back_label": back_label,
        "back_query": back_query,
    }
    if is_analysis_run(run):
        prefetch_related_objects([run], analysis_report_evidence())
        response = render(
            request,
            "runner_control/analysis_detail.html",
            {"run": present_run(run), **return_context},
        )
        response["Cache-Control"] = "no-store"
        return response
    if is_review_run(run):
        prefetch_related_objects([run], review_report_evidence())
        response = render(
            request,
            "runner_control/review_detail.html",
            {
                "run": present_run(run),
                "retry_review": review_retry_available(run.item, run),
                "feedback": review_feedback(run),
                **return_context,
            },
        )
        response["Cache-Control"] = "no-store"
        return response
    redaction = WorkspaceRedaction()
    safe_run = present_run(prepare_factory_runs([run])[0], redaction=redaction)
    retention = RunRetention.objects.filter(run=run).first()
    retained_fix = None
    if safe_run.private_fix_attempt:
        safe_run.private_fix = private_fix_summary(run)
        if safe_run.private_fix:
            retained_fix = _retained_fix_detail(run)
    factory = Paginator(
        run.factory_artifacts.order_by("-sequence"), ARTIFACT_PAGE_SIZE
    ).get_page(request.GET.get("factory_page"))
    artifact_rows = visible_factory_documents(
        run, [artifact_data(entry) for entry in factory], redaction=redaction
    )
    documents, factory_error = redaction.present(artifact_rows, run=run)
    factory.object_list = (
        [
            present_artifact(
                entry,
                safe_run.factory.get("binding"),
                specification_id=safe_run.factory.get("specification_artifact_id", ""),
                intake_id=safe_run.factory.get("intake_artifact_id", ""),
            )
            for entry in documents
        ]
        if documents is not None
        else []
    )
    native_run = run.configuration_snapshot.get("execution_kind") == "native"
    contexts = Paginator(run.contexts.order_by("-sequence"), 1).get_page(
        request.GET.get("context_page")
    )
    plans = Paginator(run.plans.order_by("-version"), 1).get_page(
        request.GET.get("plan_page")
    )
    contexts.object_list = [
        document_data(entry, redaction=redaction) for entry in contexts
    ]
    plans.object_list = [document_data(entry, redaction=redaction) for entry in plans]
    evidence_entries = run.evidence.exclude(kind=PRIVATE_FIX_EVIDENCE)
    triage_run = is_triage_run(run)
    if triage_run:
        evidence_entries = evidence_entries.exclude(kind="triage_input")
    if safe_run.private_fix_attempt:
        evidence_entries = evidence_entries.exclude(
            kind__in=("delivery", "verified_delivery", "native_delivery")
        )
    evidence = Paginator(evidence_entries.order_by("pk"), 25).get_page(
        request.GET.get("page")
    )
    evidence.object_list = [
        present_evidence(entry, redaction=redaction) for entry in evidence
    ]
    snapshot = without_automatic_followup_proposal(
        without_documentation_catalog(run.configuration_snapshot)
    )
    show_build_outputs = (
        native_run
        and not triage_run
        and bool(run.configuration_snapshot.get("build_outputs"))
    )
    configuration, error = redaction.present(
        {key: value for key, value in snapshot.items() if key != "build_outputs"},
        run=run,
        preserve_secret_versions=True,
    )
    delivery = (
        evidence_entries.filter(
            kind__in=["delivery", "verified_delivery", "native_delivery"]
        )
        .order_by(
            Case(
                When(kind="verified_delivery", then=0),
                When(kind="native_delivery", then=1),
                default=2,
            ),
            "-pk",
        )
        .first()
    )
    automatic_retry = False
    next_action = ""
    automatic_recovery_note = ""
    product_questions = []
    check_summary = automatic_check_summary(run, safe_run, redaction=redaction)
    if getattr(safe_run, "automatic_outcome", "") and run.item_id:
        if run.native_outcome == "needs_info":
            product_questions = safe_run.factory.get("intake_report", {}).get(
                "questions", ()
            )
        attempt = automatic_wait_attempt(run.item, run)
        automatic_retry = bool(
            attempt
            and not run.item.deleted_at
            and automatic_wait_can_retry(run.item, attempt)
        )
        hold = automatic_retry_reason(run.item, run.configuration_snapshot)
        if safe_run.presentation_error:
            next_action = "Review current Queue readiness before retrying."
        elif hold:
            next_action = hold
        elif run.native_outcome == ENVIRONMENT_BLOCKED:
            next_action = "Review the environment requirement above."
            if run.configuration_snapshot.get("automatic_environment_retry"):
                automatic_recovery_note = "This task has used its automatic retry."
        elif run.native_outcome == "needs_info":
            next_action = (
                "Answer the product question in the issue before retrying."
                if run.item.source == QueueItem.Source.GITHUB
                else "Clarify the product requirement before retrying."
            )
        elif run.native_outcome == "needs_input":
            next_action = "Review the reported requirement before retrying."
        else:
            next_action = "Resolve the reported blocker before retrying."
    elif (
        check_summary.get("passes") and check_summary["passes"][-1]["state"] == "failed"
    ):
        next_action = "Review the failed checks and address the cause before retrying."
    response = render(
        request,
        "runner_control/plan_detail.html",
        {
            "run": safe_run,
            "automatic_check_summary": check_summary,
            "automatic_retry": automatic_retry,
            "automatic_next_action": next_action,
            "automatic_recovery_note": automatic_recovery_note,
            "product_questions": product_questions,
            "show_build_outputs": show_build_outputs,
            "build_outputs": build_output_metadata(run) if show_build_outputs else [],
            "factory_artifacts": factory,
            "factory_error": factory_error,
            "native_run": native_run,
            "triage_run": triage_run,
            "contexts": contexts,
            "plans": plans,
            "retention": retention,
            "retained_fix": retained_fix,
            "retained_replay": is_replay(run),
            "retained_retry_admin": bool(
                run.item_id
                and (
                    (retained_fix and retained_fix["retry_admin"])
                    or (
                        run.item.status == QueueItem.Status.FAILED
                        and not run.item.result_url
                        and failed_replay_without_dispatch(run)
                    )
                )
                and run.item.runs.order_by("-created_at", "-pk")
                .values_list("pk", flat=True)
                .first()
                == run.pk
            ),
            "evidence_page": evidence,
            "configuration_json": (
                json.dumps(configuration, indent=2)
                if configuration is not None
                else error
            ),
            "delivery": (
                present_delivery_evidence(delivery, redaction=redaction)
                if delivery is not None
                else None
            ),
            **return_context,
        },
    )
    response["Cache-Control"] = "no-store"
    return response
