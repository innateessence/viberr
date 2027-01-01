"""Runner integration for the generic project verification receipt."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import UUID, uuid4, uuid5

from .native_contract import (
    NativeContractError,
    receipt_summary,
    validate_native_artifact,
    validate_recorded_project_result,
    validation_evidence,
    validation_intent,
    validation_result,
)
from .native_validation import CandidateSource, ValidationRunner
from .recovery import ReconciliationRequired
from .test_native_validation import ClientFixture

SDK_AVAILABLE = find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import pack, unpack
    from viberr_executor.compact_profiles import PROJECT_SETUP_ARGV
    from viberr_executor.contracts import Profile, Rejected, canonical, digest
    from viberr_executor.project_setup import (
        bind_inputs,
        context_document,
        verified_inputs_digest,
    )
    from viberr_executor.validation_profile import (
        AUTOMATIC_PROFILE_ID,
        PROJECT_SETUP_DEPENDENCY_DIGEST,
        ValidationProfile,
    )
    from .project_validation import CHECK_ID, same_candidate


def project_request():
    return {
        "schema_version": 1,
        "inputs": [{"path": "subject", "sha256": ""}],
        "downloads": [],
        "setup": [],
        "checks": [
            {
                "cwd": ".",
                "argv": ["${SOURCE}/subject"],
                "evidence": [],
                "behavior": {
                    "subject": "source/subject",
                    "cases": [
                        {"stdin": "2\n", "stdout": "4\n"},
                        {"stdin": "3\n", "stdout": "9\n"},
                    ],
                },
            }
        ],
        "handoff": [],
    }


def project_profile():
    return ValidationProfile(
        "sha256:" + "a" * 64,
        "",
        PROJECT_SETUP_DEPENDENCY_DIGEST,
        AUTOMATIC_PROFILE_ID,
        version=2,
    )


class ProjectVerificationClient(ClientFixture):
    def __init__(self, profile):
        super().__init__(profile)
        self.contexts = {}
        self.identity = {
            "runtime": "compact-worker-v1",
            "protocol_version": 2,
            "instance_id": str(uuid4()),
            "worker_boot": str(uuid4()),
            "binding_digest": "c" * 64,
        }
        self.time = datetime.now(timezone.utc).timestamp()
        self.fail_check = False
        self.acquisition_counts = None

    def capabilities(self):
        from viberr_executor.compact_profiles import profiles

        registered, _ = profiles(self.profile.image, "0" * 64)
        return {
            **super().capabilities(),
            **self.identity,
            "image_digest": self.profile.image,
            "project_setup_recipe_digest": self.profile.digest,
            "profiles": [
                {**profile.data(), "profile_digest": profile.digest}
                for profile in registered
            ],
        }

    def upload(self, kind, content):
        response = super().upload(kind, content)
        if kind == "context":
            self.contexts[response["sha256"]] = json.loads(content)
        return response

    def prepare(self, manifest):
        super().prepare(manifest)
        value = self.states[manifest["operation_id"]]
        value.update(
            execution_identity=self.identity, worker_boot=self.identity["worker_boot"]
        )
        return value

    def start(self, operation):
        super().start(operation)
        manifest = self.manifests[operation]
        context = self.contexts[manifest["context_digest"]]
        result = self.states[operation]["result"]
        result.update(schema_version=1, started_at=self.time, ended_at=self.time + 1)
        self.time += 2
        if context["mode"] in {"acquire", "setup"}:
            result["project_setup_binding"] = {
                "context_digest": manifest["context_digest"],
                "request_digest": digest(canonical(context["request"])),
                "policy_digest": context["policy_digest"],
            }
            result["project_setup"] = {
                "inputs": context["verified_inputs"],
                "launches": [
                    {
                        "cwd": step["cwd"],
                        "argv": step["argv"],
                        "executable_sha256": "2" * 64,
                        "exit_code": 0,
                        "stdout_sha256": digest(b""),
                        "outputs": [],
                    }
                    for step in context["request"]["setup"]
                    if context["mode"] == "setup"
                ],
                "next_downloads": None,
                "handoff": [],
            }
            if context["mode"] == "acquire":
                result["project_setup"]["inputs"] = [
                    {
                        "url": row["url"],
                        "target": row["target"],
                        "sha256": digest(row["target"].encode()),
                        "size": len(row["target"]),
                        "provenance_digest": digest(row["url"].encode()),
                    }
                    for row in context["download_batch"]
                ]
                if self.acquisition_counts is not None:
                    result["project_acquisition"] = self.acquisition_counts
        else:
            request = context["request"]["checks"]
            subject_digest = context["request"]["inputs"][0]["sha256"]
            result["project_verification"] = {
                "schema_version": 1,
                "state": "failed" if self.fail_check else "passed",
                "binding_digest": digest(canonical(context["verification"])),
                "replay_digest": digest(canonical(context["prior_receipts"])),
                "checks": (
                    []
                    if self.fail_check
                    else [
                        {
                            "check_digest": digest(canonical(check)),
                            "executable_sha256": subject_digest,
                            "exit_code": 0,
                            "stdout_sha256": "3" * 64,
                            "evidence_digest": digest(canonical([])),
                            "evidence_count": 0,
                            "counts": dict.fromkeys(
                                ("tests", "skipped", "failures", "errors", "issues"), 0
                            ),
                            "behavior": {
                                "subject_sha256": subject_digest,
                                "cases": [
                                    {
                                        "exit_code": 0,
                                        "stdout_sha256": digest(
                                            case["stdout"].encode()
                                        ),
                                    }
                                    for case in check["behavior"]["cases"]
                                ],
                            },
                            "suite_subject_sha256": None,
                            "controls": [],
                        }
                        for check in request
                    ]
                ),
                "build_outputs": [],
            }
            if self.fail_check:
                result["exit_code"] = 1
        self.seal(operation)

    def seal(self, operation):
        value = self.states[operation]
        result = value["result"]
        value.update(
            execution_identity=self.identity, worker_boot=self.identity["worker_boot"]
        )
        result.update(terminated=True, execution_identity=self.identity)
        value["receipt_digest"] = digest(
            canonical(
                {
                    "manifest": self.manifests[operation],
                    "result": result,
                    "boot": self.identity["worker_boot"],
                }
            )
        )

    def termination_receipt(self, operation):
        return {
            "schema_version": 1,
            "instance_id": self.identity["instance_id"],
            "operation_id": operation,
            "run_id": self.manifests[operation]["run_id"],
            "manifest_digest": digest(canonical(self.manifests[operation])),
            "state": self.states[operation]["state"],
            "resources_terminated": self.states[operation].get("descendants_terminated")
            is True,
            "receipt_digest": self.states[operation].get("receipt_digest", ""),
        }

    def prepare_session(
        self, *, run_id, attempt_id, source, policy, deadline, purpose, baseline
    ):
        profile = self.profile
        [verify] = profile.executor_profiles()
        setup = Profile(
            "project-setup",
            1,
            profile.image,
            "setup",
            PROJECT_SETUP_ARGV,
            verify.limits,
        )
        request = bind_inputs(project_request(), unpack(source.archive))
        setup_context = context_document(
            request,
            mode="setup",
            source_digest=source.digest,
            policy_digest=policy.digest,
            worker_binding=self.identity["binding_digest"],
        )
        self.upload("source", source.archive)
        setup_id = str(uuid4())
        setup_manifest = {
            "schema_version": 1,
            "run_id": run_id,
            "operation_id": setup_id,
            "profile_id": setup.profile_id,
            "profile_digest": setup.digest,
            "source_digest": source.digest,
            "context_digest": self.upload("context", canonical(setup_context))[
                "sha256"
            ],
            "phase": "setup",
            "limits": setup.data()["limits"],
            "deadline": deadline,
            "network_hosts": [],
        }
        self.prepare(setup_manifest)
        self.start(setup_id)
        observed = self.status(setup_id)
        result = observed["result"]
        setup_receipt = {
            "operation_id": setup_id,
            "receipt_digest": observed["receipt_digest"],
        }
        certificate = {
            "manifest": setup_manifest,
            "execution_identity": self.identity,
            "receipt_digest": observed["receipt_digest"],
            "result_digest": digest(canonical(result)),
            "started_at": result["started_at"],
            "ended_at": result["ended_at"],
            "binding": result["project_setup_binding"],
            "handoff_digest": digest(canonical([])),
        }
        certificate["certificate_digest"] = digest(canonical(certificate))
        binding = {
            "commit_sha": source.commit_sha,
            "tree_sha": source.tree_sha,
            "purpose": purpose,
            "baseline_digest": baseline,
            "checks_digest": digest(canonical(request["checks"])),
            "verifier_digest": digest(canonical([])),
            "request_digest": digest(canonical(request)),
            "inputs_digest": verified_inputs_digest([]),
            "setup_operation_id": setup_id,
            "setup_receipt_digest": setup_receipt["receipt_digest"],
            "prior_receipts_digest": digest(canonical([setup_receipt])),
        }
        context = context_document(
            request,
            mode="verify",
            source_digest=source.digest,
            policy_digest=policy.digest,
            worker_binding=self.identity["binding_digest"],
            prior_receipts=[setup_receipt],
            verification=binding,
            protected_inputs=[],
            build_outputs=[],
        )
        manifest = {
            **setup_manifest,
            "phase": "validation",
            "operation_id": str(uuid5(UUID(attempt_id), CHECK_ID)),
            "profile_id": verify.profile_id,
            "profile_digest": verify.digest,
            "context_digest": self.upload("context", canonical(context))["sha256"],
        }
        self.prepare(manifest)
        return {
            "schema_version": 1,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "profile": profile.data(),
            "profile_digest": profile.digest,
            "tree_sha": source.tree_sha,
            "source_digest": source.digest,
            "operations": [{"id": CHECK_ID, "manifest": manifest}],
            "purpose": purpose,
            "project_setup": {**binding, "execution_identity": self.identity},
            "project_setup_certificate": certificate,
            "project_context": context,
        }


@skipUnless(SDK_AVAILABLE, "Executor SDK is required for project verification.")
class ProjectVerificationTests(TestCase):
    def setUp(self):
        from .policy import ExecutionPolicy

        self.worker = ProjectVerificationClient(project_profile())
        self.runner = ValidationRunner(self.worker)
        self.request = {
            "run_id": str(uuid4()),
            "source": CandidateSource(
                "a" * 40, "b" * 40, pack({"subject": (0o755, b"subject")})
            ),
            "policy": ExecutionPolicy(validation_profile=AUTOMATIC_PROFILE_ID),
            "deadline": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            "baseline": "e" * 64,
        }

    def prepare(self, purpose="builder"):
        return self.worker.prepare_session(
            attempt_id=str(uuid4()), purpose=purpose, **self.request
        )

    def record(self, session):
        observed = self.runner.status(session)
        return validation_result(
            intent_id=str(uuid4()),
            session=session,
            operations=self.runner.reconcile(session)["operations"],
            result=observed,
        )

    def test_distinct_setup_and_verify_ids_are_required_for_two_passes(self):
        builder = self.prepare()
        self.assertEqual(self.runner.start(builder)["state"], "passed")
        independent = self.prepare("independent")
        self.assertEqual(self.runner.start(independent)["state"], "passed")
        self.assertTrue(
            same_candidate(builder["project_setup"], independent["project_setup"])
        )
        self.assertEqual(len(set(self.worker.started)), 4)
        self.assertEqual(self.record(independent)["state"], "passed")
        self.assertNotEqual(builder["operations"], independent["operations"])
        with self.assertRaisesRegex(NativeContractError, "Builder checks"):
            validation_evidence(self.record(builder))
        changed = {**independent["project_setup"], "commit_sha": "c" * 40}
        self.assertFalse(same_candidate(builder["project_setup"], changed))
        changed = {**independent["project_setup"], "inputs_digest": "0" * 64}
        self.assertFalse(same_candidate(builder["project_setup"], changed))
        self.assertFalse(
            same_candidate(builder["project_setup"], builder["project_setup"])
        )

    def test_intent_projects_the_setup_certificate_and_withholds_private_cases(self):
        session = self.prepare()
        intent = validation_intent(
            context_id=str(uuid4()),
            context_digest="d" * 64,
            policy_digest=self.request["policy"].digest,
            attempt=0,
            session=session,
            workspace_id=str(uuid4()),
        )
        self.assertEqual(
            intent["data"]["project_setup_certificate"],
            session["project_setup_certificate"],
        )
        self.assertEqual(intent["data"]["project_setup"], session["project_setup"])
        self.assertNotIn("project_context", intent["data"])
        self.assertNotIn(b'"stdout"', canonical(intent))

    def test_setup_counts_come_from_validated_acquisition_and_setup_receipts(self):
        from .native_resources import NativeResources
        from .policy import ExecutionPolicy
        from .project_setup import freeze_project_setup, prepare_project_setup

        source = self.request["source"]
        deadline = self.request["deadline"]
        host_name = "deb.debian.org"
        policy = ExecutionPolicy(
            validation_profile=AUTOMATIC_PROFILE_ID, network_hosts=(host_name,)
        )
        proposal = project_request()
        proposal["downloads"] = [
            {
                "url": f"https://{host_name}/debian/pool/main/fixture/{target}",
                "target": target,
            }
            for target in ("alpha", "beta")
        ]
        proposal["setup"] = [{"cwd": ".", "argv": ["${SOURCE}/subject"], "outputs": []}]
        request = freeze_project_setup(proposal, source)
        capabilities = self.worker.capabilities()
        recipe = self.worker.profile.digest
        with TemporaryDirectory() as directory:
            resources = NativeResources(Path(directory))
            host = SimpleNamespace(
                executor=self.worker,
                resources=resources,
                snapshot={"project_setup_recipe_digest": recipe},
                policy=policy,
                native={
                    "context": {
                        "document": {
                            "policy_digest": policy.digest,
                            "runtime_binding_digest": self.worker.identity[
                                "binding_digest"
                            ],
                            "validation_profile": {"profile_digest": recipe},
                            "factory": {
                                "profiles": {
                                    "intake": {"qualification": self.worker.identity}
                                }
                            },
                        }
                    }
                },
                save=lambda: None,
                checkpoint=lambda **_: True,
            )
            for counters, split in (
                (
                    {"reused_inputs": 1, "reused_bytes": 4, "transferred_bytes": 7},
                    {"reused_inputs": 1, "downloaded_inputs": 1},
                ),
                (None, {}),
                ({"reused_inputs": 2, "reused_bytes": 4, "transferred_bytes": 7}, None),
            ):
                with self.subTest(counters=counters):
                    host.run_id = str(uuid4())
                    resources.bind(host.run_id, self.worker)
                    self.worker.acquisition_counts = counters
                    journal = {}

                    def prepare():
                        return prepare_project_setup(
                            host,
                            journal,
                            source,
                            request,
                            capabilities,
                            deadline=deadline,
                            announce=False,
                        )

                    self.assertIsNone(prepare())
                    if split is None:
                        with self.assertRaisesRegex(
                            ReconciliationRequired, "reuse counts differ"
                        ):
                            prepare()
                        continue
                    self.assertIsNone(prepare())
                    certificate = prepare()["setup"]
                    self.assertEqual(
                        certificate["project_setup_observation"],
                        {
                            "acquisition_operations": 1,
                            "setup_operations": 1,
                            "setup_commands": 1,
                            "verified_inputs": 2,
                            **split,
                        },
                    )
                    self.assertEqual(prepare()["setup"], certificate)
                    journal["binding"]["observation_version"] = 0
                    with self.assertRaisesRegex(
                        ReconciliationRequired, "setup authority or request changed"
                    ):
                        prepare()

    def test_resealed_setup_counts_must_match_the_private_verification_context(self):
        session = self.prepare()
        certificate = session["project_setup_certificate"]
        certificate.pop("certificate_digest")
        certificate["project_setup_observation"] = {
            "acquisition_operations": 0,
            "setup_operations": 1,
            "setup_commands": 1,
            "verified_inputs": 0,
        }
        certificate["certificate_digest"] = digest(canonical(certificate))
        with self.assertRaisesRegex(Rejected, "exact verification context"):
            self.runner.start(session)

    def test_recorded_counts_require_the_original_setup_certificate(self):
        session = self.prepare()
        certificate = session["project_setup_certificate"]
        certificate.pop("certificate_digest")
        certificate["project_setup_observation"] = {
            "acquisition_operations": 0,
            "setup_operations": 1,
            "setup_commands": 0,
            "verified_inputs": 0,
        }
        certificate["certificate_digest"] = digest(canonical(certificate))
        intent = validation_intent(
            context_id=str(uuid4()),
            context_digest="d" * 64,
            policy_digest=self.request["policy"].digest,
            attempt=0,
            session=session,
            workspace_id=str(uuid4()),
        )
        self.runner.start(session)
        result = self.record(session)
        recipe_digest = "0" * 64
        profile_digest = digest(
            canonical({**session["profile"], "recipe_digest": recipe_digest})
        )
        intent_data = intent["data"]
        intent_data["profile_digest"] = profile_digest
        intent_data["profile"].update(
            recipe_digest=recipe_digest, profile_digest=profile_digest
        )
        result["profile"] = intent_data["profile"]
        with self.assertRaises(NativeContractError):
            validate_native_artifact("native_validation", result)
        validate_recorded_project_result(
            result, intent=intent, claimed_profile_digest=profile_digest
        )

        result["project_setup_observation"]["setup_commands"] = 1
        with self.assertRaisesRegex(NativeContractError, "counts differ"):
            validate_recorded_project_result(
                result, intent=intent, claimed_profile_digest=profile_digest
            )

        result.pop("project_setup_observation")
        certificate = intent_data["project_setup_certificate"]
        certificate.pop("project_setup_observation")
        certificate.pop("certificate_digest")
        certificate["certificate_digest"] = digest(canonical(certificate))
        validate_recorded_project_result(
            result, intent=intent, claimed_profile_digest=profile_digest
        )

    def test_forged_false_pass_and_changed_worker_report_are_rejected(self):
        session = self.prepare()
        operation = session["operations"][0]["manifest"]["operation_id"]
        self.worker.start(operation)
        result = self.worker.states[operation]["result"]
        original = deepcopy(result["project_verification"])
        result["project_verification"]["checks"][0]["behavior"]["cases"][0][
            "stdout_sha256"
        ] = ("9" * 64)
        self.worker.seal(operation)
        with self.assertRaisesRegex(Rejected, "case differs"):
            self.runner.status(session)
        result["project_verification"] = original
        with self.assertRaisesRegex(Rejected, "sealed"):
            self.runner.status(session)
        result.pop("project_verification")
        self.worker.seal(operation)
        with self.assertRaisesRegex(Rejected, "omitted"):
            self.runner.status(session)

    def test_failed_verification_records_only_the_sealed_failure_diagnostic(self):
        from .factory_scenarios import validate_validation_binding
        from .project_validation import FAILURE_REASONS

        session = self.prepare()
        operation = session["operations"][0]["manifest"]["operation_id"]
        self.worker.fail_check = True
        self.worker.start(operation)
        worker_result = self.worker.states[operation]["result"]
        worker_result["project_verification_failure"] = {
            "kind": "command_failed",
            "check": 0,
        }
        self.worker.seal(operation)
        self.assertNotIn("project_diagnostic", self.record(session))

        certificate = session["project_setup_certificate"]
        certificate.pop("certificate_digest")
        certificate["project_setup_observation"] = {
            "acquisition_operations": 0,
            "setup_operations": 1,
            "setup_commands": 0,
            "verified_inputs": 0,
        }
        certificate["certificate_digest"] = digest(canonical(certificate))
        result = self.record(session)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(
            result["project_diagnostic"], "A required project check command failed."
        )
        receipt = result["checks"][0]["receipt"]
        self.assertEqual(receipt["project_failure_kind"], "command_failed")
        intent = validation_intent(
            context_id=str(uuid4()),
            context_digest="d" * 64,
            policy_digest=self.request["policy"].digest,
            attempt=0,
            session=session,
            workspace_id=str(uuid4()),
        )
        receipts = {operation: receipt_summary(self.worker.status(operation))}
        validate_validation_binding(intent, result, receipts, worker=self.worker)

        spoofed = deepcopy(result)
        spoofed["project_diagnostic"] = FAILURE_REASONS["stale_output"]
        spoofed["checks"][0]["receipt"]["project_failure_kind"] = "stale_output"
        with self.assertRaisesRegex(ValueError, "authenticated worker failure"):
            validate_validation_binding(intent, spoofed, receipts, worker=self.worker)
        for change in (
            {"project_diagnostic": FAILURE_REASONS["evidence_rejected"]},
            {"project_diagnostic": "Untrusted project output."},
            {"state": "waiting"},
            {"state": "passed"},
        ):
            with self.subTest(change=change), self.assertRaises(NativeContractError):
                validate_native_artifact("native_validation", {**result, **change})
        receipt.pop("project_failure_kind")
        with self.assertRaisesRegex(NativeContractError, "protected worker failure"):
            validate_native_artifact("native_validation", result)

        outcome = self.runner.status(session)
        operations = deepcopy(self.runner.reconcile(session)["operations"])
        operations[0]["result"]["project_verification_failure"]["kind"] = "stale_output"
        outcome["project_diagnostic"] = FAILURE_REASONS["stale_output"]
        with self.assertRaises(NativeContractError):
            validation_result(
                intent_id=str(uuid4()),
                session=session,
                operations=operations,
                result=outcome,
            )

    def test_stale_setup_result_and_changed_boot_do_not_start_verification(self):
        session = self.prepare()
        session["project_setup_certificate"]["receipt_digest"] = "1" * 64
        with self.assertRaises(ValueError):
            self.runner.start(session)
        session = self.prepare()
        operation = session["operations"][0]["manifest"]["operation_id"]
        self.worker.states[operation]["worker_boot"] = str(uuid4())
        with self.assertRaisesRegex(Rejected, "another worker boot"):
            self.runner.start(session)
        self.assertNotIn(operation, self.worker.started)

    def test_unclassified_visuals_require_evidence_instead_of_another_path_rule(self):
        from .factory_visual import VisualEvidenceError, require_supported_visuals

        routing = {"visual_requirements": ["unknown", "web"]}
        with self.assertRaisesRegex(
            VisualEvidenceError, "inspectable source and qualified verification"
        ):
            require_supported_visuals(routing)

    def test_followup_dispatch_reconstructs_both_passes_before_review(self):
        from .factory_lifecycle import FactoryLifecycle
        from .native_candidate import validate_candidate
        from .native_resources import NativeResources
        from .policy import ExecutionPolicy
        from .project_setup import (
            freeze_project_setup,
            prepare_project_setup,
            save_project_baseline,
        )
        from .workspaces import git

        deadline = self.request["deadline"]
        policy = ExecutionPolicy(validation_profile=AUTOMATIC_PROFILE_ID)
        profile = self.worker.profile
        boot = self.worker.identity
        with TemporaryDirectory() as directory:
            journal = SimpleNamespace(directory=Path(directory))
            checkout = journal.directory / "checkout"
            checkout.mkdir()
            git(["init", "-q"], checkout)
            subject = checkout / "subject"
            subject.write_text("Original subject\n")
            subject.chmod(0o755)

            def committed_source():
                git(["add", "--", "subject"], checkout)
                git(
                    [
                        "-c",
                        "user.name=Validation",
                        "-c",
                        "user.email=validation@example.invalid",
                        "-c",
                        "commit.gpgsign=false",
                        "commit",
                        "-qm",
                        "Subject change",
                    ],
                    checkout,
                )
                return CandidateSource.from_git(
                    checkout, git(["rev-parse", "HEAD"], checkout)
                )

            source = committed_source()
            subject.write_text("Changed subject for the follow-up\n")
            candidate = committed_source()
            resources = NativeResources(journal.directory)
            original_id = str(uuid4())
            resources.bind(original_id, self.worker)
            host = SimpleNamespace(
                executor=self.worker,
                journal=journal,
                resources=resources,
                run_id=original_id,
                selected_profile=profile,
                snapshot={
                    "project_setup_version": 1,
                    "project_setup_recipe_digest": profile.digest,
                },
                policy=policy,
                private_fix=False,
                save=lambda: None,
                checkpoint=lambda **_: True,
                native={
                    "context": {
                        "document": {
                            "policy_digest": policy.digest,
                            "runtime_binding_digest": boot["binding_digest"],
                            "validation_profile": {"profile_digest": profile.digest},
                            "repository": {"base_revision": source.commit_sha},
                            "factory": {
                                "profiles": {"intake": {"qualification": boot}}
                            },
                        }
                    },
                },
            )
            intake = {}
            request = freeze_project_setup(project_request(), source)
            self.assertIsNone(
                prepare_project_setup(
                    host,
                    intake,
                    source,
                    request,
                    self.worker.capabilities(),
                    deadline=deadline,
                    announce=False,
                )
            )
            prepared = prepare_project_setup(
                host,
                intake,
                source,
                request,
                self.worker.capabilities(),
                deadline=deadline,
                announce=False,
            )
            baseline = save_project_baseline(host, source, prepared)
            host.run_id = self.request["run_id"]
            resources.bind(host.run_id, self.worker)
            host.followup = {"pull_number": 17}
            host.snapshot.update(
                followup=host.followup,
                execution_policy=policy.to_data(),
                project_setup_baseline=baseline,
                project_setup_baseline_run_id=original_id,
            )
            host.native["context"].update(id=str(uuid4()), digest="0" * 64)
            host.native["workspace_id"] = str(uuid4())
            host.native["candidate"] = {
                "workspace": {
                    "base_revision": source.commit_sha,
                    "commit_sha": candidate.commit_sha,
                    "tree_sha": candidate.tree_sha,
                },
                "source_digest": candidate.digest,
                "requirements_digest": profile.dependency_digest,
            }
            host.native["plan"] = {"id": str(uuid4()), "digest": "8" * 64}
            host.native["phase"] = "validation"
            host.workspace = lambda: SimpleNamespace(checkout=checkout)
            host.validator = self.runner
            host.factory_enabled = True
            host.stage_deadline = lambda _field: deadline
            host.status = lambda *_args, **_fields: None
            host.context_binding = lambda: {
                "context_id": host.native["context"]["id"],
                "context_digest": host.native["context"]["digest"],
                "policy_digest": policy.digest,
                "attempt": 0,
            }
            host.token = "fixture-claim"
            intents, validations = {}, []

            def record_intent(payload, key):
                intent_id, previous = intents.setdefault(key, (str(uuid4()), payload))
                self.assertEqual(previous, payload)
                return intent_id

            def record_result(kind, payload, _key):
                self.assertEqual(kind, "native_validation")
                result_id = str(uuid4())
                validations.append((result_id, payload))
                return result_id

            def record_factory(_path, request):
                document = request["document"]
                return {
                    "artifact": {
                        "id": str(uuid4()),
                        "document": document,
                        "digest": digest(canonical(document)),
                    }
                }

            host.intent, host.artifact, host.metadata_request = (
                record_intent,
                record_result,
                record_factory,
            )
            factory = FactoryLifecycle(host)
            factory.state["stage"] = "awaiting-gate"
            factory.save_artifact(
                "build",
                {"summary": "Address the follow-up.", "criteria": ["criterion-1"]},
                key="build:1",
                source=candidate,
                execution={
                    "intent_id": str(uuid4()),
                    "result_id": str(uuid4()),
                    "operation_id": str(uuid4()),
                    "adapter": "codex",
                    "model": "fixture",
                    "agent_version": "fixture",
                    "session_id": str(uuid4()),
                    "input_source_digest": source.digest,
                    "input_digest": "1" * 64,
                    "prompt_digest": "2" * 64,
                    "execution_identity": boot,
                    "started_at": 1,
                    "ended_at": 2,
                },
            )
            for stage in ("running", "running", "continue"):
                self.assertEqual(validate_candidate(host), stage)
            self.assertEqual(
                host.native["builder_validation"]["workspace_id"],
                host.native["workspace_id"],
            )
            self.assertNotIn("checks:1", factory.state["artifacts"])
            for stage in ("running", "running", "continue"):
                self.assertEqual(validate_candidate(host), stage)
            self.assertEqual(
                [payload["data"]["purpose"] for _, payload in intents.values()],
                ["builder", "independent"],
            )
            first, second = [item[1]["project_setup"] for item in validations]
            self.assertTrue(same_candidate(first, second))
            self.assertEqual(first["baseline_digest"], baseline["baseline_digest"])
            self.assertEqual(first["commit_sha"], candidate.commit_sha)
            self.assertNotEqual(
                first["setup_operation_id"], prepared["handoff"]["operation_id"]
            )
            for _, validation in validations:
                self.assertEqual(
                    validation["project_setup_observation"],
                    {
                        "acquisition_operations": 0,
                        "setup_operations": 1,
                        "setup_commands": 0,
                        "verified_inputs": 0,
                        "reused_inputs": 0,
                        "downloaded_inputs": 0,
                    },
                )
            checks = factory.state["artifacts"]["checks:1"]["document"]
            self.assertEqual(checks["payload"]["validation_id"], validations[-1][0])
            self.assertEqual(checks["head_sha"], candidate.commit_sha)
            self.assertEqual(factory.state["stage"], "review")

    def test_paused_project_validation_refreshes_and_resumes_only_the_owned_operation(
        self,
    ):
        from .native_lifecycle import NativeFailure, NativeLifecycle

        for phase in ("setup", "validation"):
            with self.subTest(phase=phase), TemporaryDirectory() as directory:
                session = self.prepare()
                identity = session["project_setup"]["execution_identity"]
                manifest = (
                    session["project_setup_certificate"]["manifest"]
                    if phase == "setup"
                    else session["operations"][0]["manifest"]
                )
                operation_id = manifest["operation_id"]
                worker = self.worker
                worker.states[operation_id]["state"] = "running"
                worker.pause, worker.resume = Mock(), Mock()
                capabilities = {
                    **worker.capabilities(),
                    "accepting_work": False,
                    "fenced": False,
                    "active_operation_id": operation_id,
                }
                journal = SimpleNamespace(
                    directory=Path(directory), save=lambda _: None
                )
                controls = Mock(side_effect=[False, True, True])
                registry = Mock()
                registry.create.return_value.diagnostics.return_value = {
                    "auth_available": True
                }
                lifecycle = NativeLifecycle(
                    SimpleNamespace(
                        client=Mock(), journal=journal, checkpoint=controls
                    ),
                    executor=worker,
                    registry=registry,
                    validation_profile=worker.profile,
                )
                validation = (
                    {
                        "project_preparation": {
                            "operations": [
                                {
                                    "manifest": manifest,
                                    "execution_identity": identity,
                                    "prepared": True,
                                }
                            ]
                        }
                    }
                    if phase == "setup"
                    else {"session": session}
                )
                run_id = self.request["run_id"]
                lifecycle.state = {
                    "run": {
                        "run": {
                            "id": run_id,
                            "configuration_snapshot": {
                                "project_setup_version": 1,
                                "project_setup_recipe_digest": worker.profile.digest,
                                "execution_policy": self.request["policy"].to_data(),
                            },
                        },
                        "item": {"source": "github"},
                    },
                    "native": {
                        "phase": "validation",
                        "validation": validation,
                        "source_checked_at": 0,
                        "context": {
                            "document": {
                                "runtime_binding_digest": identity["binding_digest"],
                                "validation_profile": {
                                    "profile_digest": worker.profile.digest
                                },
                                "account": {"backend": "codex", "model": "fixture"},
                            }
                        },
                    },
                }
                lifecycle.status = Mock()
                lifecycle.local_checkpoint = Mock(return_value=True)
                lifecycle.implementation_grant = Mock()
                lifecycle.refresh_source = Mock(
                    return_value={
                        "eligible": True,
                        "repository": {"default_branch": "main"},
                    }
                )
                with patch.object(worker, "capabilities", return_value=capabilities):
                    lifecycle.resources.bind(run_id, worker)
                    lifecycle.resources.operation(run_id, manifest, kind=phase)
                    lifecycle.resources.dispatch(run_id, operation_id)
                    self.assertFalse(lifecycle.checkpoint())
                    self.assertTrue(lifecycle.native["paused"])
                    self.assertTrue(lifecycle.checkpoint())
                    self.assertFalse(lifecycle.native["paused"])
                    lifecycle.refresh_source.assert_called_once()
                    self.assertEqual(
                        [call.kwargs for call in controls.call_args_list], [{}, {}, {}]
                    )
                    worker.pause.assert_called_once_with(operation_id)
                    worker.resume.assert_called_once_with(operation_id)
                    with self.assertRaises(NativeFailure):
                        lifecycle.require_runtime(
                            {**capabilities, "active_operation_id": str(uuid4())},
                            supervising=True,
                        )

    def test_rejected_or_redacted_project_metadata_retains_its_operation_identity(self):
        from .client import APIError, NotFoundError
        from .native_lifecycle import (
            NativeLifecycle,
            NativeMetadataRejected,
            PROJECT_EVIDENCE_HOLD,
        )
        from .recovery import ReconciliationRequired

        for failure in ("rejected", "redacted"):
            with self.subTest(failure=failure), TemporaryDirectory() as directory:
                journal = SimpleNamespace(
                    directory=Path(directory), save=lambda _: None
                )
                client = Mock()
                lifecycle = NativeLifecycle(
                    SimpleNamespace(client=client, journal=journal),
                    executor=self.worker,
                )
                run_id = self.request["run_id"]
                lifecycle.state = {
                    "run": {
                        "run": {
                            "id": run_id,
                            "configuration_snapshot": {"project_setup_version": 1},
                        },
                        "item": {"source": "github", "claim_token": "fixture-claim"},
                    },
                    "native": {},
                }
                payload = {
                    "project_verification": {
                        "state": "passed",
                        "binding_digest": "d" * 64,
                    }
                }
                if failure == "rejected":
                    client.request.side_effect = [
                        APIError("sensitive server response"),
                        NotFoundError("absent"),
                    ]
                    expected_error = NativeMetadataRejected
                else:

                    def redacted_ack(_method, _path, body):
                        return {
                            "evidence": {
                                "operation_id": body["operation_id"],
                                "kind": body["kind"],
                                "data": {"project_verification": "[redacted]"},
                            }
                        }

                    client.request.side_effect = redacted_ack
                    expected_error = ReconciliationRequired
                with self.assertRaises(expected_error) as failed:
                    lifecycle.artifact("native_validation", payload, "verify-result")
                self.assertEqual(str(failed.exception), PROJECT_EVIDENCE_HOLD)
                record = lifecycle.native["metadata"]["verify-result"]
                self.assertFalse(record["acknowledged"])
                if failure == "rejected":
                    self.assertIn(
                        record["operation_id"], lifecycle.native["rejected_metadata"]
                    )
                    self.assertIsNone(lifecycle.state["request"])
                else:
                    self.assertEqual(
                        lifecycle.state["request"]["payload"]["operation_id"],
                        record["operation_id"],
                    )
                    self.assertIsNone(lifecycle.state["request"]["response"])
