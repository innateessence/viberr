from collections import Counter
from copy import copy
from dataclasses import replace
from itertools import chain

from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms.models import model_to_dict
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from credentials.models import APISettings, Credential
from runner_control.build_outputs import build_output_paths_are_safe
from runner_control.configuration import (
    configuration_document,
    configuration_for_settings,
    redact_fork_urls,
)
from runner_control.findings import active_findings
from runner_control.plan_presentation import (
    NO_ENABLED_RUNNER,
    documentation_catalog_is_safe,
    form_presentation_error,
    present_configuration_payload,
    present_workspace_payload,
)
from runner_control.services import json_digest
from runner_control.settings_forms import ProjectRunnerSettingsForm
from runner_control.settings_models import ProjectRunnerSettings, RunnerSettings
from viberr_app.workspace_navigation import return_link, return_query
from work_queue.models import QueueItem

from .access import (
    approved_recipients,
    consistent_publication,
    publication_approved,
    recipient_approved,
    repository_owner_unverified,
    runner_choices,
)
from .api import project_fork_url
from .forms import ProjectForm
from .models import Project, ProjectMode, ValidationChecks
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


def present_project(project, configuration, configured, *, lock_credentials):
    values = project_display_values(project, configured)
    data, error = present_configuration_payload(
        configuration, values, lock_credentials=lock_credentials
    )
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


def overview_access(projects, default_configuration):
    selected_profiles = {
        int(key)
        for project in projects
        for key in project.runner_approvals
        if key.isdecimal()
    } - {default_configuration["runner_configuration_id"]}
    documents = [default_configuration]
    documents.extend(
        configuration_for_settings(profile, read_only=True)
        for profile in RunnerSettings.objects.filter(pk__in=selected_profiles)
    )
    approved = set()
    writes = {}
    for document in documents:
        for entry in document["projects"]:
            project_id = entry["project_id"]
            if entry["access_approved"]:
                approved.add(project_id)
            for field in ProjectForm.publication_workflows:
                if entry[field]:
                    writes.setdefault(project_id, set()).add(field)
    return approved, writes


@sensitive_variables()
def project_forms_valid(form, runner_form):
    project_valid = form.is_valid()
    runner_valid = runner_form.is_valid()
    documentation_urls = form.cleaned_data.get("documentation_urls")
    if not documentation_catalog_is_safe(documentation_urls):
        form.withhold_documentation_urls(
            "Enter public documentation URLs free of credential material. Check saved credentials if URLs remain unavailable."
        )
    if not documentation_catalog_is_safe(form.cleaned_data.get("documentation_scopes")):
        form.withhold_documentation_scopes(
            "Enter public documentation origins or paths free of credential material."
        )
    paths = form.cleaned_data.get("build_outputs")
    if paths is not None and not build_output_paths_are_safe(paths):
        form.withhold_build_outputs("Enter package paths free of credential material.")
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


ACCESS_REVIEW_SALT = "projects.access-review"


def import_access():
    return (
        Credential.objects.filter(
            github_api_settings__pk=1,
            provider=Credential.Provider.GITHUB,
            kind=Credential.Kind.TOKEN,
            revoked_at__isnull=True,
        )
        .values("id", "name", "secret_version")
        .first()
    )


def display_runner(choice):
    providers = dict(Credential.Provider.choices) | {
        Credential.Provider.OPENCODE: "Ollama"
    }
    reviewers = {
        "reviewer-code": "Code review",
        "reviewer-security": "Security review",
        "reviewer-ux": "UX review",
        "reviewer-ui": "Browser review",
    }
    routes = []
    for key, label in (
        ("fix", "Fix issues"),
        ("review", "Review PRs"),
        ("analysis", "Analyze project"),
    ):
        route = choice["routes"][key]
        routes.append(
            {
                "key": key,
                "label": label,
                "provider": providers.get(route["backend"], ""),
                "account_name": route["account_name"],
                "model": route["model"],
                "disabled": route["mode"] == "disabled",
                "approved": route["approved"],
                "available": bool(route["recipient"]),
                "subscription_unverified": route["subscription_unverified"],
                "role_models": [
                    {
                        "label": reviewers.get(role, role.capitalize()),
                        "model": model,
                    }
                    for role, model in route.get("role_models", {}).items()
                ],
            }
        )
    return {
        key: choice[key]
        for key in (
            "id",
            "name",
            "source_name",
            "publication_name",
            "publication_shared",
            "publication_reserved",
            "enabled",
            "paused",
            "fix_review_required",
            "fix_review_available",
        )
    } | {
        "routes": routes,
    }


