"""Authorize one optional GitHub review from a completed private review."""

import hashlib
import re
from datetime import timedelta
from unicodedata import normalize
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
from vibearr_app.api import read_body
from vibearr_runner.gates import schedule
from vibearr_runner.native_contract import digest as native_digest
from vibearr_runner.review_contract import ReviewContractError
from work_queue.models import QueueItem
from work_queue.services import review_wait_reason

from .api import run_response
from .auth import runner_api_view, token_digest
from .configuration import configuration_document, review_feedback_snapshot
from .findings import (
    _completed_reviews,
    _finding_fingerprint,
    _finding_locations,
    _validated_review,
)
from .models import FindingDismissal, Run, RunEvidence, RunRetention
from .review_authority import authorize_review_configuration
from .services import (
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
    RunConflict,
    append_evidence,
    json_digest,
    lock_controller,
    owned_run,
    redact_payload,
    uuid_field,
)

DISPATCH_WINDOW = timedelta(minutes=15)
REPOSITORY_WINDOW = timedelta(hours=24)
REPOSITORY_LIMIT = 3
MAX_FINDINGS = 3
RECEIPT_IDENTITY = ("repository_id", "number", "head_sha")
HEX_DIGEST = re.compile(r"[a-f0-9]{64}")
BEFORE_DISPATCH = {"unavailable", "stale", "permission", "duplicate", "paused"}
AFTER_DISPATCH = {"posted", "unknown", "rejected"}
PUBLIC_PATH = re.compile(r"[A-Za-z0-9_./+ -]{1,200}")
PUBLIC_HINTS = {
    "empty_input": "Check that the code handles empty input before accessing its contents.",
    "missing_value": "Check that missing input is handled before using the value.",
    "zero_divisor": "Check that a zero divisor is handled before division.",
    "off_by_one": "Check the boundary cases, including the first and last valid positions.",
    "compatibility": "Check that existing callers can still use the previous input and output contract.",
    "lost_update": "Check that concurrent updates preserve changes from both writers.",
    "error_path": "Check that failure paths return an error and leave state consistent.",
    "resource_leak": "Check that the resource is released on success and failure paths.",
}
POSSIBLY_PRIVATE = re.compile(
    r"[`@<>\r\n\t]|://|\bwww\.|\[[^\]]*\]\s*\(|\[\s*(?:redacted|removed)\s*\]|"
    r"\b[\w.-]+\.(?:internal|local|localhost|corp)\b|\b(?:\d{1,3}\.){3}\d{1,3}\b|"
    r"(?:^|\s)(?:~|/home|/root|/tmp|/var|/etc|/run|[A-Za-z]:)[/\\]|"
    r"(?:^|[\s/])\.(?:env|ssh)(?:\b|$)|\b(?:id_rsa|id_ed25519)\b|"
    r"\b(?:passwords?|credentials?|secrets?|passphrases?|private key|access token|api key|"
    r"personal data|customer data|internal only|confidential|sensitive data|exploit\w*|"
    r"vulnerabilit\w*|(?:auth|authentication|authorization) bypass|"
    r"(?:sql|command) injection|remote code execution)\b|"
    r"\b(?:curl|wget|sudo|chmod|chown|rm|bash|sh|powershell|python3?|git|docker|npm|pip)\s+"
    r"(?:[-./]|(?:clone|push|fetch|checkout|reset|run|exec|install)\b)|"
    r"\b(?:run|execute|invoke|copy|paste)\s+(?:this command|the following)\b|"
    r"(?:^|\s)(?:[$#]>?|>)\s+\S|\$\(|&&|\|\|",
    re.IGNORECASE,
)


def valid_digest(value):
    return isinstance(value, str) and HEX_DIGEST.fullmatch(value) is not None


def positive_id(value):
    return type(value) is int and 0 < value < 2**63


