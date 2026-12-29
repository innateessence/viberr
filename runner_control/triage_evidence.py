"""Bind private issue assessments to protected worker and current source evidence."""

from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import redact_run_payload
from viberr_executor.contracts import canonical
from viberr_runner.finding_metadata import CREDENTIAL, SOURCE_CREDENTIAL
from viberr_runner.native_contract import digest
from viberr_runner.triage import TRIAGE_PROMPT, TriageError, validate_triage
from work_queue.models import QueueItem
from work_queue.services import finish_triage

from .auth import token_digest
from .configuration import configuration_for_run
from .models import Run
from .native_services import (
    lock_scope,
    native_policy,
    require_termination,
    validate_agent_binding,
)
from .review_evidence import bind_reviewer_session, bind_termination
from .services import (
    RunConflict,
    append_evidence,
    complete_run,
    json_digest,
    lock_controller,
    owned_run,
)
from .triage_authority import (
    TriagePaused,
    authorize_triage,
    require_triage_reconciliation,
)
from .triage_source import observe_triage, triage_input

INVALID_REPORT = "The reviewer returned an invalid or unsafe issue assessment."
DISCARDED_REPORT = (
    "The issue assessment was discarded after its source or access changed."
)
FAILED_REPORT = "The issue assessment did not complete."
CANCELED_REPORT = "The issue assessment was canceled."


def bind_artifact(run, document, kind, value):
    if SOURCE_CREDENTIAL.search(canonical(value).decode()):
        raise RunConflict("Triage evidence contains protected credential material.")
    if kind == "native_intent":
        # Dispatch still requires a fresh source check and model grant.
        authorize_triage(run, document, check_reconciliation=False)
        data = value["data"]
        policy = native_policy(run)
        if (
            value["kind"] != "agent"
            or value["context_id"] != str(run.pk)
            or value["policy_digest"] != policy.digest
            or value["attempt"] != 0
            or set(data) != {"session", "workspace_id"}
            or data["workspace_id"] is not None
            or run.evidence.filter(
                kind__in=["native_intent", "native_termination"]
            ).exists()
        ):
            raise RunConflict(
                "Issue triage permits only its original read-only reviewer operation."
            )
        bind_reviewer_session(
            run, value, triage_input(run), policy, TRIAGE_PROMPT, triage=True
        )
    elif kind == "native_agent":
        if run.evidence.filter(
            kind__in=["native_agent", "native_termination"]
        ).exists():
            raise RunConflict("Reconcile the original issue-assessment result.")
        validate_agent_binding(run, value, allow_empty_source=True)
        receipt = value["receipt"]
        if value["successful"] and (
            "report_digest" not in value
            or receipt["source_digest"] != receipt["export_digest"]
        ):
            raise RunConflict(
                "Issue triage requires a report bound to unchanged read-only input."
            )
    elif kind == "native_termination":
        bind_termination(run, value)
    else:
        raise RunConflict("Issue triage accepts only its reviewer operation evidence.")


def _finish_scope(runner, run_id, claim_token, finish_digest):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    if run.state == Run.State.COMPLETED:
        if (
            not constant_time_compare(token_digest(str(claim_token)), run.claim_digest)
            or finish_digest != run.finish_digest
        ):
            raise RunConflict(
                "This issue assessment already completed with a different claim or result."
            )
        return run
    run, _ = lock_scope(
        run, claim_token, reporting=True, require_configuration=False, allow_triage=True
    )
    require_termination(run)
    return run


def _bound_result(run):
    result = run.evidence.filter(kind="native_agent", payload__successful=True).first()
    if result is None:
        raise RunConflict(
            "A successful issue assessment requires a protected reviewer result."
        )
    return result.payload


@sensitive_variables()
def finish_triage_run(runner, run, claim_token, result, report):
    status = result["status"]
    outcome = result["outcome"]
    if result["result_url"]:
        raise ValidationError(
            {"result_url": "Issue assessments cannot record a publication URL."}
        )
    success = status == QueueItem.Status.SUCCEEDED
    if success:
        if outcome != "triaged" or result["error_summary"]:
            raise ValidationError(
                {"outcome": "Successful issue assessments require a triaged outcome."}
            )
    elif (
        status != QueueItem.Status.FAILED
        or outcome not in {"", "failed", "canceled"}
        or report is not None
    ):
        raise ValidationError(
            {"outcome": "Failed issue assessments record only failure or cancellation."}
        )
    finish_digest = json_digest({**result, "triage_report": report})
    with transaction.atomic():
        run = _finish_scope(runner, run.pk, claim_token, finish_digest)
        if run.state == Run.State.COMPLETED:
            return run
        if success:
            _bound_result(run)

    observation = None
    if success:
        try:
            observation = observe_triage(runner, run.pk, claim_token)
        except TriagePaused:
            raise
        except (RunConflict, ValidationError):
            observation = {"eligible": False}

    return _complete(
        runner,
        run.pk,
        claim_token,
        finish_digest,
        success,
        outcome,
        report,
        observation,
    )


@transaction.atomic
@sensitive_variables()
def _complete(
    runner, run_id, claim_token, finish_digest, success, outcome, report, observation
):
    run = _finish_scope(runner, run_id, claim_token, finish_digest)
    if run.state == Run.State.COMPLETED:
        return run
    canceled = run.cancellation_requested_at is not None
    if outcome == "canceled" and (not canceled or not run.cancellation_confirmed_at):
        raise RunConflict("Cancellation requires confirmed termination.")
    if canceled and not run.cancellation_confirmed_at:
        raise RunConflict(
            "Confirm cancellation before completing the issue assessment."
        )

    discard = canceled or bool(observation and not observation["eligible"])
    if not discard:
        try:
            authorize_triage(
                run, configuration_for_run(run), check_reconciliation=not success
            )
            if success:
                require_triage_reconciliation(run.item.project)
        except TriagePaused:
            if success:
                raise
        except (RunConflict, ValidationError):
            discard = True

    assessment = None
    error = (
        CANCELED_REPORT if canceled else DISCARDED_REPORT if discard else FAILED_REPORT
    )
    if success and not discard:
        receipt = _bound_result(run)
        source_digest = triage_input(run)["source_digest"]
        if (
            observation["source_digest"] != source_digest
            or receipt["receipt"]["source_digest"] != source_digest
        ):
            raise RunConflict("The issue assessment differs from its pinned source.")
        try:
            assessment = validate_triage(report, observation["bundle"])
            if (
                redact_run_payload(run, assessment) != assessment
                or CREDENTIAL.search(canonical(assessment).decode())
                or receipt.get("report_digest") != digest(assessment)
            ):
                raise TriageError(INVALID_REPORT)
        except (TriageError, ValidationError):
            assessment = None
            error = INVALID_REPORT
        else:
            append_evidence(
                run, uuid5(run.pk, "triage_report"), "triage_report", assessment
            )
            error = ""

    if not finish_triage(
        run.item,
        claim_token=claim_token,
        run=run,
        assessment=assessment,
        context=observation["bundle"] if assessment is not None else None,
        error=error,
        discard=discard,
    ):
        raise RunConflict("The issue is no longer reserved under this claim.")
    status = (
        QueueItem.Status.SUCCEEDED
        if assessment is not None
        else QueueItem.Status.FAILED
    )
    outcome = (
        "triaged" if assessment is not None else "canceled" if canceled else "failed"
    )
    complete_run(run, status, "", error, finish_digest, outcome)
    return owned_run(runner, run_id)
