import importlib.util
from copy import deepcopy
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from viberr_runner.factory_reviews import (
    FactoryBrowserCapture,
    FactoryReviewError,
    FactoryReviewLoop,
    collect_factory_paths,
    synthesis_sections,
)
from viberr_runner.factory_routing import default_configuration, route
from viberr_runner.client import APIError, ConflictError
from viberr_runner.native_contract import digest
from viberr_runner.native_sessions import NativeSessionError
from viberr_runner.native_validation import CandidateSource
from viberr_runner.native_workspace import (
    artifact_file,
    read_review_manifest,
    save_review_manifest,
)
from viberr_runner.policy import VIBERR_VALIDATION_PROFILE
from viberr_runner.recovery import ReconciliationRequired
from viberr_runner.review_batches import Change, Hunk, ReviewFile, partition_review
from viberr_runner.workspaces import WorkspaceError, git

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.contracts import Limits, Profile


def reviewer(verdict="pass", *, coverage=None):
    findings = []
    if verdict != "pass":
        findings = [
            {
                "id": "finding-1",
                "summary": "Handle missing input.",
                "evidence": ["module.py:12"],
                "criterion_ids": ["criterion-1"],
            }
        ]
    return {
        "verdict": verdict,
        "findings": findings,
        "coverage": ["criterion-1", "criterion-2"] if coverage is None else coverage,
    }


class Factory:
    def __init__(self):
        self.source = CandidateSource("c" * 40, "d" * 40, b"candidate")
        config = default_configuration()
        config["enabled"] = True
        context = {"id": str(uuid4()), "digest": "a" * 64}
        plan = {
            "id": str(uuid4()),
            "digest": "b" * 64,
            "document": {"acceptance_criteria": ["First behavior", "Second behavior"]},
        }
        self.state = {"round": 1, "stage": "review", "roles": {}, "artifacts": {}}
        self.host = SimpleNamespace(
            native={
                "factory": self.state,
                "context": context,
                "plan": plan,
                "candidate": {
                    "source_digest": self.source.digest,
                    "factory_paths": ["module.py"],
                    "workspace": {
                        "commit_sha": self.source.commit_sha,
                        "base_revision": "e" * 40,
                    },
                },
                "validation": {
                    "result_id": str(uuid4()),
                    "evidence": {"checks": "passed"},
                },
            },
            run_id=str(uuid4()),
            snapshot={
                "effective": {"factory": config},
                "execution_policy": {"validation_profile": VIBERR_VALIDATION_PROFILE},
            },
            workspace=lambda: SimpleNamespace(checkout=Path("/candidate")),
            save=Mock(),
            executor=Mock(),
            resources=Mock(),
            checkpoint=Mock(return_value=True),
            journal=SimpleNamespace(directory=Path("/private")),
            status=Mock(),
            policy=SimpleNamespace(
                cpu_limit=1,
                memory_mb=512,
                pids_limit=64,
                workspace_mb=64,
            ),
            stage_deadline=lambda field: "2030-01-01T00:00:00+00:00",
        )
        self.host.executor.logs.return_value = b"actual nonzero check diagnostic"
        self.host.native["validation"]["session"] = {
            "run_id": self.host.run_id,
            "source_digest": self.source.digest,
            "tree_sha": self.source.tree_sha,
        }
        self.state["artifacts"]["intake"] = {
            "document": {
                "payload": {
                    "verdict": "accept",
                    "risk": "low",
                    "surfaces": [],
                }
            }
        }
        self.state["artifacts"]["specification"] = {
            "document": {
                "payload": {
                    "criteria": ["First behavior", "Second behavior"],
                }
            }
        }
        self.calls = []
        self.results = {"reviewer-code": reviewer()}
        self.save_artifact(
            "build",
            {
                "summary": "Implemented both behaviors.",
                "criteria": ["criterion-1", "criterion-2"],
            },
            key="build:1",
        )
        self.save_artifact(
            "checks",
            {
                "validation_id": self.host.native["validation"]["result_id"],
                "state": "passed",
            },
            key="checks:1",
        )

    def save_artifact(self, role, payload, *, key, execution=None, source=None):
        source = source or self.source
        saved = {
            "id": str(uuid4()),
            "document": {
                "run_id": self.host.run_id,
                "role": role,
                "round": self.state["round"],
                "context_id": self.host.native["context"]["id"],
                "context_digest": self.host.native["context"]["digest"],
                "specification_id": self.host.native["plan"]["id"],
                "specification_digest": self.host.native["plan"]["digest"],
                "configuration_digest": digest(self.host.snapshot),
                "source_digest": source.digest,
                "tree_sha": source.tree_sha,
                "base_sha": self.host.native["candidate"]["workspace"]["base_revision"],
                "head_sha": source.commit_sha,
                "payload": deepcopy(payload),
            },
        }
        self.state["artifacts"][key] = saved
        return saved

    def specification_payload(self):
        return self.state["artifacts"]["specification"]["document"]["payload"]

    def run_role(self, role, *, key, payload=None, source=None):
        self.calls.append((role, key, payload))
        result = self.results.get(role)
        if callable(result):
            result = result(payload)
        if result is None or result.get("build_complete"):
            return result
        return self.save_artifact(role, result, key=key, source=source)


