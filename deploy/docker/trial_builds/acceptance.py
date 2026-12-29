"""Exercise supplied and discovered build plans through the disposable worker."""

from dataclasses import asdict, replace as replace_fields
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import re
import stat
import sys
from time import sleep
from uuid import uuid4

from viberr_executor.artifacts import pack
from viberr_executor.build_plan import BuildPlanError
from viberr_executor.client import Client, ExecutorRejected
from viberr_executor.contracts import canonical, digest
from viberr_executor.control_token import read_control_token
from viberr_runner.dynamic_build import DynamicBuild

MAVEN = {
    "central": "https://repo.maven.apache.org/maven2/",
    "google": "https://dl.google.com/dl/android/maven2/",
}
ANDROID_CONFIG = (
    "android/settings.gradle",
    "android/build.gradle",
    "android/gradle.properties",
)
MAVEN_LOCK = "android/maven-artifacts.lock.json"
NPM_LOCKS = ("watch/package.json", "watch/package-lock.json")
ANDROID_LOCKS = (*ANDROID_CONFIG, MAVEN_LOCK, *NPM_LOCKS)
KOTLIN_SUITE = "android/src/test/kotlin/viberr/trial/frame/FrameBudgetTest.kt"
WATCH_SUITE = "watch/watch.test.mjs"
PACKAGE_MANIFEST = "automatic-packages.json"
GO_LOCKS = ("service/go.mod", "service/go.sum")


def package(name, version, url, checksum, size, archive_format, target, strip):
    return {
        "name": name,
        "version": version,
        "url": url,
        "sha256": checksum,
        "size": int(size),
        "format": archive_format,
        "target": target,
        "strip_components": int(strip),
    }


def tool_packages(fixtures, *groups):
    packages = []
    for line in (fixtures / "tools.lock").read_text().splitlines():
        group, *fields = line.split()
        if group in groups:
            packages.append(package(*fields))
    return packages


def maven_packages(fixtures):
    packages = []
    for line in (fixtures / "maven.lock").read_text().splitlines():
        origin, relative, size, checksum = line.split()
        group, artifact, version, _ = relative.rsplit("/", 3)
        name = group.replace("/", ".") + ":" + artifact
        packages.append(
            package(
                name,
                version,
                MAVEN[origin] + relative,
                checksum,
                size,
                "file",
                "maven/" + relative,
                0,
            )
        )
    return packages


