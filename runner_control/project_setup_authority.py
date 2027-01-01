"""Bind Automatic project setup evidence to controller-owned work."""

from datetime import timedelta

from django.utils import timezone

from viberr_runner import native_contract as contract

from .services import RunConflict


def project_worker_identity(ctx):
    qualification = ctx.document["factory"]["profiles"]["intake"]["qualification"]
    return {
        "runtime": ctx.document["factory"]["runtime"],
        "protocol_version": ctx.document["factory"]["protocol_version"],
        "instance_id": qualification["instance_id"],
        "worker_boot": qualification["worker_boot"],
        "binding_digest": ctx.document["runtime_binding_digest"],
    }


def project_baseline(run, ctx):
    from .factory_native import bind_automatic_intake, latest_artifact

    intake = latest_artifact(run, ctx, "intake")
    if intake.digest != contract.digest(intake.document):
        raise RunConflict(
            "The accepted Automatic project setup evidence is unavailable."
        )
    baseline = bind_automatic_intake(run, ctx, intake.document["payload"])
    if baseline is None:
        raise RunConflict("Implementation requires accepted Automatic project setup.")
    return baseline


def inherited_baseline(run, ctx):
    snapshot = run.configuration_snapshot
    if "followup" in snapshot or "retained_fix" in snapshot:
        baseline = snapshot.get("project_setup_baseline")
        origin = snapshot.get("project_setup_baseline_run_id")
        if not origin or not isinstance(baseline, dict):
            raise RunConflict(
                "The original verified Automatic project setup is unavailable."
            )
        return baseline
    generation = ctx.document.get("factory_generation")
    if generation:
        previous = run.contexts.get(pk=generation["previous_context_id"])
        return project_baseline(run, previous)
    return None


def bind_intake_baseline(run, ctx, payload):
    from viberr_runner.project_setup import validate_project_setup_baseline

    baseline = payload.get("project_setup")
    if "automatic_checks" in payload:
        raise RunConflict("Automatic project setup requires versioned evidence.")
    if payload.get("verdict") != "accept":
        if "project_setup" in payload:
            raise RunConflict(
                "Only accepted intake can freeze Automatic project setup."
            )
        return None
    try:
        validate_project_setup_baseline(baseline)
    except (KeyError, TypeError, ValueError) as exc:
        raise RunConflict(
            str(exc) or "Automatic project setup evidence is invalid."
        ) from None
    inherited = inherited_baseline(run, ctx)
    if inherited is not None:
        origin = run.configuration_snapshot.get(
            "project_setup_baseline_run_id", str(run.pk)
        )
        if baseline != inherited or baseline["setup"]["manifest"]["run_id"] != origin:
            raise RunConflict(
                "Automatic intake must preserve the original frozen checks."
            )
        return baseline
    setup = baseline["setup"]
    manifest = setup["manifest"]
    binding = setup["binding"]
    identity = project_worker_identity(ctx)
    if (
        baseline["source_digest"] != ctx.document["source_digest"]
        or baseline["tree_sha"] != ctx.document["repository"]["base_tree_sha"]
        or manifest["run_id"] != str(run.pk)
        or manifest["source_digest"] != baseline["source_digest"]
        or setup["execution_identity"] != identity
        or binding["policy_digest"] != ctx.document["policy_digest"]
        or binding["context_digest"] != manifest["context_digest"]
        or binding["request_digest"] != baseline["request_digest"]
    ):
        raise RunConflict(
            "Automatic intake setup differs from its exact source, policy or worker."
        )
    return baseline


def require_setup_profile(run, ctx, setup):
    from viberr_executor.compact_profiles import PROJECT_SETUP_ARGV
    from viberr_executor.contracts import Limits, Manifest, Profile
    from viberr_executor.project_setup import PROJECT_PROFILES

    from .native_services import native_policy

    policy = native_policy(run)
    limits = Limits(
        policy.cpu_limit, policy.memory_mb, policy.pids_limit, policy.workspace_mb
    )
    manifest = setup["manifest"]
    qualified = ctx.document["factory"]["profiles"]["intake"]["qualification"]
    profile = Profile(
        PROJECT_PROFILES["setup"],
        1,
        qualified["image_digest"],
        "setup",
        PROJECT_SETUP_ARGV,
        limits,
    )
    Manifest.parse_archived(manifest, profile, setup["started_at"])
    deadline = contract.timestamp(manifest["deadline"])
    task_end = run.created_at + timedelta(
        seconds=run.configuration_snapshot["global"]["task_timeout_seconds"]
    )
    started, ended = setup["started_at"], setup["ended_at"]
    if (
        setup["execution_identity"] != project_worker_identity(ctx)
        or setup["binding"]["policy_digest"] != policy.digest
        or started < run.created_at.timestamp() - 5
        or ended > min(deadline.timestamp(), timezone.now().timestamp() + 5)
        or deadline > task_end
        or deadline.timestamp()
        > started + run.configuration_snapshot["global"]["validation_timeout_seconds"]
        or manifest["network_hosts"]
    ):
        raise RunConflict(
            "Automatic setup requires its qualified offline worker, policy and original deadline."
        )


