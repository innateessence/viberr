"""File one app-authorized issue after checking the current upstream repository."""

import keyword
import re
from datetime import datetime, timezone
from unicodedata import normalize
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .client import APIError, AmbiguousRequest, InvalidResponse, UnavailableError
from .context import repository_path
from .delivery import DeliveryError, DeliveryRejected, GitHubDeliveryClient
from .finding_metadata import validate_analysis_identity, validate_analysis_path
from .native_contract import (
    NativeContractError,
    PUBLICATION_WINDOW,
    branch,
    digest,
    identifier,
    positive,
    repository,
    sha,
    text,
    timestamp,
)
from .native_github import NativeGitHub, pull_repository_matches
from .review_feedback import REQUEST_TIMEOUT


ISSUE_PAGE_SIZE = 50
ISSUE_PAGE_LIMIT = 6
ISSUE_SCOPE = {
    "state": "all",
    "sort": "created",
    "direction": "asc",
    "per_page": str(ISSUE_PAGE_SIZE),
}
ISSUE_QUERY = urlencode(ISSUE_SCOPE)
LINK = re.compile(r'\s*<([^<>]+)>;\s*rel="(first|prev|next|last)"\s*')
ERROR_WORDS = {
    "ZeroDivisionError": re.compile(
        r"\b(?:zero ?division(?: ?error)?|divid(?:e|ed|es|ing) by (?:zero|0)|"
        r"division by (?:zero|0)|(?:zero|0) (?:divisor|denominator)|"
        r"(?:divisor|denominator) (?:is |of )?(?:zero|0))\b"
    ),
    "IndexError": re.compile(
        r"\b(?:index ?error|(?:index|indices) (?:is |are )?out of (?:bounds|range)|"
        r"out of (?:bounds|range) (?:index|indices|access|lookup)|invalid index)\b"
    ),
}
FAILURE = re.compile(
    r"\b(?:crash\w*|fail(?:s|ed|ure|ing)?|error|exception|throw\w*|raise[sd]?|panic\w*)\b"
)
EMPTY_INPUT = re.compile(
    r"\b(?:empty|zero length|(?:no|zero) (?:inputs?|values?|samples?|items?|"
    r"elements?|data|ratings?|observations?|measurements?|entries|rows))\b"
)
EMPTY_CALL = re.compile(r"\(\s*(?:\[\s*\]|\(\s*\)|\{\s*\})\s*\)")
REPAIR = re.compile(r"\b(?:fix\w*|handl\w*|guard\w*|prevent\w*|avoid\w*)\b")
AVERAGE = {"avg", "average", "mean"}


class FilingPaused(DeliveryError):
    pass


def words(value):
    value = normalize("NFKC", value)
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value)
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def similar_issue(title, body, finding):
    original = title + "\n" + body
    sample = " " + words(original) + " "
    function = words(finding["function"])
    name = words(finding["path"].rsplit("/", 1)[-1].removesuffix(".py"))
    function_words = set(function.split())
    sample_words = set(sample.split())
    same_average = bool(function_words & AVERAGE and sample_words & AVERAGE)
    same_location = f" {name} " in sample or f" {function} " in sample or same_average
    if not same_location:
        return False
    return bool(
        ERROR_WORDS[finding["error"]].search(sample)
        or (EMPTY_INPUT.search(sample) or EMPTY_CALL.search(original))
        and (FAILURE.search(sample) or REPAIR.search(sample))
    )


