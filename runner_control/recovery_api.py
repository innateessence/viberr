from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from credentials.redaction import redact_run_payload
from viberr_app.api import read_body, string_field

from .api import bounded_data, response_data, run_response
from .auth import runner_api_view, token_digest
from .models import Run, RunnerController, RunnerIdentity
from .recovery_services import (
    record_cancellation_request,
    requested_cancellation_reason,
)
from .services import (
    RunConflict,
    is_private_run,
    is_review_run,
    is_triage_run,
    lock_controller,
    owned_run,
    uuid_field,
    verify_active,
)


@runner_api_view("POST")
def bind_controller(request):
    read_body(request, [])
    proof = request.headers.get("X-Viberr-Controller-Secret", "")
    if len(proof) != 64 or any(
        character not in "0123456789abcdef" for character in proof
    ):
        raise ValidationError({"controller": "Use the durable private volume proof."})

    def operation():
        with transaction.atomic():
            lock_controller(request.runner_identity)
            runner = RunnerIdentity.objects.select_for_update().get(
                pk=request.runner_identity.pk
            )
            digest = token_digest(proof)
            if runner.controller_digest and not constant_time_compare(
                runner.controller_digest, digest
            ):
                raise RunConflict(
                    "Another controller volume owns this identity; operator reconciliation is required."
                )
            if not runner.controller_digest:
                if Run.objects.filter(runner=runner, state=Run.State.ACTIVE).exists():
                    raise RunConflict(
                        "Owned work predates local proof; stop the old execution and reconcile manually."
                    )
                runner.controller_digest = digest
                runner.save(update_fields=["controller_digest"])
        return JsonResponse({"controller": "bound", "schema_version": 1})

    return run_response(operation)


@runner_api_view("POST")
def cancellation(request, run_id):
    data = bounded_data(request, ["claim_token", "reason", "termination_confirmed"])
    token = uuid_field(data, "claim_token")
    reason = string_field(data, "reason", max_length=2000)
    confirmed = data.get("termination_confirmed", False)
    if type(confirmed) is not bool:
        raise ValidationError({"termination_confirmed": "Send a boolean."})

    def operation():
        with transaction.atomic():
            lock_controller(request.runner_identity)
            run = owned_run(request.runner_identity, run_id)
            verify_active(run, token, allow_cancellation=True, allow_triage=True)
            if not confirmed and run.cancellation_requested_at is None:
                safe_reason = (
                    redact_run_payload(run, reason) if is_private_run(run) else reason
                )
                record_cancellation_request(
                    run,
                    requested_cancellation_reason(safe_reason)
                    or "Cancellation requested",
                )
            if confirmed:
                from .native_services import require_termination

                if run.cancellation_requested_at is None:
                    run.refresh_from_db()
                    if run.cancellation_requested_at is None:
                        raise RunConflict(
                            "Record cancellation before confirming termination."
                        )
                require_termination(run)
                now = timezone.now()
                Run.objects.filter(
                    pk=run.pk,
                    state=Run.State.ACTIVE,
                    cancellation_confirmed_at__isnull=True,
                ).update(
                    cancellation_confirmed_at=now,
                    updated_at=now,
                )
                run.refresh_from_db()
        return JsonResponse(response_data(run))

    return run_response(operation)


@runner_api_view("GET")
def operation_detail(request, run_id, operation_id):
    from .api import evidence_data
    from .plan_api import document_data, request_bearer

    @transaction.atomic
    def operation():
        run = owned_run(request.runner_identity, run_id)
        if (
            run.configuration_snapshot.get("fix_intent") == "private"
            or is_review_run(run)
            or is_triage_run(run)
        ) and run.active_slot:
            # Serialize a missing result with any in-flight intent write.
            RunnerController.objects.select_for_update().get(pk=1)
        context = run.contexts.filter(operation_id=operation_id).first()
        if context:
            return JsonResponse(
                {
                    "response": {
                        "context": document_data(
                            context, bearer=request_bearer(request)
                        )
                    }
                }
            )
        plan = run.plans.filter(operation_id=operation_id).first()
        if plan:
            return JsonResponse(
                {
                    "response": {
                        "plan": document_data(plan, bearer=request_bearer(request))
                    }
                }
            )
        evidence = run.evidence.filter(operation_id=operation_id).first()
        if evidence is None:
            return JsonResponse({"error": "Operation not recorded."}, status=404)
        response = {"evidence": evidence_data(evidence)}
        return JsonResponse({"response": response})

    return run_response(operation)
