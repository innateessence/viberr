"""Owned factory dispatch authority extends, rather than replaces, native receipts."""

from .automatic_recovery import project_setup_claim
from .services import RunConflict
from viberr_runner import native_contract as contract
from viberr_runner.automatic import (
    AutomaticChecksError,
    automatic_project,
    validate_automatic_checks,
)
from viberr_runner.factory_contract import (
    PROJECT_SETUP_FAILURE,
    FactoryContractError,
    criteria,
    repair_limit,
    validate_role_intent,
)
from viberr_runner.factory_coverage import (
    FactoryCoverageError,
    require_review_operation_capacity,
    review_stage_progress,
    staged_plan,
    verify_review_coverage,
)
from viberr_runner.factory_delivery import factory_enabled
from viberr_runner.factory_routing import factory_role_stage
from viberr_runner.factory_visual import (
    PlatformRendererUnavailable,
    VisualEvidenceError,
    expected_visual_inputs,
    require_platform_renderers,
    require_project_web_proof,
    require_supported_visuals,
)
from viberr_runner.factory_roles import (
    retain_criteria,
    retain_requested_criteria,
    validate_context,
    validate_issue_intake,
)
from viberr_runner.native_sessions import NativeSession
from viberr_runner.platform_verification import (
    PLATFORM_VERIFICATION_VERSION,
    intake_platforms,
)


def intake_only(run):
    snapshot = run.configuration_snapshot
    return snapshot.get("issue_intake_required") is True and not factory_enabled(
        snapshot
    )


def settings(run, *, intake=False):
    selected = run.configuration_snapshot.get("effective", {}).get("factory", {})
    if selected.get("schema_version") != 1 or not (
        factory_enabled(run.configuration_snapshot) or intake and intake_only(run)
    ):
        raise RunConflict("Factory execution is not enabled in the frozen settings.")
    return selected


def context_binding(run, document):
    from viberr_runner.factory_routing import AGENT_ROLES

    from .task_routes import route

    configuration = settings(run, intake=True)
    snapshot = run.configuration_snapshot
    project_setup = project_setup_claim(snapshot)
    if "factory" not in document:
        raise RunConflict("Factory execution requires frozen role registrations.")
    validate_context(
        document["factory"],
        document["runtime_binding_digest"],
        configuration,
        intake_only=intake_only(run),
        project_setup=project_setup,
    )
    if not project_setup:
        return
    roles = document["factory"]["profiles"]
    required = {"intake", "build"} if intake_only(run) else AGENT_ROLES
    if not set(required) <= roles.keys():
        raise RunConflict(
            "Automatic setup requires every selected independent role to be qualified."
        )
    for role in required:
        stage = (
            factory_role_stage(role)
            if snapshot.get("fix_review_routing") is True
            else "implementation"
        )
        backend, _, _ = route(snapshot["effective"], stage)
        proof = roles[role]["qualification"]
        if proof["image_digest"] != document["validation_profile"]["image"] or any(
            proof["checks"].get(key) is not True
            for key in ("project_model_filesystem_v1", f"project_model_{backend}_v1")
        ):
            raise RunConflict(
                "The selected Automatic roles and providers are unqualified."
            )


