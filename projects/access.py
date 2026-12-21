from django.core.exceptions import ValidationError

from credentials.models import APISettings, Credential
from credentials.subscription_authority import (
    SUBSCRIPTION_PROVIDERS,
    subscription_authority,
)

from .models import Project


ACCOUNT_KINDS = {"codex": "login", "claude": "login", "opencode": "connection"}


def approval_recipients(approvals):
    return {
        key: {name: value for name, value in pin.items() if name != "publication"}
        for key, pin in approvals.items()
    }


def github_read_references():
    from runner_control.settings_models import ProjectRunnerSettings, RunnerSettings

    overrides = (
        entry.get("issue_credential_id", {})
        for entry in ProjectRunnerSettings.objects.values_list("overrides", flat=True)
    )
    references = {
        *Project.objects.values_list("credential_id", flat=True),
        *APISettings.objects.values_list("github_credential_id", flat=True),
        *RunnerSettings.objects.values_list("issue_credential_id", flat=True),
        *(entry.get("value") for entry in overrides if entry.get("mode") == "replace"),
    } - {None}
    return set(
        Credential.all_objects.filter(
            pk__in=references, provider="github", kind="token"
        ).values_list("pk", flat=True)
    )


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
    project, identity_id, effective, credentials, read_references, verified
):
    backend = effective["implementation_backend"]
    account = credentials.get(effective["implementation_credential_id"])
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
    publication = None
    if github_token(writer) and writer["id"] not in {
        *read_references,
        source["id"],
        project.credential_id,
    }:
        publication = {
            "credential_id": writer["id"],
            "secret_version": writer["secret_version"],
            "fork_url": project.fork_url,
        }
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


def recipient_approved(project, choice):
    pinned = project.runner_approvals.get(str(choice["id"]))
    current = choice["recipient"]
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
    )


def consistent_publication(approvals):
    writers = {
        (writer["credential_id"], writer["secret_version"], writer["fork_url"])
        for pin in approvals.values()
        if (writer := pin.get("publication")) is not None
    }
    return len(writers) <= 1


def publication_approved(project, choice, *, match_version=True):
    if not recipient_approved(project, choice) or not consistent_publication(
        project.runner_approvals
    ):
        return False
    current = choice["recipient"]["publication"]
    pinned = project.runner_approvals[str(choice["id"])].get("publication")
    return bool(
        current
        and pinned
        and all(
            pinned[key] == value
            for key, value in current.items()
            if match_version or key != "secret_version"
        )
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
    read_references = github_read_references()
    verified, _ = subscription_authority(credentials)
    choices = []
    for saved in RunnerSettings.objects.select_related("identity").order_by(
        "name", "pk"
    ):
        identity = saved.identity
        if identity and not identity.enabled:
            identity = None
        configuration = project_configuration(
            project, settings_values(saved), overrides, credentials
        )
        effective = configuration["effective"]
        account = credentials.get(effective["implementation_credential_id"])
        source = credentials.get(effective["issue_credential_id"])
        publication = credentials.get(effective["repository_credential_id"])
        recipient = current_recipient(
            project,
            identity.pk if identity else None,
            effective,
            credentials,
            read_references,
            verified,
        )
        models = {
            "fix": effective["implementation_model"],
            "review": effective["review_model"],
            "analysis": effective["analysis_model"],
        }
        if "factory_roles" in configuration["required_capabilities"]:
            models.update(
                {
                    role: entry["model"]
                    for role, entry in effective["factory"]["roles"].items()
                    if entry["model"]
                }
            )
        choices.append(
            {
                "id": saved.pk,
                "name": saved.name,
                "identity_name": identity.name if identity else "",
                "account_name": account["name"] if account else "",
                "backend": effective["implementation_backend"],
                "repository_unverified": repository_owner_unverified(project),
                "subscription_unverified": bool(
                    account
                    and effective["implementation_backend"] in SUBSCRIPTION_PROVIDERS
                    and account["kind"] == Credential.Kind.LOGIN
                    and account["provider"] == effective["implementation_backend"]
                    and account["id"] not in verified
                ),
                "recipient": recipient,
                "models": models,
                "source": source,
                "source_name": source["name"] if source else "",
                "publication": publication,
                "publication_name": (
                    publication["name"]
                    if recipient and recipient["publication"]
                    else ""
                ),
                "enabled": saved.enabled,
                "paused": saved.paused,
            }
        )
    return choices


def approved_recipients(choices, selected_ids):
    selected = {
        str(choice["id"]): choice["recipient"]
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
    if not isinstance(approvals, dict):
        raise ValidationError(error)
    for key, pin in approvals.items():
        if (
            not isinstance(key, str)
            or not key.isascii()
            or not key.isdecimal()
            or key.startswith("0")
            or not isinstance(pin, dict)
            or set(pin) != required
            or not all(
                positive(pin[field])
                for field in (
                    "identity_id",
                    "credential_id",
                    "source_credential_id",
                    "source_credential_version",
                )
            )
            or not isinstance(pin["backend"], str)
            or pin["backend"] not in ACCOUNT_KINDS
            or pin["subscription_verified"]
            is not (pin["backend"] in SUBSCRIPTION_PROVIDERS)
            or not isinstance(pin["repository_url"], str)
            or any(
                pin[field] is not None and not positive(pin[field])
                for field in ("repository_id", "repository_owner_id")
            )
            or not (
                positive(pin["connection_version"])
                if pin["backend"] == "opencode"
                else pin["connection_version"] is None
            )
        ):
            raise ValidationError(error)
        writer = pin["publication"]
        if writer is not None and (
            not isinstance(writer, dict)
            or set(writer) != {"credential_id", "secret_version", "fork_url"}
            or not positive(writer["credential_id"])
            or not positive(writer["secret_version"])
            or not isinstance(writer["fork_url"], str)
        ):
            raise ValidationError(error)
