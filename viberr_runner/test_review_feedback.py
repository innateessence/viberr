from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from .client import AmbiguousRequest, ConflictError
from .controller import Controller
from .delivery import (
    DeliveryReadUnavailable,
    DeliveryRejected,
    DeliveryUnknown,
    GitHubDeliveryClient,
)
from .drain import change
from .journal import Journal
from .review_feedback import publish_review


ACTOR = 50
TOKEN = "repository-publication-fixture"
REPOSITORY = "example/project"
REPO_PATH = f"/repos/{REPOSITORY}"
PULL_PATH = f"{REPO_PATH}/pulls/3"
REVIEWS_PATH = f"{PULL_PATH}/reviews"
REVIEWS_LOOKUP = f"{REVIEWS_PATH}?per_page=100"
MARKER = f"<!-- viberr-review:99:3:{'b' * 40} -->"
BODY = "Please preserve empty input when normalizing events.\n\n" + MARKER
PULL = {
    "repository_id": 99,
    "repository_owner_id": 42,
    "number": 3,
    "pull_id": 1003,
    "base_ref": "main",
    "base_sha": "a" * 40,
    "head_repository_id": 511,
    "head_owner_id": 271,
    "head_ref": "fix/feature",
    "head_sha": "b" * 40,
    "draft": False,
}


def pull_reply():
    return {
        "id": PULL["pull_id"],
        "number": PULL["number"],
        "draft": False,
        "locked": False,
        "state": "open",
        "user": {"id": 51},
        "base": {
            "ref": PULL["base_ref"],
            "sha": PULL["base_sha"],
            "repo": {"id": 99, "full_name": REPOSITORY, "owner": {"id": 42}},
        },
        "head": {
            "ref": PULL["head_ref"],
            "sha": PULL["head_sha"],
            "repo": {
                "id": 511,
                "full_name": "contributor/project",
                "owner": {"id": 271},
            },
        },
    }


class FeedbackApp:
    def __init__(self):
        self.run_id, self.claim_token = str(uuid4()), str(uuid4())
        self.digest = "f" * 64
        self.local = {
            "run": {
                "id": self.run_id,
                "state": "completed",
                "native_outcome": "reviewed",
                "finish_digest": self.digest,
                "configuration_snapshot": {
                    "runner_configuration_id": 1,
                    "feedback": {"credential_id": 4},
                    "repository_url": f"https://github.com/{REPOSITORY}.git",
                    "review": deepcopy(PULL),
                },
            },
            "item": {"claim_token": self.claim_token},
        }
        self.path = f"/api/v1/runner/runs/{self.run_id}/feedback/"
        self.proof = {"claim_token": self.claim_token, "finish_digest": self.digest}
        self.prepare = {
            "repository": REPOSITORY,
            "pull": deepcopy(PULL),
            "token": TOKEN,
        }
        self.body = BODY
        self.prepared_body = BODY
        self.dispatched = None
        self.result = None
        self.lose_dispatch = False
        self.lose_confirm = False
        self.lose_result = False
        self.skip_results = 0
        self.confirmation = {"status": "confirmed"}
        self.calls = []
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

    def configuration(self, *, timeout=None):
        from .test_runtime import shared_configuration

        return shared_configuration(deepcopy(self.config))

    def request(self, method, path, payload=None, *, timeout):
        if not 0 < timeout <= 3:
            raise AssertionError("Invalid feedback call timeout")
        if (method, path) == (
            "GET",
            "/api/v1/runner/configuration/",
        ) and payload is None:
            return self.configuration()
        if (method, path) != ("POST", self.path):
            raise AssertionError("Invalid feedback call")
        fields = dict(payload)
        if any(fields.pop(key) != value for key, value in self.proof.items()):
            raise AssertionError("Feedback call has wrong proof")
        action = fields.pop("action")
        self.calls.append((action, fields))
        digest = sha256(self.prepared_body.encode("utf-8")).hexdigest()
        if action == "prepare":
            if self.result:
                return {"status": "done"}
            status = {"status": "ready"}
            if self.dispatched:
                status = {"status": "reconcile", "actor_id": self.dispatched}
            return {**status, **self.prepare, "digest": digest}
        if action == "dispatch":
            if self.dispatched or self.result:
                raise AssertionError("Dispatch repeated")
            self.dispatched = fields["actor_id"]
            if self.lose_dispatch:
                raise AmbiguousRequest("Dispatch response lost")
            return {"status": "send", "body": self.body}
        if action == "confirm":
            if fields != {"actor_id": self.dispatched, "digest": digest}:
                raise AssertionError("Confirmation has the wrong dispatch proof")
            if self.lose_confirm:
                raise AmbiguousRequest("Confirmation response lost")
            return self.confirmation
        if action == "result":
            if self.skip_results:
                self.skip_results -= 1
                raise AmbiguousRequest("Result was lost before it reached the app")
            self.result = fields
            if self.lose_result:
                raise AmbiguousRequest("Result response lost")
            return {"status": "done"}
        raise AssertionError("Unknown feedback action")


