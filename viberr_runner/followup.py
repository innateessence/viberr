"""Read and verify bounded feedback for an already owned native pull request."""

from functools import wraps
from html import unescape
import re
from urllib.parse import urlencode

from .delivery import DeliveryError, DeliveryRejected
from .merge_github import exact_pull
from .native_contract import (
    digest,
    fields,
    identifier,
    positive,
    sha,
    text,
    timestamp,
    validate_workspace,
)
from .native_github import pull_repository_matches, repository_identity

PAGE_SIZE = 30
MAX_PAGES = 5
MAX_PERMISSION_READS = 12
MAX_EXCERPT = 1800
MAX_EXCERPT_SOURCE = 8192
REVIEW_STATES = {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"}
WORKFLOW_STATES = {
    "completed",
    "in_progress",
    "pending",
    "queued",
    "requested",
    "waiting",
}
LOGIN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}")
API_URL = "https://api.github.com"
UNAVAILABLE = {403, 404}


def feedback_response(operation):
    @wraps(operation)
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise DeliveryError(
                "GitHub feedback metadata is malformed or incomplete."
            ) from None

    return call


@feedback_response
def validate_followup(value):
    fields(value, {"run_id", "workspace", "pull_number", "owner_id", "event"})
    identifier(value["run_id"])
    validate_workspace(value["workspace"])
    positive(value["pull_number"])
    positive(value["owner_id"])
    event = value["event"]
    fields(event, {"kind", "id", "attempt", "digest"})
    positive(event["id"])
    positive(event["attempt"])
    sha(event["digest"])
    if event["kind"] not in {"review", "workflow"} or (
        event["kind"] == "review" and event["attempt"] != 1
    ):
        raise DeliveryError("GitHub feedback event identity is invalid.")
    return value


def _pull_path(workspace, number):
    return f"/repos/{workspace['repository']}/pulls/{number}"


@feedback_response
def exact_open_pull(raw, workspace, pull_number, owner_id):
    validate_workspace(workspace)
    positive(pull_number)
    positive(owner_id)
    pull = exact_pull(raw, workspace, pull_number, upstream_owner_id=owner_id)
    if (
        raw["url"] != API_URL + _pull_path(workspace, pull_number)
        or raw["state"] != "open"
        or raw["draft"] is not False
        or raw["merged"] is not False
        or raw["base"]["sha"] != workspace["base_revision"]
    ):
        raise DeliveryError("Owned pull request is no longer current for follow-up.")
    head = workspace.get("fork", {**workspace, "owner_id": owner_id})
    if not pull_repository_matches(
        raw["head"]["repo"], head["repository_id"], head["repository"], head["owner_id"]
    ):
        raise DeliveryError("Owned pull request head repository owner changed.")
    return pull


def _verify_repositories(client, workspace, owner_id):
    raw = client.request("GET", f"/repositories/{workspace['repository_id']}")
    upstream = repository_identity(raw, expected_id=workspace["repository_id"])
    if (
        upstream["repository"] != workspace["repository"]
        or upstream["owner_id"] != owner_id
        or upstream["default_branch"] == workspace["branch"]
        or raw["archived"] is not False
        or raw["disabled"] is not False
    ):
        raise DeliveryError("Upstream repository authority changed before follow-up.")
    fork = workspace.get("fork")
    if fork is None:
        _require_push(raw)
        return
    raw = client.request("GET", f"/repositories/{fork['repository_id']}")
    identity = repository_identity(raw, expected_id=fork["repository_id"])
    if (
        identity["repository"] != fork["repository"]
        or identity["owner_id"] != fork["owner_id"]
        or identity["default_branch"] == workspace["branch"]
        or raw["fork"] is not True
        or raw["archived"] is not False
        or raw["disabled"] is not False
        or not pull_repository_matches(
            raw["parent"], workspace["repository_id"], workspace["repository"], owner_id
        )
    ):
        raise DeliveryError(
            "Fork identity or direct upstream parent changed before follow-up."
        )
    _require_push(raw)


