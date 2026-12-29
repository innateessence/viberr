import base64
from copy import deepcopy
import hashlib
from unittest.mock import Mock, call, patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from projects.access import approved_recipients, runner_choices
from viberr_runner.review_contract import blob_sha, review_source
from viberr_runner.test_review_contract import review_bundle, reviewer_profile
from work_queue.github import GitHubAPIError, GitHubResponseTooLarge, github_read
from work_queue.services import (
    accept_repository_observation,
    repository_authority_state,
)
from work_queue.test_review_queue import pull
from work_queue.test_review_sync import raw_pull

from .review_source import SOURCE_CHANGED, SOURCE_TOO_BIG, verify_review_source
from .services import RunConflict
from .test_review_claims import ReviewClaimFixture


def raw_review_pull(identity=None, **changes):
    identity = identity or pull()
    return raw_pull(
        identity["number"],
        id=identity["pull_id"],
        draft=identity["draft"],
        base={
            "ref": identity["base_ref"],
            "sha": identity["base_sha"],
            "repo": {
                "id": identity["repository_id"],
                "owner": {"id": identity["repository_owner_id"]},
            },
        },
        head={
            "ref": identity["head_ref"],
            "sha": identity["head_sha"],
            "repo": {
                "id": identity["head_repository_id"],
                "owner": {"id": identity["head_owner_id"]},
            },
        },
        **{"changed_files": 1, "additions": 1, "deletions": 1, **changes},
    )


def review_file_response(file):
    data = {
        "filename": file["path"],
        "status": file["status"],
        "sha": file["blob_sha"],
        "additions": file["additions"],
        "deletions": file["deletions"],
        "changes": file["additions"] + file["deletions"],
        "patch": file["patch"],
        "raw_url": "https://invalid.example/ignore",
    }
    if file["status"] == "renamed":
        data["previous_filename"] = file["previous_path"]
    return data


def review_comparison_response(bundle):
    base = {"sha": bundle["pull"]["base_sha"]}
    return {
        "base_commit": base,
        "merge_base_commit": dict(base),
        "total_commits": 1,
        "files": [review_file_response(file) for file in bundle["files"]],
    }


def review_content_response(file, *, prior=None):
    content = (file["content"] if prior is None else prior).encode("utf-8")
    return {
        "type": "file",
        "path": (
            file["path"] if prior is None else file["previous_path"] or file["path"]
        ),
        "sha": file["blob_sha"] if prior is None else blob_sha(content, 40),
        "size": len(content),
        "encoding": "base64",
        "content": base64.encodebytes(content).decode("ascii"),
        "download_url": "https://invalid.example/ignore",
    }


def review_raw_diff(file, mode_proof=None):
    if mode_proof is None:
        mode_proof = {
            "added": "new file mode 100644\nindex 0000000..89abcde",
            "removed": "deleted file mode 100644\nindex 1234567..0000000",
        }.get(file["status"], "index 1234567..89abcde 100644")
    path, previous = file["path"], file["previous_path"] or file["path"]
    return f"diff --git a/{previous} b/{path}\n{mode_proof}\n--- a/{previous}\n+++ b/{path}\n{file['patch']}\n"