def bind_intake_receipt(run, ctx, payload, result, session, correction):
    baseline = bind_intake_baseline(run, ctx, payload)
    observed_request = result.get("project_setup_digest")
    if (
        "project_setup_baseline" in run.configuration_snapshot
        or "factory_generation" in ctx.document
    ):
        if observed_request is not None or correction is not None:
            raise RunConflict(
                "Reused Automatic intake cannot replace its frozen setup."
            )
        return
    if baseline is None or observed_request != baseline["request_digest"]:
        raise RunConflict(
            "Automatic setup differs from the accepted read-only intake request."
        )
    setup = baseline["setup"]
    require_setup_profile(run, ctx, setup)
    manifest = setup["manifest"]
    if (
        setup["execution_identity"] != result["receipt"]["execution_identity"]
        or setup["started_at"] < result["receipt"]["ended_at"]
        or manifest["operation_id"] == session["manifest"]["operation_id"]
    ):
        raise RunConflict(
            "Automatic intake requires a fresh offline setup receipt within its deadline."
        )
    if correction is not None and (
        manifest["operation_id"] == correction["operation_id"]
        or contract.timestamp(manifest["deadline"])
        > contract.timestamp(correction["deadline"])
    ):
        raise RunConflict(
            "Corrected Automatic setup must use a fresh operation within the original deadline."
        )


def bind_project_verification(run, value, workspace, ctx):
    from viberr_runner.factory_visual import require_platform_renderers
    from viberr_runner.platform_verification import (
        PLATFORMS,
        require_qualified_platform_evidence,
    )
    from viberr_runner.project_validation import VERIFICATION_FIELDS

    binding = value.get("project_setup")
    if (
        not isinstance(binding, dict)
        or "automatic" in value
        or "automatic_checks" in value
    ):
        raise RunConflict(
            "Automatic validation requires versioned project verification evidence."
        )
    candidate = workspace["workspace"]
    baseline = project_baseline(run, ctx)
    expected = {
        "commit_sha": candidate["commit_sha"],
        "tree_sha": candidate["tree_sha"],
        "purpose": value["purpose"],
        "baseline_digest": baseline["baseline_digest"],
        "checks_digest": baseline["checks_digest"],
        "verifier_digest": baseline["verifier_digest"],
        "execution_identity": project_worker_identity(ctx),
    }
    if any(binding[key] != required for key, required in expected.items()):
        raise RunConflict(
            "Project verification differs from its frozen checks, exact candidate or qualified worker."
        )
    try:
        require_platform_renderers(
            PLATFORMS.intersection(workspace["factory_visual_paths"])
        )
        require_qualified_platform_evidence(workspace["factory_platforms"])
    except ValueError as exc:
        raise RunConflict(str(exc)) from None
    if value.get("state") != "passed":
        return
    proof = value.get("project_verification")
    if not isinstance(proof, dict) or not value["checks"]:
        raise RunConflict(
            "Passing project verification requires protected worker evidence."
        )
    receipt = value["checks"][0]["receipt"]
    if (
        receipt.get("project_verification_digest") != contract.digest(proof)
        or receipt["execution_identity"] != binding["execution_identity"]
        or proof["binding_digest"]
        != contract.digest({key: binding[key] for key in VERIFICATION_FIELDS})
        or [check["check_digest"] for check in proof["checks"]]
        != baseline["check_digests"]
    ):
        raise RunConflict(
            "Project verification did not exercise all frozen checks on the exact candidate."
        )
    behavior = [
        entry["behavior"] for entry in proof["checks"] if entry["behavior"] is not None
    ]
    if not behavior or any(
        len({case["stdout_sha256"] for case in entry["cases"]}) < 2
        for entry in behavior
    ):
        raise RunConflict(
            "Project verification requires observed behavioral cases with distinct results."
        )
    if any(
        not entry["counts"]["tests"]
        and (index in baseline["junit_checks"] or entry["counts"]["skipped"])
        for index, entry in enumerate(proof["checks"])
    ):
        raise RunConflict(
            "Project verification has no executed tests in a required suite."
        )
    if any(
        proof["checks"][index]["suite_subject_sha256"] is None
        for index in baseline["junit_checks"]
    ):
        raise RunConflict(
            "Project verification lacks negative controls for a frozen suite."
        )


