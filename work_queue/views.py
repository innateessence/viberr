from typing import cast
from urllib.parse import urlencode

from django.contrib import messages
from django.core import signing
from django.core.paginator import Paginator
from django.forms import ModelChoiceField
from django.db.models import Count, OuterRef, Q, Subquery
from django.core.exceptions import ValidationError
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.generic import ListView
from django.utils.decorators import method_decorator
from django.db import DatabaseError

from projects.models import Project
from projects.validators import normalize_repository_url
from runner_control.automatic_presentation import automatic_diagnostic
from runner_control.models import Run
from runner_control.plan_presentation import (
    WorkspaceRedaction,
    eligible_queue_items,
    queue_profile_documents,
    queue_project_access,
)
from viberr_app.workspace_navigation import return_link, return_query

from .decisions import READINESS_CHOICES, READINESS_LABELS
from .forms import QueueItemForm
from .models import ImportJob, QueueItem
from .readiness_presentation import (
    BULK_SALT,
    ROW_SALT,
    apply_readiness_text,
    apply_work_statuses,
    finish_readiness_content,
    matching_readiness_ids,
    queue_readiness_rows,
    queue_runner_waits,
    readiness_content,
    readiness_project_warnings,
    readiness_text,
    stale_reset_snapshot,
)
from .services import (
    change_issue_readiness,
    delete_queue_item,
    reset_stale_issues,
)
from .import_jobs import enqueue_import

MAX_QUEUE_RETURN_QUERY_LENGTH = 2000


def review_pull_url(item):
    if (
        not item.pull_number
        or not item.github_repository_id
        or item.github_repository_id != item.project.github_repository_id
        or not item.project.github_owner_id
    ):
        return ""
    try:
        repository = normalize_repository_url(item.project.repository_url)
    except ValidationError:
        return ""
    return f"{repository.removesuffix('.git')}/pull/{item.pull_number}"


@sensitive_variables()
def queue_display(items, projects, query, latest_import, form):
    manual_fields = (
        "title",
        "instructions",
        "error_summary",
        "branch_name",
        "result_url",
    )
    fields = (*manual_fields, "issue_repository")
    fields_submitted = ("title", "instructions")
    submission = (
        [form[name].value() for name in fields_submitted] if form.is_bound else []
    )
    errors = [
        f"{field.label}: {error}" for field in form for error in field.errors
    ] + list(form.non_field_errors())
    redaction = WorkspaceRedaction()
    for item in items:
        item.error_summary = redaction.redact_catalog_echoes(
            item.latest_documentation_urls,
            (
                automatic_diagnostic(item.error_summary)
                if getattr(item, "automatic_blocked", False)
                else item.error_summary
            ),
        )
        item.automatic_reason = redaction.redact_catalog_echoes(
            item.latest_documentation_urls, getattr(item, "automatic_reason", "")
        )
        if item.readiness.get("reason"):
            item.readiness["reason"] = redaction.redact_catalog_echoes(
                item.latest_documentation_urls, item.readiness["reason"]
            )
    data, error = redaction.present(
        [
            query,
            [[project.name, project.repository_url] for project in projects],
            [
                (
                    [getattr(item, field) for field in fields]
                    if item.source
                    not in (QueueItem.Source.PULL, QueueItem.Source.ANALYSIS)
                    else [getattr(item, "review_url", "")]
                )
                for item in items
            ],
            latest_import.summary if latest_import else {},
            submission,
            errors,
            [readiness_text(item.readiness) for item in items],
            [item.automatic_reason for item in items],
        ],
        secrets=[
            token
            for item in items
            if item.claim_token
            for token in (str(item.claim_token), item.claim_token.hex)
        ],
    )
    safe_items = data[2] if data is not None else [None] * len(items)
    for item, values in zip(items, safe_items, strict=True):
        if item.source == QueueItem.Source.PULL:
            if values is None or item.review_url != values[0]:
                item.review_url = ""
        elif item.source != QueueItem.Source.ANALYSIS:
            for field, value in zip(fields, values or [""] * len(fields), strict=True):
                if field in ("result_url", "issue_repository") and value != getattr(
                    item, field
                ):
                    value = ""
                setattr(item, field, value)
            if values is None:
                item.title = f"Work item #{item.pk}"
    safe_projects = data[1] if data is not None else [None] * len(projects)
    by_pk = {}
    for project, values in zip(projects, safe_projects, strict=True):
        name, repository = (
            values if values is not None else (f"Project #{project.pk}", "")
        )
        project.name = name
        project.repository_url = (
            project.repository_url if repository == project.repository_url else ""
        )
        by_pk[project.pk] = project
    for item in items:
        if item.project_id in by_pk:
            item.project = by_pk[item.project_id]
        else:
            item.project.name = f"Project #{item.project_id}"
            item.project.repository_url = ""
    if data is not None:
        for item, texts, reason in zip(items, data[6], data[7], strict=True):
            item.readiness = apply_readiness_text(item.readiness, texts)
            item.automatic_reason = reason
    else:
        for item in items:
            item.readiness = {}
            item.automatic_reason = ""
    if form.is_bound:
        submitted = form.data.copy()
        values = data[4] if data is not None else ["", ""]
        for field, value in zip(fields_submitted, values, strict=True):
            submitted[field] = value
        form.data = submitted
    return (
        (data[0], data[3], data[5], error) if data is not None else ("", {}, [], error)
    )


