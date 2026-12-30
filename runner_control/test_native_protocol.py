import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import UUID, uuid4, uuid5

from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.models import APISettings, RunnerPreflightGrant
from credentials.test_models import TEST_KEY
from projects.models import Project
from viberr_executor.artifacts import pack, result_manifest
from viberr_executor.contracts import canonical, digest
from viberr_executor.validation_profile import STDLIB_PROFILE_ID, ValidationProfile
from viberr_runner import native_contract as contract
from viberr_runner.factory_coverage import MAX_BATCHED_RUN_OPERATIONS
from viberr_executor.compact_profiles import profiles as installed_profiles
from viberr_executor.integrated_profiles import VERSIONS
from viberr_runner.native_sessions import NativeSession
from viberr_runner.test_native_contract import stopped_local_children
from work_queue.models import QueueItem
from work_queue.services import enqueue_item, requeue_items, refresh_issue_for_launch

from .auth import token_digest
from .models import Run, RunEvidence, RunnerIdentity
from .native_services import selected_account, update_status
from .shared_selection import candidates
from .plan_services import save_context, save_plan
from .recovery_services import request_cancellation
from .retention import acknowledge, purge_run
from .secrets import secret_document
from .services import (
    MAX_EVIDENCE_BYTES,
    RunConflict,
    claim_run,
    finish_run,
    record_evidence,
    recover_claim,
)
from .settings_models import RunnerSchedule, RunnerSettings
from .test_settings import ConfiguredProjectMixin
from .test_support import (
    claim_hints,
    CONTROLLER_SECRET,
    approve_test_project,
    provision_controller,
)


