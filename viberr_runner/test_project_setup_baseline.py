from copy import deepcopy
from importlib.util import find_spec
from unittest import TestCase, skipUnless

from .automatic import AutomaticChecksError

SDK_AVAILABLE = find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import pack
    from viberr_executor.contracts import digest
    from viberr_executor.project_setup import parse_request

    from .factory_roles import PROJECT_SETUP_SCHEMA
    from .native_validation import CandidateSource
    from .project_setup import (
        freeze_project_setup,
        project_setup_handoff_for_source,
        project_setup_obligations,
        protected_project_inputs,
        rebind_project_setup,
    )


@skipUnless(SDK_AVAILABLE, "Install the native runtime to exercise project setup")
class ProjectSetupBaselineTests(TestCase):
    def setUp(self):
        self.proposal = {
            "schema_version": 1,
            "inputs": [
                {"path": path, "sha256": ""}
                for path in ("spec", "program", "generated")
            ],
            "downloads": [],
            "setup": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": ["${SOURCE}/spec", "${SOURCE}/program"],
                    "behavior": {
                        "subject": "source/program",
                        "cases": [
                            {"stdin": "separate case " + case, "stdout": expected}
                            for case, expected in (
                                ("one", "expected closed"),
                                ("two", "expected open"),
                            )
                        ],
                    },
                    "evidence": [],
                    "verifier_inputs": ["spec"],
                },
            ],
            "handoff": [],
        }
        self.base_files = {
            "spec": (0o755, b"existing verifier"),
            "program": (0o755, b"before"),
        }
        self.base = self.source(self.base_files)
        request = freeze_project_setup(self.proposal, self.base, allow_anticipated=True)
        self.saved = {
            "request": request,
            "protected_inputs": protected_project_inputs(request, self.base),
        }

    def source(self, files):
        return CandidateSource("a" * 40, "b" * 40, pack(files))

    def test_intake_check_examples_satisfy_the_project_request_parser(self):
        self.assertEqual(parse_request(PROJECT_SETUP_SCHEMA), PROJECT_SETUP_SCHEMA)

    def test_fresh_report_proposal_requires_a_suite_subject_before_setup(self):
        request = deepcopy(self.proposal)
        request["checks"].append(
            {
                "cwd": ".",
                "argv": ["${SOURCE}/spec", "${SOURCE}/program"],
                "evidence": [{"kind": "junit", "path": "scratch/results.xml"}],
                "verifier_inputs": ["spec"],
            }
        )
        with self.assertRaisesRegex(AutomaticChecksError, "exact suite subject"):
            freeze_project_setup(request, self.base, allow_anticipated=True)

    def test_existing_report_suite_is_required_to_remain_frozen(self):
        proposal, check = self.report_proposal()
        base = self.source({**self.base_files, "suite": (0o644, b"original suite")})
        with self.assertRaisesRegex(AutomaticChecksError, "existing report suite"):
            freeze_project_setup(proposal, base, allow_anticipated=True)
        check["verifier_inputs"] = ["suite"]
        request = freeze_project_setup(proposal, base, allow_anticipated=True)
        saved = {
            "request": request,
            "protected_inputs": protected_project_inputs(request, base),
        }
        candidate = self.source(
            {**self.base_files, "suite": (0o644, b"replacement suite")}
        )
        with self.assertRaisesRegex(AutomaticChecksError, "frozen project verifier"):
            rebind_project_setup(saved, candidate)

    def test_anticipated_suite_needs_its_frozen_helper_and_stays_mutable_on_rebind(
        self,
    ):
        proposal, check = self.report_proposal()
        helper_argv = check["argv"]
        check["argv"] = ["${SOURCE}/spec", "${SOURCE}/suite"]
        check["verifier_inputs"] = ["spec"]
        with self.assertRaisesRegex(AutomaticChecksError, "invoked frozen helper"):
            freeze_project_setup(proposal, self.base, allow_anticipated=True)
        check["argv"] = helper_argv
        request = freeze_project_setup(proposal, self.base, allow_anticipated=True)
        saved = {
            "request": request,
            "protected_inputs": protected_project_inputs(request, self.base),
        }
        candidate = self.source(
            {
                **self.base_files,
                "suite": (0o644, b"new suite"),
                "generated": (0o644, b"new input"),
            }
        )
        self.assertEqual(
            rebind_project_setup(saved, candidate)["checks"], request["checks"]
        )

    def report_proposal(self):
        proposal = deepcopy(self.proposal)
        proposal["inputs"].append({"path": "suite", "sha256": ""})
        check = {
            "cwd": ".",
            "argv": ["sh", "${VERIFIERS}/verify-suite", "${SOURCE}/suite"],
            "subject": "source/suite",
            "helper": {"path": "verify-suite", "text": 'exec "$1"\n'},
            "evidence": [{"kind": "junit", "path": "scratch/results.xml"}],
        }
        proposal["checks"].append(check)
        return proposal, check

    def test_candidate_rebinds_mutable_and_anticipated_paths_and_preserves_exact_checks(
        self,
    ):
        candidate = self.source(
            {
                **self.base_files,
                "program": (0o755, b"after"),
                "generated": (0o644, b"new input"),
            }
        )
        rebound = rebind_project_setup(self.saved, candidate)
        self.assertEqual(rebound["checks"], self.saved["request"]["checks"])
        self.assertEqual(
            {row["path"]: row["sha256"] for row in rebound["inputs"]},
            {
                "spec": digest(b"existing verifier"),
                "program": digest(b"after"),
                "generated": digest(b"new input"),
            },
        )
        self.assertEqual(
            project_setup_obligations(self.saved),
            {
                "required_paths": ["spec", "program", "generated"],
                "anticipated_paths": ["generated"],
                "preserve_verifier_paths": ["spec"],
                "check_count": 1,
            },
        )

    def test_candidate_cannot_drop_anticipated_input_or_change_verifier_bytes_or_mode(
        self,
    ):
        with self.assertRaisesRegex(AutomaticChecksError, "input is missing"):
            rebind_project_setup(self.saved, self.base)
        for verifier in [(0o644, b"existing verifier"), (0o755, b"different verifier")]:
            with (
                self.subTest(verifier=verifier),
                self.assertRaisesRegex(AutomaticChecksError, "frozen project verifier"),
            ):
                rebind_project_setup(
                    self.saved,
                    self.source(
                        {
                            **self.base_files,
                            "spec": verifier,
                            "generated": (0o644, b"new input"),
                        }
                    ),
                )

    def test_worker_handoff_requires_original_run_and_exact_source(self):
        handoff = {
            "files": [
                {"path": "source/generated", "sha256": digest(b"new input"), "size": 9}
            ]
        }
        self.saved["baseline"] = {
            "source_digest": self.base.digest,
            "setup": {"manifest": {"run_id": "original"}},
            "handoff": handoff,
        }
        self.assertEqual(
            project_setup_handoff_for_source(self.saved, self.base, "original"), handoff
        )
        self.assertIsNone(
            project_setup_handoff_for_source(self.saved, self.base, "followup")
        )
        self.assertIsNone(
            project_setup_handoff_for_source(self.saved, self.source({}), "original")
        )
