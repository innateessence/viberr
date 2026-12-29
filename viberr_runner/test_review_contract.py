from copy import deepcopy
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

SDK_AVAILABLE = importlib.util.find_spec("viberr_executor") is not None
if SDK_AVAILABLE:
    from viberr_executor.artifacts import unpack
    from viberr_executor.compact_profiles import profiles
    from viberr_executor.contracts import Rejected, canonical
    from viberr_executor.private_review_task import private_stdin

    from .review_contract import (
        MAX_INCOMING_REVIEW_FILES,
        PULL_FIELDS,
        blob_sha,
        incoming_batches,
        review_lines,
        review_source,
        validate_review_path,
        validate_review_profile,
        validate_review_report,
    )
    from .test_native_conformance import RecordedExecutor
    from .native_conformance import require_factory_capabilities


def review_bundle():
    content = "new\n"
    return {
        "pull": {
            "repository_id": 99,
            "repository_owner_id": 42,
            "number": 1,
            "pull_id": 1001,
            "base_sha": "a" * 40,
            "head_repository_id": 511,
            "head_owner_id": 271,
            "head_sha": "b" * 40,
            "draft": False,
        },
        "files": [
            {
                "path": "answer.py",
                "previous_path": "",
                "status": "modified",
                "blob_sha": blob_sha(content.encode(), 40),
                "patch": "@@ -1 +1 @@\n-old\n+new",
                "additions": 1,
                "deletions": 1,
                "content": content,
            }
        ],
    }


def review_finding(**changes):
    return {
        "path": "answer.py",
        "line": 1,
        "impact": "The response now fails validation.",
        "evidence": "The new value differs from the consumer's supported values.",
        "sensitive": False,
        **changes,
    }


def reviewer_profile():
    worker = RecordedExecutor()
    worker.profiles["reviewer-code"] = next(
        profile
        for profile in profiles(worker.image, "0" * 64)[0]
        if profile.profile_id == "factory-reviewer-code"
    )
    capabilities = worker.capabilities()
    capabilities["factory_roles"]["reviewer-code"]["qualification"]["checks"][
        "private_review_no_execution"
    ] = True
    return require_factory_capabilities(capabilities, ["reviewer-code"])[
        "reviewer-code"
    ]


