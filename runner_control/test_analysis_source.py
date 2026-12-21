import base64
from copy import deepcopy
from datetime import UTC
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4, uuid5

from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from projects.models import Project, ValidationChecks
from vibearr_executor.contracts import digest
from vibearr_runner import native_contract
from vibearr_runner.analysis_contract import (
    MAX_ANALYSIS_BLOB,
    analysis_files,
    analysis_source,
    probe_source,
)
from vibearr_runner.review_contract import blob_sha
from vibearr_runner.test_review_contract import reviewer_profile
from work_queue.github import GitHubAPIError, GitHubResponseTooLarge
from work_queue.models import QueueItem
from work_queue.services import (
    accept_repository_observation,
    reconcile_analysis,
    repository_authority_state,
)

from .analysis_authority import AnalysisPaused
from .analysis_source import (
    PROBE_INVALID,
    SOURCE_CHANGED,
    SOURCE_INCOMPLETE,
    SOURCE_RATE_LIMITED,
    SOURCE_SECRET,
    SOURCE_TOO_BIG,
    SOURCE_UNAVAILABLE,
    _sample_tree,
    verify_analysis_source,
)
from .models import Run
from .services import RunConflict
from .test_review_claims import ReviewClaimFixture
from .test_support import approve_test_project


REPOSITORY = "/repositories/99"
SCANNED_BRANCH = "release/stable"
BRANCH_PATH = f"{REPOSITORY}/branches/{quote(SCANNED_BRANCH, safe='')}"
TIP = "a" * 40
TREE = "b" * 40
TREE_PATH = f"{REPOSITORY}/git/trees/{TREE}?recursive=1"
MODULE = "src/metrics.py"
CODE = b"def average(values):\n    return sum(values) / len(values)\n"
PAUSED = {"eligible": False, "code": "analysis_paused"}


def analysis_profile():
    profile = reviewer_profile()
    profile["qualification"]["checks"]["private_analysis_no_execution"] = True
    return profile


def blob_response(content):
    return {
        "sha": blob_sha(content, 40),
        "size": len(content),
        "encoding": "base64",
        "content": base64.encodebytes(content).decode("ascii"),
        "url": "https://invalid.example/ignored",
    }


def tree_entry(path, blob, **changes):
    return {
        "path": path,
        "type": "blob",
        "mode": "100644",
        "sha": blob["sha"],
        "size": blob["size"],
        **changes,
    }


def crash_report():
    return {
        "finding": {
            "kind": "crash",
            "path": MODULE,
            "line": 2,
            "impact": "An empty collection interrupts the caller.",
            "evidence": "The calculation divides by the number of elements.",
            "expected": "The caller can handle an empty collection.",
            "sensitive": False,
            "probe": {
                "function": "average",
                "control": [[1, 2]],
                "args": [[]],
                "error": "ZeroDivisionError",
            },
        }
    }


