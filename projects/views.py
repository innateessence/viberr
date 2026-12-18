from collections import Counter
from copy import copy
from itertools import chain

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from credentials.models import APISettings
from runner_control.configuration import configuration_document, redact_fork_urls
from runner_control.findings import active_findings
from runner_control.plan_presentation import (
    form_presentation_error,
    present_configuration_payload,
    present_project_names,
)
from runner_control.services import json_digest
from runner_control.settings_forms import ProjectRunnerSettingsForm
from runner_control.settings_models import ProjectRunnerSettings, RunnerSettings
from work_queue.models import QueueItem

from .api import project_fork_url
from .forms import ProjectForm
from .models import Project, ValidationChecks
from .validators import display_fork_url


def present_project(project, configuration, configured):
    safe = copy(project)
    values = [
        project.name,
        project.repository_url,
        project.base_branch,
    ]
    data, error = present_configuration_payload(configuration, values)
    safe.name = data[0] if data is not None else "Project content unavailable"
    safe.repository_url = data[1] if data is not None else ""
    safe.base_branch = data[2] if data is not None else ""
    safe.fork_url = project_fork_url(project, configured) if data is not None else ""
    safe.fork_unavailable = bool(project.fork_url and not safe.fork_url)
    safe.fork_name = safe.fork_url.removeprefix("https://github.com/").removesuffix(
        ".git"
    )
    safe.sync_error = ""
    safe.analysis_sync_wait = ""
    if project.analysis_monitoring_enabled:
        if project.validation_profile != ValidationChecks.STDLIB:
            safe.analysis_sync_wait = (
                "Select Python 3.12 unittest checks to run analysis."
            )
        elif project.sync_analysis_failed:
            safe.analysis_sync_wait = (
                "Waiting for a successful scheduled base branch sync."
            )
    if project.issue_monitoring_enabled and project.sync_error:
        safe.sync_error = (
            "GitHub issue sync failed. Check issue import access and retry from Queue."
        )
    elif project.review_monitoring_enabled and project.sync_review_failed:
        safe.sync_error = "GitHub PR discovery failed. The next sync will retry."
    safe.presentation_error = error
    return safe


def project_forms_valid(form, runner_form):
    project_valid = form.is_valid()
    runner_valid = runner_form.is_valid()
    fork_url = display_fork_url(form["fork_url"].value())
    if fork_url:
        try:
            safe = redact_fork_urls(fork_url)
        except ValidationError:
            form.withhold_fork_url(
                "Credential redaction is unavailable. Check the credential key and saved GitHub credentials before saving this fork URL."
            )
        else:
            if safe != fork_url:
                form.withhold_fork_url(
                    "Enter a GitHub repository URL without credential material."
                )
    return project_valid and runner_valid and not form.errors


def present_form_errors(form, runner_form, configuration):
    fields = [*form.errors.values(), *runner_form.errors.values()]
    errors = [str(error) for error in chain.from_iterable(fields)]
    safe, error = present_configuration_payload(configuration, errors)
    return safe if safe is not None else []


def locked_projects():
    RunnerSettings.objects.get_or_create(pk=1)
    RunnerSettings.objects.select_for_update().get(pk=1)
    return Project.objects.select_for_update()


def import_credential_version():
    credential = (
        APISettings.objects.filter(pk=1)
        .values_list("github_credential_id", "github_credential__revoked_at")
        .first()
    )
    credential_id, revoked_at = credential or (None, None)
    return credential_id, bool(revoked_at)


