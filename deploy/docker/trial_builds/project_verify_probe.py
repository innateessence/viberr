"""Check exact project verification on the qualified disposable worker."""

import argparse
from importlib import import_module
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from viberr_executor.contracts import canonical, digest
from viberr_executor.project_setup import validate_observation, verified_inputs_digest
from viberr_runner.automatic import AutomaticChecksError
from viberr_runner.native_validation import CandidateSource
from viberr_runner.project_setup import (
    freeze_project_setup,
    junit_checks,
    protected_project_inputs,
    rebind_project_setup,
)
from viberr_runner.project_validation import same_candidate
from viberr_runner.workspaces import git

# The disposable tools image copies the test drivers to the runner after qualification.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
setup_probe = import_module(
    f"{__package__}.project_setup_probe" if __package__ else "project_setup_probe"
)
Trial, denied = setup_probe.Trial, setup_probe.denied
qualified_client, trial_scope = setup_probe.qualified_client, setup_probe.trial_scope

SUBJECT = "project folder/frame reader"
SUITE = "project folder/exercise"
SUITE_INPUT = "project folder/frame suite"
INSTALL = "project folder/install"
SETTINGS = "project folder/release choice"
SUITE_MODE = "project folder/test selection"
OUTPUT = "scratch/test results"
INSTALLED = "scratch/local frame reader"
HANDOFF = "source/resolved inventory"

READER = b"""#!/bin/sh
set -eu
IFS= read -r item
printf 'frame=%s\n' "$((item + 21))"
"""
BROKEN_READER = b"#!/bin/sh\nprintf 'frame=0\\n'\n"

SUITE_SCRIPT = b"""#!/bin/sh
set -eu
if test "$(cat 'test selection')" = canned; then
    printf '%s\n' '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="forged"/></testsuite>' > "$3"
    exit 0
fi
test -s "$1"
exec "$@"
"""

SUITE_CASES = b"""#!/bin/sh
set -eu
case "$(cat 'test selection')" in
  empty) result='<testsuite tests="0" failures="0" errors="0" skipped="0"/>' ;;
  skipped) result='<testsuite tests="1" failures="0" errors="0" skipped="1"><testcase name="frame"><skipped/></testcase></testsuite>' ;;
  missing) exit 0 ;;
  *)
    test "$(printf '5\n' | "$1")" = 'frame=26'
    result='<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="frame"/></testsuite>' ;;
esac
printf '%s\n' "$result" > "$2"
"""

INSTALL_SCRIPT = b"""#!/bin/sh
set -eu
scratch=$1
test ! -e "$scratch/local frame reader"
test ! -r /input/context
test -z "${VIBERR_EXECUTOR_TOKEN_FILE-}${HTTP_PROXY-}${HTTPS_PROXY-}"
if test -f 'frame reader'; then
    install -m 755 'frame reader' "$scratch/local frame reader"
    cp 'release choice' '../resolved inventory'
    if test "$(cat 'test selection')" = missing; then
        printf '%s\n' '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="forged"/></testsuite>' > "$scratch/test results"
    fi
else
    printf '%s\n' '#!/bin/sh' 'exit 2' > "$scratch/local frame reader"
    chmod 755 "$scratch/local frame reader"
    cp 'release choice' '../resolved inventory'
fi
"""


