from unittest import TestCase

from viberr_executor.artifacts import pack
from viberr_executor.build_plan import package_host, parse_build_plan
from viberr_executor.contracts import digest
from viberr_runner.automatic import (
    AutomaticChecksError,
    freeze_automatic_checks,
    resolve_automatic_checks,
)
from viberr_runner.factory_routing import (
    content_visual_kinds,
    default_configuration,
    route,
)
from viberr_runner.native_validation import CandidateSource

from .trial_builds import rehearsal_build


class RehearsalBuildTests(TestCase):
    def source(self, files):
        return CandidateSource("1" * 40, "2" * 40, pack(files))

    def test_first_candidate_discovers_locked_compiler_from_plan_only_base(self):
        base = rehearsal_build.base_files()
        self.assertEqual(list(base), ["PLAN.md"])
        source = self.source(base)
        frozen = freeze_automatic_checks(rehearsal_build.automatic_proposal(1), source)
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

    def test_protocol_candidate_preserves_bootstrap_and_requires_exact_vectors(self):
        first = rehearsal_build.candidate_files(1)
        second = rehearsal_build.candidate_files(2)
        self.assertEqual({path: second[path] for path in first}, first)
        self.assertFalse(any(path.startswith(".github/workflows/") for path in second))
        vectors = rehearsal_build.VECTORS
        frozen = freeze_automatic_checks(
            rehearsal_build.automatic_proposal(2), self.source(first)
        )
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
