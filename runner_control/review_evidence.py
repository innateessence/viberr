"""Private review dispatch and reporting under an owned runner claim."""

from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import redact_run_payload
from viberr_executor.compact_profiles import profiles
from viberr_executor.contracts import Manifest
from viberr_runner import native_contract as contract
from viberr_runner.native_cli import NativeCLIAdapter
from viberr_runner.native_conformance import (
    require_private_review,
    validate_role_binding,
)
from viberr_runner.native_sessions import NativeSession
from viberr_runner.review_batches import ReviewBatchError, ordered_batch_digests
from viberr_runner.review_contract import (
    REVIEW_PROMPT,
    incoming_batch_paths,
    validate_review_report,
)
from work_queue.github import GitHubAPIError
from work_queue.models import QueueItem
from work_queue.services import finish_review_item

from .auth import token_digest
from .models import Run
from .native_services import (
    all_intents,
    deadline_and_limits,
    lock_scope,
    native_policy,
    require_termination,
    require_unused_operations,
    selected_account,
    validate_agent_binding,
    validate_termination_binding,
)
from .review_authority import authorize_review
from .services import (
    RunConflict,
    append_evidence,
    complete_run,
    is_analysis_run,
    json_digest,
    lock_controller,
    owned_run,
    verify_active,
)


def review_input(run):
    entry = run.evidence.filter(kind="review_input").first()
    if entry is None:
        raise RunConflict("Collect the pinned pull request source before reviewing.")
    return entry.payload


def _batch_bindings(source):
    paths = incoming_batch_paths(source["lines"])
    if len(paths) == 1 and "batches" not in source:
        return [(source["source_digest"], paths[0])]
    try:
        digests = ordered_batch_digests(source.get("batches"))
    except ReviewBatchError:
        raise RunConflict(
            "Review input has invalid protected batch coverage."
        ) from None
    if len(paths) != len(digests) or len(digests) < 2:
        raise RunConflict("Review input has invalid protected batch coverage.")
    return list(zip(digests, paths))


def _successful_batch_results(run, intents):
    results = [entry.payload for entry in run.evidence.filter(kind="native_agent")]
    if len(results) != len(intents) or any(
        result.get("intent_id") != str(intent.operation_id)
        or result.get("successful") is not True
        or not result.get("report_digest")
        for intent, result in zip(intents, results)
    ):
        raise RunConflict(
            "Every registered review batch requires a protected successful result."
        )
    return results


def bind_intent(run, document, value):
    authorize_review(run, document)
    data = value["data"]
    policy = native_policy(run)
    if (
        value["kind"] != "agent"
        or value["context_id"] != str(run.pk)
        or value["policy_digest"] != policy.digest
        or value["attempt"] != 0
        or set(data) != {"session", "workspace_id"}
        or data["workspace_id"] is not None
    ):
        raise RunConflict(
            "A private review permits only its pinned reviewer operations."
        )
    source = review_input(run)
    batches = _batch_bindings(source)
    intents = all_intents(run)
    if (
        len(intents) >= len(batches)
        or run.evidence.filter(kind="native_termination").exists()
    ):
        raise RunConflict("Reconcile the registered review operations.")
    _successful_batch_results(run, intents)
    require_unused_operations(run, value)
    batch_source = {**source, "source_digest": batches[len(intents)][0]}
    bind_reviewer_session(run, value, batch_source, policy, REVIEW_PROMPT)


def bind_reviewer_session(
    run, value, source, policy, prompt, *, analysis=False, triage=False
):
    session = NativeSession.from_data(value["data"]["session"])
    manifest = session.manifest
    account = selected_account(run)
    reference = next(
        entry
        for entry in run.configuration_snapshot["credential_references"]
        if entry["id"] == account["credential_id"]
    )
    adapter = NativeCLIAdapter(None, account["backend"])
    prompt_context = adapter.context(
        account, prompt, reference["kind"], factory_role="reviewer-code"
    )
    profile = validate_role_binding(
        source["role_profile"],
        "reviewer-code",
        runtime_binding_digest=session.runtime_binding_digest,
        execution_identity=session.execution_identity,
    )
    if triage:
        require_private_review(profile, triage=True)
    elif analysis:
        require_private_review(profile, analysis=True)
    if (
        session.account != account
        or session.adapter != account["backend"]
        or session.auth_kind != reference["kind"]
        or session.agent_version != adapter.version
        or session.image_digest != profile["qualification"]["image_digest"]
        or manifest["profile_id"] != profile["profile_id"]
        or manifest["profile_digest"] != profile["profile_digest"]
        or manifest["run_id"] != str(run.pk)
        or manifest["context_digest"] != contract.digest(prompt_context)
        or manifest["source_digest"] != value["context_digest"]
        or value["context_digest"] != source["source_digest"]
    ):
        raise RunConflict(
            "Review invocation differs from its pinned input or qualified worker."
        )
    installed = next(
        entry
        for entry in profiles(session.image_digest, "0" * 64)[0]
        if entry.profile_id == "factory-reviewer-code"
    )
    Manifest.parse(manifest, installed)
    if not set(manifest["network_hosts"]) <= set(policy.network_hosts):
        raise RunConflict("Review invocation exceeds its allowed network hosts.")
    deadline_and_limits(
        run, manifest, installed.data()["limits"], stage="implementation"
    )


def bind_agent(run, value):
    if run.evidence.filter(
        kind="native_agent", payload__intent_id=value["intent_id"]
    ).exists():
        raise RunConflict("This review operation already has a protected result.")
    validate_agent_binding(run, value)
    if value["successful"]:
        if "report_digest" not in value:
            raise RunConflict("A successful private review requires a report digest.")
        if value["receipt"]["source_digest"] != value["receipt"]["export_digest"]:
            raise RunConflict("The read-only review source changed during execution.")


