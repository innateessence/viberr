"""Save synthetic work for disposable browser checks."""

import os
from uuid import uuid4


def save_browser_intake(run, payload):
    from runner_control.factory_models import FactoryArtifact
    from runner_control.models import ContextSnapshot
    from viberr_runner.factory_contract import artifact_document
    from viberr_runner.native_contract import digest

    context_document = {"execution_kind": "native"}
    context = ContextSnapshot.objects.create(
        run=run,
        operation_id=uuid4(),
        sequence=1,
        digest=digest(context_document),
        document=context_document,
        inspected_base_commit="1" * 40,
        resolved_base_branch="main",
        discussion_digest="2" * 64,
    )
    run.context_reference = str(context.pk)
    run.save(update_fields=["context_reference"])
    operation = uuid4()
    intake = artifact_document(
        run_id=str(run.pk),
        operation_id=str(operation),
        role="intake",
        round=1,
        context_id=run.context_reference,
        context_digest=context.digest,
        specification_id=None,
        specification_digest="",
        source_digest="3" * 64,
        tree_sha="4" * 40,
        base_sha=context.inspected_base_commit,
        head_sha="",
        configuration_digest=digest(run.configuration_snapshot),
        execution={
            "intent_id": str(uuid4()),
            "result_id": str(uuid4()),
            "adapter": "codex",
            "model": "fixture",
            "agent_version": "fixture",
            "session_id": str(uuid4()),
            "operation_id": str(uuid4()),
            "execution_identity": {
                "runtime": "compose-slot-v2",
                "protocol_version": 2,
                "instance_id": str(uuid4()),
                "worker_boot": str(uuid4()),
                "binding_digest": "5" * 64,
            },
            "input_source_digest": "3" * 64,
            "input_digest": "6" * 64,
            "prompt_digest": "7" * 64,
            "started_at": 1.0,
            "ended_at": 2.0,
        },
        payload=payload,
    )
    FactoryArtifact.objects.create(
        run=run,
        context=context,
        operation_id=operation,
        sequence=1,
        round=1,
        role="intake",
        document=intake,
        digest=digest(intake),
    )


def add_missing_inputs(project, identity):
    from credentials.models import Credential
    from django.utils import timezone
    from runner_control.models import Run, RunEvidence
    from work_queue.models import QueueItem

    segment = "fixture-redaction-segment"
    missing = f"watch/{segment}/check.sh"
    finished = timezone.now()
    credential = Credential(
        name="Retired browser redaction fixture",
        kind=Credential.Kind.TOKEN,
        deleted_at=finished,
    )
    credential.set_secret(segment)
    credential.save()
    item = QueueItem.objects.create(
        project=project,
        title="Restore the watch verification script",
        status="failed",
        finished_at=finished,
    )
    run = Run.objects.create(
        runner=identity,
        item=item,
        state="completed",
        stage="finished",
        finished_at=finished,
        result_status="failed",
        native_status={"validation_status": "not_started", "repair_count": 0},
        native_outcome="failed",
        configuration_snapshot={
            "execution_kind": "native",
            "credential_references": [
                {"id": credential.pk, "secret_version": credential.secret_version}
            ],
            "execution_policy": {
                "validation_profile": project.validation_profile,
                "repair_limit": 0,
            },
        },
    )
    save_browser_intake(
        run,
        {
            "verdict": "accept",
            "scope": "Restore watch verification.",
            "criteria": ["Run the watch tests offline."],
            "rationale": "The watch suite covers the changed behavior.",
            "risk": "low",
            "surfaces": [],
            "questions": [],
            "automatic_checks": {
                "schema_version": 1,
                "inputs": [{"path": missing, "sha256": "", "dependency": False}],
                "tools": [{"name": "node", "version": "22.17.0"}],
                "packages": [],
                "checks": [
                    {
                        "cwd": "watch",
                        "argv": ["${TOOLS}/bin/node", "--test"],
                        "evidence": [
                            {"kind": "junit", "path": "source/watch/results.xml"}
                        ],
                    }
                ],
            },
        },
    )
    RunEvidence.objects.create(
        run=run,
        operation_id=uuid4(),
        kind="native_workspace",
        payload={
            "context_id": run.context_reference,
            "attempt": 0,
            "source_digest": "8" * 64,
            "workspace": {"commit_sha": "9" * 40, "tree_sha": "a" * 40},
            "missing_automatic_inputs": [missing],
        },
    )


