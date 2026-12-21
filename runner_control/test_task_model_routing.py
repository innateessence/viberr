from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from credentials.models import RunnerPreflightGrant, SubscriptionLogin
from vibearr_runner.controller import Controller
from vibearr_runner.factory_routing import AGENT_ROLES, REVIEWERS
from vibearr_runner.gates import SubscriptionBinding, UsageReading, UsageWindow
from vibearr_runner.journal import Journal
from vibearr_runner.recovery import RecoveryCoordinator
from work_queue.models import QueueItem
from work_queue.services import enqueue_item
from work_queue.test_review_queue import pull, reconcile

from .configuration import (
    configuration_document,
    effective_project_configuration,
    shared_configuration,
)
from .deletion import delete_credential
from .models import Run
from .native_services import authorize, selected_account
from .services import RunConflict
from .settings_models import ProjectRunnerSettings, TokenBudget
from .test_analysis_control import AnalysisFixture
from .test_support import approve_test_project, claim_hints


class TaskModelRoutingTests(AnalysisFixture, TestCase):
    def set_models(self, **models):
        for field, model in models.items():
            setattr(self.settings, field, model)
        self.settings.save(update_fields=list(models))

    def override_project(self, **values):
        ProjectRunnerSettings.objects.update_or_create(
            project=self.project,
            defaults={
                "overrides": {
                    field: {"mode": "replace", "value": value}
                    for field, value in values.items()
                }
            },
        )

    def claim_coding(self):
        approve_test_project(self.project, self.settings, publish_prs=True)
        item = enqueue_item(project=self.project, title="Implementation task")
        response = self.configured_review_claim(item_id=item.pk)
        self.assertEqual(response.status_code, 200, response.content)
        run = Run.objects.get(pk=response.json()["run"]["id"])
        self.assertEqual(run.state, Run.State.ACTIVE)
        return run

    def assert_model_grant(self, run, model):
        self.assertEqual(selected_account(run)["model"], model)
        response = self.grant(run, "implementation")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["credential"]["id"], self.login.pk)

    def test_blank_models_follow_project_implementation_override(self):
        self.override_project(implementation_model="project-model")
        [project] = configuration_document(self.runner)["projects"]
        self.assertEqual(project["effective"]["review_model"], "project-model")
        self.assertEqual(project["effective"]["analysis_model"], "project-model")
        self.assert_model_grant(self.claim_analysis(), "project-model")

    def test_invalid_codex_override_blocks_only_workflows_that_use_it(self):
        self.project.fix_issues = self.project.review_prs = True
        self.project.save(update_fields=["fix_issues", "review_prs"])
        reconcile(self.project.pk, pull())
        self.override_project(implementation_model="claude-sonnet-4-6")
        project = effective_project_configuration(self.project, self.runner)
        self.assertEqual(
            [(error["field"], error["code"]) for error in project["errors"]],
            [("implementation_model", "invalid_model")],
        )
        self.assertFalse(project["review_dispatch_available"])
        self.assertFalse(project["analysis_dispatch_available"])

        self.set_models(review_model="review-model", analysis_model="analysis-model")
        project = effective_project_configuration(self.project, self.runner)
        self.assertFalse(project["structurally_valid"])
        self.assertTrue(project["review_dispatch_available"])
        self.assertTrue(project["analysis_dispatch_available"])
        self.assert_model_grant(self.claim_analysis(), "analysis-model")

    def test_backend_override_does_not_inherit_another_providers_models(self):
        self.set_models(review_model="review-model", analysis_model="analysis-model")
        claude = self.review_credential(
            "Claude", "claude", "login", "managed-subscription-login"
        )
        model = "claude-sonnet-4-6"
        self.override_project(
            implementation_backend="claude",
            implementation_model=model,
            implementation_credential_id=claude.pk,
            factory={"enabled": True},
        )
        project = effective_project_configuration(self.project, self.runner)
        self.assertTrue(project["structurally_valid"], project["errors"])
        effective = project["effective"]
        self.assertEqual(effective["review_model"], model)
        self.assertEqual(effective["analysis_model"], model)
        self.assertEqual(
            {entry["model"] for entry in effective["factory"]["roles"].values()},
            {model},
        )
        approve_test_project(self.project, self.settings)
        self.assertEqual(
            selected_account(self.claim_analysis())["credential_id"], claude.pk
        )

    def test_enabled_factory_routes_review_and_decision_and_preserves_role_overrides(
        self,
    ):
        self.set_models(review_model="review-model", analysis_model="analysis-model")
        self.override_project(
            implementation_model="project-model",
            factory={"enabled": True, "roles": {"reviewer-ui": {"model": "ui-model"}}},
        )
        run = self.claim_coding()
        self.assert_model_grant(run, "project-model")
        self.assertEqual(
            {
                role: value["model"]
                for role, value in run.configuration_snapshot["effective"]["factory"][
                    "roles"
                ].items()
            },
            {
                **dict.fromkeys(AGENT_ROLES, "project-model"),
                **dict.fromkeys((*REVIEWERS, "decision"), "review-model"),
                "reviewer-ui": "ui-model",
            },
        )
        self.set_models(analysis_model="analysis-next")
        self.assert_model_grant(run, "project-model")
        self.set_models(review_model="review-next")
        with self.assertRaisesMessage(
            RunConflict, "Factory role model selection changed"
        ):
            authorize(run)
        self.assertEqual(self.grant(run, "implementation").status_code, 409)

    def test_disabled_factory_ignores_unrelated_model_edits(self):
        run = self.claim_coding()
        frozen = run.configuration_snapshot["effective"]
        self.assertFalse(frozen["factory"]["enabled"])
        self.assertNotIn("review_model", frozen)
        self.assertNotIn("analysis_model", frozen)
        self.set_models(review_model="review-model", analysis_model="analysis-model")
        authorize(run)
        self.assert_model_grant(run, "test-model")

    def test_private_review_uses_its_frozen_model_and_existing_credential_scope(self):
        self.project.review_prs = True
        self.project.save(update_fields=["review_prs"])
        reconcile(self.project.pk, pull())
        self.set_models(review_model="review-model", analysis_model="analysis-model")
        revision = shared_configuration(self.runner)["revision"]
        self.set_models(review_model="review-next")
        stale = self.configured_review_claim(configuration_revision=revision)
        self.assertEqual(stale.status_code, 400, stale.content)
        self.assertIn("configuration_revision", stale.json()["errors"])

        run = self.claim_review()
        self.set_models(implementation_model="", analysis_model="analysis-next")
        self.assert_model_grant(run, "review-next")
        self.assertEqual(self.grant(run, "repository").status_code, 400)
        self.set_models(review_model="review-latest")
        self.assertEqual(self.grant(run, "implementation").status_code, 409)

    def test_private_analysis_uses_its_frozen_model_and_existing_credential_scope(self):
        self.set_models(review_model="review-model", analysis_model="analysis-model")
        run = self.claim_analysis()
        self.set_models(implementation_model="", review_model="review-next")
        self.assert_model_grant(run, "analysis-model")
        self.assertEqual(self.grant(run, "repository").status_code, 400)
        self.set_models(analysis_model="analysis-next")
        self.assertEqual(self.grant(run, "implementation").status_code, 409)


