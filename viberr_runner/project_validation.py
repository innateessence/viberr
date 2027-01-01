"""Prepare and verify the exact committed source with the pinned project setup."""

from datetime import datetime, timezone
from uuid import UUID, uuid4, uuid5

from viberr_executor.contracts import Manifest, Rejected, canonical, digest
from viberr_executor.project_setup import (
    PROJECT_PROFILES,
    check_context,
    context_document,
    eligible_build_output_paths,
    validate_observation,
    verified_inputs_digest,
)

from .automatic import AutomaticEnvironmentError
from .native_contract import (
    fields,
    identifier,
    manifest as check_manifest,
    sha,
    validate_execution_identity,
)
from .recovery import ReconciliationRequired

CHECK_ID = PROJECT_PROFILES["verify"]
VERIFICATION_FIELDS = frozenset(
    {
        "commit_sha",
        "tree_sha",
        "purpose",
        "baseline_digest",
        "checks_digest",
        "verifier_digest",
        "request_digest",
        "inputs_digest",
        "setup_operation_id",
        "setup_receipt_digest",
        "prior_receipts_digest",
    }
)
FAILURE_REASONS = {
    "behavior_mismatch": "Observed behavior differed from a frozen expected result.",
    "command_failed": "A required project check command failed.",
    "control_unavailable": "The worker could not run a required independent negative control.",
    "evidence_rejected": "A required project check produced invalid evidence.",
    "isolation_unavailable": "Qualified offline project verification is unavailable.",
    "no_executed_tests": "A required suite reported no executed tests.",
    "negative_control_passed": "A required check also passed when the tested subject was removed or replaced.",
    "platform_unavailable": "Qualified platform evidence is unavailable for this candidate.",
    "setup_replay": "The worker could not reconstruct the exact prepared project environment.",
    "stale_output": "A required project check did not produce a fresh output.",
    "stdout_mismatch": "Observed output differed from a frozen expectation.",
    "subject_changed": "A behavioral check did not use the same exact subject.",
}
VERIFICATION_HOLDS = {
    "isolation_unavailable",
    "platform_unavailable",
    "control_unavailable",
    "setup_replay",
}


def verification_binding(value, *, tree_sha, purpose):
    fields(value, VERIFICATION_FIELDS | {"execution_identity"})
    sha(value["commit_sha"], git=True)
    sha(value["tree_sha"], git=True)
    if (
        value["tree_sha"] != tree_sha
        or value["purpose"] != purpose
        or purpose
        not in {
            "builder",
            "independent",
        }
    ):
        raise Rejected("Project validation differs from its committed tree or purpose.")
    identifier(value["setup_operation_id"])
    validate_execution_identity(value["execution_identity"])
    for key in VERIFICATION_FIELDS - {
        "commit_sha",
        "tree_sha",
        "purpose",
        "setup_operation_id",
    }:
        sha(value[key])
    return value


