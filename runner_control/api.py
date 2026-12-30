import json

from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.views.decorators.debug import sensitive_variables

from viberr_app.api import read_body, string_field
from viberr_runner import native_contract
from viberr_runner.private_fix import KIND as PRIVATE_FIX
from viberr_runner.reference_docs import withheld_catalog_snapshot
from work_queue.api import item_data
from work_queue.github import GitHubAPIError

from .analysis_authority import AnalysisPaused
from .auth import runner_api_view
from .configuration import without_documentation_catalog
from .models import Run
from .plan_presentation import WorkspaceRedaction
from .retention import PRESERVED_EVIDENCE
from .services import (
    MAX_EVIDENCE_BYTES,
    TRIAGE_EVIDENCE,
    RunConflict,
    RunNotFound,
    claim_run,
    finish_run,
    is_triage_run,
    owned_run,
    record_evidence,
    recover_claim,
    redact_payload,
    uuid_field,
)
from .triage_authority import TriagePaused, TriageSourceSuperseded

PROTOCOL_EVIDENCE_KINDS = PRESERVED_EVIDENCE | TRIAGE_EVIDENCE


def evidence_data(evidence, *, redaction=None):
    payload = evidence.payload
    if evidence.kind == PRIVATE_FIX:
        from viberr_runner.private_fix import BINDING_FIELDS

        payload = {
            key: payload[key]
            for key in BINDING_FIELDS | {"diff_status"}
            if key in payload
        }
    if evidence.kind == "triage_input":
        payload = {key: payload[key] for key in ("source_digest", "role_profile")}
    kind, safe = (redaction or WorkspaceRedaction()).redact_documentation_echoes(
        evidence.run, [evidence.kind, payload]
    )
    data = (
        {"data": None, "withheld_digest": native_contract.digest(evidence.payload)}
        if safe != payload
        else {"data": payload}
    )
    return {
        "id": evidence.pk,
        "operation_id": str(evidence.operation_id),
        "kind": evidence.kind if evidence.kind in PROTOCOL_EVIDENCE_KINDS else kind,
        **data,
        "created_at": evidence.created_at.isoformat(),
    }


def run_data(run, *, include_documentation, redaction):
    evidence = list(run.evidence.order_by("-pk")[:10])
    evidence_count = run.evidence.count()
    snapshot = run.configuration_snapshot
    catalog_state = {}
    if redaction.documentation_echo_pattern(run):
        if include_documentation:
            catalog_state["documentation_catalog_withheld"] = native_contract.digest(
                snapshot
            )
        snapshot = withheld_catalog_snapshot(snapshot)
    if not include_documentation:
        snapshot = without_documentation_catalog(snapshot)
    data = {
        "id": str(run.pk),
        "runner_id": run.runner_id,
        "item_id": run.item_id,
        "state": run.state,
        "stage": run.stage,
        "wait_reason": run.wait_reason,
        "configuration_revision": run.configuration_revision,
        "configuration_snapshot": snapshot,
        **catalog_state,
        "source_snapshot": run.source_snapshot,
        "native_status": run.native_status,
        "heartbeat_at": run.heartbeat_at.isoformat() if run.heartbeat_at else None,
        "native_outcome": run.native_outcome,
        "retry_requested_at": (
            run.retry_requested_at.isoformat() if run.retry_requested_at else None
        ),
        "context_reference": run.context_reference,
        "plan_reference": run.plan_reference,
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "result_status": run.result_status,
        "result_url": run.result_url,
        "error_summary": run.error_summary,
        "finish_digest": run.finish_digest,
        "cancellation_requested_at": (
            run.cancellation_requested_at.isoformat()
            if run.cancellation_requested_at
            else None
        ),
        "cancellation_confirmed_at": (
            run.cancellation_confirmed_at.isoformat()
            if run.cancellation_confirmed_at
            else None
        ),
        "cancellation_reason": run.cancellation_reason,
        "evidence": [
            evidence_data(entry, redaction=redaction) for entry in reversed(evidence)
        ],
        "evidence_count": evidence_count,
        "evidence_has_more": evidence_count > len(evidence),
    }
    for field in (
        "wait_reason",
        "error_summary",
        "native_status",
        "cancellation_reason",
        "source_snapshot",
        "result_url",
    ):
        data[field] = redaction.redact_documentation_echoes(run, data[field])
    if data["result_url"] != run.result_url:
        data["result_url"] = ""
    return data