class Index(ListView):
    def get(self, request, *args, **kwargs):
        return self.render_queue(request, QueueItemForm())

    def render_queue(self, request, form):
        items = QueueItem.objects.select_related("project")
        projects = Project.objects.all()
        documents = (
            list(queue_profile_documents())
            if QueueItem.objects.filter(status=QueueItem.Status.QUEUED).exists()
            else []
        )
        followup_configurations: dict[int, list[dict]] = {}
        project_access = queue_project_access(
            documents=documents, followup_configurations=followup_configurations
        )
        eligible = eligible_queue_items(
            project_access,
            followup_configurations=followup_configurations,
            include_triage=True,
        )
        counts_by_workflow = dict(
            eligible.order_by().values_list("needs_triage").annotate(total=Count("pk"))
        )
        queue_count = counts_by_workflow.get(False, 0)
        triage_count = counts_by_workflow.get(True, 0)
        active_slot = (
            bool(queue_count or triage_count)
            and Run.objects.filter(active_slot=1).exists()
        )
        query = request.GET.get("q", "").strip()
        if "\x00" in query:
            query = ""
        priority = request.GET.get("priority", "")
        status = request.GET.get("status", "")
        readiness = request.GET.get("readiness", "")
        if readiness not in READINESS_LABELS:
            readiness = ""
        project_values = request.GET.getlist("project")
        project = project_values[0] if len(project_values) == 1 else ""
        scope_valid = len(project_values) <= 1 and (
            not project
            or _queue_project_id(project)
            and projects.filter(pk=project).exists()
        )
        if not scope_valid:
            project = ""
        if priority not in QueueItem.Priority.values:
            priority = ""
        if status not in QueueItem.Status.values:
            status = ""
        if query:
            matching_text = Q(title__icontains=query) | (
                Q(instructions__icontains=query)
                & ~Q(source__in=(QueueItem.Source.PULL, QueueItem.Source.ANALYSIS))
            )
            items = items.filter(matching_text)
        if priority:
            items = items.filter(priority=priority)
        if project:
            items = items.filter(project_id=project)
        if readiness:
            items = items.filter(
                pk__in=matching_readiness_ids(
                    items, readiness, project_access, followup_configurations
                )
            )
        counts = dict(items.values_list("status").annotate(total=Count("pk")))
        if status:
            items = items.filter(status=status)
        latest_run = Run.objects.filter(item_id=OuterRef("pk")).order_by(
            "-created_at", "-pk"
        )
        items = items.annotate(
            latest_run_id=Subquery(latest_run.values("pk")[:1]),
            latest_fix_intent=Subquery(
                latest_run.values("configuration_snapshot__fix_intent")[:1]
            ),
            latest_followup=Subquery(
                latest_run.values("configuration_snapshot__followup")[:1]
            ),
            latest_documentation_urls=Subquery(
                latest_run.values("configuration_snapshot__documentation_urls")[:1]
            ),
        )
        page = Paginator(items, 25).get_page(request.GET.get("page"))
        items = list(page)
        apply_work_statuses(items)
        rows, facts = queue_readiness_rows(
            items, project_access, followup_configurations
        )
        runner_waits, ambiguous_waits = queue_runner_waits(
            items, rows, documents, active_slot=active_slot
        )
        for item in items:
            state, reason, _, wait = rows.get(item.pk, ("", "", "", ""))
            item.readiness = (
                readiness_content(item, state, reason, facts) if state else {}
            )
            item.waiting_reason = wait
            item.runner_wait_reason = runner_waits.get(item.pk, "")
            if item.source == QueueItem.Source.ANALYSIS:
                item.is_analysis = True
                continue
            if item.source == QueueItem.Source.PULL:
                item.review_title = (
                    f"Review PR #{item.pull_number}"
                    if item.pull_number
                    else "Review PR"
                )
                item.review_url = review_pull_url(item)
                continue
            followup = (
                item.followup
                if item.status == QueueItem.Status.QUEUED
                else item.latest_followup
            )
            if isinstance(followup, dict):
                pull_number = followup.get("pull_number")
                event = followup.get("event")
                kind = event.get("kind") if isinstance(event, dict) else None
                labels = {"review": "Changes requested", "workflow": "CI failed"}
                label = labels.get(kind) if isinstance(kind, str) else None
                if label and type(pull_number) is int and pull_number > 0:
                    item.followup_number = pull_number
                    item.followup_label = label
        latest_import = (
            ImportJob.objects.filter(scheduled=False).order_by("-pk").first()
        )
        projects = list(projects)
        query, import_summary, form_errors, presentation_error = queue_display(
            items, projects, query, latest_import, form
        )
        for item in items:
            if item.pk in rows:
                item.readiness = finish_readiness_content(
                    item, item.readiness, rows[item.pk][0]
                )
        stale_reset = stale_reset_snapshot(project) if scope_valid else None
        safe_names = {saved.pk: saved.name for saved in projects}
        if stale_reset is not None:
            stale_reset["scope"] = (
                safe_names.get(int(project), f"Project #{project}")
                if project
                else "All projects"
            )
        project_choice = cast(ModelChoiceField, form.fields["project"])
        project_choice.label_from_instance = lambda saved: (
            f"{safe_names.get(saved.pk, 'Project')} (#{saved.pk})"
        )
        filters = {
            "q": query,
            "priority": priority,
            "project": project,
            "readiness": readiness,
        }
        filters = {key: value for key, value in filters.items() if value}
        total = sum(counts.values())
        statuses = [
            (value, "Failed or blocked" if value == QueueItem.Status.FAILED else label)
            for value, label in QueueItem.Status.choices
        ]
        status_links = [
            {
                "value": value,
                "label": label,
                "query": urlencode({**filters, "status": value} if value else filters),
                "count": counts.get(value, 0) if value else total,
            }
            for value, label in [("", "All work"), *statuses]
        ]
        if status:
            filters["status"] = status
        filter_query = urlencode(filters)
        return_params = {**filters, "page": page.number} if page.number > 1 else filters
        back_query = return_query("index", urlencode(return_params))
        if len(back_query) > MAX_QUEUE_RETURN_QUERY_LENGTH:
            back_query = return_query(
                "index",
                urlencode({key: value for key, value in filters.items() if key != "q"}),
            )
        context = {
            "latest_import": latest_import,
            "import_summary": import_summary,
            "presentation_error": presentation_error,
            "queue_total": QueueItem.objects.filter(
                status=QueueItem.Status.QUEUED
            ).count(),
            "form": form,
            "form_errors": form_errors,
            "items": items,
            "page": page,
            "filter_query": filter_query,
            "back_query": back_query,
            "queue_count": queue_count,
            "triage_count": triage_count,
            "active_slot": active_slot,
            "mixed_runner_waits": ambiguous_waits,
            "query": query,
            "priority": priority,
            "status": status,
            "status_label": dict(statuses).get(status, ""),
            "statuses": statuses,
            "status_links": status_links,
            "clear_filters_query": urlencode({"status": status}) if status else "",
            "priorities": QueueItem.Priority.choices,
            "project": project,
            "projects": projects,
            "readiness": readiness,
            "readiness_choices": READINESS_CHOICES,
            "readiness_project_warnings": readiness_project_warnings(rows, items),
            "stale_reset": stale_reset,
            "has_projects": bool(projects),
            "filtered": bool(filters),
        }
        response = render(request, "work_queue/index.html", context)
        response["Cache-Control"] = "no-store"
        return response

    @method_decorator(sensitive_post_parameters("title", "instructions"))
    def post(self, request, *args, **kwargs):
        form = QueueItemForm(request.POST)
        if not form.is_valid():
            return self.render_queue(request, form)
        form.save()
        messages.success(request, "Work item added to your queue.")
        return redirect("index")


