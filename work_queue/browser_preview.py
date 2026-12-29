"""Disposable fixtures for the Docker UI browser check; never use production data."""

import os
from uuid import uuid4, uuid5


def subscription_fixtures():
    from credentials.models import Credential, SubscriptionLogin
    from runner_control.settings_models import (
        RunnerSchedule,
        RunnerSettings,
        TokenBudgetEntry,
        set_runner_token_budgets,
    )

    weekly = TokenBudgetEntry.objects.create(
        name="Weekly reserve", window="weekly", kind="reserve", remaining_percent=40
    )
    five_hour = TokenBudgetEntry.objects.create(
        name="Keep five-hour allowance",
        window="five_hour",
        kind="reserve",
        remaining_percent=25,
    )
    weekly_drain = TokenBudgetEntry.objects.create(
        name="Use full weekly allowance",
        window="weekly",
        kind="drain",
        remaining_percent=0,
        before_reset_minutes=720,
    )
    early_drain = TokenBudgetEntry.objects.create(
        name="Start weekly drain",
        window="weekly",
        kind="drain",
        remaining_percent=10,
        before_reset_minutes=1440,
    )
    late_five_hour = TokenBudgetEntry.objects.create(
        name="Use expiring five-hour allowance",
        window="five_hour",
        kind="drain",
        remaining_percent=5,
        before_reset_minutes=30,
    )
    connections = []
    for name, provider in (
        ("Team Codex", "codex"),
        ("Another Codex sign-in", "codex"),
        ("Migrated Claude subscription", "claude"),
    ):
        credential = Credential(name=name, provider=provider, kind="login")
        credential.set_secret("managed-subscription-login")
        credential.save()
        connections.append(credential)
    fingerprint = "4382167a" * 8
    for credential, owner in zip(connections[:2], (True, False)):
        SubscriptionLogin.objects.create(
            credential_id=credential.pk,
            provider=credential.provider,
            account=fingerprint,
            account_owner=owner,
            available=owner,
        )
    schedule = RunnerSchedule.objects.create(
        name="Weekday mornings",
        schedule_mode="windows",
        timezone="America/Los_Angeles",
        windows=[{"days": [0, 1, 2, 3, 4], "start": "08:00", "end": "12:00"}],
    )
    profile = RunnerSettings.objects.create(
        name="Subscription example",
        schedule=schedule,
        tasks_per_turn=6,
        implementation_credential=connections[0],
        implementation_backend="codex",
    )
    set_runner_token_budgets(
        profile, [weekly, five_hour, weekly_drain, early_drain, late_five_hour]
    )


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "viberr_app.settings")
    import django

    django.setup()
    from django.core.management import call_command
    from django.db import connection
    from django.utils import timezone
    from credentials.models import APISettings, Credential
    from projects.access import approved_recipients, runner_choices
    from projects.models import Project, ProjectMode
    from work_queue.models import QueueItem
    from runner_control.models import Run, RunEvidence, RunnerIdentity
    from runner_control.settings_models import RunnerSettings
    from runner_control.test_support import verify_fixture_subscription
    from viberr_runner.native_contract import delivery_record

    database = connection.settings_dict
    if database["NAME"] != "viberr_ui" or database["HOST"] != "viberr-ui-check-db":
        raise RuntimeError(
            "UI fixtures require the isolated viberr-ui-check-db database."
        )
    call_command("migrate", verbosity=0, interactive=False)
    subscription_fixtures()
    project = Project.objects.create(
        name="Viberr UI preview",
        repository_url="https://github.com/example/ui",
        mode=ProjectMode.CONTRIBUTE,
        fix_issues=True,
        publish_prs=True,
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
    account = Credential(
        name="Studio subscription",
        provider=Credential.Provider.CODEX,
        kind=Credential.Kind.LOGIN,
    )
    account.set_secret("managed-subscription-login")
    account.save()
    verify_fixture_subscription(account)
    source = Credential(name="Studio source reader", kind=Credential.Kind.TOKEN)
    source.set_secret("fixture-reader-secret-8")
    source.save()
    writer = Credential(name="Studio release publisher", kind=Credential.Kind.TOKEN)
    writer.set_secret("fixture-writer-secret-8")
    writer.save()
    importer = Credential(name="Studio issue discovery", kind=Credential.Kind.TOKEN)
    importer.set_secret("fixture-discovery-secret-8")
    importer.save()
    APISettings.objects.update_or_create(
        pk=1,
        defaults={"github_credential": importer, "last_auto_sync_at": timezone.now()},
    )
    reserved = Credential(name="Studio reserved token", kind=Credential.Kind.TOKEN)
    reserved.set_secret("fixture-reserved-secret-8")
    reserved.save()
    RunnerSettings.objects.filter(pk=1).update(
        name="Studio review profile",
        identity=runner,
        enabled=True,
        implementation_backend="codex",
        implementation_credential=account,
        implementation_model="gpt-5.4",
        review_model="gpt-5.4-mini",
        issue_credential=source,
        repository_credential=writer,
    )
    pending_identity = RunnerIdentity.objects.create(name="studio-secondary-worker")
    RunnerSettings.objects.create(
        name="Studio secondary profile",
        budget_conflict=True,
        identity=pending_identity,
        enabled=True,
        implementation_backend=Credential.Provider.CLAUDE,
        implementation_model="claude-sonnet-4-6",
        implementation_credential=Credential.objects.get(
            name="Migrated Claude subscription"
        ),
        issue_credential=source,
    )
    project.runner_approvals = approved_recipients(runner_choices(project), ["1"])
    project.save(update_fields=["runner_approvals"])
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
        "branch": "viberr/queue-filters",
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
        mode=ProjectMode.PRIVATE,
        monitored=True,
        review_prs=True,
        credential=reserved,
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
