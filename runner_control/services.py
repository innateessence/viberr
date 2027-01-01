from copy import deepcopy

import hashlib
import json
import re
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import redact_run_payload
from credentials.models import SubscriptionLogin
from viberr_runner.automatic import TERMINAL_OUTCOMES, automatic_project
from viberr_runner.platform_verification import PLATFORM_VERIFICATION_VERSION
from viberr_runner.private_fix import (
    KIND as PRIVATE_FIX,
    OUTCOME as PRIVATE_FIX_OUTCOME,
)
from viberr_runner.private_fix import operation_id as private_fix_operation

from work_queue.models import QueueItem
from work_queue.services import (
    claim_item,
    finish_item,
    requeue_environment_claim,
    reserve_triage,
)
from work_queue.trial_scope import (
    TRIAL_SCOPE_CONFLICT,
    current_trial_scope,
    trial_claim_allowed,
    trial_claim_binding,
)

from .auth import token_digest
from .automatic_recovery import (
    PROJECT_SETUP_CAPABILITIES,
    PROJECT_SETUP_RECIPE,
    PROJECT_SETUP_UNQUALIFIED,
    PROJECT_SETUP_VERSION,
    effective_project_setup_capabilities,
    project_setup_claim,
    qualified_automatic_environment,
)
from .configuration import locked_configuration_snapshot
from .models import Run, RunEvidence, RunnerController, RunnerIdentity

MAX_EVIDENCE_BYTES = 65536
MAX_EVIDENCE_ENTRIES = 1000
REVIEW_FEEDBACK_DISPATCH = "review_feedback_dispatch"
REVIEW_FEEDBACK_RESULT = "review_feedback_result"
ISSUE_FILING_DISPATCH = "issue_filing_dispatch"
ISSUE_FILING_RESULT = "issue_filing_result"
ANALYSIS_EVIDENCE = {"analysis_input", "analysis_probe", "analysis_report"}
TRIAGE_EVIDENCE = {"triage_input", "triage_report", "triage_discard"}
PUBLICATION_RECEIPTS = {
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
}


class RunConflict(Exception):
    pass


class RunNotFound(Exception):
    pass


def lock_controller(runner=None):
    controller, _ = RunnerController.objects.select_for_update().get_or_create(pk=1)
    # Also obtains a write lock on SQLite for serialized ownership transitions.
    controller.generation += 1
    controller.save(update_fields=["generation"])
    if runner is None:
        return
    current = RunnerIdentity.objects.select_for_update().get(pk=runner.pk)
    proof_changed = not constant_time_compare(
        current.controller_digest, runner.controller_digest
    )
    proven = getattr(runner, "controller_proven", False)
    if proof_changed or current.controller_digest and not proven:
        raise RunConflict(
            "Controller volume proof is required; operator reconciliation is required."
        )
    if not current.enabled or not constant_time_compare(
        current.token_digest, runner.token_digest
    ):
        raise RunConflict("Runner authentication changed; authenticate again.")
    return current


def owned_run(runner, run_id):
    try:
        return Run.objects.select_related("item__project").get(pk=run_id, runner=runner)
    except Run.DoesNotExist:
        raise RunNotFound("Run not found.") from None


def verify_active(run, claim_token, *, allow_cancellation=False, allow_triage=False):
    if run.state != Run.State.ACTIVE or run.item is None:
        raise RunConflict("Run no longer owns active work.")
    if run.cancellation_requested_at and not allow_cancellation:
        raise RunConflict("Cancellation requested; stop execution before continuing.")
    item = run.item
    statuses = {QueueItem.Status.RUNNING}
    if is_triage_run(run):
        if not allow_triage:
            raise RunConflict("Issue assessment requires a triage operation.")
        statuses = {QueueItem.Status.QUEUED, QueueItem.Status.CLOSED}
    if item.status not in statuses or item.claim_token is None:
        raise RunConflict("Run no longer owns active work.")
    if not constant_time_compare(token_digest(str(item.claim_token)), run.claim_digest):
        raise RunConflict("Run no longer owns active work.")
    if not constant_time_compare(str(item.claim_token), str(claim_token)):
        raise RunConflict("Item is not running under this claim.")
    if not allow_cancellation:
        authorize_trial_claim(run)


def authorize_trial_claim(run):
    if not trial_claim_allowed(run.item, run.configuration_snapshot.get("trial_scope")):
        raise RunConflict(TRIAL_SCOPE_CONFLICT)


