"""Import the committed candidate, bind validation evidence, and prepare bounded repairs."""

from datetime import datetime, timezone
import json
from uuid import uuid4

from .native_lifecycle import NativeFailure
from .native_workspace import (
    artifact_file,
    commit_candidate,
    import_files,
    save_review_manifest,
)
from .platform_verification import (
    PLATFORM_VERIFICATION_VERSION,
    PlatformVerificationError,
    changed_platforms,
)
from .recovery import ReconciliationRequired


def platform_facts(checkout, base_sha, source, paths, configuration):
    from viberr_executor.artifacts import unpack

    from .factory_routing import add_platform_path_rules, content_visual_kinds
    from .native_validation import CandidateSource

    before = unpack(CandidateSource.from_git(checkout, base_sha).archive)
    after = unpack(source.archive)
    visual_paths = content_visual_kinds(paths, before, after)
    add_platform_path_rules(visual_paths, paths, configuration)
    return {
        "factory_visual_paths": visual_paths,
        "factory_platforms": changed_platforms(paths, before, after),
    }


def import_candidate(host):
    from .native_contract import canonical, workspace_record
    from .native_validation import CandidateSource, candidate_dependency_digest

    workspace = host.workspace()
    data = host.native["agent"]
    operation = data["request"]["operation_id"]
    original = artifact_file(workspace, operation, "input.tar").read_bytes()
    result = artifact_file(workspace, operation, "output.tar").read_bytes()
    inventory = json.loads(
        artifact_file(workspace, operation, "result.json").read_bytes()
    )
    followup = host.followup
    context = host.native["context"]["document"]
    if "retained_fix" in host.snapshot:
        from viberr_executor.artifacts import result_manifest

        from .retained_candidate import require_restored_candidate

        retained = host.retained_candidate
        source = require_restored_candidate(workspace, retained)
        commit = source.commit_sha
        if (
            context["source_digest"] != retained.source_digest
            or context["repository"]["base_revision"] != retained.base_sha
            or context["repository"]["base_tree_sha"] != retained.base_tree_sha
            or data["request"]["source_commit"] != commit
            or data["request"]["source_digest"] != retained.source_digest
            or data["execution"]["input_source_digest"] != retained.source_digest
            or data["export_digest"] != retained.source_digest
            or original != source.archive
            or result != original
            or inventory != result_manifest(original, original)
        ):
            raise NativeFailure(
                "Retained build attestation differs from the original tested candidate."
            )
    else:
        if not data.get("imported"):
            import_files(
                workspace,
                original,
                result,
                inventory,
                operation,
                host.journal,
                host.state,
            )
            data["imported"] = True
            host.save()
        commit = commit_candidate(
            workspace,
            base_tree=context["repository"]["base_tree_sha"],
            operation_id=operation,
            journal=host.journal,
            state=host.state,
            source=result,
            expected_parent=followup["workspace"]["commit_sha"] if followup else None,
        )
        source = CandidateSource.from_git(workspace.checkout, commit)
    if source.archive != result:
        raise NativeFailure(
            "Committed candidate differs from the verified source export."
        )
    requirements_digest = candidate_dependency_digest(source, host.selected_profile)
    repository = host.native["repository"]
    frozen_repository = host.native["context"]["document"]["repository"]
    identity = {
        "repository_id": repository["repository_id"],
        "repository": repository["repository_url"]
        .removeprefix("https://github.com/")
        .removesuffix(".git"),
        "branch": workspace.branch_name,
        "base_branch": workspace.resolved_base_branch,
        "base_revision": host.native.get("publication_base", workspace.base_revision),
        "tree_sha": source.tree_sha,
        "commit_sha": commit,
        **({"fork": frozen_repository["fork"]} if "fork" in frozen_repository else {}),
    }
    additional_facts = {}
    if host.factory_enabled:
        from .factory_reviews import collect_factory_paths, collect_visual_paths
        from .review_batches import (
            MAX_REVIEW_MANIFEST_BYTES,
            REVIEW_COVERAGE_VERSION,
            ReviewBatchError,
            plan_review,
            review_plan_summary,
        )

        if (
            host.snapshot.get("factory_review_coverage_version")
            == REVIEW_COVERAGE_VERSION
        ):
            try:
                review = plan_review(
                    workspace.checkout,
                    identity["base_revision"],
                    source.commit_sha,
                    tree_sha=source.tree_sha,
                )
            except ReviewBatchError as exc:
                raise NativeFailure(str(exc)) from None
            additional_facts["factory_paths"] = list(review.paths)
            additional_facts["review_plan"] = review_plan_summary(review.manifest)
            try:
                save_review_manifest(
                    workspace,
                    data["intent_id"],
                    canonical(review.manifest),
                    MAX_REVIEW_MANIFEST_BYTES,
                )
            except OSError:
                raise NativeFailure(
                    "Required factory review manifest cannot be saved safely."
                ) from None
        else:
            additional_facts["factory_paths"] = collect_factory_paths(
                workspace.checkout, identity["base_revision"], source.commit_sha
            )
        if host.snapshot.get("factory_review_evidence_version") == 2:
            platform_aware = (
                host.snapshot.get("factory_platform_verification_version")
                == PLATFORM_VERIFICATION_VERSION
            )
            inventory = (
                workspace.checkout,
                identity["base_revision"],
                source,
                additional_facts["factory_paths"],
            )
            if platform_aware:
                additional_facts.update(
                    platform_facts(*inventory, host.snapshot["effective"]["factory"])
                )
            else:
                additional_facts["factory_visual_paths"] = collect_visual_paths(
                    *inventory,
                    platform_aware=False,
                )
    if host.selected_profile.is_automatic and not followup:
        from .automatic import (
            AutomaticChecksError,
            MissingAutomaticVerificationInputs,
            candidate_plan,
        )

        try:
            plan, baseline = candidate_plan(host, source, candidate_feedback=True)
        except MissingAutomaticVerificationInputs as exc:
            additional_facts["missing_automatic_inputs"] = exc.paths
        except AutomaticChecksError:
            # Other resolution blockers are reported by the validation stage.
            pass
        else:
            host.native.setdefault("validation", {}).update(
                automatic_plan=plan, automatic_baseline=baseline
            )
    payload = workspace_record(
        context_id=host.native["context"]["id"],
        context_digest=host.native["context"]["digest"],
        attempt=host.native["attempt"],
        agent_intent_id=data["intent_id"],
        workspace=identity,
        source_digest=source.digest,
        export_digest=data["export_digest"],
        requirements_digest=requirements_digest,
        **additional_facts,
    )
    host.native["workspace_id"] = host.artifact(
        "native_workspace", payload, f"workspace:{operation}"
    )
    host.native["candidate"] = payload
    host.native["phase"] = "validation"
    if host.factory_enabled:
        from .factory_lifecycle import FactoryLifecycle
        from .factory_reviews import FactoryReviewLoop

        FactoryReviewLoop(FactoryLifecycle(host)).candidate_imported(source)
    host.save()
    return "continue"


