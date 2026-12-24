from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ENTRYPOINT = Path(__file__).with_name("validation_unittest.py").resolve()


class StandardLibraryValidationTests(unittest.TestCase):
    def run_checks(self, files):
        with TemporaryDirectory() as name:
            root = Path(name)
            for relative, contents in files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
            return subprocess.run(
                [sys.executable, "-I", "-S", "-B", str(ENTRYPOINT)],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )

    def test_tests_can_import_project_root_and_src_without_shadowing_stdlib(self):
        observed = self.run_checks(
            {
                "example.py": "value = 2\n",
                "src/another.py": "value = 3\n",
                "unittest.py": "raise RuntimeError('loaded candidate unittest')\n",
                "tests/fractions.py": "raise RuntimeError('loaded candidate fractions')\n",
                "tests/test_example.py": """\
import sys
import unittest
from fractions import Fraction
from example import value as first
from another import value as second

class SampleTest(unittest.TestCase):
    def test_addition(self):
        self.assertTrue(sys.flags.isolated and sys.flags.no_site)
        self.assertEqual(Fraction(first + second), 5)
""",
            }
        )
        self.assertEqual(observed.returncode, 0, observed.stderr)
        self.assertIn("Ran 1 test", observed.stderr)

    def test_tests_package_supports_relative_imports(self):
        observed = self.run_checks(
            {
                "tests/__init__.py": "",
                "tests/helper.py": "value = 5\n",
                "tests/test_example.py": """\
import unittest
from .helper import value

class SampleTest(unittest.TestCase):
    def test_helper(self):
        self.assertEqual(value, 5)
""",
            }
        )
        self.assertEqual(observed.returncode, 0, observed.stderr)
        self.assertIn("Ran 1 test", observed.stderr)

    def test_missing_or_empty_suite_fails(self):
        for path, diagnostic in (
            ("test_example.py", "Required unittest directory"),
            ("tests/test_example.py", "collected no tests"),
        ):
            with self.subTest(path=path):
                observed = self.run_checks({path: "value = 1\n"})
                self.assertEqual(observed.returncode, 1, observed.stderr)
                self.assertIn(diagnostic, observed.stderr)

    def test_suite_where_every_test_is_skipped_fails(self):
        observed = self.run_checks(
            {
                "tests/test_example.py": """\
import unittest

class SampleTest(unittest.TestCase):
    @unittest.skip('fixture')
    def test_example(self):
        pass
""",
            }
        )
        self.assertEqual(observed.returncode, 1, observed.stderr)
        self.assertIn("completed no tests", observed.stderr)

    def test_successful_subtest_counts_when_other_subtests_are_skipped(self):
        observed = self.run_checks(
            {
                "tests/test_example.py": """\
import unittest

class SampleTest(unittest.TestCase):
    def test_examples(self):
        with self.subTest(value=1):
            self.assertEqual(1 + 1, 2)
        for value in (2, 3):
            with self.subTest(value=value):
                self.skipTest('fixture')
""",
            }
        )
        self.assertEqual(observed.returncode, 0, observed.stderr)

    def test_import_error_and_early_exit_fail(self):
        for content, diagnostic in (
            ("import nonexistent_candidate_module\n", "ModuleNotFoundError"),
            (
                "def load_tests(loader, suite, pattern):\n    raise SystemExit(0)\n",
                "exited before validation completed",
            ),
            ("import os\nos._exit(0)\n", "exited before validation completed"),
        ):
            with self.subTest(diagnostic=diagnostic):
                observed = self.run_checks({"tests/test_example.py": content})
                self.assertEqual(observed.returncode, 1, observed.stderr)
                self.assertIn(diagnostic, observed.stderr)