class IssueFiling:
    def __init__(self, prepared, snapshot, allowed):
        if not isinstance(prepared, dict):
            raise InvalidResponse("Issue filing preparation is invalid.")
        self.reconcile = prepared.get("status") == "reconcile"
        keys = {"status", "repository", "analysis", "token", "digest", "fingerprint"}
        keys.add("actor_id" if self.reconcile else "match")
        if set(prepared) != keys or prepared["status"] not in ("ready", "reconcile"):
            raise InvalidResponse("Issue filing preparation is invalid.")
        self.repository = repository(prepared["repository"])
        self.analysis = validate_analysis_identity(prepared["analysis"])
        self.uses_default = snapshot["filing"]["uses_default_branch"]
        if (
            self.repository != repository_path(snapshot["repository_url"]).lstrip("/")
            or self.analysis != validate_analysis_identity(snapshot["analysis"])
            or type(self.uses_default) is not bool
        ):
            raise InvalidResponse("Issue filing does not match the frozen scan.")
        self.token = text(prepared["token"], 4096)
        if not self.token.isascii() or not self.token.isprintable():
            raise InvalidResponse("Issue filing has an invalid repository credential.")
        self.digest = sha(prepared["digest"])
        self.fingerprint = sha(prepared["fingerprint"])
        self.actor_id = positive(prepared["actor_id"]) if self.reconcile else None
        self.match = prepared.get("match")
        if not self.reconcile:
            if not isinstance(self.match, dict) or set(self.match) != {
                "path",
                "function",
                "error",
            }:
                raise InvalidResponse("Issue filing has an invalid finding identity.")
            path = validate_analysis_path(self.match["path"])
            function = text(self.match["function"], 64)
            error = self.match["error"]
            if (
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", function)
                or function.startswith("__")
                or keyword.iskeyword(function)
                or error not in ERROR_WORDS
                or digest(["crash", path, function, error]) != self.fingerprint
            ):
                raise InvalidResponse("Issue filing has an invalid finding identity.")
        self.allowed = allowed
        self.reader = NativeGitHub(self.token, timeout=REQUEST_TIMEOUT, read_only=True)
        self.repo_path = f"/repos/{self.repository}"
        self.issues_path = f"{self.repo_path}/issues"
        self.canonical_repository = self.repository
        self.marker = (
            f"<!-- viberr-issue:{self.analysis['repository_id']}:{self.fingerprint} -->"
        )
        self.legacy_marker = self.marker.replace("viberr-issue:", "vibearr-issue:")

    def read(self, path, **options):
        if not self.allowed():
            raise FilingPaused("Issue filing is paused.")
        return self.reader.request("GET", path, **options)

    def check_repository(self, *, posting):
        actor = positive(self.read("/user")["id"])
        if self.actor_id is not None and self.actor_id != actor:
            return "permission"
        raw = self.read(self.repo_path)
        name = repository(raw["full_name"])
        default_branch = branch(raw["default_branch"])
        if name.casefold() != self.repository.casefold() or not pull_repository_matches(
            raw, self.analysis["repository_id"], name, self.analysis["owner_id"]
        ):
            return "stale"
        if raw["html_url"] != f"https://github.com/{name}":
            return "unavailable"
        if posting:
            if self.uses_default and default_branch != self.analysis["branch"]:
                return "stale"
            if (
                raw.get("archived") is not False
                or raw.get("disabled") is not False
                or raw.get("has_issues") is not True
            ):
                return "unavailable"
            permissions = raw.get("permissions")
            if not isinstance(permissions, dict) or permissions.get("push") is not True:
                return "permission"
        self.actor_id = actor
        self.canonical_repository = name
        return None

    def check_branch(self):
        branch = self.analysis["branch"]
        raw = self.read(f"{self.repo_path}/branches/{quote(branch, safe='')}")
        commit = sha(raw["commit"]["sha"], git=True)
        if raw["name"] != branch or commit != self.analysis["sha"]:
            return "stale"
        return None

    def page_links(self, headers, page):
        links = {}
        expected_scope = {name: [value] for name, value in ISSUE_SCOPE.items()}
        if not isinstance(headers, tuple) or len(headers) > 4:
            raise DeliveryError("GitHub issue pagination is invalid.")
        for header in headers:
            for link in text(header, 4096).split(","):
                match = LINK.fullmatch(link)
                if not match:
                    raise DeliveryError("GitHub issue pagination is invalid.")
                url, relation = match.groups()
                target = urlsplit(url)
                query = parse_qs(target.query, keep_blank_values=True, max_num_fields=5)
                number = query.pop("page", ["1"])
                if (
                    relation in links
                    or target.scheme != "https"
                    or target.netloc != "api.github.com"
                    or target.fragment
                    or query != expected_scope
                    or target.path.casefold()
                    not in {
                        self.issues_path.casefold(),
                        f"/repositories/{self.analysis['repository_id']}/issues",
                    }
                    or len(number) != 1
                    or re.fullmatch(r"[1-9][0-9]{0,8}", number[0]) is None
                ):
                    raise DeliveryError("GitHub issue pagination is invalid.")
                links[relation] = int(number[0])
        if (
            links.get("first", 1) != 1
            or "prev" in links
            and (page == 1 or links["prev"] != page - 1)
            or links.get("next", page + 1) != page + 1
            or "last" in links
            and links["last"] < page + int("next" in links)
            or "last" in links
            and "next" not in links
            and links["last"] != page
        ):
            raise DeliveryError("GitHub issue pagination is incomplete.")
        return links

    def entry(self, raw):
        identity, number = positive(raw["id"]), positive(raw["number"])
        repo = self.canonical_repository
        is_pull = "pull_request" in raw
        section = "pull" if is_pull else "issues"
        state = raw["state"]
        if (
            raw["repository_url"] != f"https://api.github.com/repos/{repo}"
            or raw["html_url"] != f"https://github.com/{repo}/{section}/{number}"
            or state not in ("open", "closed")
            or is_pull
            and not isinstance(raw["pull_request"], dict)
        ):
            raise DeliveryError("GitHub issue history contains an invalid identity.")
        user = raw["user"]
        actor = None if user is None else positive(user["id"])
        title = text(raw["title"], 256)
        body = "" if raw["body"] is None else text(raw["body"], 65536, empty=True)
        return identity, number, is_pull, state, actor, title, body

    def history(self):
        identities, numbers = set(), set()
        promised_last = None
        promised_next = False
        end_probe = False
        for page in range(1, ISSUE_PAGE_LIMIT + 1):
            values, headers = self.read(
                f"{self.issues_path}?{ISSUE_QUERY}&page={page}",
                include_pagination=True,
            )
            links = self.page_links(headers, page)
            has_next = "next" in links
            last = links.get("last")
            if (
                not isinstance(values, list)
                or len(values) > ISSUE_PAGE_SIZE
                or end_probe
                and bool(values)
                or has_next
                and len(values) != ISSUE_PAGE_SIZE
                or promised_next
                and not values
                or last is not None
                and last > ISSUE_PAGE_LIMIT
                or promised_last is not None
                and (
                    last is not None
                    and last != promised_last
                    or has_next != (page < promised_last)
                )
            ):
                raise DeliveryError("GitHub issue history is incomplete.")
            for raw in values:
                entry = self.entry(raw)
                identity, number = entry[:2]
                if identity in identities or number in numbers:
                    raise DeliveryError(
                        "GitHub issue history changed during pagination."
                    )
                identities.add(identity)
                numbers.add(number)
                yield entry
            if not has_next and (
                len(values) < ISSUE_PAGE_SIZE or last == page or promised_last == page
            ):
                return
            if last is not None:
                promised_last = last
            promised_next = has_next
            end_probe = not has_next
        raise DeliveryError("GitHub issue history exceeds the pagination limit.")

    def preflight(self, *, refresh_repository=False):
        try:
            reason = self.check_repository(posting=True)
            if reason:
                return reason
            for _, _, is_pull, state, _, title, body in self.history():
                if is_pull and state != "open":
                    continue
                if (
                    self.marker in title
                    or self.marker in body
                    or self.legacy_marker in title
                    or self.legacy_marker in body
                    or similar_issue(title, body, self.match)
                ):
                    return "duplicate"
            if refresh_repository:
                reason = self.check_repository(posting=True)
                if reason:
                    return reason
            return self.check_branch()
        except FilingPaused:
            return "paused"
        except DeliveryRejected as exc:
            return "permission" if exc.status in (401, 403) else "unavailable"
        except (DeliveryError, KeyError, TypeError, ValueError):
            return "unavailable"

    def valid_publication(self, title, body):
        try:
            title = text(title, 256)
            body = text(body, 8192)
            marker = self.marker
            if self.reconcile and body.endswith("\n" + self.legacy_marker):
                marker = self.legacy_marker
            return (
                title.isprintable()
                and body.endswith("\n" + marker)
                and body.count(marker) == 1
                and body.removesuffix(marker).strip()
                and marker not in title
                and self.token not in title
                and self.token not in body
                and digest({"title": title, "body": body}) == self.digest
            )
        except NativeContractError:
            return False

    def delivery_number(self, entry):
        _, number, is_pull, _, actor, title, body = entry
        if (
            not is_pull
            and actor == self.actor_id
            and self.valid_publication(title, body)
        ):
            return number
        return None

    def lookup(self):
        try:
            if self.check_repository(posting=False):
                return None
            matches = [
                number
                for entry in self.history()
                if (number := self.delivery_number(entry)) is not None
            ]
            return matches[0] if len(matches) == 1 else None
        except (DeliveryError, KeyError, TypeError, ValueError):
            return None

    def publish(self, title, body, request):
        if (
            not self.valid_publication(title, body)
            or not self.allowed(refresh=True, unchanged=True)
            or self.preflight(refresh_repository=True)
        ):
            return "unknown", None
        proof = {"digest": self.digest, "actor_id": self.actor_id}
        confirmation = request("confirm", **proof)
        if confirmation == {"status": "done"}:
            return None, None
        if confirmation != {"status": "confirmed"}:
            raise AmbiguousRequest("Issue filing dispatch confirmation is invalid.")
        if not self.allowed():
            return "unknown", None
        writer = GitHubDeliveryClient(self.token, timeout=REQUEST_TIMEOUT)
        try:
            response = writer.request(
                "POST", self.issues_path, {"title": title, "body": body}
            )
            number = self.delivery_number(self.entry(response))
        except DeliveryRejected as exc:
            if 400 <= exc.status < 500 and exc.status != 408:
                return "rejected", None
            number = None
        except (DeliveryError, KeyError, TypeError, ValueError):
            number = None
        if number is None:
            number = self.lookup()
        return ("posted", number) if number is not None else ("unknown", None)


