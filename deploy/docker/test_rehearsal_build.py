from unittest import TestCase
from unittest.mock import Mock, call

from viberr_executor.artifacts import pack
from viberr_executor.build_plan import package_host, parse_build_plan
from viberr_executor.contracts import canonical, digest
from viberr_executor.tool_resolution import (
    TOOL_RESOLUTION_PROFILE_ID,
    catalog_digest,
    package_pin,
    reviewed_packages,
    tool_resolution_catalog,
)
from viberr_executor.validation_profile import ValidationProfile
from viberr_runner.automatic import (
    AutomaticChecksError,
    freeze_automatic_checks,
    proposed_tool_requests,
    resolve_automatic_checks,
    with_resolved_tools,
)
from viberr_runner.factory_routing import (
    content_visual_kinds,
    default_configuration,
    route,
)
from viberr_runner.native_validation import CandidateSource

from .trial_builds import rehearsal_build, rehearsal_runner


class RehearsalBuildTests(TestCase):
    def source(self, files):
        return CandidateSource("1" * 40, "2" * 40, pack(files))

    def freeze(self, issue_number, source):
        proposal = rehearsal_build.automatic_proposal(
            issue_number, source.archive, tool_resolution_catalog()
        )
        requests = proposed_tool_requests(proposal)
        self.assertEqual(proposal["packages"], [])
        self.assertEqual(
            [row["name"] for row in requests], ["corretto", "kotlin", "node"]
        )
        packages = [
            package_pin(pin)
            for row in requests
            for pin in reviewed_packages()[row["name"], row["version"]]
        ]
        resolved = with_resolved_tools(
            proposal,
            packages,
            {
                "operation_id": "f04bfc3e-a0ed-44ae-9238-cb0304edb72a",
                "source_digest": source.digest,
                "catalog_digest": catalog_digest(),
                "receipt_digest": "3" * 64,
                "packages_digest": digest(canonical(packages)),
            },
        )
        return freeze_automatic_checks(resolved, source)

    def test_first_candidate_discovers_locked_compiler_from_plan_only_base(self):
        base = rehearsal_build.base_files()
        self.assertEqual(list(base), ["PLAN.md"])
        source = self.source(base)
        frozen = self.freeze(1, source)
        self.assertEqual(frozen["inputs"][0]["sha256"], digest(base["PLAN.md"][1]))
        with self.assertRaisesRegex(
            AutomaticChecksError, "Required build input is missing"
        ):
            resolve_automatic_checks(frozen, source)

        candidate = self.source(rehearsal_build.candidate_files(1))
        plan = parse_build_plan(resolve_automatic_checks(frozen, candidate))
        self.assertEqual(
            {package_host(pin) for pin in plan.packages},
            {"corretto.aws", "nodejs.org", "repo.maven.apache.org"},
        )
        self.assertEqual(
            {(pin.name, pin.version) for pin in plan.packages if pin.format == "file"},
            rehearsal_build.COMPILER_ARTIFACTS,
        )
        self.assertEqual(len(plan.packages), len(frozen["packages"]))

    def test_intake_requires_the_source_plan_and_advertised_toolchain(self):
        base = rehearsal_build.base_files()
        source = self.source(base)
        catalog = tool_resolution_catalog()
        plan = base["PLAN.md"][1].replace(b"JVM Kotlin", b"unspecified")
        changed = self.source({"PLAN.md": (0o644, plan)})
        with self.assertRaisesRegex(RuntimeError, "PLAN.md must describe"):
            rehearsal_build.automatic_proposal(1, changed.archive, catalog)
        with self.assertRaisesRegex(RuntimeError, "catalog does not advertise"):
            rehearsal_build.automatic_proposal(
                1, source.archive, [row for row in catalog if row["name"] != "node"]
            )

        node = next(row for row in catalog if row["name"] == "node")
        node["version"] = "22.15.0"
        proposal = rehearsal_build.automatic_proposal(1, source.archive, catalog)
        self.assertIn({"name": "node", "version": "22.15.0"}, proposal["tool_requests"])

    def test_provider_delegates_pre_edit_resolution_and_preserves_its_scope(self):
        worker = Mock()
        worker.capabilities.return_value = {
            "instance_id": "worker",
            "worker_boot": "boot",
            "binding_digest": "a" * 64,
        }
        worker.upload.side_effect = lambda kind, data: {"sha256": digest(data)}
        provider = rehearsal_runner.Provider(
            worker,
            ValidationProfile("sha256:" + "a" * 64, "sha256:" + "b" * 64, "c" * 64),
            rehearsal_runner.Interruptions(),
            rehearsal_build,
        )
        provider.current_run = ("run", 1, False)
        source = pack(rehearsal_build.base_files())
        context = canonical({"kind": "tool-resolution"})
        manifest = {
            "profile_id": TOOL_RESOLUTION_PROFILE_ID,
            "phase": "setup",
            "run_id": "run",
            "operation_id": "resolve",
            "source_digest": provider.upload("source", source)["sha256"],
            "context_digest": provider.upload("context", context)["sha256"],
        }
        with self.assertRaisesRegex(RuntimeError, "after intake"):
            provider.prepare(manifest)
        worker.upload.assert_not_called()

        provider.calls.append({"run_id": "run", "role": "intake"})
        self.assertIs(provider.prepare(manifest), worker.prepare.return_value)
        self.assertEqual(
            worker.upload.call_args_list,
            [call("source", source), call("context", context)],
        )
        worker.prepare.assert_called_once_with(manifest)
        self.assertIs(provider.start("resolve"), worker.start.return_value)
        worker.start.assert_called_once_with("resolve")
        self.assertIs(provider.status("resolve"), worker.status.return_value)
        self.assertIs(
            provider.termination_receipt("resolve"),
            worker.termination_receipt.return_value,
        )
        self.assertNotIn("resolve", provider.manifests)

        with self.assertRaisesRegex(RuntimeError, "once after intake"):
            provider.prepare({**manifest, "operation_id": "duplicate"})
        offline = {
            **manifest,
            "profile_id": "dynamic-build-validation",
            "phase": "validation",
            "operation_id": "offline",
            "network_hosts": [],
            "context_digest": provider.upload(
                "context",
                canonical(
                    {"environment_preparation": {"resolution_operation_id": "resolve"}}
                ),
            )["sha256"],
        }
        self.assertIs(provider.prepare(offline), worker.prepare.return_value)
        worker.prepare.assert_called_with(offline)
        self.assertIs(provider.start("offline"), worker.start.return_value)
        self.assertNotIn("offline", provider.manifests)
        with self.assertRaisesRegex(RuntimeError, "original tool resolution"):
            provider.prepare({**offline, "network_hosts": ["nodejs.org"]})
        provider.current_run = ("run", 1, True)
        with self.assertRaisesRegex(RuntimeError, "after intake"):
            provider.prepare(manifest)
        self.assertEqual(worker.prepare.call_count, 2)

    def test_protocol_candidate_preserves_bootstrap_and_requires_exact_vectors(self):
        first = rehearsal_build.candidate_files(1)
        second = rehearsal_build.candidate_files(2)
        self.assertEqual({path: second[path] for path in first}, first)
        self.assertFalse(any(path.startswith(".github/workflows/") for path in second))
        vectors = rehearsal_build.VECTORS
        frozen = self.freeze(2, self.source(first))
        plan = parse_build_plan(resolve_automatic_checks(frozen, self.source(second)))
        locks = {lock.path: lock.sha256 for lock in plan.locks}
        self.assertEqual(locks[vectors], digest(second[vectors][1]))
        self.assertIn("${SOURCE}/" + vectors, plan.checks[1].argv)
        self.assertIn("protocol.test.mjs", plan.checks[2].argv)
        del second[vectors]
        with self.assertRaisesRegex(AutomaticChecksError, r"protocol/vectors\.txt"):
            resolve_automatic_checks(frozen, self.source(second))

    def test_rehearsal_candidates_route_to_code_and_security_review(self):
        before = rehearsal_build.base_files()
        intake = {"risk": "low", "surfaces": ["security"]}
        for issue in (1, 2):
            with self.subTest(issue=issue):
                after = rehearsal_build.candidate_files(issue)
                paths = sorted(
                    path
                    for path in before.keys() | after.keys()
                    if before.get(path) != after.get(path)
                )
                routing = route(
                    default_configuration(),
                    intake,
                    paths,
                    visual_paths=content_visual_kinds(paths, before, after),
                )
                self.assertEqual(routing["visual_requirements"], [])
                self.assertEqual(
                    routing["required_reviewers"],
                    ["reviewer-code", "reviewer-security"],
                )
                before = after
