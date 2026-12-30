from datetime import timedelta
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
from threading import Event
from unittest.mock import patch
from uuid import UUID, uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from credentials.test_models import TEST_KEY
from projects.models import Project, ProjectMode, ValidationChecks
from viberr_executor.slot_build_outputs import STAGING_SECONDS
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner import native_contract as contract
from work_queue.management.commands import run_scheduler
from work_queue.services import enqueue_item

from .auth import token_digest
from .build_outputs import (
    UNAVAILABLE,
    build_output_metadata,
    prepare_upload,
    store_build_output,
)
from .models import Run, RunBuildOutput, RunRetention, RunnerIdentity
from .retention import document_retention_days, purge_run
from .services import RunConflict, claim_run
from .test_factory_native import project_health
from .test_support import (
    approve_test_project,
    claim_hints,
    provision_controller,
    provision_test_profile,
)

OUTPUT_PATH = "scratch/example.zip"
OPERATOR_TOKEN = "operator-authorization-fixture"
RUNNER_TOKEN = "build-output-runner-fixture"


def package_bytes(name="app.txt", data=b"built by the sample project\n"):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        archive.writestr(name, data)
    return stream.getvalue()


def automatic_build_receipt(run, content, *, path=OUTPUT_PATH, purpose="independent"):
    identity = {
        "runtime": "compact-worker-v1",
        "protocol_version": 2,
        "instance_id": str(uuid4()),
        "worker_boot": str(uuid4()),
        "binding_digest": "a" * 64,
    }
    profile = ValidationProfile(
        "sha256:" + "a" * 64,
        "sha256:" + "b" * 64,
        sha256(b"example==1.0\n").hexdigest(),
    ).for_recipe(ValidationChecks.AUTOMATIC)
    binding = {
        "execution_identity": identity,
        "commit_sha": "4" * 40,
        "tree_sha": "3" * 40,
        "purpose": purpose,
        "baseline_digest": "5" * 64,
        "checks_digest": "6" * 64,
        "verifier_digest": "7" * 64,
        "request_digest": "8" * 64,
        "setup_operation_id": str(uuid4()),
        "setup_receipt_digest": "9" * 64,
        "prior_receipts_digest": "a" * 64,
        "inputs_digest": contract.digest([]),
    }
    behavior = {
        "subject_sha256": "f" * 64,
        "cases": [
            {"exit_code": 0, "stdout_sha256": value * 64} for value in ("4", "5")
        ],
    }
    report = {
        "schema_version": 1,
        "state": "passed",
        "binding_digest": contract.digest(
            {k: v for k, v in binding.items() if k != "execution_identity"}
        ),
        "replay_digest": "c" * 64,
        "checks": [
            {
                "check_digest": value * 64,
                "executable_sha256": "c" * 64,
                "exit_code": 0,
                "stdout_sha256": "d" * 64,
                "evidence_digest": "e" * 64,
                "evidence_count": int(observed is None),
                "suite_subject_sha256": None,
                "controls": [],
                "counts": {
                    "tests": 0,
                    "skipped": 0,
                    "failures": 0,
                    "errors": 0,
                    "issues": 0,
                },
                "behavior": observed,
            }
            for value, observed in (("1", behavior), ("2", None))
        ],
        "build_outputs": (
            [
                {
                    "path": path,
                    "bytes": len(content),
                    "sha256": sha256(content).hexdigest(),
                }
            ]
            if purpose == "independent"
            else []
        ),
    }
    receipt = {
        "schema_version": 2,
        "execution_identity": identity,
        "operation_id": str(uuid4()),
        "run_id": str(run.pk),
        "state": "exited",
        "descendants_terminated": True,
        "receipt_digest": "f" * 64,
        "exit_code": 0,
        "timed_out": False,
        "canceled": False,
        "log_truncated": False,
        "started_at": run.created_at.timestamp(),
        "ended_at": timezone.now().timestamp(),
        "log_digest": "0" * 64,
        "source_digest": "c" * 64,
        "export_digest": "1" * 64,
        "inventory_digest": "2" * 64,
        "error": False,
        "project_verification_digest": contract.digest(report),
    }
    proof = {
        "schema_version": 1,
        "intent_id": str(uuid4()),
        "run_id": str(run.pk),
        "tree_sha": binding["tree_sha"],
        "source_digest": receipt["source_digest"],
        "profile": contract.profile_reference(profile),
        "checks": [{"id": "project-verify", "receipt": receipt}],
        "state": "passed",
        "provenance": None,
        "project_setup": binding,
        "purpose": purpose,
        "project_verification": report,
    }
    contract.validate_native_artifact("native_validation", proof)
    return proof


