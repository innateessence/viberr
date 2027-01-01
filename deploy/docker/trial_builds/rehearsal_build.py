"""Supply controlled candidates and inspect real worker evidence for the rehearsal."""

from pathlib import Path

from viberr_executor.artifacts import pack, unpack
from viberr_executor.contracts import canonical, digest
from viberr_runner.native_contract import receipt_passed, validate_native_artifact
from viberr_runner.project_validation import CHECK_ID, same_candidate

REHEARSAL = Path(__file__).with_name("rehearsal")
SETUP_OBSERVATION = {
    "acquisition_operations": 0,
    "setup_operations": 1,
    "setup_commands": 0,
    "verified_inputs": 0,
    "reused_inputs": 0,
    "downloaded_inputs": 0,
}
PACKAGE = "scratch/frame-package.zip"
SUITE = "scratch/frame-results.xml"
PROTOCOL_SUITE = "scratch/protocol-results.xml"
VECTORS = "protocol/vectors.txt"

FRAME_READER = b"""#!/bin/sh
set -eu
IFS= read -r measurement
printf 'frame=%s\n' "$((measurement + 21))"
"""

FRAME_TEST = b"""#!/bin/sh
set -eu
printf '2\tframe=23\n19\tframe=40\n'
"""

PACKER = b"""import sys
from pathlib import Path
from zipfile import ZipFile, ZipInfo

with ZipFile(sys.argv[1], "w") as archive:
    entry = ZipInfo("frame-reader.sh")
    entry.external_attr = 0o755 << 16
    archive.writestr(entry, Path("frame-reader.sh").read_bytes())
"""

PROTOCOL_READER = b"""#!/bin/sh
set -eu
IFS=: read -r version measurement
test "$version" = 1
printf '%s\n' "$measurement" | ./frame-reader.sh
"""

PROTOCOL_TEST = b"""#!/bin/sh
set -eu
cat protocol/vectors.txt
"""