def validate_candidate(host):
    from .native_contract import (
        dependency_intent,
        validation_intent,
        validation_result,
    )
    from .native_validation import CandidateSource
    from viberr_executor.validation_profile import (
        ValidationProfile,
        validate_dependency_provenance,
    )

    workspace = host.workspace()
    candidate = host.native["candidate"]
    source = CandidateSource.from_git(
        workspace.checkout, candidate["workspace"]["commit_sha"]
    )
    if source.digest != candidate["source_digest"]:
        raise NativeFailure("Committed validation source changed.")
    if "retained_fix" in host.snapshot:
        from .retained_candidate import require_restored_candidate

        retained = host.retained_candidate
        if (
            candidate["workspace"]["base_revision"] != retained.base_sha
            or candidate["workspace"]["tree_sha"] != retained.tree_sha
        ):
            raise NativeFailure(
                "Validation binding differs from the retained candidate."
            )
        require_restored_candidate(workspace, retained, source=source)
    data = host.native.setdefault("validation", {})
    parent = host.selected_profile
    if "factory_platforms" in candidate:
        from .automatic import AutomaticChecksError
        from .factory_reviews import collect_factory_paths
        from .factory_visual import (
            PlatformRendererUnavailable,
            require_workspace_platform_verification,
        )

        if "session" not in data:
            base = candidate["workspace"]["base_revision"]
            paths = collect_factory_paths(workspace.checkout, base, source.commit_sha)
            inspected = platform_facts(
                workspace.checkout,
                base,
                source,
                paths,
                host.snapshot["effective"]["factory"],
            )
            if paths != candidate["factory_paths"] or any(
                candidate[key] != value for key, value in inspected.items()
            ):
                raise NativeFailure(
                    "Platform verification differs from the inspected candidate."
                )
        try:
            require_workspace_platform_verification(
                candidate, host.automatic_checks if parent.is_automatic else None
            )
        except (PlatformRendererUnavailable, PlatformVerificationError) as exc:
            if not parent.is_automatic:
                raise NativeFailure(str(exc)) from None
            outcome = (
                "waiting"
                if isinstance(exc, PlatformRendererUnavailable)
                else "needs_input"
            )
            raise AutomaticChecksError(str(exc), outcome=outcome) from None
    checkpoint = host.native.get("builder_validation")
    purpose = None
    if parent.is_automatic:
        from .workspaces import git

        if git(["rev-parse", "HEAD"], workspace.checkout) != source.commit_sha:
            raise NativeFailure("The Automatic candidate changed after import.")
        if candidate.get("missing_automatic_inputs"):
            return repair_missing_automatic_inputs(host, source, candidate)
        purpose = "independent" if checkpoint or host.followup else "builder"
    selected = parent
    provenance = None
    cached = (
        host.native.get("dependency_provenance")
        if parent.requires_dependencies
        else None
    )
    if cached and cached["requirements_digest"] == candidate["requirements_digest"]:
        selected = ValidationProfile.parse(host.native["dependency_profile"])
        provenance = validate_dependency_provenance(
            cached, selected, parent=parent, run_id=host.run_id
        )
    elif candidate["requirements_digest"] != parent.dependency_digest:
        if not parent.requires_dependencies:
            raise NativeFailure(
                "Candidate dependency binding differs from the frozen validation recipe."
            )
        build = host.native.setdefault("dependency", {})
        if not build.get("build_id"):
            build["build_id"] = str(uuid4())
            host.save()
        if not build.get("request"):
            host.resources.reserve(host.run_id, build["build_id"], build=True)
            build["request"] = host.builder.prepare(
                run_id=host.run_id,
                build_id=build["build_id"],
                source=source,
                profile=parent,
                policy=host.policy,
                deadline=host.stage_deadline("validation_timeout_seconds"),
            )
            host.resources.build(host.run_id, build["request"])
            host.save()
        request = build["request"]
        payload = dependency_intent(
            **host.context_binding(),
            request=request,
            workspace_id=host.native["workspace_id"],
        )
        build["intent_id"] = host.intent(
            payload, f"dependency-intent:{request['build_id']}"
        )
        observed = host.builder.status(request)
        if observed["state"] == "prepared":
            if not host.checkpoint(force_source=True):
                return "wait"
            host.resources.dispatch(host.run_id, request["build_id"], build=True)
            host.builder.start(request)
            return "running"
        if observed["state"] not in {"ready", "failed", "canceled", "unknown"}:
            host.status(
                "validation",
                detail="Building and qualifying the isolated candidate dependencies.",
                validation_status="running",
            )
            return "running"
        if observed["state"] == "unknown":
            raise ReconciliationRequired(
                "Candidate image assembly is unknown; retain the build identity."
            )
        if observed["state"] != "ready":
            raise NativeFailure("Isolated candidate dependency build failed.")
        selected = ValidationProfile.parse(observed["profile"])
        provenance = validate_dependency_provenance(
            observed["provenance"],
            selected,
            parent=parent,
            run_id=host.run_id,
        )
        host.native.update(
            dependency_profile=selected.data(), dependency_provenance=provenance
        )
        host.save()
    if not data.get("session"):
        deadline = host.stage_deadline("validation_timeout_seconds")
        options = {}
        if selected.is_automatic:
            from .automatic import (
                AutomaticChecksError,
                GradleResolutionRequired,
                candidate_plan,
                uses_bound_resolution,
            )

            if datetime.fromisoformat(deadline) <= datetime.now(timezone.utc):
                return host.automatic_block(
                    AutomaticChecksError(
                        "The Automatic validation stage allowance has expired.",
                        outcome="waiting",
                    )
                )
            if "automatic_plan" not in data:
                try:
                    plan, baseline = candidate_plan(host, source)
                except GradleResolutionRequired:
                    from .automatic_setup import prepare_candidate_jvm

                    try:
                        refreshed = prepare_candidate_jvm(
                            host,
                            data.setdefault("jvm_preparation", {}),
                            source,
                            deadline,
                        )
                    except AutomaticChecksError as exc:
                        return host.automatic_block(exc)
                    if refreshed is None:
                        return None
                    plan, baseline = refreshed
                except AutomaticChecksError as exc:
                    return host.automatic_block(exc)
                data.update(automatic_plan=plan, automatic_baseline=baseline)
                host.save()
            options = {
                key: data[key] for key in ("automatic_plan", "automatic_baseline")
            }
            proposal = host.automatic_checks
            if proposal is not None and uses_bound_resolution(proposal):
                tools = proposal["packages"]
                if data["automatic_plan"]["packages"][: len(tools)] != tools:
                    return host.automatic_block(
                        AutomaticChecksError(
                            "The candidate plan differs from the verified tool pins.",
                            "waiting",
                        )
                    )
                options["scoped_tool_count"] = len(tools)
            options["purpose"] = purpose
            if purpose == "independent" and host.snapshot.get("build_outputs"):
                options["build_outputs"] = host.snapshot["build_outputs"]
        if not data.get("attempt_id"):
            data["attempt_id"] = str(uuid4())
            host.save()
        from uuid import UUID, uuid5

        for check_id in selected.check_ids:
            operation = str(uuid5(UUID(data["attempt_id"]), check_id))
            host.resources.reserve(host.run_id, operation)
        data["session"] = host.validator.prepare(
            run_id=host.run_id,
            attempt_id=data["attempt_id"],
            source=source,
            profile=selected,
            policy=host.policy,
            deadline=deadline,
            **options,
        )
        for entry in data["session"]["operations"]:
            host.resources.operation(host.run_id, entry["manifest"], kind="validation")
        for key in options:
            data.pop(key, None)
        host.save()
    session = data["session"]
    if session["profile_digest"] != selected.digest:
        raise NativeFailure("Saved validation session differs from the frozen recipe.")
    if (
        session["tree_sha"] != source.tree_sha
        or session["source_digest"] != source.digest
        or selected.is_automatic
        and session["automatic"]["commit_sha"] != source.commit_sha
    ):
        raise NativeFailure(
            "Saved validation session belongs to another committed candidate."
        )
    if session.get("purpose") != purpose:
        raise NativeFailure("Saved Automatic validation purpose changed.")
    if checkpoint and (
        checkpoint["workspace_id"] != host.native["workspace_id"]
        or checkpoint["source_digest"] != source.digest
        or checkpoint["automatic"] != session.get("automatic")
        or checkpoint["attempt_id"] == session["attempt_id"]
    ):
        raise NativeFailure(
            "Independent checks differ from the verified builder checkpoint."
        )
    payload = validation_intent(
        **host.context_binding(),
        session=session,
        workspace_id=host.native["workspace_id"],
        provenance=provenance,
    )
    data["intent_id"] = host.intent(
        payload, f"validation-intent:{session['attempt_id']}"
    )
    observed = host.validator.status(session)
    if (
        selected.is_automatic
        and observed["state"] == "not-started"
        and datetime.fromisoformat(session["operations"][0]["manifest"]["deadline"])
        <= datetime.now(timezone.utc)
    ):
        observed.update(
            state="waiting",
            automatic_blocker="The Automatic validation stage allowance expired before the next check could start.",
        )
    if observed["state"] == "not-started":
        if not host.checkpoint(force_source=True):
            return "wait"
        host.resources.dispatch(host.run_id, observed["operation"]["operation_id"])
        host.validator.start(session)
        host.status(
            "validation", validation_status="running", detail=observed["check_id"]
        )
        return "running"
    if observed["state"] == "running":
        host.status(
            "validation", validation_status="running", detail=observed["check_id"]
        )
        return "running"
    if observed["state"] == "unknown":
        raise ReconciliationRequired("Validation operation outcome is unknown.")
    if observed["state"] in {"failed", "waiting"}:
        host.validator.stop(session)
    operations = host.validator.reconcile(session)["operations"]
    payload = validation_result(
        intent_id=data["intent_id"],
        session=session,
        operations=operations,
        provenance=provenance,
        result=observed,
    )
    data["result_id"] = host.artifact(
        "native_validation", payload, f"validation-result:{session['attempt_id']}"
    )
    if observed["state"] == "passed":
        if session.get("purpose") == "builder":
            host.native["builder_validation"] = {
                "workspace_id": host.native["workspace_id"],
                "source_digest": source.digest,
                "automatic": session["automatic"],
                "attempt_id": session["attempt_id"],
            }
            host.native.pop("validation")
            host.save()
            return "continue"
        data["evidence"] = observed["validation"]
        if selected.is_automatic:
            if "build_outputs" in session:
                from .build_outputs import retain_build_outputs

                retain_build_outputs(
                    host, session, payload, data["result_id"], source.commit_sha
                )
            if host.factory_enabled:
                data["automatic_result"] = payload
            host.remember_automatic_baseline()
    if observed["state"] == "waiting":
        from .automatic import AutomaticChecksError

        reason = observed.get("automatic_blocker") or observed.get(
            "automatic_checks", {}
        ).get("reason")
        return host.automatic_block(
            AutomaticChecksError(
                reason or "The verified Automatic build environment is unavailable.",
                outcome="waiting",
                environment_blocker=observed.get("environment_blocker") is True,
            )
        )
    if selected.is_automatic and observed.get("operation", {}).get("result", {}).get(
        "canceled"
    ):
        raise NativeFailure("The Automatic check was canceled.")
    if host.factory_enabled:
        from .factory_lifecycle import FactoryLifecycle
        from .factory_reviews import FactoryReviewLoop

        return FactoryReviewLoop(FactoryLifecycle(host)).validated(observed)
    if observed["state"] != "passed":
        return repair_candidate(host, observed)
    host.native["phase"] = "finish_private_fix" if host.private_fix else "delivery"
    host.save()
    return "continue"