def generation_binding(run, document, previous):
    from .publication_services import latest_workspace, provider, provider_checked
    from .native_services import (
        all_intents,
        native_policy,
        setup_corrections,
        workspace_fact,
    )

    generation = document.get("factory_generation")
    if generation is None:
        raise RunConflict(
            "Factory context refresh requires an explicit bounded base generation."
        )
    contract.validate_factory_generation(generation)
    if (
        generation["previous_context_id"] != str(previous.pk)
        or generation["previous_context_digest"] != previous.digest
    ):
        raise RunConflict("Factory generation must extend the current context.")
    workspace = workspace_fact(run, generation["previous_workspace_id"], previous)
    if workspace.pk != latest_workspace(run).pk:
        raise RunConflict("Factory generation must extend the current candidate.")
    plan = (
        run.plans.filter(pk=run.plan_reference, context=previous).first()
        if run.plan_reference
        else None
    )
    if plan is None:
        raise RunConflict(
            "Factory base refresh requires the current candidate specification."
        )
    candidate_binding(run, plan, workspace.payload)
    plan_binding(run, plan.document, previous)
    expected_attempt = workspace.payload["attempt"] + 1
    if generation["attempt"] != expected_attempt or expected_attempt + len(
        setup_corrections(run)
    ) > repair_limit(run.configuration_snapshot, native_policy(run).repair_limit):
        raise RunConflict(
            "Factory base refresh consumes the consecutive shared repair allowance."
        )
    if any(entry.payload["attempt"] >= expected_attempt for entry in all_intents(run)):
        raise RunConflict(
            "Factory base refresh cannot reuse an already spent repair attempt."
        )
    if (
        run.evidence.filter(kind="native_delivery").exists()
        or run.evidence.filter(kind="native_intent", payload__kind="delivery").exists()
    ):
        raise RunConflict("Published factory work requires an explicit new attempt.")
    identity = workspace.payload["workspace"]
    if (
        generation["old_base"] != identity["base_revision"]
        or generation["new_base"] != document["repository"]["base_revision"]
    ):
        raise RunConflict("Factory generation differs from its inspected old/new base.")
    for key in (
        "repository_id",
        "repository",
        "repository_url",
        "base_branch",
        "branch",
    ):
        if document["repository"][key] != previous.document["repository"][key]:
            raise RunConflict(
                "Factory base refresh must preserve the frozen repository identity."
            )
    if (
        document["factory"] != previous.document["factory"]
        or document["acceptance_criteria"] != previous.document["acceptance_criteria"]
    ):
        raise RunConflict(
            "Factory base refresh must preserve qualified roles and requested criteria."
        )
    current_base = provider_checked(lambda: provider(run).base_sha(identity))()
    if current_base != generation["new_base"]:
        raise RunConflict("Factory base refresh differs from the current remote base.")


def latest_artifact(run, ctx, role, *, round=None):
    artifacts = run.factory_artifacts.filter(context=ctx, role=role)
    if round is not None:
        artifacts = artifacts.filter(round=round)
    value = artifacts.order_by("sequence").last()
    if value is None:
        raise RunConflict(
            "Factory dispatch requires its prior immutable " + role + " artifact."
        )
    return value


def bind_automatic_intake(run, ctx, payload):
    from .project_setup_authority import bind_intake_baseline
    from .retained_selection import is_replay, retained_checks_digest

    proposal = payload.get("automatic_checks")
    if project_setup_claim(run.configuration_snapshot):
        return bind_intake_baseline(run, ctx, payload)
    if "project_setup" in payload:
        raise RunConflict("Project setup requires a versioned Automatic claim.")
    if not automatic_project(run.configuration_snapshot):
        if proposal is not None or "questions_about" in payload:
            raise RunConflict(
                "Automatic checks require the project's Automatic validation profile."
            )
        return None
    if payload.get("verdict") != "accept":
        return None
    try:
        validate_automatic_checks(proposal)
    except AutomaticChecksError as exc:
        raise RunConflict(str(exc)) from None
    if is_replay(run) and (
        run.configuration_snapshot.get("retained_checks_digest")
        != retained_checks_digest(
            run.pk, run.configuration_snapshot["retained_fix"], proposal
        )
    ):
        raise RunConflict(
            "Replay must preserve the original verified Automatic checks."
        )
    if run.configuration_snapshot.get("followup"):
        from viberr_runner.automatic import baseline_digest

        baseline = run.configuration_snapshot.get("automatic_followup_baseline")
        if (
            not isinstance(baseline, dict)
            or baseline.get("proposal") != proposal
            or baseline.get("digest") != baseline_digest(proposal)
        ):
            raise RunConflict(
                "Follow-up intake must keep the original verified Automatic checks."
            )
    generation = ctx.document.get("factory_generation")
    if generation:
        previous = run.contexts.get(pk=generation["previous_context_id"])
        prior_intake = latest_artifact(run, previous, "intake").document["payload"]
        if proposal != prior_intake.get("automatic_checks"):
            raise RunConflict(
                "A base refresh cannot change the frozen Automatic checks."
            )
    return proposal


