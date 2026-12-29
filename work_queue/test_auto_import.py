import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import ANY, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from projects.models import Project
from runner_control.models import RunnerIdentity
from runner_control.test_support import approve_test_project, provision_test_profile

from .github import (
    GitHubAPIError,
    NoRedirect,
    issue_data,
    open_pull_references,
    repository_issues,
    repository_metadata,
)
from .models import IssueDecision, QueueItem
from .test_fixtures import assess_issue
from .test_selection import source_issue, source_repository
from .services import (
    claim_next,
    finish_item,
    import_issue,
    refresh_issue_for_launch,
    requeue_items,
)
from .tasks import import_auto_issues


def issue(number=1, **changes):
    data = {
        "number": number,
        "title": f"Issue {number}",
        "body": "Issue context",
        "state": "open",
        "id": 1000 + number,
        "user": {"id": 42, "login": "owner"},
        "labels": [],
        **{
            key: value
            for key, value in source_issue(number).items()
            if key not in ("number", "title", "body", "state")
        },
    }
    data.update(changes)
    return data


class GitHubClientTests(SimpleTestCase):
    def response(self, data):
        return BytesIO(json.dumps(data).encode())

    @patch("work_queue.github.github_read")
    def test_public_repository_requires_explicit_consistent_github_visibility(
        self, read
    ):
        url = "https://github.com/example/repo.git"
        data = {
            "id": 99,
            "owner": {"id": 42},
            "html_url": url,
            "default_branch": "main",
        }
        for flags in (
            {},
            {"private": False},
            {"visibility": "public"},
            {"private": False, "visibility": "internal"},
            {"private": True, "visibility": "public"},
        ):
            read.return_value = {**data, **flags}, {}
            self.assertNotIn("public", repository_metadata(url, "fixture-token"))
        read.return_value = {**data, "private": False, "visibility": "public"}, {}
        self.assertIs(repository_metadata(url, "fixture-token")["public"], True)

    @patch("work_queue.github.build_opener")
    def test_fetches_every_page_with_authentication(self, build_opener):
        opener = build_opener.return_value
        first = [issue(number) for number in range(1, 101)]
        opener.open.side_effect = [self.response(first), self.response([issue(101)])]
        results = list(
            repository_issues("https://github.com/example/repo.git", "api-token")
        )
        self.assertEqual(len(results), 101)
        request = opener.open.call_args_list[0].args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer api-token")
        self.assertEqual(urlsplit(request.full_url).netloc, "api.github.com")
        self.assertEqual(urlsplit(request.full_url).path, "/repos/example/repo/issues")
        query = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(query["state"], ["all"])
        self.assertEqual(query["per_page"], ["100"])
        second = opener.open.call_args_list[1].args[0]
        self.assertEqual(parse_qs(urlsplit(second.full_url).query)["page"], ["2"])
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 30)

    @patch("work_queue.github.build_opener")
    def test_skips_pull_requests_and_accepts_null_body(self, build_opener):
        data = [issue(1, pull_request={}), issue(2, body=None, state="closed")]
        build_opener.return_value.open.return_value = self.response(data)
        results = list(repository_issues("https://github.com/example/repo", "token"))
        self.assertEqual(
            [
                {key: result[key] for key in ("number", "title", "body", "state")}
                for result in results
            ],
            [{"number": 2, "title": "Issue 2", "body": "", "state": "closed"}],
        )

    @patch("work_queue.github.build_opener")
    def test_http_errors_do_not_expose_response_or_token(self, build_opener):
        build_opener.return_value.open.side_effect = HTTPError(
            "https://api.github.com", 403, "private-token", {}, None
        )
        with self.assertRaisesMessage(GitHubAPIError, "GitHub returned HTTP 403."):
            list(repository_issues("https://github.com/example/repo", "private-token"))

    @patch("work_queue.github.build_opener")
    def test_network_error_is_reported(self, build_opener):
        build_opener.return_value.open.side_effect = URLError("connection failed")
        with self.assertRaises(GitHubAPIError):
            list(repository_issues("https://github.com/example/repo", "token"))

    @patch("work_queue.github.build_opener")
    def test_invalid_response_is_rejected(self, build_opener):
        build_opener.return_value.open.return_value = self.response(
            {"message": "error"}
        )
        with self.assertRaises(GitHubAPIError):
            list(repository_issues("https://github.com/example/repo", "token"))

    def test_redirects_are_not_followed_with_credentials(self):
        self.assertIsNone(
            NoRedirect().redirect_request(
                None, None, 302, "", {}, "https://example.com"
            )
        )

    def test_issue_revision_tracks_normalized_source(self):
        raw = issue(labels=[{"name": "bug"}, {"name": "ready"}])
        detail = {
            **raw,
            "labels": list(reversed(raw["labels"])),
            "reactions": {"total_count": 19},
            "user": {**raw["user"], "avatar_url": "https://example.com/avatar"},
        }
        revision = issue_data(raw)["revision"]
        self.assertEqual(issue_data(detail)["revision"], revision)
        for changes in (
            {"body": "Updated reproduction"},
            {"labels": [{"name": "question"}]},
            {"assignees": [{"id": 12}]},
            {"updated_at": (timezone.now() + timedelta(hours=1)).isoformat()},
        ):
            self.assertNotEqual(issue_data({**raw, **changes})["revision"], revision)

    @patch("work_queue.github.github_read")
    def test_fresh_open_pull_scan_checks_every_page_and_includes_drafts(self, read):
        unrelated = issue(91, title="Unrelated", body="", draft=True)
        draft = issue(92, title="Fixes Example/Repo#3", body="fixes #4", draft=True)
        read.side_effect = [([unrelated], {"link": 'rel="next"'}), ([draft], {})]
        self.assertEqual(
            open_pull_references("https://github.com/example/repo.git", "token"),
            {3: {92}, 4: {92}},
        )
        self.assertIn("/pulls?state=open", read.call_args.args[0])
        self.assertIn("page=2", read.call_args.args[0])

    @patch("work_queue.github.github_read")
    def test_fresh_open_pull_scan_rejects_partial_evidence(self, read):
        read.side_effect = [
            ([issue(92, body="Fixes #3")], {"link": 'rel="next"'}),
            GitHubAPIError("provider unavailable"),
        ]
        with self.assertRaises(GitHubAPIError):
            open_pull_references("https://github.com/example/repo.git", "token")


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class AutoImportTests(TestCase):
    def setUp(self):
        metadata = patch(
            "work_queue.tasks.repository_metadata",
            side_effect=lambda url, token, identity=None: dict(
                repository_id=99, owner_id=42, repository_url=url, default_branch="main"
            ),
        )
        metadata.start()
        self.addCleanup(metadata.stop)
        self.project = Project.objects.create(
            name="Auto",
            repository_url="https://github.com/example/auto",
            monitored=True,
            fix_issues=True,
            github_repository_id=99,
            github_owner_id=42,
            base_branch="main",
        )
        self.manual = Project.objects.create(
            name="Manual", repository_url="https://github.com/example/manual"
        )
        credential = Credential(name="API token", provider="github", kind="token")
        credential.set_secret("selected-private-token")
        credential.save()
        APISettings.objects.create(github_credential=credential)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_first_scheduled_sync_runs_immediately(self, fetch):
        result = import_auto_issues(scheduled=True)
        self.assertEqual(result["projects"], 1)
        self.assertIsNotNone(APISettings.objects.get().last_auto_sync_at)
        fetch.assert_called_once()

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_scheduled_sync_waits_for_each_supported_interval(self, fetch):
        now = timezone.now()
        for hours in [1, 4, 8, 12, 24]:
            with self.subTest(hours=hours):
                last_sync = now - timedelta(hours=hours) + timedelta(seconds=1)
                APISettings.objects.update(
                    auto_sync_interval_seconds=hours * 3600, last_auto_sync_at=last_sync
                )
                with patch("work_queue.services.timezone.now", return_value=now):
                    self.assertTrue(import_auto_issues(scheduled=True)["skipped"])
                fetch.assert_not_called()

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_scheduled_sync_runs_at_each_supported_interval(self, fetch):
        now = timezone.now()
        for hours in [1, 4, 8, 12, 24]:
            with self.subTest(hours=hours):
                last_sync = now - timedelta(hours=hours)
                APISettings.objects.update(
                    auto_sync_interval_seconds=hours * 3600, last_auto_sync_at=last_sync
                )
                with patch("work_queue.services.timezone.now", return_value=now):
                    self.assertEqual(import_auto_issues(scheduled=True)["projects"], 1)
                self.assertEqual(APISettings.objects.get().last_auto_sync_at, now)
                fetch.assert_called_once()
                fetch.reset_mock()

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_duplicate_scheduled_sync_is_skipped(self, fetch):
        import_auto_issues(scheduled=True)
        self.assertTrue(import_auto_issues(scheduled=True)["skipped"])
        fetch.assert_called_once()

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_shortening_interval_applies_to_next_check(self, fetch):
        last_sync = timezone.now() - timedelta(hours=5)
        APISettings.objects.update(
            auto_sync_interval_seconds=86400, last_auto_sync_at=last_sync
        )
        self.assertTrue(import_auto_issues(scheduled=True)["skipped"])
        APISettings.objects.update(auto_sync_interval_seconds=14400)
        self.assertEqual(import_auto_issues(scheduled=True)["projects"], 1)
        fetch.assert_called_once()

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_manual_sync_bypasses_interval_without_postponing_scheduled_sync(
        self, fetch
    ):
        last_sync = timezone.now()
        APISettings.objects.update(
            auto_sync_interval_seconds=86400, last_auto_sync_at=last_sync
        )
        self.assertEqual(import_auto_issues()["projects"], 1)
        self.assertEqual(APISettings.objects.get().last_auto_sync_at, last_sync)
        fetch.assert_called_once()

    @override_settings(VIBERR_CREDENTIAL_KEY="")
    @patch("work_queue.tasks.repository_issues")
    def test_skipped_scheduled_sync_does_not_advance_timer(self, fetch):
        with self.assertLogs("work_queue.tasks", level="ERROR"):
            self.assertTrue(import_auto_issues(scheduled=True)["skipped"])
        self.assertIsNone(APISettings.objects.get().last_auto_sync_at)
        fetch.assert_not_called()

    @patch("work_queue.tasks.repository_issues", side_effect=GitHubAPIError("failed"))
    def test_failed_import_waits_until_next_scheduled_sync(self, fetch):
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues(scheduled=True)["failed"], 1)
        self.assertTrue(import_auto_issues(scheduled=True)["skipped"])
        fetch.assert_called_once()

    @patch("work_queue.tasks.repository_issues")
    def test_import_uses_selected_token_and_requires_both_switches(self, fetch):
        Project.objects.create(
            name="Monitored without issue fixes",
            repository_url="https://github.com/example/monitored",
            monitored=True,
        )
        Project.objects.create(
            name="Paused with issue fixes",
            repository_url="https://github.com/example/paused",
            fix_issues=True,
        )
        fetch.return_value = [issue()]
        result = import_auto_issues()
        fetch.assert_called_once_with(
            self.project.repository_url,
            "selected-private-token",
            etags={},
            before_page=ANY,
            competing_pulls={},
        )
        item = QueueItem.objects.get()
        self.assertEqual(item.source, QueueItem.Source.GITHUB)
        self.assertEqual(item.instructions, "Issue context")
        self.assertEqual(item.issue_number, 1)
        self.assertEqual(item.issue_repository, self.project.repository_url)
        self.assertEqual(result["created"], 1)

    @patch("work_queue.tasks.repository_issues")
    def test_repeated_import_refreshes_without_duplicates(self, fetch):
        fetch.return_value = [issue()]
        import_auto_issues()
        fetch.return_value = [
            issue(title="Updated title", body="Updated context", state="closed")
        ]
        result = import_auto_issues()
        item = QueueItem.objects.get()
        self.assertEqual(item.title, "Updated title")
        self.assertEqual(item.instructions, "Updated context")
        self.assertEqual(item.issue_state, "closed")
        self.assertEqual(item.status, QueueItem.Status.CLOSED)
        self.assertEqual(result["created"], 0)

    @patch("work_queue.tasks.repository_issues")
    def test_scheduled_sync_closes_queued_issue(self, fetch):
        fetch.return_value = [issue()]
        import_auto_issues()
        fetch.return_value = [issue(state="closed")]
        import_auto_issues(scheduled=True)
        item = QueueItem.objects.get()
        self.assertEqual(item.status, QueueItem.Status.CLOSED)
        self.assertIsNotNone(item.finished_at)
        self.assertIsNone(claim_next())

    @patch("work_queue.tasks.repository_issues")
    def test_initially_closed_issue_is_not_queued(self, fetch):
        fetch.return_value = [issue(state="closed")]
        import_auto_issues()
        self.assertEqual(QueueItem.objects.get().status, QueueItem.Status.CLOSED)
        self.assertFalse(
            QueueItem.objects.filter(status=QueueItem.Status.QUEUED).exists()
        )

    @patch("work_queue.tasks.repository_issues")
    def test_closed_issue_leaves_queued_filter_and_counts(self, fetch):
        profile = provision_test_profile(
            RunnerIdentity.objects.create(name="closed-issue-count")
        )
        approve_test_project(self.project, profile, publish_prs=True)
        fetch.return_value = [issue(), issue(2)]
        import_auto_issues()
        fetch.return_value = [issue(state="closed"), issue(2)]
        import_auto_issues()
        assess_issue(self.project.items.get(issue_number=2))
        response = self.client.get(reverse("index"), {"status": "queued"})
        self.assertEqual([item.issue_number for item in response.context["items"]], [2])
        self.assertEqual(response.context["queue_total"], 1)
        self.assertEqual(response.context["queue_count"], 1)
        closed = self.client.get(reverse("index"), {"status": "closed"})
        self.assertEqual([item.issue_number for item in closed.context["items"]], [1])
        self.assertContains(closed, "status-closed")

    @patch("work_queue.tasks.repository_issues")
    def test_reopening_unexecuted_issue_restores_same_queue_item(self, fetch):
        fetch.return_value = [issue(state="closed")]
        import_auto_issues()
        original = QueueItem.objects.get()
        fetch.return_value = [issue(title="Reopened", body="New context")]
        result = import_auto_issues()
        item = QueueItem.objects.get()
        self.assertEqual(item.pk, original.pk)
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertIsNone(item.finished_at)
        self.assertEqual(item.title, "Reopened")
        self.assertEqual(item.instructions, "New context")
        self.assertEqual(result["created"], 0)
        assess_issue(item)
        self.assertEqual(claim_next().pk, item.pk)

    @patch("work_queue.tasks.repository_issues")
    def test_repeated_closed_sync_preserves_closure_time(self, fetch):
        fetch.return_value = [issue(state="closed")]
        import_auto_issues()
        original = QueueItem.objects.get()
        import_auto_issues()
        self.assertEqual(QueueItem.objects.get().finished_at, original.finished_at)

    @patch("work_queue.tasks.repository_issues")
    def test_closure_and_reopening_preserve_execution_outcomes(self, fetch):
        for status in [
            QueueItem.Status.RUNNING,
            QueueItem.Status.SUCCEEDED,
            QueueItem.Status.FAILED,
        ]:
            with self.subTest(status=status):
                fetch.return_value = [issue()]
                import_auto_issues()
                item = QueueItem.objects.get()
                finished = (
                    timezone.now() if status != QueueItem.Status.RUNNING else None
                )
                QueueItem.objects.filter(pk=item.pk).update(
                    status=status,
                    finished_at=finished,
                    result_url="https://github.com/example/auto/pull/9",
                )
                fetch.return_value = [issue(state="closed")]
                import_auto_issues()
                item.refresh_from_db()
                self.assertEqual(item.status, status)
                self.assertEqual(item.finished_at, finished)
                fetch.return_value = [issue()]
                import_auto_issues()
                item.refresh_from_db()
                self.assertEqual(item.status, status)
                self.assertEqual(
                    item.result_url, "https://github.com/example/auto/pull/9"
                )

    @patch("work_queue.tasks.repository_issues")
    def test_project_failure_does_not_stop_remaining_projects(self, fetch):
        other = Project.objects.create(
            name="Second",
            repository_url="https://github.com/example/second",
            monitored=True,
            fix_issues=True,
            github_repository_id=99,
            github_owner_id=42,
            base_branch="main",
        )
        fetch.side_effect = [GitHubAPIError("failed"), [issue()]]
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            result = import_auto_issues()
        self.assertEqual(QueueItem.objects.get().project, other)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["projects"], 1)

    @patch("work_queue.tasks.repository_issues")
    def test_missing_selection_skips_network_access(self, fetch):
        APISettings.objects.all().delete()
        self.assertTrue(import_auto_issues()["skipped"])
        fetch.assert_not_called()

    @patch("work_queue.tasks.repository_metadata")
    def test_revoked_import_credential_is_never_decrypted(self, metadata):
        APISettings.objects.get().github_credential.revoke()
        with (
            self.assertLogs("work_queue.tasks", level="INFO"),
            patch.object(Credential, "get_secret") as decrypt,
        ):
            self.assertTrue(import_auto_issues()["skipped"])
        decrypt.assert_not_called()
        metadata.assert_not_called()

    @patch("work_queue.github.github_read")
    def test_revocation_during_page_discards_issue_and_cursor(self, read):
        def revoke(path, token, etag):
            APISettings.objects.get().github_credential.revoke()
            return [issue()], {"etag": '"uncommitted"'}

        read.side_effect = revoke
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            self.assertEqual(import_auto_issues()["failed"], 1)
        self.assertFalse(QueueItem.objects.exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_etags, {})
        self.assertIsNone(self.project.sync_success_at)

    @patch("work_queue.github.github_read")
    def test_rotation_during_pull_only_page_stops_before_next_request(self, read):
        def rotate(path, token, etag):
            credential = APISettings.objects.get().github_credential
            credential.set_secret("replacement-private-token")
            credential.save()
            pulls = [
                issue(n, pull_request={}, body="Fixes #103") for n in range(1, 101)
            ]
            return pulls, {"etag": '"uncommitted"'}

        read.side_effect = rotate
        with self.assertLogs("work_queue.tasks", level="WARNING") as logs:
            self.assertEqual(import_auto_issues()["failed"], 1)
        read.assert_called_once()
        self.assertNotIn("private-token", str(logs.output))
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_success_at)
        self.assertFalse(IssueDecision.objects.exists())

    @patch("work_queue.github.github_read")
    def test_sync_records_decisions_once_and_removes_closed_competition(self, read):
        assigned = issue(1, assignees=[{"id": 52}], title="Unused issue title")
        candidate = issue(2, body="Unused issue body")
        unrelated = issue(3)
        held = issue(4, labels=[{"name": "viberr:hold"}], assignees=[{"id": 52}])
        pull = issue(
            9,
            pull_request={},
            draft=True,
            body=(
                "Closes HTTPS://GITHUB.COM/Example/Auto/issues/2. "
                "Other/repo#3 and https://github.com/other/repo/issues/3. "
                "selected-private-token"
            ),
        )
        read.return_value = (
            [assigned, candidate, unrelated, held, pull],
            {"etag": '"v1"'},
        )
        self.assertEqual(import_auto_issues()["projects"], 1)
        read.return_value = (None, {"not_modified": "true"})
        self.assertEqual(import_auto_issues()["projects"], 1)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(QueueItem.objects.get(issue_number=2).competing_pulls, [9])
        self.assertEqual(QueueItem.objects.get(issue_number=3).competing_pulls, [])
        self.assertEqual(IssueDecision.objects.count(), 2)

        self.project.name = "Auto selected-private-token"
        self.project.save(update_fields=["name"])
        response = self.client.get(reverse("runner_plan_history"))
        self.assertContains(response, "Auto [redacted]")
        self.assertContains(response, "Issue is already assigned on GitHub.")
        self.assertContains(
            response, "Open pull request #9 already references this issue."
        )
        for text in (
            "Unused issue title",
            "Unused issue body",
            "selected-private-token",
        ):
            self.assertNotContains(response, text)
        filtered = self.client.get(
            reverse("runner_plan_history"), {"state": "completed"}
        )
        self.assertNotContains(filtered, "Skipped GitHub issues")

        read.return_value = (
            [assigned, candidate, unrelated, held, dict(pull, state="closed")],
            {"etag": '"v2"'},
        )
        self.assertEqual(import_auto_issues()["projects"], 1)
        assess_issue(self.project.items.get(issue_number=2))
        self.assertEqual(claim_next().issue_number, 2)
        self.assertEqual(IssueDecision.objects.count(), 2)

    @patch("work_queue.github.github_read")
    def test_queued_legacy_revision_is_replaced_by_normalized_sync(self, read):
        import_issue(project=self.project, **source_issue(revision="f" * 64))
        raw = issue()
        read.return_value = ([raw], {})
        self.assertEqual(import_auto_issues()["projects"], 1)
        assess_issue(self.project.items.get(issue_number=1))
        self.assertEqual(claim_next().issue_revision, issue_data(raw)["revision"])

    @patch("work_queue.github.github_read")
    def test_unchanged_sync_preserves_legacy_running_revision_until_launch(self, read):
        raw = issue()
        legacy = issue_data(raw)
        legacy.pop("revision_version")
        legacy["revision"] = "f" * 64
        import_issue(project=self.project, **legacy)
        assess_issue(self.project.items.get(issue_number=1))
        claimed = claim_next()
        read.return_value = ([raw], {})
        self.assertEqual(import_auto_issues()["projects"], 1)
        claimed.refresh_from_db()
        self.assertEqual(claimed.issue_revision, legacy["revision"])

        source = dict(item_id=claimed.pk, claim_token=claimed.claim_token, token="test")
        with (
            patch(
                "work_queue.github.repository_metadata",
                return_value=source_repository(
                    repository_url=self.project.repository_url
                ),
            ),
            patch("work_queue.github.issue_comments", return_value=[]),
            patch(
                "work_queue.github.read_issue", return_value=issue_data(raw)
            ) as fresh,
        ):
            snapshot = refresh_issue_for_launch(**source)
            self.assertEqual(snapshot["revision"], legacy["revision"])
            fresh.return_value = issue_data({**raw, "body": "Changed requirements"})
            with self.assertRaisesMessage(ValidationError, "instructions changed"):
                refresh_issue_for_launch(**source)
        claimed.refresh_from_db()
        self.assertEqual(claimed.source_snapshot, snapshot)
        self.assertNotEqual(claimed.issue_revision, legacy["revision"])

    @patch("work_queue.github.github_read")
    def test_immediate_retry_adopts_normalized_revision_after_unchanged_sync(
        self, read
    ):
        raw = issue()
        parsed = issue_data(raw)
        legacy = {
            key: value for key, value in parsed.items() if key != "revision_version"
        }
        legacy["revision"] = "f" * 64
        import_issue(project=self.project, **legacy)
        assess_issue(self.project.items.get(issue_number=1))
        first = claim_next()
        read.return_value = ([raw], {})
        self.assertEqual(import_auto_issues()["projects"], 1)

        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=first.pk)), 1)
        self.assertIsNone(claim_next())
        assess_issue(self.project.items.get(issue_number=1))
        second = claim_next()
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(second.issue_revision, parsed["revision"])
        self.assertEqual(second.source_snapshot["revision"], parsed["revision"])
        self.assertEqual(second.source_snapshot["metadata"]["revision_version"], 2)

    @override_settings(VIBERR_CREDENTIAL_KEY="")
    @patch("work_queue.tasks.repository_issues")
    def test_missing_encryption_key_does_not_expose_secret(self, fetch):
        with self.assertLogs("work_queue.tasks", level="ERROR") as logs:
            self.assertTrue(import_auto_issues()["skipped"])
        fetch.assert_not_called()
        self.assertNotIn("selected-private-token", str(logs.output))

    def test_import_preserves_completed_work_and_claim_checkout(self):
        import_issue(project=self.project, **issue())
        assess_issue(self.project.items.get(issue_number=1))
        claimed = claim_next()
        finish_item(
            item_id=claimed.pk, claim_token=claimed.claim_token, status="succeeded"
        )
        import_issue(project=self.project, **issue(title="New title", body="New text"))
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "succeeded")
        self.assertEqual(claimed.instructions, "Issue context")
        self.assertEqual(claimed.repository_url, self.project.repository_url)
        self.assertIsNone(claim_next())

    def test_repository_change_keeps_issue_identity_separate(self):
        import_issue(project=self.project, **issue())
        Project.objects.filter(pk=self.project.pk).update(
            repository_url="https://github.com/example/renamed.git"
        )
        self.project.refresh_from_db()
        import_issue(project=self.project, **issue())
        self.assertEqual(QueueItem.objects.count(), 1)

    def test_same_number_in_different_projects_is_imported(self):
        import_issue(project=self.project, **issue())
        import_issue(project=self.manual, **issue())
        self.assertEqual(QueueItem.objects.count(), 2)

    def test_long_issue_titles_do_not_block_import(self):
        import_issue(project=self.project, **issue(title="x" * 256))
        self.assertEqual(len(QueueItem.objects.get().title), 200)

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_discovery_continues_while_native_execution_is_paused(self, fetch):
        from runner_control.settings_models import RunnerSettings

        RunnerSettings.objects.filter(pk=1).update(enabled=False, paused=True)
        self.assertEqual(import_auto_issues()["projects"], 1)
        fetch.assert_called_once()

    @patch("work_queue.tasks.repository_issues", return_value=[])
    def test_per_project_lease_prevents_overlapping_manual_sync(self, fetch):
        nested = []

        def repository(url, token, identity):
            nested.append(import_auto_issues())
            return dict(
                repository_id=99, owner_id=42, repository_url=url, default_branch="main"
            )

        with patch("work_queue.tasks.repository_metadata", side_effect=repository):
            self.assertEqual(import_auto_issues()["projects"], 1)
        self.assertEqual(nested[0]["projects"], 0)
        fetch.assert_called_once()

    @patch("work_queue.tasks.repository_metadata")
    def test_pause_after_project_scan_prevents_acquiring_a_lease(self, metadata):
        def pause():
            self.project.monitored = False
            self.project.save(update_fields=["monitored"])

        result = import_auto_issues(checkpoint=pause)
        self.assertEqual(result["projects"], 0)
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_attempt_at)
        metadata.assert_not_called()

    @patch("work_queue.tasks.repository_issues")
    def test_pause_during_repository_lookup_discards_metadata(self, fetch):
        def repository(url, token, identity):
            self.project.fix_issues = False
            self.project.save(update_fields=["fix_issues"])
            return dict(
                repository_id=99,
                owner_id=777,
                repository_url=url,
                default_branch="main",
            )

        with patch("work_queue.tasks.repository_metadata", side_effect=repository):
            self.assertEqual(import_auto_issues()["projects"], 0)
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 42)
        self.assertEqual(self.project.github_authority_version, 0)
        self.assertIsNone(self.project.sync_lock_token)
        fetch.assert_not_called()

    @patch("work_queue.tasks.repository_issues")
    def test_pause_then_resume_disallows_pending_issue_pages(self, fetch):
        import_issue(project=self.project, **issue())

        def stale_page(url, token, *, etags, before_page, competing_pulls):
            before_page()
            self.project.monitored = False
            self.project.save(update_fields=["monitored"])
            self.project.monitored = True
            self.project.save(update_fields=["monitored"])
            etags["1"] = {"etag": "stale"}
            return [issue(state="closed", title="Outdated reply")]

        fetch.side_effect = stale_page
        result = import_auto_issues()
        self.assertEqual(
            result, {"projects": 0, "created": 0, "failed": 0, "skipped": False}
        )
        item = QueueItem.objects.get(project=self.project)
        self.assertEqual(item.title, "Issue 1")
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_success_at)
        self.assertIsNone(self.project.sync_not_before)
        self.assertEqual(self.project.sync_etags, {})

        fetch.side_effect = None
        fetch.return_value = [issue(title="Fresh reply")]
        self.assertEqual(import_auto_issues()["projects"], 1)
        item.refresh_from_db()
        self.assertEqual(item.title, "Fresh reply")

    @patch("work_queue.github.github_read")
    def test_pause_after_page_of_pull_requests_stops_pagination(self, read):
        def first_page(path, token, etag):
            self.assertEqual(parse_qs(urlsplit(path).query)["page"], ["1"])
            self.project.monitored = False
            self.project.save(update_fields=["monitored"])
            return [{"pull_request": {}}] * 100, {"etag": '"pending-page"'}

        read.side_effect = first_page
        result = import_auto_issues()
        read.assert_called_once()
        self.assertEqual(result["projects"], 0)
        self.assertEqual(result["failed"], 0)
        self.assertFalse(QueueItem.objects.exists())
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_success_at)
        self.assertEqual(self.project.sync_etags, {})

    @patch("work_queue.tasks.repository_issues")
    def test_pausing_after_last_issue_does_not_finalize_sync(self, fetch):
        def pages(url, token, *, etags, before_page, competing_pulls):
            before_page()
            yield issue()
            etags["1"] = {"etag": "uncommitted"}
            self.project.monitored = False
            self.project.save(update_fields=["monitored"])

        fetch.side_effect = pages
        result = import_auto_issues()
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["projects"], 0)
        self.assertIsNone(APISettings.objects.get().last_auto_sync_success_at)
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_success_at)
        self.assertEqual(self.project.sync_etags, {})

    @patch("work_queue.tasks.repository_issues", side_effect=GitHubAPIError("offline"))
    def test_failed_attempt_does_not_advance_success_timestamp(self, fetch):
        last_success = timezone.now() - timedelta(days=1)
        APISettings.objects.update(last_auto_sync_success_at=last_success)
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            import_auto_issues()
        self.assertEqual(
            APISettings.objects.get().last_auto_sync_success_at, last_success
        )
        self.project.refresh_from_db()
        self.assertIsNone(self.project.sync_success_at)
        self.assertIsNotNone(self.project.sync_attempt_at)
        self.assertIsNotNone(self.project.sync_not_before)

    @patch("work_queue.tasks.repository_issues")
    def test_rename_binds_legacy_identity_without_duplicating_work(self, fetch):
        old = QueueItem.objects.create(
            project=self.project,
            source="github",
            issue_number=1,
            issue_repository=self.project.repository_url,
            title="Legacy",
        )
        fetch.return_value = [issue()]
        renamed = "https://github.com/example/renamed.git"
        repository = dict(
            repository_id=99, owner_id=42, repository_url=renamed, default_branch="main"
        )
        with patch("work_queue.tasks.repository_metadata", return_value=repository):
            import_auto_issues()
        self.assertEqual(QueueItem.objects.count(), 1)
        old.refresh_from_db()
        self.assertEqual(old.github_repository_id, 99)
        self.assertEqual(old.issue_repository, renamed)

    @patch("work_queue.tasks.repository_issues")
    def test_blank_base_follows_changed_remote_default_for_new_claims(self, fetch):
        Project.objects.filter(pk=self.project.pk).update(base_branch="")
        repository = dict(
            repository_id=99,
            owner_id=42,
            repository_url=self.project.repository_url,
            default_branch="main",
        )
        fetch.return_value = [issue(1)]
        with patch("work_queue.tasks.repository_metadata", return_value=repository):
            import_auto_issues()
        assess_issue(self.project.items.get(issue_number=1))
        first = claim_next()
        self.assertEqual(first.base_branch, "main")
        self.project.refresh_from_db()
        self.assertEqual(self.project.base_branch, "")
        self.assertEqual(self.project.github_default_branch, "main")
        fetch.return_value = [issue(1), issue(2)]
        with patch(
            "work_queue.tasks.repository_metadata",
            return_value={**repository, "default_branch": "trunk"},
        ):
            import_auto_issues()
        assess_issue(self.project.items.get(issue_number=2))
        self.assertEqual(claim_next().base_branch, "trunk")
        first.refresh_from_db()
        self.assertEqual(first.base_branch, "main")
        self.project.refresh_from_db()
        self.assertEqual(self.project.base_branch, "")

    @patch("work_queue.tasks.repository_issues")
    def test_explicit_base_overrides_remote_default(self, fetch):
        Project.objects.filter(pk=self.project.pk).update(base_branch="release")
        fetch.return_value = [issue()]
        repository = dict(
            repository_id=99,
            owner_id=42,
            repository_url=self.project.repository_url,
            default_branch="trunk",
        )
        with patch("work_queue.tasks.repository_metadata", return_value=repository):
            import_auto_issues()
        assess_issue(self.project.items.get(issue_number=1))
        self.assertEqual(claim_next().base_branch, "release")

    @patch("work_queue.tasks.repository_issues")
    def test_oversized_foreign_dependency_does_not_abort_later_projects(self, fetch):
        other = Project.objects.create(
            name="Second",
            repository_url="https://github.com/example/second",
            monitored=True,
            fix_issues=True,
        )
        hostile = issue(body="Depends on: #" + "9" * 5000, author_id=1337)
        fetch.side_effect = [[hostile], [issue(2)]]
        result = import_auto_issues()
        self.assertEqual(result["projects"], 2)
        self.assertEqual(result["failed"], 0)
        self.assertIn(
            "too large", QueueItem.objects.get(project=self.project).selection_error
        )
        self.assertTrue(
            QueueItem.objects.filter(project=other, issue_number=2).exists()
        )

    @patch("work_queue.tasks.repository_issues")
    def test_issue_page_cannot_apply_after_newer_repository_observation(self, fetch):
        from .services import accept_repository_observation, repository_authority_state
        from .test_selection import source_repository

        import_issue(project=self.project, **issue())
        item = QueueItem.objects.get(project=self.project)
        expected_item = QueueItem.objects.values().get(pk=item.pk)

        def page(*args, **kwargs):
            current = Project.objects.get(pk=self.project.pk)
            accept_repository_observation(
                project=current,
                repository=source_repository(
                    owner_id=777, repository_url=current.repository_url
                ),
                expected=repository_authority_state(current),
            )
            return [issue(state="closed", labels=["viberr:hold"])]

        fetch.side_effect = page
        with self.assertLogs("work_queue.tasks", level="WARNING"):
            result = import_auto_issues()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["projects"], 0)
        self.assertEqual(QueueItem.objects.values().get(pk=item.pk), expected_item)
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 777)
        self.assertEqual(self.project.github_authority_version, 2)
        self.assertIsNone(self.project.sync_success_at)