def review_runner(choice, previous):
    display = display_runner(choice)
    approved = previous.runner_approvals.get(str(choice["id"]), {})
    for shown in display["routes"]:
        recipient = choice["routes"][shown["key"]].get("recipient") or {}
        if recipient.get("backend") != Credential.Provider.OPENCODE:
            continue
        stage = "implementation" if shown["key"] == "fix" else shown["key"]
        previous_route = (
            approved["routes"].get(stage, {}) if "routes" in approved else approved
        )
        revision = recipient["connection_version"]
        shown["connection_revision"] = revision
        if (
            previous_route.get("backend") == Credential.Provider.OPENCODE
            and previous_route.get("credential_id") == recipient["credential_id"]
            and previous_route.get("connection_version") != revision
        ):
            display["connection_changed"] = True
    return display


def access_options(form, project):
    choices = runner_choices(project)
    display = [
        {
            **display_runner(choice),
            "approved": recipient_approved(project, choice),
            "publication_approved": publication_approved(project, choice),
            "previously_allowed": str(choice["id"]) in project.runner_approvals,
            "repository_unverified": choice["repository_unverified"],
            "subscription_unverified": choice["subscription_unverified"]
            and not choice["recipient"],
            "available": bool(choice["recipient"]),
        }
        for choice in choices
    ]
    safe, error = present_workspace_payload(display)
    options = (
        safe
        if safe is not None
        else [{"id": row["id"], "name": f"Code Runner #{row['id']}"} for row in display]
    )
    form.set_runner_choices(
        options, [str(row["id"]) for row in display if row["approved"]]
    )
    return choices, list(zip(form["allowed_runners"], options, strict=True)), error


def preview_needed(previous, proposal, approvals, current, proposed):
    modes = list(ProjectMode.values)
    if modes.index(proposal.mode) > modes.index(previous.mode):
        return True
    writes = ProjectForm.publication_workflows
    if any(
        getattr(proposal, field) and not getattr(previous, field) for field in writes
    ):
        return True
    if any(
        previous.runner_approvals.get(key) != value for key, value in approvals.items()
    ):
        return True
    if not approvals and not any(getattr(proposal, field) for field in writes):
        return False
    selected = {str(row["id"]): row for row in current}
    return (
        proposal.repository_url != previous.repository_url
        or proposal.fork_url != previous.fork_url
        or proposal.base_branch != previous.base_branch
        or proposal.require_independent_review != previous.require_independent_review
        or any(selected.get(str(row["id"])) != row for row in proposed)
    )


