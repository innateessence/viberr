from datetime import datetime, timedelta, timezone
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from viberr_runner.native_lifecycle import NativeLifecycle
from viberr_runner.native_codex import AUTH_PROMPT

from .artifacts import pack
from .build_plan import BuildPlan, Lock, parse_packages
from .contracts import canonical, digest, Rejected
from .compact_profiles import profiles
from .dynamic_build import VALIDATION_PROFILE_ID, BuildWaiting
from .npm_bootstrap import GENERATED_LOCK, METADATA_INDEX, bootstrap_context
from .npm_worker import builder_attachment, prepare_bootstrap, require_builder_profile
from .slots import SlotRuntime
from .tool_resolution import reviewed_tool_pins
from .tool_resolution import TOOL_RESOLUTION_PROFILE_ID


class NpmBootstrapBoundaryTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = b'{"private":true,"devDependencies":{"cli":"^1.0.0"}}'
        self.archive = pack({"package.json": (0o644, self.base)})
        self.source_digest = digest(self.archive)
        self.identity = {"worker_boot": str(uuid4())}
        self.probe_id = str(uuid4())
        self.current = {
            "run_id": str(uuid4()),
            "operation_id": str(uuid4()),
            "source_digest": self.source_digest,
            "deadline": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        }
        self.manifest = {
            **self.current,
            "operation_id": self.probe_id,
            "profile_id": VALIDATION_PROFILE_ID,
        }
        self.binding = {"policy_digest": "f" * 64}
        self.project = {
            "root": ".",
            "manifest": "package.json",
            "lock": "package-lock.json",
            "node": "node",
        }
        base_probe_id = str(uuid4())
        resolution_id = str(uuid4())
        self.spec = {
            "project": self.project,
            "metadata_ids": [],
            "base_probe_id": base_probe_id,
        }
        self.plan = BuildPlan(
            (Lock("package.json", digest(self.base)),),
            parse_packages(reviewed_tool_pins("node", "22.14.0", ".")),
            (),
            2,
        )
        self.previous = {
            "plan": {},
            "npm_bootstrap": self.spec,
            "environment_preparation": self.binding,
        }
        self.result = {
            "operation_id": self.probe_id,
            "run_id": self.current["run_id"],
            "execution_identity": self.identity,
            "exit_code": 0,
            "terminated": True,
            "canceled": False,
            "timed_out": False,
            "npm_bootstrap": {"missing": ["cli"]},
        }
        self.record = {
            "state": "exited",
            "worker_boot": self.identity["worker_boot"],
            "execution_identity": self.identity,
            "manifest": self.manifest,
            "result": self.result,
            "descendants_terminated": True,
        }
        self.record["receipt_digest"] = SlotRuntime.receipt_digest(self.record)
        resolution = self.sealed_variant(
            resolution_id,
            TOOL_RESOLUTION_PROFILE_ID,
            {"tool_resolution": {"downloaded_bytes": 1024}},
        )
        self.binding.update(
            resolution_operation_id=resolution_id,
            resolution_receipt_digest=resolution["receipt_digest"],
        )
        base = self.sealed_variant(
            base_probe_id,
            VALIDATION_PROFILE_ID,
            {"environment_preparation": {"state": "prepared"}},
        )
        records = {
            self.probe_id: self.record,
            resolution_id: resolution,
            base_probe_id: base,
        }
        base_document = {
            "plan": {},
            "setup_operation_id": resolution_id,
            "environment_preparation": self.binding,
        }
        self.runtime = Mock()
        self.runtime.record.side_effect = records.__getitem__
        self.runtime.context.side_effect = lambda record: (
            base_document if record is base else self.previous
        )
        self.runtime.receipt_digest = SlotRuntime.receipt_digest
        self.runtime.inputs = self.root / "inputs"
        self.runtime.inputs.mkdir()
        self.runtime.artifacts = self.root / "artifacts"
        self.runtime.artifacts.mkdir()
        (self.runtime.artifacts / self.source_digest).write_bytes(self.archive)
        self.runtime.path.side_effect = lambda operation: self.root / operation
        (self.root / self.probe_id).mkdir()

    def sealed_variant(self, operation_id, profile, fields):
        record = {
            **self.record,
            "manifest": {
                **self.manifest,
                "operation_id": operation_id,
                "profile_id": profile,
            },
            "result": {**self.result, **fields, "operation_id": operation_id},
        }
        record["receipt_digest"] = SlotRuntime.receipt_digest(record)
        return record

    def test_metadata_grant_uses_only_identities_from_the_exact_sealed_probe(self):
        document = {
            "plan": {},
            "npm_bootstrap": {**self.spec, "probe_id": self.probe_id},
        }
        environment = {}
        prepare_bootstrap(
            self.runtime,
            document,
            self.current,
            self.plan,
            self.identity,
            offline=False,
            environment=environment,
        )
        request = Path(environment["VIBERR_NPM_METADATA_FETCH"])
        self.assertEqual(request.name, METADATA_INDEX)
        self.assertEqual(
            request.read_bytes(),
            canonical({"missing": ["cli"], "remaining": 32 * 1024 * 1024}),
        )
        self.result["npm_bootstrap"]["missing"] = ["unrelated"]
        with self.assertRaises(BuildWaiting):
            prepare_bootstrap(
                self.runtime,
                document,
                self.current,
                self.plan,
                self.identity,
                offline=False,
            )
        self.record["receipt_digest"] = SlotRuntime.receipt_digest(self.record)
        with self.assertRaises(BuildWaiting):
            prepare_bootstrap(
                self.runtime,
                document,
                self.current,
                self.plan,
                {"worker_boot": str(uuid4())},
                offline=False,
            )
        with self.assertRaises(BuildWaiting):
            prepare_bootstrap(
                self.runtime,
                document,
                {**self.current, "deadline": "different"},
                self.plan,
                self.identity,
                offline=False,
            )

    def test_metadata_grant_can_resume_but_cannot_branch(self):
        document = {
            "plan": {},
            "npm_bootstrap": {**self.spec, "probe_id": self.probe_id},
        }
        for _ in range(2):
            prepare_bootstrap(
                self.runtime,
                document,
                self.current,
                self.plan,
                self.identity,
                offline=False,
            )
        self.runtime.save.assert_called_once()
        with self.assertRaisesRegex(BuildWaiting, "already advanced"):
            prepare_bootstrap(
                self.runtime,
                document,
                {**self.current, "operation_id": str(uuid4())},
                self.plan,
                self.identity,
                offline=False,
            )

    def test_first_lock_is_read_only_and_bound_to_the_original_builder_source(self):
        lock = b'{"lockfileVersion":3,"packages":{}}'
        proof = {"path": "package-lock.json", "size": len(lock), "sha256": digest(lock)}
        self.result["npm_bootstrap"] = proof
        self.record["receipt_digest"] = SlotRuntime.receipt_digest(self.record)
        reference = {
            **proof,
            "operation_id": self.probe_id,
            "receipt_digest": self.record["receipt_digest"],
            "source_digest": self.source_digest,
            "run_id": self.current["run_id"],
        }
        (self.root / self.probe_id / GENERATED_LOCK).write_bytes(lock)
        with self.assertRaisesRegex(Rejected, "successful offline install"):
            builder_attachment(self.runtime, self.current, self.identity, reference)
        smoke_id = str(uuid4())
        smoke = {
            **self.record,
            "manifest": {**self.manifest, "operation_id": smoke_id},
            "result": {
                **self.result,
                "operation_id": smoke_id,
                "environment_preparation": {"state": "prepared"},
            },
        }
        smoke["receipt_digest"] = SlotRuntime.receipt_digest(smoke)
        records = {smoke_id: smoke, self.probe_id: self.record}
        self.runtime.record.side_effect = records.__getitem__
        smoke_context = {"npm_smoke": {"lock": reference}}
        self.runtime.context.side_effect = lambda record: (
            smoke_context if record is smoke else self.previous
        )
        reference = {
            **reference,
            "smoke_operation_id": smoke_id,
            "smoke_receipt_digest": smoke["receipt_digest"],
        }
        builder_attachment(
            self.runtime, self.current, self.identity, reference, stage=True
        )
        generated = self.runtime.inputs / GENERATED_LOCK
        self.assertEqual(generated.read_bytes(), lock)
        self.assertEqual(generated.stat().st_mode & 0o777, 0o444)
        with self.assertRaises(Rejected):
            builder_attachment(
                self.runtime,
                {**self.current, "source_digest": "a" * 64},
                self.identity,
                reference,
            )
        smoke["result"]["environment_preparation"]["state"] = "waiting"
        with self.assertRaises(BuildWaiting):
            builder_attachment(self.runtime, self.current, self.identity, reference)
        smoke["result"]["environment_preparation"]["state"] = "prepared"
        (self.root / self.probe_id / GENERATED_LOCK).write_bytes(b"changed")
        with self.assertRaises(BuildWaiting):
            builder_attachment(self.runtime, self.current, self.identity, reference)

    def test_only_installed_editable_builder_profiles_receive_a_lock(self):
        installed, _ = profiles("sha256:" + "a" * 64, "b" * 64)
        by_id = {profile.profile_id: profile for profile in installed}
        ordinary = by_id["native-default"]
        document = {"adapter": "codex", "prompt": "Apply the approved change."}
        require_builder_profile(ordinary, document)
        require_builder_profile(
            by_id["factory-build"], {**document, "factory_role": "build"}
        )
        for profile, context in (
            (ordinary, {**document, "prompt": AUTH_PROMPT}),
            (ordinary, {**document, "adapter": "geminicli"}),
            (ordinary, {**document, "factory_role": "reviewer-code"}),
            (replace(ordinary, argv=("/bin/bash",)), document),
            *(
                (by_id["factory-" + role], {**document, "factory_role": role})
                for role in (
                    "intake",
                    "specification",
                    "reviewer-code",
                    "reviewer-security",
                    "decision",
                )
            ),
        ):
            with self.subTest(profile=profile.profile_id, context=context):
                with self.assertRaisesRegex(Rejected, "editable builder session"):
                    require_builder_profile(profile, context)

    def test_metadata_context_rejects_caller_supplied_identities_and_excess_rounds(
        self,
    ):
        with self.assertRaises(Rejected):
            bootstrap_context(
                {**self.spec, "probe_id": self.probe_id, "missing": ["cli"]},
                offline=False,
            )
        rounds = [str(uuid4()) for _ in range(13)]
        with self.assertRaises(Rejected):
            bootstrap_context({**self.spec, "metadata_ids": rounds}, offline=True)

    def test_supervision_and_resume_select_the_relevant_npm_operation(self):
        native = object.__new__(NativeLifecycle)
        entries = {
            name: {"prepared": True, "manifest": {"operation_id": str(uuid4())}}
            for name in ("tools", "round_zero", "metadata", "round_one", "smoke")
        }
        native.state = {
            "run": {"run": {"id": self.current["run_id"]}},
            "native": {
                "phase": "factory",
                "factory": {
                    "stage": "intake",
                    "roles": {
                        "intake": {
                            "tool_resolution": {
                                **entries["tools"],
                                "npm_bootstrap": {
                                    "0": {
                                        "resolution": entries["round_zero"],
                                        "metadata": entries["metadata"],
                                    },
                                    "1": {"resolution": entries["round_one"]},
                                },
                                "npm_smoke": {"setup": entries["smoke"]},
                            }
                        },
                    },
                },
            },
        }
        native.resources = Mock()
        dispatched = {
            entry["manifest"]["operation_id"]: True
            for name, entry in entries.items()
            if name != "smoke"
        }
        native.resources.load.return_value = {"dispatched": dispatched}
        self.assertEqual(
            native.intake_tool_setup(dispatched_only=True), entries["round_one"]
        )
        self.assertEqual(
            native.intake_tool_setup(entries["metadata"]["manifest"]["operation_id"]),
            entries["metadata"],
        )
