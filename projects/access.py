from django.core.exceptions import ValidationError

from credentials.models import APISettings, Credential
from credentials.subscription_authority import (
    SUBSCRIPTION_PROVIDERS,
    subscription_authority,
)
from viberr_runner.factory_routing import factory_role_stage

from .models import Project


ACCOUNT_KINDS = {"codex": "login", "claude": "login", "opencode": "connection"}
ACCESS_STAGES = {"fix": "implementation", "review": "review", "analysis": "analysis"}
ACCOUNT_PIN_FIELDS = frozenset(
    {"backend", "credential_id", "subscription_verified", "connection_version"}
)


def approval_recipients(approvals):
    return {
        key: {name: value for name, value in pin.items() if name != "publication"}
        for key, pin in approvals.items()
    }


def github_credential_references(*, edited_project_id=None):
    from runner_control.settings_models import ProjectRunnerSettings, RunnerSettings

    overrides = (
        entry.get("issue_credential_id", {})
        for entry in ProjectRunnerSettings.objects.exclude(
            project_id=edited_project_id
        ).values_list("overrides", flat=True)
    )
    reads = {
        *APISettings.objects.values_list("github_credential_id", flat=True),
        *RunnerSettings.objects.values_list("issue_credential_id", flat=True),
        *(entry.get("value") for entry in overrides if entry.get("mode") == "replace"),
    } - {None}
    reserved = set(
        Project.objects.exclude(pk=edited_project_id).values_list(
            "credential_id", flat=True
        )
    ) - {None}
    github = set(
        Credential.all_objects.filter(
            pk__in=reads | reserved, provider="github", kind="token"
        ).values_list("pk", flat=True)
    )
    return reads & github, reserved & github


def github_token(credential):
    return bool(
        credential
        and credential["provider"] == "github"
        and credential["kind"] == "token"
        and not credential["revoked_at"]
    )


def repository_owner_unverified(project):
    return project.github_repository_id is not None and project.github_owner_id is None


def current_recipient(
    project, identity_id, effective, credentials, github_references, verified, stage
):
    backend = effective[f"{stage}_backend"]
    account = credentials.get(effective[f"{stage}_credential_id"])
    source = credentials.get(effective["issue_credential_id"])
    writer = credentials.get(effective["repository_credential_id"])
    if (
        not identity_id
        or repository_owner_unverified(project)
        or not account
        or account["revoked_at"]
        or account["provider"] != backend
        or account["kind"] != ACCOUNT_KINDS.get(backend)
        or (backend in SUBSCRIPTION_PROVIDERS and account["id"] not in verified)
        or not github_token(source)
    ):
        return None
    read_references, reserved_references = github_references
    publication = None
    if (
        github_token(writer)
        and writer["id"] not in reserved_references
        and writer["id"] != project.credential_id
    ):
        publication = {
            "credential_id": writer["id"],
            "secret_version": writer["secret_version"],
            "fork_url": project.fork_url,
        }
        if writer["id"] == source["id"] or writer["id"] in read_references:
            publication["shared"] = True
    return {
        "identity_id": identity_id,
        "backend": backend,
        "credential_id": account["id"],
        "subscription_verified": backend in SUBSCRIPTION_PROVIDERS,
        "connection_version": (
            account["secret_version"] if backend == "opencode" else None
        ),
        "repository_url": project.repository_url,
        "repository_id": project.github_repository_id,
        "repository_owner_id": project.github_owner_id,
        "source_credential_id": source["id"],
        "source_credential_version": source["secret_version"],
        "publication": publication,
    }


def current_recipients(
    project, identity_id, effective, credentials, github_references, verified
):
    return {
        stage: current_recipient(
            project,
            identity_id,
            effective,
            credentials,
            github_references,
            verified,
            stage,
        )
        for stage in ACCESS_STAGES.values()
    }


def same_recipient(pinned, current, *, match_source_version=True):
    if not pinned or not current:
        return False
    if pinned["repository_id"] is None:
        same_repository = current["repository_id"] is None and (
            pinned["repository_url"].casefold() == current["repository_url"].casefold()
        )
    else:
        same_repository = all(
            pinned[key] == current[key]
            for key in ("repository_id", "repository_owner_id")
        )
    return same_repository and all(
        pinned.get(key) == value
        for key, value in current.items()
        if key
        not in {"publication", "repository_url", "repository_id", "repository_owner_id"}
        and (match_source_version or key != "source_credential_version")
    )