def response_data(run, *, include_claim=False, include_documentation=True):
    redaction = WorkspaceRedaction()
    item = None
    if run.item is not None:
        item = item_data(run.item, include_claim=include_claim)
        item["repository_url"] = run.item.repository_url
        item["base_branch"] = run.item.base_branch
        if is_triage_run(run):
            item.update(
                title=f"Issue #{run.item.issue_number}",
                instructions="",
                issue_labels=[],
                error_summary="",
            )
            if include_claim:
                item["source_snapshot"] = run.source_snapshot
        original_result_url = item["result_url"]
        for field in (
            "title",
            "instructions",
            "error_summary",
            "branch_name",
            "repository_url",
            "base_branch",
            "issue_labels",
            "issue_repository",
            "result_url",
            "source_snapshot",
            "waiting_reason",
        ):
            if field in item:
                item[field] = redaction.redact_documentation_echoes(run, item[field])
        for field in ("name", "repository_url", "base_branch"):
            item["project"][field] = redaction.redact_documentation_echoes(
                run, item["project"][field]
            )
        if item["result_url"] != original_result_url:
            item["result_url"] = ""
    return {
        "run": run_data(
            run, include_documentation=include_documentation, redaction=redaction
        ),
        "item": item,
    }


def run_response(
    operation, *, github_error="Fresh GitHub review source is unavailable."
):
    try:
        return operation()
    except RunNotFound:
        return JsonResponse({"error": "Run not found."}, status=404)
    except (AnalysisPaused, TriagePaused, TriageSourceSuperseded) as exc:
        return JsonResponse({"error": str(exc), "code": exc.code}, status=503)
    except RunConflict as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    except GitHubAPIError:
        return JsonResponse({"error": github_error}, status=503)


@runner_api_view("GET")
def identity(request):
    runner = request.runner_identity
    return JsonResponse(
        {
            "schema_version": 1,
            "runner": {"id": runner.pk, "name": runner.name},
            "capabilities": {
                "durable_runs": True,
                "idempotent_claims": True,
                "execution_enabled": False,
            },
        }
    )


@runner_api_view("POST")
def claim(request):
    data = read_body(
        request,
        [
            "run_id",
            "configuration_revision",
            "selection_revision",
            "item_id",
            "profile_id",
            "drain",
            "settle_empty",
            "project_ids",
            "manual_only",
            "review_project_ids",
            "analysis_project_ids",
        ],
    )
    for field in ("project_ids", "review_project_ids", "analysis_project_ids"):
        if field in data and data[field] is None:
            raise ValidationError(
                {field: "Send a bounded list of positive project IDs."}
            )
    run_id = uuid_field(data, "run_id")
    revision = string_field(data, "configuration_revision", max_length=64)
    selection = string_field(data, "selection_revision", max_length=64)

    def operation():
        run = claim_run(
            runner=request.runner_identity,
            run_id=run_id,
            configuration_revision=revision,
            selection_revision=selection,
            item_id=data.get("item_id"),
            profile_id=data.get("profile_id"),
            drain=data.get("drain", False),
            settle_empty=data.get("settle_empty", False),
            project_ids=data.get("project_ids"),
            manual_only=data.get("manual_only", False),
            review_project_ids=data.get("review_project_ids"),
            analysis_project_ids=data.get("analysis_project_ids"),
        )
        include_claim = run.state == Run.State.ACTIVE
        return JsonResponse(response_data(run, include_claim=include_claim))

    return run_response(operation)


@runner_api_view("GET")
def active(request):
    run = Run.objects.filter(
        runner=request.runner_identity, state=Run.State.ACTIVE
    ).first()
    if run is None:
        return JsonResponse({"run": None, "item": None})
    return JsonResponse(response_data(run, include_documentation=False))


@runner_api_view("GET")
def detail(request, run_id):
    def operation():
        return JsonResponse(response_data(owned_run(request.runner_identity, run_id)))

    return run_response(operation)


