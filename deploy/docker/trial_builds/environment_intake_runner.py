"""Exercise ordinary Automatic intake with a controlled model and a qualified worker."""

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from time import sleep

from viberr_executor.artifacts import pack, result_manifest, unpack
from viberr_executor.client import Client, ExecutorUnavailable
from viberr_executor.contracts import canonical
from viberr_executor.control_token import read_control_token
from viberr_runner.automatic import baseline_digest
from viberr_runner.native_automatic import IDENTITY_KEYS
from viberr_runner.native_validation import CandidateSource, ValidationRunner
from viberr_runner.recovery import ReconciliationRequired
from viberr_runner.test_factory_spec_sessions import (
    FactorySpecSessionTests,
    RoleExecutor,
)
from viberr_runner.test_native_lifecycle import SubscriptionGate
from viberr_runner.workspaces import git


def proposed_intake(data, source, intake, scenario):
    from acceptance import node_check, require

    files = unpack(source)
    declared = json.loads(files["toolchain.json"][1])
    correction = data.get("automatic_setup_correction")
    if correction:
        intake = deepcopy(correction["previous_intake"])
        diagnostic = (
            "The verified packages did not supply a launcher required by the frozen checks."
            if scenario == "repair"
            else "The approved publisher did not have a release matching a requested tool version."
        )
        require(
            correction["diagnostic"] == diagnostic,
            "Correction requires a bounded diagnostic from the approved registry.",
        )
    else:
        require(
            b"bin/uglifyjs" in files["PLAN.md"][1]
            and declared["name"] == "npm:uglify-js",
            "Controlled intake requires the repository's own tool and evidence instructions.",
        )
        intake = deepcopy(intake)
        intake["automatic_checks"] = {
            "schema_version": 1,
            "inputs": [
                {"path": path, "sha256": "", "dependency": False}
                for path in sorted(files)
            ],
            "packages": [],
            "checks": [
                {
                    "cwd": ".",
                    "argv": [
                        "${TOOLS}/node/bin/node",
                        "${TOOLS}/npm/uglify-js/bin/uglifyjs",
                        "${SOURCE}/area.cjs",
                        "--compress",
                        "--mangle",
                        "--output",
                        "${SCRATCH}/min.cjs",
                    ],
                    "evidence": [
                        {
                            "kind": "file",
                            "path": "scratch/min.cjs",
                            "prefix": b"function area(".hex(),
                        }
                    ],
                },
                node_check(
                    ".", "area.test.cjs", {"kind": "junit", "path": "scratch/area.xml"}
                ),
            ],
        }
    requests = [{"name": "node", "version": files[".node-version"][1].decode().strip()}]
    if correction or scenario != "repair":
        if scenario in {"impossible", "denied", "quota"}:
            declared["version"] = "9999.9999.9998" if correction else "9999.9999.9999"
        requests.append(declared)
    intake["automatic_checks"]["tool_requests"] = requests
    return intake