def is_review_run(run):
    return "review" in run.configuration_snapshot


def is_analysis_run(run):
    return "analysis" in run.configuration_snapshot or (
        run.item_id is not None and run.item.source == QueueItem.Source.ANALYSIS
    )


def is_triage_run(run):
    return run.configuration_snapshot.get("workflow") == "triage"


def is_private_run(run):
    return is_review_run(run) or is_analysis_run(run) or is_triage_run(run)


@transaction.atomic
@sensitive_variables()
def claim_run(
    *,
    runner,
    run_id,
    configuration_revision="",
    selection_revision="",
    item_id=None,
    profile_id=None,
    drain=False,
    settle_empty=False,
    manual_only=False,
    project_ids=None,
    review_project_ids=None,
    analysis_project_ids=None,
):
    if any(type(value) is not bool for value in (manual_only, drain, settle_empty)):
        raise ValidationError({"claim": "Send boolean claim options."})
    for field, values in (
        ("project_ids", project_ids),
        ("review_project_ids", review_project_ids),
        ("analysis_project_ids", analysis_project_ids),
    ):
        if values is not None and (
            not isinstance(values, list)
            or len(values) > 1000
            or any(type(value) is not int or not 0 < value < 2**63 for value in values)
            or len(set(values)) != len(values)
        ):
            raise ValidationError(
                {field: "Use at most 1000 unique positive project IDs."}
            )
    runner = lock_controller(runner)
    from .documentation_approvals import freeze_documentation
    from .plan_presentation import present_workspace_payload

    exact = item_id is not None or profile_id is not None
    previous = Run.objects.filter(pk=run_id).first()
    if previous is not None:
        if previous.runner_id != runner.pk:
            raise RunNotFound("Run not found.")
        run = owned_run(runner, run_id)
        if run.state == Run.State.ACTIVE:
            from .retained_selection import authorize_replay

            authorize_replay(run)
        if settle_empty or run.state == Run.State.EMPTY:
            return run
        if run.state == Run.State.ACTIVE:
            authorize_trial_claim(run)
        if exact:
            if (
                run.item_id != item_id
                or run.configuration_snapshot.get("runner_configuration_id")
                != profile_id
                or run.configuration_snapshot.get("turn")
                != ("drain" if drain else "ordinary")
            ):
                raise RunConflict("This claim UUID belongs to a different selection.")
        elif is_review_run(run) and run.item.project_id not in (
            review_project_ids or []
        ):
            raise RunConflict(
                "Pull request reviews are unavailable through coding claims."
            )
        elif is_analysis_run(run) and run.item.project_id not in (
            analysis_project_ids or []
        ):
            raise RunConflict(
                "Project analysis requires an explicit native analysis claim."
            )
        elif is_triage_run(run):
            raise RunConflict("Issue assessment requires an exact candidate selection.")
        return run
    if settle_empty:
        if (
            exact
            or drain
            or any(
                values is not None
                for values in (project_ids, review_project_ids, analysis_project_ids)
            )
        ):
            raise ValidationError(
                {"claim": "Use an empty settlement without selection options."}
            )
        return Run.objects.create(
            id=run_id, runner=runner, state=Run.State.EMPTY, finished_at=timezone.now()
        )
    if (
        not all(
            type(value) is int and 0 < value < 2**63 for value in (item_id, profile_id)
        )
        or not selection_revision
    ):
        raise ValidationError(
            {"claim": "Select an exact item and profile from current candidates."}
        )
    if any(
        values is not None
        for values in (project_ids, review_project_ids, analysis_project_ids)
    ):
        raise ValidationError(
            {
                "claim": "Use the current candidate selection without legacy project selectors."
            }
        )
    if Run.objects.filter(state=Run.State.ACTIVE).exists():
        raise RunConflict(
            "An active run already owns the controller; reconcile it first."
        )
    if SubscriptionLogin.objects.filter(expires_at__gt=timezone.now()).exists():
        raise RunConflict(
            "Finish or cancel the subscription sign-in before claiming work."
        )

    from projects.models import Project
    from viberr_runner.gates import schedule
    from work_queue.decisions import triage_identity
    from .configuration import shared_configuration
    from .configuration_order import advance_turn, claim_selection
    from .retained_fixes import replay_snapshot
    from .retained_selection import (
        claim_request,
        retained_checks_digest,
        retained_requirements,
    )
    from .shared_selection import item_binding, selected_item

    document = shared_configuration(runner)
    if configuration_revision != document["revision"]:
        raise ValidationError(
            {
                "configuration_revision": "Configuration changed; fetch configuration and repeat preflight."
            }
        )
    candidate, binding, profile, selection = selected_item(
        runner,
        document,
        selection_revision=selection_revision,
        item_id=item_id,
        profile_id=profile_id,
        manual_only=manual_only,
        drain=drain,
    )
    project = (
        Project.objects.select_for_update().filter(pk=candidate.project_id).first()
    )
    current = QueueItem.objects.select_for_update().filter(pk=candidate.pk).first()
    if project is None or current is None:
        raise RunConflict("Candidate work changed; fetch candidates again.")
    current.project = project
    configured = next(
        entry for entry in profile["projects"] if entry["project_id"] == project.pk
    )
    retained = claim_request(current, configured, profile)
    retained_request_id = retained.request_id if retained else None
    if item_binding(current, retained_request_id=retained_request_id) != binding:
        raise RunConflict("Candidate work changed; fetch candidates again.")
    review = current.source == QueueItem.Source.PULL
    analysis = current.source == QueueItem.Source.ANALYSIS
    triage = selection["workflow"] == "triage"
    environment_retry = current.status == QueueItem.Status.FAILED
    revision, snapshot = locked_configuration_snapshot(
        project,
        profile["revision"],
        runner,
        review=review,
        analysis=analysis,
        triage=triage,
        document=profile,
        environment_retry=environment_retry,
    )
    automatic = not (triage or review or analysis) and automatic_project(snapshot)
    environment = (
        qualified_automatic_environment(runner)
        if automatic or environment_retry
        else {}
    )
    if automatic:
        if not environment:
            raise RunConflict(PROJECT_SETUP_UNQUALIFIED)
        from viberr_runner.delivery import DeliveryError
        from viberr_runner.factory_delivery import require_project_review_configuration

        try:
            require_project_review_configuration(snapshot)
        except DeliveryError as exc:
            raise RunConflict(str(exc)) from None
        snapshot["project_setup_version"] = PROJECT_SETUP_VERSION
        snapshot[PROJECT_SETUP_RECIPE] = environment[PROJECT_SETUP_RECIPE]
        capabilities = effective_project_setup_capabilities(
            environment, snapshot["execution_policy"]
        )
        if capabilities is not None:
            snapshot[PROJECT_SETUP_CAPABILITIES] = capabilities
    if environment_retry and not requeue_environment_claim(
        current, runner, snapshot, environment
    ):
        raise RunConflict(
            "The Automatic environment is still blocked; fetch candidates again."
        )
    if environment_retry:
        snapshot["automatic_environment_retry"] = True
    if triage:
        item = reserve_triage(current, run_id=run_id)
    else:
        item = claim_item(
            current,
            execution_ref=f"runner:{run_id}",
            native=True,
            manual_only=manual_only,
            review=review,
            analysis=analysis,
            followup_configuration=snapshot if current.followup else None,
            retained_request_id=retained_request_id,
        )
    if item is None:
        raise RunConflict("Candidate work changed; fetch candidates again.")
    trial_scope = current_trial_scope()
    if trial_scope:
        snapshot["trial_scope"] = trial_claim_binding(item, trial_scope)
    if retained:
        binding = replay_snapshot(retained)
        snapshot["retained_fix"] = binding
        requirements = retained_requirements(retained.original)
        proposal = requirements["automatic_checks"]
        if proposal is not None:
            snapshot["retained_checks_digest"] = retained_checks_digest(
                run_id, binding, proposal
            )
        if "project_setup" in requirements:
            snapshot["project_setup_baseline"] = requirements["project_setup"]
            snapshot["project_setup_baseline_run_id"] = str(retained.original_id)
    if schedule(profile["global"], timezone.now())[0] is None:
        raise RunConflict(
            "The selected profile's processing window closed before claim."
        )
    if triage:
        snapshot.update(workflow="triage", triage=triage_identity(item))
    elif review:
        snapshot["review"] = deepcopy(item.source_snapshot)
    elif analysis:
        snapshot["analysis"] = deepcopy(item.source_snapshot)
    elif item.followup:
        snapshot["followup"] = deepcopy(item.followup)
        if automatic_project(snapshot):
            from .followup_services import (
                original_automatic_checks,
                original_delivery,
                prior_run,
            )

            previous = prior_run(item, item.followup)
            if original_delivery(item, previous).runner_id != runner.pk:
                raise RunConflict(
                    "Automatic follow-up requires the runner that owns the original frozen setup."
                )
            baseline = original_automatic_checks(item, previous, item.followup)
            snapshot["project_setup_baseline"] = baseline["project_setup"]
            snapshot["project_setup_baseline_run_id"] = baseline["run_id"]
            snapshot["project_setup_publication_run_id"] = baseline[
                "publication_run_id"
            ]
    if (
        not (triage or review or analysis)
        and automatic_project(snapshot)
        and project.build_outputs
    ):
        from .build_outputs import snapshot_build_outputs

        outputs = snapshot_build_outputs(
            project, secrets=(str(item.claim_token), item.claim_token.hex)
        )
        if outputs:
            snapshot["build_outputs"] = outputs
    if (
        not triage
        and snapshot.get("execution_kind") == "native"
        and (
            retained is not None
            or item.source == QueueItem.Source.GITHUB
            or (not review and not analysis and automatic_project(snapshot))
        )
    ):
        snapshot = {**snapshot, "issue_intake_required": True}
        effective = deepcopy(snapshot["effective"])
        factory = effective["factory"]
        if factory.get("enabled") is not True:
            factory["roles"]["intake"] = {
                "model": effective["implementation_model"],
                "instructions": effective["implementation_instructions"],
            }
            snapshot["effective"] = effective
        if item.source == QueueItem.Source.GITHUB and not item.followup:
            snapshot.update(
                freeze_documentation(item, allow_issue_references=retained is None)
            )
    snapshot["turn"] = "drain" if drain else "ordinary"
    if (
        not (triage or review or analysis)
        and snapshot.get("effective", {}).get("factory", {}).get("enabled") is True
    ):
        snapshot["factory_review_evidence_version"] = 2
        snapshot["factory_review_coverage_version"] = 1
        snapshot["factory_platform_verification_version"] = (
            PLATFORM_VERIFICATION_VERSION
        )
    snapshot["selection"] = claim_selection(
        runner,
        document["profiles"],
        profile,
        selection,
        drain=drain,
        counts_turn=not triage,
    )
    name, _ = present_workspace_payload(
        snapshot["selection"]["profile_name"],
        secrets=(str(item.claim_token), item.claim_token.hex),
    )
    snapshot["selection"]["profile_name"] = name or f"Profile #{profile_id}"
    if not triage:
        advance_turn(runner, profile_id, drain=drain)
    run = Run.objects.create(
        id=run_id,
        runner=runner,
        item=item,
        state=Run.State.ACTIVE,
        active_slot=1,
        configuration_revision=revision,
        configuration_snapshot=snapshot,
        source_snapshot=deepcopy(
            snapshot["triage"] if triage else item.source_snapshot
        ),
        claim_digest=token_digest(str(item.claim_token)),
    )
    if retained:
        retained.replay = run
        retained.save(update_fields=["replay"])
    return run