@runner_api_view("POST")
@sensitive_variables()
def feedback(request, run_id):
    required = {"action", "claim_token", "finish_digest"}
    try:
        if len(request.body) > 2048:
            raise ValidationError("Request exceeds the review feedback size limit.")
        data = read_body(
            request, required | {"digest", "actor_id", "outcome", "review_id"}
        )
    except ValidationError:
        raise ValidationError(
            {"body": "Send a bounded review feedback request."}
        ) from None
    claim = uuid_field(data, "claim_token")
    if not valid_digest(data.get("finish_digest")):
        raise ValidationError({"finish_digest": "Send the completed result digest."})
    action = data.get("action")
    if action in ("dispatch", "confirm"):
        required |= {"digest", "actor_id"}
        if not valid_digest(data.get("digest")) or not positive_id(
            data.get("actor_id")
        ):
            raise ValidationError(
                {"digest": "Send the prepared digest and a positive actor ID."}
            )
    elif action == "result":
        required.add("outcome")
        outcome = data.get("outcome")
        if (
            not isinstance(outcome, str)
            or outcome not in BEFORE_DISPATCH | AFTER_DISPATCH
        ):
            raise ValidationError({"outcome": "Send a supported review outcome."})
        if outcome == "posted":
            required.add("review_id")
            if not positive_id(data.get("review_id")):
                raise ValidationError({"review_id": "Send a positive review ID."})
    elif action != "prepare":
        raise ValidationError(
            {"action": "Choose prepare, dispatch, confirm or result."}
        )
    if set(data) != required:
        raise ValidationError({"body": "Send only the fields for the selected action."})
    request_secrets = [
        str(claim),
        claim.hex,
        request.headers["Authorization"].split()[-1],
        request.headers.get("X-Vibearr-Controller-Secret", ""),
    ]
    return run_response(
        lambda: JsonResponse(
            _feedback(request.runner_identity, run_id, claim, data, request_secrets)
        )
    )


def _protected(run, kind):
    return run.evidence.filter(kind=kind, operation_id=uuid5(run.pk, kind)).first()


def _done(run=None, outcome=None, review_id=None):
    if run is not None:
        payload = {"outcome": outcome}
        if review_id is not None:
            payload["review_id"] = review_id
        append_evidence(
            run, uuid5(run.pk, REVIEW_FEEDBACK_RESULT), REVIEW_FEEDBACK_RESULT, payload
        )
    return {"status": "done"}


def _feedback_window(run):
    now = timezone.now()
    return bool(
        run.finished_at
        and now - DISPATCH_WINDOW <= run.finished_at <= now
        and not RunRetention.objects.filter(
            run=run, reporting_acknowledged_at__isnull=False
        ).exists()
    )


def _current_revision(run, claim):
    item = run.item
    review = run.configuration_snapshot["review"]
    return (
        not run.cancellation_requested_at
        and item.source == QueueItem.Source.PULL
        and item.status == QueueItem.Status.SUCCEEDED
        and item.claim_token == claim
        and all(
            review == pinned
            for pinned in (
                run.source_snapshot,
                item.source_snapshot,
                item.source_metadata,
            )
        )
        and not review_wait_reason(item)
        and Run.objects.filter(item=item)
        .order_by("-created_at", "-pk")
        .values_list("pk", flat=True)
        .first()
        == run.pk
    )


def _posting_paused(controls, project):
    return (
        not project.publish_reviews
        or not controls["enabled"]
        or controls["paused"]
        or schedule(controls, timezone.now())[0] is None
    )


@sensitive_variables()
def _authority(run, document, claim):
    project = run.item.project
    if _posting_paused(document["global"], project):
        return "paused", None
    if not _current_revision(run, claim):
        return "stale", None
    try:
        configuration = authorize_review_configuration(run, document)
    except RunConflict:
        return "stale", None
    pinned = run.configuration_snapshot["feedback"]
    current = review_feedback_snapshot(document, configuration, project)
    if pinned["project_updated_at"] != current["project_updated_at"]:
        return "stale", None
    if (
        pinned != current
        or not positive_id(pinned["credential_id"])
        or not positive_id(pinned["secret_version"])
    ):
        return "unavailable", None
    imported = (
        APISettings.objects.filter(pk=1)
        .values_list("github_credential_id", flat=True)
        .first()
    )
    token = (
        Credential.objects.select_for_update()
        .filter(
            pk=pinned["credential_id"],
            provider="github",
            kind="token",
            revoked_at__isnull=True,
        )
        .exclude(
            pk__in={
                value
                for value in (project.credential_id, imported)
                if value is not None
            }
        )
        .first()
    )
    if token is None or token.secret_version != pinned["secret_version"]:
        return "unavailable", None
    try:
        return "", token.get_secret()["secret"]
    except (ImproperlyConfigured, ValidationError):
        return "unavailable", None


