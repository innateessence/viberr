"""Publish a protected private review through one app-authorized GitHub write."""

from hashlib import sha256

from .client import APIError, AmbiguousRequest, InvalidResponse, UnavailableError
from .context import repository_path
from .delivery import DeliveryError, DeliveryRejected, GitHubDeliveryClient
from .native_contract import (
    NativeContractError,
    identifier,
    positive,
    repository,
    sha,
    text,
)
from .native_github import NativeGitHub, pull_repository_matches


REQUEST_TIMEOUT = 3
REVIEW_PAGE_SIZE = 100
PULL_IDS = (
    "repository_id",
    "repository_owner_id",
    "number",
    "pull_id",
    "head_repository_id",
    "head_owner_id",
)


def frozen_pull(value, expected):
    if (
        not isinstance(value, dict)
        or set(value)
        != {*PULL_IDS, "head_ref", "head_sha", "base_ref", "base_sha", "draft"}
        or value != expected
        or value["draft"] is not False
    ):
        raise InvalidResponse("Review feedback does not match the frozen pull request.")
    for field in PULL_IDS:
        positive(value[field])
    for side in ("head", "base"):
        sha(value[f"{side}_sha"], git=True)
        text(value[f"{side}_ref"], 1024)
    if (
        value["repository_id"] == value["head_repository_id"]
        and value["repository_owner_id"] != value["head_owner_id"]
    ):
        raise InvalidResponse("Review feedback has inconsistent repository ownership.")
    return value


class ReviewFeedback:
    def __init__(self, prepared, snapshot):
        if not isinstance(prepared, dict):
            raise InvalidResponse("Review feedback preparation is invalid.")
        self.reconcile = prepared.get("status") == "reconcile"
        keys = {"status", "repository", "pull", "token", "digest"}
        if self.reconcile:
            keys.add("actor_id")
        if set(prepared) != keys or prepared["status"] not in ("ready", "reconcile"):
            raise InvalidResponse("Review feedback preparation is invalid.")
        self.repository = repository(prepared["repository"])
        if self.repository != repository_path(snapshot["repository_url"]).lstrip("/"):
            raise InvalidResponse("Review feedback repository does not match the run.")
        self.pull = frozen_pull(prepared["pull"], snapshot["review"])
        self.token = text(prepared["token"], 4096)
        if not self.token.isascii() or not self.token.isprintable():
            raise InvalidResponse(
                "Review feedback has an invalid repository credential."
            )
        self.digest = sha(prepared["digest"])
        self.actor_id = positive(prepared["actor_id"]) if self.reconcile else None
        self.reader = NativeGitHub(self.token, timeout=REQUEST_TIMEOUT, read_only=True)
        number = self.pull["number"]
        self.repo_path = f"/repos/{self.repository}"
        self.pull_url = f"https://github.com/{self.repository}/pull/{number}"
        self.reviews_path = f"{self.repo_path}/pulls/{number}/reviews"
        self.head = self.pull["head_sha"]
        self.marker = (
            f"<!-- viberr-review:{self.pull['repository_id']}:{number}:{self.head} -->"
        )
        self.legacy_marker = self.marker.replace("viberr-review:", "vibearr-review:")

    def preflight(self):
        try:
            self.actor_id = positive(self.reader.request("GET", "/user")["id"])
            raw = self.reader.request("GET", self.repo_path)
            if not self.repository_matches(raw):
                return "stale"
            if raw.get("archived") is not False or raw.get("disabled") is not False:
                return "unavailable"
            permissions = raw.get("permissions")
            if not isinstance(permissions, dict) or permissions.get("push") is not True:
                return "permission"
            if any(
                entry["user"]["id"] == self.actor_id
                and any(
                    marker in (entry["body"] or "").splitlines()
                    for marker in (self.marker, self.legacy_marker)
                )
                for entry in self.prior_reviews()
            ):
                return "duplicate"
            return self.pull_status(self.read_pull())
        except DeliveryRejected as exc:
            return "permission" if exc.status in (401, 403) else "unavailable"
        except (DeliveryError, KeyError, TypeError, NativeContractError):
            return "unavailable"

    def repository_matches(self, raw):
        name = repository(raw["full_name"])
        return (
            name.casefold() == self.repository.casefold()
            and pull_repository_matches(
                raw, self.pull["repository_id"], name, self.pull["repository_owner_id"]
            )
        )

    def read_pull(self):
        return self.reader.pull(self.repository, self.pull["number"])

    def pull_matches(self, raw):
        return (
            positive(raw["id"]) == self.pull["pull_id"]
            and positive(raw["number"]) == self.pull["number"]
            and self.repository_matches(raw["base"]["repo"])
        )

    def pull_status(self, raw):
        try:
            if (
                not self.pull_matches(raw)
                or raw["state"] != "open"
                or raw["locked"] is not False
                or raw["draft"] is not False
            ):
                return "stale"
            head = raw["head"]["repo"]
            head_name = repository(head["full_name"])
            same_name = head_name.casefold() == self.repository.casefold()
            same_id = self.pull["head_repository_id"] == self.pull["repository_id"]
            if same_name != same_id or not pull_repository_matches(
                head,
                self.pull["head_repository_id"],
                head_name,
                self.pull["head_owner_id"],
            ):
                return "stale"
            for side in ("head", "base"):
                if (raw[side]["ref"], raw[side]["sha"]) != (
                    self.pull[f"{side}_ref"],
                    self.pull[f"{side}_sha"],
                ):
                    return "stale"
            if positive(raw["user"]["id"]) == self.actor_id:
                return "permission"
        except (KeyError, TypeError, NativeContractError):
            return "stale"
        return None

    def prior_reviews(self):
        values = self.reader.request(
            "GET", f"{self.reviews_path}?per_page={REVIEW_PAGE_SIZE}"
        )
        # A full page cannot establish absence without another read.
        if not isinstance(values, list) or len(values) >= REVIEW_PAGE_SIZE:
            raise DeliveryError("GitHub review history is incomplete.")
        for entry in values:
            try:
                positive(entry["id"])
                positive(entry["user"]["id"])
                body = entry["body"]
                if body is not None and not isinstance(body, str):
                    raise TypeError
            except (KeyError, TypeError, NativeContractError):
                raise DeliveryError("GitHub review history is invalid.") from None
        return values

    def matches_body(self, body):
        if not isinstance(body, str):
            return False
        marker = self.marker
        if self.reconcile and body.endswith("\n" + self.legacy_marker):
            marker = self.legacy_marker
        if (
            not body.endswith("\n" + marker)
            or body.count(marker) != 1
            or not body.removesuffix(marker).strip()
            or self.token in body
        ):
            return False
        try:
            encoded = body.encode("utf-8")
        except UnicodeError:
            return False
        return len(encoded) <= 16384 and sha256(encoded).hexdigest() == self.digest

    def review_id(self, value):
        try:
            identity = positive(value["id"])
            if (
                positive(value["user"]["id"]) != self.actor_id
                or value["state"] != "COMMENTED"
                or value["commit_id"] != self.head
                or not self.matches_body(value["body"])
            ):
                return None
            if "html_url" in value:
                url = text(value["html_url"], 2048)
                expected = f"{self.pull_url}#pullrequestreview-{identity}"
                if not url.isascii() or url.casefold() != expected.casefold():
                    return None
        except (KeyError, TypeError, NativeContractError):
            return None
        return identity

    def lookup(self):
        try:
            if not self.pull_matches(self.read_pull()):
                return None
            matches = [
                identity
                for entry in self.prior_reviews()
                if (identity := self.review_id(entry)) is not None
            ]
        except (DeliveryError, KeyError, TypeError, NativeContractError):
            return None
        return matches[0] if len(matches) == 1 else None

    def publish(self, body, allowed, request):
        if not self.matches_body(body) or not allowed(refresh=True, unchanged=True):
            return "unknown", None
        try:
            if self.pull_status(self.read_pull()) is not None:
                return "unknown", None
        except DeliveryError:
            return "unknown", None
        confirmation = request("confirm", digest=self.digest, actor_id=self.actor_id)
        if confirmation == {"status": "done"}:
            return None, None
        if confirmation != {"status": "confirmed"}:
            raise InvalidResponse("Review feedback dispatch confirmation is invalid.")
        if not allowed():
            return "unknown", None
        writer = GitHubDeliveryClient(self.token, timeout=REQUEST_TIMEOUT)
        try:
            response = writer.request(
                "POST",
                self.reviews_path,
                {"body": body, "commit_id": self.head, "event": "COMMENT"},
            )
        except DeliveryRejected:
            return "rejected", None
        except DeliveryError:
            response = None
        identity = self.review_id(response)
        if identity is None and allowed():
            identity = self.lookup()
        return ("posted", identity) if identity is not None else ("unknown", None)


