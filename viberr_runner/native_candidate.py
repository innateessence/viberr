"""Import the committed candidate, bind validation evidence, and prepare bounded repairs."""

import json
from uuid import uuid4

from .native_lifecycle import NativeFailure
from .native_workspace import artifact_file, commit_candidate, import_files
from .recovery import ReconciliationRequired


def import_candidate(host):
    from .native_contract import workspace_record
    from .native_validation import CandidateSource, candidate_dependency_digest

    workspace = host.workspace()
    data = host.native["agent"]
    operation = data["request"]["operation_id"]
    original = artifact_file(workspace, operation, "input.tar").read_bytes()
    result = artifact_file(workspace, operation, "output.tar").read_bytes()
    inventory = json.loads(
        artifact_file(workspace, operation, "result.json").read_bytes()
    )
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
    followup = host.followup
    commit = commit_candidate(
        workspace,
        base_tree=host.native["context"]["document"]["repository"]["base_tree_sha"],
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
    factory_data = {}
    if host.factory_enabled:
        from .factory_reviews import collect_factory_paths

        factory_data["factory_paths"] = collect_factory_paths(
            workspace.checkout, identity["base_revision"], source.commit_sha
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
        **factory_data,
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
    data = host.native.setdefault("validation", {})
    parent = host.selected_profile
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
            deadline=host.stage_deadline("validation_timeout_seconds"),
        )
        for entry in data["session"]["operations"]:
            host.resources.operation(host.run_id, entry["manifest"], kind="validation")
        host.save()
    session = data["session"]
    if session["profile_digest"] != selected.digest:
        raise NativeFailure("Saved validation session differs from the frozen recipe.")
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
    if observed["state"] == "failed":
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
        data["evidence"] = observed["validation"]
    if host.factory_enabled:
        from .factory_lifecycle import FactoryLifecycle
        from .factory_reviews import FactoryReviewLoop

        return FactoryReviewLoop(FactoryLifecycle(host)).validated(observed)
    if observed["state"] != "passed":
        return repair_candidate(host, observed)
    data["evidence"] = observed["validation"]
    host.native["phase"] = "finish_private_fix" if host.private_fix else "delivery"
    host.save()
    return "continue"


def repair_candidate(host, observed):
    if host.followup is not None:
        raise NativeFailure("Independent validation failed on the pull request repair.")
    if host.native["attempt"] >= min(2, host.policy.repair_limit):
        raise NativeFailure(
            "Independent validation failed; the bounded repair allowance is exhausted."
        )
    operation = observed.get("operation", {}).get("operation_id")
    logs = host.executor.logs(operation, 0, 65536) if operation else b""
    host.native["repair_diagnostic"] = (
        f"Check {observed.get('check_id', 'unknown')} failed.\n"
        + logs.decode(errors="replace")
    )[-16000:]
    host.native["attempt"] += 1
    for key in (
        "agent",
        "validation",
        "dependency",
        "commit",
    ):
        host.native.pop(key, None)
    host.native["phase"] = "agent"
    host.save()
    return "continue"