class AnalysisSourceFixture(ReviewClaimFixture):
    make_review_item = False
    filing_token = ""

    def setUp(self):
        super().setUp()
        if self.filing_token:
            self.publication = self.review_credential(
                "Analysis publication", "github", "token", self.filing_token
            )
            self.settings.repository_credential = self.publication
            self.settings.save(update_fields=["repository_credential"])
        Project.objects.filter(pk=self.project.pk).update(
            analyze_project=True,
            review_prs=False,
            validation_profile=ValidationChecks.STDLIB,
            github_default_branch=SCANNED_BRANCH,
        )
        self.project.refresh_from_db()
        approve_test_project(
            self.project, self.settings, file_issues=bool(self.filing_token)
        )
        self.identity = {
            "repository_id": 99,
            "owner_id": 42,
            "branch": SCANNED_BRANCH,
            "sha": TIP,
            "day": timezone.now().astimezone(UTC).date().isoformat(),
        }
        reconcile_analysis(self.project, self.identity)
        item = QueueItem.objects.get(
            project=self.project,
            source=QueueItem.Source.ANALYSIS,
            status=QueueItem.Status.QUEUED,
        )
        response = self.configured_review_claim(item_id=item.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.run = Run.objects.select_related("item").get(
            pk=response.json()["run"]["id"]
        )
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertEqual(self.run.item_id, item.pk)
        self.token = str(self.run.item.claim_token)
        self.url = reverse("runner_analysis_source", args=[self.run.pk])
        self.profile = analysis_profile()
        self.read = self.enterContext(
            patch("runner_control.analysis_source.github_read")
        )
        self.read.side_effect = self.provider_read
        self.repository = {
            "id": 99,
            "owner": {"id": 42},
            "default_branch": SCANNED_BRANCH,
        }
        self.branch = {
            "name": SCANNED_BRANCH,
            "commit": {"sha": TIP, "commit": {"tree": {"sha": TREE}}},
        }
        self.set_blob(CODE)

    def set_blob(self, content):
        self.blob = blob_response(content)
        self.blob_path = f"{REPOSITORY}/git/blobs/{self.blob['sha']}"
        self.tree = {
            "sha": TREE,
            "truncated": False,
            "tree": [tree_entry(MODULE, self.blob)],
        }

    def provider_read(self, path, token, **kwargs):
        self.assertEqual(token, self.issue.get_secret()["secret"])
        self.assertLessEqual(kwargs["timeout"], 3)
        self.assertLessEqual(kwargs["max_bytes"], 4 * 1024 * 1024)
        return (
            deepcopy(
                {
                    REPOSITORY: self.repository,
                    BRANCH_PATH: self.branch,
                    TREE_PATH: self.tree,
                    self.blob_path: self.blob,
                }[path]
            ),
            {},
        )

    def post(self, mode, **data):
        return self.client.post(
            self.url,
            {"claim_token": self.token, "mode": mode, **data},
            content_type="application/json",
        )

    def source(self):
        return self.post("source", role_profile=self.profile)

    def assert_ineligible(self, response, reason):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"eligible": False, "reason": reason})

    def read_paths(self):
        return [entry.args[0] for entry in self.read.call_args_list]

    def collect_input(self):
        response = self.source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["eligible"], response.content)
        return response

    def seed_agent_result(self, report, *, changed_export=False):
        source = self.collect_input().json()["source_digest"]
        self.run.evidence.create(
            operation_id=uuid4(),
            kind="native_agent",
            payload={
                "successful": True,
                "report_digest": native_contract.digest(report),
                "receipt": {
                    "source_digest": source,
                    "export_digest": "2" * 64 if changed_export else source,
                },
            },
        )
        self.read.reset_mock()


