"""Claim-scoped, app-side GitHub input for private issue triage."""

from hashlib import sha256
from uuid import uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.debug import sensitive_variables

from credentials.redaction import redact_run_payload
from viberr_app.api import read_body
from viberr_runner.finding_metadata import SOURCE_CREDENTIAL
from viberr_runner.issue_references import referenced_issues
from viberr_runner.review_contract import validate_review_profile
from viberr_runner.triage import triage_context, triage_source
from work_queue.github import (
    GitHubAPIError,
    issue_comments,
    read_issue,
    repository_identity,
    repository_metadata,
)
from work_queue.models import QueueItem
from work_queue.services import (
    RepositoryObservationSuperseded,
    RepositoryOwnerChanged,
    import_issue,
    repository_authority_state,
    revoke_observed_repository_owner,
    verify_observed_repository_owner,
    verify_repository_authority,
)

from .api import run_response
from .auth import runner_api_view
from .native_services import lock_scope
from .secrets import triage_source_credential
from .services import (
    RunConflict,
    append_evidence,
    lock_controller,
    owned_run,
    redact_payload,
    uuid_field,
)
from .triage_authority import (
    TriagePaused,
    TriageSourceSuperseded,
    authorize_triage,
    require_triage_reconciliation,
)

SOURCE_CHANGED = "The issue or its assessment input changed."
SOURCE_UNAVAILABLE = "Fresh GitHub issue context is unavailable."
SOURCE_UNSAFE = "Issue triage source contains protected or invalid text."


class TriageSourceChanged(RunConflict):
    pass


def triage_input(run):
    entry = run.evidence.filter(kind="triage_input").first()
    if entry is None:
        raise RunConflict("Collect the pinned issue source before assessment.")
    return entry.payload


def _discard(run, reason):
    if not run.evidence.filter(kind="triage_discard").exists():
        append_evidence(
            run, uuid5(run.pk, "triage_discard"), "triage_discard", {"reason": reason}
        )
    return {"eligible": False, "reason": reason}


def locked_scope(runner, run_id, claim_token, *, check_reconciliation=True):
    lock_controller(runner)
    run, document = lock_scope(
        owned_run(runner, run_id), claim_token, allow_triage=True
    )
    authorize_triage(run, document, check_reconciliation=False)
    if check_reconciliation:
        require_triage_reconciliation(run.item.project)
    return run, document


def _matches_issue(fresh, identity):
    return all(
        fresh[key] == identity[key] for key in ("number", "issue_id", "revision")
    )


@sensitive_variables()
def _read(project, identity, token, expected):
    def repository():
        observed = repository_metadata(
            project.repository_url, token, identity["repository_id"]
        )
        verify_observed_repository_owner(
            observed["repository_id"],
            observed["owner_id"],
            identity["repository_id"],
            expected["github_owner_id"],
        )
        if (
            observed["repository_id"] != identity["repository_id"]
            or observed["repository_url"] != expected["repository_url"]
        ):
            raise TriageSourceChanged
        return observed

    observed = repository()
    number = identity["number"]
    comments = issue_comments(project, number, token, repository=observed)
    fresh = read_issue(project, number, token, repository=observed)
    current = repository()
    if repository_identity(current) != repository_identity(observed):
        raise TriageSourceChanged
    public_repository = observed.get("public") is True and current.get("public") is True
    return fresh, comments, public_repository


@sensitive_variables()
def _bounded_input(run, issue, comments, request_secrets, previous):
    try:
        context = triage_context(
            number=issue["number"],
            title=issue["title"],
            body=issue["body"],
            comments=comments,
            related=previous.payload["related"] if previous else [],
        )
        if previous is None:
            numbers = set()
            texts = [
                context["title"],
                context["body"],
                *(entry["body"] for entry in context["comments"]),
            ]
            for source in texts:
                numbers.update(
                    referenced_issues(run.item.project.repository_url, source)
                )
            context["related"] = triage_context(
                **{
                    **context,
                    "related": [
                        {"number": number, "title": title}
                        for number, title in QueueItem.objects.filter(
                            project_id=run.item.project_id,
                            source=QueueItem.Source.GITHUB,
                            github_repository_id=run.item.github_repository_id,
                            issue_number__in=sorted(numbers - {issue["number"]})[:24],
                        )
                        .order_by("issue_number")
                        .values_list("issue_number", "title")
                    ],
                }
            )["related"]
        source = triage_source(context)
        if (
            redact_payload(context, request_secrets) != context
            or redact_run_payload(run, context) != context
            or any(
                SOURCE_CREDENTIAL.search(text)
                for text in (
                    context["title"],
                    context["body"],
                    *(entry["body"] for entry in context["comments"]),
                    *(entry["title"] for entry in context["related"]),
                )
            )
        ):
            raise ValueError
    except (ValueError, ValidationError):
        raise RunConflict(SOURCE_UNSAFE) from None
    return context, sha256(source).hexdigest()