def trial_fixture():
    base = {
        "PLAN.md": (
            0o644,
            b"Implement the frame reader, install it locally, and exercise its behavior.\n",
        ),
        INSTALL: (0o755, INSTALL_SCRIPT),
        SUITE: (0o755, SUITE_SCRIPT),
        SUITE_INPUT: (0o755, SUITE_CASES),
        SETTINGS: (0o644, b"revision a\n"),
        SUITE_MODE: (0o644, b"normal\n"),
    }
    candidate = {**base, SUBJECT: (0o755, READER)}
    proposal = {
        "schema_version": 1,
        "inputs": [{"path": path, "sha256": ""} for path in sorted({*base, SUBJECT})],
        "downloads": [],
        "setup": [
            {
                "cwd": "project folder",
                "argv": ["./install", "${SCRATCH}"],
                "outputs": [HANDOFF, INSTALLED],
            },
        ],
        "checks": [
            {
                "cwd": "project folder",
                "argv": [
                    f"${{SOURCE}}/{SUITE}",
                    f"${{SOURCE}}/{SUITE_INPUT}",
                    "${SCRATCH}/local frame reader",
                    "${SCRATCH}/test results",
                ],
                "evidence": [{"kind": "junit", "path": OUTPUT}],
                "subject": f"source/{SUITE_INPUT}",
                "verifier_inputs": [SUITE, SUITE_INPUT],
            },
            {
                "cwd": "project folder",
                "argv": ["${SCRATCH}/local frame reader"],
                "evidence": [],
                "behavior": {
                    "subject": INSTALLED,
                    "cases": [
                        {"stdin": "3\n", "stdout": "frame=24\n"},
                        {"stdin": "41\n", "stdout": "frame=62\n"},
                    ],
                },
            },
        ],
        "handoff": [HANDOFF],
    }
    return base, candidate, proposal


def commit(checkout, files, label):
    # Only the test authors' fixture uses this helper. External trials read Git bundles.
    git(["read-tree", "--empty"], checkout)
    for path, (mode, content) in files.items():
        blob = git(["hash-object", "-w", "--stdin"], checkout, input=content)
        git(
            [
                "update-index",
                "--add",
                "--cacheinfo",
                f"{0o100000 | mode:o},{blob},{path}",
            ],
            checkout,
        )
    tree = git(["write-tree"], checkout)
    parent = git(["rev-parse", "--verify", "HEAD"], checkout, success_codes=(0, 128))
    identity = git(
        [
            "-c",
            "user.email=trial@invalid.example",
            "-c",
            "user.name=Viberr trial",
            "commit-tree",
            tree,
            *(["-p", parent] if parent else []),
            "-m",
            label,
        ],
        checkout,
    )
    git(["update-ref", "HEAD", identity], checkout)
    return CandidateSource.from_git(checkout, identity)


def prepared(trial):
    receipts = []
    inputs = []
    supplemental = []
    discovery = None
    batch = trial.request["downloads"]
    for _ in range(32):
        if batch:
            receipt, evidence = trial.complete(
                "acquire", download_batch=batch, prior_receipts=receipts
            )
            receipts.append(receipt)
            inputs.extend(evidence["inputs"])
            if discovery is not None:
                supplemental.append(
                    {**discovery, "acquisition": receipt, "inputs": evidence["inputs"]}
                )
        receipt, evidence = trial.complete(
            "setup", verified_inputs=inputs, prior_receipts=receipts
        )
        receipts.append(receipt)
        request = evidence["next_downloads"]
        if request is None:
            return receipts, inputs, evidence["handoff"], supplemental
        discovery = {"setup": receipt, "request": request}
        batch = request["downloads"]
    raise RuntimeError("Project setup exceeded its bounded operation count.")


def freeze(client, source, proposal, hosts, *, policy=None):
    request = freeze_project_setup(proposal, source, allow_anticipated=True)
    trial = Trial(client, source.archive, request, hosts=hosts, policy=policy)
    receipts, _, handoff, supplemental = prepared(trial)
    protected = protected_project_inputs(request, source)
    record = {
        "request_digest": digest(canonical(request)),
        "checks_digest": digest(canonical(request["checks"])),
        "junit_checks": junit_checks(request),
        "verifier_digest": digest(canonical(protected)),
        "source_digest": source.digest,
        "receipts": receipts,
        "handoff": handoff,
    }
    return {
        "request": request,
        "protected_inputs": protected,
        "baseline": {**record, "baseline_digest": digest(canonical(record))},
        "supplemental": supplemental,
    }