def add_build_outputs():
    from datetime import timedelta
    from hashlib import sha256
    from io import BytesIO
    from uuid import UUID
    from zipfile import ZipFile, ZipInfo

    from django.utils import timezone
    from projects.models import Project, ValidationChecks
    from runner_control.build_outputs import (
        build_output_metadata,
        verify_output_binding,
    )
    from runner_control.configuration import (
        configuration_document,
        locked_configuration_snapshot,
    )
    from runner_control.models import Run, RunBuildOutput
    from runner_control.settings_models import RunnerSettings
    from runner_control.test_build_outputs import automatic_build_receipt
    from runner_control.test_support import approve_test_project
    from work_queue.models import QueueItem

    path = "scratch/site.zip"
    project = Project.objects.create(
        name="Build package example",
        repository_url="https://github.com/example/browser-build-output",
        validation_profile=ValidationChecks.AUTOMATIC,
        build_outputs=[path],
        fix_issues=True,
    )
    profile = RunnerSettings.objects.get(name="Weekly subscription")
    approve_test_project(project, profile)
    document = configuration_document(
        profile.identity, profile_id=profile.pk, validate_schedule=False
    )
    revision, snapshot = locked_configuration_snapshot(
        project, document["revision"], profile.identity, document=document
    )
    now = timezone.now()
    item = QueueItem.objects.create(
        project=project,
        title="Build the example package",
        status=QueueItem.Status.SUCCEEDED,
        finished_at=now,
    )
    run = Run.objects.create(
        runner=profile.identity,
        item=item,
        state=Run.State.COMPLETED,
        stage=Run.Stage.FINISHED,
        finished_at=now,
        result_status=item.status,
        configuration_revision=revision,
        configuration_snapshot={**snapshot, "build_outputs": [path]},
    )
    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, "w") as archive:
        archive.writestr(ZipInfo("app.txt"), "Fixture package\n")
    package = archive_bytes.getvalue()
    proof = automatic_build_receipt(run, package, path=path)
    [validation] = save_browser_project_verifications(run, [proof])
    operation_id = UUID(proof["checks"][-1]["receipt"]["operation_id"])
    binding = verify_output_binding(run, validation, operation_id, path)
    RunBuildOutput.objects.create(
        run=run,
        validation=validation,
        operation_id=operation_id,
        path=path,
        tested_commit=binding.tested_commit,
        size=len(package),
        sha256=sha256(package).hexdigest(),
        expires_at=now + timedelta(days=1),
        content=package,
    )
    if not build_output_metadata(run):
        raise RuntimeError("The disposable build output fixture is unavailable.")


def save_browser_project_verifications(run, proofs):
    from runner_control.automatic_recovery import (
        PROJECT_SETUP_RECIPE,
        PROJECT_SETUP_VERSION,
    )
    from runner_control.models import ContextSnapshot
    from viberr_runner.native_contract import digest, validate_native_artifact
    from viberr_runner.project_validation import same_candidate

    document = {"execution_kind": "native"}
    context = ContextSnapshot.objects.create(
        run=run,
        operation_id=uuid4(),
        sequence=1,
        digest=digest(document),
        document=document,
        inspected_base_commit="1" * 40,
        resolved_base_branch="main",
        discussion_digest="2" * 64,
    )
    first = proofs[0]
    run.context_reference = str(context.pk)
    run.configuration_snapshot.update(
        project_setup_version=PROJECT_SETUP_VERSION,
        **{PROJECT_SETUP_RECIPE: first["profile"]["profile_digest"]},
    )
    run.save(update_fields=["context_reference", "configuration_snapshot"])
    provenance = {"context_id": str(context.pk), "context_digest": context.digest}
    workspace = run.evidence.create(
        kind="native_workspace",
        operation_id=uuid4(),
        payload={
            **provenance,
            "attempt": 0,
            "source_digest": first["source_digest"],
            "workspace": {
                "commit_sha": first["project_setup"]["commit_sha"],
                "tree_sha": first["tree_sha"],
            },
        },
    )
    validations = []
    for proof in proofs:
        if proof is not first and (
            proof["source_digest"] != first["source_digest"]
            or not same_candidate(first["project_setup"], proof["project_setup"])
        ):
            raise RuntimeError(
                "The browser verification passes must bind the same candidate."
            )
        validate_native_artifact("native_validation", proof)
        run.evidence.create(
            kind="native_intent",
            operation_id=proof["intent_id"],
            payload={
                **provenance,
                "attempt": 0,
                "kind": "validation",
                "data": {
                    "workspace_id": str(workspace.operation_id),
                    **{
                        field: proof[field]
                        for field in (
                            "run_id",
                            "source_digest",
                            "tree_sha",
                            "purpose",
                            "project_setup",
                        )
                    },
                },
            },
        )
        validations.append(
            run.evidence.create(
                kind="native_validation", operation_id=uuid4(), payload=proof
            )
        )
    return validations


