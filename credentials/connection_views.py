from dataclasses import replace

from django.contrib import messages
from django.db import OperationalError, models, transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_POST

from projects.models import Project
from projects.validators import normalize_repository_url
from runner_control.deletion import lock_configuration
from runner_control.models import RunnerIdentity
from runner_control.settings_models import RunnerSettings

from .browser_login import login_context
from .connection_checks import USAGE_URLS, check_connection
from .connection_scopes import grant_target, issue_grant, permits, record_models
from .connection_presentation import (
    present_connection_form,
    present_connection_labels,
    subscription_statuses,
    visible_model_ids,
)
from .forms import CredentialForm, SubscriptionBudgetForm
from .models import APISettings, Credential, RunnerPreflightGrant
from .signals import selected_project_references

CHECK = "check-connection"
ALLOW = "allow-preflight"
REMOVE = "remove-preflight"


def runner_fingerprint(token_digest, controller_digest):
    return salted_hmac(
        "credentials.preflight-identity.v1", token_digest + ":" + controller_digest
    ).hexdigest()


def runner_targets():
    return RunnerIdentity.objects.filter(enabled=True).exclude(token_digest="")


def repository_targets():
    for project in Project.objects.only("name", "repository_url", "fork_url"):
        yield (f"{project.pk}:source", project.name, project.repository_url)
        if project.fork_url:
            yield (f"{project.pk}:fork", f"{project.name} (fork)", project.fork_url)


def repository_scope(key, url):
    path = normalize_repository_url(url).removeprefix("https://github.com")
    return [key, "/repos" + path.removesuffix(".git")]


def connection_uses(credential):
    reference = credential.pk
    uses = []
    if APISettings.objects.filter(github_credential_id=reference).exists():
        uses.append(("Settings · GitHub discovery", reverse("api_settings")))
    reserved_projects = {
        project.pk: project
        for project in Project.objects.filter(credential_id=reference).only("name")
    }
    projects = reserved_projects.copy()
    projects.update(
        (settings.project_id, settings.project)
        for settings in selected_project_references({reference})
    )
    for project in projects.values():
        label = project.name
        if project.pk in reserved_projects:
            label += " · reserved from publication"
        uses.append((label, reverse("edit_project", args=[project.pk])))
    runners = RunnerSettings.objects.filter(
        models.Q(implementation_credential_id=reference)
        | models.Q(review_credential_id=reference)
        | models.Q(analysis_credential_id=reference)
        | models.Q(issue_credential_id=reference)
        | models.Q(repository_credential_id=reference)
    ).only("name", "issue_credential_id", "repository_credential_id")
    for runner in runners:
        label = runner.name
        section = "#task-models"
        if credential.provider == Credential.Provider.GITHUB:
            section = "#github-access"
            roles = []
            if runner.issue_credential_id == reference:
                roles.append("source read")
            if runner.repository_credential_id == reference:
                roles.append("publication")
            if roles:
                label += " · " + " and ".join(roles)
        uses.append((label, reverse("coding_runner_edit", args=[runner.pk]) + section))
    return uses


def connection_context(
    request, credential, target="", result=None, *, budget_form=None
):
    github = credential.provider == Credential.Provider.GITHUB
    repositories = (
        list(repository_targets()) if github and not credential.revoked_at else []
    )
    assigned = {
        runner_id: (name, pk)
        for runner_id, name, pk in RunnerPreflightGrant.objects.filter(
            credential=credential
        ).values_list("runner_id", "runner__name", "pk")
    }
    active = (
        list(
            runner_targets()
            .exclude(pk__in=assigned)
            .values_list("pk", "name", "token_digest", "controller_digest")
        )
        if not credential.revoked_at
        else []
    )
    uses = connection_uses(credential)
    login = login_context(request, credential)
    if login.get("subscription") and budget_form is None:
        budget_form = SubscriptionBudgetForm(
            conflict=credential.budget_conflict,
            initial={"token_budget": credential.token_budget_id},
        )
    safe_names = iter(
        present_connection_labels(
            [
                credential.name,
                *(label for _, label, _ in repositories),
                *(name for name, _ in assigned.values()),
                *(name for _, name, _, _ in active),
                *(label for label, _ in uses),
            ],
            [
                f"Connection #{credential.pk}",
                *("Saved repository" for _ in repositories),
                *("Runner" for _ in assigned),
                *("Runner" for _ in active),
                *("Settings reference" for _ in uses),
            ],
        )
    )
    return {
        **login,
        "credential": credential,
        "connection_name": next(safe_names),
        "subscription_status": subscription_statuses([credential]).get(credential.pk),
        "budget_form": budget_form,
        "github": github,
        "ollama": credential.provider == Credential.Provider.OPENCODE,
        "usage_url": USAGE_URLS.get(credential.provider),
        "repositories": [
            (
                key,
                next(safe_names),
                issue_grant(
                    request.session, credential, CHECK, repository_scope(key, url)
                ),
            )
            for key, _, url in repositories
        ],
        "target": target,
        "check_grant": (
            issue_grant(request.session, credential, CHECK)
            if not credential.revoked_at
            else None
        ),
        "preflight_grants": [
            (
                next(safe_names),
                issue_grant(
                    request.session,
                    credential,
                    REMOVE,
                    [pk, row, credential.updated_at.isoformat(), None],
                ),
            )
            for pk, (name, row) in assigned.items()
        ],
        "runner_targets": [
            (
                next(safe_names),
                issue_grant(
                    request.session,
                    credential,
                    ALLOW,
                    [
                        pk,
                        None,
                        credential.updated_at.isoformat(),
                        runner_fingerprint(token, controller),
                    ],
                ),
            )
            for pk, _, token, controller in active
        ],
        "uses": [(next(safe_names), url) for _, url in uses],
        "result": result,
    }


