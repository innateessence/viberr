"""Read project verification accepted under an earlier Automatic profile."""

from django.core.exceptions import ValidationError

from viberr_runner import native_contract as contract

from .automatic_recovery import PROJECT_SETUP_RECIPE, project_setup_claim
from .native_services import (
    _require_termination,
    _validate_termination_binding,
    check_workspace,
    receipt_binding,
    saved,
    validate_claimed_fork,
)
from .project_setup_authority import project_worker_identity
from .services import RunConflict


def validate_saved_validation(run, value, *, allow_expired_context=False):
    snapshot = run.configuration_snapshot
    if project_setup_claim(snapshot):
        reference = value.get("profile") if isinstance(value, dict) else None
        if (
            not isinstance(reference, dict)
            or reference.get("profile_digest") != snapshot[PROJECT_SETUP_RECIPE]
        ):
            raise contract.NativeContractError(
                "Recorded project verification differs from its claimed profile."
            )
    try:
        contract.validate_native_artifact("native_validation", value)
    except contract.NativeContractError:
        try:
            _validate_archived_project_result(run, value, allow_expired_context)
        except (
            RunConflict,
            ValidationError,
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
        ):
            raise contract.NativeContractError(
                "Recorded project verification differs from its immutable run bindings."
            ) from None


def _validate_archived_project_result(run, value, allow_expired_context):
    snapshot = run.configuration_snapshot
    if not project_setup_claim(snapshot) or value["run_id"] != str(run.pk):
        raise RunConflict("Project verification has no matching Automatic claim.")
    intent_id = contract.identifier(value["intent_id"])
    if not run.evidence.filter(kind="native_validation", payload=value).exists():
        raise RunConflict("Project verification was not saved for this run.")
    intent = saved(run, intent_id, "native_intent")
    workspace = saved(
        run,
        contract.identifier(intent.payload["data"]["workspace_id"]),
        "native_workspace",
    )
    context = run.contexts.filter(pk=intent.payload["context_id"]).first()
    if context is None:
        retention = getattr(run, "retention", None)
        if (
            not allow_expired_context
            or not retention
            or not retention.documents_removed_at
            or not retention.reporting_acknowledged_at
            or not run.finished_at
            or run.source_snapshot.get("purged") is not True
            or intent.payload["context_id"] != run.context_reference
        ):
            raise RunConflict("Project verification has no retained context.")
        contract.sha(run.source_snapshot["digest"])
    validate_archived_project_binding(run, value, intent, workspace, context)


def validate_archived_project_binding(
    run, value, intent_entry, workspace_entry, context
):
    snapshot = run.configuration_snapshot
    intent = intent_entry.payload
    data = intent["data"]
    if (
        value["run_id"] != str(run.pk)
        or intent_entry.run_id != run.pk
        or workspace_entry.run_id != run.pk
        or value["intent_id"] != str(intent_entry.operation_id)
        or data["workspace_id"] != str(workspace_entry.operation_id)
        or any(
            value[key] != data[key]
            for key in (
                "run_id",
                "tree_sha",
                "source_digest",
                "profile",
                "provenance",
                "project_setup",
                "purpose",
            )
        )
    ):
        raise RunConflict("Project verification differs from its saved intent.")
    contract.validate_recorded_project_result(
        value, intent=intent, claimed_profile_digest=snapshot[PROJECT_SETUP_RECIPE]
    )

    binding = value["project_setup"]
    certificate = data["project_setup_certificate"]
    if (
        intent["policy_digest"] != snapshot["policy_digest"]
        or certificate["binding"]["policy_digest"] != snapshot["policy_digest"]
    ):
        raise RunConflict("Project verification differs from its claimed policy.")

    workspace = workspace_entry.payload
    contract.validate_native_artifact("native_workspace", workspace)
    candidate = workspace["workspace"]
    if (
        workspace["context_id"] != intent["context_id"]
        or workspace["context_digest"] != intent["context_digest"]
        or workspace["attempt"] != intent["attempt"]
        or workspace["source_digest"] != value["source_digest"]
        or workspace["requirements_digest"] != value["profile"]["dependency_digest"]
        or workspace.get("missing_automatic_inputs")
        or candidate["tree_sha"] != value["tree_sha"]
        or candidate["commit_sha"] != binding["commit_sha"]
    ):
        raise RunConflict("Project verification differs from its recorded workspace.")
    if context is None:
        _validate_expired_context_worker(
            run, workspace, intent, binding["execution_identity"]
        )
    else:
        _validate_archived_context(run, context, workspace, intent)

    [operation] = data["operations"]
    [check] = value["checks"]
    manifest = operation["manifest"]
    receipt = check["receipt"]
    passed = value["state"] == "passed"
    receipt_binding(run, receipt, manifest, passed=passed)
    if receipt["operation_id"] != manifest["operation_id"] or (
        passed
        and (
            receipt["source_digest"] != value["source_digest"]
            or receipt["started_at"] < certificate["ended_at"]
        )
    ):
        raise RunConflict("Project verification differs from its protected receipt.")


def _validate_archived_context(run, context, workspace, intent):
    document = context.document
    if (
        context.run_id != run.pk
        or str(context.pk) != intent["context_id"]
        or context.digest != intent["context_digest"]
        or context.digest != contract.digest(document)
        or document["run_id"] != str(run.pk)
        or document["source"] != run.source_snapshot
        or document["validation_profile"] != intent["data"]["profile"]
        or document["policy_digest"] != intent["policy_digest"]
        or project_worker_identity(context)
        != intent["data"]["project_setup"]["execution_identity"]
    ):
        raise RunConflict("Project verification differs from its recorded context.")
    validate_claimed_fork(run, document["repository"].get("fork"))
    check_workspace(run, workspace["workspace"], context)


def _validate_expired_context_worker(run, workspace, intent, identity):
    builder_id = workspace["agent_intent_id"]
    builder = saved(run, builder_id, "native_intent").payload
    result = run.evidence.filter(
        kind="native_agent", payload__intent_id=builder_id, payload__successful=True
    ).last()
    contract.validate_intent(builder)
    if result is None or builder["kind"] != "agent":
        raise RunConflict("Expired context requires its recorded builder.")
    session = builder["data"]["session"]
    contract.validate_native_artifact("native_agent", result.payload)
    receipt = result.payload["receipt"]
    if (
        any(
            builder[key] != intent[key]
            for key in ("context_id", "context_digest", "attempt", "policy_digest")
        )
        or session["manifest"]["profile_id"] != "automatic-build"
        or session["execution_identity"] != identity
        or receipt["execution_identity"] != identity
        or receipt["run_id"] != str(run.pk)
        or receipt["operation_id"] != session["manifest"]["operation_id"]
        or receipt["export_digest"] != workspace["export_digest"]
    ):
        raise RunConflict("Expired context differs from its recorded builder.")


def require_archived_private_termination(run):
    def intent_operations(intent):
        if intent["kind"] == "validation" and "project_setup" in intent["data"]:
            return contract.recorded_project_intent_operations(
                intent,
                claimed_profile_digest=run.configuration_snapshot[PROJECT_SETUP_RECIPE],
            )
        return contract.intent_operations(intent)

    def validate(run, value):
        try:
            contract.validate_native_artifact("native_termination", value)
            _validate_termination_binding(run, value, intent_operations)
        except contract.NativeContractError as exc:
            raise RunConflict(str(exc)) from None

    _require_termination(run, validate)
