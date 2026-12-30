from django.core.exceptions import ValidationError
from django.db import transaction

from credentials.redaction import redact_run_payload
from viberr_runner import factory_contract as contract
from viberr_runner import native_contract as native
from viberr_runner.delivery import DeliveryError
from viberr_runner.factory_delivery import expected_routing
from viberr_runner.factory_roles import validate_issue_intake
from viberr_runner.factory_visual import (
    VisualEvidenceError,
    native_reference,
    require_visual_record,
)
from viberr_runner.native_sessions import NativeSessionError

from .factory_models import FactoryArtifact
from .factory_native import (
    bind_automatic_intake,
    intake_only,
    latest_artifact,
    require_artifact_binding,
    required_visual_artifact,
    review_coverage_required,
    verified_reviewer,
)
from .plan_models import ContextSnapshot, PlanVersion
from .plan_services import locked_run, previous_operation, require_safe_document
from .services import RunConflict, redact_payload


def checked_document(document):
    try:
        return contract.validate_artifact(document)
    except contract.FactoryContractError as exc:
        raise ValidationError({"document": str(exc)}) from None


def evidence(run, operation_id, kind):
    entry = run.evidence.filter(operation_id=operation_id, kind=kind).first()
    if entry is None:
        raise RunConflict("Factory artifact requires its saved native evidence.")
    try:
        native.validate_native_artifact(kind, entry.payload)
    except (native.NativeContractError, contract.FactoryContractError) as exc:
        raise RunConflict(str(exc)) from None
    return entry.payload


def bind_dispatched_specification(intent, document):
    descriptor = intent["data"].get("factory")
    if not isinstance(descriptor, dict) or any(
        key not in descriptor or descriptor[key] != document[key]
        for key in ("specification_id", "specification_digest")
    ):
        raise RunConflict(
            "Factory artifact differs from its dispatch-time specification."
        )


def bind_source(run, document, context):
    if document["role"] in {"intake", "specification"}:
        repository = context.document["repository"]
        retained = run.configuration_snapshot.get("retained_fix")
        tree_sha = (
            retained["binding"]["tree_sha"]
            if retained is not None
            else repository["base_tree_sha"]
        )
        expected = (
            context.document["source_digest"],
            tree_sha,
            repository["base_revision"],
            "",
        )
        workspace = None
    else:
        entry = run.evidence.filter(kind="native_workspace").order_by("-pk").first()
        if entry is None:
            raise RunConflict(
                "Factory candidate requires a saved owned native workspace."
            )
        workspace = evidence(run, entry.operation_id, "native_workspace")
        source = workspace.get("workspace", {})
        actual = (
            workspace.get("source_digest"),
            source.get("tree_sha"),
            source.get("base_revision"),
            source.get("commit_sha"),
        )
        expected = tuple(
            document[key]
            for key in ("source_digest", "tree_sha", "base_sha", "head_sha")
        )
        if workspace.get("context_id") != str(context.pk) or actual != expected:
            raise RunConflict(
                "Factory candidate differs from the current owned native workspace."
            )
        intent = evidence(run, workspace["agent_intent_id"], "native_intent")
        bind_dispatched_specification(intent, document)
        descriptor = intent["data"]["factory"]
        attempt = document["round"] - 1
        if (
            intent["kind"] != "agent"
            or intent["context_id"] != document["context_id"]
            or intent["context_digest"] != document["context_digest"]
            or descriptor["role"] != "build"
            or descriptor["round"] != document["round"]
            or intent["attempt"] != attempt
            or workspace["attempt"] != attempt
        ):
            raise RunConflict(
                "Factory candidate differs from its original build role/round."
            )
        return entry
    actual = tuple(
        document[key] for key in ("source_digest", "tree_sha", "base_sha", "head_sha")
    )
    if actual != expected:
        raise RunConflict("Factory source differs from its inspected context/base.")
    return workspace


