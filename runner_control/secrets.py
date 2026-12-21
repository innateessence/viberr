from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential, RunnerPreflightGrant, SubscriptionLogin
from vibearr_app.api import read_body, string_field
from vibearr_runner.login_protocol import FINGERPRINT
from work_queue.models import QueueItem

from .api import run_response
from .auth import runner_api_view
from .configuration import configuration_document
from .services import (
    is_analysis_run,
    lock_controller,
    owned_run,
    uuid_field,
    verify_active,
)
from .settings_models import RunnerSettings

PURPOSES = ("implementation", "issue", "repository")


def unavailable(message="The selected credential is unavailable."):
    raise ValidationError({"credential": message})


def selected_reference(data, runner, document):
    scope = string_field(data, "scope", max_length=20)
    if scope == "preflight":
        github = data.get("backend") == "github"
        expected = {"scope", "backend", "credential_id"} | (
            {"project_id"} if github else set()
        )
        if set(data) != expected:
            unavailable("Preflight requires a configured backend account reference.")
        reference = data["credential_id"]
        backend = data["backend"]
        if type(reference) is not int or reference < 1:
            unavailable("Preflight requires a positive selected credential ID.")
        if github:
            project_id = data["project_id"]
            selected = type(project_id) is int and any(
                project["project_id"] == project_id
                and project["execution_kind"] == "native"
                and project["native_dispatch_available"]
                and reference
                in {
                    project["effective"].get("issue_credential_id"),
                    project["effective"].get("repository_credential_id"),
                }
                for project in document["projects"]
            )
        else:
            selected = any(
                account["backend"] == backend and account["credential_id"] == reference
                for account in document["accounts"]
            )
        granted = (
            RunnerPreflightGrant.objects.select_for_update()
            .filter(runner=runner, credential_id=reference)
            .exists()
            if type(reference) is int
            else False
        )
        if type(reference) is not int or not selected or not granted:
            unavailable("This account is not selected for runner preflight.")
        return reference, backend, None, False
    if scope not in {"run", "reconciliation"} or set(data) != {
        "scope",
        "run_id",
        "claim_token",
        "purpose",
    }:
        unavailable("Use a configured preflight account or an owned active run.")
    run = owned_run(runner, uuid_field(data, "run_id"))
    reconciliation = scope == "reconciliation"
    verify_active(
        run,
        uuid_field(data, "claim_token"),
        allow_cancellation=reconciliation,
    )
    purpose = string_field(data, "purpose", max_length=30)
    review = (
        run.item.source == QueueItem.Source.PULL
        or "review" in run.configuration_snapshot
    )
    if review and (reconciliation or purpose != "implementation"):
        unavailable("Private review grants permit the implementation purpose only.")
    analysis = is_analysis_run(run)
    if analysis and (reconciliation or purpose != "implementation"):
        unavailable("Private analysis grants permit the implementation purpose only.")
    if reconciliation:
        from .native_services import registered

        if (
            run.configuration_snapshot.get("execution_kind") != "native"
            or not registered(run)
            or purpose not in {"issue", "repository"}
        ):
            unavailable(
                "Reconciliation credentials require registered owned native work and a GitHub read purpose."
            )
    if purpose not in PURPOSES:
        unavailable("Choose a supported credential purpose.")
    effective = run.configuration_snapshot.get("effective", {})
    reference = effective.get(f"{purpose}_credential_id")
    project = next(
        (
            entry
            for entry in document["projects"]
            if entry["project_id"] == run.item.project_id
        ),
        None,
    )
    if (
        not project
        or not reference
        or project["effective"].get(f"{purpose}_credential_id") != reference
    ):
        unavailable(
            "The run credential selection changed; stop and reconcile configuration."
        )
    private_only = (
        not (review or analysis)
        and (project.get("review_prs") or project.get("analyze_project"))
        and not project.get("fix_issues")
    )
    if private_only:
        if not reconciliation:
            unavailable(
                "This project is configured for private analysis only."
                if project.get("analyze_project")
                else "This project is configured for private reviews only."
            )
        if not run.evidence.filter(
            kind="native_intent", payload__kind="delivery"
        ).exists():
            unavailable(
                "An analysis-only project can reconcile only its original registered publication."
                if project.get("analyze_project")
                else "A review-only project can reconcile only its original registered publication."
            )
    backend = (
        effective.get(f"{purpose}_backend") if purpose == "implementation" else "github"
    )
    if (
        purpose == "implementation"
        and project["effective"].get(f"{purpose}_backend") != backend
    ):
        unavailable(
            "The run backend selection changed; stop and reconcile configuration."
        )
    if purpose == "implementation" and not (review or analysis):
        from .native_services import authorize_factory_models

        authorize_factory_models(run.configuration_snapshot, project)
    return reference, backend, run, private_only and reconciliation


def validate_credential(credential, backend):
    if not credential or credential.revoked_at:
        unavailable("The selected credential is missing or revoked.")
    if credential.provider != backend:
        unavailable("The selected credential provider does not match its purpose.")
    try:
        credential.validate_provider_kind()
    except ValidationError:
        unavailable("The selected credential type is unsupported for its purpose.")
    if credential.kind != Credential.Kind.LOGIN:
        return None
    if credential.budget_conflict:
        unavailable(
            "Choose the subscription's token budget in Connections to resolve conflicting policies."
        )
    login = SubscriptionLogin.objects.filter(
        credential_id=credential.pk, provider=backend
    ).first()
    if login is not None and login.disconnected_at:
        unavailable("The selected subscription is disconnected.")
    if (
        login is None
        or not login.account_owner
        or not FINGERPRINT.fullmatch(login.account)
    ):
        unavailable("Verify the selected subscription in Connections.")
    return login