def recipient_approved(project, choice, stage=None, *, match_source_version=True):
    pinned = project.runner_approvals.get(str(choice["id"]))
    if not pinned:
        return False
    recipients = choice["recipients"]
    if stage is None:
        return any(
            recipient_approved(
                project, choice, key, match_source_version=match_source_version
            )
            for key in recipients
        )
    if "routes" in pinned:
        account_pin = pinned["routes"].get(stage)
        if not account_pin:
            return False
        pinned = {**pinned, **account_pin}
    # Legacy project approvals authorized their one account for all task models.
    return same_recipient(
        pinned, recipients[stage], match_source_version=match_source_version
    )


def consistent_publication(approvals):
    writers = {
        (writer["credential_id"], writer["secret_version"], writer["fork_url"])
        for pin in approvals.values()
        if (writer := pin.get("publication")) is not None
    }
    return len(writers) <= 1


def publication_approved(project, choice, *, stage=None, match_version=True):
    if not consistent_publication(project.runner_approvals):
        return False
    recipient = next((entry for entry in choice["recipients"].values() if entry), None)
    current = recipient["publication"] if recipient else None
    pinned = project.runner_approvals.get(str(choice["id"]), {}).get("publication")
    if not current or not pinned:
        return False
    # Read-only recovery can ignore rotation of one pin shared by both roles.
    shared_source_rotation = (
        not match_version
        and pinned.get("shared") is True
        and current["credential_id"] == recipient["source_credential_id"]
    )
    # Older publication approvals covered only credentials without a read selection.
    return recipient_approved(
        project, choice, stage, match_source_version=not shared_source_rotation
    ) and all(
        pinned.get(key) == value
        for key, value in current.items()
        if match_version or key != "secret_version"
    )


def runner_choices(project, overrides=None):
    from runner_control.configuration import project_configuration, settings_values
    from runner_control.settings_models import ProjectRunnerSettings, RunnerSettings

    if overrides is None:
        overrides = (
            ProjectRunnerSettings.objects.filter(project_id=project.pk)
            .values_list("overrides", flat=True)
            .first()
            or {}
        )
    credentials = {
        row["id"]: {
            **row,
            "revoked_at": row["revoked_at"].isoformat() if row["revoked_at"] else None,
        }
        for row in Credential.objects.values(
            "id",
            "name",
            "provider",
            "kind",
            "secret_version",
            "revoked_at",
            "budget_conflict",
            "token_budget_id",
        )
    }
    github_references = github_credential_references(edited_project_id=project.pk)
    reserved_references = github_references[1] | {project.credential_id}
    verified, _ = subscription_authority(credentials)
    choices = []
    for saved in RunnerSettings.objects.select_related("identity").order_by(
        "name", "pk"
    ):
        identity = saved.identity
        if identity and not identity.enabled:
            identity = None
        defaults = settings_values(saved)
        configuration = project_configuration(project, defaults, overrides, credentials)
        effective = configuration["effective"]
        source = credentials.get(effective["issue_credential_id"])
        publication = credentials.get(effective["repository_credential_id"])
        recipients = current_recipients(
            project,
            identity.pk if identity else None,
            effective,
            credentials,
            github_references,
            verified,
        )
        recipient = next((entry for entry in recipients.values() if entry), None)
        publication_pin = recipient["publication"] if recipient else None
        account = credentials.get(
            recipient["credential_id"]
            if recipient
            else effective["implementation_credential_id"]
        )
        choice = {"id": saved.pk, "recipients": recipients}
        routes = {}
        for workflow, stage in ACCESS_STAGES.items():
            reference = effective[f"{stage}_credential_id"]
            backend = effective[f"{stage}_backend"]
            connection = credentials.get(reference)
            routes[workflow] = {
                "backend": backend,
                "credential_id": reference,
                "account_name": connection["name"] if connection else "",
                "model": effective[f"{stage}_model"],
                "mode": (
                    ("explicit" if defaults["implementation_enabled"] else "disabled")
                    if stage == "implementation"
                    else defaults[f"{stage}_mode"]
                ),
                "recipient": recipients[stage],
                "approved": recipient_approved(project, choice, stage),
                "subscription_unverified": bool(
                    connection
                    and backend in SUBSCRIPTION_PROVIDERS
                    and connection["kind"] == Credential.Kind.LOGIN
                    and connection["provider"] == backend
                    and reference not in verified
                ),
            }
        factory = effective["factory"]
        fix_review_required = factory["enabled"]
        factory_available = bool(factory["roles"]) and not any(
            error["code"] != "unbound_repository"
            for error in configuration["review_errors"]
        )
        if fix_review_required and factory_available:
            for role, entry in factory["roles"].items():
                route = routes[
                    "review" if factory_role_stage(role) == "review" else "fix"
                ]
                model = entry["model"]
                if model and model != route["model"]:
                    route.setdefault("role_models", {})[role] = model
        choices.append(
            {
                **choice,
                "name": saved.name,
                "identity_name": identity.name if identity else "",
                "account_name": account["name"] if account else "",
                "backend": (
                    recipient["backend"]
                    if recipient
                    else effective["implementation_backend"]
                ),
                "repository_unverified": repository_owner_unverified(project),
                "subscription_unverified": any(
                    row["subscription_unverified"] for row in routes.values()
                ),
                "recipient": recipient,
                "routes": routes,
                "fix_review_required": fix_review_required,
                "fix_review_available": bool(
                    recipients["review"] and factory_available
                ),
                "source": source,
                "source_name": source["name"] if source else "",
                "publication": publication,
                "publication_name": publication["name"] if publication_pin else "",
                "publication_shared": bool(
                    publication_pin and publication_pin.get("shared")
                ),
                "publication_reserved": bool(
                    publication and publication["id"] in reserved_references
                ),
                "enabled": saved.enabled,
                "paused": saved.paused,
            }
        )
    return choices


