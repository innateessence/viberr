"""Exercise the supplied build plan through the disposable worker and runner."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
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
ANDROID_LOCKS = (
    "android/settings.gradle",
    "android/build.gradle",
    "android/gradle.properties",
    "watch/package.json",
    "watch/package-lock.json",
)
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
    android = {**source_files(fixtures / "android-watch"), **boundary}
    android_packages = tool_packages(fixtures, "android") + maven_packages(fixtures)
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

    print(
        json.dumps(
            {
                "kind": "trial-builds",
                "passed": True,
                "worker_image": capabilities["image_digest"],
                "worker_binding": capabilities["binding_digest"],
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
