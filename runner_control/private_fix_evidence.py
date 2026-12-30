"""Authorize and present the retained result of an explicitly private fix."""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import selected_credential_values
from credentials.references import snapshot_redaction_credential_ids
from system_logs.redaction import redact
from viberr_runner import native_contract as contract
from viberr_runner.delivery import DeliveryError
from viberr_runner.factory_delivery import factory_enabled
from viberr_runner.private_fix import KIND, OUTCOME, operation_id, safe_diff

from .automatic_recovery import project_setup_claim
from .factory_delivery import validate_factory_workspace
from .factory_native import latest_artifact
from .native_services import (
    authorize,
    context,
    passing_workspace_validation,
    require_termination,
    saved,
)
from .models import Run, RunRetention
from .services import PUBLICATION_RECEIPTS, RunConflict, is_private_run


@sensitive_variables()
def sanitize_preview(value, *, control_secrets=(), run=None):
    contract.validate_native_artifact(KIND, value)
    diff = value["diff"]
    if not diff:
        return value
    try:
        safe = safe_diff(diff, control_secrets) and redact(diff, ()) == diff
        if safe and run is not None:
            secrets = [
                settings.SECRET_KEY,
                settings.VIBERR_API_TOKEN,
                settings.VIBERR_CREDENTIAL_KEY,
                *(
                    database.get("PASSWORD", "")
                    for database in settings.DATABASES.values()
                ),
            ]
            claim = run.item.claim_token
            if claim:
                secrets.extend((str(claim), claim.hex))
            references = snapshot_redaction_credential_ids(run.configuration_snapshot)
            secrets.extend(selected_credential_values(references, lock=False))
            safe = safe_diff(diff, secrets)
    except (ImproperlyConfigured, ValidationError, ValueError, KeyError):
        safe = False
    return value if safe else {**value, "diff": "", "diff_status": "withheld"}


def bound_result(run, value):
    snapshot = run.configuration_snapshot
    if (
        snapshot.get("fix_intent") != "private"
        or snapshot.get("followup")
        or "retained_fix" in snapshot
        or is_private_run(run)
        or run.evidence.filter(
            kind__in={"native_delivery", "verified_delivery", "publication_observation"}
            | PUBLICATION_RECEIPTS
        ).exists()
        or run.evidence.filter(kind="native_intent", payload__kind="delivery").exists()
    ):
        raise RunConflict("Private fix evidence requires an owned nonpublishing fix.")
    ctx = context(run, value["context_id"], value["context_digest"])
    workspace = saved(run, value["workspace_id"], "native_workspace")
    validation = saved(run, value["validation_id"], "native_validation")
    intents = run.evidence.filter(kind="native_intent")
    latest_build = next(
        (
            entry
            for entry in intents.filter(payload__kind="agent").order_by("-pk")
            if entry.payload["data"].get("factory", {}).get("role") in {None, "build"}
        ),
        None,
    )
    latest_check = intents.filter(payload__kind="validation").last()
    source = workspace.payload
    if (
        str(ctx.pk) != run.context_reference
        or source["context_id"] != str(ctx.pk)
        or source["context_digest"] != ctx.digest
        or workspace != run.evidence.filter(kind="native_workspace").last()
        or validation != run.evidence.filter(kind="native_validation").last()
        or latest_build is None
        or str(latest_build.operation_id) != source["agent_intent_id"]
        or latest_check is None
        or str(latest_check.operation_id) != validation.payload["intent_id"]
        or source["workspace"]["tree_sha"]
        == ctx.document["repository"]["base_tree_sha"]
        or source["workspace"].get("fork") is not None
    ):
        raise RunConflict(
            "Private fix evidence requires the latest changed candidate and trusted checks."
        )
    checks = passing_workspace_validation(run, ctx, value["workspace_id"], source)
    if project_setup_claim(snapshot) and not factory_enabled(snapshot):
        from viberr_runner.factory_delivery import require_private_project_preview

        intake = latest_artifact(run, ctx, "intake").document["payload"]
        try:
            require_private_project_preview(snapshot, intake, source)
        except DeliveryError as exc:
            raise RunConflict(str(exc)) from None
    else:
        validate_factory_workspace(run, source["workspace"], ctx)
    return source["workspace"], checks


def bind_private_fix(run, document, operation, value):
    if operation != operation_id(run.pk) or run.cancellation_requested_at:
        raise RunConflict(
            "Private fix evidence requires its reserved active operation."
        )
    authorize(run, document)
    bound_result(run, value)


def require_private_success(run, document):
    entry = saved(run, operation_id(run.pk), KIND)
    contract.validate_native_artifact(KIND, entry.payload)
    authorize(run, document)
    bound_result(run, entry.payload)


def private_fix_summary(run):
    if (
        run.native_outcome != OUTCOME
        or run.state != Run.State.COMPLETED
        or run.result_status != "succeeded"
        or run.result_url
        or run.configuration_snapshot.get("fix_intent") != "private"
    ):
        return None
    summary = {
        "diff": "",
        "diff_status": "unavailable",
        "workspace": None,
        "checks": [],
    }
    entry = run.evidence.filter(kind=KIND, operation_id=operation_id(run.pk)).first()
    retention = RunRetention.objects.filter(run=run).first()
    if retention and retention.documents_removed_at:
        return {**summary, "diff_status": "expired"}
    if entry is None:
        return summary
    try:
        contract.validate_native_artifact(KIND, entry.payload)
        workspace, validation = bound_result(run, entry.payload)
        require_termination(run)
        value = sanitize_preview(entry.payload, run=run)
        return {
            "diff": value["diff"],
            "diff_status": value["diff_status"],
            "workspace": {
                key: workspace[key]
                for key in ("base_revision", "commit_sha", "tree_sha")
            },
            "checks": [
                {"id": entry["id"], "exit_code": entry["exit_code"]}
                for entry in contract.validation_evidence(validation)["checks"]
            ],
        }
    except (
        RunConflict,
        ValidationError,
        contract.NativeContractError,
        KeyError,
        TypeError,
    ):
        return summary