def automatic_baseline(run, ctx):
    intake = latest_artifact(run, ctx, "intake").document["payload"]
    proposal = bind_automatic_intake(run, ctx, intake)
    if proposal is None:
        raise RunConflict("Implementation requires accepted Automatic checks.")
    return proposal


def require_intake_renderer(run, intake):
    if (
        run.configuration_snapshot.get("factory_platform_verification_version")
        != PLATFORM_VERIFICATION_VERSION
    ):
        return
    try:
        require_platform_renderers(intake_platforms(intake))
    except PlatformRendererUnavailable as exc:
        raise RunConflict(str(exc)) from None


def candidate_binding(run, plan, workspace):
    from .native_services import saved

    if "factory_paths" not in workspace:
        raise RunConflict(
            "Factory candidate requires its trusted changed-path inventory."
        )
    contract.validate_factory_paths(workspace["factory_paths"])
    intent = saved(run, workspace["agent_intent_id"], "native_intent").payload
    descriptor = intent["data"].get("factory", {})
    expected = {
        "specification_id": str(plan.pk),
        "specification_digest": plan.digest,
        "source_digest": workspace["source_digest"],
        "tree_sha": workspace["workspace"]["tree_sha"],
        "base_sha": workspace["workspace"]["base_revision"],
        "head_sha": workspace["workspace"]["commit_sha"],
    }
    if (
        descriptor.get("role") != "build"
        or descriptor.get("round") != workspace["attempt"] + 1
        or any(
            descriptor.get(key) != expected[key]
            for key in ("specification_id", "specification_digest")
        )
    ):
        raise RunConflict(
            "Factory candidate differs from its original builder specification."
        )
    return expected


def require_artifact_binding(entries, expected):
    if any(
        any(entry.document.get(key) != value for key, value in expected.items())
        for entry in entries
    ):
        raise RunConflict(
            "Factory prerequisite belongs to another specification or candidate."
        )


def required_visual_artifact(run, ctx, routing, expected, round):
    payload = routing.document["payload"]
    try:
        required = require_supported_visuals(payload)
        require_project_web_proof(run.configuration_snapshot, payload)
    except VisualEvidenceError as exc:
        raise RunConflict(str(exc)) from None
    if required and "visual_requirements" in payload:
        visual = latest_artifact(run, ctx, "visual", round=round)
        require_artifact_binding([visual], expected)
        return visual
    return None


def artifact_record(entry):
    if entry is None:
        return None
    return {"id": str(entry.pk), "digest": entry.digest, "document": entry.document}


def review_evidence(run):
    return list(
        run.evidence.filter(kind__in=("native_agent", "native_intent"))
        .order_by("pk")
        .values("operation_id", "kind", "payload")
    )


def review_coverage_required(run):
    return run.configuration_snapshot.get("factory_review_coverage_version") == 1


def review_criterion_ids(run, ctx, binding):
    plan = run.plans.filter(
        pk=binding["specification_id"],
        digest=binding["specification_digest"],
        context=ctx,
    ).first()
    if plan is None:
        raise RunConflict("Factory review requires its owned specification plan.")
    specification = run.factory_artifacts.filter(
        pk=plan.document["factory_specification_id"],
        digest=plan.document["factory_specification_digest"],
        context=ctx,
        role="specification",
    ).first()
    if specification is None:
        raise RunConflict(
            "Factory review requires its immutable specification artifact."
        )
    return criteria(specification.document["payload"]["criteria"])


def bind_reviewer_stage(run, ctx, descriptor, workspace, *, routing, checks, visual):
    from .native_services import all_intents

    planned = staged_plan(
        workspace.payload, coverage_required=review_coverage_required(run)
    )
    stage = descriptor.get("review_stage")
    if bool(planned) != bool(stage):
        raise RunConflict(
            "Factory review dispatch must follow its frozen workspace plan."
        )
    if not planned:
        return
    binding = {**routing.document, "role": descriptor["role"]}
    try:
        require_review_operation_capacity(
            [entry.payload for entry in all_intents(run)],
            binding,
            planned,
            routing.document["payload"]["required_reviewers"],
        )
        _, expected, _ = review_stage_progress(
            binding,
            workspace=workspace.payload,
            workspace_id=workspace.operation_id,
            routing=artifact_record(routing),
            checks=artifact_record(checks),
            visual=artifact_record(visual),
            evidence=review_evidence(run),
            criterion_ids=review_criterion_ids(run, ctx, binding),
        )
    except FactoryCoverageError as exc:
        raise RunConflict(str(exc)) from None
    if stage != expected:
        raise RunConflict("Factory review dispatch must use its next planned stage.")