class ControlledModel(RoleExecutor):
    def __init__(self, fixture, worker, source, candidate, scenario):
        super().__init__(fixture.profile)
        self.fixture = fixture
        self.worker = worker
        self.source = source
        self.candidate = candidate
        self.scenario = scenario
        self.calls = []
        self.setup = {}
        self.lost_correction = False
        worker_state = worker.capabilities()
        self.worker_identity = {key: worker_state[key] for key in IDENTITY_KEYS}
        self.instance = self.worker_identity["instance_id"]
        self.boot = self.worker_identity["worker_boot"]
        self.no_change = True

    def identity(self):
        return self.worker_identity

    def capabilities(self):
        from acceptance import require

        actual = self.worker.capabilities()
        require(
            all(actual[key] == value for key, value in self.worker_identity.items()),
            "The qualified worker boot changed during intake.",
        )
        controlled = super().capabilities()
        controlled.update(
            {
                key: actual[key]
                for key in (
                    *IDENTITY_KEYS,
                    "image_digest",
                    "qualified",
                    "accepting_work",
                    "active_operation_id",
                    "fenced",
                    "automatic_environment",
                )
            }
        )
        controlled["profiles"] = [
            *(
                profile
                for profile in controlled["profiles"]
                if profile["phase"] == "agent"
            ),
            *(profile for profile in actual["profiles"] if profile["phase"] != "agent"),
        ]
        return controlled

    def prepare(self, manifest):
        from acceptance import require

        if manifest["phase"] == "agent":
            return super().prepare(manifest)
        operation_id = manifest["operation_id"]
        require(
            not self.fixture.task_branch()
            and self.artifacts[manifest["source_digest"]] == self.source.archive
            and self.calls in (["intake"], ["intake", "correction"]),
            "Initial setup must use the original read-only snapshot before implementation.",
        )
        for kind in ("source", "context"):
            checksum = manifest[f"{kind}_digest"]
            require(
                self.worker.upload(kind, self.artifacts[checksum])["sha256"]
                == checksum,
                "Worker received different setup inputs.",
            )
        self.setup[operation_id] = deepcopy(manifest)
        return self.worker.prepare(manifest)

    def start(self, operation_id):
        from acceptance import require
        from viberr_runner.native_codex import AUTH_PROMPT

        if operation_id in self.setup:
            return self.worker.start(operation_id)
        if self.states[operation_id]["state"] != "not-started":
            return self.status(operation_id)
        manifest = self.manifests[operation_id]
        context = json.loads(self.artifacts[manifest["context_digest"]])
        prompt = context["prompt"]
        if prompt == AUTH_PROMPT:
            return super().start(operation_id)
        source = self.artifacts[manifest["source_digest"]]
        require(
            source == self.source.archive,
            "A model received a different source snapshot.",
        )
        if manifest["profile_id"] == "factory-intake":
            data = json.loads(prompt.rsplit("\n\nQuoted task data: ", 1)[1])
            correction = "automatic_setup_correction" in data
            call = "correction" if correction else "intake"
            require(call not in self.calls, "A restart duplicated a model action.")
            self.results["intake"] = proposed_intake(
                data, source, self.results["intake"], self.scenario
            )
        else:
            require(
                manifest["profile_id"] == self.agent.profile_id
                and "builder" not in self.calls,
                "Controlled model reached an unexpected action.",
            )
            intake = self.fixture.queue.factory_artifacts[0]["document"]["payload"][
                "automatic_checks"
            ]
            npm = next(pin for pin in intake["packages"] if pin["name"] == "uglify-js")
            require(
                npm["version"] in prompt
                and intake["tools"][1]["version"] == npm["version"],
                "Builder did not receive the verified intake tool layout.",
            )
            call = "builder"
        observed = super().start(operation_id)
        self.calls.append(call)
        if call == "builder":
            self.outputs[operation_id] = self.candidate
            self.states[operation_id]["result"]["artifact"] = result_manifest(
                source, self.candidate
            )
            return self.status(operation_id)
        if call == "correction" and self.scenario == "repair":
            self.lost_correction = True
            raise ExecutorUnavailable(
                "Disposable fixture lost the correction launch response."
            )
        return observed

    def status(self, operation_id):
        if operation_id not in self.manifests:
            return self.worker.status(operation_id)
        return super().status(operation_id)

    def termination_receipt(self, operation_id):
        if operation_id not in self.manifests:
            return self.worker.termination_receipt(operation_id)
        return super().termination_receipt(operation_id)

    def stop(self, operation_id):
        if operation_id not in self.manifests:
            return self.worker.stop(operation_id)
        return super().stop(operation_id)