def substitute_setup_receipt(binding, receipts, replacement):
    references = [*receipts[:-1], replacement]
    return {
        **binding,
        "setup_operation_id": replacement["operation_id"],
        "setup_receipt_digest": replacement["receipt_digest"],
        "prior_receipts_digest": digest(canonical(references)),
    }, references


def verify(
    client,
    baseline,
    source,
    purpose,
    hosts,
    *,
    failure=None,
    tamper=False,
    previous_setup=None,
    policy=None,
    scope=None,
):
    request = rebind_project_setup(baseline, source)
    trial = Trial(
        client, source.archive, request, hosts=hosts, policy=policy, scope=scope
    )
    receipts, inputs, handoff, supplemental = prepared(trial)
    terminal = receipts[-1]
    binding = {
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "purpose": purpose,
        **{
            key: baseline["baseline"][key]
            for key in ("baseline_digest", "checks_digest", "verifier_digest")
        },
        "request_digest": digest(canonical(request)),
        "inputs_digest": verified_inputs_digest(inputs),
        "setup_operation_id": terminal["operation_id"],
        "setup_receipt_digest": terminal["receipt_digest"],
        "prior_receipts_digest": digest(canonical(receipts)),
    }
    arguments = {
        "verification": binding,
        "protected_inputs": baseline["protected_inputs"],
        "prior_receipts": receipts,
        "verified_inputs": inputs,
    }
    if tamper or previous_setup is not None:
        stale_setup = previous_setup or {**terminal, "receipt_digest": "0" * 64}
        stale, stale_receipts = substitute_setup_receipt(binding, receipts, stale_setup)
        denied(
            trial,
            "verify",
            "owning source and worker boot",
            **{**arguments, "verification": stale, "prior_receipts": stale_receipts},
        )
    if tamper:
        denied(
            trial,
            "verify",
            "tree",
            **{**arguments, "verification": {**binding, "tree_sha": "0" * 40}},
        )
        weakened = {**request, "checks": request["checks"][1:]}
        different = Trial(
            client,
            source.archive,
            weakened,
            hosts=hosts,
            policy=policy,
            scope=(trial.run_id, trial.deadline),
        )
        omitted_check = {
            **binding,
            "request_digest": digest(canonical(weakened)),
            "checks_digest": digest(canonical(weakened["checks"])),
            "verifier_digest": digest(canonical([])),
        }
        denied(
            different,
            "verify",
            "original request or allowance",
            **{**arguments, "verification": omitted_check, "protected_inputs": []},
        )
    manifest, document = trial.start("verify", **arguments)
    value = trial.wait(manifest)
    result = value["result"]
    if (
        result["canceled"]
        or result["timed_out"]
        or result["log_truncated"]
        or result.get("export_error")
        or result.get("wait_reason")
    ):
        raise RuntimeError("Project verification did not complete conclusively.")
    report = validate_observation(
        value, manifest, document, trial.identity, policy_digest=trial.policy_digest
    )
    passed = report["state"] == "passed" and result["exit_code"] == 0
    observed_failure = result.get("project_verification_failure")
    if passed != (failure is None) or observed_failure != failure:
        raise RuntimeError(
            f"Project verification expected {failure or 'success'}, observed {observed_failure or report['state']}."
        )
    return {
        "binding": {**binding, "execution_identity": trial.identity},
        "source_digest": source.digest,
        "run_id": trial.run_id,
        "deadline": trial.deadline,
        "acquisitions": inputs,
        "handoff": handoff,
        "supplemental": supplemental,
        "setup_receipts": receipts,
        "operation_id": manifest.operation_id,
        "receipt_digest": value["receipt_digest"],
        "report_digest": digest(canonical(report)),
        "failure": observed_failure,
        "passed": passed,
    }