class ReviewFeedbackTests(TestCase):
    def setUp(self):
        self.app = FeedbackApp()
        self.pull = pull_reply()
        self.repo = {
            **self.pull["base"]["repo"],
            "permissions": {"push": True},
            "archived": False,
            "disabled": False,
        }
        self.actor = {"id": ACTOR}
        self.reviews = []
        self.calls = []
        self.post_error = None
        self.post_changes = {}
        self.record_post = True
        self.after_read = lambda: None
        transport = patch.object(
            GitHubDeliveryClient, "request", autospec=True, side_effect=self.github
        )
        transport.start()
        self.addCleanup(transport.stop)

    def github(self, client, method, path, payload=None):
        self.assertEqual(client.token, TOKEN)
        self.assertTrue(0 < client.timeout <= 3)
        self.calls.append((method, path, payload))
        if method == "GET":
            self.assertTrue(client.read_only)
            self.assertIsNone(payload)
            values = {
                "/user": self.actor,
                REPO_PATH: self.repo,
                PULL_PATH: self.pull,
                REVIEWS_LOOKUP: self.reviews,
            }
            value = values[path]
            if isinstance(value, Exception):
                raise value
            if path == PULL_PATH:
                self.after_read()
            return deepcopy(value)
        self.assertEqual((method, path), ("POST", REVIEWS_PATH))
        self.assertFalse(client.read_only)
        review = {
            "id": 70,
            "user": {"id": ACTOR},
            "state": "COMMENTED",
            "commit_id": PULL["head_sha"],
            "body": payload["body"],
            "html_url": f"https://github.com/{REPOSITORY}/pull/{PULL['number']}#pullrequestreview-70",
            **self.post_changes,
        }
        if self.record_post:
            self.reviews.append(review)
        if self.post_error:
            raise self.post_error
        return review

    def attempt(self, **kwargs):
        publish_review(
            self.app, self.app.local, kwargs.get("allowed", lambda **flags: True)
        )

    def writes(self):
        return [(path, body) for method, path, body in self.calls if method != "GET"]

    def test_posts_only_one_consolidated_comment_on_the_exact_fork_head(self):
        self.attempt()
        self.assertEqual(
            self.calls,
            [
                ("GET", "/user", None),
                ("GET", REPO_PATH, None),
                ("GET", REVIEWS_LOOKUP, None),
                ("GET", PULL_PATH, None),
                ("GET", PULL_PATH, None),
                (
                    "POST",
                    REVIEWS_PATH,
                    {"body": BODY, "commit_id": PULL["head_sha"], "event": "COMMENT"},
                ),
            ],
        )
        self.assertEqual(
            self.app.calls,
            [
                ("prepare", {}),
                (
                    "dispatch",
                    {"digest": sha256(BODY.encode()).hexdigest(), "actor_id": ACTOR},
                ),
                (
                    "confirm",
                    {"digest": sha256(BODY.encode()).hexdigest(), "actor_id": ACTOR},
                ),
                ("result", {"outcome": "posted", "review_id": 70}),
            ],
        )
        self.attempt()
        self.assertEqual(len(self.writes()), 1)

    def test_withholds_mismatched_pull_identity_and_state(self):
        for side, changed in (
            (None, {"id": True}),
            (None, {"number": 4}),
            (None, {"state": "closed"}),
            (None, {"locked": True}),
            (None, {"draft": True}),
            ("base", {"ref": "different"}),
            ("base", {"sha": "c" * 40}),
            ("base", {"repo": {"id": 99, "full_name": REPOSITORY, "owner": {"id": 6}}}),
            ("head", {"sha": "c" * 40}),
            ("head", {"ref": "different"}),
            (
                "head",
                {
                    "repo": {
                        "id": 511,
                        "full_name": "another/project",
                        "owner": {"id": 6},
                    }
                },
            ),
        ):
            with self.subTest(side=side, changed=changed):
                self.app.result = None
                self.pull = pull_reply()
                (self.pull if side is None else self.pull[side]).update(changed)
                self.attempt()
                self.assertEqual(self.app.result, {"outcome": "stale"})
        self.assertIsNone(self.app.dispatched)
        self.assertEqual(self.writes(), [])

    def test_checks_actor_permissions_and_canonical_repository(self):
        for target, field, value, outcome in (
            (self.actor, "id", True, "unavailable"),
            (self.repo, "id", 98, "stale"),
            (self.repo, "permissions", {"push": 1}, "permission"),
            (self.pull, "user", {"id": ACTOR}, "permission"),
        ):
            with self.subTest(field=field):
                self.app.result = None
                with patch.dict(target, {field: value}):
                    self.attempt()
                self.assertEqual(self.app.result, {"outcome": outcome})
        self.assertIsNone(self.app.dispatched)
        self.assertEqual(self.writes(), [])

    def test_never_uses_a_repository_path_from_a_mismatched_prepare(self):
        for repository in ("example/another", "example/..", "https://other.test/repo"):
            with self.subTest(repository=repository):
                self.app.prepare["repository"] = repository
                self.attempt()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.app.calls, [("prepare", {})] * 3)

    def test_duplicate_and_incomplete_review_history_hold_dispatch(self):
        original = {"id": 7, "user": {"id": ACTOR}, "body": BODY}
        for reviews, outcome in (
            ([original], "duplicate"),
            (
                [
                    {
                        **original,
                        "body": BODY.replace("viberr-review:", "vibearr-review:"),
                    }
                ],
                "duplicate",
            ),
            ([original] * 100, "unavailable"),
            ([{**original, "user": {"id": True}}], "unavailable"),
            (DeliveryReadUnavailable("Fixture outage"), "unavailable"),
        ):
            with self.subTest(outcome=outcome):
                self.app.result = None
                self.reviews = reviews
                self.attempt()
                self.assertEqual(self.app.result, {"outcome": outcome})
        self.assertIsNone(self.app.dispatched)
        self.assertEqual(self.writes(), [])

    def test_send_requires_the_prepared_digest_and_exact_end_marker(self):
        variants = (
            BODY + "\n",
            BODY.replace(MARKER, "<!-- different -->"),
            TOKEN + BODY,
        )
        for body in variants:
            with self.subTest(body=body):
                self.app = FeedbackApp()
                self.app.body = body
                if body != variants[0]:
                    self.app.prepared_body = body
                self.attempt()
                self.assertEqual(self.app.result, {"outcome": "unknown"})
        self.assertEqual(self.writes(), [])

    def test_dropped_post_is_reconciled_once_without_a_repeat_write(self):
        self.post_error = DeliveryUnknown("Fixture response lost")
        self.attempt()
        self.attempt()
        self.assertEqual(self.app.result, {"outcome": "posted", "review_id": 70})
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.calls.count(("GET", REVIEWS_LOOKUP, None)), 2)

    def test_invalid_success_response_cannot_be_reported_as_posted(self):
        for changes in (
            {"id": True},
            {"user": {"id": 51}},
            {"commit_id": "c" * 40},
            {"state": "APPROVED"},
            {"body": "different\n" + MARKER},
            {"html_url": "https://other.test/review/70"},
        ):
            with self.subTest(changes=changes):
                self.app = FeedbackApp()
                self.calls.clear()
                self.reviews = []
                self.post_changes = changes
                self.attempt()
                self.assertEqual(self.app.result, {"outcome": "unknown"})
                self.assertEqual(len(self.writes()), 1)
                self.assertEqual(self.calls.count(("GET", REVIEWS_LOOKUP, None)), 2)

    def test_rejection_and_result_response_loss_never_repeat_the_post(self):
        self.record_post = False
        self.post_error = DeliveryRejected(403)
        self.app.lose_result = True
        self.attempt()
        self.attempt()
        self.assertEqual(self.app.result, {"outcome": "rejected"})
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.calls.count(("GET", REVIEWS_LOOKUP, None)), 1)

    def test_lost_dispatch_response_recovers_only_by_reading(self):
        self.app.lose_dispatch = True
        self.attempt()
        self.assertEqual(self.writes(), [])
        self.assertEqual(
            self.calls[-2:], [("GET", PULL_PATH, None), ("GET", REVIEWS_LOOKUP, None)]
        )
        self.assertEqual(
            [action for action, _ in self.app.calls],
            ["prepare", "dispatch", "prepare", "result"],
        )
        self.assertEqual(self.app.result, {"outcome": "unknown"})

    def test_result_transport_replay_preserves_verified_id_without_github(self):
        for unavailable_count, expected in (
            (1, {"outcome": "posted", "review_id": 70}),
            (2, None),
        ):
            with self.subTest(unavailable_count=unavailable_count):
                self.app = FeedbackApp()
                self.app.skip_results = unavailable_count
                self.calls.clear()
                self.pull = pull_reply()
                self.reviews = []
                original = self.app.request

                def request(method, path, payload, **kwargs):
                    if payload["action"] == "result":
                        self.pull = DeliveryReadUnavailable(
                            "GitHub unavailable after posting"
                        )
                    return original(method, path, payload, **kwargs)

                with patch.object(self.app, "request", side_effect=request):
                    self.attempt()
                self.assertEqual(self.app.result, expected)
                self.assertEqual(len(self.writes()), 1)
                self.assertEqual(self.calls[-1][0], "POST")
                self.assertEqual(
                    [action for action, _ in self.app.calls],
                    ["prepare", "dispatch", "confirm", "result", "result"],
                )
                self.assertEqual(
                    self.app.calls[-2:],
                    [("result", {"outcome": "posted", "review_id": 70})] * 2,
                )

    def test_confirmation_must_be_exact_before_posting(self):
        for confirmation in ({"status": "done"}, {"status": "confirmed", "body": BODY}):
            with self.subTest(confirmation=confirmation):
                self.app = FeedbackApp()
                self.app.confirmation = confirmation
                self.attempt()
                self.assertEqual(
                    [action for action, _ in self.app.calls],
                    ["prepare", "dispatch", "confirm"],
                )
        self.assertEqual(self.writes(), [])

    def test_lost_confirmation_allows_readback_only(self):
        for lost_results, expected in ((0, {"outcome": "unknown"}), (1, None)):
            with self.subTest(lost_results=lost_results):
                self.app = FeedbackApp()
                self.app.lose_confirm = True
                self.app.skip_results = lost_results
                self.attempt()
                self.assertEqual(
                    [action for action, _ in self.app.calls],
                    ["prepare", "dispatch", "confirm", "prepare", "result"],
                )
                self.assertEqual(
                    self.calls[-2:],
                    [("GET", PULL_PATH, None), ("GET", REVIEWS_LOOKUP, None)],
                )
                self.assertEqual(self.app.result, expected)
        self.assertEqual(self.writes(), [])

    def test_reconciliation_checks_immutable_pull_and_repository_after_head_moves(self):
        for changed_identity, expected in (
            ({}, {"outcome": "posted", "review_id": 70}),
            ({"id": 1004}, {"outcome": "unknown"}),
            (
                {
                    "base": {
                        "repo": {
                            "id": 100,
                            "full_name": REPOSITORY,
                            "owner": {"id": 42},
                        }
                    }
                },
                {"outcome": "unknown"},
            ),
        ):
            with self.subTest(changed_identity=changed_identity):
                self.app = FeedbackApp()
                self.app.dispatched = ACTOR
                self.calls.clear()
                self.pull = pull_reply()
                self.pull["head"]["sha"] = "c" * 40
                self.pull.update(changed_identity)
                self.reviews = [
                    {
                        "id": 70,
                        "user": {"id": ACTOR},
                        "state": "COMMENTED",
                        "commit_id": PULL["head_sha"],
                        "body": BODY,
                    }
                ]
                self.attempt()
                self.assertEqual(self.app.result, expected)
                self.assertEqual(self.writes(), [])

    def test_rechecks_controller_pause_after_github_preflight(self):
        def pause():
            self.app.config["global"]["paused"] = True

        self.after_read = pause
        with TemporaryDirectory() as directory:
            controller = Controller(self.app, Journal(Path(directory)))
            controller.publish_review_feedback(self.app.local, self.app.configuration())
        self.assertIsNone(self.app.dispatched)
        self.assertEqual(self.app.result, {"outcome": "paused"})

    def test_reads_final_pull_after_configuration_refresh_and_before_confirmation(self):
        steps = []
        original = self.app.request
        current_configuration = self.app.configuration
        self.after_read = lambda: steps.append("pull")

        def request(method, path, payload=None, **kwargs):
            steps.append(payload["action"])
            return original(method, path, payload, **kwargs)

        def configuration(*, timeout=None):
            if timeout is not None:
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, 3)
                steps.append("configuration")
            return current_configuration(timeout=timeout)

        with (
            TemporaryDirectory() as directory,
            patch.object(self.app, "request", side_effect=request),
            patch.object(self.app, "configuration", side_effect=configuration),
        ):
            controller = Controller(self.app, Journal(Path(directory)))
            controller.publish_review_feedback(self.app.local, self.app.configuration())
        self.assertEqual(
            steps,
            [
                "prepare",
                "pull",
                "configuration",
                "dispatch",
                "configuration",
                "pull",
                "confirm",
                "result",
            ],
        )
        self.assertEqual(self.app.result, {"outcome": "posted", "review_id": 70})

    def test_paging_conflict_retries_configuration_before_posting_one_review(self):
        configuration = self.app.configuration()
        with TemporaryDirectory() as directory:
            controller = Controller(self.app, Journal(Path(directory)))
            with patch.object(
                self.app,
                "configuration",
                side_effect=[ConflictError(), configuration, configuration],
            ) as refresh:
                controller.publish_review_feedback(self.app.local, configuration)
            self.assertEqual(refresh.call_count, 3)
        self.assertEqual(self.app.result, {"outcome": "posted", "review_id": 70})
        self.assertEqual(len(self.writes()), 1)

    def test_rechecks_local_drain_after_confirmation(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory))
            original = self.app.request

            def request(method, path, payload=None, **kwargs):
                response = original(method, path, payload, **kwargs)
                if payload is not None and payload["action"] == "confirm":
                    change(journal.directory, True)
                return response

            with patch.object(self.app, "request", side_effect=request):
                controller = Controller(self.app, journal)
                controller.publish_review_feedback(
                    self.app.local, self.app.configuration()
                )
        self.assertEqual(self.app.dispatched, ACTOR)
        self.assertEqual(self.app.result, {"outcome": "unknown"})
        self.assertEqual(self.writes(), [])

    def test_rechecks_live_pull_and_configuration_after_grant(self):
        def change_head():
            self.pull["head"]["sha"] = "c" * 40

        def change_settings():
            self.app.config["revision"] = "revoked"

        for mutate in (change_head, change_settings):
            with (
                self.subTest(mutate=mutate.__name__),
                TemporaryDirectory() as directory,
            ):
                self.app = FeedbackApp()
                self.pull = pull_reply()
                original = self.app.request

                def request(method, path, payload=None, **kwargs):
                    response = original(method, path, payload, **kwargs)
                    if payload is not None and payload["action"] == "dispatch":
                        mutate()
                    return response

                with patch.object(self.app, "request", side_effect=request):
                    controller = Controller(self.app, Journal(Path(directory)))
                    controller.publish_review_feedback(
                        self.app.local, self.app.configuration()
                    )
                self.assertEqual(self.app.dispatched, ACTOR)
                self.assertEqual(self.app.result, {"outcome": "unknown"})
        self.assertEqual(self.writes(), [])
