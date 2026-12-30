"""Describe the tested delta without publishing task-controlled strings."""

from collections import Counter
from pathlib import PurePosixPath

from .delivery import DeliveryError
from .factory_contract import (
    PUBLICATION_AREAS,
    PUBLICATION_VERIFICATION,
    validate_payload,
    validate_publication_scope,
)
from .factory_reviews import FactoryReviewError, collect_factory_changes
from .factory_routing import CODE_SUFFIXES
from .native_contract import (
    digest,
    independent_validation,
    profile_from_reference,
    validate_native_artifact,
    validation_evidence,
    validation_intent,
)
from .native_validation import candidate_dependency_digest
from .workspaces import WorkspaceError, git

FIXED_CHECKS = {
    "black": "Black formatting",
    "ruff": "Ruff lint",
    "mypy": "mypy type checking",
    "migrations": "Django migration drift",
    "system": "Django system checks",
    "django": "Django tests",
    "runner": "runner tests",
    "git-acceptance": "Git acceptance tests",
    "unittest": "Python unittest suite",
}
AUTOMATIC_OUTPUTS = {
    "junit": "JUnit test suite",
    "lint": "lint report",
    "zip": "ZIP build artifact",
    "file": "build artifact",
    "native-x11": "native screen render",
}
CHANGE_VERBS = {"M": "Updated", "T": "Updated", "A": "Added", "D": "Removed"}
FILE_LANGUAGES = {
    ".py": "Python",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".java": "Java",
    ".go": "Go",
    ".swift": "Swift",
    ".rs": "Rust",
}


def verified_validation(host, source):
    from viberr_executor.validation_profile import validate_dependency_provenance

    native = host.native
    source_digest = source.digest
    try:
        saved = native["validation"]
        session = saved["session"]
        attempt = session["attempt_id"]
        context = native["context"]["document"]
        metadata = native["metadata"]
        result_record = metadata[f"validation-result:{attempt}"]
        intent_record = metadata[f"validation-intent:{attempt}"]
        result = validate_native_artifact("native_validation", result_record["payload"])
        intent = validation_intent(
            **host.context_binding(),
            session=session,
            workspace_id=native["workspace_id"],
            provenance=result["provenance"],
        )
        binding = intent["data"]
        if (
            result_record["acknowledged"] is not True
            or result_record["kind"] != "native_validation"
            or result_record["operation_id"] != saved["result_id"]
            or intent_record["acknowledged"] is not True
            or intent_record["kind"] != "native_intent"
            or intent_record["operation_id"] != saved["intent_id"]
            or intent_record["payload"] != intent
            or result["intent_id"] != saved["intent_id"]
            or result["state"] != "passed"
            or not independent_validation(result)
            or any(
                result.get(key) != binding.get(key)
                for key in (
                    "run_id",
                    "profile",
                    "source_digest",
                    "tree_sha",
                    "project_setup",
                    "purpose",
                )
            )
            or result["run_id"] != host.run_id
            or result["tree_sha"] != source.tree_sha
            or result["source_digest"] != source_digest
            or saved["evidence"] != validation_evidence(result)
        ):
            raise ValueError
        for check, operation in zip(
            result["checks"], binding["operations"], strict=True
        ):
            receipt = check["receipt"]
            if (
                receipt["operation_id"] != operation["manifest"]["operation_id"]
                or receipt["source_digest"] != source_digest
                or receipt["execution_identity"]["binding_digest"]
                != context["runtime_binding_digest"]
            ):
                raise ValueError
        parent = profile_from_reference(context["validation_profile"])
        selected = profile_from_reference(result["profile"])
        proof = result["provenance"]
        if (
            selected.profile_id != parent.profile_id
            or parent.profile_id != host.policy.validation_profile
            or selected.dependency_digest != candidate_dependency_digest(source, parent)
        ):
            raise ValueError
        if selected.digest != parent.digest:
            if not parent.requires_dependencies or proof != native.get(
                "dependency_provenance"
            ):
                raise ValueError
            validate_dependency_provenance(
                proof, selected, parent=parent, run_id=host.run_id
            )
        elif proof is not None:
            raise ValueError
        if selected.is_automatic:
            if (
                selected.version != 2
                or host.snapshot.get("project_setup_version") != 1
                or host.snapshot.get("project_setup_recipe_digest") != selected.digest
                or result["project_setup"]["commit_sha"] != source.commit_sha
                or session["project_context"]["policy_digest"]
                != context["policy_digest"]
            ):
                raise ValueError
        return result
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DeliveryError(
            "Publication requires complete independent validation for the current candidate and profile."
        ) from None


def saved_factory_document(native, run_id, key, role):
    factory, context = native["factory"], native["context"]
    saved = factory["artifacts"][key]
    request = factory["artifact_requests"][key]
    document = saved["document"]
    if (
        saved.get("unavailable")
        or saved.get("presentation_only")
        or document["role"] != role
        or document["run_id"] != run_id
        or document["context_id"] != context["id"]
        or document["context_digest"] != context["digest"]
        or document["operation_id"] != request["operation_id"]
        or document != request["document"]
        or saved["digest"] != digest(document)
    ):
        raise ValueError
    return document


