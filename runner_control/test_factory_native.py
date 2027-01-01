"""Owned API checks for pre-plan factory sessions and immutable specifications."""

import copy
import json
from datetime import timedelta
from unittest.mock import ANY, patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from viberr_runner.test_factory_spec_sessions import (
    BASE_ROLES,
    ProjectSetupExecutor,
    RoleExecutor,
)
from credentials.models import APISettings, Credential
from credentials.test_models import TEST_KEY
from viberr_executor.artifacts import digest, pack
from viberr_executor.validation_profile import AUTOMATIC_PROFILE_ID, ValidationProfile
from viberr_runner import native_contract as contract
from viberr_runner.factory_roles import freeze_context, validate_issue_intake
from viberr_runner.factory_routing import route
from viberr_runner.native_codex import CODEX_VERSION
from viberr_runner.native_sessions import NativeSession
from viberr_runner.reference_docs import withheld_catalog_snapshot
from work_queue.github import issue_revision
from work_queue.models import QueueItem
from work_queue.services import enqueue_item, import_issue, refresh_issue_for_launch
from work_queue.tasks import import_auto_issues
from work_queue.test_fixtures import assess_issue
from work_queue.test_selection import source_issue
from work_queue.trial_scope import TRIAL_SCOPE_CONFLICT

from . import test_native_protocol as native_fixture
from . import test_factory_artifacts as artifact_fixture
from .auth import token_digest
from .factory_native import candidate_binding, require_artifact_binding
from .factory_services import save_artifact
from .configuration import effective_project_configuration
from .native_services import selected_account, update_status
from .plan_presentation import WorkspaceRedaction
from .models import Run, RunnerIdentity
from .plan_services import save_context, save_plan
from .retention import acknowledge, purge_run
from .services import RunConflict, claim_run, finish_run
from .shared_selection import candidates
from .run_diagnostics import execution_diagnostics
from .test_support import CONTROLLER_SECRET, claim_hints
from .settings_models import ProjectRunnerSettings