def _require_push(raw):
    permissions = raw.get("permissions")
    if not isinstance(permissions, dict) or permissions.get("push") is not True:
        raise DeliveryError(
            "GitHub task branch destination lacks verified push permission."
        )


def _pages(client, path, *, key=None):
    items = []
    total = None
    separator = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        raw = client.request(
            "GET", f"{path}{separator}per_page={PAGE_SIZE}&page={page}"
        )
        batch = raw
        if key is not None:
            count = raw["total_count"]
            if type(count) is not int or not 0 <= count <= MAX_PAGES * PAGE_SIZE:
                raise DeliveryError("GitHub feedback exceeds the bounded list size.")
            if total is not None and count != total:
                raise DeliveryError("GitHub feedback list changed during pagination.")
            total = count
            batch = raw[key]
        if not isinstance(batch, list) or len(batch) > PAGE_SIZE:
            raise DeliveryError("GitHub feedback list page is invalid.")
        items.extend(batch)
        if total is not None:
            if len(items) == total:
                return items
            if len(items) > total:
                raise DeliveryError("GitHub feedback page exceeds its reported total.")
        if len(batch) < PAGE_SIZE:
            if total is not None:
                raise DeliveryError("GitHub feedback list is incomplete.")
            return items
    raise DeliveryError("GitHub feedback exceeds the bounded pagination limit.")


def _excerpt(client, value):
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if len(value) > MAX_EXCERPT_SOURCE:
        # Drop the trailing partial line before inspecting any credential values.
        value = value[:MAX_EXCERPT_SOURCE].rpartition("\n")[0]
    value = unescape(value)
    value = re.sub(
        r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]",
        "",
        value,
    )
    token = getattr(client, "token", "")
    if isinstance(token, str) and token:
        value = value.replace(token, "[redacted]")
    value = re.sub(
        r"<!--.*?(?:-->|\Z)|^[ \t]*(?:`{3,}|~{3,}).*?(?:^[ \t]*(?:`{3,}|~{3,})[^\n]*|\Z)",
        "",
        value,
        flags=re.M | re.S,
    )
    value = re.sub(r"^[ \t]*(?:\$ |>>> | {4}|\t).*", "", value, flags=re.M)
    value = re.sub(
        r"`([^`\n]*)`",
        lambda match: match[1] if re.fullmatch(r"[\w./:-]+", match[1]) else "",
        value,
    )
    value = re.sub(
        r"(?i)(?:[a-z][a-z0-9+.-]{0,19})?://[^\s<>]+", "[link removed]", value
    )
    value = re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        "[redacted]",
        value,
        flags=re.S,
    )
    value = re.sub(
        r"""(?ix)
        (?<![\w-])['"]?
        (?=[\w-]{0,128}(?:password|secret|token|api[_-]?key|authorization|cookie))
        [\w-]{1,128}['"]?[ \t]*[:=][ \t]*
        (?:"[^"\n]*"?|'[^'\n]*'?|(?:(?:Bearer|Basic|Token)[ \t]+)?[^\s,;]+)
        """,
        "[redacted]",
        value,
    )
    value = re.sub(
        r"(?i)\b(?:gh[pousr]_\w+|github_pat_\w+|sk-[\w-]+|ya29\.[\w-]+|"
        r"eyJ[\w-]+\.[\w-]+\.[\w-]+|(?:Bearer|Basic)\s+[^\s,;]+)",
        "[redacted]",
        value,
    )
    return " ".join(value.split())[:MAX_EXCERPT]


def _event(kind, event_id, attempt, workspace, number, owner_id, metadata):
    return {
        "kind": kind,
        "id": event_id,
        "attempt": attempt,
        "digest": digest(
            {
                "kind": kind,
                "id": event_id,
                "attempt": attempt,
                "workspace": workspace,
                "pull_number": number,
                "owner_id": owner_id,
                "metadata": metadata,
            }
        ),
    }