def accepted_publication_scope(native, run_id):
    try:
        payload = saved_factory_document(native, run_id, "intake", "intake")["payload"]
        if payload["verdict"] == "accept":
            return validate_publication_scope(payload["publication"])
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return None


def requires_physical_verification(native, workspace, result):
    candidate = native.get("candidate", {})
    return bool(
        candidate.get("factory_platforms")
        and candidate.get("workspace", {}).get("commit_sha") == workspace["commit_sha"]
        and candidate["source_digest"] == result["source_digest"]
    )


def archived_decision_pending(archive, run_id):
    try:
        factory = archive["factory"]
        key = f"decision:{factory['round']}"
        document = saved_factory_document(archive, run_id, key, "decision")
        candidate, plan = archive["candidate"], archive["plan"]
        workspace = candidate["workspace"]
        if factory["artifacts"][key]["id"] != factory["current_decision"] or any(
            document[field] != value
            for field, value in {
                "round": factory["round"],
                "specification_id": plan["id"],
                "specification_digest": plan["digest"],
                "source_digest": candidate["source_digest"],
                "base_sha": workspace["base_revision"],
                "head_sha": workspace["commit_sha"],
                "tree_sha": workspace["tree_sha"],
            }.items()
        ):
            return None
        payload = document["payload"]
        validate_payload("decision", payload)
        return payload.get("pending_verification")
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def inherited_verification(native, run_id):
    context = native["context"]
    archive = native.get("factory_generations", [])
    pending, confirmed = [], True
    if not isinstance(archive, list):
        return pending, False
    for previous in reversed(archive):
        scope = accepted_publication_scope(previous, run_id)
        decision = archived_decision_pending(previous, run_id)
        if scope is not None:
            pending.extend(scope["pending_verification"])
        if decision is not None:
            pending.extend(decision)
        try:
            generation = context["document"]["factory_generation"]
            prior = previous["context"]
            if not isinstance(prior, dict):
                raise ValueError
            confirmed = confirmed and (
                scope is not None
                and decision is not None
                and previous["new_context"] == context
                and previous["generation"] == generation
                and generation["previous_context_id"] == prior["id"]
                and generation["previous_context_digest"] == prior["digest"]
                and digest(prior["document"]) == prior["digest"]
            )
            context = prior
        except (KeyError, TypeError, ValueError, AttributeError):
            confirmed = False
    document = context.get("document")
    return (
        pending,
        confirmed
        and isinstance(document, dict)
        and "factory_generation" not in document,
    )


def workflow_path(path):
    name = PurePosixPath(path)
    return name.parent.as_posix() == ".github/workflows" and name.suffix in {
        ".yml",
        ".yaml",
    }


