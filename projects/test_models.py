from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from viberr_runner.policy import ExecutionPolicy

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

    def test_fork_defaults_to_blank_and_pins_are_server_owned(self):
        self.assertEqual(self.project.fork_url, "")
        fork_project = Project.objects.create(
            name="Forked",
            repository_url=self.project.repository_url,
            fork_url="https://GITHUB.com/member/repo/",
            github_fork_repository_id=99,
            github_fork_owner_id=42,
            github_fork_authority_version=13,
        )
        fork_project.refresh_from_db()
        self.assertEqual(fork_project.fork_url, "https://github.com/member/repo.git")
        self.assertIsNone(fork_project.github_fork_repository_id)
        self.assertIsNone(fork_project.github_fork_owner_id)
        self.assertEqual(fork_project.github_fork_authority_version, 0)

    def test_fork_requires_a_distinct_https_github_repository(self):
        for invalid in (
            "https://github.com/EXAMPLE/REPO.GIT/",
            "http://github.com/member/repo",
            "github.com/member/repo",
            "https://gitlab.com/member/repo",
            "https://token@github.com/member/repo",
            "https://github.com/member/repo?",
            "https://github.com/member/repo#main",
            "https://github.com//member/repo",
            "https://github.com/member/re\npo",
            "https://github.com/member/repo/pulls",
            "https://[invalid/member/repo",
        ):
            with self.subTest(fork_url=invalid):
                self.project.fork_url = invalid
                with self.assertRaises(ValidationError) as error:
                    self.project.save(update_fields=["fork_url"])
                self.assertIn("fork_url", error.exception.message_dict)
        self.project.refresh_from_db()
        self.assertEqual(self.project.fork_url, "")

    def pin_fork(self):
        self.project.fork_url = "https://github.com/member/repo"
        self.project.save(update_fields=["fork_url"])
        Project.objects.filter(pk=self.project.pk).update(
            github_fork_repository_id=99, github_fork_owner_id=42
        )

    def test_stale_name_save_preserves_fork_and_hidden_identity(self):
        stale = Project.objects.get(pk=self.project.pk)
        self.pin_fork()
        stale.name = "Edited name"
        stale.save()
        stale.refresh_from_db()
        self.assertEqual(stale.name, "Edited name")
        self.assertEqual(stale.fork_url, "https://github.com/member/repo.git")
        self.assertEqual(stale.github_fork_repository_id, 99)
        self.assertEqual(stale.github_fork_owner_id, 42)
        self.assertEqual(stale.github_fork_authority_version, 1)

    def test_partial_and_equivalent_url_saves_preserve_fork_identity(self):
        self.pin_fork()
        self.project.fork_url = ""
        self.project.github_fork_repository_id = 301
        self.project.github_fork_owner_id = 302
        self.project.github_fork_authority_version = 17
        self.project.save(
            update_fields=[
                "github_fork_repository_id",
                "github_fork_owner_id",
                "github_fork_authority_version",
            ]
        )
        self.project.fork_url = "https://github.com/MEMBER/REPO/"
        self.project.save(update_fields=["fork_url"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.fork_url, "https://github.com/member/repo.git")
        self.assertEqual(self.project.github_fork_repository_id, 99)
        self.assertEqual(self.project.github_fork_owner_id, 42)
        self.assertEqual(self.project.github_fork_authority_version, 1)

    def test_fork_change_and_removal_clear_pins_and_advance_authority(self):
        self.pin_fork()
        for version, url in enumerate(
            (
                "https://github.com/member/new.git",
                "",
                "https://github.com/member/repo.git",
            ),
            start=2,
        ):
            with self.subTest(fork_url=url):
                self.project.fork_url = url
                self.project.save(update_fields=["fork_url"])
                self.project.refresh_from_db()
                self.assertEqual(self.project.fork_url, url)
                self.assertIsNone(self.project.github_fork_repository_id)
                self.assertIsNone(self.project.github_fork_owner_id)
                self.assertEqual(self.project.github_fork_authority_version, version)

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

    def test_review_only_monitoring_leaves_issue_enablement_unset(self):
        self.assertFalse(self.project.review_prs)
        self.project.review_prs = True
        self.project.save(update_fields=["review_prs"])
        self.assertFalse(self.project.sync_enabled)
        self.project.monitored = True
        self.project.save(update_fields=["monitored"])
        self.assertTrue(self.project.review_monitoring_enabled)
        self.assertTrue(self.project.sync_enabled)
        self.assertFalse(self.project.issue_monitoring_enabled)
        self.assertIsNone(self.project.enabled_at)

    def test_stale_project_edit_preserves_review_switch_and_revoked_lease(self):
        self.project.monitored = self.project.fix_issues = True
        self.project.save()
        Project.objects.filter(pk=self.project.pk).update(
            sync_lock_token=uuid4(), sync_lock_until=timezone.now()
        )
        stale = Project.objects.get(pk=self.project.pk)
        self.project.review_prs = True
        self.project.save(update_fields=["review_prs"])
        stale.name = "Edited name"
        stale.save()
        stale.refresh_from_db()
        self.assertTrue(stale.issue_monitoring_enabled)
        self.assertTrue(stale.review_monitoring_enabled)
        self.assertIsNone(stale.sync_lock_token)
        self.assertIsNone(stale.sync_lock_until)

    def test_review_publication_opt_in_is_current_and_clears_with_review_workflow(self):
        self.assertFalse(self.project.publish_reviews)
        self.project.mode = "contribute"
        self.project.review_prs = True
        self.project.save(update_fields=["mode", "review_prs"])
        previous_updated_at = self.project.updated_at
        stale = Project.objects.get(pk=self.project.pk)

        self.project.publish_reviews = True
        self.project.save(update_fields=["publish_reviews"])
        self.assertGreater(self.project.updated_at, previous_updated_at)
        stale.name = "Edited name"
        stale.save()
        self.assertTrue(stale.publish_reviews)

        stale.review_prs = False
        stale.save(update_fields=["review_prs"])
        stale.refresh_from_db()
        self.assertFalse(stale.publish_reviews)
        stale.review_prs = True
        stale.save(update_fields=["review_prs"])
        stale.refresh_from_db()
        self.assertFalse(stale.publish_reviews)

    def test_review_publication_cannot_be_enabled_without_review_workflow(self):
        self.project.publish_reviews = True
        self.project.save(update_fields=["publish_reviews"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.publish_reviews)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Project.objects.filter(pk=self.project.pk).update(publish_reviews=True)

    def test_filing_requires_analysis_in_model_and_database(self):
        self.assertFalse(self.project.file_issues)
        self.project.file_issues = True
        self.project.save(update_fields=["file_issues"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.file_issues)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Project.objects.filter(pk=self.project.pk).update(file_issues=True)

    def test_filing_changes_advance_authority_without_restarting_analysis(self):
        self.project.mode = "contribute"
        self.project.monitored = self.project.analyze_project = True
        self.project.save(update_fields=["mode", "monitored", "analyze_project"])
        Project.objects.filter(pk=self.project.pk).update(sync_analysis_failed=False)
        for requested in (True, False):
            with self.subTest(file_issues=requested):
                previous_updated_at = self.project.updated_at
                self.project.file_issues = requested
                self.project.save(update_fields=["file_issues"])
                self.project.refresh_from_db()
                self.assertIs(self.project.file_issues, requested)
                self.assertGreater(self.project.updated_at, previous_updated_at)
                self.assertTrue(self.project.analysis_monitoring_enabled)
                self.assertFalse(self.project.sync_analysis_failed)
                self.assertFalse(self.project.issue_monitoring_enabled)
                self.assertIsNone(self.project.enabled_at)

    def test_stale_and_partial_saves_preserve_filing_revocation(self):
        self.project.mode = "contribute"
        self.project.analyze_project = self.project.file_issues = True
        self.project.save(update_fields=["mode", "analyze_project", "file_issues"])
        stale = Project.objects.get(pk=self.project.pk)
        self.project.file_issues = False
        self.project.save(update_fields=["file_issues"])
        stale.name = "Edited name"
        stale.save()
        self.assertTrue(stale.analyze_project)
        self.assertFalse(stale.file_issues)

        stale.file_issues = True
        stale.save(update_fields=["name"])
        stale.refresh_from_db()
        self.assertFalse(stale.file_issues)

    def test_disabling_analysis_clears_filing_opt_in_on_partial_save(self):
        self.project.mode = "contribute"
        self.project.analyze_project = self.project.file_issues = True
        self.project.save(update_fields=["mode", "analyze_project", "file_issues"])
        self.project.analyze_project = False
        self.project.save(update_fields=["analyze_project"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.file_issues)
        self.project.analyze_project = True
        self.project.save(update_fields=["analyze_project"])
        self.project.refresh_from_db()
        self.assertFalse(self.project.file_issues)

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
        before = [
            ("projects", "0001_initial"),
            ("credentials", "0005_subscription_budgets"),
        ]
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


class ProjectForkMigrationTests(TransactionTestCase):
    def test_existing_project_migrates_with_no_fork_and_keeps_upstream_identity(self):
        before = [("projects", "0004_project_validation_profile")]
        after = [("projects", "0005_project_fork")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        legacy = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        original = legacy.objects.create(
            name="Existing",
            repository_url="https://github.com/example/repo.git",
            github_repository_id=99,
            github_owner_id=42,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        migrated = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        project = migrated.objects.get(pk=original.pk)
        self.assertEqual(project.repository_url, original.repository_url)
        self.assertEqual(project.github_repository_id, 99)
        self.assertEqual(project.github_owner_id, 42)
        self.assertEqual(project.fork_url, "")
        self.assertIsNone(project.github_fork_repository_id)
        self.assertIsNone(project.github_fork_owner_id)
        self.assertEqual(project.github_fork_authority_version, 0)


class ProjectReviewMigrationTests(TransactionTestCase):
    def test_review_discovery_starts_off_for_existing_projects(self):
        before = [("projects", "0005_project_fork")]
        after = [("projects", "0006_project_review_prs")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        legacy = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        previous = legacy.objects.create(
            name="Existing",
            repository_url="https://github.com/example/repo.git",
            monitored=True,
            fix_issues=True,
            enabled_at=timezone.now(),
            sync_error="Unsuccessful issue scan",
        )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        migrated = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        project = migrated.objects.get(pk=previous.pk)
        self.assertFalse(project.review_prs)
        self.assertFalse(project.sync_review_failed)
        self.assertTrue(project.monitored)
        self.assertTrue(project.fix_issues)
        self.assertEqual(project.enabled_at, previous.enabled_at)
        self.assertEqual(project.sync_error, previous.sync_error)

    def test_review_publication_starts_off_for_existing_review_projects(self):
        before = [("projects", "0006_project_review_prs")]
        after = [("projects", "0007_project_publish_reviews")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        legacy = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        previous = legacy.objects.create(
            name="Existing reviewer",
            repository_url="https://github.com/example/repo.git",
            monitored=True,
            review_prs=True,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        migrated = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        project = migrated.objects.get(pk=previous.pk)
        self.assertTrue(project.monitored)
        self.assertTrue(project.review_prs)
        self.assertFalse(project.publish_reviews)


class ProjectFilingMigrationTests(TransactionTestCase):
    def test_issue_filing_starts_off_for_existing_analysis_projects(self):
        before = [("projects", "0008_project_analysis")]
        after = [("projects", "0009_project_file_issues")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        legacy = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        previous = legacy.objects.create(
            name="Existing analysis project",
            repository_url="https://github.com/example/repo.git",
            monitored=True,
            analyze_project=True,
            review_prs=True,
            publish_reviews=True,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        migrated = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        project = migrated.objects.get(pk=previous.pk)
        self.assertTrue(project.monitored)
        self.assertTrue(project.analyze_project)
        self.assertTrue(project.publish_reviews)
        self.assertFalse(project.file_issues)


class IndependentReviewMigrationTests(TransactionTestCase):
    def test_populated_projects_keep_their_existing_review_requirements(self):
        before = [("projects", "0010_project_access")]
        after = [("projects", "0011_project_require_independent_review")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        available = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        existing = []
        for name, mode, monitored, deleted_at in (
            ("Publishing", "contribute", True, None),
            ("Private", "private", False, None),
            ("Deleted", "observe", False, timezone.now()),
        ):
            existing.append(
                available.all_objects.create(
                    name=name,
                    repository_url=f"https://github.com/example/{name.lower()}.git",
                    mode=mode,
                    monitored=monitored,
                    fix_issues=True,
                    publish_prs=mode == "contribute",
                    pr_access_version=3,
                    review_prs=mode == "private",
                    deleted_at=deleted_at,
                )
            )

        executor = MigrationExecutor(connection)
        executor.migrate(after)
        migrated = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        fields = [field.attname for field in available._meta.concrete_fields]
        for original in existing:
            with self.subTest(project=original.name):
                project = migrated.all_objects.get(pk=original.pk)
                self.assertFalse(project.require_independent_review)
                self.assertEqual(
                    {field: getattr(project, field) for field in fields},
                    {field: getattr(original, field) for field in fields},
                )
        fresh = migrated.objects.create(
            name="New project", repository_url="https://github.com/example/new.git"
        )
        self.assertTrue(fresh.require_independent_review)


class ValidationProfileRenameMigrationTests(TransactionTestCase):
    def test_renames_saved_validation_profiles_and_keeps_other_settings(self):
        before = [
            ("projects", "0011_project_require_independent_review"),
            ("runner_control", "0008_task_routes"),
        ]
        after = [
            ("projects", "0012_rename_validation_profile"),
            ("runner_control", "0009_rename_validation_policy_profile"),
        ]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        old_apps = executor.loader.project_state(before).apps
        project = old_apps.get_model("projects", "Project").objects.create(
            name="Example",
            repository_url="https://github.com/example/repo.git",
            validation_profile="vibearr-python312-v1",
        )
        policy = {"validation_profile": project.validation_profile, "cpu_limit": 4}
        schedules = old_apps.get_model("runner_control", "RunnerSchedule")
        schedule, _ = schedules.objects.get_or_create(
            pk=1, defaults={"name": "Always on"}
        )
        settings = old_apps.get_model("runner_control", "RunnerSettings")
        settings.objects.update_or_create(
            pk=1, defaults={"schedule": schedule, "execution_policy": policy}
        )
        override = old_apps.get_model("runner_control", "ProjectRunnerSettings")
        override.objects.create(
            project_id=project.pk,
            overrides={"execution_policy": {"mode": "replace", "value": policy}},
        )

        executor = MigrationExecutor(connection)
        executor.migrate(after)
        new_apps = executor.loader.project_state(after).apps
        migrated = new_apps.get_model("projects", "Project").objects.get(pk=project.pk)
        self.assertEqual(migrated.validation_profile, "viberr-python312-v1")
        expected_policy = {"validation_profile": "viberr-python312-v1", "cpu_limit": 4}
        settings = new_apps.get_model("runner_control", "RunnerSettings")
        self.assertEqual(settings.objects.get(pk=1).execution_policy, expected_policy)
        override = new_apps.get_model("runner_control", "ProjectRunnerSettings")
        self.assertEqual(
            override.objects.get(project_id=project.pk).overrides,
            {"execution_policy": {"mode": "replace", "value": expected_policy}},
        )


class AutomaticValidationProfileMigrationTests(TransactionTestCase):
    def test_existing_projects_keep_saved_checks_and_issue_backfill(self):
        before = [("projects", "0012_rename_validation_profile")]
        after = [("projects", "0013_automatic_validation_profile")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        old_projects = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        choices = ("", "viberr-python312-v1", "python312-unittest-v1", "unsupported")
        for index, profile in enumerate(choices):
            old_projects.objects.create(
                name=f"Project {index}",
                repository_url=f"https://github.com/example/project-{index}.git",
                validation_profile=profile,
                backfill_issues=True,
            )

        executor = MigrationExecutor(connection)
        executor.migrate(after)
        new_projects = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        self.assertEqual(
            list(
                new_projects.objects.order_by("name").values_list(
                    "validation_profile", "backfill_issues"
                )
            ),
            [(profile, True) for profile in choices],
        )

    def test_populated_upgrade_and_schema_rollback_preserve_checks_and_archived_results(
        self,
    ):
        executor = MigrationExecutor(connection)
        current = executor.loader.graph.leaf_nodes()
        before = [leaf for leaf in current if leaf[0] != "projects"] + [
            ("projects", "0013_automatic_validation_profile")
        ]
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(current))
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        old_projects = old.get_model("projects", "Project")
        runner = old.get_model("runner_control", "RunnerIdentity").objects.create(
            name="archived-runner", enabled=False, token_digest="d" * 64
        )
        schedule, _ = old.get_model(
            "runner_control", "RunnerSchedule"
        ).objects.get_or_create(pk=1, defaults={"name": "Always on"})
        runner_policy = ExecutionPolicy(network_hosts=("releases.example.org",))
        settings = old.get_model("runner_control", "RunnerSettings").objects.create(
            name="Archived settings",
            identity=runner,
            schedule=schedule,
            execution_policy=runner_policy.to_data(),
        )
        approvals = {
            str(settings.pk): {"identity_id": runner.pk, "source_credential_id": 11}
        }
        saved = {}
        for index, selection in enumerate(
            (
                "",
                "automatic-v1",
                "viberr-python312-v1",
                "python312-unittest-v1",
                "unsupported",
                "retired-checks",
            )
        ):
            project = old_projects.objects.create(
                name=f"Project {index}",
                repository_url=f"https://github.com/example/project-{index}.git",
                validation_profile=selection,
                runner_approvals=approvals,
                backfill_issues=True,
            )
            saved[selection] = project.pk
        auto_id = saved["automatic-v1"]
        override = {
            "execution_policy": {"mode": "replace", "value": runner_policy.to_data()}
        }
        old.get_model("runner_control", "ProjectRunnerSettings").objects.create(
            project_id=auto_id, overrides=override
        )
        item = old.get_model("work_queue", "QueueItem").objects.create(
            project_id=auto_id,
            title="Prior Automatic fix",
            status="failed",
            finished_at=timezone.now(),
        )
        old_policy = runner_policy.for_project_checks("automatic-v1")
        snapshot = {
            "execution_kind": "native",
            "validation_profile": "automatic-v1",
            "fix_intent": "private",
            "execution_policy": old_policy.to_data(),
            "policy_digest": old_policy.digest,
        }
        run = old.get_model("runner_control", "Run").objects.create(
            runner=runner,
            item=item,
            state="completed",
            stage="finished",
            result_status="failed",
            finished_at=item.finished_at,
            configuration_snapshot=snapshot,
        )
        receipt = {
            "automatic": {"plan_digest": "b" * 64},
            "source_digest": "a" * 64,
            "automatic_checks": {
                "schema_version": 1,
                "source_digest": "a" * 64,
                "plan_digest": "b" * 64,
                "state": "failed",
                "reason": "Archived check failed.",
                "tools": [],
                "checks": [
                    {
                        "cwd": "component",
                        "argv": ["./historical-check"],
                        "state": "failed",
                        "exit_code": 1,
                        "evidence": [],
                        "reason": "Recorded historical check failure.",
                    },
                ],
            },
        }
        evidence = old.get_model("runner_control", "RunEvidence").objects.create(
            run=run, operation_id=uuid4(), kind="native_validation", payload=receipt
        )

        for targets in (current, before, current):
            executor = MigrationExecutor(connection)
            executor.migrate(targets)
            models = executor.loader.project_state(targets).apps
            projects = models.get_model("projects", "Project")
            for selection, project_id in saved.items():
                project = projects.objects.get(pk=project_id)
                self.assertEqual(project.validation_profile, selection)
                self.assertEqual(project.runner_approvals, approvals)
                self.assertTrue(project.backfill_issues)
            self.assertEqual(
                models.get_model("runner_control", "RunnerSettings")
                .objects.get(pk=settings.pk)
                .execution_policy,
                runner_policy.to_data(),
            )
            self.assertEqual(
                models.get_model("runner_control", "ProjectRunnerSettings")
                .objects.get(project_id=auto_id)
                .overrides,
                override,
            )
            self.assertEqual(
                models.get_model("runner_control", "Run")
                .objects.get(pk=run.pk)
                .configuration_snapshot,
                snapshot,
            )
            self.assertEqual(
                models.get_model("runner_control", "RunEvidence")
                .objects.get(pk=evidence.pk)
                .payload,
                receipt,
            )
            if targets == current:
                response = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
                self.assertContains(response, "Recorded historical check failure.")
