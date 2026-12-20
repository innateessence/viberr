import logging
import uuid
from datetime import timedelta

from django.db.models import Q
from django.db import transaction
from django.utils import timezone

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.views.decorators.debug import sensitive_variables

from credentials.models import APISettings, Credential
from projects.models import Project, ValidationChecks
from runner_control.settings_models import RunnerSettings

from .github import (
    GitHubAPIError,
    GitHubRepositoryChanged,
    fetch_analysis_revision,
    repository_issues,
    repository_metadata,
    review_pulls,
)
from .models import ImportJob, QueueItem
from .services import (
    accept_repository_observation,
    bind_legacy_issues,
    claim_auto_sync,
    import_issue,
    reconcile_analysis,
    reconcile_issue_selection,
    reconcile_review_pulls,
    repository_authority_state,
    verify_repository_authority,
    verify_sync_lease,
)

logger = logging.getLogger(__name__)
SKIPPED = {"projects": 0, "created": 0, "failed": 0, "skipped": True}
ISSUE_SYNC_ERROR = "GitHub synchronization failed; source execution is waiting."


def import_credential_is_current(saved, credential):
    return APISettings.objects.filter(
        pk=saved.pk,
        github_credential_id=credential.pk,
        github_credential__secret_version=credential.secret_version,
        github_credential__revoked_at__isnull=True,
        github_credential__deleted_at__isnull=True,
    ).exists()


def verify_import_credential(saved, credential, *, lock=False):
    if lock:
        # Selection, rotation, and deletion use the same settings lock.
        RunnerSettings.objects.select_for_update().get(pk=1)
    if not import_credential_is_current(saved, credential):
        raise GitHubAPIError(
            "The selected GitHub import credential changed or was revoked."
        )


def analysis_discovery_due(project, now, *, scheduled):
    return (
        scheduled
        and project.analysis_monitoring_enabled
        and project.validation_profile == ValidationChecks.STDLIB
        and (
            not project.sync_analysis_not_before
            or project.sync_analysis_not_before <= now
        )
    )


def monitored_for_sync(now, *, scheduled):
    workflows = Q(fix_issues=True) | Q(review_prs=True)
    if scheduled:
        workflows |= Q(
            analyze_project=True, validation_profile=ValidationChecks.STDLIB
        ) & (
            Q(sync_analysis_not_before__isnull=True)
            | Q(sync_analysis_not_before__lte=now)
        )
    return Project.objects.filter(workflows, monitored=True)


def sync_ready(now):
    available = Q(sync_lock_until__isnull=True) | Q(sync_lock_until__lte=now)
    ready = Q(sync_not_before__isnull=True) | Q(sync_not_before__lte=now)
    return available & ready


def import_project_token(job):
    # Keep the project lock distinct from the durable job's renewal token.
    return uuid.uuid5(uuid.NAMESPACE_OID, f"vibearr-import-project:{job.lease_token}")


def lock_import_owner(job):
    active = (
        ImportJob.objects.select_for_update()
        .filter(
            pk=job.pk,
            status=ImportJob.Status.RUNNING,
            lease_token=job.lease_token,
        )
        .first()
    )
    if (
        active is None
        or active.lease_until is None
        or active.lease_until <= timezone.now()
    ):
        return None
    return active


def claim_scheduled_import(saved, job):
    if job is None:
        return claim_auto_sync(saved)
    active = lock_import_owner(job)
    if active is None:
        return False
    now = timezone.now()
    if not claim_auto_sync(saved, now=now):
        return (
            active.sync_attempt_at is not None
            and saved.last_auto_sync_at == active.sync_attempt_at
        )
    active.sync_attempt_at = now
    active.save(update_fields=["sync_attempt_at"])
    return True


