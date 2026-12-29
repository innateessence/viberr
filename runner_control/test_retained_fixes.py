from dataclasses import asdict
from datetime import timedelta
from hashlib import sha1, sha256
import shutil
import subprocess
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from credentials.models import RunnerPreflightGrant
from credentials.test_models import TEST_KEY
from viberr_runner.private_fix import KIND
from viberr_runner.retained_candidate import (
    MAX_BUNDLE_BYTES,
    capture_candidate,
    encode_bundle,
)
from viberr_runner.retained_pack import read_objects
from viberr_runner.workspaces import clean_environment, git

from .auth import token_digest
from .models import RetainedFix, Run, RunnerIdentity
from .retained_fixes import candidate_binding, load_bundle
from .retained_selection import request_publication
from .retention import acknowledge, purge_retained_fixes, purge_run
from .services import claim_run
from .settings_models import RunnerSettings
from .test_private_fix import PrivateFixFixture
from .test_support import approve_test_project, claim_hints


OPERATOR_TOKEN = "fixture-private-inspection-token"


@skipUnless(shutil.which("git"), "Retained fix coverage requires Docker Git tooling")
@override_settings(VIBERR_CREDENTIAL_KEY=TEST_KEY, VIBERR_API_TOKEN=OPERATOR_TOKEN)
class RetainedFixTests(PrivateFixFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.operator = Client(HTTP_AUTHORIZATION=f"Bearer {OPERATOR_TOKEN}")
        self.download_url = reverse("operator_retained_fix", args=[self.run.pk])
        self.request_url = reverse(
            "operator_retained_fix_request_pr", args=[self.run.pk]
        )

    def prepare_bundle(self):
        self.run_to("finish_private_fix")
        self.run.refresh_from_db()
        response = self.receipt()
        self.assertEqual(response.status_code, 200, response.content)
        candidate = candidate_binding(self.run)
        self.binding = asdict(candidate)
        self.bundle = capture_candidate(self.workspace, candidate)
        self.digest = sha256(self.bundle).hexdigest()

    def upload(self, **changes):
        return self.post(
            "runner_retained_fix",
            {
                "claim_token": str(self.claim),
                "binding": self.binding,
                "bundle": encode_bundle(self.bundle),
                "bundle_digest": self.digest,
                **changes,
            },
        )

    def complete_private(self):
        self.assertEqual(self.engine().step(self.state), "reporting_pending")
        self.run.refresh_from_db()

    def test_only_the_owned_bound_candidate_can_be_retained_and_repeated(self):
        self.prepare_bundle()
        self.assertEqual(self.binding["workspace_id"], str(self.run.pk))
        self.run.evidence.filter(kind=KIND).delete()
        self.assertEqual(self.upload().status_code, 409)
        self.assertEqual(self.receipt().status_code, 200)

        workspace_artifact = self.state["native"]["workspace_id"]
        for binding in (
            {**self.binding, "workspace_id": workspace_artifact},
            {**self.binding, "base_tree_sha": "a" * 40},
            {**self.binding, "source_digest": "0" * 64},
            {**self.binding, "extra": "field"},
        ):
            with self.subTest(binding=binding):
                self.assertEqual(self.upload(binding=binding).status_code, 409)
        self.assertEqual(self.upload(claim_token=str(uuid4())).status_code, 409)
        self.assertFalse(RetainedFix.objects.exists())
        for _ in range(2):
            response = self.upload()
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json(), {"bundle_digest": self.digest})
            self.assertIn("no-store", response["Cache-Control"])
        different = self.bundle + b"another upload"
        self.assertEqual(
            self.upload(
                bundle=encode_bundle(different),
                bundle_digest=sha256(different).hexdigest(),
            ).status_code,
            409,
        )
        self.assertEqual(bytes(RetainedFix.objects.get().bundle), self.bundle)
        self.assertEqual(
            self.post(
                "runner_retained_fix_read", {"claim_token": str(self.claim)}
            ).status_code,
            409,
        )

    def test_retention_rejects_invalid_or_secret_uploads_with_safe_errors(self):
        self.prepare_bundle()
        for changes in (
            {"bundle": encode_bundle(self.bundle) + "\n"},
            {"bundle_digest": "a" * 64},
            {"bundle": "A" * (MAX_BUNDLE_BYTES * 4 // 3 + 32)},
        ):
            response = self.upload(**changes)
            self.assertEqual(response.status_code, 400, response.content)
        header, pack = self.bundle.split(b"\n\n", 1)
        clear_pack = pack[:-20] + b"trailing bytes"
        trailing_bundle = header + b"\n\n" + clear_pack + sha1(clear_pack).digest()
        for bad_bundle, error in (
            (b"PK invalid", "bound base and head"),
            (trailing_bundle, "malformed or incomplete"),
        ):
            with self.subTest(size=len(bad_bundle)):
                response = self.upload(
                    bundle=encode_bundle(bad_bundle),
                    bundle_digest=sha256(bad_bundle).hexdigest(),
                )
                self.assertEqual(response.status_code, 409, response.content)
                self.assertNotIn(OPERATOR_TOKEN.encode(), response.content)
                self.assertIn(error, response.json()["error"])
        self.assertFalse(RetainedFix.objects.exists())

        self.run.evidence.filter(kind=KIND).delete()
        receipt = self.receipt(diff="", diff_status="withheld")
        self.assertEqual(receipt.status_code, 200, receipt.content)
        self.assertEqual(self.upload().status_code, 409)
        self.assertFalse(RetainedFix.objects.exists())

    def test_operator_download_uses_current_bearer_and_completed_only(self):
        self.prepare_bundle()
        self.assertEqual(self.upload().status_code, 200)
        self.assertEqual(self.operator.get(self.download_url).status_code, 404)
        self.complete_private()

        for response in (
            self.client.get(self.download_url),
            Client().get(self.download_url, {"token": OPERATOR_TOKEN}),
            self.client.post(self.request_url),
        ):
            self.assertEqual(response.status_code, 401, response.content)
            self.assertIn("no-store", response["Cache-Control"])
            self.assertNotIn(OPERATOR_TOKEN.encode(), response.content)

        response = self.operator.get(self.download_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Disposition"].startswith("attachment; "))
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response["X-Viberr-Bundle-Digest"], self.digest)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.content, self.bundle)
        self.assertEqual(self.operator.get(self.request_url).status_code, 405)
        self.assertEqual(
            self.operator.post(
                self.request_url, "{}", content_type="application/json"
            ).status_code,
            400,
        )
        with self.settings(VIBERR_API_TOKEN="rotated-operator-token"):
            self.assertEqual(self.operator.get(self.download_url).status_code, 401)
            rotated = Client(HTTP_AUTHORIZATION="Bearer rotated-operator-token")
            self.assertEqual(rotated.get(self.download_url).content, self.bundle)

        history = self.client.get(reverse("runner_plan_detail", args=[self.run.pk]))
        detail = self.client.get(reverse("runner_detail", args=[self.run.pk]))
        for page in (history, detail):
            self.assertNotContains(page, encode_bundle(self.bundle))
            self.assertNotContains(page, OPERATOR_TOKEN)
        self.assertEqual(self.upload().status_code, 409)

    def test_expiry_fences_read_and_retention_purges_without_reporting_ack(self):
        self.prepare_bundle()
        self.assertEqual(self.upload().status_code, 200)
        self.complete_private()
        request_id = uuid4()
        RetainedFix.objects.filter(original=self.run).update(request_id=request_id)
        RunnerSettings.objects.filter(pk=1).update(plan_retention_days=1)
        Run.objects.filter(pk=self.run.pk).update(
            finished_at=self.run.finished_at - timedelta(days=2)
        )
        self.assertEqual(self.operator.get(self.download_url).status_code, 404)
        self.assertEqual(
            self.operator.generic("POST", self.request_url).status_code, 409
        )
        self.assertEqual(purge_retained_fixes(), 1)
        fix = RetainedFix.objects.get(original=self.run)
        self.assertIsNone(fix.bundle)
        self.assertEqual(fix.request_id, request_id)
        self.assertTrue(self.run.contexts.exists())

    def test_document_purge_clears_bundle_alongside_preview(self):
        self.prepare_bundle()
        self.assertEqual(self.upload().status_code, 200)
        self.complete_private()
        acknowledge(self.runner, self.run.pk, self.claim, self.run.finish_digest)
        RunnerSettings.objects.filter(pk=1).update(
            plan_retention_days=1, log_retention_days=5
        )
        retention = purge_run(self.run.pk, now=self.run.finished_at + timedelta(days=2))
        self.assertIsNotNone(retention.documents_removed_at)
        self.assertIsNone(retention.logs_removed_at)
        self.assertFalse(self.run.evidence.filter(kind=KIND).exists())
        self.assertIsNone(RetainedFix.objects.get(original=self.run).bundle)

    def test_upload_rejects_missing_or_unrelated_git_objects(self):
        self.prepare_bundle()
        checkout = self.workspace.checkout
        header, pack = self.bundle.split(b"\n\n", 1)
        packed = {oid.hex() for oid in read_objects(pack, sha1)}
        changed_blob = git(["rev-parse", "HEAD:answer.py"], checkout)
        inherited_blob = git(["rev-parse", "HEAD:requirements.txt"], checkout)
        unrelated = git(
            ["hash-object", "-w", "--stdin"], checkout, input=b"Unrelated object\n"
        )
        self.assertNotIn(inherited_blob, packed)
        for invalid in (
            packed - {self.binding["head_sha"]},
            packed - {self.binding["base_tree_sha"]},
            packed - {changed_blob},
            packed | {inherited_blob},
            packed | {unrelated},
        ):
            with self.subTest(added=invalid - packed, removed=packed - invalid):
                invalid_pack = subprocess.run(
                    [
                        "/usr/bin/git",
                        "--no-replace-objects",
                        "pack-objects",
                        "--stdout",
                        "--window=0",
                        "--no-reuse-delta",
                        "--no-reuse-object",
                    ],
                    input=("\n".join(sorted(invalid)) + "\n").encode("ascii"),
                    cwd=checkout,
                    env=clean_environment(),
                    capture_output=True,
                    check=True,
                    timeout=30,
                ).stdout
                bundle = header + b"\n\n" + invalid_pack
                reply = self.upload(
                    bundle=encode_bundle(bundle),
                    bundle_digest=sha256(bundle).hexdigest(),
                )
                self.assertEqual(reply.status_code, 409, reply.content)
        self.assertFalse(RetainedFix.objects.exists())
        self.assertEqual(self.upload().status_code, 200)

    def test_app_credentials_are_checked_in_decoded_objects_on_upload_and_download(
        self,
    ):
        self.prepare_bundle()
        existing_content = git(["show", "HEAD:answer.py"], self.workspace.checkout)
        self.assertNotIn(existing_content.encode(), self.bundle)
        with self.settings(SECRET_KEY=existing_content):
            reply = self.upload()
            self.assertEqual(reply.status_code, 409, reply.content)
            self.assertIn("sensitive material", reply.json()["error"])
            self.assertNotIn(existing_content.encode(), reply.content)
        self.assertFalse(RetainedFix.objects.exists())
        self.assertEqual(self.upload().status_code, 200)
        self.complete_private()
        with self.settings(SECRET_KEY=existing_content):
            reply = self.operator.get(self.download_url)
            self.assertEqual(reply.status_code, 404, reply.content)
            self.assertNotIn(existing_content.encode(), reply.content)
        self.assertEqual(self.operator.get(self.download_url).content, self.bundle)

    def test_app_sweep_clears_unresolvable_copy_after_profile_reassignment(self):
        self.prepare_bundle()
        self.assertEqual(self.upload().status_code, 200)
        self.complete_private()
        request_id = uuid4()
        RetainedFix.objects.filter(original=self.run).update(request_id=request_id)
        destination = RunnerIdentity.objects.create(
            name="replacement", token_digest=token_digest("fixture-replacement-runner")
        )
        RunnerSettings.objects.filter(pk=1).update(identity=destination)
        RunnerIdentity.objects.filter(pk=self.runner.pk).update(enabled=False)
        self.assertEqual(self.operator.get(self.download_url).status_code, 404)
        self.assertEqual(purge_retained_fixes(), 1)
        fix = RetainedFix.objects.get(original=self.run)
        self.assertIsNone(fix.bundle)
        self.assertEqual(fix.request_id, request_id)

    def retain_completed(self):
        self.prepare_bundle()
        self.assertEqual(self.upload().status_code, 200)
        self.complete_private()

    def claim_publication(self):
        saved = RunnerSettings.objects.get(pk=self.profile_id)
        saved.repository_credential = self.github
        saved.save(update_fields=["repository_credential"])
        self.project.refresh_from_db()
        approve_test_project(
            self.project, saved, publish_prs=True, require_independent_review=True
        )
        with patch(
            "viberr_runner.native_github.NativeGitHub.base_sha",
            return_value=self.binding["base_sha"],
        ):
            request_publication(self.run.pk)
        return claim_run(
            runner=self.runner,
            run_id=uuid4(),
            **claim_hints(self.runner, item_id=self.item.pk),
        )

    def read_replay(self, replay, *, claim=None, **headers):
        return self.client.post(
            reverse("runner_retained_fix_read", args=[replay.pk]),
            {"claim_token": str(claim or replay.item.claim_token)},
            content_type="application/json",
            **headers,
        )

    def test_replay_read_requires_runner_controller_claim_and_exact_attempt_link(self):
        self.retain_completed()
        replay = self.claim_publication()
        fix = RetainedFix.objects.get(original=self.run)
        fix.replay = None
        fix.save(update_fields=["replay"])
        self.assertEqual(self.read_replay(replay).status_code, 409)

        fix.replay = replay
        fix.save(update_fields=["replay"])
        self.assertEqual(self.read_replay(replay, claim=uuid4()).status_code, 409)
        self.assertEqual(
            self.read_replay(
                replay, HTTP_X_VIBERR_CONTROLLER_SECRET="wrong-proof"
            ).status_code,
            409,
        )
        RunnerIdentity.objects.create(
            name="other-retention-runner",
            token_digest=token_digest("wrong-runner-token"),
            controller_digest=self.runner.controller_digest,
        )
        self.assertEqual(
            self.read_replay(
                replay, HTTP_AUTHORIZATION="Bearer wrong-runner-token"
            ).status_code,
            404,
        )

        reply = self.read_replay(replay)
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertEqual(
            reply.json(),
            {"bundle_digest": self.digest, "bundle": encode_bundle(self.bundle)},
        )
        self.assertIn("no-store", reply["Cache-Control"])

        replay.configuration_snapshot["retained_fix"]["bundle_digest"] = "f" * 64
        replay.save(update_fields=["configuration_snapshot"])
        self.assertEqual(self.read_replay(replay).status_code, 409)

    def test_replay_read_stops_after_preflight_grant_withdrawal(self):
        self.retain_completed()
        replay = self.claim_publication()
        self.assertEqual(self.read_replay(replay).status_code, 200)
        reference = replay.configuration_snapshot["effective"]["review_credential_id"]
        grant = RunnerPreflightGrant.objects.get(
            runner=self.runner, credential_id=reference
        )
        grant.delete()
        reply = self.read_replay(replay)
        self.assertEqual(reply.status_code, 409, reply.content)
        self.assertNotIn("bundle", reply.json())

    def test_replay_read_scans_decoded_content_against_the_selected_writer(self):
        self.retain_completed()
        content = "answer.py"
        self.assertNotIn(content.encode(), self.bundle)
        self.github.set_secret(content)
        self.github.save()
        # Simulate a request previously accepted using only the original credential scan.
        with patch(
            "runner_control.retained_selection.load_bundle",
            side_effect=lambda fix, **kwargs: load_bundle(fix),
        ):
            replay = self.claim_publication()
        self.assertEqual(
            replay.configuration_snapshot["effective"]["repository_credential_id"],
            self.github.pk,
        )
        self.assertIsNone(
            self.run.configuration_snapshot["effective"]["repository_credential_id"]
        )
        self.assertEqual(self.operator.get(self.download_url).status_code, 200)
        reply = self.read_replay(replay)
        self.assertEqual(reply.status_code, 409, reply.content)
        self.assertIn("sensitive material", reply.json()["error"])
        self.assertNotIn(content.encode(), reply.content)

    def test_saved_shorter_retention_clears_only_expired_copies_pinned_to_the_profile(
        self,
    ):
        self.retain_completed()
        original_past = self.run.finished_at - timedelta(days=2)
        Run.objects.filter(pk=self.run.pk).update(finished_at=original_past)
        request_id = uuid4()
        RetainedFix.objects.filter(original=self.run).update(request_id=request_id)

        other_profile = RunnerSettings.objects.create(name="Unchanged retention")
        other_run = Run.objects.create(
            runner=self.runner,
            state=Run.State.COMPLETED,
            finished_at=original_past,
            configuration_snapshot={"runner_configuration_id": other_profile.pk},
        )
        other_fix = RetainedFix.objects.create(
            original=other_run,
            binding=self.binding,
            bundle=self.bundle,
            bundle_digest=self.digest,
        )

        profile = RunnerSettings.objects.get(pk=self.profile_id)
        profile.plan_retention_days = 1
        profile.save(update_fields=["name"])
        self.assertEqual(self.operator.get(self.download_url).status_code, 200)

        profile.save(update_fields=["plan_retention_days"])
        self.assertEqual(self.operator.get(self.download_url).status_code, 404)
        profile.plan_retention_days = 90
        profile.save(update_fields=["plan_retention_days"])

        fix = RetainedFix.objects.get(original=self.run)
        self.assertEqual(fix.request_id, request_id)
        self.assertIsNone(fix.bundle)
        self.assertEqual(self.operator.get(self.download_url).status_code, 404)
        self.assertEqual(
            self.operator.generic("POST", self.request_url).status_code, 409
        )
        other_fix.refresh_from_db()
        self.assertEqual(bytes(other_fix.bundle), self.bundle)

    def test_saved_extension_preserves_valid_copies_without_restoring_expired_ones(
        self,
    ):
        self.retain_completed()
        profile = RunnerSettings.objects.get(pk=self.profile_id)
        profile.plan_retention_days = 1
        profile.save()
        self.assertEqual(self.operator.get(self.download_url).content, self.bundle)
        profile.plan_retention_days = 2
        profile.save()
        self.assertEqual(self.operator.get(self.download_url).content, self.bundle)

        Run.objects.filter(pk=self.run.pk).update(
            finished_at=self.run.finished_at - timedelta(days=3)
        )
        self.assertEqual(self.operator.get(self.download_url).status_code, 404)
        profile.plan_retention_days = 90
        profile.save()
        self.assertEqual(self.operator.get(self.download_url).status_code, 404)
        self.assertIsNone(RetainedFix.objects.get(original=self.run).bundle)
