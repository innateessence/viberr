"""Authorize one optional GitHub issue from a completed private analysis."""

from uuid import uuid5

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables

from credentials.models import APISettings, Credential
from credentials.redaction import selected_credential_values
from projects.models import Project
from projects.validators import normalize_repository_url
from vibearr_runner.gates import schedule
from vibearr_runner.native_contract import digest
from work_queue.models import QueueItem
from work_queue.services import analysis_wait_reason

from .analysis_authority import authorize_analysis_configuration
from .api import run_response
from .auth import runner_api_view, token_digest
from .configuration import configuration_document, issue_filing_snapshot
from .findings import analysis_dismissal_fingerprints, analysis_fingerprint
from .issue_filing_evidence import public_finding, public_issue
from .models import FindingDismissal, Run, RunEvidence, RunnerSettings
from .publication_requests import (
    REPOSITORY_WINDOW,
    positive_id,
    protected,
    publication_request,
    publication_window,
    valid_digest,
)
from .services import (
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
    RunConflict,
    append_evidence,
    lock_controller,
    owned_run,
    redact_payload,
)

REMOTE_SKIP = {"duplicate", "unavailable", "stale", "permission", "paused"}
AFTER_DISPATCH = {"posted", "unknown", "rejected"}
RECEIPT_IDENTITY = ("repository_id", "owner_id", "branch", "sha")
SCHEDULE_FIELDS = ("schedule_id", "schedule_mode", "timezone", "windows")


@runner_api_view("POST")
@sensitive_variables()
def filing(request, run_id):
    claim, data, request_secrets = publication_request(
        request,
        label="issue filing",
        number_field="issue_number",
        outcomes=REMOTE_SKIP | AFTER_DISPATCH,
    )
    return run_response(
        lambda: JsonResponse(
            _filing(request.runner_identity, run_id, claim, data, request_secrets)
        )
    )


def _done(run=None, outcome=None, issue_number=None):
    if run is not None:
        payload = {"outcome": outcome}
        if issue_number is not None:
            payload["issue_number"] = issue_number
        append_evidence(
            run, uuid5(run.pk, ISSUE_FILING_RESULT), ISSUE_FILING_RESULT, payload
        )
    return {"status": "done"}


def _posting_paused(controls, project):
    return (
        not project.file_issues
        or not project.analysis_monitoring_enabled
        or not controls["enabled"]
        or controls["paused"]
        or schedule(controls, timezone.now())[0] is None
    )


def _current_configuration(run, document, claim):
    item = run.item
    controls = document["global"]
    if _posting_paused(controls, item.project):
        return "paused", None
    if (
        item.status != QueueItem.Status.SUCCEEDED
        or item.claim_token != claim
        or run.cancellation_requested_at
        or analysis_wait_reason(item)
        or Run.objects.filter(item=item)
        .order_by("-created_at", "-pk")
        .values_list("pk", flat=True)
        .first()
        != run.pk
        or any(
            controls[key] != run.configuration_snapshot["global"].get(key)
            for key in SCHEDULE_FIELDS
        )
    ):
        return "stale", None
    try:
        configuration = authorize_analysis_configuration(run, document)
    except RunConflict:
        return "stale", None
    pinned = run.configuration_snapshot["filing"]
    current = issue_filing_snapshot(document, configuration, item.project)
    if not isinstance(pinned, dict) or set(pinned) != set(current):
        return "unavailable", None
    if any(
        pinned[key] != current[key]
        for key in ("project_updated_at", "uses_default_branch")
    ):
        return "stale", None
    if (
        type(pinned["uses_default_branch"]) is not bool
        or pinned != current
        or not positive_id(pinned["credential_id"])
        or not positive_id(pinned["secret_version"])
    ):
        return "unavailable", None
    return "", current


@sensitive_variables()
def _publication_token(document, configuration):
    reference = configuration["credential_id"]
    imported = (
        APISettings.objects.filter(pk=1)
        .values_list("github_credential_id", flat=True)
        .first()
    )
    read_references = {
        document["global"]["issue_credential_id"],
        imported,
        *Project.objects.values_list("credential_id", flat=True),
        *RunnerSettings.objects.values_list("issue_credential_id", flat=True),
        *(
            project["effective"]["issue_credential_id"]
            for project in document["projects"]
        ),
    }
    read_references.discard(None)
    if reference in read_references:
        return None
    credential = (
        Credential.objects.select_for_update()
        .filter(
            pk=reference,
            provider=Credential.Provider.GITHUB,
            kind=Credential.Kind.TOKEN,
            revoked_at__isnull=True,
            secret_version=configuration["secret_version"],
        )
        .first()
    )
    if credential is None:
        return None
    try:
        token = credential.get_secret()["secret"]
        if any(
            constant_time_compare(token, value)
            for value in selected_credential_values(read_references)
        ):
            return None
        return token
    except (ImproperlyConfigured, ValidationError, KeyError):
        return None


@sensitive_variables()
def _previous_issue(analysis, fingerprint, prior):
    cutoff = timezone.now() - REPOSITORY_WINDOW
    repository = analysis["repository_id"]
    receipts = RunEvidence.objects.filter(
        kind=ISSUE_FILING_DISPATCH,
        payload__repository_id=repository,
        run__configuration_snapshot__analysis__repository_id=repository,
        run__native_outcome="analyzed",
    ).filter(Q(payload__fingerprint=fingerprint) | Q(created_at__gte=cutoff))
    if prior is not None:
        receipts = receipts.exclude(pk=prior.pk)
    recent = False
    for receipt in receipts.only(
        "operation_id", "run_id", "payload", "created_at"
    ).iterator():
        if receipt.operation_id != uuid5(receipt.run_id, ISSUE_FILING_DISPATCH):
            continue
        if receipt.payload.get("fingerprint") == fingerprint:
            return "duplicate"
        recent |= receipt.created_at >= cutoff
    return "limit" if recent else ""


