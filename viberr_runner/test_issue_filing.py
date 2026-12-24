from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from .client import AmbiguousRequest, ConflictError
from .controller import Controller
from .delivery import DeliveryRejected, DeliveryUnknown, GitHubDeliveryClient
from .drain import change as change_drain
from .finding_metadata import validate_analysis_path
from .issue_filing import ISSUE_PAGE_LIMIT, ISSUE_PAGE_SIZE, publish_issue
from .journal import Journal
from .native_contract import PUBLICATION_WINDOW, digest


REPO = "example/project"
REPO_PATH = f"/repos/{REPO}"
ISSUES_PATH = f"{REPO_PATH}/issues"
QUERY = "state=all&sort=created&direction=asc&per_page=50"
BRANCH = "stable/version"
BRANCH_PATH = f"{REPO_PATH}/branches/stable%2Fversion"
ACTOR, REPOSITORY_ID, OWNER_ID = 51, 109, 42
TOKEN = "fixture-repository-credential"
ANALYSIS = {
    "repository_id": REPOSITORY_ID,
    "owner_id": OWNER_ID,
    "branch": BRANCH,
    "sha": "a" * 40,
    "day": "2026-10-01",
}
MATCH = {
    "path": "stats/ratings.py",
    "function": "calculate_average",
    "error": "ZeroDivisionError",
}
FINGERPRINT = digest(["crash", MATCH["path"], MATCH["function"], MATCH["error"]])
MARKER = f"<!-- viberr-issue:{REPOSITORY_ID}:{FINGERPRINT} -->"
PUBLICATION = {
    "title": "Calculation raises ZeroDivisionError for empty input",
    "body": "An offline check reproduced the exception in calculate_average.\n\n"
    + MARKER,
}
DIGEST = digest(PUBLICATION)


def issue(number, *, pull=False, **changes):
    value = {
        "id": 1000 + number,
        "number": number,
        "repository_url": "https://api.github.com" + REPO_PATH,
        "html_url": f"https://github.com/{REPO}/{'pull' if pull else 'issues'}/{number}",
        "title": "Update dependency versions",
        "body": None,
        "state": "open",
        "user": {"id": 61},
    }
    if pull:
        value["pull_request"] = {
            "url": f"https://api.github.com{REPO_PATH}/pulls/{number}"
        }
        value["draft"] = True
    return {**value, **changes}


def links(**pages):
    result = []
    for name, page in pages.items():
        query = f"{QUERY}&page={page}" if page is not None else QUERY
        url = f"https://api.github.com/repositories/{REPOSITORY_ID}/issues?{query}"
        result.append(f'<{url}>; rel="{name}"')
    return (", ".join(result),)