def save_build_output_validation(run, proof):
    workspace = run.evidence.create(
        kind="native_workspace",
        operation_id=uuid4(),
        payload={
            "source_digest": proof["source_digest"],
            "workspace": {
                "commit_sha": proof["project_setup"]["commit_sha"],
                "tree_sha": proof["tree_sha"],
            },
        },
    )
    run.evidence.create(
        kind="native_intent",
        operation_id=proof["intent_id"],
        payload={
            "kind": "validation",
            "data": {"workspace_id": str(workspace.operation_id)},
        },
    )
    return run.evidence.create(
        kind="native_validation", operation_id=uuid4(), payload=proof
    )


@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY, VIBERR_API_TOKEN=OPERATOR_TOKEN)
class BuildOutputTests(TestCase):
    def setUp(self):
        self.runner = RunnerIdentity.objects.create(
            name="build-output", token_digest=token_digest(RUNNER_TOKEN)
        )
        self.client.defaults["HTTP_AUTHORIZATION"] = "Bearer " + RUNNER_TOKEN
        provision_controller(self)
        self.profile = provision_test_profile(self.runner, writer=False)
        self.profile.task_timeout_seconds = 3 * 24 * 60 * 60
        self.profile.save(update_fields=["task_timeout_seconds"])
        self.project = Project.objects.create(
            name="Build output project",
            repository_url="https://github.com/example/build-output",
            fix_issues=True,
            validation_profile=ValidationChecks.AUTOMATIC,
            build_outputs=[OUTPUT_PATH],
        )
        approve_test_project(self.project, self.profile)
        report = project_health(self)
        self.assertEqual(report.status_code, 200, report.content)
        item = enqueue_item(
            project=self.project,
            title="Verify the package",
            instructions="Build the example",
        )
        self.run = claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner, item_id=item.pk),
        )
        item.refresh_from_db()
        self.claim = item.claim_token
        self.content = package_bytes()
        self.validation = self.validation_evidence()
        self.operator = Client(HTTP_AUTHORIZATION=f"Bearer {OPERATOR_TOKEN}")

    def validation_evidence(
        self, *, content=None, path=OUTPUT_PATH, purpose="independent"
    ):
        proof = automatic_build_receipt(
            self.run,
            self.content if content is None else content,
            path=path,
            purpose=purpose,
        )
        return save_build_output_validation(self.run, proof)

    def upload(
        self,
        *,
        validation=None,
        content=None,
        path=OUTPUT_PATH,
        token=RUNNER_TOKEN,
        claim=None,
        operation=None,
        previously_bound=True,
    ):
        validation = validation or self.validation
        operation = (
            operation or validation.payload["checks"][-1]["receipt"]["operation_id"]
        )
        url = reverse(
            "runner_build_output_upload",
            args=(self.run.pk, validation.operation_id, operation),
        )
        # The saved receipt is already versioned. The existing native tests cover its dispatch and workspace binding.
        binding = (
            patch("runner_control.build_outputs.validate_validation_binding")
            if previously_bound
            else nullcontext()
        )
        with binding:
            return self.client.post(
                url,
                data=self.content if content is None else content,
                content_type="application/octet-stream",
                HTTP_AUTHORIZATION=f"Bearer {token}",
                HTTP_X_VIBERR_EVIDENCE_PATH=path,
                HTTP_X_VIBERR_CLAIM_TOKEN=str(claim or self.claim),
            )

    def download_url(self, output):
        return reverse("runner_build_output_download", args=(self.run.pk, output))

    def test_upload_replays_once_and_serves_attachment_only_with_operator_bearer(self):
        self.assertEqual(
            self.run.configuration_snapshot["build_outputs"], [OUTPUT_PATH]
        )
        saved = self.upload()
        self.assertEqual(saved.status_code, 200, saved.content)
        output_id = saved.json()["id"]
        self.assertEqual(self.upload().json()["id"], output_id)
        self.assertEqual(self.run.build_outputs.count(), 1)
        url = self.download_url(output_id)
        self.assertEqual(
            self.client.get(f"{url}?token={OPERATOR_TOKEN}").status_code, 401
        )
        self.assertEqual(
            self.client.get(
                url, HTTP_AUTHORIZATION=f"Bearer {RUNNER_TOKEN}"
            ).status_code,
            401,
        )
        response = self.operator.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="example.zip"'
        )
        self.assertEqual(response["Content-Length"], str(len(self.content)))
        self.assertEqual(response["X-Viberr-Sha256"], sha256(self.content).hexdigest())
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(b"".join(response.streaming_content), self.content)
        (metadata,) = build_output_metadata(self.run)
        self.assertEqual(metadata["tested_commit"], "4" * 40)
        self.assertEqual(metadata["verification_status"], "passed")
        self.assertNotIn("content", metadata)

    def test_rejects_unapproved_path_builder_other_check_and_stale_claim(self):
        for request in (
            {"path": "source/unapproved.zip"},
            {"operation": uuid4()},
            {"claim": uuid4()},
        ):
            with self.subTest(request=request):
                self.assertEqual(self.upload(**request).status_code, 409)
        self.assertEqual(self.upload(previously_bound=False).status_code, 409)
        builder = self.validation_evidence(purpose="builder")
        self.assertEqual(self.upload(validation=builder).status_code, 409)
        self.assertFalse(self.run.build_outputs.exists())

    def test_rejects_changed_bytes_unsafe_archive_and_known_credential_content(self):
        self.assertEqual(self.upload(content=self.content[::-1]).status_code, 400)
        for content in (
            package_bytes("../app.txt"),
            package_bytes(data=OPERATOR_TOKEN.encode()),
        ):
            validation = self.validation_evidence(content=content)
            self.assertEqual(
                self.upload(validation=validation, content=content).status_code, 400
            )
        self.assertFalse(self.run.build_outputs.exists())

    def test_current_selection_and_project_authorization_can_revoke_download(self):
        url = self.download_url(self.upload().json()["id"])
        self.project.build_outputs = []
        self.project.save(update_fields=["build_outputs"])
        self.assertEqual(self.operator.get(url).status_code, 404)
        self.assertEqual(self.upload().status_code, 409)
        self.project.build_outputs = [OUTPUT_PATH]
        self.project.mode = ProjectMode.OBSERVE
        self.project.save(update_fields=["build_outputs", "mode"])
        self.assertEqual(self.operator.get(url).status_code, 404)
        self.assertEqual(build_output_metadata(Run.objects.get(pk=self.run.pk)), [])

    def test_new_validation_replaces_package_and_rejects_superseded_binding(self):
        previous_id = self.upload().json()["id"]
        self.assertEqual(
            self.operator.get(self.download_url(previous_id)).status_code, 200
        )
        replacement = package_bytes(data=b"built by the revised sample project\n")
        validation = self.validation_evidence(content=replacement)
        self.assertEqual(
            self.operator.get(self.download_url(previous_id)).status_code, 404
        )
        self.assertEqual(self.upload().status_code, 409)
        response = self.upload(validation=validation, content=replacement)
        self.assertEqual(response.status_code, 200)
        output_id = response.json()["id"]
        self.assertNotEqual(output_id, previous_id)
        self.assertEqual(
            list(self.run.build_outputs.values_list("validation_id", flat=True)),
            [validation.pk],
        )
        response = self.operator.get(self.download_url(output_id))
        self.assertEqual(b"".join(response.streaming_content), replacement)

    def test_new_workspace_blocks_prior_validation_without_new_checks(self):
        output_id = self.upload().json()["id"]
        response = self.operator.get(self.download_url(output_id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), self.content)
        self.run.evidence.create(
            kind="native_workspace",
            operation_id=uuid4(),
            payload={
                "source_digest": "8" * 64,
                "workspace": {"commit_sha": "9" * 40, "tree_sha": "a" * 40},
            },
        )
        self.assertEqual(
            self.operator.get(self.download_url(output_id)).status_code, 404
        )
        self.assertEqual(build_output_metadata(self.run), [])
        self.assertEqual(self.upload().status_code, 409)

    def run_import_maintenance(self):
        stop = Event()
        with (
            patch.object(run_scheduler, "write_report"),
            patch.object(run_scheduler, "close_old_connections"),
            patch.object(
                run_scheduler, "tick", side_effect=lambda **kwargs: stop.set()
            ),
        ):
            self.assertEqual(run_scheduler.run_workload("imports", stop), 0)

    def test_expiry_blocks_download_before_maintenance_purges_bytes(self):
        output_id = self.upload().json()["id"]
        RunBuildOutput.objects.filter(pk=output_id).update(expires_at=timezone.now())
        self.assertEqual(
            self.operator.get(self.download_url(output_id)).status_code, 404
        )
        self.assertTrue(RunBuildOutput.objects.filter(pk=output_id).exists())
        self.run_import_maintenance()
        self.assertFalse(RunBuildOutput.objects.filter(pk=output_id).exists())

    def test_shorter_retention_caps_deadline_and_expired_package_cannot_be_recreated(
        self,
    ):
        created_at = self.validation.created_at
        output_id = self.upload().json()["id"]
        output = RunBuildOutput.objects.only("expires_at").get(pk=output_id)
        url = self.download_url(output_id)
        with patch.object(timezone, "now", return_value=created_at + timedelta(days=2)):
            response = self.operator.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), self.content)

            original_days = self.profile.plan_retention_days
            self.profile.plan_retention_days = 1
            self.profile.save(update_fields=["plan_retention_days"])
            output.refresh_from_db(fields=["expires_at"])
            self.assertEqual(output.expires_at, created_at + timedelta(days=1))
            self.assertEqual(self.operator.get(url).status_code, 404)

            self.profile.plan_retention_days = original_days
            self.profile.save()
            output.refresh_from_db(fields=["expires_at"])
            self.assertEqual(output.expires_at, created_at + timedelta(days=1))
            self.assertEqual(self.operator.get(url).status_code, 404)
            self.run_import_maintenance()
            self.assertFalse(self.run.build_outputs.exists())

            self.run.refresh_from_db()
            self.assertEqual(self.run.state, Run.State.ACTIVE)
            self.assertEqual(self.upload().status_code, 409)
            self.assertFalse(self.run.build_outputs.exists())

    def test_store_rechecks_staging_deadline_after_upload_preparation(self):
        operation_id = UUID(
            self.validation.payload["checks"][-1]["receipt"]["operation_id"]
        )
        binding = prepare_upload(
            self.runner,
            self.run.pk,
            self.claim,
            self.validation.operation_id,
            operation_id,
            OUTPUT_PATH,
            len(self.content),
        )
        deadline = self.validation.created_at + timedelta(seconds=STAGING_SECONDS)
        with (
            patch.object(timezone, "now", return_value=deadline),
            patch("runner_control.build_outputs.validate_validation_binding"),
            self.assertRaisesMessage(RunConflict, UNAVAILABLE),
        ):
            store_build_output(
                self.runner, self.run.pk, self.claim, binding, OUTPUT_PATH, self.content
            )
        self.assertFalse(self.run.build_outputs.exists())

    def test_maintenance_purges_old_expired_package_after_controller_rotation(
        self,
    ):
        output_id = self.upload().json()["id"]
        Run.objects.filter(pk=self.run.pk).update(
            state=Run.State.COMPLETED,
            active_slot=None,
            finished_at=timezone.now(),
        )
        replacement_token = "replacement-build-output-runner"
        replacement = RunnerIdentity.objects.create(
            name="replacement-controller",
            token_digest=token_digest(replacement_token),
        )
        RunnerIdentity.objects.filter(pk=self.runner.pk).update(enabled=False)
        self.profile.identity = replacement
        self.profile.save(update_fields=["identity"])
        self.assertIsNone(document_retention_days(self.run))

        self.run_import_maintenance()
        self.assertTrue(RunBuildOutput.objects.filter(pk=output_id).exists())

        RunBuildOutput.objects.filter(pk=output_id).update(expires_at=timezone.now())
        self.run_import_maintenance()
        self.assertFalse(RunBuildOutput.objects.filter(pk=output_id).exists())

    def test_document_purge_removes_packages_but_preserves_the_check_receipt(self):
        one_hundred_days_ago = timezone.now() - timedelta(days=100)
        output_id = self.upload().json()["id"]
        Run.objects.filter(pk=self.run.pk).update(
            state=Run.State.COMPLETED,
            active_slot=None,
            finished_at=one_hundred_days_ago,
        )
        RunRetention.objects.create(
            run=self.run, reporting_acknowledged_at=timezone.now()
        )
        self.assertEqual(purge_run(self.run.pk).documents_removed, 1)
        self.assertFalse(RunBuildOutput.objects.filter(pk=output_id).exists())
        self.assertTrue(self.run.evidence.filter(pk=self.validation.pk).exists())

    def test_project_rejects_unbounded_duplicate_unsafe_and_unsupported_paths(self):
        for paths in (
            "scratch/foo.zip",
            [OUTPUT_PATH] * 2,
            ["scratch/.hidden.zip"],
            ["scratch/program.bin"],
            ["scratch/*.zip"],
        ):
            self.project.build_outputs = paths
            with self.subTest(paths=paths), self.assertRaises(ValidationError):
                self.project.full_clean()
