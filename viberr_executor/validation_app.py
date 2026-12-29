"""Image-owned clean interpreter entrypoint for candidate application tests."""

import os
from pathlib import Path
import sys
import unittest


def suite(kind: str) -> unittest.TestSuite:
    work = Path.cwd()
    loader = unittest.TestLoader()
    if kind == "runner":
        return loader.discover(str(work / "viberr_runner"), top_level_dir=str(work))
    if kind != "git-acceptance":
        raise RuntimeError("Choose a fixed runtime validation suite.")
    result = unittest.TestSuite()
    for path in sorted((work / "viberr_runner" / "acceptance").glob("test_*.py")):
        result.addTests(
            loader.loadTestsFromName("viberr_runner.acceptance." + path.stem)
        )
    if result.countTestCases() == 0:
        raise RuntimeError("The required Git acceptance suite is missing.")
    return result


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {
        "migrations",
        "system",
        "django",
        "runner",
        "git-acceptance",
    }:
        raise RuntimeError("Choose a fixed application validation check.")
    check = sys.argv[1]
    work = Path.cwd()
    os.umask(0o022)
    dependencies = Path("/opt/candidate/venv/lib/python3.12/site-packages")
    site = (
        dependencies
        if dependencies.exists()
        else Path("/opt/application-python/lib/python3.12/site-packages")
    )
    sys.path.insert(0, str(site))
    sys.path.insert(0, str(work))
    os.environ["PYTHONPATH"] = os.pathsep.join((str(site), str(work)))
    if check in {"migrations", "system", "django"}:
        from django.core.management import execute_from_command_line
        from django.test import LiveServerTestCase

        LiveServerTestCase.host = "127.0.0.1"

        arguments = {
            "migrations": ["makemigrations", "--check", "--dry-run"],
            "system": ["check"],
            "django": ["test", "--noinput"],
        }
        if check == "migrations":
            execute_from_command_line(["trusted-validation", "migrate", "--noinput"])
            execute_from_command_line(["trusted-validation", "migrate", "--check"])
        execute_from_command_line(["trusted-validation", *arguments[check]])
        return 0
    result = unittest.TextTestRunner(verbosity=1).run(suite(check))
    if result.testsRun == 0:
        raise RuntimeError("Required validation suite discovered no tests.")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
