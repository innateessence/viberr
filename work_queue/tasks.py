import logging
import uuid
from datetime import timedelta

from django.db.models import Q
from django.db import transaction
from django.utils import timezone

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.views.decorators.debug import sensitive_variables

from credentials.models import APISettings, Credential
from projects.models import Project
from runner_control.settings_models import RunnerSettings

from .github import GitHubAPIError, repository_issues, repository_metadata
from .models import QueueItem
from .services import (
    claim_auto_sync,
    import_issue,
    accept_repository_observation,
    reconcile_issue_selection,
    repository_authority_state,
    verify_repository_authority,
    verify_sync_lease,
)

logger = logging.getLogger(__name__)
SKIPPED = {"projects": 0, "created": 0, "failed": 0, "skipped": True}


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


@sensitive_variables()
def import_auto_issues(scheduled=False, checkpoint=None):
    with transaction.atomic():
        RunnerSettings.objects.select_for_update().filter(pk=1).first()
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
        if scheduled and not claim_auto_sync(saved):
            return SKIPPED.copy()
    result = {"projects": 0, "created": 0, "failed": 0, "skipped": False}
    monitored = Project.objects.filter(monitored=True, fix_issues=True)
    for project in monitored.iterator():
        if checkpoint is not None:
            checkpoint()
        if not import_credential_is_current(saved, credential):
            break
        now = timezone.now()
        available = Q(sync_lock_until__isnull=True) | Q(sync_lock_until__lte=now)
        ready = Q(sync_not_before__isnull=True) | Q(sync_not_before__lte=now)
        lock = uuid.uuid4()
        matching = monitored.filter(pk=project.pk).filter(available, ready)
        if not matching.update(
            sync_lock_token=lock,
            sync_lock_until=now + timedelta(minutes=10),
            sync_attempt_at=now,
        ):
            continue
        owned = monitored.filter(pk=project.pk, sync_lock_token=lock)
        expected_authority = repository_authority_state(project)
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
                verify_sync_lease(current, lock)
                verify_repository_authority(current, expected_authority)
                QueueItem.objects.filter(
                    project=project,
                    source="github",
                    github_repository_id__isnull=True,
                    issue_repository=project.repository_url,
                ).update(
                    github_repository_id=repository["repository_id"],
                    issue_repository=repository["repository_url"],
                )
                project = accept_repository_observation(
                    project=current, repository=repository, expected=expected_authority
                )
            expected_authority = repository_authority_state(project)
            etags = project.sync_etags.copy()
            competing_pulls = {}

            def renew_sync_lease():
                if checkpoint is not None:
                    checkpoint()
                verify_import_credential(saved, credential)
                observed_at = timezone.now()
                if not owned.filter(sync_lock_until__gt=observed_at).update(
                    sync_lock_until=observed_at + timedelta(minutes=10)
                ):
                    raise GitHubAPIError("Project synchronization lease expired.")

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
            with transaction.atomic():
                verify_import_credential(saved, credential, lock=True)
                current = Project.objects.select_for_update().get(pk=project.pk)
                verify_sync_lease(current, lock)
                verify_repository_authority(current, expected_authority)
                current.sync_error = ""
                reconcile_issue_selection(current, competing_pulls)
                owned.update(
                    sync_success_at=timezone.now(),
                    sync_etags=etags,
                    sync_error="",
                    sync_not_before=None,
                )
        except Project.DoesNotExist:
            continue
        except (GitHubAPIError, ValidationError) as exc:
            retry = getattr(exc, "retry_at", None) or timezone.now() + timedelta(
                seconds=60
            )
            if owned.update(
                sync_error="GitHub synchronization failed; source execution is waiting.",
                sync_not_before=retry,
            ):
                logger.warning(
                    "Auto issue import failed for project %s; check API access and retry next scheduled sync.",
                    project.pk,
                )
                result["failed"] += 1
            continue
        finally:
            Project.objects.filter(pk=project.pk, sync_lock_token=lock).update(
                sync_lock_token=None, sync_lock_until=None
            )
        result["projects"] += 1
    if result["projects"] and not result["failed"]:
        with transaction.atomic():
            RunnerSettings.objects.select_for_update().get(pk=1)
            if import_credential_is_current(saved, credential):
                APISettings.objects.filter(pk=saved.pk).update(
                    last_auto_sync_success_at=timezone.now()
                )
    logger.info(
        "Issue sync finished. Projects synced: %s. New items: %s. Failed projects: %s.",
        result["projects"],
        result["created"],
        result["failed"],
    )
    return result