class AnalysisSourceTests(AnalysisSourceFixture, TestCase):
    def test_pins_only_regular_application_source_and_replays_same_input(self):
        for path, changes in (
            ("vendor/linux.py", {}),
            ("src/_vendor/compat.py", {}),
            ("src/tests/metrics.py", {}),
            ("src/test_metrics.py", {}),
            (".github/job.py", {}),
            (".venv/check.py", {}),
            ("src/config.py", {"mode": "120000"}),
            ("src/linked.py", {"mode": "160000", "type": "commit"}),
            ("src/large.py", {"size": MAX_ANALYSIS_BLOB + 1}),
            ("src/\ud800.py", {}),
            ("src/../escape.py", {}),
        ):
            self.tree["tree"].append(tree_entry(path, self.blob, **changes))
        response = self.collect_input()
        self.assertEqual(response["Cache-Control"], "no-store")
        bundle = {
            "analysis": self.identity,
            "files": [
                {"path": MODULE, "sha": self.blob["sha"], "content": CODE.decode()}
            ],
        }
        source_digest = digest(analysis_source(bundle))
        expected = {"eligible": True, "bundle": bundle, "source_digest": source_digest}
        self.assertEqual(response.json(), expected)
        self.assertEqual(
            self.read_paths(),
            [
                REPOSITORY,
                BRANCH_PATH,
                TREE_PATH,
                self.blob_path,
                REPOSITORY,
                BRANCH_PATH,
            ],
        )
        self.assertEqual(
            len({entry.kwargs["deadline"] for entry in self.read.call_args_list}), 1
        )
        evidence = self.run.evidence.get(
            operation_id=uuid5(self.run.pk, "analysis_input")
        )
        self.assertEqual(
            evidence.payload,
            {
                "source_digest": source_digest,
                "files": analysis_files(bundle),
                "role_profile": self.profile,
            },
        )
        self.assertEqual(self.collect_input().json(), expected)
        changed = self.post("source", role_profile=analysis_profile())
        self.assertEqual(changed.status_code, 409, changed.content)
        self.assertEqual(self.run.evidence.count(), 1)

    def test_rejects_inconsistent_repository_branch_tree_and_blob(self):
        for field, updates, expected in (
            ("repository", {"id": 100, "owner": {"id": 43}}, SOURCE_CHANGED),
            ("repository", {"default_branch": "next"}, SOURCE_CHANGED),
            ("branch", {"name": "next"}, SOURCE_CHANGED),
            (
                "branch",
                {"commit": {"sha": "c" * 40, "commit": {"tree": {"sha": TREE}}}},
                SOURCE_CHANGED,
            ),
            ("tree", {"truncated": True}, SOURCE_TOO_BIG),
            (
                "tree",
                {"tree": [*self.tree["tree"], *self.tree["tree"]]},
                SOURCE_INCOMPLETE,
            ),
            ("tree", {"sha": "c" * 40}, SOURCE_INCOMPLETE),
            ("blob", {"content": "7aCA"}, SOURCE_INCOMPLETE),
            ("blob", {"encoding": "none"}, SOURCE_INCOMPLETE),
        ):
            with self.subTest(field=field, updates=updates):
                with patch.object(self, field, {**getattr(self, field), **updates}):
                    self.assert_ineligible(self.source(), expected)
        self.set_blob(b"\xff\n")
        self.assert_ineligible(self.source(), SOURCE_INCOMPLETE)
        self.assertFalse(self.run.evidence.exists())

    def test_verified_owner_change_revokes_access_after_source_read(self):
        original_access_version = self.project.access_version

        def transfer_during_source_read(path, token, **kwargs):
            if path == self.blob_path:
                self.repository["owner"]["id"] = 43
            return self.provider_read(path, token, **kwargs)

        self.read.side_effect = transfer_during_source_read
        self.assert_ineligible(self.source(), SOURCE_CHANGED)
        self.project.refresh_from_db()
        self.assertEqual(self.project.github_repository_id, 99)
        self.assertIsNone(self.project.github_owner_id)
        self.assertEqual(self.project.runner_approvals, {})
        self.assertEqual(self.project.access_version, original_access_version + 1)
        self.run.refresh_from_db()
        self.assertEqual(self.run.state, Run.State.ACTIVE)
        self.assertFalse(self.run.evidence.exists())

        self.repository["owner"]["id"] = 42
        self.read.reset_mock(side_effect=True)
        self.read.side_effect = self.provider_read
        response = self.source()
        self.assertEqual(response.status_code, 409, response.content)
        self.read.assert_not_called()

    def test_superseded_analysis_observation_cannot_revoke_current_access(self):
        original_approvals = deepcopy(self.project.runner_approvals)

        def transfer_after_fresh_import(path, token, **kwargs):
            current = Project.objects.get(pk=self.project.pk)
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
            return {**self.repository, "owner": {"id": 43}}, {}

        self.read.side_effect = transfer_after_fresh_import
        response = self.source()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("Repository authority changed", response.json()["error"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.runner_approvals, original_approvals)
        self.assertFalse(self.run.evidence.exists())

    def test_authority_and_latest_tip_are_rechecked_after_unlocked_reads(self):
        depth = len(transaction.get_connection().atomic_blocks)

        def switch_during_blob(path, token, **kwargs):
            self.assertEqual(len(transaction.get_connection().atomic_blocks), depth)
            if path == self.blob_path:
                self.branch["commit"]["sha"] = "d" * 40
            return self.provider_read(path, token, **kwargs)

        self.read.side_effect = switch_during_blob
        self.assert_ineligible(self.source(), SOURCE_CHANGED)
        self.assertFalse(self.run.evidence.exists())
        with self.assertRaises(RunConflict):
            verify_analysis_source(self.runner, self.run.pk, self.token)
        self.branch["commit"]["sha"] = TIP

        def pause_during_blob(path, token, **kwargs):
            self.assertEqual(len(transaction.get_connection().atomic_blocks), depth)
            if path == self.blob_path:
                self.settings.paused = True
                self.settings.save(update_fields=["paused"])
            return self.provider_read(path, token, **kwargs)

        self.read.side_effect = pause_during_blob
        response = self.source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), PAUSED)
        self.assertFalse(self.run.evidence.exists())

    def test_source_rejects_credentials(self):
        for secret in (
            self.issue.get_secret()["secret"],
            self.runner_token,
            "ghp_" + "Ab0" * 12,
        ):
            with self.subTest(secret=secret):
                self.set_blob(f"# {secret}\n".encode())
                response = self.source()
                self.assert_ineligible(response, SOURCE_SECRET)
                self.assertNotIn(secret.encode(), response.content)
        self.assertFalse(self.run.evidence.exists())

    def test_provider_failures_distinguish_transient_errors_from_terminal_results(self):
        private = "private provider response details"
        self.read.side_effect = GitHubAPIError(private)
        response = self.source()
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json(), {"error": SOURCE_UNAVAILABLE})

        self.read.side_effect = GitHubResponseTooLarge(private)
        self.assert_ineligible(self.source(), SOURCE_TOO_BIG)

        self.read.side_effect = GitHubAPIError(private, rate_limited=True)
        self.assert_ineligible(self.source(), SOURCE_RATE_LIMITED)
        with self.assertRaisesMessage(RunConflict, SOURCE_RATE_LIMITED):
            verify_analysis_source(self.runner, self.run.pk, self.token)
        self.assertFalse(self.run.evidence.exists())

    def test_check_only_reads_tip_and_rate_limit_stops_further_requests(self):
        response = self.post("check")
        self.assertEqual(response.json(), {"eligible": True})
        self.assertEqual(self.read_paths(), [REPOSITORY, BRANCH_PATH])
        self.read.reset_mock()
        self.read.side_effect = None
        self.read.return_value = self.repository, {"x-ratelimit-remaining": "0"}
        self.assert_ineligible(self.post("check"), SOURCE_RATE_LIMITED)
        self.assertEqual(self.read_paths(), [REPOSITORY])
        self.assertFalse(self.run.evidence.exists())

    def test_paused_claim_is_held_without_starting_a_read(self):
        self.settings.paused = True
        self.settings.save(update_fields=["paused"])
        response = self.post("check", claim_token=str(uuid4()))
        self.assertEqual(response.status_code, 409, response.content)
        response = self.source()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), PAUSED)
        response = self.post("check")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), PAUSED)
        with self.assertRaises(AnalysisPaused):
            verify_analysis_source(self.runner, self.run.pk, self.token)
        self.settings.enabled = False
        self.settings.save(update_fields=["enabled"])
        response = self.source()
        self.assertEqual(response.status_code, 409, response.content)
        self.read.assert_not_called()
        self.assertFalse(self.run.evidence.exists())

    def test_stale_claim_and_changed_profile_fail_before_github_access(self):
        response = self.post("check", claim_token=str(uuid4()))
        self.assertEqual(response.status_code, 409, response.content)
        profile = {**self.profile, "source_access": "candidate-write-only"}
        response = self.post("source", role_profile=profile)
        self.assertEqual(response.status_code, 400, response.content)
        self.read.assert_not_called()
        self.assertFalse(self.run.evidence.exists())

    def test_review_only_worker_proof_cannot_collect_analysis_source(self):
        profile = deepcopy(self.profile)
        del profile["qualification"]["checks"]["private_analysis_no_execution"]
        response = self.post("source", role_profile=profile)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("role_profile", response.json()["errors"])
        self.read.assert_not_called()
        self.assertFalse(self.run.evidence.exists())

    def test_probe_requires_a_digest_bound_result_and_refetches_only_pinned_blob(self):
        report = crash_report()
        response = self.post("probe", analysis_report=report)
        self.assertEqual(response.status_code, 409, response.content)
        self.read.assert_not_called()
        self.seed_agent_result(report)
        changed = deepcopy(report)
        changed["finding"]["probe"]["args"] = [[1]]
        response = self.post("probe", analysis_report=changed)
        self.assertEqual(response.status_code, 409, response.content)
        self.read.assert_not_called()

        source_digest = digest(probe_source(report, CODE.decode()))
        expected = {"eligible": True, "source_digest": source_digest}
        response = self.post("probe", analysis_report=report)
        self.assertEqual(response.json(), expected)
        self.assertEqual(
            self.read_paths(),
            [REPOSITORY, BRANCH_PATH, self.blob_path, REPOSITORY, BRANCH_PATH],
        )
        evidence = self.run.evidence.get(
            operation_id=uuid5(self.run.pk, "analysis_probe")
        )
        self.assertEqual(
            evidence.payload,
            {
                "source_digest": source_digest,
                "report_digest": native_contract.digest(report),
            },
        )
        self.assertEqual(self.post("probe", analysis_report=report).json(), expected)
        self.assertEqual(self.run.evidence.filter(kind="analysis_probe").count(), 1)

    def test_probe_rejects_source_mismatch_and_sensitive_report(self):
        report = crash_report()
        self.seed_agent_result(report, changed_export=True)
        response = self.post("probe", analysis_report=report)
        self.assertEqual(response.status_code, 409, response.content)
        report["finding"].update(sensitive=True, probe=None)
        self.assert_ineligible(
            self.post("probe", analysis_report=report), PROBE_INVALID
        )
        self.read.assert_not_called()
        self.assertFalse(self.run.evidence.filter(kind="analysis_probe").exists())

    def test_probe_rejects_invalid_blob_or_terminated_attempt(self):
        report = crash_report()
        self.seed_agent_result(report)
        self.blob["content"] = base64.b64encode(b"X" * len(CODE)).decode()
        self.assert_ineligible(
            self.post("probe", analysis_report=report), SOURCE_INCOMPLETE
        )
        self.read.reset_mock()
        self.run.evidence.create(
            operation_id=uuid4(), kind="native_termination", payload={}
        )
        response = self.post("probe", analysis_report=report)
        self.assertEqual(response.status_code, 409, response.content)
        self.read.assert_not_called()
        self.assertFalse(self.run.evidence.filter(kind="analysis_probe").exists())


