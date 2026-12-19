from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest
from urllib.parse import parse_qs, urlsplit

from vibearr_runner.controller import ControllerStopped
from vibearr_runner.delivery import DeliveryError, DeliveryRejected
from vibearr_runner.followup import (
    API_URL,
    MAX_EXCERPT,
    MAX_PAGES,
    MAX_PERMISSION_READS,
    PAGE_SIZE,
    feedback_events,
    require_feedback,
    validate_followup,
)
from vibearr_runner.native_github import NativeGitHub
from vibearr_runner.native_reads import NativeReadExhausted, NativeReadWait

ORIGINAL_RUN = "11111111-0000-0000-0000-000000000000"
BASE = "a" * 40
HEAD = "b" * 40
TREE = "c" * 40
OTHER = "d" * 40
PULL = "/repos/owner/project/pulls/42"
REVIEW_LIST = PULL + "/reviews"
WORKFLOW_LIST = "/repos/owner/project/actions/runs"
PERMISSION = "/repos/owner/project/collaborators/maintainer/permission"


def github_repository(identity, name, owner, *, parent=None):
    owner_login = name.split("/")[0]
    value = {
        "id": identity,
        "name": name.split("/")[1],
        "full_name": name,
        "owner": {"id": owner, "login": owner_login, "type": "User"},
        "html_url": f"https://github.com/{name}",
        "url": f"{API_URL}/repos/{name}",
        "default_branch": "main",
        "archived": False,
        "disabled": False,
        "permissions": {"push": True},
        "fork": parent is not None,
    }
    if parent is not None:
        value["parent"] = parent
    return value


def review(
    identity=11,
    *,
    reviewer=None,
    state="CHANGES_REQUESTED",
    commit=HEAD,
    body="Cover the empty result.",
):
    submitted_at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(
        seconds=identity
    )
    return {
        "id": identity,
        "user": reviewer or {"id": 7, "login": "owner", "type": "User"},
        "body": body,
        "commit_id": commit,
        "state": state,
        "html_url": f"https://github.com/owner/project/pull/42#pullrequestreview-{identity}",
        "pull_request_url": API_URL + PULL,
        "submitted_at": submitted_at.isoformat() if state != "PENDING" else None,
        "author_association": "OWNER",
    }


class Provider(NativeGitHub):
    def __init__(self, fork=False):
        super().__init__("current-credential-material", read_only=True)
        self.workspace = {
            "repository_id": 17,
            "repository": "owner/project",
            "branch": "task/1",
            "base_branch": "main",
            "base_revision": BASE,
            "commit_sha": HEAD,
            "tree_sha": TREE,
        }
        self.upstream = github_repository(17, "owner/project", 7)
        self.head = self.upstream
        if fork:
            self.upstream["permissions"]["push"] = False
            self.head = github_repository(22, "worker/project", 8, parent=self.upstream)
            self.workspace["fork"] = {
                "repository_id": 22,
                "repository": "worker/project",
                "owner_id": 8,
            }
        self.raw_pull = {
            "id": 22140,
            "number": 42,
            "url": API_URL + PULL,
            "html_url": "https://github.com/owner/project/pull/42",
            "state": "open",
            "draft": False,
            "merged": False,
            "base": {"ref": "main", "sha": BASE, "repo": self.upstream},
            "head": {"ref": "task/1", "sha": HEAD, "repo": self.head},
        }
        self.reviews = [review()]
        self.runs = [self.workflow()]
        self.permission = {
            "permission": "write",
            "role_name": "maintain",
            "user": {"id": 123, "login": "maintainer", "type": "User"},
        }
        self.permissions = {}
        self.errors = {}
        self.requests = []
        self.repository_reads = {}
        self.final_repositories = {}
        self.pull_reads = 0
        self.final_pull = None
        self.reported_count = None

    def workflow(self, identity=20, sequence=14, attempt=1, **overrides):
        pull = {key: self.raw_pull[key] for key in ("id", "number", "url")}
        for ref in ("base", "head"):
            side = self.raw_pull[ref]
            pull[ref] = {
                "ref": side["ref"],
                "sha": side["sha"],
                "repo": {key: side["repo"][key] for key in ("id", "url", "name")},
            }
        return {
            "id": identity,
            "name": "Tests",
            "workflow_id": 81,
            "run_number": sequence,
            "run_attempt": attempt,
            "event": "pull_request",
            "head_branch": "task/1",
            "head_sha": HEAD,
            "repository": self.upstream,
            "head_repository": self.head,
            "status": "completed",
            "conclusion": "failure",
            "pull_requests": [pull],
            **overrides,
        }

    def request(self, method, path, payload=None):
        self.requests.append((method, path))
        if method != "GET" or payload is not None:
            raise AssertionError("Feedback attempted a provider write.")
        url = urlsplit(path)
        if url.path in self.errors:
            raise self.errors[url.path]
        if path == "/repositories/17" or (
            path == "/repositories/22" and "fork" in self.workspace
        ):
            return self.read_repository(path)
        if path == PULL:
            self.pull_reads += 1
            if self.pull_reads == 2 and self.final_pull is not None:
                return deepcopy(self.final_pull)
            return deepcopy(self.raw_pull)
        if path == PERMISSION:
            return deepcopy(self.permission)
        if path in self.permissions:
            return deepcopy(self.permissions[path])
        if url.path in {REVIEW_LIST, WORKFLOW_LIST}:
            query = parse_qs(url.query)
            limit, page = int(query["per_page"][0]), int(query["page"][0])
            values = self.reviews if url.path == REVIEW_LIST else self.runs
            result = deepcopy(values[(page - 1) * limit : page * limit])
            if url.path == REVIEW_LIST:
                return result
            if query["event"] != ["pull_request"] or query["head_sha"] != [HEAD]:
                raise AssertionError("Workflow lookup omitted its exact-head scope.")
            count = (
                self.reported_count if self.reported_count is not None else len(values)
            )
            return {"total_count": count, "workflow_runs": result}
        raise AssertionError(f"Unexpected feedback endpoint {path}")

    def read_repository(self, path):
        reads = self.repository_reads.get(path, 0) + 1
        self.repository_reads[path] = reads
        if reads == 2 and path in self.final_repositories:
            return deepcopy(self.final_repositories[path])
        return deepcopy(self.upstream if path == "/repositories/17" else self.head)

    def feedback(self):
        return feedback_events(self, self.workspace, 42, 7)

    def followup(self, kind):
        event = next(event for event, _ in self.feedback() if event["kind"] == kind)
        return {
            "run_id": ORIGINAL_RUN,
            "workspace": deepcopy(self.workspace),
            "pull_number": 42,
            "owner_id": 7,
            "event": event,
        }


