from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from projects.models import ValidationChecks
from viberr_executor.build_outputs import (
    MAX_BUILD_OUTPUT_BYTES,
    BuildOutputError,
    build_output_evidence,
    parse_build_outputs,
)
from viberr_executor.slot_build_outputs import STAGING_SECONDS
from viberr_runner import native_contract as contract
from viberr_runner.automatic import automatic_project

from .archived_validation import validate_saved_validation
from .configuration import authorize_project_access, configuration_for_run
from .models import Run, RunBuildOutput
from .native_services import lock_scope, saved, validate_validation_binding
from .services import (
    RunConflict,
    is_private_run,
    lock_controller,
    owned_run,
    verify_active,
)

UNAVAILABLE = "This build output is unavailable."
DOCUMENT_DAYS = "plan_retention_days"


@dataclass(frozen=True)
class BuildOutputBinding:
    validation_id: int
    operation_id: UUID
    tested_commit: str
    size: int
    sha256: str


@sensitive_variables()
def app_build_output_secrets():
    return (
        settings.VIBERR_API_TOKEN,
        settings.VIBERR_CREDENTIAL_KEY,
        settings.SECRET_KEY,
        *settings.SECRET_KEY_FALLBACKS,
        *(database.get("PASSWORD", "") for database in settings.DATABASES.values()),
    )


@sensitive_variables()
def build_output_paths_are_safe(paths, *, secrets=(), redaction=None):
    from .plan_presentation import WorkspaceRedaction

    try:
        parsed = parse_build_outputs(list(paths) if isinstance(paths, tuple) else paths)
    except BuildOutputError:
        return False
    if not parsed:
        return True
    paths = list(parsed)
    components = {
        component.casefold() for path in paths for component in path.split("/")
    }
    components |= {part.rsplit(".", 1)[0] for part in components}
    protected = [
        value
        for value in app_build_output_secrets()
        if value and (len(value) >= 12 or value.casefold() in components)
    ]
    safe, _ = (redaction or WorkspaceRedaction()).present(
        paths, secrets=(*protected, *secrets)
    )
    return safe == paths


@sensitive_variables()
def snapshot_build_outputs(project, *, secrets=()):
    if (
        not settings.VIBERR_API_TOKEN
        or project.validation_profile != ValidationChecks.AUTOMATIC
        or not project.build_outputs
    ):
        return []
    paths = project.build_outputs
    return list(paths) if build_output_paths_are_safe(paths, secrets=secrets) else []


def frozen_paths(run):
    if (
        not settings.VIBERR_API_TOKEN
        or run.configuration_snapshot.get("execution_kind") != "native"
        or not automatic_project(run.configuration_snapshot)
        or is_private_run(run)
        or run.state not in {Run.State.ACTIVE, Run.State.COMPLETED}
        or run.cancellation_requested_at
        or run.item_id is None
        or run.item.deleted_at
        or run.item.project.deleted_at
        or run.configuration_snapshot.get("project_id") != run.item.project_id
    ):
        return ()
    try:
        return parse_build_outputs(run.configuration_snapshot.get("build_outputs", []))
    except BuildOutputError:
        return ()


def current_paths(run, document):
    frozen = frozen_paths(run)
    if not frozen:
        return ()
    project = run.item.project
    current = snapshot_build_outputs(project)
    if not current:
        return ()
    authorize_project_access(run, document, "native")
    return tuple(path for path in frozen if path in current)


def verify_current_output_workspace(run, proof):
    latest = run.evidence.filter(kind="native_workspace").last()
    intent = saved(run, proof["intent_id"], "native_intent").payload
    source = proof.get("project_setup") or proof.get("automatic")
    if (
        latest is None
        or intent["kind"] != "validation"
        or intent["data"]["workspace_id"] != str(latest.operation_id)
        or latest.payload["source_digest"] != proof["source_digest"]
        or latest.payload["workspace"]["tree_sha"] != proof["tree_sha"]
        or latest.payload["workspace"]["commit_sha"] != source["commit_sha"]
    ):
        raise RunConflict(UNAVAILABLE)


def verify_output_binding(run, validation, operation_id, path):
    try:
        contract.validate_native_artifact("native_validation", validation.payload)
    except contract.NativeContractError:
        raise RunConflict(UNAVAILABLE) from None
    return _output_binding(run, validation, operation_id, path)


def _output_binding(run, validation, operation_id, path):
    proof = validation.payload
    try:
        if (
            validation.run_id != run.pk
            or validation.kind != "native_validation"
            or proof.get("run_id") != str(run.pk)
            or proof.get("state") != "passed"
            or proof.get("purpose") != "independent"
            or proof.get("profile", {}).get("profile_id") != ValidationChecks.AUTOMATIC
        ):
            raise RunConflict(UNAVAILABLE)
        verification = proof["checks"][-1]["receipt"]
        if "project_setup" in proof:
            output = next(
                (
                    entry
                    for entry in proof["project_verification"]["build_outputs"]
                    if entry["path"] == path
                ),
                None,
            )
            commit = proof["project_setup"]["commit_sha"]
        else:
            output = build_output_evidence(proof["automatic_checks"], path)
            commit = proof["automatic"]["commit_sha"]
        if verification["operation_id"] != str(operation_id) or output is None:
            raise RunConflict(UNAVAILABLE)
        verify_current_output_workspace(run, proof)
        return BuildOutputBinding(
            validation.pk,
            operation_id,
            commit,
            output["bytes"],
            output["sha256"],
        )
    except (contract.NativeContractError, AttributeError, KeyError, TypeError):
        raise RunConflict(UNAVAILABLE) from None