def _valid_receipt(payload, analysis):
    return (
        isinstance(payload, dict)
        and all(payload.get(field) == analysis.get(field) for field in RECEIPT_IDENTITY)
        and valid_digest(payload.get("digest"))
        and valid_digest(payload.get("fingerprint"))
        and positive_id(payload.get("actor_id"))
    )


@transaction.atomic
@sensitive_variables()
def _filing(runner, run_id, claim, data, request_secrets):
    # Serialize authorization, dismissal checks and reservation across all projects.
    lock_controller(runner)
    run = owned_run(runner, run_id)
    if not (
        constant_time_compare(run.claim_digest, token_digest(str(claim)))
        and constant_time_compare(run.finish_digest, data["finish_digest"])
    ):
        raise RunConflict("Issue filing requires the completed claim and result proof.")
    snapshot = run.configuration_snapshot
    if (
        run.state != Run.State.COMPLETED
        or run.result_status != QueueItem.Status.SUCCEEDED
        or run.native_outcome != "analyzed"
        or run.item_id is None
        or run.item.source != QueueItem.Source.ANALYSIS
        or snapshot.get("execution_kind") != "native"
        or not isinstance(snapshot.get("analysis"), dict)
        or not snapshot.get("filing")
        or not publication_window(run)
        or protected(run, ISSUE_FILING_RESULT)
    ):
        return _done()
    analysis = snapshot["analysis"]
    prior = protected(run, ISSUE_FILING_DISPATCH)
    if prior and not _valid_receipt(prior.payload, analysis):
        return _done(run, "unknown")
    action = data["action"]
    if action == "result":
        outcome = data["outcome"]
        if outcome not in (AFTER_DISPATCH if prior else REMOTE_SKIP):
            raise RunConflict("The outcome does not match the issue dispatch state.")
        return _done(run, outcome, data.get("issue_number"))
    if action == "dispatch" and prior:
        return _done()
    if action == "confirm" and (
        prior is None
        or prior.payload["actor_id"] != data["actor_id"]
        or prior.payload["digest"] != data["digest"]
    ):
        return _done()

    document = configuration_document(runner)
    project = Project.all_objects.select_for_update().get(pk=run.item.project_id)
    run.item = QueueItem.all_objects.select_for_update().get(pk=run.item_id)
    if run.item.project_id != project.pk:
        return _done(run, "unknown" if prior else "stale")
    run.item.project = project
    reason, configuration = _current_configuration(run, document, claim)
    if reason:
        return _done(run, "unknown" if prior else reason)
    reason, finding, values = public_finding(run, request_secrets)
    if reason:
        return _done(run, "unknown" if prior else reason)
    fingerprint = analysis_fingerprint(finding)
    if FindingDismissal.objects.filter(
        item__source=QueueItem.Source.ANALYSIS,
        item__github_repository_id=analysis["repository_id"],
        fingerprint__in=analysis_dismissal_fingerprints(finding),
    ).exists():
        return _done(run, "unknown" if prior else "dismissed")
    reason = _previous_issue(analysis, fingerprint, prior)
    if reason:
        return _done(run, "unknown" if prior else reason)

    repository = (
        normalize_repository_url(snapshot["repository_url"])
        .removeprefix("https://github.com/")
        .removesuffix(".git")
    )
    issue = public_issue(analysis, finding, fingerprint)
    if redact_payload([issue, repository, analysis], values) != [
        issue,
        repository,
        analysis,
    ]:
        return _done(run, "unknown" if prior else "sensitive")
    issue_digest = digest(issue)
    if prior and (
        prior.payload["fingerprint"] != fingerprint
        or prior.payload["digest"] != issue_digest
    ):
        return _done(run, "unknown")
    token = _publication_token(document, configuration)
    if not token:
        return _done(run, "unknown" if prior else "unavailable")
    if not publication_window(run):
        return _done()
    if _posting_paused(document["global"], project):
        return _done(run, "unknown" if prior else "paused")

    if action == "prepare":
        prepared = {
            "repository": repository,
            "analysis": analysis,
            "token": token,
            "digest": issue_digest,
            "fingerprint": fingerprint,
        }
        if prior:
            return {
                "status": "reconcile",
                **prepared,
                "actor_id": prior.payload["actor_id"],
            }
        return {
            "status": "ready",
            **prepared,
            "match": {
                "path": finding["path"],
                "function": finding["probe"]["function"],
                "error": finding["probe"]["error"],
            },
        }
    if not constant_time_compare(issue_digest, data["digest"]):
        return _done(run, "unknown" if prior else "stale")
    if action == "confirm":
        return {"status": "confirmed"}
    receipt = {field: analysis[field] for field in RECEIPT_IDENTITY}
    receipt.update(
        digest=issue_digest, actor_id=data["actor_id"], fingerprint=fingerprint
    )
    append_evidence(
        run, uuid5(run.pk, ISSUE_FILING_DISPATCH), ISSUE_FILING_DISPATCH, receipt
    )
    return {"status": "send", **issue}
