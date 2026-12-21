from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import Credential, RunnerPreflightGrant, SubscriptionLogin
from credentials.test_models import TEST_KEY
from projects.access import approved_recipients, runner_choices
from projects.models import Project, ProjectMode
from work_queue.models import QueueItem
from work_queue.services import (
    accept_repository_observation,
    enqueue_item,
    repository_authority_state,
)

from .auth import token_digest
from .configuration import configuration_document
from .models import Run, RunnerIdentity
from .settings_models import ProjectRunnerSettings
from .test_support import (
    claim_hints,
    approve_test_project,
    provision_controller,
    provision_test_profile,
    verify_fixture_subscription,
)


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ProjectAccessTests(TestCase):
    def setUp(self):
        self.runner = RunnerIdentity.objects.create(
            name="assigned", token_digest=token_digest("fixture-token")
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer fixture-token"
        provision_controller(self)
        self.profile = provision_test_profile(self.runner)
        self.project = Project.objects.create(
            name="Private repository", repository_url="https://github.com/example/repo"
        )
        self.item = enqueue_item(project=self.project, title="Fix fixture")

    def claim(self, **changes):
        data = {
            "run_id": str(uuid4()),
            **claim_hints(self.runner, manual_only=True),
            **changes,
        }
        response = self.client.post(
            reverse("runner_claim"), data, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def secret(self, run, purpose, scope="run"):
        return self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": scope,
                "purpose": purpose,
                "run_id": run["run"]["id"],
                "claim_token": run["item"]["claim_token"],
            },
            content_type="application/json",
        )

    def test_observe_has_no_candidates_accounts_or_model_preflight_grants(self):
        approve_test_project(self.project, self.profile, publish_prs=True)
        self.project.mode = ProjectMode.OBSERVE
        self.project.monitored = True
        self.project.save()
        self.assertTrue(self.project.issue_monitoring_enabled)
        self.assertFalse(self.project.publish_prs)
        account = self.profile.implementation_credential
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=account)
        self.assertEqual(
            self.client.get(reverse("runner_configuration")).json()["accounts"], []
        )
        candidates = self.client.get(reverse("runner_candidates")).json()
        self.assertEqual(candidates["items"], [])
        self.assertNotIn("usage_credential_ids", candidates)
        response = self.client.post(
            reverse("runner_selected_secret"),
            {"scope": "preflight", "backend": "codex", "credential_id": account.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.claim()["item"])
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, QueueItem.Status.QUEUED)

    def test_publication_requires_a_confirmed_profile_and_explicit_pr_permission(self):
        self.project.mode = ProjectMode.CONTRIBUTE
        self.project.fix_issues = self.project.publish_prs = True
        self.project.save()
        self.assertEqual(
            self.client.get(reverse("runner_configuration")).json()["profiles"][0][
                "projects"
            ],
            [],
        )
        self.assertIsNone(self.claim()["item"])
        approve_test_project(self.project, self.profile)
        self.project.mode = ProjectMode.CONTRIBUTE
        self.project.publish_prs = True
        self.project.runner_approvals[str(self.profile.pk)]["publication"] = None
        self.project.save()
        self.assertIsNone(self.claim()["item"])
        approve_test_project(self.project, self.profile, publish_prs=True)
        claim = self.claim()
        self.assertEqual(claim["item"]["id"], self.item.pk)
        self.assertEqual(
            claim["run"]["configuration_snapshot"]["fix_intent"], "publish"
        )

    def test_contribute_without_pr_permission_claims_private_work(self):
        self.profile.repository_credential = None
        self.profile.save(update_fields=["repository_credential"])
        approve_test_project(self.project, self.profile)
        self.project.mode = ProjectMode.CONTRIBUTE
        self.project.fix_issues = True
        self.project.save()
        claim = self.claim()
        self.assertEqual(claim["item"]["id"], self.item.pk)
        self.assertEqual(
            claim["run"]["configuration_snapshot"]["fix_intent"], "private"
        )
        self.assertEqual(self.secret(claim, "implementation").status_code, 200)
        self.assertEqual(self.secret(claim, "issue").status_code, 200)
        self.assertEqual(self.secret(claim, "repository").status_code, 400)

    def test_same_verified_subscription_can_reconnect_with_existing_approval(self):
        approve_test_project(self.project, self.profile, publish_prs=True)
        saved = self.project.runner_approvals.copy()
        login = SubscriptionLogin.objects.get(
            pk=self.profile.implementation_credential_id
        )
        login.disconnected_at = timezone.now()
        login.save(update_fields=["disconnected_at"])
        self.assertEqual(
            self.client.get(reverse("runner_configuration")).json()["accounts"], []
        )
        self.assertIsNone(self.claim()["item"])
        login.disconnected_at = None
        login.save(update_fields=["disconnected_at"])
        self.assertEqual(self.claim()["item"]["id"], self.item.pk)
        self.project.refresh_from_db()
        self.assertEqual(self.project.runner_approvals, saved)

    def test_mode_downgrade_fences_old_work_after_explicit_opt_in_and_can_reconcile(
        self,
    ):
        self.project = accept_repository_observation(
            project=self.project,
            expected=repository_authority_state(self.project),
            repository={
                "repository_id": 41,
                "owner_id": 57,
                "repository_url": self.project.repository_url,
                "default_branch": "main",
            },
        )
        approve_test_project(self.project, self.profile, publish_prs=True)
        run = self.claim()
        self.assertEqual(self.secret(run, "implementation").status_code, 200)
        owned = Run.objects.get(pk=run["run"]["id"])
        owned.evidence.create(
            kind="native_intent", operation_id=uuid4(), payload={"kind": "delivery"}
        )
        self.project.mode = ProjectMode.PRIVATE
        self.project.save(update_fields=["mode"])
        self.assertFalse(self.project.publish_prs)
        self.assertEqual(self.secret(run, "repository").status_code, 409)
        replay = self.secret(run, "repository", "reconciliation")
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json()["access_mode"], "reconciliation-read-only")
        approve_test_project(self.project, self.profile, publish_prs=True)
        self.assertEqual(self.secret(run, "implementation").status_code, 409)
        writer = self.profile.repository_credential
        writer.set_secret("rotated-after-access-withdrawal")
        writer.save()
        response = self.secret(run, "repository", "reconciliation")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("rotated-after-access-withdrawal", response.content.decode())

    def test_first_repository_verification_pins_url_approval_and_fences_owner_transfer(
        self,
    ):
        approve_test_project(self.project, self.profile, publish_prs=True)
        run = self.claim()
        repository = {
            "repository_url": self.project.repository_url,
            "repository_id": 41,
            "owner_id": 57,
            "default_branch": "main",
        }
        bound = accept_repository_observation(
            project=self.project,
            repository=repository,
            expected=repository_authority_state(self.project),
        )
        pin = bound.runner_approvals[str(self.profile.pk)]
        self.assertEqual((pin["repository_id"], pin["repository_owner_id"]), (41, 57))
        self.assertEqual(self.secret(run, "implementation").status_code, 200)

        transferred = accept_repository_observation(
            project=bound,
            repository={**repository, "owner_id": 58},
            expected=repository_authority_state(bound),
        )
        self.assertEqual(transferred.runner_approvals, {})
        self.assertEqual(
            self.client.get(reverse("runner_configuration")).json()["profiles"][0][
                "projects"
            ],
            [],
        )
        self.assertEqual(self.secret(run, "implementation").status_code, 409)

    def test_project_editor_survives_unresolved_factory_roles_on_incomplete_profile(
        self,
    ):
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={"factory": {"mode": "replace", "value": {"enabled": True}}},
        )

        response = self.client.get(reverse("edit_project", args=[self.project.pk]))

        self.assertEqual(response.status_code, 200, response.content)

    def test_ollama_secret_version_requires_a_new_confirmation(self):
        connection = Credential(
            name="Synthetic Ollama", provider="opencode", kind="connection"
        )
        connection.set_secret(
            '{"provider":"ollama","base_url":"http://ollama-a.example:11434"}'
        )
        connection.save()
        self.profile.implementation_backend = "opencode"
        self.profile.implementation_credential = connection
        self.profile.save()
        approve_test_project(self.project, self.profile, publish_prs=True)
        connection.set_secret(
            '{"provider":"ollama","base_url":"http://ollama-b.example:11434"}'
        )
        connection.save()
        self.assertIsNone(self.claim()["item"])
        approve_test_project(self.project, self.profile, publish_prs=True)
        self.assertEqual(self.claim()["item"]["id"], self.item.pk)

    def test_git_author_change_withholds_publication_pending_confirmation(self):
        approve_test_project(self.project, self.profile, publish_prs=True)
        writer = self.profile.repository_credential
        writer.set_secret("replacement-fixture-github-writer")
        writer.save()
        self.assertIsNone(self.claim()["item"])
        approve_test_project(self.project, self.profile, publish_prs=True)
        self.assertEqual(self.claim()["item"]["id"], self.item.pk)

    def test_new_subscription_reference_needs_its_own_project_confirmation(self):
        approve_test_project(self.project, self.profile, publish_prs=True)
        account = Credential(
            name="Another Codex account", provider="codex", kind="login"
        )
        account.set_secret("managed-subscription-login")
        account.save()
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=account)
        self.profile.implementation_credential = account
        self.profile.save(update_fields=["implementation_credential"])

        self.assertEqual(
            self.client.get(reverse("runner_configuration")).json()["profiles"][0][
                "projects"
            ],
            [],
        )
        self.assertIsNone(self.claim()["item"])
        choices = runner_choices(self.project)
        self.assertTrue(
            next(row for row in choices if row["id"] == self.profile.pk)[
                "subscription_unverified"
            ]
        )
        with self.assertRaises(ValidationError):
            approved_recipients(choices, [self.profile.pk])
        for verify in (False, True):
            if verify:
                verify_fixture_subscription(account)
            grant = self.client.post(
                reverse("runner_selected_secret"),
                {"scope": "preflight", "backend": "codex", "credential_id": account.pk},
                content_type="application/json",
            )
            self.assertEqual(grant.status_code, 400)
            self.assertIsNone(self.claim()["item"])
        approve_test_project(self.project, self.profile, publish_prs=True)
        self.assertEqual(self.claim()["item"]["id"], self.item.pk)

    def test_profiles_require_one_confirmed_publication_author(self):
        approve_test_project(self.project, self.profile, publish_prs=True)
        other_runner = RunnerIdentity.objects.create(
            name="another", token_digest=token_digest("other-token")
        )
        other = provision_test_profile(other_runner)
        approve_test_project(self.project, other, publish_prs=True)
        self.assertIsNone(self.claim()["item"])
        self.assertFalse(
            configuration_document(other_runner)["projects"][0]["publish_prs"]
        )
        other.repository_credential = self.profile.repository_credential
        other.save(update_fields=["repository_credential"])
        approve_test_project(self.project, other, publish_prs=True)
        self.assertTrue(
            configuration_document(other_runner)["projects"][0]["publish_prs"]
        )
        self.assertEqual(self.claim()["item"]["id"], self.item.pk)


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ProjectAccessMigrationTests(TransactionTestCase):
    def test_upgrade_preserves_explicit_choices_without_binding_an_unassigned_profile(
        self,
    ):
        self.check_migration(assigned=False)

    def test_upgrade_preserves_unambiguous_paused_assignment_and_publication(self):
        self.check_migration(assigned=True)

    def test_upgrade_withholds_approval_for_an_unverified_subscription(self):
        self.check_migration(assigned=True, verified=False)

    def test_upgrade_withholds_approval_for_a_disconnected_subscription(self):
        self.check_migration(assigned=True, disconnected=True)

    def test_upgrade_withholds_approval_for_a_bound_repository_without_verified_owner(
        self,
    ):
        self.check_migration(assigned=True, owner_unverified=True)

    def check_migration(
        self, *, assigned, verified=True, disconnected=False, owner_unverified=False
    ):
        runner = RunnerIdentity.objects.create(
            name="legacy", token_digest=token_digest("legacy-fixture-token")
        )
        profile = provision_test_profile(runner, verified=verified)
        if not verified:
            SubscriptionLogin.objects.create(
                credential_id=profile.implementation_credential_id,
                provider="codex",
                account="a" * 64,
                available=True,
            )
        if disconnected:
            SubscriptionLogin.objects.filter(
                pk=profile.implementation_credential_id
            ).update(disconnected_at=timezone.now())
        profile.enabled = False
        if not assigned:
            profile.identity = None
        profile.save()
        before = [
            ("projects", "0009_project_file_issues"),
            ("runner_control", "0006_subscription_budgets"),
        ]
        after = [("projects", "0010_project_access")]
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(leaves))
        executor.migrate(before)
        previous_project = executor.loader.project_state(before).apps.get_model(
            "projects", "Project"
        )
        previous = previous_project.objects.create(
            name="Existing paused repository",
            repository_url="https://github.com/example/repo.git",
            monitored=False,
            fix_issues=True,
            enabled_at=timezone.now(),
            review_prs=True,
            publish_reviews=True,
            github_repository_id=123 if owner_unverified else None,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(after)
        restored_project = executor.loader.project_state(after).apps.get_model(
            "projects", "Project"
        )
        project = restored_project.objects.get(pk=previous.pk)
        self.assertEqual(project.mode, ProjectMode.CONTRIBUTE)
        self.assertFalse(project.monitored)
        approved = assigned and verified and not disconnected and not owner_unverified
        self.assertIs(project.publish_prs, approved)
        self.assertTrue(project.publish_reviews)
        self.assertEqual(
            list(project.runner_approvals), [str(profile.pk)] if approved else []
        )
        restored_settings = executor.loader.project_state(after).apps.get_model(
            "runner_control", "RunnerSettings"
        )
        self.assertEqual(
            restored_settings.objects.get(pk=profile.pk).identity_id,
            runner.pk if assigned else None,
        )
