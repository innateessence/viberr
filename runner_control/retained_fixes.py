"""Private storage for an exact candidate backed by signed-off run evidence."""

from dataclasses import asdict
from hashlib import sha256

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import selected_credential_values
from credentials.references import snapshot_redaction_credential_ids
from viberr_runner import native_contract as contract
from viberr_runner.private_fix import KIND, OUTCOME, operation_id, safe_diff
from viberr_runner.retained_candidate import RetainedCandidate, RetainedCandidateError

from .models import RetainedFix, Run, RunRetention
from .native_services import authorize, context, lock_scope, require_termination, saved
from .private_fix_evidence import bound_result, completed_private_result
from .retention import document_retention_days
from .services import RunConflict, lock_controller, owned_run


def candidate_binding(run):
    receipt = _candidate_receipt(run)
    workspace, checks = bound_result(run, receipt)
    ctx = context(run, receipt["context_id"], receipt["context_digest"])
    return _candidate_binding(run, ctx, workspace, checks)


def _candidate_receipt(run):
    receipt = saved(run, operation_id(run.pk), KIND).payload
    contract.validate_native_artifact(KIND, receipt)
    if receipt["diff_status"] == "withheld":
        raise RunConflict("The private candidate was withheld.")
    return receipt


def _candidate_binding(run, ctx, workspace, checks):
    repository = ctx.document["repository"]
    if workspace["base_revision"] != repository["base_revision"]:
        raise RunConflict("The private candidate base differs from the saved context.")
    return RetainedCandidate(
        workspace_id=str(run.pk),
        base_sha=repository["base_revision"],
        base_tree_sha=repository["base_tree_sha"],
        head_sha=workspace["commit_sha"],
        tree_sha=workspace["tree_sha"],
        source_digest=checks["source_digest"],
    )


def fix_expired(original_run):
    if RunRetention.objects.filter(
        run=original_run, documents_removed_at__isnull=False
    ).exists():
        return True
    days = document_retention_days(original_run)
    return (
        not days
        or days < 1
        or (
            original_run.finished_at is not None
            and (timezone.now() - original_run.finished_at).days >= days
        )
    )


def available_fix(original_run, *, lock=False):
    return _available_fix(original_run, lock=lock, for_download=False)


def downloadable_fix(original_run, *, lock=False):
    return _available_fix(original_run, lock=lock, for_download=True)


def _available_fix(original_run, *, lock, for_download):
    if (
        original_run.state != Run.State.COMPLETED
        or original_run.result_status != "succeeded"
        or original_run.native_outcome != OUTCOME
        or original_run.result_url
        or not original_run.finished_at
        or original_run.cancellation_requested_at
    ):
        return None
    fixes = RetainedFix.objects.defer("bundle").filter(
        original=original_run, bundle__isnull=False
    )
    if lock:
        fixes = fixes.select_for_update()
    fix = fixes.first()
    if fix is None or fix_expired(original_run):
        return None
    try:
        if for_download:
            ctx, workspace, checks = completed_private_result(
                original_run, _candidate_receipt(original_run)
            )
            binding = _candidate_binding(original_run, ctx, workspace, checks)
        else:
            binding = candidate_binding(original_run)
        if fix.binding != asdict(binding):
            return None
        if not for_download:
            require_termination(original_run)
    except (
        RunConflict,
        ValidationError,
        contract.NativeContractError,
        RetainedCandidateError,
        KeyError,
        TypeError,
    ):
        return None
    return fix


def replay_snapshot(fix):
    return {
        "schema_version": 1,
        "original_run_id": str(fix.original_id),
        "request_id": str(fix.request_id),
        "binding": dict(fix.binding),
        "bundle_digest": fix.bundle_digest,
    }


