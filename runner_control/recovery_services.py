from django.db import transaction
from django.utils import timezone

from work_queue.services import ISSUE_CLOSED_CANCELLATION

from .models import Run
from .services import RunConflict, RunNotFound, lock_controller


def requested_cancellation_reason(reason):
    if reason == ISSUE_CLOSED_CANCELLATION:
        return f"Requested cancellation: {reason}"
    return reason


def record_cancellation_request(run, reason):
    now = timezone.now()
    Run.objects.filter(
        pk=run.pk,
        state=Run.State.ACTIVE,
        cancellation_requested_at__isnull=True,
    ).update(cancellation_requested_at=now, cancellation_reason=reason, updated_at=now)
    run.refresh_from_db()


@transaction.atomic
def request_cancellation(run_id, reason="Operator requested cancellation"):
    lock_controller()
    try:
        run = Run.objects.get(pk=run_id)
    except Run.DoesNotExist:
        raise RunNotFound("Run not found.") from None
    if run.state != Run.State.ACTIVE:
        raise RunConflict("Only active execution can be cancelled.")
    if not isinstance(reason, str) or len(reason) > 2000:
        raise RunConflict("Cancellation reason must be a bounded string.")
    if run.cancellation_requested_at is None:
        record_cancellation_request(run, requested_cancellation_reason(reason))
    return run
