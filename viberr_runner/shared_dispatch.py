from dataclasses import asdict, dataclass

from .client import InvalidResponse
from .opencode_connection import valid_backend_model


WORKFLOWS = {
    "native": "project_ids",
    "review": "review_project_ids",
    "analysis": "analysis_project_ids",
    "triage": "triage_project_ids",
}
ROUTE_STAGES = {
    "native": "implementation",
    "review": "review",
    "analysis": "analysis",
    "triage": "implementation",
}
PROVIDERS = {"codex", "claude", "opencode"}


def positive_id(value):
    return type(value) is int and value > 0


def revision(value):
    return isinstance(value, str) and 0 < len(value) <= 64


def task_route(effective, workflow):
    stage = ROUTE_STAGES[workflow]
    backend = effective.get(f"{stage}_backend")
    credential_id = effective.get(f"{stage}_credential_id")
    model = effective.get("triage_model" if workflow == "triage" else f"{stage}_model")
    if (
        not isinstance(backend, str)
        or backend not in PROVIDERS
        or not positive_id(credential_id)
        or not valid_backend_model(backend, model)
    ):
        return None
    return {"backend": backend, "credential_id": credential_id, "model": model}


def pinned_account(route, credentials):
    if route is None:
        return None
    for credential in credentials:
        version = credential.get("secret_version")
        if (
            positive_id(credential.get("id"))
            and credential["id"] == route["credential_id"]
            and credential.get("provider") == route["backend"]
            and positive_id(version)
            and not credential.get("revoked_at")
        ):
            return {**route, "credential_version": version}
    return None


def grant_matches(grant, account):
    credential = grant.get("credential")
    return (
        isinstance(credential, dict)
        and positive_id(credential.get("id"))
        and credential["id"] == account["credential_id"]
        and credential.get("provider") == account["backend"]
        and positive_id(credential.get("version"))
        and credential["version"] == account["credential_version"]
    )


def factory_review_available(project):
    return (
        project.get("route_approved", {}).get("review") is True
        and task_route(project["effective"], "review") is not None
    )


def factory_enabled(effective):
    factory = effective.get("factory")
    return isinstance(factory, dict) and factory.get("enabled") is True


def routed_fix(snapshot):
    return snapshot.get("fix_review_routing") is True


def selected_review_account(project, credentials, workflow):
    if workflow == "native" and factory_enabled(project["effective"]):
        return pinned_account(task_route(project["effective"], "review"), credentials)
    return None


def task_available(project, workflow):
    return (
        project.get(f"{workflow}_dispatch_available") is True
        and project.get("route_approved", {}).get(ROUTE_STAGES[workflow]) is True
        and (
            workflow != "triage"
            or project.get("mode") in ("private", "contribute")
            and not project.get("triage_errors")
        )
        and (
            workflow != "native"
            or not factory_enabled(project["effective"])
            or factory_review_available(project)
        )
    )


def task_project(profile, project_id):
    return next(
        (
            project
            for project in profile["projects"]
            if project["project_id"] == project_id
        ),
        None,
    )


def workflow_of_snapshot(snapshot):
    if snapshot.get("workflow") == "triage":
        return "triage"
    if "review" in snapshot:
        return "review"
    if "analysis" in snapshot:
        return "analysis"
    return "native"


def profile_documents(configuration):
    version = configuration.get("schema_version")
    if type(version) is not int or version != 5:
        raise InvalidResponse("Runner configuration version is unsupported.")
    if (
        not revision(configuration.get("revision"))
        or not isinstance(configuration.get("global"), dict)
        or not isinstance(configuration.get("profiles"), list)
    ):
        raise InvalidResponse("Shared runner configuration is invalid.")
    profiles = {}
    for profile in configuration["profiles"]:
        if not isinstance(profile, dict):
            raise InvalidResponse("Runner profile configuration is invalid.")
        identity = profile.get("runner_configuration_id")
        if (
            type(profile.get("schema_version")) is not int
            or profile["schema_version"] != 2
            or not positive_id(identity)
            or identity in profiles
            or not revision(profile.get("revision"))
            or not isinstance(profile.get("global"), dict)
            or any(
                not isinstance(profile.get(key), list)
                or any(not isinstance(row, dict) for row in profile[key])
                for key in ("accounts", "credentials", "projects")
            )
        ):
            raise InvalidResponse("Runner profile configuration is invalid.")
        if any(
            not isinstance(account.get("backend"), str)
            or account["backend"] not in PROVIDERS
            or not positive_id(account.get("credential_id"))
            for account in profile["accounts"]
        ) or any(
            not positive_id(credential.get("id"))
            for credential in profile["credentials"]
        ):
            raise InvalidResponse("Runner profile connection references are invalid.")
        if any(
            not positive_id(project.get("project_id"))
            or not isinstance(project.get("effective"), dict)
            or not isinstance(project.get("route_approved"), dict)
            for project in profile["projects"]
        ):
            raise InvalidResponse("Runner profile project configuration is invalid.")
        profiles[identity] = profile
    return profiles