def verified_reviewer(run, ctx, document, workspace):
    round = document["round"]
    routing = latest_artifact(run, ctx, "routing", round=round)
    checks = latest_artifact(run, ctx, "checks", round=round)
    expected = {
        key: document[key]
        for key in (
            "specification_id",
            "specification_digest",
            "source_digest",
            "tree_sha",
            "base_sha",
            "head_sha",
        )
    }
    require_artifact_binding([routing, checks], expected)
    visual = required_visual_artifact(run, ctx, routing, expected, round)
    required = routing.document["payload"]["required_reviewers"]
    if (
        document["role"] not in required
        or checks.document["payload"]["state"] != "passed"
    ):
        raise RunConflict(
            "Factory review requires current passing checks and its routed role."
        )
    if (
        project_setup_claim(run.configuration_snapshot)
        and routing.document["payload"].get("confirm_no_visual_impact") is True
        and document["role"] == "reviewer-ui"
        and document["payload"]["verdict"] == "pass"
        and document["payload"].get("visual_impact") != "none"
    ):
        raise RunConflict(
            "The UI reviewer must confirm no visual impact on the exact candidate."
        )
    planned = review_coverage_required(run)
    try:
        return verify_review_coverage(
            document,
            workspace=workspace.payload,
            workspace_id=workspace.operation_id,
            routing=artifact_record(routing),
            checks=artifact_record(checks),
            visual=artifact_record(visual),
            evidence=review_evidence(run),
            criterion_ids=(
                review_criterion_ids(run, ctx, document)
                if planned or "review_plan" in workspace.payload
                else None
            ),
            coverage_required=planned,
        )
    except (
        FactoryContractError,
        FactoryCoverageError,
        VisualEvidenceError,
        contract.NativeContractError,
    ) as exc:
        raise RunConflict(str(exc)) from None


def repair_trigger(run, ctx, expected, round, workspace):
    checks = latest_artifact(run, ctx, "checks", round=round)
    entries = [checks]
    if checks.document["payload"]["state"] == "passed":
        routing = latest_artifact(run, ctx, "routing", round=round)
        visual = required_visual_artifact(run, ctx, routing, expected, round)
        if visual is not None:
            entries.append(visual)
        reviews = [
            latest_artifact(run, ctx, role, round=round)
            for role in routing.document["payload"]["required_reviewers"]
        ]
        for entry in reviews:
            verified_reviewer(run, ctx, entry.document, workspace)
        entries.extend([routing, *reviews])
        verdicts = [entry.document["payload"]["verdict"] for entry in reviews]
        if "changes" not in verdicts or not set(verdicts) <= {"pass", "changes"}:
            raise RunConflict(
                "Factory repair requires completed reviews requesting changes."
            )
    elif checks.document["payload"]["state"] != "failed":
        raise RunConflict(
            "Factory repair requires actual failed checks or requested changes."
        )
    require_artifact_binding(entries, expected)


def retain_generation_criteria(run, ctx, payload):
    generation = ctx.document.get("factory_generation")
    if generation is None:
        return
    previous = run.contexts.get(pk=generation["previous_context_id"])
    specification = latest_artifact(run, previous, "specification")
    retain_criteria(specification.document["payload"], payload)