def run_case(worker, fixtures, worker_profile, policy, version, scenario):
    from acceptance import candidate_source, deadline, require, source_files

    print(
        f"Starting Automatic environment intake {scenario} with UglifyJS {version}.",
        file=sys.stderr,
        flush=True,
    )
    fixture = FactorySpecSessionTests()
    fixture.setUp()
    try:
        base_files = source_files(fixtures / "environment_intake")
        base_files["toolchain.json"] = 0o644, canonical(
            {"name": "npm:uglify-js", "version": version}
        )
        changed = base_files["area.cjs"][1].replace(
            b"width + height", b"width * height"
        )
        output = {**base_files, "area.cjs": (0o644, changed)}
        fixture.profile = replace(fixture.profile, image=worker_profile.image)
        checkout = fixture.workspace.checkout
        git(["rm", "--", "answer.py", "requirements.txt"], checkout)
        source = candidate_source(checkout, base_files)
        git(["reset", "--hard", source.commit_sha], checkout)
        for ref in ("refs/heads/main", "refs/remotes/origin/main"):
            git(["update-ref", ref, source.commit_sha], checkout)
        fixture.workspace = replace(fixture.workspace, base_revision=source.commit_sha)
        (fixture.workspace.directory / "workspace.json").write_text(
            json.dumps(
                {
                    **asdict(fixture.workspace),
                    "directory": str(fixture.workspace.directory),
                }
            )
        )
        model = ControlledModel(fixture, worker, source, pack(output), scenario)
        fixture.executor = model
        fixture.automatic_issue()
        snapshot = fixture.state["run"]["run"]["configuration_snapshot"]
        snapshot["execution_policy"] = replace(
            policy,
            runtime_profile=model.agent.profile_id,
            network_hosts=tuple(
                sorted(set(policy.network_hosts) | set(model.agent.network_hosts))
            ),
            repair_limit=0 if scenario == "denied" else 1,
        ).to_data()
        task = {
            "title": "Fix rectangle area",
            "instructions": "Use multiplication to compute the rectangle's area.",
        }
        fixture.state["run"]["item"].update(task)
        fixture.queue.source.update(task)
        if scenario == "quota":
            quota = SubscriptionGate(fixture)
            check_controls = fixture.host.checkpoint

            def correction_checkpoint(*, checkpoint="stage", **options):
                if checkpoint == "model" and fixture.state["native"].get(
                    "intake_setup_correction"
                ):
                    quota.five_hour = 30
                return check_controls(checkpoint=checkpoint, **options)

            fixture.host.checkpoint = correction_checkpoint

        def engine():
            lifecycle = fixture.engine()
            lifecycle.validator = ValidationRunner(worker)
            return lifecycle

        lifecycle = engine()
        expires = deadline()
        cancel_sent = False
        quota_block = None
        recovered_launch = False
        recovered_intake = None
        while (
            not fixture.queue.finishes
            and fixture.state.get("native", {}).get("phase") != "delivery"
        ):
            if datetime.now(timezone.utc) >= expires:
                lifecycle.stop_resources()
                raise TimeoutError(f"Automatic intake did not finish for {scenario}.")
            try:
                stage = lifecycle.step(fixture.state)
            except ReconciliationRequired:
                require(
                    model.lost_correction and not recovered_launch,
                    "An unrelated or repeated worker operation became uncertain.",
                )
                fixture.state = fixture.journal.load()
                lifecycle = engine()
                recovered_launch = True
                continue
            if (
                scenario == "repair"
                and not recovered_intake
                and fixture.state["native"]["phase"] == "ordinary_plan"
            ):
                recovered_intake = fixture.queue.factory_artifacts[0]["digest"]
                fixture.state = fixture.journal.load()
                lifecycle = engine()
            if scenario == "cancel" and not cancel_sent and model.setup:
                operation = next(iter(model.setup))
                if worker.status(operation)["state"] in {"running", "exited"}:
                    fixture.state["run"]["run"]["cancellation_requested_at"] = (
                        datetime.now(timezone.utc).isoformat()
                    )
                    cancel_sent = True
            if scenario == "quota" and not cancel_sent:
                gate = fixture.state.get("gates", {}).get("checkpoint") or {}
                if (
                    gate.get("checkpoint") == "model"
                    and "usage_reserve" in gate["reasons"]
                ):
                    quota_block = list(gate["reasons"])
                    fixture.state["run"]["run"]["cancellation_requested_at"] = (
                        datetime.now(timezone.utc).isoformat()
                    )
                    cancel_sent = True
            if stage in {"wait", "running"}:
                sleep(0.25)

        native = fixture.state["native"]
        correction = native.get("intake_setup_correction")
        evidence = {"scenario": scenario, "version": version, "calls": model.calls}
        if scenario in {"cancel", "impossible", "denied", "quota"}:
            expected = "canceled" if scenario in {"cancel", "quota"} else "waiting"
            require(
                fixture.queue.finishes[-1]["outcome"] == expected
                and model.calls
                == (
                    ["intake", "correction"] if scenario == "impossible" else ["intake"]
                )
                and not fixture.queue.factory_artifacts
                and not fixture.task_branch(),
                "Failed or canceled preparation reached accepted intake or implementation.",
            )
            evidence["outcome"] = expected
            if scenario == "quota":
                require(
                    quota_block and correction,
                    "The selected account quota did not block the correction.",
                )
                evidence["denied_by"] = quota_block
        else:
            if fixture.queue.finishes:
                summary = fixture.queue.finishes[-1]["error_summary"]
                token = fixture.state["run"]["item"]["claim_token"]
                summary = summary.replace(token, "[redacted]")
                raise RuntimeError(
                    f"{scenario} stopped during {native['phase']}. {summary[:500]}"
                )
            require(
                model.calls
                == (
                    ["intake", "correction", "builder"]
                    if scenario == "repair"
                    else ["intake", "builder"]
                ),
                "Expected one accepted environment and a builder.",
            )
            latest = fixture.queue.factory_artifacts[0]["document"]
            if scenario == "repair":
                require(
                    recovered_launch
                    and len(fixture.queue.factory_artifacts) == 1
                    and recovered_intake
                    == fixture.queue.factory_artifacts[0]["digest"],
                    "Process recovery lost or duplicated the corrected intake acknowledgement.",
                )
            baseline = latest["payload"]["automatic_checks"]
            binding = baseline["tool_resolution"]
            require(
                binding["schema_version"] == 2,
                "Intake omitted the worker's frozen tool receipt.",
            )
            roles = native["factory"]["roles"]
            intake = roles["intake:setup-correction" if correction else "intake"]
            setup = intake["tool_resolution"]
            resolution = worker.status(setup["manifest"]["operation_id"])
            acquired = resolution["result"]["tool_resolution"]
            cli = next(
                pin for pin in acquired["packages"] if pin["name"] == "uglify-js"
            )
            require(
                cli["version"] == version
                and acquired["downloaded_bytes"] >= cli["size"] > 0,
                "The unfamiliar CLI was not acquired on first use.",
            )
            preparation = setup["environment_preparation"]["manifest"]
            probe = worker.status(preparation["operation_id"])
            logs = worker.logs(preparation["operation_id"]).decode()
            require(
                not preparation["network_hosts"]
                and probe["result"]["exit_code"] == 0
                and f"uglify-js {version}" in logs.splitlines(),
                "Intake did not exercise the exact unfamiliar CLI offline.",
            )
            candidate = native["candidate"]["workspace"]
            committed = CandidateSource.from_git(checkout, candidate["commit_sha"])
            require(
                committed.archive == model.candidate,
                "Verification used different candidate bytes.",
            )
            results = [
                entry["data"]
                for entry in fixture.queue.artifacts
                if entry["kind"] == "native_validation"
            ]
            require(
                [item["purpose"] for item in results] == ["builder", "independent"],
                "The ordinary path skipped builder or independent checks.",
            )
            operations = []
            for item in results:
                require(
                    item["automatic"]["baseline_digest"] == baseline_digest(baseline)
                    and item["automatic"]["commit_sha"] == committed.commit_sha,
                    "The build or verification changed its accepted baseline or commit.",
                )
                report = item["automatic_checks"]
                require(
                    report["state"] == "passed"
                    and report["checks"][1]["evidence"][0]["tests"] == 2
                    and any(
                        pin["name"] == "uglify-js" and pin["version"] == version
                        for pin in report["tools"]
                    ),
                    "The frozen validation did not run the minified module and both tests.",
                )
                operations.extend(
                    row["receipt"]["operation_id"] for row in item["checks"]
                )
            require(
                len(set(operations)) == 4, "Verification reused a builder operation."
            )
            lifecycle.terminate()
            evidence.update(
                probe=probe["receipt_digest"],
                cli=cli,
                downloaded_bytes=acquired["downloaded_bytes"],
                commit=committed.commit_sha,
                baseline=baseline_digest(baseline),
                verification=operations,
                checks=results[-1]["automatic_checks"]["checks"],
            )
        if correction:
            failure = correction["failure"]
            receipt = worker.termination_receipt(failure["operation_id"])
            revised = native["factory"]["roles"]["intake:setup-correction"]
            if scenario == "quota":
                require(
                    not revised.get("start_intent"),
                    "Correction launched after the quota gate denied it.",
                )
            else:
                require(
                    revised["tool_resolution"]["manifest"]["deadline"]
                    == failure["deadline"],
                    "Correction changed its original setup deadline.",
                )
            require(
                receipt["receipt_digest"] == failure["receipt_digest"]
                and receipt["resources_terminated"] is True,
                "Correction lost its original setup termination evidence.",
            )
            evidence["first_failure"] = failure["receipt_digest"]
        require(
            all(
                worker.termination_receipt(operation)["resources_terminated"] is True
                for operation in model.setup
            ),
            "An intake operation left resources running.",
        )
        return evidence
    finally:
        fixture.doCleanups()


def main(fixtures, first, second):
    sys.path.insert(0, str(fixtures))
    from acceptance import automatic_validation, require

    require(
        os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") == "1" and first != second,
        "Use the disposable worker and select two distinct published versions.",
    )
    token = read_control_token(Path(os.environ["VIBERR_EXECUTOR_TOKEN_FILE"]))
    worker = Client(os.environ["VIBERR_EXECUTOR_URL"], token)
    first_boot = worker.capabilities()
    require(
        first_boot["qualified"] is True,
        "The fixture requires a qualified disposable worker.",
    )
    profile, policy = automatic_validation(first_boot)
    results = [
        run_case(worker, fixtures, profile, policy, version, scenario)
        for version, scenario in (
            (first, "clean"),
            (second, "repair"),
            (first, "impossible"),
            (first, "denied"),
            (first, "quota"),
            (second, "cancel"),
        )
    ]
    require(
        all(
            worker.capabilities()[key] == first_boot[key]
            for key in (*IDENTITY_KEYS, "image_digest")
        ),
        "The worker boot or image changed between projects.",
    )
    print(
        json.dumps(
            {
                "worker": first_boot["image_digest"],
                "boot": first_boot["worker_boot"],
                "cases": results,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]), *sys.argv[2:])