def approved_recipients(choices, selected_ids):
    selected = {
        str(choice["id"]): {
            **choice["recipient"],
            "routes": {
                stage: {field: pin[field] for field in ACCOUNT_PIN_FIELDS}
                for stage, pin in choice["recipients"].items()
                if pin
            },
        }
        for choice in choices
        if choice["recipient"]
    }
    requested = {str(value) for value in selected_ids}
    if not requested <= selected.keys():
        if any(
            choice.get("repository_unverified") and str(choice["id"]) in requested
            for choice in choices
        ):
            raise ValidationError(
                "Sync this repository with GitHub before confirming runner access."
            )
        raise ValidationError(
            "Select runners with an active identity, model account and GitHub source credential."
        )
    return {key: selected[key] for key in sorted(requested)}


def validate_approvals(approvals):
    def positive(value):
        return type(value) is int and value > 0

    required = {
        "identity_id",
        "backend",
        "credential_id",
        "subscription_verified",
        "connection_version",
        "repository_url",
        "repository_id",
        "repository_owner_id",
        "source_credential_id",
        "source_credential_version",
        "publication",
    }
    error = "Confirm project access using the available runner profiles."

    def valid_account(pin):
        if not isinstance(pin, dict):
            return False
        backend = pin.get("backend")
        return (
            isinstance(backend, str)
            and backend in ACCOUNT_KINDS
            and positive(pin.get("credential_id"))
            and pin.get("subscription_verified") is (backend in SUBSCRIPTION_PROVIDERS)
            and (
                positive(pin.get("connection_version"))
                if backend == "opencode"
                else pin.get("connection_version") is None
            )
        )

    if not isinstance(approvals, dict):
        raise ValidationError(error)
    for key, pin in approvals.items():
        if (
            not isinstance(key, str)
            or not key.isascii()
            or not key.isdecimal()
            or key.startswith("0")
            or not isinstance(pin, dict)
            or set(pin) - {"routes"} != required
            or not all(
                positive(pin[field])
                for field in (
                    "identity_id",
                    "source_credential_id",
                    "source_credential_version",
                )
            )
            or not valid_account(pin)
            or not isinstance(pin["repository_url"], str)
            or any(
                pin[field] is not None and not positive(pin[field])
                for field in ("repository_id", "repository_owner_id")
            )
        ):
            raise ValidationError(error)
        if "routes" in pin:
            routes = pin["routes"]
            if (
                not isinstance(routes, dict)
                or not routes
                or set(routes) - set(ACCESS_STAGES.values())
                or any(
                    not valid_account(account) or set(account) != ACCOUNT_PIN_FIELDS
                    for account in routes.values()
                )
                or {field: pin[field] for field in ACCOUNT_PIN_FIELDS}
                not in routes.values()
            ):
                raise ValidationError(error)
        writer = pin["publication"]
        if writer is not None and (
            not isinstance(writer, dict)
            or set(writer) - {"shared"}
            != {"credential_id", "secret_version", "fork_url"}
            or not positive(writer["credential_id"])
            or not positive(writer["secret_version"])
            or not isinstance(writer["fork_url"], str)
            or ("shared" in writer and writer["shared"] is not True)
        ):
            raise ValidationError(error)
