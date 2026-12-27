from typing import cast
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.forms import ModelChoiceField
from django.db.models import Count, OuterRef, Q, Subquery
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.generic import ListView
from django.utils.decorators import method_decorator
from django.db import DatabaseError

from projects.models import Project, ProjectMode, ValidationChecks
from projects.validators import normalize_repository_url
from runner_control.configuration import UNSUPPORTED_CHECKS_MESSAGE
from runner_control.models import Run
from runner_control.plan_presentation import (
    AUTOMATIC_OUTCOME_LABELS,
    MIXED_RUNNER_WAITS,
    NO_ENABLED_RUNNER,
    eligible_queue_items,
    present_workspace_payload,
    queue_project_access,
    queued_gate_wait_reason,
)
from runner_control.publication_services import outstanding_project_counts
from viberr_app.workspace_navigation import return_link, return_query

from .forms import QueueItemForm
from .models import ImportJob, QueueItem
from .services import (
    REVIEW_WAIT_REASON,
    delete_queue_item,
    item_capacity_wait_reason,
    source_wait_reason,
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


def queue_access_wait(
    item: QueueItem, workflow: str, project_access: dict[str, set[int]]
) -> str:
    if item.project_id in project_access[workflow]:
        return ""
    if item.project.mode == ProjectMode.OBSERVE:
        return "Project is in Observe mode."
    if item.project_id not in project_access["approved"]:
        return "Confirm the runner, account and source access in Projects."
    if workflow == "review":
        return f"{REVIEW_WAIT_REASON} Check the model and GitHub read credential in Code Runners."
    if workflow == "analysis":
        return "Check the model and GitHub read access in Code Runners."
    if item.project.mode != ProjectMode.CONTRIBUTE or not item.project.publish_prs:
        return "Check the implementation model, supported checks and GitHub read access in Code Runners."
    return "Check Code Runners and GitHub publication access in Projects."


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
    data, error = present_workspace_payload(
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
        followup_configurations: dict[int, list[dict]] = {}
        project_access = queue_project_access(
            followup_configurations=followup_configurations
        )
        queue_count = eligible_queue_items(
            project_access,
            followup_configurations=followup_configurations,
        ).count()
        gate_reason = ""
        active_slot = False
        if queue_count:
            active_slot = Run.objects.filter(active_slot=1).exists()
            gate_reason = (
                "Waiting for the active task to finish."
                if active_slot
                else queued_gate_wait_reason(no_runners=NO_ENABLED_RUNNER)
            )
        query = request.GET.get("q", "").strip()
        if "\x00" in query:
            query = ""
        priority = request.GET.get("priority", "")
        status = request.GET.get("status", "")
        project = request.GET.get("project", "")
        if not project.isascii() or not project.isdecimal() or len(project) > 18:
            project = ""
        if project and not projects.filter(pk=project).exists():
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
        counts = dict(items.values_list("status").annotate(total=Count("pk")))
        if status:
            items = items.filter(status=status)
        latest_run = Run.objects.filter(item_id=OuterRef("pk")).order_by(
            "-created_at", "-pk"
        )
        items = items.annotate(
            latest_run_id=Subquery(latest_run.values("pk")[:1]),
            latest_native_outcome=Subquery(latest_run.values("native_outcome")[:1]),
            latest_fix_intent=Subquery(
                latest_run.values("configuration_snapshot__fix_intent")[:1]
            ),
            latest_followup=Subquery(
                latest_run.values("configuration_snapshot__followup")[:1]
            ),
        )
        page = Paginator(items, 25).get_page(request.GET.get("page"))
        items = list(page)
        outstanding = outstanding_project_counts(
            item.project
            for item in items
            if item.status == QueueItem.Status.QUEUED
            and item.project_id in project_access["native"]
            and item.source not in (QueueItem.Source.PULL, QueueItem.Source.ANALYSIS)
        )
        for item in items:
            if item.status == QueueItem.Status.FAILED:
                item.automatic_outcome = AUTOMATIC_OUTCOME_LABELS.get(
                    item.latest_native_outcome, ""
                )
            if item.source == QueueItem.Source.ANALYSIS:
                item.is_analysis = True
                if item.status == QueueItem.Status.QUEUED:
                    item.waiting_reason = source_wait_reason(item) or queue_access_wait(
                        item, "analysis", project_access
                    )
                    if not item.waiting_reason:
                        item.runner_wait_reason = gate_reason
                continue
            if item.source == QueueItem.Source.PULL:
                item.review_title = (
                    f"Review PR #{item.pull_number}"
                    if item.pull_number
                    else "Review PR"
                )
                item.review_url = review_pull_url(item)
                item.runner_wait_reason = ""
                if item.status == QueueItem.Status.QUEUED:
                    item.waiting_reason = source_wait_reason(item) or queue_access_wait(
                        item, "review", project_access
                    )
                    if not item.waiting_reason:
                        item.runner_wait_reason = gate_reason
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
            selected_followup = (
                next(
                    (
                        configuration
                        for configuration in followup_configurations.get(
                            item.project_id, ()
                        )
                        if not source_wait_reason(
                            item, followup_configuration=configuration
                        )
                    ),
                    None,
                )
                if item.status == QueueItem.Status.QUEUED and item.followup
                else None
            )
            item.waiting_reason = (
                source_wait_reason(item, followup_configuration=selected_followup)
                or (
                    "Native coding requires Fix issues on this project."
                    if item.project.analyze_project and not item.project.fix_issues
                    else ""
                )
                or (
                    "Native coding is disabled for this review-only project."
                    if item.project.review_prs and not item.project.fix_issues
                    else ""
                )
                or (
                    UNSUPPORTED_CHECKS_MESSAGE
                    if item.project.validation_profile == ValidationChecks.UNSUPPORTED
                    else ""
                )
                or (
                    "Pull request repairs require GitHub pull request publication."
                    if item.followup
                    and (
                        item.project.mode != ProjectMode.CONTRIBUTE
                        or not item.project.publish_prs
                    )
                    else ""
                )
                or queue_access_wait(item, "native", project_access)
                or item_capacity_wait_reason(
                    item, outstanding, followup_configuration=selected_followup
                )
                if item.status == QueueItem.Status.QUEUED
                else ""
            )
            item.runner_wait_reason = (
                gate_reason
                if item.status == QueueItem.Status.QUEUED and not item.waiting_reason
                else ""
            )
        latest_import = (
            ImportJob.objects.filter(scheduled=False).order_by("-pk").first()
        )
        projects = list(projects)
        query, import_summary, form_errors, presentation_error = queue_display(
            items, projects, query, latest_import, form
        )
        safe_names = {saved.pk: saved.name for saved in projects}
        project_choice = cast(ModelChoiceField, form.fields["project"])
        project_choice.label_from_instance = lambda saved: (
            f"{safe_names.get(saved.pk, 'Project')} (#{saved.pk})"
        )
        filters = {"q": query, "priority": priority, "project": project}
        filters = {key: value for key, value in filters.items() if value}
        total = sum(counts.values())
        status_links = [
            {
                "value": value,
                "label": label,
                "query": urlencode({**filters, "status": value} if value else filters),
                "count": counts.get(value, 0) if value else total,
            }
            for value, label in [("", "All work"), *QueueItem.Status.choices]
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
            "active_slot": active_slot,
            "no_enabled_runner": gate_reason == NO_ENABLED_RUNNER,
            "mixed_runner_waits": gate_reason == MIXED_RUNNER_WAITS,
            "query": query,
            "priority": priority,
            "status": status,
            "statuses": QueueItem.Status.choices,
            "status_links": status_links,
            "clear_filters_query": urlencode({"status": status}) if status else "",
            "priorities": QueueItem.Priority.choices,
            "project": project,
            "projects": projects,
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