def _queue_project_id(value):
    if value.isascii() and value.isdecimal() and len(value) <= 19:
        number = int(value)
        if 0 < number < 2**63 and str(number) == value:
            return number
    return None


@require_POST
@sensitive_post_parameters("version")
def issue_readiness(request, pk):
    actions = request.POST.getlist("action")
    versions = request.POST.getlist("version")
    if (
        len(actions) != 1
        or actions[0] not in ("ignore", "restore", "reset", "reassess")
        or len(versions) != 1
    ):
        return HttpResponseBadRequest("Invalid issue readiness action.")
    try:
        item_id, project_id, version = signing.loads(versions[0], salt=ROW_SALT)
    except signing.BadSignature:
        return HttpResponseBadRequest("Invalid issue readiness action.")
    if item_id != pk:
        return HttpResponseBadRequest("Invalid issue readiness action.")
    back_url, _, _ = return_link(request, "index")
    action = actions[0]
    if change_issue_readiness(
        item_id=pk, project_id=project_id, version=version, action=action
    ):
        label = {
            "ignore": "Issue ignored.",
            "restore": "Issue restored.",
            "reset": "Issue reset for assessment.",
            "reassess": "Issue queued for reassessment.",
        }
        messages.success(request, label[action])
    else:
        messages.info(
            request,
            "Issue changed or this action is no longer available. Review its current readiness.",
        )
    return redirect(back_url)