def registry_check_proof(run, purpose, reused, *, worker=None, failed=False):
    from hashlib import sha256

    from runner_control.test_build_outputs import automatic_build_receipt, package_bytes
    from viberr_executor.project_setup import (
        CONTROL_REPLACEMENTS,
        verified_inputs_digest,
    )
    from viberr_runner.native_contract import digest
    from viberr_runner.project_validation import FAILURE_REASONS, VERIFICATION_FIELDS

    proof = automatic_build_receipt(run, package_bytes(), purpose=purpose)
    binding = proof["project_setup"]
    report = proof["project_verification"]
    receipt = proof["checks"][0]["receipt"]
    if worker is not None:
        binding["execution_identity"] = receipt["execution_identity"] = worker
    report["build_outputs"] = []
    suite = report["checks"][1]
    suite["suite_subject_sha256"] = "5" * 64
    suite["counts"]["tests"] = 6
    suite["controls"] = [
        {
            "case": None,
            "replacement": replacement,
            "exit_code": 1,
            "stdout_sha256": "0" * 64,
            "evidence_digest": "1" * 64,
        }
        for replacement in CONTROL_REPLACEMENTS
    ]
    if failed:
        proof["state"] = report["state"] = "failed"
        receipt.update(exit_code=1, project_failure_kind="command_failed")
        proof["project_diagnostic"] = FAILURE_REASONS["command_failed"]
        suite["exit_code"] = 1
        suite["stdout_sha256"] = sha256(
            b"secret registry value from the failed test"
        ).hexdigest()
        suite["counts"]["failures"] = 1
    prior_receipts = []
    if reused is not None:
        proof["project_setup_observation"] = {
            "setup_operations": 1,
            "setup_commands": 2,
            "verified_inputs": 2,
            "acquisition_operations": 1,
            "reused_inputs": reused,
            "downloaded_inputs": 2 - reused,
        }
        binding["inputs_digest"] = verified_inputs_digest(
            [
                {
                    "url": f"https://downloads.example.com/{target}",
                    "target": target,
                    "sha256": sha256(target.encode()).hexdigest(),
                    "size": len(target),
                    "provenance_digest": "a" * 64,
                }
                for target in ("tool.tar", "registry.dat")
            ]
        )
        acquisition = str(uuid4())
        prior_receipts.append(
            {"operation_id": acquisition, "receipt_digest": digest(acquisition)}
        )
    setup_operation = binding["setup_operation_id"]
    binding["setup_receipt_digest"] = digest(setup_operation)
    prior_receipts.append(
        {
            "operation_id": setup_operation,
            "receipt_digest": binding["setup_receipt_digest"],
        }
    )
    binding["prior_receipts_digest"] = digest(prior_receipts)
    report["binding_digest"] = digest(
        {field: binding[field] for field in VERIFICATION_FIELDS}
    )
    receipt["project_verification_digest"] = digest(report)
    return proof


def add_project_setup_history(project, identity):
    from django.utils import timezone
    from runner_control.models import Run
    from work_queue.models import QueueItem

    for title, observations, failed in (
        ("Verify the registry snapshot", (("builder", 0), ("independent", 2)), False),
        ("Verify the archived registry snapshot", (("independent", None),), False),
        ("Catch a registry assertion failure", (("independent", None),), True),
    ):
        finished = timezone.now()
        status = QueueItem.Status.FAILED if failed else QueueItem.Status.SUCCEEDED
        item = QueueItem.objects.create(
            project=project,
            title=title,
            status=status,
            finished_at=finished,
        )
        run = Run.objects.create(
            runner=identity,
            item=item,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            finished_at=finished,
            result_status=status,
            native_outcome="failed" if failed else "",
            configuration_snapshot={
                "execution_kind": "native",
                "execution_policy": {"validation_profile": project.validation_profile},
            },
        )
        worker = None
        proofs = []
        for purpose, reused in observations:
            proof = registry_check_proof(
                run, purpose, reused, worker=worker, failed=failed
            )
            worker = proof["project_setup"]["execution_identity"]
            proofs.append(proof)
        save_browser_project_verifications(run, proofs)


def add_visual_review(project, identity):
    from django.utils import timezone
    from runner_control.factory_models import FactoryArtifact
    from runner_control.models import ContextSnapshot, PlanVersion, Run, RunEvidence
    from viberr_runner.factory_contract import artifact_document
    from viberr_runner.native_contract import digest
    from work_queue.models import QueueItem

    finished = timezone.now()
    item = QueueItem.objects.create(
        project=project,
        title="Review the native screen",
        status=QueueItem.Status.FAILED,
        finished_at=finished,
    )
    context_id, plan_id = uuid4(), uuid4()
    snapshot = {
        "execution_kind": "native",
        "fix_intent": "private",
        "execution_policy": {"validation_profile": project.validation_profile},
    }
    run = Run.objects.create(
        runner=identity,
        item=item,
        state=Run.State.COMPLETED,
        stage=Run.Stage.FINISHED,
        finished_at=finished,
        result_status=QueueItem.Status.FAILED,
        native_outcome="failed",
        error_summary=(
            "Required review blocked: The captured window does not render the Watch preferences screen."
        ),
        configuration_snapshot=snapshot,
        context_reference=str(context_id),
        plan_reference=str(plan_id),
    )
    context_document = {"execution_kind": "native"}
    context = ContextSnapshot.objects.create(
        id=context_id,
        run=run,
        operation_id=uuid4(),
        sequence=1,
        digest=digest(context_document),
        document=context_document,
        inspected_base_commit="1" * 40,
        resolved_base_branch="main",
        discussion_digest="2" * 64,
    )
    specification_document = {"scope": "Verify the Watch preferences screen."}
    plan = PlanVersion.objects.create(
        id=plan_id,
        run=run,
        context=context,
        operation_id=uuid4(),
        version=1,
        document=specification_document,
        digest=digest(specification_document),
    )
    source_digest = "3" * 64
    workspace = {
        "tree_sha": "4" * 40,
        "base_revision": context.inspected_base_commit,
        "commit_sha": "5" * 40,
    }
    RunEvidence.objects.create(
        run=run,
        operation_id=uuid4(),
        kind="native_workspace",
        payload={"source_digest": source_digest, "workspace": workspace},
    )
    operation = uuid4()
    visual = artifact_document(
        run_id=str(run.pk),
        operation_id=str(operation),
        role="visual",
        round=1,
        context_id=str(context.pk),
        context_digest=context.digest,
        specification_id=str(plan.pk),
        specification_digest=plan.digest,
        source_digest=source_digest,
        tree_sha=workspace["tree_sha"],
        base_sha=workspace["base_revision"],
        head_sha=workspace["commit_sha"],
        configuration_digest=digest(snapshot),
        payload={"native": {"operation_id": str(uuid4()), "artifact_digest": "a" * 64}},
    )
    FactoryArtifact.objects.create(
        run=run,
        context=context,
        specification=plan,
        operation_id=operation,
        sequence=1,
        round=1,
        role="visual",
        document=visual,
        digest=digest(visual),
    )


