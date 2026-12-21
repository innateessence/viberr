from collections import Counter
from copy import copy
from dataclasses import replace
from itertools import chain

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from credentials.models import APISettings
from runner_control.configuration import (
    configuration_document,
    configuration_for_settings,
    redact_fork_urls,
)
from runner_control.findings import active_findings
from runner_control.plan_presentation import (
    NO_ENABLED_RUNNER,
    form_presentation_error,
    present_configuration_payload,
    present_workspace_payload,
)
from runner_control.services import json_digest
from runner_control.settings_forms import ProjectRunnerSettingsForm
from runner_control.settings_models import ProjectRunnerSettings, RunnerSettings
from vibearr_app.workspace_navigation import return_link, return_query
from work_queue.models import QueueItem

from .api import project_fork_url
from .forms import ProjectForm
from .models import Project, ValidationChecks
from .overview import (
    VIEW_OPTIONS,
    WORKFLOW_OPTIONS,
    ProjectFilters,
    fill_overview,
    overview_projects,
    project_publications,
)
from .validators import display_fork_url, normalize_repository_url


def project_display_values(project, configured):
    return [
        project.name,
        project.repository_url,
        project.base_branch,
        project_fork_url(project, configured),
    ]


def project_display(project, data, error):
    safe = copy(project)
    safe.name = data[0] if data is not None else "Project content unavailable"
    try:
        safe.repository_url = (
            normalize_repository_url(data[1]) if data is not None else ""
        )
    except ValidationError:
        safe.repository_url = ""
    safe.base_branch = data[2] if data is not None else ""
    safe.fork_url = data[3] if data is not None and data[3] == project.fork_url else ""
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


def present_project(project, configuration, configured):
    values = project_display_values(project, configured)
    data, error = present_configuration_payload(configuration, values)
    return project_display(project, data, error)


@sensitive_variables()
def overview_display(projects, configuration, publications, search):
    configured = {entry["project_id"]: entry for entry in configuration["projects"]}
    values = [
        project_display_values(project, configured.get(project.pk, {}))
        for project in projects
    ]
    data, error = present_workspace_payload(
        [
            search,
            *(
                [*fields, [pull["url"] for pull in publications[project.pk][1]]]
                for project, fields in zip(projects, values, strict=True)
            ),
        ]
    )
    if data is not None:
        return data[0], data[1:], error
    return "", [None] * len(projects), error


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


def present_form_errors(form, runner_form, configuration, *, lock_credentials=True):
    fields = [*form.errors.values(), *runner_form.errors.values()]
    errors = [str(error) for error in chain.from_iterable(fields)]
    safe, error = present_configuration_payload(
        configuration, errors, lock_credentials=lock_credentials
    )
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
    form = ProjectForm(request.POST if request.method == "POST" else None)
    runner_form = ProjectRunnerSettingsForm(
        request.POST if request.method == "POST" else None, prefix="runner"
    )
    with transaction.atomic():
        if request.method == "POST":
            configuration = configuration_document()
            if project_forms_valid(form, runner_form):
                project = form.save()
                runner_form.save(project)
                messages.success(
                    request, "Project created. You can now add work to it."
                )
                return redirect(route)
        else:
            saved = RunnerSettings.objects.filter(pk=1).first() or RunnerSettings(pk=1)
            configuration = configuration_for_settings(saved, read_only=True)
    lock_credentials = request.method == "POST"
    form_error = form_presentation_error(
        form, configuration, lock_credentials=lock_credentials
    ) or form_presentation_error(
        runner_form, configuration, lock_credentials=lock_credentials
    )
    import_credential = import_credential_version()
    projects = list(overview_projects())
    publications = project_publications(projects)
    filters = ProjectFilters.from_query(request.GET)
    search, display_values, error = overview_display(
        projects, configuration, publications, filters.search
    )
    filters = replace(filters, search=search)
    finding_counts = Counter()
    if any(
        project.review_monitoring_enabled or project.analysis_monitoring_enabled
        for project in projects
    ):
        for group in active_findings(read_only=True, configuration=configuration):
            finding_counts[group["project_id"]] += len(group["findings"])
    rows = []
    for project, values in zip(projects, display_values, strict=True):
        row = project_display(project, values, error)
        row.outstanding_count, proposed_links = publications[project.pk]
        row.outstanding_pulls = (
            [
                pull
                for pull, url in zip(proposed_links, values[4], strict=True)
                if pull["url"] == url
            ]
            if values is not None and row.repository_url
            else []
        )
        if values is None:
            row.name = f"Project #{project.pk}"
            row.base_branch = "Branch unavailable"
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
    fill_overview(rows, projects)
    rows.sort(key=lambda row: (row.name.casefold(), row.pk))
    filter_query = filters.query_string()
    context = {
        "form": form,
        "runner_form": runner_form,
        "projects": [row for row in rows if filters.includes(row)],
        "project_total": len(rows),
        "monitoring_total": sum(row.monitored for row in rows),
        "project_return_query": return_query("project_list", filter_query),
        "search": filters.search,
        "workflow": filters.workflow,
        "view": filters.view,
        "filters_active": bool(filters.search or filters.workflow or filters.view),
        "workflow_options": WORKFLOW_OPTIONS,
        "view_options": VIEW_OPTIONS,
        "queued_status": QueueItem.Status.QUEUED,
        "no_enabled_runner": NO_ENABLED_RUNNER,
        "form_unavailable": form_error,
        "form_presentation_errors": (
            present_form_errors(
                form, runner_form, configuration, lock_credentials=lock_credentials
            )
            if form_error
            else []
        ),
    }
    response = render(request, "projects/index.html", context)
    response["Cache-Control"] = "no-store"
    return response


@require_POST
@sensitive_post_parameters("search")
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
    filters = ProjectFilters.from_query(request.POST)
    if filters.search:
        search, _ = present_workspace_payload(filters.search)
        filters = replace(filters, search=search or "")
    url = reverse("project_list")
    query = filters.query_string()
    return redirect(f"{url}?{query}" if query else url)


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("fork_url")
def edit_project(request, pk):
    data = request.POST if request.method == "POST" else None
    back_url, _, back_query = return_link(request, "project_list")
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
            editor = reverse("edit_project", args=[pk])
            return redirect(f"{editor}?{back_query}" if back_query else editor)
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
            return redirect(back_url)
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
        "back_url": back_url,
        "back_query": back_query,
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