@runner_api_view("GET")
def evidence(request, run_id):
    try:
        after = int(request.GET.get("after", "0"))
        if not 0 <= after < 2**63:
            raise ValueError
    except ValueError:
        raise ValidationError(
            {"after": "Send a nonnegative evidence cursor."}
        ) from None
    kind = request.GET.get("kind", "")
    if len(kind) > 80:
        raise ValidationError({"kind": "Use at most 80 characters."})

    def operation():
        run = owned_run(request.runner_identity, run_id)
        entries = run.evidence.filter(pk__gt=after)
        if kind:
            entries = entries.filter(kind=kind)
        page = list(entries.order_by("pk")[:11])
        has_more = len(page) > 10
        page = page[:10]
        redaction = WorkspaceRedaction()
        return JsonResponse(
            {
                "evidence": [
                    evidence_data(entry, redaction=redaction) for entry in page
                ],
                "has_more": has_more,
                "next_after": page[-1].pk if has_more else None,
            }
        )

    return run_response(operation)


@runner_api_view("POST")
def recover(request, run_id):
    read_body(request, [])

    def operation():
        run = recover_claim(runner=request.runner_identity, run_id=run_id)
        return JsonResponse(response_data(run, include_claim=True))

    return run_response(operation)


@sensitive_variables()
def validate_large_termination_body(body, data):
    from .native_services import checked

    if data.get("kind") != "native_termination":
        raise ValidationError({"body": f"Use at most {MAX_EVIDENCE_BYTES} bytes."})
    payload = data.get("data")
    checked(native_contract.validate_native_artifact)("native_termination", payload)
    core = {**data, "data": {**payload, "local_processes": []}}
    # Matching the serialized request lets us charge exact wire bytes to each
    # part without letting whitespace or duplicate keys use the list allowance.
    for separators in ((", ", ": "), (",", ":")):
        if body != json.dumps(data, separators=separators).encode():
            continue
        core_size = len(json.dumps(core, separators=separators).encode())
        list_size = len(body) - core_size + 2
        if (
            core_size <= MAX_EVIDENCE_BYTES
            and list_size <= native_contract.MAX_TERMINATION_LOCAL_LIST_BYTES
        ):
            return
        raise ValidationError({"body": "Termination evidence exceeds its byte limit."})
    raise ValidationError(
        {"body": "Use standard or compact JSON for large termination evidence."}
    )