def add_retained_history():
    from django.test import Client, SimpleTestCase
    from django.utils import timezone
    from runner_control.models import RetainedFix, Run, RunRetention
    from runner_control.retained_selection import request_wait_reason
    from runner_control.settings_models import RunnerSettings
    from runner_control.test_retained_history import RetainedHistoryFixture
    from viberr_runner.private_fix import OUTCOME
    from work_queue.models import QueueItem

    class BrowserFixture(RetainedHistoryFixture, SimpleTestCase):
        pass

    fixture = BrowserFixture()
    fixture.client = Client()
    fixture.profile_id = RunnerSettings.objects.create(
        name="Retained History example"
    ).pk
    fixture.setUp()
    fix = fixture.complete_retained_fix()
    fixture.allow_retained_publication()
    fixture.run.refresh_from_db()
    reason = request_wait_reason(fixture.run)
    if reason:
        raise RuntimeError(
            f"The retained History fixture needs local publication eligibility. {reason}"
        )

    finished = timezone.now()
    item = QueueItem.objects.create(
        project=fixture.project,
        title="Expired private candidate example",
        status=QueueItem.Status.SUCCEEDED,
        finished_at=finished,
    )
    run = Run.objects.create(
        item=item,
        runner=fixture.runner,
        state=Run.State.COMPLETED,
        stage=Run.Stage.FINISHED,
        finished_at=finished,
        result_status=QueueItem.Status.SUCCEEDED,
        native_outcome=OUTCOME,
        configuration_snapshot={"fix_intent": "private"},
    )
    RetainedFix.objects.create(
        original=run,
        binding=fix.binding,
        bundle_digest=fix.bundle_digest,
        request_id=uuid4(),
    )
    RunRetention.objects.create(run=run, documents_removed_at=finished)


def add_issue_assessments():
    from credentials.models import Credential
    from django.utils import timezone
    from projects.models import Project, ProjectMode, ValidationChecks
    from runner_control.models import Run, RunnerIdentity
    from work_queue.decisions import TRIAGE_FAILED_REASON, triage_identity
    from work_queue.github import issue_revision
    from work_queue.models import QueueItem
    from work_queue.services import import_issue
    from work_queue.test_fixtures import assess_issue

    def issue(project, number, body, state="open"):
        now = timezone.now().isoformat()
        data = {
            "number": number,
            "title": "Private issue assessment sample",
            "body": body,
            "state": state,
            "issue_id": project.github_repository_id * 10 + number,
            "author_id": project.github_owner_id,
            "created_at": now,
            "updated_at": now,
            "labels": [],
        }
        import_issue(
            project=project, **data, revision=issue_revision(data), revision_version=2
        )
        return QueueItem.objects.get(project=project, issue_number=number)

    identity, _ = RunnerIdentity.objects.get_or_create(
        name="issue-assessment-browser-fixture",
        defaults={"enabled": False, "token_digest": "e" * 64},
    )
    account = Credential(
        name="Assessment fixture connection",
        provider=Credential.Provider.CODEX,
        kind=Credential.Kind.LOGIN,
        deleted_at=timezone.now(),
    )
    for index, label in enumerate(("failed", "waiting", "stale"), start=1):
        project, created = Project.objects.get_or_create(
            name=f"Assessment example {label}",
            repository_url=f"https://github.com/example/assessment-{label}.git",
            defaults={
                "mode": ProjectMode.PRIVATE,
                "monitored": True,
                "fix_issues": True,
                "base_branch": "main",
                "github_repository_id": 982_210 + index,
                "github_owner_id": 982_210,
                "validation_profile": ValidationChecks.STDLIB,
            },
        )
        if not created:
            continue
        if account.pk is None:
            account.set_secret("managed-subscription-login")
            account.save()
        snapshot = {
            "execution_kind": "native",
            "workflow": "triage",
            "runner_configuration_id": 982_210,
            "turn": "ordinary",
            "selection": {
                "profile_name": "Assessment fixture profile",
                "candidate_position": 1,
                "priority_position": 1,
            },
            "effective": {
                "implementation_backend": account.provider,
                "implementation_credential_id": account.pk,
                "implementation_model": "gpt-6.2-sol",
            },
            "credential_references": [
                {
                    "id": account.pk,
                    "name": account.name,
                    "provider": account.provider,
                    "kind": account.kind,
                    "secret_version": account.secret_version,
                }
            ],
        }
        failed = label == "failed"
        if failed:
            item = issue(project, 2, "Verify the scoped change.")
            item.assessment_version += 1
            QueueItem.objects.filter(pk=item.pk).update(
                assessment_version=item.assessment_version,
                assessment={
                    "identity": triage_identity(item),
                    "assessed_at": timezone.now().isoformat(),
                    "error": TRIAGE_FAILED_REASON,
                },
            )
        else:
            body = "Prerequisites #1"
            issue(project, 1, "Supply the initial project setup.", state="closed")
            item = issue(project, 2, body)
            assess_issue(item, prerequisites=[{"number": 1, "evidence": body}])
            if label == "stale":
                issue(project, 2, body + "\n\nUpdated acceptance criteria.")
        Run.objects.create(
            runner=identity,
            item=item,
            state=Run.State.COMPLETED,
            stage=Run.Stage.FINISHED,
            finished_at=timezone.now(),
            result_status=(
                QueueItem.Status.FAILED if failed else QueueItem.Status.SUCCEEDED
            ),
            native_outcome="failed" if failed else "triaged",
            configuration_snapshot=snapshot,
        )