@sensitive_variables()
def save_project_access(form, runner_form, previous, choices, edit_version=""):
    proposal = form.instance
    selected = form.cleaned_data["allowed_runners"]
    resolved = runner_choices(proposal, overrides=runner_form.overrides)
    if any(
        str(row["id"]) in selected
        and not row["repository_unverified"]
        and row["subscription_unverified"]
        and not row["recipient"]
        for row in resolved
    ):
        form.add_error(
            "allowed_runners",
            "Verify the subscription login in Connections before allowing source access.",
        )
        return None, None
    try:
        approvals = approved_recipients(resolved, selected)
    except ValidationError as exc:
        form.add_error("allowed_runners", exc)
        return None, None
    if any(
        getattr(proposal, field) for field in ProjectForm.publication_workflows
    ) and not consistent_publication(approvals):
        form.add_error(
            "allowed_runners",
            "Choose Code Runners that share one GitHub publication connection, or turn off GitHub writes.",
        )
        return None, None
    recipients = [row for row in resolved if str(row["id"]) in approvals]
    confirmations = form.data.getlist("access_confirmation")
    if confirmations or preview_needed(
        previous, proposal, approvals, choices, recipients
    ):
        github_import = import_access()
        summary = {
            "mode": proposal.get_mode_display(),
            "project_name": proposal.name,
            "upstream": proposal.repository_url,
            "branch": proposal.base_branch or proposal.github_default_branch,
            "push_target": proposal.fork_url or proposal.repository_url,
            "push_requested": proposal.publish_prs,
            "fix_issues": proposal.fix_issues,
            "require_independent_review": proposal.require_independent_review,
            "review_prs": proposal.review_prs,
            "import_name": github_import["name"] if github_import else "",
            "runners": [review_runner(row, previous) for row in recipients],
            "writes": [
                form.fields[field].label
                for field in ProjectForm.publication_workflows
                if getattr(proposal, field)
            ],
        }
        safe, _ = present_workspace_payload(summary)
        if safe != summary:
            form.add_error(
                None,
                "Access details are unavailable. Check saved connections before confirming access.",
            )
            return None, None
        digest = json_digest(
            [
                proposal.pk,
                edit_version,
                model_to_dict(proposal, fields=ProjectForm.Meta.fields),
                runner_form.overrides,
                approvals,
                github_import,
                summary,
            ]
        )
        signer = signing.TimestampSigner(salt=ACCESS_REVIEW_SALT)
        if confirmations:
            try:
                confirmed = (
                    len(confirmations) == 1
                    and signer.unsign(confirmations[0], max_age=900) == digest
                )
            except signing.BadSignature:
                confirmed = False
            if not confirmed:
                form.add_error(
                    None,
                    "Project access changed or the review expired. Review the current details before confirming.",
                )
        else:
            confirmed = False
        if not confirmed:
            summary["confirmation"] = signer.sign(digest)
            return None, summary
    project = form.save(commit=False)
    project.runner_approvals = approvals
    saved_overrides = runner_form.instance.overrides if runner_form.instance else {}
    overrides_changed = any(
        value != saved_overrides.get(key, {"mode": "inherit"})
        for key, value in runner_form.overrides.items()
    )
    project.save(touch_updated_at=overrides_changed)
    runner_form.save(project)
    return project, None


