"""Supply the two issue candidates and verify the rehearsal's worker evidence."""

from importlib import import_module
from pathlib import Path

from viberr_executor.artifacts import pack
from viberr_executor.automatic_evidence import require_plan_report
from viberr_executor.contracts import canonical, digest
from viberr_runner.automatic import resolve_automatic_checks
from viberr_runner.native_automatic import plan_digests
from viberr_runner.native_contract import (
    receipt_passed,
    validate_native_artifact,
    validation_evidence,
)

# The disposable runner copies the fixtures outside the application package.
acceptance = import_module(f"{__package__}.acceptance" if __package__ else "acceptance")
require = acceptance.require

FIXTURES = Path(__file__).resolve().parent
REHEARSAL = FIXTURES / "rehearsal"
COMPILER_LOCK = "handset/compiler.lock.json"
VECTORS = "protocol/vectors.txt"
HANDSET_RESULT = "scratch/handset-result.txt"
HANDSET_JAR = "scratch/handset.jar"
WATCH_RESULT = "scratch/watch-result.txt"
WATCH_JUNIT = "scratch/watch-results.xml"
KOTLIN_VERSION = "1.4.32"
KOTLIN_STDLIB = "${TOOLS}/compiler/kotlin-stdlib-1.4.32.jar"
COMPILER_ARTIFACTS = {
    (f"org.jetbrains.kotlin:kotlin-{name}", KOTLIN_VERSION)
    for name in (
        "compiler-embeddable",
        "daemon-embeddable",
        "reflect",
        "script-runtime",
        "stdlib",
    )
} | {
    ("org.jetbrains:annotations", "13.0"),
    ("org.jetbrains.intellij.deps:trove4j", "1.0.20181211"),
}


def base_files():
    return {"PLAN.md": (0o644, (REHEARSAL / "PLAN.md").read_bytes())}


def candidate_files(issue_number):
    require(issue_number in (1, 2), "Only two rehearsal candidates are defined.")
    files = {**base_files(), **acceptance.source_files(REHEARSAL / "bootstrap")}
    artifacts = [
        {**pin, "target": "compiler/" + Path(pin["target"]).name}
        for pin in acceptance.maven_packages(FIXTURES)
        if (pin["name"], pin["version"]) in COMPILER_ARTIFACTS
        and pin["target"].endswith(".jar")
    ]
    require(
        len(artifacts) == len(COMPILER_ARTIFACTS),
        "The rehearsal compiler lock is incomplete.",
    )
    files[COMPILER_LOCK] = 0o644, canonical(
        {"schema_version": 1, "artifacts": artifacts}
    )
    if issue_number == 2:
        files.update(acceptance.source_files(REHEARSAL / "protocol"))
    return files


def automatic_proposal(issue_number):
    inputs = candidate_files(issue_number)
    protocol = issue_number == 2
    main = "ProtocolTestKt" if protocol else "FrameTestKt"
    kotlin_sources = (
        ["Frame.kt", "Protocol.kt", "ProtocolTest.kt"]
        if protocol
        else ["Frame.kt", "FrameTest.kt"]
    )
    prefix = (b"protocol vectors=" if protocol else b"scaffold cases=").hex()
    java = [
        "${TOOLS}/jdk/bin/java",
        "-XX:ActiveProcessorCount=2",
        "-XX:+UseSerialGC",
        "-Xmx384m",
        "-Duser.home=${SCRATCH}",
    ]
    jar = "${SCRATCH}/" + Path(HANDSET_JAR).name
    watch = acceptance.node_check(
        "watch",
        "protocol.test.mjs" if protocol else "frame.test.mjs",
        {"kind": "junit", "path": WATCH_JUNIT},
    )
    watch["evidence"].append({"kind": "file", "path": WATCH_RESULT, "prefix": prefix})
    return {
        "schema_version": 1,
        "inputs": [
            {"path": path, "sha256": "", "dependency": path == COMPILER_LOCK}
            for path in sorted(inputs)
        ],
        "packages": [
            pin
            for pin in acceptance.tool_packages(FIXTURES, "android")
            if pin["name"] in {"corretto", "node"}
        ],
        "checks": [
            {
                "cwd": "handset",
                "argv": [
                    *java,
                    "-cp",
                    "${TOOLS}/compiler/*",
                    "org.jetbrains.kotlin.cli.jvm.K2JVMCompiler",
                    "-no-stdlib",
                    "-no-reflect",
                    "-classpath",
                    KOTLIN_STDLIB,
                    "-d",
                    jar,
                    *kotlin_sources,
                ],
                "evidence": [
                    {
                        "kind": "zip",
                        "path": HANDSET_JAR,
                        "required_entries": ["Frame.class", f"{main}.class"],
                        "entry_prefixes": {f"{main}.class": "cafebabe"},
                    }
                ],
            },
            {
                "cwd": "handset",
                "argv": [
                    *java,
                    "-cp",
                    f"{jar}:{KOTLIN_STDLIB}",
                    main,
                    "${SCRATCH}/handset-result.txt",
                    *(["${SOURCE}/" + VECTORS] if protocol else []),
                ],
                "evidence": [
                    {"kind": "file", "path": HANDSET_RESULT, "prefix": prefix}
                ],
            },
            watch,
        ],
    }


