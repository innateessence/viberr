"""Scoped runner handoff and bearer-authorized operator inspection."""

import json

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.views.decorators.cache import cache_control
from django.views.decorators.debug import sensitive_variables

from viberr_app.api import api_view
from viberr_runner.retained_candidate import (
    MAX_ENCODED_BUNDLE_BYTES,
    RetainedCandidateError,
    decode_bundle,
    encode_bundle,
)

from .api import run_response
from .auth import runner_api_view
from .models import Run
from .retained_fixes import downloadable_fix, load_bundle, read_fix, store_fix
from .services import RunConflict, uuid_field


@sensitive_variables()
def runner_control_values(request):
    return (
        request.headers.get("Authorization", "").split()[-1],
        request.headers.get("X-Viberr-Controller-Secret", ""),
    )


@sensitive_variables()
def bounded_body(request, fields, limit):
    if request.content_type != "application/json":
        raise ValidationError({"body": "Send an application/json object."})
    body = request.read(limit + 1)
    if len(body) > limit:
        raise ValidationError({"body": f"Use at most {limit} bytes."})
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise ValidationError({"body": "Send valid JSON."}) from None
    if not isinstance(data, dict) or data.keys() != fields:
        raise ValidationError({"body": "Send the required fields only."})
    return data


@cache_control(no_store=True)
@runner_api_view("POST")
@sensitive_variables()
def upload(request, run_id):
    data = bounded_body(
        request,
        {"claim_token", "binding", "bundle_digest", "bundle"},
        MAX_ENCODED_BUNDLE_BYTES + 2048,
    )
    token = uuid_field(data, "claim_token")
    digest = data["bundle_digest"]
    try:
        bundle = decode_bundle(data["bundle"], digest)
    except RetainedCandidateError:
        raise ValidationError(
            {"bundle": "Send a bounded canonical bundle with its digest."}
        ) from None

    def operation():
        fix = store_fix(
            request.runner_identity,
            run_id,
            token,
            data["binding"],
            bundle,
            digest,
            runner_control_values(request),
        )
        return JsonResponse({"bundle_digest": fix.bundle_digest})

    return run_response(operation)


@cache_control(no_store=True)
@runner_api_view("POST")
@sensitive_variables()
def read(request, run_id):
    data = bounded_body(request, {"claim_token"}, 1024)
    token = uuid_field(data, "claim_token")

    def operation():
        digest, bundle = read_fix(
            request.runner_identity, run_id, token, runner_control_values(request)
        )
        return JsonResponse({"bundle_digest": digest, "bundle": encode_bundle(bundle)})

    return run_response(operation)


@cache_control(no_store=True)
@api_view("GET")
@transaction.atomic
@sensitive_variables()
def download(request, run_id):
    original = Run.objects.filter(pk=run_id).first()
    fix = downloadable_fix(original, lock=True) if original is not None else None
    try:
        if fix is None:
            raise RunConflict("The retained private candidate is unavailable.")
        bundle = load_bundle(fix)
    except RunConflict as exc:
        return JsonResponse({"error": str(exc)}, status=404)
    response = HttpResponse(bundle, content_type="application/octet-stream")
    response["Content-Disposition"] = (
        f'attachment; filename="viberr-private-fix-{run_id}.bundle"'
    )
    response["X-Viberr-Bundle-Digest"] = fix.bundle_digest
    response["X-Content-Type-Options"] = "nosniff"
    return response


@cache_control(no_store=True)
@api_view("POST")
def request_pr(request, run_id):
    from .retained_selection import request_publication

    if request.read(1):
        raise ValidationError({"body": "Send an empty body."})

    def operation():
        fix = request_publication(run_id)
        return JsonResponse({"request_id": str(fix.request_id)})

    return run_response(operation)
