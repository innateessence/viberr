"""Exercise the installed standard-library checks through a qualified worker boot."""

from datetime import datetime, timedelta, timezone
import json

from vibearr_executor.artifacts import pack
from vibearr_executor.contracts import digest, sha256
from vibearr_executor.integrated_validate import validation_connection
from vibearr_executor.validation_profile import STDLIB_PROFILE_ID
from vibearr_runner.analysis_contract import probe_source
from vibearr_runner.native_validation import CandidateSource
from vibearr_runner.validation_cli import run_candidate


TEST = b"""\
import importlib.util
import os
import sys
import unittest

from example import total
from .helper import values


class ExampleTest(unittest.TestCase):
    def test_total(self):
        self.assertTrue(sys.flags.isolated and sys.flags.no_site)
        self.assertIsNone(importlib.util.find_spec('django'))
        self.assertNotIn('DATABASE_URL', os.environ)
        self.assertEqual(total(values), 5)
"""


AVERAGE_SOURCE = "def average(values):\n    return sum(values) / len(values)\n"
AVERAGE_CRASH = {
    "finding": {
        "kind": "crash",
        "path": "metrics.py",
        "line": 2,
        "impact": "Computing the average of an empty input interrupts the caller.",
        "evidence": "The function divides by the number of input values.",
        "expected": "Handle empty input without an unexpected exception.",
        "sensitive": False,
        "probe": {
            "function": "average",
            "control": [[1, 2]],
            "args": [[]],
            "error": "ZeroDivisionError",
        },
    }
}


def verify_case(client, profile, files, expected, diagnostic):
    content = pack({name: (0o644, value) for name, value in files.items()})
    return verify_archive(client, profile, content, expected, diagnostic)


def verify_archive(client, profile, content, expected, diagnostic):
    source = CandidateSource(digest(b"commit\0" + content), digest(content), content)
    report = run_candidate(
        client,
        source,
        profile,
        deadline=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
    )
    result = report["result"]
    if result["state"] != expected or report["dependency_provenance"] is not None:
        raise RuntimeError(f"Unexpected standard-library validation report: {report}")
    if expected == "passed":
        validation = result["validation"]
        checks = validation["checks"]
        if validation["profile_digest"] != profile.digest or [
            check["id"] for check in checks
        ] != list(profile.check_ids):
            raise RuntimeError(
                "Standard-library validation coverage differs from the installed checks."
            )
        operation = checks[0]["operation_id"]
    else:
        if result["check_id"] not in profile.check_ids:
            raise RuntimeError("Failure came from a different validation check.")
        operation = result["operation"]["operation_id"]
    observed = client.status(operation)
    protected = observed["result"]
    log = client.logs(operation, 0, 8192)
    if (
        observed["state"] != "exited"
        or observed["descendants_terminated"] is not True
        or protected["exit_code"] != (0 if expected == "passed" else 1)
        or protected.get("dependency_artifact") is not None
        or protected["log_digest"] != digest(log)
        or diagnostic not in log
    ):
        raise RuntimeError(
            f"Unexpected protected validation result: {log.decode(errors='replace')}"
        )
    sha256(observed["receipt_digest"])
    return {"report": report, "operation": observed}


def main():
    client, installed = validation_connection()
    profile = installed.for_recipe(STDLIB_PROFILE_ID)
    files = {
        "src/example.py": b"def total(values):\n    return sum(values)\n",
        "tests/__init__.py": b"",
        "tests/helper.py": b"values = [2, 3]\n",
        "tests/test_example.py": TEST,
        "unittest.py": b"raise RuntimeError('candidate shadow module was imported')\n",
    }
    results = {
        "passing": verify_case(
            client,
            profile,
            {
                **files,
                "requirements.txt": b"invalid dependency that must never be resolved\n",
            },
            "passed",
            b"Ran 1 test",
        ),
        "broken": verify_case(
            client,
            profile,
            {**files, "src/example.py": b"def total(values):\n    return 0\n"},
            "failed",
            b"AssertionError: 0 != 5",
        ),
        "empty": verify_case(
            client,
            profile,
            {"tests/README.md": b"The suite has no test modules.\n"},
            "failed",
            b"collected no tests",
        ),
        "analysis_reproduced": verify_archive(
            client,
            profile,
            probe_source(AVERAGE_CRASH, AVERAGE_SOURCE),
            "passed",
            b"Ran 1 test",
        ),
        "analysis_corrected": verify_archive(
            client,
            profile,
            probe_source(
                AVERAGE_CRASH,
                "def average(values):\n    return sum(values) / len(values) if values else 0\n",
            ),
            "failed",
            b"No supported calculator formula matches the pinned line.",
        ),
        "analysis_nonempty_input": verify_archive(
            client,
            profile,
            probe_source(
                {
                    "finding": {
                        **AVERAGE_CRASH["finding"],
                        "probe": {
                            **AVERAGE_CRASH["finding"]["probe"],
                            "args": [[2, 3]],
                        },
                    }
                },
                AVERAGE_SOURCE,
            ),
            "failed",
            b"ZeroDivisionError not raised",
        ),
    }
    print(json.dumps(results, sort_keys=True))


if __name__ == "__main__":
    main()