@require_POST
@sensitive_post_parameters("snapshot")
def reset_stale_issues_view(request):
    scopes = request.POST.getlist("scope")
    snapshots = request.POST.getlist("snapshot")
    if len(scopes) != 1 or len(snapshots) != 1:
        return HttpResponseBadRequest("Invalid stale issue snapshot.")
    scope = scopes[0]
    project_id = _queue_project_id(scope)
    if scope != "all" and project_id is None:
        return HttpResponseBadRequest("Invalid stale issue scope.")
    try:
        shown_scope, rows = signing.loads(snapshots[0], salt=BULK_SALT)
    except signing.BadSignature:
        return HttpResponseBadRequest("Invalid stale issue snapshot.")
    if shown_scope != scope:
        return HttpResponseBadRequest("Invalid stale issue scope.")
    count = reset_stale_issues(rows, project_id=project_id)
    if count:
        messages.success(
            request,
            f"Reset {count} stale issue{'s' if count != 1 else ''} for assessment.",
        )
    else:
        messages.info(request, "No stale issues from this snapshot could be reset.")
    back_url, _, _ = return_link(request, "index")
    return redirect(back_url)


@require_POST
def sync_issues(request):
    back_url, _, _ = return_link(request, "index")
    try:
        enqueue_import()
    except DatabaseError:
        messages.error(
            request,
            "Unable to start GitHub sync. Please try again shortly.",
        )
        return redirect(back_url)
    messages.success(
        request,
        "GitHub sync queued for monitored projects with Fix issues or Review PRs enabled. "
        "Refresh the queue shortly to see new items.",
    )
    return redirect(back_url)


@require_POST
def remove_item(request, pk):
    item = get_object_or_404(QueueItem, pk=pk)
    try:
        delete_queue_item(item)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
        return redirect("index")
    messages.success(request, "Work item removed from your queue.")
    return redirect("index")
