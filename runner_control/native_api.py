from django.core.exceptions import ValidationError
from django.http import JsonResponse

from .api import bounded_data, response_data, run_response
from .auth import runner_api_view
from .native_services import update_status
from .services import uuid_field
from .shared_selection import candidates


@runner_api_view("GET")
def native_candidates(request):
    manual_only = request.GET.get("manual_only", "false")
    if manual_only not in {"true", "false"}:
        raise ValidationError({"manual_only": "Choose true or false."})
    after = request.GET.get("after")
    try:
        cursor = int(after) if after is not None else None
        if cursor is not None and not 0 < cursor < 2**63:
            raise ValueError
    except ValueError:
        raise ValidationError({"after": "Use a positive candidate cursor."}) from None
    return run_response(
        lambda: JsonResponse(
            candidates(
                request.runner_identity,
                manual_only=manual_only == "true",
                after=cursor,
            )
        )
    )


@runner_api_view("POST")
def native_status(request, run_id):
    data = bounded_data(
        request,
        [
            "claim_token",
            "sequence",
            "stage",
            "wait_reason",
            "detail",
            "repair_count",
            "validation_status",
            "session_id",
            "factory_role",
        ],
    )
    claim_token = uuid_field(data, "claim_token")
    values = {key: value for key, value in data.items() if key != "claim_token"}
    return run_response(
        lambda: JsonResponse(
            response_data(
                update_status(
                    runner=request.runner_identity,
                    run_id=run_id,
                    claim_token=claim_token,
                    data=values,
                )
            )
        )
    )