def bind_termination(run, value):
    if value["local_processes"] or value["publications"] or value["builds"]:
        raise RunConflict(
            "A private review cannot own coding or publication resources."
        )
    validate_termination_binding(run, value)
    sessions = [intent.payload["data"]["session"] for intent in all_intents(run)]
    identities = {
        session["manifest"]["operation_id"]: session["execution_identity"]
        for session in sessions
    }
    if any(
        operation["execution_identity"] != identities[operation["operation_id"]]
        for operation in value["operations"]
    ):
        raise RunConflict("Review termination belongs to another worker.")
    if run.evidence.filter(kind="native_termination").exists():
        raise RunConflict("The review already has protected termination evidence.")


@sensitive_variables()
def finish_review_run(runner, run, claim_token, result, report):
    status = result["status"]
    outcome = result["outcome"]
    if result["result_url"]:
        raise ValidationError(
            {"result_url": "Private reviews cannot record a publication URL."}
        )
    if status == QueueItem.Status.SUCCEEDED:
        if outcome != "reviewed" or report is None or result["error_summary"]:
            raise ValidationError(
                {
                    "review_report": "Supply a private review report for a reviewed outcome."
                }
            )
        result = {**result, "review_report": report}
        if run.state != Run.State.COMPLETED:
            from .review_source import verify_review_source

            try:
                verify_review_source(runner, run.pk, claim_token)
            except (RunConflict, GitHubAPIError):
                if owned_run(runner, run.pk).state != Run.State.COMPLETED:
                    raise
    elif status != QueueItem.Status.FAILED:
        raise ValidationError({"status": "Choose succeeded or failed."})
    elif report is not None or outcome not in {"", "failed", "canceled"}:
        raise ValidationError(
            {"outcome": "Failed reviews record only failure or cancellation."}
        )
    return complete_private_run(runner, run.pk, claim_token, result)


@transaction.atomic
@sensitive_variables()
def complete_private_run(runner, run_id, claim_token, result):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    if not result["outcome"]:
        result = {
            **result,
            "outcome": "canceled" if run.cancellation_requested_at else "failed",
        }
    digest = json_digest(result)
    if run.state == Run.State.COMPLETED:
        if (
            not constant_time_compare(token_digest(str(claim_token)), run.claim_digest)
            or digest != run.finish_digest
        ):
            raise RunConflict(
                "This run already completed with a different claim or result."
            )
        return run
    verify_active(run, claim_token, allow_cancellation=True)
    run, document = lock_scope(
        run,
        claim_token,
        reporting=True,
        require_configuration=result["status"] == QueueItem.Status.SUCCEEDED,
    )
    require_termination(run)
    outcome = result["outcome"]
    canceled = run.cancellation_requested_at is not None
    if (
        canceled != (outcome == "canceled")
        or canceled
        and not run.cancellation_confirmed_at
    ):
        raise RunConflict(
            "Cancellation requires confirmed termination and a canceled result."
        )
    if outcome == "reviewed":
        authorize_review(run, document)
        _save_report(run, result["review_report"])
    if outcome == "analyzed":
        from .analysis_authority import authorize_analysis
        from .analysis_evidence import save_report

        authorize_analysis(run, document)
        save_report(run, result["analysis_report"])
    finish_item = finish_review_item
    if is_analysis_run(run):
        from work_queue.services import finish_analysis_item

        finish_item = finish_analysis_item
    error_summary = redact_run_payload(run, result["error_summary"])
    complete_run(run, result["status"], "", error_summary, digest, outcome)
    if not finish_item(
        item_id=run.item_id,
        claim_token=claim_token,
        status=run.result_status,
        runner_run=run,
        error_summary=error_summary,
    ):
        raise RunConflict("Item is not running under this claim.")
    return owned_run(runner, run_id)


@sensitive_variables()
def _save_report(run, report):
    source = review_input(run)
    if not all_intents(run):
        raise RunConflict(
            "A successful private review requires a protected reviewer result."
        )
    try:
        validated = validate_review_report(report, source["lines"])
    except ValueError:
        raise ValidationError(
            {
                "review_report": "Submit bounded findings anchored to the pinned review input."
            }
        ) from None
    if redact_run_payload(run, validated) != validated:
        raise ValidationError(
            {
                "review_report": "Review findings cannot contain selected credential material."
            }
        )
    verify_review_results(run, validated, source)
    append_evidence(run, uuid4(), "review_report", validated)


@sensitive_variables()
def verify_review_results(run, report, source):
    batches = _batch_bindings(source)
    if len(batches) == 1:
        digests = list(
            run.evidence.filter(
                kind="native_agent", payload__successful=True
            ).values_list("payload__report_digest", flat=True)
        )
        if digests != [contract.digest(report)]:
            raise RunConflict(
                "The review report differs from the protected reviewer result."
            )
        return

    intents = all_intents(run)
    if len(intents) != len(batches):
        raise RunConflict("Review coverage requires a result for every pinned batch.")
    results = _successful_batch_results(run, intents)
    combined = []
    for (batch_digest, paths), intent, result in zip(batches, intents, results):
        lines = {path: source["lines"][path] for path in paths}
        findings = [
            finding for finding in report["findings"] if finding["path"] in lines
        ]
        batch_report = validate_review_report({"findings": findings}, lines)
        if intent.payload["context_digest"] != batch_digest or result[
            "report_digest"
        ] != contract.digest(batch_report):
            raise RunConflict(
                "The review report differs from the protected batch results."
            )
        combined.extend(findings)
    if combined != report["findings"]:
        raise RunConflict("Review findings must retain their pinned batch order.")
