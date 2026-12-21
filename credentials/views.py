import logging

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from runner_control.configuration import configuration_document
from runner_control.deletion import lock_configuration
from runner_control.plan_presentation import form_presentation_error

from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .connection_views import connection_context
from .forms import APISettingsForm, CredentialForm, SubscriptionBudgetForm
from .connection_presentation import (
    present_connection_form,
    present_connection_labels,
    subscription_statuses,
)
from .models import APISettings, Credential

logger = logging.getLogger(__name__)


@never_cache
@require_http_methods(["GET", "POST"])
def api_settings(request):
    saved = APISettings.objects.filter(pk=1).first() or APISettings()
    data = request.POST if request.method == "POST" else None
    form = APISettingsForm(data, instance=saved)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        fields = list(form.fields) if not saved._state.adding else None
        saved.save(update_fields=fields)
        logger.info("Issue discovery settings saved.")
        messages.success(request, "Settings saved.")
        return redirect("api_settings")
    configuration = configuration_document()
    context = {
        "form": form,
        "form_unavailable": form_presentation_error(form, configuration),
    }
    response = render(request, "credentials/settings.html", context)
    response["Cache-Control"] = "no-store"
    return response


@never_cache
@sensitive_post_parameters("secret", "connection_api_key", "connection_endpoint")
@require_http_methods(["GET", "POST"])
def credential_list(request):
    data = request.POST if request.method == "POST" else None
    form = CredentialForm(data)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        logger.info("Credential %s created.", saved.pk)
        messages.success(request, "Connection saved.")
        return redirect("credential_list")
    credentials = list(
        Credential.objects.select_related("token_budget").defer("encrypted_payload")
    )
    budgets = {
        credential.token_budget_id: credential.token_budget
        for credential in credentials
        if credential.token_budget_id
    }
    labels = present_connection_labels(
        [
            *(credential.name for credential in credentials),
            *(budget.name for budget in budgets.values()),
        ],
        [
            *(f"Connection #{credential.pk}" for credential in credentials),
            *(f"Budget #{budget_id}" for budget_id in budgets),
        ],
    )
    names = labels[: len(credentials)]
    budget_names = dict(zip(budgets, labels[len(credentials) :]))
    statuses = subscription_statuses(credentials)
    rows = [
        {
            "pk": credential.pk,
            "safe_name": name,
            "provider": credential.provider,
            "provider_display": credential.get_provider_display(),
            "kind": credential.kind,
            "revoked_at": credential.revoked_at,
            "subscription_status": statuses.get(credential.pk),
            "budget_id": credential.token_budget_id,
            "budget_name": budget_names.get(credential.token_budget_id),
            "budget_conflict": credential.budget_conflict,
        }
        for credential, name in zip(credentials, names)
    ]
    context = {"form": present_connection_form(form), "credentials": rows}
    return render(request, "credentials/index.html", context)


@never_cache
@sensitive_post_parameters("secret", "connection_api_key", "connection_endpoint")
@require_http_methods(["GET", "POST"])
def credential_edit(request, credential_id):
    credential = get_object_or_404(Credential, pk=credential_id)
    form = CredentialForm(
        request.POST if request.method == "POST" else None,
        instance=credential,
        fixed_type=True,
    )
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        try:
            saved.save(update_fields=["name", "encrypted_payload", "updated_at"])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            logger.info("Credential %s updated.", saved.pk)
            messages.success(request, "Connection updated.")
            return redirect("credential_list")
    if form.is_bound:
        credential = get_object_or_404(Credential, pk=credential_id)
    return render(
        request,
        "credentials/edit.html",
        {
            **connection_context(request, credential),
            "form": present_connection_form(form),
        },
    )


@never_cache
@require_http_methods(["POST"])
@transaction.atomic
def credential_budget(request, credential_id):
    lock_configuration()
    credential = get_object_or_404(
        Credential.objects.select_for_update(), pk=credential_id
    )
    if credential.kind != Credential.Kind.LOGIN or credential.revoked_at:
        raise Http404
    form = SubscriptionBudgetForm(request.POST, conflict=credential.budget_conflict)
    if form.is_valid():
        credential.token_budget = form.cleaned_data["token_budget"]
        credential.budget_conflict = False
        try:
            credential.save(
                update_fields=["token_budget", "budget_conflict", "updated_at"]
            )
        except ValidationError:
            form.add_error(
                None,
                "The connection changed. Reload it and choose a token budget again.",
            )
            credential.refresh_from_db()
        else:
            messages.success(request, "Subscription token budget saved.")
            return redirect(
                reverse("credential_edit", args=[credential_id])
                + "#subscription-budget"
            )
    return render(
        request,
        "credentials/edit.html",
        {
            **connection_context(request, credential, budget_form=form),
            "form": present_connection_form(
                CredentialForm(instance=credential, fixed_type=True)
            ),
        },
    )


@never_cache
@require_http_methods(["POST"])
def credential_revoke(request, credential_id):
    credential = get_object_or_404(Credential, pk=credential_id)
    credential.revoke()
    logger.info("Credential %s revoked.", credential.pk)
    messages.success(
        request,
        "Connection revoked. Future runner secret retrieval is blocked; stop existing backend processes separately.",
    )
    return redirect("credential_list")
