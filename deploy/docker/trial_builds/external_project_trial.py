"""Replay controlled intake against two projects on the same already-qualified worker."""

import argparse
from importlib import import_module
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import unquote
from uuid import uuid4

from viberr_executor.artifacts import unpack
from viberr_executor.contracts import canonical, digest
from viberr_executor.project_setup import PROJECT_PROFILES
from viberr_executor.validation_profile import AUTOMATIC_PROFILE_ID, ValidationProfile
from viberr_runner.factory_contract import validate_payload
from viberr_runner.factory_roles import freeze_context, prompt, validate_issue_intake
from viberr_runner.native_conformance import parse_role_result
from viberr_runner.native_contract import context_document
from viberr_runner.native_validation import CandidateSource
from viberr_runner.platform_verification import (
    changed_platforms,
    intake_platforms,
    require_qualified_platform_evidence,
)
from viberr_runner.policy import ExecutionPolicy
from viberr_runner.project_setup import project_setup_prompt_capabilities
from viberr_runner.workspaces import git

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
verify_probe = import_module(
    f"{__package__}.project_verify_probe" if __package__ else "project_verify_probe"
)
qualified_client = verify_probe.qualified_client
freeze, repeat, verify = verify_probe.freeze, verify_probe.repeat, verify_probe.verify

MAX_BUNDLE = 12 * 1024 * 1024
MAX_DOCUMENT = 256 * 1024
MAX_TRANSFER = 2 * MAX_BUNDLE + 8 * MAX_DOCUMENT
PROJECT_FIELDS = {
    "bundle",
    "issue",
    "intake",
    "base",
    "candidate",
    "changed",
    "broken",
    "allowed_hosts",
}
SOURCE_VARIANTS = ("base", "candidate", "changed", "broken")


def trial_files(stream):
    content = stream.read(MAX_TRANSFER + 1)
    if len(content) > MAX_TRANSFER:
        raise ValueError("The project trial archive exceeds its transfer bound.")
    files = {}
    with tarfile.open(fileobj=BytesIO(content), mode="r:") as archive:
        for member in archive:
            limit = MAX_BUNDLE if member.name.endswith(".bundle") else MAX_DOCUMENT
            if (
                not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", member.name)
                or member.name in files
                or not member.isfile()
                or not 0 < member.size <= limit
                or len(files) >= 7
            ):
                raise ValueError(
                    "Use seven unique bounded regular trial files at the archive root."
                )
            content = archive.extractfile(member)
            if content is None:
                raise ValueError("A project trial file is missing its bytes.")
            with content:
                value = content.read(member.size + 1)
            if len(value) != member.size:
                raise ValueError("A project trial file is truncated.")
            files[member.name] = value
    if len(files) != 7:
        raise ValueError("Supply trial.json and three files per project.")
    return files


def verified_plan(files, worker):
    plan = json.loads(files["trial.json"])
    if (
        not isinstance(plan, dict)
        or set(plan) != {"worker_image", "worker_recipe", "projects"}
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", plan["worker_image"])
        or not re.fullmatch(r"[a-f0-9]{64}", plan["worker_recipe"])
        or plan["worker_image"] != worker["image_digest"]
        or plan["worker_recipe"] != worker["project_setup_recipe_digest"]
        or worker.get("qualified") is not True
    ):
        raise ValueError(
            "The trial requires the frozen image and setup recipe on the current boot."
        )
    projects = plan["projects"]
    if not isinstance(projects, list) or len(projects) != 2:
        raise ValueError(
            "Supply two independently selected projects for the same worker."
        )
    referenced = ["trial.json"]
    for project in projects:
        if not isinstance(
            project, dict
        ) or not PROJECT_FIELDS <= project.keys() <= PROJECT_FIELDS | {
            "broken_failure"
        }:
            raise ValueError(
                "Each project needs a Git bundle, issue, intake, and four exact commits."
            )
        if not all(
            isinstance(project[key], str)
            for key in ("bundle", "issue", "intake", *SOURCE_VARIANTS)
        ):
            raise ValueError("Project files and commit references must be strings.")
        if not project["bundle"].endswith(".bundle") or not project["intake"].endswith(
            ".json"
        ):
            raise ValueError(
                "Name the Git bundle and controlled intake JSON explicitly."
            )
        if len({project[key] for key in SOURCE_VARIANTS}) != len(
            SOURCE_VARIANTS
        ) or not all(
            re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", project[key])
            for key in SOURCE_VARIANTS
        ):
            raise ValueError("Select four distinct exact project commits.")
        hosts = project["allowed_hosts"]
        if (
            not isinstance(hosts, list)
            or not all(isinstance(host, str) for host in hosts)
            or hosts != sorted(set(hosts))
        ):
            raise ValueError(
                "Supply a sorted, explicit public acquisition host list per project."
            )
        referenced.extend(project[key] for key in ("bundle", "issue", "intake"))
    if sorted(referenced) != sorted(files):
        raise ValueError(
            "Every transferred trial file must belong to exactly one project or the trial declaration."
        )
    return projects