@transaction.atomic
def recover_claim(*, runner, run_id):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    token = run.item.claim_token if run.item else None
    verify_active(run, token, allow_cancellation=True, allow_triage=True)
    return run


def json_digest(value):
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


@sensitive_variables()
def redact_payload(value, secrets, depth=0, *, preserve_secret_versions=False):
    if depth > 20:
        raise ValidationError({"body": "Reduce JSON nesting to at most 20 levels."})
    if isinstance(value, str):
        if "\x00" in value:
            raise ValidationError(
                {"body": "JSON strings cannot contain null characters."}
            )
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValidationError({"body": "Send valid Unicode strings."}) from None
        for secret in secrets:
            if secret:
                value = re.sub(re.escape(secret), "[redacted]", value, flags=re.I)
        return value
    if isinstance(value, list):
        return [
            redact_payload(
                item,
                secrets,
                depth + 1,
                preserve_secret_versions=preserve_secret_versions,
            )
            for item in value
        ]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            sensitive = re.search(
                r"token|secret|password|authorization|private.?key|encrypted_payload",
                key,
                re.I,
            )
            safe_key = redact_payload(
                key,
                secrets,
                depth + 1,
                preserve_secret_versions=preserve_secret_versions,
            )
            metadata = key == "secret_version" and type(item) is int
            sensitive = sensitive and not (preserve_secret_versions and metadata)
            result[safe_key] = (
                "[redacted]"
                if sensitive
                else redact_payload(
                    item,
                    secrets,
                    depth + 1,
                    preserve_secret_versions=preserve_secret_versions,
                )
            )
        return result
    return value


