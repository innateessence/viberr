import json

from django.core.exceptions import ValidationError
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from runner_control.services import redact_payload
from vibearr_runner.login_protocol import FINGERPRINT

from .models import Credential, SubscriptionLogin
from .redaction import retired_subscription_fingerprints, selected_credential_values


@sensitive_variables()
def external_origins(values):
    for value in values:
        if not value.startswith("{"):
            continue
        try:
            options = json.loads(value)
        except (ValueError, RecursionError):
            continue
        if isinstance(options, dict) and options.get("provider") == "ollama":
            origin = options.get("base_url")
            if isinstance(origin, str):
                yield origin


@transaction.atomic
@sensitive_variables()
def present_connection_labels(labels, fallback, extra=()):
    if not labels:
        return []
    references = set(Credential.all_objects.values_list("pk", flat=True).order_by())
    try:
        secrets = selected_credential_values(references)
        return redact_payload(
            labels,
            [
                *secrets,
                *retired_subscription_fingerprints(),
                *external_origins(secrets),
                *extra,
            ],
        )
    except ValidationError:
        return fallback


def visible_model_ids(models):
    return [
        model
        for model, safe in zip(models, present_connection_labels(models, []))
        if model == safe
    ]


def subscription_statuses(credentials):
    subscriptions = [
        credential
        for credential in credentials
        if credential.kind == Credential.Kind.LOGIN
    ]
    logins = SubscriptionLogin.objects.filter(
        credential_id__in=[credential.pk for credential in subscriptions]
    ).in_bulk()
    statuses = {}
    for credential in subscriptions:
        login = logins.get(credential.pk)
        if credential.revoked_at:
            status = "Revoked"
        elif login and login.disconnected_at:
            status = "Disconnected"
        elif (
            not login
            or login.provider != credential.provider
            or not FINGERPRINT.fullmatch(login.account)
        ):
            status = "Unverified"
        elif not login.account_owner:
            status = "Duplicate sign-in"
        else:
            status = "Connected" if login.available else "Check login"
        statuses[credential.pk] = status
    return statuses


@sensitive_variables()
def present_connection_form(form):
    if form.is_bound:
        data = form.data.copy()
        name = form["name"].value()
        safe = present_connection_labels(
            [name],
            [""],
            [data.get("secret"), data.get("connection_endpoint")],
        )
        if name != safe[0]:
            data["name"] = ""
            form.data = data
    elif form.instance.pk:
        name = form.instance.name
        safe = present_connection_labels([name], [""])
        if name != safe[0]:
            form.initial["name"] = ""
    return form