@sensitive_variables()
def _public_findings(run, request_secrets):
    active = _completed_reviews(item_id=run.item_id).first()
    if active is None or active.pk != run.pk:
        return "stale", [], []
    try:
        report, lines, preimages = _validated_review(active)
        agent = run.evidence.filter(
            kind="native_agent", payload__successful=True
        ).first()
        if agent is None or agent.payload.get("report_digest") != native_digest(report):
            return "unavailable", [], []
        if not report["findings"]:
            return "clean", [], []
        preimage_paths = [path for _, path in preimages.values()]
        fields = [
            finding[field]
            for finding in report["findings"]
            for field in ("path", "impact", "evidence")
        ]
        if any(finding["sensitive"] for finding in report["findings"]) or any(
            POSSIBLY_PRIVATE.search(normalize("NFKC", value))
            for value in fields + preimage_paths
        ):
            return "sensitive", [], []
        if any(
            finding.get("check") not in PUBLIC_HINTS for finding in report["findings"]
        ):
            return "unavailable", [], []
        # Retired and rotated credentials can still appear in a saved report.
        references = set(Credential.all_objects.values_list("pk", flat=True))
        values = selected_credential_values(references) + request_secrets
        if redact_payload([report, preimage_paths], values) != [report, preimage_paths]:
            return "sensitive", [], []
    except (ReviewContractError, ValidationError):
        return "unavailable", [], []
    locations = list(
        _finding_locations(report, lines, preimages, run.source_snapshot["head_sha"])
    )
    if not locations:
        return "unavailable", [], []
    dismissed = set(
        FindingDismissal.objects.filter(item_id=run.item_id).values_list(
            "fingerprint", flat=True
        )
    )
    findings = [
        dict(finding, code_path=code_path, deleted=finding["path"] in preimages)
        for finding, _, code_path in locations
    ]
    dismissed_locations = {
        _public_location(finding)
        for finding in findings
        if _finding_fingerprint(finding) in dismissed
    }
    findings = [
        finding
        for finding in findings
        if _public_location(finding) not in dismissed_locations
    ]
    return ("", findings, values) if findings else ("duplicate", [], [])


def _public_location(finding):
    return finding["code_path"], finding["line"], finding["check"]


@sensitive_variables()
def _fingerprint(finding):
    path = normalize("NFKC", finding["path"]).casefold()
    impact = re.findall(r"\w+", normalize("NFKC", finding["impact"]).casefold())
    return json_digest([path, finding["check"], impact])


@sensitive_variables()
def _body(run, findings, previous):
    blocks = []
    fingerprints = set()
    locations = set()
    repeated = False
    for finding in findings:
        location = _public_location(finding)
        path, line, check = location
        if not PUBLIC_PATH.fullmatch(path):
            continue
        fingerprint = _fingerprint(finding)
        if fingerprint in previous or location in locations:
            repeated = True
            continue
        side = " (deleted line)" if finding["deleted"] else ""
        blocks.append(f"{path}:{line}{side}\n{PUBLIC_HINTS[check]}")
        locations.add(location)
        fingerprints.add(fingerprint)
        if len(blocks) == MAX_FINDINGS:
            break
    if not blocks:
        return "duplicate" if repeated else "unavailable", "", []
    pull = run.configuration_snapshot["review"]
    marker = f"<!-- vibearr-review:{pull['repository_id']}:{pull['number']}:{pull['head_sha']} -->"
    return (
        "",
        "```text\n" + "\n\n".join(blocks) + f"\n```\n\n{marker}",
        sorted(fingerprints),
    )


@sensitive_variables()
def _candidate(run, request_secrets, prior):
    reason, findings, values = _public_findings(run, request_secrets)
    if reason:
        return reason, "", []
    pull = run.configuration_snapshot["review"]
    cutoff = timezone.now() - REPOSITORY_WINDOW
    receipts = (
        RunEvidence.objects.filter(
            kind=REVIEW_FEEDBACK_DISPATCH,
            payload__repository_id=pull["repository_id"],
            run__configuration_snapshot__feedback__isnull=False,
            run__configuration_snapshot__review__repository_id=pull["repository_id"],
            run__native_outcome="reviewed",
        )
        .filter(Q(payload__number=pull["number"]) | Q(created_at__gte=cutoff))
        .only("operation_id", "run_id", "payload", "created_at")
    )
    if prior is not None:
        receipts = receipts.exclude(pk=prior.pk)
    count = 0
    previous = set()
    for receipt in receipts:
        if receipt.operation_id != uuid5(receipt.run_id, REVIEW_FEEDBACK_DISPATCH):
            continue
        if receipt.created_at >= cutoff:
            count += 1
        if receipt.payload.get("number") != pull["number"]:
            continue
        if receipt.payload.get("head_sha") == pull["head_sha"]:
            return "duplicate", "", []
        fingerprints = receipt.payload.get("fingerprints")
        if isinstance(fingerprints, list):
            previous.update(value for value in fingerprints if valid_digest(value))
    reason, body, fingerprints = _body(run, findings, previous)
    if reason:
        return reason, "", []
    if redact_payload(body, values) != body:
        return "sensitive", "", []
    if count >= REPOSITORY_LIMIT:
        return "limit", "", []
    return "", body, fingerprints