def append_evidence(run, operation_id, kind, payload):
    previous = RunEvidence.objects.filter(run=run, operation_id=operation_id).first()
    if previous is not None:
        if previous.kind != kind or json_digest(previous.payload) != json_digest(
            payload
        ):
            raise RunConflict(
                "This evidence operation ID already has different content."
            )
        return previous, False
    if run.evidence.count() >= MAX_EVIDENCE_ENTRIES:
        raise RunConflict("Run evidence limit reached.")
    return (
        RunEvidence.objects.create(
            run=run, operation_id=operation_id, kind=kind, payload=payload
        ),
        True,
    )


@transaction.atomic
@sensitive_variables()
def record_evidence(
    *, runner, run_id, claim_token, operation_id, kind, payload, progress=None
):
    if kind == "publication_observation":
        raise RunConflict(
            "Publication observations are written only by trusted provider reconciliation."
        )
    if (
        kind
        in {"review_input", "review_report"}
        | PUBLICATION_RECEIPTS
        | ANALYSIS_EVIDENCE
        | TRIAGE_EVIDENCE
    ):
        raise RunConflict(
            "This evidence is written only by its dedicated trusted workflow."
        )
    lock_controller(runner)
    run = owned_run(runner, run_id)
    if any(
        operation_id == uuid.uuid5(run.pk, protected_kind)
        for protected_kind in PUBLICATION_RECEIPTS
    ):
        raise RunConflict("This operation ID is reserved for optional publication.")
    if any(operation_id == uuid.uuid5(run.pk, kind) for kind in ANALYSIS_EVIDENCE):
        raise RunConflict("This operation ID is reserved for private analysis.")
    if any(operation_id == uuid.uuid5(run.pk, kind) for kind in TRIAGE_EVIDENCE):
        raise RunConflict("This operation ID is reserved for issue assessment.")
    if operation_id == private_fix_operation(run.pk) and kind != PRIVATE_FIX:
        raise RunConflict("This operation ID is reserved for private fix evidence.")
    from viberr_runner.native_contract import ARTIFACT_KINDS, FACT_KINDS

    if is_review_run(run) and kind not in {
        "native_intent",
        "native_agent",
        "native_termination",
    }:
        raise RunConflict("Private reviews accept only reviewer operation evidence.")
    if is_analysis_run(run) and kind not in {
        "native_intent",
        "native_agent",
        "native_validation",
        "native_termination",
    }:
        raise RunConflict(
            "Private analysis accepts only reviewer and probe operation evidence."
        )
    triage = is_triage_run(run)
    if triage and (
        progress is not None
        or kind not in {"native_intent", "native_agent", "native_termination"}
    ):
        raise RunConflict(
            "Issue assessment accepts only private reviewer operation evidence."
        )
    if run.configuration_snapshot.get("fix_intent") == "private" and kind in {
        "delivery",
        "native_delivery",
        "verified_delivery",
    }:
        raise RunConflict("Private fixes cannot record publication evidence.")
    reporting = run.configuration_snapshot.get(
        "execution_kind"
    ) == "native" and kind in FACT_KINDS | {"verified_delivery"}
    verify_active(
        run,
        claim_token,
        allow_cancellation=reporting and kind != PRIVATE_FIX,
        allow_triage=triage,
    )
    if kind == PRIVATE_FIX:
        if run.configuration_snapshot.get(
            "fix_intent"
        ) != "private" or operation_id != private_fix_operation(run.pk):
            raise RunConflict(
                "Private fix evidence requires an explicitly private claim and its reserved operation."
            )
        from .private_fix_evidence import sanitize_preview

        payload = sanitize_preview(payload, run=run)
    progress_fields = [field for field in (progress or {}) if field != "stage"]
    values = [progress[field] for field in progress_fields]
    safe_kind, safe_payload, values = redact_run_payload(run, [kind, payload, values])
    if (
        project_setup_claim(run.configuration_snapshot)
        and kind in ARTIFACT_KINDS | {"verified_delivery"}
        and (safe_kind != kind or safe_payload != payload)
    ):
        raise RunConflict("Automatic evidence contains protected credential material.")
    payload = safe_payload
    if safe_kind != kind:
        if kind == "native_termination":
            raise RunConflict(
                "Native termination evidence kind conflicts with selected credential material."
            )
        if is_review_run(run):
            raise RunConflict(
                "Review evidence kind conflicts with selected credential material."
            )
        if is_analysis_run(run):
            raise RunConflict(
                "Analysis evidence kind conflicts with selected credential material."
            )
        if triage:
            raise RunConflict(
                "Issue assessment evidence kind conflicts with selected credential material."
            )
    kind = safe_kind
    if progress is not None:
        progress.update(zip(progress_fields, values))
    previous = run.evidence.filter(operation_id=operation_id).first()
    if kind in ARTIFACT_KINDS and previous is None:
        from .native_services import bind_artifact

        run = bind_artifact(run, claim_token, kind, payload, operation_id)
    if kind == "verified_delivery" and previous is None:
        from .delivery import validate_delivery

        validate_delivery(run, payload)
        if run.configuration_snapshot.get("execution_kind") == "native" and payload.get(
            "operation_id"
        ) != str(operation_id):
            raise RunConflict(
                "Native delivery evidence must use its saved metadata operation identity."
            )
    evidence, created = append_evidence(run, operation_id, kind, payload)
    if created and progress is not None:
        for field, value in progress.items():
            setattr(run, field, value)
        run.save(update_fields=[*progress, "updated_at"])
    return evidence