def project_passes(run, workspace_id):
    return run.evidence.filter(
        kind="native_intent",
        payload__kind="validation",
        payload__data__workspace_id=workspace_id,
    ).order_by("pk")


def project_builder_result(run, independent, *, operation_id=None):
    from .native_services import validate_validation_binding

    prior, result = project_builder_evidence(run, independent, operation_id)
    contract.validate_intent(prior.payload)
    contract.validate_native_artifact("native_validation", result.payload)
    validate_validation_binding(run, result.payload)
    return result.payload


def project_builder_evidence(run, independent, operation_id):
    from viberr_runner.project_validation import same_candidate

    data = independent["data"]
    entries = project_passes(run, data["workspace_id"])
    if operation_id is not None:
        entries = entries.exclude(operation_id=operation_id)
    builder = list(entries[:2])
    if len(builder) != 1:
        raise RunConflict(
            "Independent project verification requires its one passing builder check."
        )
    prior = builder[0]
    result = run.evidence.filter(
        kind="native_validation", payload__intent_id=str(prior.operation_id)
    ).first()
    previous = prior.payload
    older, current = previous["data"].get("project_setup", {}), data["project_setup"]
    if (
        result is None
        or result.payload.get("state") != "passed"
        or result.payload.get("purpose") != "builder"
        or previous["data"].get("purpose") != "builder"
        or any(
            previous[key] != independent[key]
            for key in ("attempt", "context_id", "context_digest")
        )
        or previous["data"]["source_digest"] != data["source_digest"]
        or not older
        or not same_candidate(older, current)
    ):
        raise RunConflict(
            "Independent project verification requires the same exact passing builder candidate and obligations."
        )
    return prior, result


def validate_project_dispatch(run, value, ctx):
    from .native_services import all_intents

    data = value["data"]
    binding = data["project_setup"]
    latest = run.evidence.filter(kind="native_workspace").last()
    if latest is None or str(latest.operation_id) != data["workspace_id"]:
        raise RunConflict(
            "Project verification must inspect the latest exact candidate."
        )
    certificate = data["project_setup_certificate"]
    require_setup_profile(run, ctx, certificate)
    if certificate["started_at"] < latest.created_at.timestamp() - 5:
        raise RunConflict(
            "Project verification setup predates its inspected candidate."
        )
    registered = [
        entry.payload["data"]["project_setup"]
        for entry in all_intents(run)
        if entry.payload["kind"] == "validation"
        and "project_setup" in entry.payload["data"]
    ]
    operations = {
        identity
        for entry in all_intents(run)
        for identity in contract.intent_operations(entry.payload)
    }
    setup = project_baseline(run, ctx)["setup"]
    verification_id = data["operations"][0]["manifest"]["operation_id"]
    if (
        binding["setup_operation_id"]
        in operations | {verification_id, setup["manifest"]["operation_id"]}
        or binding["setup_receipt_digest"] == setup["receipt_digest"]
        or any(
            binding[key] == previous[key]
            for previous in registered
            for key in (
                "setup_operation_id",
                "setup_receipt_digest",
                "prior_receipts_digest",
            )
        )
        or any(
            verification_id == previous["setup_operation_id"] for previous in registered
        )
    ):
        raise RunConflict(
            "Each project verification pass requires its own fresh setup and acquisition receipts."
        )
    if data["purpose"] == "builder":
        if project_passes(run, data["workspace_id"]).exists():
            raise RunConflict(
                "Reconcile the registered project verification for this candidate."
            )
    else:
        builder = project_builder_result(run, value)
        if certificate["started_at"] < builder["checks"][0]["receipt"]["ended_at"]:
            raise RunConflict(
                "Independent verification must reconstruct setup after its builder check."
            )