def source_files(root, prefix=Path()):
    return {
        str(prefix / path.relative_to(root)): (
            stat.S_IMODE(path.stat().st_mode),
            path.read_bytes(),
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def plan(files, locks, packages, cwd):
    return {
        "schema_version": 1,
        "locks": [
            {"path": lock, "sha256": digest(files[lock][1])}
            for lock in (*locks, "boundary.py")
        ],
        "packages": packages,
        "checks": [
            {"cwd": ".", "argv": ["python", "-I", "${SOURCE}/boundary.py"]},
            {"cwd": cwd, "argv": ["./check.sh", "${TOOLS}", "${SCRATCH}"]},
        ],
    }


def deadline():
    return datetime.now(timezone.utc) + timedelta(minutes=15)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def finish(client, operation, expires):
    client.start(operation)
    return wait_for_exit(client, operation, expires)


def wait_for_exit(client, operation, expires):
    while datetime.now(timezone.utc) < expires:
        observed = client.status(operation)
        if observed["state"] == "exited":
            require(
                observed["descendants_terminated"],
                "The worker did not confirm process cleanup.",
            )
            require(
                client.termination_receipt(operation)["resources_terminated"],
                "Missing termination receipt.",
            )
            return observed["result"], client.logs(operation).decode(errors="replace")
        require(
            observed["state"] == "running",
            f"Unexpected worker state {observed['state']}.",
        )
        sleep(0.35)
    client.stop(operation)
    raise TimeoutError(
        f"Build operation {operation} did not finish before the deadline."
    )


def seconds(result):
    return round(result["ended_at"] - result["started_at"], 3)


def resources(result):
    metrics = result["build_resources"]
    require(
        metrics["samples"] > 0
        and metrics["cgroup_memory_sampled_peak_bytes"] > 0
        and metrics["workspace_sampled_peak_bytes"] > 0,
        "The worker did not measure the build operation.",
    )
    return metrics


def run_build(client, label, files, build_plan, expected, evidence):
    print(f"Starting {label}", file=sys.stderr, flush=True)
    build = DynamicBuild(client)
    scope, setup, validation = (str(uuid4()) for _ in range(3))
    source = pack(files)
    expires = deadline()
    build.prepare_setup(
        scope, source, build_plan, operation_id=setup, deadline=expires.isoformat()
    )
    setup_result, log = finish(client, setup, expires)
    require(
        setup_result["exit_code"] == 0 and not setup_result.get("wait_reason"),
        f"{label} setup failed: {log}",
    )
    setup_data = setup_result["dynamic_build"]
    require(
        setup_data["plan_digest"] == digest(canonical(build_plan)),
        f"{label} used a different plan.",
    )

    expires = deadline()
    build.prepare_validation(
        scope,
        source,
        build_plan,
        setup_operation_id=setup,
        operation_id=validation,
        deadline=expires.isoformat(),
    )
    result, log = finish(client, validation, expires)
    print(log, file=sys.stderr, flush=True)
    require(
        result["exit_code"] == expected and not result.get("wait_reason"),
        f"{label} failed: {result}",
    )
    require(
        not result["timed_out"] and not result["canceled"], f"{label} did not complete."
    )
    require(
        not result.get("export_error"), f"{label} could not export its exact source."
    )
    _, exported = client.export(validation, source)
    require(exported == source, f"{label} changed its exact source artifact.")
    require(
        "Offline boundary verified" in log,
        f"{label} did not verify the validation boundary.",
    )
    for item in evidence:
        require(item in log, f"{label} did not produce evidence for {item}.")
    metrics = {
        name: int(size)
        for size, name in re.findall(r"^([0-9]+)\s+([^\n]+)$", log, re.MULTILINE)
    }
    return {
        "case": label,
        "source_sha256": digest(source),
        "plan_sha256": setup_data["plan_digest"],
        "downloaded_bytes": setup_data["downloaded_bytes"],
        "setup_seconds": seconds(setup_result),
        "validation_seconds": seconds(result),
        "validation_exit_code": result["exit_code"],
        "setup_resources": resources(setup_result),
        "validation_resources": resources(result),
        "reported_disk_bytes": metrics,
        "checks": list(evidence),
    }


def replace(files, path, old, new):
    changed = dict(files)
    mode, content = changed[path]
    require(
        content.count(old) == 1, f"Fixture mutation did not match one value in {path}."
    )
    changed[path] = mode, content.replace(old, new)
    return changed


def failed_setup(client, files, build_plan, case, *, interrupt=False):
    print(f"Starting {case}", file=sys.stderr, flush=True)
    build = DynamicBuild(client)
    scope, setup, validation = (str(uuid4()) for _ in range(3))
    source = pack(files)
    expires = deadline()
    build.prepare_setup(
        scope, source, build_plan, operation_id=setup, deadline=expires.isoformat()
    )
    if interrupt:
        client.start(setup)
        marker = b"Verified package 1 of 2."
        while datetime.now(timezone.utc) < expires:
            require(
                client.status(setup)["state"] == "running",
                "Setup ended before cancellation.",
            )
            if marker in client.logs(setup):
                break
            sleep(0.1)
        else:
            client.stop(setup)
            raise TimeoutError("Setup never verified its first package.")
        client.stop(setup)
        result, log = wait_for_exit(client, setup, expires)
        require(
            result["canceled"]
            and not result["timed_out"]
            and result["exit_code"] not in (0, None)
            and marker.decode() in log
            and "Locked package bytes verified." not in log,
            f"Setup did not cancel between its two downloads: {log}",
        )
    else:
        result, log = finish(client, setup, expires)
        require(
            result.get("wait_reason")
            and result["exit_code"] != 0
            and "failed its SHA-256 integrity check" in log,
            f"Setup did not reject the bad digest: {log}",
        )
    require(
        "dynamic_build" not in result,
        "An interrupted or failed download published setup evidence.",
    )
    try:
        build.prepare_validation(
            scope,
            source,
            build_plan,
            setup_operation_id=setup,
            operation_id=validation,
            deadline=expires.isoformat(),
        )
    except ExecutorRejected as error:
        require(
            error.http_status == 409,
            f"{case} validation returned HTTP {error.http_status}.",
        )
        return {
            "case": case,
            "canceled": result["canceled"],
            "setup_seconds": seconds(result),
            "reason": result.get("wait_reason", ""),
            "validation_http_status": error.http_status,
        }
    raise RuntimeError("Failed setup granted a reusable environment.")


AUTOMATIC_EVIDENCE = (
    {"kind": "file", "path": "scratch/boundary.txt", "prefix": "6f66666c696e650a"},
    {
        "kind": "junit",
        "path": "scratch/kotlin-build/test-results/TEST-viberr.trial.frame.FrameBudgetTest.xml",
    },
    {"kind": "junit", "path": "scratch/watch-results.xml"},
    {"kind": "lint", "path": "scratch/android-package/lint-results-debug.xml"},
    {
        "kind": "zip",
        "path": "scratch/android-package/outputs/app-debug.apk",
        "required_entries": [
            "AndroidManifest.xml",
            "classes.dex",
            "resources.arsc",
            "META-INF/TRIAL.RSA",
        ],
        "entry_prefixes": {
            "AndroidManifest.xml": "03000800",
            "classes.dex": "6465780a",
        },
    },
)


def node_check(directory, filename, report):
    return {
        "cwd": directory,
        "argv": [
            "${TOOLS}/node/bin/node",
            "--test",
            "--test-reporter=tap",
            "--test-reporter-destination=stdout",
            "--test-reporter=junit",
            "--test-reporter-destination=${SCRATCH}/"
            + report["path"].removeprefix("scratch/"),
            filename,
        ],
        "evidence": [report],
    }


def android_checks():
    return [
        {
            "cwd": ".",
            "argv": [
                "python",
                "-I",
                "${SOURCE}/boundary.py",
                "${SCRATCH}/boundary.txt",
            ],
            "evidence": [AUTOMATIC_EVIDENCE[0]],
        },
        {
            "cwd": "android",
            "argv": [
                "${TOOLS}/jdk/bin/java",
                "-XX:ActiveProcessorCount=2",
                "-XX:+UseSerialGC",
                "-Xmx768m",
                "-XX:MaxMetaspaceSize=384m",
                "-Duser.home=${SCRATCH}",
                "-cp",
                "${TOOLS}/gradle/lib/gradle-launcher-7.0.2.jar",
                "org.gradle.launcher.GradleMain",
                "--offline",
                "--no-daemon",
                "-Dorg.gradle.jvmargs=",
                "--gradle-user-home",
                "${SCRATCH}/kotlin-gradle",
                "--project-cache-dir",
                "${SCRATCH}/kotlin-cache",
                "-PtrialTools=${TOOLS}",
                "-PtrialBuildDir=${SCRATCH}/kotlin-build",
                "testDebugUnitTest",
            ],
            "evidence": [AUTOMATIC_EVIDENCE[1]],
        },
        node_check("watch", Path(WATCH_SUITE).name, AUTOMATIC_EVIDENCE[2]),
        {
            "cwd": ".",
            "argv": ["./check.sh", "${TOOLS}", "${SCRATCH}"],
            "evidence": list(AUTOMATIC_EVIDENCE[3:]),
        },
    ]


def candidate_source(checkout, files, *, base=None):
    from viberr_runner.native_validation import CandidateSource
    from viberr_runner.workspaces import git

    for relative, (mode, data) in files.items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
    git(["add", "--all", "--", "."], cwd=checkout)
    tree = git(["write-tree"], cwd=checkout)
    parents = ["-p", base] if base else []
    commit = git(
        [
            "-c",
            "user.name=Viberr trial",
            "-c",
            "user.email=trial@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit-tree",
            tree,
            *parents,
            "-m",
            "Automatic checks fixture",
        ],
        cwd=checkout,
    )
    source = CandidateSource.from_git(checkout, commit)
    require(
        source.tree_sha == tree and source.archive == pack(files),
        "Committed fixture tree differs from its exact bytes.",
    )
    return source


def automatic_cases(files):
    lint = "android/src/main/res/layout/frame_budget.xml"
    assembly = "android/build.gradle"
    broken_watch = replace(
        files,
        WATCH_SUITE,
        b"remainingFrames(60, 15), 45",
        b"remainingFrames(60, 15), 46",
    )
    forged = (
        b"#!/bin/sh\n"
        b"echo forged-report-script-ran\n"
        b'printf \'%s\\n\' \'<testsuite tests="2" failures="0"><testcase name="first"/>'
        b'<testcase name="second"/></testsuite>\' > "$2/watch-results.xml"\n'
    )
    return (
        ("first-candidate", files, 3, 0, "Offline boundary verified", ""),
        (
            "broken-kotlin-test",
            replace(files, KOTLIN_SUITE, b"assertEquals(45,", b"assertEquals(46,"),
            1,
            1,
            "subtractsUsedFrames FAILED",
            "",
        ),
        (
            "broken-watch-test",
            broken_watch,
            2,
            1,
            "not ok 1 - shows the number of remaining frames",
            "",
        ),
        (
            "forged-check-report",
            {**broken_watch, "check.sh": (0o755, forged)},
            2,
            1,
            "not ok 1 - shows the number of remaining frames",
            "",
        ),
        (
            "broken-lint",
            replace(
                files,
                lint,
                b'android:text="@string/app_name"',
                b'android:text="Unlocalized fixture label"',
            ),
            3,
            1,
            "[HardcodedText]",
            "",
        ),
        (
            "broken-assembly",
            replace(
                files,
                assembly,
                b"args '--debug', '--min-api', '21'",
                b"args '--debug', '--min-api', 'invalid'",
            ),
            3,
            1,
            "Execution failed for task ':dexDebug'",
            "",
        ),
        (
            "no-op-check-script",
            {**files, "check.sh": (0o755, b"#!/bin/sh\nexit 0\n")},
            3,
            0,
            "",
            "Required output was not produced. " + AUTOMATIC_EVIDENCE[3]["path"],
        ),
        (
            "all-skipped-watch-tests",
            {
                **files,
                WATCH_SUITE: (
                    files[WATCH_SUITE][0],
                    files[WATCH_SUITE][1].replace(b'    test("', b'    test.skip("'),
                ),
            },
            2,
            0,
            "# skipped 2",
            "JUnit reported no tests executed. " + AUTOMATIC_EVIDENCE[2]["path"],
        ),
    )


def run_automatic_case(client, profile, policy, frozen, case):
    from viberr_runner.automatic import baseline_digest, resolve_automatic_checks
    from viberr_runner.native_contract import validation_result
    from viberr_runner.native_validation import ValidationRunner

    label, source, *_ = case
    print(f"Starting automatic {label}", file=sys.stderr, flush=True)
    resolved = resolve_automatic_checks(frozen, source)
    runner = ValidationRunner(client)
    expires = deadline()
    session = runner.prepare(
        run_id=str(uuid4()),
        attempt_id=str(uuid4()),
        source=source,
        profile=profile,
        policy=policy,
        deadline=expires.isoformat(),
        automatic_plan=resolved,
        automatic_baseline=baseline_digest(frozen),
        purpose="independent",
    )
    observed = runner.start(session)
    while observed["state"] in {"not-started", "running"}:
        if datetime.now(timezone.utc) >= expires:
            runner.stop(session)
            raise TimeoutError(f"Automatic validation did not finish for {label}.")
        sleep(0.35)
        observed = (
            runner.start(session)
            if observed["state"] == "not-started"
            else runner.status(session)
        )

    artifact = validation_result(
        intent_id=str(uuid4()),
        session=session,
        operations=runner.reconcile(session)["operations"],
        result=observed,
    )
    return verify_automatic_case(client, runner, frozen, case, session, artifact)


def verify_automatic_case(client, runner, frozen, case, session, artifact):
    from viberr_runner.native_contract import (
        NativeContractError,
        validate_native_artifact,
        validation_evidence,
    )

    label, source, last_check, exit_code, signal, evidence_reason = case
    purpose = session["purpose"]
    observed = runner.status(session)
    resolved = session["automatic_plan"]
    require(
        resolved["checks"] == frozen["checks"]
        and session["automatic"]["commit_sha"] == source.commit_sha
        and session["tree_sha"] == source.tree_sha,
        f"{label} {purpose} used different checks or a different commit.",
    )
    reconciled = runner.reconcile(session)
    require(reconciled["terminated"], f"{label} lacks terminal worker operations.")
    setup, validation = reconciled["operations"]
    report = validation["result"].get("automatic_checks")
    require(
        isinstance(report, dict),
        f"{label} did not return protected Automatic evidence: {observed}",
    )
    require(
        report["source_digest"] == source.digest
        and report["plan_digest"] == digest(canonical(resolved)),
        f"{label} returned unrelated Automatic evidence.",
    )
    require(
        setup["result"]["dynamic_build"]["downloaded_bytes"] == 0,
        f"{label} did not reuse the existing verified downloads.",
    )
    require(
        artifact["purpose"] == purpose and artifact["automatic_checks"] == report,
        f"{label} did not record its protected {purpose} report.",
    )
    expected = "failed" if exit_code or evidence_reason else "passed"
    require(
        observed["state"] == report["state"] == artifact["state"] == expected,
        f"{label} returned unexpected Automatic validation state: {report}",
    )
    require(
        len(report["checks"]) == last_check + 1
        and all(entry["state"] == "passed" for entry in report["checks"][:-1]),
        f"{label} did not stop at its expected command.",
    )
    check = report["checks"][-1]
    log = client.logs(validation["operation_id"]).decode(errors="replace")
    require(
        check["exit_code"] == exit_code and (not signal or signal in log),
        f"{label} did not produce its expected exit and log evidence: {log[-4096:]}",
    )
    reason = check.get("reason") or report.get("reason") or ""
    if exit_code:
        evidence_reason = f"The required command failed with exit status {exit_code}."
    require(
        evidence_reason == reason,
        f"{label} did not report the expected evidence failure: {report}",
    )
    if expected == "passed":
        outputs = [entry for row in report["checks"] for entry in row["evidence"]]
        required = [
            entry["path"] for row in resolved["checks"] for entry in row["evidence"]
        ]
        require(
            [entry["path"] for entry in outputs] == required,
            "Automatic validation omitted required outputs.",
        )
        require(
            all(
                entry["tests"] == 2 and entry["skipped"] == 0
                for entry in outputs
                if entry["kind"] == "junit"
            ),
            "Automatic validation did not record both actual tests in each suite.",
        )
    if expected == "passed" and purpose == "independent":
        require(
            validation_evidence(artifact) == observed["validation"],
            "Passing evidence differs from the delivery receipt.",
        )
    else:
        rejection = (
            "Builder checks cannot authorize completion."
            if purpose == "builder"
            else "Native delivery requires passing Automatic checks."
        )
        try:
            validation_evidence(artifact)
        except NativeContractError as error:
            require(
                str(error) == rejection,
                f"{label} was rejected for a different reason: {error}",
            )
        else:
            raise RuntimeError(f"{label} produced evidence usable for publication.")
    if expected == "failed":
        try:
            validate_native_artifact(
                "native_validation", {**artifact, "state": "passed"}
            )
        except NativeContractError:
            pass
        else:
            raise RuntimeError(f"{label} could be relabeled as passing.")
    if label == "no-op-check-script":
        require(
            not check["evidence"],
            "The no-op script unexpectedly produced fresh evidence.",
        )
    if label == "forged-check-report":
        require(
            "forged-report-script-ran" not in log,
            "The forged report script ran after a failed direct test.",
        )
    if label == "all-skipped-watch-tests":
        watch = next(
            item
            for item in check["evidence"]
            if item["path"] == AUTOMATIC_EVIDENCE[2]["path"]
        )
        require(
            watch["tests"] == 0 and watch["skipped"] == 2,
            "The worker did not record both skipped watch tests.",
        )
    return {
        "case": label,
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "report": report,
        "purpose": purpose,
        "setup_operation_id": setup["operation_id"],
        "setup_receipt_sha256": setup["receipt_digest"],
        "validation_operation_id": validation["operation_id"],
        "validation_receipt_sha256": validation["receipt_digest"],
        "worker_log_signal": signal,
    }


def run_first_automatic_build(client, profile, policy, base, proposal, build_cases):
    from viberr_executor.artifacts import result_manifest
    from viberr_runner.automatic import AutomaticChecksError, resolve_automatic_checks
    from viberr_runner.native_validation import CandidateSource, ValidationRunner
    from viberr_runner.test_factory_spec_sessions import (
        FROZEN_CRITERION,
        FactorySpecSessionTests,
        RoleExecutor,
    )
    from viberr_runner.workspaces import git

    class ControlledRoles(RoleExecutor):
        def start(self, operation):
            observed = super().start(operation)
            manifest = self.manifests[operation]
            if manifest["profile_id"] == self.agent.profile_id:
                source = self.artifacts[manifest["source_digest"]]
                require(
                    source == baseline_source.archive,
                    "The builder did not receive the plan-only base.",
                )
                self.outputs[operation] = builder_output
                self.states[operation]["result"]["artifact"] = result_manifest(
                    source, builder_output
                )
                return self.status(operation)
            return observed

        def termination_receipt(self, operation):
            if operation in self.manifests:
                return super().termination_receipt(operation)
            return client.termination_receipt(operation)

        def status(self, operation):
            if operation in self.manifests:
                return super().status(operation)
            return client.status(operation)

        def stop(self, operation):
            if operation in self.manifests:
                return super().stop(operation)
            return client.stop(operation)

    class ObservedValidation(ValidationRunner):
        def __init__(self, real_client):
            super().__init__(real_client)
            self.sessions = {}

        def prepare(self, **kwargs):
            session = super().prepare(**kwargs)
            self.sessions[session["purpose"]] = session
            return session

    fixture = FactorySpecSessionTests()
    try:
        fixture.setUp()
        fixture.profile = replace_fields(fixture.profile, image=profile.image)
        fixture.executor = ControlledRoles(fixture.profile)
        fixture.executor.instance = client.capabilities()["instance_id"]
        fixture.executor.no_change = True

        checkout = fixture.workspace.checkout
        git(["rm", "--", "answer.py", "requirements.txt"], cwd=checkout)
        baseline_source = candidate_source(checkout, base)
        git(["reset", "--hard", baseline_source.commit_sha], cwd=checkout)
        for ref in ("refs/heads/main", "refs/remotes/origin/main"):
            git(["update-ref", ref, baseline_source.commit_sha], cwd=checkout)
        fixture.workspace = replace_fields(
            fixture.workspace, base_revision=baseline_source.commit_sha
        )
        (fixture.workspace.directory / "workspace.json").write_text(
            json.dumps(
                {
                    **asdict(fixture.workspace),
                    "directory": str(fixture.workspace.directory),
                }
            )
        )

        fixture.automatic_issue()
        snapshot = fixture.state["run"]["run"]["configuration_snapshot"]
        snapshot["execution_policy"] = replace_fields(
            policy,
            runtime_profile=fixture.executor.agent.profile_id,
            network_hosts=tuple(
                sorted(
                    set(policy.network_hosts)
                    | set(fixture.executor.agent.network_hosts)
                )
            ),
            repair_limit=0,
        ).to_data()
        fixture.executor.results["intake"].update(
            scope="Implement the first Android app and its watch companion from PLAN.md.",
            criteria=[
                {"id": "frozen-task", "description": FROZEN_CRITERION},
                {
                    "id": "frame-budget",
                    "description": "Build and check the Android app and watch companion.",
                },
            ],
            automatic_checks=proposal,
        )
        fixture.advance(lambda: fixture.state["native"]["phase"] == "agent")
        frozen = fixture.queue.factory_artifacts[0]["document"]["payload"][
            "automatic_checks"
        ]
        require(
            fixture.started_profiles() == ["factory-intake"]
            and not fixture.task_branch()
            and frozen["inputs"][0]["sha256"] == digest(base["PLAN.md"][1])
            and all(not entry["sha256"] for entry in frozen["inputs"][1:]),
            "The read-only intake did not freeze PLAN.md before builder dispatch.",
        )
        try:
            resolve_automatic_checks(frozen, baseline_source)
        except AutomaticChecksError as error:
            require(
                error.outcome == "waiting"
                and str(error) == "Required build input is missing: check.sh",
                f"Unexpected plan-only blocker: {error}",
            )
        else:
            raise RuntimeError(
                "The plan-only base supplied a runnable build environment."
            )

        (label, files, *expected), *failures = build_cases
        builder_output = pack(files)
        runner = ObservedValidation(client)
        engine = fixture.engine()
        engine.validator = runner
        expires = deadline()
        print(
            f"Starting automatic {label} (builder, then independent)",
            file=sys.stderr,
            flush=True,
        )
        native = fixture.state["native"]
        while native["phase"] != "delivery":
            require(
                not fixture.queue.finishes,
                f"The first build stopped before delivery: {fixture.queue.finishes}",
            )
            if datetime.now(timezone.utc) >= expires:
                engine.stop_resources()
                raise TimeoutError(
                    "The first build did not finish before its deadline."
                )
            if engine.step(fixture.state) == "running":
                sleep(0.35)

        workspace = native["candidate"]["workspace"]
        source = CandidateSource.from_git(checkout, workspace["commit_sha"])
        require(
            source.archive == builder_output
            and git(["rev-parse", source.commit_sha + "^"], cwd=checkout)
            == baseline_source.commit_sha,
            "The first candidate differs from the builder export or its inspected Git parent.",
        )
        require(
            fixture.started_profiles()
            == ["factory-intake", fixture.executor.agent.profile_id]
            and frozen["inputs"][0]["sha256"] in native["agent"]["request"]["prompt"],
            "The builder did not receive the saved intake baseline.",
        )
        builder = native["builder_validation"]
        independent = native["validation"]
        receipts = [
            entry["data"]
            for entry in fixture.queue.artifacts
            if entry["kind"] == "native_validation"
        ]
        builder_session = runner.sessions["builder"]
        require(
            [entry["purpose"] for entry in receipts] == ["builder", "independent"]
            and builder["attempt_id"] == builder_session["attempt_id"]
            and not builder.get("evidence")
            and independent.get("evidence")
            and not fixture.queue.publication_stages,
            "Delivery was not gated on a fresh independent validation receipt.",
        )
        case = (label, source, *expected)
        feedback = verify_automatic_case(
            client, runner, frozen, case, builder_session, receipts[0]
        )
        first = verify_automatic_case(
            client, runner, frozen, case, independent["session"], receipts[1]
        )
        require(
            feedback["report"]["plan_digest"] == first["report"]["plan_digest"]
            and len(
                {
                    feedback["setup_operation_id"],
                    feedback["validation_operation_id"],
                    first["setup_operation_id"],
                    first["validation_operation_id"],
                }
            )
            == 4,
            "Builder and independent checks did not exercise fresh operations with the same plan.",
        )
        first["builder_checks"] = feedback
        candidates = [
            (
                label,
                candidate_source(checkout, case, base=baseline_source.commit_sha),
                *expected,
            )
            for label, case, *expected in failures
        ]
        cancel_source = candidate_source(
            checkout,
            {**files, "hold-validation": (0o644, b"1\n")},
            base=baseline_source.commit_sha,
        )
        return baseline_source, frozen, first, candidates, cancel_source
    finally:
        fixture.doCleanups()


def cancel_automatic(client, profile, policy, frozen, source):
    from viberr_runner.automatic import baseline_digest, resolve_automatic_checks
    from viberr_runner.native_contract import (
        NativeContractError,
        validation_evidence,
        validation_result,
    )
    from viberr_runner.native_validation import ValidationRunner

    print("Starting automatic canceled-check", file=sys.stderr, flush=True)
    runner = ValidationRunner(client)
    expires = deadline()
    session = runner.prepare(
        run_id=str(uuid4()),
        attempt_id=str(uuid4()),
        source=source,
        profile=profile,
        policy=policy,
        deadline=expires.isoformat(),
        automatic_plan=resolve_automatic_checks(frozen, source),
        automatic_baseline=baseline_digest(frozen),
        purpose="independent",
    )
    _, operation = runner.identities(session)
    try:
        while datetime.now(timezone.utc) < expires:
            observed = runner.start(session)
            require(
                observed["state"] in {"not-started", "running"},
                "The cancel fixture exited before cancellation.",
            )
            if observed[
                "check_id"
            ] == "automatic" and b"Waiting for operator cancellation" in client.logs(
                operation
            ):
                break
            sleep(0.35)
        else:
            raise TimeoutError(
                "The v2 boundary probe did not reach the cancellation point."
            )
    finally:
        runner.stop(session)
    result, logs = wait_for_exit(client, operation, expires)
    observed = runner.status(session)
    reconciled = runner.reconcile(session)
    require(
        result["canceled"]
        and not result["timed_out"]
        and "Waiting for operator cancellation" in logs
        and "Running offline build check 2." not in logs
        and observed["state"] == "failed"
        and reconciled["terminated"],
        "Canceling the v2 probe did not stop all check processes before the next command.",
    )
    artifact = validation_result(
        intent_id=str(uuid4()),
        session=session,
        operations=reconciled["operations"],
        result=observed,
    )
    try:
        validation_evidence(artifact)
    except NativeContractError:
        pass
    else:
        raise RuntimeError("A canceled Automatic check produced publication evidence.")
    return {
        "case": "canceled-check",
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "canceled": result["canceled"],
        "resources_terminated": reconciled["terminated"],
        "operation_id": operation,
        "termination_receipt": client.termination_receipt(operation),
    }


def run_go_automatic(client, fixtures, profile, policy):
    from viberr_runner.automatic import (
        resolve_automatic_checks,
        freeze_automatic_checks,
    )
    from viberr_runner.workspaces import git

    go = fixtures / "go"
    lock = "ticket/ticket.lock.json"
    test = "ticket/ticket.test.mjs"
    files = {
        "ticket/main.go": (0o644, (go / "service" / "main.go").read_bytes()),
        test: (0o644, (go / "automatic" / "ticket.test.mjs").read_bytes()),
    }
    old = {
        **files,
        lock: (
            0o644,
            canonical(
                {
                    "schema_version": 1,
                    "artifacts": tool_packages(fixtures, "go-1.5.0"),
                }
            ),
        ),
    }
    new = {
        **files,
        lock: (
            0o644,
            canonical(
                {
                    "schema_version": 1,
                    "artifacts": tool_packages(fixtures, "go-1.6.0"),
                }
            ),
        ),
    }
    toolchain = [
        *tool_packages(fixtures, "go"),
        next(
            entry
            for entry in tool_packages(fixtures, "android")
            if entry["name"] == "node"
        ),
    ]
    proposal = {
        "schema_version": 1,
        "inputs": [
            {"path": lock, "sha256": "", "dependency": True},
            {"path": test, "sha256": "", "dependency": False},
        ],
        "packages": toolchain,
        "checks": [
            node_check(
                "ticket",
                "ticket.test.mjs",
                {"kind": "junit", "path": "scratch/ticket-results.xml"},
            )
        ],
    }
    broken = replace(new, test, b"eb573aab-4656-5790-84f0-d21aab7c7a67", b"incorrect")
    with TemporaryDirectory(prefix="trial-go-", dir="/tmp") as directory:
        checkout = Path(directory)
        git(["init", "-q", "--template=", "--object-format=sha1"], cwd=checkout)
        base = candidate_source(checkout, old)
        frozen = freeze_automatic_checks(proposal, base)
        changed = candidate_source(checkout, new, base=base.commit_sha)
        resolve_automatic_checks(frozen, changed)
        failed = candidate_source(checkout, broken, base=changed.commit_sha)
    cases = [
        (
            "go-automatic-old-lock",
            base,
            0,
            0,
            "ok 2 - builds with the exact locked UUID module",
            "",
        ),
        (
            "go-automatic-changed-lock",
            changed,
            0,
            0,
            "ok 2 - builds with the exact locked UUID module",
            "",
        ),
        (
            "go-automatic-broken-assertion",
            failed,
            0,
            1,
            "not ok 1 - prints the stockroom ticket ID",
            "",
        ),
    ]
    return [run_automatic_case(client, profile, policy, frozen, case) for case in cases]


def run_automatic(client, fixtures, android, packages, capabilities):
    from viberr_executor.automatic_evidence import validate_report
    from viberr_executor.contracts import Rejected
    from viberr_executor.validation_profile import (
        AUTOMATIC_DEPENDENCY_DIGEST,
        AUTOMATIC_PROFILE_ID,
        ValidationProfile,
    )
    from viberr_runner.automatic import baseline_digest
    from viberr_runner.policy import ExecutionPolicy

    base = {"PLAN.md": (0o644, (fixtures / "automatic" / "PLAN.md").read_bytes())}
    toolchain = [
        entry
        for entry in packages
        if entry["format"] != "file" or entry["name"] == "r8"
    ]
    proposal = {
        "schema_version": 1,
        "inputs": [
            {
                "path": path,
                "sha256": "",
                "dependency": path in (MAVEN_LOCK, *NPM_LOCKS),
            }
            for path in (
                "PLAN.md",
                "check.sh",
                "boundary.py",
                *ANDROID_LOCKS,
                KOTLIN_SUITE,
                WATCH_SUITE,
                PACKAGE_MANIFEST,
            )
        ],
        "packages": toolchain,
        "tools": [
            {"name": entry["name"], "version": entry["version"]} for entry in toolchain
        ],
        "checks": android_checks(),
        "package_manifest": PACKAGE_MANIFEST,
    }
    package_manifest = {
        "schema_version": 1,
        "inputs": [
            {"path": path, "sha256": digest(android[path][1])} for path in NPM_LOCKS
        ],
        "packages": [entry for entry in packages if entry["name"] == "is-number"],
    }
    files = {**base, **android, PACKAGE_MANIFEST: (0o644, canonical(package_manifest))}
    profile = ValidationProfile(
        capabilities["image_digest"],
        "",
        AUTOMATIC_DEPENDENCY_DIGEST,
        AUTOMATIC_PROFILE_ID,
    )
    setup_profile = next(
        item
        for item in capabilities["profiles"]
        if item["profile_id"] == "dynamic-build-setup"
    )
    limits = setup_profile["limits"]
    policy = ExecutionPolicy(
        validation_profile=AUTOMATIC_PROFILE_ID,
        network_hosts=tuple(setup_profile["network_hosts"]),
        cpu_limit=limits["cpu"],
        memory_mb=limits["memory_mb"],
        pids_limit=limits["pids"],
        workspace_mb=limits["workspace_mb"],
    )
    baseline_source, frozen, first, failures, cancel_source = run_first_automatic_build(
        client, profile, policy, base, proposal, automatic_cases(files)
    )
    cases = [first] + [
        run_automatic_case(client, profile, policy, frozen, case) for case in failures
    ]
    original = cases[0]["report"]
    changed = cases[1]["report"]
    try:
        validate_report(
            original,
            source_digest=changed["source_digest"],
            plan_digest=changed["plan_digest"],
        )
    except Rejected as error:
        require(
            "does not bind the requested source and plan" in str(error),
            f"Unexpected stale evidence rejection: {error}",
        )
    else:
        raise RuntimeError(
            "A passing Automatic report was reused for a different candidate."
        )
    return {
        "base_source_sha256": baseline_source.digest,
        "base_commit_sha": baseline_source.commit_sha,
        "base_tree_sha": baseline_source.tree_sha,
        "baseline_sha256": baseline_digest(frozen),
        "base_blocker": "Required build input is missing: check.sh",
        "cases": cases,
        "cancellation": cancel_automatic(
            client, profile, policy, frozen, cancel_source
        ),
        "go": run_go_automatic(client, fixtures, profile, policy),
    }


def main(fixtures):
    require(
        os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") == "1",
        "Select the disposable trial-builds checks.",
    )
    token = read_control_token(Path(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"]))
    client = Client(os.environ["VIBERR_EXECUTOR_URL"], token)
    capabilities = client.capabilities()
    require(
        capabilities.get("qualified"),
        "Trial builds require the actual qualified worker boot.",
    )
    offline = next(
        profile
        for profile in capabilities["profiles"]
        if profile["profile_id"] == "dynamic-build-validation"
    )
    require(
        not offline["network_hosts"],
        "The independent validation profile must run offline.",
    )

    boundary = {"boundary.py": (0o644, (fixtures / "boundary.py").read_bytes())}
    maven = maven_packages(fixtures)
    android = {
        **source_files(fixtures / "android-watch"),
        **boundary,
        MAVEN_LOCK: (0o644, canonical({"schema_version": 1, "artifacts": maven})),
    }
    android_packages = tool_packages(fixtures, "android") + maven
    npm = next(item for item in android_packages if item["name"] == "is-number")
    jdk = next(item for item in android_packages if item["name"] == "corretto")
    interrupted = failed_setup(
        client,
        android,
        plan(android, ANDROID_LOCKS, [npm, jdk], "."),
        "interrupted-download",
        interrupt=True,
    )
    android_plan = plan(android, ANDROID_LOCKS, android_packages, ".")
    android_checks = (
        "Kotlin unit tests passed: 2",
        "Android Lint report verified",
        "Debug APK verified:",
        "# pass 2",
    )
    cold = run_build(client, "android-cold", android, android_plan, 0, android_checks)
    warm = run_build(client, "android-warm", android, android_plan, 0, android_checks)
    require(
        cold["downloaded_bytes"]
        == sum(
            item["size"]
            for item in {item["sha256"]: item for item in android_packages}.values()
        ),
        "Cold Android setup did not download every package.",
    )
    require(
        warm["downloaded_bytes"] == 0, "Warm Android setup downloaded packages again."
    )

    lint_failure = replace(
        android,
        "android/src/main/res/layout/frame_budget.xml",
        b'android:text="@string/app_name"',
        b'android:text="Unlocalized fixture label"',
    )
    lint = run_build(
        client,
        "android-lint-failure",
        lint_failure,
        android_plan,
        1,
        ("[HardcodedText]",),
    )

    go = {**source_files(fixtures / "go" / "service", Path("service")), **boundary}
    go_packages = tool_packages(fixtures, "go", "go-1.5.0")
    go_plan = plan(go, GO_LOCKS, go_packages, "service")
    old = run_build(client, "go-cold", go, go_plan, 0, ("--- PASS: TestTicketID",))
    old_warm = run_build(client, "go-warm", go, go_plan, 0, ("--- PASS: TestTicketID",))
    require(
        old["downloaded_bytes"] == sum(item["size"] for item in go_packages),
        "Cold Go setup missed a package.",
    )
    require(
        old_warm["downloaded_bytes"] == 0, "Warm Go setup downloaded packages again."
    )
    changed = {**go, **source_files(fixtures / "go" / "changed-lock", Path("service"))}
    changed_packages = tool_packages(fixtures, "go", "go-1.6.0")
    changed_plan = plan(changed, GO_LOCKS, changed_packages, "service")
    new = run_build(
        client, "go-changed-lock", changed, changed_plan, 0, ("--- PASS: TestTicketID",)
    )
    new_downloads = sum(
        item["size"] for item in changed_packages if item["name"] == "uuid"
    )
    require(
        new["downloaded_bytes"] == new_downloads and new_downloads > 0,
        "The Go lock change did not refresh the expected packages.",
    )
    broken = replace(
        changed,
        "service/main_test.go",
        b'if ticketID("dispatch") == id',
        b'if ticketID("dispatch") != id',
    )
    failure = run_build(
        client, "go-broken-test", broken, changed_plan, 1, ("--- FAIL: TestTicketID",)
    )
    require(
        failure["downloaded_bytes"] == 0,
        "A source-only change downloaded an existing package again.",
    )

    invalid = failed_setup(
        client,
        android,
        plan(android, ANDROID_LOCKS, [{**npm, "sha256": "0" * 64}], "."),
        "bad-package-digest",
    )
    try:
        blocked = plan(
            android,
            ANDROID_LOCKS,
            [{**npm, "url": "https://example.invalid/package.tgz"}],
            ".",
        )
        DynamicBuild(client).prepare_setup(
            str(uuid4()),
            pack(android),
            blocked,
            operation_id=str(uuid4()),
            deadline=deadline().isoformat(),
        )
    except BuildPlanError as error:
        require(
            "outside the approved artifact paths" in str(error),
            f"The unapproved source was rejected for a different reason: {error}",
        )
    else:
        raise RuntimeError("An unapproved download origin was accepted.")

    automatic = run_automatic(client, fixtures, android, android_packages, capabilities)
    print(
        json.dumps(
            {
                "kind": "trial-builds",
                "passed": True,
                "worker_image": capabilities["image_digest"],
                "worker_binding": capabilities["binding_digest"],
                "automatic": automatic,
                "cases": [
                    interrupted,
                    cold,
                    warm,
                    lint,
                    old,
                    old_warm,
                    new,
                    failure,
                    invalid,
                    {"case": "blocked-source"},
                ],
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