class FollowupTest(unittest.TestCase):
    def test_exact_current_feedback_on_owned_same_repository_and_fork_pulls(self):
        for fork in (False, True):
            for kind in ("review", "workflow"):
                with self.subTest(fork=fork, kind=kind):
                    provider = Provider(fork)
                    events = provider.feedback()
                    self.assertEqual(
                        [event["kind"] for event, _ in events], ["review", "workflow"]
                    )
                    value = provider.followup(kind)
                    diagnostic = require_feedback(provider, value)
                    self.assertEqual(
                        diagnostic,
                        dict(
                            (event["kind"], diagnostic) for event, diagnostic in events
                        )[kind],
                    )
                    self.assertEqual(provider.pull_reads, 2)
                    self.assertEqual(
                        [
                            path
                            for method, path in provider.requests
                            if path == "/repositories/17"
                        ],
                        ["/repositories/17"] * 2,
                    )
                    if fork:
                        self.assertEqual(
                            sum(
                                path == "/repositories/22"
                                for _, path in provider.requests
                            ),
                            2,
                        )
                    self.assertTrue(
                        all(method == "GET" for method, _ in provider.requests)
                    )

    def test_rejects_moved_repositories_or_direct_parent(self):
        for location, field, value in (
            ("upstream", "id", 99),
            ("upstream", "owner", {"id": 99}),
            ("upstream", "full_name", "new-owner/project"),
            ("upstream", "default_branch", "task/1"),
            ("head", "id", 99),
            ("head", "owner", {"id": 99}),
            ("head", "parent", {"id": 99, "full_name": "other/project"}),
            ("head", "fork", False),
            ("head", "archived", True),
            ("head", "default_branch", "task/1"),
        ):
            with self.subTest(location=location, field=field):
                provider = Provider(fork=True)
                followup = provider.followup("review")
                getattr(provider, location)[field] = value
                with self.assertRaises(DeliveryError):
                    require_feedback(provider, followup)

    def test_destination_push_permission_is_required_initially_and_after_feedback(self):
        for fork in (False, True):
            for changed_after_feedback in (False, True):
                for permissions in ({"push": False}, {"push": 1}, {}):
                    with self.subTest(
                        fork=fork, final=changed_after_feedback, permissions=permissions
                    ):
                        provider = Provider(fork=fork)
                        followup = provider.followup("review")
                        if changed_after_feedback:
                            path = f"/repositories/{provider.head['id']}"
                            provider.final_repositories[path] = {
                                **provider.head,
                                "permissions": permissions,
                            }
                        else:
                            provider.head["permissions"] = permissions
                        with self.assertRaisesRegex(DeliveryError, "push permission"):
                            require_feedback(provider, followup)
                        self.assertEqual(
                            provider.pull_reads, 1 if changed_after_feedback else 0
                        )

    def test_rejects_wrong_exact_pull_or_a_change_during_feedback(self):
        for field, value in (
            ("state", "closed"),
            ("draft", True),
            ("merged", True),
            ("draft", None),
            ("number", 43),
            ("url", API_URL + "/repos/other/project/pulls/42"),
            ("html_url", "https://github.com/other/project/pull/42"),
            ("base.sha", OTHER),
            ("base.ref", "renamed"),
            ("head.sha", OTHER),
            ("head.ref", "renamed"),
            ("head.repo.owner.id", 99),
        ):
            with self.subTest(field=field):
                provider = Provider()
                followup = provider.followup("review")
                provider.final_pull = deepcopy(provider.raw_pull)
                target = provider.final_pull
                *keys, key = field.split(".")
                for part in keys:
                    target = target[part]
                target[key] = value
                with self.assertRaises(DeliveryError):
                    require_feedback(provider, followup)

    def test_formal_review_supersession_and_current_commit(self):
        for state, commit in (
            ("DISMISSED", HEAD),
            ("APPROVED", HEAD),
            ("COMMENTED", HEAD),
            ("CHANGES_REQUESTED", OTHER),
        ):
            with self.subTest(state=state, commit=commit):
                provider = Provider()
                followup = provider.followup("review")
                provider.reviews.append(review(12, state=state, commit=commit))
                self.assertEqual(
                    [event["kind"] for event, _ in provider.feedback()], ["workflow"]
                )
                with self.assertRaises(DeliveryError):
                    require_feedback(provider, followup)
        provider = Provider()
        provider.reviews.append(review(12, state="PENDING"))
        self.assertIn(
            "Cover the empty result.",
            require_feedback(provider, provider.followup("review")),
        )

    def test_edited_review_retains_dedupe_identity_and_invalidates_previous_digest(
        self,
    ):
        provider = Provider()
        previous = provider.followup("review")
        provider.reviews[0]["body"] = "Also cover missing headers."
        updated = provider.followup("review")
        self.assertEqual(
            {key: updated["event"][key] for key in ("kind", "id", "attempt")},
            {"kind": "review", "id": 11, "attempt": 1},
        )
        self.assertNotEqual(updated["event"]["digest"], previous["event"]["digest"])
        with self.assertRaises(DeliveryError):
            require_feedback(provider, previous)
        self.assertIn("missing headers", require_feedback(provider, updated))

    def test_reviewer_must_be_human_and_have_current_write_permission(self):
        provider = Provider()
        provider.reviews = [
            review(reviewer={"id": 123, "login": "maintainer", "type": "User"}),
            review(12, reviewer={"id": 7, "login": "owner", "type": "Bot"}),
        ]
        previous = provider.followup("review")
        self.assertIn("Cover the empty result.", require_feedback(provider, previous))
        provider.permission["permission"] = "read"
        self.assertEqual(
            [event["kind"] for event, _ in provider.feedback()], ["workflow"]
        )
        with self.assertRaises(DeliveryError):
            require_feedback(provider, previous)
        provider.permission["user"]["id"] = 321
        with self.assertRaises(DeliveryError):
            require_feedback(provider, previous)
        provider.errors[PERMISSION] = DeliveryRejected(404)
        with self.assertRaises(DeliveryRejected):
            require_feedback(provider, previous)

    def test_incomplete_review_order_scope_and_list_budget_fail_closed(self):
        for reviews in (
            [review(12), review(11)],
            [review(), review()],
            [
                {
                    **review(),
                    "pull_request_url": API_URL + "/repos/owner/project/pulls/9",
                }
            ],
            [
                review(index, state="APPROVED")
                for index in range(1, MAX_PAGES * PAGE_SIZE + 1)
            ],
        ):
            with self.subTest(size=len(reviews)):
                provider = Provider()
                provider.reviews = reviews
                with self.assertRaises(DeliveryError):
                    provider.feedback()

    def test_limits_reviewer_permission_lookups(self):
        provider = Provider()
        provider.reviews = []
        for index in range(1, MAX_PERMISSION_READS + 2):
            login = f"maintainer-{index}"
            reviewer = {"id": 900 + index, "login": login, "type": "User"}
            provider.reviews.append(review(index, reviewer=reviewer))
            path = f"/repos/owner/project/collaborators/{login}/permission"
            provider.permissions[path] = {"user": reviewer, "permission": "write"}
        with self.assertRaisesRegex(DeliveryError, "permission checks exceed"):
            provider.feedback()
        self.assertEqual(
            sum(path in provider.permissions for _, path in provider.requests),
            MAX_PERMISSION_READS,
        )

    def test_resolves_newer_review_from_a_later_page(self):
        provider = Provider()
        provider.reviews = [review(index) for index in range(1, PAGE_SIZE + 1)]
        provider.reviews.append(review(PAGE_SIZE + 1, state="APPROVED"))
        self.assertEqual(
            [event["kind"] for event, _ in provider.feedback()], ["workflow"]
        )

    def test_current_workflow_attempt_supersedes_a_failed_attempt(self):
        provider = Provider()
        previous = provider.followup("workflow")
        provider.runs = [provider.workflow(attempt=2)]
        latest = provider.followup("workflow")
        self.assertEqual(latest["event"]["id"], previous["event"]["id"])
        self.assertEqual(latest["event"]["attempt"], 2)
        with self.assertRaises(DeliveryError):
            require_feedback(provider, previous)
        self.assertIn("attempt 2", require_feedback(provider, latest))
        for status, conclusion in (("in_progress", None), ("completed", "success")):
            with self.subTest(status=status, conclusion=conclusion):
                provider.runs = [
                    provider.workflow(),
                    provider.workflow(21, 15, status=status, conclusion=conclusion),
                ]
                with self.assertRaises(DeliveryError):
                    require_feedback(provider, previous)

    def test_workflow_requires_verified_upstream_fork_and_pr_relationship(self):
        for field, value in (
            ("event", "push"),
            ("repository", github_repository(17, "transferred/project", 7)),
            ("head_repository", github_repository(22, "worker/project", 99)),
            ("head_branch", "other"),
            ("head_sha", OTHER),
            ("pull_requests", []),
            ("pull_requests.0.url", API_URL + "/repos/other/project/pulls/42"),
            ("pull_requests.0.number", 9),
            ("pull_requests.0.base.sha", OTHER),
            ("pull_requests.0.head.sha", OTHER),
            ("pull_requests.0.head.repo.id", 17),
        ):
            with self.subTest(field=field):
                provider = Provider(fork=True)
                followup = provider.followup("workflow")
                target = provider.runs[0]
                *keys, key = field.split(".")
                for part in keys:
                    target = target[int(part) if part.isnumeric() else part]
                target[key] = value
                with self.assertRaises(DeliveryError):
                    require_feedback(provider, followup)

    def test_newer_unbound_workflow_does_not_revive_older_failure(self):
        provider = Provider()
        followup = provider.followup("workflow")
        provider.runs.insert(0, provider.workflow(19, 15, pull_requests=[]))
        with self.assertRaises(DeliveryError):
            require_feedback(provider, followup)

    def test_incomplete_actions_list_and_permission_errors_fail_closed(self):
        provider = Provider()
        previous = provider.followup("workflow")
        provider.reported_count = 2
        with self.assertRaisesRegex(DeliveryError, "incomplete"):
            require_feedback(provider, previous)
        with self.assertRaisesRegex(DeliveryError, "incomplete"):
            provider.feedback()
        provider.errors[WORKFLOW_LIST] = DeliveryRejected(403)
        self.assertEqual(
            [event["kind"] for event, _ in provider.feedback()], ["review"]
        )
        with self.assertRaises(DeliveryRejected):
            require_feedback(provider, previous)

    def test_review_list_denial_preserves_independent_workflow(self):
        provider = Provider()
        review_event = provider.followup("review")
        for status in (403, 404):
            with self.subTest(status=status):
                provider.errors[REVIEW_LIST] = DeliveryRejected(status)
                self.assertEqual(
                    [event["kind"] for event, _ in provider.feedback()], ["workflow"]
                )
                with self.assertRaises(DeliveryRejected):
                    require_feedback(provider, review_event)
        provider.errors[REVIEW_LIST] = DeliveryRejected(401)
        with self.assertRaises(DeliveryRejected):
            provider.feedback()

    def test_denied_collaborator_is_excluded_while_proven_sources_remain(self):
        provider = Provider()
        provider.reviews = [
            review(reviewer={"id": 123, "login": "maintainer", "type": "User"})
        ]
        collaborator_event = provider.followup("review")
        provider.errors[PERMISSION] = DeliveryRejected(404)
        self.assertEqual(
            [event["kind"] for event, _ in provider.feedback()], ["workflow"]
        )
        with self.assertRaises(DeliveryRejected):
            require_feedback(provider, collaborator_event)
        provider.reviews.append(review(12))
        self.assertEqual(
            [event["kind"] for event, _ in provider.feedback()], ["review", "workflow"]
        )
        self.assertIn(
            "Cover the empty result.",
            require_feedback(provider, provider.followup("review")),
        )

    def test_fork_workflow_without_a_pull_relationship_preserves_review(self):
        provider = Provider(fork=True)
        pending_workflow = provider.followup("workflow")
        available_review = provider.followup("review")
        provider.runs[0]["pull_requests"] = []
        self.assertEqual(
            [event["kind"] for event, _ in provider.feedback()], ["review"]
        )
        self.assertIn(
            "Cover the empty result.", require_feedback(provider, available_review)
        )
        with self.assertRaises(DeliveryError):
            require_feedback(provider, pending_workflow)

    def test_transport_backoff_exhaustion_and_cancellation_propagate(self):
        provider = Provider()
        followup = provider.followup("review")
        for error in (NativeReadWait, NativeReadExhausted, ControllerStopped):
            with self.subTest(error=error):
                provider.errors[REVIEW_LIST] = error("pause")
                with self.assertRaises(error):
                    require_feedback(provider, followup)
                with self.assertRaises(error):
                    provider.feedback()

    def test_diagnostics_omit_links_code_and_secrets_and_stay_bounded(self):
        provider = Provider()
        provider.reviews[0]["body"] = (
            "Use the installed checks. https://user:password@example.org/secret "
            'Authorization: Bearer confidential password="very private" '
            '"OPENAI_API_KEY": "opaque-openai-secret" X-Api-Key: opaque-claude-secret '
            "ghp_provider_token current-credential-material\n"
            "-----BEGIN PRIVATE KEY-----\nprivate key material\n-----END PRIVATE KEY-----\n"
            "```shell\nprovider tool command\n```\n"
            "$ another executable command\n" + "Long review text " * 1000
        )
        event, diagnostic = provider.feedback()[0]
        self.assertIn("Use the installed checks.", diagnostic)
        self.assertLessEqual(len(diagnostic), MAX_EXCERPT + 40)
        for secret in (
            "https://",
            "confidential",
            "very private",
            "ghp_provider_token",
            "current-credential-material",
            "opaque-openai-secret",
            "opaque-claude-secret",
            "private key material",
            "provider tool command",
            "another executable command",
        ):
            self.assertNotIn(secret, diagnostic)
            self.assertNotIn(secret, str(event))
        provider.runs[0]["logs_url"] = "https://user:token@example.org/private"
        provider.runs[0]["jobs_url"] = "https://user:token@example.org/commands"
        _, diagnostic = provider.feedback()[1]
        self.assertEqual(
            diagnostic, "GitHub Actions workflow Tests failed on run 14, attempt 1."
        )

    def test_review_without_usable_text_has_no_event(self):
        provider = Provider()
        provider.reviews[0]["body"] = '"X-Api-Key": "opaque-secret"'
        self.assertEqual(
            [event["kind"] for event, _ in provider.feedback()], ["workflow"]
        )

    def test_long_token_like_text_and_incomplete_trailing_credentials_are_bounded(self):
        provider = Provider()
        provider.reviews[0]["body"] = (
            "Cover the empty result.\n"
            + "token-secret-word " * 200
            + "\nX-Api-Key: opaque-trailing-secret"
            + "token" * 4000
        )
        diagnostic = require_feedback(provider, provider.followup("review"))
        self.assertIn("Cover the empty result.", diagnostic)
        self.assertNotIn("opaque-trailing-secret", diagnostic)
        self.assertLessEqual(len(diagnostic), MAX_EXCERPT + 40)

    def test_rejects_invalid_followup_shape_before_transport(self):
        provider = Provider()
        followup = provider.followup("review")
        provider.requests.clear()
        for value in (
            {**followup, "owner_id": True},
            {**followup, "pull_number": "42"},
            {**followup, "run_id": "not-a-run"},
            {**followup, "unknown": "extra"},
            {**followup, "event": {**followup["event"], "id": True}},
            {**followup, "event": {**followup["event"], "attempt": 2}},
            {**followup, "event": {**followup["event"], "digest": "F" * 64}},
        ):
            with self.subTest(value=value):
                with self.assertRaises(DeliveryError):
                    validate_followup(value)
                with self.assertRaises(DeliveryError):
                    require_feedback(provider, value)
        self.assertEqual(provider.requests, [])
