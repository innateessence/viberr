from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from credentials.models import (
    APISettings,
    Credential,
    CredentialSecretVersion,
    RunnerPreflightGrant,
)
from credentials.references import snapshot_credential_ids
from credentials.signals import selected_run_references
from projects.models import Project
from vibearr_runner.native_contract import PUBLICATION_WINDOW
from work_queue.models import QueueItem

from .configuration import configuration_for_settings, runner_settings
from .models import Run, RunEvidence
from .services import (
    ISSUE_FILING_DISPATCH,
    ISSUE_FILING_RESULT,
    REVIEW_FEEDBACK_DISPATCH,
    REVIEW_FEEDBACK_RESULT,
    lock_controller,
)
from .settings_models import ProjectRunnerSettings, RunnerSchedule, RunnerSettings


def lock_configuration():
    lock_controller()
    runner_settings()
    RunnerSettings.objects.select_for_update().get(pk=1)


@transaction.atomic
def delete_runner(settings_id):
    lock_configuration()
    saved = RunnerSettings.objects.select_for_update().get(pk=settings_id)
    if saved.pk == 1:
        raise ValidationError("The default code runner record cannot be deleted.")
    require_profile_settled(saved.pk)
    saved.delete()


def require_profile_settled(profile_id):
    from .native_services import resolved

    pinned = Q(configuration_snapshot__runner_configuration_id=profile_id)
    legacy = Q(runner__configuration__pk=profile_id) & (
        Q(configuration_snapshot__runner_configuration_id__isnull=True)
        | Q(configuration_snapshot__runner_configuration_id=None)
    )
    if Run.objects.filter(pinned | legacy, state=Run.State.ACTIVE).exists():
        raise ValidationError(
            "Stop and reconcile this profile's active work before deleting it."
        )
    runs = Run.objects.filter(pinned)
    # Optional publication cannot resume once reporting was acknowledged or its window has elapsed.
    reconcilable = runs.filter(
        retention__reporting_acknowledged_at__isnull=True
    ).exclude(finished_at__lt=timezone.now() - PUBLICATION_WINDOW)
    for dispatch, result in (
        (REVIEW_FEEDBACK_DISPATCH, REVIEW_FEEDBACK_RESULT),
        (ISSUE_FILING_DISPATCH, ISSUE_FILING_RESULT),
    ):
        settled = RunEvidence.objects.filter(
            run_id=OuterRef("run_id"),
            kind=result,
            payload__outcome__in=("posted", "rejected", "unknown"),
        )
        if (
            RunEvidence.objects.filter(run__in=reconcilable, kind=dispatch)
            .filter(~Exists(settled))
            .exists()
        ):
            raise ValidationError(
                "Resolve this profile's pending publication before deleting it."
            )
    for run in runs.filter(
        evidence__kind="native_intent", evidence__payload__kind="delivery"
    ).distinct():
        _, publications = resolved(run)
        intents = run.evidence.filter(kind="native_intent", payload__kind="delivery")
        if any(str(entry.operation_id) not in publications for entry in intents):
            raise ValidationError(
                "Resolve this profile's pending publication before changing its assignment."
            )


@transaction.atomic
def delete_schedule(schedule_id, replacement_id=None):
    lock_configuration()
    saved = RunnerSchedule.objects.select_for_update().get(pk=schedule_id)
    if saved.pk == 1:
        raise ValidationError(
            "The default Always on schedule is required for new runners and cannot be deleted."
        )
    runners = list(RunnerSettings.objects.filter(schedule=saved))
    if runners:
        replacement = (
            RunnerSchedule.objects.filter(pk=replacement_id)
            .exclude(pk=saved.pk)
            .first()
        )
        if replacement is None:
            raise ValidationError(
                "Choose another schedule for the assigned code runners before deleting this schedule."
            )
        for runner in runners:
            RunnerSettings.objects.filter(pk=runner.pk).update(schedule=replacement)
            runner.schedule = replacement
    saved.delete()