@sensitive_variables()
def observe_triage(runner, run_id, claim_token, *, profile=None, request_secrets=()):
    for _ in range(2):
        try:
            return _observe_triage(
                runner,
                run_id,
                claim_token,
                profile=profile,
                request_secrets=request_secrets,
            )
        except RepositoryObservationSuperseded:
            continue
    raise TriageSourceSuperseded


@sensitive_variables()
def _observe_triage(runner, run_id, claim_token, *, profile, request_secrets):
    with transaction.atomic():
        run, document = locked_scope(runner, run_id, claim_token)
        expected = repository_authority_state(run.item.project)
        identity = run.source_snapshot
        if profile is None:
            triage_input(run)
        token = triage_source_credential(run, document)["material"]["secret"]

    observed = None
    lost_access = False
    changed_repository = False
    try:
        observed = _read(run.item.project, identity, token, expected)
    except RepositoryOwnerChanged:
        pass
    except TriageSourceChanged:
        changed_repository = True
    except GitHubAPIError as exc:
        lost_access = not exc.rate_limited and str(exc) in {
            "GitHub returned HTTP 401.",
            "GitHub returned HTTP 403.",
            "GitHub returned HTTP 404.",
            "GitHub returned HTTP 410.",
        }
        if not lost_access:
            raise

    with transaction.atomic():
        run, _ = locked_scope(runner, run_id, claim_token, check_reconciliation=False)
        project = run.item.project
        try:
            verify_repository_authority(project, expected)
        except RepositoryObservationSuperseded:
            raise
        except ValidationError:
            raise RunConflict(
                "Issue authority changed during source collection."
            ) from None
        if run.source_snapshot != identity:
            raise RunConflict("Issue authority changed during source collection.")
        if lost_access:
            return _discard(run, "GitHub access to the pinned issue was lost.")
        if changed_repository:
            return _discard(run, "Repository identity changed during issue triage.")
        if observed is None:
            revoke_observed_repository_owner(project, expected)
            return _discard(run, "GitHub repository ownership changed.")
        issue, comments, public_repository = observed
        if not _matches_issue(issue, identity):
            if (
                issue["number"] == identity["number"]
                and issue["issue_id"] == identity["issue_id"]
            ):
                import_issue(
                    project=project,
                    expected_revision=identity["revision"],
                    expected_authority=expected,
                    public_repository=public_repository,
                    **issue,
                )
            return _discard(run, SOURCE_CHANGED)
        previous = run.evidence.filter(kind="triage_input").first()
        context, digest = _bounded_input(
            run, issue, comments, request_secrets, previous
        )
        if profile is not None and (
            redact_payload(profile, request_secrets) != profile
            or redact_run_payload(run, profile) != profile
        ):
            raise RunConflict(
                "A triage profile contains protected credential material."
            )
        if previous:
            if previous.payload["source_digest"] != digest:
                return _discard(run, SOURCE_CHANGED)
            if profile is not None and previous.payload["role_profile"] != profile:
                raise RunConflict("Reconcile the original qualified triage worker.")
        require_triage_reconciliation(project)
        if previous is None and profile is not None:
            append_evidence(
                run,
                uuid5(run.pk, "triage_input"),
                "triage_input",
                {
                    "source_digest": digest,
                    "role_profile": profile,
                    "related": context["related"],
                },
            )
    return {"eligible": True, "source_digest": digest, "bundle": context}


@runner_api_view("POST")
@sensitive_variables()
def triage_source_view(request, run_id):
    data = read_body(request, ["claim_token", "mode", "role_profile"])
    claim_token = uuid_field(data, "claim_token")
    mode = data.get("mode")
    expected = {"mode", "claim_token"}
    if mode == "bundle":
        expected.add("role_profile")
    if mode not in ("bundle", "check") or set(data) != expected:
        raise ValidationError(
            {
                "mode": "Use bundle with a qualified role profile, or check with the claim token."
            }
        )
    profile = None
    if mode == "bundle":
        try:
            profile = validate_review_profile(data["role_profile"], triage=True)
        except ValueError:
            raise ValidationError(
                {
                    "role_profile": "Triage requires a qualified read-only reviewer-code worker."
                }
            ) from None

    @sensitive_variables()
    def operation():
        _, bearer = request.headers["Authorization"].split()
        request_secrets = (
            bearer,
            request.headers.get("X-Viberr-Controller-Secret", ""),
            str(claim_token),
            claim_token.hex,
        )
        try:
            response = observe_triage(
                request.runner_identity,
                run_id,
                claim_token,
                profile=profile,
                request_secrets=request_secrets,
            )
        except (TriagePaused, TriageSourceSuperseded) as exc:
            response = {"eligible": False, "reason": str(exc), "code": exc.code}
        if mode == "check":
            response.pop("bundle", None)
        return JsonResponse(response, json_dumps_params={"separators": (",", ":")})

    return run_response(operation, github_error=SOURCE_UNAVAILABLE)
