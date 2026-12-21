from django.test import TestCase

from vibearr_runner.factory_routing import AGENT_ROLES, REVIEWERS
from work_queue.services import enqueue_item
from work_queue.test_review_queue import pull, reconcile

from .configuration import configuration_document, effective_project_configuration
from .models import Run
from .native_services import authorize, selected_account
from .services import RunConflict
from .settings_models import ProjectRunnerSettings
from .test_analysis_control import AnalysisFixture
from .test_support import approve_test_project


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
        enqueue_item(project=self.project, title="Implementation task")
        response = self.configured_review_claim(
            project_ids=[self.project.pk], review_project_ids=[]
        )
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

    def test_disabled_factory_ignores_model_edits_for_legacy_claim(self):
        run = self.claim_coding()
        frozen = run.configuration_snapshot["effective"]
        self.assertFalse(frozen["factory"]["enabled"])
        frozen.pop("review_model")
        frozen.pop("analysis_model")
        run.save(update_fields=["configuration_snapshot"])
        self.set_models(review_model="review-model", analysis_model="analysis-model")
        authorize(run)
        self.assert_model_grant(run, "test-model")

    def test_private_review_uses_its_frozen_model_and_existing_credential_scope(self):
        self.project.review_prs = True
        self.project.save(update_fields=["review_prs"])
        reconcile(self.project.pk, pull())
        self.set_models(review_model="review-model", analysis_model="analysis-model")
        revision = configuration_document(self.runner)["revision"]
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
