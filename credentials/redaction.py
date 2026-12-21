from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.views.decorators.debug import sensitive_variables
from vibearr_runner.login_protocol import FINGERPRINT

from .models import Credential, CredentialSecretVersion, SubscriptionLogin
from .references import snapshot_redaction_credential_ids
from .validation import validate_structured_secret


@sensitive_variables()
def retired_subscription_fingerprints():
    accounts = (
        SubscriptionLogin.objects.exclude(
            credential_id__in=Credential.all_objects.values("pk")
        )
        .exclude(account="")
        .values_list("account", flat=True)
        .distinct()
    )
    return [account for account in accounts if FINGERPRINT.fullmatch(account)]


@sensitive_variables()
def credential_values(credential):
    material = credential.get_secret()
    values = [material["secret"]]
    if credential.kind == Credential.Kind.CONNECTION:
        validate_structured_secret(
            credential.provider, credential.kind, material["secret"]
        )
    return values


@sensitive_variables()
def selected_credential_values(references, *, lock=True):
    from runner_control.settings_models import RunnerSettings

    if not references:
        return []
    rows = Credential.all_objects.filter(pk__in=references)
    if lock:
        RunnerSettings.objects.get_or_create(pk=1)
        RunnerSettings.objects.select_for_update().get(pk=1)
        rows = rows.select_for_update()
    credentials = list(rows)
    if len(credentials) != len(references):
        raise ValidationError(
            {
                "credential": "Selected credential material is unavailable for report redaction."
            }
        )
    values = []
    try:
        values.extend(
            SubscriptionLogin.objects.filter(credential_id__in=references)
            .exclude(account="")
            .values_list("account", flat=True)
        )
        for credential in credentials:
            values.extend(credential_values(credential))
        versions = CredentialSecretVersion.objects.filter(credential_id__in=references)
        for version in versions:
            credential = Credential(
                provider=version.provider,
                kind=version.kind,
                encrypted_payload=version.encrypted_payload,
            )
            values.extend(credential_values(credential))
    except (ImproperlyConfigured, ValidationError, ValueError, TypeError, KeyError):
        raise ValidationError(
            {
                "credential": "Unable to redact selected credentials; check VIBEARR_CREDENTIAL_KEY and credential material."
            }
        ) from None
    return sorted({value for value in values if value}, key=len, reverse=True)


@sensitive_variables()
def redact_selected_payload(
    references, payload, *, preserve_secret_versions=False, lock=True
):
    from runner_control.services import redact_payload

    values = selected_credential_values(references, lock=lock)
    return redact_payload(
        payload, values, preserve_secret_versions=preserve_secret_versions
    )


@sensitive_variables()
def redact_run_payload(run, payload, *, preserve_secret_versions=False):
    """Call in a transaction after run authorization; mutations also require an active claim."""
    references = snapshot_redaction_credential_ids(run.configuration_snapshot)
    if not references:
        return payload
    return redact_selected_payload(
        references, payload, preserve_secret_versions=preserve_secret_versions
    )
