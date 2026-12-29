from .test_support import (
    claim_hints,
    approve_test_project,
    provision_controller,
    set_test_token_budgets,
)
from unittest.mock import patch
import uuid

from django.test import override_settings
from django.urls import reverse

from credentials.models import APISettings, Credential, SubscriptionLogin
from credentials.test_models import TEST_KEY
from projects.access import runner_choices
from projects.models import Project, ValidationChecks
from viberr_runner.policy import ExecutionPolicy
from work_queue.models import QueueItem
from work_queue.services import enqueue_item

from .auth import token_digest
from .configuration import configuration_document, shared_configuration
from .deletion import delete_credential
from .models import Run, RunnerIdentity
from .settings_models import ProjectRunnerSettings, RunnerSettings
from .test_settings import ConfiguredProjectTestCase


@override_settings(VIBERR_API_TOKEN="generic-token")
class RunnerConfigurationAPITests(ConfiguredProjectTestCase):
    def setUp(self):
        super().setUp()
        self.token = "runner-settings-token-" + "a" * 32
        self.runner = RunnerIdentity.objects.create(
            name="configuration-test", token_digest=token_digest(self.token)
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {self.token}"
        provision_controller(self)
        self.profile = RunnerSettings.objects.get(pk=1)
        self.profile.identity = self.runner
        self.profile.enabled = True
        self.profile.save()
        approve_test_project(self.project, self.profile, publish_prs=True)

    def assign_profile(self, **values):
        self.profile.identity = None
        self.profile.save(update_fields=["identity"])
        self.profile = RunnerSettings.objects.create(
            name="Assigned",
            identity=self.runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model=self.profile.implementation_model,
            implementation_credential=self.backend,
            issue_credential=self.source_read,
            repository_credential=self.github,
            **values,
        )
        self.project.runner_approvals = {}
        approve_test_project(self.project, self.profile, publish_prs=True)

    def another_profile(self):
        return RunnerSettings.objects.create(
            name="Another runner using the same account",
            identity=self.runner,
            enabled=True,
            implementation_backend="codex",
            implementation_model=self.profile.implementation_model,
            implementation_credential=self.backend,
            issue_credential=self.source_read,
            repository_credential=self.github,
        )

    def claim(self, hints=None):
        return self.client.post(
            reverse("runner_claim"),
            {
                "run_id": str(uuid.uuid4()),
                **(claim_hints(self.runner) if hints is None else hints),
            },
            content_type="application/json",
        )

    def edit_checks(self, checks):
        url = reverse("edit_project", args=[self.project.pk])
        edit_version = self.client.get(url).context["edit_version"]
        response = self.client.post(
            url,
            {
                "name": self.project.name,
                "repository_url": self.project.repository_url,
                "edit_version": edit_version,
                "mode": self.project.mode,
                "monitored": "on",
                "fix_issues": "on",
                "publish_prs": "on",
                "allowed_runners": [
                    choice["id"]
                    for choice in runner_choices(self.project)
                    if choice["recipient"]
                ],
                "validation_profile": checks,
            },
        )
        self.assertRedirects(response, reverse("project_list"))

    def test_configuration_authenticates_runner(self):
        response = self.client.get(reverse("runner_configuration"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["schema_version"], 5)
        self.assertEqual(
            response.json()["revision"], shared_configuration(self.runner)["revision"]
        )
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertNotIn("encrypted-reference", response.content.decode())
        pin = SubscriptionLogin.objects.get(pk=self.backend.pk)
        self.assertNotIn(pin.account, response.content.decode())
        self.assertTrue(response.json()["accounts"][0]["subscription_verified"])

    def test_only_verified_subscription_can_be_claimed(self):
        SubscriptionLogin.objects.filter(pk=self.backend.pk).update(account_owner=False)
        item = enqueue_item(
            project=self.project, title="Wait for subscription verification"
        )
        before = configuration_document()
        self.assertEqual(before["accounts"], [])
        response = self.claim()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["item"])
        SubscriptionLogin.objects.filter(pk=self.backend.pk).update(account_owner=True)
        response = self.claim()
        self.assertEqual(response.json()["item"]["id"], item.pk)

    def test_migrated_conflict_holds_only_subscription_work_on_the_affected_runner(
        self,
    ):
        RunnerSettings.objects.filter(pk=self.profile.pk).update(
            budget_conflict=True,
            budget_conflict_details=[
                {
                    "connection_id": self.backend.pk,
                    "limits": None,
                    "prior_conflict": True,
                }
            ],
        )
        waiting = enqueue_item(project=self.project, title="Resolve this budget first")
        other = self.another_profile()
        unrelated = Project.objects.create(
            name="Independent", repository_url="https://github.com/example/independent"
        )
        approve_test_project(unrelated, other, publish_prs=True)
        ready = enqueue_item(project=unrelated, title="Ready with independent account")
        document = shared_configuration(self.runner)
        self.assertNotContains(
            self.client.get(reverse("runner_configuration")), "prior_conflict"
        )
        annotated = {
            profile["runner_configuration_id"]: profile["accounts"][0]
            for profile in document["profiles"]
        }
        self.assertTrue(annotated[self.profile.pk]["budget_conflict"])
        self.assertFalse(annotated[other.pk]["budget_conflict"])
        response = self.claim()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["item"]["id"], ready.pk)
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, QueueItem.Status.QUEUED)

    def test_shared_account_has_separate_policies_bound_to_their_profiles(self):
        set_test_token_budgets(
            self.profile,
            drains=[("weekly", 360, 5), ("weekly", 1440, 10), ("weekly", 720, 10)],
        )
        other = self.another_profile()
        other_project = Project.objects.create(
            name="Other project", repository_url="https://github.com/example/another"
        )
        approve_test_project(other_project, other, publish_prs=True)
        set_test_token_budgets(
            other, weekly=None, five_hour=25, drains=[("five_hour", 50, 3)]
        )
        document = shared_configuration(self.runner)
        policies = {
            profile["runner_configuration_id"]: profile["accounts"][0]["token_budget"]
            for profile in document["profiles"]
        }
        self.assertEqual(
            policies,
            {
                self.profile.pk: {
                    "weekly": {"reserve": 40, "drains": [[1440, 10], [360, 5]]},
                    "five_hour": {"reserve": None, "drains": []},
                },
                other.pk: {
                    "weekly": {"reserve": None, "drains": []},
                    "five_hour": {"reserve": 25, "drains": [[50, 3]]},
                },
            },
        )
        set_test_token_budgets(self.profile, weekly=25)
        after = shared_configuration(self.runner)
        revisions = {
            profile["runner_configuration_id"]: profile["revision"]
            for profile in document["profiles"]
        }
        updated = {
            profile["runner_configuration_id"]: profile["revision"]
            for profile in after["profiles"]
        }
        self.assertNotEqual(revisions[self.profile.pk], updated[self.profile.pk])
        self.assertEqual(revisions[other.pk], updated[other.pk])

    def configure_fork_redaction(self, slug):
        self.github.set_secret("selected-github-token-for-fork-redaction")
        Credential.objects.filter(pk=self.github.pk).update(
            encrypted_payload=self.github.encrypted_payload
        )
        self.source_read.set_secret("selected-github-source-for-fork-redaction")
        Credential.objects.filter(pk=self.source_read.pk).update(
            encrypted_payload=self.source_read.encrypted_payload
        )
        Project.objects.filter(pk=self.project.pk).update(
            fork_url=f"https://github.com/personal/{slug}.git"
        )

    def stored_github_token(self, secret):
        credential = Credential(
            name="Another GitHub token", provider="github", kind="token"
        )
        credential.set_secret(secret)
        credential.save()
        return credential

    def read_unsafe_fork(self, slug):
        response = self.client.get(reverse("runner_configuration"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(slug, response.content.decode())
        document = response.json()
        configuration = next(
            row
            for row in document["profiles"][0]["projects"]
            if row["project_id"] == self.project.pk
        )
        self.assertIsNone(configuration["fork"])
        self.assertFalse(configuration["native_dispatch_available"])
        self.assertFalse(configuration["structurally_valid"])
        self.assertIn(
            "invalid_fork", {error["code"] for error in configuration["errors"]}
        )
        return document

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_unselected_stored_token_removes_fork_and_blocks_claim(self):
        slug = "unselected-github-token-must-stay-private"
        self.configure_fork_redaction(slug)
        credential = self.stored_github_token(slug)
        waiting = enqueue_item(project=self.project, title="Unsafe fork first")
        plain = Project.objects.create(
            name="Plain", repository_url="https://github.com/example/plain"
        )
        approve_test_project(plain, self.profile, publish_prs=True)
        ready = enqueue_item(project=plain, title="Safe task on another project")
        configured = self.read_unsafe_fork(slug)
        self.assertNotIn(
            credential.pk, {row["id"] for row in configured["credentials"]}
        )
        response = self.claim()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(slug, response.content.decode())
        self.assertEqual(response.json()["item"]["id"], ready.pk)
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, QueueItem.Status.QUEUED)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_deselected_and_rotated_token_stays_hidden(self):
        slug = "previous-github-token-must-stay-private"
        self.configure_fork_redaction(slug)
        credential = self.stored_github_token(slug)
        runner_settings = RunnerSettings.objects.get(pk=1)
        runner_settings.repository_credential = credential
        runner_settings.save(update_fields=["repository_credential"])
        self.read_unsafe_fork(slug)
        runner_settings.repository_credential = self.github
        runner_settings.save(update_fields=["repository_credential"])
        self.read_unsafe_fork(slug)
        credential.set_secret("new-github-token-for-this-credential")
        credential.save()
        credential.revoke()
        self.read_unsafe_fork(slug)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_global_and_project_import_secrets_are_excluded(self):
        slug = "import-token-must-stay-private"
        self.configure_fork_redaction(slug)
        credential = self.stored_github_token(slug)
        settings = APISettings.objects.create(github_credential=credential)
        self.read_unsafe_fork(slug)
        settings.github_credential = None
        settings.save(update_fields=["github_credential"])
        Project.objects.filter(pk=self.project.pk).update(credential_id=credential.pk)
        self.read_unsafe_fork(slug)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_unavailable_redaction_hides_an_otherwise_valid_fork(self):
        slug = "safe-fork-slug"
        self.configure_fork_redaction(slug)
        self.assertEqual(
            configuration_document()["projects"][0]["fork"]["repository"],
            f"personal/{slug}",
        )
        Credential.objects.filter(pk=self.github.pk).update(
            encrypted_payload="unreadable"
        )
        self.read_unsafe_fork(slug)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_retained_deleted_token_still_protects_fork_slugs(self):
        slug = "retained-github-token-must-stay-private"
        self.configure_fork_redaction(slug)
        credential = self.stored_github_token(slug)
        Run.objects.create(
            runner=self.runner,
            state=Run.State.COMPLETED,
            configuration_snapshot={
                "effective": {"repository_credential_id": credential.pk}
            },
        )
        delete_credential(credential.pk)
        self.assertFalse(Credential.objects.filter(pk=credential.pk).exists())
        self.read_unsafe_fork(slug)
        new_slug = "otherwise-safe-fork"
        self.configure_fork_redaction(new_slug)
        Credential.all_objects.filter(pk=credential.pk).update(
            encrypted_payload="unreadable"
        )
        self.read_unsafe_fork(new_slug)

    @override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
    def test_dangling_credential_override_does_not_hide_an_unrelated_fork(self):
        slug = "safe-fork-with-unrelated-dangling-override"
        self.configure_fork_redaction(slug)
        other = Project.objects.create(
            name="Other", repository_url="https://github.com/example/other"
        )
        overrides = ProjectRunnerSettings.objects.create(project=other)
        ProjectRunnerSettings.objects.filter(pk=overrides.pk).update(
            overrides={"repository_credential_id": {"mode": "replace", "value": 2**30}}
        )
        projects = {
            row["project_id"]: row for row in configuration_document()["projects"]
        }
        self.assertEqual(
            projects[self.project.pk]["fork"]["repository"], f"personal/{slug}"
        )
        self.assertFalse(projects[other.pk]["structurally_valid"])

    def test_configurations_without_forks_do_not_decrypt_selected_credentials(self):
        with patch("runner_control.configuration.redact_selected_payload") as redact:
            self.assertTrue(
                configuration_document()["projects"][0]["native_dispatch_available"]
            )
        redact.assert_not_called()

    def test_generic_queue_token_cannot_read_configuration(self):
        response = self.client.get(
            reverse("runner_configuration"), HTTP_AUTHORIZATION="Bearer generic-token"
        )
        self.assertEqual(response.status_code, 401)

    def test_configuration_rejects_writes(self):
        self.assertEqual(
            self.client.post(reverse("runner_configuration"), {}).status_code, 405
        )

    def test_claim_saves_effective_snapshot_atomically(self):
        self.project.monitored = self.project.fix_issues = True
        self.project.save()
        item = enqueue_item(project=self.project, title="Configured task")
        revision = shared_configuration(self.runner)["profiles"][0]["revision"]
        response = self.claim()
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(item=item)
        self.assertEqual(run.configuration_revision, revision)
        self.assertEqual(
            run.configuration_snapshot["effective"]["implementation_model"],
            "implementation-model",
        )
        self.assertFalse(run.configuration_snapshot["execution_ready"])
        self.assertTrue(run.configuration_snapshot["monitored"])
        self.assertTrue(run.configuration_snapshot["fix_issues"])
        self.assertTrue(run.configuration_snapshot["autonomous"])
        self.project.monitored = False
        self.project.save(update_fields=["monitored"])
        saved = RunnerSettings.objects.get(pk=1)
        saved.implementation_model = "future-model"
        saved.save()
        run.refresh_from_db()
        self.assertEqual(
            run.configuration_snapshot["effective"]["implementation_model"],
            "implementation-model",
        )
        self.assertTrue(run.configuration_snapshot["monitored"])

    def test_project_checks_flow_from_editor_to_frozen_claim_policy(self):
        saved = RunnerSettings.objects.get(pk=1)
        saved.execution_policy["cpu_limit"] = 4
        saved.save()
        original = shared_configuration(self.runner)
        item = enqueue_item(project=self.project, title="Run the project tests")
        original_hints = claim_hints(self.runner)
        self.edit_checks(ValidationChecks.STDLIB)

        document = self.client.get(reverse("runner_configuration")).json()
        effective = document["profiles"][0]["projects"][0]
        policy = ExecutionPolicy.from_data(effective["execution_policy"])
        self.assertEqual(effective["validation_profile"], ValidationChecks.STDLIB)
        self.assertEqual(effective["effective"]["execution_policy"], policy.to_data())
        self.assertEqual(policy.validation_profile, ValidationChecks.STDLIB)
        self.assertEqual(policy.cpu_limit, 4)
        self.assertEqual(effective["policy_digest"], policy.digest)
        self.assertNotEqual(original["revision"], document["revision"])

        self.assertEqual(self.claim(original_hints).status_code, 400)
        selection = self.client.get(reverse("runner_candidates")).json()
        self.assertEqual([row["item_id"] for row in selection["items"]], [item.pk])
        response = self.claim(
            {
                "item_id": item.pk,
                "profile_id": selection["items"][0]["profile_ids"][0],
                "configuration_revision": selection["configuration_revision"],
                "selection_revision": selection["selection_revision"],
            }
        )
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(item=item)
        self.assertEqual(
            run.configuration_snapshot["execution_policy"], policy.to_data()
        )
        self.assertEqual(run.configuration_snapshot["policy_digest"], policy.digest)

    def test_unsupported_checks_block_managed_and_retired_queue_claims(self):
        self.edit_checks(ValidationChecks.UNSUPPORTED)
        item = enqueue_item(project=self.project, title="Work to run manually")
        configuration = self.client.get(reverse("runner_configuration")).json()
        effective = configuration["profiles"][0]["projects"][0]
        self.assertTrue(effective["monitored"])
        self.assertTrue(effective["fix_issues"])
        self.assertFalse(effective["autonomous"])
        self.assertFalse(effective["native_dispatch_available"])
        self.assertFalse(effective["structurally_valid"])
        self.assertEqual(effective["required_capabilities"], [])
        self.assertEqual(effective["errors"][0]["code"], "unsupported_checks")
        self.assertEqual(
            [
                row["project_id"]
                for row in self.client.get(reverse("runner_candidates")).json()["items"]
            ],
            [],
        )
        response = self.claim()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["item"])
        queue = self.client.get(reverse("index"))
        self.assertEqual(queue.context["queue_count"], 0)
        self.assertContains(queue, "No supported checks selected for this project.")

        response = self.client.post(
            reverse("api_claim"),
            "{}",
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer generic-token",
        )
        self.assertEqual(response.status_code, 410, response.content)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)

    def test_unchanged_legacy_checks_keep_assigned_runner_policy(self):
        self.assign_profile()
        assigned = self.profile
        assigned.execution_policy["validation_profile"] = ValidationChecks.STDLIB
        assigned.save()
        url = reverse("edit_project", args=[self.project.pk])
        response = self.client.get(url)
        field = response.context["form"]["validation_profile"]
        self.assertEqual(field.value(), "")
        self.assertIn(("", "Use runner settings"), field.field.choices)
        self.assertIn("The default runner selection is Viberr.", field.help_text)
        self.edit_checks("")
        self.project.refresh_from_db()
        self.assertEqual(self.project.validation_profile, "")
        self.assertEqual(
            configuration_document()["projects"][0]["validation_profile"],
            ValidationChecks.VIBERR,
        )
        self.assertEqual(
            configuration_document(self.runner)["projects"][0]["validation_profile"],
            ValidationChecks.STDLIB,
        )
        self.edit_checks(ValidationChecks.VIBERR)
        self.project.refresh_from_db()
        self.assertEqual(self.project.validation_profile, ValidationChecks.VIBERR)
        self.assertEqual(
            configuration_document(self.runner)["projects"][0]["validation_profile"],
            ValidationChecks.VIBERR,
        )
        response = self.client.get(url)
        field = response.context["form"]["validation_profile"]
        self.assertEqual(field.value(), ValidationChecks.VIBERR)
        self.assertEqual(list(field.field.choices), ValidationChecks.choices)

    def test_legacy_preview_of_unsupported_checks_can_pin_unsupported_for_other_runners(
        self,
    ):
        default = RunnerSettings.objects.get(pk=1)
        default.execution_policy["validation_profile"] = "unavailable-legacy-recipe"
        default.save()
        self.assign_profile(
            execution_policy={
                **default.execution_policy,
                "validation_profile": ValidationChecks.STDLIB,
            },
        )
        self.project.monitored = self.project.fix_issues = True
        self.project.save()
        enqueue_item(project=self.project, title="Work for the assigned runner")
        home = self.client.get(reverse("project_list"))
        self.assertContains(
            home, '<span class="cell-note">Checks from runner</span>', html=True
        )
        self.assertContains(home, "Pull requests if authorized")
        queue = self.client.get(reverse("index"))
        self.assertEqual(queue.context["queue_count"], 1)
        self.assertNotContains(queue, "No supported checks selected for this project.")
        self.assertEqual(
            [
                row["project_id"]
                for row in self.client.get(reverse("runner_candidates")).json()["items"]
            ],
            [self.project.pk],
        )

        self.edit_checks(ValidationChecks.UNSUPPORTED)
        self.project.refresh_from_db()
        self.assertEqual(self.project.validation_profile, ValidationChecks.UNSUPPORTED)
        self.assertFalse(
            configuration_document(self.runner)["projects"][0][
                "native_dispatch_available"
            ]
        )

    def test_each_monitoring_switch_invalidates_previous_configuration_revision(self):
        item = enqueue_item(
            project=self.project, title="Wait for current configuration"
        )
        self.project.fix_issues = False
        self.project.save(update_fields=["fix_issues"])
        original = configuration_document()
        original_hints = claim_hints(self.runner)
        self.project.monitored = True
        self.project.save(update_fields=["monitored"])
        monitored = configuration_document()
        monitored_hints = claim_hints(self.runner)
        self.assertNotEqual(original["revision"], monitored["revision"])
        self.assertFalse(monitored["projects"][0]["autonomous"])
        self.assertEqual(self.claim(original_hints).status_code, 400)

        self.project.fix_issues = True
        self.project.save(update_fields=["fix_issues"])
        fixing = configuration_document()
        self.assertNotEqual(monitored["revision"], fixing["revision"])
        self.assertTrue(fixing["projects"][0]["autonomous"])
        self.assertEqual(self.claim(monitored_hints).status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)

    def test_stale_preflight_never_claims_item_or_creates_run(self):
        item = enqueue_item(project=self.project, title="Wait for preflight")
        hints = claim_hints(self.runner)
        saved = RunnerSettings.objects.get(pk=1)
        saved.paused = True
        saved.save()
        response = self.claim(hints)
        self.assertEqual(response.status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertFalse(Run.objects.exists())

    def test_missing_configuration_never_claims_item(self):
        item = enqueue_item(project=self.project, title="Incomplete configuration")
        saved = RunnerSettings.objects.get(pk=1)
        saved.implementation_model = ""
        saved.save()
        response = self.claim()
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertIsNone(response.json()["item"])

    def test_invalid_project_does_not_starve_valid_manual_work(self):
        from projects.models import Project
        from .settings_models import ProjectRunnerSettings

        invalid = Project.objects.create(
            name="Invalid", repository_url="https://github.com/example/invalid"
        )
        ProjectRunnerSettings.objects.create(
            project=invalid, overrides={"implementation_model": {"mode": "clear"}}
        )
        approve_test_project(invalid, self.profile, publish_prs=True)
        waiting = enqueue_item(project=invalid, title="Invalid first")
        valid = enqueue_item(project=self.project, title="Valid second")
        response = self.claim()
        self.assertEqual(response.json()["item"]["id"], valid.pk)
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, "queued")

    def test_disabled_native_execution_does_not_claim_manual_work(self):
        enqueue_item(project=self.project, title="Wait")
        RunnerSettings.objects.filter(pk=1).update(enabled=False)
        self.assertIsNone(self.claim().json()["item"])