@transaction.atomic
def delete_project(project_id):
    lock_configuration()
    project = Project.objects.select_for_update().get(pk=project_id)
    running = QueueItem.objects.filter(
        project=project, status=QueueItem.Status.RUNNING
    ).exists()
    if (
        running
        or Run.objects.filter(item__project=project, state=Run.State.ACTIVE).exists()
    ):
        raise ValidationError(
            "Stop and reconcile this project's running work before deleting it."
        )
    now = timezone.now()
    QueueItem.objects.filter(project=project).update(deleted_at=now)
    ProjectRunnerSettings.objects.filter(project=project).delete()
    Project.objects.filter(pk=project.pk).update(
        deleted_at=now,
        monitored=False,
        mode="observe",
        fix_issues=False,
        publish_prs=False,
        publish_reviews=False,
        file_issues=False,
        runner_approvals={},
        credential=None,
        sync_lock_token=None,
        sync_lock_until=None,
    )


@transaction.atomic
def delete_credential(credential_id):
    lock_configuration()
    saved = Credential.objects.select_for_update().get(pk=credential_id)
    active = Run.objects.filter(state=Run.State.ACTIVE).only("configuration_snapshot")
    if any(
        saved.pk in snapshot_credential_ids(run.configuration_snapshot)
        for run in active
    ):
        raise ValidationError(
            "Stop and reconcile active work using this credential before deleting it."
        )
    if APISettings.objects.filter(github_credential=saved).exists():
        Project.objects.select_for_update().filter(credential__isnull=True).update(
            monitored=False, sync_lock_token=None, sync_lock_until=None
        )
    for field in ("github_credential",):
        APISettings.objects.filter(**{field: saved}).update(**{field: None})
    Project.objects.select_for_update().filter(credential=saved).update(
        credential=None, monitored=False, sync_lock_token=None, sync_lock_until=None
    )
    for field in ("issue_credential", "repository_credential"):
        RunnerSettings.objects.filter(**{field: saved}).update(
            **{field: None, "enabled": False, "paused": True}
        )
    for settings in ProjectRunnerSettings.objects.select_for_update():
        overrides = dict(settings.overrides)
        for field, entry in overrides.items():
            if (
                field.endswith("credential_id")
                and entry.get("mode") == "replace"
                and entry.get("value") == saved.pk
            ):
                overrides[field] = {"mode": "clear"}
        if overrides != settings.overrides:
            ProjectRunnerSettings.objects.filter(pk=settings.pk).update(
                overrides=overrides
            )
    clear_model_connection(saved.pk)
    RunnerPreflightGrant.objects.filter(credential=saved).delete()
    retained = next(selected_run_references({saved.pk}), None) is not None
    if retained:
        if saved.kind == Credential.Kind.LOGIN:
            from credentials.browser_login import queue_cleanup

            queue_cleanup(saved, timezone.now())
        Credential.objects.filter(pk=saved.pk).update(
            deleted_at=timezone.now(), revoked_at=saved.revoked_at or timezone.now()
        )
        return
    CredentialSecretVersion.objects.filter(credential=saved).delete()
    saved.delete()


def clear_model_connection(reference):
    profiles = RunnerSettings.objects.filter(
        Q(implementation_credential_id=reference)
        | Q(review_credential_id=reference)
        | Q(analysis_credential_id=reference)
    )
    modes = RunnerSettings.RouteMode
    for profile in profiles:
        changes = {}
        fixes_remain = profile.implementation_enabled
        if profile.implementation_credential_id == reference:
            profile.implementation_credential_id = None
            changes["implementation_credential_id"] = None
            dependent_stages = ["implementation"] + [
                stage
                for stage in ("review", "analysis")
                if getattr(profile, f"{stage}_mode") == modes.INHERIT
            ]
            fixes_remain = fixes_remain and any(
                project["sources"]["implementation_credential_id"] == "replace"
                and any(project["route_approved"][stage] for stage in dependent_stages)
                for project in configuration_for_settings(profile, read_only=True)[
                    "projects"
                ]
            )
            changes["implementation_enabled"] = fixes_remain
        independent_routes = False
        for stage in ("review", "analysis"):
            field = f"{stage}_credential_id"
            selected = getattr(profile, field)
            mode_field = f"{stage}_mode"
            mode = getattr(profile, mode_field)
            if selected == reference:
                changes[field] = None
            if (mode == modes.INHERIT and not fixes_remain) or (
                mode == modes.EXPLICIT and selected == reference
            ):
                changes[mode_field] = modes.DISABLED
            elif mode == modes.EXPLICIT and selected:
                independent_routes = True
        if not (fixes_remain or independent_routes):
            changes.update(enabled=False, paused=True)
        RunnerSettings.objects.filter(pk=profile.pk).update(**changes)
