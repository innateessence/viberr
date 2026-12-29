from hashlib import sha256
from io import BytesIO
import re
from uuid import UUID

from django.core.exceptions import ValidationError
from django.http import FileResponse, JsonResponse, UnreadablePostError
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables

from viberr_app.api import api_view
from viberr_executor.build_outputs import (
    MAX_BUILD_OUTPUT_BYTES,
    BuildOutputError,
    parse_build_outputs,
    validate_build_output,
)

from .api import run_response
from .auth import runner_api_view
from .build_outputs import (
    UNAVAILABLE,
    app_build_output_secrets,
    build_output_paths_are_safe,
    download_build_output,
    prepare_upload,
    store_build_output,
)
from .plan_presentation import WorkspaceRedaction


@runner_api_view("POST")
@sensitive_variables()
def upload(request, run_id, validation_id, operation_id):
    path = request.headers.get("X-Viberr-Evidence-Path", "")
    length = request.headers.get("Content-Length", "")
    supplied_claim = request.headers.get("X-Viberr-Claim-Token", "")
    try:
        claim = UUID(supplied_claim)
        if str(claim) != supplied_claim:
            raise ValueError
        parse_build_outputs([path])
    except ValueError:
        raise ValidationError(
            {"output": "Send a supported package path and current claim."}
        ) from None
    if request.content_type != "application/octet-stream" or not re.fullmatch(
        r"[0-9]{1,8}", length
    ):
        raise ValidationError({"body": "Send binary content with its exact length."})
    size = int(length)
    if not 0 < size <= MAX_BUILD_OUTPUT_BYTES:
        raise ValidationError({"body": "The package exceeds the build output limit."})

    @sensitive_variables()
    def save():
        runner = request.runner_identity
        binding = prepare_upload(
            runner, run_id, claim, validation_id, operation_id, path, size
        )
        redaction = WorkspaceRedaction()
        credentials = redaction.credential_secrets
        if credentials is None:
            raise ValidationError({"output": UNAVAILABLE})
        machine_secrets = (
            request.headers["Authorization"].split()[1],
            request.headers.get("X-Viberr-Controller-Secret", ""),
        )
        if not build_output_paths_are_safe(
            [path], secrets=machine_secrets, redaction=redaction
        ):
            raise ValidationError({"output": UNAVAILABLE})
        secrets = (
            *app_build_output_secrets(),
            *credentials,
            *redaction.retired_fingerprints,
            *redaction.active_claims,
            *machine_secrets,
        )
        try:
            content = request.read(size + 1)
            if len(content) != size or sha256(content).hexdigest() != binding.sha256:
                raise BuildOutputError
            validate_build_output(
                path,
                BytesIO(content),
                size,
                secrets=[value.encode() for value in secrets if value],
            )
        except (BuildOutputError, UnicodeError, UnreadablePostError):
            raise ValidationError(
                {"output": "The package does not match verified build output."}
            ) from None
        output_id = store_build_output(runner, run_id, claim, binding, path, content)
        return JsonResponse({"id": str(output_id)})

    return run_response(save)


@never_cache
@api_view("GET")
@sensitive_variables()
def download(request, run_id, output_id):
    result = download_build_output(run_id, output_id)
    if result is None:
        return JsonResponse({"error": UNAVAILABLE}, status=404)
    output, content = result
    response = FileResponse(
        BytesIO(content),
        as_attachment=True,
        filename=output.path.rsplit("/", 1)[-1],
        content_type="application/octet-stream",
    )
    response["X-Viberr-Sha256"] = output.sha256
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    return response