@transaction.atomic
@sensitive_variables()
def _feedback(runner, run_id, claim, data, request_secrets):
    lock_controller(runner)
    run = owned_run(runner, run_id)
    if not (
        constant_time_compare(run.claim_digest, token_digest(str(claim)))
        and constant_time_compare(run.finish_digest, data["finish_digest"])
    ):
        raise RunConflict(
            "Review feedback requires the completed claim and result proof."
        )
    snapshot = run.configuration_snapshot
    if (
        run.state != Run.State.COMPLETED
        or run.result_status != QueueItem.Status.SUCCEEDED
        or run.native_outcome != "reviewed"
        or run.item_id is None
        or snapshot.get("execution_kind") != "native"
        or not snapshot.get("review")
        or not snapshot.get("feedback")
        or not _feedback_window(run)
        or _protected(run, REVIEW_FEEDBACK_RESULT)
    ):
        return _done()
    prior = _protected(run, REVIEW_FEEDBACK_DISPATCH)
    pull = snapshot["review"]
    if prior and (
        not isinstance(prior.payload, dict)
        or any(prior.payload.get(field) != pull[field] for field in RECEIPT_IDENTITY)
    ):
        return _done(run, "unknown")
    action = data["action"]
    if action == "result":
        outcome = data["outcome"]
        if outcome not in (AFTER_DISPATCH if prior else BEFORE_DISPATCH):
            raise RunConflict("The outcome does not match the review dispatch state.")
        return _done(run, outcome, data.get("review_id"))
    if action == "dispatch" and prior:
        return _done()
    if action == "confirm" and (
        prior is None
        or prior.payload.get("actor_id") != data["actor_id"]
        or prior.payload.get("digest") != data["digest"]
    ):
        return _done()

    document = configuration_document(runner)
    project = Project.all_objects.select_for_update().get(pk=run.item.project_id)
    run.item = QueueItem.all_objects.select_for_update().get(pk=run.item_id)
    if run.item.project_id != project.pk:
        return _done(run, "unknown" if prior else "stale")
    run.item.project = project
    reason, token = _authority(run, document, claim)
    if reason:
        return _done(run, "unknown" if prior else reason)

    repository = (
        normalize_repository_url(snapshot["repository_url"])
        .removeprefix("https://github.com/")
        .removesuffix(".git")
    )
    if prior and action == "prepare":
        if not _feedback_window(run):
            return _done()
        if not valid_digest(prior.payload.get("digest")) or not positive_id(
            prior.payload.get("actor_id")
        ):
            return _done(run, "unknown")
        return {
            "status": "reconcile",
            "repository": repository,
            "pull": pull,
            "token": token,
            "digest": prior.payload["digest"],
            "actor_id": prior.payload["actor_id"],
        }
    if (
        prior
        and FindingDismissal.objects.filter(
            item_id=run.item_id, created_at__gte=prior.created_at
        ).exists()
    ):
        return _done(run, "unknown")
    reason, body, fingerprints = _candidate(run, request_secrets, prior)
    if reason:
        return _done(run, "unknown" if prior else reason)
    digest = hashlib.sha256(body.encode()).hexdigest()
    if not _feedback_window(run):
        return _done()
    if _posting_paused(document["global"], project):
        return _done(run, "unknown" if prior else "paused")
    if action == "prepare":
        return {
            "status": "ready",
            "repository": repository,
            "pull": pull,
            "token": token,
            "digest": digest,
        }
    if not constant_time_compare(digest, data["digest"]):
        return _done(run, "unknown" if prior else "stale")
    if action == "confirm":
        return {"status": "confirmed"}
    receipt = {field: pull[field] for field in RECEIPT_IDENTITY}
    receipt.update(digest=digest, actor_id=data["actor_id"], fingerprints=fingerprints)
    append_evidence(
        run, uuid5(run.pk, REVIEW_FEEDBACK_DISPATCH), REVIEW_FEEDBACK_DISPATCH, receipt
    )
    return {"status": "send", "body": body}