class FactoryReviewTests(unittest.TestCase):
    def test_uncited_removed_code_over_synthesis_limit_blocks_completion(self):
        old = (b"-value = 'Original value retained in API expectations.'\n",) * 2300
        new = (b"+value = 'Replacement value used by the candidate API.'\n",) * 2300
        files = [
            ReviewFile(
                Change(path, path, "100644", "100644", "a" * 40, "b" * 40, "M"),
                (Hunk(0, 0, old + new),),
            )
            for path in ("first.py", "second.py")
        ]
        plan = partition_review(
            base_sha="c" * 40,
            head_sha="d" * 40,
            tree_sha="e" * 40,
            files=files,
        )
        self.assertGreater(len(plan.batches), 1)
        with self.assertRaisesRegex(
            FactoryReviewError, "Required prior source sections exceed"
        ):
            synthesis_sections(plan, [{"references": []} for _ in plan.batches], None)

    def test_review_manifest_store_rejects_links_and_fifos_with_bounded_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = SimpleNamespace(directory=Path(directory))
            intent = str(uuid4())
            path = artifact_file(workspace, intent, "review-manifest.json")
            pending = path.with_suffix(".json.pending")
            os.mkfifo(pending, mode=0o600)
            save_review_manifest(workspace, intent, b"manifest", 16)
            save_review_manifest(workspace, intent, b"manifest", 16)
            self.assertTrue(pending.is_fifo())
            self.assertEqual(read_review_manifest(workspace, intent, 16), b"manifest")
            with self.assertRaises(WorkspaceError):
                read_review_manifest(workspace, intent, 4)
            path.unlink()
            os.mkfifo(path, mode=0o600)
            with self.assertRaises(WorkspaceError):
                save_review_manifest(workspace, intent, b"manifest", 16)
            path.unlink()
            target = Path(directory) / "target"
            target.write_bytes(b"protected")
            path.symlink_to(target)
            with self.assertRaises(OSError):
                save_review_manifest(workspace, intent, b"manifest", 16)
            self.assertEqual(target.read_bytes(), b"protected")

    def test_review_manifest_recovers_after_interruption_at_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = SimpleNamespace(directory=Path(directory))
            intent = str(uuid4())
            path = artifact_file(workspace, intent, "review-manifest.json")
            replace_file = os.replace

            def publish_then_interrupt(saved, destination):
                replace_file(saved, destination)
                raise InterruptedError("Fixture stopped at manifest publication.")

            with patch(
                "viberr_runner.native_workspace.os.replace", publish_then_interrupt
            ):
                with self.assertRaises(InterruptedError):
                    save_review_manifest(workspace, intent, b"manifest", 16)
            self.assertEqual(path.stat().st_nlink, 1)
            save_review_manifest(workspace, intent, b"manifest", 16)
            self.assertEqual(read_review_manifest(workspace, intent, 16), b"manifest")
            with self.assertRaisesRegex(WorkspaceError, "immutable"):
                save_review_manifest(workspace, intent, b"different", 16)

    def test_synthesis_fallback_retains_uncited_prior_executable_mode(self):
        mode_change = Change(
            "execute.py", "execute.py", "100644", "100755", "a" * 40, "a" * 40, "M"
        )
        addition = Change(None, "new.py", None, "100644", None, "b" * 40, "A")
        plan = partition_review(
            base_sha="c" * 40,
            head_sha="d" * 40,
            tree_sha="e" * 40,
            files=[
                ReviewFile(mode_change, ()),
                ReviewFile(addition, (Hunk(0, 0, (b"+print('new')\n",) * 100),)),
            ],
        )
        with patch("viberr_runner.factory_reviews.MAX_SYNTHESIS_PATCH_BYTES", 1024):
            (mode,) = synthesis_sections(
                plan, [{"references": []} for _ in plan.batches], None
            )
        self.assertEqual(mode["old_path"], "execute.py")
        self.assertIn("old mode 100644\nnew mode 100755", mode["patch"])

    def setUp(self):
        self.factory = Factory()
        self.loop = FactoryReviewLoop(self.factory)
        self.loop.source = Mock(return_value=self.factory.source)
        self.paths = patch(
            "viberr_runner.factory_reviews.git", return_value="module.py\x00"
        )
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.capabilities = patch(
            "viberr_runner.factory_reviews.require_route_capabilities"
        )
        self.capabilities.start()
        self.addCleanup(self.capabilities.stop)

    def decision(self, payload):
        return {
            "verdict": "ready",
            "rationale": "The complete current chain passed.",
            "artifact_ids": [entry["id"] for entry in payload["required_artifacts"]],
        }

    def test_passing_checks_route_code_review_before_separate_decision(self):
        self.factory.results["decision"] = self.decision
        self.assertEqual(self.loop.step(), "continue")
        self.assertEqual(self.factory.calls[0][0], "reviewer-code")
        self.assertEqual(self.factory.state["stage"], "decision")
        self.assertEqual(self.loop.step(), "continue")
        self.assertEqual(
            [entry[0] for entry in self.factory.calls], ["reviewer-code", "decision"]
        )
        self.assertEqual(self.factory.host.native["phase"], "delivery")
        self.assertTrue(self.factory.state["current_decision"])

    def nonvisual_project_review(self, ui_result):
        host = self.factory.host
        host.snapshot["project_setup_version"] = 1
        host.native["candidate"]["factory_visual_paths"] = {}
        host.native["validation"]["session"]["purpose"] = "independent"
        self.factory.results.update(
            {
                "reviewer-code": reviewer(),
                "reviewer-security": reviewer(),
                "reviewer-ux": reviewer(),
                "reviewer-ui": ui_result,
                "decision": self.decision,
            }
        )
        for role in ("build", "checks"):
            self.factory.state["artifacts"][f"{role}:1"]["document"][
                "configuration_digest"
            ] = digest(host.snapshot)

    def test_nonvisual_project_ui_confirmation_reaches_decision_and_publication(self):
        from viberr_runner.factory_delivery import require_review_chain

        self.nonvisual_project_review({**reviewer(), "visual_impact": "none"})
        self.assertEqual(self.loop.step(), "continue")
        self.assertEqual(self.loop.step(), "continue")
        self.assertEqual(self.factory.host.native["phase"], "delivery")
        roles = [
            "build",
            "checks",
            "routing",
            "reviewer-code",
            "reviewer-security",
            "reviewer-ux",
            "reviewer-ui",
            "decision",
        ]
        records = [deepcopy(self.loop.artifact(role)) for role in roles]
        for sequence, record in enumerate(records, 1):
            document = record["document"]
            record["sequence"] = sequence
            if document["role"] in {
                "build",
                "decision",
                "reviewer-code",
                "reviewer-security",
                "reviewer-ux",
                "reviewer-ui",
            }:
                document["execution"] = {
                    field: str(uuid4())
                    for field in (
                        "session_id",
                        "operation_id",
                        "intent_id",
                        "result_id",
                    )
                }
        binding = {
            key: value
            for key, value in records[0]["document"].items()
            if key not in {"role", "round", "payload", "execution"}
        }
        result = require_review_chain(records, binding, ["criterion-1", "criterion-2"])
        self.assertEqual(result["decision_id"], records[-1]["id"])

    def test_nonvisual_project_ui_pass_without_confirmation_cannot_authorize_decision(
        self,
    ):
        self.nonvisual_project_review(reviewer())
        with self.assertRaisesRegex(FactoryReviewError, "must confirm"):
            self.loop.step()
        self.assertEqual(self.factory.state["stage"], "review")
        self.assertNotIn("decision", [role for role, *_ in self.factory.calls])

    def test_failed_gate_saves_actual_diagnostic_and_dispatches_no_reviewers(self):
        self.loop.repair = Mock(return_value="continue")
        self.assertEqual(
            self.loop.validated(
                {
                    "state": "failed",
                    "check_id": "tests",
                    "operation": {"operation_id": str(uuid4())},
                }
            ),
            "continue",
        )
        self.assertEqual(self.factory.calls, [])
        self.assertIn("actual nonzero", self.loop.repair.call_args.args[1])
        self.assertEqual(
            self.loop.artifact("checks")["document"]["payload"]["state"], "failed"
        )

    def test_missing_passing_gate_prevents_any_review(self):
        self.factory.state["artifacts"].pop("checks:1")
        with self.assertRaisesRegex(FactoryReviewError, "passing independent"):
            self.loop.step()
        self.assertEqual(self.factory.calls, [])

    def test_missing_trusted_workspace_paths_prevents_routing(self):
        self.factory.host.native["candidate"].pop("factory_paths")
        with self.assertRaisesRegex(FactoryReviewError, "changed-path inventory"):
            self.loop.step()
        self.assertEqual(self.factory.calls, [])

    def test_noncanonical_attested_paths_prevent_routing(self):
        self.factory.host.native["candidate"]["factory_paths"] = [
            "module.py",
            "module.py",
        ]
        with self.assertRaisesRegex(
            FactoryReviewError, "attestation must be canonical"
        ):
            self.loop.step()

    def test_missing_native_validation_evidence_prevents_review(self):
        self.factory.host.native["validation"].pop("evidence")
        with self.assertRaisesRegex(FactoryReviewError, "native validation evidence"):
            self.loop.step()

    def test_check_artifact_cannot_reference_another_protected_validation_receipt(self):
        self.factory.host.native["validation"]["result_id"] = str(uuid4())
        with self.assertRaisesRegex(
            FactoryReviewError, "current protected validation receipt"
        ):
            self.loop.step()
        self.assertEqual(self.factory.calls, [])

    def test_check_artifact_cannot_reuse_validation_from_another_source(self):
        self.factory.host.native["validation"]["session"]["source_digest"] = "f" * 64
        with self.assertRaisesRegex(
            FactoryReviewError, "current protected validation receipt"
        ):
            self.loop.step()
        self.assertEqual(self.factory.calls, [])

    def test_partial_review_barrier_does_not_advance_or_repeat_completed_role(self):
        self.factory.state["artifacts"]["intake"]["document"]["payload"]["surfaces"] = [
            "security"
        ]
        self.assertEqual(self.loop.step(), "running")
        self.assertEqual(self.factory.state["stage"], "review")
        self.factory.results["reviewer-security"] = reviewer()
        self.assertEqual(self.loop.step(), "continue")
        calls = [entry[0] for entry in self.factory.calls]
        self.assertEqual(calls.count("reviewer-code"), 1)
        self.assertNotIn("decision", calls)

    def test_changes_wait_for_all_reviewers_and_feed_all_findings_to_repair(self):
        self.factory.state["artifacts"]["intake"]["document"]["payload"]["surfaces"] = [
            "security"
        ]
        self.factory.results["reviewer-code"] = reviewer("changes")
        self.factory.results["reviewer-security"] = reviewer("changes")
        self.loop.repair = Mock(return_value="continue")
        self.assertEqual(self.loop.step(), "continue")
        self.assertEqual(
            [call[0] for call in self.factory.calls],
            ["reviewer-code", "reviewer-security"],
        )
        self.assertIn("reviewer-code finding-1", self.loop.repair.call_args.args[1])
        self.assertIn("reviewer-security finding-1", self.loop.repair.call_args.args[1])

    def test_blocked_review_is_terminal_without_starting_a_judge(self):
        self.factory.results["reviewer-code"] = reviewer("blocked")
        with self.assertRaisesRegex(FactoryReviewError, "Required review blocked"):
            self.loop.step()
        self.assertEqual([call[0] for call in self.factory.calls], ["reviewer-code"])

    def test_stale_review_source_is_rejected(self):
        saved = self.factory.save_artifact(
            "reviewer-code", reviewer(), key="reviewer-code:1"
        )
        saved["document"]["source_digest"] = "f" * 64
        with self.assertRaisesRegex(FactoryReviewError, "another candidate or round"):
            self.loop.step()

    def test_stale_review_round_is_rejected(self):
        saved = self.factory.save_artifact(
            "reviewer-code", reviewer(), key="reviewer-code:1"
        )
        saved["document"]["round"] = 2
        with self.assertRaisesRegex(FactoryReviewError, "another candidate or round"):
            self.loop.step()

    def test_passing_review_must_cover_all_specification_criteria(self):
        self.factory.results["reviewer-code"] = reviewer(coverage=["criterion-1"])
        with self.assertRaisesRegex(FactoryReviewError, "every criterion"):
            self.loop.step()

    def test_passing_review_cannot_waive_its_own_findings(self):
        result = reviewer("changes")
        result["verdict"] = "pass"
        self.factory.results["reviewer-code"] = result
        with self.assertRaisesRegex(FactoryReviewError, "without unresolved findings"):
            self.loop.step()

    def test_unknown_review_criterion_is_rejected(self):
        result = reviewer("changes")
        result["findings"][0]["criterion_ids"] = ["invented"]
        self.factory.results["reviewer-code"] = result
        with self.assertRaisesRegex(FactoryReviewError, "unknown criterion"):
            self.loop.step()

    def test_extra_review_result_fields_are_rejected(self):
        self.factory.results["reviewer-code"]["waive_checks"] = True
        with self.assertRaisesRegex(FactoryReviewError, "exact result schema"):
            self.loop.step()

    def test_extra_finding_fields_are_rejected(self):
        result = reviewer("changes")
        result["findings"][0]["waived"] = True
        self.factory.results["reviewer-code"] = result
        with self.assertRaisesRegex(FactoryReviewError, "exact result schema"):
            self.loop.step()

    def test_protected_path_change_blocks_without_reviewer_calls(self):
        self.factory.host.native["candidate"]["factory_paths"] = ["test.sh"]
        with self.assertRaisesRegex(FactoryReviewError, "protected validation"):
            self.loop.step()
        self.assertEqual(self.factory.calls, [])

    def test_ui_and_security_routes_require_real_browser_before_any_review(self):
        self.factory.state["artifacts"]["intake"]["document"]["payload"]["surfaces"] = [
            "ui",
            "security",
        ]
        with patch.object(FactoryBrowserCapture, "step", return_value=None):
            self.assertEqual(self.loop.step(), "running")
        self.assertEqual(self.factory.calls, [])

    def test_actual_browser_reference_is_only_sent_to_visual_roles(self):
        self.factory.state["artifacts"]["intake"]["document"]["payload"]["surfaces"] = [
            "ui",
            "security",
        ]
        for role in ("reviewer-security", "reviewer-ux", "reviewer-ui"):
            self.factory.results[role] = reviewer()
        capture = {
            "operation_id": str(uuid4()),
            "archive_digest": "9" * 64,
            "receipts": [{"sha256": "8" * 64}],
        }
        with patch.object(FactoryBrowserCapture, "step", return_value=capture):
            self.assertEqual(self.loop.step(), "continue")
        self.assertEqual(len(self.factory.calls), 4)
        for role, _key, payload in self.factory.calls:
            if role in {"reviewer-ui", "reviewer-ux"}:
                self.assertEqual(
                    set(payload["browser_capture"]), {"operation_id", "archive_digest"}
                )
            else:
                self.assertIsNone(payload["browser_capture"])

    def test_kotlin_logic_and_js_unit_tests_dispatch_only_code_review(self):
        self.factory.host.native["candidate"].update(
            factory_paths=["lib/Codec.kt", "tests/codec.test.js"],
            factory_visual_paths={},
        )
        with patch.object(FactoryBrowserCapture, "step") as browser:
            self.assertEqual(self.loop.step(), "continue")
        browser.assert_not_called()
        self.assertEqual([entry[0] for entry in self.factory.calls], ["reviewer-code"])

    def test_missing_native_proof_blocks_before_any_reviewer_or_browser(self):
        self.factory.host.native["candidate"].update(
            factory_paths=["lib/MainScreen.kt", "static/ui.js"], factory_visual_paths={}
        )
        with patch.object(FactoryBrowserCapture, "step") as browser:
            with self.assertRaisesRegex(
                FactoryReviewError, "Required native visual proof is missing"
            ):
                self.loop.step()
        browser.assert_not_called()
        self.assertEqual(self.factory.calls, [])

    @unittest.skipUnless(
        SDK_AVAILABLE, "Install native-runtime extras for candidate archives"
    )
    def test_automatic_web_proof_cannot_invoke_the_legacy_application_harness(self):
        from viberr_executor.artifacts import pack

        self.factory.host.snapshot["project_setup_version"] = 1
        for files in (
            {"web.js": (0o644, b"document.body.hidden = true;")},
            {"viberr_app/settings.py": (0o644, b"project settings")},
        ):
            source = CandidateSource(
                self.factory.source.commit_sha,
                self.factory.source.tree_sha,
                pack(files),
            )
            with patch.object(FactoryBrowserCapture, "step") as browser:
                with self.assertRaisesRegex(
                    ValueError, "Qualify an offline browser verification setup"
                ):
                    self.loop.capture_visual({"visual_requirements": ["web"]}, source)
            browser.assert_not_called()

    @unittest.skipUnless(
        SDK_AVAILABLE, "Install native-runtime extras for candidate archives"
    )
    def test_only_fixed_viberr_with_its_harness_can_run_the_legacy_browser(self):
        from viberr_executor.artifacts import pack
        from viberr_executor.validation_profile import STDLIB_PROFILE_ID

        routing = route(
            self.factory.host.snapshot["effective"]["factory"],
            self.factory.state["artifacts"]["intake"]["document"]["payload"],
            ["static/screen.js"],
            visual_paths={},
        )
        self.factory.save_artifact(
            "routing", routing, key="routing:1", source=self.factory.source
        )
        without_harness = CandidateSource(
            self.factory.source.commit_sha,
            self.factory.source.tree_sha,
            pack({"screen.html": (0o644, b"<p>Screen</p>")}),
        )
        with_harness = CandidateSource(
            self.factory.source.commit_sha,
            self.factory.source.tree_sha,
            pack({"viberr_app/settings.py": (0o644, b"# settings")}),
        )
        with patch.object(
            FactoryBrowserCapture, "step", return_value={"archive_digest": "a" * 64}
        ) as browser:
            with self.assertRaisesRegex(
                ValueError, "no supported browser harness for this project"
            ):
                self.loop.capture_visual(routing, without_harness)
            browser.assert_not_called()
            self.assertEqual(
                self.loop.capture_visual(routing, with_harness),
                {"web": {"archive_digest": "a" * 64}},
            )
            browser.assert_called_once_with(with_harness)

        self.factory.host.snapshot["execution_policy"][
            "validation_profile"
        ] = STDLIB_PROFILE_ID
        with (
            patch(
                "viberr_executor.artifacts.unpack",
                side_effect=AssertionError("Inspect the candidate archive"),
            ),
            patch.object(FactoryBrowserCapture, "step") as browser,
            self.assertRaisesRegex(
                ValueError, "unavailable for this fixed validation recipe"
            ),
        ):
            self.loop.capture_visual(routing, with_harness)
        browser.assert_not_called()

    def test_native_proof_is_required_by_review_decision_and_sent_to_ui_roles(self):
        self.factory.host.native["candidate"].update(
            factory_paths=["lib/MainScreen.kt"], factory_visual_paths={}
        )
        self.factory.results.update(
            {"reviewer-ux": reviewer(), "reviewer-ui": reviewer()}
        )
        self.factory.results["decision"] = self.decision
        reference = {"operation_id": str(uuid4()), "artifact_digest": "f" * 64}
        with patch(
            "viberr_runner.factory_reviews.native_reference", return_value=reference
        ):
            with patch.object(FactoryBrowserCapture, "step") as browser:
                self.assertEqual(self.loop.step(), "continue")
        browser.assert_not_called()
        self.assertEqual(
            [payload.get("native_capture") for _, _, payload in self.factory.calls],
            [None, reference, reference],
        )
        self.assertEqual(self.loop.step(), "continue")
        self.assertIn(
            self.factory.state["artifacts"]["visual:1"]["id"],
            [entry["id"] for entry in self.factory.calls[-1][2]["required_artifacts"]],
        )

    def test_resumed_review_cannot_replace_its_recorded_native_capture(self):
        self.factory.host.native["candidate"].update(
            factory_paths=["lib/MainScreen.kt"], factory_visual_paths={}
        )
        self.factory.results["reviewer-code"] = None
        first = {"operation_id": str(uuid4()), "artifact_digest": "f" * 64}
        replacement = {**first, "artifact_digest": "5" * 64}
        with patch(
            "viberr_runner.factory_reviews.native_reference",
            side_effect=[first, replacement],
        ):
            self.assertEqual(self.loop.step(), "running")
            with self.assertRaisesRegex(
                FactoryReviewError, "original candidate capture"
            ):
                self.loop.step()
        self.assertEqual(len(self.factory.calls), 1)

    def test_decision_cannot_skip_a_required_reviewer(self):
        self.loop.step()
        self.factory.state["artifacts"].pop("reviewer-code:1")
        with self.assertRaisesRegex(
            FactoryReviewError, "every current routed reviewer"
        ):
            self.loop.step()

    def test_decision_must_reference_complete_current_gate_and_reviews(self):
        self.loop.step()
        self.factory.results["decision"] = {
            "verdict": "ready",
            "rationale": "looks fine",
            "artifact_ids": [str(uuid4())],
        }
        with self.assertRaisesRegex(FactoryReviewError, "complete current gate"):
            self.loop.step()

    def test_unresolved_decision_never_delivers(self):
        self.loop.step()

        def unresolved(payload):
            result = self.decision(payload)
            result["verdict"] = "unresolved"
            return result

        self.factory.results["decision"] = unresolved
        with self.assertRaisesRegex(FactoryReviewError, "decision is unresolved"):
            self.loop.step()
        self.assertNotEqual(self.factory.host.native.get("phase"), "delivery")

    def test_new_round_cannot_reuse_old_checks_or_reviews(self):
        self.loop.step()
        self.factory.state.update(round=2, stage="review")
        with self.assertRaisesRegex(FactoryReviewError, "passing independent"):
            self.loop.step()

    def test_passing_checks_cannot_authorize_an_extra_builder_round(self):
        with self.assertRaisesRegex(FactoryReviewError, "actual failed check artifact"):
            self.loop.repair("checks", "Please retry anyway")

    def test_passing_reviews_cannot_authorize_an_extra_builder_round(self):
        self.loop.step()
        with self.assertRaisesRegex(
            FactoryReviewError, "concrete current review changes"
        ):
            self.loop.repair("reviews", "Please retry anyway")

    def test_builder_uses_spec_and_previous_diagnostics_then_imports_actual_export(
        self,
    ):
        self.factory.state["stage"] = "build"
        self.factory.host.native["repair_diagnostic"] = "Fix finding-1"
        self.factory.state["roles"]["build:1"] = {
            "request": {"operation_id": str(uuid4())}
        }
        self.factory.results["build"] = {"build_complete": True}
        self.assertEqual(self.loop.step(), "continue")
        self.assertEqual(self.factory.host.native["phase"], "import_candidate")
        self.assertEqual(self.factory.calls[0][2]["diagnostics"], "Fix finding-1")
        self.assertEqual(
            self.factory.calls[0][2]["specification"],
            self.factory.specification_payload(),
        )
        self.assertIsNot(
            self.factory.host.native["agent"], self.factory.state["roles"]["build:1"]
        )

    def test_imported_candidate_requires_a_successful_builder_receipt(self):
        self.factory.state["artifacts"].pop("build:1")
        with self.assertRaisesRegex(FactoryReviewError, "builder receipt"):
            self.loop.candidate_imported(self.factory.source)

    def builder_receipt(self):
        self.factory.state["artifacts"].pop("build:1")
        data = {
            "successful": True,
            "execution": {"intent_id": str(uuid4())},
            "intent_id": str(uuid4()),
            "export_digest": self.factory.source.digest,
            "role_result": {
                "summary": "Updated implementation.",
                "criteria": ["criterion-1", "criterion-2"],
            },
        }
        self.factory.state["roles"]["build:1"] = data
        self.factory.host.native["candidate"].update(
            agent_intent_id=data["intent_id"], export_digest=data["export_digest"]
        )
        return data

    def test_imported_candidate_cannot_use_another_builder_export_receipt(self):
        data = self.builder_receipt()
        data["export_digest"] = "f" * 64
        with self.assertRaisesRegex(
            FactoryReviewError, "differs from its builder receipt"
        ):
            self.loop.candidate_imported(self.factory.source)

    def test_imported_builder_must_map_every_saved_criterion(self):
        self.builder_receipt()["role_result"]["criteria"] = ["criterion-1"]
        with self.assertRaisesRegex(
            FactoryReviewError, "every saved specification criterion"
        ):
            self.loop.candidate_imported(self.factory.source)

    def test_imported_builder_cannot_return_malformed_criterion_mapping(self):
        self.builder_receipt()["role_result"]["criteria"] = [{"id": "criterion-1"}]
        with self.assertRaisesRegex(
            FactoryReviewError, "every saved specification criterion"
        ):
            self.loop.candidate_imported(self.factory.source)

    def test_oversized_review_diff_blocks_without_reviewer_dispatch(self):
        with patch(
            "viberr_runner.factory_reviews.git", return_value="x" * (128 * 1024 + 1)
        ):
            with self.assertRaises(FactoryReviewError):
                self.loop.review()
        self.assertEqual(self.factory.calls, [])


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for native executor tests"
)
class RealGitRoutingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.checkout = Path(directory.name)
        git(["init", "-b", "main"], self.checkout)
        git(["config", "user.name", "Factory tests"], self.checkout)
        git(["config", "user.email", "factory@example.invalid"], self.checkout)
        git(["config", "diff.renames", "true"], self.checkout)
        self.factory = Factory()
        self.factory.host.workspace = lambda: SimpleNamespace(checkout=self.checkout)
        self.loop = FactoryReviewLoop(self.factory)

    def rename(self, original):
        path = self.checkout / original
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("preserved content\n")
        git(["add", "."], self.checkout)
        git(["commit", "-m", "base"], self.checkout)
        base = git(["rev-parse", "HEAD"], self.checkout)
        git(["mv", original, "ordinary.py"], self.checkout)
        git(["commit", "-m", "rename"], self.checkout)
        source = CandidateSource.from_git(
            self.checkout, git(["rev-parse", "HEAD"], self.checkout)
        )
        self.factory.source = source
        self.factory.host.native["candidate"] = {
            "source_digest": source.digest,
            "factory_paths": collect_factory_paths(
                self.checkout, base, source.commit_sha
            ),
            "workspace": {"base_revision": base, "commit_sha": source.commit_sha},
        }
        self.assertEqual(
            git(
                ["diff", "--name-status", "-M", base, source.commit_sha], self.checkout
            ).split()[0],
            "R100",
        )

    def test_security_rename_retains_required_security_review(self):
        self.rename("credentials/secret.py")
        self.assertEqual(
            self.factory.host.native["candidate"]["factory_paths"],
            ["credentials/secret.py", "ordinary.py"],
        )
        with patch("viberr_runner.factory_reviews.require_route_capabilities"):
            routed = self.loop.routing()
        self.assertIn("reviewer-security", routed["required_reviewers"])

    def test_ui_rename_retains_required_visual_reviews(self):
        self.rename("templates/page.html")
        with patch("viberr_runner.factory_reviews.require_route_capabilities"):
            routed = self.loop.routing()
        self.assertIn("reviewer-ux", routed["required_reviewers"])
        self.assertIn("reviewer-ui", routed["required_reviewers"])

    def test_protected_rename_blocks_routing(self):
        self.rename("test.sh")
        with self.assertRaisesRegex(FactoryReviewError, "protected validation"):
            self.loop.routing()
        self.assertNotIn("routing:1", self.factory.state["artifacts"])

    def test_review_diff_contains_both_sides_of_the_actual_rename(self):
        self.rename("credentials/secret.py")
        difference = self.loop.candidate_diff()
        self.assertIn("--- a/credentials/secret.py", difference["patch"])
        self.assertIn("+++ b/ordinary.py", difference["patch"])
        self.assertEqual(difference["head_sha"], self.factory.source.commit_sha)

    def test_collector_preserves_leading_whitespace_in_git_paths(self):
        self.rename(" leading.py")
        self.assertEqual(
            self.factory.host.native["candidate"]["factory_paths"],
            [" leading.py", "ordinary.py"],
        )


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for native executor tests"
)
class BrowserCaptureTests(unittest.TestCase):
    def setUp(self):
        self.factory = Factory()
        self.host = self.factory.host
        self.profile = Profile(
            "browser-ui",
            1,
            "sha256:" + "a" * 64,
            "validation",
            ("python", "-m", "browser"),
            Limits(),
        )
        self.host.executor.capabilities.return_value = {
            "profiles": [
                {**self.profile.data(), "profile_digest": self.profile.digest},
            ]
        }
        self.host.executor.upload.side_effect = lambda kind, content: {
            "sha256": "f" * 64
        }
        self.capture = FactoryBrowserCapture(self.host, self.factory.state)
        self.identity = {
            "runtime": "compose-slot-v2",
            "protocol_version": 2,
            "instance_id": str(uuid4()),
            "worker_boot": str(uuid4()),
            "binding_digest": "d" * 64,
        }
        self.host.executor.prepare.return_value = {"execution_identity": self.identity}

    def test_missing_browser_profile_blocks(self):
        self.host.executor.capabilities.return_value = {"profiles": []}
        with self.assertRaisesRegex(FactoryReviewError, "unavailable"):
            self.capture.step(self.factory.source)

    def test_browser_operation_identity_is_journaled_before_dispatch(self):
        def status(operation):
            return {
                "operation_id": operation,
                "state": "not-started",
                "execution_identity": self.identity,
            }

        self.host.executor.status.side_effect = status
        self.assertIsNone(self.capture.step(self.factory.source))
        data = self.factory.state["browser"]["1"]
        self.assertEqual(data["manifest"]["source_digest"], self.factory.source.digest)
        self.host.executor.start.assert_called_once_with(data["operation_id"])
        self.host.resources.dispatch.assert_called_once_with(
            self.host.run_id, data["operation_id"]
        )

    def test_unknown_browser_operation_is_not_replaced(self):
        self.host.executor.status.side_effect = lambda operation: {
            "operation_id": operation,
            "state": "unknown",
        }
        with self.assertRaises(ReconciliationRequired):
            self.capture.step(self.factory.source)
        original = self.factory.state["browser"]["1"]["operation_id"]
        with self.assertRaises(ReconciliationRequired):
            self.capture.step(self.factory.source)
        self.assertEqual(self.factory.state["browser"]["1"]["operation_id"], original)
        self.host.executor.start.assert_not_called()

    def test_changed_candidate_cannot_reuse_browser_operation(self):
        self.host.executor.status.side_effect = lambda operation: {
            "operation_id": operation,
            "state": "running",
            "execution_identity": self.identity,
        }
        self.capture.step(self.factory.source)
        changed = CandidateSource("e" * 40, "d" * 40, b"new candidate")
        with self.assertRaisesRegex(FactoryReviewError, "different candidate"):
            self.capture.step(changed)

    def test_failed_browser_exit_blocks_review(self):
        self.host.executor.status.side_effect = lambda operation: {
            "operation_id": operation,
            "state": "exited",
            "descendants_terminated": True,
            "result": {"exit_code": 1},
            "execution_identity": self.identity,
        }
        with patch("viberr_runner.factory_reviews.receipt_summary", return_value={}):
            with self.assertRaisesRegex(FactoryReviewError, "failed or did not stop"):
                self.capture.step(self.factory.source)

    def test_browser_profile_cannot_exceed_frozen_resource_policy(self):
        self.host.policy.memory_mb = 256
        with self.assertRaisesRegex(FactoryReviewError, "exceed the frozen"):
            self.capture.step(self.factory.source)
        self.host.executor.start.assert_not_called()

    def test_browser_operation_cannot_move_to_a_replacement_worker_boot(self):
        self.host.executor.status.side_effect = lambda operation: {
            "operation_id": operation,
            "state": "running",
            "execution_identity": self.identity,
        }
        self.capture.step(self.factory.source)
        replacement = {**self.identity, "worker_boot": str(uuid4())}
        self.host.executor.prepare.return_value = {"execution_identity": replacement}
        with self.assertRaisesRegex(ReconciliationRequired, "worker identity changed"):
            self.capture.step(self.factory.source)
        self.host.executor.start.assert_not_called()

    def completed(self):
        self.host.executor.status.side_effect = lambda operation: {
            "operation_id": operation,
            "state": "exited",
            "descendants_terminated": True,
            "result": {"exit_code": 0},
            "execution_identity": self.identity,
        }
        self.host.executor.browser_result.return_value = (
            {"screenshots": []},
            b"sealed capture",
        )
        return {
            "run_id": self.host.run_id,
            "source_digest": self.factory.source.digest,
            "export_digest": self.factory.source.digest,
            "execution_identity": self.identity,
        }

    def test_successful_browser_import_uses_actual_worker_receipt_and_candidate(self):
        receipt = self.completed()
        frames = [{"sha256": "8" * 64}]
        with (
            patch(
                "viberr_runner.factory_reviews.receipt_summary", return_value=receipt
            ),
            patch(
                "viberr_runner.browser_receipts.import_worker_capture",
                create=True,
                return_value=frames,
            ) as imported,
        ):
            captured = self.capture.step(self.factory.source)
        self.assertEqual(captured["receipts"], frames)
        self.assertEqual(
            imported.call_args.kwargs["worker_binding"]["execution_identity"],
            self.identity,
        )
        self.assertEqual(
            imported.call_args.kwargs["binding"]["source_digest"],
            self.factory.source.digest,
        )

    def test_mutated_browser_candidate_blocks_before_import(self):
        receipt = self.completed()
        receipt["export_digest"] = "f" * 64
        with patch(
            "viberr_runner.factory_reviews.receipt_summary", return_value=receipt
        ):
            with self.assertRaisesRegex(FactoryReviewError, "changed its candidate"):
                self.capture.step(self.factory.source)

    def test_source_bound_browser_import_failure_blocks_reviews(self):
        receipt = self.completed()
        with (
            patch(
                "viberr_runner.factory_reviews.receipt_summary", return_value=receipt
            ),
            patch(
                "viberr_runner.browser_receipts.import_worker_capture",
                create=True,
                side_effect=ValueError("PNG differs"),
            ),
        ):
            with self.assertRaisesRegex(FactoryReviewError, "PNG differs"):
                self.capture.step(self.factory.source)


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for native executor tests"
)
class NativeFactoryTransitionTests(unittest.TestCase):
    def setUp(self):
        from viberr_runner.test_native_lifecycle import NativeLifecycleTests

        self.fixture = NativeLifecycleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.factory_type = Mock()
        module = SimpleNamespace(FactoryLifecycle=self.factory_type)
        self.module_patch = patch.dict(
            sys.modules, {"viberr_runner.factory_lifecycle": module}
        )
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)

    def enable_factory(self):
        snapshot = self.fixture.state["run"]["run"]["configuration_snapshot"]
        snapshot["effective"]["factory"] = {"enabled": True}

    def test_actual_native_validation_routes_to_factory_barrier_instead_of_delivery(
        self,
    ):
        self.fixture.advance("validation")
        self.enable_factory()
        callback = Mock(return_value="continue")
        with patch.object(FactoryReviewLoop, "validated", callback):
            for _ in range(30):
                self.fixture.engine().step(self.fixture.state)
                if callback.called:
                    break
        self.assertTrue(callback.called)
        self.assertEqual(callback.call_args.args[0]["state"], "passed")
        self.assertIn("result_id", self.fixture.state["native"]["validation"])
        self.assertNotEqual(self.fixture.state["native"]["phase"], "delivery")

    def test_actual_native_import_finalizes_builder_against_committed_candidate(self):
        self.fixture.advance("import_candidate")
        self.enable_factory()
        callback = Mock()
        with patch.object(FactoryReviewLoop, "candidate_imported", callback):
            self.assertEqual(self.fixture.engine().step(self.fixture.state), "continue")
        source = callback.call_args.args[0]
        self.assertEqual(
            source.digest, self.fixture.state["native"]["candidate"]["source_digest"]
        )
        self.assertEqual(
            source.commit_sha,
            self.fixture.state["native"]["candidate"]["workspace"]["commit_sha"],
        )

    def test_interrupted_legacy_workspace_import_keeps_its_original_payload(self):
        from viberr_runner.native_candidate import import_candidate

        self.fixture.advance("import_candidate")
        self.enable_factory()
        host = self.fixture.engine()
        host.state = self.fixture.state
        original = host.metadata_request

        def interrupt(path, data):
            if data.get("kind") == "native_workspace":
                raise TimeoutError("Workspace acknowledgement was interrupted.")
            return original(path, data)

        with patch.object(host, "metadata_request", side_effect=interrupt):
            with self.assertRaises(TimeoutError):
                import_candidate(host)
        request = next(
            value
            for value in host.native["metadata"].values()
            if value["kind"] == "native_workspace"
        )
        self.assertNotIn("factory_visual_paths", request["payload"])
        with patch.object(FactoryReviewLoop, "candidate_imported"):
            self.assertEqual(import_candidate(host), "continue")
        self.assertTrue(request["acknowledged"])
        self.assertNotIn("factory_visual_paths", host.native["candidate"])


