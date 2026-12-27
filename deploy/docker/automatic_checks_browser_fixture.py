"""Save synthetic Automatic check results for disposable browser checks."""

import os
from uuid import uuid4


def add_missing_inputs(project, identity):
    from credentials.models import Credential
    from django.utils import timezone
    from runner_control.factory_models import FactoryArtifact
    from runner_control.models import ContextSnapshot, Run, RunEvidence
    from viberr_runner.factory_contract import artifact_document
    from viberr_runner.native_contract import digest
    from work_queue.models import QueueItem

    segment = "fixture-redaction-segment"
    missing = f"watch/{segment}/check.sh"
    context_document = {"execution_kind": "native"}
    context_id = uuid4()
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
        context_reference=str(context_id),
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
    operation = uuid4()
    intake = artifact_document(
        run_id=str(run.pk),
        operation_id=str(operation),
        role="intake",
        round=1,
        context_id=str(context_id),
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
        payload={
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
    RunEvidence.objects.create(
        run=run,
        operation_id=uuid4(),
        kind="native_workspace",
        payload={
            "context_id": str(context_id),
            "attempt": 0,
            "source_digest": "8" * 64,
            "workspace": {"commit_sha": "9" * 40, "tree_sha": "a" * 40},
            "missing_automatic_inputs": [missing],
        },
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


if __name__ == "__main__":
    main()