class ConditionalImportTests(TestCase):
    @patch("work_queue.github.github_read")
    def test_not_modified_page_reuses_validated_cached_source(self, read):
        cached = {"1": {"etag": '"version-1"', "issues": [issue()]}}
        read.return_value = (None, {"not_modified": "true"})
        results = list(
            repository_issues("https://github.com/example/repo", "token", etags=cached)
        )
        self.assertEqual(results[0]["author_id"], 42)
        self.assertEqual(read.call_args.args[2], '"version-1"')

    @patch("work_queue.github.github_read")
    def test_missing_conditional_cache_is_an_error(self, read):
        read.return_value = (None, {})
        with self.assertRaises(GitHubAPIError):
            list(
                repository_issues("https://github.com/example/repo", "token", etags={})
            )

    def test_rate_limit_headers_bound_retry_time(self):
        from .github import retry_time

        now = timezone.now()
        retry = retry_time({"Retry-After": "300"})
        self.assertGreaterEqual(retry, now + timedelta(seconds=300))

    def test_extreme_rate_limit_headers_do_not_overflow(self):
        from .github import retry_time

        now = timezone.now()
        deadline = retry_time(
            {"Retry-After": "9" * 19, "X-RateLimit-Reset": "-" + "9" * 19}
        )
        self.assertGreaterEqual(deadline, now + timedelta(seconds=60))
        self.assertLessEqual(deadline, timezone.now() + timedelta(days=1))
