"""Short-lived browser capabilities for one saved connection and operation."""

from time import time

from django.core import signing
from django.utils.crypto import get_random_string, salted_hmac

from .connection_presentation import visible_model_ids
from .models import Credential

GRANT_SALT = "credentials.connection-action.v1"
GRANT_AGE = 300
CATALOG_AGE = 600


def browser_scope(session):
    scope = session.get("connection_scope")
    if scope is None:
        scope = get_random_string(32)
        session["connection_scope"] = scope
    return scope


def action_reference(credential, purpose, target):
    if purpose == "check-connection" and target:
        key, path = target
        target = [key, salted_hmac(GRANT_SALT + ".repository", path).hexdigest()]
    return [credential.pk, credential.secret_version, purpose, target]


def issue_grant(session, credential, purpose, target=None):
    return signing.dumps(
        [browser_scope(session), action_reference(credential, purpose, target)],
        salt=GRANT_SALT,
    )


def read_grant(session, grant, credential, purpose):
    scope = session.get("connection_scope")
    if not scope or len(grant) > 2048:
        return None
    try:
        value = signing.loads(grant, salt=GRANT_SALT, max_age=GRANT_AGE)
    except signing.BadSignature:
        return None
    if isinstance(value, list) and len(value) == 2 and value[0] == scope:
        reference = value[1]
        if isinstance(reference, list) and len(reference) == 4:
            if reference[:3] == action_reference(credential, purpose, None)[:3]:
                return reference


def permits(session, grant, credential, purpose, target=None):
    return read_grant(session, grant, credential, purpose) == action_reference(
        credential, purpose, target
    )


def grant_target(session, grant, credential, purpose):
    reference = read_grant(session, grant, credential, purpose)
    if reference and isinstance(reference[-1], list):
        return reference[-1]
    return None


def current_catalogs(session):
    entries = session.get("checked_ollama_models", {})
    now = time()
    return {
        key: row
        for key, row in entries.items()
        if 0 <= now - row["checked_at"] < CATALOG_AGE
    }


def record_models(session, credential, models):
    catalogs = current_catalogs(session)
    catalogs.pop(str(credential.pk), None)
    if models is not None:
        catalogs[str(credential.pk)] = {
            "checked_at": time(),
            "version": credential.secret_version,
            "models": models,
        }
    session["checked_ollama_models"] = catalogs


def ollama_model_choices(session):
    entries = current_catalogs(session)
    if not entries:
        return [], False
    active = Credential.objects.filter(
        pk__in=entries, provider=Credential.Provider.OPENCODE, revoked_at__isnull=True
    ).values_list("pk", "secret_version")
    candidates = [
        (pk, model)
        for pk, version in active
        if entries[str(pk)]["version"] == version
        for model in entries[str(pk)]["models"]
    ]
    visible = set(visible_model_ids([model for _, model in candidates]))
    choices = [(pk, model) for pk, model in candidates if model in visible]
    hidden_catalogs = {pk for pk, _ in candidates} - {pk for pk, _ in choices}
    return choices, bool(hidden_catalogs)