class FactoryNativeFixture(native_fixture.NativeProtocolMixin):
    project_setup = False
    factory_for_test = True

    def setUp(self):
        super().setUp()
        self.executor = (ProjectSetupExecutor if self.project_setup else RoleExecutor)(
            self.parent_profile
        )
        self.worker_identity = self.executor.identity()
        factory = {
            "schema_version": 1,
            "enabled": True,
            "roles": {
                role: {"model": "role-model", "instructions": ""} for role in BASE_ROLES
            },
        }
        if self.factory_for_test:
            ProjectRunnerSettings.objects.get_or_create(
                project=self.project,
                defaults={
                    "overrides": {"factory": {"mode": "replace", "value": factory}}
                },
            )
            self.run.configuration_snapshot["effective"]["factory"] = (
                effective_project_configuration(self.project)["effective"]["factory"]
            )
            self.run.save(update_fields=["configuration_snapshot"])
        self.configuration = self.run.configuration_snapshot["effective"]["factory"]
        self.criterion = "Pass the independent required validation checks."
        self.intake = {
            "verdict": "accept",
            "scope": "Implement the requested behavior",
            "criteria": [{"id": "requested", "description": self.criterion}],
            "rationale": "The request is clear",
            "risk": "low",
            "surfaces": [],
            "questions": [],
        }
        self.specification = {
            "scope": self.intake["scope"],
            "criteria": copy.deepcopy(self.intake["criteria"]),
            "exclusions": [],
            "verification": ["Run the independent checks"],
        }
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with patch("work_queue.github.repository_metadata", return_value=observation):
            refresh_issue_for_launch(
                item_id=self.item.pk,
                claim_token=self.claim,
                token="selected",
                runner=self.runner,
                run_id=self.run.pk,
                mode="initial",
            )
        self.run.refresh_from_db()
        self.item.refresh_from_db()

    def context_document(self, *, intake_only=False):
        return contract.context_document(
            run_id=str(self.run.pk),
            source=self.run.source_snapshot,
            repository={
                "repository_id": 123,
                "repository": "example/configured",
                "repository_url": self.project.repository_url,
                "base_branch": "main",
                "base_revision": "c" * 40,
                "base_tree_sha": "d" * 40,
                "branch": self.item.branch_name,
            },
            source_digest=digest(self.original),
            policy_digest=self.run.configuration_snapshot["policy_digest"],
            account=selected_account(self.run),
            validation_profile=self.profile,
            runtime_binding_digest="e" * 64,
            acceptance_criteria=[self.criterion],
            factory=freeze_context(
                self.configuration,
                self.executor.capabilities(),
                intake_only=intake_only,
                project_setup=self.project_setup,
            ),
        )

    def save_context(self, document=None):
        document = document or self.context_document()
        self.context = save_context(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            operation_id=uuid4(),
            document=document,
            base_commit=document["repository"]["base_revision"],
            resolved_base_branch=document["repository"]["base_branch"],
            reason="Refresh the remote base" if self.run.contexts.exists() else "",
        )
        return self.context

    def common(self):
        return {
            "context_id": str(self.context.pk),
            "context_digest": self.context.digest,
            "policy_digest": self.run.configuration_snapshot["policy_digest"],
            "attempt": self.context.document.get("factory_generation", {}).get(
                "attempt", 0
            ),
        }

    def complete_agent(self):
        if not hasattr(self, "workspace_entry"):
            super().complete_agent()

    def role_intent(
        self, role="intake", *, specification=None, workspace=None, visual_digest=None
    ):
        profiles = (
            self.executor.project_role_profiles
            if self.project_setup
            else self.executor.role_profiles
        )
        profile = profiles[role]
        manifest = {
            "schema_version": 1,
            "run_id": str(self.run.pk),
            "operation_id": str(uuid4()),
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "source_digest": (
                workspace.payload["source_digest"]
                if workspace
                else self.context.document["source_digest"]
            ),
            "context_digest": "1" * 64,
            "phase": "agent",
            "limits": profile.limits.__dict__,
            "deadline": self.deadline,
            "network_hosts": list(profile.network_hosts),
        }
        if visual_digest is not None:
            manifest["visual_inputs_digest"] = visual_digest
        account = {
            **selected_account(self.run),
            "model": self.configuration["roles"][role]["model"],
        }
        session = NativeSession(
            "codex",
            CODEX_VERSION,
            account,
            "login",
            profile.image,
            "e" * 64,
            manifest,
            self.worker_identity,
        )
        descriptor = {
            "role": role,
            "round": self.common()["attempt"] + 1,
            "prompt_digest": "f" * 64,
            "input_digest": manifest["context_digest"],
            "specification_id": str(specification.pk) if specification else None,
            "specification_digest": specification.digest if specification else "",
        }
        return contract.agent_intent(
            **self.common(),
            session=session,
            factory=descriptor,
            workspace_id=str(workspace.operation_id) if workspace else None,
        )

    def complete_candidate(
        self, plan, *, review_plan=None, tree_sha=None, commit_sha=None, paths=None
    ):
        proposal = self.role_intent("build", specification=plan)
        if self.project_setup and not self.factory_for_test:
            proposal["data"].pop("factory")
        intent = self.write("native_intent", proposal)
        self.intent_ids.append(str(intent.operation_id))
        session = NativeSession.from_data(intent.payload["data"]["session"])
        self.agent_intent = intent
        self.session = session
        observed = self.observed(
            session.manifest["operation_id"], self.original, self.changed
        )
        self.operations.append(observed)
        self.write(
            "native_agent",
            contract.agent_result(
                intent_id=str(intent.operation_id),
                session=session,
                observed=observed,
                outcome={
                    "result": observed["result"],
                    "artifact": observed["result"]["artifact"],
                    "source": self.changed,
                    "successful": True,
                    "session_id": "ses_builder",
                    "agent_version": CODEX_VERSION,
                },
            ),
        )
        self.workspace = {
            "repository_id": 123,
            "repository": "example/configured",
            "branch": self.item.branch_name,
            "base_branch": "main",
            "base_revision": self.context.document["repository"]["base_revision"],
            "tree_sha": tree_sha or ("8" if self.common()["attempt"] else "4") * 40,
            "commit_sha": commit_sha or ("9" if self.common()["attempt"] else "5") * 40,
        }
        self.workspace_entry = self.write(
            "native_workspace",
            contract.workspace_record(
                context_id=str(self.context.pk),
                context_digest=self.context.digest,
                attempt=self.common()["attempt"],
                agent_intent_id=str(intent.operation_id),
                workspace=self.workspace,
                source_digest=digest(self.changed),
                export_digest=digest(self.changed),
                requirements_digest=self.profile.dependency_digest,
                factory_paths=paths or ["file.py"],
                factory_visual_paths={},
                factory_platforms={} if self.project_setup else None,
                **({"review_plan": review_plan} if review_plan is not None else {}),
            ),
        )
        return self.workspace_entry

    def record_role(
        self,
        role,
        *,
        specification=None,
        workspace=None,
        visual_digest=None,
        project_setup_digest=None,
    ):
        intent = self.write(
            "native_intent",
            self.role_intent(
                role,
                specification=specification,
                workspace=workspace,
                visual_digest=visual_digest,
            ),
        )
        self.intent_ids.append(str(intent.operation_id))
        session = NativeSession.from_data(intent.payload["data"]["session"])
        source = self.changed if workspace else self.original
        observed = self.observed(session.manifest["operation_id"], source, source)
        self.operations.append(observed)
        result = self.write(
            "native_agent",
            contract.agent_result(
                intent_id=str(intent.operation_id),
                session=session,
                observed=observed,
                project_setup_digest=project_setup_digest,
                outcome={
                    "result": observed["result"],
                    "artifact": observed["result"]["artifact"],
                    "source": source,
                    "successful": True,
                    "session_id": "ses_" + role,
                    "agent_version": CODEX_VERSION,
                },
            ),
        )
        return intent, result

    def complete_role(
        self, role, payload, *, specification=None, workspace=None, visual_digest=None
    ):
        intent, result = self.record_role(
            role,
            specification=specification,
            workspace=workspace,
            visual_digest=visual_digest,
        )
        if workspace:
            return self.save_candidate_artifact(
                role, payload, intent=intent, result=result
            )
        return self.save_role_document(
            self.bootstrap_artifact(role, payload, intent, result)
        )

    def bootstrap_artifact(self, role, payload, intent, result):
        session = NativeSession.from_data(intent.payload["data"]["session"])
        receipt = result.payload["receipt"]
        return {
            "schema_version": 1,
            "run_id": str(self.run.pk),
            "operation_id": str(uuid4()),
            "role": role,
            "round": self.common()["attempt"] + 1,
            "context_id": str(self.context.pk),
            "context_digest": self.context.digest,
            "specification_id": None,
            "specification_digest": "",
            "source_digest": self.context.document["source_digest"],
            "tree_sha": self.context.document["repository"]["base_tree_sha"],
            "base_sha": self.context.document["repository"]["base_revision"],
            "head_sha": "",
            "configuration_digest": contract.digest(self.run.configuration_snapshot),
            "payload": payload,
            "execution": {
                "intent_id": str(intent.operation_id),
                "result_id": str(result.operation_id),
                "adapter": session.adapter,
                "model": session.account["model"],
                "agent_version": CODEX_VERSION,
                "session_id": result.payload["session_id"],
                "operation_id": session.manifest["operation_id"],
                "execution_identity": receipt["execution_identity"],
                "input_source_digest": digest(self.original),
                "input_digest": session.manifest["context_digest"],
                "prompt_digest": "f" * 64,
                "started_at": receipt["started_at"],
                "ended_at": receipt["ended_at"],
            },
        }

    def save_role_document(self, document):
        return save_artifact(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            operation_id=document["operation_id"],
            document=document,
        )

    def save_candidate_artifact(self, role, payload, *, intent=None, result=None):
        plan = self.run.plans.filter(context=self.context).last()
        document = {
            "schema_version": 1,
            "run_id": str(self.run.pk),
            "operation_id": str(uuid4()),
            "role": role,
            "round": self.common()["attempt"] + 1,
            "context_id": str(self.context.pk),
            "context_digest": self.context.digest,
            "specification_id": str(plan.pk),
            "specification_digest": plan.digest,
            "source_digest": self.workspace_entry.payload["source_digest"],
            "tree_sha": self.workspace["tree_sha"],
            "base_sha": self.workspace["base_revision"],
            "head_sha": self.workspace["commit_sha"],
            "configuration_digest": contract.digest(self.run.configuration_snapshot),
            "payload": payload,
        }
        if intent:
            session = NativeSession.from_data(intent.payload["data"]["session"])
            receipt = result.payload["receipt"]
            document["execution"] = {
                "intent_id": str(intent.operation_id),
                "result_id": str(result.operation_id),
                "adapter": session.adapter,
                "model": session.account["model"],
                "agent_version": result.payload["agent_version"],
                "session_id": result.payload["session_id"],
                "operation_id": session.manifest["operation_id"],
                "execution_identity": receipt["execution_identity"],
                "input_source_digest": session.manifest["source_digest"],
                "input_digest": session.manifest["context_digest"],
                "prompt_digest": intent.payload["data"]["factory"]["prompt_digest"],
                "started_at": receipt["started_at"],
                "ended_at": receipt["ended_at"],
            }
        return save_artifact(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            operation_id=document["operation_id"],
            document=document,
        )

    def complete_specification(self):
        self.save_context()
        self.complete_role("intake", self.intake)
        return self.complete_role("specification", self.specification)

    def plan_document(self, specification):
        payload = specification.document["payload"]
        return contract.plan_document(
            context_id=str(self.context.pk),
            context_digest=self.context.digest,
            problem=self.context.document["source"]["title"],
            approach=payload["scope"] + "\n\n" + "\n".join(payload["verification"]),
            acceptance_criteria=[
                value if isinstance(value, str) else value["description"]
                for value in payload["criteria"]
            ],
            factory_specification={
                "id": str(specification.pk),
                "digest": specification.digest,
            },
        )

    def save_plan(self, document):
        return save_plan(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            operation_id=uuid4(),
            document=document,
            reason="Actual specification",
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FactoryNativeTests(FactoryNativeFixture, TestCase):
    def test_reporting_followup_role_uses_its_frozen_review_connection(self):
        credential = Credential(
            name="Pinned review connection", provider="codex", kind="login"
        )
        credential.set_secret("managed-subscription-login")
        credential.save()
        snapshot = copy.deepcopy(self.run.configuration_snapshot)
        snapshot["followup"] = {"run_id": str(uuid4())}
        snapshot["fix_review_routing"] = True
        snapshot["effective"].update(
            review_backend="codex", review_credential_id=credential.pk
        )
        snapshot["credential_references"].append(
            {
                "id": credential.pk,
                "provider": credential.provider,
                "name": credential.name,
            }
        )
        self.run.configuration_snapshot = snapshot
        self.run.save(update_fields=["configuration_snapshot"])
        fields = dict(runner=self.runner, run_id=self.run.pk, claim_token=self.claim)
        role = {"sequence": 1, "stage": "review", "factory_role": "reviewer-code"}
        saved = update_status(**fields, data=role)
        self.assertEqual(
            update_status(**fields, data=role).native_status, saved.native_status
        )
        self.assertEqual(
            execution_diagnostics(saved)["current_models"],
            [
                {
                    "account": credential.name,
                    "provider": "Codex",
                    "models": ["role-model"],
                }
            ],
        )
        with self.assertRaises(ValidationError):
            update_status(**fields, data={**role, "sequence": 2, "stage": "build"})

        snapshot["effective"]["factory"]["enabled"] = False
        saved.configuration_snapshot = snapshot
        saved.save(update_fields=["configuration_snapshot"])
        with self.assertRaisesMessage(RunConflict, "role is unavailable"):
            update_status(**fields, data={**role, "sequence": 2})
        saved.stage = "implementation"
        saved.native_status = {}
        self.assertEqual(
            execution_diagnostics(saved)["current_models"][0]["models"],
            [snapshot["effective"]["implementation_model"]],
        )

    def test_intake_can_be_saved_before_any_plan(self):
        self.save_context()
        intent = self.write("native_intent", self.role_intent())
        self.assertEqual(intent.payload["data"]["factory"]["role"], "intake")
        self.assertFalse(self.run.plans.exists())

    def test_http_intake_dispatch_is_idempotent_before_any_plan(self):
        self.save_context()
        operation = str(uuid4())
        request = {
            "claim_token": str(self.claim),
            "operation_id": operation,
            "kind": "native_intent",
            "data": self.role_intent(),
        }
        first = self.post("runner_artifact", request)
        second = self.post("runner_artifact", request)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(
            first.json()["evidence"]["id"], second.json()["evidence"]["id"]
        )
        self.assertFalse(self.run.plans.exists())

    def test_enabled_factory_requires_frozen_qualified_context(self):
        document = self.context_document()
        document.pop("factory")
        with self.assertRaises(RunConflict):
            self.save_context(document)

    def test_factory_context_cannot_be_saved_when_disabled(self):
        document = self.context_document()
        self.run.configuration_snapshot["effective"]["factory"]["enabled"] = False
        self.run.save(update_fields=["configuration_snapshot"])
        with self.assertRaises(RunConflict):
            self.save_context(document)

    def test_preplan_builder_cannot_dispatch(self):
        self.save_context()
        with self.assertRaisesMessage(RunConflict, "before dispatch"):
            self.write("native_intent", self.role_intent("build"))

    def test_specification_requires_actual_accepted_intake(self):
        self.save_context()
        with self.assertRaisesMessage(RunConflict, "intake artifact"):
            self.write("native_intent", self.role_intent("specification"))

    def test_new_dispatch_rejects_historical_four_field_descriptor(self):
        self.save_context()
        document = self.role_intent()
        document["data"]["factory"].pop("specification_id")
        document["data"]["factory"].pop("specification_digest")
        with self.assertRaisesMessage(RunConflict, "frozen specification"):
            self.write("native_intent", document)

    def test_factory_role_model_must_match_frozen_selection(self):
        self.save_context()
        document = self.role_intent()
        document["data"]["session"]["account"]["model"] = "another-model"
        with self.assertRaisesMessage(RunConflict, "role/account/worker"):
            self.write("native_intent", document)

    def test_factory_role_input_digest_must_match_prepared_session(self):
        self.save_context()
        document = self.role_intent()
        document["data"]["factory"]["input_digest"] = "2" * 64
        with self.assertRaisesMessage(RunConflict, "role/account/worker"):
            self.write("native_intent", document)

    def test_factory_role_worker_boot_must_match_qualification(self):
        self.save_context()
        document = self.role_intent()
        document["data"]["session"]["execution_identity"]["worker_boot"] = str(uuid4())
        with self.assertRaises((ValidationError, RunConflict)):
            self.write("native_intent", document)

    def test_replaced_intake_operation_is_rejected_even_after_success(self):
        self.save_context()
        self.complete_role("intake", self.intake)
        with self.assertRaisesMessage(RunConflict, "original factory role"):
            self.write("native_intent", self.role_intent())

    def test_unconfirmed_result_cannot_clear_pending_intake(self):
        self.save_context()
        intent = self.write("native_intent", self.role_intent())
        session = NativeSession.from_data(intent.payload["data"]["session"])
        observed = self.observed(
            session.manifest["operation_id"], self.original, self.original
        )
        document = contract.agent_result(
            intent_id=str(intent.operation_id),
            session=session,
            observed=observed,
            outcome={
                "result": observed["result"],
                "artifact": observed["result"]["artifact"],
                "source": self.original,
                "successful": True,
                "session_id": "ses_role",
                "agent_version": CODEX_VERSION,
            },
        )
        document["receipt"]["descendants_terminated"] = False
        with self.assertRaises(ValidationError):
            self.write("native_agent", document)
        self.assertFalse(self.run.evidence.filter(kind="native_agent").exists())
        with self.assertRaisesMessage(RunConflict, "original factory role"):
            self.write("native_intent", self.role_intent())

    def test_plan_is_bound_to_actual_saved_specification(self):
        specification = self.complete_specification()
        plan = self.save_plan(self.plan_document(specification))
        self.assertEqual(
            plan.document["factory_specification_id"], str(specification.pk)
        )
        self.assertEqual(plan.document["acceptance_criteria"], [self.criterion])
        intent = self.write(
            "native_intent", self.role_intent("build", specification=plan)
        )
        self.assertEqual(
            intent.payload["data"]["factory"]["specification_id"], str(plan.pk)
        )

    def test_http_plan_binds_actual_saved_specification(self):
        specification = self.complete_specification()
        response = self.post(
            "runner_plans",
            {
                "claim_token": str(self.claim),
                "operation_id": str(uuid4()),
                "document": self.plan_document(specification),
                "reason": "Actual role output",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        document = response.json()["plan"]["document"]
        self.assertEqual(document["factory_specification_id"], str(specification.pk))
        self.assertEqual(document["factory_specification_digest"], specification.digest)

    def test_plan_cannot_replace_actual_specification_criteria(self):
        specification = self.complete_specification()
        document = self.plan_document(specification)
        document["acceptance_criteria"] = ["A narrower unrelated task"]
        with self.assertRaisesMessage(RunConflict, "actual saved specification"):
            self.save_plan(document)

    def test_plan_cannot_claim_an_unsaved_specification(self):
        specification = self.complete_specification()
        document = self.plan_document(specification)
        document["factory_specification_id"] = str(uuid4())
        with self.assertRaisesMessage(RunConflict, "actual saved specification"):
            self.save_plan(document)

    def test_builder_cannot_dispatch_with_unbound_specification_pair(self):
        specification = self.complete_specification()
        self.save_plan(self.plan_document(specification))
        with self.assertRaisesMessage(RunConflict, "current specification"):
            self.write("native_intent", self.role_intent("build"))

    def test_builder_cannot_reuse_identical_superseded_plan_identity(self):
        specification = self.complete_specification()
        document = self.plan_document(specification)
        old = self.save_plan(document)
        current = self.save_plan(document)
        self.assertNotEqual(old.pk, current.pk)
        with self.assertRaisesMessage(RunConflict, "current specification"):
            self.write("native_intent", self.role_intent("build", specification=old))

    def test_reviewer_cannot_reuse_old_builder_after_equivalent_plan_revision(self):
        specification = self.complete_specification()
        document = self.plan_document(specification)
        original = self.save_plan(document)
        workspace = self.complete_candidate(original)
        current = self.save_plan(document)
        reviewer = self.role_intent(
            "reviewer-code", specification=current, workspace=workspace
        )
        with self.assertRaisesMessage(RunConflict, "original builder specification"):
            self.write("native_intent", reviewer)
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 3)

    def test_needs_info_finish_retry_survives_artifact_retention(self):
        self.save_context()
        self.intake.update(
            verdict="needs_info", questions=["What result should be returned?"]
        )
        self.complete_role("intake", self.intake)
        self.terminate()
        result = {
            "runner": self.runner,
            "run_id": self.run.pk,
            "claim_token": self.claim,
            "status": QueueItem.Status.FAILED,
            "outcome": "needs_info",
            "error_summary": "What result should be returned?",
        }
        completed = finish_run(**result)
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(
            history,
            '<span class="status-pill status-failed">Needs information</span>',
            html=True,
        )
        self.assertNotContains(history, "needs_info")
        detail = self.client.get(reverse("runner_plan_detail", args=[completed.pk]))
        self.assertContains(detail, "Intake decision")
        self.assertContains(detail, self.intake["rationale"])
        self.assertContains(
            detail, "<li>What result should be returned?</li>", html=True
        )
        self.run.factory_artifacts.all()._raw_delete("default")
        retried = finish_run(**result)
        self.assertEqual(retried.pk, completed.pk)
        self.assertEqual(retried.native_outcome, "needs_info")

    def test_read_only_intake_cannot_import_a_candidate_workspace(self):
        self.save_context()
        self.complete_role("intake", self.intake)
        intent = self.run.evidence.get(kind="native_intent")
        document = contract.workspace_record(
            context_id=str(self.context.pk),
            context_digest=self.context.digest,
            attempt=0,
            agent_intent_id=str(intent.operation_id),
            workspace={
                "repository_id": 123,
                "repository": "example/configured",
                "branch": self.item.branch_name,
                "base_branch": "main",
                "base_revision": "c" * 40,
                "tree_sha": "4" * 40,
                "commit_sha": "5" * 40,
            },
            source_digest=digest(self.original),
            export_digest=digest(self.original),
            requirements_digest=self.profile.dependency_digest,
            factory_paths=["file.py"],
            factory_visual_paths={},
        )
        with self.assertRaisesMessage(RunConflict, "Only a factory builder"):
            self.write("native_workspace", document)


def project_health(test, *, checked_at=None, **changes):
    profile = ValidationProfile(
        "sha256:" + "a" * 64, "sha256:" + "b" * 64, digest(b"example==1.0\n")
    ).for_recipe(AUTOMATIC_PROFILE_ID)
    return test.client.post(
        reverse("runner_health"),
        {
            "free_bytes": 1000,
            "minimum_free_bytes": 1,
            "removed": 0,
            "missing": 0,
            "busy": 0,
            "blocking_reason": "",
            "worker_qualification": "qualified",
            "worker_qualification_checked_at": checked_at
            or int(timezone.now().timestamp()),
            "project_setup_recipe_digest": profile.digest,
            **changes,
        },
        content_type="application/json",
    )


class AutomaticFactoryFixture(FactoryNativeFixture):
    project_checks = AUTOMATIC_PROFILE_ID
    project_setup = True

    def configure_before_claim(self, profile):
        profile.review_model = "role-model"
        profile.review_credential = self.backend
        profile.save(update_fields=["review_model", "review_credential"])
        ProjectRunnerSettings.objects.create(
            project=self.project,
            overrides={
                "factory": {
                    "mode": "replace",
                    "value": {
                        "schema_version": 1,
                        "enabled": True,
                        "roles": {
                            role: {"model": "role-model", "instructions": ""}
                            for role in BASE_ROLES
                        },
                    },
                },
            },
        )
        report = project_health(self)
        self.assertEqual(report.status_code, 200, report.content)

    def setup_certificate(self, request_digest, source_digest, started_at):
        manifest = {
            "schema_version": 1,
            "run_id": str(self.run.pk),
            "operation_id": str(uuid4()),
            "profile_id": "project-setup",
            "profile_digest": self.executor.project_profiles["setup"].digest,
            "source_digest": source_digest,
            "context_digest": contract.digest([request_digest, source_digest]),
            "phase": "setup",
            "network_hosts": [],
            "limits": self.executor.project_profiles["setup"].limits.__dict__,
            "deadline": self.deadline,
        }
        certificate = {
            "manifest": manifest,
            "execution_identity": self.worker_identity,
            "receipt_digest": contract.digest({"observation": manifest}),
            "result_digest": contract.digest(manifest["operation_id"]),
            "started_at": started_at,
            "ended_at": started_at,
            "binding": {
                "request_digest": request_digest,
                "policy_digest": self.run.configuration_snapshot["policy_digest"],
                "context_digest": manifest["context_digest"],
            },
            "handoff_digest": contract.digest([]),
        }
        return {**certificate, "certificate_digest": contract.digest(certificate)}

    def project_intake(self, *, include_junit=False, observe_download=False):
        from viberr_executor.project_setup import parse_request
        from viberr_runner.test_factory_spec_sessions import PROJECT_PROPOSAL

        checks = copy.deepcopy(PROJECT_PROPOSAL["checks"])
        inputs = copy.deepcopy(PROJECT_PROPOSAL["inputs"])
        if include_junit:
            inputs.append({"path": "required suite", "sha256": ""})
            checks.append(
                {
                    "cwd": ".",
                    "argv": ["${VERIFIERS}/verify-suite", "${SOURCE}/required suite"],
                    "evidence": [{"kind": "junit", "path": "scratch/suite"}],
                    "subject": "source/required suite",
                    "helper": {"path": "verify-suite", "text": "fixture verifier"},
                }
            )
        request = parse_request(
            {
                **PROJECT_PROPOSAL,
                "downloads": PROJECT_PROPOSAL["downloads"] if observe_download else [],
                "setup": PROJECT_PROPOSAL["setup"] if observe_download else [],
                "inputs": inputs,
                "checks": checks,
            }
        )
        request_digest = contract.digest(request)
        intent, result = self.record_role("intake", project_setup_digest=request_digest)
        setup = self.setup_certificate(
            request_digest, digest(self.original), result.payload["receipt"]["ended_at"]
        )
        if observe_download:
            setup.pop("certificate_digest")
            setup["project_setup_observation"] = {
                "acquisition_operations": 1,
                "setup_operations": 1,
                "setup_commands": 1,
                "verified_inputs": 1,
                "downloaded_inputs": 1,
                "reused_inputs": 0,
            }
            setup["certificate_digest"] = contract.digest(setup)
        baseline = {
            "schema_version": 1,
            "source_digest": digest(self.original),
            "tree_sha": self.context.document["repository"]["base_tree_sha"],
            "request_digest": request_digest,
            "checks_digest": contract.digest(request["checks"]),
            "check_count": len(request["checks"]),
            "check_digests": [contract.digest(check) for check in request["checks"]],
            "junit_checks": [1] if include_junit else [],
            "verifier_digest": contract.digest([]),
            "verifier_count": 0,
            "required_paths_digest": contract.digest(
                [entry["path"] for entry in request["inputs"]]
            ),
            "required_path_count": len(request["inputs"]),
            "setup": setup,
            "handoff": {
                "operation_id": setup["manifest"]["operation_id"],
                "receipt_digest": setup["receipt_digest"],
                "files": [],
            },
        }
        baseline["baseline_digest"] = contract.digest(baseline)
        self.baseline = baseline
        return self.bootstrap_artifact(
            "intake", {**self.intake, "project_setup": baseline}, intent, result
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class AutomaticManualClaimTests(native_fixture.NativeProtocolMixin, TestCase):
    project_checks = AUTOMATIC_PROFILE_ID
    publish_prs = False

    def configure_before_claim(self, profile):
        report = project_health(self)
        self.assertEqual(report.status_code, 200, report.content)

    def enqueue_native_task(self):
        self.project.documentation_urls = [
            "https://docs.python.org/3/library/pathlib.html"
        ]
        self.project.save(update_fields=["documentation_urls"])
        return super().enqueue_native_task()

    def test_manual_claim_requires_intake_even_without_the_factory(self):
        self.assertEqual(self.item.source, QueueItem.Source.MANUAL)
        self.assertTrue(self.run.configuration_snapshot["issue_intake_required"])
        self.assertNotIn("documentation_urls", self.run.configuration_snapshot)
        self.assertEqual(self.run.configuration_snapshot["fix_intent"], "private")
        self.assertIs(
            self.run.configuration_snapshot["require_independent_review"], False
        )
        factory = self.run.configuration_snapshot["effective"]["factory"]
        self.assertFalse(factory["enabled"])
        self.assertEqual(
            factory["roles"]["intake"]["model"],
            self.run.configuration_snapshot["effective"]["implementation_model"],
        )
        claimed = self.run
        self.terminate()
        finish_run(
            runner=self.runner,
            run_id=claimed.pk,
            claim_token=self.claim,
            status=QueueItem.Status.FAILED,
            outcome="waiting",
            error_summary="The required project input is unavailable.",
        )
        claimed.refresh_from_db()
        self.assertIsNone(claimed.active_slot)
        self.assertEqual(claimed.native_outcome, "waiting")
        item = self.enqueue_native_task()
        self.assertNotIn(
            item.pk,
            [
                row["item_id"]
                for row in candidates(self.runner, manual_only=True)["items"]
            ],
        )
        self.assertIn(
            item.pk, [row["item_id"] for row in candidates(self.runner)["items"]]
        )

    def test_legacy_or_stale_worker_health_cannot_authorize_a_new_automatic_claim(self):
        self.terminate()
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status=QueueItem.Status.FAILED,
            outcome="waiting",
            error_summary="Waiting for verified inputs.",
        )
        item = self.enqueue_native_task()
        stale = int((timezone.now() - timedelta(minutes=2)).timestamp())
        self.assertEqual(project_health(self, checked_at=stale).status_code, 200)
        payload = {"run_id": str(uuid4()), **claim_hints(self.runner, item_id=item.pk)}
        response = self.client.post(
            reverse("runner_claim"), payload, content_type="application/json"
        )
        self.assertContains(
            response, "qualified Automatic project setup worker", status_code=409
        )
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertEqual(project_health(self).status_code, 200)
        type(self.project).objects.filter(pk=self.project.pk).update(
            require_independent_review=True
        )
        required_review = {
            "run_id": str(uuid4()),
            **claim_hints(self.runner, item_id=item.pk),
        }
        held = self.client.post(
            reverse("runner_claim"), required_review, content_type="application/json"
        )
        self.assertContains(
            held, "requires configured independent project review", status_code=409
        )
        type(self.project).objects.filter(pk=self.project.pk).update(
            require_independent_review=False
        )
        response = self.client.post(
            reverse("runner_claim"), payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        frozen = response.json()["run"]["configuration_snapshot"]
        self.assertEqual(frozen["project_setup_version"], 1)
        from viberr_executor.build_plan import PACKAGE_HOSTS

        configured = native_fixture.RunnerSettings.objects.get(
            pk=self.profile_id
        ).execution_policy
        self.assertEqual(
            set(frozen["execution_policy"]["network_hosts"]),
            set(configured["network_hosts"]) | set(PACKAGE_HOSTS),
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class AutomaticIntakeTests(AutomaticFactoryFixture, TestCase):

    def test_resource_retry_requires_its_own_failed_offline_setup_receipt(self):
        from viberr_executor.project_setup import context_document
        from viberr_runner.test_factory_spec_sessions import PROJECT_PROPOSAL
        from work_queue.services import automatic_environment_candidates

        from .automatic_recovery import PROJECT_SETUP_CAPABILITIES, PROJECT_SETUP_RECIPE

        self.save_context()
        setup_profile = self.executor.project_profiles["setup"]
        capabilities = {
            "limits": setup_profile.data()["limits"],
            "acquisition_hosts": [],
        }
        snapshot = self.run.configuration_snapshot
        snapshot[PROJECT_SETUP_CAPABILITIES] = capabilities
        self.run.save(update_fields=["configuration_snapshot"])
        source = self.executor.upload("source", self.original)["sha256"]
        request = {**PROJECT_PROPOSAL, "downloads": []}
        document = context_document(
            request,
            mode="setup",
            source_digest=source,
            policy_digest=snapshot["policy_digest"],
            worker_binding=self.worker_identity["binding_digest"],
        )
        context_digest = self.executor.upload("context", contract.canonical(document))[
            "sha256"
        ]
        manifest = self.setup_certificate(
            contract.digest(request), source, timezone.now().timestamp()
        )["manifest"]
        manifest["context_digest"] = context_digest
        operation = manifest["operation_id"]
        self.executor.project_wait = (
            "Offline project setup exhausted a worker resource limit."
        )
        self.executor.project_resource_limit = "memory_mb"
        self.executor.prepare(manifest)
        observed = self.executor.start(operation)
        receipt = contract.receipt_summary(observed)
        payload = contract.termination_record(
            intent_ids=[],
            operations=[],
            local_processes=[],
            publications=[],
            project_setup_blocker={
                "resource_limit": "memory_mb",
                "operation_id": operation,
                "receipt_digest": observed["receipt_digest"],
                "result_digest": receipt["receipt_digest"],
                "proof": {
                    "manifest": manifest,
                    "receipt": receipt,
                    "presence": self.executor.termination_receipt(operation),
                    "binding": observed["result"]["project_setup_binding"],
                },
            },
        )

        def post_termination(value):
            return self.post(
                "runner_artifact",
                {
                    "claim_token": str(self.claim),
                    "operation_id": str(uuid4()),
                    "kind": "native_termination",
                    "data": value,
                },
            )

        for key, invalid in (
            ("proof", {}),
            ("operation_id", str(uuid4())),
            ("result_digest", "f" * 64),
            ("receipt_digest", "f" * 64),
            ("resource_limit", "workspace_mb"),
        ):
            with self.subTest(key=key):
                forged = copy.deepcopy(payload)
                forged["project_setup_blocker"][key] = invalid
                self.assertEqual(post_termination(forged).status_code, 400)
        passing = copy.deepcopy(payload)
        passing["project_setup_blocker"]["proof"]["receipt"]["exit_code"] = 0
        self.assertEqual(post_termination(passing).status_code, 400)
        cross_run = copy.deepcopy(payload)
        proof = cross_run["project_setup_blocker"]["proof"]
        other = str(uuid4())
        for part in ("manifest", "receipt", "presence"):
            proof[part]["run_id"] = other
        proof["presence"]["manifest_digest"] = contract.digest(proof["manifest"])
        self.assertEqual(post_termination(cross_run).status_code, 409)

        saved = post_termination(payload)
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json()["evidence"]["data"], payload)
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status=QueueItem.Status.FAILED,
            result_url="",
            error_summary=self.executor.project_wait,
            outcome="environment_blocked",
        )
        details = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        self.assertNotContains(details, "project_setup_blocker")
        policy = snapshot["execution_policy"]
        memory_mb = policy["memory_mb"] * 2
        profile_id = snapshot["runner_configuration_id"]
        configured = {
            self.project.pk: {
                profile_id: (
                    {"execution_policy": {**policy, "memory_mb": memory_mb}},
                    [],
                )
            }
        }
        self.assertEqual(automatic_environment_candidates(self.runner, configured), {})
        with patch.dict("os.environ", {"VIBERR_WORKER_MEMORY_LIMIT": f"{memory_mb}m"}):
            recipe = self.profile.digest
        expanded = {
            **capabilities,
            "limits": {**capabilities["limits"], "memory_mb": memory_mb},
        }
        report = project_health(
            self, **{PROJECT_SETUP_RECIPE: recipe, PROJECT_SETUP_CAPABILITIES: expanded}
        )
        self.assertEqual(report.status_code, 200, report.content)
        self.assertEqual(
            automatic_environment_candidates(self.runner, configured),
            {self.item.pk: profile_id},
        )
        Run.objects.filter(pk=self.run.pk).update(context_reference="")
        self.assertEqual(automatic_environment_candidates(self.runner, configured), {})

    def test_project_setup_failure_admits_only_one_correction_on_its_frozen_claim(self):
        from viberr_executor.compact_profiles import PROJECT_SETUP_ARGV
        from viberr_executor.contracts import Limits, Profile
        from viberr_executor.project_setup import context_document
        from viberr_runner.factory_contract import PROJECT_SETUP_FAILURE
        from viberr_runner.project_setup import (
            _projection_digest,
            project_setup_failure_projection,
        )
        from viberr_runner.test_factory_spec_sessions import PROJECT_PROPOSAL

        step = copy.deepcopy(PROJECT_PROPOSAL["setup"][0])
        step["argv"].extend(["x" * 1800] * 22)
        request = {**PROJECT_PROPOSAL, "downloads": [], "setup": [step]}
        self.run.configuration_snapshot["project_setup_version"] = 1
        self.run.save(update_fields=["configuration_snapshot"])
        self.save_context()
        _, result = self.record_role(
            "intake", project_setup_digest=contract.digest(request)
        )
        correction = self.role_intent()
        session = NativeSession.from_data(correction["data"]["session"])
        profile = Profile(
            "project-setup",
            1,
            session.image_digest,
            "setup",
            PROJECT_SETUP_ARGV,
            Limits.parse(session.manifest["limits"]),
        )
        context = context_document(
            request,
            mode="setup",
            source_digest=self.context.document["source_digest"],
            policy_digest=self.common()["policy_digest"],
            worker_binding=self.worker_identity["binding_digest"],
        )
        manifest = {
            **session.manifest,
            "operation_id": str(uuid4()),
            "profile_id": profile.profile_id,
            "profile_digest": profile.digest,
            "phase": "setup",
            "network_hosts": [],
            "context_digest": contract.digest(context),
        }
        started = result.payload["receipt"]["ended_at"]
        failed = {
            "schema_version": 1,
            "run_id": manifest["run_id"],
            "operation_id": manifest["operation_id"],
            "execution_identity": self.worker_identity,
            "exit_code": 1,
            "terminated": True,
            "timed_out": False,
            "canceled": False,
            "log_truncated": False,
            "started_at": started,
            "ended_at": started,
            "log_digest": digest(b""),
            "log_bytes": 0,
            "project_setup": {
                "inputs": [],
                "launches": [
                    {
                        "cwd": step["cwd"],
                        "argv": step["argv"],
                        "executable_sha256": "a" * 64,
                        "exit_code": 1,
                        "stdout_sha256": digest(b""),
                        "outputs": [],
                    }
                ],
                "next_downloads": None,
                "handoff": [],
            },
            "project_setup_binding": {
                "request_digest": contract.digest(request),
                "policy_digest": self.common()["policy_digest"],
                "context_digest": manifest["context_digest"],
            },
        }
        registration = profile.data()
        registration.pop("backend_secret_env")
        failure = {
            "original_result_id": str(result.operation_id),
            "operation_id": manifest["operation_id"],
            "receipt_digest": contract.digest(
                {
                    "manifest": manifest,
                    "result": failed,
                    "boot": self.worker_identity["worker_boot"],
                }
            ),
            "deadline": manifest["deadline"],
            "reason": PROJECT_SETUP_FAILURE,
            "proof": {
                "manifest": manifest,
                "profile": registration,
                "result": failed,
            },
        }
        failure = project_setup_failure_projection(failure, request=request)
        correction["data"]["factory"]["setup_correction"] = failure
        malformed = copy.deepcopy(correction)
        malformed["data"]["factory"]["setup_correction"]["proof"]["result"][
            "project_setup_binding"
        ] = []
        with self.assertRaisesMessage(
            ValidationError, "Native metadata violates its versioned contract."
        ):
            self.write("native_intent", malformed)

        oversized = copy.deepcopy(correction)
        oversized["data"]["factory"]["setup_correction"]["proof"]["result"][
            "diagnostic_text"
        ] = "x" * (49 * 1024)
        with self.assertRaisesMessage(
            ValidationError, "Native metadata violates its versioned contract."
        ):
            self.write("native_intent", oversized)

        redacted = copy.deepcopy(correction)
        redacted_failure = redacted["data"]["factory"]["setup_correction"]
        redacted_failure["proof"]["result"]["secret"] = "synthetic fixture"
        redacted_failure["proof"]["projection_digest"] = _projection_digest(
            redacted_failure["proof"], redacted_failure["receipt_digest"]
        )
        with self.assertRaisesMessage(
            RunConflict, "contains protected credential material"
        ):
            self.write("native_intent", redacted)

        wrong_request = copy.deepcopy(correction)
        wrong = wrong_request["data"]["factory"]["setup_correction"]
        wrong["proof"]["result"]["project_setup_binding"]["request_digest"] = "f" * 64
        wrong["proof"]["projection_digest"] = _projection_digest(
            wrong["proof"], wrong["receipt_digest"]
        )
        with self.assertRaisesMessage(
            RunConflict, "differs from the original accepted request"
        ):
            self.write("native_intent", wrong_request)

        self.run.configuration_snapshot.pop("project_setup_version")
        self.run.save(update_fields=["configuration_snapshot"])
        with self.assertRaisesMessage(RunConflict, "retired setup recipe"):
            self.write("native_intent", correction)

        self.run.configuration_snapshot["project_setup_version"] = 1
        self.run.save(update_fields=["configuration_snapshot"])
        operation_id = uuid4()
        response = self.post(
            "runner_artifact",
            {
                "operation_id": str(operation_id),
                "claim_token": str(self.claim),
                "kind": "native_intent",
                "data": correction,
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertLess(len(response.content), 8 * 1024)
        corrected = self.run.evidence.get(operation_id=operation_id)
        self.assertEqual(
            corrected.payload["data"]["factory"]["setup_correction"], failure
        )
        repeated = self.role_intent()
        repeated["data"]["factory"]["setup_correction"] = failure
        with self.assertRaisesMessage(RunConflict, "no available setup correction"):
            self.write("native_intent", repeated)

    def test_versioned_intake_cannot_authorize_legacy_automatic_checks(self):
        self.save_context()
        document = self.project_intake()
        proposal = {
            "schema_version": 1,
            "inputs": [],
            "packages": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["./check"],
                    "evidence": [{"kind": "junit", "path": "scratch/report"}],
                }
            ],
        }
        document["payload"]["automatic_checks"] = proposal
        with self.assertRaises((RunConflict, ValidationError)):
            self.save_role_document(document)

    def test_archived_run_replays_its_claim_without_authorizing_dispatch(self):
        self.save_context()
        intent = self.role_intent()
        snapshot = self.run.configuration_snapshot
        snapshot.pop("project_setup_version")
        snapshot.pop("project_setup_recipe_digest")
        self.run.save(update_fields=["configuration_snapshot"])
        replay = self.client.post(
            reverse("runner_claim"),
            {
                "run_id": str(self.run.pk),
                "item_id": self.item.pk,
                "profile_id": self.profile_id,
            },
            content_type="application/json",
        )
        self.assertEqual(replay.status_code, 200, replay.content)
        response = self.post(
            "runner_artifact",
            {
                "operation_id": str(uuid4()),
                "claim_token": str(self.claim),
                "kind": "native_intent",
                "data": intent,
            },
        )
        self.assertContains(response, "retired setup recipe", status_code=409)
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())

    def test_factory_accept_artifact_requires_a_protected_frozen_setup(self):
        self.save_context()
        document = self.project_intake()
        missing = copy.deepcopy(document)
        missing["payload"].pop("project_setup")
        with self.assertRaises((ValidationError, RunConflict)):
            self.save_role_document(missing)
        stale = copy.deepcopy(document)
        baseline = stale["payload"]["project_setup"]
        baseline["setup"]["binding"]["policy_digest"] = "1" * 64
        baseline["setup"]["certificate_digest"] = contract.digest(
            {
                key: entry
                for key, entry in baseline["setup"].items()
                if key != "certificate_digest"
            }
        )
        baseline["baseline_digest"] = contract.digest(
            {key: entry for key, entry in baseline.items() if key != "baseline_digest"}
        )
        with self.assertRaisesMessage(RunConflict, "source, policy or worker"):
            self.save_role_document(stale)
        accepted = self.post(
            "runner_factory_artifacts",
            {
                "operation_id": document["operation_id"],
                "claim_token": str(self.claim),
                "document": document,
            },
        )
        self.assertEqual(accepted.status_code, 200, accepted.content)
        self.assertEqual(self.save_role_document(document).document, document)
        self.assertNotIn("private response", str(accepted.content))

    def test_automatic_check_question_requires_termination_and_reaches_operator_views(
        self,
    ):
        self.save_context()
        question = "Which test suite is required when the watch service changes?"
        self.complete_role(
            "intake",
            {
                **self.intake,
                "verdict": "needs_info",
                "questions_about": "automatic_checks",
                "questions": [question],
            },
        )
        result = {
            "runner": self.runner,
            "run_id": self.run.pk,
            "claim_token": self.claim,
            "status": QueueItem.Status.FAILED,
            "error_summary": question,
        }
        with self.assertRaisesMessage(RunConflict, "require a Needs input outcome"):
            finish_run(outcome="needs_info", **result)
        with self.assertRaisesMessage(
            RunConflict, "Confirm every native/local/publication resource terminal"
        ):
            finish_run(outcome="needs_input", **result)
        self.terminate()
        run = finish_run(outcome="needs_input", **result)
        self.assertEqual(run.native_outcome, "needs_input")
        self.assertIsNone(run.active_slot)
        self.assertFalse(run.plans.exists())
        self.assertFalse(run.result_url)
        queue = self.client.get(reverse("index"), {"status": "failed"})
        self.assertContains(queue, '#automatic-checks">Needs input</a>')
        self.assertContains(queue, question)
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, question)
        self.assertContains(detail, "Review the reported requirement before retrying.")
        self.assertNotContains(detail, "Answer the product question")

    def test_product_question_reaches_queue_and_history_without_automatic_retry(self):
        self.save_context()
        question = "Should a stale registry response be usable?"
        rationale = "The expected registry behavior needs a decision."
        question_marker = "ghp_test_question_redaction_marker"
        rationale_marker = "ghp_test_rationale_redaction_marker"
        intake = self.complete_role(
            "intake",
            {
                **self.intake,
                "verdict": "needs_info",
                "questions": [f"{question} {question_marker}"],
                "rationale": f"{rationale} {rationale_marker}",
            },
        )
        self.terminate()
        run = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status=QueueItem.Status.FAILED,
            outcome="needs_info",
            error_summary=f"{rationale} {rationale_marker}",
        )
        queue = self.client.get(reverse("index"), {"status": "failed"})
        self.assertContains(queue, '#automatic-checks">Needs product input</a>')
        self.assertContains(queue, f"{rationale} [redacted]")
        self.assertNotContains(queue, "Retry after changes")
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(history, "Needs product input")
        detail = self.client.get(reverse("runner_plan_detail", args=[run.pk]))
        self.assertContains(detail, "Intake questions")
        self.assertContains(detail, f"<li>{question} [redacted]</li>", html=True)
        self.assertContains(detail, "Saved role payload")
        [preview] = detail.context["factory_artifacts"]
        preview_payload = json.loads(preview["payload_json"])
        self.assertEqual(preview_payload["questions"], [f"{question} [redacted]"])
        self.assertEqual(preview_payload["rationale"], f"{rationale} [redacted]")
        for response in (queue, history, detail):
            self.assertNotContains(response, question_marker)
            self.assertNotContains(response, rationale_marker)
        self.assertContains(detail, "Retry task")
        self.assertNotContains(detail, "Retry after changes")
        intake.refresh_from_db()
        self.assertEqual(
            intake.document["payload"]["questions"], [f"{question} {question_marker}"]
        )
        self.assertEqual(
            intake.document["payload"]["rationale"], f"{rationale} {rationale_marker}"
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class IssueIntakeTests(FactoryNativeFixture, TestCase):
    scope = "https://docs.zepp.com/docs/reference/"
    scoped_url = scope + "related-resources/device-list/"
    reference_urls = [
        "https://developer.android.com/reference/android/os/Parcel",
        "https://docs.python.org/3/library/pathlib.html",
    ]

    def setUp(self):
        super().setUp()
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status=QueueItem.Status.FAILED,
        )
        self.project.monitored = self.project.fix_issues = True
        self.project.enabled_at = timezone.now() - timedelta(days=1)
        self.project.save()
        self.fresh_issue = source_issue(
            author_id=456, labels=["viberr:priority-high"], revision_version=2
        )
        import_issue(project=self.project, repository_id=123, **self.fresh_issue)
        self.intake["criteria"].append(
            {
                "id": "specific",
                "description": "Add a regression test for the reported failure.",
            }
        )

    def claim_issue(
        self,
        *,
        full_factory=False,
        instructions="Use the configured implementation instructions.",
        public_repository=False,
    ):
        assess_issue(
            QueueItem.objects.get(project=self.project, source=QueueItem.Source.GITHUB)
        )
        ProjectRunnerSettings.objects.update_or_create(
            project=self.project,
            defaults={
                "overrides": {
                    "implementation_instructions": {
                        "mode": "replace",
                        "value": instructions,
                    },
                    "factory": {
                        "mode": "replace",
                        "value": {
                            "enabled": full_factory,
                            "roles": {
                                "intake": {
                                    "model": "gpt-5.5",
                                    "instructions": "Use the configured factory instructions.",
                                }
                            },
                        },
                    },
                }
            },
        )
        self.run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.item = self.run.item
        self.claim = self.item.claim_token
        self.configuration = self.run.configuration_snapshot["effective"]["factory"]
        self.observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
            **({"public": True} if public_repository else {}),
        }
        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.observation
            ),
            patch("work_queue.github.read_issue", return_value=self.fresh_issue),
            patch("work_queue.github.issue_comments", return_value=[]),
            patch("work_queue.github.open_pull_references", return_value={}),
        ):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.run.refresh_from_db()
        self.item.refresh_from_db()

    def import_scoped_issue(self, *, public_repository):
        self.project.documentation_urls = self.reference_urls
        self.project.documentation_scopes = [self.scope]
        self.project.save(update_fields=["documentation_urls", "documentation_scopes"])
        self.fresh_issue["body"] = (
            f"Acceptance: Cover the device list. Use [device documentation]({self.scoped_url}).\n"
            f"{self.scope}opaque-fixture-app-secret/guide\n"
            f"{self.scope}untrusted-query/?search=fixture-data\n"
            "https://docs.example.net/unapproved/guide/"
        )
        self.fresh_issue["revision"] = issue_revision(self.fresh_issue)
        import_issue(
            project=self.project,
            repository_id=123,
            public_repository=public_repository,
            **self.fresh_issue,
        )

    @override_settings(VIBERR_API_TOKEN="opaque-fixture-app-secret")
    def test_intake_selects_the_public_issue_link_and_binds_its_receipt(self):
        self.import_scoped_issue(public_repository=True)
        self.claim_issue(full_factory=True, public_repository=True)
        frozen = self.run.configuration_snapshot
        self.assertEqual(
            frozen["documentation_urls"], [*self.reference_urls, self.scoped_url]
        )
        self.assertEqual(
            frozen["documentation_issue_reference"]["issue_revision"],
            self.fresh_issue["revision"],
        )
        self.assertNotIn(self.scope, frozen["documentation_issue_reference"].values())
        self.save_context()
        intent, result = self.record_role("intake")
        receipt = {"url": self.scoped_url, "sha256": "9" * 64, "text_sha256": "8" * 64}
        payload = {
            **self.intake,
            "required_references": [3],
            "documentation": [receipt],
        }
        with self.assertRaises(ValidationError):
            self.save_role_document(
                self.bootstrap_artifact(
                    "intake",
                    {
                        **payload,
                        "documentation": [
                            {**receipt, "url": self.scope + "model-answer/"}
                        ],
                    },
                    intent,
                    result,
                )
            )
        saved = self.save_role_document(
            self.bootstrap_artifact("intake", payload, intent, result)
        )
        self.assertEqual(saved.document["payload"]["documentation"], [receipt])

    def test_private_issue_import_cannot_supply_scoped_urls_even_when_now_public(self):
        self.import_scoped_issue(public_repository=False)
        self.claim_issue(public_repository=True)
        self.assertEqual(
            self.run.configuration_snapshot["documentation_urls"], self.reference_urls
        )
        self.assertNotIn(
            "documentation_issue_reference", self.run.configuration_snapshot
        )
        self.assertTrue(self.item.source_metadata.get("public_repository"))

    def test_loss_of_public_visibility_stops_authorized_issue_references(self):
        self.import_scoped_issue(public_repository=True)
        self.claim_issue(public_repository=True)
        self.assertIn(
            self.scoped_url, self.run.configuration_snapshot["documentation_urls"]
        )
        unverified = {**self.observation, "public": False}
        for observations in (
            [self.observation, unverified],
            [unverified, self.observation],
        ):
            import_issue(
                project=self.project,
                repository_id=123,
                public_repository=True,
                **self.fresh_issue,
            )
            with (
                patch(
                    "work_queue.github.repository_metadata", side_effect=observations
                ),
                patch("work_queue.github.read_issue", return_value=self.fresh_issue),
                patch("work_queue.github.issue_comments", return_value=[]),
                patch("work_queue.github.open_pull_references", return_value={}),
            ):
                response = self.post(
                    "runner_refresh_source",
                    {"claim_token": str(self.claim), "mode": "initial"},
                )
            self.assertIn(
                "requires a current public GitHub repository", response.content.decode()
            )
            self.item.refresh_from_db()
            self.assertNotIn("public_repository", self.item.source_metadata)
        with patch("runner_control.source_api.refresh_issue_for_launch") as refresh:
            retry = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(retry.status_code, 409)
        self.assertIn(
            "requires a current public GitHub repository", retry.json()["error"]
        )
        refresh.assert_not_called()

    def test_revoked_scope_fences_source_even_if_restored_before_retry(self):
        self.import_scoped_issue(public_repository=True)
        self.claim_issue(public_repository=True)
        for scopes in ([], [self.scope]):
            self.project.documentation_scopes = scopes
            self.project.save(update_fields=["documentation_scopes"])
            with patch("runner_control.source_api.refresh_issue_for_launch") as refresh:
                response = self.post(
                    "runner_refresh_source",
                    {"claim_token": str(self.claim), "mode": "initial"},
                )
            self.assertEqual(response.status_code, 409)
            self.assertIn("documentation approval changed", response.json()["error"])
            refresh.assert_not_called()

    def ordinary_plan(self, *, criteria=None, approach=None):
        plan = validate_issue_intake(
            {
                "id": str(self.context.pk),
                "digest": self.context.digest,
                "document": self.context.document,
            },
            self.intake,
            intake_only=True,
        )
        if criteria is not None:
            plan["acceptance_criteria"] = criteria
        if approach is not None:
            plan["approach"] = approach
        return plan

    def test_manual_only_candidates_and_claims_exclude_github_issues(self):
        self.project.documentation_urls = self.reference_urls
        self.project.save(update_fields=["documentation_urls"])
        assess_issue(
            QueueItem.objects.get(project=self.project, source=QueueItem.Source.GITHUB)
        )
        url = reverse("runner_candidates")
        self.assertEqual(
            [row["project_id"] for row in self.client.get(url).json()["items"]],
            [self.project.pk],
        )
        self.assertEqual(
            [
                row["project_id"]
                for row in self.client.get(url, {"manual_only": "true"}).json()["items"]
            ],
            [],
        )
        invalid = self.client.get(url, {"manual_only": "unknown"})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(set(invalid.json()), {"errors"})
        manual = enqueue_item(
            project=self.project, title="Manual work", instructions="Review logs."
        )
        self.assertEqual(
            [
                row["project_id"]
                for row in self.client.get(url, {"manual_only": "true"}).json()["items"]
            ],
            [self.project.pk],
        )
        claim_data = {
            "run_id": str(uuid4()),
            **claim_hints(self.runner, manual_only=True),
        }
        invalid = self.client.post(
            reverse("runner_claim"),
            json.dumps({**claim_data, "manual_only": "true"}),
            content_type="application/json",
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(set(invalid.json()), {"errors"})
        claim = self.client.post(
            reverse("runner_claim"),
            json.dumps({**claim_data, "manual_only": True}),
            content_type="application/json",
        )
        self.assertEqual(claim.status_code, 200, claim.content)
        self.assertEqual(claim.json()["run"]["item_id"], manual.pk)
        self.assertNotIn(
            "issue_intake_required", claim.json()["run"]["configuration_snapshot"]
        )
        self.assertNotIn(
            "documentation_urls", claim.json()["run"]["configuration_snapshot"]
        )

    def test_ordinary_claim_requires_exact_intake_profile(self):
        self.claim_issue()
        self.assertIs(self.run.configuration_snapshot["issue_intake_required"], True)
        self.assertNotIn("documentation_urls", self.run.configuration_snapshot)
        replay = claim_run(runner=self.runner, run_id=self.run.pk, manual_only=True)
        self.assertEqual(replay.configuration_snapshot, self.run.configuration_snapshot)
        full_profiles = self.context_document()
        with self.assertRaises(ValidationError):
            self.save_context(full_profiles)
        del full_profiles["factory"]
        with self.assertRaisesMessage(RunConflict, "frozen role registrations"):
            self.save_context(full_profiles)
        context = self.save_context(self.context_document(intake_only=True))
        self.assertEqual(set(context.document["factory"]["profiles"]), {"intake"})

    def test_catalog_is_scoped_to_the_owned_attempt_and_revocation_fences_source(self):
        self.project.documentation_urls = self.reference_urls
        self.project.save(update_fields=["documentation_urls"])
        self.claim_issue()
        frozen = self.run.configuration_snapshot
        self.assertEqual(frozen["documentation_urls"], self.reference_urls)
        self.assertEqual(
            frozen["documentation_access_version"],
            self.project.documentation_access_version,
        )
        for endpoint, args in (
            ("runner_configuration", []),
            ("runner_candidates", []),
            ("runner_active", []),
            ("runner_plan_detail", [self.run.pk]),
        ):
            with self.subTest(endpoint=endpoint):
                self.assertNotContains(
                    self.client.get(reverse(endpoint, args=args)),
                    self.reference_urls[0],
                )
        detail = reverse("runner_detail", args=[self.run.pk])
        self.assertEqual(
            self.client.get(detail).json()["run"]["configuration_snapshot"], frozen
        )

        other_token = "fixture-other-runner"
        RunnerIdentity.objects.create(
            name="Foreign runner",
            token_digest=token_digest(other_token),
            controller_digest=token_digest(CONTROLLER_SECRET),
        )
        foreign = self.client.get(detail, HTTP_AUTHORIZATION=f"Bearer {other_token}")
        self.assertEqual(foreign.status_code, 404)
        self.assertNotIn(self.reference_urls[0].encode(), foreign.content)

        for urls in ([], self.reference_urls):
            self.project.documentation_urls = urls
            self.project.save(update_fields=["documentation_urls"])
            with patch("runner_control.source_api.refresh_issue_for_launch") as refresh:
                response = self.post(
                    "runner_refresh_source",
                    {"claim_token": str(self.claim), "mode": "continuation"},
                )
            self.assertEqual(response.status_code, 409)
            self.assertIn("documentation approval changed", response.json()["error"])
            refresh.assert_not_called()
        self.run.refresh_from_db()
        self.assertEqual(self.run.configuration_snapshot, frozen)

    def test_factory_intake_receipts_match_selected_frozen_urls(self):
        self.project.documentation_urls = self.reference_urls
        self.project.save(update_fields=["documentation_urls"])
        self.claim_issue(full_factory=True)
        self.assertEqual(
            self.run.configuration_snapshot["documentation_urls"], self.reference_urls
        )
        self.save_context()
        intent, result = self.record_role("intake")
        upload = {**self.intake, "required_references": [2]}
        receipt = {
            "url": self.reference_urls[1],
            "sha256": "9" * 64,
            "text_sha256": "8" * 64,
        }
        for receipts in (
            None,
            [{**receipt, "url": self.reference_urls[0]}],
            [{**receipt, "text": "Raw text"}],
        ):
            payload = (
                upload if receipts is None else {**upload, "documentation": receipts}
            )
            with self.subTest(receipts=receipts), self.assertRaises(ValidationError):
                self.save_role_document(
                    self.bootstrap_artifact("intake", payload, intent, result)
                )
        artifact = self.save_role_document(
            self.bootstrap_artifact(
                "intake", {**upload, "documentation": [receipt]}, intent, result
            )
        )
        self.assertEqual(artifact.document["payload"]["documentation"], [receipt])
        detail = reverse("runner_factory_artifact", args=[self.run.pk, artifact.pk])
        history = reverse("runner_plan_detail", args=[self.run.pk])
        self.assertContains(self.client.get(detail), receipt["url"])
        with self.settings(VIBERR_API_TOKEN="docs.python.org"):
            response = self.client.get(detail)
            self.assertIsNone(response.json()["artifact"]["document"])
            self.assertNotContains(response, receipt["url"])
            self.assertNotContains(self.client.get(history), receipt["url"])

    def test_unsafe_catalog_is_redacted_in_saved_plan_and_owned_run_output(self):
        token = "xAE2W2nJbXv5eDs"
        url = f"https://docs.python.org/3/{token}"
        self.project.documentation_urls = [url]
        self.project.save(update_fields=["documentation_urls"])
        self.claim_issue(instructions=f"Consult {url}")
        self.save_context(self.context_document(intake_only=True))
        self.intake["scope"] = f"Support the example from {url}"
        self.complete_role("intake", self.intake)
        plan = self.save_plan(self.ordinary_plan())
        self.assertIn(url, plan.document["approach"])
        self.run.error_summary = f"Follow {url} and check identifier {token}."
        self.run.result_url = url
        self.run.save(update_fields=["error_summary", "result_url"])
        plan_url = reverse("runner_plan_document", args=[self.run.pk, plan.pk])
        run_url = reverse("runner_detail", args=[self.run.pk])
        history = reverse("runner_plan_detail", args=[self.run.pk])
        self.assertContains(self.client.get(plan_url), url)
        self.assertContains(self.client.get(run_url), self.run.error_summary)
        self.assertIn(
            url,
            self.run.configuration_snapshot["effective"]["implementation_instructions"],
        )
        self.assertIn(
            url,
            self.run.configuration_snapshot["effective"]["factory"]["roles"]["intake"][
                "instructions"
            ],
        )
        with self.settings(VIBERR_API_TOKEN=token):
            response = self.client.get(plan_url)
            self.assertTrue(response.json()["plan"]["presentation_only"])
            self.assertEqual(response.json()["plan"]["digest"], plan.digest)
            owned = self.client.get(run_url).json()["run"]
            self.assertEqual(
                owned["documentation_catalog_withheld"],
                contract.digest(self.run.configuration_snapshot),
            )
            self.assertEqual(owned["result_url"], "")
            effective = owned["configuration_snapshot"]["effective"]
            self.assertEqual(effective["implementation_instructions"], "")
            self.assertEqual(
                effective["factory"]["roles"]["intake"]["instructions"], ""
            )
            for result in (
                response,
                self.client.get(run_url),
                self.client.get(reverse("runner_active")),
                self.client.get(history),
            ):
                self.assertNotContains(result, token)
            plan.refresh_from_db()
            self.assertIn(url, plan.document["approach"])

    def test_app_token_rotated_into_saved_catalog_fences_claim_and_source(self):
        token = "26Fnm5KTPBAnY8Xfpq6tNw"
        self.assert_rotated_app_token_fences_catalog(
            token, f"https://docs.python.org/3/{token}"
        )

    def test_short_app_token_rotated_into_hostname_fences_claim_and_source(self):
        token = "t1k7v6"
        self.assert_rotated_app_token_fences_catalog(
            token, f"https://{token}.reference.example.com/guide"
        )

    def test_owned_item_display_echoes_are_masked_without_altering_protocol_fields(
        self,
    ):
        token = "running"
        url = f"https://docs.python.org/3/{token}"
        self.project.documentation_urls = [url]
        self.project.save(update_fields=["documentation_urls"])
        self.claim_issue()
        self.project.name = f"Project {url}"
        self.project.save(update_fields=["name"])
        QueueItem.objects.filter(pk=self.item.pk).update(
            issue_labels=[f"Guide {url}", "Needs reproduction"], title=f"Check {url}"
        )
        with self.settings(VIBERR_API_TOKEN=token):
            response = self.client.post(
                reverse("runner_recover", args=[self.run.pk]),
                {},
                content_type="application/json",
            )
            self.assertNotContains(response, url)
            item = response.json()["item"]
            self.assertEqual(
                item["issue_labels"], ["Guide [redacted]", "Needs reproduction"]
            )
            self.assertEqual(item["title"], "Check [redacted]")
            self.assertEqual(item["project"]["name"], "Project [redacted]")
            self.assertEqual(item["project"]["id"], self.project.pk)
            self.assertEqual(item["status"], QueueItem.Status.RUNNING)
            self.assertEqual(item["source"], QueueItem.Source.GITHUB)
            self.assertEqual(item["claim_token"], str(self.claim))

    def assert_rotated_app_token_fences_catalog(self, token, url):
        self.project.documentation_urls = [url]
        self.project.save(update_fields=["documentation_urls"])
        item = assess_issue(
            QueueItem.objects.get(project=self.project, source=QueueItem.Source.GITHUB)
        )
        run_id = uuid4()
        claim = {"run_id": str(run_id), **claim_hints(self.runner, item_id=item.pk)}
        claim_url = reverse("runner_claim")
        with self.settings(VIBERR_API_TOKEN=token):
            refused = self.client.post(
                claim_url, claim, content_type="application/json"
            )
            self.assertEqual(refused.status_code, 409, refused.content)
            self.assertNotIn(token.encode(), refused.content)
        item.refresh_from_db()
        self.assertEqual(item.status, QueueItem.Status.QUEUED)
        self.assertFalse(item.runs.filter(pk=run_id).exists())
        accepted = self.client.post(claim_url, claim, content_type="application/json")
        self.assertEqual(accepted.status_code, 200, accepted.content)

        with (
            self.settings(VIBERR_API_TOKEN=token),
            patch("runner_control.source_api.refresh_issue_for_launch") as refresh,
        ):
            replay = self.client.post(claim_url, claim, content_type="application/json")
            self.assert_catalog_withheld(replay, accepted, token)
            self.assert_recovery_is_safe(run_id, accepted, token)
            refresh.assert_not_called()

    def assert_catalog_withheld(self, response, accepted, secret):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(secret.encode(), response.content)
        initial = accepted.json()["run"]["configuration_snapshot"]
        run = response.json()["run"]
        self.assertEqual(
            run["documentation_catalog_withheld"], contract.digest(initial)
        )
        self.assertEqual(
            run["configuration_snapshot"],
            withheld_catalog_snapshot(initial),
        )

    def test_secret_collision_with_fixed_termination_evidence_keeps_the_owned_digest(
        self,
    ):
        self.project.documentation_urls = ["https://docs.python.org/3/stopped"]
        self.project.save(update_fields=["documentation_urls"])
        self.claim_issue()
        proof = contract.termination_record(
            intent_ids=[],
            operations=[],
            publications=[],
            local_processes=[
                {
                    "operation_id": str(uuid4()),
                    "boot_id": str(uuid4()),
                    "pid": 2,
                    "start": 1,
                    "status": "stopped",
                    "returncode": -15,
                }
            ],
        )
        operation_id = str(uuid4())
        request = {
            "operation_id": operation_id,
            "claim_token": str(self.claim),
            "kind": "native_termination",
            "data": proof,
        }
        with self.settings(VIBERR_API_TOKEN="stopped"):
            self.assertEqual(
                WorkspaceRedaction().redact_documentation_echoes(
                    self.run,
                    {"nested": {"stopped": "hidden", "[redacted]": "intact"}},
                ),
                {"nested": {"[redacted]": "intact"}},
            )
            created = self.post("runner_artifact", request)
            self.assertEqual(created.status_code, 200, created.content)
            entry = created.json()["evidence"]
            self.assertEqual(entry["operation_id"], operation_id)
            self.assertEqual(entry["kind"], "native_termination")
            self.assertIsNone(entry["data"])
            self.assertEqual(entry["withheld_digest"], contract.digest(proof))
            operation = self.client.get(
                reverse("runner_operation", args=[self.run.pk, operation_id])
            )
            listing = self.client.get(reverse("runner_evidence", args=[self.run.pk]))
            detail = self.client.get(reverse("runner_detail", args=[self.run.pk]))
            self.assertEqual(operation.json()["response"]["evidence"], entry)
            self.assertEqual(listing.json()["evidence"][-1], entry)
            self.assertEqual(detail.json()["run"]["evidence"][-1], entry)
            self.assertEqual(
                self.post("runner_artifact", request).json()["evidence"], entry
            )
            ordinary = self.post(
                "runner_artifact",
                {
                    **request,
                    "operation_id": str(uuid4()),
                    "kind": "log",
                    "data": {"message": "Steady state"},
                },
            )
            self.assertEqual(ordinary.status_code, 200, ordinary.content)
            self.assertEqual(
                ordinary.json()["evidence"]["data"], {"message": "Steady state"}
            )
            self.assertNotIn("withheld_digest", ordinary.json()["evidence"])
        self.assertEqual(
            self.run.evidence.get(operation_id=operation_id).payload, proof
        )

    def assert_recovery_is_safe(self, run_id, accepted, secret):
        claim_token = accepted.json()["item"]["claim_token"]
        source = self.client.post(
            reverse("runner_refresh_source", args=[run_id]),
            {"mode": "initial", "claim_token": claim_token},
            content_type="application/json",
        )
        self.assertEqual(source.status_code, 409, source.content)
        self.assertNotIn(secret.encode(), source.content)
        detail = self.client.get(reverse("runner_detail", args=[run_id]))
        self.assert_catalog_withheld(detail, accepted, secret)
        recovered = self.client.post(
            reverse("runner_recover", args=[run_id]),
            {},
            content_type="application/json",
        )
        self.assert_catalog_withheld(recovered, accepted, secret)
        self.assertEqual(recovered.json()["item"]["claim_token"], claim_token)
        finished = self.client.post(
            reverse("runner_finish", args=[run_id]),
            {
                "status": "failed",
                "outcome": "failed",
                "claim_token": claim_token,
                "error_summary": "Approved documentation is unavailable.",
            },
            content_type="application/json",
        )
        self.assert_catalog_withheld(finished, accepted, secret)
        self.assertEqual(finished.json()["run"]["state"], "completed")

    def test_later_unrelated_stored_credential_fences_source_and_owned_responses(self):
        secret = "j17fZ7Dq62saWZxyT3A9"
        unrelated = Credential(
            name="Unrelated account", provider="github", kind="token"
        )
        unrelated.set_secret("unrelated-initial-fixture-value")
        unrelated.save()
        self.project.documentation_urls = [f"https://docs.python.org/3/{secret}"]
        self.project.save(update_fields=["documentation_urls"])
        item = assess_issue(
            QueueItem.objects.get(project=self.project, source=QueueItem.Source.GITHUB)
        )
        run_id = uuid4()
        accepted = self.client.post(
            reverse("runner_claim"),
            {"run_id": str(run_id), **claim_hints(self.runner, item_id=item.pk)},
            content_type="application/json",
        )
        self.assertEqual(accepted.status_code, 200, accepted.content)
        unrelated.set_secret(secret)
        unrelated.save()
        with patch("runner_control.source_api.refresh_issue_for_launch") as refresh:
            self.assert_recovery_is_safe(run_id, accepted, secret)
            refresh.assert_not_called()

    def test_confirmed_intake_allows_only_scoped_ordinary_build(self):
        self.claim_issue()
        self.save_context(self.context_document(intake_only=True))
        with self.assertRaisesMessage(RunConflict, "plan artifact before dispatch"):
            self.write("native_intent", self.ordinary_intent())
        with self.assertRaisesMessage(RunConflict, "Factory execution is not enabled"):
            self.write("native_intent", self.role_intent("specification"))
        frozen_intake = self.configuration["roles"]["intake"]
        self.assertEqual(
            frozen_intake,
            {
                "model": "implementation-model",
                "instructions": "Use the configured implementation instructions.",
            },
        )
        dormant = self.role_intent()
        dormant["data"]["session"]["account"]["model"] = "gpt-5.5"
        with self.assertRaisesMessage(
            RunConflict, "frozen role/account/worker binding"
        ):
            self.write("native_intent", dormant)
        accepted = self.complete_role("intake", self.intake)
        self.assertEqual(
            accepted.document["execution"]["model"], "implementation-model"
        )
        with self.assertRaisesMessage(
            RunConflict, "accepted intake scope and criteria"
        ):
            self.save_plan(self.ordinary_plan(criteria=[self.criterion]))
        with self.assertRaisesMessage(
            RunConflict, "accepted intake scope and criteria"
        ):
            self.save_plan(self.ordinary_plan(approach="Build a different feature."))
        plan = self.save_plan(self.ordinary_plan())
        self.assertEqual(
            plan.document["acceptance_criteria"],
            [self.criterion, "Add a regression test for the reported failure."],
        )
        builder = self.write("native_intent", self.ordinary_intent())
        self.assertEqual(builder.payload["attempt"], 0)
        self.assertNotIn("factory", builder.payload["data"])

    def test_issue_source_refresh_requires_mode_and_blocks_new_competing_work(self):
        self.claim_issue()
        without_mode = self.post(
            "runner_refresh_source", {"claim_token": str(self.claim)}
        )
        self.assertEqual(without_mode.status_code, 400)
        self.assertEqual(set(without_mode.json()), {"errors"})
        self.save_context(self.context_document(intake_only=True))
        self.complete_role("intake", self.intake)
        self.save_plan(self.ordinary_plan())
        builder = self.write("native_intent", self.ordinary_intent())
        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.observation
            ),
            patch("work_queue.github.read_issue", return_value=self.fresh_issue),
            patch("work_queue.github.issue_comments", return_value=[]) as discussion,
            patch(
                "work_queue.github.open_pull_references",
                return_value={self.item.issue_number: {14}},
            ),
        ):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "continuation"},
            )
        discussion.assert_called_once_with(
            self.project, self.item.issue_number, ANY, repository=self.observation
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("#14", str(response.json()))
        with self.assertRaisesMessage(RunConflict, "#14"):
            self.write("native_intent", self.ordinary_intent())
        replay = self.write(
            "native_intent", builder.payload, operation_id=builder.operation_id
        )
        self.assertEqual(replay.pk, builder.pk)

    def validated_publication_request(self):
        self.claim_issue()
        self.save_context(self.context_document(intake_only=True))
        self.complete_role("intake", self.intake)
        self.save_plan(self.ordinary_plan())
        with patch.object(self, "prepare_context"):
            self.complete_validation()
        intent = self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )
        return {
            "claim_token": str(self.claim),
            "mode": "publication",
            "operation_id": str(intent.operation_id),
        }

    def test_publication_source_refresh_blocks_competition_after_delivery_intent(self):
        payload = self.validated_publication_request()
        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.observation
            ),
            patch("work_queue.github.read_issue", return_value=self.fresh_issue),
            patch("work_queue.github.open_pulls", return_value=({}, set())) as pulls,
        ):
            response = self.post("runner_refresh_source", payload)
            self.assertEqual(response.status_code, 200, response.content)
            pulls.return_value = ({self.item.issue_number: {14}}, {14})
            response = self.post("runner_refresh_source", payload)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("#14", str(response.json()))
        self.assertFalse(self.run.evidence.filter(kind="native_delivery").exists())

    def test_changed_trial_scope_fences_publication_but_retains_reconciliation(self):
        with override_settings(VIBERR_TRIAL_SCOPE="123:1001,1002"):
            payload = self.validated_publication_request()
            grant = {
                "scope": "run",
                "purpose": "repository",
                "run_id": str(self.run.pk),
                "claim_token": str(self.claim),
            }
            url = reverse("runner_selected_secret")
            response = self.client.post(url, grant, content_type="application/json")
            self.assertEqual(response.status_code, 200, response.content)
        for scope in ("", "123:1001,1003"):
            with (
                self.subTest(scope=scope),
                override_settings(VIBERR_TRIAL_SCOPE=scope),
                patch("work_queue.github.repository_metadata") as read,
            ):
                response = self.post("runner_refresh_source", payload)
                self.assertEqual(response.status_code, 409, response.content)
                self.assertEqual(response.json(), {"error": TRIAL_SCOPE_CONFLICT})
                read.assert_not_called()
                response = self.client.post(url, grant, content_type="application/json")
                self.assertEqual(response.status_code, 409, response.content)
                self.assertEqual(response.json(), {"error": TRIAL_SCOPE_CONFLICT})
                response = self.client.post(
                    url,
                    {**grant, "scope": "reconciliation"},
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(
                    response.json()["access_mode"], "reconciliation-read-only"
                )

    def test_publication_reads_an_issue_held_during_open_pull_pagination(self):
        payload = self.validated_publication_request()
        current = dict(self.fresh_issue)

        def hold_issue(*args, **kwargs):
            current["labels"] = [*current["labels"], "viberr:hold"]
            current["revision"] = issue_revision(current)
            return {}, set()

        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.observation
            ),
            patch(
                "work_queue.github.read_issue",
                side_effect=lambda *args, **kwargs: dict(current),
            ),
            patch("work_queue.github.open_pulls", side_effect=hold_issue),
        ):
            response = self.post("runner_refresh_source", payload)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("Issue is held on GitHub", str(response.json()))
        self.run.refresh_from_db()
        self.assertIsNotNone(self.run.cancellation_requested_at)

    def test_accepted_intake_must_retain_requested_and_fit_native_plan_criteria(self):
        self.claim_issue()
        self.save_context(self.context_document(intake_only=True))
        intent, result = self.record_role("intake")
        for criteria, message in (
            (["Unrelated criterion"], "frozen requested criteria"),
            ([self.criterion, "a" * 4001], "bounded"),
            (
                [self.criterion, *[f"Criterion {index}" for index in range(64)]],
                "acceptance criteria",
            ),
        ):
            with (
                self.subTest(message=message),
                self.assertRaisesMessage(ValidationError, message),
            ):
                payload = {**self.intake, "criteria": criteria}
                self.save_role_document(
                    self.bootstrap_artifact("intake", payload, intent, result)
                )
        self.assertFalse(self.run.factory_artifacts.exists())

    def test_forged_or_replayed_receipt_cannot_authorize_issue_build(self):
        self.claim_issue()
        self.save_context(self.context_document(intake_only=True))
        intent, result = self.record_role("intake")
        document = self.bootstrap_artifact("intake", self.intake, intent, result)
        with self.assertRaisesMessage(RunConflict, "immutable intake artifact"):
            self.save_plan(self.ordinary_plan())
        forged = copy.deepcopy(document)
        forged["execution"]["prompt_digest"] = "2" * 64
        with self.assertRaisesMessage(RunConflict, "registered role dispatch"):
            self.save_role_document(forged)
        forged["execution"]["result_id"] = str(uuid4())
        with self.assertRaisesMessage(RunConflict, "saved native evidence"):
            self.save_role_document(forged)
        saved = self.save_role_document(document)
        self.assertEqual(self.save_role_document(document).pk, saved.pk)
        with self.assertRaisesMessage(RunConflict, "already has an immutable result"):
            self.save_role_document({**document, "operation_id": str(uuid4())})
        self.save_plan(self.ordinary_plan())
        replay = self.ordinary_intent()
        replay["data"]["session"]["manifest"]["operation_id"] = document["execution"][
            "operation_id"
        ]
        with self.assertRaisesMessage(
            RunConflict, "operation identity was already registered"
        ):
            self.write("native_intent", replay)

    def test_declined_issue_has_no_builder_and_retains_its_revision(self):
        self.claim_issue()
        self.save_context(self.context_document(intake_only=True))
        reason = "This is a duplicate of an existing request. <script>ignored</script>"
        terminal = {
            "runner": self.runner,
            "run_id": self.run.pk,
            "claim_token": self.claim,
            "status": QueueItem.Status.FAILED,
            "outcome": "rejected",
        }
        with self.assertRaisesMessage(RunConflict, "actual intake verdict"):
            finish_run(**terminal)
        self.complete_role(
            "intake", {**self.intake, "verdict": "reject", "rationale": reason}
        )
        with self.assertRaisesMessage(RunConflict, "requires accepted issue intake"):
            self.save_plan(self.ordinary_plan())
        with self.assertRaisesMessage(RunConflict, "before releasing ownership"):
            finish_run(**terminal)
        self.terminate()
        finished = finish_run(**terminal)
        self.assertEqual(finished.native_outcome, "rejected")
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 1)
        self.assertFalse(self.run.plans.exists())
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(
            history,
            '<span class="status-pill status-failed">Rejected</span>',
            html=True,
        )
        self.assertNotContains(history, "Issue intake · Rejected")
        detail = self.client.get(reverse("runner_plan_detail", args=[finished.pk]))
        self.assertContains(detail, "Intake decision")
        self.assertContains(detail, "&lt;script&gt;ignored&lt;/script&gt;")
        self.assertNotContains(detail, "<script>ignored</script>")
        acknowledge(self.runner, finished.pk, self.claim, finished.finish_digest)
        purge_run(finished.pk, timezone.now() + timedelta(days=3650))
        finished.refresh_from_db()
        self.assertEqual(
            finished.source_snapshot,
            {
                "purged": True,
                "digest": contract.digest(self.run.source_snapshot),
                "revision": self.fresh_issue["revision"],
                "revision_version": 2,
            },
        )

    def test_full_factory_claim_still_needs_specification(self):
        self.claim_issue(full_factory=True)
        self.assertIs(self.run.configuration_snapshot["issue_intake_required"], True)
        with self.assertRaises(ValidationError):
            self.save_context(self.context_document(intake_only=True))
        self.save_context()
        intent, result = self.record_role("intake")
        with self.assertRaisesMessage(ValidationError, "frozen requested criteria"):
            self.save_role_document(
                self.bootstrap_artifact(
                    "intake",
                    {**self.intake, "criteria": ["Other work"]},
                    intent,
                    result,
                )
            )
        accepted = self.save_role_document(
            self.bootstrap_artifact("intake", self.intake, intent, result)
        )
        self.assertEqual(accepted.document["execution"]["model"], "gpt-5.5")
        with self.assertRaisesMessage(RunConflict, "immutable specification artifact"):
            self.save_plan(self.ordinary_plan())

    def test_legacy_intake_reconsiders_actual_changes_after_purge_and_revision_upgrade(
        self,
    ):
        self.fresh_issue.pop("revision_version")
        import_issue(project=self.project, repository_id=123, **self.fresh_issue)
        self.claim_issue(full_factory=True)
        self.run.configuration_snapshot.pop("issue_intake_required")
        self.run.save(update_fields=["configuration_snapshot"])
        self.save_context()
        self.complete_role("intake", {**self.intake, "verdict": "reject"})
        self.terminate()
        finished = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status=QueueItem.Status.FAILED,
            outcome="rejected",
        )
        acknowledge(self.runner, finished.pk, self.claim, finished.finish_digest)
        purge_run(finished.pk, timezone.now() + timedelta(days=3650))
        finished.refresh_from_db()
        unchanged = {
            **self.fresh_issue,
            "revision_version": 2,
            "revision": issue_revision(self.fresh_issue),
        }
        self.assertEqual(
            finished.source_snapshot["revision"], self.fresh_issue["revision"]
        )
        self.assertEqual(
            finished.source_snapshot["normalized_revision"], unchanged["revision"]
        )
        self.assertNotIn("metadata", finished.source_snapshot)

        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": self.github}
        )
        revised = {
            **unchanged,
            "title": "Revised GitHub issue title",
            "body": "New reproduction and expected behavior.",
        }
        revised["revision"] = issue_revision(revised)
        with patch(
            "work_queue.tasks.repository_metadata", return_value=self.observation
        ):
            for issue, status in (
                (unchanged, QueueItem.Status.FAILED),
                (revised, QueueItem.Status.QUEUED),
            ):
                with (
                    self.subTest(status=status),
                    patch("work_queue.tasks.repository_issues", return_value=[issue]),
                ):
                    sync = import_auto_issues()
                    self.assertEqual(sync["projects"], 1, sync)
                    self.assertEqual(sync["failed"], 0, sync)
                    self.item.refresh_from_db()
                    self.assertEqual(self.item.status, status)
        self.assertEqual(self.item.runs.get().native_outcome, "rejected")
        self.assertEqual(self.item.title, revised["title"])
        detail_url = reverse("runner_plan_detail", args=[finished.pk])
        label = f"Issue #{self.item.issue_number}"
        history = self.client.get(reverse("runner_plan_history"))
        self.assertContains(
            history, f'<a class="cell-title" href="{detail_url}">{label}</a>', html=True
        )
        self.assertNotContains(history, revised["title"])
        detail = self.client.get(detail_url)
        self.assertContains(detail, f"<h1>{label}</h1>", html=True)
        self.assertNotContains(detail, revised["title"])

    def test_in_flight_github_claim_keeps_its_frozen_ordinary_contract(self):
        self.claim_issue()
        self.run.configuration_snapshot.pop("issue_intake_required")
        self.run.save(update_fields=["configuration_snapshot"])
        document = self.context_document(intake_only=True)
        del document["factory"]
        self.save_context(document)
        self.save_plan(self.ordinary_plan(criteria=[self.criterion]))
        self.write("native_intent", self.ordinary_intent())
        self.assertFalse(self.run.factory_artifacts.exists())


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FactoryGenerationTests(FactoryNativeFixture, TestCase):
    def setUp(self):
        super().setUp()
        concrete = {
            "id": "concrete-task",
            "description": "Return the requested concrete result for file.py",
        }
        self.intake["criteria"].append(concrete)
        self.specification["criteria"].append(copy.deepcopy(concrete))
        specification = self.complete_specification()
        self.previous_plan = self.save_plan(self.plan_document(specification))
        self.previous_workspace = self.complete_candidate(self.previous_plan)
        self.previous_context = self.context
        self.new_source = pack(
            {
                "requirements.txt": (0o644, b"example==1.0\n"),
                "file.py": (0o644, b"new base\n"),
            }
        )

    def test_owned_routing_cannot_waive_inspected_native_visual_evidence(self):
        native_fixture.NativeProtocolMixin.complete_validation(self)
        self.save_candidate_artifact(
            "checks",
            {"state": "passed", "validation_id": str(self.validation.operation_id)},
        )
        self.workspace_entry.payload["factory_visual_paths"] = {"native": ["file.py"]}
        self.workspace_entry.save(update_fields=["payload"])
        route_without_native = route(self.configuration, self.intake, ["file.py"])
        with self.assertRaisesMessage(
            RunConflict, "inspected paths and accepted intake"
        ):
            self.save_candidate_artifact("routing", route_without_native)
        routed = route(
            self.configuration,
            self.intake,
            ["file.py"],
            visual_paths=self.workspace_entry.payload["factory_visual_paths"],
        )
        self.save_candidate_artifact("routing", routed)
        with self.assertRaisesMessage(RunConflict, "visual artifact"):
            self.write(
                "native_intent",
                self.role_intent(
                    "reviewer-code",
                    specification=self.previous_plan,
                    workspace=self.workspace_entry,
                ),
            )
        with self.assertRaisesMessage(
            RunConflict, "Required native visual proof is missing"
        ):
            self.save_candidate_artifact(
                "visual",
                {"native": {"operation_id": str(uuid4()), "artifact_digest": "a" * 64}},
            )

    def test_web_visual_proof_binds_reviewers_to_the_registered_browser(self):
        from viberr_executor.contracts import Limits
        from viberr_executor.local_services import browser_profile
        from viberr_executor.validation_profile import STDLIB_PROFILE_ID
        from viberr_runner.factory_visual import expected_visual_inputs

        from .factory_native import required_visual_artifact
        from .factory_services import bind_visual

        native_fixture.NativeProtocolMixin.complete_validation(self)
        checks = self.save_candidate_artifact(
            "checks",
            {"state": "passed", "validation_id": str(self.validation.operation_id)},
        )
        self.workspace_entry.payload["factory_paths"] = ["static/screen.js"]
        self.workspace_entry.save(update_fields=["payload"])
        routed = route(
            self.configuration, self.intake, ["static/screen.js"], visual_paths={}
        )
        routing = self.save_candidate_artifact("routing", routed)
        role = self.context.document["factory"]["profiles"]["reviewer-ui"]
        image = role["qualification"]["image_digest"]
        profile = browser_profile(image, Limits.parse(role["registration"]["limits"]))
        operation = str(uuid4())
        receipt = contract.receipt_summary(
            self.observed(operation, self.changed, self.changed)
        )
        payload = {
            "web": {
                "archive_digest": "a" * 64,
                "report_digest": "b" * 64,
                "receipt": receipt,
                "source_binding": {
                    "schema_version": 1,
                    "revision": self.workspace["commit_sha"],
                    "tree_sha": self.workspace["tree_sha"],
                    "source_digest": self.workspace_entry.payload["source_digest"],
                    "browser_image": image,
                    "application_image": image,
                },
                "worker_binding": {
                    **{
                        key: receipt[key]
                        for key in ("operation_id", "run_id", "execution_identity")
                    },
                    "profile_id": "browser-ui",
                    "profile_digest": profile.digest,
                },
            }
        }
        reused = copy.deepcopy(payload)
        validation_receipt = self.validation.payload["checks"][0]["receipt"]
        reused["web"]["receipt"] = validation_receipt
        reused["web"]["worker_binding"]["operation_id"] = validation_receipt[
            "operation_id"
        ]
        with self.assertRaisesMessage(RunConflict, "independent browser-ui operation"):
            self.save_candidate_artifact("visual", reused)
        stale = copy.deepcopy(payload)
        stale["web"]["source_binding"]["tree_sha"] = "6" * 40
        with self.assertRaisesMessage(
            RunConflict, "current successful candidate capture"
        ):
            self.save_candidate_artifact("visual", stale)
        visual = self.save_candidate_artifact("visual", payload)
        criteria = [entry["id"] for entry in self.specification["criteria"]]
        for role in ("reviewer-ux", "reviewer-ui"):
            for incorrect in (None, "f" * 64):
                with (
                    self.subTest(role=role, digest=incorrect),
                    self.assertRaisesMessage(
                        RunConflict, "exact required capture inputs"
                    ),
                ):
                    self.write(
                        "native_intent",
                        self.role_intent(
                            role,
                            specification=self.previous_plan,
                            workspace=self.workspace_entry,
                            visual_digest=incorrect,
                        ),
                    )
        with self.assertRaisesMessage(
            contract.NativeContractError, "Only factory visual reviewer"
        ):
            self.role_intent(
                "reviewer-code",
                specification=self.previous_plan,
                workspace=self.workspace_entry,
                visual_digest="a" * 64,
            )
        reviewers = [
            self.complete_role(
                role,
                {"verdict": "pass", "findings": [], "coverage": criteria},
                specification=self.previous_plan,
                workspace=self.workspace_entry,
                visual_digest=expected_visual_inputs(role, payload),
            )
            for role in routed["required_reviewers"]
        ]
        decision = self.complete_role(
            "decision",
            {
                "verdict": "ready",
                "rationale": "The exact browser capture and every required review passed.",
                "artifact_ids": [
                    str(entry.pk) for entry in [checks, routing, visual, *reviewers]
                ],
            },
            specification=self.previous_plan,
            workspace=self.workspace_entry,
        )
        self.assertIn(str(visual.pk), decision.document["payload"]["artifact_ids"])

        unsupported = copy.deepcopy(self.run.configuration_snapshot)
        unsupported["execution_policy"]["validation_profile"] = STDLIB_PROFILE_ID
        binding = {
            key: routing.document[key]
            for key in ("specification_id", "source_digest", "tree_sha", "head_sha")
        }
        reason = (
            "Required web visual proof is unavailable for this fixed validation recipe."
        )
        with patch.object(self.run, "configuration_snapshot", unsupported):
            with self.assertRaisesMessage(RunConflict, reason):
                bind_visual(self.run, visual.document, self.context)
            with self.assertRaisesMessage(RunConflict, reason):
                required_visual_artifact(
                    self.run, self.context, routing, binding, routing.round
                )

    def complete_validation(self):
        super().complete_validation()
        builder_result = self.run.evidence.get(
            kind="native_agent", payload__intent_id=str(self.agent_intent.operation_id)
        )
        criteria = [entry["id"] for entry in self.specification["criteria"]]
        self.save_candidate_artifact(
            "build",
            {
                "summary": "Implement every accepted criterion",
                "criteria": {identity: "Updated file.py" for identity in criteria},
            },
            intent=self.agent_intent,
            result=builder_result,
        )
        checks = self.save_candidate_artifact(
            "checks",
            {"state": "passed", "validation_id": str(self.validation.operation_id)},
        )
        routing_payload = route(
            self.configuration,
            self.intake,
            self.workspace_entry.payload["factory_paths"],
        )
        routing = self.save_candidate_artifact("routing", routing_payload)
        reviews = [
            self.complete_role(
                role,
                {"verdict": "pass", "findings": [], "coverage": criteria},
                specification=self.previous_plan,
                workspace=self.workspace_entry,
            )
            for role in routing_payload["required_reviewers"]
        ]
        self.complete_role(
            "decision",
            {
                "verdict": "ready",
                "rationale": "Every criterion is independently checked and reviewed",
                "artifact_ids": [
                    str(entry.pk) for entry in (checks, routing, *reviews)
                ],
            },
            specification=self.previous_plan,
            workspace=self.workspace_entry,
        )

    def generation_document(self):
        document = copy.deepcopy(self.previous_context.document)
        document["source_digest"] = digest(self.new_source)
        document["repository"].update(base_revision="6" * 40, base_tree_sha="7" * 40)
        document["factory_generation"] = {
            "previous_context_id": str(self.previous_context.pk),
            "previous_context_digest": self.previous_context.digest,
            "previous_workspace_id": str(self.previous_workspace.operation_id),
            "attempt": 1,
            "old_base": "c" * 40,
            "new_base": "6" * 40,
            "reason": "base_update",
        }
        return document

    def post_generation(self, document=None, *, remote="6" * 40, operation_id=None):
        document = document or self.generation_document()
        with patch("runner_control.publication_services.provider") as provider:
            provider.return_value.base_sha.return_value = remote
            response = self.post(
                "runner_contexts",
                {
                    "claim_token": str(self.claim),
                    "operation_id": str(operation_id or uuid4()),
                    "document": document,
                    "base_commit": document["repository"]["base_revision"],
                    "resolved_base_branch": "main",
                    "reason": "Observed changed remote base",
                },
            )
        if response.status_code == 200:
            self.context = self.run.contexts.last()
            self.original = self.new_source
        return response

    def test_new_base_runs_new_intake_specification_plan_and_builder(self):
        self.terminate()
        response = self.post_generation()
        self.assertEqual(response.status_code, 200, response.content)
        intake = self.complete_role("intake", self.intake)
        specification = self.complete_role("specification", self.specification)
        plan = self.save_plan(self.plan_document(specification))
        candidate = self.complete_candidate(plan)
        self.assertEqual(intake.round, 2)
        self.assertEqual(specification.round, 2)
        self.assertNotEqual(plan.pk, self.previous_plan.pk)
        self.assertEqual(candidate.payload["attempt"], 1)
        self.assertEqual(candidate.payload["workspace"]["base_revision"], "6" * 40)
        self.assertEqual(candidate.payload["context_id"], str(self.context.pk))

    def test_lost_generation_ack_replays_original_context_after_reference_moves(self):
        self.terminate()
        document = self.generation_document()
        operation_id = uuid4()
        first = self.post_generation(document, operation_id=operation_id)
        second = self.post_generation(document, operation_id=operation_id)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(first.json()["context"]["id"], second.json()["context"]["id"])
        self.assertEqual(self.run.contexts.count(), 2)

    def test_new_intake_cannot_drop_previous_concrete_criterion_before_specification(
        self,
    ):
        self.terminate()
        response = self.post_generation()
        self.assertEqual(response.status_code, 200, response.content)
        narrowed = {**self.intake, "criteria": self.intake["criteria"][:1]}
        self.complete_role("intake", narrowed)
        with self.assertRaisesMessage(ValidationError, "accepted criteria"):
            self.write("native_intent", self.role_intent("specification"))
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 4)

    def test_new_plan_cannot_drop_previous_concrete_criterion(self):
        self.terminate()
        response = self.post_generation()
        self.assertEqual(response.status_code, 200, response.content)
        self.complete_role("intake", self.intake)
        narrowed = {
            **self.specification,
            "criteria": self.specification["criteria"][:1],
        }
        specification = self.complete_role("specification", narrowed)
        with self.assertRaisesMessage(ValidationError, "accepted criteria"):
            self.save_plan(self.plan_document(specification))
        self.assertEqual(self.run.plans.count(), 1)

    def test_new_base_requires_explicit_generation(self):
        self.terminate()
        document = self.generation_document()
        document.pop("factory_generation")
        response = self.post_generation(document)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("explicit bounded base generation", response.json()["error"])

    def test_new_base_requires_current_previous_context(self):
        self.terminate()
        document = self.generation_document()
        document["factory_generation"]["previous_context_id"] = str(uuid4())
        response = self.post_generation(document)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("current context", response.json()["error"])

    def test_new_base_cannot_rewrite_frozen_task_source(self):
        self.terminate()
        document = self.generation_document()
        document["source"]["body"] = "Replace the requested task with another task"
        response = self.post_generation(document)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("immutable source", response.json()["error"])

    def test_new_base_must_match_independently_observed_remote(self):
        self.terminate()
        response = self.post_generation(remote="a" * 40)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("current remote base", response.json()["error"])

    def test_new_base_cannot_skip_shared_repair_attempt(self):
        self.terminate()
        document = self.generation_document()
        document["factory_generation"]["attempt"] = 2
        response = self.post_generation(document)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("consecutive shared repair allowance", response.json()["error"])

    def test_new_base_requires_confirmed_full_termination(self):
        response = self.post_generation()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(self.run.contexts.filter(sequence=2).exists())

    def test_published_generation_requires_explicit_new_attempt(self):
        self.complete_delivery()
        self.assertTrue(
            self.run.evidence.filter(
                kind="native_delivery", payload__pull_request__number=9
            ).exists()
        )
        self.terminate()
        response = self.post_generation()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("Published factory work", response.json()["error"])


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FactoryCandidateAuthorityTests(artifact_fixture.FactoryFixture, TestCase):
    factory_checks = True

    def saved_prerequisites(self):
        routing = self.save(self.document(role="routing"))
        checks_document = self.document(role="routing")
        checks_document["role"] = "checks"
        checks_document["payload"] = {
            "validation_id": str(self.validation.operation_id),
            "state": "passed",
        }
        checks = self.save(checks_document)
        workspace = {**self.workspace_entry.payload, "factory_paths": ["file.py"]}
        expected = candidate_binding(self.run, self.run.plans.last(), workspace)
        return [routing, checks], expected

    def test_saved_routing_and_checks_match_original_candidate(self):
        artifacts, expected = self.saved_prerequisites()
        require_artifact_binding(artifacts, expected)
        self.assertEqual({entry.role for entry in artifacts}, {"routing", "checks"})

    def test_saved_prerequisites_require_every_exact_candidate_binding(self):
        artifacts, expected = self.saved_prerequisites()
        different = {
            "specification_id": str(uuid4()),
            "specification_digest": "0" * 64,
            "source_digest": "0" * 64,
            "tree_sha": "0" * 40,
            "base_sha": "0" * 40,
            "head_sha": "0" * 40,
        }
        for key, value in different.items():
            with self.subTest(binding=key):
                changed = {**expected, key: value}
                with self.assertRaisesMessage(
                    RunConflict, "another specification or candidate"
                ):
                    require_artifact_binding(artifacts, changed)


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class FactoryRepairLimitTests(FactoryNativeFixture, TestCase):
    def configure_repairs(self, limit):
        self.configuration["max_repairs"] = limit
        self.run.configuration_snapshot["effective"]["factory"] = self.configuration
        self.run.save(update_fields=["configuration_snapshot"])

    def test_zero_limit_permits_original_intake_specification_and_build(self):
        self.configure_repairs(0)
        specification = self.complete_specification()
        plan = self.save_plan(self.plan_document(specification))
        candidate = self.complete_candidate(plan)
        self.assertEqual(candidate.payload["attempt"], 0)

    def test_zero_limit_rejects_repair_dispatch(self):
        self.configure_repairs(0)
        self.save_context()
        document = self.role_intent()
        document["attempt"] = 1
        document["data"]["factory"]["round"] = 2
        with self.assertRaisesMessage(RunConflict, "policy/repair limit"):
            self.write("native_intent", document)

    def test_one_limit_rejects_second_repair_dispatch(self):
        self.configure_repairs(1)
        self.save_context()
        document = self.role_intent()
        document["attempt"] = 2
        document["data"]["factory"]["round"] = 3
        with self.assertRaisesMessage(RunConflict, "policy/repair limit"):
            self.write("native_intent", document)

    def test_status_rejects_count_above_frozen_factory_limit(self):
        self.configure_repairs(0)
        with self.assertRaisesMessage(RunConflict, "accounting"):
            update_status(
                runner=self.runner,
                run_id=self.run.pk,
                claim_token=self.claim,
                data={"sequence": 1, "stage": "implementation", "repair_count": 1},
            )

    def test_status_accepts_count_at_frozen_factory_limit(self):
        self.configure_repairs(1)
        update_status(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            data={"sequence": 1, "stage": "implementation", "repair_count": 1},
        )
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_status["repair_count"], 1)

    def generation(self, limit):
        self.configure_repairs(limit)
        specification = self.complete_specification()
        self.previous_plan = self.save_plan(self.plan_document(specification))
        self.previous_workspace = self.complete_candidate(self.previous_plan)
        self.previous_context = self.context
        self.new_source = pack({"file.py": (0o644, b"new base\n")})
        self.terminate()
        return FactoryGenerationTests.generation_document(self)

    def test_zero_limit_rejects_base_generation(self):
        document = self.generation(0)
        response = FactoryGenerationTests.post_generation(self, document)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("shared repair allowance", response.json()["error"])

    def test_one_limit_permits_base_generation_and_new_intake(self):
        document = self.generation(1)
        response = FactoryGenerationTests.post_generation(self, document)
        self.assertEqual(response.status_code, 200, response.content)
        intake = self.complete_role("intake", self.intake)
        self.assertEqual(intake.round, 2)