def validate_success(run, result_url):
    from .delivery import validate_success as validate_delivery_success

    validate_delivery_success(run, result_url)


@sensitive_variables()
def finish_run(
    *,
    runner,
    run_id,
    claim_token,
    status,
    result_url="",
    error_summary="",
    outcome="",
    review_report=None,
    analysis_report=None,
    triage_report=None,
):
    result = {
        "status": status,
        "result_url": result_url,
        "error_summary": error_summary,
        "outcome": outcome,
    }
    run = owned_run(runner, run_id)
    if is_triage_run(run):
        if review_report is not None or analysis_report is not None:
            raise RunConflict(
                "Issue assessment cannot report a review or analysis result."
            )
        from .triage_evidence import finish_triage_run

        return finish_triage_run(runner, run, claim_token, result, triage_report)
    if triage_report is not None or outcome == "triaged":
        raise RunConflict("An issue assessment result requires an owned triage run.")
    if is_analysis_run(run):
        if review_report is not None:
            raise RunConflict("A private review result requires an owned review run.")
        from .analysis_evidence import finish_analysis_run

        return finish_analysis_run(runner, run, claim_token, result, analysis_report)
    if analysis_report is not None or outcome == "analyzed":
        raise RunConflict("A private analysis result requires an owned analysis run.")
    if is_review_run(run):
        from .review_evidence import finish_review_run

        return finish_review_run(runner, run, claim_token, result, review_report)
    if review_report is not None or outcome == "reviewed":
        raise RunConflict("A private review result requires an owned review run.")
    return _finish_run(runner=runner, run_id=run_id, claim_token=claim_token, **result)