def bind_corrected_environment(receipt, correction):
    proof = correction["proof"]
    prior_operations = {correction["operation_id"]}
    if correction["reason"] == "release_unavailable":
        previous = proof["resolution_context"]["proposal"]
    else:
        previous = proof["result"]["environment_preparation"]["binding"]
        prior_operations.add(previous["resolution_operation_id"])
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema_version") != 2
        or receipt.get("operation_id") in prior_operations
        or receipt.get("proposal_digest") == previous["proposal_digest"]
    ):
        raise RunConflict(
            "Corrected Automatic intake requires a fresh verified environment for its source."
        )


def bind_fresh_intake_environment(run, context, intake, execution, correction=None):
    from viberr_runner.native_automatic import matches_intake_tool_receipt

    baseline = intake.get("automatic_checks")
    receipt = baseline.get("tool_resolution") if isinstance(baseline, dict) else None
    if correction is not None:
        bind_corrected_environment(receipt, correction)
    if (
        isinstance(receipt, dict)
        and receipt.get("schema_version") == 2
        and not any(
            key in run.configuration_snapshot for key in ("followup", "retained_fix")
        )
        and not context.document.get("factory_generation")
        and not matches_intake_tool_receipt(
            receipt, context.document, execution["execution_identity"]["worker_boot"]
        )
    ):
        raise RunConflict(
            "Fresh Automatic intake requires the verified tool receipt for its source, policy and worker."
        )


def bind_execution(run, document, context, workspace, stages=()):
    execution = document["execution"]
    intent = evidence(run, execution["intent_id"], "native_intent")
    result = evidence(run, execution["result_id"], "native_agent")
    if (
        intent["kind"] != "agent"
        or intent["context_id"] != str(context.pk)
        or intent["context_digest"] != context.digest
    ):
        raise RunConflict(
            "Factory role requires an owned agent intent for its context."
        )
    if (
        result["intent_id"] != execution["intent_id"]
        or result["successful"] is not True
    ):
        raise RunConflict("Factory role requires its successful native result.")
    descriptor = intent["data"].get("factory")
    expected_descriptor = {
        "role": document["role"],
        "round": document["round"],
        "prompt_digest": execution["prompt_digest"],
        "input_digest": execution["input_digest"],
        "specification_id": document["specification_id"],
        "specification_digest": document["specification_digest"],
    }
    if stages:
        expected_descriptor["review_stage"] = stages[-1]["intent"]["data"]["factory"][
            "review_stage"
        ]
    if document["role"] == "intake":
        correction = run.evidence.filter(
            kind="native_intent",
            payload__context_id=str(context.pk),
            payload__data__factory__setup_correction__isnull=False,
        ).first()
        if correction is not None:
            if str(correction.operation_id) != execution["intent_id"]:
                raise RunConflict("Automatic intake must use the corrected execution.")
            expected_descriptor["setup_correction"] = correction.payload["data"][
                "factory"
            ]["setup_correction"]
        if document["payload"]["verdict"] == "accept":
            bind_fresh_intake_environment(
                run,
                context,
                document["payload"],
                execution,
                expected_descriptor.get("setup_correction"),
            )
    if descriptor != expected_descriptor:
        raise RunConflict("Factory artifact differs from its registered role dispatch.")
    session = intent["data"]["session"]
    manifest = session["manifest"]
    receipt = result["receipt"]
    expected = {
        "adapter": session["adapter"],
        "model": session["account"]["model"],
        "agent_version": result["agent_version"],
        "session_id": result["session_id"],
        "operation_id": manifest["operation_id"],
        "execution_identity": receipt.get("execution_identity"),
        "input_source_digest": manifest["source_digest"],
        "input_digest": manifest["context_digest"],
        "started_at": receipt["started_at"],
        "ended_at": receipt["ended_at"],
    }
    if any(execution[key] != value for key, value in expected.items()):
        raise RunConflict(
            "Factory execution differs from its immutable native receipt."
        )
    if (
        receipt["run_id"] != str(run.pk)
        or manifest["run_id"] != str(run.pk)
        or receipt["operation_id"] != manifest["operation_id"]
    ):
        raise RunConflict("Factory execution belongs to another run or operation.")
    if session["agent_version"] != result["agent_version"]:
        raise RunConflict("Factory native CLI version changed during execution.")
    if document["role"] == "build":
        if (
            workspace["agent_intent_id"] != execution["intent_id"]
            or receipt["export_digest"] != workspace["export_digest"]
        ):
            raise RunConflict(
                "Factory build differs from its verified workspace export."
            )
        if "retained_fix" in run.configuration_snapshot and not isinstance(
            document["payload"]["criteria"], dict
        ):
            raise RunConflict(
                "Retained build attestation requires evidence for every criterion."
            )
    elif (
        receipt["source_digest"] != document["source_digest"]
        or receipt["export_digest"] != document["source_digest"]
    ):
        raise RunConflict("A read-only factory role changed its inspected candidate.")