@sensitive_variables()
def bounded_data(request, fields, *, termination_artifact=False):
    limit = MAX_EVIDENCE_BYTES
    if termination_artifact:
        limit += native_contract.MAX_TERMINATION_LOCAL_LIST_BYTES
        try:
            declared_size = int(request.META.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            raise ValidationError({"body": "Send a valid Content-Length."}) from None
        if declared_size > limit:
            raise ValidationError({"body": f"Use at most {limit} bytes."})
    body = request.body
    if len(body) > limit:
        raise ValidationError({"body": f"Use at most {limit} bytes."})
    try:
        data = read_body(request, fields)
    except RecursionError:
        raise ValidationError({"body": "Reduce JSON nesting."}) from None
    extended = len(body) > MAX_EVIDENCE_BYTES
    if extended:
        validate_large_termination_body(body, data)
    payload = data.get("data", {})
    if not isinstance(payload, dict):
        raise ValidationError({"data": "Send a JSON object."})
    try:
        json.dumps(payload, allow_nan=False)
    except (ValueError, RecursionError):
        raise ValidationError({"data": "Send finite JSON values."}) from None
    claim = uuid_field(data, "claim_token")
    token = str(claim)
    bearer = request.headers.get("Authorization", "").split()[-1]
    secrets = [
        token,
        claim.hex,
        bearer,
        request.headers.get("X-Viberr-Controller-Secret", ""),
    ]
    if data.get("kind") == PRIVATE_FIX:
        from .native_services import checked
        from .private_fix_evidence import sanitize_preview

        data["data"] = checked(sanitize_preview)(payload, control_secrets=secrets)
    for field in ("review_report", "analysis_report"):
        if field not in data:
            continue
        report = data[field]
        label = "review" if field == "review_report" else "analysis"
        if not isinstance(report, dict) or redact_payload(report, secrets) != report:
            raise ValidationError(
                {field: f"Send a {label} report object free of runner credentials."}
            )
    if "triage_report" in data:
        report = data["triage_report"]
        try:
            safe = (
                isinstance(report, dict) and redact_payload(report, secrets) == report
            )
        except ValidationError:
            safe = False
        if not safe:
            data["triage_report"] = {}
    safe = redact_payload(data, secrets)
    intent = payload.get("data")
    if (
        any(
            key in payload
            for key in ("project_setup", "project_verification", "project_setup_digest")
        )
        or isinstance(intent, dict)
        and "project_setup" in intent
    ) and safe.get("data") != payload:
        raise ValidationError(
            {"data": "Automatic evidence must be free of runner credentials."}
        )
    data = safe
    if extended and data.get("kind") != "native_termination":
        raise ValidationError(
            {"body": "Large evidence requires a native termination artifact."}
        )
    data["claim_token"] = token
    return data


@runner_api_view("POST")
@sensitive_variables()
def progress(request, run_id):
    fields = [
        "operation_id",
        "claim_token",
        "stage",
        "wait_reason",
        "context_reference",
        "plan_reference",
        "data",
    ]
    data = bounded_data(request, fields)
    stage = string_field(data, "stage", max_length=20)
    if stage not in Run.Stage.values or stage == Run.Stage.FINISHED:
        raise ValidationError({"stage": "Choose an active runner stage."})
    updates = {"stage": stage}
    for field, limit in [
        ("wait_reason", 2000),
        ("context_reference", 200),
        ("plan_reference", 200),
    ]:
        if field in data:
            updates[field] = string_field(data, field, max_length=limit)
    payload = {"progress": updates, "data": data.get("data", {})}
    return write_evidence(request, run_id, data, "progress", payload, updates)


@runner_api_view("POST")
@sensitive_variables()
def artifact(request, run_id):
    data = bounded_data(
        request,
        ["operation_id", "claim_token", "kind", "data"],
        termination_artifact=True,
    )
    kind = string_field(data, "kind", max_length=80)
    if not kind or kind == "progress":
        raise ValidationError(
            {"kind": "Choose a nonempty artifact kind other than progress."}
        )
    return write_evidence(request, run_id, data, kind, data.get("data", {}))


@sensitive_variables()
def write_evidence(request, run_id, data, kind, payload, updates=None):
    operation_id = uuid_field(data, "operation_id")
    token = uuid_field(data, "claim_token")

    @sensitive_variables()
    def operation():
        entry = record_evidence(
            runner=request.runner_identity,
            run_id=run_id,
            claim_token=token,
            operation_id=operation_id,
            kind=kind,
            payload=payload,
            progress=updates,
        )
        return JsonResponse({"evidence": evidence_data(entry)})

    return run_response(operation)


@runner_api_view("POST")
@sensitive_variables()
def finish(request, run_id):
    data = bounded_data(
        request,
        [
            "claim_token",
            "status",
            "result_url",
            "error_summary",
            "outcome",
            "review_report",
            "analysis_report",
            "triage_report",
        ],
    )
    token = uuid_field(data, "claim_token")
    result = {
        "status": string_field(data, "status", max_length=9),
        "result_url": string_field(data, "result_url", max_length=500),
        "error_summary": string_field(data, "error_summary", max_length=8000),
        "outcome": string_field(data, "outcome", max_length=20),
        "review_report": data.get("review_report"),
        "analysis_report": data.get("analysis_report"),
        "triage_report": data.get("triage_report"),
    }

    @sensitive_variables()
    def operation():
        run = finish_run(
            runner=request.runner_identity, run_id=run_id, claim_token=token, **result
        )
        return JsonResponse(response_data(run))

    if "analysis_report" in data:
        return run_response(
            operation, github_error="Fresh GitHub analysis source is unavailable."
        )
    if "triage_report" in data:
        return run_response(
            operation, github_error="Fresh GitHub issue context is unavailable."
        )
    return run_response(operation)