def plan_binding(run, document, ctx):
    settings(run)
    specification = latest_artifact(run, ctx, "specification")
    intake = latest_artifact(run, ctx, "intake")
    payload = specification.document["payload"]
    if intake.document["payload"].get("verdict") != "accept":
        raise RunConflict(
            "Only accepted intake can produce an implementation specification."
        )
    require_intake_renderer(run, intake.document["payload"])
    bind_automatic_intake(run, ctx, intake.document["payload"])
    retain_requested_criteria(ctx.document, intake.document["payload"])
    retain_criteria(intake.document["payload"], payload)
    retain_generation_criteria(run, ctx, payload)
    expected = [
        value if isinstance(value, str) else value.get("description", value.get("text"))
        for value in payload["criteria"]
    ]
    if (
        document["acceptance_criteria"] != expected
        or document.get("factory_specification_id") != str(specification.pk)
        or document.get("factory_specification_digest") != specification.digest
        or document["approach"]
        != payload["scope"] + "\n\n" + "\n".join(payload["verification"])
        or document["problem"] != ctx.document["source"]["title"]
    ):
        raise RunConflict(
            "Native factory plan differs from its actual saved specification."
        )


def intake_plan_binding(run, document, ctx):
    intake = latest_artifact(run, ctx, "intake", round=1).document["payload"]
    if intake["verdict"] != "accept":
        raise RunConflict("Native implementation requires accepted issue intake.")
    bind_automatic_intake(run, ctx, intake)
    if document != validate_issue_intake(
        {"id": str(ctx.pk), "digest": ctx.digest, "document": ctx.document},
        intake,
        intake_only=True,
    ):
        raise RunConflict(
            "Native plan must retain the accepted intake scope and criteria."
        )


def bind_setup_correction(run, value, ctx, policy, session, prior_intakes):
    from viberr_executor.contracts import Limits, Manifest
    from viberr_runner.project_setup import project_setup_receipt_profile

    from .native_services import deadline_and_limits, saved, setup_corrections

    descriptor = value["data"]["factory"]
    correction = descriptor["setup_correction"]
    snapshot = run.configuration_snapshot
    if (
        not project_setup_claim(snapshot)
        or correction["reason"] != PROJECT_SETUP_FAILURE
    ):
        raise RunConflict(
            "The project setup contract cannot use a legacy setup correction."
        )
    if (
        not automatic_project(snapshot)
        or any(key in snapshot for key in ("followup", "retained_fix"))
        or ctx.document.get("factory_generation")
        or value["attempt"] != 0
        or repair_limit(snapshot, policy.repair_limit) < 1
        or setup_corrections(run)
        or len(prior_intakes) != 1
        or run.factory_artifacts.filter(context=ctx, role="intake").exists()
        or run.plan_reference
    ):
        raise RunConflict("Automatic intake has no available setup correction.")
    original = prior_intakes[0]
    session_before = original.payload["data"]["session"]
    result = saved(run, correction["original_result_id"], "native_agent").payload
    receipt = result["receipt"]
    failed = correction["proof"]
    manifest = failed["manifest"]
    limits = Limits.parse(session.manifest["limits"])
    failed_profile = project_setup_receipt_profile(failed)
    if failed_profile.image != session.image_digest or failed_profile.limits != limits:
        raise RunConflict(
            "The project setup failure differs from its qualified worker profile."
        )
    binding = failed["result"]["project_setup_binding"]
    if result.get("project_setup_digest") != binding["request_digest"]:
        raise RunConflict(
            "The project setup failure differs from the original accepted request."
        )
    Manifest.parse(manifest, failed_profile)
    deadline_and_limits(
        run, manifest, failed_profile.limits.__dict__, stage="validation"
    )
    if (
        result["intent_id"] != str(original.operation_id)
        or result["successful"] is not True
        or receipt["export_digest"] != ctx.document["source_digest"]
        or session.execution_identity != session_before["execution_identity"]
        or failed["result"]["execution_identity"] != session.execution_identity
        or failed["result"]["started_at"] < receipt["ended_at"]
        or manifest["run_id"] != str(run.pk)
        or manifest["source_digest"] != ctx.document["source_digest"]
        or not set(manifest["network_hosts"]) <= set(policy.network_hosts)
        or binding["policy_digest"] != ctx.document["policy_digest"]
        or correction["operation_id"] == session.manifest["operation_id"]
        or contract.timestamp(session.manifest["deadline"])
        > min(
            contract.timestamp(session_before["manifest"]["deadline"]),
            contract.timestamp(correction["deadline"]),
        )
    ):
        raise RunConflict(
            "Automatic setup correction differs from the original completed intake."
        )