def bind_checks(run, document):
    payload = document["payload"]
    workspace = run.evidence.filter(kind="native_workspace").latest("pk")
    workspace_id = str(workspace.operation_id)
    if "workspace_id" in payload:
        if (
            payload["workspace_id"] != workspace_id
            or payload["state"] != "failed"
            or not workspace.payload.get("missing_automatic_inputs")
            or workspace.payload["attempt"] != document["round"] - 1
        ):
            raise RunConflict(
                "Factory input failure requires the current inspected missing inputs."
            )
        return
    validation = evidence(run, payload["validation_id"], "native_validation")
    intent = evidence(run, validation["intent_id"], "native_intent")
    expected = {key: document[key] for key in ("tree_sha", "source_digest")}
    if any(validation[key] != value for key, value in expected.items()):
        raise RunConflict("Factory checks differ from their native validation source.")
    if (
        validation["state"] != payload["state"]
        or (
            payload["state"] == "passed"
            and not native.independent_validation(validation)
        )
        or validation["run_id"] != str(run.pk)
        or intent["kind"] != "validation"
        or intent["context_id"] != document["context_id"]
        or intent["context_digest"] != document["context_digest"]
        or intent["data"]["workspace_id"] != workspace_id
        or intent["attempt"] != document["round"] - 1
    ):
        raise RunConflict("Factory checks differ from their saved outcome/context.")


def bind_routing(run, document, context, workspace):
    if (
        run.configuration_snapshot.get("factory_review_evidence_version") != 2
        and "factory_visual_paths" not in workspace
        and "visual_requirements" not in document["payload"]
    ):
        return
    checks = latest_artifact(run, context, "checks", round=document["round"])
    if checks.document["payload"]["state"] != "passed":
        raise RunConflict(
            "Factory routing requires the current passing independent checks."
        )
    require_artifact_binding(
        [checks],
        {
            key: document[key]
            for key in ("specification_id", "source_digest", "tree_sha", "head_sha")
        },
    )
    intake = latest_artifact(run, context, "intake").document["payload"]
    previous = run.factory_artifacts.filter(
        role="routing", round__lt=document["round"]
    ).last()
    try:
        expected = expected_routing(
            run.configuration_snapshot,
            intake,
            workspace,
            previous.document["payload"] if previous is not None else None,
        )
    except DeliveryError as exc:
        raise RunConflict(str(exc)) from None
    if expected != document["payload"] or expected["protected_paths"]:
        raise RunConflict(
            "Factory routing differs from the inspected paths and accepted intake."
        )