def _review_events(
    client, workspace, number, owner_id, *, selected_id=None, allow_denied=False
):
    path = _pull_path(workspace, number)
    reviews = _pages(client, f"{path}/reviews")
    latest = {}
    seen = set()
    previous = None
    for review in reviews:
        identity = positive(review["id"])
        if identity in seen:
            raise DeliveryError("GitHub pull review list contains duplicate entries.")
        seen.add(identity)
        state = review["state"]
        if state == "PENDING":
            continue
        submitted = timestamp(review["submitted_at"])
        if (
            state not in REVIEW_STATES
            or review["pull_request_url"] != API_URL + path
            or previous is not None
            and submitted < previous
        ):
            raise DeliveryError("GitHub pull review is out of scope or out of order.")
        previous = submitted
        user = review["user"]
        if user is None:
            continue
        actor_id = positive(user["id"])
        latest[actor_id] = (submitted, identity, review)
    events = []
    permission_reads = 0
    for _, identity, review in sorted(latest.values(), reverse=True):
        if selected_id is not None and identity != selected_id:
            continue
        user = review["user"]
        if (
            review["state"] != "CHANGES_REQUESTED"
            or user["type"] != "User"
            or sha(review["commit_id"], git=True) != workspace["commit_sha"]
        ):
            continue
        body = text(review["body"], 65536, empty=True)
        excerpt = _excerpt(client, body)
        if not re.search(
            r"\w", excerpt.replace("[redacted]", "").replace("[link removed]", "")
        ):
            continue
        login = user["login"]
        if not isinstance(login, str) or LOGIN.fullmatch(login) is None:
            raise DeliveryError("GitHub pull reviewer identity is invalid.")
        if user["id"] == owner_id:
            if login.casefold() != workspace["repository"].split("/")[0].casefold():
                raise DeliveryError(
                    "GitHub pull reviewer differs from the upstream owner."
                )
        else:
            permission_reads += 1
            if permission_reads > MAX_PERMISSION_READS:
                raise DeliveryError(
                    "GitHub pull reviewer permission checks exceed their bound."
                )
            if not _can_review(
                client, workspace["repository"], user, allow_denied=allow_denied
            ):
                continue
        event = _event(
            "review",
            identity,
            1,
            workspace,
            number,
            owner_id,
            {
                "actor_id": user["id"],
                "body": body,
                "commit": review["commit_id"],
                "submitted_at": review["submitted_at"],
            },
        )
        events.append((event, f"GitHub review requested changes.\n{excerpt}"))
    return events


def _can_review(client, repository, user, *, allow_denied):
    try:
        permission = client.request(
            "GET", f"/repos/{repository}/collaborators/{user['login']}/permission"
        )
    except DeliveryRejected as exc:
        if allow_denied and exc.status in UNAVAILABLE:
            return False
        raise
    actor = permission["user"]
    if (
        positive(actor["id"]) != user["id"]
        or actor["login"] != user["login"]
        or actor["type"] != "User"
    ):
        raise DeliveryError(
            "GitHub collaborator permission has a different user identity."
        )
    return permission["permission"] in {"admin", "write"}


def _workflow_pull_matches(raw, workspace, number, head_id, head_repository):
    pulls = raw["pull_requests"]
    if not isinstance(pulls, list) or len(pulls) > PAGE_SIZE:
        raise DeliveryError("GitHub workflow pull request relationships are invalid.")
    matches = [
        pull
        for pull in pulls
        if positive(pull["number"]) == number
        and pull["url"] == API_URL + _pull_path(workspace, number)
    ]
    if len(matches) > 1:
        raise DeliveryError("GitHub workflow pull request relationship is ambiguous.")
    if not matches:
        return False
    pull = matches[0]
    positive(pull["id"])
    for key, ref, commit, repo_id, repo in (
        (
            "base",
            workspace["base_branch"],
            workspace["base_revision"],
            workspace["repository_id"],
            workspace["repository"],
        ),
        (
            "head",
            workspace["branch"],
            workspace["commit_sha"],
            head_id,
            head_repository,
        ),
    ):
        side = pull[key]
        if (
            side["ref"] != ref
            or sha(side["sha"], git=True) != commit
            or positive(side["repo"]["id"]) != repo_id
            or side["repo"]["url"] != f"{API_URL}/repos/{repo}"
        ):
            return False
    return True


