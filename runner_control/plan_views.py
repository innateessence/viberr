import json

from django.core.paginator import Paginator
from django.db.models import prefetch_related_objects
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET

from credentials.models import APISettings
from work_queue.models import IssueDecision
from work_queue.services import review_retry_available

from .models import Run, RunRetention, RunnerHealth
from .configuration import configuration_document
from .gate_models import RunnerGateEvidence
from .plan_api import document_data
from .plan_presentation import (
    analysis_report_evidence,
    eligible_queue_items,
    gate_wait_reason,
    is_analysis_run,
    is_review_run,
    present_run,
    report_run,
    present_payload,
    present_evidence,
    present_global_record,
    present_gates,
    present_configuration,
    present_configuration_payload,
    queued_gate_wait_reason,
    review_feedback,
    review_report_evidence,
)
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
    queue_wait = queued_gate_wait_reason() if not active_runs else ""
    if queue_wait and not eligible_queue_items().exists():
        queue_wait = ""
    response = render(
        request,
        "runner_control/activity.html",
        {"runs": page.object_list, "page": page, "queue_wait_reason": queue_wait},
    )
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def history(request):
    runs = (
        Run.objects.select_related("item", "runner")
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
    decisions = IssueDecision.objects.none()
    if not status:
        decisions = IssueDecision.objects.select_related("item__project").only(
            "reason", "created_at", "item__project__name", "item__issue_number"
        )
    decision_page = Paginator(decisions, 5).get_page(request.GET.get("issue_page"))
    if decision_page:
        configuration = configuration_document()
        import_reference = (
            APISettings.objects.filter(pk=1)
            .values_list("github_credential_id", flat=True)
            .first()
        )
        if import_reference:
            configuration["credentials"].append({"id": import_reference})
        names, _ = present_configuration_payload(
            configuration, [decision.item.project.name for decision in decision_page]
        )
        if names is None:
            names = [
                f"Project {decision.item.project_id}" for decision in decision_page
            ]
        for decision, name in zip(decision_page, names):
            decision.project_name = name
    response = render(
        request,
        "runner_control/plan_history.html",
        {
            "runs": page,
            "page": page,
            "decision_page": decision_page,
            "state_filter": status,
            "states": Run.State.choices,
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
            entry, configuration_document(entry.runner), run=report_run(entry)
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
            "sync": APISettings.objects.filter(pk=1).first(),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


@require_GET
def detail(request, run_id):
    run = get_object_or_404(
        Run.objects.select_related("item__project", "runner"), pk=run_id
    )
    if is_analysis_run(run):
        prefetch_related_objects([run], analysis_report_evidence())
        response = render(
            request, "runner_control/analysis_detail.html", {"run": present_run(run)}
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
            },
        )
        response["Cache-Control"] = "no-store"
        return response
    safe_run = present_run(prepare_factory_runs([run])[0])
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
    evidence = Paginator(run.evidence.order_by("pk"), 25).get_page(
        request.GET.get("page")
    )
    evidence.object_list = [present_evidence(entry) for entry in evidence]
    configuration, error = present_payload(
        run, run.configuration_snapshot, preserve_secret_versions=True
    )
    delivery = (
        run.evidence.filter(kind__in=["delivery", "verified_delivery"])
        .order_by("-pk")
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
            "delivery": present_evidence(delivery) if delivery is not None else None,
        },
    )
    response["Cache-Control"] = "no-store"
    return response
