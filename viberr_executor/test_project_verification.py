"""Frozen project verification binds behavioral subjects and exact acquired bytes."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from .artifacts import pack
from .contracts import Rejected, canonical, digest
from .project_setup import (
    _verification_context,
    _verification_observation,
    context_document,
    parse_request,
    validate_verification_report,
    verified_inputs_digest,
)
from .project_verification import (
    VerificationFailure,
    _behavior,
    _case,
    _check_scratch,
    _ordinary,
    requires_platform_evidence,
)


def proposal():
    return {
        "schema_version": 1,
        "inputs": [{"path": "case path", "sha256": "b" * 64}],
        "downloads": [],
        "setup": [],
        "handoff": [],
        "checks": [
            {
                "cwd": ".",
                "argv": ["${SOURCE}/case path"],
                "evidence": [],
                "behavior": {
                    "subject": "source/case path",
                    "cases": [
                        {"stdin": "2\n", "stdout": "four\n"},
                        {"stdin": "3\n", "stdout": "six\n"},
                    ],
                },
            }
        ],
    }


class VerificationContractTests(TestCase):
    def test_echo_and_unrelated_command_are_not_independent_behavior(self):
        request = proposal()
        check = request["checks"][0]
        check["behavior"]["cases"][0]["stdout"] = "\n  2"
        with self.assertRaisesRegex(Rejected, "echo"):
            parse_request(request)
        check["behavior"]["cases"][0]["stdout"] = "four"
        check["argv"] = ["some-tool", "ignored", "${SOURCE}/case path"]
        with self.assertRaisesRegex(Rejected, "directly invoke"):
            parse_request(request)

    def test_sealed_interpreter_can_bind_a_frozen_verifier_and_library(self):
        request = proposal()
        check = request["checks"][0]
        request["inputs"].append({"path": "test harness", "sha256": "a" * 64})
        check["verifier_inputs"] = ["test harness"]
        check["argv"] = [
            "image-interpreter",
            "${SOURCE}/test harness",
            "${SOURCE}/case path",
        ]
        self.assertEqual(parse_request(request), request)
        check["verifier_inputs"] = []
        with self.assertRaisesRegex(Rejected, "directly invoke"):
            parse_request(request)

    def test_report_requires_exact_distinct_frozen_launcher_and_operand(self):
        request = proposal()
        check = {
            "cwd": ".",
            "argv": ["image-runner", "${VERIFIERS}/run suite", "${SOURCE}/case path"],
            "evidence": [{"kind": "junit", "path": "scratch/results.xml"}],
            "helper": {"path": "run suite", "text": "protected suite invocation"},
            "subject": "source/case path",
        }
        request["checks"].append(check)
        self.assertEqual(parse_request(request), request)
        check["argv"][0] = "${TOOLS}/interpreter"
        with self.assertRaisesRegex(Rejected, "frozen verifier"):
            parse_request(request)
        check["argv"][0] = "image-runner"
        request["inputs"] = []
        with self.assertRaisesRegex(Rejected, "source verification subject"):
            parse_request(request)
        request["inputs"] = [{"path": "case path", "sha256": "b" * 64}]
        check["helper"]["path"] = "nested/${SOURCE}"
        with self.assertRaisesRegex(Rejected, "nested substitutions"):
            parse_request(request)

    def test_platform_descriptor_holds_without_a_committed_manifest(self):
        for evidence in (
            {
                "kind": "zip",
                "path": "scratch/build.apk",
                "required_entries": ["AndroidManifest.xml", "classes.dex"],
            },
            {
                "kind": "zip",
                "path": "scratch/build.zab",
                "required_entries": ["manifest.json"],
            },
        ):
            with self.subTest(evidence=evidence):
                self.assertTrue(
                    requires_platform_evidence({"checks": [{"evidence": [evidence]}]})
                )

    def test_worker_rejects_mutable_report_subject_without_inline_verifier(self):
        request = proposal()
        request["inputs"].extend(
            [
                {"path": "suite", "sha256": "a" * 64},
                {"path": "launcher", "sha256": "b" * 64},
            ]
        )
        request["checks"].append(
            {
                "cwd": ".",
                "argv": ["${SOURCE}/launcher", "${SOURCE}/suite"],
                "evidence": [{"kind": "junit", "path": "scratch/result.xml"}],
                "subject": "source/suite",
                "verifier_inputs": ["launcher"],
            }
        )
        receipt = {"operation_id": str(uuid4()), "receipt_digest": "c" * 64}
        binding = {
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "purpose": "independent",
            "baseline_digest": "d" * 64,
            "checks_digest": "e" * 64,
            "request_digest": "e" * 64,
            "verifier_digest": "e" * 64,
            "setup_operation_id": receipt["operation_id"],
            "setup_receipt_digest": receipt["receipt_digest"],
            "prior_receipts_digest": "e" * 64,
            "inputs_digest": "e" * 64,
        }
        with self.assertRaisesRegex(Rejected, "requires a protected suite"):
            _verification_context(
                binding, parse_request(request), [], [receipt], [], []
            )

    def test_changed_resolved_bytes_or_provenance_invalidates_binding(self):
        request = proposal()
        reference = {"operation_id": str(uuid4()), "receipt_digest": "a" * 64}
        artifact = {
            "url": "https://example.org/blob",
            "target": "tool",
            "size": 7,
            "sha256": "e" * 64,
            "provenance_digest": "f" * 64,
        }
        checks = request["checks"]
        verification = {
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "purpose": "independent",
            "baseline_digest": "c" * 64,
            "checks_digest": digest(canonical(checks)),
            "verifier_digest": digest(canonical([])),
            "request_digest": digest(canonical(request)),
            "setup_operation_id": reference["operation_id"],
            "setup_receipt_digest": reference["receipt_digest"],
            "prior_receipts_digest": digest(canonical([reference])),
            "inputs_digest": verified_inputs_digest([artifact]),
        }
        arguments = {
            "mode": "verify",
            "source_digest": "b" * 64,
            "policy_digest": "d" * 64,
            "worker_binding": "e" * 64,
            "prior_receipts": [reference],
            "verification": verification,
        }
        self.assertEqual(
            context_document(request, verified_inputs=[artifact], **arguments)[
                "verification"
            ],
            verification,
        )
        for field in ("sha256", "provenance_digest"):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(Rejected, "differs from its request"),
            ):
                context_document(
                    request,
                    verified_inputs=[{**artifact, field: "0" * 64}],
                    **arguments,
                )

    def test_report_rejects_all_skipped(self):
        row = {
            "check_digest": "a" * 64,
            "executable_sha256": "b" * 64,
            "exit_code": 0,
            "stdout_sha256": "c" * 64,
            "evidence_digest": "d" * 64,
            "evidence_count": 1,
            "counts": {
                "tests": 0,
                "skipped": 1,
                "errors": 0,
                "failures": 0,
                "issues": 0,
            },
            "behavior": None,
            "suite_subject_sha256": None,
            "controls": [],
        }
        report = {
            "schema_version": 1,
            "state": "passed",
            "binding_digest": "e" * 64,
            "replay_digest": "f" * 64,
            "checks": [row],
            "build_outputs": [],
        }
        with self.assertRaises(Rejected):
            validate_verification_report(
                report, binding_digest=report["binding_digest"]
            )

    def test_receipt_requires_every_bound_behavioral_control(self):
        request = proposal()
        check = request["checks"][0]
        check["argv"] = ["runner", "${VERIFIERS}/test", "${SOURCE}/case path"]
        check["helper"] = {"path": "test", "text": "fixture"}
        context = {
            "request": parse_request(request),
            "verification": {},
            "build_outputs": [],
        }
        cases = [
            {"exit_code": 0, "stdout_sha256": digest(item["stdout"].encode())}
            for item in check["behavior"]["cases"]
        ]
        row = {
            "check_digest": digest(canonical(check)),
            "executable_sha256": "a" * 64,
            "exit_code": 0,
            "stdout_sha256": digest(canonical(cases)),
            "evidence_digest": digest(canonical([])),
            "evidence_count": 0,
            "counts": dict.fromkeys(
                ("tests", "skipped", "errors", "failures", "issues"), 0
            ),
            "behavior": {"subject_sha256": "b" * 64, "cases": cases},
            "suite_subject_sha256": None,
            "controls": [],
        }
        report = {
            "schema_version": 1,
            "state": "passed",
            "binding_digest": digest(canonical({})),
            "replay_digest": "c" * 64,
            "checks": [row],
            "build_outputs": [],
        }
        with self.assertRaisesRegex(Rejected, "omitted its frozen negative controls"):
            _verification_observation(report, context, clean_exit=True)
        for index in range(len(cases)):
            for replacement in ("missing", "inert"):
                row["controls"].append(
                    {
                        "case": index,
                        "replacement": replacement,
                        "exit_code": 1,
                        "stdout_sha256": digest(b""),
                        "evidence_digest": digest(canonical([])),
                    }
                )
        self.assertIs(
            _verification_observation(report, context, clean_exit=True), report
        )
        row["controls"][0]["stdout_sha256"] = cases[0]["stdout_sha256"]
        with self.assertRaisesRegex(Rejected, "negative control matched"):
            _verification_observation(report, context, clean_exit=True)


class VerificationWorkspaceTests(TestCase):
    def test_replaced_parent_or_generated_source_is_rejected_before_copy(self):
        with (
            TemporaryDirectory() as directory,
            patch("viberr_executor.project_verification.cleanup_task_ipc"),
        ):
            root = Path(directory) / "prepared"
            source = root / "source" / "generated"
            source.mkdir(parents=True)
            known = b"generated setup output"
            row = {
                "path": "source/generated/file",
                "sha256": digest(known),
                "size": len(known),
            }
            (source / "file").write_bytes(b"changed setup bytes")
            with self.assertRaises(Rejected):
                with _case(root, pack({}), {"generated/file": row}, 4096):
                    self.fail("A changed generated file reached verification.")
            (source / "file").unlink()
            source.rmdir()
            source.symlink_to(root.parent, target_is_directory=True)
            with self.assertRaises(Rejected):
                with _case(root, pack({}), {"generated/file": row}, 4096):
                    self.fail("A replaced generated parent reached verification.")

    def test_scratch_links_cannot_reach_an_unrelated_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            scratch = root / "scratch"
            scratch.mkdir()
            (root / "outside").write_bytes(b"private")
            (scratch / "link").symlink_to(root / "outside")
            with self.assertRaisesRegex(Rejected, "link escapes"):
                _check_scratch(scratch, (scratch,), 4096)

    def test_each_case_rechecks_its_subject_before_running(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            check = proposal()["checks"][0]
            calls = []
            original = b"frozen candidate executable"

            @contextmanager
            def case(*_args, **_kwargs):
                calls.append(1)
                source = root / "source"
                source.mkdir(exist_ok=True)
                (source / "case path").write_bytes(
                    original if len(calls) == 1 else b"substitution"
                )
                yield root, root, root

            with (
                patch("viberr_executor.project_verification._case", case),
                patch(
                    "viberr_executor.project_verification._invoke",
                    return_value=(digest(original), digest(b"four\n"), 0),
                ) as invoke,
            ):
                with self.assertRaises(VerificationFailure) as failed:
                    _behavior(
                        root, b"", {}, check, 4096, {}, {"case path": (0o755, original)}
                    )
                self.assertEqual(failed.exception.kind, "subject_changed")
                invoke.assert_called_once()

    def test_indirect_cases_reject_frozen_launcher_returning_canned_results(self):
        check = proposal()["checks"][0]
        check["argv"] = ["image-runner", "${VERIFIERS}/exercise", "${SOURCE}/case path"]
        check["helper"] = {"path": "exercise", "text": "fixture exercising operand"}
        original = b"subject"
        calls = []
        with TemporaryDirectory() as directory:
            home = Path(directory)

            @contextmanager
            def fresh(*_args, **_kwargs):
                with TemporaryDirectory(dir=home) as instance:
                    case = Path(instance)
                    (case / "source").mkdir()
                    (case / "source/case path").write_bytes(original)
                    yield case, case, case

            def invoke(_root, case, *_args, stdin, control=False, **_kwargs):
                subject = case / "source/case path"
                present = subject.read_bytes() if subject.exists() else None
                calls.append((stdin, present, control))
                output = "four\n" if stdin == "2\n" else "six\n"
                return "a" * 64, digest(output.encode()), int(control)

            with (
                patch("viberr_executor.project_verification._case", fresh),
                patch("viberr_executor.project_verification._invoke", invoke),
                self.assertRaises(VerificationFailure) as raised,
            ):
                _behavior(
                    home, b"", {}, check, 4096, {}, {"case path": (0o644, original)}
                )
            self.assertEqual(raised.exception.kind, "negative_control_passed")
            self.assertEqual(calls, [("2\n", original, False), ("2\n", None, True)])

    def test_report_controls_require_same_launcher_and_nonpassing_evidence(self):
        original = b"exact suite implementation"
        check = {
            "cwd": ".",
            "argv": ["some-tool", "${VERIFIERS}/run", "${SOURCE}/suite"],
            "helper": {"path": "run", "text": "fixture"},
            "subject": "source/suite",
            "evidence": [{"kind": "junit", "path": "scratch/result.xml"}],
        }
        with TemporaryDirectory() as directory:
            home = Path(directory)
            subjects = []

            @contextmanager
            def fresh(*_args, **_kwargs):
                with TemporaryDirectory(dir=home) as instance:
                    case = Path(instance)
                    (case / "source").mkdir()
                    (case / "scratch").mkdir()
                    (case / "source/suite").write_bytes(original)
                    yield case, case, case

            def ordinary(canned=False, available=True):
                def invoke(_root, case, *_args, control=False, **_kwargs):
                    suite = case / "source/suite"
                    content = suite.read_bytes() if suite.exists() else None
                    subjects.append(content)
                    if content == original or canned:
                        (case / "scratch/result.xml").write_text(
                            '<testsuite tests="1"><testcase name="performed"/></testsuite>'
                        )
                    return (
                        "b" * 64 if control and not available else "a" * 64,
                        digest(b""),
                        0,
                    )

                with (
                    patch("viberr_executor.project_verification._case", fresh),
                    patch("viberr_executor.project_verification._invoke", invoke),
                ):
                    return _ordinary(
                        home,
                        b"",
                        {},
                        check,
                        4096,
                        [],
                        [],
                        {},
                        {"suite": (0o644, original)},
                    )

            _, _, evidence, subject, controls = ordinary()
            self.assertEqual(subject, digest(original))
            self.assertEqual(evidence[0]["tests"], 1)
            self.assertEqual(
                [control["replacement"] for control in controls], ["missing", "inert"]
            )
            self.assertEqual(subjects[:2], [original, None])
            self.assertIsInstance(subjects[2], bytes)
            self.assertNotEqual(subjects[2], original)
            for options, kind in (
                ({"canned": True}, "negative_control_passed"),
                ({"available": False}, "control_unavailable"),
            ):
                with (
                    self.subTest(options=options),
                    self.assertRaises(VerificationFailure) as failed,
                ):
                    ordinary(**options)
                self.assertEqual(failed.exception.kind, kind)
