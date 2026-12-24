"""Stable repository identity and observed provider permissions."""

from urllib.parse import quote

from .context import repository_path
from .delivery import DeliveryError, DeliveryUnknown, GitHubDeliveryClient
from .native_contract import NativeContractError, positive, sha, validate_fork
from .workspaces import WorkspaceError, validate_branch


def repository_identity(value, *, expected_id=None):
    try:
        identity = value["id"]
        repository = value["full_name"]
        owner = value["owner"]["id"]
        branch = value["default_branch"]
        positive(identity)
        positive(owner)
        if expected_id is not None and identity != expected_id:
            raise ValueError
        url = f"https://github.com/{repository}"
        if value["html_url"] != url or repository_path(url).lstrip("/") != repository:
            raise ValueError
        validate_branch(branch)
        if not branch:
            raise ValueError
    except (KeyError, TypeError, ValueError, WorkspaceError):
        raise DeliveryError(
            "GitHub repository identity does not match the selected project."
        ) from None
    return {
        "repository_id": identity,
        "repository": repository,
        "repository_url": url + ".git",
        "owner_id": owner,
        "default_branch": branch,
    }


def pull_repository_matches(value, identity, name, owner_id=None):
    if (
        type(value["id"]) is not int
        or value["id"] != identity
        or value["full_name"] != name
    ):
        return False
    if owner_id is None:
        return True
    owner = value["owner"]["id"]
    return type(owner) is int and owner == owner_id


def fork_url(fork):
    return f"https://github.com/{fork['repository']}.git"