def add_queue_readiness():
    from datetime import UTC, datetime

    from credentials.models import Credential
    from django.utils import timezone
    from projects.models import Project, ProjectMode, ValidationChecks
    from runner_control.auth import token_digest
    from runner_control.automatic_recovery import (
        PROJECT_SETUP_RECIPE,
        PROJECT_SETUP_VERSION,
    )
    from runner_control.models import Run, RunEvidence, RunnerIdentity
    from viberr_runner.automatic import ENVIRONMENT_BLOCKED
    from viberr_runner.policy import ExecutionPolicy
    from work_queue.decisions import assessment_input_digest, triage_identity
    from work_queue.github import issue_revision
    from work_queue.models import QueueItem
    from work_queue.services import change_issue_readiness, import_issue

    def save_issue(project, number, title, body, *, edited=False, state="open"):
        data = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "issue_id": project.github_repository_id * 100 + number,
            "author_id": project.github_owner_id,
            "created_at": "2026-01-05T12:00:00+00:00",
            "updated_at": (
                "2026-01-07T12:00:00+00:00" if edited else "2026-01-05T12:00:00+00:00"
            ),
            "labels": [],
        }
        import_issue(
            project=project, **data, revision=issue_revision(data), revision_version=2
        )
        return QueueItem.objects.get(project=project, issue_number=number)

    def assess(
        item,
        *,
        recommendation="ready",
        reason="The issue has clear acceptance criteria.",
        question="",
        prerequisites=(),
    ):
        item.assessment_version += 1
        assessment = {
            "identity": triage_identity(item),
            "assessed_at": "2026-01-06T12:00:00+00:00",
            "input_digest": assessment_input_digest(
                {
                    "number": item.issue_number,
                    "title": item.title,
                    "body": item.instructions,
                },
                [],
            ),
            "recommendation": recommendation,
            "reason": reason,
            "question": question,
            "prerequisites": list(prerequisites),
        }
        QueueItem.objects.filter(pk=item.pk).update(
            assessment=assessment, assessment_version=item.assessment_version
        )

    def save_stale(project, number, title, *, prerequisites=()):
        paragraphs = ["Cover the documented edge case."]
        paragraphs.extend(prerequisite["evidence"] for prerequisite in prerequisites)
        item = save_issue(project, number, title, "\n\n".join(paragraphs))
        assess(
            item,
            reason="The original acceptance criteria were ready.",
            prerequisites=prerequisites,
        )
        save_issue(
            project, number, title, "Expand the acceptance criteria.", edited=True
        )

    for repository_id, name, slug in (
        (982_241, "Harbor API", "harbor-api"),
        (982_242, "Harbor Web", "harbor-web"),
        (982_243, "Tide CLI", "tide-cli"),
    ):
        project, created = Project.objects.get_or_create(
            name=name,
            repository_url=f"https://github.com/example/queue-readiness-{slug}.git",
            defaults={
                "mode": ProjectMode.PRIVATE,
                "monitored": True,
                "fix_issues": True,
                "base_branch": "main",
                "github_repository_id": repository_id,
                "github_owner_id": 982_240,
                "enabled_at": datetime(2026, 1, 1, tzinfo=UTC),
                "sync_not_before": datetime(2099, 1, 1, tzinfo=UTC),
                "validation_profile": (
                    ValidationChecks.STDLIB
                    if slug == "tide-cli"
                    else ValidationChecks.AUTOMATIC
                ),
            },
        )
        if not created:
            continue
        if slug == "tide-cli":
            save_stale(project, 1, "Update argument parsing")
            continue
        save_issue(
            project,
            1,
            "Set up the registry",
            "Initialize the registry.",
            state="closed",
        )
        assess(
            save_issue(project, 2, "Publish registry metadata", "Define the metadata.")
        )
        evidence = "Prerequisites #2. Keep <registry> as literal text."
        pending = save_issue(
            project, 3, "Load registry snapshots", f"Depends on: #1\n\n{evidence}"
        )
        assess(
            pending,
            prerequisites=[
                {"number": 1, "evidence": "token: queue_browser_fixture_placeholder"},
                {"number": 2, "evidence": evidence},
            ],
        )
        assess(
            save_issue(
                project,
                4,
                "Resolve cache precedence",
                "Specify which response takes precedence.",
            ),
            recommendation="needs_input",
            reason="The issue specifies two different cache policies for the same response.",
            question="Should the client prefer the fresh response when the cached response declares "
            "CacheControlWithoutExplicitRevalidationForRegistryMetadata?",
        )
        assess(
            save_issue(
                project,
                5,
                "Track legacy fallback",
                "The legacy fallback is covered elsewhere.",
            ),
            recommendation="skipped",
            reason="This duplicates work tracked elsewhere.",
        )
        ignored = save_issue(
            project, 6, "Remove experimental logging", "Retire unused logging."
        )
        if not change_issue_readiness(
            item_id=ignored.pk,
            project_id=project.pk,
            version=ignored.assessment_version,
            action="ignore",
        ):
            raise RuntimeError("Could not ignore the disposable issue.")
        save_issue(
            project, 7, "Validate header parsing", "Reject malformed registry headers."
        )
        save_stale(
            project,
            8,
            "Refresh retry timeout",
            prerequisites=[
                {
                    "number": 2,
                    "evidence": "Prerequisites #2. Use the registry metadata.",
                }
            ],
        )
        for number, title in enumerate(
            (
                "Review duplicate handling",
                "Update cache acceptance criteria",
                "Fix casing in the index",
            ),
            start=9,
        ):
            save_stale(project, number, title)
        QueueItem.objects.create(
            project=project,
            title="Check the runbook",
            instructions="Read the updated registry runbook.",
        )
        identity, _ = RunnerIdentity.objects.get_or_create(
            name="queue-blocker-fixture", defaults={"enabled": False}
        )
        credential = Credential(
            name=f"Retired environment diagnostic fixture for {name}",
            kind=Credential.Kind.TOKEN,
            deleted_at=timezone.now(),
        )
        credential.set_secret("fixture-registry-sdk-authority")
        credential.save()
        for title, outcome, reason, current in (
            (
                "Run the registry snapshot checks",
                ENVIRONMENT_BLOCKED,
                "The qualified worker has no approved SDK package.",
                False,
            ),
            (
                "Acquire the approved registry SDK",
                ENVIRONMENT_BLOCKED,
                "Download approval is required for SDK fixture-registry-sdk-authority.",
                True,
            ),
            (
                "Verify cache behavior offline",
                "needs_input",
                "Choose the command that verifies cache precedence offline.",
                True,
            ),
            (
                "Decide when to serve cached registry data",
                "needs_info",
                "Intake needs information. The issue leaves the cache fallback policy open.",
                True,
            ),
        ):
            if outcome == "needs_info":
                item = save_issue(
                    project,
                    12,
                    title,
                    "Define the cache response for an upstream timeout.",
                )
                assess(item)
                item.status = QueueItem.Status.FAILED
                item.claim_token = uuid4()
                item.finished_at = timezone.now()
                item.error_summary = reason
                item.save(
                    update_fields=[
                        "status",
                        "claim_token",
                        "finished_at",
                        "error_summary",
                    ]
                )
            else:
                item = QueueItem.objects.create(
                    project=project,
                    title=title,
                    status=QueueItem.Status.FAILED,
                    claim_token=uuid4(),
                    finished_at=timezone.now(),
                    error_summary=reason,
                )
            run = Run.objects.create(
                runner=identity,
                item=item,
                state=Run.State.COMPLETED,
                stage=Run.Stage.FINISHED,
                finished_at=item.finished_at,
                result_status=QueueItem.Status.FAILED,
                native_outcome=outcome,
                error_summary=reason,
                claim_digest=token_digest(str(item.claim_token)),
                configuration_snapshot={
                    "execution_kind": "native",
                    "issue_intake_required": outcome == "needs_info",
                    "credential_references": [
                        {
                            "id": credential.pk,
                            "secret_version": credential.secret_version,
                        }
                    ],
                    "execution_policy": ExecutionPolicy(
                        validation_profile=ValidationChecks.AUTOMATIC
                    ).to_data(),
                    **(
                        {
                            "project_setup_version": PROJECT_SETUP_VERSION,
                            PROJECT_SETUP_RECIPE: "a" * 64,
                        }
                        if current
                        else {}
                    ),
                },
            )
            RunEvidence.objects.create(
                run=run, operation_id=uuid4(), kind="native_termination", payload={}
            )
            if outcome == "needs_info":
                save_browser_intake(
                    run,
                    {
                        "verdict": "needs_info",
                        "scope": "Define the registry cache fallback.",
                        "criteria": [],
                        "rationale": "The issue leaves the cache fallback policy open.",
                        "risk": "low",
                        "surfaces": [],
                        "questions": [
                            "Should the registry return cached data when an upstream request times out?"
                        ],
                    },
                )