class AnalysisFilingSourceTests(AnalysisSourceFixture, TestCase):
    filing_token = "fixture-publisher-breeze-441"

    def test_source_rejects_the_filing_only_publication_token(self):
        snapshot = self.run.configuration_snapshot
        self.assertEqual(snapshot["filing"]["credential_id"], self.publication.pk)
        self.assertNotIn("repository_credential_id", snapshot["effective"])
        self.assertNotIn(
            self.publication.pk,
            {reference["id"] for reference in snapshot["credential_references"]},
        )
        self.set_blob(f"# {self.filing_token}\n".encode())

        response = self.source()

        self.assert_ineligible(response, SOURCE_SECRET)
        self.assertIn(self.blob_path, self.read_paths())
        self.assertNotIn(self.filing_token.encode(), response.content)
        self.assertFalse(self.run.evidence.exists())


class AnalysisSamplingTests(SimpleTestCase):
    def test_each_utc_day_rotates_with_strict_file_and_byte_bounds(self):
        large = {"sha": "a" * 40, "size": MAX_ANALYSIS_BLOB}
        entries = [tree_entry(f"app/module{index:02}.py", large) for index in range(12)]
        tree = {"tree": entries, "sha": TREE, "truncated": False}
        first = _sample_tree(tree, TREE, "2026-12-01")
        second = _sample_tree(tree, TREE, "2026-12-02")
        self.assertEqual(len(first), 6)
        self.assertEqual(len(second), 6)
        self.assertFalse(set(first) & set(second))
        self.assertEqual(
            _sample_tree({**tree, "tree": entries[::-1]}, TREE, "2026-12-01"), first
        )
        for entry in entries:
            entry["size"] = 1
        self.assertEqual(len(_sample_tree(tree, TREE, "2026-12-01")), 8)
