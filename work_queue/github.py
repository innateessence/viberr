import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from projects.validators import normalize_repository_url, validate_branch
from viberr_runner.issue_references import referenced_issues


class GitHubAPIError(Exception):
    def __init__(self, message, retry_at=None, *, rate_limited=False):
        super().__init__(message)
        self.retry_at = retry_at
        self.rate_limited = rate_limited


class GitHubRepositoryChanged(GitHubAPIError):
    pass


class GitHubResponseTooLarge(GitHubAPIError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_time(headers):
    now = datetime.now(timezone.utc)
    try:
        seconds = int(headers.get("Retry-After", 0))
        reset = int(headers.get("X-RateLimit-Reset", 0))
    except (TypeError, ValueError):
        return now + timedelta(minutes=1)
    return max(
        now + timedelta(seconds=min(86400, max(60, seconds))),
        datetime.fromtimestamp(
            max(0, min(reset, int(now.timestamp()) + 86400)), timezone.utc
        ),
    )


@sensitive_variables()
def _read_with_deadline(response, max_bytes, timeout, deadline):
    payload = bytearray()
    while len(payload) <= max_bytes:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        # urllib's HTTPResponse wraps the connected socket in a buffered reader.
        raw = getattr(getattr(response, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None:
            sock.settimeout(min(timeout, remaining))
        chunk = response.read1(min(64 * 1024, max_bytes + 1 - len(payload)))
        if monotonic() >= deadline:
            raise TimeoutError
        if not chunk:
            break
        payload.extend(chunk)
    return payload


@sensitive_variables()
def _secondary_rate_limit(response, timeout, deadline):
    if response is None:
        return False
    limit = 4096
    try:
        payload = (
            response.read(limit + 1)
            if deadline is None
            else _read_with_deadline(response, limit, timeout, deadline)
        )
        if len(payload) > limit:
            return False
        error = json.loads(payload)
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and "secondary rate limit" in message.casefold()


@sensitive_variables()
def github_read(
    path,
    token,
    etag="",
    *,
    max_bytes=16 * 1024 * 1024,
    timeout=30,
    deadline=None,
    diff=False,
):
    headers = {
        "Accept": (
            "application/vnd.github.diff" if diff else "application/vnd.github+json"
        ),
        "Authorization": f"Bearer {token}",
        "User-Agent": "viberr",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if etag:
        headers["If-None-Match"] = etag
    request = Request(f"https://api.github.com{path}", headers=headers)
    try:
        request_timeout = timeout
        if deadline is not None:
            request_timeout = min(timeout, deadline - monotonic())
            if request_timeout <= 0:
                raise TimeoutError
        with build_opener(NoRedirect()).open(
            request, timeout=request_timeout
        ) as response:
            payload = (
                response.read(max_bytes + 1)
                if deadline is None
                else _read_with_deadline(response, max_bytes, timeout, deadline)
            )
            if len(payload) > max_bytes:
                raise GitHubResponseTooLarge(
                    "GitHub source response exceeds the context limit."
                )
            result = payload.decode("utf-8") if diff else json.loads(payload)
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError
            return result, {
                key.lower(): value
                for key, value in dict(getattr(response, "headers", {})).items()
            }
    except HTTPError as exc:
        status = exc.code
        response_headers = exc.headers or {}
        try:
            if status == 304:
                return None, {"not_modified": "true"}
            rate_limited = status == 429 or (
                status == 403
                and (
                    response_headers.get("Retry-After") is not None
                    or response_headers.get("X-RateLimit-Remaining") == "0"
                    or _secondary_rate_limit(exc.fp, timeout, deadline)
                )
            )
        finally:
            exc.close()
        raise GitHubAPIError(
            f"GitHub returned HTTP {status}.",
            retry_time(response_headers),
            rate_limited=rate_limited,
        ) from None
    except (URLError, TimeoutError, OSError, HTTPException, ValueError, RecursionError):
        raise GitHubAPIError("Unable to read GitHub issues.") from None


def repository_metadata(repository_url, token, repository_id=None):
    path = urlsplit(normalize_repository_url(repository_url)).path.removesuffix(".git")
    endpoint = f"/repositories/{repository_id}" if repository_id else f"/repos{path}"
    data, _ = github_read(endpoint, token)
    try:
        owner = data["owner"]["id"]
        identity = data["id"]
        url = normalize_repository_url(data["html_url"])
        branch = data["default_branch"]
        if (
            type(owner) is not int
            or type(identity) is not int
            or not all(0 < value < 2**63 for value in (owner, identity))
        ):
            raise ValueError
        if (
            not isinstance(branch, str)
            or not branch
            or len(branch) > 200
            or len(url) > 500
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise GitHubAPIError("GitHub returned invalid repository metadata.") from None
    repository = {
        "repository_id": identity,
        "owner_id": owner,
        "repository_url": url,
        "default_branch": branch,
    }
    if data.get("private") is False and data.get("visibility") == "public":
        repository["public"] = True
    return repository


def repository_identity(repository):
    return {
        key: repository[key]
        for key in ("repository_id", "owner_id", "repository_url", "default_branch")
    }


@sensitive_variables()
def fetch_analysis_revision(repository, branch, *, token, now=None):
    branch = branch or repository["default_branch"]
    try:
        if not isinstance(branch, str) or not 0 < len(branch) <= 200:
            raise ValueError
        validate_branch(branch)
        encoded = quote(branch, safe="")
    except (ValueError, ValidationError):
        raise GitHubAPIError("Project analysis base branch is invalid.") from None
    repository_id = repository["repository_id"]
    payload, _ = github_read(f"/repositories/{repository_id}/branches/{encoded}", token)
    try:
        if payload["name"] != branch:
            raise ValueError
        _, sha = pull_revision({"ref": branch, "sha": payload["commit"]["sha"]})
    except (KeyError, TypeError, ValueError, ValidationError):
        raise GitHubAPIError(
            "GitHub returned invalid project analysis branch metadata."
        ) from None
    return {
        "repository_id": repository_id,
        "owner_id": repository["owner_id"],
        "branch": branch,
        "sha": sha,
        "day": (now or datetime.now(timezone.utc))
        .astimezone(timezone.utc)
        .date()
        .isoformat(),
    }


@sensitive_variables()
def repository_issues(
    repository_url, token, *, etags=None, before_page=None, competing_pulls=None
):
    path = urlsplit(normalize_repository_url(repository_url)).path.removesuffix(".git")
    page = 1
    while True:
        query = urlencode(
            {
                "state": "all",
                "sort": "created",
                "direction": "asc",
                "per_page": 100,
                "page": page,
            }
        )
        key = str(page)
        cached = (etags or {}).get(key, {})
        if before_page is not None:
            before_page()
        issues, headers = github_read(
            f"/repos{path}/issues?{query}", token, cached.get("etag", "")
        )
        not_modified = issues is None
        if not_modified:
            if "issues" not in cached:
                raise GitHubAPIError(
                    "GitHub returned an uncached conditional response."
                )
            issues = cached["issues"]
        if not isinstance(issues, list) or len(issues) > 100:
            raise GitHubAPIError("GitHub returned an invalid issue list.")
        has_next = (
            len(issues) == 100
            or 'rel="next"' in headers.get("link", "")
            or (not_modified and cached.get("has_next", False))
        )
        for issue in issues:
            if not isinstance(issue, dict):
                raise GitHubAPIError("GitHub returned an invalid issue.")
            if "pull_request" in issue:
                if competing_pulls is not None:
                    collect_pull_references(repository_url, issue, competing_pulls)
            else:
                yield issue_data(issue)
        if etags is not None:
            etags[key] = {
                "etag": headers.get("etag", cached.get("etag", "")),
                "issues": issues,
                "has_next": has_next,
            }
        if not has_next:
            return
        page += 1


def collect_pull_references(repository_url, pull, competing_pulls):
    if not isinstance(pull, dict) or pull.get("state") not in ("open", "closed"):
        raise GitHubAPIError("GitHub returned incomplete pull request evidence.")
    if pull["state"] == "closed":
        return
    number = pull.get("number")
    title = pull.get("title")
    body = pull.get("body")
    if (
        type(number) is not int
        or not 0 < number < 2**63
        or not isinstance(title, str)
        or "body" not in pull
        or (body is not None and not isinstance(body, str))
    ):
        raise GitHubAPIError("GitHub returned incomplete pull request evidence.")
    for issue_number in referenced_issues(repository_url, f"{title}\n{body or ''}"):
        competing_pulls.setdefault(issue_number, set()).add(number)


@sensitive_variables()
def open_pull_references(repository_url, token):
    references, _ = open_pulls(repository_url, token)
    return references


@sensitive_variables()
def open_pulls(repository_url, token, *, before_page=None, confirm_pages=False):
    def scan_references():
        refs = {}

        def observe(pull):
            collect_pull_references(repository_url, pull, refs)

        numbers, pages = scan_open_pulls(repository_url, token, before_page, observe)
        return refs, numbers, pages

    refs, numbers, pages = scan_references()
    if confirm_pages and pages > 1:
        confirmed_refs, confirmed_numbers, _ = scan_references()
        if refs != confirmed_refs or numbers != confirmed_numbers:
            raise GitHubAPIError("GitHub open pull requests changed during pagination.")
    return refs, numbers


@sensitive_variables()
def scan_open_pulls(repository_url, token, before_page, observe):
    path = urlsplit(normalize_repository_url(repository_url)).path.removesuffix(".git")
    numbers = set()
    for page in range(1, 11):
        if before_page is not None:
            before_page()
        pulls, headers = github_read(
            f"/repos{path}/pulls?state=open&sort=created&direction=asc&per_page=100&page={page}",
            token,
        )
        if not isinstance(pulls, list) or len(pulls) > 100:
            raise GitHubAPIError("GitHub returned an invalid pull request list.")
        for pull in pulls:
            if not isinstance(pull, dict) or pull.get("state") != "open":
                raise GitHubAPIError("GitHub returned inconsistent open pull requests.")
            number = pull.get("number")
            if type(number) is not int or not 0 < number < 2**63:
                raise GitHubAPIError(
                    "GitHub returned incomplete pull request evidence."
                )
            observe(pull)
            if number in numbers:
                raise GitHubAPIError("GitHub returned inconsistent open pull requests.")
            numbers.add(number)
        links = headers.get("link", "")
        if 'rel="next"' not in links and len(pulls) < 100:
            return numbers, page
    raise GitHubAPIError("Open pull requests exceed the pagination limit.")


def pull_revision(side):
    ref = side["ref"]
    sha = side["sha"]
    if not isinstance(ref, str) or not 0 < len(ref.encode("utf-8")) <= 1024:
        raise ValueError
    validate_branch(ref)
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError
    return ref, sha


def pull_data(pull, repository):
    try:
        base = pull["base"]
        head = pull["head"]
        base_repository = base["repo"]
        head_repository = head["repo"]
        repository_id = base_repository["id"]
        repository_owner_id = base_repository["owner"]["id"]
        number = pull["number"]
        pull_id = pull["id"]
        draft = pull["draft"]
        if (
            pull["state"] != "open"
            or type(draft) is not bool
            or not all(
                type(value) is int and 0 < value < 2**63
                for value in (repository_id, repository_owner_id, number, pull_id)
            )
        ):
            raise ValueError
        if (
            repository_id != repository["repository_id"]
            or repository_owner_id != repository["owner_id"]
        ):
            raise GitHubRepositoryChanged("Pull request repository authority changed.")
        base_ref, base_sha = pull_revision(base)
        if head_repository is None:
            return None
        head_repository_id = head_repository["id"]
        head_owner_id = head_repository["owner"]["id"]
        if not all(
            type(value) is int and 0 < value < 2**63
            for value in (head_repository_id, head_owner_id)
        ) or (
            head_repository_id == repository_id and head_owner_id != repository_owner_id
        ):
            raise ValueError
        head_ref, head_sha = pull_revision(head)
    except (KeyError, TypeError, ValueError, ValidationError):
        raise GitHubAPIError(
            "GitHub returned invalid pull request identity or revision."
        ) from None
    return {
        "repository_id": repository_id,
        "repository_owner_id": repository_owner_id,
        "number": number,
        "pull_id": pull_id,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "head_repository_id": head_repository_id,
        "head_owner_id": head_owner_id,
        "head_ref": head_ref,
        "head_sha": head_sha,
        "draft": draft,
    }


@sensitive_variables()
def review_pulls(repository, token, *, before_page):
    def scan_revisions():
        by_id = {}

        def observe(pull):
            revision = pull_data(pull, repository)
            pull_id = pull["id"]
            if pull_id in by_id:
                raise GitHubAPIError("GitHub returned inconsistent open pull requests.")
            by_id[pull_id] = (pull["number"], revision)

        _, pages = scan_open_pulls(
            repository["repository_url"], token, before_page, observe
        )
        return by_id, pages

    pulls, pages = scan_revisions()
    if pages > 1:
        confirmed, _ = scan_revisions()
        if pulls != confirmed:
            raise GitHubAPIError("GitHub open pull requests changed during pagination.")
    return [revision for _, revision in pulls.values() if revision is not None]


def issue_data(issue, *, require_assignees=False):
    number = issue.get("number")
    title = issue.get("title")
    body = issue.get("body")
    if body is None:
        body = ""
    state = issue.get("state")
    if type(number) is not int or not 0 < number < 2**63:
        raise GitHubAPIError("GitHub returned an invalid issue number.")
    if not isinstance(title, str) or not title.strip():
        raise GitHubAPIError("GitHub returned an invalid issue title.")
    if not isinstance(body, str) or state not in ("open", "closed"):
        raise GitHubAPIError("GitHub returned invalid issue content.")
    result = {"number": number, "title": title, "body": body, "state": state}
    try:
        identity = issue["id"]
        author = issue["user"]["id"]
        login = issue["user"]["login"]
        labels = [label["name"] for label in issue["labels"]]
        assignees = (
            issue["assignees"] if require_assignees else issue.get("assignees", [])
        )
        assignee = issue.get("assignee")
        if not isinstance(assignees, list):
            raise ValueError
        assigned_users = [*assignees, assignee] if assignee is not None else assignees
        if not all(
            isinstance(entry, dict)
            and type(entry.get("id")) is int
            and 0 < entry["id"] < 2**63
            for entry in assigned_users
        ):
            raise ValueError
        created = issue["created_at"]
        updated = issue["updated_at"]
        dates = [parse_datetime(value) for value in (created, updated)]
        if not all(date and date.utcoffset() is not None for date in dates):
            raise ValueError
        if not all(
            type(value) is int and 0 < value < 2**63 for value in (identity, author)
        ):
            raise ValueError
        if (
            not isinstance(login, str)
            or not 0 < len(login) <= 100
            or not all(isinstance(label, str) for label in labels)
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise GitHubAPIError(
            "GitHub returned incomplete issue identity or context."
        ) from None
    result.update(
        issue_id=identity,
        author_id=author,
        author_login=login,
        labels=labels,
        assigned=bool(assigned_users),
        created_at=created,
        updated_at=updated,
    )
    result["revision"] = issue_revision(result)
    result["revision_version"] = 2
    return result


def issue_revision(data):
    fields = {
        key: data[key]
        for key in ("number", "title", "body", "state", "issue_id", "author_id")
    }
    fields["assigned"] = data.get("assigned", False)
    fields["labels"] = sorted(set(data["labels"]))
    for key in ("created_at", "updated_at"):
        fields[key] = parse_datetime(data[key]).astimezone(timezone.utc).isoformat()
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def read_issue(project, number, token, *, repository=None):
    if not project.github_repository_id:
        raise GitHubAPIError("Repository identity has not been synchronized.")
    repository = repository or repository_metadata(
        project.repository_url, token, project.github_repository_id
    )
    if repository["repository_id"] != project.github_repository_id:
        raise GitHubAPIError("Repository identity changed.")
    path = urlsplit(repository["repository_url"]).path.removesuffix(".git")
    data, _ = github_read(f"/repos{path}/issues/{number}", token)
    if not isinstance(data, dict) or "pull_request" in data:
        raise GitHubAPIError("GitHub returned invalid issue context.")
    return issue_data(data, require_assignees=True)


def issue_comments(project, number, token, *, repository=None):
    repository = repository or repository_metadata(
        project.repository_url, token, project.github_repository_id
    )
    if repository["repository_id"] != project.github_repository_id:
        raise GitHubAPIError("Repository identity changed.")
    path = urlsplit(repository["repository_url"]).path.removesuffix(".git")
    comments = []
    for page in range(1, 11):
        data, _ = github_read(
            f"/repos{path}/issues/{number}/comments?per_page=100&page={page}", token
        )
        if not isinstance(data, list):
            raise GitHubAPIError("GitHub returned invalid comments.")
        for comment in data:
            try:
                entry = {
                    key: comment[key]
                    for key in ("id", "body", "created_at", "updated_at")
                }
                entry["author_id"] = comment["user"]["id"]
                if (
                    type(entry["id"]) is not int
                    or type(entry["author_id"]) is not int
                    or not isinstance(entry["body"], str)
                ):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise GitHubAPIError(
                    "GitHub returned incomplete comment context."
                ) from None
            comments.append(entry)
        if len(json.dumps(comments).encode()) > 4 * 1024 * 1024:
            raise GitHubAPIError("Issue comments exceed the context limit.")
        if len(data) < 100:
            return comments
    raise GitHubAPIError("Issue comments exceed the pagination limit.")