def verify_build(issue_number, source, builder_artifact, independent_artifact):
    """Require fresh builder and independent receipts from the committed candidate."""
    files = candidate_files(issue_number)
    require(
        source.archive == pack(files),
        "The candidate differs from the checked-in rehearsal fixture.",
    )
    plan, bindings = plan_digests(
        resolve_automatic_checks(automatic_proposal(issue_number), source)
    )
    vector_digest = None
    if issue_number == 2:
        vectors = files[VECTORS][1]
        vector_digest = digest(vectors)
        count = len(vectors.splitlines()) - 1
        result = f"protocol vectors={vector_digest} cases={count}\n"
    else:
        count = 4
        result = f"scaffold cases={count}\n"
    result_digest = digest(result.encode())

    operations = set()
    phases = {}
    for purpose, artifact in (
        ("builder", builder_artifact),
        ("independent", independent_artifact),
    ):
        validate_native_artifact("native_validation", artifact)
        binding = artifact["automatic"]
        require(
            artifact["purpose"] == purpose
            and artifact["state"] == "passed"
            and artifact["source_digest"] == source.digest
            and artifact["tree_sha"] == source.tree_sha
            and binding["commit_sha"] == source.commit_sha
            and all(binding[name] == value for name, value in bindings.items()),
            f"{purpose} validation does not bind the expected commit and plan.",
        )
        report = artifact["automatic_checks"]
        require_plan_report(report, plan)
        outputs = {
            entry["path"]: entry
            for check in report["checks"]
            for entry in check["evidence"]
        }
        require(
            outputs[HANDSET_RESULT]["sha256"]
            == outputs[WATCH_RESULT]["sha256"]
            == result_digest
            and outputs[WATCH_JUNIT]["tests"] == count
            and outputs[WATCH_JUNIT]["skipped"] == 0,
            f"{purpose} validation did not verify all {count} cases in both suites.",
        )
        phases[purpose] = {
            "run_id": artifact["run_id"],
            "worker_boot": binding["execution_identity"]["worker_boot"],
            "baseline_sha256": binding["baseline_digest"],
            "tools": report["tools"],
            "handset_jar": outputs[HANDSET_JAR],
            "handset": outputs[HANDSET_RESULT],
            "watch": outputs[WATCH_RESULT],
            "watch_junit": outputs[WATCH_JUNIT],
            "operations": [],
        }
        for check in artifact["checks"]:
            receipt = check["receipt"]
            operation = receipt["operation_id"]
            require(
                receipt_passed(receipt) and operation not in operations,
                "The worker did not run a fresh build operation.",
            )
            operations.add(operation)
            phases[purpose]["operations"].append(
                {
                    "id": check["id"],
                    "operation_id": operation,
                    "receipt_sha256": receipt["receipt_digest"],
                }
            )

    require(
        phases["builder"]["run_id"] == phases["independent"]["run_id"]
        and phases["builder"]["baseline_sha256"]
        == phases["independent"]["baseline_sha256"],
        "Independent validation differs from the builder run or frozen baseline.",
    )
    validation_evidence(independent_artifact)
    return {
        "issue_number": issue_number,
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "source_sha256": source.digest,
        "plan_sha256": bindings["plan_digest"],
        "vectors_sha256": vector_digest,
        "cases_per_suite": count,
        "phases": phases,
    }