def bind_visual(run, document, context):
    routing = latest_artifact(run, context, "routing", round=document["round"])
    checks = latest_artifact(run, context, "checks", round=document["round"])
    require_artifact_binding(
        [routing, checks],
        {
            key: document[key]
            for key in ("specification_id", "source_digest", "tree_sha", "head_sha")
        },
    )
    if (
        checks.document["payload"]["state"] != "passed"
        or "visual_requirements" not in routing.document["payload"]
    ):
        raise RunConflict("Visual evidence requires current routed independent checks.")
    payload = document["payload"]
    try:
        require_visual_record(routing.document["payload"], payload, document)
        if "native" in payload:
            validation = evidence(
                run, checks.document["payload"]["validation_id"], "native_validation"
            )
            if native_reference(validation, document) != payload["native"]:
                raise VisualEvidenceError(
                    "Native visual proof differs from the protected validation result."
                )
    except VisualEvidenceError as exc:
        raise RunConflict(str(exc)) from None
    if "web" in payload:
        from viberr_executor.contracts import Limits
        from viberr_executor.local_services import browser_profile

        identity = payload["web"]["receipt"]["execution_identity"]
        role = context.document["factory"]["profiles"].get("reviewer-ui")
        if role is None:
            raise RunConflict(
                "Browser capture requires the frozen qualified visual reviewer."
            )
        qualification = role["qualification"]
        image = qualification["image_digest"]
        registered = browser_profile(
            image, Limits.parse(role["registration"]["limits"])
        )
        if (
            identity["binding_digest"] != context.document["runtime_binding_digest"]
            or any(
                identity[key] != qualification[key]
                for key in ("instance_id", "worker_boot")
            )
            or payload["web"]["source_binding"]["browser_image"] != image
            or payload["web"]["worker_binding"]["profile_digest"] != registered.digest
        ):
            raise RunConflict(
                "Browser capture belongs to another worker boot, context or registered browser profile."
            )
        validation = evidence(
            run, checks.document["payload"]["validation_id"], "native_validation"
        )
        if any(
            check["receipt"]["operation_id"]
            == payload["web"]["receipt"]["operation_id"]
            for check in validation["checks"]
        ):
            raise RunConflict(
                "Browser proof requires an independent browser-ui operation."
            )


def bind_references(run, document, context, workspace):
    identities = document["payload"]["artifact_ids"]
    if len(set(identities)) != len(identities):
        raise RunConflict("Decision artifact references must be unique.")
    entries = list(run.factory_artifacts.filter(pk__in=identities))
    if len(entries) != len(identities):
        raise RunConflict("Decision must reference saved artifacts of this run.")
    keys = (
        "context_id",
        "specification_id",
        "source_digest",
        "tree_sha",
        "base_sha",
        "head_sha",
        "configuration_digest",
        "round",
    )
    if any(
        any(entry.document[key] != document[key] for key in keys) for entry in entries
    ):
        raise RunConflict(
            "Decision references must match its current specification, candidate and round."
        )
    routing = run.factory_artifacts.filter(
        role="routing", context=context, round=document["round"]
    ).last()
    if routing is None and review_coverage_required(run):
        raise RunConflict(
            "Decision requires its current routing and completed reviews."
        )
    if routing is not None and (
        "visual_requirements" in routing.document["payload"]
        or review_coverage_required(run)
    ):
        expected = {key: document[key] for key in keys}
        visual = required_visual_artifact(
            run, context, routing, expected, document["round"]
        )
        roles = {
            "checks",
            "routing",
            *routing.document["payload"]["required_reviewers"],
        }
        if visual is not None:
            roles.add("visual")
        if len(entries) != len(roles) or {entry.role for entry in entries} != roles:
            raise RunConflict(
                "Decision must reference the complete routed review and visual evidence."
            )
        if review_coverage_required(run):
            for entry in entries:
                if entry.role in contract.REVIEWERS:
                    verified_reviewer(run, context, entry.document, workspace)
                    if entry.document["payload"]["verdict"] != "pass":
                        raise RunConflict(
                            "Decision requires every current required review to pass."
                        )