def git_sources(checkout, archive, project):
    bundle = checkout / "source.bundle"
    bundle.write_bytes(archive)
    git(
        [
            "init",
            "--bare",
            "--quiet",
            "--object-format=" + ("sha1" if len(project["base"]) == 40 else "sha256"),
        ],
        checkout,
    )
    git(["bundle", "verify", str(bundle)], checkout)
    git(["bundle", "unbundle", str(bundle)], checkout)
    bundle.unlink()
    sources = {
        name: CandidateSource.from_git(checkout, project[name])
        for name in SOURCE_VARIANTS
    }
    if len({source.tree_sha for source in sources.values()}) != len(sources):
        raise ValueError(
            "The base, candidate, changed input, and failing test need distinct exact source trees."
        )
    for key in SOURCE_VARIANTS[1:]:
        git(
            [
                "merge-base",
                "--is-ancestor",
                sources["base"].commit_sha,
                sources[key].commit_sha,
            ],
            checkout,
        )
    return sources


def controlled_intake(issue, answer, source, worker, hosts):
    body = issue.decode("utf-8")
    if not body.strip() or "\0" in body:
        raise ValueError("Supply the project issue as nonempty UTF-8 text.")
    acquire = next(
        profile
        for profile in worker["profiles"]
        if profile["profile_id"] == PROJECT_PROFILES["acquire"]
    )
    if not set(hosts) <= set(acquire["network_hosts"]):
        raise ValueError(
            "The trial cannot grant hosts outside the installed acquisition policy."
        )
    limits = acquire["limits"]
    policy = ExecutionPolicy(
        validation_profile=AUTOMATIC_PROFILE_ID,
        network_hosts=hosts,
        cpu_limit=limits["cpu"],
        memory_mb=limits["memory_mb"],
        pids_limit=limits["pids"],
        workspace_mb=limits["workspace_mb"],
    )
    configuration = {"roles": {"intake": {}}}
    roles = freeze_context(configuration, worker, intake_only=True, project_setup=True)
    profile = ValidationProfile.parse(worker["validation_profile"]).for_recipe(
        AUTOMATIC_PROFILE_ID
    )
    title = next(line for line in body.splitlines() if line.strip())
    context = context_document(
        run_id=str(uuid4()),
        source={"title": title, "body": body},
        repository={
            "repository_id": 1,
            "repository": "example/controlled-project-trial",
            "repository_url": "https://github.com/example/controlled-project-trial.git",
            "base_branch": "main",
            "base_revision": source.commit_sha,
            "base_tree_sha": source.tree_sha,
            "branch": "isolated-trial",
        },
        source_digest=source.digest,
        policy_digest=policy.digest,
        account={
            "backend": "codex",
            "credential_id": 1,
            "credential_version": 1,
            "model": "controlled-intake",
        },
        validation_profile=profile,
        runtime_binding_digest=worker["binding_digest"],
        acceptance_criteria=[],
        factory=roles,
    )
    frozen = {
        "id": str(uuid4()),
        "digest": digest(canonical(context)),
        "document": context,
    }
    host = SimpleNamespace(
        policy=policy,
        native={"context": frozen},
        snapshot={
            "project_setup_recipe_digest": profile.digest,
            "global": {"validation_timeout_seconds": 480},
        },
    )
    capabilities = project_setup_prompt_capabilities(host, worker)
    if set(capabilities["approved_input_origins"]) != set(hosts):
        raise ValueError("The selected hosts exceed approved public source policy.")
    role_prompt, prompt_digest, _ = prompt(
        "intake",
        context,
        configuration,
        issue_fix=True,
        platform_verification=True,
        project_setup=capabilities,
    )
    quoted = json.loads(role_prompt.rsplit("\n\nQuoted task data: ", 1)[1])["context"]
    if (
        quoted["source"]["body"].encode() != issue
        or quoted["source_digest"] != source.digest
    ):
        raise RuntimeError(
            "Controlled intake received different issue or base source bytes."
        )
    # This substitutes just the provider response. The production parser and role contract still validate it.
    events = [
        {"type": "thread.started", "thread_id": str(uuid4())},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": answer.decode("utf-8")},
        },
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
    ]
    intake = parse_role_result(
        "codex", b"\n".join(canonical(event) for event in events)
    )["payload"]
    validate_payload("intake", intake)
    validate_issue_intake(frozen, intake, intake_only=True)
    if (
        intake.get("verdict") != "accept"
        or not isinstance(intake.get("project_setup"), dict)
        or {"automatic_checks", "documentation", "required_references"} & intake.keys()
    ):
        raise ValueError(
            "Supply an accepted controlled intake response for the frozen source and approved inputs."
        )
    require_qualified_platform_evidence(
        {name: ["."] for name in intake_platforms(intake)}
    )
    return intake["project_setup"], policy, prompt_digest