def add_subscription_windows():
    from datetime import timedelta

    from credentials.models import Credential
    from django.utils import timezone
    from projects.models import Project
    from runner_control.configuration import shared_configuration
    from runner_control.gate_api import validate_report
    from runner_control.gate_models import RunnerGateEvidence
    from runner_control.models import RunnerIdentity
    from runner_control.settings_models import (
        RunnerSettings,
        TokenBudgetEntry,
        set_runner_token_budgets,
    )
    from runner_control.test_support import (
        approve_test_project,
        verify_fixture_subscription,
    )
    from viberr_runner.token_budgets import subscription_limits

    if RunnerSettings.objects.filter(name="Weekly subscription").exists():
        return
    source = Credential(
        name="Subscription fixture source", provider="github", kind="token"
    )
    source.set_secret("disposable-subscription-source-fixture")
    source.save()
    scenarios = []
    for index, (label, status, five_reserve) in enumerate(
        (
            ("Weekly subscription", "ready", 0),
            ("Incomplete usage", "missing", 0),
            ("Incompatible reserve", "conflict", 15),
            ("Staged subscription", "reserve", 25),
        ),
        start=10,
    ):
        runner = RunnerIdentity.objects.create(
            name=f"{label} worker", token_digest=f"{index:064x}"
        )
        account = Credential(name=label, provider="codex", kind="login")
        account.set_secret("managed-subscription-login")
        account.save()
        verify_fixture_subscription(account)
        profile = RunnerSettings.objects.create(
            name=label,
            identity=runner,
            enabled=True,
            paused=True,
            implementation_backend="codex",
            implementation_model="gpt-6.2-sol",
            implementation_credential=account,
            issue_credential=source,
        )
        specs = [
            ("weekly", "reserve", 40, 0),
            ("five_hour", "reserve", five_reserve, 0),
        ]
        if status == "reserve":
            specs.extend(
                [
                    ("weekly", "drain", 10, 1440),
                    ("weekly", "drain", 5, 720),
                    ("five_hour", "drain", 5, 30),
                ]
            )
        entries = [
            TokenBudgetEntry.objects.create(
                name=f"{label} {window} {kind} {offset}",
                window=window,
                kind=kind,
                remaining_percent=target,
                before_reset_minutes=offset,
            )
            for window, kind, target, offset in specs
        ]
        set_runner_token_budgets(profile, entries)
        project = Project.objects.create(
            name=label,
            repository_url=f"https://github.com/example/usage-{account.pk}",
            fix_issues=True,
        )
        approve_test_project(project, profile)
        scenarios.append((runner, account.pk, status))

    # The build output project is approved for the weekly subscription profile.
    add_build_outputs()
    now = timezone.now()
    for runner, account_id, status in scenarios:
        [configuration] = shared_configuration(runner)["profiles"]
        budget = configuration["accounts"][0]["token_budget"]
        staged = status == "reserve"
        windows = [
            (
                "weekly",
                10 if staged else 64,
                now + timedelta(hours=13 if staged else 48),
            )
        ]
        if staged:
            windows.append(("five_hour", 20, now + timedelta(minutes=20)))
        limits = {
            key: subscription_limits(budget, key, now, reset)
            for key, _, reset in windows
        }
        report = {
            "schema_version": 2,
            "allowed": False,
            "reasons": ["release_disabled"],
            "checked_at": now.isoformat(),
            "checkpoint": "idle",
            "run_id": None,
            "configuration_revision": configuration["revision"],
            "interval": None,
            "next_boundary": None,
            "next_check_at": (now + timedelta(minutes=5)).isoformat(),
            "reserve_enabled": True,
            "minimum_remaining_usage_percent": 0,
            "tasks_started": 0,
            "readings": [
                {
                    "backend": "codex",
                    "credential_id": account_id,
                    "status": status,
                    "token_budget": budget,
                    "windows": [
                        {
                            "window_id": key,
                            "remaining_percent": percent,
                            "observed_at": now.isoformat(),
                            "reset_at": reset.isoformat(),
                            "unit": "percent",
                            "status": (
                                "ready"
                                if percent > limits[key]["target_percent"]
                                else "reserve"
                            ),
                        }
                        for key, percent, reset in windows
                    ],
                    "window_limits": {} if status == "conflict" else limits,
                    **(
                        {"window_capability": "weekly_only"}
                        if status in {"ready", "conflict"}
                        else {}
                    ),
                }
            ],
        }
        validate_report(report)
        RunnerGateEvidence.objects.create(runner=runner, checked_at=now, report=report)