def _workflow_events(client, workspace, number, owner_id):
    repository = workspace["repository"]
    head = workspace.get("fork", {**workspace, "owner_id": owner_id})
    head_id = head["repository_id"]
    head_repository = head["repository"]
    query = urlencode({"event": "pull_request", "head_sha": workspace["commit_sha"]})
    runs = _pages(
        client, f"/repos/{repository}/actions/runs?{query}", key="workflow_runs"
    )
    latest = {}
    seen = set()
    used_numbers = set()
    for run in runs:
        identity = positive(run["id"])
        workflow = positive(run["workflow_id"])
        sequence = positive(run["run_number"])
        positive(run["run_attempt"])
        if identity in seen or (workflow, sequence) in used_numbers:
            raise DeliveryError("GitHub workflow list contains duplicate entries.")
        seen.add(identity)
        used_numbers.add((workflow, sequence))
        if (
            run["event"] != "pull_request"
            or sha(run["head_sha"], git=True) != workspace["commit_sha"]
            or not pull_repository_matches(
                run["repository"], workspace["repository_id"], repository, owner_id
            )
        ):
            raise DeliveryError(
                "GitHub workflow list differs from the requested scope."
            )
        if run["head_branch"] != workspace["branch"] or not pull_repository_matches(
            run["head_repository"], head_id, head_repository, head["owner_id"]
        ):
            continue
        if workflow not in latest or sequence > latest[workflow]["run_number"]:
            latest[workflow] = run
    events = []
    for workflow, run in sorted(latest.items()):
        status = run["status"]
        conclusion = run["conclusion"]
        if status not in WORKFLOW_STATES or (
            status == "completed" and not isinstance(conclusion, str)
        ):
            raise DeliveryError("GitHub workflow status or conclusion is invalid.")
        if status != "completed" or conclusion != "failure":
            continue
        if not _workflow_pull_matches(run, workspace, number, head_id, head_repository):
            continue
        name = text(run["name"], 256)
        sequence, attempt = run["run_number"], run["run_attempt"]
        event = _event(
            "workflow",
            run["id"],
            attempt,
            workspace,
            number,
            owner_id,
            {
                "workflow_id": workflow,
                "run_number": sequence,
                "name": name,
                "conclusion": conclusion,
            },
        )
        label = _excerpt(client, name) or "GitHub Actions"
        events.append(
            (
                event,
                f"GitHub Actions workflow {label} failed on run {sequence}, attempt {attempt}.",
            )
        )
    return events


@feedback_response
def feedback_events(client, workspace, pull_number, owner_id):
    """Collect feedback only after the caller verifies the exact open PR and owner."""
    validate_workspace(workspace)
    positive(pull_number)
    positive(owner_id)
    args = (client, workspace, pull_number, owner_id)
    return _available_events(
        _review_events, *args, allow_denied=True
    ) + _available_events(_workflow_events, *args)


def _available_events(collect, *args, **kwargs):
    try:
        return collect(*args, **kwargs)
    except DeliveryRejected as exc:
        if exc.status not in UNAVAILABLE:
            raise
        return []


@feedback_response
def require_feedback(client, followup):
    """Recheck the pinned repository, PR and selected current feedback before use."""
    validate_followup(followup)
    workspace = followup["workspace"]
    number = followup["pull_number"]
    owner_id = followup["owner_id"]
    event = followup["event"]
    path = _pull_path(workspace, number)
    _verify_repositories(client, workspace, owner_id)
    exact_open_pull(client.request("GET", path), workspace, number, owner_id)
    if event["kind"] == "review":
        events = _review_events(
            client, workspace, number, owner_id, selected_id=event["id"]
        )
    else:
        events = _workflow_events(client, workspace, number, owner_id)
    for current, diagnostic in events:
        if current == event:
            _verify_repositories(client, workspace, owner_id)
            exact_open_pull(client.request("GET", path), workspace, number, owner_id)
            return diagnostic
    raise DeliveryError("GitHub follow-up feedback is no longer current.")
