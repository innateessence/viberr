import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse

from vibearr_app.api import api_view, read_body, string_field
from projects.api import project_data

from .forms import QueueItemForm
from .models import QueueItem
from .services import READ_ONLY_SOURCES, claim_next, finish_item, source_wait_reason


def item_data(item, *, include_claim=False):
    data = {
        "id": item.pk,
        "source": item.source,
        "issue_number": item.issue_number,
        "issue_repository": item.issue_repository,
        "issue_state": item.issue_state,
        "github_repository_id": item.github_repository_id,
        "author_id": item.author_id,
        "issue_labels": item.issue_labels,
        "issue_revision": item.issue_revision,
        "waiting_reason": source_wait_reason(item) if item.status == "queued" else "",
        "project": project_data(item.project),
        "title": item.title,
        "instructions": item.instructions,
        "priority": item.priority,
        "status": item.status,
        "created_at": item.created_at.isoformat(),
        "started_at": item.started_at.isoformat() if item.started_at else None,
        "finished_at": item.finished_at.isoformat() if item.finished_at else None,
        "branch_name": item.branch_name,
        "execution_ref": item.execution_ref,
        "result_url": item.result_url,
        "error_summary": item.error_summary,
    }
    if not include_claim:
        return data
    data["source_snapshot"] = item.source_snapshot
    data["claim_token"] = str(item.claim_token)
    data["repository_url"] = item.repository_url
    data["base_branch"] = item.base_branch
    return data


@api_view("POST")
def enqueue(request):
    data = read_body(request, ["project_id", "title", "instructions", "priority"])
    project_id = data.get("project_id")
    if type(project_id) is not int or not 0 < project_id < 2**63:
        message = "Send the numeric ID of an existing project."
        raise ValidationError({"project_id": message})
    fields = {
        "project": project_id,
        "title": string_field(data, "title"),
        "instructions": string_field(data, "instructions"),
        "priority": string_field(data, "priority", QueueItem.Priority.NORMAL),
    }
    form = QueueItemForm(fields)
    if form.is_valid():
        item = form.save()
        return JsonResponse({"item": item_data(item)}, status=201)
    errors = dict(form.errors)
    if "project" in errors:
        errors["project_id"] = errors.pop("project")
    return JsonResponse({"errors": errors}, status=400)


@api_view("POST")
def claim(request):
    data = read_body(request, ["execution_ref"])
    execution_ref = string_field(data, "execution_ref", max_length=200)
    item = claim_next(execution_ref=execution_ref, source=QueueItem.Source.MANUAL)
    if item is None:
        return JsonResponse({"item": None})
    return JsonResponse({"item": item_data(item, include_claim=True)})


@api_view("POST")
def finish(request, pk):
    data = read_body(request, ["claim_token", "status", "result_url", "error_summary"])
    claim_token = string_field(data, "claim_token")
    try:
        token = uuid.UUID(claim_token)
    except ValueError:
        message = "Send the claim token returned when claiming work."
        raise ValidationError({"claim_token": message})
    items = QueueItem.objects.exclude(source__in=READ_ONLY_SOURCES)
    if not items.filter(pk=pk).exists():
        return JsonResponse({"error": "Item not found."}, status=404)
    result = {
        "status": string_field(data, "status"),
        "result_url": string_field(data, "result_url", max_length=500),
        "error_summary": string_field(data, "error_summary"),
    }
    with transaction.atomic():
        updated = finish_item(item_id=pk, claim_token=token, **result)
        if not updated:
            message = "Item is not running under this claim."
            return JsonResponse({"error": message}, status=409)
        item = items.select_related("project").get(pk=pk)
        return JsonResponse({"item": item_data(item)})