class ReviewSourceTests(ReviewClaimFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.run = self.claim_review()
        self.claim_token = str(self.run.item.claim_token)
        self.bundle = review_bundle()
        self.profile = reviewer_profile()
        self.pull = raw_review_pull(self.run.source_snapshot)
        self.url = reverse("runner_review_source", args=[self.run.pk])
        self.read = self.enterContext(patch("runner_control.review_source.github_read"))

    def stage_provider_reads(
        self,
        *,
        last_pull=None,
        comparison=None,
        blob=None,
        prior="old\n",
        mode_proof=None,
    ):
        if comparison is None:
            comparison = review_comparison_response(self.bundle)
        file = self.bundle["files"][0]
        reads = [
            (self.pull, {}),
            (comparison, {}),
            (review_raw_diff(file, mode_proof), {}),
        ]
        if file["status"] != "added":
            reads.append((review_content_response(file, prior=prior), {}))
        if file["status"] != "removed":
            raw = review_content_response(file) if blob is None else dict(blob)
            for field in ("path", "type"):
                raw.pop(field, None)
            reads.append((raw, {}))
        reads.append((self.pull if last_pull is None else last_pull, {}))
        self.read.side_effect = reads

    def request_source(self, **changes):
        return self.client.post(
            self.url,
            {
                "claim_token": self.claim_token,
                "mode": "bundle",
                "role_profile": self.profile,
                **changes,
            },
            content_type="application/json",
        )

    def test_pins_fork_source_using_only_upstream_reads(self):
        file = self.bundle["files"][0]
        file["path"] = "docs/file %23?#.py"
        file["previous_path"] = "docs/old file %23?#.py"
        file["status"] = "renamed"
        comparison = review_comparison_response(self.bundle)
        merge_base = "d" * 40
        comparison["merge_base_commit"]["sha"] = merge_base
        self.stage_provider_reads(comparison=comparison)
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        source_digest = hashlib.sha256(review_source(self.bundle)).hexdigest()
        self.assertEqual(
            response.json(),
            {"eligible": True, "source_digest": source_digest, "bundle": self.bundle},
        )
        self.assertEqual(
            self.run.evidence.get(kind="review_input").payload,
            {
                "source_digest": source_digest,
                "lines": {file["path"]: {"side": "right", "ranges": [[1, 1]]}},
                "role_profile": self.profile,
            },
        )
        base, head = self.bundle["pull"]["base_sha"], self.bundle["pull"]["head_sha"]
        self.assertEqual(
            [request.args[0] for request in self.read.call_args_list],
            [
                "/repositories/99/pulls/1",
                f"/repositories/99/compare/{base}...{head}?per_page=1",
                f"/repositories/99/compare/{base}...{head}?per_page=1",
                f"/repositories/99/contents/docs/old%20file%20%2523%3F%23.py?ref={merge_base}",
                f"/repositories/99/git/blobs/{file['blob_sha']}",
                "/repositories/99/pulls/1",
            ],
        )
        for request in self.read.call_args_list:
            self.assertEqual(request.args[1], self.issue.get_secret()["secret"])
            self.assertLessEqual(request.kwargs["timeout"], 3)
            self.assertLess(request.kwargs["max_bytes"], 1024 * 1024)
        self.assertEqual(
            len({request.kwargs["deadline"] for request in self.read.call_args_list}), 1
        )
        self.assertEqual(
            [request.kwargs["diff"] for request in self.read.call_args_list],
            [False, False, True, False, False, False],
        )

    def test_source_replay_returns_same_bundle_and_rejects_a_different_worker(self):
        self.stage_provider_reads()
        original = self.request_source()
        self.assertEqual(original.status_code, 200, original.content)
        self.stage_provider_reads()
        self.assertEqual(self.request_source().json(), original.json())
        self.stage_provider_reads()
        changed = self.request_source(role_profile=reviewer_profile())
        self.assertEqual(changed.status_code, 409, changed.content)
        self.assertEqual(self.run.evidence.count(), 1)

    def test_changed_revision_or_retargeting_is_detected_after_bundle(self):
        for side, field, value in (
            ("head", "sha", "d" * 40),
            ("base", "ref", "new-base"),
        ):
            with self.subTest(side=side, field=field):
                last = deepcopy(self.pull)
                last[side][field] = value
                self.stage_provider_reads(last_pull=last)
                response = self.request_source()
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(response.json()["eligible"])
                self.assertFalse(self.run.evidence.exists())

    def test_verified_base_owner_change_revokes_access_without_recording_bundle(self):
        changed = deepcopy(self.pull)
        changed["base"]["repo"]["owner"]["id"] += 1
        original_access_version = self.project.access_version
        self.stage_provider_reads(last_pull=changed)
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"eligible": False, "reason": SOURCE_CHANGED})
        self.assertFalse(self.run.evidence.exists())
        self.project.refresh_from_db()
        self.assertEqual(self.project.runner_approvals, {})
        self.assertEqual(self.project.access_version, original_access_version + 1)
        self.assertEqual(self.project.github_repository_id, 99)
        self.assertIsNone(self.project.github_owner_id)
        with self.assertRaisesMessage(ValidationError, "Sync this repository"):
            approved_recipients(runner_choices(self.project), [self.settings.pk])
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, "active")
        self.stage_provider_reads()
        response = self.request_source()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(self.run.evidence.exists())
        verified = accept_repository_observation(
            project=self.project,
            expected=repository_authority_state(self.project),
            repository={
                "repository_id": self.project.github_repository_id,
                "owner_id": changed["base"]["repo"]["owner"]["id"],
                "repository_url": "https://github.com/verified/transferred.git",
                "default_branch": "main",
            },
        )
        self.assertEqual(verified.runner_approvals, {})
        pin = approved_recipients(runner_choices(verified), [self.settings.pk])[
            str(self.settings.pk)
        ]
        self.assertEqual(pin["repository_owner_id"], verified.github_owner_id)
        self.assertEqual(pin["repository_url"], verified.repository_url)

    def test_fork_owner_change_does_not_revoke_base_repository_access(self):
        changed = deepcopy(self.pull)
        changed["head"]["repo"]["owner"]["id"] += 1
        original_approvals = deepcopy(self.project.runner_approvals)
        self.stage_provider_reads(last_pull=changed)
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"eligible": False, "reason": SOURCE_CHANGED})
        self.project.refresh_from_db()
        self.assertEqual(self.project.runner_approvals, original_approvals)
        self.assertFalse(self.run.evidence.exists())

    def test_superseded_review_observation_cannot_revoke_current_access(self):
        changed = deepcopy(self.pull)
        changed["base"]["repo"]["owner"]["id"] += 1
        original_approvals = deepcopy(self.project.runner_approvals)

        def transfer_after_fresh_import(*args, **kwargs):
            current = type(self.project).objects.get(pk=self.project.pk)
            accept_repository_observation(
                project=current,
                expected=repository_authority_state(current),
                repository={
                    "repository_id": current.github_repository_id,
                    "owner_id": current.github_owner_id,
                    "repository_url": current.repository_url,
                    "default_branch": current.github_default_branch,
                },
            )
            return changed, {}

        self.read.side_effect = transfer_after_fresh_import
        response = self.request_source()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("Repository authority changed", response.json()["error"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.runner_approvals, original_approvals)
        self.assertFalse(self.run.evidence.exists())

    def test_invalid_diff_and_blob_are_ineligible_without_recording_partial_input(self):
        file = self.bundle["files"][0]
        comparison = review_comparison_response(self.bundle)
        content = review_content_response(file)
        for compare, raw in (
            ({**comparison, "files": []}, content),
            (
                {
                    **comparison,
                    "files": [{**comparison["files"][0], "patch": "@@ -1 +1 @@\n-old"}],
                },
                content,
            ),
            (
                {
                    **comparison,
                    "files": [
                        {**comparison["files"][0], "patch": "@@ -1 +1 @@\n-false\n+new"}
                    ],
                },
                content,
            ),
            ({**comparison, "base_commit": {"sha": "c" * 40}}, content),
            (comparison, {**content, "content": "dHVvCg=="}),
        ):
            with self.subTest(compare=compare, raw=raw):
                self.stage_provider_reads(comparison=compare, blob=raw)
                response = self.request_source()
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(response.json()["eligible"])
                self.assertFalse(self.run.evidence.exists())

    def test_over_limit_and_missing_or_binary_last_patch_are_explicitly_incomplete(
        self,
    ):
        self.pull["changed_files"] = 33
        self.read.side_effect = [(self.pull, {})]
        self.assertEqual(
            self.request_source().json(), {"eligible": False, "reason": SOURCE_TOO_BIG}
        )
        self.read.assert_called_once()
        self.assertFalse(self.run.evidence.exists())

        file = self.bundle["files"][0]
        self.bundle["files"] = [
            {**file, "path": f"src/file-{i:02}.py"} for i in range(9)
        ]
        self.pull.update(changed_files=9, additions=9, deletions=9)
        for last_patch in (None, "Binary files differ"):
            with self.subTest(patch=last_patch):
                comparison = review_comparison_response(self.bundle)
                comparison["files"][-1]["patch"] = last_patch
                diff = "".join(
                    review_raw_diff(file) for file in self.bundle["files"][:-1]
                )
                if last_patch:
                    last = self.bundle["files"][-1]["path"]
                    diff += f"diff --git a/{last} b/{last}\nBinary files differ\n"
                self.read.side_effect = [(self.pull, {}), (comparison, {}), (diff, {})]
                response = self.request_source()
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(response.json()["eligible"])
                self.assertIn(
                    "incomplete" if last_patch else "text patch",
                    response.json()["reason"],
                )
                self.assertFalse(self.run.evidence.exists())

    def test_deleted_source_uses_one_merge_base_read_for_its_left_anchor(self):
        old_content = "old\n"
        file = self.bundle["files"][0]
        file.update(
            path="src/removed #.py",
            status="removed",
            blob_sha=blob_sha(old_content.encode(), 40),
            patch="@@ -1 +0,0 @@\n-old",
            additions=0,
            content=old_content,
        )
        self.pull["additions"] = 0
        comparison = review_comparison_response(self.bundle)
        merge_base = "d" * 40
        comparison["merge_base_commit"]["sha"] = merge_base
        self.stage_provider_reads(comparison=comparison)
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["eligible"])
        self.assertEqual(
            self.read.call_args_list[3].args[0],
            f"/repositories/99/contents/src/removed%20%23.py?ref={merge_base}",
        )
        self.assertEqual(self.read.call_count, 5)
        evidence = self.run.evidence.get(kind="review_input").payload
        self.assertEqual(
            evidence["lines"],
            {
                file["path"]: {"side": "left", "ranges": [[1, 1]]},
            },
        )
        self.assertEqual(
            evidence["preimage_links"],
            {"merge_base_sha": merge_base, "paths": {file["path"]: file["path"]}},
        )

    def test_empty_renamed_file_cites_verified_old_path_without_changing_bundle(self):
        file = self.bundle["files"][0]
        file.update(
            path="src/empty.py",
            previous_path="old/previous #.py",
            status="renamed",
            blob_sha=blob_sha(b"", 40),
            patch="@@ -1 +0,0 @@\n-old",
            additions=0,
            content="",
        )
        self.pull["additions"] = 0
        comparison = review_comparison_response(self.bundle)
        merge_base = "d" * 40
        comparison["merge_base_commit"]["sha"] = merge_base
        self.stage_provider_reads(comparison=comparison)
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(),
            {
                "eligible": True,
                "source_digest": hashlib.sha256(review_source(self.bundle)).hexdigest(),
                "bundle": self.bundle,
            },
        )
        self.assertEqual(
            self.read.call_args_list[3].args[0],
            f"/repositories/99/contents/old/previous%20%23.py?ref={merge_base}",
        )
        input_evidence = self.run.evidence.get(kind="review_input")
        self.assertEqual(
            input_evidence.payload["preimage_links"],
            {
                "merge_base_sha": merge_base,
                "paths": {file["path"]: file["previous_path"]},
            },
        )
        self.assertEqual(
            input_evidence.payload["lines"],
            {file["path"]: {"side": "left", "ranges": [[1, 1]]}},
        )

        # A claim collected before this field was added still permits its original replay.
        legacy = dict(input_evidence.payload)
        del legacy["preimage_links"]
        self.run.evidence.filter(pk=input_evidence.pk).update(payload=legacy)
        self.stage_provider_reads(comparison=comparison)
        self.assertEqual(self.request_source().json(), response.json())
        input_evidence.refresh_from_db()
        self.assertEqual(input_evidence.payload, legacy)

    def test_file_mode_proof_rejects_nonregular_changed_or_unknown_modes(self):
        for mode_proof in (
            "index 1234567..89abcde 120000",
            "index 1234567..89abcde 160000",
            "index 1234567..89abcde",
            "old mode 100644\nnew mode 100755\nindex 1234567..89abcde",
        ):
            with self.subTest(proof=mode_proof):
                self.read.reset_mock()
                self.stage_provider_reads(mode_proof=mode_proof)
                response = self.request_source()
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(response.json()["eligible"])
                self.assertEqual(self.read.call_count, 3)
                self.assertFalse(self.run.evidence.exists())
        self.stage_provider_reads(mode_proof="index 1234567..89abcde 100755")
        self.assertTrue(self.request_source().json()["eligible"])

    def test_checks_live_read_without_recording_evidence(self):
        self.read.return_value = (self.pull, {})
        response = self.client.post(
            self.url,
            {"claim_token": self.claim_token, "mode": "check"},
            content_type="application/json",
        )
        self.assertEqual(response.json(), {"eligible": True})
        self.read.assert_called_once()
        self.assertFalse(self.run.evidence.exists())
        self.read.return_value = ({**self.pull, "draft": True}, {})
        with self.assertRaises(RunConflict):
            verify_review_source(self.runner, self.run.pk, self.claim_token)

    def test_selected_credential_values_never_returned_or_persisted(self):
        secret = self.issue.get_secret()["secret"]
        content = f"{secret}\n"
        self.bundle["files"][0].update(
            content=content,
            blob_sha=blob_sha(content.encode(), 40),
            patch=f"@@ -1 +1 @@\n-old\n+{secret}",
        )
        self.stage_provider_reads()
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["eligible"])
        self.assertNotIn(secret.encode(), response.content)
        self.assertFalse(self.run.evidence.exists())

    def test_runner_bearer_with_tabs_is_protected_source(self):
        secret = self.runner_token
        self.client.defaults["HTTP_AUTHORIZATION"] = f"bEaReR\t{secret}"
        content = f"{secret}\n"
        self.bundle["files"][0].update(
            content=content,
            blob_sha=blob_sha(content.encode(), 40),
            patch=f"@@ -1 +1 @@\n-old\n+{secret}",
        )
        self.stage_provider_reads()
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["eligible"])
        self.assertNotIn(secret.encode(), response.content)
        self.assertFalse(self.run.evidence.exists())

    def test_recognizable_unrelated_credentials_never_reach_the_bundle(self):
        token = "ghp_" + "Ab0" * 12
        marker = "-----BEGIN OPENSSH PRIVATE KEY-----"
        basic = base64.b64encode(b"private-user:private-pass").decode("ascii")
        bearer = "crd_example1234567890"
        password = "private%2Fpass"
        header = f'headers = {{"Authorization": "Bearer {bearer}"}}'
        url = f'connection = "postgresql://username:{password}@db.local/example"'
        cases = (
            (f"{token}\n", "new\n", f"@@ -1 +1 @@\n-{token}\n+new", token),
            (f"old\n{token}\n", f"new\n{token}\n", "@@ -1 +1 @@\n-old\n+new", token),
            ("old\n", f"{marker}\n", f"@@ -1 +1 @@\n-old\n+{marker}", marker),
            (
                f"Authorization: Basic {basic}\n",
                "new\n",
                f"@@ -1 +1 @@\n-Authorization: Basic {basic}\n+new",
                basic,
            ),
            ("old\n", f"{header}\n", f"@@ -1 +1 @@\n-old\n+{header}", bearer),
            ("old\n", f"{url}\n", f"@@ -1 +1 @@\n-old\n+{url}", password),
        )
        for index, (old, new, diff, secret) in enumerate(cases):
            with self.subTest(case=index):
                self.bundle["files"][0].update(
                    content=new, blob_sha=blob_sha(new.encode(), 40), patch=diff
                )
                self.stage_provider_reads(prior=old)
                response = self.request_source()
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(response.json()["eligible"])
                self.assertNotIn(secret.encode(), response.content)
                self.assertFalse(self.run.evidence.exists())

    def test_ordinary_credential_variable_assignments_remain_reviewable(self):
        lines = [
            'password = "configured elsewhere"',
            'headers = {"Authorization": "Bearer " + token}',
            'connection = f"postgresql://{username}:{password}@db.local"',
            'template = "postgresql://%s:%s@db.local"',
        ]
        content = "\n".join(lines) + "\n"
        patch = f"@@ -1 +1,{len(lines)} @@\n-old\n" + "\n".join(
            f"+{line}" for line in lines
        )
        self.pull["additions"] = len(lines)
        self.bundle["files"][0].update(
            content=content,
            blob_sha=blob_sha(content.encode(), 40),
            patch=patch,
            additions=len(lines),
        )
        self.stage_provider_reads()
        self.assertTrue(self.request_source().json()["eligible"])

    def test_zero_text_lines_are_reported_separately_from_source_limit(self):
        self.read.return_value = ({**self.pull, "additions": 0, "deletions": 0}, {})
        response = self.request_source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["eligible"])
        self.assertIn("no changed text lines", response.json()["reason"])
        self.read.assert_called_once()

    def test_authority_is_checked_again_without_locks_held_during_transport(self):
        depth = len(transaction.get_connection().atomic_blocks)

        def pause_during_read(*args, **kwargs):
            self.assertEqual(len(transaction.get_connection().atomic_blocks), depth)
            self.settings.paused = True
            self.settings.save(update_fields=["paused"])
            return self.pull, {}

        self.read.side_effect = pause_during_read
        response = self.client.post(
            self.url,
            {"claim_token": self.claim_token, "mode": "check"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertFalse(self.run.evidence.exists())

    def test_stale_claim_and_injected_role_stop_before_transport(self):
        response = self.request_source(claim_token=str(uuid4()))
        self.assertEqual(response.status_code, 409, response.content)
        response = self.request_source(
            role_profile={**self.profile, "raw": "untrusted data"}
        )
        self.assertEqual(response.status_code, 400, response.content)
        altered = deepcopy(self.profile)
        altered["profile_digest"] = altered["qualification"]["profile_digest"] = (
            "8" * 64
        )
        self.assertEqual(self.request_source(role_profile=altered).status_code, 400)
        self.read.assert_not_called()

    def test_transport_and_oversized_provider_data_have_fixed_safe_errors(self):
        private = "Unexpected response with private provider data"
        for error, status in (
            (GitHubAPIError(private), 503),
            (GitHubResponseTooLarge(private), 200),
        ):
            with self.subTest(status=status):
                self.read.side_effect = error
                response = self.request_source()
                self.assertEqual(response.status_code, status, response.content)
                self.assertNotIn(private.encode(), response.content)
        self.assertFalse(self.run.evidence.exists())


class GitHubReviewTransportTests(SimpleTestCase):
    def test_diff_media_type_returns_text(self):
        with patch("work_queue.github.build_opener") as opener:
            connection = opener.return_value.open
            response = connection.return_value.__enter__.return_value
            response.headers = {}
            response.read.return_value = b"diff --git a/a b/a\n"
            result, _ = github_read(
                "/repositories/99/compare/a...b", "fixture-token", diff=True
            )
        request = connection.call_args.args[0]
        self.assertEqual(request.get_header("Accept"), "application/vnd.github.diff")
        self.assertEqual(result, "diff --git a/a b/a\n")

    def test_trickle_is_stopped_by_absolute_deadline(self):
        elapsed = 0.0

        def next_byte(_size):
            nonlocal elapsed
            elapsed += 0.75
            return b"x"

        with (
            patch("work_queue.github.build_opener") as opener,
            patch("work_queue.github.monotonic", side_effect=lambda: elapsed),
        ):
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read1.side_effect = next_byte
            sock = response.fp.raw._sock = Mock()
            with self.assertRaises(GitHubAPIError):
                github_read(
                    "/repositories/99/pulls/1", "fixture-token", deadline=2, timeout=3
                )
        response.read.assert_not_called()
        self.assertEqual(response.read1.call_count, 3)
        self.assertEqual(
            sock.settimeout.call_args_list, [call(2), call(1.25), call(0.5)]
        )