def project_edit_version(project, import_credential, effective_checks=None):
    # Credential deletion and revocation can invalidate forms without changing the project timestamp.
    return json_digest(
        [
            project.pk,
            project.updated_at.isoformat(),
            project.monitored,
            project.fix_issues,
            project.require_independent_review,
            project.review_prs,
            project.analyze_project,
            project.publish_reviews,
            project.file_issues,
            project.mode,
            project.publish_prs,
            project.runner_approvals,
            project.access_version,
            project.pr_access_version,
            project.documentation_access_version,
            project.validation_profile,
            project.build_outputs,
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
@sensitive_post_parameters(
    "fork_url",
    "documentation_urls",
    "documentation_scopes",
    "build_outputs",
    "access_confirmation",
)
def project_list(request):
    route = request.resolver_match.url_name
    form = ProjectForm(request.POST if request.method == "POST" else None)
    runner_form = ProjectRunnerSettingsForm(
        request.POST if request.method == "POST" else None, prefix="runner"
    )
    access_review = None
    with transaction.atomic():
        if request.method == "POST":
            configuration = configuration_document()
            previous = copy(form.instance)
            choices, access_widgets, access_error = access_options(form, previous)
            if project_forms_valid(form, runner_form):
                project, access_review = save_project_access(
                    form, runner_form, previous, choices
                )
                if project is not None:
                    messages.success(request, "Project created.")
                    return redirect(route)
        else:
            saved = RunnerSettings.objects.filter(pk=1).first() or RunnerSettings(pk=1)
            configuration = configuration_for_settings(saved, read_only=True)
            _, access_widgets, access_error = access_options(form, form.instance)
    lock_credentials = request.method == "POST"
    form_error = form_presentation_error(
        form, configuration, lock_credentials=lock_credentials
    ) or form_presentation_error(
        runner_form, configuration, lock_credentials=lock_credentials
    )
    import_credential = import_credential_version()
    projects = list(overview_projects())
    publications = project_publications(projects)
    approved_projects, authorized_writes = overview_access(projects, configuration)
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
        row.source_access_approved = project.pk in approved_projects
        row.missing_write_approval = any(
            getattr(project, field)
            and field not in authorized_writes.get(project.pk, ())
            for field in ProjectForm.publication_workflows
        )
        checks = project.validation_profile
        row.checks_label = (
            ValidationChecks.from_policy(checks).label
            if checks
            else "Checks from runner"
        )
        row.native_issue_work_available = (
            project.issue_monitoring_enabled
            and project.mode == ProjectMode.CONTRIBUTE
            and project.publish_prs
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
        "access_widgets": access_widgets,
        "access_error": access_error,
        "access_review": access_review,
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
@sensitive_post_parameters(
    "fork_url",
    "documentation_urls",
    "documentation_scopes",
    "build_outputs",
    "access_confirmation",
)
def edit_project(request, pk):
    data = request.POST if request.method == "POST" else None
    lock_credentials = data is not None
    back_url, _, back_query = return_link(request, "project_list")
    access_review = None
    with transaction.atomic():
        projects = locked_projects() if data is not None else Project.objects.all()
        project = get_object_or_404(projects, pk=pk)
        if data is None:
            saved = RunnerSettings.objects.filter(pk=1).first() or RunnerSettings(pk=1)
            configuration = configuration_for_settings(saved, read_only=True)
        else:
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
        if data is not None and data.getlist("edit_version") != [edit_version]:
            messages.error(
                request,
                "This project edit is out of date. Review the current settings and submit your changes again.",
            )
            editor = reverse("edit_project", args=[pk])
            return redirect(f"{editor}?{back_query}" if back_query else editor)
        previous = copy(project)
        form = ProjectForm(data, instance=project, current_checks=current_checks)
        choices, access_widgets, access_error = access_options(form, previous)
        saved = ProjectRunnerSettings.objects.filter(project=project).first()
        runner_form = ProjectRunnerSettingsForm(data, instance=saved, prefix="runner")
        if (
            data is None
            and project.fork_url
            and not project_fork_url(project, effective)
        ):
            form.withhold_fork_url()
        if data is None and not documentation_catalog_is_safe(
            project.documentation_urls
        ):
            form.withhold_documentation_urls()
        if data is None and not documentation_catalog_is_safe(
            project.documentation_scopes
        ):
            form.withhold_documentation_scopes()
        if data is None and not build_output_paths_are_safe(project.build_outputs):
            form.withhold_build_outputs()
        if data is not None and project_forms_valid(form, runner_form):
            saved_project, access_review = save_project_access(
                form, runner_form, previous, choices, edit_version
            )
            if saved_project is not None:
                messages.success(request, "Project updated.")
                return redirect(back_url)
        displayed_project = present_project(
            previous, configuration, effective, lock_credentials=lock_credentials
        )
    safe, error = present_configuration_payload(
        configuration,
        effective,
        preserve_secret_versions=True,
        lock_credentials=lock_credentials,
    )
    effective = safe if safe is not None else {"effective": {}, "errors": []}
    form_error = form_presentation_error(
        form, configuration, lock_credentials=lock_credentials
    ) or form_presentation_error(
        runner_form, configuration, lock_credentials=lock_credentials
    )
    display = [
        {"label": field.replace("_id", "").replace("_", " ").title(), "value": value}
        for field, value in effective.get("effective", {}).items()
    ]
    context = {
        "form": form,
        "runner_form": runner_form,
        "access_widgets": access_widgets,
        "access_error": access_error,
        "access_review": access_review,
        "edit_version": edit_version,
        "project": displayed_project,
        "repository_unverified": repository_owner_unverified(previous),
        "back_url": back_url,
        "back_query": back_query,
        "form_unavailable": form_error,
        "form_presentation_errors": (
            present_form_errors(
                form, runner_form, configuration, lock_credentials=lock_credentials
            )
            if form_error
            else []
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
