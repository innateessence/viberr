"""Prepare, install and independently validate a fresh npm lock on a disposable worker."""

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
from viberr_executor.contracts import digest
from viberr_executor.control_token import read_control_token
from viberr_runner.automatic import (
    baseline_digest,
    freeze_automatic_checks,
    resolve_automatic_checks,
)
from viberr_runner.automatic_setup import prepare_intake_tools
from viberr_runner.native_resources import NativeResources
from viberr_runner.native_validation import ValidationRunner
from viberr_runner.native_workspace import atomic_bytes
from viberr_runner.workspaces import git


class PreparationHost:
    def __init__(self, client, profile, policy, capabilities, directory):
        self.executor = client
        self.profile = profile
        self.policy = policy
        self.run_id = str(uuid4())
        self.directory = directory
        self.resources = NativeResources(directory)
        self.resources.bind(self.run_id, client)
        self.snapshot = {"global": {"validation_timeout_seconds": 900}}
        self.expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        self.native = {
            "deadline": self.expires.isoformat(),
            "context": {
                "document": {
                    "runtime_binding_digest": capabilities["binding_digest"],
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
            self.directory / "npm-preparation.json",
            json.dumps(self.entry, sort_keys=True).encode(),
        )

    def status(self, *_args, **_options):
        pass

    def checkpoint(self, *, force_source):
        self.resources.verify_dispatched(self.run_id, self.executor)
        return datetime.now(timezone.utc) < self.expires

    def prepare(self, source, proposal):
        while datetime.now(timezone.utc) < self.expires:
            accepted = prepare_intake_tools(
                self,
                self.entry,
                source,
                proposal,
                proposal["tool_requests"],
                self.executor.capabilities(),
            )
            if accepted is not None:
                return freeze_automatic_checks(accepted, source)
            sleep(0.35)
        active = self.executor.capabilities().get("active_operation_id")
        if active in self.resources.load(self.run_id)["operations"]:
            self.executor.stop(active)
        raise TimeoutError("npm preparation exceeded its original allowance.")


def proposal():
    return {
        "schema_version": 1,
        "tool_requests": [{"name": "node", "version": "22.14.0"}],
        "packages": [],
        "inputs": [
            {"path": "package.json", "sha256": ""},
            {"path": "package-lock.json", "sha256": ""},
            {"path": "area.cjs", "sha256": "", "dependency": False},
            {"path": "area.test.cjs", "sha256": "", "dependency": False},
        ],
        "checks": [
            {
                "cwd": ".",
                "argv": [
                    "${TOOLS}/node/bin/node",
                    "./node_modules/uglify-js/bin/uglifyjs",
                    "area.cjs",
                    "--compress",
                    "--mangle",
                    "--output",
                    "${SCRATCH}/min.cjs",
                ],
                "evidence": [{"kind": "file", "path": "scratch/min.cjs"}],
            },
            {
                "cwd": ".",
                "argv": [
                    "${TOOLS}/node/bin/node",
                    "--test",
                    "--test-reporter=junit",
                    "--test-reporter-destination=${SCRATCH}/npm.xml",
                    "area.test.cjs",
                ],
                "evidence": [{"kind": "junit", "path": "scratch/npm.xml"}],
            },
        ],
    }


def report_validation_failure(client, session):
    for entry in session["operations"]:
        manifest = entry["manifest"]
        operation = manifest["operation_id"]
        record = {"phase": manifest["phase"], "profile_id": manifest["profile_id"]}
        try:
            observed = client.status(operation)
            outcome = observed.get("result", {})
            record["state"] = observed["state"]
            for key in ("exit_code", "timed_out", "canceled", "terminated"):
                record[key] = outcome.get(key)
            for key in ("wait_reason", "export_error"):
                reason = outcome.get(key) or observed.get(key)
                if isinstance(reason, str):
                    record[key] = reason[:256]
            if isinstance(
                reason := outcome.get("automatic_checks", {}).get("reason"), str
            ):
                record["check_reason"] = reason[:256]
            record["fixture_log"] = client.logs(operation, 0, 2048).decode(
                errors="replace"
            )
        except (ExecutorRejected, ExecutorUnavailable):
            record.setdefault("state", "receipt_unavailable")
        print(json.dumps(record, sort_keys=True), file=sys.stderr, flush=True)


def verify(host, source, baseline):
    plan = resolve_automatic_checks(baseline, source)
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
        automatic_baseline=baseline_digest(baseline),
        purpose="independent",
        scoped_tool_count=len(baseline["packages"]),
    )
    state = runner.start(session)
    while (
        state["state"] in {"not-started", "running"}
        and datetime.now(timezone.utc) < expires
    ):
        sleep(0.35)
        state = (
            runner.start(session)
            if state["state"] == "not-started"
            else runner.status(session)
        )
    if state["state"] != "passed":
        report_validation_failure(host.executor, session)
        if state["state"] in {"not-started", "running"}:
            runner.stop(session)
        raise RuntimeError(f"Independent npm validation ended with {state['state']}.")
    report = state["automatic_checks"]
    (evidence,) = report["checks"][1]["evidence"]
    require_passing(evidence)
    if (
        report["source_digest"] != source.digest
        or evidence["tests"] != 2
        or evidence["skipped"]
    ):
        raise RuntimeError("The exact committed npm candidate test was not verified.")
    return report


def main(fixtures):
    if os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") != "1":
        raise RuntimeError("Run this probe in the disposable Docker checks.")
    sys.path.insert(0, str(fixtures))
    from acceptance import automatic_validation, candidate_source, source_files

    client = Client(
        os.environ["VIBERR_EXECUTOR_URL"],
        read_control_token(Path(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"])),
    )
    capabilities = client.capabilities()
    if capabilities.get("qualified") is not True:
        raise RuntimeError("npm acceptance requires a qualified Docker worker boot.")
    profile, policy = automatic_validation(capabilities)
    initial = source_files(fixtures / "environment_intake")
    initial["package.json"] = (
        0o644,
        b'{"private":true,"devDependencies":{"uglify-js":"3.19.3"}}',
    )
    with TemporaryDirectory() as temporary:
        base = Path(temporary)
        checkout = base / "checkout"
        checkout.mkdir(mode=0o700)
        git(["init", "--quiet"], cwd=checkout)
        source = candidate_source(checkout, initial)
        host = PreparationHost(client, profile, policy, capabilities, base)
        baseline = host.prepare(source, proposal())
        reference = baseline["generated_npm_lock"]
        setup = client.status(reference["smoke_operation_id"])
        if setup["receipt_digest"] != reference["smoke_receipt_digest"]:
            raise RuntimeError(
                "npm smoke export differs from the original sealed preparation."
            )
        lock = (
            fixtures / "npm_environments" / "uglify" / "expected-package-lock.json"
        ).read_bytes()
        if (
            reference["path"] != "package-lock.json"
            or len(lock) != reference["size"]
            or digest(lock) != reference["sha256"]
        ):
            raise RuntimeError(
                "The worker-generated lock differs from the stock npm fixture lock."
            )
        mode, original = initial["area.cjs"]
        changed = original.replace(b"width + height", b"width * height")
        candidate = candidate_source(
            checkout,
            {**initial, reference["path"]: (0o644, lock), "area.cjs": (mode, changed)},
            base=source.commit_sha,
        )
        report = verify(host, candidate, baseline)
        print(
            json.dumps(
                {
                    "worker_boot": capabilities["worker_boot"],
                    "lock_sha256": digest(lock),
                    "independent": report,
                },
                sort_keys=True,
            )
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
