from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables

from credentials.models import Credential, RunnerPreflightGrant, SubscriptionLogin
from credentials.redaction import selected_credential_values
from credentials.subscription_authority import verified_subscription_owner
from projects.access import github_credential_references
from viberr_app.api import read_body, string_field
from viberr_runner.factory_routing import AGENT_ROLES, factory_role_stage
from viberr_runner.gates import SUBSCRIPTION_BACKENDS
from work_queue.models import QueueItem
from work_queue.trial_scope import current_trial_scope

from .api import run_response
from .auth import runner_api_view
from .configuration import (
    authorize_project_access,
    configuration_for_run,
    shared_configuration,
)
from .models import Run
from .services import (
    RunConflict,
    is_analysis_run,
    is_triage_run,
    lock_controller,
    owned_run,
    uuid_field,
    verify_active,
)
from .settings_models import RunnerSettings
from .task_routes import BUDGET_CONFLICT_WAIT, WORKFLOW_STAGES, route, workflow_stages

PURPOSES = ("implementation", "review", "issue", "repository")
PREFLIGHT_SELECTION_FIELDS = {
    "item_id",
    "profile_id",
    "selection_revision",
    "manual_only",
}
PUBLICATION_UNAVAILABLE = "The GitHub publication connection is unavailable or duplicates another saved read credential."


def unavailable(message="The selected credential is unavailable."):
    raise ValidationError({"credential": message})


def preflight_configuration(data, runner):
    from .shared_selection import item_workflow, selected_item

    configuration = shared_configuration(runner)
    if PREFLIGHT_SELECTION_FIELDS & data.keys() or "purpose" in data:
        revision = string_field(data, "selection_revision", max_length=64)
        manual_only = data.get("manual_only", False)
        item_id, profile_id = data.get("item_id"), data.get("profile_id")
        if (
            not revision
            or type(manual_only) is not bool
            or not all(
                type(value) is int and 0 < value < 2**63
                for value in (item_id, profile_id)
            )
        ):
            unavailable("Select an exact item and profile for task preflight.")
        item, _, profile, _ = selected_item(
            runner,
            configuration,
            selection_revision=revision,
            item_id=item_id,
            profile_id=profile_id,
            manual_only=manual_only,
        )
        project = next(
            entry
            for entry in profile["projects"]
            if entry["project_id"] == item.project_id
        )
        backend, reference = data.get("backend"), data.get("credential_id")
        workflow = item_workflow(item)
        stage = workflow_stages(project["effective"], workflow)[0]
        if "purpose" in data:
            if (
                data["purpose"] != "review"
                or workflow != "native"
                or "review" not in workflow_stages(project["effective"], workflow)
                or backend == "github"
            ):
                unavailable(
                    "A review preflight grant requires an exact native fix with factory reviews."
                )
            stage = "review"
        selected_backend, _, selected_reference = route(project["effective"], stage)
        if backend == "github":
            if data.get("project_id") != item.project_id or workflow != "native":
                unavailable("GitHub preflight does not match the selected coding task.")
        elif (backend, reference) != (selected_backend, selected_reference):
            unavailable("The preflight account does not match the selected task.")
        return {**profile, "projects": [project]}
    scope = current_trial_scope()
    if scope is not None and (
        not scope or data.get("backend") not in {"codex", "claude"}
    ):
        unavailable("Trial task preflight requires an exact scoped candidate.")
    profiles = [
        profile
        for profile in configuration["profiles"]
        if profile["global"]["enabled"] and not profile["global"]["paused"]
    ]
    return {
        "projects": [
            project for profile in profiles for project in profile["projects"]
        ],
        "accounts": [
            account for profile in profiles for account in profile["accounts"]
        ],
    }