def validation_diagnostic(host, observed, *, log_limit=65536):
    report = observed.get("automatic_checks")
    if report:
        from viberr_executor.contracts import MAX_LOG, digest

        failures = [
            {
                "cwd": check["cwd"],
                "argv": check["argv"],
                "reason": check.get("reason", ""),
                "exit_code": check.get("exit_code"),
            }
            for check in report["checks"]
            if check["state"] != "passed"
        ]
        summary = json.dumps({"reason": report.get("reason", ""), "checks": failures})[
            :8000
        ]
        operation = observed["operation"]
        result = operation["result"]
        length = result.get("log_bytes")
        if type(length) is int and 0 < length <= MAX_LOG:
            log = b"".join(
                host.executor.logs(
                    operation["operation_id"], offset, min(65536, length - offset)
                )
                for offset in range(0, length, 65536)
            )
            if len(log) == length and digest(log) == result.get("log_digest"):
                summary += (
                    "\n" + log.decode(errors="replace")[-(15999 - len(summary)) :]
                )
        return summary
    if observed.get("automatic_blocker"):
        return observed["automatic_blocker"]
    operation = observed.get("operation", {}).get("operation_id")
    logs = host.executor.logs(operation, 0, log_limit) if operation else b""
    return (
        f"Check {observed.get('check_id', 'unknown')} failed.\n"
        + logs.decode(errors="replace")
    )[-16000:]


