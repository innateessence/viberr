from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from .models import MAX_OPEN_PRS, Project


class ProjectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = Project.objects.create(
            name="Example",
            repository_url="https://github.com/example/repo/",
            base_branch="develop",
        )

    def assert_invalid_repository(self, repository_url):
        self.project.repository_url = repository_url
        with self.assertRaises(ValidationError):
            self.project.save()

    def assert_invalid_branch(self, branch):
        self.project.base_branch = branch
        with self.assertRaises(ValidationError):
            self.project.save()

    def test_repository_is_normalized_to_clone_url(self):
        expected = "https://github.com/example/repo.git"
        self.assertEqual(self.project.repository_url, expected)

    def test_monitoring_and_issue_fixes_default_to_false(self):
        self.assertIs(self.project.monitored, False)
        self.assertIs(self.project.fix_issues, False)
        self.assertIsNone(self.project.enabled_at)

    def test_open_pull_request_limit_defaults_to_one(self):
        self.project.refresh_from_db()
        self.assertEqual(self.project.max_open_prs, 1)

    def test_model_requires_a_positive_small_open_pull_request_limit(self):
        for invalid in (0, -1, MAX_OPEN_PRS + 1):
            with self.subTest(limit=invalid):
                self.project.max_open_prs = invalid
                with self.assertRaises(ValidationError) as error:
                    self.project.save()
                self.assertIn("max_open_prs", error.exception.message_dict)

    def test_database_rejects_zero_open_pull_request_limit(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Project.objects.filter(pk=self.project.pk).update(max_open_prs=0)

    def test_stale_name_save_preserves_newer_open_pull_request_limit(self):
        self.project.max_open_prs = 4
        self.project.save(update_fields=["max_open_prs"])
        stale = Project.objects.get(pk=self.project.pk)
        self.project.max_open_prs = 1
        self.project.save(update_fields=["max_open_prs"])
        stale.name = "Edited name"
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(stale.name, "Edited name")
        self.assertEqual(stale.max_open_prs, 1)

    def test_first_enablement_requires_both_switches_and_survives_a_pause(self):
        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        self.assertFalse(self.project.issue_monitoring_enabled)
        self.assertIsNone(self.project.enabled_at)
        self.project.monitored = True
        self.project.save(update_fields=iter(["monitored"]))
        self.project.refresh_from_db()
        first_enabled = self.project.enabled_at
        self.assertTrue(self.project.issue_monitoring_enabled)
        self.assertIsNotNone(first_enabled)
        self.project.monitored = False
        self.project.save(update_fields=["monitored"])
        self.project.monitored = True
        self.project.save(update_fields=["monitored"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.enabled_at, first_enabled)

    def test_partial_saves_use_current_monitoring_settings(self):
        stale = Project.objects.get(pk=self.project.pk)
        self.project.monitored = True
        self.project.save(update_fields=["monitored"])
        self.assertIsNone(self.project.enabled_at)
        stale.fix_issues = True
        stale.save(update_fields=["fix_issues"])
        stale.refresh_from_db()
        self.assertTrue(stale.issue_monitoring_enabled)
        self.assertIsNotNone(stale.enabled_at)

    def test_stale_name_edit_preserves_pause_and_retired_lease(self):
        self.project.monitored = self.project.fix_issues = True
        self.project.save()
        Project.objects.filter(pk=self.project.pk).update(
            sync_lock_token=uuid4(), sync_lock_until=timezone.now()
        )
        stale = Project.objects.get(pk=self.project.pk)
        self.project.monitored = False
        self.project.save(update_fields=["monitored"])
        stale.name = "Edited name"
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(stale.name, "Edited name")
        self.assertFalse(stale.monitored)
        self.assertTrue(stale.fix_issues)
        self.assertIsNone(stale.sync_lock_token)
        self.assertIsNone(stale.sync_lock_until)

    def test_repository_rejects_non_github_host(self):
        self.assert_invalid_repository("https://gitlab.com/example/repo")

    def test_repository_requires_https(self):
        self.assert_invalid_repository("http://github.com/example/repo")

    def test_repository_rejects_credentials(self):
        self.assert_invalid_repository("https://token@github.com/example/repo")

    def test_repository_rejects_subpage(self):
        self.assert_invalid_repository("https://github.com/example/repo/issues")

    def test_repository_rejects_query_string(self):
        self.assert_invalid_repository("https://github.com/example/repo?token=secret")

    def test_repository_rejects_fragment(self):
        self.assert_invalid_repository("https://github.com/example/repo#main")

    def test_repository_rejects_empty_name(self):
        self.assert_invalid_repository("https://github.com/owner/.git")

    def test_repository_rejects_malformed_url(self):
        self.assert_invalid_repository("https://[invalid/owner/repo")

    def test_branch_rejects_leading_option(self):
        self.assert_invalid_branch("-option")

    def test_branch_rejects_double_dot(self):
        self.assert_invalid_branch("a..b")

    def test_branch_rejects_trailing_slash(self):
        self.assert_invalid_branch("feature/")

    def test_branch_rejects_hidden_component(self):
        self.assert_invalid_branch(".hidden")

    def test_branch_rejects_lock_suffix(self):
        self.assert_invalid_branch("a.lock")

    def test_branch_rejects_spaces(self):
        self.assert_invalid_branch("a b")

    def test_branch_rejects_reflog_expression(self):
        self.assert_invalid_branch("x@{y")

    def test_branch_rejects_backslash(self):
        self.assert_invalid_branch("x\\y")

    def test_stale_edit_preserves_server_owned_metadata_and_identity(self):
        import uuid
        from django.utils import timezone

        stale = Project.objects.get(pk=self.project.pk)
        fields = dict(
            github_repository_id=99,
            github_owner_id=42,
            github_default_branch="main",
            github_authority_version=9,
            sync_lock_token=uuid.uuid4(),
            sync_lock_until=timezone.now(),
            sync_etags={"1": {"etag": "new"}},
            sync_success_at=timezone.now(),
            sync_error="provider backoff",
        )
        Project.objects.filter(pk=stale.pk).update(**fields)
        stale.name = "Edited name"
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(stale.name, "Edited name")
        for key, value in fields.items():
            self.assertEqual(getattr(stale, key), value)
        stale.repository_url = "https://github.com/elsewhere/repoint"
        with self.assertRaisesMessage(ValidationError, "identified by GitHub ID"):
            stale.save()

    def test_stale_name_save_adopts_synchronized_canonical_rename(self):
        stale = Project.objects.get(pk=self.project.pk)
        Project.objects.filter(pk=stale.pk).update(
            github_repository_id=99,
            repository_url="https://github.com/example/renamed.git",
        )
        stale.name = "Renamed project"
        stale.save()
        self.assertEqual(stale.repository_url, "https://github.com/example/renamed.git")
        self.assertEqual(stale.github_repository_id, 99)


class ProjectMonitoringMigrationTests(TransactionTestCase):
    def test_migrates_legacy_settings_including_deleted_projects(self):
        before = [("projects", "0001_initial")]
        after = [("projects", "0003_project_max_open_prs")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        legacy_apps = executor.loader.project_state(before).apps
        legacy = legacy_apps.get_model("projects", "Project")
        credential = legacy_apps.get_model("credentials", "Credential").objects.create(
            name="Legacy GitHub credential", provider="github", kind="token"
        )
        enabled_at = timezone.now()
        originals = []
        for name, autonomous, deleted_at in (
            ("Enabled", True, None),
            ("Paused", False, None),
            ("Deleted", True, enabled_at),
            ("Manual", False, None),
        ):
            originals.append(
                legacy.all_objects.create(
                    name=name,
                    repository_url=f"https://github.com/example/{name.lower()}.git",
                    autonomous=autonomous,
                    enabled_at=enabled_at if name != "Manual" else None,
                    deleted_at=deleted_at,
                    credential_id=credential.pk,
                    backfill_issues=autonomous,
                    permitted_author_ids=[42],
                )
            )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        migrated = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        for original in originals:
            with self.subTest(project=original.name):
                project = migrated.all_objects.get(pk=original.pk)
                self.assertEqual(project.monitored, original.autonomous)
                self.assertEqual(project.fix_issues, original.autonomous)
                self.assertEqual(project.enabled_at, original.enabled_at)
                self.assertEqual(project.deleted_at, original.deleted_at)
                self.assertEqual(project.credential_id, original.credential_id)
                self.assertEqual(project.backfill_issues, original.backfill_issues)
                self.assertEqual(project.permitted_author_ids, [42])
                self.assertEqual(project.max_open_prs, 1)
