import json

from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from runner_control.models import RunnerIdentity
from runner_control.settings_models import RunnerSettings
from runner_control.test_support import verify_fixture_subscription
from work_queue.models import QueueItem
from work_queue.services import (
    accept_repository_observation,
    repository_authority_state,
    revoke_observed_repository_owner,
)

from .models import Project, ProjectMode, ValidationChecks


@override_settings(VIBEARR_CREDENTIAL_KEY=TEST_KEY)
class ProjectAccessFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.importer = cls.credential(
            "Read issues for discovery", "synthetic-import-secret"
        )
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": cls.importer}
        )
        cls.reader = cls.credential("Read repository source", "synthetic-reader-secret")
        cls.writer = cls.credential(
            "Publish team contributions", "synthetic-writer-secret"
        )
        cls.account = cls.credential(
            "Team Coding subscription",
            "managed-subscription-login",
            provider=Credential.Provider.CODEX,
        )
        cls.identity = RunnerIdentity.objects.create(name="offline-preview")
        RunnerSettings.objects.filter(pk=1).update(
            name="Team review profile",
            identity=cls.identity,
            enabled=True,
            implementation_backend="codex",
            implementation_model="gpt-5.4",
            review_model="gpt-5.4-mini",
            implementation_credential=cls.account,
            issue_credential=cls.reader,
            repository_credential=cls.writer,
        )

    @classmethod
    def credential(
        cls, name, secret, *, provider=Credential.Provider.GITHUB, verified=True
    ):
        credential = Credential(
            name=name,
            provider=provider,
            kind=(
                Credential.Kind.TOKEN
                if provider == Credential.Provider.GITHUB
                else Credential.Kind.LOGIN
            ),
        )
        credential.set_secret(secret)
        credential.save()
        if verified and credential.kind == Credential.Kind.LOGIN:
            verify_fixture_subscription(credential)
        return credential

    def project_data(self, **changes):
        return {
            "name": "Library Tools",
            "repository_url": "https://github.com/fictional/library",
            "fork_url": "https://github.com/fictional-studio/library",
            "base_branch": "main",
            **changes,
        }

    def preview(self, url, data):
        response = self.client.post(url, data)
        self.assertContains(response, "Review project access")
        self.assertEqual(response["Cache-Control"], "no-store")
        return response

    def confirm(self, url, data, preview, **options):
        return self.client.post(
            url,
            {
                **data,
                "access_confirmation": preview.context["access_review"]["confirmation"],
            },
            **options,
        )

    def edit_data(self, project, **changes):
        url = reverse("edit_project", args=[project.pk])
        response = self.client.get(url)
        return url, self.project_data(
            edit_version=response.context["edit_version"], **changes
        )

    def test_observe_default_has_no_effective_runner_or_write_permissions(self):
        url = reverse("project_list")
        response = self.client.get(url)
        self.assertEqual(response.context["form"]["mode"].value(), ProjectMode.OBSERVE)
        self.assertEqual(response.context["form"]["allowed_runners"].value(), [])
        response = self.client.post(
            url,
            self.project_data(
                fix_issues="on",
                review_prs="on",
                analyze_project="on",
                publish_prs="on",
                publish_reviews="on",
                file_issues="on",
            ),
        )
        self.assertRedirects(response, url)
        project = Project.objects.get()
        self.assertEqual(project.mode, ProjectMode.OBSERVE)
        self.assertEqual(project.runner_approvals, {})
        self.assertFalse(
            project.publish_prs or project.publish_reviews or project.file_issues
        )

    def test_preview_requires_confirmation_and_shows_resolved_destinations(self):
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1"],
            fix_issues="on",
            publish_prs="on",
            review_prs="on",
            analyze_project="on",
        )
        response = self.preview(url, data)
        self.assertFalse(Project.objects.exists())
        summary = response.context["access_review"]
        self.assertEqual(summary["import_name"], self.importer.name)
        self.assertEqual(
            summary["upstream"], "https://github.com/fictional/library.git"
        )
        self.assertEqual(
            summary["push_target"], "https://github.com/fictional-studio/library.git"
        )
        profile = summary["runners"][0]
        self.assertNotContains(response, "Ollama connection revision")
        review = profile["routes"][1]
        self.assertEqual(review["provider"], "Codex")
        self.assertEqual(review["account_name"], self.account.name)
        self.assertEqual(review["model"], "gpt-5.4-mini")
        self.assertEqual(profile["source_name"], self.reader.name)
        self.assertEqual(profile["publication_name"], self.writer.name)
        self.assertEqual(summary["writes"], ["Open and maintain Vibearr pull requests"])
        for secret in (
            "synthetic-import-secret",
            "synthetic-reader-secret",
            "synthetic-writer-secret",
        ):
            self.assertNotContains(response, secret)
        self.assertRedirects(self.confirm(url, data, response), url)
        project = Project.objects.get()
        self.assertEqual(
            project.runner_approvals["1"]["credential_id"], self.account.pk
        )
        self.assertTrue(project.publish_prs)
        self.assertFalse(project.publish_reviews or project.file_issues)

    def test_preview_identifies_the_account_and_model_for_each_workflow(self):
        local = Credential(name="Home lab", provider="opencode", kind="connection")
        local.set_secret(
            json.dumps({"provider": "ollama", "base_url": "http://192.0.2.41:11434"})
        )
        local.save()
        RunnerSettings.objects.filter(pk=1).update(
            implementation_credential=local,
            implementation_backend="opencode",
            implementation_model="bonsai:2.5",
            review_mode="explicit",
            review_credential=self.account,
            review_model="gpt-6.3-astra",
            analysis_mode="inherit",
            analysis_model="",
        )
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.PRIVATE,
            allowed_runners=["1"],
            review_prs="on",
            analyze_project="on",
        )
        preview = self.preview(url, data)
        self.assertContains(preview, "On when Fix issues is enabled")
        self.assertNotContains(preview, "Required for fix reviews and decisions")
        routes = preview.context["access_review"]["runners"][0]["routes"]
        self.assertEqual(
            [(route["key"], route["account_name"], route["model"]) for route in routes],
            [
                ("fix", local.name, "bonsai:2.5"),
                ("review", self.account.name, "gpt-6.3-astra"),
                ("analysis", local.name, "bonsai:2.5"),
            ],
        )
        self.assertNotContains(preview, "192.0.2.41")
        self.assertRedirects(self.confirm(url, data, preview), url)
        approvals = Project.objects.get().runner_approvals["1"]["routes"]
        self.assertEqual(approvals["review"]["credential_id"], self.account.pk)
        self.assertEqual(approvals["analysis"]["credential_id"], local.pk)

    def test_unverified_review_does_not_prevent_approval_of_fixes_and_analysis(self):
        unverified = self.credential(
            "Pending login",
            "managed-subscription-login",
            provider="codex",
            verified=False,
        )
        RunnerSettings.objects.filter(pk=1).update(
            review_mode="explicit", review_credential=unverified
        )
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.PRIVATE,
            allowed_runners=["1"],
            review_prs="on",
            analyze_project="on",
        )
        preview = self.preview(url, data)
        review = preview.context["access_review"]["runners"][0]["routes"][1]
        self.assertTrue(review["subscription_unverified"])
        self.assertFalse(review["available"])
        self.assertContains(preview, "Verify this login in")
        self.assertRedirects(self.confirm(url, data, preview), url)
        approvals = Project.objects.get().runner_approvals["1"]["routes"]
        self.assertEqual(set(approvals), {"implementation", "analysis"})

    def test_required_fix_review_uses_the_review_connection_with_incoming_prs_off(self):
        local = Credential(name="Local builder", provider="opencode", kind="connection")
        local.set_secret(
            json.dumps({"provider": "ollama", "base_url": "http://192.0.2.42:11434"})
        )
        local.save()
        RunnerSettings.objects.filter(pk=1).update(
            implementation_credential=local,
            implementation_backend="opencode",
            implementation_model="bonsai:2.5",
            review_mode="explicit",
            review_credential=self.account,
            review_model="gpt-6.3-astra",
        )
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1"],
            fix_issues="on",
            require_independent_review=["off", "on"],
            publish_prs="on",
            validation_profile=ValidationChecks.STDLIB,
            **{
                "runner-factory_mode": "replace",
                "runner-factory": json.dumps(
                    {"roles": {"reviewer-code": {"model": "gpt-6.2-sol"}}}
                ),
            },
        )
        preview = self.preview(url, data)
        summary = preview.context["access_review"]
        self.assertTrue(summary["require_independent_review"])
        self.assertFalse(summary["review_prs"])
        runner = summary["runners"][0]
        self.assertTrue(runner["fix_review_required"])
        self.assertTrue(runner["fix_review_available"])
        self.assertEqual(runner["routes"][1]["account_name"], self.account.name)
        self.assertEqual(runner["routes"][1]["model"], "gpt-6.3-astra")
        self.assertEqual(
            runner["routes"][1]["role_models"],
            [{"label": "Code review", "model": "gpt-6.2-sol"}],
        )
        self.assertContains(
            preview,
            "Pull requests can open after the required checks and reviews pass.",
        )
        self.assertNotContains(preview, "192.0.2.42")
        self.assertRedirects(self.confirm(url, data, preview), url)
        project = Project.objects.get()
        self.assertEqual(
            project.runner_approvals["1"]["routes"]["review"]["credential_id"],
            self.account.pk,
        )
        self.assertTrue(project.require_independent_review)
        self.assertFalse(project.review_prs or project.publish_reviews)

    def test_preview_keeps_mandatory_fix_review_when_independent_review_is_off(self):
        RunnerSettings.objects.filter(pk=1).update(
            review_mode="disabled",
        )
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1"],
            fix_issues="on",
            require_independent_review="off",
            publish_prs="on",
            validation_profile=ValidationChecks.STDLIB,
            **{
                "runner-factory_mode": "replace",
                "runner-factory": '{"enabled": true}',
            },
        )
        preview = self.preview(url, data)
        summary = preview.context["access_review"]
        self.assertFalse(summary["require_independent_review"])
        runner = summary["runners"][0]
        self.assertTrue(runner["fix_review_required"])
        self.assertFalse(runner["fix_review_available"])
        self.assertTrue(runner["routes"][1]["disabled"])
        self.assertContains(
            preview, "Fixes will wait for an available review connection."
        )
        changed = self.confirm(
            url, {**data, "require_independent_review": ["off", "on"]}, preview
        )
        self.assertContains(changed, "Project access changed or the review expired.")
        self.assertFalse(Project.objects.exists())
        self.assertRedirects(self.confirm(url, data, preview), url)
        self.assertFalse(Project.objects.get().require_independent_review)

    def test_review_uses_settings_import_and_reserves_project_credential_from_publication(
        self,
    ):
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.PRIVATE, allowed_runners=["1"], credential=self.writer.pk
        )
        review = self.preview(url, data)
        summary = review.context["access_review"]
        self.assertEqual(summary["import_name"], self.importer.name)
        self.assertEqual(summary["runners"][0]["source_name"], self.reader.name)
        self.assertEqual(summary["runners"][0]["publication_name"], "")
        self.assertContains(review, "Reserved GitHub credential")
        self.assertContains(
            review, f'<a href="{reverse("api_settings")}">Settings</a>', html=True
        )
        self.assertNotContains(review, "synthetic-import-secret")
        self.assertNotContains(review, "synthetic-writer-secret")
        self.assertNotContains(review, self.importer.encrypted_payload)
        self.assertNotContains(review, self.writer.encrypted_payload)

        unsafe = Client(enforce_csrf_checks=True).post(
            url, {**data, "access_confirmation": summary["confirmation"]}
        )
        self.assertEqual(unsafe.status_code, 403)
        self.assertFalse(Project.objects.exists())
        self.assertRedirects(self.confirm(url, data, review), url)
        project = Project.objects.get()
        self.assertEqual(project.credential, self.writer)
        self.assertIsNone(project.runner_approvals["1"]["publication"])

    def test_review_reports_missing_settings_import_even_with_reserved_project_credential(
        self,
    ):
        settings = APISettings.objects.get(pk=1)
        settings.github_credential = None
        settings.save(update_fields=["github_credential"])
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.PRIVATE, allowed_runners=["1"], credential=self.writer.pk
        )
        review = self.preview(url, data)
        self.assertEqual(review.context["access_review"]["import_name"], "")
        self.assertContains(review, "No import credential available")
        self.assertContains(
            review,
            f'<p class="field-hint">Choose in <a href="{reverse("api_settings")}">Settings</a>.</p>',
            html=True,
        )
        self.assertRedirects(self.confirm(url, data, review), url)
        self.assertEqual(Project.objects.get().credential, self.writer)

    def test_rotating_settings_import_invalidates_confirmation_with_a_reserved_project_credential(
        self,
    ):
        project = Project.objects.create(
            **self.project_data(
                mode=ProjectMode.PRIVATE,
                credential=self.writer,
            )
        )
        editor, data = self.edit_data(
            project,
            mode=ProjectMode.PRIVATE,
            allowed_runners=["1"],
            credential=self.writer.pk,
        )
        review = self.preview(editor, data)
        self.importer.set_secret("synthetic-rotated-import-secret")
        self.importer.save()
        refreshed = self.confirm(editor, data, review)
        self.assertContains(refreshed, "Project access changed or the review expired.")
        self.assertEqual(
            refreshed.context["access_review"]["import_name"], self.importer.name
        )
        self.assertNotContains(refreshed, "synthetic-rotated-import-secret")
        project.refresh_from_db()
        self.assertEqual(project.runner_approvals, {})
        self.assertRedirects(
            self.confirm(editor, data, refreshed), reverse("project_list")
        )
        project.refresh_from_db()
        self.assertEqual(project.credential, self.writer)
        self.assertTrue(project.runner_approvals)

    def test_unverified_subscription_requires_login_and_first_login_requires_new_consent(
        self,
    ):
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.PRIVATE, allowed_runners=["1"], review_prs="on"
        )
        self.assertRedirects(self.confirm(url, data, self.preview(url, data)), url)
        project = Project.objects.get()
        pending = self.credential(
            "Pending studio subscription",
            "managed-subscription-login",
            provider=Credential.Provider.CODEX,
            verified=False,
        )
        RunnerSettings.objects.filter(pk=1).update(implementation_credential=pending)
        editor, edit = self.edit_data(
            project, mode=ProjectMode.PRIVATE, allowed_runners=["1"], review_prs="on"
        )
        response = self.client.get(editor)
        self.assertEqual(response.context["form"]["allowed_runners"].value(), [])
        self.assertContains(
            response,
            f'<a href="{reverse("credential_list")}">Connections</a>',
            html=True,
        )
        self.assertContains(response, "Verify the subscription login")
        rejected = self.client.post(editor, edit)
        self.assertIn("allowed_runners", rejected.context["form"].errors)
        self.assertIsNone(rejected.context["access_review"])

        verified = verify_fixture_subscription(pending)
        response = self.client.get(editor)
        self.assertEqual(response.context["form"]["allowed_runners"].value(), [])
        self.assertNotContains(response, "Verify the subscription login")
        review = self.preview(editor, edit)
        self.assertContains(review, pending.name)
        self.assertNotContains(review, verified.account)
        project.refresh_from_db()
        self.assertEqual(
            project.runner_approvals["1"]["credential_id"], self.account.pk
        )
        self.assertRedirects(self.confirm(editor, edit, review), url)
        project.refresh_from_db()
        self.assertEqual(project.runner_approvals["1"]["credential_id"], pending.pk)

    def test_transferred_repository_needs_verified_sync_and_new_runner_confirmation(
        self,
    ):
        project = Project.objects.create(
            **self.project_data(
                mode=ProjectMode.PRIVATE,
                monitored=True,
                review_prs=True,
                github_repository_id=41,
                github_owner_id=57,
            )
        )
        access = {
            "mode": ProjectMode.PRIVATE,
            "monitored": "on",
            "review_prs": "on",
            "allowed_runners": ["1"],
        }
        editor, data = self.edit_data(project, **access)
        url = reverse("project_list")
        initial = self.preview(editor, data)
        self.assertNotContains(initial, "GitHub must verify the repository owner")
        self.assertRedirects(self.confirm(editor, data, initial), url)

        with transaction.atomic():
            RunnerSettings.objects.select_for_update().get(pk=1)
            project = Project.objects.select_for_update().get(pk=project.pk)
            revoke_observed_repository_owner(
                project, repository_authority_state(project)
            )
        editor, data = self.edit_data(project, **access)
        response = self.client.get(editor)
        self.assertContains(response, "GitHub must verify the repository owner")
        self.assertContains(
            response,
            f'<a href="{reverse("index")}?project={project.pk}">Sync GitHub now in Queue</a>',
            html=True,
        )
        self.assertNotContains(response, "Configure an assigned identity")
        blocked = self.client.post(editor, data)
        self.assertContains(
            blocked, "Sync this repository with GitHub before confirming runner access."
        )
        self.assertIsNone(blocked.context["access_review"])
        project.refresh_from_db()
        self.assertEqual(project.runner_approvals, {})

        new_url = "https://github.com/new-owner/library.git"
        verified = accept_repository_observation(
            project=project,
            expected=repository_authority_state(project),
            repository={
                "repository_id": 41,
                "owner_id": 58,
                "repository_url": new_url,
                "default_branch": "main",
            },
        )
        editor, data = self.edit_data(verified, repository_url=new_url, **access)
        response = self.client.get(editor)
        self.assertNotContains(response, "GitHub must verify the repository owner")
        self.assertEqual(response.context["form"]["allowed_runners"].value(), [])
        review = self.preview(editor, data)
        self.assertEqual(review.context["access_review"]["upstream"], new_url)
        self.assertRedirects(self.confirm(editor, data, review), url)
        verified.refresh_from_db()
        self.assertEqual(verified.runner_approvals["1"]["repository_owner_id"], 58)

    def test_rotated_ollama_connection_requires_review_without_exposing_endpoints(self):
        endpoints = [
            "http://192.0.2.41:11434",
            "http://198.51.100.42:11434",
            "http://203.0.113.43:11434",
        ]
        account = Credential(
            name="Studio Ollama",
            provider=Credential.Provider.OPENCODE,
            kind=Credential.Kind.CONNECTION,
        )
        account.set_secret(json.dumps({"provider": "ollama", "base_url": endpoints[0]}))
        account.save()
        RunnerSettings.objects.filter(pk=1).update(
            implementation_backend=Credential.Provider.OPENCODE,
            implementation_model="qwen3-coder:30b",
            review_model="qwen3-coder:30b",
            implementation_credential=account,
        )
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.PRIVATE, allowed_runners=["1"], review_prs="on"
        )
        initial = self.preview(url, data)
        self.assertContains(initial, "Ollama connection revision 1")
        self.assertNotContains(initial, "Ollama connection details changed.")
        self.assertRedirects(self.confirm(url, data, initial), url)
        project = Project.objects.get()

        account.set_secret(json.dumps({"provider": "ollama", "base_url": endpoints[1]}))
        account.save()
        editor, data = self.edit_data(
            project, mode=ProjectMode.PRIVATE, allowed_runners=["1"], review_prs="on"
        )
        ordinary = self.client.get(editor)
        self.assertEqual(ordinary.context["form"]["allowed_runners"].value(), [])
        self.assertNotContains(ordinary, "Ollama connection revision")
        self.assertNotContains(ordinary, "Ollama connection details changed.")
        review = self.preview(editor, data)
        self.assertContains(review, "Ollama connection revision 2")
        self.assertContains(review, "Ollama connection details changed.")
        self.assertContains(review, account.name)
        project.refresh_from_db()
        self.assertEqual(project.runner_approvals["1"]["connection_version"], 1)

        account.set_secret(json.dumps({"provider": "ollama", "base_url": endpoints[2]}))
        account.save()
        stale = self.confirm(editor, data, review)
        self.assertContains(stale, "Project access changed or the review expired.")
        self.assertContains(stale, "Ollama connection details changed.")
        self.assertContains(stale, "Ollama connection revision 3")
        project.refresh_from_db()
        self.assertEqual(project.runner_approvals["1"]["connection_version"], 1)
        for response in (initial, ordinary, review, stale):
            for endpoint in endpoints:
                self.assertNotContains(
                    response, endpoint.removeprefix("http://").split(":")[0]
                )

        self.assertRedirects(self.confirm(editor, data, stale), url)
        project.refresh_from_db()
        self.assertEqual(project.runner_approvals["1"]["connection_version"], 3)

    def test_confirmation_is_stale_after_writer_rotation(self):
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1"],
            review_prs="on",
            publish_reviews="on",
        )
        review = self.preview(url, data)
        self.writer.set_secret("synthetic-writer-replacement")
        self.writer.save()
        response = self.confirm(url, data, review)
        self.assertContains(response, "Project access changed or the review expired.")
        self.assertFalse(Project.objects.exists())
        self.assertRedirects(self.confirm(url, data, response), url)
        self.assertEqual(
            Project.objects.get().runner_approvals["1"]["publication"][
                "secret_version"
            ],
            2,
        )

    def test_replacing_account_override_or_target_requires_new_review(self):
        url = reverse("project_list")
        account = self.credential(
            "Separate subscription",
            "managed-subscription-login",
            provider=Credential.Provider.CODEX,
        )
        data = self.project_data(
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1"],
            fix_issues="on",
            publish_prs="on",
        )
        review = self.preview(url, data)
        changed = {
            **data,
            "fork_url": "https://github.com/fictional-maintainers/library",
            "runner-implementation_credential_id_mode": "replace",
            "runner-implementation_credential_id": account.pk,
        }
        response = self.confirm(url, changed, review)
        self.assertContains(response, "Project access changed or the review expired.")
        self.assertFalse(Project.objects.exists())
        summary = response.context["access_review"]
        self.assertEqual(
            summary["runners"][0]["routes"][0]["account_name"], account.name
        )
        self.assertEqual(
            summary["push_target"],
            "https://github.com/fictional-maintainers/library.git",
        )
        self.assertRedirects(self.confirm(url, changed, response), url)
        self.assertEqual(
            Project.objects.get().runner_approvals["1"]["credential_id"], account.pk
        )

    def test_github_writes_reject_profiles_that_resolve_to_different_publishers(self):
        identity = RunnerIdentity.objects.create(name="secondary-preview")
        publisher = self.credential(
            "Separate release publisher", "different-publisher-secret"
        )
        profile = RunnerSettings.objects.create(
            name="Second profile",
            identity=identity,
            enabled=True,
            implementation_backend="codex",
            implementation_model="gpt-5.4",
            implementation_credential=self.account,
            issue_credential=self.reader,
            repository_credential=publisher,
        )
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1", str(profile.pk)],
            review_prs="on",
            publish_reviews="on",
        )
        response = self.client.post(url, data)
        self.assertContains(
            response, "Choose Code Runners that share one GitHub publication connection"
        )
        self.assertIsNone(response.context["access_review"])
        self.assertFalse(Project.objects.exists())

        RunnerSettings.objects.filter(pk=profile.pk).update(
            repository_credential=self.writer
        )
        self.assertRedirects(self.confirm(url, data, self.preview(url, data)), url)
        self.assertEqual(len(Project.objects.get().runner_approvals), 2)

    def test_unavailable_unknown_or_duplicate_runner_never_records_consent(self):
        url = reverse("project_list")
        for selection in (["9999"], ["1", "1"], ["1"]):
            with self.subTest(selection=selection):
                if selection == ["1"]:
                    RunnerSettings.objects.filter(pk=1).update(identity=None)
                response = self.client.post(
                    url,
                    self.project_data(
                        mode=ProjectMode.PRIVATE, allowed_runners=selection
                    ),
                )
                self.assertIn("allowed_runners", response.context["form"].errors)
                self.assertIsNone(response.context["access_review"])
                self.assertFalse(Project.objects.exists())

    def test_redaction_blocks_consent_when_runner_label_contains_credential_material(
        self,
    ):
        RunnerSettings.objects.filter(pk=1).update(
            name="profile synthetic-reader-secret"
        )
        url = reverse("project_list")
        response = self.client.post(
            url, self.project_data(mode=ProjectMode.PRIVATE, allowed_runners=["1"])
        )
        self.assertContains(response, "Access details are unavailable.")
        self.assertNotContains(response, "synthetic-reader-secret")
        self.assertIsNone(response.context["access_review"])
        self.assertFalse(Project.objects.exists())

    def test_changed_account_unchecks_source_access_for_private_fixes(self):
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.PRIVATE, allowed_runners=["1"], fix_issues="on"
        )
        self.assertRedirects(self.confirm(url, data, self.preview(url, data)), url)
        project = Project.objects.get()
        QueueItem.objects.create(project=project, title="Synthetic private fix")
        account = self.credential(
            "Replacement account",
            "managed-subscription-login",
            provider=Credential.Provider.CODEX,
        )
        RunnerSettings.objects.filter(pk=1).update(implementation_credential=account)
        response = self.client.get(url)
        self.assertContains(response, "Review Code Runner access")
        self.assertContains(response, "Private fixes in History")
        response = self.client.get(reverse("edit_project", args=[project.pk]))
        self.assertEqual(response.context["form"]["allowed_runners"].value(), [])
        self.assertContains(response, "Source access changed. Review required.")

    def test_downgrade_revokes_writes_and_subsequent_escalation_is_default_off(self):
        url = reverse("project_list")
        data = self.project_data(
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1"],
            fix_issues="on",
            publish_prs="on",
            review_prs="on",
            publish_reviews="on",
            analyze_project="on",
            file_issues="on",
        )
        self.assertRedirects(self.confirm(url, data, self.preview(url, data)), url)
        project = Project.objects.get()
        editor, edit = self.edit_data(project)
        self.assertRedirects(
            self.client.post(editor, {**data, **edit, "mode": ProjectMode.PRIVATE}), url
        )
        project.refresh_from_db()
        self.assertEqual(project.mode, ProjectMode.PRIVATE)
        self.assertTrue(
            project.fix_issues and project.review_prs and project.analyze_project
        )
        self.assertTrue(project.runner_approvals)
        self.assertFalse(
            project.publish_prs or project.publish_reviews or project.file_issues
        )
        self.assertContains(self.client.get(url), "Private fixes in History")

        editor, edit = self.edit_data(
            project,
            mode=ProjectMode.CONTRIBUTE,
            allowed_runners=["1"],
            fix_issues="on",
            review_prs="on",
            analyze_project="on",
        )
        response = self.preview(editor, edit)
        self.assertEqual(response.context["access_review"]["writes"], [])
        self.assertRedirects(self.confirm(editor, edit, response), url)
        project.refresh_from_db()
        self.assertEqual(project.mode, ProjectMode.CONTRIBUTE)
        self.assertFalse(
            project.publish_prs or project.publish_reviews or project.file_issues
        )