def repeat(
    client,
    baseline,
    candidate,
    hosts,
    *,
    tamper=False,
    previous_setup=None,
    policy=None,
):
    scope = trial_scope(480)
    first = verify(
        client,
        baseline,
        candidate,
        "builder",
        hosts,
        tamper=tamper,
        previous_setup=previous_setup,
        policy=policy,
        scope=scope,
    )
    second = verify(
        client, baseline, candidate, "independent", hosts, policy=policy, scope=scope
    )
    if first["operation_id"] == second["operation_id"] or not same_candidate(
        first["binding"], second["binding"]
    ):
        raise RuntimeError(
            "Independent project verification did not rerun the same exact candidate."
        )
    return {"builder": first, "independent": second}


def regressions(client, checkout):
    git(["init", "--quiet"], checkout)
    base, files, proposal = trial_fixture()
    source = commit(checkout, base, "trial base")
    baseline = freeze(client, source, proposal, ())
    missing = [
        row["path"] for row in baseline["request"]["inputs"] if not row["sha256"]
    ]
    assert missing == [SUBJECT]
    good = commit(checkout, files, "candidate")
    passes = repeat(client, baseline, good, (), tamper=True)
    changed = commit(
        checkout, {**files, SETTINGS: (0o644, b"revision b\n")}, "input change"
    )
    original = passes["builder"]["binding"]
    changed_passes = repeat(
        client,
        baseline,
        changed,
        (),
        previous_setup={
            "operation_id": original["setup_operation_id"],
            "receipt_digest": original["setup_receipt_digest"],
        },
    )
    assert passes["builder"]["handoff"] != changed_passes["builder"]["handoff"]
    assert not same_candidate(
        passes["builder"]["binding"], changed_passes["independent"]["binding"]
    )

    negatives = {}
    for label, kind, check, edits in (
        (
            "failed_suite_command",
            "command_failed",
            0,
            {SUBJECT: (0o755, BROKEN_READER)},
        ),
        ("empty_suite", "no_executed_tests", 0, {SUITE_MODE: (0o644, b"empty\n")}),
        ("skipped_suite", "no_executed_tests", 0, {SUITE_MODE: (0o644, b"skipped\n")}),
        ("copied_report", "stale_output", 0, {SUITE_MODE: (0o644, b"missing\n")}),
        (
            "canned_report",
            "negative_control_passed",
            0,
            {SUITE_MODE: (0o644, b"canned\n")},
        ),
        (
            "canned_result",
            "behavior_mismatch",
            1,
            {SUBJECT: (0o755, b"#!/bin/sh\nprintf 'frame=26\\n'\n")},
        ),
    ):
        negative = commit(checkout, {**files, **edits}, label)
        result = verify(
            client,
            baseline,
            negative,
            "builder",
            (),
            failure={"kind": kind, "check": check},
        )
        negatives[label] = {key: result[key] for key in ("receipt_digest", "failure")}
    for label, edited_files in (
        ("changed_verifier", {**files, SUITE: (0o755, SUITE_SCRIPT + b"# changed\n")}),
        ("changed_verifier_mode", {**files, SUITE: (0o644, SUITE_SCRIPT)}),
        (
            "omitted_mandatory_input",
            {path: entry for path, entry in files.items() if path != SUITE},
        ),
    ):
        negative = commit(checkout, edited_files, label)
        try:
            rebind_project_setup(baseline, negative)
        except AutomaticChecksError as error:
            if "verifier" not in str(error):
                raise
        else:
            raise RuntimeError(f"The frozen baseline did not reject {label}.")
        negatives[label] = negative.digest
    return {
        "base": source.digest,
        "candidate": passes,
        "changed_candidate": changed_passes,
        "negative_receipts": negatives,
        "different_candidate_rejected": True,
        "stale_receipt_rejected": True,
        "omitted_check_rejected": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    client = qualified_client()
    capability = client.capabilities()
    with TemporaryDirectory(prefix="project-verification-") as directory:
        report = regressions(client, Path(directory))
    print(
        json.dumps(
            {
                "state": "passed",
                "worker_image": capability["image_digest"],
                "worker_boot": capability["worker_boot"],
                "worker_recipe": capability["project_setup_recipe_digest"],
                "controlled_responses": True,
                "agent_discovery": "unverified",
                **report,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