def changed_acquired_inputs(initial, changed):
    original = initial["builder"]["acquisitions"]
    original_urls = {unquote(entry["url"]) for entry in original}
    original_digests = {entry["sha256"] for entry in original}
    builder, independent = (
        {
            (entry["url"], entry["target"], entry["sha256"])
            for batch in changed[purpose]["supplemental"]
            for entry in batch["inputs"]
        }
        for purpose in ("builder", "independent")
    )
    return [
        {"url": url, "target": target, "sha256": checksum}
        for url, target, checksum in sorted(builder & independent)
        if unquote(url) not in original_urls and checksum not in original_digests
    ]


def expected_broken_failure(project, checks):
    behavior = next(index for index, check in enumerate(checks) if "behavior" in check)
    failure = project.get(
        "broken_failure", {"kind": "behavior_mismatch", "check": behavior}
    )
    if (
        not isinstance(failure, dict)
        or set(failure) != {"kind", "check"}
        or failure["kind"]
        not in {
            "behavior_mismatch",
            "no_executed_tests",
            "evidence_rejected",
            "command_failed",
        }
        or type(failure["check"]) is not int
        or not 0 <= failure["check"] < len(checks)
    ):
        raise ValueError(
            "Select the expected protected evidence failure and frozen check index."
        )
    if failure["kind"] == "command_failed" and "behavior" in checks[failure["check"]]:
        raise ValueError("Select the ordinary frozen check for a failed suite command.")
    return failure


def run_project(client, files, project, worker):
    issue = files[project["issue"]]
    answer = files[project["intake"]]
    with TemporaryDirectory(prefix="external-project-trial-") as directory:
        sources = git_sources(Path(directory), files[project["bundle"]], project)
    hosts = tuple(project["allowed_hosts"])
    proposal, policy, prompt_digest = controlled_intake(
        issue, answer, sources["base"], worker, hosts
    )
    base_files = unpack(sources["base"].archive)
    for name in SOURCE_VARIANTS[1:]:
        candidate_files = unpack(sources[name].archive)
        paths = sorted(
            path
            for path in base_files.keys() | candidate_files.keys()
            if base_files.get(path) != candidate_files.get(path)
        )
        require_qualified_platform_evidence(
            changed_platforms(paths, base_files, candidate_files, project_setup=True)
        )
    baseline = freeze(client, sources["base"], proposal, hosts, policy=policy)
    initial = repeat(client, baseline, sources["candidate"], hosts, policy=policy)
    changed = repeat(client, baseline, sources["changed"], hosts, policy=policy)
    failure = expected_broken_failure(project, baseline["request"]["checks"])
    broken = verify(
        client,
        baseline,
        sources["broken"],
        "builder",
        hosts,
        failure=failure,
        policy=policy,
    )
    before, after = initial["builder"], changed["builder"]
    changed_inputs = changed_acquired_inputs(initial, changed)
    if not before["acquisitions"] or not changed_inputs:
        raise RuntimeError(
            "Both passes must acquire new content from a new supplemental public URL on the changed candidate."
        )
    passes = (before, initial["independent"], after, changed["independent"], broken)
    if any(
        result["binding"]["execution_identity"]["worker_boot"] != worker["worker_boot"]
        for result in passes
    ):
        raise RuntimeError("The original qualified worker changed during the trial.")
    return {
        "bundle_digest": digest(files[project["bundle"]]),
        "issue_digest": digest(issue),
        "controlled_intake_digest": digest(answer),
        "intake_prompt_digest": prompt_digest,
        "policy": policy.to_data(),
        "policy_digest": policy.digest,
        "source": {
            key: {
                "commit": value.commit_sha,
                "tree": value.tree_sha,
                "sha256": value.digest,
            }
            for key, value in sources.items()
        },
        "base_receipts": baseline["baseline"]["receipts"],
        "base_supplemental": baseline["supplemental"],
        "candidate": initial,
        "changed": changed,
        "changed_inputs": changed_inputs,
        "broken": broken,
    }


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    client = qualified_client()
    worker = client.capabilities()
    files = trial_files(sys.stdin.buffer)
    projects = verified_plan(files, worker)
    reports = [run_project(client, files, project, worker) for project in projects]
    if len({entry["source"]["base"]["tree"] for entry in reports}) != len(reports):
        raise RuntimeError("The two trials used the same base tree.")
    if client.capabilities()["worker_boot"] != worker["worker_boot"]:
        raise RuntimeError("The worker restarted before the trials finished.")
    print(
        json.dumps(
            {
                "state": "passed",
                "worker_image": worker["image_digest"],
                "worker_boot": worker["worker_boot"],
                "worker_recipe": worker["project_setup_recipe_digest"],
                "controlled_responses": True,
                "agent_discovery": "unverified",
                "projects": reports,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