def add_shared_github_connection():
    from credentials.models import APISettings, Credential
    from django.utils import timezone
    from projects.models import Project
    from runner_control.models import RunnerIdentity
    from runner_control.settings_models import RunnerSettings
    from runner_control.test_support import (
        approve_test_project,
        verify_fixture_subscription,
    )

    identity, created = RunnerIdentity.objects.get_or_create(
        name="connection-reuse-fixture"
    )
    if not created:
        return
    github = Credential(name="Shared GitHub connection", kind=Credential.Kind.TOKEN)
    github.set_secret("shared-github-browser-fixture-secret")
    github.save()
    APISettings.objects.update_or_create(
        pk=1,
        defaults={"github_credential": github, "last_auto_sync_at": timezone.now()},
    )
    account = Credential(
        name="Shared connection preview subscription",
        provider=Credential.Provider.CODEX,
        kind=Credential.Kind.LOGIN,
    )
    account.set_secret("managed-subscription-login")
    account.save()
    verify_fixture_subscription(account)
    profile = RunnerSettings.objects.create(
        name="Shared GitHub profile",
        identity=identity,
        enabled=True,
        paused=True,
        implementation_backend=Credential.Provider.CODEX,
        implementation_credential=account,
        implementation_model="gpt-6.2-sol",
        review_model="gpt-6.2-sol",
        issue_credential=github,
        repository_credential=github,
    )
    for repository_id, viewport in enumerate(("desktop", "mobile"), start=982_271):
        project = Project.objects.create(
            name=f"Connection reuse {viewport}",
            repository_url=f"https://github.com/example/connection-reuse-{viewport}.git",
            base_branch="main",
            github_repository_id=repository_id,
            github_owner_id=982_270,
            review_prs=True,
        )
        approve_test_project(project, profile)