SUITE_VERIFIER = """#!/bin/sh
set -eu
test -s "$1"
test "$("$1")" = "$(printf '%s\t%s\n%s\t%s\n' "$4" "$5" "$6" "$7")"
test "$(printf '%s\n' "$4" | "$2")" = "$5"
test "$(printf '%s\n' "$6" | "$2")" = "$7"
printf '%s\n' '<testsuite tests="2" errors="0" failures="0" skipped="0"><testcase name="small"/><testcase name="large"/></testsuite>' > "$3"
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def base_files():
    return {"PLAN.md": (0o644, (REHEARSAL / "PLAN.md").read_bytes())}


def candidate_files(issue_number):
    require(issue_number in (1, 2), "Only two rehearsal candidates are defined.")
    files = {
        **base_files(),
        "frame-reader.sh": (0o755, FRAME_READER),
        "frame-test.sh": (0o755, FRAME_TEST),
        "package-frame.py": (0o644, PACKER),
    }
    if issue_number == 2:
        files.update(
            {
                "protocol/read.sh": (0o755, PROTOCOL_READER),
                "protocol/test.sh": (0o755, PROTOCOL_TEST),
                VECTORS: (0o644, b"1:4\tframe=25\n1:79\tframe=100\n"),
            }
        )
    return files


def behavior(subject, cases):
    return {
        "cwd": ".",
        "argv": [f"${{SOURCE}}/{subject}"],
        "evidence": [],
        "behavior": {
            "subject": f"source/{subject}",
            "cases": [{"stdin": stdin, "stdout": stdout} for stdin, stdout in cases],
        },
    }


def suite(script, application, path, cases, *paths):
    helper = f"suite-{Path(script).stem}"
    return {
        "cwd": ".",
        "argv": [
            f"${{VERIFIERS}}/{helper}",
            f"${{SOURCE}}/{script}",
            f"${{SOURCE}}/{application}",
            f"${{SCRATCH}}/{Path(path).name}",
            *(value for case in cases for value in case),
        ],
        "evidence": [{"kind": "junit", "path": path}],
        "subject": f"source/{script}",
        "helper": {"path": helper, "text": SUITE_VERIFIER},
        "verifier_inputs": [script, *paths],
    }


def automatic_proposal(issue_number, source):
    base = unpack(source)
    require(
        base["PLAN.md"] == base_files()["PLAN.md"],
        "The controlled intake must receive the pinned repository instructions.",
    )
    checks = [
        suite(
            "frame-test.sh",
            "frame-reader.sh",
            SUITE,
            (("2", "frame=23"), ("19", "frame=40")),
        ),
        behavior("frame-reader.sh", (("8\n", "frame=29\n"), ("31\n", "frame=52\n"))),
        {
            "cwd": ".",
            "argv": [
                "python3",
                "-S",
                "package-frame.py",
                "${SCRATCH}/frame-package.zip",
            ],
            "evidence": [
                {
                    "kind": "zip",
                    "path": PACKAGE,
                    "required_entries": ["frame-reader.sh"],
                }
            ],
            "verifier_inputs": ["package-frame.py"],
        },
    ]
    if issue_number == 2:
        checks.extend(
            (
                suite(
                    "protocol/test.sh",
                    "protocol/read.sh",
                    PROTOCOL_SUITE,
                    (("1:4", "frame=25"), ("1:79", "frame=100")),
                    VECTORS,
                ),
                behavior(
                    "protocol/read.sh",
                    (("1:17\n", "frame=38\n"), ("1:92\n", "frame=113\n")),
                ),
            )
        )
    for check in checks:
        existing = [path for path in check.pop("verifier_inputs", []) if path in base]
        if existing:
            check["verifier_inputs"] = existing
    return {
        "schema_version": 1,
        "inputs": [
            {"path": path, "sha256": ""}
            for path in sorted(candidate_files(issue_number))
        ],
        "downloads": [],
        "setup": [],
        "checks": checks,
        "handoff": [],
    }


def verify_build(issue_number, source, frozen, builder_artifact, independent_artifact):
    require(
        source.archive == pack(candidate_files(issue_number)),
        "The candidate differs from the controlled builder output.",
    )
    phases = {}
    for purpose, artifact in (
        ("builder", builder_artifact),
        ("independent", independent_artifact),
    ):
        validate_native_artifact("native_validation", artifact)
        binding = artifact["project_setup"]
        report = artifact["project_verification"]
        require(
            artifact["purpose"] == purpose
            and artifact["state"] == "passed"
            and artifact["source_digest"] == source.digest
            and artifact["tree_sha"] == source.tree_sha
            and binding["commit_sha"] == source.commit_sha
            and all(
                binding[key] == frozen[key]
                for key in ("baseline_digest", "checks_digest", "verifier_digest")
            )
            and len(artifact["checks"]) == 1
            and len(report["checks"]) == frozen["check_count"],
            f"{purpose} validation did not bind the exact commit and frozen checks.",
        )
        check = artifact["checks"][0]
        receipt = check["receipt"]
        require(
            check["id"] == CHECK_ID and receipt_passed(receipt),
            "The qualified worker did not pass project verification.",
        )
        observation = artifact.get("project_setup_observation")
        require(
            observation == SETUP_OBSERVATION,
            f"{purpose} did not report the observed offline setup and zero acquired inputs.",
        )
        phases[purpose] = {
            "run_id": artifact["run_id"],
            "worker_boot": binding["execution_identity"]["worker_boot"],
            "build_outputs": report["build_outputs"],
            "project_setup_observation": observation,
            "operations": [
                {
                    "id": CHECK_ID,
                    "operation_id": receipt["operation_id"],
                    "receipt_sha256": receipt["receipt_digest"],
                }
            ],
        }
    require(
        phases["builder"]["run_id"] == phases["independent"]["run_id"]
        and phases["builder"]["operations"] != phases["independent"]["operations"]
        and same_candidate(
            builder_artifact["project_setup"], independent_artifact["project_setup"]
        ),
        "Builder and independent verification must reconstruct the same candidate with fresh operations.",
    )
    return {
        "issue_number": issue_number,
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "source_sha256": source.digest,
        "plan_sha256": digest(
            canonical(
                [
                    frozen["baseline_digest"],
                    frozen["checks_digest"],
                    frozen["verifier_digest"],
                ]
            )
        ),
        "phases": phases,
    }