def publish_review(client, local, allowed):
    run = local["run"]
    snapshot = run.get("configuration_snapshot", {})
    if (
        run.get("state") != "completed"
        or run.get("native_outcome") != "reviewed"
        or not isinstance(snapshot, dict)
        or "feedback" not in snapshot
    ):
        return
    try:
        run_id = identifier(run["id"])
        proof = {
            "claim_token": identifier(local["item"]["claim_token"]),
            "finish_digest": sha(run["finish_digest"]),
        }
        path = f"/api/v1/runner/runs/{run_id}/feedback/"

        def request(action, **fields):
            return client.request(
                "POST",
                path,
                {**proof, "action": action, **fields},
                timeout=REQUEST_TIMEOUT,
            )

        granted = False

        def attempt():
            nonlocal granted
            prepared = request("prepare")
            if prepared == {"status": "done"}:
                return
            review = ReviewFeedback(prepared, snapshot)
            identity = None
            if review.reconcile:
                identity = review.lookup() if allowed() else None
                outcome = "posted" if identity is not None else "unknown"
            else:
                if granted:
                    raise InvalidResponse(
                        "Review feedback returned a second dispatch opportunity."
                    )
                outcome = review.preflight() if allowed() else "paused"
                if outcome is None and not allowed(refresh=True):
                    outcome = "paused"
                if outcome is None:
                    dispatch = request(
                        "dispatch", digest=review.digest, actor_id=review.actor_id
                    )
                    if dispatch == {"status": "done"}:
                        return
                    if (
                        not isinstance(dispatch, dict)
                        or set(dispatch) != {"status", "body"}
                        or dispatch["status"] != "send"
                    ):
                        raise InvalidResponse("Review feedback dispatch is invalid.")
                    granted = True
                    outcome, identity = review.publish(
                        dispatch["body"], allowed, request
                    )
                    if outcome is None:
                        return
            result = {"review_id": identity} if identity is not None else {}
            return {"outcome": outcome, **result}

        result = None
        for _ in range(2):
            try:
                # A verified result can be reported again without consulting GitHub.
                if result is None:
                    result = attempt()
                if result is not None and request("result", **result) != {
                    "status": "done"
                }:
                    raise InvalidResponse("Review feedback result is invalid.")
                return
            except (AmbiguousRequest, UnavailableError):
                continue
    except (APIError, DeliveryError, KeyError, TypeError, ValueError):
        # The app's dispatch and acknowledgement are durable across transport loss.
        return