def file_kind(path, *, project_setup=False):
    name = PurePosixPath(path.lower())
    language = FILE_LANGUAGES.get(name.suffix)
    if workflow_path(path):
        return "GitHub Actions workflow"
    if name.suffix in {".md", ".rst", ".adoc"} or "docs" in name.parts[:-1]:
        return "documentation file"
    if project_setup:
        return "project file"
    if (
        {"test", "tests", "androidtest", "__tests__"}.intersection(name.parts[:-1])
        or name.name.startswith("test_")
        or any(part in {"test", "spec"} for part in name.name.split(".")[:-1])
        or name.stem.endswith("_test")
        or PurePosixPath(path).stem.endswith(("Test", "Tests", "Spec"))
    ):
        return f"{language} test file" if language else "test file"
    if name.suffix in {".json", ".toml", ".yaml", ".yml", ".ini", ".cfg"}:
        return "configuration file"
    if name.suffix in {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico"}:
        return "asset"
    if language:
        return f"{language} source file"
    if name.suffix in CODE_SUFFIXES | {
        ".c",
        ".cpp",
        ".h",
        ".php",
        ".rb",
        ".sh",
        ".sql",
    }:
        return "source file"
    return "project file"


def describe_delta(checkout, base, head, *, project_setup=False):
    try:
        changes = collect_factory_changes(checkout, base, head)
        base_workflows = git(
            [
                "--no-replace-objects",
                "ls-tree",
                "-r",
                "--name-only",
                "-z",
                base,
                "--",
                ".github/workflows",
            ],
            checkout,
        )
    except (FactoryReviewError, WorkspaceError, UnicodeError):
        raise DeliveryError("Publication requires a verified Git delta.") from None
    if not changes:
        raise DeliveryError("Publication requires a nonempty tested Git delta.")
    named_changes = [
        (CHANGE_VERBS[status], file_kind(path, project_setup=project_setup))
        for status, path in changes
    ]
    kinds = Counter(kind for _, kind in named_changes)
    groups = Counter(named_changes)
    if len(groups) > 4:
        groups = Counter((verb, "path") for verb, _ in named_changes)
    delta = []
    for verb in ("Updated", "Added", "Removed"):
        counts = [
            f"{count} {kind}{'s' if count != 1 else ''}"
            for (action, kind), count in groups.most_common()
            if action == verb
        ]
        if counts:
            details = (
                f"{', '.join(counts[:-1])} and {counts[-1]}"
                if len(counts) > 1
                else counts[0]
            )
            delta.append(f"{verb} {details}.")
    ci = (
        "GitHub Actions workflows exist on the pinned base."
        if any(map(workflow_path, base_workflows.split("\0")))
        else "The pinned base has no GitHub Actions workflow."
    )
    if "GitHub Actions workflow" in kinds:
        ci += " The candidate changes workflow configuration."
    return kinds.most_common(1)[0][0], " ".join(delta), ci


def describe_checks(result):
    if result.get("project_verification"):
        report = result["project_verification"]
        rows = []
        total_skipped = 0
        for index, check in enumerate(report["checks"], 1):
            behavior = check.get("behavior")
            if behavior:
                rows.append(
                    f"Check {index} matched {len(behavior['cases'])} independently supplied behavioral cases."
                )
            else:
                counts = check["counts"]
                total_skipped += counts["skipped"]
                rows.append(
                    f"Check {index} passed with {check['evidence_count']} observed outputs."
                )
                if counts["tests"]:
                    rows.append(
                        f"Its test report recorded {counts['tests']} executions and {counts['skipped']} skipped."
                    )
        return rows, total_skipped
    report = result.get("automatic_checks")
    if report is None:
        checks = ", ".join(FIXED_CHECKS[check["id"]] for check in result["checks"])
        return [
            f"Passed {checks}.",
            "The fixed profile reports check outcomes. Test case counts and skips are unavailable.",
        ], 0
    rows = []
    total_skipped = 0
    for index, check in enumerate(report["checks"], 1):
        outputs = check["evidence"]
        names = Counter(AUTOMATIC_OUTPUTS[output["kind"]] for output in outputs)
        labels = ", ".join(
            f"{name} ({count})" if count > 1 else name for name, count in names.items()
        )
        row = f"Check {index} passed with {labels}."
        junit = [output for output in outputs if output["kind"] == "junit"]
        if junit:
            run, skipped, failed, errors = (
                sum(output[key] for output in junit)
                for key in ("tests", "skipped", "failures", "errors")
            )
            total_skipped += skipped
            executions = "execution" if run == 1 else "executions"
            row += f" JUnit reported {run} test {executions}, {failed} failures, {errors} errors and {skipped} skipped."
        rows.append(row)
    return rows, total_skipped


def prior_failure_count(native, result):
    count = 0
    for record in native["metadata"].values():
        if (
            record.get("acknowledged") is not True
            or record.get("kind") != "native_validation"
        ):
            continue
        payload = record["payload"]
        if (
            payload.get("state") == "failed"
            and payload.get("run_id") == result["run_id"]
        ):
            count += 1
    return count


def describe_pull(host, workspace, result, number, marker, decision_pending):
    head = workspace["commit_sha"]
    kind, delta, ci = describe_delta(
        host.workspace().checkout,
        workspace["base_revision"],
        head,
        project_setup="project_setup" in result,
    )
    scope = accepted_publication_scope(host.native, host.run_id)
    action = scope["action"].capitalize() if scope else "Update"
    area = PUBLICATION_AREAS[scope["area"]] if scope else kind + "s"
    title = f"{action} {area}"
    checks, skipped = describe_checks(result)
    prior_failures = prior_failure_count(host.native, result)
    if prior_failures:
        attempts = "attempt failed" if prior_failures == 1 else "attempts failed"
        checks.append(
            f"{prior_failures} earlier validation {attempts} before this candidate passed."
        )
    intake_pending = scope["pending_verification"] if scope else []
    inherited, confirmed = inherited_verification(host.native, host.run_id)
    physical = (
        ["device"]
        if requires_physical_verification(host.native, workspace, result)
        else []
    )
    pending = [
        PUBLICATION_VERIFICATION[key]
        for key in dict.fromkeys(
            [*inherited, *intake_pending, *(decision_pending or []), *physical]
        )
    ]
    if skipped:
        pending.append("Confirm whether the skipped tests cover any required behavior.")
    if (
        scope is None or decision_pending is None or not confirmed
    ) and number is not None:
        pending.append("Confirm that the change satisfies the complete issue scope.")
    body = []
    if number is not None:
        title += f" (#{number})"
        default = host.native.get("repository_at_checkout", {}).get("default_branch")
        if workspace["base_branch"] != default:
            pending.append(
                "Verify the change reaches the default branch before closing the issue."
            )
        body.append(f"{'Refs' if pending else 'Fixes'} #{number}")
    body.extend(
        [
            "## Change\n\n" + delta,
            f"## Validation\n\nIndependent validation passed for `{head[:12]}`.\n\n"
            + "\n".join(
                f"- {detail}"
                for detail in [*checks, ci + " No GitHub Actions result was verified."]
            ),
        ]
    )
    if pending:
        body.append(
            "## Remaining verification\n\n" + "\n".join(f"- {item}" for item in pending)
        )
    body.append(marker)
    return title, "\n\n".join(body)
