import importlib.util
import unittest


SDK_AVAILABLE = importlib.util.find_spec("vibearr_executor") is not None
if SDK_AVAILABLE:
    from vibearr_executor.artifacts import unpack
    from vibearr_executor.contracts import canonical

    from .analysis_contract import (
        MAX_ANALYSIS_BLOB,
        AnalysisContractError,
        analysis_files,
        analysis_source,
        validate_analysis_identity,
        validate_analysis_report,
    )
    from .review_contract import blob_sha


def sampled_file(content, path="src/metrics.py"):
    return {"path": path, "sha": blob_sha(content.encode(), 40), "content": content}


def bundle():
    return {
        "analysis": {
            "repository_id": 35,
            "owner_id": 42,
            "branch": "release/main",
            "sha": "a" * 40,
            "day": "2026-01-01",
        },
        "files": [
            sampled_file(
                "def average(values):\r\n    return sum(values) / len(values)\r\n"
            )
        ],
    }


def finding(**changes):
    return {
        "kind": "crash",
        "path": "src/metrics.py",
        "line": 2,
        "impact": "Processing an empty playlist stops.",
        "evidence": "The average divides by the number of tracks.",
        "expected": "Empty playlists should complete processing.",
        "sensitive": False,
        "probe": {
            "function": "average",
            "control": [[1, 2]],
            "args": [[]],
            "error": "ZeroDivisionError",
        },
        **changes,
    }


@unittest.skipUnless(SDK_AVAILABLE, "The native executor SDK is not installed.")
class AnalysisContractTests(unittest.TestCase):
    def test_source_archive_binds_exact_module_bytes_and_line_count(self):
        source = bundle()
        file = source["files"][0]
        self.assertEqual(
            analysis_files(source), {file["path"]: {"sha": file["sha"], "lines": 2}}
        )
        self.assertEqual(
            unpack(analysis_source(source)),
            {"analysis.json": (0o644, canonical(source))},
        )
        self.assertEqual(
            analysis_source(source),
            analysis_source(dict(reversed(list(source.items())))),
        )

    def test_identity_requires_provider_ids_named_branch_and_canonical_date(self):
        for change in (
            {"repository_id": True},
            {"owner_id": 0},
            {"branch": "../main"},
            {"branch": "hidden\u202emain"},
            {"sha": "main"},
            {"day": "20260101"},
            {"day": "2026-02-29"},
            {"day": 20260101},
        ):
            with self.subTest(change=change), self.assertRaises(AnalysisContractError):
                validate_analysis_identity({**bundle()["analysis"], **change})

    def test_source_rejects_tampering_invalid_paths_credentials_and_byte_overflow(self):
        file = bundle()["files"][0]
        for files in (
            [{**file, "content": "different"}],
            [{**file, "path": "src/.GiT/metrics.py"}],
            [{**file, "path": "src/metrics.txt"}],
            [file, file],
            [file, sampled_file("x = 1\n", "average.py")],
            [sampled_file("password = 'example-value'\n")],
            [sampled_file("# unsafe \x00\n")],
            [sampled_file("z" * (MAX_ANALYSIS_BLOB + 1))],
            [
                sampled_file("z" * MAX_ANALYSIS_BLOB, f"metric{index}.py")
                for index in range(7)
            ],
        ):
            with (
                self.subTest(paths=[entry["path"] for entry in files]),
                self.assertRaises(AnalysisContractError),
            ):
                analysis_source({**bundle(), "files": files})

    def test_clean_crash_and_optimization_reports_keep_only_model_claims(self):
        files = analysis_files(bundle())
        for item in (
            None,
            finding(),
            finding(kind="optimization", probe=None),
            finding(sensitive=True, probe=None),
        ):
            with self.subTest(item=item):
                report = {"finding": item}
                self.assertEqual(validate_analysis_report(report, files), report)

    def test_report_rejects_fabricated_proof_and_unsafe_or_unpinned_data(self):
        files = analysis_files(bundle())
        for item in (
            finding(verified=True),
            finding(path="src/other.py"),
            finding(line=True),
            finding(line=3),
            finding(evidence="First line\nsecond line"),
            finding(evidence="See https://example.invalid"),
            finding(expected="Enter password = 'example-value'"),
            finding(kind="optimization"),
            finding(sensitive=True),
            finding(probe={**finding()["probe"], "args": [["arbitrary text"]]}),
            finding(probe={**finding()["probe"], "args": [[True]]}),
            finding(probe={**finding()["probe"], "error": "SystemExit"}),
        ):
            with self.subTest(item=item), self.assertRaises(AnalysisContractError):
                validate_analysis_report({"finding": item}, files)
