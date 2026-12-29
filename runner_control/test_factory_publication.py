from copy import deepcopy
from unittest.mock import patch
from uuid import UUID, uuid4

from django.test import TestCase, override_settings

from credentials.test_models import TEST_KEY
from projects.models import Project
from viberr_runner import native_contract as contract
from viberr_runner.test_factory_delivery import review_chain
from viberr_runner.factory_routing import default_configuration, route
from viberr_runner.native_contract import digest

from .factory_delivery import validate_factory_workspace
from .factory_models import FactoryArtifact
from .models import Run
from .plan_models import PlanVersion
from .secrets import secret_document
from .services import RunConflict
from .settings_models import RunnerSettings
from .test_native_protocol import NativeProtocolMixin


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class ServerFactoryPublicationTests(NativeProtocolMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.complete_delivery()
        self.run.refresh_from_db()
        self.configuration = {**default_configuration(), "enabled": True}
        snapshot = deepcopy(self.run.configuration_snapshot)
        snapshot["effective"]["factory"] = self.configuration
        Run.objects.filter(pk=self.run.pk).update(configuration_snapshot=snapshot)
        self.run.refresh_from_db()
        self.intake = {"verdict": "accept", "risk": "low", "surfaces": []}
        self.save_document({"role": "intake", "round": 1, "payload": self.intake})
        specification = self.save_document(
            {
                "role": "specification",
                "round": 1,
                "context_id": str(self.context.pk),
                "payload": {
                    "criteria": [
                        {"id": "criterion-1", "description": "Implement useful work"}
                    ]
                },
            }
        )
        previous = self.run.plans.last()
        document = {
            **previous.document,
            "factory_specification_id": str(specification.pk),
            "factory_specification_digest": specification.digest,
        }
        self.plan = PlanVersion.objects.create(
            run=self.run,
            context=self.context,
            version=2,
            supersedes=previous,
            operation_id=uuid4(),
            document=document,
            digest=digest(document),
            reason="Bound publication fixture",
        )
        Run.objects.filter(pk=self.run.pk).update(plan_reference=str(self.plan.pk))
        self.run.refresh_from_db()
        records, _ = review_chain()
        source = self.run.evidence.get(kind="native_workspace")
        source.payload["factory_paths"] = ["file.py"]
        source.payload["factory_visual_paths"] = {}
        source.save(update_fields=["payload"])
        self.source = source
        binding = {
            "run_id": str(self.run.pk),
            "context_id": str(self.context.pk),
            "context_digest": self.context.digest,
            "specification_id": str(self.plan.pk),
            "specification_digest": self.plan.digest,
            "source_digest": source.payload["source_digest"],
            "tree_sha": self.workspace["tree_sha"],
            "base_sha": self.workspace["base_revision"],
            "head_sha": self.workspace["commit_sha"],
            "configuration_digest": digest(snapshot),
        }
        validation = self.run.evidence.get(kind="native_validation")
        records[1]["document"]["payload"]["validation_id"] = str(
            validation.operation_id
        )
        records[2]["document"]["payload"] = route(
            self.configuration, self.intake, ["file.py"]
        )
        self.records = []
        for entry in records:
            entry["document"].update(binding)
            saved = self.save_document(
                entry["document"], identity=entry["id"], specification=self.plan
            )
            self.records.append(saved)

    def save_document(self, document, identity=None, specification=None):
        document = {"context_id": str(self.context.pk), **document}
        return FactoryArtifact.objects.create(
            id=UUID(identity) if identity else uuid4(),
            run=self.run,
            context=self.context,
            specification=specification,
            sequence=self.run.factory_artifacts.count() + 1,
            role=document["role"],
            round=document["round"],
            operation_id=uuid4(),
            document=document,
            digest=digest(document),
            reason="Saved immutable prerequisite fixture",
        )

    def check(self):
        return validate_factory_workspace(self.run, self.workspace, self.context)

    def test_server_accepts_saved_chain_with_real_independent_check_reference(self):
        self.assertEqual(self.check()["decision_id"], str(self.records[-1].pk))

    def test_server_rejects_checks_that_only_declare_success(self):
        document = deepcopy(self.records[1].document)
        document["payload"]["validation_id"] = str(uuid4())
        self.replace_fixture(self.records[1], document)
        with self.assertRaisesMessage(RunConflict, "independent validation receipt"):
            self.check()

    def test_later_failed_validation_cannot_reuse_older_passing_checks(self):
        validation = self.run.evidence.get(kind="native_validation")
        self.run.evidence.create(
            operation_id=uuid4(),
            kind="native_validation",
            payload={**validation.payload, "state": "failed"},
        )
        with self.assertRaisesMessage(RunConflict, "independent validation receipt"):
            self.check()

    def replace_fixture(self, saved, document):
        from django.db import models

        models.QuerySet.update(
            FactoryArtifact.objects.filter(pk=saved.pk),
            document=document,
            digest=digest(document),
        )

    def test_server_recomputes_security_routes_from_attested_paths(self):
        self.source.payload["factory_paths"] = ["credentials/token.py"]
        self.source.save(update_fields=["payload"])
        with self.assertRaisesMessage(
            RunConflict, "trusted configuration and inspected paths"
        ):
            self.check()

    def test_server_cannot_publish_without_trusted_path_inventory(self):
        self.source.payload.pop("factory_paths")
        self.source.save(update_fields=["payload"])
        with self.assertRaisesMessage(RunConflict, "attested changed-path inventory"):
            self.check()

    def test_server_rejects_path_attestation_from_another_context(self):
        self.source.payload["context_id"] = str(uuid4())
        self.source.save(update_fields=["payload"])
        with self.assertRaises(RunConflict):
            self.check()

    def test_server_rejects_candidate_from_previous_specification(self):
        current = self.run.plans.first()
        Run.objects.filter(pk=self.run.pk).update(plan_reference=str(current.pk))
        self.run.refresh_from_db()
        with self.assertRaises(RunConflict):
            self.check()

    def test_server_rejects_review_with_unresolved_findings(self):
        document = deepcopy(self.records[-2].document)
        document["payload"]["findings"] = [{"id": "finding-1"}]
        self.replace_fixture(self.records[-2], document)
        with self.assertRaises(RunConflict):
            self.check()


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY)
class PublicationSourceFenceTests(NativeProtocolMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.complete_validation()
        self.repository = {
            "repository_id": 123,
            "owner_id": 456,
            "repository_url": self.project.repository_url,
            "default_branch": "main",
        }
        self.intent = contract.delivery_intent(
            **self.common(),
            publication_id=str(uuid4()),
            stage="push",
            workspace_id=str(self.workspace_entry.operation_id),
            workspace=self.workspace,
        )

    def saved_pull(self, *, closed=False, run=None):
        run = run or Run.objects.create(
            runner=self.runner,
            item=self.item,
            state=Run.State.COMPLETED,
            configuration_snapshot=self.run.configuration_snapshot,
        )
        number = 42
        run.evidence.create(
            operation_id=uuid4(),
            kind="native_delivery",
            payload={
                "workspace": self.workspace,
                "publication_id": self.intent["data"]["publication_id"],
                "pull_request": {"repository_id": 123, "number": number},
            },
        )
        if closed:
            run.evidence.create(
                operation_id=uuid4(),
                kind="publication_observation",
                payload={
                    "repository_id": 123,
                    "pull_number": number,
                    "status": "closed_unmerged",
                },
            )
        return number

    def refresh(self, operation_id):
        return self.post(
            "runner_refresh_source",
            {
                "claim_token": str(self.claim),
                "mode": "publication",
                "operation_id": str(operation_id),
            },
        )

    def test_refresh_requires_owned_unresolved_delivery_intent(self):
        with patch("work_queue.github.repository_metadata") as repository:
            response = self.refresh(self.validation_intent.operation_id)
        self.assertEqual(response.status_code, 409, response.content)
        repository.assert_not_called()

    def test_new_intent_rechecks_capacity_under_publication_lock(self):
        self.saved_pull()
        with self.assertRaisesMessage(RunConflict, "open pull request limit"):
            self.write("native_intent", self.intent)

    def test_write_fence_ignores_unrelated_pr_but_detects_our_reopened_pr(self):
        closed = self.saved_pull(closed=True)
        operation = self.write("native_intent", self.intent)
        unrelated = {"number": 78, "title": "Other work", "body": "", "state": "open"}
        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.repository
            ),
            patch("work_queue.github.github_read") as read,
        ):
            read.return_value = [unrelated], {}
            response = self.refresh(operation.operation_id)
            self.assertEqual(response.status_code, 200, response.content)
            read.side_effect = [
                ([unrelated], {"link": 'rel="next"'}),
                ([{**unrelated, "number": closed}], {}),
            ] * 2
            response = self.refresh(operation.operation_id)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("open pull request limit", response.json()["error"])
        self.assertIn("page=2", read.call_args.args[0])

    def test_changed_open_pull_pages_block_the_write_fence(self):
        closed = self.saved_pull(closed=True)
        operation = self.write("native_intent", self.intent)
        pull = {"number": 78, "title": "Other work", "body": "", "state": "open"}
        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.repository
            ),
            patch("work_queue.github.github_read") as read,
        ):
            read.side_effect = [
                ([pull], {"link": 'rel="next"'}),
                ([], {}),
                ([pull, {**pull, "number": closed}], {}),
            ]
            response = self.refresh(operation.operation_id)
        self.assertEqual(response.status_code, 503, response.content)

    def test_final_write_check_uses_updated_limit(self):
        self.saved_pull()
        self.project.max_open_prs = 2
        self.project.save(update_fields=["max_open_prs"])
        operation = self.write("native_intent", self.intent)

        def lower_limit(*args):
            self.project.max_open_prs = 1
            self.project.save(update_fields=["max_open_prs"])
            return [], {}

        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.repository
            ),
            patch("work_queue.github.github_read", side_effect=lower_limit),
        ):
            response = self.refresh(operation.operation_id)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("open pull request limit", response.json()["error"])

    def test_credential_change_stops_pagination_even_when_material_is_unchanged(self):
        operation = self.write("native_intent", self.intent)

        def rotate(*args):
            type(self.source_read).objects.filter(pk=self.source_read.pk).update(
                secret_version=self.source_read.secret_version + 1
            )
            return [], {"link": 'rel="next"'}

        with (
            patch(
                "work_queue.github.repository_metadata", return_value=self.repository
            ),
            patch("work_queue.github.github_read", side_effect=rotate) as read,
        ):
            response = self.refresh(operation.operation_id)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("Project access changed", response.json()["error"])
        read.assert_called_once()

    def test_changed_repository_owner_blocks_before_open_pull_scan(self):
        operation = self.write("native_intent", self.intent)
        with (
            patch(
                "work_queue.github.repository_metadata",
                return_value={**self.repository, "owner_id": 7},
            ),
            patch("work_queue.github.github_read") as read,
        ):
            response = self.refresh(operation.operation_id)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertNotIn("source_snapshot", response.json())
        read.assert_not_called()
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_owner_id, 7)
        self.assertEqual(self.project.runner_approvals, {})
        for scope in ("run", "reconciliation"):
            with self.subTest(scope=scope), self.assertRaises(RunConflict):
                secret_document(
                    {**self.repository_selection(), "scope": scope}, self.runner
                )

    def repository_selection(self):
        return {
            "scope": "run",
            "run_id": str(self.run.pk),
            "claim_token": str(self.claim),
            "purpose": "repository",
        }

    def test_last_repository_grant_checks_pause_and_keeps_reconciliation_readable(self):
        self.write("native_intent", self.intent)
        selection = self.repository_selection()
        self.assertEqual(
            secret_document(selection, self.runner)["credential"]["id"], self.github.pk
        )
        RunnerSettings.objects.filter(pk=1).update(paused=True)
        with self.assertRaisesMessage(RunConflict, "disabled or paused"):
            secret_document(selection, self.runner)
        read = secret_document({**selection, "scope": "reconciliation"}, self.runner)
        self.assertEqual(read["access_mode"], "reconciliation-read-only")

    def test_last_repository_grant_rejects_changed_default_branch(self):
        self.write("native_intent", self.intent)
        Project.objects.filter(pk=self.project.pk).update(github_default_branch="trunk")
        with self.assertRaisesMessage(RunConflict, "Repository authority changed"):
            secret_document(self.repository_selection(), self.runner)