def output_expiry(run, validation, document):
    days = (
        run.configuration_snapshot.get("global", {}).get(DOCUMENT_DAYS),
        document["global"].get(DOCUMENT_DAYS),
    )
    if any(type(value) is not int or value < 1 for value in days):
        raise RunConflict(UNAVAILABLE)
    try:
        return validation.created_at + timedelta(days=min(days))
    except OverflowError:
        raise RunConflict(UNAVAILABLE) from None


def upload_expiry(run, validation, document):
    expires_at = output_expiry(run, validation, document)
    staging_deadline = validation.created_at + timedelta(seconds=STAGING_SECONDS)
    if min(expires_at, staging_deadline) <= timezone.now():
        raise RunConflict(UNAVAILABLE)
    return expires_at


@sensitive_variables()
def prepare_upload(
    runner, run_id, claim_token, validation_id, operation_id, path, size
):
    run = owned_run(runner, run_id)
    verify_active(run, claim_token)
    if path not in frozen_paths(run):
        raise RunConflict(UNAVAILABLE)
    document = configuration_for_run(run)
    if path not in current_paths(run, document):
        raise RunConflict(UNAVAILABLE)
    validation = run.evidence.filter(kind="native_validation").last()
    if validation is None or validation.operation_id != validation_id:
        raise RunConflict(UNAVAILABLE)
    binding = verify_output_binding(run, validation, operation_id, path)
    if binding.size != size:
        raise RunConflict(UNAVAILABLE)
    upload_expiry(run, validation, document)
    return binding


@sensitive_variables()
@transaction.atomic
def store_build_output(runner, run_id, claim_token, binding, path, content):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    run, document = lock_scope(run, claim_token)
    if path not in current_paths(run, document):
        raise RunConflict(UNAVAILABLE)
    validation = run.evidence.filter(kind="native_validation").last()
    if (
        validation is None
        or verify_output_binding(run, validation, binding.operation_id, path) != binding
    ):
        raise RunConflict(UNAVAILABLE)
    try:
        validate_validation_binding(run, validation.payload)
    except (
        ValidationError,
        RunConflict,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
    ):
        raise RunConflict(UNAVAILABLE) from None
    expires_at = upload_expiry(run, validation, document)

    rows = run.build_outputs.all()
    rows.exclude(validation=validation).delete()
    existing = rows.filter(path=path).defer("content").first()
    if existing is not None:
        if output_matches(existing, binding) and existing.expires_at > timezone.now():
            return existing.pk
        raise RunConflict(UNAVAILABLE)
    if (
        rows.aggregate(total=Sum("size", default=0))["total"] + binding.size
        > MAX_BUILD_OUTPUT_BYTES
    ):
        raise RunConflict(UNAVAILABLE)
    return rows.create(
        run=run,
        validation=validation,
        operation_id=binding.operation_id,
        path=path,
        tested_commit=binding.tested_commit,
        size=binding.size,
        sha256=binding.sha256,
        expires_at=expires_at,
        content=content,
    ).pk


def output_matches(output, binding):
    return (
        output.validation_id == binding.validation_id
        and output.operation_id == binding.operation_id
        and output.tested_commit == binding.tested_commit
        and output.size == binding.size
        and output.sha256 == binding.sha256
    )


def available_build_outputs(run, *, output_id=None):
    now = timezone.now()
    if not frozen_paths(run) or not run.runner.enabled:
        return []
    if getattr(getattr(run, "retention", None), "documents_removed_at", None):
        return []
    latest = (
        run.evidence.filter(kind="native_validation").order_by("-pk").values("pk")[:1]
    )
    rows = (
        run.build_outputs.filter(expires_at__gt=now, validation_id=latest)
        .defer("content")
        .select_related("validation")
        .order_by("path")
    )
    if output_id is not None:
        rows = rows.filter(pk=output_id)
    if not rows.exists():
        return []
    try:
        document = configuration_for_run(run, validate_schedule=False)
        paths = current_paths(run, document)
    except (RunConflict, ValidationError):
        return []

    available: list[tuple[RunBuildOutput, datetime]] = []
    for output in rows:
        if output.path not in paths:
            continue
        try:
            validate_saved_validation(run, output.validation.payload)
            binding = _output_binding(
                run, output.validation, output.operation_id, output.path
            )
            expiry = min(
                output.expires_at, output_expiry(run, output.validation, document)
            )
        except (RunConflict, contract.NativeContractError):
            continue
        if expiry > now and output_matches(output, binding):
            available.append((output, expiry))
    return available


def build_output_metadata(run):
    available = [
        (output, expiry, output.path.rsplit("/", 1)[-1])
        for output, expiry in available_build_outputs(run)
    ]
    names = Counter(filename.casefold() for _, _, filename in available)
    return [
        {
            "id": output.pk,
            "filename": filename,
            "display_name": output.path if names[filename.casefold()] > 1 else filename,
            "size": output.size,
            "sha256": output.sha256,
            "tested_commit": output.tested_commit,
            "verification_status": "passed",
            "expires_at": expiry,
        }
        for output, expiry, filename in available
    ]


@sensitive_variables()
def download_build_output(run_id, output_id):
    run = (
        Run.objects.select_related("item__project", "runner", "retention")
        .filter(pk=run_id)
        .first()
    )
    available = [] if run is None else available_build_outputs(run, output_id=output_id)
    if not available:
        return None
    output, expiry = available[0]
    content = (
        RunBuildOutput.objects.filter(pk=output.pk, expires_at__gt=timezone.now())
        .values_list("content", flat=True)
        .first()
    )
    if (
        content is None
        or len(content) != output.size
        or sha256(content).hexdigest() != output.sha256
    ):
        return None
    if expiry <= timezone.now():
        return None
    return output, content