def project_edit_version(project, import_credential, effective_checks=None):
    # Credential deletion and revocation can invalidate forms without changing the project timestamp.
    return json_digest(
        [
            project.pk,
            project.updated_at.isoformat(),
            project.monitored,
            project.fix_issues,
            project.review_prs,
            project.analyze_project,
            project.publish_reviews,
            project.file_issues,
            project.validation_profile,
            effective_checks,
            project.max_open_prs,
            project.fork_url,
            project.github_fork_authority_version,
            project.credential_id,
            bool(project.credential_id and project.credential.revoked_at),
            import_credential,
        ]
    )


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("fork_url")
def project_list(request):
    route = request.resolver_match.url_name
    if (
        request.method == "GET"
        and route == "home"
        and any(key in request.GET for key in ("q", "status", "project", "priority"))
    ):
        return redirect(reverse("index") + "?" + request.GET.urlencode())
    form = ProjectForm(request.POST if request.method == "POST" else None)
    runner_form = ProjectRunnerSettingsForm(
        request.POST if request.method == "POST" else None, prefix="runner"
    )
    with transaction.atomic():
        configuration = configuration_document()
        if request.method == "POST" and project_forms_valid(form, runner_form):
            project = form.save()
            runner_form.save(project)
            messages.success(request, "Project created. You can now add work to it.")
            return redirect(route)
    form_error = form_presentation_error(
        form, configuration
    ) or form_presentation_error(runner_form, configuration)
    import_credential = import_credential_version()
    projects = (
        Project.objects.select_related("credential")
        .defer("credential__encrypted_payload")
        .annotate(
            pending_count=Count(
                "items",
                filter=Q(
                    items__status=QueueItem.Status.QUEUED,
                    items__deleted_at__isnull=True,
                ),
            )
        )
    )
    configured = {entry["project_id"]: entry for entry in configuration["projects"]}
    names = present_project_names({project.pk: project.name for project in projects})
    finding_counts = Counter()
    if any(
        project.review_monitoring_enabled or project.analysis_monitoring_enabled
        for project in projects
    ):
        for group in active_findings():
            finding_counts[group["project_id"]] += len(group["findings"])
    rows = []
    for project in projects:
        row = present_project(project, configuration, configured.get(project.pk, {}))
        row.name = names[project.pk]
        row.edit_version = project_edit_version(project, import_credential)
        row.finding_count = finding_counts[project.pk]
        checks = project.validation_profile
        row.checks_label = (
            ValidationChecks.from_policy(checks).label
            if checks
            else "Checks from runner"
        )
        row.native_issue_work_available = (
            project.issue_monitoring_enabled
            and checks != ValidationChecks.UNSUPPORTED
            and not row.fork_unavailable
        )
        rows.append(row)
    context = {
        "form": form,
        "runner_form": runner_form,
        "projects": rows,
        "queued_status": QueueItem.Status.QUEUED,
        "form_unavailable": form_error,
        "form_presentation_errors": (
            present_form_errors(form, runner_form, configuration) if form_error else []
        ),
    }
    response = render(request, "projects/index.html", context)
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def set_monitoring(request, pk):
    states = request.POST.getlist("monitored")
    if states not in (["on"], ["off"]):
        return HttpResponseBadRequest("Choose whether to turn monitoring on or off.")
    monitored = states == ["on"]
    with transaction.atomic():
        project = get_object_or_404(locked_projects(), pk=pk)
        edit_version = project_edit_version(project, import_credential_version())
        if request.POST.get("edit_version") != edit_version:
            messages.error(
                request,
                "This monitoring change is out of date. Use the current project controls.",
            )
        elif project.monitored != monitored:
            project.monitored = monitored
            project.save(update_fields=["monitored", "updated_at"])
            messages.success(
                request, "Monitoring resumed." if monitored else "Monitoring paused."
            )
    return redirect("home")


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("fork_url")
def edit_project(request, pk):
    data = request.POST if request.method == "POST" else None
    with transaction.atomic():
        projects = locked_projects() if data is not None else Project.objects.all()
        project = get_object_or_404(projects, pk=pk)
        configuration = configuration_document()
        effective = next(
            entry
            for entry in configuration["projects"]
            if entry["project_id"] == project.pk
        )
        current_checks = effective["validation_profile"]
        edit_version = project_edit_version(
            project, import_credential_version(), current_checks
        )
        if data is not None and data.get("edit_version") != edit_version:
            messages.error(
                request,
                "This project edit is out of date. Review the current settings and submit your changes again.",
            )
            return redirect("edit_project", pk=pk)
        form = ProjectForm(data, instance=project, current_checks=current_checks)
        saved = ProjectRunnerSettings.objects.filter(project=project).first()
        runner_form = ProjectRunnerSettingsForm(data, instance=saved, prefix="runner")
        if (
            data is None
            and project.fork_url
            and not project_fork_url(project, effective)
        ):
            form.withhold_fork_url()
        if data is not None and project_forms_valid(form, runner_form):
            form.save()
            runner_form.save(project)
            messages.success(request, "Project updated.")
            return redirect("project_list")
        displayed_project = present_project(project, configuration, effective)
    safe, error = present_configuration_payload(
        configuration, effective, preserve_secret_versions=True
    )
    effective = safe if safe is not None else {"effective": {}, "errors": []}
    form_error = form_presentation_error(
        form, configuration
    ) or form_presentation_error(runner_form, configuration)
    display = [
        {"label": field.replace("_id", "").replace("_", " ").title(), "value": value}
        for field, value in effective.get("effective", {}).items()
    ]
    context = {
        "form": form,
        "runner_form": runner_form,
        "edit_version": edit_version,
        "project": displayed_project,
        "form_unavailable": form_error,
        "form_presentation_errors": (
            present_form_errors(form, runner_form, configuration) if form_error else []
        ),
        "effective_unavailable": error,
        "effective_configuration": effective,
        "effective_display": display,
        "show_coding_errors": project.fix_issues
        or not (project.review_prs or project.analyze_project),
        "show_review_errors": project.review_monitoring_enabled,
        "show_analysis_errors": project.analysis_monitoring_enabled,
    }
    response = render(request, "projects/edit.html", context)
    response["Cache-Control"] = "no-store"
    return response
