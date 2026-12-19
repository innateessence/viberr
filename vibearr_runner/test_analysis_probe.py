import importlib.util
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SDK_AVAILABLE = importlib.util.find_spec("vibearr_executor") is not None
if SDK_AVAILABLE:
    from vibearr_executor.artifacts import extract, unpack
    from vibearr_executor.contracts import canonical

    from . import analysis_probe


MEAN = "def average(values):\n    return sum(values) / len(values)\n"


def crash_report(*, line=2, **probe_changes):
    return {
        "finding": {
            "kind": "crash",
            "path": "metrics.py",
            "line": line,
            "impact": "An empty input interrupts its caller.",
            "evidence": "The divisor is zero for an empty list.",
            "expected": "Handle empty input without an unexpected exception.",
            "sensitive": False,
            "probe": {
                "function": "average",
                "control": [[1, 2]],
                "args": [[]],
                "error": "ZeroDivisionError",
                **probe_changes,
            },
        }
    }


@unittest.skipUnless(SDK_AVAILABLE, "The native executor SDK is not installed.")
class AnalysisProbeTests(unittest.TestCase):
    def run_probe(self, content, report):
        archive = analysis_probe.probe_source(report, content)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            extract(archive, root)
            suite = unittest.TestSuite(
                [analysis_probe.CalculatorProbe("test_reproduces_cited_failure")]
            )
            output = StringIO()
            with patch.object(
                analysis_probe, "__file__", str(root / "tests/test_vibearr_probe.py")
            ):
                result = unittest.TextTestRunner(stream=output).run(suite)
        return result.wasSuccessful(), output.getvalue()

    def test_archive_contains_only_exact_subject_data_and_installed_check(self):
        report = crash_report()
        archive = analysis_probe.probe_source(report, MEAN)
        files = unpack(archive)
        self.assertEqual(
            set(files), {"subject.txt", "probe.json", "tests/test_vibearr_probe.py"}
        )
        self.assertEqual(files["subject.txt"], (0o644, MEAN.encode()))
        self.assertEqual(
            files["probe.json"],
            (
                0o644,
                canonical(
                    {"path": "metrics.py", "line": 2, **report["finding"]["probe"]}
                ),
            ),
        )
        self.assertEqual(
            files["tests/test_vibearr_probe.py"],
            (0o644, Path(analysis_probe.__file__).read_bytes()),
        )
        self.assertEqual(analysis_probe.probe_source(crash_report(), MEAN), archive)

    def test_probe_validation_rejects_unusable_or_non_numeric_arguments(self):
        for changes in (
            {"function": "average()"},
            {"function": "return"},
            {"args": [[float("nan")]]},
            {"args": [[float("inf")]]},
            {"args": [[10**10]]},
            {"args": [["not a number"]]},
            {"args": [[True]]},
            {"args": [[[1]]]},
            {"args": [[0] * 33]},
            {"args": [1, 0]},
            {"args": [[1, 2]]},
            {"error": "TypeError"},
            {"verified": True},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaises(analysis_probe.AnalysisContractError),
            ):
                analysis_probe.validate_probe(
                    crash_report(**changes)["finding"]["probe"]
                )

    def test_only_non_sensitive_crashes_can_be_packaged(self):
        for changes in (
            {"sensitive": True},
            {"kind": "optimization"},
            {"probe": None},
            {"path": "../metrics.py"},
        ):
            report = crash_report()
            report["finding"].update(changes)
            with (
                self.subTest(changes=changes),
                self.assertRaises(analysis_probe.AnalysisContractError),
            ):
                analysis_probe.probe_source(report, MEAN)

    def test_fixed_calculations_reproduce_the_cited_error(self):
        cases = (
            (MEAN, crash_report()),
            (
                "def edge(values):\n    return values[0]\n",
                crash_report(function="edge", error="IndexError"),
            ),
            (
                "def edge(values):\n    return values[-1]\n",
                crash_report(function="edge", error="IndexError"),
            ),
            (
                "def ratio(x, y):\n    return x / y\n",
                crash_report(function="ratio", control=[1.5, 2], args=[1, 0]),
            ),
        )
        for content, report in cases:
            with self.subTest(content=content):
                passed, log = self.run_probe(content, report)
                self.assertTrue(passed, log)

    def test_utf8_source_can_include_docstrings_and_other_supported_calculators(self):
        content = (
            '# coding: utf-8\n"""Métrics."""\n'
            'def average(values):\n    """Arithmetic mean."""\n    return sum(values) / len(values)\n'
            "def ratio(numerator, denominator):\n    return numerator / denominator\n"
        )
        passed, log = self.run_probe(content, crash_report(line=5))
        self.assertTrue(passed, log)

    def test_unsupported_or_ambiguous_source_stays_unverified(self):
        for content, report in (
            (MEAN, crash_report(line=1)),
            (MEAN, crash_report(function="missing")),
            (MEAN + MEAN, crash_report()),
            ("# coding: latin-1\n" + MEAN, crash_report(line=3)),
            (
                "# ordinary comment\r# coding: missing-codec\r" + MEAN,
                crash_report(line=4),
            ),
            ("import math\n" + MEAN, crash_report(line=3)),
            ("sum = len\n" + MEAN, crash_report(line=3)),
            ("@decorator\n" + MEAN, crash_report(line=3)),
            (
                "def average(values=()):\n    return sum(values) / len(values)\n",
                crash_report(),
            ),
            ("def average(sum):\n    return sum(sum) / len(sum)\n", crash_report()),
            (
                "def average(__debug__):\n    return sum(__debug__) / len(__debug__)\n",
                crash_report(),
            ),
            (
                "def average(values):\n    return sum(values) / len(values) if values else 0\n",
                crash_report(),
            ),
            (
                "def average(values):\n    return sum(values) / (\n        len(values)\n    )\n",
                crash_report(),
            ),
            (
                "def average(values):\n    return values[0.0]\n",
                crash_report(error="IndexError"),
            ),
            (
                "def average(values):\n    return values[False]\n",
                crash_report(error="IndexError"),
            ),
        ):
            with self.subTest(content=content, report=report):
                passed, log = self.run_probe(content, report)
                self.assertFalse(passed)
                self.assertIn(analysis_probe.UNSUPPORTED, log)

    def test_failing_control_different_error_or_missing_crash_cannot_prove_finding(
        self,
    ):
        for report, message in (
            (
                crash_report(control=[[]], args=[[1]]),
                "The calculator control input failed.",
            ),
            (
                crash_report(error="IndexError"),
                "The cited calculator exception differs.",
            ),
            (crash_report(args=[[4]]), "ZeroDivisionError not raised"),
        ):
            with self.subTest(report=report):
                passed, log = self.run_probe(MEAN, report)
                self.assertFalse(passed)
                self.assertIn(message, log)