def dispatch_binding(run, value, ctx, policy):
    from .native_services import (
        all_intents,
        deadline_and_limits,
        selected_account,
        workspace_fact,
    )
    from viberr_runner.native_conformance import validate_role_binding

    descriptor = validate_role_intent(value["data"]["factory"])
    if "specification_id" not in descriptor:
        raise RunConflict(
            "New factory dispatch requires its frozen specification binding."
        )
    role, round = descriptor["role"], descriptor["round"]
    configuration = settings(run, intake=role == "intake")
    if round != value["attempt"] + 1:
        raise RunConflict("Factory round differs from its shared repair attempt.")
    context_binding(run, ctx.document)
    selected = configuration.get("roles", {}).get(role)
    if not isinstance(selected, dict) or not selected.get("model"):
        raise RunConflict("Factory role has no frozen model selection.")
    session = NativeSession.from_data(value["data"]["session"])
    stage = (
        factory_role_stage(role)
        if run.configuration_snapshot.get("fix_review_routing") is True
        else "implementation"
    )
    account = {**selected_account(run, stage), "model": selected["model"]}
    entry = ctx.document["factory"]["profiles"].get(role)
    if entry is None:
        raise RunConflict("Factory role was not registered in this context.")
    validate_role_binding(
        entry,
        role,
        runtime_binding_digest=ctx.document["runtime_binding_digest"],
        execution_identity=session.execution_identity,
    )
    if project_setup_claim(run.configuration_snapshot) and any(
        entry["qualification"]["checks"].get(key) is not True
        for key in (
            "project_model_filesystem_v1",
            f"project_model_{account['backend']}_v1",
        )
    ):
        raise RunConflict("The selected Automatic role and provider are unqualified.")
    if (
        session.account != account
        or session.adapter != account["backend"]
        or session.manifest["run_id"] != str(run.pk)
        or session.runtime_binding_digest != ctx.document["runtime_binding_digest"]
        or session.manifest["profile_id"] != entry["profile_id"]
        or session.manifest["profile_digest"] != entry["profile_digest"]
        or session.image_digest != entry["qualification"]["image_digest"]
        or descriptor["input_digest"] != session.manifest["context_digest"]
    ):
        raise RunConflict(
            "Factory session differs from its frozen role/account/worker binding."
        )
    reference = next(
        item
        for item in run.configuration_snapshot["credential_references"]
        if item["id"] == account["credential_id"]
    )
    if session.auth_kind != reference["kind"] or not set(
        session.manifest["network_hosts"]
    ) <= set(policy.network_hosts):
        raise RunConflict("Factory role authentication or network differs from policy.")
    review_stage = descriptor.get("review_stage")
    if review_stage is None:
        prior = [
            previous
            for previous in all_intents(run)
            if previous.payload["context_id"] == str(ctx.pk)
            and previous.payload["data"].get("factory", {}).get("role") == role
            and previous.payload["data"]["factory"]["round"] == round
        ]
        if "setup_correction" in descriptor:
            bind_setup_correction(run, value, ctx, policy, session, prior)
        elif prior:
            raise RunConflict(
                "Reconcile the original factory role operation; do not replace it."
            )
    expected_source = ctx.document["source_digest"]
    visual_inputs = None
    generation_attempt = ctx.document.get("factory_generation", {}).get("attempt", 0)
    if value["attempt"] < generation_attempt:
        raise RunConflict("Factory role precedes its current base generation.")
    if role in {"intake", "specification"}:
        if (
            descriptor["specification_id"] is not None
            or descriptor["specification_digest"]
        ):
            raise RunConflict(
                "Intake/specification bootstrap must not claim an existing specification."
            )
        if (
            value["attempt"] != generation_attempt
            or value["data"]["workspace_id"] is not None
        ):
            raise RunConflict(
                "Intake/specification inspect only the frozen initial source."
            )
        if role == "specification":
            intake = latest_artifact(run, ctx, "intake", round=round)
            if intake.document["payload"].get("verdict") != "accept":
                raise RunConflict("Specification requires accepted intake.")
            require_intake_renderer(run, intake.document["payload"])
            bind_automatic_intake(run, ctx, intake.document["payload"])
            retain_generation_criteria(run, ctx, intake.document["payload"])
    else:
        plan = (
            run.plans.filter(pk=run.plan_reference, context=ctx).first()
            if run.plan_reference
            else None
        )
        if plan is None:
            raise RunConflict(
                "Save the actual factory specification before building or reviewing."
            )
        if (
            descriptor["specification_id"] != str(plan.pk)
            or descriptor["specification_digest"] != plan.digest
        ):
            raise RunConflict(
                "Factory dispatch differs from the current specification."
            )
        plan_binding(run, plan.document, ctx)
        workspace_id = value["data"]["workspace_id"]
        if role == "build" and value["attempt"] == generation_attempt:
            if workspace_id is not None:
                raise RunConflict(
                    "Initial factory build starts from the inspected base."
                )
        else:
            from .publication_services import latest_workspace

            workspace_entry = workspace_fact(run, workspace_id, ctx)
            workspace = workspace_entry.payload
            if (
                role.startswith("reviewer-") or review_coverage_required(run)
            ) and workspace_entry != latest_workspace(run):
                raise RunConflict(
                    "Factory role requires the latest inspected candidate."
                )
            expected_attempt = (
                value["attempt"] - 1 if role == "build" else value["attempt"]
            )
            if workspace["attempt"] != expected_attempt:
                raise RunConflict("Factory role source belongs to a different round.")
            expected_source = workspace["source_digest"]
            expected_candidate = candidate_binding(run, plan, workspace)
            if role == "build":
                repair_trigger(run, ctx, expected_candidate, round - 1, workspace_entry)
        if role.startswith("reviewer-") or role == "decision":
            routing = latest_artifact(run, ctx, "routing", round=round)
            checks = latest_artifact(run, ctx, "checks", round=round)
            if checks.document["payload"].get("state") != "passed":
                raise RunConflict("Review requires actual passing independent checks.")
            require_artifact_binding([routing, checks], expected_candidate)
            visual = required_visual_artifact(
                run, ctx, routing, expected_candidate, round
            )
            if visual is not None:
                visual_inputs = expected_visual_inputs(role, visual.document["payload"])
            required = routing.document["payload"]["required_reviewers"]
            if role.startswith("reviewer-") and role not in required:
                raise RunConflict("Factory reviewer is not in the trusted routed set.")
            if role.startswith("reviewer-"):
                bind_reviewer_stage(
                    run,
                    ctx,
                    descriptor,
                    workspace_entry,
                    routing=routing,
                    checks=checks,
                    visual=visual,
                )
            if role == "decision":
                for reviewer in required:
                    artifact = latest_artifact(run, ctx, reviewer, round=round)
                    require_artifact_binding([artifact], expected_candidate)
                    verified_reviewer(run, ctx, artifact.document, workspace_entry)
                    if artifact.document["payload"].get("verdict") != "pass":
                        raise RunConflict(
                            "Decision requires every current required review to pass."
                        )
    if session.manifest.get("visual_inputs_digest") != visual_inputs:
        raise RunConflict(
            "Factory visual reviewer dispatch differs from the exact required capture inputs."
        )
    if session.manifest["source_digest"] != expected_source:
        raise RunConflict("Factory role source differs from its inspected candidate.")
    ceiling = {
        "cpu": policy.cpu_limit,
        "memory_mb": policy.memory_mb,
        "pids": policy.pids_limit,
        "workspace_mb": policy.workspace_mb,
    }
    deadline_and_limits(run, session.manifest, ceiling, stage="implementation")


def terminal_outcome(run, outcome):
    if outcome not in {"needs_info", "rejected"}:
        return
    settings(run, intake=True)
    expected = "needs_info" if outcome == "needs_info" else "reject"
    intake = (
        run.factory_artifacts.filter(role="intake", context_id=run.context_reference)
        .order_by("sequence")
        .last()
    )
    if intake is None or intake.document["payload"].get("verdict") != expected:
        raise RunConflict("Factory terminal reason requires its actual intake verdict.")
    if intake.document["payload"].get("questions_about") == "automatic_checks":
        raise RunConflict("Ambiguous Automatic checks require a Needs input outcome.")
    if run.evidence.filter(kind="native_delivery").exists():
        raise RunConflict("Delivered work cannot be reported as unresolved intake.")
