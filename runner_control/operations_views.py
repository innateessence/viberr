from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from viberr_app.workspace_navigation import return_link

from .services import RunConflict, RunNotFound, is_triage_run


def attempt_redirect(request, run_id):
    _, _, back_query = return_link(
        request,
        "runner_plan_history",
        "index",
        "runner_activity",
        "findings",
        "project_list",
    )
    url = reverse("runner_plan_detail", args=[run_id])
    return redirect(f"{url}?{back_query}" if back_query else url)


@require_POST
def cancel(request, run_id):
    from .recovery_services import request_cancellation

    try:
        request_cancellation(
            run_id, request.POST.get("reason", "Operator requested cancellation")
        )
    except RunNotFound:
        raise Http404 from None
    except RunConflict as exc:
        return HttpResponse(str(exc), status=409, content_type="text/plain")
    return attempt_redirect(request, run_id)


@require_POST
def retry(request, run_id):
    from django.contrib import messages
    from work_queue.models import QueueItem
    from work_queue.services import requeue_items
    from viberr_runner.automatic import TERMINAL_OUTCOMES
    from .models import Run

    run = get_object_or_404(Run, pk=run_id)
    if is_triage_run(run):
        return HttpResponse(
            "Issue assessments cannot be retried from History.",
            status=409,
            content_type="text/plain",
        )
    if run.item_id and (run.item.deleted_at or run.item.project.deleted_at):
        return HttpResponse(
            "This work item or project was deleted and cannot be retried.",
            status=409,
            content_type="text/plain",
        )
    try:
        result = requeue_items(
            QueueItem.objects.filter(pk=run.item_id),
            return_summary=True,
            expected_run_id=run.pk,
        )
    except RunConflict as exc:
        return HttpResponse(str(exc), status=409, content_type="text/plain")
    if result["pending"]:
        messages.info(
            request,
            "Retry requested; the current native attempt keeps ownership until termination is confirmed.",
        )
    elif result["held"]:
        messages.warning(
            request,
            (
                "This attempt cannot safely be retried. Check the issue and its current readiness in Queue."
                if run.native_outcome in TERMINAL_OUTCOMES
                else "Existing delivery must be reconciled before retry."
            ),
        )
    elif result["requeued"]:
        messages.success(request, "Work queued for a new attempt.")
    else:
        messages.info(request, "This work is not retryable.")
    return attempt_redirect(request, run_id)
