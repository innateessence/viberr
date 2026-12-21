from dataclasses import asdict, dataclass

from .client import InvalidResponse


WORKFLOWS = {
    "native": "project_ids",
    "review": "review_project_ids",
    "analysis": "analysis_project_ids",
}


def positive_id(value):
    return type(value) is int and value > 0


def revision(value):
    return isinstance(value, str) and 0 < len(value) <= 64


def profile_documents(configuration):
    version = configuration.get("schema_version")
    if type(version) is not int or version != 3:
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
                for key in ("accounts", "credentials", "projects")
            )
        ):
            raise InvalidResponse("Runner profile configuration is invalid.")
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
        ):
            return None
        return scope

    def data(self):
        return asdict(self)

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