def repair_missing_automatic_inputs(host, source, candidate):
    from .automatic import (
        AutomaticChecksError,
        MissingAutomaticVerificationInputs,
        candidate_plan,
    )

    if host.followup or host.native.get("validation", {}).get("intent_id"):
        raise NativeFailure(
            "The Automatic input repair differs from the current attempt."
        )
    deadline = host.stage_deadline("validation_timeout_seconds")
    if datetime.fromisoformat(deadline) <= datetime.now(timezone.utc):
        return host.automatic_block(
            AutomaticChecksError(
                "The Automatic validation stage allowance has expired.", "waiting"
            )
        )
    try:
        candidate_plan(host, source, candidate_feedback=True)
    except MissingAutomaticVerificationInputs as exc:
        if exc.paths != candidate["missing_automatic_inputs"]:
            raise NativeFailure(
                "The Automatic verification input inventory changed."
            ) from None
        diagnostic = str(exc)
    else:
        raise NativeFailure(
            "The recorded missing Automatic verification inputs are present."
        )
    if host.factory_enabled:
        from .factory_lifecycle import FactoryLifecycle
        from .factory_reviews import FactoryReviewLoop

        return FactoryReviewLoop(FactoryLifecycle(host)).missing_verification_inputs(
            diagnostic
        )
    return repair_candidate(host, {"automatic_blocker": diagnostic})


def repair_candidate(host, observed):
    from .factory_contract import repairs_used

    if host.followup is not None:
        raise NativeFailure("Independent validation failed on the pull request repair.")
    if repairs_used(host.native) >= min(2, host.policy.repair_limit):
        raise NativeFailure(
            "Independent validation failed; the bounded repair allowance is exhausted."
        )
    host.native["repair_diagnostic"] = validation_diagnostic(host, observed)
    host.native["attempt"] += 1
    for key in (
        "agent",
        "validation",
        "builder_validation",
        "dependency",
        "commit",
    ):
        host.native.pop(key, None)
    host.native["phase"] = "agent"
    host.save()
    return "continue"