@unittest.skipUnless(
    SDK_AVAILABLE, "Install the native-runtime extra for native executor tests"
)
class NativeFactoryEngineTests(unittest.TestCase):
    def setUp(self):
        from viberr_runner.test_factory_spec_sessions import (
            CRITERIA,
            FactorySpecSessionTests,
            RoleExecutor,
        )
        from viberr_runner.test_native_lifecycle import Executor
        from viberr_executor.artifacts import pack, result_manifest, unpack

        self.fixture = FactorySpecSessionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        fixture = self.fixture
        criterion_ids = [entry["id"] for entry in CRITERIA]
        self.criterion_ids = criterion_ids

        class BuildReviewExecutor(RoleExecutor):
            mutate_reviewer = False
            changes_once = False
            malformed_reviewer = False
            large_review = False
            cross_batch_defect = False
            batch_finding = False
            decision_pending = None

            def staged_reply(self, work, review, manifest):
                stage = work["review_stage"]
                data = work["previous_artifacts"]
                if stage["kind"] == "batch":
                    review.update(
                        summary=f"Check the exported and consumed row count in {data['review_batch']['paths']}.",
                        references=["cross_reader.py", "cross_schema.py"],
                    )
                    if self.batch_finding and stage["number"] == 1:
                        finding = reviewer("changes", coverage=[])["findings"][0]
                        finding.update(
                            id="local-finding",
                            criterion_ids=["answer-test"],
                            evidence=["answer.py:1"],
                        )
                        review.update(verdict="changes", findings=[finding])
                elif stage["kind"] == "synthesis":
                    reports = data["review_batches"]
                    paths = {path for batch in reports for path in batch["paths"]}
                    assert {"cross_reader.py", "cross_schema.py"} <= paths and len(
                        reports
                    ) > 1
                    assert any(
                        "cross_reader.py" in batch["report"]["references"]
                        for batch in reports
                    )
                    sections = data["cross_batch_sections"]
                    old_reader = next(
                        section["patch"]
                        for section in sections
                        if section["old_path"] == "cross_reader.py"
                    )
                    removed = next(
                        line
                        for line in old_reader.splitlines()
                        if line.startswith("-    return row[")
                    )
                    assert old_reader.index(removed) > 2048
                    new_schema = next(
                        (
                            section["patch"]
                            for section in sections
                            if section["new_path"] == "cross_schema.py"
                        ),
                        None,
                    )
                    if new_schema is None:
                        files = unpack(self.artifacts[manifest["source_digest"]])
                        new_schema = files["cross_schema.py"][1].decode()
                    produced = next(
                        line
                        for line in new_schema.splitlines()
                        if line.lstrip("+").startswith("    return {'")
                    )
                    expected, actual = removed.split("'")[1], produced.split("'")[1]
                    if expected != actual:
                        review.update(
                            verdict="changes",
                            findings=[
                                {
                                    "id": "row-count-contract",
                                    "summary": f"The prior reader expects {expected} while the producer emits {actual}.",
                                    "evidence": [
                                        "cross_reader.py:852 (base)",
                                        "cross_schema.py:2",
                                    ],
                                    "criterion_ids": ["answer-test"],
                                }
                            ],
                        )

            def add_large_change(self, files):
                padding = (
                    b"# Includes realistic context for a large candidate review.\n"
                    * 1350
                )
                files["cross_reader.py"] = (
                    0o644,
                    b"# Revised caller for the shared row contract.\n" * 850
                    + b"def read(row):\n    return next(iter(row.values()))\n",
                )
                key = b"count" if self.cross_batch_defect else b"total"
                files["cross_schema.py"] = (
                    0o644,
                    b"def produce(value):\n    return {'"
                    + key
                    + b"': value}\n"
                    + padding,
                )

            def start(self, operation):
                manifest = self.manifests[operation]
                if not manifest["profile_id"].startswith("factory-"):
                    return Executor.start(self, operation)
                role = manifest["profile_id"].removeprefix("factory-")
                if role.startswith("reviewer-"):
                    self.results[role] = reviewer(coverage=criterion_ids)
                    context = json.loads(self.artifacts[manifest["context_digest"]])
                    work = json.loads(
                        context["prompt"].split("Quoted task data: ", 1)[1]
                    )
                    if "review_stage" in work:
                        self.staged_reply(work, self.results[role], manifest)
                    if self.malformed_reviewer:
                        self.results[role].pop("coverage")
                    if self.changes_once:
                        self.results[role] = reviewer("changes", coverage=criterion_ids)
                        self.results[role]["findings"][0]["criterion_ids"] = [
                            "answer-test"
                        ]
                        self.changes_once = False
                if role == "decision":
                    state = fixture.state["native"]["factory"]
                    number = state["round"]
                    routing = state["artifacts"][f"routing:{number}"]["document"][
                        "payload"
                    ]
                    roles = ["checks", "routing", *routing["required_reviewers"]]
                    self.results[role] = {
                        "verdict": "ready",
                        "rationale": "Every required gate passed.",
                        "artifact_ids": [
                            state["artifacts"][f"{name}:{number}"]["id"]
                            for name in roles
                        ],
                    }
                    if self.decision_pending is not None:
                        self.results[role][
                            "pending_verification"
                        ] = self.decision_pending
                self.mutate_source = self.mutate_reviewer and role.startswith(
                    "reviewer-"
                )
                result = super().start(operation)
                if role == "build":
                    source = self.artifacts[manifest["source_digest"]]
                    files = unpack(source)
                    files["answer.py"] = (
                        0o644,
                        f"answer = {len(self.started)}\n".encode(),
                    )
                    if self.large_review:
                        self.add_large_change(files)
                    self.outputs[operation] = pack(files)
                    self.states[operation]["result"]["artifact"] = result_manifest(
                        source, self.outputs[operation]
                    )
                    result = self.status(operation)
                return result

        fixture.executor = BuildReviewExecutor(fixture.profile)
        fixture.executor.results["build"] = {
            "summary": "Updated answer behavior.",
            "criteria": criterion_ids,
        }
        config = fixture.state["run"]["run"]["configuration_snapshot"]["effective"][
            "factory"
        ]
        fixture.state["run"]["run"]["configuration_snapshot"]["effective"][
            "factory"
        ] = {
            **default_configuration(),
            **config,
        }

    def advance(self, predicate):
        for _ in range(100):
            self.fixture.step()
            if predicate():
                return
            if self.fixture.queue.finishes:
                self.fail(str(self.fixture.queue.finishes[-1]))
        self.fail("Factory native engine did not reach its expected stage.")

    def roles(self):
        return [
            self.fixture.executor.manifests[operation]["profile_id"].removeprefix(
                "factory-"
            )
            for operation in self.fixture.executor.started
            if self.fixture.executor.manifests[operation]["profile_id"].startswith(
                "factory-"
            )
        ]

    def enable_complete_review(self, *, large=True):
        snapshot = self.fixture.state["run"]["run"]["configuration_snapshot"]
        snapshot["factory_review_evidence_version"] = 2
        snapshot["factory_review_coverage_version"] = 1
        self.fixture.executor.large_review = large
        if large:
            workspace = self.fixture.workspace
            checkout = workspace.checkout
            (checkout / "cross_reader.py").write_bytes(
                b"# Original caller for the shared row contract.\n" * 850
                + b"def read(row):\n    return row['total']\n"
            )
            git(["add", "cross_reader.py"], checkout)
            git(
                [
                    "-c",
                    "user.name=fixture",
                    "-c",
                    "user.email=fixture@example.test",
                    "commit",
                    "-m",
                    "Original reader",
                ],
                checkout,
            )
            revision = git(["rev-parse", "HEAD"], checkout)
            for ref in ("refs/heads/main", "refs/remotes/origin/main"):
                git(["update-ref", ref, revision], checkout)
            workspace = replace(workspace, base_revision=revision)
            self.fixture.workspace = workspace
            (workspace.directory / "workspace.json").write_text(
                json.dumps({**asdict(workspace), "directory": str(workspace.directory)})
            )

    def first_batch(self):
        native = self.fixture.state["native"]
        return native["factory"]["roles"].get("reviewer-code:1:batch:1", {})

    def test_documented_intake_and_batched_review_survive_restart(self):
        from viberr_runner.test_factory_spec_sessions import (
            DEVICE_DOC_TEXT,
            DEVICE_DOC_URL,
        )

        self.enable_complete_review()
        fetch, receipt = self.fixture.documented_device_issue()
        self.fixture.executor.results["build"]["criteria"] = self.criterion_ids
        self.advance(lambda: bool(self.fixture.queue.factory_artifacts))
        self.fixture.state = self.fixture.journal.load()
        intake = self.fixture.state["native"]["factory"]["artifacts"]["intake"]
        self.assertEqual(intake["document"]["payload"]["documentation"], [receipt])

        self.advance(lambda: self.roles().count("reviewer-code") == 2)
        first = self.first_batch()
        operation = first["request"]["operation_id"]
        self.assertTrue(first["successful"])
        self.assertEqual(first["request"]["review_stage"]["kind"], "batch")
        self.assertNotIn("prompt", first["request"])
        self.assertNotIn("role_result", first)
        self.fixture.state = self.fixture.journal.load()
        self.advance(lambda: self.fixture.state["native"]["phase"] == "delivery")

        fetch.assert_called_once_with(DEVICE_DOC_URL)
        self.assertEqual(self.roles().count("intake"), 1)
        self.assertEqual(self.fixture.executor.started.count(operation), 1)
        self.assertEqual(self.roles().count("reviewer-code"), 3)
        factory = self.fixture.state["native"]["factory"]
        self.assertEqual(factory["artifacts"]["intake"], intake)
        coverage = factory["artifacts"]["reviewer-code:1"]["document"]["payload"][
            "review_coverage"
        ]
        self.assertEqual(coverage["batches"][0]["operation_id"], operation)
        for role in ("specification", "build", "reviewer-code"):
            prefix = "factory-" + role
            index = next(
                index
                for index, identity in enumerate(self.fixture.executor.started)
                if self.fixture.executor.manifests[identity]["profile_id"] == prefix
            )
            _, _, quoted = self.fixture.started_prompt(index).partition(
                "Quoted task data: "
            )
            references = json.loads(quoted).get("documentation")
            if role == "reviewer-code":
                self.assertIsNone(references)
            else:
                self.assertEqual(
                    references, [{"url": DEVICE_DOC_URL, "text": DEVICE_DOC_TEXT}]
                )

    def test_factory_finish_recovers_when_catalog_becomes_withheld_at_report_time(self):
        from viberr_runner.delivery import DeliveryError
        from viberr_runner.native_delivery import NativeDelivery

        fixture = self.fixture
        self.enable_complete_review(large=False)
        fetch, receipt = fixture.documented_device_issue(factory=True)
        fixture.executor.results["build"]["criteria"] = self.criterion_ids
        github, transport = fixture.publication_provider()
        with patch("viberr_runner.native_delivery.factory_delivery_barrier") as barrier:
            self.advance(lambda: fixture.state["native"]["phase"] == "delivery")
            self.advance(
                lambda: fixture.state["native"]["metadata"]
                .get("termination", {})
                .get("acknowledged")
            )
            self.assertTrue(barrier.called)
            barrier.reset_mock()
            barrier.side_effect = DeliveryError(
                "Factory review evidence became unavailable."
            )
            run = fixture.state["run"]["run"]
            visible = {**run, "state": "active"}
            withheld = fixture.withheld_run()
            fixture.host.checkpoint = lambda **_: False
            with (
                patch.object(
                    NativeDelivery,
                    "clients",
                    side_effect=AssertionError("Contacted GitHub"),
                ),
                patch.object(
                    fixture.queue,
                    "reconcile",
                    side_effect=[
                        {"run": visible},
                        APIError("Unavailable"),
                        {"run": withheld},
                    ],
                ),
            ):
                with self.assertRaisesRegex(
                    ReconciliationRequired, "completion is unavailable"
                ):
                    fixture.step()
                self.assertEqual(fixture.queue.finishes, [])
                self.assertNotIn("failure", fixture.state["native"])
                self.assertEqual(fixture.step(), "reporting_pending")
            barrier.assert_called_once()
        self.assertEqual(fixture.queue.finishes[0]["outcome"], "delivered")
        self.assertEqual(
            fixture.queue.finishes[0]["result_url"], github.pull_request["url"]
        )
        self.assertEqual(fixture.journal.load()["run"]["run"], withheld)
        fetch.assert_called_once_with(receipt["url"])
        self.assertEqual((transport.pushes, github.creates), (1, 1))

    def test_large_candidate_checks_cross_batch_contract_and_preserves_local_findings(
        self,
    ):
        self.enable_complete_review()
        self.fixture.executor.cross_batch_defect = True
        self.fixture.executor.batch_finding = True
        self.advance(
            lambda: self.fixture.state["native"].get("factory", {}).get("round") == 2
        )
        native = self.fixture.state["native"]
        review = native["factory"]["artifacts"]["reviewer-code:1"]["document"]
        self.assertEqual(review["payload"]["verdict"], "changes")
        self.assertEqual(
            [finding["id"] for finding in review["payload"]["findings"]],
            ["batch-1:local-finding", "synthesis:row-count-contract"],
        )
        self.assertEqual(self.roles().count("reviewer-code"), 3)
        self.assertNotIn("decision", self.roles())
        self.assertEqual(len(review["payload"]["review_coverage"]["batches"]), 2)
        self.assertIn("row-count-contract", native["repair_diagnostic"])

    def test_large_candidate_batch_crosses_source_refreshes_while_worker_is_busy(self):
        self.enable_complete_review()
        self.advance(lambda: self.roles().count("reviewer-code") == 1)
        executor, queue = self.fixture.executor, self.fixture.queue
        operation = self.first_batch()["request"]["operation_id"]
        terminal = executor.states[operation]
        starts = list(executor.started)
        executor.active = operation
        executor.states[operation] = {
            "operation_id": operation,
            "state": "running",
            "execution_identity": terminal["execution_identity"],
        }
        now = time.time()
        clock = SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
        with (
            patch("viberr_runner.native_lifecycle.time", clock),
            patch.object(queue, "request", wraps=queue.request) as requests,
        ):
            for _ in range(2):
                now += 31
                self.fixture.state = self.fixture.journal.load()
                self.assertEqual(self.fixture.step(), "running")
                recovery = self.fixture.state["native"]["factory"]["recovery"]
                record = recovery["operations"][operation]
                self.assertEqual(record["state"], "running")
                self.assertEqual(executor.started, starts)
            refreshes = [
                call
                for call in requests.call_args_list
                if call.args[1].endswith("/source/refresh/")
            ]
        self.assertEqual(len(refreshes), 2)

        executor.states[operation] = terminal
        executor.active = None
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(executor.started.count(operation), 1)
        self.assertEqual(self.roles().count("reviewer-code"), 3)

    def test_running_single_review_and_decision_recheck_exact_role_registration(self):
        from viberr_runner.factory_lifecycle import FactoryLifecycle

        self.enable_complete_review(large=False)
        executor = self.fixture.executor
        for role in ("reviewer-code", "decision"):
            self.advance(lambda: self.roles()[-1:] == [role])
            operation = executor.started[-1]
            terminal = executor.states[operation]
            executor.active = operation
            executor.states[operation] = {
                "operation_id": operation,
                "state": "running",
                "execution_identity": terminal["execution_identity"],
            }
            engine = self.fixture.engine()
            engine.state = self.fixture.journal.load()
            review = FactoryReviewLoop(FactoryLifecycle(engine))
            method = review.decision if role == "decision" else review.review
            self.assertEqual(method(), "running")
            capabilities = executor.capabilities()
            entry = capabilities["factory_roles"].pop(role)
            with (
                self.subTest(role=role, change="missing"),
                patch.object(executor, "capabilities", return_value=capabilities),
                self.assertRaisesRegex(NativeSessionError, role),
            ):
                method()
            entry["qualification"]["proof_digest"] = "a" * 64
            capabilities["factory_roles"][role] = entry
            with (
                self.subTest(role=role, change="different proof"),
                patch.object(executor, "capabilities", return_value=capabilities),
                self.assertRaisesRegex(ReconciliationRequired, "registration changed"),
            ):
                method()
            self.assertEqual(executor.started.count(operation), 1)
            executor.states[operation] = terminal
            executor.active = None
            self.fixture.state = self.fixture.journal.load()

    def test_paused_review_requires_current_role_before_source_refresh_and_resume(self):
        from viberr_runner.test_native_lifecycle import SubscriptionGate

        self.enable_complete_review(large=False)
        self.advance(lambda: self.roles()[-1:] == ["reviewer-code"])
        executor, host = self.fixture.executor, self.fixture.host
        operation = executor.started[-1]
        executor.active = operation
        executor.states[operation] = {
            "operation_id": operation,
            "state": "running",
            "execution_identity": executor.identity(),
        }
        executor.pause = Mock()
        executor.resume = Mock()
        usage = SubscriptionGate(self.fixture)
        usage.configuration["global"]["paused"] = True
        self.assertEqual(self.fixture.step(), "wait")
        executor.pause.assert_called_once_with(operation)
        usage.configuration["global"]["paused"] = False

        engine = self.fixture.engine()
        engine.state = self.fixture.journal.load()
        self.fixture.state = engine.state
        engine.native["source_checked_at"] = 0
        capabilities = executor.capabilities()
        missing = deepcopy(capabilities)
        missing["factory_roles"].pop("reviewer-code")
        with (
            patch.object(executor, "capabilities", return_value=missing),
            patch.object(host.client, "request", wraps=host.client.request) as requests,
            self.assertRaisesRegex(NativeSessionError, "reviewer-code"),
        ):
            engine.checkpoint(active_prompt=True)
        self.assertFalse(
            any(
                call.args[1].endswith("/source/refresh/")
                for call in requests.call_args_list
            )
        )
        executor.resume.assert_not_called()

        current = capabilities
        changed = deepcopy(capabilities)
        changed["factory_roles"]["reviewer-code"]["qualification"]["proof_digest"] = (
            "a" * 64
        )
        checkpoint = host.checkpoint

        def revoke_after_gate(**kwargs):
            nonlocal current
            allowed = checkpoint(**kwargs)
            if allowed and kwargs.get("resume"):
                current = changed
            return allowed

        engine.native["source_checked_at"] = time.time()
        with (
            patch.object(host, "checkpoint", side_effect=revoke_after_gate),
            patch.object(executor, "capabilities", side_effect=lambda: current),
            self.assertRaisesRegex(ReconciliationRequired, "registration changed"),
        ):
            engine.checkpoint(active_prompt=True)
        self.assertIs(current, changed)
        self.assertTrue(engine.native["paused"])
        executor.resume.assert_not_called()

        self.assertTrue(engine.checkpoint(active_prompt=True))
        executor.resume.assert_called_once_with(operation)
        self.assertFalse(engine.native["paused"])
        self.assertEqual(executor.started.count(operation), 1)

    def test_large_candidate_resumes_distinct_batches_for_every_required_reviewer(self):
        from viberr_runner.factory_coverage import MAX_BATCHED_RUN_OPERATIONS

        self.enable_complete_review()
        self.fixture.executor.results["intake"]["surfaces"] = ["security"]
        self.advance(lambda: self.roles().count("reviewer-code") == 2)
        first_operation = self.first_batch()["request"]["operation_id"]
        self.assertTrue(self.first_batch()["successful"])
        self.fixture.state = json.loads(json.dumps(self.fixture.state, sort_keys=True))
        engine = self.fixture.engine()
        self.fixture.step = lambda: engine.step(self.fixture.state)
        with patch(
            "viberr_runner.factory_reviews.MAX_SYNTHESIS_PATCH_BYTES", 128 * 1024
        ):
            self.advance(
                lambda: self.fixture.state["native"].get("phase") == "delivery"
            )
        self.assertEqual(self.fixture.executor.started.count(first_operation), 1)
        native = self.fixture.state["native"]
        roles = ["reviewer-code", "reviewer-security"]
        for role in roles:
            self.assertEqual(self.roles().count(role), 3)
            review = native["factory"]["artifacts"][f"{role}:1"]["document"]
            manifest = review["payload"]["review_coverage"]
            self.assertEqual(
                manifest["plan_digest"],
                native["candidate"]["review_plan"]["manifest_digest"],
            )
            self.assertEqual(
                review["execution"]["operation_id"],
                manifest["synthesis"]["operation_id"],
            )
        reviews = [
            entry
            for entry in self.fixture.queue.artifacts
            if entry["kind"] == "native_agent" and "review_report" in entry["data"]
        ]
        self.assertEqual(len(reviews), 6)
        self.assertEqual(len({entry["data"]["session_id"] for entry in reviews}), 6)
        self.assertEqual(
            {entry["data"]["receipt"]["source_digest"] for entry in reviews},
            {native["candidate"]["source_digest"]},
        )
        engine.terminate()
        stored_termination = native["metadata"]["termination"]
        termination = stored_termination["payload"]
        self.assertTrue(
            {entry["data"]["receipt"]["operation_id"] for entry in reviews}
            <= {entry["operation_id"] for entry in termination["operations"]}
        )
        envelope = {
            "operation_id": stored_termination["operation_id"],
            "claim_token": self.fixture.state["run"]["item"]["claim_token"],
            "kind": "native_termination",
        }
        self.assertLess(
            len(json.dumps({**envelope, "data": termination}).encode()), 65536
        )
        at_capacity = deepcopy(termination)
        largest_receipt = max(
            termination["operations"], key=lambda item: len(json.dumps(item))
        )
        largest_child = max(
            termination["local_processes"], key=lambda item: len(json.dumps(item))
        )
        for _ in range(MAX_BATCHED_RUN_OPERATIONS - len(at_capacity["operations"])):
            at_capacity["operations"].append(
                {**largest_receipt, "operation_id": str(uuid4())}
            )
            at_capacity["intent_ids"].append(str(uuid4()))
            at_capacity["local_processes"].append(
                {**largest_child, "operation_id": str(uuid4())}
            )
        self.assertLess(
            len(json.dumps({**envelope, "data": at_capacity}).encode()) + 4096, 65536
        )

    def test_small_candidate_still_uses_one_review_session(self):
        self.enable_complete_review(large=False)
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        native = self.fixture.state["native"]
        self.assertEqual(self.roles().count("reviewer-code"), 1)
        self.assertFalse(native["candidate"]["review_plan"]["requires_synthesis"])
        review = native["factory"]["artifacts"]["reviewer-code:1"]["document"]
        metadata = native["metadata"][
            "factory-result:" + review["execution"]["operation_id"]
        ]["payload"]
        intent = native["intents"][review["execution"]["intent_id"]]
        self.assertEqual(intent["data"]["factory"]["review_stage"]["kind"], "single")
        self.assertEqual(metadata["review_report"], review["payload"])
        self.assertEqual(metadata["report_digest"], digest(review["payload"]))
        self.assertNotIn(
            "review_coverage",
            native["factory"]["artifacts"]["reviewer-code:1"]["document"]["payload"],
        )

    def test_tampered_single_batch_report_blocks_decision(self):
        self.enable_complete_review(large=False)
        self.advance(
            lambda: self.fixture.state["native"].get("factory", {}).get("stage")
            == "decision"
        )
        native = self.fixture.state["native"]
        reviewer = native["factory"]["artifacts"]["reviewer-code:1"]
        reviewer["document"]["payload"]["coverage"].reverse()
        reviewer["digest"] = digest(reviewer["document"])
        self.advance(lambda: bool(self.fixture.queue.finishes))
        self.assertIn("report", native["failure"].lower())
        self.assertNotIn("decision", self.roles())

    def test_review_result_lost_response_recovers_after_restart_without_new_session(
        self,
    ):
        self.enable_complete_review()
        self.advance(lambda: self.roles().count("reviewer-code") == 1)
        worker_operation = self.first_batch()["request"]["operation_id"]
        request = self.fixture.queue.request
        committed = {}
        lookups = []

        def lose_response(method, path, payload=None):
            if (
                method == "GET"
                and committed
                and path.endswith(f"/operations/{committed['id']}/")
            ):
                lookups.append(path)
                if len(lookups) == 1:
                    raise APIError("Fixture interrupted native review result readback.")
                return {"response": committed["response"]}
            response = request(method, path, payload)
            if (
                payload
                and payload.get("kind") == "native_agent"
                and payload["data"]["receipt"]["operation_id"] == worker_operation
            ):
                committed.update(id=payload["operation_id"], response=response)
                raise APIError(
                    "Fixture lost the committed native review result response."
                )
            return response

        self.fixture.queue.request = lose_response
        with self.assertRaisesRegex(
            APIError, "interrupted native review result readback"
        ):
            self.fixture.step()
        self.fixture.state = self.fixture.journal.load()
        self.assertEqual(self.fixture.state["request"]["status"], "pending")
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(self.fixture.executor.started.count(worker_operation), 1)
        self.assertEqual(len(lookups), 2)
        self.assertEqual(
            sum(
                entry["operation_id"] == committed["id"]
                for entry in self.fixture.queue.artifacts
            ),
            1,
        )

    def test_running_decision_polls_after_restart_without_tracking_git_children(self):
        self.enable_complete_review()
        self.advance(lambda: self.roles().count("decision") == 1)
        decision_operation = self.fixture.executor.started[-1]
        state = self.fixture.executor.states[decision_operation]
        self.fixture.executor.states[decision_operation] = {
            "operation_id": decision_operation,
            "state": "running",
        }
        tracked = deepcopy(self.fixture.state["processes"])
        for _ in range(4):
            self.fixture.state = self.fixture.journal.load()
            self.assertEqual(self.fixture.step(), "running")
            self.assertEqual(self.fixture.state["processes"], tracked)
        self.fixture.executor.states[decision_operation] = state
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(self.roles().count("decision"), 1)

    def test_missing_or_swapped_batch_receipt_blocks_synthesis(self):
        self.enable_complete_review()
        self.advance(lambda: self.roles().count("reviewer-code") == 2)
        operation = self.first_batch()["request"]["operation_id"]
        metadata = self.fixture.state["native"]["metadata"]
        for altered in (None, "wrong-reviewer"):
            with self.subTest(altered=altered):
                key = "factory-result:" + operation
                original = metadata[key]
                if altered is None:
                    del metadata[key]
                else:
                    metadata[key] = {
                        **original,
                        "payload": {**original["payload"], "intent_id": str(uuid4())},
                    }
                try:
                    with self.assertRaises(ReconciliationRequired):
                        self.fixture.step()
                finally:
                    metadata[key] = original
                self.assertEqual(self.roles().count("reviewer-code"), 2)
                self.assertNotIn("decision", self.roles())

    def test_changed_checkout_blocks_next_batched_dispatch(self):
        self.enable_complete_review()
        self.advance(lambda: self.roles().count("reviewer-code") == 2)
        git(
            [
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=fixture@example.test",
                "commit",
                "--allow-empty",
                "-m",
                "Different candidate head",
            ],
            self.fixture.workspace.checkout,
        )
        self.advance(lambda: bool(self.fixture.queue.finishes))
        self.assertIn("checkout differs", self.fixture.state["native"]["failure"])
        self.assertEqual(self.roles().count("reviewer-code"), 2)
        self.assertNotIn("decision", self.roles())

    def test_exhausted_model_budget_stops_before_synthesis(self):
        self.enable_complete_review()
        self.advance(lambda: self.roles().count("reviewer-code") == 2)
        native = self.fixture.state["native"]
        operation = self.first_batch()["request"]["operation_id"]
        snapshot = self.fixture.state["run"]["run"]["configuration_snapshot"]
        native["factory"]["recovery"]["operations"][operation]["elapsed"] = snapshot[
            "global"
        ]["implementation_timeout_seconds"]
        self.advance(lambda: bool(self.fixture.queue.finishes))
        self.assertEqual(self.roles().count("reviewer-code"), 2)
        self.assertNotIn("decision", self.roles())
        self.assertIn("timeout exhausted", native["failure"].lower())

    def test_missing_subscription_window_waits_before_synthesis(self):
        from viberr_runner.test_native_lifecycle import SubscriptionGate

        self.enable_complete_review()
        usage = SubscriptionGate(self.fixture)
        self.advance(lambda: self.roles().count("reviewer-code") == 2)
        usage.five_hour = None
        self.fixture.step()
        native = self.fixture.state["native"]
        states = native["factory"]["roles"]
        synthesis = states["reviewer-code:1:synthesis"]["request"]["operation_id"]
        self.assertEqual(
            self.fixture.executor.status(synthesis)["state"], "not-started"
        )
        self.assertEqual(self.roles().count("reviewer-code"), 2)
        self.assertNotIn("reviewer-code:1", native["factory"]["artifacts"])
        self.assertEqual(
            self.fixture.state["gates"]["checkpoint"]["reasons"], ["usage_missing"]
        )
        usage.five_hour = 90
        self.advance(lambda: native.get("phase") == "delivery")
        self.assertEqual(self.roles().count("reviewer-code"), 3)
        self.assertIn(synthesis, self.fixture.executor.started)

    def test_subscription_is_rechecked_after_review_inputs_are_verified(self):
        from viberr_runner.test_native_lifecycle import SubscriptionGate

        self.enable_complete_review(large=False)
        usage = SubscriptionGate(self.fixture)
        self.advance(
            lambda: self.fixture.state["native"].get("factory", {}).get("stage")
            == "review"
        )
        verify = FactoryReviewLoop.review_dispatch_guard

        def verify_then_close_window(loop, source, plan):
            verify(loop, source, plan)
            usage.five_hour = None

        with patch.object(
            FactoryReviewLoop, "review_dispatch_guard", verify_then_close_window
        ):
            self.fixture.step()
        native = self.fixture.state["native"]
        reviewer = native["factory"]["roles"]["reviewer-code:1:single:1"]["request"][
            "operation_id"
        ]
        self.assertEqual(self.fixture.executor.status(reviewer)["state"], "not-started")
        self.assertEqual(
            self.fixture.state["gates"]["checkpoint"]["reasons"], ["usage_missing"]
        )
        usage.five_hour = 90
        self.advance(lambda: native.get("phase") == "delivery")
        self.assertEqual(self.fixture.executor.started.count(reviewer), 1)

    def test_prepared_factory_role_polls_do_not_accumulate_children(self):
        from viberr_runner.test_native_lifecycle import SubscriptionGate

        self.enable_complete_review(large=False)
        usage = SubscriptionGate(self.fixture)
        checkpoint = self.fixture.host.checkpoint
        deny_model = False

        def missing_at_model_checkpoint(**kwargs):
            if not deny_model or kwargs.get("checkpoint") != "model":
                return checkpoint(**kwargs)
            usage.five_hour = None
            try:
                return checkpoint(**kwargs)
            finally:
                usage.five_hour = 90

        self.fixture.host.checkpoint = missing_at_model_checkpoint
        for stage, key in (
            ("build", "build:1"),
            ("review", "reviewer-code:1:single:1"),
            ("decision", "decision:1"),
        ):
            self.advance(
                lambda: self.fixture.state["native"].get("factory", {}).get("stage")
                == stage
            )
            deny_model = True
            self.fixture.step()
            native = self.fixture.state["native"]
            operation = native["factory"]["roles"][key]["request"]["operation_id"]
            tracked = deepcopy(self.fixture.state["processes"])
            for _ in range(4):
                self.fixture.state = self.fixture.journal.load()
                self.fixture.step()
                self.assertEqual(
                    self.fixture.state["gates"]["checkpoint"]["reasons"],
                    ["usage_missing"],
                )
                self.assertEqual(
                    self.fixture.executor.status(operation)["state"], "not-started"
                )
                self.assertEqual(self.fixture.state["processes"], tracked)
            deny_model = False
            self.advance(lambda: operation in self.fixture.executor.started)
            self.assertEqual(self.fixture.executor.started.count(operation), 1)
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")

    def test_private_completion_rechecks_authenticated_single_review(self):
        self.enable_complete_review(large=False)
        self.fixture.state["run"]["run"]["configuration_snapshot"][
            "fix_intent"
        ] = "private"
        original = self.fixture.queue.request

        def private_source(method, path, payload=None):
            response = original(method, path, payload)
            if path.endswith("/secrets/") and payload["purpose"] == "issue":
                response["access_mode"] = "source-read-only"
            return response

        self.fixture.queue.request = private_source
        self.advance(
            lambda: self.fixture.state["native"].get("phase") == "finish_private_fix"
        )
        native = self.fixture.state["native"]
        reviewer = native["factory"]["artifacts"]["reviewer-code:1"]
        reviewer["document"]["payload"]["coverage"].reverse()
        reviewer["digest"] = digest(reviewer["document"])
        self.advance(lambda: bool(self.fixture.queue.finishes))
        self.assertIn("report", native["failure"].lower())
        self.assertFalse(
            any(
                entry["kind"] == "native_private_fix"
                for entry in self.fixture.queue.artifacts
            )
        )

    def test_changed_reviewer_requirements_cannot_reuse_a_completed_batch(self):
        self.enable_complete_review()
        self.advance(lambda: self.roles().count("reviewer-code") == 2)
        saved = self.fixture.state["native"]["factory"]["artifacts"]["routing:1"]
        saved["document"]["payload"]["required_reviewers"].append("reviewer-security")
        saved["digest"] = digest(saved["document"])
        with self.assertRaisesRegex(ReconciliationRequired, "inputs changed"):
            self.fixture.step()
        self.assertEqual(self.roles().count("reviewer-code"), 2)
        self.assertNotIn("decision", self.roles())

    def enable_followup(self):
        fixture = self.fixture
        workspace = fixture.workspace
        checkout = workspace.checkout
        git(
            [
                "-c",
                "user.name=viberr",
                "-c",
                "user.email=runner@localhost",
                "commit",
                "--allow-empty",
                "-m",
                "Original tested change",
            ],
            checkout,
        )
        head = git(["rev-parse", "HEAD"], checkout)
        fixture.state["run"]["run"]["configuration_snapshot"]["followup"] = {
            "run_id": str(uuid4()),
            "owner_id": 1,
            "pull_number": 19,
            "event": {"kind": "review", "id": 33, "attempt": 1, "digest": "a" * 64},
            "workspace": {
                "repository_id": 17,
                "repository": "owner/repo",
                "branch": workspace.branch_name,
                "base_branch": workspace.resolved_base_branch,
                "base_revision": workspace.base_revision,
                "tree_sha": git(["rev-parse", "HEAD^{tree}"], checkout),
                "commit_sha": head,
            },
        }
        criterion = {
            "id": "followup",
            "description": "Address the current pull request feedback and preserve the original task's accepted behavior.",
        }
        self.criterion_ids.append(criterion["id"])
        for role in ("intake", "specification"):
            fixture.executor.results[role]["criteria"].append(criterion)
        patcher = patch(
            "viberr_runner.native_lifecycle.NativeLifecycle.verify_followup",
            return_value="Add a regression case.",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return head

    def test_followup_runs_validation_and_required_reviews_before_delivery(self):
        head = self.enable_followup()
        self.fixture.executor.results["intake"]["surfaces"] = ["security"]
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(
            self.roles(),
            [
                "intake",
                "specification",
                "build",
                "reviewer-code",
                "reviewer-security",
                "decision",
            ],
        )
        native = self.fixture.state["native"]
        self.assertEqual(native["factory"]["round"], 1)
        self.assertEqual(native["agent"]["request"]["source_commit"], head)
        self.assertEqual(
            native["factory"]["artifacts"]["checks:1"]["document"]["payload"]["state"],
            "passed",
        )

    def test_followup_failed_checks_end_without_a_second_build(self):
        self.enable_followup()
        self.fixture.executor.validation_failures = 1
        self.advance(lambda: bool(self.fixture.queue.finishes))
        self.assertEqual(self.roles(), ["intake", "specification", "build"])
        self.assertEqual(self.fixture.state["native"]["factory"]["round"], 1)
        self.assertEqual(self.fixture.queue.finishes[0]["outcome"], "failed")

    def test_followup_required_review_changes_end_without_a_second_build(self):
        self.enable_followup()
        self.fixture.executor.changes_once = True
        self.advance(lambda: bool(self.fixture.queue.finishes))
        self.assertEqual(
            self.roles(), ["intake", "specification", "build", "reviewer-code"]
        )
        self.assertEqual(self.fixture.state["native"]["factory"]["round"], 1)
        self.assertEqual(self.fixture.queue.finishes[0]["outcome"], "failed")

    def test_actual_role_engine_imports_checks_reviews_then_decides(self):
        self.fixture.state["run"]["run"]["configuration_snapshot"][
            "factory_review_evidence_version"
        ] = 2
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(
            self.roles(),
            ["intake", "specification", "build", "reviewer-code", "decision"],
        )
        records = {
            entry["document"]["role"]: entry["document"]
            for entry in self.fixture.queue.factory_artifacts
        }
        source = self.fixture.state["native"]["candidate"]["source_digest"]
        for role in ("build", "checks", "routing", "reviewer-code", "decision"):
            self.assertEqual(records[role]["source_digest"], source)
            self.assertEqual(records[role]["round"], 1)
        self.assertEqual(records["checks"]["payload"]["state"], "passed")
        self.assertEqual(
            self.fixture.state["native"]["candidate"]["factory_paths"], ["answer.py"]
        )
        workspace = next(
            entry
            for entry in self.fixture.queue.artifacts
            if entry["kind"] == "native_workspace"
        )
        self.assertEqual(workspace["data"]["factory_paths"], ["answer.py"])
        self.assertEqual(self.fixture.queue.finishes, [])

    def publication_fixture(self, *, intake_pending, decision_pending):
        fixture = self.fixture
        fixture.automated_issue(factory=True)
        self.enable_complete_review(large=False)
        fixture.executor.results["intake"]["publication"] = {
            "action": "fix",
            "area": "data",
            "pending_verification": intake_pending,
        }
        fixture.executor.decision_pending = decision_pending
        github, transport = fixture.publication_provider()
        queue = fixture.queue
        original = queue.request
        run_path = f"/api/v1/runner/runs/{fixture.run_id}/"

        def detail(entry):
            return {
                **deepcopy(entry),
                **{
                    key: entry["document"][key]
                    for key in ("role", "round", "context_id", "specification_id")
                },
            }

        def request(method, path, payload=None, *, query=None):
            if method == "GET" and path == run_path:
                return {
                    "run": {"plan_reference": fixture.state["native"]["plan"]["id"]}
                }
            if method == "GET" and path.startswith(run_path + "plans/"):
                return {"plan": fixture.state["native"]["plan"]}
            if method == "GET" and path == run_path + "factory/artifacts/":
                after = query["after"]
                entries = [
                    detail(entry)
                    for entry in queue.factory_artifacts[after : after + 10]
                ]
                more = after + len(entries) < len(queue.factory_artifacts)
                return {
                    "artifacts": entries,
                    "has_more": more,
                    "next_after": after + len(entries),
                }
            if method == "GET" and path.startswith(run_path + "factory/artifacts/"):
                identity = path.rstrip("/").rsplit("/", 1)[-1]
                return {
                    "artifact": detail(
                        next(
                            entry
                            for entry in queue.factory_artifacts
                            if entry["id"] == identity
                        )
                    )
                }
            return original(method, path, payload)

        patcher = patch.object(queue, "request", side_effect=request)
        patcher.start()
        self.addCleanup(patcher.stop)
        return github, transport

    def test_current_review_and_explicit_ready_completion_permit_closing(self):
        github, transport = self.publication_fixture(
            intake_pending=[], decision_pending=[]
        )
        self.advance(lambda: self.fixture.state["native"]["phase"] == "delivery")
        self.assertEqual(self.fixture.step(), "continue")
        self.assertEqual(self.fixture.step(), "continue")
        self.assertEqual(github.contents["title"], "Fix data handling (#42)")
        self.assertEqual(github.contents["body"].splitlines()[0], "Fixes #42")
        self.assertEqual(github.contents["body"].count("<!-- viberr-publication:"), 1)
        self.assertEqual((transport.pushes, github.creates), (1, 1))
        self.assertEqual(self.roles().count("decision"), 1)

    def test_ready_decision_adds_final_verification_without_clearing_intake_work(self):
        github, _ = self.publication_fixture(
            intake_pending=["device"], decision_pending=["external-service"]
        )
        self.fixture.executor.results["specification"]["verification"].append(
            "Verify the integration against the target service."
        )
        self.advance(lambda: self.fixture.state["native"]["phase"] == "delivery")
        decision_index = next(
            index
            for index, operation in enumerate(self.fixture.executor.started)
            if self.fixture.executor.manifests[operation]["profile_id"]
            == "factory-decision"
        )
        decision = self.fixture.started_prompt(decision_index)
        self.assertIn("Verify the integration against the target service.", decision)
        self.assertEqual(self.fixture.step(), "continue")
        self.assertEqual(self.fixture.step(), "continue")
        body = github.contents["body"]
        self.assertEqual(body.splitlines()[0], "Refs #42")
        self.assertIn("Verify the affected behavior on physical hardware.", body)
        self.assertIn(
            "Verify the affected behavior against the target external service.", body
        )

    def test_ready_decision_without_completion_field_refers_to_issue(self):
        github, _ = self.publication_fixture(intake_pending=[], decision_pending=None)
        self.advance(lambda: self.fixture.state["native"]["phase"] == "delivery")
        self.assertEqual(self.fixture.step(), "continue")
        self.assertEqual(self.fixture.step(), "continue")
        body = github.contents["body"]
        self.assertEqual(body.splitlines()[0], "Refs #42")
        self.assertIn(
            "Confirm that the change satisfies the complete issue scope.", body
        )

    def test_inflight_legacy_decision_finishes_with_its_original_prompt(self):
        from viberr_runner.factory_lifecycle import FactoryLifecycle

        github, _ = self.publication_fixture(intake_pending=[], decision_pending=None)
        fixture = self.fixture
        self.advance(
            lambda: fixture.state["native"].get("factory", {}).get("stage")
            == "decision"
        )
        original = FactoryLifecycle.run_role

        def prepare_legacy(factory, role, **kwargs):
            if role == "decision":
                kwargs["payload"] = {
                    key: value
                    for key, value in kwargs["payload"].items()
                    if key != "publication_specification"
                }
            return original(factory, role, **kwargs)

        fixture.executor.lose_prepare = True
        with (
            patch.object(FactoryLifecycle, "run_role", prepare_legacy),
            self.assertRaises(ReconciliationRequired),
        ):
            fixture.step()
        fixture.state = fixture.journal.load()
        request = fixture.state["native"]["factory"]["roles"]["decision:1"]["request"]
        self.assertNotIn("publication_decision", request)
        self.advance(lambda: fixture.state["native"]["phase"] == "delivery")
        self.assertEqual(fixture.step(), "continue")
        self.assertEqual(fixture.step(), "continue")
        self.assertEqual(github.contents["body"].splitlines()[0], "Refs #42")
        self.assertEqual(self.roles().count("decision"), 1)

    def test_replaced_specification_stops_decision_before_dispatch(self):
        from viberr_runner.factory_lifecycle import FactoryLifecycle

        github, transport = self.publication_fixture(
            intake_pending=[], decision_pending=[]
        )
        fixture = self.fixture
        self.advance(
            lambda: fixture.state["native"].get("factory", {}).get("stage")
            == "decision"
        )
        engine = fixture.engine()
        engine.state = fixture.state
        spec = engine.native["factory"]["artifacts"]["specification"]
        changed = deepcopy(spec["document"])
        changed["payload"]["verification"] = ["An unrelated check passed."]
        with (
            patch.dict(spec, document=changed, digest=digest(changed)),
            self.assertRaisesRegex(
                FactoryReviewError, "exact saved specification artifact"
            ),
        ):
            FactoryReviewLoop(FactoryLifecycle(engine)).decision()
        self.assertNotIn("decision", self.roles())
        self.assertEqual((transport.pushes, github.creates), (0, 0))

    def test_base_refresh_preserves_prior_intake_and_decision_verification(self):
        from viberr_runner.native_delivery import NativeDelivery
        from viberr_runner.test_factory_generation import FactoryGenerationTests

        github, transport = self.publication_fixture(
            intake_pending=["device"], decision_pending=["external-service"]
        )
        fixture = self.fixture
        self.advance(lambda: fixture.state["native"]["phase"] == "delivery")
        generation = FactoryGenerationTests()
        generation.fixture, generation.advance = fixture, self.advance
        generation.observe_base_update()
        generation.change_base()
        github.base_revision = generation.new_base
        fixture.executor.results["intake"]["publication"]["pending_verification"] = []
        fixture.executor.decision_pending = []
        self.advance(lambda: fixture.state["native"]["phase"] == "delivery")
        current = fixture.state["native"]["factory"]["artifacts"]
        self.assertEqual(
            current["intake"]["document"]["payload"]["publication"][
                "pending_verification"
            ],
            [],
        )
        self.assertEqual(
            current["decision:2"]["document"]["payload"]["pending_verification"], []
        )
        prior_criteria = generation.old["factory"]["artifacts"]["specification"][
            "document"
        ]["payload"]["criteria"]
        self.assertEqual(
            current["specification"]["document"]["payload"]["criteria"], prior_criteria
        )
        self.assertEqual(fixture.step(), "continue")
        engine = fixture.engine()
        engine.state = fixture.state
        delivery = NativeDelivery(engine)
        archived = engine.native["factory_generations"][0]["factory"]["artifacts"][
            "decision:1"
        ]
        with patch.dict(archived, digest="0" * 64):
            _, unconfirmed = delivery.pull_contents(
                engine.native["candidate"]["workspace"], *delivery.verify()
            )
        self.assertEqual(unconfirmed.splitlines()[0], "Refs #42")
        self.assertIn(
            "Confirm that the change satisfies the complete issue scope.", unconfirmed
        )
        self.assertEqual(fixture.step(), "continue")
        body = github.contents["body"]
        self.assertEqual(body.splitlines()[0], "Refs #42")
        self.assertIn("Verify the affected behavior on physical hardware.", body)
        self.assertIn(
            "Verify the affected behavior against the target external service.", body
        )
        self.assertNotIn(
            "Confirm that the change satisfies the complete issue scope.", body
        )
        self.assertEqual((transport.pushes, github.creates), (1, 1))

    def test_actual_failed_checks_dispatch_no_reviewer_and_start_new_build_round(self):
        self.fixture.executor.validation_failures = 1
        self.advance(
            lambda: self.fixture.state["native"].get("factory", {}).get("round") == 2
        )
        self.assertEqual(self.roles(), ["intake", "specification", "build"])
        self.assertEqual(self.fixture.state["native"]["factory"]["stage"], "build")
        self.assertIn("failed", self.fixture.state["native"]["repair_diagnostic"])

    def test_actual_security_route_uses_distinct_read_only_review_sessions(self):
        self.fixture.executor.results["intake"]["surfaces"] = ["security"]
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(
            self.roles(),
            [
                "intake",
                "specification",
                "build",
                "reviewer-code",
                "reviewer-security",
                "decision",
            ],
        )
        state = self.fixture.state["native"]["factory"]
        code = state["artifacts"]["reviewer-code:1"]["document"]
        security = state["artifacts"]["reviewer-security:1"]["document"]
        self.assertNotEqual(
            code["execution"]["session_id"], security["execution"]["session_id"]
        )
        self.assertNotEqual(
            code["execution"]["operation_id"], security["execution"]["operation_id"]
        )
        self.assertEqual(code["source_digest"], security["source_digest"])
        self.assertEqual(code["specification_digest"], security["specification_digest"])

    def test_actual_malformed_reviewer_result_blocks_without_decision(self):
        self.fixture.executor.malformed_reviewer = True
        for _ in range(100):
            self.fixture.step()
            if self.fixture.queue.finishes:
                break
        self.assertTrue(self.fixture.queue.finishes)
        self.assertNotIn("decision", self.roles())
        self.assertNotIn(
            "reviewer-code:1", self.fixture.state["native"]["factory"]["artifacts"]
        )

    def test_actual_review_changes_repeat_import_gate_and_every_review(self):
        self.fixture.executor.changes_once = True
        self.advance(lambda: self.fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(
            self.roles(),
            [
                "intake",
                "specification",
                "build",
                "reviewer-code",
                "build",
                "reviewer-code",
                "decision",
            ],
        )
        state = self.fixture.state["native"]["factory"]
        self.assertEqual(state["round"], 2)
        self.assertNotEqual(
            state["artifacts"]["checks:1"]["document"]["source_digest"],
            state["artifacts"]["checks:2"]["document"]["source_digest"],
        )
        self.assertIn("finding-1", self.fixture.state["native"]["repair_diagnostic"])

    def set_mixed_factory(self):
        snapshot = self.fixture.state["run"]["run"]["configuration_snapshot"]
        snapshot["fix_review_routing"] = True
        effective = snapshot["effective"]
        effective.update(
            implementation_backend="opencode",
            implementation_credential_id=1,
            implementation_model="fixture-builder:latest",
            review_backend="codex",
            review_credential_id=7,
            review_model="fixture-review",
        )
        snapshot["credential_references"][0]["provider"] = "opencode"
        snapshot["credential_references"].append(
            {"id": 7, "provider": "codex", "secret_version": 3}
        )
        for role, options in effective["factory"]["roles"].items():
            options["model"] = (
                "fixture-review-override"
                if role == "reviewer-code"
                else (
                    "fixture-review"
                    if role.startswith("reviewer-") or role == "decision"
                    else "fixture-builder:latest"
                )
            )
        request = self.fixture.queue.request
        grants = []

        def scoped_credentials(method, path, payload=None):
            purpose = payload.get("purpose") if path.endswith("/secrets/") else None
            if purpose == "implementation":
                self.assertIn(
                    payload.get("role"), {None, "intake", "specification", "build"}
                )
                return {
                    "credential": {
                        "id": 1,
                        "provider": "opencode",
                        "kind": "connection",
                        "version": 2,
                    },
                    "material": {
                        "secret": json.dumps(
                            {
                                "provider": "ollama",
                                "base_url": "http://models.invalid:11434",
                            }
                        )
                    },
                }
            if purpose == "review":
                grants.append(payload["role"])
                self.assertIn(
                    payload["role"], {"reviewer-code", "reviewer-security", "decision"}
                )
                return {
                    "credential": {
                        "id": 7,
                        "provider": "codex",
                        "kind": "login",
                        "version": 3,
                    },
                    "material": {"secret": "selected-login-reference"},
                    "access_mode": "review-read-only",
                }
            return request(method, path, payload)

        self.fixture.queue.request = scoped_credentials
        return grants

    def test_mixed_factory_restarts_rejected_review_then_rechecks_the_repaired_candidate(
        self,
    ):
        from viberr_executor.compact_profiles import source_access

        grants = self.set_mixed_factory()
        fixture = self.fixture
        fixture.executor.changes_once = True
        self.advance(
            lambda: fixture.state["native"].get("factory", {}).get("stage") == "review"
        )
        fixture.executor.lose_start = True
        with self.assertRaises(ReconciliationRequired):
            fixture.step()
        fixture.state = fixture.journal.load()
        review_request = fixture.state["native"]["factory"]["roles"]["reviewer-code:1"][
            "request"
        ]
        review_operation = review_request["operation_id"]
        original_deadline = review_request["deadline"]
        self.advance(lambda: fixture.state["native"].get("phase") == "delivery")
        self.assertEqual(
            self.roles(),
            [
                "intake",
                "specification",
                "build",
                "reviewer-code",
                "build",
                "reviewer-code",
                "decision",
            ],
        )
        self.assertEqual(set(grants), {"reviewer-code", "decision"})
        factory = fixture.state["native"]["factory"]
        artifacts = factory["artifacts"]
        original = artifacts["reviewer-code:1"]["document"]
        final = artifacts["reviewer-code:2"]["document"]
        decision = artifacts["decision:2"]["document"]
        self.assertEqual(original["payload"]["verdict"], "changes")
        self.assertEqual(final["payload"]["verdict"], "pass")
        self.assertNotEqual(original["source_digest"], final["source_digest"])
        self.assertNotEqual(
            original["execution"]["session_id"], final["execution"]["session_id"]
        )
        self.assertEqual(
            final["source_digest"], artifacts["checks:2"]["document"]["source_digest"]
        )
        self.assertEqual(decision["source_digest"], final["source_digest"])
        self.assertNotIn(
            artifacts["reviewer-code:1"]["id"], decision["payload"]["artifact_ids"]
        )
        self.assertEqual(final["execution"]["model"], "fixture-review-override")
        self.assertEqual(original["execution"]["operation_id"], review_operation)
        record = factory["recovery"]["operations"][review_operation]
        self.assertEqual(record["deadline"], original_deadline)
        charges = fixture.state["budgets"][fixture.run_id]["charges"]
        self.assertEqual(charges[review_operation]["elapsed"], record["elapsed"])
        for operation in fixture.executor.started:
            profile = fixture.executor.manifests[operation]["profile_id"]
            if not profile.startswith("factory-"):
                self.assertNotIn(operation, fixture.executor.connections)
                continue
            selected = fixture.executor.connections[operation]
            if profile.startswith("factory-reviewer-") or profile == "factory-decision":
                self.assertEqual(source_access(profile), "read_only")
                self.assertEqual(
                    set(selected), {"provider", "credential_id", "login_digest"}
                )
                self.assertEqual(
                    (selected["provider"], selected["credential_id"]), ("codex", 7)
                )
            else:
                self.assertEqual(
                    set(selected), {"provider", "credential_id", "endpoint"}
                )
                self.assertEqual(
                    (selected["provider"], selected["credential_id"]), ("opencode", 1)
                )
        self.assertEqual(
            len(fixture.executor.started), len(set(fixture.executor.started))
        )

    def test_mixed_factory_review_authority_loss_stops_before_dispatch(self):
        self.set_mixed_factory()
        fixture = self.fixture
        self.advance(
            lambda: fixture.state["native"].get("factory", {}).get("stage") == "review"
        )
        request = fixture.queue.request

        def revoke_review(method, path, payload=None):
            if path.endswith("/secrets/") and payload["purpose"] == "review":
                raise ConflictError()
            return request(method, path, payload)

        fixture.queue.request = revoke_review
        self.advance(lambda: bool(fixture.queue.finishes))
        self.assertEqual(self.roles(), ["intake", "specification", "build"])
        self.assertEqual(fixture.queue.finishes[0]["outcome"], "failed")
        self.assertNotIn(
            "reviewer-code:1", fixture.state["native"]["factory"]["artifacts"]
        )

    def test_actual_reviewer_source_modification_never_produces_a_pass_or_decision(
        self,
    ):
        self.fixture.executor.mutate_reviewer = True
        for _ in range(100):
            self.fixture.step()
            if self.fixture.queue.finishes:
                break
        self.assertTrue(self.fixture.queue.finishes)
        self.assertNotIn("decision", self.roles())
        roles = [
            entry["document"]["role"] for entry in self.fixture.queue.factory_artifacts
        ]
        self.assertNotIn("reviewer-code", roles)


if __name__ == "__main__":
    unittest.main()