class FilingApp:
    def __init__(self):
        self.run_id, self.claim_token = str(uuid4()), str(uuid4())
        self.finish_digest = "b" * 64
        self.local = {
            "run": {
                "id": self.run_id,
                "state": "completed",
                "native_outcome": "analyzed",
                "result_status": "succeeded",
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "finish_digest": self.finish_digest,
                "configuration_snapshot": {
                    "analysis": deepcopy(ANALYSIS),
                    "runner_configuration_id": 1,
                    "execution_kind": "native",
                    "filing": {"uses_default_branch": True},
                    "repository_url": f"https://github.com/{REPO}.git",
                },
            },
            "item": {"claim_token": self.claim_token},
        }
        self.path = f"/api/v1/runner/runs/{self.run_id}/analysis/filing/"
        self.config = {
            "schema_version": 2,
            "runner_configuration_id": 1,
            "accounts": [],
            "credentials": [],
            "projects": [],
            "revision": "runner-configuration",
            "native_dispatch_available": True,
            "global": {
                "enabled": True,
                "paused": False,
                "timezone": "UTC",
                "schedule_mode": "continuous",
                "windows": [],
            },
        }
        self.dispatched = None
        self.confirmed = False
        self.result = None
        self.calls = []
        self.prepare_changes = {}
        self.dispatch_changes = {}
        self.prepare_error = None
        self.after_dispatch = lambda: None
        self.before_confirm = lambda: None
        self.lose_results = 0

    def reconcile(self, run_id):
        assert run_id == self.run_id
        return {"run": deepcopy(self.local["run"]), "item": {"id": 7}}

    def configuration(self, *, timeout=None):
        from .test_runtime import shared_configuration

        return shared_configuration(deepcopy(self.config))

    def request(self, method, path, payload=None, *, timeout=None):
        if (method, path, payload) == ("POST", "/api/v1/runner/controller/", {}):
            return {"status": "bound"}
        assert 0 < timeout <= 3
        if method == "GET" and path == "/api/v1/runner/configuration/":
            return self.configuration()
        assert (method, path) == ("POST", self.path)
        fields = dict(payload)
        if (
            fields.pop("claim_token") != self.claim_token
            or fields.pop("finish_digest") != self.finish_digest
        ):
            raise ConflictError("Completed claim changed.")
        action = fields.pop("action")
        self.calls.append((action, fields))
        if action == "prepare":
            if self.prepare_error:
                raise self.prepare_error
            if self.result:
                return {"status": "done"}
            ready = {"status": "ready", "match": MATCH}
            if self.dispatched:
                ready = {"status": "reconcile", "actor_id": self.dispatched}
            return deepcopy(
                {
                    **ready,
                    "repository": REPO,
                    "analysis": ANALYSIS,
                    "token": TOKEN,
                    "digest": DIGEST,
                    "fingerprint": FINGERPRINT,
                    **self.prepare_changes,
                }
            )
        if action in ("dispatch", "confirm"):
            assert fields == {"actor_id": ACTOR, "digest": DIGEST}
        if action == "dispatch":
            assert self.dispatched is None and self.result is None
            self.dispatched = ACTOR
            self.after_dispatch()
            return {"status": "send", **PUBLICATION, **self.dispatch_changes}
        if action == "confirm":
            assert self.dispatched == ACTOR and self.result is None
            if self.before_confirm() == "revoked":
                self.result = {"outcome": "unknown"}
                return {"status": "done"}
            self.confirmed = True
            return {"status": "confirmed"}
        assert action == "result"
        if self.lose_results:
            self.lose_results -= 1
            raise AmbiguousRequest("Result request did not arrive.")
        self.result = fields
        return {"status": "done"}