def selected_reference(data, runner, document):
    scope = string_field(data, "scope", max_length=20)
    if scope == "preflight":
        github = data.get("backend") == "github"
        expected = {"scope", "backend", "credential_id"} | (
            {"project_id"} if github else set()
        )
        if data.get("purpose") == "review" and not github:
            expected.add("purpose")
        if set(data) - PREFLIGHT_SELECTION_FIELDS != expected:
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
                and (
                    reference == project["effective"].get("issue_credential_id")
                    or project["publish_prs"]
                    and reference
                    == project["effective"].get("repository_credential_id")
                )
                for project in document["projects"]
            )
        else:
            selected = any(
                account["backend"] == backend
                and account["credential_id"] == reference
                and not account["budget_conflict"]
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
    if scope not in {"run", "reconciliation"} or set(data) - {"role"} != {
        "scope",
        "run_id",
        "claim_token",
        "purpose",
    }:
        unavailable("Use a configured preflight account or an owned active run.")
    run = owned_run(runner, uuid_field(data, "run_id"))
    reconciliation = scope == "reconciliation"
    triage = is_triage_run(run)
    verify_active(
        run,
        uuid_field(data, "claim_token"),
        allow_cancellation=reconciliation,
        allow_triage=triage,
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
    if triage and (reconciliation or purpose != "implementation" or "role" in data):
        unavailable("Private triage grants permit only its selected reviewer account.")
    if run.configuration_snapshot.get("fix_intent") == "private" and (
        reconciliation or purpose == "repository"
    ):
        unavailable("Private fixes permit only source reads and implementation.")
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
    workflow = (
        "triage"
        if triage
        else "review" if review else "analysis" if analysis else "native"
    )
    split_factory = run.configuration_snapshot.get("fix_review_routing") is True
    if purpose == "review" or "role" in data:
        role = data.get("role")
        if (
            reconciliation
            or workflow != "native"
            or not split_factory
            or role not in AGENT_ROLES
            or factory_role_stage(role) != purpose
            or "review"
            not in workflow_stages(run.configuration_snapshot["effective"], workflow)
        ):
            unavailable(
                "The selected grant purpose does not match a frozen factory role."
            )
    current_purpose = (
        WORKFLOW_STAGES[workflow]
        if purpose == "implementation" and not triage
        else purpose
    )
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
        or project["effective"].get(f"{current_purpose}_credential_id") != reference
    ):
        unavailable(
            "The run credential selection changed; stop and reconcile configuration."
        )
    pin_version = True
    if not reconciliation:
        if workflow == "native":
            from .native_services import authorize_fork
            from .retained_selection import authorize_replay

            authorize_fork(run, document)
            authorize_replay(run, document, project)
        authorize_project_access(run, document, workflow)
    else:
        snapshot = run.configuration_snapshot
        source_policy = snapshot.get("source_policy", {})
        repository_id = run.source_snapshot.get("repository_id") or source_policy.get(
            "repository_id"
        )
        owner_id = (
            run.source_snapshot.get("repository_owner_id")
            or source_policy.get("owner_id")
            or (snapshot.get("followup") or {}).get("owner_id")
        )
        if (repository_id is None or owner_id is None) and run.context_reference:
            from .native_services import latest_context

            context = latest_context(run).document
            repository_id = repository_id or context["repository"]["repository_id"]
            owner_id = owner_id or context["source"].get("repository_owner_id")
        if (
            repository_id is None
            or owner_id is None
            or owner_id != run.item.project.github_owner_id
            or repository_id != run.item.project.github_repository_id
        ):
            raise RunConflict("Repository authority changed before reconciliation.")
        same_access = (
            snapshot.get("publish_prs") is True
            and document["runner_configuration_id"]
            == snapshot.get("runner_configuration_id")
            and project["access_version"] == snapshot.get("access_version")
            and project["pr_access_version"] == snapshot.get("pr_access_version")
        )
        delivery = run.evidence.filter(
            kind="native_intent", payload__kind="delivery"
        ).exists()
        if not delivery and not (project["publish_prs"] and same_access):
            unavailable(
                "Revoked access permits read-only reconciliation of an original registered publication."
            )
        selected = project["effective"]
        shared_source = (
            reference
            == effective.get("issue_credential_id")
            == effective.get("repository_credential_id")
            == selected["issue_credential_id"]
            == selected["repository_credential_id"]
        )
        if (
            delivery
            and same_access
            and project["reconcile_prs"]
            and (purpose == "repository" or shared_source)
        ):
            from .native_services import authorize_fork

            try:
                authorize_fork(run, document)
            except RunConflict:
                pass
            else:
                pin_version = False
    provider_purpose = purpose in {"implementation", "review"}
    backend = effective.get(f"{purpose}_backend") if provider_purpose else "github"
    if backend in SUBSCRIPTION_BACKENDS and document["global"].get("budget_conflict"):
        unavailable(BUDGET_CONFLICT_WAIT)
    if (
        provider_purpose
        and project["effective"].get(f"{current_purpose}_backend") != backend
    ):
        unavailable(
            "The run backend selection changed; stop and reconcile configuration."
        )
    if workflow == "native" and not reconciliation and purpose != "issue":
        from .native_services import authorize_factory_models

        authorize_factory_models(run.configuration_snapshot, project)
    return reference, backend, run, pin_version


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
    login = SubscriptionLogin.objects.filter(
        credential_id=credential.pk, provider=backend
    ).first()
    if login is not None and login.disconnected_at:
        unavailable("The selected subscription is disconnected.")
    if not verified_subscription_owner(
        login, credential_id=credential.pk, provider=backend
    ):
        unavailable("Verify the selected subscription in Connections.")
    return login


def run_credential_version_matches(run, credential):
    return any(
        entry["id"] == credential.pk
        and entry["secret_version"] == credential.secret_version
        for entry in run.configuration_snapshot.get("credential_references", ())
    )


def verify_run_credential_version(run, credential):
    if not run_credential_version_matches(run, credential):
        unavailable("The run credential changed; retry with current configuration.")


@sensitive_variables()
def publication_token(reference, version):
    read_references, reserved_references = github_credential_references()
    if not reference or reference in reserved_references:
        return None
    credential = (
        Credential.objects.select_for_update()
        .filter(
            pk=reference,
            provider="github",
            kind="token",
            revoked_at__isnull=True,
            secret_version=version,
        )
        .first()
    )
    if credential is None:
        return None
    try:
        token = credential.get_secret()["secret"]
        other_references = (read_references | reserved_references) - {reference}
        if any(
            constant_time_compare(token, value)
            for value in selected_credential_values(other_references)
        ):
            return None
        return token
    except (ImproperlyConfigured, ValidationError, KeyError):
        return None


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
            "Credential encryption is unavailable; configure VIBERR_CREDENTIAL_KEY."
        )
    except ValidationError:
        unavailable(
            "Unable to decrypt or validate the selected credential; replace it or check VIBERR_CREDENTIAL_KEY."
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
        current = lock_controller(runner)
        if (
            data.get("scope") == "preflight"
            and data.get("backend") == "github"
            and Run.objects.filter(
                Q(configuration_snapshot__fix_intent="private")
                | Q(configuration_snapshot__workflow="triage"),
                state=Run.State.ACTIVE,
            ).exists()
        ):
            unavailable(
                "GitHub preflight waits while an owned private fix or assessment is active."
            )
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
        if data.get("scope") == "preflight":
            document = preflight_configuration(data, current)
        elif data.get("scope") in {"run", "reconciliation"}:
            document = configuration_for_run(
                owned_run(runner, uuid_field(data, "run_id")),
                validate_schedule=data["scope"] != "reconciliation",
            )
        else:
            unavailable("Use a configured preflight account or an owned active run.")
        reference, backend, run, pin_version = selected_reference(
            data, runner, document
        )
        credential = Credential.objects.select_for_update().filter(pk=reference).first()
        login = validate_credential(credential, backend)
        if run is not None:
            if pin_version:
                verify_run_credential_version(run, credential)
            elif (
                not run_credential_version_matches(run, credential)
                and publication_token(reference, credential.secret_version) is None
            ):
                unavailable(PUBLICATION_UNAVAILABLE)
        if data["scope"] == "run" and is_triage_run(run):
            from .native_services import lock_scope
            from .triage_authority import (
                authorize_triage,
                require_triage_reconciliation,
            )
            from .triage_source import triage_input

            run, document = lock_scope(
                run, uuid_field(data, "claim_token"), allow_triage=True
            )
            authorize_triage(run, document, check_reconciliation=False)
            triage_input(run)
            verify_run_credential_version(run, credential)
            require_triage_reconciliation(run.item.project)
        elif data["scope"] == "run" and is_analysis_run(run):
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
            from work_queue.services import automatic_attempt

            from .native_services import (
                authorize,
                authorize_pending_repository_grant,
                lock_scope,
            )

            if data["purpose"] == "repository":
                if publication_token(reference, credential.secret_version) is None:
                    unavailable(PUBLICATION_UNAVAILABLE)
                authorize_pending_repository_grant(run, uuid_field(data, "claim_token"))
            elif data["purpose"] in {
                "implementation",
                "review",
            } and (
                "trial_scope" in run.configuration_snapshot
                or automatic_attempt(run.configuration_snapshot)
                or "review"
                in workflow_stages(run.configuration_snapshot["effective"], "native")
            ):
                run, document = lock_scope(run, uuid_field(data, "claim_token"))
                authorize(run, document)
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
        elif run is not None and is_triage_run(run):
            result["access_mode"] = "triage-read-only"
        elif data.get("purpose") == "review" and data["scope"] == "run":
            result["access_mode"] = "review-read-only"
        elif (
            run is not None
            and run.configuration_snapshot.get("fix_intent") == "private"
            and data["purpose"] == "issue"
        ):
            result["access_mode"] = "source-read-only"
        elif data["scope"] == "preflight" and data["backend"] == "github":
            if (
                any(
                    project["project_id"] == data["project_id"]
                    and project["publish_prs"]
                    and reference == project["effective"]["repository_credential_id"]
                    for project in document["projects"]
                )
                and publication_token(reference, credential.secret_version) is None
            ):
                unavailable(PUBLICATION_UNAVAILABLE)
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
def triage_source_credential(run, document):
    """Read the issue credential for this app process under the triage claim lock."""
    from .triage_authority import authorize_triage

    authorize_triage(run, document)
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
            "item_id",
            "profile_id",
            "selection_revision",
            "manual_only",
            "run_id",
            "claim_token",
            "purpose",
            "role",
        ],
    )
    return run_response(
        lambda: JsonResponse(secret_document(data, request.runner_identity))
    )