@transaction.atomic
@sensitive_variables()
def store_fix(runner, run_id, claim_token, binding, bundle, digest, control_secrets):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    if run.configuration_snapshot.get("fix_intent") != "private":
        raise RunConflict("Retention requires an owned nonpublishing fix.")
    run, document = lock_scope(run, claim_token)
    authorize(run, document)
    try:
        expected = asdict(candidate_binding(run))
    except (contract.NativeContractError, RetainedCandidateError, KeyError, TypeError):
        raise RunConflict("Unable to verify the private candidate.") from None
    if binding != expected:
        raise RunConflict("Retention differs from the saved private candidate.")
    previous = RetainedFix.objects.filter(original=run).first()
    if previous is not None:
        if (
            previous.binding == expected
            and previous.bundle_digest == digest
            and bytes(previous.bundle or b"") == bundle
        ):
            check_bundle(
                previous,
                bundle,
                claim_token=claim_token,
                control_secrets=control_secrets,
            )
            return previous
        raise RunConflict("A different candidate was already retained for this run.")
    fix = RetainedFix(
        original=run, binding=expected, bundle_digest=digest, bundle=bundle
    )
    check_bundle(fix, bundle, claim_token=claim_token, control_secrets=control_secrets)
    fix.save(force_insert=True)
    return fix


@transaction.atomic
@sensitive_variables()
def read_fix(runner, run_id, claim_token, control_secrets=()):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    run, document = lock_scope(run, claim_token)
    snapshot = run.configuration_snapshot.get("retained_fix")
    if not snapshot or not isinstance(snapshot, dict):
        raise RunConflict("Retained source requires an authorized publication attempt.")
    original = Run.objects.filter(retained_fix__replay=run, item_id=run.item_id).first()
    fix = available_fix(original, lock=True) if original is not None else None
    if fix is None or fix.replay_id != run.pk or snapshot != replay_snapshot(fix):
        raise RunConflict("The retained private candidate is unavailable.")
    authorize(run, document)
    references = snapshot_redaction_credential_ids(run.configuration_snapshot)
    bundle = load_bundle(
        fix,
        claim_token=claim_token,
        control_secrets=control_secrets,
        extra_references=references,
    )
    return fix.bundle_digest, bundle


@sensitive_variables()
def protected_values(run, claim_token, control_secrets, extra_references):
    references = snapshot_redaction_credential_ids(run.configuration_snapshot)
    references.update(extra_references)
    try:
        selected = selected_credential_values(references, lock=False)
    except ValidationError:
        raise RunConflict("The retained private candidate is unavailable.") from None
    return (
        *control_secrets,
        str(claim_token) if claim_token else "",
        claim_token.hex if claim_token else "",
        settings.SECRET_KEY,
        settings.VIBERR_API_TOKEN,
        settings.VIBERR_CREDENTIAL_KEY,
        *(database.get("PASSWORD", "") for database in settings.DATABASES.values()),
        *selected,
    )


@sensitive_variables()
def check_bundle(
    fix, bundle, *, claim_token=None, control_secrets=(), extra_references=()
):
    from viberr_runner.retained_candidate import validate_bundle

    if sha256(bundle).hexdigest() != fix.bundle_digest:
        raise RunConflict("The retained private candidate is unavailable.")
    secrets = protected_values(
        fix.original, claim_token, control_secrets, extra_references
    )
    if not safe_diff(bundle.decode("utf-8", errors="surrogateescape"), secrets):
        raise RunConflict("The private candidate contains sensitive material.")
    try:
        validate_bundle(bundle, RetainedCandidate(**fix.binding), secrets=secrets)
    except TypeError:
        raise RunConflict("The retained private candidate is unavailable.") from None
    except RetainedCandidateError as exc:
        raise RunConflict(str(exc)) from None


@sensitive_variables()
def load_bundle(fix, *, claim_token=None, control_secrets=(), extra_references=()):
    bundle = bytes(fix.bundle or b"")
    check_bundle(
        fix,
        bundle,
        claim_token=claim_token,
        control_secrets=control_secrets,
        extra_references=extra_references,
    )
    return bundle