@transaction.atomic
def save_artifact(*, runner, run_id, claim_token, operation_id, document, reason=""):
    run = locked_run(runner, run_id, claim_token)
    document = checked_document(document)
    require_safe_document(run, document)
    secrets = [str(claim_token), str(run.item.claim_token), run.item.claim_token.hex]
    if redact_payload(document, secrets) != document:
        raise ValidationError(
            {"document": "Factory artifacts cannot contain claim secrets."}
        )
    if not isinstance(reason, str) or len(reason) > 2000:
        raise ValidationError({"reason": "Record a bounded reason."})
    if (
        redact_run_payload(run, reason) != reason
        or redact_payload(reason, secrets) != reason
    ):
        raise ValidationError({"reason": "Factory reasons cannot contain secrets."})
    if document["run_id"] != str(run.pk) or document["operation_id"] != str(
        operation_id
    ):
        raise RunConflict("Factory envelope belongs to another run or operation.")
    previous = previous_operation(FactoryArtifact, run, operation_id, document, reason)
    if previous is not None:
        return previous
    if run.configuration_snapshot.get("execution_kind") != "native":
        raise RunConflict("Factory artifacts require an owned native run.")
    from .native_services import authorize, lock_scope

    run, configuration = lock_scope(run, claim_token)
    authorize(run, configuration)
    if document["configuration_digest"] != native.digest(run.configuration_snapshot):
        raise RunConflict("Factory artifact differs from the frozen run configuration.")
    context = ContextSnapshot.objects.filter(run=run, pk=document["context_id"]).first()
    if (
        context is None
        or str(context.pk) != run.context_reference
        or context.digest != document["context_digest"]
    ):
        raise RunConflict("Factory artifact requires the current owned context.")
    if intake_only(run) and (document["role"] != "intake" or document["round"] != 1):
        raise RunConflict("This run registers only its initial issue intake result.")
    specification = None
    if document["specification_id"] is not None:
        specification = PlanVersion.objects.filter(
            run=run, context=context, pk=document["specification_id"]
        ).first()
        if (
            specification is None
            or specification.digest != document["specification_digest"]
            or str(specification.pk) != run.plan_reference
        ):
            raise RunConflict(
                "Factory artifact requires the current owned specification."
            )
    if run.factory_artifacts.filter(
        context=context, round=document["round"], role=document["role"]
    ).exists():
        raise RunConflict("This factory role/round already has an immutable result.")
    workspace = bind_source(run, document, context)
    if document["role"] in contract.AGENT_ROLES:
        stages = ()
        if document["role"] in contract.REVIEWERS and (
            review_coverage_required(run)
            or "review_coverage" in document["payload"]
            or "review_plan" in workspace.payload
        ):
            stages = verified_reviewer(run, context, document, workspace)
        bind_execution(
            run, document, context, workspace.payload if workspace else None, stages
        )
    elif document["role"] == "checks":
        bind_checks(run, document)
    elif document["role"] == "routing":
        bind_routing(run, document, context, workspace.payload)
    elif document["role"] == "visual":
        bind_visual(run, document, context)
    if document["role"] == "decision":
        bind_references(run, document, context, workspace)
    if document["role"] == "intake":
        try:
            contract.validate_reference_receipts(
                run.configuration_snapshot.get("documentation_urls", []),
                document["payload"],
            )
        except contract.FactoryContractError as exc:
            raise ValidationError({"document": str(exc)}) from None
        bind_automatic_intake(run, context, document["payload"])
    if (
        document["role"] == "intake"
        and run.configuration_snapshot.get("issue_intake_required") is True
    ):
        try:
            validate_issue_intake(
                {
                    "id": str(context.pk),
                    "digest": context.digest,
                    "document": context.document,
                },
                document["payload"],
                intake_only=intake_only(run),
            )
        except NativeSessionError as exc:
            raise ValidationError({"document": str(exc)}) from None
    latest = run.factory_artifacts.last()
    return FactoryArtifact.objects.create(
        run=run,
        context=context,
        specification=specification,
        sequence=latest.sequence + 1 if latest else 1,
        operation_id=operation_id,
        document=document,
        digest=native.digest(document),
        reason=reason,
        role=document["role"],
        round=document["round"],
    )
