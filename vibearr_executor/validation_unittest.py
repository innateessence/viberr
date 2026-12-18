"""Discover a repository's unittest suite in the isolated standard-library interpreter."""

from pathlib import Path
import subprocess
import sys
import unittest


SUITE_ARG = "--suite"
SUITE_COMPLETED = 86


class TestResult(unittest.TextTestResult):
    completed = False

    def addSuccess(self, test):
        super().addSuccess(test)
        self.completed = True

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.completed = True

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is None:
            self.completed = True


class TestRunner(unittest.TextTestRunner):
    def _makeResult(self) -> TestResult:
        return TestResult(self.stream, self.descriptions, self.verbosity)


def run_suite() -> int:
    work = Path.cwd()
    tests = work / "tests"
    if not tests.is_dir():
        raise RuntimeError("Required unittest directory tests/ is missing.")
    project_paths = [work, work / "src"]
    if not (tests / "__init__.py").is_file():
        project_paths.insert(0, tests)
    # Discovery preserves standard-library precedence when its top level is already on sys.path.
    sys.path.extend(str(path) for path in project_paths)
    loader = unittest.TestLoader()
    suite = loader.discover(
        str(tests), pattern="test*.py", top_level_dir=str(project_paths[0])
    )
    if not suite.countTestCases():
        raise RuntimeError("Required unittest suite collected no tests.")
    result = TestRunner().run(suite)
    if loader.errors or not result.wasSuccessful():
        return 1
    if not isinstance(result, TestResult) or not result.completed:
        raise RuntimeError("Required unittest suite completed no tests.")
    return SUITE_COMPLETED


def main() -> int:
    if sys.argv[1:] == [SUITE_ARG]:
        try:
            return run_suite()
        except SystemExit:
            raise RuntimeError(
                "Candidate tests exited before validation completed."
            ) from None
    # A zero exit from candidate code is possible before unittest reports any result.
    completed = subprocess.run(
        [sys.executable, "-I", "-S", "-B", __file__, SUITE_ARG],
        check=False,
    )
    if completed.returncode == 0:
        raise RuntimeError("Candidate tests exited before validation completed.")
    return 0 if completed.returncode == SUITE_COMPLETED else 1


if __name__ == "__main__":
    raise SystemExit(main())