def candidate_page(client, manual_only, after=None):
    query = {"manual_only": "true" if manual_only else "false"}
    if after is not None:
        query["after"] = after
    page = client.request("GET", "/api/v1/runner/candidates/", query=query)
    if (
        type(page.get("schema_version")) is not int
        or page["schema_version"] != 2
        or not revision(page.get("configuration_revision"))
        or not revision(page.get("selection_revision"))
        or not isinstance(page.get("items"), list)
        or "next_after" not in page
    ):
        raise InvalidResponse("Shared runner candidates are invalid.")
    seen = set()
    for item in page["items"]:
        if (
            not isinstance(item, dict)
            or not positive_id(item.get("item_id"))
            or item["item_id"] in seen
            or not positive_id(item.get("project_id"))
            or not isinstance(item.get("workflow"), str)
            or item["workflow"] not in WORKFLOWS
            or not id_order(item.get("profile_ids"))
            or not id_order(item.get("drain_profile_ids"))
            or not set(item["drain_profile_ids"]).issubset(item["profile_ids"])
        ):
            raise InvalidResponse("Shared runner candidate identity is invalid.")
        seen.add(item["item_id"])
    cursor = page["next_after"]
    if cursor is not None and (
        not positive_id(cursor) or cursor == after or cursor not in seen
    ):
        raise InvalidResponse("Shared runner candidate cursor is invalid.")
    return page


def id_order(value):
    return (
        isinstance(value, list)
        and all(positive_id(identity) for identity in value)
        and len(value) == len(set(value))
    )


@dataclass(frozen=True)
class TaskSelection:
    item_id: int
    project_id: int
    workflow: str
    profile_id: int
    profile_revision: str
    configuration_revision: str
    selection_revision: str
    manual_only: bool
    after: int | None
    account: dict
    review_account: dict | None = None

    @classmethod
    def restore(cls, saved):
        if not isinstance(saved, dict):
            return None
        try:
            scope = cls(**saved)
        except TypeError:
            return None
        if (
            not all(
                positive_id(value)
                for value in (scope.item_id, scope.project_id, scope.profile_id)
            )
            or not all(
                revision(value)
                for value in (
                    scope.profile_revision,
                    scope.configuration_revision,
                    scope.selection_revision,
                )
            )
            or not isinstance(scope.workflow, str)
            or scope.workflow not in WORKFLOWS
            or type(scope.manual_only) is not bool
            or scope.after is not None
            and not positive_id(scope.after)
            or not valid_pinned_account(scope.account)
            or scope.review_account is not None
            and (
                scope.workflow != "native"
                or not valid_pinned_account(scope.review_account)
            )
        ):
            return None
        return scope

    def data(self):
        saved = asdict(self)
        if self.review_account is None:
            saved.pop("review_account")
        return saved

    @property
    def accounts(self):
        return (
            (self.account,)
            if self.review_account is None
            else (self.account, self.review_account)
        )

    def matches_profile(self, profile):
        if profile is None or profile["revision"] != self.profile_revision:
            return False
        project = task_project(profile, self.project_id)
        if project is None or (
            self.workflow == "native"
            and factory_enabled(project["effective"])
            and self.review_account is None
        ):
            return False
        return (
            task_available(project, self.workflow)
            and pinned_account(
                task_route(project["effective"], self.workflow), profile["credentials"]
            )
            == self.account
            and selected_review_account(project, profile["credentials"], self.workflow)
            == self.review_account
        )

    def claim_data(self):
        return {
            "configuration_revision": self.configuration_revision,
            **self.grant_data(),
        }

    def grant_data(self):
        result = {
            "selection_revision": self.selection_revision,
            "item_id": self.item_id,
            "profile_id": self.profile_id,
        }
        if self.manual_only:
            result["manual_only"] = True
        return result

    def current(self, client, manual_only):
        if manual_only != self.manual_only:
            return False
        page = candidate_page(client, manual_only)
        if page["selection_revision"] != self.selection_revision:
            return False
        if self.after is not None:
            page = candidate_page(client, manual_only, self.after)
        return (
            page["configuration_revision"] == self.configuration_revision
            and page["selection_revision"] == self.selection_revision
            and any(
                item["item_id"] == self.item_id
                and item["project_id"] == self.project_id
                and item["workflow"] == self.workflow
                and self.profile_id in item["profile_ids"]
                for item in page["items"]
            )
        )


def valid_pinned_account(account):
    return (
        isinstance(account, dict)
        and set(account) == {"backend", "credential_id", "credential_version", "model"}
        and isinstance(account["backend"], str)
        and account["backend"] in PROVIDERS
        and positive_id(account["credential_id"])
        and positive_id(account["credential_version"])
        and valid_backend_model(account["backend"], account["model"])
    )