def candidate_setup(host, data, source, purpose, deadline):
    from .project_setup import (
        load_project_baseline,
        prepare_project_setup,
        project_setup_authority,
        rebind_project_setup,
        require_project_setup_operation_capacity,
    )

    capability = host.executor.capabilities()
    profile = host.selected_profile
    if capability.get("project_setup_recipe_digest") != host.snapshot.get(
        "project_setup_recipe_digest"
    ) or profile.digest != capability.get("project_setup_recipe_digest"):
        raise AutomaticEnvironmentError(
            "The qualified project verification recipe changed after claim."
        )
    identity, profiles, _ = project_setup_authority(host, capability)
    verify = profiles["verify"]
    if profile.check_ids != (CHECK_ID,) or profile.executor_profiles() != [verify]:
        raise AutomaticEnvironmentError(
            "The installed project verification recipe is unavailable."
        )
    baseline = load_project_baseline(host)
    request = rebind_project_setup(baseline, source)
    prepared = prepare_project_setup(
        host,
        data.setdefault("project_preparation", {}),
        source,
        request,
        capability,
        deadline=deadline,
        announce=False,
    )
    if prepared is None:
        return None
    current = host.executor.capabilities()
    registered_identity, registered_profiles, _ = project_setup_authority(host, current)
    if registered_identity != identity or registered_profiles["verify"] != verify:
        raise ReconciliationRequired(
            "Project setup and verification belong to different worker registrations."
        )
    if current.get("accepting_work") is not True:
        return None
    if "attempt_id" not in data:
        require_project_setup_operation_capacity(host, deadline)
        data["attempt_id"] = str(uuid4())
        host.save()
    terminal_setup = prepared["receipts"][-1]
    binding = {
        "commit_sha": source.commit_sha,
        "tree_sha": source.tree_sha,
        "purpose": purpose,
        **{
            key: baseline["baseline"][key]
            for key in ("baseline_digest", "checks_digest", "verifier_digest")
        },
        "request_digest": digest(canonical(request)),
        "inputs_digest": verified_inputs_digest(prepared["inputs"]),
        "setup_operation_id": terminal_setup["operation_id"],
        "setup_receipt_digest": terminal_setup["receipt_digest"],
        "prior_receipts_digest": digest(canonical(prepared["receipts"])),
        "execution_identity": identity,
    }
    verification_binding(binding, tree_sha=source.tree_sha, purpose=purpose)
    from .build_outputs import selected_build_outputs

    configured_outputs = (
        None if host.private_fix else host.snapshot.get("build_outputs")
    )
    eligible = eligible_build_output_paths(request)
    outputs = [
        path
        for path in selected_build_outputs(configured_outputs, purpose)
        if path in eligible
    ]
    document = context_document(
        request,
        mode="verify",
        source_digest=source.digest,
        policy_digest=host.policy.digest,
        worker_binding=identity["binding_digest"],
        verified_inputs=prepared["inputs"],
        prior_receipts=prepared["receipts"],
        verification={key: binding[key] for key in VERIFICATION_FIELDS},
        protected_inputs=baseline["protected_inputs"],
        build_outputs=outputs,
    )
    operation_id = str(uuid5(UUID(data["attempt_id"]), CHECK_ID))
    manifest = {
        "schema_version": 1,
        "run_id": host.run_id,
        "operation_id": operation_id,
        "profile_id": verify.profile_id,
        "profile_digest": verify.digest,
        "source_digest": source.digest,
        "context_digest": digest(canonical(document)),
        "phase": "validation",
        "limits": verify.data()["limits"],
        "deadline": deadline,
        "network_hosts": [],
    }
    Manifest.parse(manifest, verify)
    host.resources.reserve(host.run_id, operation_id)
    for kind, content in (("source", source.archive), ("context", canonical(document))):
        if host.executor.upload(kind, content)["sha256"] != digest(content):
            raise ReconciliationRequired(
                "Project verification upload differs from its frozen input."
            )
    host.executor.prepare(manifest)
    host.resources.operation(host.run_id, manifest, kind="validation")
    return {
        "schema_version": 1,
        "run_id": host.run_id,
        "attempt_id": data["attempt_id"],
        "profile": profile.data(),
        "profile_digest": profile.digest,
        "tree_sha": source.tree_sha,
        "source_digest": source.digest,
        "operations": [{"id": CHECK_ID, "manifest": manifest}],
        "purpose": purpose,
        "project_setup": binding,
        "project_setup_certificate": prepared["setup"],
        "project_context": document,
        **({"build_outputs": outputs} if outputs else {}),
    }


