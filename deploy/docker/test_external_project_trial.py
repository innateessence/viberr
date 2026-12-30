from io import BytesIO
import json
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from urllib.error import HTTPError
from uuid import UUID

from viberr_executor.artifacts import extract, pack
from viberr_executor.contracts import canonical, digest
from viberr_executor.project_setup import context_document, verified_inputs_digest
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner.native_validation import CandidateSource
from viberr_runner.project_setup import freeze_project_setup, protected_project_inputs
from viberr_runner.test_factory_spec_sessions import ProjectSetupExecutor

from .trial_builds import (
    external_project_trial,
    project_setup_probe,
    project_verify_probe,
)


class ExternalProjectInputTests(TestCase):
    def archive(self, rows):
        content = BytesIO()
        with tarfile.open(fileobj=content, mode="w") as archive:
            for name, value in rows:
                entry = tarfile.TarInfo(name)
                entry.size = len(value)
                archive.addfile(entry, BytesIO(value))
        return BytesIO(content.getvalue())

    def inputs(self):
        files = {}
        projects = []
        for label in ("one", "two"):
            named = {
                "bundle": f"{label}.bundle",
                "issue": f"{label}.md",
                "intake": f"{label}.json",
            }
            files.update({name: b"fixture" for name in named.values()})
            projects.append(
                {
                    **named,
                    "base": "a" * 40,
                    "candidate": "b" * 40,
                    "changed": "c" * 40,
                    "broken": "d" * 40,
                    "allowed_hosts": ["publisher.example.org"],
                }
            )
        plan = {
            "worker_image": "sha256:" + "a" * 64,
            "worker_recipe": "b" * 64,
            "projects": projects,
        }
        files["trial.json"] = json.dumps(plan).encode()
        worker = {
            "image_digest": plan["worker_image"],
            "project_setup_recipe_digest": plan["worker_recipe"],
            "qualified": True,
        }
        return files, worker, projects

    def test_trial_rejects_files_outside_its_flat_archive_and_duplicate_names(self):
        files, _, _ = self.inputs()
        for path in ("../outside", "nested/extra", "one.bundle"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                entries = [(path, b"extra"), *files.items()]
                external_project_trial.trial_files(self.archive(entries))

    def test_trial_requires_the_original_qualified_worker_image_and_recipe(self):
        files, worker, projects = self.inputs()
        staged = external_project_trial.trial_files(self.archive(files.items()))
        self.assertEqual(external_project_trial.verified_plan(staged, worker), projects)
        for key, value in (
            ("image_digest", "sha256:" + "c" * 64),
            ("project_setup_recipe_digest", "d" * 64),
            ("qualified", False),
        ):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, "frozen image"),
            ):
                external_project_trial.verified_plan(staged, {**worker, key: value})

    def test_denial_requires_the_exact_authenticated_worker_reason(self):
        worker = Mock(url="http://worker:8791", token="synthetic-token")
        manifest = Mock()
        manifest.data.return_value = {"operation_id": "synthetic-operation"}

        def response(status, reason):
            return HTTPError(
                worker.url,
                status,
                None,
                {},
                BytesIO(json.dumps({"error": reason}).encode()),
            )

        expected = "approved public paths"
        worker.opener.open.side_effect = response(
            400, "Input outside approved public paths."
        )
        project_setup_probe.expect_prepare_denial(worker, manifest, expected)
        request = worker.opener.open.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/v4/compact-worker-v1/v1/prepare"))
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-token")
        for status, reason in ((400, "Different failed constraint."), (401, expected)):
            worker.opener.open.side_effect = response(status, reason)
            with self.assertRaisesRegex(RuntimeError, "Expected worker denial"):
                project_setup_probe.expect_prepare_denial(worker, manifest, expected)

    def test_trial_requires_new_acquired_bytes_for_changed_inputs(self):
        original = {
            "url": "https://publisher.example.org/old-release",
            "target": "inputs/release",
            "sha256": "a" * 64,
        }
        replacement = {
            **original,
            "url": "https://publisher.example.org/new-release",
            "sha256": "b" * 64,
        }
        unchanged_url = {**replacement, "url": original["url"]}
        escaped_original_url = {
            **replacement,
            "url": "https://publisher.example.org/old%2Drelease",
        }
        unchanged_bytes = {**replacement, "sha256": original["sha256"]}
        initial = {"builder": {"acquisitions": [original]}}

        def discovered(entry):
            return {"acquisitions": [entry], "supplemental": [{"inputs": [entry]}]}

        def compare(builder, independent):
            return external_project_trial.changed_acquired_inputs(
                initial, {"builder": builder, "independent": independent}
            )

        for attempt in (unchanged_url, escaped_original_url, unchanged_bytes):
            self.assertEqual(compare(discovered(attempt), discovered(attempt)), [])
        self.assertEqual(
            compare(
                discovered(replacement),
                {"acquisitions": [replacement], "supplemental": []},
            ),
            [],
        )
        self.assertEqual(
            compare(
                discovered(replacement),
                discovered(
                    {
                        **replacement,
                        "url": "https://publisher.example.org/other-release",
                    }
                ),
            ),
            [],
        )
        self.assertEqual(
            compare(discovered(replacement), discovered(replacement)), [replacement]
        )

    def test_generic_regression_fixture_has_valid_plan_only_obligations(self):
        base, _, proposal = project_verify_probe.trial_fixture()
        source = CandidateSource("a" * 40, "b" * 40, pack(base))
        request = freeze_project_setup(proposal, source, allow_anticipated=True)
        self.assertEqual(
            [row["path"] for row in request["inputs"] if not row["sha256"]],
            [project_verify_probe.SUBJECT],
        )
        self.assertIn(project_verify_probe.INSTALLED, request["setup"][0]["outputs"])
        self.assertEqual(
            request["checks"][0]["verifier_inputs"],
            [project_verify_probe.SUITE, project_verify_probe.SUITE_INPUT],
        )

    def test_external_intake_uses_production_prompt_and_role_validation(self):
        base, _, proposal = project_verify_probe.trial_fixture()
        source = CandidateSource("a" * 40, "b" * 40, pack(base))
        profile = ValidationProfile(
            "sha256:" + "c" * 64, "sha256:" + "d" * 64, "e" * 64
        )
        qualified = ProjectSetupExecutor(profile).capabilities()
        qualified["validation_profile"] = profile.data()
        answer = {
            "verdict": "accept",
            "scope": "Implement the bounded example.",
            "rationale": "The example has an independently testable command.",
            "criteria": [{"id": "example", "description": "Run the example checks."}],
            "questions": [],
            "risk": "low",
            "surfaces": [],
            "project_setup": proposal,
        }
        request, policy, prompt_digest = external_project_trial.controlled_intake(
            b"Implement the example.\nThe issue text stays verbatim.\n",
            json.dumps(answer).encode(),
            source,
            qualified,
            (),
        )
        self.assertEqual(request, proposal)
        self.assertEqual(policy.network_hosts, ())
        self.assertEqual(len(prompt_digest), 64)

    def test_supplemental_proof_pairs_observed_setup_with_following_acquisition(self):
        trial = Mock(request={"downloads": []})
        downloads = [
            {"url": "https://publisher.example.org/release", "target": "release"}
        ]
        request = {
            "path": "scratch/request.json",
            "sha256": digest(canonical(downloads)),
            "downloads": downloads,
        }
        acquisitions = [{**downloads[0], "sha256": "a" * 64}]
        trial.complete.side_effect = [
            ({"operation_id": "discover"}, {"next_downloads": request}),
            ({"operation_id": "acquire"}, {"inputs": acquisitions}),
            ({"operation_id": "finish"}, {"next_downloads": None, "handoff": []}),
        ]
        receipts, _, _, proof = project_verify_probe.prepared(trial)
        self.assertEqual(
            trial.complete.call_args_list[1].kwargs["download_batch"], downloads
        )
        self.assertEqual(
            proof,
            [
                {
                    "setup": receipts[0],
                    "request": request,
                    "acquisition": receipts[1],
                    "inputs": acquisitions,
                }
            ],
        )

    def test_broken_ordinary_suite_exits_without_passing_junit(self):
        _, files, proposal = project_verify_probe.trial_fixture()
        check = proposal["checks"][0]
        expected = {"kind": "command_failed", "check": 0}
        self.assertEqual(
            external_project_trial.expected_broken_failure(
                {"broken_failure": expected}, proposal["checks"]
            ),
            expected,
        )
        with self.assertRaisesRegex(ValueError, "ordinary frozen check"):
            external_project_trial.expected_broken_failure(
                {"broken_failure": {**expected, "check": 1}},
                proposal["checks"],
            )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, scratch = root / "source", root / "scratch"
            extract(pack(files), source)
            scratch.mkdir()
            installer_output = scratch / Path(project_verify_probe.INSTALLED).name
            installer_output.write_bytes(project_verify_probe.BROKEN_READER)
            installer_output.chmod(0o755)
            argv = [
                arg.replace("${SOURCE}", str(source)).replace(
                    "${SCRATCH}", str(scratch)
                )
                for arg in check["argv"]
            ]
            completed = subprocess.run(
                argv, cwd=source / check["cwd"], capture_output=True, timeout=3
            )
            self.assertEqual(completed.returncode, 1)
            self.assertFalse(
                (scratch / Path(project_verify_probe.OUTPUT).name).exists()
            )

    def test_stale_setup_substitution_passes_local_context_validation(self):
        _, files, proposal = project_verify_probe.trial_fixture()
        source = CandidateSource("a" * 40, "b" * 40, pack(files))
        request = freeze_project_setup(proposal, source)
        protected = protected_project_inputs(request, source)
        current = {"operation_id": str(UUID(int=1)), "receipt_digest": "c" * 64}
        previous = {"operation_id": str(UUID(int=2)), "receipt_digest": "d" * 64}
        binding = {
            "commit_sha": source.commit_sha,
            "tree_sha": source.tree_sha,
            "purpose": "independent",
            "baseline_digest": "e" * 64,
            "checks_digest": digest(canonical(request["checks"])),
            "verifier_digest": digest(canonical(protected)),
            "request_digest": digest(canonical(request)),
            "inputs_digest": verified_inputs_digest([]),
            "setup_operation_id": current["operation_id"],
            "setup_receipt_digest": current["receipt_digest"],
            "prior_receipts_digest": digest(canonical([current])),
        }
        stale, references = project_verify_probe.substitute_setup_receipt(
            binding, [current], previous
        )
        document = context_document(
            request,
            mode="verify",
            source_digest=source.digest,
            policy_digest="f" * 64,
            worker_binding="0" * 64,
            verification=stale,
            protected_inputs=protected,
            prior_receipts=references,
        )
        self.assertEqual(
            document["verification"]["setup_operation_id"], previous["operation_id"]
        )
        self.assertEqual(document["prior_receipts"], [previous])