class MixedTaskModelRoutingTests(AnalysisFixture, TestCase):
    def configure_mixed(self, *, review_mode="explicit"):
        ollama = self.review_credential(
            "Ollama fixture",
            "opencode",
            "connection",
            '{"provider":"ollama","base_url":"http://ollama.fixture:11434"}',
        )
        self.settings.implementation_backend = "opencode"
        self.settings.implementation_model = "bonsai:2.5"
        self.settings.implementation_credential = ollama
        self.settings.review_mode = review_mode
        self.settings.review_credential = self.login
        self.settings.review_model = "gpt-6.3-astra"
        self.settings.save()
        self.project.fix_issues = self.project.review_prs = True
        approve_test_project(self.project, self.settings)
        reconcile(self.project.pk, pull())
        self.reconcile_scan()
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=ollama)
        return ollama

    def exact_preflight(self, item, credential, **fields):
        selection = claim_hints(self.runner, item_id=item.pk)
        selection.pop("configuration_revision")
        return self.client.post(
            reverse("runner_selected_secret"),
            {
                **selection,
                "scope": "preflight",
                "backend": credential.provider,
                "credential_id": credential.pk,
                **fields,
            },
            content_type="application/json",
        )

    def test_claim_freezes_only_review_account_and_rejects_wrong_preflight(self):
        ollama = self.configure_mixed()
        item = QueueItem.objects.get(project=self.project, source=QueueItem.Source.PULL)
        self.assertEqual(self.exact_preflight(item, ollama).status_code, 400)
        allowed = self.exact_preflight(item, self.login)
        self.assertEqual(allowed.status_code, 200, allowed.content)
        run = self.claim_review()
        self.assertEqual(
            {
                entry["id"]
                for entry in run.configuration_snapshot["credential_references"]
            },
            {self.login.pk, self.issue.pk},
        )
        self.assertEqual(selected_account(run)["model"], "gpt-6.3-astra")
        ollama.revoke()
        self.assertEqual(
            self.grant(run, "implementation").json()["credential"]["id"], self.login.pk
        )
        self.settings.review_model = "gpt-6.3-astra-next"
        self.settings.save(update_fields=["review_model"])
        self.assertEqual(self.grant(run, "implementation").status_code, 409)

    def test_pending_or_unverified_review_does_not_block_inherited_analysis(self):
        ollama = self.configure_mixed(review_mode="disabled")
        self.settings.review_mode = "explicit"
        self.settings.save(update_fields=["review_mode"])
        configuration = shared_configuration(self.runner)
        [project] = configuration["profiles"][0]["projects"]
        self.assertFalse(project["review_dispatch_available"])
        self.assertEqual(project["effective"]["review_backend"], "")
        self.assertNotIn(
            self.login.pk, {row["id"] for row in configuration["credentials"]}
        )
        approve_test_project(self.project, self.settings)
        SubscriptionLogin.objects.filter(credential_id=self.login.pk).update(
            account_owner=False
        )
        page = self.candidates()
        self.assertNotIn("review", {row["workflow"] for row in page["items"]})
        run = self.claim_analysis()
        self.assertEqual(selected_account(run)["model"], "bonsai:2.5")
        self.assertEqual(
            self.grant(run, "implementation").json()["credential"]["id"], ollama.pk
        )

    def test_review_only_profile_rejects_inheritance_from_disabled_fixes(self):
        ollama = self.configure_mixed()
        self.settings.implementation_enabled = False
        with self.assertRaises(ValidationError) as invalid:
            self.settings.save()
        self.assertIn("analysis_mode", invalid.exception.message_dict)
        self.settings.analysis_mode = "disabled"
        self.settings.save()
        approve_test_project(self.project, self.settings)
        configuration = shared_configuration(self.runner)
        [project] = configuration["profiles"][0]["projects"]
        self.assertFalse(project["native_dispatch_available"])
        self.assertFalse(project["analysis_dispatch_available"])
        self.assertTrue(project["review_dispatch_available"])
        self.assertNotIn(ollama.pk, {row["id"] for row in configuration["credentials"]})
        self.assertEqual(
            selected_account(self.claim_review())["credential_id"], self.login.pk
        )

    def test_deleting_builder_keeps_an_owned_explicit_review_authorized(self):
        ollama = self.configure_mixed()
        run = self.claim_review()
        delete_credential(ollama.pk)
        self.settings.refresh_from_db()
        self.assertTrue(self.settings.enabled)
        self.assertFalse(self.settings.paused)
        self.assertFalse(self.settings.implementation_enabled)
        self.assertEqual(self.settings.analysis_mode, "disabled")
        self.assertEqual(self.settings.review_mode, "explicit")
        self.assertEqual(
            self.grant(run, "implementation").json()["credential"]["id"], self.login.pk
        )
        with self.assertRaises(ValidationError):
            delete_credential(self.login.pk)

    def test_deleting_builder_preserves_an_approved_project_fix_override(self):
        ollama = self.configure_mixed()
        override = self.review_credential(
            "Project Ollama",
            "opencode",
            "connection",
            '{"provider":"ollama","base_url":"http://project.fixture:11434"}',
        )
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                "implementation_credential_id": {
                    "mode": "replace",
                    "value": override.pk,
                }
            },
        )
        approve_test_project(self.project, self.settings)
        delete_credential(ollama.pk)
        self.settings.refresh_from_db()
        self.assertTrue(self.settings.enabled)
        self.assertFalse(self.settings.paused)
        self.assertTrue(self.settings.implementation_enabled)
        self.assertIsNone(self.settings.implementation_credential_id)
        self.assertEqual(self.settings.analysis_mode, "inherit")
        run = self.claim_analysis()
        self.assertEqual(selected_account(run)["credential_id"], override.pk)

    def test_deleting_builder_keeps_an_approved_inherited_review_on_override(self):
        ollama = self.configure_mixed()
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                field: {"mode": "replace", "value": value}
                for field, value in {
                    "implementation_backend": "codex",
                    "implementation_model": "gpt-6.2-sol",
                    "implementation_credential_id": self.login.pk,
                }.items()
            },
        )
        self.settings.review_mode = "inherit"
        self.settings.save(update_fields=["review_mode"])
        delete_credential(ollama.pk)
        [project] = shared_configuration(self.runner)["profiles"][0]["projects"]
        self.assertFalse(project["native_dispatch_available"])
        self.assertTrue(project["review_dispatch_available"])
        run = self.claim_review()
        self.assertEqual(selected_account(run)["credential_id"], self.login.pk)

    def test_explicit_factory_requires_an_enabled_review_route(self):
        self.configure_mixed()
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={"factory": {"mode": "replace", "value": {"enabled": True}}},
        )
        fix = enqueue_item(project=self.project, title="Requires builder and review")
        for mode in ("explicit", "disabled", "inherit"):
            self.settings.review_mode = mode
            self.settings.review_model = "" if mode == "inherit" else "gpt-6.3-astra"
            self.settings.save(update_fields=["review_mode", "review_model"])
            approve_test_project(self.project, self.settings)
            self.assertEqual(
                fix.pk in {row["item_id"] for row in self.candidates()["items"]},
                mode != "disabled",
            )

    def required_fix(self, **factory):
        builder = self.configure_mixed()
        self.project.review_prs = False
        self.project.require_independent_review = True
        self.project.save(update_fields=["review_prs", "require_independent_review"])
        if factory:
            ProjectRunnerSettings.objects.create(
                project=self.project,
                overrides={"factory": {"mode": "replace", "value": factory}},
            )
        return builder, enqueue_item(
            project=self.project, title="Requires independent review"
        )

    def role_grant(self, run, purpose, **fields):
        return self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": "run",
                "purpose": purpose,
                "run_id": str(run.pk),
                "claim_token": str(run.item.claim_token),
                **fields,
            },
            content_type="application/json",
        )

    def claim_fix(self, item):
        response = self.configured_review_claim(item_id=item.pk)
        self.assertEqual(response.status_code, 200, response.content)
        return Run.objects.get(pk=response.json()["run"]["id"])

    def test_required_factory_review_pins_both_routes_without_incoming_reviews(self):
        builder, item = self.required_fix(
            enabled=False,
            max_repairs=0,
            roles={"reviewer-code": {"model": "gpt-6.2-sol"}},
        )
        self.assertEqual(self.exact_preflight(item, self.login).status_code, 400)
        self.assertEqual(
            self.exact_preflight(item, builder, purpose="review").status_code, 400
        )
        self.assertEqual(
            self.exact_preflight(item, self.login, purpose="review").status_code, 200
        )
        self.assertEqual(self.exact_preflight(item, builder).status_code, 200)
        run = self.claim_fix(item)
        snapshot = run.configuration_snapshot
        self.assertIs(snapshot["fix_review_routing"], True)
        self.assertIs(snapshot["review_prs"], False)
        effective = snapshot["effective"]
        self.assertEqual(effective["review_backend"], "codex")
        self.assertEqual(effective["review_model"], "gpt-6.3-astra")
        self.assertEqual(effective["review_credential_id"], self.login.pk)
        self.assertIs(effective["factory"]["enabled"], True)
        self.assertEqual(effective["factory"]["max_repairs"], 0)
        self.assertEqual(
            effective["factory"]["roles"]["reviewer-code"]["model"], "gpt-6.2-sol"
        )
        self.assertEqual(
            effective["factory"]["roles"]["decision"]["model"], "gpt-6.3-astra"
        )
        self.assertEqual(effective["factory"]["roles"]["build"]["model"], "bonsai:2.5")
        self.assertEqual(
            {
                entry["id"]: entry["secret_version"]
                for entry in snapshot["credential_references"]
            },
            {
                entry.pk: entry.secret_version
                for entry in (builder, self.login, self.issue)
            },
        )
        build = self.role_grant(run, "implementation", role="build")
        self.assertEqual(build.status_code, 200, build.content)
        self.assertEqual(build.json()["credential"]["id"], builder.pk)
        review = self.role_grant(run, "review", role="reviewer-code")
        self.assertEqual(review.status_code, 200, review.content)
        self.assertEqual(review.json()["credential"]["id"], self.login.pk)
        self.assertEqual(review.json()["access_mode"], "review-read-only")
        for purpose, fields in (
            ("review", {}),
            ("review", {"role": "build"}),
            ("review", {"role": "reviewer-any"}),
            ("review", {"role": "decision", "scope": "reconciliation"}),
            ("review", {"role": "decision", "credential_id": builder.pk}),
            ("implementation", {"role": "decision"}),
            ("repository", {"role": "decision"}),
        ):
            self.assertEqual(self.role_grant(run, purpose, **fields).status_code, 400)

    def test_required_reviewer_drain_and_preflight_revision_follow_exact_item(self):
        _, fix = self.required_fix()
        self.login.token_budget = TokenBudget.objects.create(
            name="Review drains", drain_at_hours=24, drain_remaining_percent=5
        )
        self.login.save(update_fields=["token_budget"])
        page = self.candidates()
        rows = {row["workflow"]: row for row in page["items"]}
        self.assertEqual(rows["native"]["drain_profile_ids"], [self.settings.pk])
        self.assertEqual(rows["analysis"]["drain_profile_ids"], [])
        selectors = claim_hints(self.runner, item_id=fix.pk)
        RunnerPreflightGrant.objects.filter(
            runner=self.runner, credential=self.login
        ).delete()
        response = self.client.post(
            reverse("runner_claim"),
            {**selectors, "run_id": str(uuid4())},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("configuration_revision", response.json()["errors"])
        self.assertNotIn(
            "native", {row["workflow"] for row in self.candidates()["items"]}
        )
        exact = {
            key: value
            for key, value in selectors.items()
            if key != "configuration_revision"
        }
        response = self.client.post(
            reverse("runner_selected_secret"),
            {
                **exact,
                "scope": "preflight",
                "purpose": "review",
                "backend": "codex",
                "credential_id": self.login.pk,
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409, response.content)

    def test_existing_fix_retains_review_when_project_preference_is_turned_off(self):
        _, item = self.required_fix()
        run = self.claim_fix(item)
        self.project.require_independent_review = False
        self.project.save(update_fields=["require_independent_review"])
        [profile] = shared_configuration(self.runner)["profiles"]
        [project] = profile["projects"]
        self.assertFalse(project["review_dispatch_available"])
        self.assertFalse(project["effective"]["factory"]["enabled"])
        self.assertIn(
            self.login.pk, {account["credential_id"] for account in profile["accounts"]}
        )
        usage = self.client.post(
            reverse("runner_selected_secret"),
            {"scope": "preflight", "backend": "codex", "credential_id": self.login.pk},
            content_type="application/json",
        )
        self.assertEqual(usage.status_code, 200, usage.content)
        self.assertIn("subscription_account", usage.json())
        response = self.role_grant(run, "review", role="decision")
        self.assertEqual(response.status_code, 200, response.content)
        self.login.revoke()
        for purpose, role in (("review", "decision"), ("implementation", "build")):
            response = self.role_grant(run, purpose, role=role)
            self.assertEqual(response.status_code, 409, response.content)

    def test_losing_either_preflight_grant_fences_both_active_factory_roles(self):
        builder, item = self.required_fix()
        run = self.claim_fix(item)
        for account in (builder, self.login):
            with self.subTest(provider=account.provider):
                RunnerPreflightGrant.objects.filter(
                    runner=self.runner, credential=account
                ).delete()
                for purpose, role in (
                    ("implementation", "build"),
                    ("review", "decision"),
                ):
                    response = self.role_grant(run, purpose, role=role)
                    self.assertEqual(response.status_code, 409, response.content)
                    self.assertIn(b"lost runner preflight approval", response.content)
                self.assertEqual(self.grant(run, "issue").status_code, 200)
                run.refresh_from_db()
                self.assertEqual(run.state, Run.State.ACTIVE)
                RunnerPreflightGrant.objects.create(
                    runner=self.runner, credential=account
                )

    def test_tightening_project_preference_fences_existing_ordinary_fix(self):
        self.configure_mixed()
        run = self.claim_fix(enqueue_item(project=self.project, title="Ordinary fix"))
        self.assertEqual(self.grant(run, "implementation").status_code, 200)
        self.assertEqual(
            self.role_grant(run, "review", role="decision").status_code, 400
        )
        self.project.require_independent_review = True
        self.project.save(update_fields=["require_independent_review"])
        response = self.grant(run, "implementation")
        self.assertEqual(response.status_code, 409, response.content)

    def test_rotating_review_connection_fences_builder_despite_unchanged_own_grant(
        self,
    ):
        _, item = self.required_fix()
        run = self.claim_fix(item)
        self.login.set_secret("managed-subscription-login")
        self.login.save(update_fields=["encrypted_payload"])
        build = self.role_grant(run, "implementation", role="build")
        self.assertEqual(build.status_code, 409, build.content)
        self.assertIn(b"selected credential changed", build.content)
        review = self.role_grant(run, "review", role="decision")
        self.assertEqual(review.status_code, 400, review.content)
        self.assertIn(b"run credential changed", review.content)

    def test_review_route_change_fences_factory_publication_grants(self):
        _, item = self.required_fix()
        approve_test_project(
            self.project,
            self.settings,
            publish_prs=True,
            require_independent_review=True,
        )
        run = self.claim_fix(item)
        self.assertEqual(self.grant(run, "repository").status_code, 200)
        self.settings.review_model = "gpt-6.3-astra-next"
        self.settings.save(update_fields=["review_model"])
        response = self.grant(run, "repository")
        self.assertEqual(response.status_code, 409, response.content)
        self.settings.review_model = "gpt-6.3-astra"
        self.settings.save(update_fields=["review_model"])
        self.login.set_secret("managed-subscription-login")
        self.login.save(update_fields=["encrypted_payload"])
        response = self.grant(run, "repository")
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn(b"selected credential changed", response.content)

    def test_incompatible_explicit_reviewer_model_holds_only_the_fix(self):
        _, item = self.required_fix(
            roles={"reviewer-code": {"model": "claude-sonnet-4-6"}}
        )
        [project] = shared_configuration(self.runner)["profiles"][0]["projects"]
        self.assertEqual(project["errors"][0]["code"], "invalid_factory")
        self.assertTrue(project["analysis_dispatch_available"])
        page = self.candidates()["items"]
        self.assertNotIn(item.pk, {row["item_id"] for row in page})
        self.assertEqual({row["workflow"] for row in page}, {"analysis"})

    def test_controller_skips_reserved_review_and_claims_with_ollama_only(self):
        ollama = self.configure_mixed()
        self.login.token_budget = TokenBudget.objects.create(
            name="Review fixture reserve"
        )
        self.login.save(update_fields=["token_budget"])
        review = QueueItem.objects.get(
            project=self.project, source=QueueItem.Source.PULL
        )
        QueueItem.objects.filter(pk=review.pk).update(priority=QueueItem.Priority.HIGH)
        fix = enqueue_item(project=self.project, title="Can run on Ollama")

        class MachineClient:
            def request(inner, method, path, payload=None, query=None):
                response = (
                    self.client.get(path, query or {})
                    if method == "GET"
                    else self.client.post(
                        path, payload, content_type="application/json"
                    )
                )
                self.assertEqual(response.status_code, 200, response.content)
                return response.json()

            def configuration(inner):
                return inner.request("GET", reverse("runner_configuration"))

            def gate_report(inner, report):
                return inner.request(
                    "POST", "/api/v1/runner/gates/report/", {"report": report}
                )

        adapter = Mock()
        adapter.bind.return_value = SubscriptionBinding(
            "fixture-subscription", (self.login.pk,)
        )
        adapter.read_usage.side_effect = lambda account, now, **_: UsageReading(
            True,
            (
                UsageWindow("weekly", 10, now, now + timedelta(hours=30)),
                UsageWindow("five_hour", 80, now, now + timedelta(hours=3)),
            ),
        )
        backends = Mock()
        backends.usage_adapters.side_effect = lambda accounts: {
            (account["backend"], account["credential_id"]): adapter
            for account in accounts
            if account["credential_id"] == self.login.pk
        }
        client = MachineClient()
        lifecycle = Mock()
        lifecycle.candidate_mode.return_value = False
        lifecycle.claim_ready.return_value = True

        def check_selected_route(profile, state, *, dispatch_checkpoint, selection):
            self.assertEqual(selection.account["credential_id"], ollama.pk)
            self.assertEqual(selection.account["model"], "bonsai:2.5")
            grant = client.request(
                "POST",
                reverse("runner_selected_secret"),
                {
                    "scope": "preflight",
                    "backend": "opencode",
                    "credential_id": ollama.pk,
                    **selection.grant_data(),
                },
            )
            self.assertEqual(grant["credential"]["id"], ollama.pk)
            return dispatch_checkpoint(selected_accounts=[selection.account])

        lifecycle.ready.side_effect = check_selected_route
        with TemporaryDirectory() as directory, Journal(Path(directory)) as journal:
            controller = Controller(client, journal, backends=backends)
            recovery = RecoveryCoordinator(client, journal, controller.gates)
            self.assertEqual(
                controller.select_shared_task(
                    journal.load(), client.configuration(), lifecycle, recovery
                ),
                "claimed",
            )
        run = Run.objects.get(state=Run.State.ACTIVE)
        self.assertEqual(run.item_id, fix.pk)
        self.assertEqual(
            {row["id"] for row in run.configuration_snapshot["credential_references"]},
            {ollama.pk, self.issue.pk},
        )
        review.refresh_from_db()
        self.assertEqual(review.status, QueueItem.Status.QUEUED)
