"""Shared request and expiry checks for optional runner publication."""

import re
from datetime import timedelta
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from vibearr_app.api import read_body
from vibearr_runner.native_contract import PUBLICATION_WINDOW

from .models import RunRetention
from .services import uuid_field

REPOSITORY_WINDOW = timedelta(hours=24)
HEX_DIGEST = re.compile(r"[a-f0-9]{64}")
PUBLIC_PATH = re.compile(r"[A-Za-z0-9_./+ -]{1,200}")
POSSIBLY_PRIVATE = re.compile(
    r"[`@<>\r\n\t]|://|\bwww\.|\[[^\]]*\]\s*\(|\[\s*(?:redacted|removed)\s*\]|"
    r"\b[\w.-]+\.(?:internal|local|localhost|corp)\b|\b(?:\d{1,3}\.){3}\d{1,3}\b|"
    r"(?:^|\s)(?:~|/home|/root|/tmp|/var|/etc|/run|[A-Za-z]:)[/\\]|"
    r"(?:^|[\s/])\.(?:env|ssh)(?:\b|$)|\b(?:id_rsa|id_ed25519)\b|"
    r"\b(?:passwords?|credentials?|secrets?|passphrases?|private key|access token|api key|"
    r"personal data|customer data|internal only|confidential|sensitive data|exploit\w*|"
    r"vulnerabilit\w*|(?:auth|authentication|authorization) bypass|"
    r"(?:sql|command) injection|remote code execution)\b|"
    r"\b(?:curl|wget|sudo|chmod|chown|rm|bash|sh|powershell|python3?|git|docker|npm|pip)\s+"
    r"(?:[-./]|(?:clone|push|fetch|checkout|reset|run|exec|install)\b)|"
    r"\b(?:run|execute|invoke|copy|paste)\s+(?:this command|the following)\b|"
    r"(?:^|\s)(?:[$#]>?|>)\s+\S|\$\(|&&|\|\|",
    re.IGNORECASE,
)


def valid_digest(value):
    return isinstance(value, str) and HEX_DIGEST.fullmatch(value) is not None


def positive_id(value):
    return type(value) is int and 0 < value < 2**63


@sensitive_variables()
def publication_request(request, *, label, number_field, outcomes):
    required = {"action", "claim_token", "finish_digest"}
    try:
        if len(request.body) > 2048:
            raise ValidationError("Request exceeds the publication size limit.")
        data = read_body(
            request, required | {"digest", "actor_id", "outcome", number_field}
        )
    except ValidationError:
        raise ValidationError({"body": f"Send a bounded {label} request."}) from None
    claim = uuid_field(data, "claim_token")
    if not valid_digest(data.get("finish_digest")):
        raise ValidationError({"finish_digest": "Send the completed result digest."})
    action = data.get("action")
    if action in ("dispatch", "confirm"):
        required |= {"digest", "actor_id"}
        if not valid_digest(data.get("digest")) or not positive_id(
            data.get("actor_id")
        ):
            raise ValidationError(
                {"digest": "Send the prepared digest and a positive actor ID."}
            )
    elif action == "result":
        required.add("outcome")
        outcome = data.get("outcome")
        if not isinstance(outcome, str) or outcome not in outcomes:
            raise ValidationError({"outcome": f"Send a supported {label} outcome."})
        if outcome == "posted":
            required.add(number_field)
            if not positive_id(data.get(number_field)):
                raise ValidationError({number_field: "Send a positive GitHub number."})
    elif action != "prepare":
        raise ValidationError(
            {"action": "Choose prepare, dispatch, confirm or result."}
        )
    if set(data) != required:
        raise ValidationError({"body": "Send only the fields for the selected action."})
    request_secrets = [
        str(claim),
        claim.hex,
        request.headers["Authorization"].split()[-1],
        request.headers.get("X-Vibearr-Controller-Secret", ""),
    ]
    return claim, data, request_secrets


def protected(run, kind):
    return run.evidence.filter(kind=kind, operation_id=uuid5(run.pk, kind)).first()


def publication_window(run):
    now = timezone.now()
    return bool(
        run.finished_at
        and now - PUBLICATION_WINDOW <= run.finished_at <= now
        and not RunRetention.objects.filter(
            run=run, reporting_acknowledged_at__isnull=False
        ).exists()
    )