def checked_session(session, profile, *, metadata_only):
    from .project_setup import validate_project_setup_certificate

    expected = {
        "schema_version",
        "run_id",
        "attempt_id",
        "profile",
        "profile_digest",
        "tree_sha",
        "source_digest",
        "operations",
        "project_setup",
        "project_setup_certificate",
        "purpose",
    }
    if not metadata_only:
        expected.add("project_context")
        if "build_outputs" in session:
            expected.add("build_outputs")
    fields(session, expected)
    binding = verification_binding(
        session["project_setup"],
        tree_sha=session["tree_sha"],
        purpose=session["purpose"],
    )
    identifier(session["run_id"])
    identifier(session["attempt_id"])
    sha(session["source_digest"])
    entries = session["operations"]
    if (
        type(session["schema_version"]) is not int
        or session["schema_version"] != 1
        or (
            profile.digest != session["profile_digest"]
            or not isinstance(entries, list)
            or len(entries) != 1
        )
    ):
        raise Rejected("Project verification requires its complete frozen session.")
    entry = entries[0]
    fields(entry, {"id", "manifest"})
    manifest = entry["manifest"]
    check_manifest(manifest)
    [fixed] = profile.executor_profiles()
    operation_id = str(uuid5(UUID(session["attempt_id"]), CHECK_ID))
    required = {
        "run_id": session["run_id"],
        "operation_id": operation_id,
        "profile_id": fixed.profile_id,
        "profile_digest": fixed.digest,
        "source_digest": session["source_digest"],
        "phase": "validation",
        "limits": fixed.data()["limits"],
        "network_hosts": [],
    }
    if (
        entry["id"] != CHECK_ID
        or operation_id == binding["setup_operation_id"]
        or any(manifest.get(key) != value for key, value in required.items())
    ):
        raise Rejected("Project verification differs from its qualified manifest.")
    setup = validate_project_setup_certificate(session["project_setup_certificate"])
    setup_manifest = setup["manifest"]
    if (
        setup_manifest["operation_id"] != binding["setup_operation_id"]
        or setup["receipt_digest"] != binding["setup_receipt_digest"]
        or setup["binding"]["request_digest"] != binding["request_digest"]
        or setup["execution_identity"] != binding["execution_identity"]
        or any(
            setup_manifest[key] != manifest[key]
            for key in ("source_digest", "run_id", "deadline", "limits")
        )
    ):
        raise Rejected(
            "Project verification differs from its final successful setup receipt."
        )
    if not metadata_only:
        document = session["project_context"]
        check_context(
            document,
            Manifest(**{**manifest, "limits": fixed.limits, "network_hosts": ()}),
            policy_digest=document["policy_digest"],
            worker_binding=binding["execution_identity"]["binding_digest"],
        )
        if document["verification"] != {
            key: binding[key] for key in VERIFICATION_FIELDS
        } or (
            document["build_outputs"] != session.get("build_outputs", [])
            or document["policy_digest"] != setup["binding"]["policy_digest"]
        ):
            raise Rejected(
                "The private project verification context differs from its frozen session."
            )
        observation = setup.get("project_setup_observation")
        if observation is not None:
            setups = observation["setup_operations"]
            acquisitions = observation["acquisition_operations"]
            commands = len(document["request"]["setup"])
            observed_commands = observation["setup_commands"]
            if (
                observation["verified_inputs"] != len(document["verified_inputs"])
                or setups + acquisitions != len(document["prior_receipts"])
                or setups - acquisitions != int(not document["request"]["downloads"])
                or not commands + setups - 1 <= observed_commands <= commands * setups
            ):
                raise Rejected(
                    "Project setup counts differ from the exact verification context."
                )
    return entries


def verify_observation(observed, manifest, session, profile):
    binding = session["project_setup"]
    result = observed["result"]
    document = session["project_context"]
    archived = Manifest.parse_archived(manifest, profile, result["started_at"])
    report = validate_observation(
        observed,
        archived,
        document,
        binding["execution_identity"],
        policy_digest=document["policy_digest"],
    )
    if report != result.get("project_verification"):
        raise Rejected("Project verification differs from its protected observation.")
    if not report and result.get("exit_code") == 0:
        raise Rejected("Project verification omitted its protected evidence.")
    return report


def verification_failure_kind(result, report):
    failure = result.get("project_verification_failure")
    if not report or not isinstance(failure, dict) or report["state"] != "failed":
        return None
    kind = failure.get("kind")
    if not isinstance(kind, str) or kind not in FAILURE_REASONS:
        return None
    return kind


def verification_failure(result, report):
    kind = verification_failure_kind(result, report)
    if kind is None:
        return None
    return FAILURE_REASONS[kind], kind in VERIFICATION_HOLDS


def same_candidate(first, second):
    stable = VERIFICATION_FIELDS - {
        "setup_operation_id",
        "setup_receipt_digest",
        "prior_receipts_digest",
        "purpose",
    }
    return (
        all(first[key] == second[key] for key in stable | {"execution_identity"})
        and first["setup_operation_id"] != second["setup_operation_id"]
        and first["setup_receipt_digest"] != second["setup_receipt_digest"]
        and first["prior_receipts_digest"] != second["prior_receipts_digest"]
    )


def expired(deadline):
    return datetime.fromisoformat(deadline) <= datetime.now(timezone.utc)
