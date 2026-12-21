import json
import re
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Case, Exists, OuterRef, When, prefetch_related_objects
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET
from vibearr_app.workspace_navigation import return_link, return_query
from vibearr_runner.private_fix import KIND as PRIVATE_FIX_EVIDENCE

from work_queue.models import IssueDecision
from work_queue.services import review_retry_available

from .models import Run, RunRetention, RunnerHealth
from .configuration import configuration_document, shared_configuration
from .gate_models import RunnerGateEvidence
from .plan_api import document_data
from .plan_presentation import (
    NO_ENABLED_RUNNER,
    analysis_report_evidence,
    eligible_queue_items,
    gate_wait_reason,
    is_analysis_run,
    is_review_run,
    present_run,
    report_run,
    present_payload,
    present_delivery_evidence,
    present_evidence,
    present_global_record,
    present_gates,
    present_configuration,
    present_project_names,
    queued_gate_wait_reason,
    review_feedback,
    review_report_evidence,
)
from .private_fix_evidence import private_fix_summary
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
    for run in prepare_factory_runs(page):
        safe = present_run(run)
        if not run.cancellation_requested_at:
            safe.gate_wait_reason = gate_wait_reason(run.runner, run_id=str(run.pk))
        active_runs.append(safe)
    page.object_list = active_runs
    queue_wait = (
        queued_gate_wait_reason(no_runners=NO_ENABLED_RUNNER) if not active_runs else ""
    )
    if queue_wait and not eligible_queue_items().exists():
        queue_wait = ""
    drain_reports = present_gates(
        RunnerGateEvidence.objects.filter(runner__enabled=True)
        .select_related("runner")
        .order_by("runner_id"),
        for_activity=True,
    )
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
            "no_enabled_runner": queue_wait == NO_ENABLED_RUNNER,
            "drain_reports": [
                report for report in drain_reports if report.weekly_drain_configured
            ],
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
    page.object_list = [present_run(run) for run in prepare_factory_runs(page)]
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
        }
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

    configuration = configuration_document()
    reports = present_gates(RunnerGateEvidence.objects.select_related("runner"))
    health = [
        present_global_record(
            entry,
            shared_configuration(entry.runner, for_reports=True),
            run=report_run(entry),
        )
        for entry in RunnerHealth.objects.select_related("runner")
    ]
    response = render(
        request,
        "runner_control/system.html",
        {
            "configuration": present_configuration(configuration),
            "runner_gate_evidence": reports,
            "health_reports": health,
            "connection_count": Credential.objects.filter(
                revoked_at__isnull=True
            ).count(),
            "sync": APISettings.objects.filter(pk=1).first() or APISettings(),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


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
    safe_run = present_run(prepare_factory_runs([run])[0])
    if safe_run.private_fix_attempt:
        safe_run.private_fix = private_fix_summary(run)
    factory = Paginator(
        run.factory_artifacts.order_by("-sequence"), ARTIFACT_PAGE_SIZE
    ).get_page(request.GET.get("factory_page"))
    documents, factory_error = present_payload(
        run, [artifact_data(entry) for entry in factory]
    )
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
    contexts.object_list = [document_data(entry) for entry in contexts]
    plans.object_list = [document_data(entry) for entry in plans]
    evidence_entries = run.evidence.exclude(kind=PRIVATE_FIX_EVIDENCE)
    if safe_run.private_fix_attempt:
        evidence_entries = evidence_entries.exclude(
            kind__in=("delivery", "verified_delivery", "native_delivery")
        )
    evidence = Paginator(evidence_entries.order_by("pk"), 25).get_page(
        request.GET.get("page")
    )
    evidence.object_list = [present_evidence(entry) for entry in evidence]
    configuration, error = present_payload(
        run, run.configuration_snapshot, preserve_secret_versions=True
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
    response = render(
        request,
        "runner_control/plan_detail.html",
        {
            "run": safe_run,
            "factory_artifacts": factory,
            "factory_error": factory_error,
            "native_run": native_run,
            "contexts": contexts,
            "plans": plans,
            "retention": RunRetention.objects.filter(run=run).first(),
            "evidence_page": evidence,
            "configuration_json": (
                json.dumps(configuration, indent=2)
                if configuration is not None
                else error
            ),
            "delivery": (
                present_delivery_evidence(delivery) if delivery is not None else None
            ),
            **return_context,
        },
    )
    response["Cache-Control"] = "no-store"
    return response
