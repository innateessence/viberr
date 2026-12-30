from django.core.exceptions import ValidationError
from django.http import JsonResponse
from viberr_executor.contracts import identifier
from viberr_runner.connection_retention import (
    CONNECTION_BATCH,
    CONNECTION_COUNTS,
    CONNECTION_REASONS,
)

from viberr_app.api import read_body, string_field

from .api import run_response
from .auth import runner_api_view
from .retention import (
    acknowledge,
    connection_receipts,
    plan,
    purge_candidates,
    purge_run,
    workspace_removed,
)
from .services import uuid_field
from .plan_presentation import present_configuration_payload


@runner_api_view("GET", "POST")
def retention(request):
    if request.method == "POST":
        read_body(request, [])
        for run in purge_candidates(request.runner_identity):
            run_response(lambda run=run: purge_run(run.pk))
    return JsonResponse(plan(request.runner_identity))


@runner_api_view("POST")
def retention_connections(request):
    data = read_body(request, ["run_ids"])
    run_ids = data.get("run_ids")
    if not isinstance(run_ids, list) or len(run_ids) > CONNECTION_BATCH:
        raise ValidationError({"run_ids": "Send up to 100 run identities."})
    try:
        run_ids = [identifier(run_id) for run_id in run_ids]
    except ValueError:
        raise ValidationError({"run_ids": "Send canonical run identities."}) from None
    return JsonResponse(
        {"receipts": connection_receipts(request.runner_identity, run_ids)}
    )


@runner_api_view("POST")
def retention_ack(request, run_id):
    data = read_body(request, ["claim_token", "finish_digest"])
    token = uuid_field(data, "claim_token")
    digest = string_field(data, "finish_digest", max_length=64)
    return run_response(lambda: _ack(request.runner_identity, run_id, token, digest))


def _ack(runner, run_id, token, digest):
    entry = acknowledge(runner, run_id, token, digest)
    return JsonResponse(
        {"acknowledged_at": entry.reporting_acknowledged_at.isoformat()}
    )


@runner_api_view("POST")
def retention_workspace(request, run_id):
    data = read_body(request, ["status", "resource"])
    status = string_field(data, "status", max_length=20)
    return run_response(
        lambda: _removed(
            request.runner_identity, run_id, status, data.get("resource", "workspace")
        )
    )


def _removed(runner, run_id, status, resource):
    workspace_removed(runner, run_id, status, resource)
    return JsonResponse({"removed": True})


@runner_api_view("POST")
def health(request):
    from .models import RunnerHealth
    from viberr_runner.worker_health import (
        WORKER_QUALIFICATION,
        valid_automatic_environment,
    )

    counters = ("free_bytes", "minimum_free_bytes", "removed", "missing", "busy")
    data = read_body(
        request,
        [
            *counters,
            "blocking_reason",
            *CONNECTION_COUNTS,
            *CONNECTION_REASONS,
            "worker_qualification",
            "worker_qualification_checked_at",
            "automatic_environment",
        ],
    )
    for key in (*counters, *(key for key in CONNECTION_COUNTS if key in data)):
        if type(data.get(key)) is not int or not 0 <= data[key] < 2**63:
            raise ValidationError({key: "Send a nonnegative integer."})
    data["blocking_reason"] = string_field(data, "blocking_reason", max_length=500)
    for key in CONNECTION_REASONS:
        if key in data:
            data[key] = string_field(data, key, max_length=500)
    if "worker_qualification" in data or "worker_qualification_checked_at" in data:
        if data.get("worker_qualification") not in WORKER_QUALIFICATION:
            raise ValidationError(
                {"worker_qualification": "Send a known qualification status."}
            )
        checked_at = data.get("worker_qualification_checked_at")
        if type(checked_at) is not int or not 0 < checked_at < 253402300799:
            raise ValidationError(
                {"worker_qualification_checked_at": "Send a Unix timestamp."}
            )
    if "automatic_environment" in data and (
        data.get("worker_qualification") != "qualified"
        or not valid_automatic_environment(data["automatic_environment"])
    ):
        raise ValidationError(
            {
                "automatic_environment": "Send a digest for a qualified Automatic environment."
            }
        )
    from .configuration import shared_configuration

    secrets = [
        request.headers.get("Authorization", "").split()[-1],
        request.headers.get("X-Viberr-Controller-Secret", ""),
    ]
    from .models import Run

    active = Run.objects.filter(
        runner=request.runner_identity, state=Run.State.ACTIVE
    ).first()
    safe, error = present_configuration_payload(
        shared_configuration(request.runner_identity, for_reports=True),
        data,
        run=active,
        secrets=secrets,
    )
    if error:
        raise ValidationError(error)
    if active is not None:
        safe["run_id"] = str(active.pk)
    RunnerHealth.objects.update_or_create(
        runner=request.runner_identity, defaults={"report": safe}
    )
    return JsonResponse({"received": True})
