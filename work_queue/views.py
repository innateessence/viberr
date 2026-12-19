from urllib.parse import urlencode

from django.contrib import messages
from django.db.models import Count, OuterRef, Q, Subquery
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.generic import ListView
from django.db import DatabaseError

from projects.models import Project, ValidationChecks
from projects.validators import normalize_repository_url
from runner_control.configuration import UNSUPPORTED_CHECKS_MESSAGE
from runner_control.models import Run
from runner_control.plan_presentation import (
    MIXED_RUNNER_WAITS,
    analysis_queue_project_ids,
    eligible_queue_items,
    queued_gate_wait_reason,
    review_queue_project_ids,
)
from runner_control.publication_services import outstanding_project_counts

from .forms import QueueItemForm
from .models import ImportJob, QueueItem
from .services import (
    REVIEW_WAIT_REASON,
    delete_queue_item,
    item_capacity_wait_reason,
    source_wait_reason,
)
from .import_jobs import enqueue_import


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


class Index(ListView):
    def get(self, request, *args, **kwargs):
        return self.render_queue(request, QueueItemForm())

    def render_queue(self, request, form):
        items = QueueItem.objects.select_related("project")
        projects = Project.objects.all()
        review_project_ids = review_queue_project_ids()
        analysis_project_ids = analysis_queue_project_ids()
        queue_count = eligible_queue_items(
            review_project_ids, analysis_project_ids
        ).count()
        gate_reason = ""
        if queue_count:
            gate_reason = (
                "Waiting for the active task to finish."
                if Run.objects.filter(active_slot=1).exists()
                else queued_gate_wait_reason()
            )
        query = request.GET.get("q", "").strip()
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
        filters = {"q": query, "priority": priority, "project": project}
        filters = {key: value for key, value in filters.items() if value}
        status_options = [("", "All work"), *QueueItem.Status.choices]
        status_links = []
        for value, label in status_options:
            params = {**filters, "status": value} if value else filters
            status_links.append(
                {
                    "value": value,
                    "label": label,
                    "query": urlencode(params),
                    "count": counts.get(value, 0) if value else sum(counts.values()),
                }
            )
        if status:
            items = items.filter(status=status)
        latest_run = Run.objects.filter(item_id=OuterRef("pk")).order_by(
            "-created_at", "-pk"
        )
        items = items.annotate(
            latest_run_id=Subquery(latest_run.values("pk")[:1]),
            latest_followup=Subquery(
                latest_run.values("configuration_snapshot__followup")[:1]
            ),
        )
        items = list(items)
        outstanding = outstanding_project_counts(
            item.project
            for item in items
            if item.status == QueueItem.Status.QUEUED
            and item.source not in (QueueItem.Source.PULL, QueueItem.Source.ANALYSIS)
            and (
                item.project.fix_issues
                or not (item.project.review_prs or item.project.analyze_project)
            )
        )
        for item in items:
            if item.source == QueueItem.Source.ANALYSIS:
                item.is_analysis = True
                if item.status == QueueItem.Status.QUEUED:
                    item.waiting_reason = source_wait_reason(item)
                    if (
                        not item.waiting_reason
                        and item.project_id not in analysis_project_ids
                    ):
                        item.waiting_reason = (
                            "Check the model and GitHub read access in Coding Runners."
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
                    item.waiting_reason = source_wait_reason(item)
                    if (
                        not item.waiting_reason
                        and item.project_id not in review_project_ids
                    ):
                        item.waiting_reason = f"{REVIEW_WAIT_REASON} Check the model and GitHub read credential in Coding Runners."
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
            item.waiting_reason = (
                source_wait_reason(item)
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
                or item_capacity_wait_reason(item, outstanding)
                if item.status == QueueItem.Status.QUEUED
                else ""
            )
            item.runner_wait_reason = (
                gate_reason
                if item.status == QueueItem.Status.QUEUED and not item.waiting_reason
                else ""
            )
        context = {
            "latest_import": ImportJob.objects.filter(scheduled=False)
            .order_by("-pk")
            .first(),
            "queue_total": QueueItem.objects.filter(
                status=QueueItem.Status.QUEUED
            ).count(),
            "form": form,
            "items": items,
            "has_task_details": any(
                item.source not in (QueueItem.Source.PULL, QueueItem.Source.ANALYSIS)
                for item in items
            ),
            "queue_count": queue_count,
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
            "has_projects": projects.exists(),
            "filtered": bool(query or priority or project or status),
        }
        response = render(request, "work_queue/index.html", context)
        response["Cache-Control"] = "no-store"
        return response

    def post(self, request, *args, **kwargs):
        form = QueueItemForm(request.POST)
        if not form.is_valid():
            return self.render_queue(request, form)
        form.save()
        messages.success(request, "Work item added to your queue.")
        return redirect("index")


@require_POST
def sync_issues(request):
    try:
        enqueue_import()
    except DatabaseError:
        messages.error(
            request,
            "Unable to start GitHub sync. Please try again shortly.",
        )
        return redirect("index")
    messages.success(
        request,
        "GitHub sync queued for monitored projects with Fix issues or Review PRs enabled. "
        "Refresh the queue shortly to see new items.",
    )
    return redirect("index")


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
