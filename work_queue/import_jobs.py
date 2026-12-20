"""PostgreSQL-backed issue import jobs shared by UI and scheduler."""

import logging
import threading
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import close_old_connections, transaction
from django.db.models import Case, Exists, Max, Q, Value, When
from django.db.models.functions import Greatest
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from credentials.models import APISettings, Credential
from projects.models import Project
from .models import ImportJob
from .tasks import (
    import_auto_issues,
    import_project_token,
    monitored_for_sync,
    sync_ready,
)


logger = logging.getLogger(__name__)
LEASE_SECONDS = 120
RETRY_SECONDS = 60
IMPORT_FAILURE = "Issue import failed."


def enqueue_import(*, scheduled=False):
    job, _created = ImportJob.objects.get_or_create(
        scheduled=scheduled,
        status=ImportJob.Status.QUEUED,
        defaults={"available_at": timezone.now()},
    )
    return job


def sync_interval_elapsed(settings, now):
    cutoff = now - timedelta(seconds=settings.auto_sync_interval_seconds)
    return settings.last_auto_sync_at is None or settings.last_auto_sync_at <= cutoff


def scheduled_projects_ready(now):
    return monitored_for_sync(now, scheduled=True).filter(sync_ready(now)).exists()


def recover_import(job, now, *, delay=0):
    earliest = now + timedelta(seconds=delay)
    if job.sync_attempt_at is None:
        retry = enqueue_import(scheduled=job.scheduled)
        if delay:
            ImportJob.objects.filter(
                pk=retry.pk, status=ImportJob.Status.QUEUED
            ).update(available_at=Greatest("available_at", Value(earliest)))
        return
    scan_retry = Case(
        When(fix_issues=False, review_prs=False, then="sync_analysis_not_before"),
        default=Value(earliest),
    )
    ready = Greatest(Value(earliest), "sync_lock_until", "sync_not_before", scan_retry)
    projects = Project.objects.filter(sync_lock_token=import_project_token(job))
    ready_at = projects.aggregate(ready_at=Max(ready, default=earliest))["ready_at"]
    queued, created = ImportJob.objects.select_for_update().get_or_create(
        scheduled=True,
        status=ImportJob.Status.QUEUED,
        defaults={"available_at": ready_at, "sync_attempt_at": job.sync_attempt_at},
    )
    if created:
        return
    if not delay and queued.sync_attempt_at is None:
        settings = APISettings.objects.filter(pk=1).first()
        if (
            settings
            and sync_interval_elapsed(settings, now)
            and scheduled_projects_ready(now)
        ):
            return
    ImportJob.objects.filter(pk=queued.pk, status=ImportJob.Status.QUEUED).filter(
        Q(sync_attempt_at__isnull=True) | Q(sync_attempt_at__lte=job.sync_attempt_at)
    ).update(
        sync_attempt_at=job.sync_attempt_at,
        available_at=Greatest("available_at", Value(ready_at)),
    )


@transaction.atomic
def claim_import():
    now = timezone.now()
    expired = ImportJob.objects.select_for_update(skip_locked=True).filter(
        status=ImportJob.Status.RUNNING,
        lease_until__lte=now,
    )
    for job in expired:
        job.status = ImportJob.Status.FAILED
        job.finished_at = now
        job.summary = {"error": "Import lease expired; retry queued."}
        job.save(update_fields=["status", "finished_at", "summary"])
        recover_import(job, now)
    now = timezone.now()
    job = (
        ImportJob.objects.select_for_update(skip_locked=True)
        .filter(
            status=ImportJob.Status.QUEUED,
            available_at__lte=now,
        )
        .order_by("available_at", "pk")
        .first()
    )
    if job is None:
        return None
    job.status = ImportJob.Status.RUNNING
    job.lease_token = uuid4()
    job.lease_until = now + timedelta(seconds=LEASE_SECONDS)
    job.attempts += 1
    job.save(update_fields=["status", "lease_token", "lease_until", "attempts"])
    return job


def renew_import(job):
    return (
        ImportJob.objects.filter(
            pk=job.pk,
            status=ImportJob.Status.RUNNING,
            lease_token=job.lease_token,
            lease_until__gt=timezone.now(),
        ).update(lease_until=timezone.now() + timedelta(seconds=LEASE_SECONDS))
        == 1
    )


def finish_import(job, summary, *, failed=False):
    return (
        ImportJob.objects.filter(
            pk=job.pk,
            status=ImportJob.Status.RUNNING,
            lease_token=job.lease_token,
            lease_until__gt=timezone.now(),
        ).update(
            status=ImportJob.Status.FAILED if failed else ImportJob.Status.SUCCEEDED,
            summary=summary,
            finished_at=timezone.now(),
            lease_until=None,
        )
        == 1
    )


def run_import(job):
    stopped = threading.Event()

    def heartbeat():
        try:
            while not stopped.wait(LEASE_SECONDS / 3):
                close_old_connections()
                if not renew_import(job):
                    return
                Path("/tmp/vibearr-scheduler-heartbeat").write_text(str(time.time()))
        finally:
            close_old_connections()

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:

        def checkpoint():
            if not ImportJob.objects.filter(
                pk=job.pk,
                status="running",
                lease_token=job.lease_token,
                lease_until__gt=timezone.now(),
            ).exists():
                raise RuntimeError("Issue import ownership expired.")

        summary = import_auto_issues(
            scheduled=job.scheduled, checkpoint=checkpoint, job=job
        )
        finish_import(job, summary)
    except Exception:
        with transaction.atomic():
            if finish_import(job, {"error": IMPORT_FAILURE}, failed=True):
                job.refresh_from_db(fields=["sync_attempt_at"])
                recover_import(job, timezone.now(), delay=RETRY_SECONDS)
                logger.warning("Issue import failed; retry queued.", exc_info=False)
    finally:
        stopped.set()
        thread.join(timeout=5)


@sensitive_variables()
def import_credential_usable(credential):
    try:
        credential.get_secret()
    except (ImproperlyConfigured, ValidationError):
        return False
    return True


def enqueue_scheduled_import(settings, now):
    queued = enqueue_import(scheduled=True)
    if queued.sync_attempt_at is None or queued.available_at <= now:
        return
    current = APISettings.objects.filter(
        pk=settings.pk, last_auto_sync_at=settings.last_auto_sync_at
    )
    recent_failure = ImportJob.objects.filter(
        scheduled=True,
        status=ImportJob.Status.FAILED,
        sync_attempt_at=queued.sync_attempt_at,
        finished_at__gt=now - timedelta(seconds=RETRY_SECONDS),
        summary__error=IMPORT_FAILURE,
    )
    # A due interval and ready project can supersede a deferred recovery.
    ImportJob.objects.filter(
        Exists(current),
        ~Exists(recent_failure),
        pk=queued.pk,
        status=ImportJob.Status.QUEUED,
        available_at__gt=now,
        sync_attempt_at=queued.sync_attempt_at,
    ).update(sync_attempt_at=None, available_at=now)


def tick():
    settings = APISettings.objects.filter(
        pk=1,
        github_credential__provider=Credential.Provider.GITHUB,
        github_credential__kind=Credential.Kind.TOKEN,
        github_credential__revoked_at__isnull=True,
        github_credential__deleted_at__isnull=True,
    ).first()
    if settings:
        now = timezone.now()
        if (
            sync_interval_elapsed(settings, now)
            and scheduled_projects_ready(now)
            and import_credential_usable(settings.github_credential)
        ):
            enqueue_scheduled_import(settings, now)
    job = claim_import()
    if job is not None:
        run_import(job)