class NativeGitHub(GitHubDeliveryClient):
    def __init__(self, *args, read=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.read = read

    def request(self, method, path, payload=None, **options):
        if method == "GET" and self.read:
            return self.read(
                "github:" + path,
                lambda: super(NativeGitHub, self).request(
                    method, path, payload, **options
                ),
            )
        return super().request(method, path, payload, **options)

    def repository(
        self,
        *,
        repository_id=None,
        repository_url="",
        require_push=False,
        require_available=False,
    ):
        path = (
            f"/repositories/{repository_id}"
            if repository_id
            else "/repos" + repository_path(repository_url)
        )
        raw = self.request("GET", path)
        identity = repository_identity(raw, expected_id=repository_id)
        permissions = raw.get("permissions", {})
        if (require_available or require_push) and (
            raw.get("archived") is not False or raw.get("disabled") is not False
        ):
            raise DeliveryError("GitHub repository is unavailable for publication.")
        if require_push and (
            not isinstance(permissions, dict) or permissions.get("push") is not True
        ):
            raise DeliveryError(
                "Selected GitHub account lacks verified repository push access."
            )
        return identity, permissions

    def base_sha(self, workspace):
        path = quote(workspace["base_branch"], safe="")
        raw = self.request(
            "GET", f"/repos/{workspace['repository']}/git/ref/heads/{path}"
        )
        value = raw.get("object") if isinstance(raw, dict) else None
        if (
            not isinstance(value, dict)
            or raw.get("ref") != "refs/heads/" + workspace["base_branch"]
            or value.get("type") != "commit"
        ):
            raise DeliveryError("Base branch identity is invalid.")
        try:
            return sha(value.get("sha"), git=True)
        except NativeContractError:
            raise DeliveryError("Base branch revision is invalid.") from None

    def fork(
        self, selection, upstream, *, require_push=False, branch=None, exact_name=True
    ):
        try:
            validate_fork(
                selection,
                upstream_id=upstream["repository_id"],
                upstream_repository=upstream["repository"],
                unresolved=not exact_name,
            )
        except NativeContractError:
            raise DeliveryError("Configured GitHub fork identity is invalid.") from None
        name = selection["repository"]
        expected_id = selection["repository_id"]
        path = f"/repositories/{expected_id}" if expected_id else f"/repos/{name}"
        raw = self.request("GET", path)
        try:
            identity = repository_identity(raw, expected_id=expected_id)
            canonical_name = identity["repository"]
            name_matches = (
                canonical_name == name
                if exact_name
                else canonical_name.casefold() == name.casefold()
            )
            if (
                not name_matches
                or (
                    expected_id is not None
                    and identity["owner_id"] != selection["owner_id"]
                )
                or identity["repository_id"] == upstream["repository_id"]
                or canonical_name.casefold() == upstream["repository"].casefold()
                or raw.get("fork") is not True
                or not pull_repository_matches(
                    raw["parent"],
                    upstream["repository_id"],
                    upstream["repository"],
                    upstream["owner_id"],
                )
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise DeliveryError(
                "GitHub fork identity or direct upstream parent changed."
            ) from None
        if require_push and (
            raw.get("archived") is not False or raw.get("disabled") is not False
        ):
            raise DeliveryError("GitHub fork is unavailable for publication.")
        permissions = raw.get("permissions")
        if require_push and (
            not isinstance(permissions, dict) or permissions.get("push") is not True
        ):
            raise DeliveryError(
                "Selected GitHub account lacks verified push access to the fork."
            )
        if branch == identity["default_branch"]:
            raise DeliveryError(
                "The task branch matches the GitHub fork default branch."
            )
        return {
            key: identity[key] for key in ("repository", "repository_id", "owner_id")
        }

    def pull(self, repository, number):
        if type(number) is not int or number < 1:
            raise DeliveryError("Invalid pull request number.")
        return self.request("GET", f"/repos/{repository}/pulls/{number}")

    def find_native(
        self,
        repository,
        branch,
        base,
        commit,
        repository_id,
        *,
        markers=None,
        fork=None,
        upstream_owner_id=None,
    ):
        owner = (fork["repository"] if fork is not None else repository).split("/")[0]
        query = f"state=all&head={quote(owner + ':' + branch, safe='')}&base={quote(base, safe='')}&per_page=100"
        values = self.request("GET", f"/repos/{repository}/pulls?{query}")
        if not isinstance(values, list) or len(values) > 1:
            raise DeliveryError("Pull request lookup is ambiguous or invalid.")
        if not values:
            return None
        pull = native_pull(
            values[0],
            repository_id,
            repository,
            branch,
            base,
            commit,
            allow_closed=markers is not None,
            fork=fork,
            upstream_owner_id=upstream_owner_id,
        )
        if markers is not None:
            body = values[0].get("body")
            if not isinstance(body, str) or set(markers).isdisjoint(body.splitlines()):
                return None
        return pull

    def create_native(
        self,
        repository_id,
        repository,
        branch,
        base,
        commit,
        title,
        body,
        *,
        fork=None,
        upstream_owner_id=None,
    ):
        head = {"head": branch}
        if fork is not None:
            try:
                validate_fork(
                    fork, upstream_id=repository_id, upstream_repository=repository
                )
                positive(upstream_owner_id)
            except NativeContractError:
                raise DeliveryError(
                    "PR creation requires verified upstream and fork identities."
                ) from None
            owner, name = fork["repository"].split("/")
            head = {"head": f"{owner}:{branch}", "head_repo": name}
        raw = self.request(
            "POST",
            f"/repos/{repository}/pulls",
            {
                "title": title[:200],
                "body": body,
                **head,
                "base": base,
                "draft": False,
            },
        )
        try:
            if not isinstance(raw, dict) or raw.get("body") != body:
                raise DeliveryError(
                    "Created PR description differs from the publication request."
                )
            return native_pull(
                raw,
                repository_id,
                repository,
                branch,
                base,
                commit,
                fork=fork,
                upstream_owner_id=upstream_owner_id,
            )
        except DeliveryError:
            raise DeliveryUnknown(
                "Created PR identity is unavailable; reconcile the original publication."
            ) from None


def native_pull(
    value,
    repository_id,
    repository,
    branch,
    base,
    commit,
    *,
    allow_closed=False,
    fork=None,
    upstream_owner_id=None,
):
    try:
        number = value["number"]
        states = {"open", "closed"} if allow_closed else {"open"}
        if type(number) is not int or number < 1 or value["state"] not in states:
            raise ValueError
        expected = f"https://github.com/{repository}/pull/{number}"
        head_repository, head_id, head_owner = repository, repository_id, None
        if fork is not None:
            validate_fork(
                fork, upstream_id=repository_id, upstream_repository=repository
            )
            positive(upstream_owner_id)
            head_repository, head_id, head_owner = (
                fork["repository"],
                fork["repository_id"],
                fork["owner_id"],
            )
        valid = value["html_url"] == expected
        valid = valid and pull_repository_matches(
            value["head"]["repo"], head_id, head_repository, head_owner
        )
        valid = valid and pull_repository_matches(
            value["base"]["repo"], repository_id, repository, upstream_owner_id
        )
        valid = (
            valid and value["head"]["ref"] == branch and value["base"]["ref"] == base
        )
        valid = valid and value["head"]["sha"] == commit
        if not valid:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise DeliveryError(
            "Pull request identity does not match this native publication."
        ) from None
    return {
        "repository_id": repository_id,
        "number": number,
        "url": expected,
        "base": base,
        "head": branch,
        "head_sha": commit,
    }


def verified_source_grant(grant, reference, access_mode, *, version=None):
    if not isinstance(grant, dict):
        return False
    selected = grant.get("credential")
    material = grant.get("material")
    return (
        isinstance(selected, dict)
        and isinstance(material, dict)
        and isinstance(material.get("secret"), str)
        and bool(material["secret"])
        and type(reference) is int
        and type(selected.get("id")) is int
        and selected.get("id") == reference
        and selected.get("provider") == "github"
        and selected.get("kind") == "token"
        and grant.get("access_mode") == access_mode
        and type(selected.get("version")) is int
        and selected["version"] > 0
        and (version is None or selected["version"] == version)
    )


def preflight_repository(grant, project):
    github = NativeGitHub(grant["material"]["secret"], read_only=True)
    source_policy = project.get("source_policy", {})
    private = project.get("fix_intent") == "private"
    selection = None if private else project.get("fork")
    repository, permissions = github.repository(
        repository_id=source_policy.get("repository_id"),
        repository_url=project["repository_url"],
        require_available=selection is not None,
    )
    if private:
        owner = source_policy.get("owner_id")
        if owner is not None and repository["owner_id"] != owner:
            raise DeliveryError(
                "GitHub upstream owner changed before source qualification."
            )
        github.base_sha(
            {
                "repository": repository["repository"],
                "base_branch": project.get("base_branch")
                or repository["default_branch"],
            }
        )
        return {
            "repository": repository,
            "read_verified": True,
            "write_verified": False,
            "reason": "Repository and base ref read verified for private implementation.",
        }
    fork = None
    if selection is not None:
        owner = source_policy.get("owner_id")
        if owner is not None and repository["owner_id"] != owner:
            raise DeliveryError(
                "GitHub upstream owner changed before fork qualification."
            )
        fork = github.fork(selection, repository, require_push=True, exact_name=False)
    elif permissions.get("push") is False:
        raise DeliveryError("Selected GitHub account cannot push to this repository.")
    return {
        "repository": repository,
        **({"fork": fork} if fork is not None else {}),
        "read_verified": True,
        "write_verified": False,
        "reason": "Repository read verified; content/PR write permissions are proven only by actual delivery.",
    }