def add_saved_check_selections():
    from projects.models import Project

    for viewport in ("desktop", "mobile"):
        project, created = Project.objects.get_or_create(
            name=f"Saved unavailable checks {viewport}",
            repository_url=f"https://github.com/example/saved-checks-{viewport}.git",
        )
        if created:
            # Seed the state left by a retired recipe without submitting it as a new choice.
            Project.objects.filter(pk=project.pk).update(
                validation_profile="archived-browser-fixture-recipe"
            )


def main():
    if os.environ.get("VIBERR_DISPOSABLE_ACCEPTANCE") != "1":
        raise RuntimeError("Automatic checks fixtures require disposable acceptance.")

    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "viberr_app.settings")
    django.setup()
    from django.db import transaction
    from django.utils import timezone
    from projects.models import Project, ValidationChecks
    from runner_control.models import Run, RunEvidence, RunnerIdentity
    from work_queue.models import QueueItem

    source_digest = "a" * 64
    plan_digest = "b" * 64
    report = {
        "schema_version": 1,
        "source_digest": source_digest,
        "plan_digest": plan_digest,
        "state": "failed",
        "reason": "The watch test command exited with status 1.",
        "tools": [
            {"name": "go", "version": "1.25.5", "sha256": "c" * 64},
            {"name": "node", "version": "22.17.0", "sha256": "d" * 64},
        ],
        "checks": [
            {
                "cwd": "api",
                "argv": ["${TOOLS}/bin/go", "test", "./..."],
                "state": "passed",
                "exit_code": 0,
                "evidence": [
                    {
                        "kind": "junit",
                        "path": "scratch/go-tests.xml",
                        "sha256": "e" * 64,
                        "bytes": 480,
                        "tests": 6,
                        "skipped": 0,
                        "failures": 0,
                        "errors": 0,
                    }
                ],
            },
            {
                "cwd": "watch",
                "argv": ["${TOOLS}/bin/node", "--test"],
                "state": "failed",
                "exit_code": 1,
                "evidence": [],
                "reason": "The watch interval assertion failed.",
            },
        ],
    }
    with transaction.atomic():
        add_issue_assessments()
        add_queue_readiness()
        add_subscription_windows()
        add_shared_github_connection()
        add_saved_check_selections()
        project, created = Project.objects.get_or_create(
            name="Automatic checks example",
            repository_url="https://github.com/example/automatic-checks.git",
            defaults={"validation_profile": ValidationChecks.AUTOMATIC},
        )
        if not created:
            return
        identity = RunnerIdentity.objects.create(
            name="automatic-checks-fixture", enabled=False, token_digest="f" * 64
        )
        item = QueueItem.objects.create(
            project=project,
            title="Verify API and watch tests",
            status="failed",
            finished_at=timezone.now(),
        )
        run = Run.objects.create(
            runner=identity,
            item=item,
            state="completed",
            stage="finished",
            finished_at=timezone.now(),
            result_status="failed",
            native_status={"validation_status": "failed", "repair_count": 1},
            native_outcome="failed",
            configuration_snapshot={
                "execution_kind": "native",
                "execution_policy": {"validation_profile": ValidationChecks.AUTOMATIC},
            },
        )
        RunEvidence.objects.create(
            run=run,
            operation_id=uuid4(),
            kind="native_validation",
            payload={
                "state": "failed",
                "purpose": "builder",
                "source_digest": source_digest,
                "automatic": {"plan_digest": plan_digest},
                "automatic_checks": report,
            },
        )
        add_missing_inputs(project, identity)
        add_project_setup_history(project, identity)
        add_visual_review(project, identity)
        add_retained_history()


if __name__ == "__main__":
    main()