@transaction.atomic
@sensitive_variables()
def _finish_run(
    *, runner, run_id, claim_token, status, result_url, error_summary, outcome
):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    from .native_services import registered, known_delivery_url

    followup = run.configuration_snapshot.get("followup")
    private = run.configuration_snapshot.get("fix_intent") == "private"
    automatic = automatic_project(run.configuration_snapshot)
    native = private or bool(followup) or registered(run) or automatic
    if private and result_url:
        raise RunConflict("Private fixes cannot report a publication URL.")
    if outcome == PRIVATE_FIX_OUTCOME and not private:
        raise RunConflict("Private completion requires an explicitly private claim.")
    if native and not private and status == QueueItem.Status.FAILED:
        if followup:
            result_url = f"https://github.com/{followup['workspace']['repository']}/pull/{followup['pull_number']}"
        else:
            result_url = result_url or known_delivery_url(run)
    if native and not outcome:
        outcome = (
            "delivered"
            if status == QueueItem.Status.SUCCEEDED
            else "canceled" if run.cancellation_requested_at else "failed"
        )
    result = {
        "status": status,
        "result_url": result_url,
        "error_summary": error_summary,
    }
    if outcome:
        if outcome not in TERMINAL_OUTCOMES | {
            "delivered",
            "failed",
            "canceled",
            "no_change",
            "needs_info",
            "rejected",
            PRIVATE_FIX_OUTCOME,
        }:
            raise ValidationError({"outcome": "Choose a native terminal outcome."})
        result["outcome"] = outcome
        if outcome == "no_change" and not error_summary.strip():
            raise ValidationError(
                {"error_summary": "Explain why native work made no changes."}
            )
    digest = json_digest(result)
    if run.state == Run.State.COMPLETED:
        if (
            token_digest(str(claim_token)) != run.claim_digest
            or digest != run.finish_digest
        ):
            raise RunConflict(
                "This run already completed with a different claim or result."
            )
        return run
    verify_active(run, claim_token, allow_cancellation=True)
    if outcome in {"needs_info", "rejected"}:
        from .factory_native import terminal_outcome

        terminal_outcome(run, outcome)
    if outcome in TERMINAL_OUTCOMES and (
        not automatic
        or run.configuration_snapshot.get("execution_kind") != "native"
        or status != QueueItem.Status.FAILED
        or not error_summary.strip()
        or run.evidence.filter(kind="native_intent", payload__kind="delivery").exists()
        or run.evidence.filter(kind="native_delivery").exists()
    ):
        raise RunConflict(
            "An Automatic checks blocker requires an unfinished native fix and a reason."
        )
    if run.cancellation_requested_at and (
        status != QueueItem.Status.FAILED or not run.cancellation_confirmed_at
    ):
        raise RunConflict(
            "Cancellation requires confirmed termination and a failed result."
        )
    result_url, error_summary = redact_run_payload(run, [result_url, error_summary])
    result.update(result_url=result_url, error_summary=error_summary)
    if native:
        from .native_services import lock_scope, require_termination

        run, document = lock_scope(
            run,
            claim_token,
            reporting=True,
            require_configuration=status == QueueItem.Status.SUCCEEDED
            and "retained_fix" not in run.configuration_snapshot,
        )
        require_termination(run)
        if run.cancellation_requested_at and (
            status != QueueItem.Status.FAILED or not run.cancellation_confirmed_at
        ):
            raise RunConflict(
                "Cancellation requires confirmed termination and a failed result."
            )
        success = PRIVATE_FIX_OUTCOME if private else "delivered"
        expected_status = (
            QueueItem.Status.SUCCEEDED
            if outcome == success
            else QueueItem.Status.FAILED
        )
        if status != expected_status or (private and outcome == "delivered"):
            raise RunConflict("Native outcome differs from its queue result.")
        if run.cancellation_requested_at and outcome != "canceled":
            raise RunConflict(
                "Canceled native work must retain its cancellation outcome."
            )
        if (
            outcome == "no_change"
            and run.evidence.filter(kind="native_delivery").exists()
        ):
            raise RunConflict("Published native work cannot be reported as no change.")
    if status == QueueItem.Status.SUCCEEDED:
        if private:
            from .private_fix_evidence import require_private_success

            require_private_success(run, document)
        else:
            validate_success(run, result_url)
    updated = finish_item(
        item_id=run.item_id,
        claim_token=claim_token,
        runner_run=run,
        status=status,
        result_url=result_url,
        error_summary=error_summary,
    )
    if not updated:
        raise RunConflict("Item is not running under this claim.")
    complete_run(run, status, result_url, error_summary, digest, outcome)
    if native and run.retry_requested_at:
        from .native_services import complete_retry

        complete_retry(run)
    return owned_run(runner, run_id)


def complete_run(run, status, result_url, error_summary, digest, outcome):
    run.state = Run.State.COMPLETED
    run.active_slot = None
    run.stage = Run.Stage.FINISHED
    run.wait_reason = ""
    run.finished_at = timezone.now()
    run.result_status = status
    run.result_url = result_url
    run.error_summary = error_summary
    run.finish_digest = digest
    run.native_outcome = outcome
    run.save()


def uuid_field(data, field):
    try:
        value = data[field]
        if not isinstance(value, str):
            raise ValueError
        return uuid.UUID(value)
    except (KeyError, ValueError):
        raise ValidationError({field: "Send a UUID string."}) from None