@sensitive_variables()
def checked_credential(request, credential_id, grant):
    with transaction.atomic():
        credential = get_object_or_404(
            Credential.objects.select_for_update(nowait=True), pk=credential_id
        )
        if credential.revoked_at:
            return credential, "", None
        checked_target = grant_target(request.session, grant, credential, CHECK)
        target = checked_target[0] if checked_target else ""
        repository = None
        if target:
            if credential.provider != Credential.Provider.GITHUB:
                return credential, "", None
            project_id, _, role = target.partition(":")
            if (
                not project_id.isascii()
                or not project_id.isdecimal()
                or len(project_id) > 18
            ):
                return credential, "", None
            project = (
                Project.objects.select_for_update(nowait=True)
                .filter(pk=project_id)
                .first()
            )
            if project is None or role not in {"source", "fork"}:
                return credential, "", None
            url = project.fork_url if role == "fork" else project.repository_url
            if not url:
                return credential, "", None
            repository = repository_scope(target, url)
        if not permits(request.session, grant, credential, CHECK, repository):
            return credential, "", None
        result = check_connection(credential, repository[1] if repository else None)
        return credential, target, result


@never_cache
@sensitive_post_parameters()
@require_POST
def credential_check(request, credential_id):
    if set(request.POST) - {"csrfmiddlewaretoken", "grant"}:
        return HttpResponseBadRequest(
            "Open this connection to start a saved connection check."
        )
    try:
        credential, target, result = checked_credential(
            request, credential_id, request.POST.get("grant", "")
        )
    except OperationalError as exc:
        cause = exc.__cause__
        code = getattr(cause, "sqlstate", getattr(cause, "pgcode", None))
        if code != "55P03":
            raise
        return HttpResponse(
            "The connection or repository is busy. Reopen Connections and try again.",
            status=409,
        )
    if result is None:
        return HttpResponseBadRequest(
            "This check expired or the connection changed. Reopen Connections and try again."
        )
    current = get_object_or_404(
        Credential.objects.defer("encrypted_payload"), pk=credential_id
    )
    if current.revoked_at or current.secret_version != credential.secret_version:
        return HttpResponseBadRequest(
            "The connection changed during the check. Reopen Connections and try again."
        )
    if credential.provider == Credential.Provider.OPENCODE:
        if result.models:
            safe = visible_model_ids(result.models)
            if safe:
                result = replace(result, models=safe)
            else:
                result = replace(
                    result,
                    details=(
                        "Ollama responded, but the model suggestions could not be displayed. "
                        "You can enter a model ID directly in Code Runners.",
                    ),
                    models=None,
                )
        record_models(request.session, current, result.models)
    return render(
        request,
        "credentials/edit.html",
        {
            **connection_context(request, current, target, result),
            "form": present_connection_form(
                CredentialForm(instance=current, fixed_type=True)
            ),
        },
    )


@never_cache
@sensitive_post_parameters()
@require_POST
@transaction.atomic
def credential_preflight(request, credential_id, action):
    if set(request.POST) - {"csrfmiddlewaretoken", "grant"}:
        return HttpResponseBadRequest("Select a saved runner grant from Connections.")
    lock_configuration()
    credential = get_object_or_404(
        Credential.objects.select_for_update(), pk=credential_id
    )
    grant = request.POST.get("grant", "")
    targets = runner_targets() if action == ALLOW else RunnerIdentity.objects.all()
    target = grant_target(request.session, grant, credential, action)
    if not target or len(target) != 4 or target[2] != credential.updated_at.isoformat():
        return HttpResponseBadRequest(
            "This grant request expired or changed. Reopen Connections and try again."
        )
    runner = targets.select_for_update().filter(pk=target[0]).first()
    if runner is None:
        return HttpResponseBadRequest(
            "This grant request expired or changed. Reopen Connections and try again."
        )
    if action == ALLOW:
        if target[3] != runner_fingerprint(
            runner.token_digest, runner.controller_digest
        ):
            return HttpResponseBadRequest(
                "Runner authentication changed. Reopen Connections and try again."
            )
        if credential.revoked_at:
            return HttpResponseBadRequest(
                "Create a new connection to grant preflight access."
            )
        RunnerPreflightGrant.objects.get_or_create(runner=runner, credential=credential)
        messages.success(request, "Runner preflight granted for this connection.")
    else:
        RunnerPreflightGrant.objects.filter(
            pk=target[1], runner=runner, credential=credential
        ).delete()
        messages.success(request, "Runner preflight removed for this connection.")
    return redirect("credential_edit", credential_id=credential.pk)