@unittest.skipUnless(SDK_AVAILABLE, "The native executor SDK is not installed.")
class ReviewContractTests(unittest.TestCase):
    def test_source_is_canonical_and_contains_only_one_inert_file(self):
        bundle = review_bundle()
        self.assertEqual(PULL_FIELDS, set(bundle["pull"]))
        archive = review_source(bundle)
        self.assertEqual(unpack(archive), {"review.json": (0o644, canonical(bundle))})
        reordered = dict(reversed(list(bundle.items())))
        self.assertEqual(review_source(reordered), archive)
        self.assertEqual(
            review_lines(bundle), {"answer.py": {"side": "right", "ranges": [[1, 1]]}}
        )

    def test_incoming_source_partitions_complete_files_and_preserves_worker_limit(self):
        bundle = review_bundle()
        file = bundle["files"][0]
        self.assertEqual(incoming_batches(bundle), [bundle])
        expected_paths = [f"src/file-{i:02}.py" for i in range(9)]
        bundle["files"] = [{**file, "path": path} for path in reversed(expected_paths)]
        batches = incoming_batches(bundle)
        self.assertEqual([len(batch["files"]) for batch in batches], [8, 1])
        self.assertEqual(
            [file["path"] for batch in batches for file in batch["files"]],
            expected_paths,
        )
        lines = review_lines(bundle, allow_batches=True)
        self.assertEqual(
            lines,
            {
                path: anchor
                for batch in batches
                for path, anchor in review_lines(batch).items()
            },
        )
        directory = self.enterContext(TemporaryDirectory())
        source = Path(directory) / "review.tar"
        for batch in batches:
            self.assertEqual(batch["pull"], bundle["pull"])
            source.write_bytes(review_source(batch))
            self.assertTrue(private_stdin(source, "review").endswith(canonical(batch)))
        source.write_bytes(review_source(bundle))
        with self.assertRaisesRegex(Rejected, "Private review input is invalid"):
            private_stdin(source, "review")

        bundle["files"].append(bundle["files"][0])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            incoming_batches(bundle)
        bundle["files"] = [
            {**file, "path": f"src/file-{i:02}.py"}
            for i in range(MAX_INCOMING_REVIEW_FILES + 1)
        ]
        with self.assertRaisesRegex(ValueError, "changed-file bounds"):
            review_lines(bundle, allow_batches=True)
        with self.assertRaisesRegex(ValueError, "changed-file bounds"):
            incoming_batches(bundle)

    def test_partial_malformed_and_unpinned_patches_are_rejected(self):
        for change in (
            {"patch": "@@ -1 +1 @@\n-old"},
            {"patch": "@@ -1 +1 @@\n-old\n+other"},
            {"patch": "@@ -1 +2 @@\n-old\n+new"},
            {"patch": "@@ -1 +1 @@\n-old\n+new\n\\ No newline at end of file"},
            {"patch": ""},
            {"blob_sha": "a" * 40},
            {"additions": 2},
            {"additions": True},
        ):
            with self.subTest(change=change):
                bundle = review_bundle()
                bundle["files"][0].update(change)
                with self.assertRaises(ValueError):
                    review_lines(bundle)

    def test_deleted_files_and_empty_head_files_use_original_lines(self):
        bundle = review_bundle()
        file = bundle["files"][0]
        file.update(patch="@@ -1,2 +0,0 @@\n-one\n-two", additions=0, deletions=2)
        for status, content in (("modified", ""), ("removed", "one\ntwo\n")):
            with self.subTest(status=status):
                file.update(
                    status=status,
                    content=content,
                    blob_sha=blob_sha(content.encode(), 40),
                )
                self.assertEqual(
                    review_lines(bundle),
                    {"answer.py": {"side": "left", "ranges": [[1, 2]]}},
                )

    def test_preimage_validation_rejects_a_false_removed_line_and_omitted_changes(self):
        bundle = review_bundle()
        with self.assertRaisesRegex(ValueError, "verified source"):
            review_lines(bundle, preimages={"answer.py": "wrong\n"})
        content = "new\nunmentioned change\n"
        bundle["files"][0].update(
            content=content, blob_sha=blob_sha(content.encode(), 40)
        )
        with self.assertRaisesRegex(ValueError, "omits differences"):
            review_lines(bundle, preimages={"answer.py": "old\nunmentioned old text\n"})

    def test_middle_deletion_has_a_surviving_head_anchor(self):
        bundle = review_bundle()
        content = "first\nlast\n"
        bundle["files"][0].update(
            patch="@@ -2 +1,0 @@\n-deleted",
            content=content,
            blob_sha=blob_sha(content.encode(), 40),
            additions=0,
            deletions=1,
        )
        self.assertEqual(
            review_lines(bundle), {"answer.py": {"side": "right", "ranges": [[2, 2]]}}
        )

    def test_hunks_preserve_crlf_and_missing_final_newline(self):
        bundle = review_bundle()
        content = "first\r\nnew"
        bundle["files"][0].update(
            patch="@@ -1,2 +1,2 @@\n first\r\n-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file",
            content=content,
            blob_sha=blob_sha(content.encode(), 40),
        )
        self.assertEqual(
            review_lines(bundle), {"answer.py": {"side": "right", "ranges": [[1, 2]]}}
        )
        content = "new\nsame\n"
        bundle["files"][0].update(
            patch="@@ -1,2 +1,2 @@\n-old\n\\ No newline at end of file\n+new\n same",
            content=content,
            blob_sha=blob_sha(content.encode(), 40),
        )
        with self.assertRaises(ValueError):
            review_lines(bundle)

    def test_unsupported_paths_are_rejected_before_a_provider_request(self):
        for path in (
            "",
            ".",
            "..",
            "/absolute",
            "a//b",
            "a/../b",
            "a/.GiT/config",
            "a\\b",
            "a\nb",
            "a\ud800",
            "a" * 513,
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_review_path(path)

    def test_reports_require_trusted_lines_types_and_safe_bounded_text(self):
        lines = review_lines(review_bundle())
        clean = {"findings": []}
        report = {"findings": [review_finding()]}
        self.assertEqual(validate_review_report(clean, lines), clean)
        self.assertEqual(validate_review_report(report, lines), report)
        for finding in (
            review_finding(path="unrelated.py"),
            review_finding(line=2),
            review_finding(line=True),
            review_finding(line=1.0),
            review_finding(sensitive=1),
            review_finding(url="https://example.invalid"),
            review_finding(impact=" "),
            review_finding(evidence="Authorization: Bearer example_01234567"),
            review_finding(evidence="Token ghp_example_01234567"),
            review_finding(evidence='password = "example-value"'),
            review_finding(evidence="e" * 2049),
            review_finding(evidence="Invalid \ud800"),
            review_finding(check="invented"),
            review_finding(check="Compatibility"),
            review_finding(check=["empty_input"]),
            review_finding(check=None),
        ):
            with self.subTest(finding=finding), self.assertRaises(ValueError):
                validate_review_report({"findings": [finding]}, lines)
        with self.assertRaises(ValueError):
            validate_review_report({"findings": [review_finding()] * 11}, lines)
        with self.assertRaises(ValueError):
            validate_review_report(
                {
                    "findings": [review_finding(evidence="界" * 650, impact="界" * 160)]
                    * 10
                },
                lines,
            )

    def test_specific_check_and_explicit_private_check_preserve_the_report(self):
        lines = review_lines(review_bundle())
        report = {
            "findings": [
                review_finding(check="empty_input"),
                review_finding(check="private"),
            ]
        }
        self.assertEqual(validate_review_report(report, lines), report)

    def test_profile_requires_exact_read_only_qualified_entry(self):
        profile = reviewer_profile()
        self.assertEqual(validate_review_profile(profile), profile)
        for change in (
            {"profile_id": "factory-build"},
            {"source_access": "read_write"},
            {"arbitrary_evidence": "raw content"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_review_profile({**profile, **change})
        wrong = deepcopy(profile)
        wrong["qualification"]["checks"]["source_write_denied"] = False
        with self.assertRaises(ValueError):
            validate_review_profile(wrong)
        wrong = deepcopy(profile)
        del wrong["qualification"]["checks"]["private_review_no_execution"]
        with self.assertRaises(ValueError):
            validate_review_profile(wrong)
        wrong = deepcopy(profile)
        wrong["profile_digest"] = wrong["qualification"]["profile_digest"] = "7" * 64
        with self.assertRaises(ValueError):
            validate_review_profile(wrong)

    def test_analysis_requires_its_own_measured_isolation_check(self):
        profile = reviewer_profile()
        self.assertEqual(validate_review_profile(profile), profile)
        with self.assertRaises(ValueError):
            validate_review_profile(profile, analysis=True)
        checks = profile["qualification"]["checks"]
        checks["private_analysis_no_execution"] = True
        self.assertEqual(validate_review_profile(profile), profile)
        self.assertEqual(validate_review_profile(profile, analysis=True), profile)
        checks["private_analysis_no_execution"] = "true"
        for analysis in (False, True):
            with self.subTest(analysis=analysis), self.assertRaises(ValueError):
                validate_review_profile(profile, analysis=analysis)
