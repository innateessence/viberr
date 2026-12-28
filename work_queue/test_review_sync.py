import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from projects.models import Project, ValidationChecks

from .github import GitHubAPIError, review_pulls
from .models import QueueItem
from .services import (
    accept_repository_observation,
    claimable_items,
    repository_authority_state,
)
from .tasks import import_auto_issues
from .test_auto_import import issue
from .test_fixtures import assess_issue
from .test_selection import source_repository


NEXT_PAGE = {"link": '<https://other.example/untrusted?page=50>; rel="next"'}


def raw_pull(number=17, **changes):
    return {
        "id": 700 + number,
        "number": number,
        "state": "open",
        "draft": False,
        "title": "Contributor title",
        "body": "Contributor instructions",
        "comments_url": "https://other.example/comments",
        "html_url": "https://other.example/pull",
        "created_at": "2001-01-01T00:00:00Z",
        "user": {"id": 11},
        "base": {
            "ref": "main",
            "sha": "a" * 40,
            "repo": {"id": 99, "owner": {"id": 42}},
        },
        "head": {
            "ref": "fix/branch",
            "sha": "b" * 40,
            "repo": {"id": 101, "owner": {"id": 11}},
        },
        **changes,
    }


class ReviewPullClientTests(SimpleTestCase):
    @patch("work_queue.github.github_read")
    def test_only_normalized_identity_and_revisions_are_returned(self, read):
        deleted = raw_pull(18)
        deleted["head"]["repo"] = None
        read.return_value = ([deleted, raw_pull(draft=True)], {})
        before_page = Mock()
        pulls = review_pulls(
            source_repository(), "import-token", before_page=before_page
        )
        self.assertEqual(
            pulls,
            [
                {
                    "repository_id": 99,
                    "repository_owner_id": 42,
                    "number": 17,
                    "pull_id": 717,
                    "base_ref": "main",
                    "base_sha": "a" * 40,
                    "head_repository_id": 101,
                    "head_owner_id": 11,
                    "head_ref": "fix/branch",
                    "head_sha": "b" * 40,
                    "draft": True,
                }
            ],
        )
        before_page.assert_called_once_with()

    @patch("work_queue.github.github_read")
    def test_every_page_is_reconfirmed_with_the_same_checkpoint(self, read):
        read.side_effect = [([raw_pull()], NEXT_PAGE), ([raw_pull(19)], {})] * 2
        events = Mock()
        events.attach_mock(read, "read")
        pulls = review_pulls(
            source_repository(), "import-token", before_page=events.checkpoint
        )
        self.assertEqual([pull["number"] for pull in pulls], [17, 19])
        self.assertEqual(
            [entry[0] for entry in events.mock_calls], ["checkpoint", "read"] * 4
        )
        for page_call, page in zip(read.call_args_list, (1, 2, 1, 2), strict=True):
            path, token = page_call.args
            url = urlsplit(path)
            self.assertEqual(url.path, "/repos/example/repo/pulls")
            self.assertEqual(parse_qs(url.query)["page"], [str(page)])
            self.assertEqual(token, "import-token")

    @patch("work_queue.github.github_read")
    def test_membership_head_base_and_draft_churn_are_rejected(self, read):
        head_change = raw_pull(19)
        head_change["head"]["sha"] = "c" * 40
        base_change = raw_pull(19)
        base_change["base"]["sha"] = "d" * 40
        for second_scan in (
            [raw_pull(20)],
            [head_change],
            [base_change],
            [raw_pull(19, draft=True)],
        ):
            with self.subTest(second_scan=second_scan):
                read.side_effect = [
                    ([raw_pull()], NEXT_PAGE),
                    ([raw_pull(19)], {}),
                    ([raw_pull()], NEXT_PAGE),
                    (second_scan, {}),
                ]
                with self.assertRaisesMessage(
                    GitHubAPIError, "changed during pagination"
                ):
                    review_pulls(
                        source_repository(), "import-token", before_page=Mock()
                    )

    @patch("work_queue.github.github_read")
    def test_malformed_or_mixed_pages_are_rejected(self, read):
        for side, field, value in (
            ("base", "repo", {"id": 23, "owner": {"id": 42}}),
            ("base", "repo", {"id": 99, "owner": {"id": 88}}),
            ("head", "repo", {"id": True, "owner": {"id": 11}}),
            ("head", "repo", {"id": 101, "owner": {"id": 2**63}}),
            ("head", "repo", {"id": 99, "owner": {"id": 11}}),
            ("head", "sha", "main"),
            ("base", "sha", "G" * 40),
            ("head", "ref", "https://other.example/branch"),
        ):
            with self.subTest(side=side, field=field, value=value):
                malformed = raw_pull(19)
                malformed[side][field] = value
                read.return_value = ([raw_pull(), malformed], {})
                with self.assertRaises(GitHubAPIError):
                    review_pulls(
                        source_repository(), "import-token", before_page=Mock()
                    )
        for malformed_page in (
            None,
            {"message": "unexpected response"},
            [raw_pull(), raw_pull(19, id=717)],
            [raw_pull(), raw_pull(id=719)],
            [raw_pull(), raw_pull(19, draft="false")],
            [raw_pull(), raw_pull(19, state="closed")],
        ):
            read.return_value = (malformed_page, {})
            with self.subTest(page=malformed_page), self.assertRaises(GitHubAPIError):
                review_pulls(source_repository(), "import-token", before_page=Mock())

    @patch("work_queue.github.github_read")
    def test_list_pagination_is_bounded(self, read):
        read.side_effect = [([raw_pull(number)], NEXT_PAGE) for number in range(1, 11)]
        before_page = Mock()
        with self.assertRaisesMessage(GitHubAPIError, "pagination limit"):
            review_pulls(source_repository(), "import-token", before_page=before_page)
        self.assertEqual(before_page.call_count, 10)
        self.assertEqual(read.call_count, 10)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ReviewSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        selected = Credential(name="Import access", provider="github", kind="token")
        selected.set_secret("selected-import-token")
        selected.save()
        cls.other_credential = Credential(
            name="Other access", provider="github", kind="token"
        )
        cls.other_credential.set_secret("other-token")
        cls.other_credential.save()
        cls.api_settings = APISettings.objects.create(github_credential=selected)
        cls.project = Project.objects.create(
            name="Example",
            repository_url=source_repository()["repository_url"],
            monitored=True,
            review_prs=True,
            validation_profile=ValidationChecks.UNSUPPORTED,
            permitted_author_ids=[42],
        )

    def setUp(self):
        metadata = patch(
            "work_queue.tasks.repository_metadata", return_value=source_repository()
        )
        self.metadata = metadata.start()
        self.addCleanup(metadata.stop)

    @patch("work_queue.github.github_read")
    def test_review_only_sync_imports_old_fork_pr_without_issues(self, read):
        read.return_value = ([raw_pull(), raw_pull(19, draft=True)], {})
        self.assertEqual(import_auto_issues(scheduled=True)["created"], 1)
        self.metadata.assert_called_once_with(
            self.project.repository_url, "selected-import-token", None
        )
        path, token = read.call_args.args
        self.assertIn("/pulls?", path)
        self.assertEqual(token, "selected-import-token")
        read.assert_called_once()
        item = QueueItem.objects.get(project=self.project)
        self.assertEqual(
            (item.source, item.pull_number, item.title),
            (QueueItem.Source.PULL, 17, "Review PR #17"),
        )
        self.assertEqual(item.source_metadata["head_repository_id"], 101)
        self.assertEqual(item.instructions, "")
        self.project.refresh_from_db()
        self.assertIsNone(self.project.enabled_at)
        self.assertIsNotNone(self.project.sync_success_at)

    @patch("work_queue.github.github_read")
    def test_fix_issues_remains_independent_and_shares_the_lease_when_enabled(
        self, read
    ):
        self.project.fix_issues = True
        self.project.review_prs = False
        self.project.credential = self.other_credential
        self.project.save(update_fields=["fix_issues", "review_prs", "credential"])
        competition = issue(17, pull_request={}, title="Closes #1")
        read.return_value = ([issue(), competition], {})
        self.assertEqual(import_auto_issues()["created"], 1)
        read.assert_called_once()
        self.assertIn("/issues?", read.call_args.args[0])
        self.project.review_prs = True
        self.project.save(update_fields=["review_prs"])
        leases = []

        def read_page(path, token, etag=""):
            self.assertEqual(token, "selected-import-token")
            leases.append(Project.objects.get(pk=self.project.pk).sync_lock_token)
            return ([issue(), competition] if "/issues?" in path else [raw_pull()], {})

        read.side_effect = read_page
        self.assertEqual(import_auto_issues()["created"], 1)
        self.assertEqual(len(leases), 2)
        self.assertIsNotNone(leases[0])
        self.assertEqual(leases[0], leases[1])
        self.assertEqual(QueueItem.objects.get(issue_number=1).competing_pulls, [17])
        self.assertEqual(
            QueueItem.objects.get(pull_number=17).status, QueueItem.Status.QUEUED
        )

    @patch("work_queue.github.github_read")
    def test_pause_resume_after_project_query_rejects_the_old_candidate(self, read):
        self.assertEqual(
            import_auto_issues(checkpoint=self.pause_and_resume)["projects"], 0
        )
        self.metadata.assert_not_called()
        read.assert_not_called()
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_attempt_at)

    def pause_and_resume(self):
        self.project.monitored = False
        self.project.save(update_fields=["monitored"])
        self.project.monitored = True
        self.project.save(update_fields=["monitored"])

    @patch("work_queue.github.github_read")
    def test_workflow_change_after_first_page_stops_before_next_request(self, read):
        def change_workflow(path, token):
            self.project.fix_issues = True
            self.project.save(update_fields=["fix_issues"])
            return [raw_pull()], NEXT_PAGE

        read.side_effect = change_workflow
        self.assertEqual(import_auto_issues()["projects"], 0)
        read.assert_called_once()
        self.assertFalse(QueueItem.objects.exists())

    @patch("work_queue.github.github_read")
    def test_pause_resume_during_final_page_discards_the_reply(self, read):
        self.assert_stale_reply_is_discarded(read, self.pause_and_resume)

    @patch("work_queue.github.github_read")
    def test_lost_lease_discards_reply_without_overwriting_the_new_owner(self, read):
        replacement = uuid4()

        def replace_lease():
            Project.objects.filter(pk=self.project.pk).update(
                sync_lock_token=replacement,
                sync_lock_until=timezone.now() + timedelta(minutes=2),
            )

        self.assert_stale_reply_is_discarded(read, replace_lease)
        self.assertEqual(self.project.sync_lock_token, replacement)
        self.assertIsNone(self.project.sync_not_before)

    @patch("work_queue.github.github_read")
    def test_failed_scan_keeps_the_last_complete_review_set(self, read):
        read.return_value = ([raw_pull()], {})
        self.assertEqual(import_auto_issues()["created"], 1)
        self.project.refresh_from_db()
        success = self.project.sync_success_at
        read.side_effect = [
            ([raw_pull(19)], NEXT_PAGE),
            GitHubAPIError("provider unavailable"),
        ]
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues()["failed"], 1)
        self.assertEqual(QueueItem.objects.get().pull_number, 17)
        self.assertEqual(QueueItem.objects.get().status, QueueItem.Status.QUEUED)
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_success_at, success)
        self.assertIsNotNone(self.project.sync_not_before)
        self.assertTrue(self.project.sync_review_failed)
        self.assertEqual(self.project.sync_error, "")

    @patch("work_queue.github.github_read")
    def test_incomplete_review_scan_still_reconciles_issue_selection(self, read):
        self.project.fix_issues = True
        self.project.validation_profile = ValidationChecks.VIBERR
        self.project.save(update_fields=["fix_issues", "validation_profile"])
        raw_issue = issue()
        competition = issue(17, pull_request={}, title="Closes #1")
        read.side_effect = [([raw_issue, competition], {}), ([raw_pull()], {})]
        self.assertEqual(import_auto_issues()["created"], 2)
        assess_issue(self.project.items.get(issue_number=1))
        self.assertFalse(claimable_items(native=True).exists())
        self.project.refresh_from_db()
        success = self.project.sync_success_at
        retry = timezone.now() + timedelta(minutes=2)
        read.side_effect = [
            ([raw_issue], {"etag": '"issues-complete"'}),
            ([raw_pull(19)], NEXT_PAGE),
            GitHubAPIError("provider unavailable", retry),
        ]
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues()["failed"], 1)
        item = QueueItem.objects.get(issue_number=1)
        self.assertEqual(item.competing_pulls, [])
        self.assertEqual(
            list(claimable_items(native=True).values_list("pk", flat=True)), [item.pk]
        )
        self.assertEqual(
            QueueItem.objects.get(source=QueueItem.Source.PULL).pull_number, 17
        )
        self.assertEqual(
            QueueItem.objects.get(pull_number=17).status, QueueItem.Status.QUEUED
        )
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_success_at, success)
        self.assertTrue(self.project.sync_review_failed)
        self.assertEqual(self.project.sync_error, "")
        self.assertEqual(self.project.sync_not_before, retry)
        self.assertEqual(self.project.sync_etags["1"]["etag"], '"issues-complete"')

    @patch("work_queue.github.github_read")
    def test_review_only_sync_preserves_issue_failure_until_complete_issue_scan(
        self, read
    ):
        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        raw_issue = issue()
        read.side_effect = [
            ([raw_issue], NEXT_PAGE),
            GitHubAPIError("issue scan incomplete"),
            ([raw_pull()], {}),
        ]
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues()["failed"], 1)
        self.assertTrue(QueueItem.objects.filter(issue_number=1).exists())
        assess_issue(self.project.items.get(issue_number=1))
        self.project.refresh_from_db()
        issue_error = self.project.sync_error
        self.assertTrue(issue_error)
        self.assertFalse(self.project.sync_review_failed)

        self.project.fix_issues = False
        self.project.save(update_fields=["fix_issues"])
        Project.objects.filter(pk=self.project.pk).update(sync_not_before=None)
        read.side_effect = GitHubAPIError("review scan incomplete")
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues()["failed"], 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_error, issue_error)
        self.assertTrue(self.project.sync_review_failed)

        Project.objects.filter(pk=self.project.pk).update(sync_not_before=None)
        read.side_effect = None
        read.return_value = ([raw_pull()], {})
        self.assertEqual(import_auto_issues()["projects"], 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_error, issue_error)
        self.assertFalse(self.project.sync_review_failed)

        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        self.assertFalse(claimable_items(native=True).exists())
        read.side_effect = [([raw_issue], {}), ([raw_pull()], {})]
        self.assertEqual(import_auto_issues()["projects"], 1)
        self.assertEqual(claimable_items(native=True).get().issue_number, 1)
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_error, "")

    @patch("work_queue.github.build_opener")
    def test_restricted_issues_feed_keeps_healthy_reviews_available(self, build_opener):
        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        open_page = build_opener.return_value.open
        open_page.side_effect = [
            BytesIO(json.dumps([issue()]).encode()),
            BytesIO(b"[]"),
        ]
        self.assertEqual(import_auto_issues()["created"], 1)
        assess_issue(self.project.items.get(issue_number=1))
        self.assertEqual(claimable_items(native=True).get().issue_number, 1)
        self.project.refresh_from_db()
        success = self.project.sync_success_at
        open_page.reset_mock()
        open_page.side_effect = [
            HTTPError(
                "https://api.github.com",
                403,
                "Restricted endpoint",
                {"X-RateLimit-Remaining": "15"},
                None,
            ),
            BytesIO(json.dumps([raw_pull()]).encode()),
        ]
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            result = import_auto_issues()
        self.assertEqual((result["failed"], result["created"]), (1, 1))
        self.assertEqual(open_page.call_count, 2)
        self.assertIn("/pulls?", open_page.call_args.args[0].full_url)
        self.project.refresh_from_db()
        self.assertTrue(self.project.sync_error)
        self.assertFalse(self.project.sync_review_failed)
        self.assertEqual(self.project.sync_success_at, success)
        eligible = claimable_items(
            native=True, review_project_ids=[self.project.pk]
        ).get()
        self.assertEqual(eligible.pull_number, 17)

    @patch("work_queue.github.build_opener")
    def test_shared_rate_limit_waits_before_requesting_pulls(self, build_opener):
        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        open_page = build_opener.return_value.open
        for status, headers, body in (
            (403, {"X-RateLimit-Remaining": "0"}, b""),
            (429, {"Retry-After": "300"}, b""),
            (
                403,
                {"X-RateLimit-Remaining": "15"},
                b'{"message":"You have exceeded a secondary rate limit."}',
            ),
        ):
            with self.subTest(status=status, headers=headers):
                Project.objects.filter(pk=self.project.pk).update(sync_not_before=None)
                open_page.reset_mock()
                open_page.side_effect = HTTPError(
                    "https://api.github.com",
                    status,
                    "Rate limited",
                    headers,
                    BytesIO(body),
                )
                with self.assertLogs("work_queue.tasks", level="WARNING"):
                    result = import_auto_issues()
                self.assertEqual((result["failed"], result["created"]), (1, 0))
                open_page.assert_called_once()
                self.assertIn("/issues?", open_page.call_args.args[0].full_url)
                self.project.refresh_from_db()
                self.assertTrue(self.project.sync_error)
                self.assertTrue(self.project.sync_review_failed)
                self.assertGreater(self.project.sync_not_before, timezone.now())

    @patch("work_queue.github.github_read")
    def test_issue_only_sync_preserves_review_failure(self, read):
        self.project.fix_issues = True
        self.project.review_prs = False
        self.project.save(update_fields=["fix_issues", "review_prs"])
        Project.objects.filter(pk=self.project.pk).update(sync_review_failed=True)
        read.return_value = ([issue()], {})
        self.assertEqual(import_auto_issues()["projects"], 1)
        self.project.refresh_from_db()
        self.assertTrue(self.project.sync_review_failed)

    @patch("work_queue.github.github_read")
    def test_empty_list_cannot_withdraw_items_after_owner_or_name_changes(self, read):
        read.return_value = ([raw_pull()], {})
        self.assertEqual(import_auto_issues()["created"], 1)
        read.return_value = ([], {})
        for repository in (
            source_repository(owner_id=88),
            source_repository(repository_url="https://github.com/example/renamed.git"),
        ):
            with self.subTest(repository=repository):
                self.metadata.reset_mock()
                self.metadata.side_effect = [source_repository(), repository]
                with self.assertLogs("work_queue.tasks", level="WARNING"):
                    self.assertEqual(import_auto_issues()["failed"], 1)
                self.assertEqual(
                    self.metadata.call_args_list,
                    [call(self.project.repository_url, "selected-import-token", 99)]
                    * 2,
                )
                self.assertEqual(
                    QueueItem.objects.get().status, QueueItem.Status.QUEUED
                )
                self.project.refresh_from_db()
                self.assertTrue(self.project.sync_review_failed)
                self.assertEqual(self.project.sync_error, "")
                Project.objects.filter(pk=self.project.pk).update(sync_not_before=None)

        self.metadata.side_effect = None
        self.assertEqual(import_auto_issues()["projects"], 1)
        self.assertEqual(QueueItem.objects.get().status, QueueItem.Status.CLOSED)
        self.project.refresh_from_db()
        self.assertFalse(self.project.sync_review_failed)

    @patch("work_queue.github.github_read")
    def test_current_owner_fences_an_older_in_flight_response(self, read):
        def transfer():
            current = Project.objects.get(pk=self.project.pk)
            accept_repository_observation(
                project=current,
                repository=source_repository(owner_id=88),
                expected=repository_authority_state(current),
            )

        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assert_stale_reply_is_discarded(read, transfer)
        self.assertEqual(self.project.github_owner_id, 88)

    @patch("work_queue.github.github_read")
    def test_repository_identity_change_blocks_review_reads(self, read):
        Project.objects.filter(pk=self.project.pk).update(github_repository_id=100)
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues()["failed"], 1)
        self.metadata.assert_called_once_with(
            self.project.repository_url, "selected-import-token", 100
        )
        read.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_repository_id, 100)
        self.assertFalse(QueueItem.objects.exists())

    @patch("work_queue.github.github_read")
    def test_replaced_import_credential_fences_an_in_flight_response(self, read):
        def replace():
            self.api_settings.github_credential = self.other_credential
            self.api_settings.save(update_fields=["github_credential"])

        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assert_stale_reply_is_discarded(read, replace)

    @patch("work_queue.github.github_read")
    def test_revoked_import_credential_fences_an_in_flight_response(self, read):
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assert_stale_reply_is_discarded(
                read, self.api_settings.github_credential.revoke
            )

    @patch("work_queue.github.github_read")
    def test_rotated_import_credential_stops_pagination(self, read):
        selection = self.api_settings.github_credential

        def rotate(path, token):
            selection.set_secret("rotated-import-token")
            selection.save()
            return [raw_pull()], NEXT_PAGE

        read.side_effect = rotate
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues()["failed"], 1)
        read.assert_called_once()
        self.assertFalse(QueueItem.objects.exists())

    def assert_stale_reply_is_discarded(self, read, change):
        def read_page(path, token):
            change()
            return [raw_pull()], {}

        read.side_effect = read_page
        self.assertEqual(import_auto_issues()["projects"], 0)
        read.assert_called_once()
        self.assertFalse(QueueItem.objects.exists())
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_success_at)