@sensitive_variables()
def import_auto_issues(scheduled=False, checkpoint=None, *, job=None):
    with transaction.atomic():
        RunnerSettings.objects.select_for_update().filter(pk=1).first()
        now = timezone.now()
        monitored = monitored_for_sync(now, scheduled=scheduled)
        if scheduled and not monitored.filter(sync_ready(now)).exists():
            return SKIPPED.copy()
        saved = (
            APISettings.objects.select_related("github_credential").filter(pk=1).first()
        )
        credential = saved.github_credential if saved else None
        if credential is None or credential.revoked_at or credential.deleted_at:
            logger.info(
                "Auto issue import skipped: select an available GitHub API credential in Settings."
            )
            return SKIPPED.copy()
        if (
            credential.provider != Credential.Provider.GITHUB
            or credential.kind != Credential.Kind.TOKEN
        ):
            logger.error(
                "Auto issue import skipped: the selected credential must be a GitHub token."
            )
            return SKIPPED.copy()
        try:
            token = credential.get_secret()["secret"]
        except (ImproperlyConfigured, ValidationError):
            logger.error(
                "Auto issue import skipped: unable to decrypt the selected credential."
            )
            return SKIPPED.copy()
        if scheduled and not claim_scheduled_import(saved, job):
            return SKIPPED.copy()
    result = {"projects": 0, "created": 0, "failed": 0, "skipped": False}
    for project in monitored.iterator():
        if checkpoint is not None:
            checkpoint()
        lock = (
            import_project_token(job) if scheduled and job is not None else uuid.uuid4()
        )
        expected_authority = repository_authority_state(project)
        with transaction.atomic():
            RunnerSettings.objects.select_for_update().get(pk=1)
            if not import_credential_is_current(saved, credential):
                break
            if job is not None and lock_import_owner(job) is None:
                raise RuntimeError("Issue import ownership expired.")
            now = timezone.now()
            matching = monitored.filter(
                pk=project.pk,
                fix_issues=project.fix_issues,
                review_prs=project.review_prs,
                analyze_project=project.analyze_project,
                updated_at=project.updated_at,
                **expected_authority,
            ).filter(sync_ready(now))
            if not matching.update(
                sync_lock_token=lock,
                sync_lock_until=now + timedelta(minutes=10),
                sync_attempt_at=now,
            ):
                continue
        owned = monitored.filter(pk=project.pk, sync_lock_token=lock)
        discover_analysis = analysis_discovery_due(project, now, scheduled=scheduled)
        try:
            verify_import_credential(saved, credential)
            repository = repository_metadata(
                project.repository_url, token, project.github_repository_id
            )
            if checkpoint is not None:
                checkpoint()
            if (
                project.github_repository_id
                and project.github_repository_id != repository["repository_id"]
            ):
                raise GitHubAPIError("Repository identity changed.")
            with transaction.atomic():
                verify_import_credential(saved, credential, lock=True)
                current = Project.objects.select_for_update().get(pk=project.pk)
                verify_sync_lease(current, lock, shared=True)
                verify_repository_authority(current, expected_authority)
                if current.issue_monitoring_enabled:
                    bind_legacy_issues(current, repository)
                project = accept_repository_observation(
                    project=current, repository=repository, expected=expected_authority
                )
            expected_authority = repository_authority_state(project)
            discover_analysis = analysis_discovery_due(
                project, timezone.now(), scheduled=scheduled
            )
            etags = project.sync_etags.copy()
            competing_pulls = {}

            def renew_sync_lease():
                if checkpoint is not None:
                    checkpoint()
                verify_import_credential(saved, credential)
                observed_at = timezone.now()
                if not owned.filter(
                    sync_lock_until__gt=observed_at, **expected_authority
                ).update(sync_lock_until=observed_at + timedelta(minutes=10)):
                    raise ValidationError("Project synchronization ownership changed.")

            issue_error = None
            if project.issue_monitoring_enabled:
                try:
                    for issue in repository_issues(
                        project.repository_url,
                        token,
                        etags=etags,
                        before_page=renew_sync_lease,
                        competing_pulls=competing_pulls,
                    ):
                        if checkpoint is not None:
                            checkpoint()
                        with transaction.atomic():
                            verify_import_credential(saved, credential, lock=True)
                            result["created"] += int(
                                import_issue(
                                    project=project,
                                    sync_lock_token=lock,
                                    expected_authority=expected_authority,
                                    repository_id=repository["repository_id"],
                                    **issue,
                                )
                            )
                except GitHubRepositoryChanged:
                    raise
                except GitHubAPIError as exc:
                    issue_error = exc
                    with transaction.atomic():
                        verify_import_credential(saved, credential, lock=True)
                        current = Project.objects.select_for_update().get(pk=project.pk)
                        verify_sync_lease(current, lock)
                        verify_repository_authority(current, expected_authority)
                        owned.update(sync_error=ISSUE_SYNC_ERROR)
            pulls = None
            review_error = None
            if (
                project.review_monitoring_enabled
                and issue_error
                and issue_error.rate_limited
            ):
                review_error = issue_error
            elif project.review_monitoring_enabled:
                try:
                    pulls = review_pulls(
                        repository, token, before_page=renew_sync_lease
                    )
                    if (
                        not pulls
                        and QueueItem.objects.filter(
                            project=project,
                            source=QueueItem.Source.PULL,
                            github_repository_id=project.github_repository_id,
                        )
                        .exclude(status=QueueItem.Status.CLOSED)
                        .exists()
                    ):
                        # An empty list has no base identity to verify against the canonical path.
                        renew_sync_lease()
                        observed = repository_metadata(
                            project.repository_url, token, project.github_repository_id
                        )
                        if observed != repository:
                            raise GitHubRepositoryChanged(
                                "Repository authority changed during review discovery."
                            )
                except GitHubRepositoryChanged:
                    raise
                except GitHubAPIError as exc:
                    review_error = exc
                if checkpoint is not None:
                    checkpoint()
            revision = None
            analysis_error = None
            if discover_analysis:
                rate_limit = next(
                    (
                        error
                        for error in (issue_error, review_error)
                        if error and error.rate_limited
                    ),
                    None,
                )
                if rate_limit:
                    analysis_error = rate_limit
                else:
                    try:
                        renew_sync_lease()
                        revision = fetch_analysis_revision(
                            repository,
                            project.base_branch,
                            token=token,
                            now=timezone.now(),
                        )
                    except GitHubAPIError as exc:
                        analysis_error = exc
                    if checkpoint is not None:
                        checkpoint()
            with transaction.atomic():
                verify_import_credential(saved, credential, lock=True)
                current = Project.objects.select_for_update().get(pk=project.pk)
                verify_sync_lease(current, lock, shared=True)
                verify_repository_authority(current, expected_authority)
                sync_fields = {}
                if project.issue_monitoring_enabled and issue_error is None:
                    verify_sync_lease(current, lock)
                    current.sync_error = ""
                    reconcile_issue_selection(current, competing_pulls)
                    sync_fields.update(sync_etags=etags, sync_error="")
                if project.review_monitoring_enabled:
                    sync_fields["sync_review_failed"] = review_error is not None
                    if pulls is not None and review_error is None:
                        result["created"] += reconcile_review_pulls(current, pulls)
                errors = [
                    error for error in (issue_error, review_error) if error is not None
                ]
                now = timezone.now()
                if discover_analysis:
                    if revision is not None:
                        try:
                            result["created"] += reconcile_analysis(current, revision)
                        except ValidationError:
                            analysis_error = GitHubAPIError(
                                "Project analysis source changed."
                            )
                    sync_fields.update(
                        sync_analysis_failed=analysis_error is not None,
                        sync_analysis_not_before=(
                            analysis_error.retry_at or now + timedelta(seconds=60)
                            if analysis_error
                            else None
                        ),
                    )
                if errors:
                    sync_fields.update(
                        sync_not_before=max(
                            error.retry_at or now + timedelta(seconds=60)
                            for error in errors
                        ),
                    )
                else:
                    sync_fields["sync_not_before"] = None
                    if (
                        not analysis_error
                        or project.issue_monitoring_enabled
                        or project.review_monitoring_enabled
                    ):
                        sync_fields["sync_success_at"] = now
                owned.update(**sync_fields)
        except Project.DoesNotExist:
            continue
        except (GitHubAPIError, ValidationError) as exc:
            retry = getattr(exc, "retry_at", None) or timezone.now() + timedelta(
                seconds=60
            )
            failure = {"sync_not_before": retry}
            if project.issue_monitoring_enabled:
                failure["sync_error"] = ISSUE_SYNC_ERROR
            if project.review_monitoring_enabled:
                failure["sync_review_failed"] = True
            if discover_analysis:
                failure["sync_analysis_failed"] = True
            if owned.filter(sync_lock_until__gt=timezone.now()).update(**failure):
                logger.warning(
                    "GitHub import failed for project %s; check API access and retry next scheduled sync.",
                    project.pk,
                )
                result["failed"] += 1
            continue
        finally:
            Project.objects.filter(pk=project.pk, sync_lock_token=lock).update(
                sync_lock_token=None, sync_lock_until=None
            )
        if (
            issue_error is not None
            or review_error is not None
            or analysis_error is not None
        ):
            logger.warning(
                "GitHub discovery failed for project %s; retry next scheduled sync.",
                project.pk,
            )
            result["failed"] += 1
            continue
        result["projects"] += 1
    if result["projects"] and not result["failed"]:
        with transaction.atomic():
            RunnerSettings.objects.select_for_update().get(pk=1)
            if import_credential_is_current(saved, credential):
                APISettings.objects.filter(pk=saved.pk).update(
                    last_auto_sync_success_at=timezone.now()
                )
    logger.info(
        "GitHub sync finished. Projects synced: %s. New items: %s. Failed projects: %s.",
        result["projects"],
        result["created"],
        result["failed"],
    )
    return result