class IssueFilingTests(TestCase):
    def setUp(self):
        self.reset_fixtures()
        transport = patch.object(
            GitHubDeliveryClient, "request", autospec=True, side_effect=self.github
        )
        transport.start()
        self.addCleanup(transport.stop)

    def reset_fixtures(self):
        self.app = FilingApp()
        self.repo = {
            "id": REPOSITORY_ID,
            "owner": {"id": OWNER_ID},
            "full_name": REPO,
            "html_url": f"https://github.com/{REPO}",
            "default_branch": BRANCH,
            "permissions": {"push": True},
            "archived": False,
            "disabled": False,
            "has_issues": True,
        }
        self.branch = {"name": BRANCH, "commit": {"sha": ANALYSIS["sha"]}}
        self.actor = {"id": ACTOR}
        self.pages = {1: ([], ())}
        self.requests = []
        self.post_error = None
        self.post_changes = {}
        self.record_post = True
        self.after_history = lambda: None

    def github(self, client, method, path, payload=None, *, include_pagination=False):
        self.assertEqual(client.token, TOKEN)
        self.assertTrue(0 < client.timeout <= 3)
        self.requests.append((method, path, payload))
        if method == "GET":
            self.assertTrue(client.read_only)
            self.assertIsNone(payload)
            if path.startswith(ISSUES_PATH + "?"):
                self.assertTrue(include_pagination)
                prefix = f"{ISSUES_PATH}?{QUERY}&page="
                self.assertTrue(path.startswith(prefix))
                value = self.pages[int(path.removeprefix(prefix))]
                self.after_history()
            else:
                self.assertFalse(include_pagination)
                value = {
                    "/user": self.actor,
                    REPO_PATH: self.repo,
                    BRANCH_PATH: self.branch,
                }[path]
            if isinstance(value, Exception):
                raise value
            return deepcopy(value)
        self.assertEqual((method, path), ("POST", ISSUES_PATH))
        self.assertFalse(client.read_only)
        self.assertTrue(self.app.confirmed)
        self.assertEqual(payload, PUBLICATION)
        posted = issue(70, user={"id": ACTOR}, **payload)
        if self.record_post:
            self.pages[1][0].append(posted)
        if self.post_error:
            raise self.post_error
        return {**posted, **self.post_changes}

    def attempt(self):
        return publish_issue(self.app, self.app.local, lambda **flags: True)

    def writes(self):
        return [
            (path, body) for method, path, body in self.requests if method == "POST"
        ]

    def assert_outcome(self, outcome, **fields):
        self.assertEqual(self.app.result, {"outcome": outcome, **fields})

    def test_authorized_issue_posts_once_after_two_complete_preflights(self):
        self.attempt()
        reads = [
            ("GET", "/user", None),
            ("GET", REPO_PATH, None),
            ("GET", f"{ISSUES_PATH}?{QUERY}&page=1", None),
            ("GET", BRANCH_PATH, None),
        ]
        self.assertEqual(
            self.requests,
            reads
            + reads[:-1]
            + reads[:2]
            + reads[-1:]
            + [("POST", ISSUES_PATH, PUBLICATION)],
        )
        self.assertEqual(
            self.app.calls,
            [
                ("prepare", {}),
                ("dispatch", {"digest": DIGEST, "actor_id": ACTOR}),
                ("confirm", {"digest": DIGEST, "actor_id": ACTOR}),
                ("result", {"outcome": "posted", "issue_number": 70}),
            ],
        )
        self.attempt()
        self.assertEqual(self.writes(), [(ISSUES_PATH, PUBLICATION)])

    def test_finished_analysis_without_opt_in_or_success_cannot_prepare(self):
        for change in (
            {"native_outcome": "reviewed"},
            {"result_status": "failed"},
            {"state": "active"},
        ):
            with self.subTest(change=change):
                self.reset_fixtures()
                self.app.local["run"].update(change)
                self.attempt()
                self.assertEqual(self.app.calls, [])
        self.reset_fixtures()
        del self.app.local["run"]["configuration_snapshot"]["filing"]
        self.attempt()
        self.assertEqual(self.app.calls, [])
        self.assertEqual(self.requests, [])

    def test_mismatched_claim_or_frozen_finding_never_reaches_github(self):
        for change in (
            {"repository": "other/project"},
            {"analysis": {**ANALYSIS, "owner_id": OWNER_ID + 1}},
            {"fingerprint": "0" * 64},
            {"match": {**MATCH, "function": "other_function"}},
            {"token": "private\nvalue"},
        ):
            with self.subTest(change=change):
                self.reset_fixtures()
                self.app.prepare_changes.update(change)
                self.attempt()
                self.assertEqual(self.requests, [])
        self.reset_fixtures()
        self.app.local["item"]["claim_token"] = str(uuid4())
        self.attempt()
        self.assertEqual(self.requests, [])

    def test_invalid_finding_paths_never_reach_github(self):
        prefix = ("é" * 63 + "/") * 4
        self.assertEqual(validate_analysis_path(prefix + "x.py"), prefix + "x.py")
        for path in (
            prefix + "xx.py",
            "/stats/ratings.py",
            "stats//ratings.py",
            "stats/./ratings.py",
            "stats/../ratings.py",
            "stats/.GiT/ratings.py",
            "stats\\ratings.py",
            "stats/rat\nings.py",
            "stats/rat\u202eings.py",
            "stats/rat\ud800ings.py",
            "stats/sk_live_" + "a" * 20 + ".py",
        ):
            with self.subTest(path=path):
                self.reset_fixtures()
                self.app.prepare_changes.update(
                    match={**MATCH, "path": path},
                    fingerprint=digest(
                        ["crash", path, MATCH["function"], MATCH["error"]]
                    ),
                )
                self.attempt()
                self.assertEqual(self.app.calls, [("prepare", {})])
                self.assertEqual(self.requests, [])

    def test_unavailable_or_stale_upstream_never_reserves_dispatch(self):
        for changes, outcome in (
            ({"owner": {"id": 55}}, "stale"),
            ({"id": 55}, "stale"),
            (
                {
                    "full_name": "new/project",
                    "html_url": "https://github.com/new/project",
                },
                "stale",
            ),
            ({"default_branch": "new-default"}, "stale"),
            ({"permissions": {}}, "permission"),
            ({"permissions": {"push": 1}}, "permission"),
            ({"archived": True}, "unavailable"),
            ({"disabled": True}, "unavailable"),
            ({"has_issues": False}, "unavailable"),
            ({"has_issues": None}, "unavailable"),
            ({"html_url": "https://wrong.example/project"}, "unavailable"),
        ):
            with self.subTest(changes=changes):
                self.reset_fixtures()
                self.repo.update(changes)
                self.attempt()
                self.assertIsNone(self.app.dispatched)
                self.assert_outcome(outcome)

    def test_auth_failure_redirect_and_missing_branch_identity_are_closed(self):
        for actor, expected in (
            (DeliveryRejected(401), "permission"),
            (DeliveryRejected(302), "unavailable"),
            ({"id": True}, "unavailable"),
        ):
            with self.subTest(actor=actor):
                self.reset_fixtures()
                self.actor = actor
                self.attempt()
                self.assertIsNone(self.app.dispatched)
                self.assert_outcome(expected)
        for branch, expected in (
            ({"name": BRANCH, "commit": {"sha": "c" * 40}}, "stale"),
            ({"name": BRANCH, "commit": {}}, "unavailable"),
        ):
            with self.subTest(branch=branch):
                self.reset_fixtures()
                self.branch = branch
                self.attempt()
                self.assertIsNone(self.app.dispatched)
                self.assert_outcome(expected)

    def test_explicit_base_is_pinned_independently_of_default(self):
        self.app.local["run"]["configuration_snapshot"]["filing"][
            "uses_default_branch"
        ] = False
        self.repo["default_branch"] = "other"
        self.attempt()
        self.assert_outcome("posted", issue_number=70)

    def test_closed_issues_and_active_draft_pull_requests_block_duplicates(self):
        for entry in (
            issue(1, state="closed", body=MARKER),
            issue(
                1,
                state="closed",
                body=MARKER.replace("viberr-issue:", "vibearr-issue:"),
            ),
            issue(1, state="closed", title="Fix divide-by-zero in average"),
            issue(
                1,
                title="Calculation fails",
                body="In ratings.py, average crashes with no ratings.",
            ),
            issue(1, pull=True, title="Handle zero-length arrays in average"),
            issue(1, title="average([]) raises"),
        ):
            with self.subTest(entry=entry):
                self.reset_fixtures()
                self.pages[1][0].append(entry)
                self.attempt()
                self.assertIsNone(self.app.dispatched)
                self.assert_outcome("duplicate")

    def test_unrelated_issues_and_closed_pull_requests_do_not_block(self):
        self.pages[1][0].extend(
            [
                issue(1, title="Add note about average to documentation"),
                issue(2, title="Fix divide-by-zero in parser"),
                issue(3, pull=True, state="closed", body=MARKER),
            ]
        )
        self.attempt()
        self.assert_outcome("posted", issue_number=70)

    def first_page(self, header):
        self.pages[1] = (
            [issue(number) for number in range(1, ISSUE_PAGE_SIZE + 1)],
            header,
        )

    def test_later_history_pages_are_checked_before_reservation(self):
        self.first_page(links(next=2, last=2))
        self.pages[2] = (
            [issue(59, state="closed", body=MARKER)],
            links(first=None, prev=None),
        )
        self.attempt()
        self.assertIsNone(self.app.dispatched)
        self.assert_outcome("duplicate")

    def test_incomplete_or_inconsistent_pagination_fails_closed(self):
        for first, second in (
            (links(next=2, last=3), ([issue(55)], ())),
            (links(next=2, last=2), ([], ())),
            (links(next=3, last=3), None),
            (links(next=2, last=ISSUE_PAGE_LIMIT + 1), None),
            (links(next=2), ([issue(1)], ())),
            (links(next=2), ([issue(55)], links(first=1, prev=2))),
            (links(next=2), ([issue(55)], links(first=2, prev=1))),
            (links(next=2, prev=1), None),
            (links(next=None), None),
            ((), ([issue(55)], links(first=1, prev=1))),
            (('<https://untrusted.example/next?page=2>; rel="next"',), None),
        ):
            with self.subTest(first=first, second=second):
                self.reset_fixtures()
                self.first_page(first)
                self.pages[2] = second
                self.attempt()
                self.assertIsNone(self.app.dispatched)
                self.assert_outcome("unavailable")

    def test_pagination_links_cannot_change_or_omit_history_scope(self):
        [next_link] = links(next=2)
        for old, new in (
            ("state=all", "state=open"),
            ("sort=created", "sort=updated"),
            ("direction=asc", "direction=desc"),
            ("per_page=50", "per_page=100"),
            ("state=all&", ""),
            ("state=all", "state=all&state=closed"),
            ("page=2", "page="),
        ):
            with self.subTest(new=new):
                self.reset_fixtures()
                self.first_page((next_link.replace(old, new),))
                self.attempt()
                self.assertIsNone(self.app.dispatched)
                self.assert_outcome("unavailable")

    def test_exactly_full_terminal_page_requires_complete_next_read(self):
        self.first_page(())
        self.pages[2] = DeliveryRejected(403)
        self.attempt()
        self.assertIsNone(self.app.dispatched)
        self.assert_outcome("permission")

    def test_full_history_without_end_proof_stops_at_page_limit(self):
        for page in range(1, ISSUE_PAGE_LIMIT + 1):
            start = (page - 1) * ISSUE_PAGE_SIZE + 1
            self.pages[page] = (
                [issue(number) for number in range(start, start + ISSUE_PAGE_SIZE)],
                (
                    links(next=page + 1)
                    if page < ISSUE_PAGE_LIMIT
                    else links(first=1, prev=page - 1)
                ),
            )
        self.attempt()
        self.assertIsNone(self.app.dispatched)
        self.assert_outcome("unavailable")
        reads = [
            path
            for method, path, _ in self.requests
            if method == "GET" and path.startswith(ISSUES_PATH)
        ]
        self.assertEqual(
            reads,
            [
                f"{ISSUES_PATH}?{QUERY}&page={page}"
                for page in range(1, ISSUE_PAGE_LIMIT + 1)
            ],
        )

    def test_malformed_history_does_not_establish_absence(self):
        for value in (
            ({}, ()),
            ([issue(1, body={"hidden": MARKER})], ()),
            ([issue(1, state="unknown")], ()),
            ([issue(1, pull=True, pull_request=None)], ()),
            ([issue(1, html_url=f"https://github.com/{REPO}/issues/2")], ()),
            ([{**issue(1), "number": True}], ()),
        ):
            with self.subTest(value=value):
                self.reset_fixtures()
                self.pages[1] = value
                self.attempt()
                self.assertIsNone(self.app.dispatched)
                self.assert_outcome("unavailable")

    def test_authority_and_duplicate_checks_repeat_before_github_post(self):
        for mutate in (
            lambda: self.actor.update(id=ACTOR + 1),
            lambda: self.repo.update(permissions={"push": False}),
            lambda: self.repo.update(default_branch="new-default"),
            lambda: self.branch.update(commit={"sha": "c" * 40}),
            lambda: self.pages[1][0].append(issue(1, pull=True, body=MARKER)),
        ):
            with self.subTest(mutate=mutate):
                self.reset_fixtures()
                self.app.after_dispatch = mutate
                self.attempt()
                self.assertEqual(self.app.dispatched, ACTOR)
                self.assertFalse(self.app.confirmed)
                self.assertEqual(self.writes(), [])
                self.assert_outcome("unknown")

    def test_permission_lost_while_reading_final_history_blocks_post(self):
        def revoke():
            if self.app.dispatched:
                self.repo["permissions"]["push"] = False

        self.after_history = revoke
        self.attempt()
        self.assertEqual(self.app.dispatched, ACTOR)
        self.assertFalse(self.app.confirmed)
        self.assertEqual(self.writes(), [])
        self.assertEqual(
            self.requests[-2:], [("GET", "/user", None), ("GET", REPO_PATH, None)]
        )
        self.assert_outcome("unknown")

    def test_revocation_at_confirmation_and_payload_substitution_block_post(self):
        self.app.before_confirm = lambda: "revoked"
        self.attempt()
        self.assertEqual(self.writes(), [])
        self.assert_outcome("unknown")
        for changes in (
            {"body": "unprepared prose\n" + MARKER},
            {"title": "unprepared title"},
        ):
            with self.subTest(changes=changes):
                self.reset_fixtures()
                self.app.dispatch_changes.update(changes)
                self.attempt()
                self.assertFalse(self.app.confirmed)
                self.assertEqual(self.writes(), [])
                self.assert_outcome("unknown")

    def test_lost_dispatch_or_confirmation_reply_can_only_reconcile(self):
        def lost():
            raise AmbiguousRequest("App response was lost.")

        for checkpoint in ("after_dispatch", "before_confirm"):
            with self.subTest(checkpoint=checkpoint):
                self.reset_fixtures()
                setattr(self.app, checkpoint, lost)
                self.attempt()
                self.assertEqual(self.writes(), [])
                self.assert_outcome("unknown")
                self.assertEqual(
                    sum(action == "prepare" for action, _ in self.app.calls), 2
                )
                self.assertEqual(
                    sum(action == "dispatch" for action, _ in self.app.calls), 1
                )

    def test_lost_github_response_finds_original_issue_and_resends_same_result(self):
        self.post_error = DeliveryUnknown("Response was lost.")
        self.app.lose_results = 1
        self.attempt()
        self.assertEqual(self.writes(), [(ISSUES_PATH, PUBLICATION)])
        self.assert_outcome("posted", issue_number=70)
        self.assertEqual(
            [payload for action, payload in self.app.calls if action == "result"],
            [self.app.result, self.app.result],
        )

    def test_controller_defers_acknowledgement_until_result_is_reconciled(self):
        self.app.lose_results = 2
        completed = Mock()
        with TemporaryDirectory() as directory:
            with Journal(Path(directory)) as journal:
                state = journal.load()
                state.update({"run": self.app.local, "controller_secret": "a" * 64})
                journal.save(state)
                controller = Controller(self.app, journal, completed=completed)
                self.assertEqual(
                    controller.cycle(state, self.app.configuration()),
                    "publication_pending",
                )
                self.assertEqual(journal.load()["run"]["run"]["id"], self.app.run_id)
                self.assertNotIn(TOKEN, journal.path.read_text())
                self.assertNotIn(MARKER, journal.path.read_text())
                completed.assert_not_called()
                self.assertIsNone(self.app.result)
                self.assertEqual(self.writes(), [(ISSUES_PATH, PUBLICATION)])
            with Journal(Path(directory)) as journal:
                state = journal.load()
                restarted = Controller(self.app, journal, completed=completed)
                self.assertEqual(
                    restarted.cycle(state, self.app.configuration()), "completed"
                )
                self.assertNotIn("run", journal.load())
        completed.assert_called_once_with(
            state, self.app.run_id, self.app.claim_token, self.app.finish_digest
        )
        self.assertEqual(self.writes(), [(ISSUES_PATH, PUBLICATION)])
        self.assert_outcome("posted", issue_number=70)

    def test_controller_can_complete_after_publication_window_if_endpoint_is_down(self):
        finished = (
            datetime.now(timezone.utc) - PUBLICATION_WINDOW - timedelta(seconds=1)
        )
        self.app.local["run"]["finished_at"] = finished.isoformat()
        self.app.prepare_error = AmbiguousRequest("Filing endpoint is unavailable.")
        completed = Mock()
        with TemporaryDirectory() as directory, Journal(Path(directory)) as journal:
            state = journal.load()
            state.update({"run": self.app.local, "controller_secret": "a" * 64})
            journal.save(state)
            controller = Controller(self.app, journal, completed=completed)
            self.assertEqual(
                controller.cycle(state, self.app.configuration()), "completed"
            )
            completed.assert_called_once()
            self.assertNotIn("run", journal.load())
        self.assertEqual(self.requests, [])

    def test_paging_conflict_retries_configuration_before_issuing_one_write(self):
        configuration = self.app.configuration()
        with TemporaryDirectory() as directory:
            controller = Controller(self.app, Journal(Path(directory)))
            with patch.object(
                self.app,
                "configuration",
                side_effect=[ConflictError(), configuration, configuration],
            ) as refresh:
                self.assertTrue(
                    controller.publish_issue_filing(self.app.local, configuration)
                )
            self.assertEqual(refresh.call_count, 3)
            self.assertTrue(
                controller.publish_issue_filing(self.app.local, configuration)
            )
        self.assertEqual(self.writes(), [(ISSUES_PATH, PUBLICATION)])
        self.assert_outcome("posted", issue_number=70)

    def test_restart_only_matches_closed_issue_with_exact_content_and_actor(self):
        self.app.dispatched = ACTOR
        self.pages[1][0].append(
            issue(17, state="closed", user={"id": ACTOR}, **PUBLICATION)
        )
        self.attempt()
        self.assertEqual(self.writes(), [])
        self.assert_outcome("posted", issue_number=17)
        self.assertEqual(
            self.app.calls,
            [
                ("prepare", {}),
                ("result", {"outcome": "posted", "issue_number": 17}),
            ],
        )

    def test_restart_rejects_invalid_analysis_even_when_it_matches_the_snapshot(self):
        self.app.dispatched = ACTOR
        invalid = {**ANALYSIS, "day": "20261001"}
        self.app.prepare_changes["analysis"] = invalid
        self.app.local["run"]["configuration_snapshot"]["analysis"] = invalid
        self.attempt()
        self.assertEqual(self.app.calls, [("prepare", {})])
        self.assertEqual(self.requests, [])

    def test_restart_fails_closed_on_ambiguous_marker_wrong_actor_or_incomplete_list(
        self,
    ):
        exact = issue(17, user={"id": ACTOR}, **PUBLICATION)
        for entries in (
            [{**exact, "title": "Edited issue"}],
            [{**exact, "user": {"id": ACTOR + 1}}],
            [{**exact, "id": True}],
            [{**exact, "html_url": "https://github.com/other/project/issues/17"}],
            [exact, issue(18, user={"id": ACTOR}, **PUBLICATION)],
            [issue(19, pull=True, user={"id": ACTOR}, **PUBLICATION)],
        ):
            with self.subTest(entries=entries):
                self.reset_fixtures()
                self.app.dispatched = ACTOR
                self.pages[1] = (entries, ())
                self.attempt()
                self.assertEqual(self.writes(), [])
                self.assert_outcome("unknown")
        self.reset_fixtures()
        self.app.dispatched = ACTOR
        self.first_page(links(next=2, last=2))
        self.pages[1][0][0] = exact
        self.pages[2] = ([], ())
        self.attempt()
        self.assert_outcome("unknown")

    def test_uncertain_or_rejected_posts_never_repeat(self):
        for error, outcome in (
            (DeliveryUnknown("Post timed out."), "unknown"),
            (DeliveryRejected(302), "unknown"),
            (DeliveryRejected(422), "rejected"),
        ):
            with self.subTest(error=error):
                self.reset_fixtures()
                self.post_error = error
                self.record_post = False
                self.attempt()
                self.attempt()
                self.assertEqual(self.writes(), [(ISSUES_PATH, PUBLICATION)])
                self.assert_outcome(outcome)

    def test_malformed_mutation_identity_needs_read_only_reconciliation(self):
        for changes in (
            {"id": True},
            {"number": 71},
            {"user": {"id": ACTOR + 1}},
            {"html_url": "https://bad.example/issues/70"},
            {"title": "Edited title"},
        ):
            with self.subTest(changes=changes):
                self.reset_fixtures()
                self.record_post = False
                self.post_changes.update(changes)
                self.attempt()
                self.assertEqual(self.writes(), [(ISSUES_PATH, PUBLICATION)])
                self.assert_outcome("unknown")

    def test_controller_rechecks_pause_drain_and_shutdown_before_write(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory))
            controller = Controller(self.app, journal)
            self.app.after_dispatch = lambda: self.app.config["global"].update(
                paused=True
            )
            controller.publish_issue_filing(self.app.local, self.app.configuration())
            self.assertEqual(self.writes(), [])
            self.assert_outcome("unknown")

        for control in ("drain", "stop"):
            with self.subTest(control=control), TemporaryDirectory() as directory:
                self.reset_fixtures()
                journal = Journal(Path(directory))
                controller = Controller(self.app, journal)
                if control == "stop":
                    self.app.before_confirm = controller.stop.set
                else:
                    self.app.before_confirm = lambda: change_drain(
                        journal.directory, True
                    )
                controller.publish_issue_filing(
                    self.app.local, self.app.configuration()
                )
                self.assertEqual(self.writes(), [])
                self.assert_outcome("unknown")
