"""Check Gradle preparation and independent validation on a real disposable worker."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4

from viberr_executor.automatic_evidence import require_passing
from viberr_executor.client import Client, ExecutorRejected, ExecutorUnavailable
from viberr_executor.control_token import read_control_token
from viberr_runner.automatic import (
    baseline_digest,
    freeze_automatic_checks,
    resolve_automatic_checks,
)
from viberr_runner.automatic_setup import prepare_candidate_jvm, prepare_intake_tools
from viberr_runner.native_contract import validation_evidence, validation_result
from viberr_runner.native_resources import NativeResources
from viberr_runner.native_validation import ValidationRunner
from viberr_runner.native_workspace import atomic_bytes
from viberr_runner.workspaces import git


def report_receipts(client, manifests):
    for manifest in list(manifests)[:32]:
        operation_id = manifest["operation_id"]
        record = {"operation_id": operation_id, "profile": manifest["profile_id"]}
        try:
            observed = client.status(operation_id)
        except (ExecutorRejected, ExecutorUnavailable):
            record["state"] = "receipt_unavailable"
        else:
            result = observed.get("result", {})
            record["state"] = observed.get("state")
            record["receipt_digest"] = observed.get("receipt_digest")
            for key in ("exit_code", "canceled", "timed_out", "terminated"):
                record[key] = result.get(key)
            for key in ("wait_reason", "export_error"):
                if isinstance(result.get(key), str):
                    record[key] = result[key][:256]
            for key in ("tool_resolution", "maven_resolution"):
                if isinstance(evidence := result.get(key), dict):
                    record["verified_packages"] = len(evidence.get("packages", []))
                    record["downloaded_bytes"] = evidence.get("downloaded_bytes")
            if isinstance(proof := result.get("environment_preparation"), dict):
                record["preparation_state"] = proof.get("state")
                record["missing_artifacts"] = len(proof.get("maven_requests", []))
        print(json.dumps(record, sort_keys=True), file=sys.stderr, flush=True)


class PreparationHost:
    def __init__(self, client, profile, policy, status, directory):
        self.executor = client
        self.profile = profile
        self.policy = policy
        self.run_id = str(uuid4())
        self.directory = directory
        directory.mkdir(mode=0o700)
        self.resources = NativeResources(directory)
        self.resources.bind(self.run_id, client)
        self.snapshot = {"global": {"validation_timeout_seconds": 900}}
        self.expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        self.native = {
            "deadline": self.expires.isoformat(),
            "context": {
                "document": {
                    "runtime_binding_digest": status["binding_digest"],
                    "policy_digest": policy.digest,
                }
            },
        }
        self.entry = {}

    @property
    def selected_profile(self):
        return self.profile

    def save(self):
        atomic_bytes(
            self.directory / "jvm-preparation.json",
            json.dumps(self.entry, sort_keys=True).encode(),
        )

    def status(self, *args, **kwargs):
        pass

    def checkpoint(self, *, force_source):
        self.resources.verify_dispatched(self.run_id, self.executor)
        return datetime.now(timezone.utc) < self.expires

    def await_preparation(self, step):
        try:
            while datetime.now(timezone.utc) < self.expires:
                if prepared := step():
                    return prepared
                sleep(0.35)
            running = self.executor.capabilities().get("active_operation_id")
            if running in self.resources.load(self.run_id)["operations"]:
                self.executor.stop(running)
            raise TimeoutError(
                "Real worker JVM preparation exceeded its original allowance."
            )
        except Exception:
            records = self.resources.load(self.run_id)["operations"].values()
            report_receipts(self.executor, (record["manifest"] for record in records))
            raise


def proposed_checks():
    return {
        "schema_version": 1,
        "tool_requests": [
            {"name": "corretto", "version": "11.0.28.6.1"},
            {"name": "gradle", "version": "8.14.3"},
        ],
        "packages": [],
        "inputs": [
            {"path": "build.gradle", "sha256": ""},
            {"path": "gradle/wrapper/gradle-wrapper.properties", "sha256": ""},
            {"path": ".java-version", "sha256": ""},
            {
                "path": "src/test/java/fixture/TariffTest.java",
                "sha256": "",
                "dependency": False,
            },
        ],
        "checks": [
            {
                "cwd": ".",
                "argv": [
                    "${TOOLS}/jdk/bin/java",
                    "-XX:ActiveProcessorCount=2",
                    "-classpath",
                    "${TOOLS}/gradle/lib/gradle-gradle-cli-main-8.14.3.jar",
                    "org.gradle.launcher.GradleMain",
                    "--offline",
                    "--no-daemon",
                    "--no-watch-fs",
                    "--no-build-cache",
                    "--console=plain",
                    "--max-workers=2",
                    "--project-cache-dir",
                    "${SCRATCH}/gradle-project-cache",
                    "--init-script",
                    "${TOOLS}/gradle/viberr-offline.init.gradle",
                    "-Porg.gradle.java.installations.auto-detect=false",
                    "-Porg.gradle.java.installations.auto-download=false",
                    "-Porg.gradle.java.installations.paths=${TOOLS}/jdk",
                    "test",
                ],
                "evidence": [
                    {
                        "kind": "junit",
                        "path": "scratch/gradle-output/test-results/test/TEST-fixture.TariffTest.xml",
                    }
                ],
            }
        ],
    }


def verify(host, source, plan, baseline, approved_tools):
    if plan["packages"][: len(approved_tools)] != approved_tools:
        raise RuntimeError(
            "The validation plan differs from the frozen scoped tool pins."
        )
    runner = ValidationRunner(host.executor)
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    session = runner.prepare(
        run_id=host.run_id,
        attempt_id=str(uuid4()),
        source=source,
        profile=host.profile,
        policy=host.policy,
        deadline=expires.isoformat(),
        automatic_plan=plan,
        automatic_baseline=baseline,
        purpose="independent",
        scoped_tool_count=len(approved_tools),
    )
    status = runner.start(session)
    while (
        status["state"] in {"running", "not-started"}
        and datetime.now(timezone.utc) < expires
    ):
        sleep(0.35)
        status = (
            runner.start(session)
            if status["state"] == "not-started"
            else runner.status(session)
        )
    if status["state"] != "passed":
        report_receipts(
            host.executor, (record["manifest"] for record in session["operations"])
        )
        if status["state"] in {"running", "not-started"}:
            runner.stop(session)
        raise RuntimeError(
            f"Real worker independent JVM validation ended with {status['state']}."
        )
    artifact = validation_result(
        intent_id=str(uuid4()),
        session=session,
        operations=runner.reconcile(session)["operations"],
        result=status,
    )
    validation_evidence(artifact)
    report = artifact["automatic_checks"]
    (evidence,) = report["checks"][0]["evidence"]
    require_passing(evidence)
    if (
        report["source_digest"] != source.digest
        or evidence["tests"] != 2
        or evidence["skipped"]
    ):
        raise RuntimeError(
            "The exact source and both expected JVM tests must be independently verified."
        )
    return report


def main(fixtures):
    if os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") != "1":
        raise RuntimeError("Use the disposable trial-jvm Docker checks.")
    sys.path.insert(0, str(fixtures))
    from acceptance import automatic_validation, candidate_source, replace, source_files

    client = Client(
        os.environ["VIBERR_EXECUTOR_URL"],
        read_control_token(Path(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"])),
    )
    capabilities = client.capabilities()
    if not capabilities.get("qualified"):
        raise RuntimeError(
            "JVM worker acceptance needs the current qualified Docker boot."
        )
    profile, policy = automatic_validation(capabilities)
    proposal = proposed_checks()
    files = source_files(fixtures / "jvm" / "fixture")
    changed = replace(
        files,
        "build.gradle",
        b"org.junit:junit-bom:5.12.2",
        b"org.junit:junit-bom:5.13.4",
    )
    with TemporaryDirectory() as temporary:
        base = Path(temporary)
        checkout = base / "checkout"
        checkout.mkdir(mode=0o700)
        git(["init", "--quiet"], cwd=checkout)
        source = candidate_source(checkout, files)
        candidate = candidate_source(checkout, changed, base=source.commit_sha)
        baseline_host = PreparationHost(
            client, profile, policy, capabilities, base / "baseline"
        )
        accepted = baseline_host.await_preparation(
            lambda: prepare_intake_tools(
                baseline_host,
                baseline_host.entry,
                source,
                proposal,
                proposal["tool_requests"],
                client.capabilities(),
                announce=False,
            )
        )
        baseline = freeze_automatic_checks(accepted, source)
        plan = resolve_automatic_checks(baseline, source)
        base_report = verify(
            baseline_host, source, plan, baseline_digest(baseline), baseline["packages"]
        )
        candidate_host = PreparationHost(
            client, profile, policy, capabilities, base / "candidate"
        )
        candidate_host.automatic_checks = baseline
        changed_plan, digest = candidate_host.await_preparation(
            lambda: prepare_candidate_jvm(
                candidate_host,
                candidate_host.entry,
                candidate,
                candidate_host.expires.isoformat(),
            )
        )
        if (
            digest != baseline_digest(baseline)
            or plan["checks"] != changed_plan["checks"]
        ):
            raise RuntimeError(
                "Changed dependencies must preserve the accepted JVM checks."
            )
        versions = {
            label: [
                package["version"]
                for package in build["packages"]
                if package["name"] == "org.junit:junit-bom"
            ]
            for label, build in (("baseline", plan), ("candidate", changed_plan))
        }
        if set(versions["baseline"]) != {"5.12.2"} or set(versions["candidate"]) != {
            "5.13.4"
        }:
            raise RuntimeError(
                "The worker did not freshly resolve the changed JUnit BOM."
            )
        changed_report = verify(
            candidate_host, candidate, changed_plan, digest, baseline["packages"]
        )
        print(
            json.dumps(
                {
                    "worker_boot": capabilities["worker_boot"],
                    "junit_bom": versions,
                    "baseline": base_report,
                    "candidate": changed_report,
                },
                sort_keys=True,
            )
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