def verify_run_credential_version(run, credential):
    if not any(
        entry["id"] == credential.pk
        and entry["secret_version"] == credential.secret_version
        for entry in run.configuration_snapshot.get("credential_references", ())
    ):
        unavailable("The run credential changed; retry with current configuration.")


@sensitive_variables()
def credential_document(credential):
    try:
        material = credential.get_secret()
        if credential.kind == Credential.Kind.CONNECTION:
            from credentials.validation import validate_structured_secret

            validate_structured_secret(
                credential.provider, credential.kind, material["secret"]
            )
    except ImproperlyConfigured:
        unavailable(
            "Credential encryption is unavailable; configure VIBEARR_CREDENTIAL_KEY."
        )
    except ValidationError:
        unavailable(
            "Unable to decrypt or validate the selected credential; replace it or check VIBEARR_CREDENTIAL_KEY."
        )
    return {
        "schema_version": 1,
        "credential": {
            "id": credential.pk,
            "provider": credential.provider,
            "kind": credential.kind,
            "version": credential.secret_version,
        },
        "material": material,
    }


@sensitive_variables()
def secret_document(data, runner):
    with transaction.atomic():
        lock_controller(runner)
        RunnerSettings.objects.get_or_create(pk=1)
        RunnerSettings.objects.select_for_update().get(pk=1)
        from django.utils import timezone

        if (
            data.get("scope") == "preflight"
            and SubscriptionLogin.objects.filter(expires_at__gt=timezone.now()).exists()
        ):
            unavailable(
                "Finish or cancel the subscription sign-in before runner preflight."
            )
        document = configuration_document(runner)
        reference, backend, run, pin_reconciliation_version = selected_reference(
            data, runner, document
        )
        credential = Credential.objects.select_for_update().filter(pk=reference).first()
        login = validate_credential(credential, backend)
        if pin_reconciliation_version:
            verify_run_credential_version(run, credential)
        if data["scope"] == "run" and is_analysis_run(run):
            from .analysis_authority import authorize_analysis
            from .native_services import lock_scope

            run, document = lock_scope(run, uuid_field(data, "claim_token"))
            authorize_analysis(run, document)
            verify_run_credential_version(run, credential)
        elif data["scope"] == "run" and (
            run.item.source == QueueItem.Source.PULL
            or "review" in run.configuration_snapshot
        ):
            from .native_services import lock_scope
            from .review_authority import authorize_review

            run, document = lock_scope(run, uuid_field(data, "claim_token"))
            authorize_review(run, document)
        elif data["scope"] == "run":
            from .native_services import (
                authorize_fork,
                authorize_pending_repository_grant,
            )

            authorize_fork(run, document)
            if run.configuration_snapshot.get("fork") or run.configuration_snapshot.get(
                "followup"
            ):
                verify_run_credential_version(run, credential)
            if data["purpose"] == "repository":
                authorize_pending_repository_grant(run, uuid_field(data, "claim_token"))
        result = credential_document(credential)
        if login is not None:
            result["subscription_account"] = login.account
            result["subscription_credential_ids"] = list(
                SubscriptionLogin.objects.filter(
                    provider=login.provider, account=login.account
                )
                .order_by("credential_id")
                .values_list("credential_id", flat=True)
            )
        if data["scope"] == "reconciliation":
            result["access_mode"] = "reconciliation-read-only"
        elif data["scope"] == "preflight" and data["backend"] == "github":
            result["access_mode"] = "preflight-read-only"
        return result


@sensitive_variables()
def review_source_credential(run, document):
    """Open the selected GitHub read token under the private review claim lock."""
    from .review_authority import authorize_review

    authorize_review(run, document)
    reference = run.configuration_snapshot["effective"]["issue_credential_id"]
    credential = Credential.objects.filter(pk=reference).first()
    validate_credential(credential, Credential.Provider.GITHUB)
    return credential_document(credential)


@sensitive_variables()
def analysis_source_credential(run, document):
    """Open the selected GitHub read token for app-side source access."""
    from .analysis_authority import authorize_analysis

    authorize_analysis(run, document)
    reference = run.configuration_snapshot["effective"]["issue_credential_id"]
    credential = Credential.objects.select_for_update().filter(pk=reference).first()
    validate_credential(credential, Credential.Provider.GITHUB)
    verify_run_credential_version(run, credential)
    return credential_document(credential)


@sensitive_variables()
def issue_source_credential(runner, run_id, claim_token):
    return secret_document(
        {
            "scope": "run",
            "run_id": str(run_id),
            "claim_token": str(claim_token),
            "purpose": "issue",
        },
        runner,
    )


@never_cache
@runner_api_view("POST")
@sensitive_variables()
def selected_secret(request):
    data = read_body(
        request,
        [
            "scope",
            "backend",
            "credential_id",
            "project_id",
            "run_id",
            "claim_token",
            "purpose",
        ],
    )
    return run_response(
        lambda: JsonResponse(secret_document(data, request.runner_identity))
    )
