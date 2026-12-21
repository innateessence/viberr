"""Disposable fixtures for the Docker UI browser check; never use production data."""

import os
from uuid import uuid4, uuid5


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "vibearr_app.settings")
    import django

    django.setup()
    from django.core.management import call_command
    from django.db import connection
    from django.utils import timezone
    from projects.models import Project
    from work_queue.models import QueueItem
    from runner_control.models import Run, RunEvidence, RunnerIdentity
    from vibearr_runner.native_contract import delivery_record

    database = connection.settings_dict
    if database["NAME"] != "vibearr_ui" or database["HOST"] != "vibearr-ui-check-db":
        raise RuntimeError(
            "UI fixtures require the isolated vibearr-ui-check-db database."
        )
    call_command("migrate", verbosity=0, interactive=False)
    project = Project.objects.create(
        name="Vibearr UI preview", repository_url="https://github.com/example/ui"
    )
    QueueItem.objects.create(
        project=project, title="Add keyboard shortcuts to the queue", priority="high"
    )
    active = QueueItem.objects.create(
        project=project,
        title="Improve queue navigation",
        status="running",
        priority="high",
    )
    completed = QueueItem.objects.create(
        project=project,
        title="Preserve queue filters between views",
        status="succeeded",
    )
    QueueItem.objects.create(
        project=project,
        title="Handle malformed queue filters",
        status="failed",
        error_summary="Validation failed: expected four visible statuses.",
    )
    runner = RunnerIdentity.objects.create(
        name="docker-worker-preview", token_digest="x" * 64
    )
    Run.objects.create(
        runner=runner,
        item=active,
        state="active",
        active_slot=1,
        stage="waiting",
        configuration_snapshot={"execution_kind": "native"},
        wait_reason="Waiting for required CI checks",
        heartbeat_at=timezone.now(),
        native_status={
            "validation_status": "passed",
            "repair_count": 1,
            "detail": "Candidate tests passed. Waiting for remote CI before delivery completes.",
        },
    )
    delivered = Run.objects.create(
        runner=runner,
        item=completed,
        state="completed",
        stage="finished",
        result_status="succeeded",
        native_outcome="succeeded",
        result_url="https://github.com/example/ui/pull/7",
        finished_at=timezone.now(),
        configuration_snapshot={"execution_kind": "native"},
        native_status={"validation_status": "passed", "repair_count": 0},
    )
    workspace = {
        "repository": "example/ui",
        "repository_id": 30,
        "base_branch": "main",
        "branch": "vibearr/queue-filters",
        "base_revision": "a" * 40,
        "tree_sha": "b" * 40,
        "commit_sha": "c" * 40,
    }
    RunEvidence.objects.create(
        run=delivered,
        operation_id=uuid4(),
        kind="native_delivery",
        payload=delivery_record(
            intent_ids=[str(uuid4()), str(uuid4())],
            workspace_id=str(uuid4()),
            publication_id=str(uuid4()),
            workspace=workspace,
            pushed_sha=workspace["commit_sha"],
            pull_request={
                "number": 7,
                "repository_id": 30,
                "url": "https://github.com/example/ui/pull/7",
                "base": workspace["base_branch"],
                "head": workspace["branch"],
                "head_sha": workspace["commit_sha"],
            },
        ),
    )
    review_project = Project.objects.create(
        name="Community player",
        repository_url="https://github.com/example/player",
        monitored=True,
        review_prs=True,
        github_repository_id=40,
        github_owner_id=41,
    )
    revision = {
        "repository_id": 40,
        "repository_owner_id": 41,
        "number": 17,
        "pull_id": 42,
        "base_ref": "main",
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "head_ref": "patch",
        "head_repository_id": 43,
        "head_owner_id": 44,
        "draft": False,
    }
    review = QueueItem.objects.create(
        project=review_project,
        source=QueueItem.Source.PULL,
        title="Review PR #17",
        pull_number=17,
        github_repository_id=40,
        status=QueueItem.Status.SUCCEEDED,
        source_metadata=revision,
        source_snapshot=revision,
    )
    run = Run.objects.create(
        runner=runner,
        item=review,
        state=Run.State.COMPLETED,
        stage=Run.Stage.FINISHED,
        result_status=QueueItem.Status.SUCCEEDED,
        native_outcome="reviewed",
        finished_at=timezone.now(),
        source_snapshot=revision,
        configuration_snapshot={
            "execution_kind": "native",
            "project_id": review_project.pk,
            "project_name": review_project.name,
            "repository_url": review_project.repository_url,
            "review": revision,
            "source_policy": {"repository_id": 40, "owner_id": 41},
        },
    )
    RunEvidence.objects.create(
        run=run,
        operation_id=uuid5(run.pk, "review_input"),
        kind="review_input",
        payload={
            "source_digest": "f" * 64,
            "lines": {"player/playlist.py": {"side": "right", "ranges": [[12, 12]]}},
        },
    )
    RunEvidence.objects.create(
        run=run,
        operation_id=uuid4(),
        kind="review_report",
        payload={
            "findings": [
                {
                    "path": "player/playlist.py",
                    "line": 12,
                    "impact": "An empty playlist crashes on import.",
                    "evidence": "The first item is read before the list length is checked.",
                    "sensitive": False,
                }
            ]
        },
    )
    call_command("runserver", "0.0.0.0:8000", use_reloader=False)


if __name__ == "__main__":
    main()