def publish_issue(client, local, allowed):
    """Return false while result reconciliation can still be retried."""
    run = local["run"]
    snapshot = run.get("configuration_snapshot", {})
    if (
        run.get("state") != "completed"
        or run.get("result_status") != "succeeded"
        or run.get("native_outcome") != "analyzed"
        or not isinstance(snapshot, dict)
        or snapshot.get("execution_kind") != "native"
        or not snapshot.get("filing")
    ):
        return True
    try:
        run_id = identifier(run["id"])
        proof = {
            "claim_token": identifier(local["item"]["claim_token"]),
            "finish_digest": sha(run["finish_digest"]),
        }
        path = f"/api/v1/runner/runs/{run_id}/analysis/filing/"

        def request(action, **fields):
            return client.request(
                "POST",
                path,
                {**proof, "action": action, **fields},
                timeout=REQUEST_TIMEOUT,
            )

        dispatch_requested = False

        def attempt():
            nonlocal dispatch_requested
            prepared = request("prepare")
            if prepared == {"status": "done"}:
                return None
            issue = IssueFiling(prepared, snapshot, allowed)
            number = None
            if issue.reconcile:
                number = issue.lookup()
                outcome = "posted" if number is not None else "unknown"
            else:
                outcome = "unavailable" if dispatch_requested else issue.preflight()
                if outcome is None and not allowed(refresh=True):
                    outcome = "paused"
                if outcome is None:
                    dispatch_requested = True
                    dispatch = request(
                        "dispatch", digest=issue.digest, actor_id=issue.actor_id
                    )
                    if dispatch == {"status": "done"}:
                        return None
                    if (
                        not isinstance(dispatch, dict)
                        or set(dispatch) != {"status", "title", "body"}
                        or dispatch["status"] != "send"
                    ):
                        raise AmbiguousRequest(
                            "Issue filing dispatch response is invalid."
                        )
                    outcome, number = issue.publish(
                        dispatch["title"], dispatch["body"], request
                    )
                    if outcome is None:
                        return None
            identity = {"issue_number": number} if number is not None else {}
            return {"outcome": outcome, **identity}

        result = None
        for _ in range(2):
            try:
                if result is None:
                    result = attempt()
                if result is not None and request("result", **result) != {
                    "status": "done"
                }:
                    raise AmbiguousRequest("Issue filing result response is invalid.")
                return True
            except (AmbiguousRequest, UnavailableError):
                continue
        finished = timestamp(run.get("finished_at"))
        now = datetime.now(timezone.utc)
        return not (now - PUBLICATION_WINDOW <= finished <= now)
    except (
        APIError,
        DeliveryError,
        KeyError,
        TypeError,
        ValueError,
    ):
        # Dispatch evidence in the app fences any later attempt.
        return True