class NativeProtocolMixin(ConfiguredProjectMixin):
    project_checks = ""
    fork_url = ""
    fork_identity: dict[str, int | str] | None = None
    publish_prs = True

    def enqueue_native_task(self):
        return enqueue_item(
            project=self.project,
            title="Bounded native task",
            instructions="Implement useful work",
        )

    def configure_before_claim(self, profile):
        pass

    def setUp(self):
        super().setUp()
        for selected, value in (
            (self.github, "github-native-secret"),
            (self.source_read, "github-native-source-secret"),
            (self.backend, "managed-subscription-login"),
        ):
            selected.set_secret(value)
            type(selected).objects.filter(pk=selected.pk).update(
                encrypted_payload=selected.encrypted_payload
            )
        saved = RunnerSettings.objects.get(pk=self.profile_id)
        saved.enabled = True
        saved.validation_commands = []
        saved.execution_policy.update(
            runtime_profile="native-default", validation_profile="viberr-python312-v1"
        )
        saved.save()
        Project.objects.filter(pk=self.project.pk).update(
            github_repository_id=123,
            github_owner_id=456,
            github_default_branch="main",
            validation_profile=self.project_checks,
        )
        self.project.refresh_from_db()
        self.import_read = type(self.github)(
            name="GitHub discovery", provider="github", kind="token"
        )
        self.import_read.set_secret("github-native-import-secret")
        self.import_read.save()
        if self.fork_url:
            self.project.fork_url = self.fork_url
            self.project.save(update_fields=["fork_url"])
        self.runner_token = "native-protocol-runner"
        self.runner = RunnerIdentity.objects.create(
            name="native", token_digest=token_digest(self.runner_token)
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer " + self.runner_token
        provision_controller(self)
        saved.identity = self.runner
        saved.save(update_fields=["identity"])
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=self.backend)
        if not self.publish_prs:
            saved.repository_credential = None
            saved.save(update_fields=["repository_credential"])
        approve_test_project(self.project, saved, publish_prs=self.publish_prs)
        self.configure_before_claim(saved)
        self.item = self.enqueue_native_task()
        self.run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.item.refresh_from_db()
        self.claim = self.item.claim_token
        self.original = pack(
            {
                "requirements.txt": (0o644, b"example==1.0\n"),
                "file.py": (0o644, b"before\n"),
            }
        )
        self.changed = pack(
            {
                "requirements.txt": (0o644, b"example==1.0\n"),
                "file.py": (0o644, b"after\n"),
            }
        )
        self.parent_profile = ValidationProfile(
            "sha256:" + "a" * 64, "sha256:" + "b" * 64, digest(b"example==1.0\n")
        )
        self.profile = self.parent_profile.for_recipe(
            self.run.configuration_snapshot["execution_policy"]["validation_profile"]
        )
        self.deadline = (timezone.now() + timedelta(seconds=120)).isoformat()
        self.worker_identity = {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "instance_id": str(uuid4()),
            "worker_boot": str(uuid4()),
            "binding_digest": "e" * 64,
        }
        self.operations = []
        self.intent_ids = []
        self.publications = []

    def write(self, kind, payload, operation_id=None):
        return record_evidence(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            operation_id=operation_id
            or (
                UUID(payload["operation_id"])
                if kind == "verified_delivery"
                else uuid4()
            ),
            kind=kind,
            payload=payload,
        )

    def post(self, name, data):
        return self.client.post(
            reverse(name, args=[self.run.pk]),
            json.dumps(data),
            content_type="application/json",
        )

    def context_document(self, *, validation_profile=None):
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
                token=self.source_read.get_secret()["secret"],
                runner=self.runner,
                run_id=self.run.pk,
                mode="initial",
            )
        self.run.refresh_from_db()
        self.item.refresh_from_db()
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
                **({"fork": dict(self.fork_identity)} if self.fork_identity else {}),
            },
            source_digest=digest(self.original),
            policy_digest=self.run.configuration_snapshot["policy_digest"],
            account=selected_account(self.run),
            validation_profile=validation_profile or self.profile,
            runtime_binding_digest=self.worker_identity["binding_digest"],
            acceptance_criteria=["Pass the independent required validation checks."],
        )

    def register_context(self, document, *, operation_id=None, reason=""):
        return save_context(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            operation_id=operation_id or uuid4(),
            document=document,
            base_commit="c" * 40,
            resolved_base_branch="main",
            reason=reason,
        )

    def prepare_context(self, *, validation_profile=None):
        document = self.context_document(validation_profile=validation_profile)
        self.context = self.register_context(document)
        plan = contract.plan_document(
            context_id=str(self.context.pk),
            context_digest=self.context.digest,
            problem="Implement the frozen task",
            approach="Change code and validate it",
            acceptance_criteria=document["acceptance_criteria"],
        )
        save_plan(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            operation_id=uuid4(),
            document=plan,
            reason="",
        )

    def common(self):
        return {
            "context_id": str(self.context.pk),
            "context_digest": self.context.digest,
            "policy_digest": self.run.configuration_snapshot["policy_digest"],
            "attempt": 0,
        }

    def ordinary_intent(self):
        profiles, _ = installed_profiles(
            "sha256:" + "f" * 64, digest(b"example==1.0\n")
        )
        fixed = next(
            profile for profile in profiles if profile.profile_id == "native-default"
        )
        manifest = {
            "schema_version": 1,
            "run_id": str(self.run.pk),
            "operation_id": str(uuid4()),
            "profile_id": fixed.profile_id,
            "profile_digest": fixed.digest,
            "source_digest": digest(self.original),
            "context_digest": "1" * 64,
            "phase": "agent",
            "limits": fixed.limits.__dict__,
            "deadline": self.deadline,
            "network_hosts": list(fixed.network_hosts),
        }
        session = NativeSession(
            "codex",
            VERSIONS["codex"],
            selected_account(self.run),
            "login",
            fixed.image,
            self.worker_identity["binding_digest"],
            manifest,
            self.worker_identity,
        )
        return contract.agent_intent(**self.common(), session=session)

    def prepare_agent(self):
        self.prepare_context()
        intent = self.ordinary_intent()
        self.session = NativeSession.from_data(intent["data"]["session"])
        self.agent_intent = self.write("native_intent", intent)
        self.intent_ids.append(str(self.agent_intent.operation_id))

    def observed(self, operation_id, original, changed, exit_code=0):
        end = timezone.now().timestamp()
        observed = {
            "state": "exited",
            "operation_id": operation_id,
            "descendants_terminated": True,
            "execution_identity": self.worker_identity,
            "worker_boot": self.worker_identity["worker_boot"],
            "result": {
                "schema_version": 1,
                "run_id": str(self.run.pk),
                "operation_id": operation_id,
                "terminated": True,
                "exit_code": exit_code,
                "timed_out": False,
                "canceled": False,
                "log_truncated": False,
                "started_at": end - 1,
                "ended_at": end,
                "log_digest": "3" * 64,
                "artifact": result_manifest(original, changed),
                "execution_identity": self.worker_identity,
            },
        }
        return observed

    def complete_agent(self):
        self.prepare_agent()
        observed = self.observed(
            self.session.manifest["operation_id"], self.original, self.changed
        )
        self.operations.append(observed)
        outcome = {
            "result": observed["result"],
            "artifact": observed["result"]["artifact"],
            "source": self.changed,
            "successful": True,
            "session_id": "ses_provider-identity",
            "agent_version": VERSIONS["codex"],
        }
        self.write(
            "native_agent",
            contract.agent_result(
                intent_id=str(self.agent_intent.operation_id),
                session=self.session,
                outcome=outcome,
                observed=observed,
            ),
        )
        self.workspace = {
            "repository_id": 123,
            "repository": "example/configured",
            "branch": self.item.branch_name,
            "base_branch": "main",
            "base_revision": "c" * 40,
            "tree_sha": "4" * 40,
            "commit_sha": "5" * 40,
            **({"fork": dict(self.fork_identity)} if self.fork_identity else {}),
        }
        self.workspace_entry = self.write(
            "native_workspace",
            contract.workspace_record(
                context_id=str(self.context.pk),
                context_digest=self.context.digest,
                attempt=0,
                agent_intent_id=str(self.agent_intent.operation_id),
                workspace=self.workspace,
                source_digest=digest(self.changed),
                export_digest=digest(self.changed),
                requirements_digest=getattr(
                    self, "requirements_digest", self.profile.dependency_digest
                ),
            ),
        )

    def validation_session(self, profile):
        attempt_id = str(uuid4())
        context_hash = digest(
            canonical(
                {
                    "schema_version": 1,
                    "kind": "validation",
                    "tree_sha": self.workspace["tree_sha"],
                    "source_digest": digest(self.changed),
                    "validation_profile_digest": profile.digest,
                }
            )
        )
        operations = []
        for name, fixed in zip(profile.check_ids, profile.executor_profiles()):
            limits = {
                key: min(value, self.session.manifest["limits"][key])
                for key, value in fixed.limits.__dict__.items()
            }
            manifest = {
                "schema_version": 1,
                "run_id": str(self.run.pk),
                "operation_id": str(uuid5(UUID(attempt_id), name)),
                "profile_id": fixed.profile_id,
                "profile_digest": fixed.digest,
                "source_digest": digest(self.changed),
                "context_digest": context_hash,
                "phase": "validation",
                "limits": limits,
                "deadline": self.deadline,
                "network_hosts": [],
            }
            operations.append({"id": name, "manifest": manifest})
        return {
            "schema_version": 1,
            "run_id": str(self.run.pk),
            "attempt_id": attempt_id,
            "profile": profile.data(),
            "profile_digest": profile.digest,
            "tree_sha": self.workspace["tree_sha"],
            "source_digest": digest(self.changed),
            "operations": operations,
        }

    def prepare_validation_result(self):
        self.complete_agent()
        session = self.validation_session(self.profile)
        operations = session["operations"]
        self.validation_intent = self.write(
            "native_intent",
            contract.validation_intent(
                **self.common(),
                session=session,
                workspace_id=str(self.workspace_entry.operation_id),
            ),
        )
        self.intent_ids.append(str(self.validation_intent.operation_id))
        observed = [
            self.observed(entry["manifest"]["operation_id"], self.changed, self.changed)
            for entry in operations
        ]
        self.operations.extend(observed)
        value = {
            "schema_version": 1,
            "intent_id": str(self.validation_intent.operation_id),
            "run_id": str(self.run.pk),
            "tree_sha": self.workspace["tree_sha"],
            "source_digest": digest(self.changed),
            "profile": contract.profile_reference(self.profile),
            "checks": [
                {"id": entry["id"], "receipt": contract.receipt_summary(status)}
                for entry, status in zip(operations, observed)
            ],
            "state": "passed",
            "provenance": None,
        }
        return contract.validation_result(
            intent_id=str(self.validation_intent.operation_id),
            session=session,
            operations=observed,
            result={
                "state": "passed",
                "validation": contract.validation_evidence(value),
            },
        )

    def complete_validation(self):
        self.validation = self.write(
            "native_validation", self.prepare_validation_result()
        )

    def complete_delivery(self):
        self.complete_validation()
        self.record_delivery()

    def record_delivery(self):
        publication_id = str(uuid4())
        push = self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=publication_id,
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )
        self.intent_ids.append(str(push.operation_id))
        self.write(
            "native_delivery",
            contract.delivery_record(
                intent_ids=[str(push.operation_id)],
                workspace_id=str(self.workspace_entry.operation_id),
                publication_id=publication_id,
                workspace=self.workspace,
                pushed_sha=self.workspace["commit_sha"],
            ),
        )
        pr = self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=publication_id,
                stage="create_pr",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )
        self.intent_ids.append(str(pr.operation_id))
        self.pull = {
            "repository_id": 123,
            "number": 9,
            "url": "https://github.com/example/configured/pull/9",
            "base": "main",
            "head": self.item.branch_name,
            "head_sha": self.workspace["commit_sha"],
        }
        self.write(
            "native_delivery",
            contract.delivery_record(
                intent_ids=[str(push.operation_id), str(pr.operation_id)],
                workspace_id=str(self.workspace_entry.operation_id),
                publication_id=publication_id,
                workspace=self.workspace,
                pushed_sha=self.workspace["commit_sha"],
                pull_request=self.pull,
            ),
        )
        for intent, stage in ((push, "push"), (pr, "create_pr")):
            self.publications.append(
                {
                    "intent_id": str(intent.operation_id),
                    "publication_id": publication_id,
                    "stage": stage,
                    "state": "known_pr",
                    "pushed_sha": self.workspace["commit_sha"],
                    "pull_request": self.pull,
                }
            )
        self.evidence = {
            "schema_version": 2,
            "execution_kind": "native",
            "run_id": str(self.run.pk),
            "operation_id": str(uuid4()),
            "runner_id": self.runner.pk,
            "configuration_revision": self.run.configuration_revision,
            "policy_digest": self.run.configuration_snapshot["policy_digest"],
            "context": {"id": str(self.context.pk), "digest": self.context.digest},
            "runtime": {
                "image_digest": self.session.image_digest,
                "profile_id": self.session.manifest["profile_id"],
                "agent_version": VERSIONS["codex"],
                "session_id": "ses_provider-identity",
            },
            "workspace": self.workspace,
            "validation": contract.validation_evidence(self.validation.payload),
            "delivery": {
                "mode": "pull_request",
                "pushed_sha": self.workspace["commit_sha"],
                "pull_request": self.pull,
            },
        }

    def terminate(self):
        return self.write(
            "native_termination",
            contract.termination_record(
                intent_ids=self.intent_ids,
                operations=self.operations,
                local_processes={},
                publications=self.publications,
            ),
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ForkAuthorizationTests(NativeProtocolMixin, TestCase):
    fork_url = "https://github.com/Personal/Configured.git"
    fork_identity: dict[str, int | str] = {
        "repository": "personal/configured",
        "repository_id": 789,
        "owner_id": 987,
    }

    def grant(self, *, scope="run", purpose="repository"):
        return secret_document(
            {
                "scope": scope,
                "run_id": str(self.run.pk),
                "claim_token": str(self.claim),
                "purpose": purpose,
            },
            self.runner,
        )

    def move_fork(self, url="https://github.com/personal/replacement.git"):
        self.project.fork_url = url
        self.project.save(update_fields=["fork_url"])

    def test_first_context_pins_exact_identity_and_subsequent_claim_keeps_it(self):
        initial = copy.deepcopy(self.run.configuration_snapshot)
        self.assertEqual(
            initial["fork"],
            {
                **self.fork_identity,
                "repository": "Personal/Configured",
                "repository_id": None,
                "owner_id": None,
            },
        )
        self.grant()
        document = self.context_document()
        operation = uuid4()
        context = self.register_context(document, operation_id=operation)
        recovered = recover_claim(runner=self.runner, run_id=self.run.pk)
        self.assertEqual(recovered.configuration_snapshot, initial)
        self.assertEqual(
            self.register_context(document, operation_id=operation).pk, context.pk
        )
        self.project.refresh_from_db()
        self.assertEqual(
            self.project.github_fork_repository_id, self.fork_identity["repository_id"]
        )
        self.assertEqual(
            self.project.github_fork_owner_id, self.fork_identity["owner_id"]
        )
        self.grant()
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="failed",
            error_summary="Fixture ended before dispatch.",
        )
        next_item = enqueue_item(
            project=self.project, title="Follow-up", instructions="Use pinned fork"
        )
        next_run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        self.assertEqual(next_run.item_id, next_item.pk)
        self.assertEqual(
            next_run.configuration_snapshot["fork"],
            {**self.fork_identity, "repository": "Personal/Configured"},
        )

    def test_context_cannot_omit_or_substitute_the_claimed_fork(self):
        document = self.context_document()
        for fork in (None, {**self.fork_identity, "repository": "stranger/configured"}):
            with self.subTest(fork=fork):
                mismatched = copy.deepcopy(document)
                if fork is None:
                    del mismatched["repository"]["fork"]
                else:
                    mismatched["repository"]["fork"] = fork
                with self.assertRaisesMessage(RunConflict, "claimed GitHub fork"):
                    self.register_context(mismatched)
        self.project.refresh_from_db()
        self.assertIsNone(self.project.github_fork_repository_id)
        self.assertIsNone(self.project.github_fork_owner_id)
        self.assertFalse(self.run.contexts.exists())

    def test_pinned_fork_owner_cannot_be_replaced_by_another_context(self):
        document = self.context_document()
        self.register_context(document)
        document["repository"]["fork"]["owner_id"] += 1
        with self.assertRaisesMessage(
            RunConflict, "cannot replace its inspected GitHub fork"
        ):
            self.register_context(document, reason="Replace owner")

    def test_partial_current_pin_blocks_grants_and_first_context(self):
        document = self.context_document()
        Project.objects.filter(pk=self.project.pk).update(github_fork_repository_id=789)
        with self.assertRaisesMessage(RunConflict, "fork or its identity is invalid"):
            self.grant()
        with self.assertRaises(RunConflict):
            self.register_context(document)
        self.assertFalse(self.run.contexts.exists())

    def test_current_pin_change_blocks_grants_for_an_existing_context(self):
        self.prepare_context()
        Project.objects.filter(pk=self.project.pk).update(github_fork_owner_id=988)
        with self.assertRaisesMessage(
            RunConflict, "fork selection or identity changed"
        ):
            self.grant()

    def test_changing_away_and_back_blocks_an_unstarted_claim(self):
        self.move_fork("")
        self.move_fork(self.fork_url)
        with self.assertRaisesMessage(RunConflict, "GitHub fork changed"):
            self.grant()
        with patch("work_queue.github.repository_metadata") as read:
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 409)
        read.assert_not_called()

    def test_fork_change_during_provider_collection_cannot_commit_source(self):
        def read(*args):
            self.move_fork()
            return {
                "repository_id": 123,
                "owner_id": 456,
                "repository_url": self.project.repository_url,
                "default_branch": "main",
            }

        with patch("work_queue.github.repository_metadata", side_effect=read):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 409)
        before = self.run.source_snapshot
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, before)

    def test_fork_workspace_and_publication_intent_require_the_original_route(self):
        self.complete_validation()
        omitted = {key: value for key, value in self.workspace.items() if key != "fork"}
        substituted = {
            **self.workspace,
            "fork": {**self.fork_identity, "owner_id": 988},
        }
        for workspace in (omitted, substituted):
            with self.subTest(workspace=workspace):
                with self.assertRaisesMessage(RunConflict, "inspected GitHub fork"):
                    self.write(
                        "native_workspace",
                        {**self.workspace_entry.payload, "workspace": workspace},
                    )
                with self.assertRaisesMessage(RunConflict, "inspected commit"):
                    self.write(
                        "native_intent",
                        contract.delivery_intent(
                            **self.common(),
                            publication_id=str(uuid4()),
                            stage="push",
                            workspace_id=str(self.workspace_entry.operation_id),
                            workspace=workspace,
                        ),
                    )

    def test_changed_fork_blocks_writes_and_retains_original_read_only_reconciliation(
        self,
    ):
        self.complete_validation()
        publication_id = str(uuid4())
        push = self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=publication_id,
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )
        self.grant()
        self.move_fork()
        with self.assertRaisesMessage(RunConflict, "GitHub fork changed"):
            self.grant()
        self.assertEqual(
            self.grant(scope="reconciliation")["access_mode"],
            "reconciliation-read-only",
        )
        fact = contract.delivery_record(
            intent_ids=[str(push.operation_id)],
            workspace_id=str(self.workspace_entry.operation_id),
            publication_id=publication_id,
            workspace=self.workspace,
            pushed_sha=self.workspace["commit_sha"],
        )
        forged = copy.deepcopy(fact)
        del forged["workspace"]["fork"]
        with self.assertRaisesMessage(RunConflict, "owned workspace"):
            self.write("native_delivery", forged)
        fabricated_pull = {
            "repository_id": 123,
            "number": 9,
            "url": "https://github.com/example/configured/pull/9",
            "base": self.workspace["base_branch"],
            "head": self.workspace["branch"],
            "head_sha": self.workspace["commit_sha"],
        }
        with self.assertRaisesMessage(RunConflict, "exact owned delivery stages"):
            self.write("native_delivery", {**fact, "pull_request": fabricated_pull})
        operation = uuid4()
        self.write("native_delivery", fact, operation)
        recovered = recover_claim(runner=self.runner, run_id=self.run.pk)
        replay = self.write("native_delivery", fact, operation)
        self.assertEqual(recovered.evidence.get(kind="native_delivery").pk, replay.pk)
        self.assertEqual(replay.payload["workspace"]["fork"], self.fork_identity)
        type(self.github).objects.filter(pk=self.github.pk).update(
            revoked_at=timezone.now()
        )
        with self.assertRaisesMessage(ValidationError, "missing or revoked"):
            self.grant(scope="reconciliation")

    def test_same_id_credential_rotation_keeps_only_read_access_to_the_fork_publication(
        self,
    ):
        self.complete_validation()
        self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )
        original = self.grant()
        self.github.refresh_from_db()
        self.github.set_secret("rotated-fork-credential")
        self.github.save()
        with self.assertRaisesMessage(RunConflict, "Project access changed"):
            self.grant()

        request_cancellation(self.run.pk)
        response = self.grant(scope="reconciliation")
        self.assertEqual(response["access_mode"], "reconciliation-read-only")
        self.assertEqual(response["credential"]["id"], original["credential"]["id"])
        self.assertGreater(
            response["credential"]["version"], original["credential"]["version"]
        )
        self.assertEqual(response["material"]["secret"], "rotated-fork-credential")

        self.github.set_secret(self.source_read.get_secret()["secret"])
        self.github.save()
        with self.assertRaisesMessage(
            ValidationError, "duplicates another saved read credential"
        ):
            self.grant(scope="reconciliation")

    def test_invalid_schedule_still_permits_only_pinned_reconciliation_reads(self):
        self.complete_validation()
        self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )
        schedule = RunnerSchedule.objects.create(name="Invalid legacy schedule")
        RunnerSettings.objects.filter(pk=1).update(schedule_id=schedule.pk)
        RunnerSchedule.objects.filter(pk=schedule.pk).update(
            schedule_mode="windows",
            windows={"invalid": True},
        )
        with self.assertRaisesMessage(RunConflict, "invalid schedule"):
            self.grant()
        writer = self.grant(scope="reconciliation")
        self.assertEqual(writer["access_mode"], "reconciliation-read-only")
        self.assertEqual(writer["credential"]["id"], self.github.pk)
        source = self.grant(scope="reconciliation", purpose="issue")
        self.assertEqual(source["credential"]["id"], self.source_read.pk)
        self.assertEqual(source["access_mode"], "reconciliation-read-only")
        with self.assertRaises(ValidationError):
            self.grant(scope="reconciliation", purpose="implementation")
        self.source_read.set_secret("rotated-source-read")
        self.source_read.save()
        with self.assertRaisesMessage(ValidationError, "credential changed"):
            self.grant(scope="reconciliation", purpose="issue")
        Project.objects.filter(pk=self.project.pk).update(github_owner_id=999)
        with self.assertRaisesMessage(RunConflict, "Repository authority changed"):
            self.grant(scope="reconciliation")
        Project.objects.filter(pk=self.project.pk).update(github_owner_id=456)
        RunnerSettings.objects.filter(pk=1).update(execution_policy={"invalid": True})
        with self.assertRaisesMessage(
            RunConflict, "invalid schedule or execution policy"
        ):
            self.grant(scope="reconciliation")


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class SharedGitHubForkTests(NativeProtocolMixin, TestCase):
    fork_url = ForkAuthorizationTests.fork_url
    fork_identity = ForkAuthorizationTests.fork_identity

    def enqueue_native_task(self):
        saved = RunnerSettings.objects.get(pk=self.profile_id)
        saved.issue_credential = self.github
        saved.save(update_fields=["issue_credential"])
        self.source_read = self.github
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": self.github}
        )
        approve_test_project(self.project, saved, publish_prs=True)
        return super().enqueue_native_task()

    def test_registered_shared_connection_reconciles_the_original_fork_read_only(self):
        self.complete_validation()
        self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )

        def grant(scope, purpose):
            return secret_document(
                {
                    "scope": scope,
                    "run_id": str(self.run.pk),
                    "claim_token": str(self.claim),
                    "purpose": purpose,
                },
                self.runner,
            )

        original = grant("run", "repository")["credential"]
        self.github.refresh_from_db()
        self.github.set_secret("rotated-shared-credential")
        self.github.save()
        with self.assertRaisesMessage(RunConflict, "Project access changed"):
            grant("run", "repository")

        request_cancellation(self.run.pk)
        for purpose in ("issue", "repository"):
            with self.subTest(purpose=purpose):
                response = grant("reconciliation", purpose)
                self.assertEqual(response["credential"]["id"], original["id"])
                self.assertGreater(
                    response["credential"]["version"], original["version"]
                )
                self.assertEqual(response["access_mode"], "reconciliation-read-only")
                self.assertEqual(
                    response["material"]["secret"], "rotated-shared-credential"
                )

        self.project.publish_prs = False
        self.project.save(update_fields=["publish_prs"])
        with self.assertRaisesMessage(ValidationError, "The run credential changed"):
            grant("reconciliation", "repository")


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class NativeProtocolTests(NativeProtocolMixin, TestCase):
    def test_native_context_and_plan_need_no_approval_or_research(self):
        self.prepare_agent()
        self.assertEqual(self.run.configuration_snapshot["execution_kind"], "native")
        self.assertNotIn("issue_intake_required", self.run.configuration_snapshot)
        self.assertEqual(
            self.run.contexts.get().document["source"], self.run.source_snapshot
        )
        self.assertEqual(self.run.evidence.get().kind, "native_intent")

    def test_complete_receipt_chain_authorizes_only_exact_pr(self):
        self.complete_delivery()
        self.write("verified_delivery", self.evidence)
        detail = reverse("runner_plan_detail", args=[self.run.pk])
        self.assertContains(self.client.get(detail), "Completion reporting pending.")
        self.terminate()
        result = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="succeeded",
            result_url=self.pull["url"],
            outcome="delivered",
        )
        self.assertEqual(result.native_outcome, "delivered")
        self.assertEqual(result.state, "completed")
        response = self.client.get(detail)
        self.assertContains(response, "<summary>Pull request receipt</summary>")
        self.assertContains(response, "Delivered pull request")

    def test_compact_worker_receipts_authorize_the_complete_delivery_chain(self):
        self.worker_identity = {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "instance_id": str(uuid4()),
            "worker_boot": str(uuid4()),
            "binding_digest": "d" * 64,
        }
        self.complete_delivery()
        self.write("verified_delivery", self.evidence)
        self.terminate()
        result = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="succeeded",
            result_url=self.pull["url"],
            outcome="delivered",
        )
        self.assertEqual(result.state, "completed")
        receipt = result.evidence.get(kind="native_agent").payload["receipt"]
        self.assertEqual(receipt["execution_identity"], self.worker_identity)
        self.assertNotIn("container_id", receipt)

    def test_finish_keeps_ownership_until_all_resources_terminal(self):
        self.complete_agent()
        with self.assertRaisesMessage(RunConflict, "Confirm every"):
            finish_run(
                runner=self.runner,
                run_id=self.run.pk,
                claim_token=self.claim,
                status="failed",
                error_summary="Stopped",
            )
        self.run.refresh_from_db()
        self.assertEqual(self.run.active_slot, 1)

    def test_retry_after_intent_requests_cancel_and_retains_claim(self):
        self.prepare_agent()
        result = requeue_items(
            QueueItem.objects.filter(pk=self.item.pk), return_summary=True
        )
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(result, {"requeued": 0, "pending": 1, "held": 0})
        self.assertEqual(self.item.claim_token, self.claim)
        self.assertEqual(self.run.active_slot, 1)
        self.assertIsNotNone(self.run.retry_requested_at)

    def test_retry_without_dispatch_remains_immediate(self):
        self.assertEqual(requeue_items(QueueItem.objects.filter(pk=self.item.pk)), 1)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, "obsolete")

    def test_terminal_fact_after_cancel_allows_pending_retry_completion(self):
        self.complete_agent()
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        self.terminate()
        response = self.post(
            "runner_cancellation",
            {"claim_token": str(self.claim), "termination_confirmed": True},
        )
        self.assertEqual(response.status_code, 200, response.content)
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="failed",
            error_summary="Canceled",
            outcome="canceled",
        )
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "queued")
        self.assertIsNone(self.item.claim_token)

    def test_known_delivery_remains_held_after_cancel_retry(self):
        self.complete_delivery()
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        self.terminate()
        self.assertEqual(
            self.post(
                "runner_cancellation",
                {"claim_token": str(self.claim), "termination_confirmed": True},
            ).status_code,
            200,
        )
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="failed",
            error_summary="Canceled after publication",
            outcome="canceled",
        )
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "failed")
        self.assertEqual(self.item.result_url, self.pull["url"])
        self.assertEqual(
            requeue_items(
                QueueItem.objects.filter(pk=self.item.pk), return_summary=True
            )["held"],
            1,
        )

    def test_unknown_native_operation_cannot_confirm_cancellation(self):
        self.prepare_agent()
        request_cancellation(self.run.pk)
        response = self.post(
            "runner_cancellation",
            {"claim_token": str(self.claim), "termination_confirmed": True},
        )
        self.assertEqual(response.status_code, 409)
        self.run.refresh_from_db()
        self.assertIsNone(self.run.cancellation_confirmed_at)

    def test_new_intent_is_rejected_after_cancel(self):
        self.complete_agent()
        request_cancellation(self.run.pk)
        with self.assertRaises(RunConflict):
            self.write("native_intent", self.agent_intent.payload)

    def test_delivery_receipt_rejects_missing_required_check(self):
        self.complete_delivery()
        self.evidence["validation"]["checks"].pop()
        with self.assertRaises((ValidationError, RunConflict)):
            self.write("verified_delivery", self.evidence)

    def test_delivery_receipt_rejects_other_tree(self):
        self.complete_delivery()
        self.evidence["workspace"]["tree_sha"] = "9" * 40
        with self.assertRaises((ValidationError, RunConflict)):
            self.write("verified_delivery", self.evidence)

    def test_delivery_receipt_rejects_model_claimed_session(self):
        self.complete_delivery()
        self.evidence["runtime"]["session_id"] = "ses_forged"
        with self.assertRaisesMessage(RunConflict, "protected session"):
            self.write("verified_delivery", self.evidence)

    def test_delivery_receipt_rejects_other_profile(self):
        self.complete_delivery()
        self.evidence["validation"]["profile_digest"] = "9" * 64
        with self.assertRaises((ValidationError, RunConflict)):
            self.write("verified_delivery", self.evidence)

    def test_status_is_monotonic_and_does_not_spend_evidence_budget(self):
        fields = dict(runner=self.runner, run_id=self.run.pk, claim_token=self.claim)
        update_status(
            **fields,
            data={"sequence": 2, "stage": "implementation", "session_id": "ses_active"},
        )
        update_status(**fields, data={"sequence": 1, "stage": "waiting"})
        self.run.refresh_from_db()
        self.assertEqual(self.run.native_status["sequence"], 2)
        self.assertFalse(self.run.evidence.exists())
        with self.assertRaisesMessage(RunConflict, "different content"):
            update_status(**fields, data={"sequence": 2, "stage": "waiting"})

    def test_github_preflight_requires_grant_and_selected_project(self):
        fields = {
            "scope": "preflight",
            "backend": "github",
            "credential_id": self.github.pk,
            "project_id": self.project.pk,
        }
        with self.assertRaises(ValidationError):
            secret_document(fields, self.runner)
        RunnerPreflightGrant.objects.create(runner=self.runner, credential=self.github)
        self.assertEqual(
            secret_document(fields, self.runner)["access_mode"], "preflight-read-only"
        )
        fields["project_id"] = 99999
        with self.assertRaises(ValidationError):
            secret_document(fields, self.runner)

    def test_reconciliation_can_read_after_cancel_but_cannot_get_model_key(self):
        self.prepare_agent()
        request_cancellation(self.run.pk)
        fields = {
            "scope": "reconciliation",
            "run_id": str(self.run.pk),
            "claim_token": str(self.claim),
            "purpose": "repository",
        }
        self.assertEqual(
            secret_document(fields, self.runner)["access_mode"],
            "reconciliation-read-only",
        )
        fields["purpose"] = "implementation"
        with self.assertRaises(ValidationError):
            secret_document(fields, self.runner)
        self.project.review_prs = True
        self.project.fix_issues = False
        self.project.save(update_fields=["review_prs", "fix_issues"])
        fields["purpose"] = "repository"
        with self.assertRaisesMessage(
            ValidationError, "original registered publication"
        ):
            secret_document(fields, self.runner)

    def test_reconciliation_uses_the_verified_source_binding_when_claim_ids_are_missing(
        self,
    ):
        self.prepare_agent()
        self.run.refresh_from_db()
        original = self.run.configuration_snapshot
        self.assertEqual(self.run.source_snapshot["repository_owner_id"], 456)
        Run.objects.filter(pk=self.run.pk).update(
            configuration_snapshot={
                **original,
                "source_policy": {
                    **original["source_policy"],
                    "repository_id": None,
                    "owner_id": None,
                },
            }
        )
        fields = {
            "scope": "reconciliation",
            "run_id": str(self.run.pk),
            "claim_token": str(self.claim),
            "purpose": "repository",
        }
        self.assertEqual(
            secret_document(fields, self.runner)["access_mode"],
            "reconciliation-read-only",
        )
        Project.objects.filter(pk=self.project.pk).update(github_owner_id=None)
        with self.assertRaisesMessage(RunConflict, "Repository authority changed"):
            secret_document(fields, self.runner)

    def test_review_only_switch_can_reconcile_publication_with_its_original_token(self):
        self.complete_validation()
        self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=self.workspace,
            ),
        )
        fields = {
            "scope": "reconciliation",
            "run_id": str(self.run.pk),
            "claim_token": str(self.claim),
            "purpose": "repository",
        }
        self.project.review_prs = True
        self.project.fix_issues = False
        self.project.save(update_fields=["review_prs", "fix_issues"])
        result = secret_document(fields, self.runner)
        self.assertEqual(result["access_mode"], "reconciliation-read-only")
        self.assertEqual(result["material"]["secret"], "github-native-secret")
        self.github.refresh_from_db()
        self.github.set_secret("changed-github-native-secret")
        self.github.save()
        with self.assertRaisesMessage(ValidationError, "run credential changed"):
            secret_document(fields, self.runner)

    def test_retention_tombstones_source_but_keeps_terminal_receipt_metadata(self):
        self.complete_agent()
        self.terminate()
        completed = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="failed",
            error_summary="No delivery",
        )
        acknowledge(self.runner, self.run.pk, self.claim, completed.finish_digest)
        purge_run(self.run.pk, now=timezone.now() + timedelta(days=366))
        self.run.refresh_from_db()
        self.assertTrue(self.run.source_snapshot["purged"])
        self.assertFalse(self.run.contexts.exists())
        self.assertTrue(self.run.evidence.filter(kind="native_intent").exists())
        self.assertTrue(self.run.evidence.filter(kind="native_termination").exists())

    def test_candidates_avoid_paid_idle_probes(self):
        finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="failed",
        )
        other = Project.objects.create(
            name="Empty", repository_url="https://github.com/example/empty"
        )
        approve_test_project(other, RunnerSettings.objects.get(pk=1), publish_prs=True)
        self.assertEqual(
            [row["project_id"] for row in candidates(self.runner)["items"]], []
        )
        enqueue_item(project=other, title="Available work")
        self.assertEqual(
            [row["project_id"] for row in candidates(self.runner)["items"]], [other.pk]
        )
        RunnerSettings.objects.filter(pk=1).update(paused=True)
        self.assertEqual(
            [row["project_id"] for row in candidates(self.runner)["items"]], []
        )

    def test_continuation_is_not_an_initial_freshness_bypass(self):
        with self.assertRaisesMessage(ValidationError, "registered native intent"):
            refresh_issue_for_launch(
                item_id=self.item.pk,
                claim_token=self.claim,
                token="selected",
                runner=self.runner,
                run_id=self.run.pk,
                mode="continuation",
            )

    def test_stable_repository_id_allows_observed_rename_at_publication(self):
        self.complete_validation()
        Project.objects.filter(pk=self.project.pk).update(
            repository_url="https://github.com/new-owner/renamed.git"
        )
        self.project.refresh_from_db()
        renamed = dict(self.workspace, repository="new-owner/renamed")
        with self.assertRaisesMessage(RunConflict, "current canonical"):
            self.write(
                "native_intent",
                contract.delivery_intent(
                    **self.common(),
                    publication_id=str(uuid4()),
                    stage="push",
                    workspace_id=str(self.workspace_entry.operation_id),
                    workspace=self.workspace,
                ),
            )
        self.write(
            "native_intent",
            contract.delivery_intent(
                **self.common(),
                publication_id=str(uuid4()),
                stage="push",
                workspace_id=str(self.workspace_entry.operation_id),
                workspace=renamed,
            ),
        )

    def test_missing_publication_result_cannot_confirm_termination(self):
        self.complete_delivery()
        self.publications.pop()
        with self.assertRaisesMessage(RunConflict, "every publication"):
            self.terminate()

    def test_changed_credential_version_cannot_dispatch(self):
        self.prepare_context()
        type(self.backend).objects.filter(pk=self.backend.pk).update(secret_version=2)
        with self.assertRaisesMessage(RunConflict, "credential changed"):
            from .native_services import authorize

            authorize(self.run)

    def test_project_filter_is_narrow_and_empty_replay_stays_empty(self):
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        run_id = uuid4()
        empty = claim_run(
            runner=self.runner,
            run_id=run_id,
            settle_empty=True,
        )
        self.assertEqual(empty.state, "empty")
        replay = claim_run(
            runner=self.runner, run_id=run_id, project_ids=[self.project.pk]
        )
        self.assertEqual(replay.state, "empty")
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, "queued")

    def test_item_selector_rejects_boolean_id(self):
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        with self.assertRaises(ValidationError):
            claim_run(
                runner=self.runner,
                run_id=uuid4(),
                **{**claim_hints(self.runner), "item_id": True},
            )

    def github_source(self):
        from work_queue.services import import_issue
        from work_queue.test_selection import source_issue

        self.project.monitored = self.project.fix_issues = True
        self.project.enabled_at = timezone.now() - timedelta(days=1)
        self.project.save()
        self.item.source = "github"
        self.item.issue_number = 1
        self.item.github_repository_id = 123
        self.item.branch_name = "viberr/issue-1"
        self.item.issue_repository = self.project.repository_url
        self.item.save()
        fresh = source_issue(
            title=self.item.title, body=self.item.instructions, author_id=456
        )
        import_issue(project=self.project, repository_id=123, **fresh)
        self.item.refresh_from_db()
        snapshot = {
            "title": self.item.title,
            "body": self.item.instructions,
            "repository_id": 123,
            "issue_number": 1,
            "revision": fresh["revision"],
            "metadata": self.item.source_metadata,
        }
        self.item.source_snapshot = snapshot
        self.item.save(update_fields=["source_snapshot"])
        self.run.source_snapshot = snapshot
        self.run.save(update_fields=["source_snapshot"])
        return fresh

    def failed_import_during_native_attempt(self):
        from credentials.models import APISettings
        from work_queue.github import GitHubAPIError
        from work_queue.tasks import import_auto_issues

        fresh = self.github_source()
        with (
            patch("work_queue.github.read_issue", return_value=fresh),
            patch("work_queue.github.issue_comments", return_value=[]),
        ):
            self.prepare_agent()
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        APISettings.objects.update_or_create(
            pk=1, defaults={"github_credential": self.import_read}
        )
        with (
            patch("work_queue.tasks.repository_metadata", return_value=observation),
            patch(
                "work_queue.tasks.repository_issues",
                side_effect=GitHubAPIError("Temporary discovery failure"),
            ),
        ):
            result = import_auto_issues()
        self.assertEqual(result["failed"], 1)
        self.project.refresh_from_db()
        self.assertTrue(self.project.sync_error)
        return fresh, observation

    def test_issue_refresh_records_owner_transfer_without_loading_new_issue_source(
        self,
    ):
        self.github_source()
        before = copy.deepcopy(self.run.source_snapshot)
        repository = {
            "repository_id": 123,
            "owner_id": 789,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with (
            patch("work_queue.github.repository_metadata", return_value=repository),
            patch("work_queue.github.read_issue") as read_issue,
            patch("work_queue.github.issue_comments") as read_comments,
        ):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 409, response.content)
        read_issue.assert_not_called()
        read_comments.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 789)
        self.assertEqual(self.project.runner_approvals, {})
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, before)
        self.assertEqual(self.item.source_snapshot, before)

    def test_issue_refresh_records_owner_transfer_first_seen_after_source_collection(
        self,
    ):
        original_issue = self.github_source()
        before = copy.deepcopy(self.run.source_snapshot)
        repository = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with (
            patch(
                "work_queue.github.repository_metadata",
                side_effect=[repository, {**repository, "owner_id": 789}],
            ),
            patch("work_queue.github.read_issue", return_value=original_issue),
            patch(
                "work_queue.github.issue_comments",
                return_value=[{"body": "Unapplied comments"}],
            ),
        ):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertNotIn("source_snapshot", response.json())
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 789)
        self.assertEqual(self.project.runner_approvals, {})
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, before)
        self.assertEqual(self.item.source_snapshot, before)

    def test_active_fresh_source_survives_advisory_import_failure(self):
        fresh, observation = self.failed_import_during_native_attempt()
        frozen = copy.deepcopy(self.run.source_snapshot)
        advisory = self.project.sync_error
        with (
            patch("work_queue.github.repository_metadata", return_value=observation),
            patch("work_queue.github.read_issue", return_value=fresh) as read,
        ):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "continuation"},
            )
        self.assertEqual(response.status_code, 200, response.content)
        read.assert_called_once()
        self.assertEqual(response.json()["source_snapshot"], frozen)
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_error, advisory)
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, frozen)
        self.assertEqual(self.run.state, "active")

    def continuation_response(self, fresh, observation):
        with (
            patch("work_queue.github.repository_metadata", return_value=observation),
            patch("work_queue.github.read_issue", return_value=fresh),
        ):
            return self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "continuation"},
            )

    def test_failed_import_still_blocks_new_queued_selection(self):
        from work_queue.services import (
            claimable_items,
            import_issue,
            source_wait_reason,
        )
        from work_queue.test_selection import source_issue

        self.failed_import_during_native_attempt()
        fresh = source_issue(2, author_id=456)
        import_issue(project=self.project, repository_id=123, **fresh)
        queued = QueueItem.objects.select_related("project").get(issue_number=2)
        self.assertEqual(
            source_wait_reason(queued), "Waiting for successful GitHub reconciliation."
        )
        self.assertFalse(claimable_items().filter(pk=queued.pk).exists())
        self.assertEqual(
            [row["project_id"] for row in candidates(self.runner)["items"]], []
        )

    def test_active_source_health_does_not_excuse_closed_issue(self):
        fresh, observation = self.failed_import_during_native_attempt()
        response = self.continuation_response(dict(fresh, state="closed"), observation)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("Issue is closed", response.content.decode())

    def test_active_source_health_does_not_excuse_hold_label(self):
        fresh, observation = self.failed_import_during_native_attempt()
        response = self.continuation_response(
            dict(fresh, labels=["viberr:hold"]), observation
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("Issue is held", response.content.decode())

    def test_active_source_health_does_not_excuse_changed_body(self):
        fresh, observation = self.failed_import_during_native_attempt()
        response = self.continuation_response(
            dict(fresh, body="Changed material instructions"), observation
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("instructions changed", response.content.decode())
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot["body"], fresh["body"])

    def test_active_source_health_does_not_excuse_unpermitted_author(self):
        fresh, observation = self.failed_import_during_native_attempt()
        response = self.continuation_response(dict(fresh, author_id=789), observation)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("author is not permitted", response.content.decode())

    def test_active_source_health_still_requires_successful_fresh_provider_read(self):
        from work_queue.github import GitHubAPIError

        fresh, observation = self.failed_import_during_native_attempt()
        frozen = copy.deepcopy(self.run.source_snapshot)
        with (
            patch("work_queue.github.repository_metadata", return_value=observation),
            patch(
                "work_queue.github.read_issue",
                side_effect=GitHubAPIError("Unavailable"),
            ),
        ):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "continuation"},
            )
        self.assertEqual(response.status_code, 503, response.content)
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, frozen)
        self.assertEqual(self.run.state, "active")
        self.project.refresh_from_db()
        self.assertTrue(self.project.sync_error)

    def test_continuation_keeps_frozen_discussion_after_status_comment(self):
        fresh = self.github_source()
        comments = [{"id": 1, "body": "Frozen instructions"}]
        with (
            patch("work_queue.github.read_issue", return_value=fresh),
            patch("work_queue.github.issue_comments", return_value=comments),
        ):
            self.prepare_agent()
        frozen = copy.deepcopy(self.run.source_snapshot)
        changed = dict(fresh, revision="8" * 64, updated_at=timezone.now().isoformat())
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with (
            patch("work_queue.github.repository_metadata", return_value=observation),
            patch("work_queue.github.read_issue", return_value=changed),
            patch("work_queue.github.issue_comments") as read_comments,
        ):
            snapshot = refresh_issue_for_launch(
                item_id=self.item.pk,
                claim_token=self.claim,
                token="selected",
                runner=self.runner,
                run_id=self.run.pk,
                mode="continuation",
            )
        self.assertEqual(snapshot, frozen)
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, frozen)
        read_comments.assert_not_called()

    def test_continuation_rejects_material_instructions(self):
        fresh = self.github_source()
        with (
            patch("work_queue.github.read_issue", return_value=fresh),
            patch("work_queue.github.issue_comments", return_value=[]),
        ):
            self.prepare_agent()
        changed = dict(
            fresh,
            body="Different instructions",
            revision="8" * 64,
            updated_at=timezone.now().isoformat(),
        )
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with (
            patch("work_queue.github.repository_metadata", return_value=observation),
            patch("work_queue.github.read_issue", return_value=changed),
        ):
            with self.assertRaisesMessage(ValidationError, "instructions changed"):
                refresh_issue_for_launch(
                    item_id=self.item.pk,
                    claim_token=self.claim,
                    token="selected",
                    runner=self.runner,
                    run_id=self.run.pk,
                    mode="continuation",
                )
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot["body"], fresh["body"])

    def test_dependency_validation_requires_owned_source_and_runtime(self):
        from viberr_executor.validation_profile import PACKAGE_HOSTS
        from .native_services import validation_profile_binding

        self.changed = pack(
            {
                "requirements.txt": (0o644, b"example==2.0\n"),
                "file.py": (0o644, b"after\n"),
            }
        )
        self.requirements_digest = digest(b"example==2.0\n")
        self.complete_agent()
        build_id = str(uuid4())
        fixed = self.profile.setup_profile()
        limits = {
            key: min(value, self.session.manifest["limits"][key])
            for key, value in fixed.limits.__dict__.items()
        }
        request = {
            "schema_version": 1,
            "run_id": str(self.run.pk),
            "build_id": build_id,
            "source_digest": digest(self.changed),
            "setup_profile_id": fixed.profile_id,
            "validation_profile": self.profile.data(),
            "limits": limits,
            "deadline": self.deadline,
            "network_hosts": list(PACKAGE_HOSTS),
        }
        self.write(
            "native_intent",
            contract.dependency_intent(
                **self.common(),
                request=request,
                workspace_id=str(self.workspace_entry.operation_id),
            ),
        )
        derived = ValidationProfile(
            self.profile.image,
            self.profile.database_image,
            digest(b"example==2.0\n"),
        )
        workspace = dict(
            self.workspace_entry.payload, requirements_digest=derived.dependency_digest
        )
        proof = {
            "schema_version": 2,
            "build_id": build_id,
            "run_id": str(self.run.pk),
            "source_digest": digest(self.changed),
            "requirements_digest": derived.dependency_digest,
            "dependency_digest": "8" * 64,
            "parent_image": self.profile.image,
            "parent_profile_digest": self.profile.digest,
            "parent_runtime_binding": "e" * 64,
            "setup_operation_id": build_id,
            "setup_log_digest": "7" * 64,
            "artifact": {
                "schema_version": 1,
                "sha256": "8" * 64,
                "bytes": 10240,
                "files": 4,
                "requirements_digest": derived.dependency_digest,
            },
            "validation_profile_digest": derived.digest,
            "setup_instance_id": self.worker_identity["instance_id"],
            "setup_worker_boot": self.worker_identity["worker_boot"],
        }
        value = {"profile": contract.profile_reference(derived), "provenance": proof}
        self.assertEqual(
            validation_profile_binding(self.run, value, workspace, self.context),
            build_id,
        )
        proof["source_digest"] = "a" * 64
        with self.assertRaisesMessage(RunConflict, "owned source/runtime"):
            validation_profile_binding(self.run, value, workspace, self.context)

    def test_retention_preserves_newer_attempt_source(self):
        self.complete_agent()
        self.terminate()
        completed = finish_run(
            runner=self.runner,
            run_id=self.run.pk,
            claim_token=self.claim,
            status="failed",
            error_summary="Retry later",
        )
        acknowledge(self.runner, self.run.pk, self.claim, completed.finish_digest)
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        QueueItem.objects.filter(pk=self.item.pk).update(
            instructions="New explicit attempt"
        )
        newer = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        frozen = copy.deepcopy(newer.source_snapshot)
        purge_run(self.run.pk, now=timezone.now() + timedelta(days=366))
        newer.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(newer.source_snapshot, frozen)
        self.assertEqual(self.item.source_snapshot, frozen)
        self.assertEqual(frozen["body"], "New explicit attempt")


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class NativeProtocolConcurrencyTests(NativeProtocolMixin, TransactionTestCase):
    def test_import_can_supersede_inflight_source_read_without_mutating_run(self):
        from work_queue.services import (
            accept_repository_observation,
            repository_authority_state,
        )

        started, imported = Event(), Event()
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }

        def importer():
            try:
                self.assertTrue(started.wait(5))
                current = Project.objects.get(pk=self.project.pk)
                accept_repository_observation(
                    project=current,
                    repository=observation,
                    expected=repository_authority_state(current),
                )
            finally:
                connections.close_all()
                imported.set()

        def provider(*args, **kwargs):
            started.set()
            self.assertTrue(imported.wait(5))
            return observation

        original = copy.deepcopy(self.run.source_snapshot)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(importer)
            with patch("work_queue.github.repository_metadata", side_effect=provider):
                response = self.post(
                    "runner_refresh_source",
                    {"claim_token": str(self.claim), "mode": "initial"},
                )
            future.result(timeout=10)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "source_observation_superseded")
        self.run.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, original)
        self.assertEqual(self.run.state, "active")
        self.assertEqual(self.project.github_authority_version, 1)
        self.assertFalse(self.run.evidence.exists())

    def parallel(self, first, second):
        barrier = Barrier(2)

        def call(operation):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout = '5s'")
                barrier.wait(timeout=5)
                return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(call, operation) for operation in (first, second)]
            return [future.result(timeout=10) for future in futures]

    def upload(self, payload, operation_id):
        client = Client(
            HTTP_AUTHORIZATION="Bearer " + self.runner_token,
            HTTP_X_VIBERR_CONTROLLER_SECRET=CONTROLLER_SECRET,
        )
        response = client.post(
            reverse("runner_artifact", args=[self.run.pk]),
            json.dumps(
                {
                    "claim_token": str(self.claim),
                    "operation_id": str(operation_id),
                    "kind": "native_intent",
                    "data": payload,
                }
            ),
            content_type="application/json",
        )
        return response.status_code

    def test_concurrent_duplicate_native_intent_is_single_dispatch_identity(self):
        self.prepare_agent()
        payload = self.agent_intent.payload
        identity = self.agent_intent.operation_id
        responses = self.parallel(
            lambda: self.upload(payload, identity),
            lambda: self.upload(payload, identity),
        )
        self.assertEqual(responses, [200, 200])
        self.assertEqual(self.run.evidence.filter(kind="native_intent").count(), 1)

    def test_retry_racing_intent_preserves_one_owner_or_fences_dispatch(self):
        self.prepare_agent()
        payload = self.agent_intent.payload
        identity = self.agent_intent.operation_id
        self.agent_intent.delete()
        responses = self.parallel(
            lambda: self.upload(payload, identity),
            lambda: requeue_items(QueueItem.objects.filter(pk=self.item.pk)),
        )
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        if responses[0] == 200:
            self.assertEqual(self.run.state, "active")
            self.assertEqual(self.run.active_slot, 1)
            self.assertEqual(self.item.claim_token, self.claim)
            self.assertIsNotNone(self.run.retry_requested_at)
        else:
            self.assertEqual(responses[0], 409)
            self.assertEqual(self.run.state, "obsolete")
            self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())

    def test_cancel_racing_intent_never_releases_claim(self):
        self.prepare_agent()
        payload = self.agent_intent.payload
        identity = self.agent_intent.operation_id
        self.agent_intent.delete()
        responses = self.parallel(
            lambda: self.upload(payload, identity),
            lambda: request_cancellation(self.run.pk),
        )
        self.assertIn(responses[0], [200, 409])
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.active_slot, 1)
        self.assertEqual(self.item.claim_token, self.claim)
        self.assertIsNotNone(self.run.cancellation_requested_at)

    def test_changed_controller_proof_rejects_native_intent(self):
        self.prepare_agent()
        payload = self.agent_intent.payload
        self.agent_intent.delete()
        RunnerIdentity.objects.filter(pk=self.runner.pk).update(
            controller_digest=token_digest("other-proof")
        )
        self.assertEqual(self.upload(payload, uuid4()), 409)
        self.assertFalse(self.run.evidence.filter(kind="native_intent").exists())

    def test_controller_proof_change_serializes_with_dispatch(self):
        from django.db import transaction
        from .services import lock_controller

        self.prepare_agent()
        payload = self.agent_intent.payload
        self.agent_intent.delete()

        def rotate():
            with transaction.atomic():
                lock_controller()
                return RunnerIdentity.objects.filter(pk=self.runner.pk).update(
                    controller_digest=token_digest("new-volume-proof")
                )

        responses = self.parallel(lambda: self.upload(payload, uuid4()), rotate)
        self.assertIn(responses[0], [200, 409])
        self.run.refresh_from_db()
        self.assertEqual(self.run.active_slot, 1)
        self.assertEqual(
            self.run.evidence.filter(kind="native_intent").count(),
            int(responses[0] == 200),
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class UnittestRecipeProtocolTests(NativeProtocolMixin, TestCase):
    project_checks = STDLIB_PROFILE_ID

    def setUp(self):
        super().setUp()
        tests = (
            b"import unittest\n\n"
            b"class TestExample(unittest.TestCase):\n"
            b"    def test_value(self):\n"
            b"        from example import VALUE\n"
            b"        self.assertEqual(VALUE, 42)\n"
        )
        self.original = pack(
            {
                "src/example.py": (0o644, b"VALUE = 43\n"),
                "tests/test_example.py": (0o644, tests),
            }
        )
        self.changed = pack(
            {
                "src/example.py": (0o644, b"VALUE = 42\n"),
                "tests/test_example.py": (0o644, tests),
            }
        )

    def artifact(self, kind, data):
        return self.post(
            "runner_artifact",
            {
                "operation_id": str(uuid4()),
                "claim_token": str(self.claim),
                "kind": kind,
                "data": data,
            },
        )

    def publication_intent(self, workspace_id):
        return contract.delivery_intent(
            **self.common(),
            publication_id=str(uuid4()),
            stage="push",
            workspace_id=workspace_id,
            workspace=self.workspace,
        )

    def test_context_cannot_substitute_default_recipe(self):
        with self.assertRaisesMessage(RunConflict, "different validation recipe"):
            self.prepare_context(validation_profile=self.parent_profile)

    def test_validation_cannot_substitute_default_recipe_or_add_dependency_proof(self):
        self.complete_agent()
        selected = self.validation_session(self.profile)
        alternate = self.validation_session(self.parent_profile)
        alternate_intent = contract.validation_intent(
            **self.common(),
            session=alternate,
            workspace_id=str(self.workspace_entry.operation_id),
        )
        response = self.artifact("native_intent", alternate_intent)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("recipe frozen", response.json()["error"])
        forged = contract.validation_intent(
            **self.common(),
            session=selected,
            workspace_id=str(self.workspace_entry.operation_id),
        )
        forged["data"]["provenance"] = {"build_id": str(uuid4())}
        response = self.artifact("native_intent", forged)
        self.assertEqual(response.status_code, 400, response.content)

    def test_only_complete_bound_unittest_receipt_authorizes_publication(self):
        passed = self.prepare_validation_result()
        workspace_id = str(self.workspace_entry.operation_id)
        response = self.artifact("native_intent", self.publication_intent(workspace_id))
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("Independent validation must pass", response.json()["error"])

        response = self.artifact("native_validation", {**passed, "checks": []})
        self.assertEqual(response.status_code, 400, response.content)

        stale = copy.deepcopy(passed)
        stale["checks"][0]["receipt"]["execution_identity"]["binding_digest"] = "8" * 64
        response = self.artifact("native_validation", stale)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(self.run.evidence.filter(kind="native_validation").exists())

        response = self.artifact("native_validation", passed)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([check["id"] for check in passed["checks"]], ["unittest"])
        response = self.artifact("native_intent", self.publication_intent(workspace_id))
        self.assertEqual(response.status_code, 200, response.content)

    def test_passing_receipt_cannot_be_reused_for_a_new_workspace_record(self):
        self.complete_validation()
        inspection = self.write("native_workspace", self.workspace_entry.payload)
        response = self.artifact(
            "native_intent", self.publication_intent(str(inspection.operation_id))
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn(
            "differs from the inspected workspace/context", response.json()["error"]
        )

    def test_switching_checks_after_claim_blocks_publication_under_old_policy(self):
        self.complete_validation()
        original = copy.deepcopy(self.validation.payload)
        self.project.validation_profile = self.parent_profile.profile_id
        self.project.save(update_fields=["validation_profile"])

        response = self.artifact(
            "native_intent",
            self.publication_intent(str(self.workspace_entry.operation_id)),
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("execution policy changed", response.json()["error"])
        self.validation.refresh_from_db()
        self.assertEqual(self.validation.payload, original)
        self.run.refresh_from_db()
        self.assertEqual(
            self.run.configuration_snapshot["execution_policy"]["validation_profile"],
            STDLIB_PROFILE_ID,
        )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class NativeTerminationHTTPTests(NativeProtocolMixin, TestCase):
    def termination_artifact(self, children):
        return {
            "claim_token": str(self.claim),
            "operation_id": str(uuid4()),
            "kind": "native_termination",
            "data": contract.termination_record(
                intent_ids=self.intent_ids,
                operations=self.operations,
                local_processes=stopped_local_children(children),
                publications=self.publications,
            ),
        }

    def post_artifact_bytes(self, body):
        return self.client.post(
            reverse("runner_artifact", args=[self.run.pk]),
            body,
            content_type="application/json",
        )

    def test_large_proof_with_full_worker_operation_capacity_releases_claim(self):
        self.complete_agent()
        # Seed the other registered operations so the test exercises settlement
        # with the full intent inventory without running additional agents.
        intents = []
        for _ in range(MAX_BATCHED_RUN_OPERATIONS - 1):
            value = self.ordinary_intent()
            intent_id = uuid4()
            operation_id = value["data"]["session"]["manifest"]["operation_id"]
            intents.append(
                RunEvidence(
                    run=self.run,
                    operation_id=intent_id,
                    kind="native_intent",
                    payload=value,
                )
            )
            self.intent_ids.append(str(intent_id))
            self.operations.append(
                self.observed(operation_id, self.original, self.changed)
            )
        RunEvidence.objects.bulk_create(intents)
        upload = self.termination_artifact(240)
        self.assertEqual(len(upload["data"]["operations"]), 45)
        self.assertGreater(len(contract.canonical(upload["data"])), MAX_EVIDENCE_BYTES)

        altered = copy.deepcopy(upload)
        known = contract.intent_operations(self.agent_intent.payload)[0]
        receipt = next(
            entry
            for entry in altered["data"]["operations"]
            if entry["operation_id"] == known
        )
        receipt["receipt_digest"] = "a" * 64
        response = self.post("runner_artifact", altered)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("changed a protected result", response.json()["error"])

        response = self.post("runner_artifact", upload)
        self.assertEqual(response.status_code, 200, response.content[:256])
        self.assertEqual(response.json()["evidence"]["data"], upload["data"])
        compact = contract.canonical(upload)
        self.assertGreater(len(compact), MAX_EVIDENCE_BYTES)
        replayed = self.post_artifact_bytes(compact)
        self.assertEqual(replayed.status_code, 200, replayed.content[:256])
        self.assertEqual(replayed.json(), response.json())
        altered = copy.deepcopy(upload)
        altered["data"]["local_processes"][0]["returncode"] = -15
        rejected_replay = self.post("runner_artifact", altered)
        self.assertEqual(
            rejected_replay.status_code, 409, rejected_replay.content[:256]
        )
        self.assertEqual(self.run.evidence.filter(kind="native_termination").count(), 1)

        finished = self.post(
            "runner_finish",
            {
                "claim_token": str(self.claim),
                "status": "failed",
                "outcome": "no_change",
                "error_summary": "No changes needed.",
            },
        )
        self.assertEqual(finished.status_code, 200, finished.content[:256])
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.COMPLETED)
        self.assertIsNone(self.run.active_slot)
        self.assertEqual(self.item.status, QueueItem.Status.FAILED)
        self.assertEqual(
            self.client.get(reverse("runner_active")).json(),
            {"run": None, "item": None},
        )

    def test_large_proof_rejects_invalid_children(self):
        baseline = self.termination_artifact(500)
        duplicate_id = baseline["data"]["local_processes"][1]["operation_id"]
        for update, expected in (
            ({"status": "running"}, "unconfirmed"),
            ({"operation_id": duplicate_id}, "unique"),
            ({"boot_id": "invalid"}, "UUIDs"),
            ({"pid": 0}, "positive integers"),
            ({"returncode": 10**300}, "byte limit"),
            ({"extra": "x"}, "unknown fields"),
        ):
            with self.subTest(expected=expected):
                upload = copy.deepcopy(baseline)
                upload["data"]["local_processes"][0].update(update)
                self.assertGreater(len(contract.canonical(upload)), MAX_EVIDENCE_BYTES)
                response = self.post("runner_artifact", upload)
                self.assertEqual(response.status_code, 400)
                self.assertIn(expected, response.json()["errors"]["native"][0])
        self.assertFalse(self.run.evidence.exists())

    def test_large_proof_rejects_non_list_bytes(self):
        upload = self.termination_artifact(500)
        standard = json.dumps(upload).encode()
        oversized_core = dict(upload, claim_token="x" * MAX_EVIDENCE_BYTES)
        arbitrary_kind = dict(upload, kind="diagnostic")
        for body, expected in (
            (b" " + standard, "standard or compact"),
            (b'{"kind":"diagnostic",' + standard[1:], "standard or compact"),
            (
                contract.canonical(oversized_core),
                "Termination evidence exceeds its byte limit",
            ),
            (contract.canonical(arbitrary_kind), "Use at most 65536 bytes"),
        ):
            with self.subTest(expected=expected):
                response = self.post_artifact_bytes(body)
                self.assertEqual(response.status_code, 400)
                self.assertIn(expected, response.json()["errors"]["body"][0])
        self.assertFalse(self.run.evidence.exists())

    def test_small_proof_still_accepts_indented_json(self):
        upload = self.termination_artifact(1)
        response = self.post_artifact_bytes(json.dumps(upload, indent=2).encode())
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["evidence"]["data"], upload["data"])

    def test_large_proof_enforces_exact_wire_list_byte_limit(self):
        upload = self.termination_artifact(contract.MAX_TERMINATION_LOCAL_PROCESSES)
        children = upload["data"]["local_processes"]
        limit = contract.MAX_TERMINATION_LOCAL_LIST_BYTES
        remaining = limit - len(json.dumps(children).encode())
        for child in children:
            if not remaining:
                break
            available = contract.MAX_TERMINATION_LOCAL_PROCESS_BYTES - len(
                contract.canonical(child)
            )
            digits = min(available, remaining)
            child["returncode"] = 10**digits
            remaining -= digits
        self.assertEqual(len(json.dumps(children).encode()), limit)
        response = self.post("runner_artifact", upload)
        self.assertEqual(response.status_code, 200, response.content[:256])

        children[-1]["returncode"] = 10
        self.assertEqual(len(json.dumps(children).encode()), limit + 1)
        response = self.post("runner_artifact", dict(upload, operation_id=str(uuid4())))
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "Termination evidence exceeds its byte limit",
            response.json()["errors"]["body"][0],
        )
        self.assertEqual(self.run.evidence.filter(kind="native_termination").count(), 1)

    def test_artifact_above_absolute_limit_is_rejected_before_parse(self):
        limit = MAX_EVIDENCE_BYTES + contract.MAX_TERMINATION_LOCAL_LIST_BYTES
        with patch(
            "runner_control.api.read_body",
            side_effect=AssertionError("Unexpected JSON parse"),
        ):
            response = self.post_artifact_bytes(b" " * (limit + 1))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(), {"errors": {"body": [f"Use at most {limit} bytes."]}}
        )

    def test_large_proof_cannot_be_saved_under_a_redacted_kind(self):
        self.github.set_secret("termination")
        type(self.github).objects.filter(pk=self.github.pk).update(
            encrypted_payload=self.github.encrypted_payload
        )
        response = self.post("runner_artifact", self.termination_artifact(500))
        self.assertEqual(response.status_code, 409, response.content[:256])
        self.assertIn("evidence kind conflicts", response.json()["error"])
        self.assertFalse(self.run.evidence.exists())


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class NativeHTTPTests(NativeProtocolMixin, TestCase):
    def assert_source_response_rechecks_owner(self, mode=None):
        from work_queue.services import (
            accept_repository_observation,
            refresh_issue_for_launch,
            repository_authority_state,
        )

        original = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }

        def transfer_after_refresh(**kwargs):
            snapshot = refresh_issue_for_launch(**kwargs)
            current = Project.objects.get(pk=self.project.pk)
            accept_repository_observation(
                project=current,
                repository={**original, "owner_id": 789},
                expected=repository_authority_state(current),
            )
            return snapshot

        data = {"claim_token": str(self.claim)}
        if mode is not None:
            data["mode"] = mode
        with (
            patch("work_queue.github.repository_metadata", return_value=original),
            patch(
                "runner_control.source_api.refresh_issue_for_launch",
                side_effect=transfer_after_refresh,
            ),
        ):
            response = self.post("runner_refresh_source", data)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(
            response.json(),
            {"error": "Repository authority changed after source refresh."},
        )
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 789)
        self.assertEqual(self.project.runner_approvals, {})

    def test_native_source_response_rechecks_owner_after_refresh(self):
        self.assert_source_response_rechecks_owner(mode="initial")

    def test_legacy_source_response_rechecks_owner_after_refresh(self):
        self.assert_source_response_rechecks_owner()

    def test_manual_refresh_records_owner_transfer_before_returning_conflict(self):
        self.assertFalse(self.project.monitored)
        before = copy.deepcopy(self.run.source_snapshot)
        repository = {
            "repository_id": 123,
            "owner_id": 789,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with patch("work_queue.github.repository_metadata", return_value=repository):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertNotIn("source_snapshot", response.json())
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 789)
        self.assertEqual(self.project.runner_approvals, {})
        self.run.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, before)
        self.assertEqual(self.item.source_snapshot, before)
        denied = self.client.post(
            reverse("runner_selected_secret"),
            {
                "scope": "run",
                "run_id": str(self.run.pk),
                "claim_token": str(self.claim),
                "purpose": "implementation",
            },
            content_type="application/json",
        )
        self.assertEqual(denied.status_code, 409, denied.content)

    def test_changed_owner_is_not_a_retryable_source_observation(self):
        from work_queue.services import (
            accept_repository_observation,
            repository_authority_state,
        )

        old = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }

        def newer_owner(*args, **kwargs):
            current = Project.objects.get(pk=self.project.pk)
            accept_repository_observation(
                project=current,
                repository={**old, "owner_id": 789},
                expected=repository_authority_state(current),
            )
            return old

        with patch("work_queue.github.repository_metadata", side_effect=newer_owner):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("Project access changed", response.json()["error"])
        self.assertNotIn("code", response.json())
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 789)

    def test_identical_import_observation_requests_fresh_source_collection(self):
        from work_queue.services import (
            accept_repository_observation,
            repository_authority_state,
        )

        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }

        def newer_import(*args, **kwargs):
            current = Project.objects.get(pk=self.project.pk)
            accept_repository_observation(
                project=current,
                repository=observation,
                expected=repository_authority_state(current),
            )
            return observation

        original_source = copy.deepcopy(self.run.source_snapshot)
        with patch("work_queue.github.repository_metadata", side_effect=newer_import):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "source_observation_superseded")
        self.run.refresh_from_db()
        self.assertEqual(self.run.source_snapshot, original_source)
        self.assertEqual(self.run.state, "active")
        self.assertFalse(self.run.evidence.exists())
        with patch("work_queue.github.repository_metadata", return_value=observation):
            fresh = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(fresh.status_code, 200, fresh.content)

    def test_native_initial_source_http_observes_manual_repository(self):
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with patch("work_queue.github.repository_metadata", return_value=observation):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "initial"},
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["eligible"])
        self.assertEqual(response.json()["repository"]["repository_id"], 123)

    def test_source_rejects_structured_mode(self):
        response = self.post(
            "runner_refresh_source", {"claim_token": str(self.claim), "mode": []}
        )
        self.assertEqual(response.status_code, 400)

    def test_status_http_updates_without_immutable_artifact(self):
        response = self.post(
            "runner_native_status",
            {
                "claim_token": str(self.claim),
                "sequence": 1,
                "stage": "implementation",
                "session_id": "ses_active",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["run"]["native_status"]["session_id"], "ses_active"
        )
        self.assertFalse(self.run.evidence.exists())

    def test_source_checkpoint_enforces_current_pause(self):
        self.prepare_agent()
        RunnerSettings.objects.filter(pk=1).update(paused=True)
        observation = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        with patch("work_queue.github.repository_metadata", return_value=observation):
            response = self.post(
                "runner_refresh_source",
                {"claim_token": str(self.claim), "mode": "continuation"},
            )
        self.assertEqual(response.status_code, 409, response.content)

    def test_malformed_native_artifact_returns_validation_error(self):
        response = self.post(
            "runner_artifact",
            {
                "claim_token": str(self.claim),
                "operation_id": str(uuid4()),
                "kind": "native_intent",
                "data": {"schema_version": 1},
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_stale_run_retry_cannot_cancel_newer_attempt(self):
        previous = self.run.pk
        requeue_items(QueueItem.objects.filter(pk=self.item.pk))
        newer = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner),
        )
        response = self.client.post(reverse("runner_operator_retry", args=[previous]))
        self.assertEqual(response.status_code, 409)
        newer.refresh_from_db()
        self.assertIsNone(newer.cancellation_requested_at)
        self.assertEqual(newer.active_slot, 1)

    def test_native_status_presentation_redacts_selected_material(self):
        from .plan_presentation import present_run

        self.run.native_status = {"detail": "github-native-secret"}
        self.run.save(update_fields=["native_status"])
        self.assertEqual(present_run(self.run).native_status["detail"], "[redacted]")

    def test_unavailable_redaction_hides_native_status_as_empty_mapping(self):
        from .plan_presentation import present_run

        self.run.native_status = {"detail": "Untrusted historical status"}
        type(self.backend).objects.filter(pk=self.backend.pk).update(
            encrypted_payload="invalid-payload"
        )
        self.assertEqual(present_run(self.run).native_status, {})
