from datetime import UTC, datetime, timedelta
from uuid import UUID


from .models import Run, RunnerHealth
from .plan_presentation import WorkspaceRedaction


REPORT_LIMIT = 20
GUIDE = "https://github.com/innateessence/viberr/blob/main/docs/docker-operations.md#troubleshooting"
SCHEDULERS = {
    "imports": "Issue imports",
    "publications": "GitHub publication follow-up",
    "login_cleanup": "Login cleanup",
}
QUALIFICATION = {
    "qualified": "Qualified",
    "unqualified": "Qualification required",
    "unavailable": "Worker unavailable",
}
MAX_EPOCH = 253402300799


def read_scheduler_progress():
    try:
        from viberr_app.scheduler_progress import (
            read_scheduler_progress as read_progress,
        )
    except ModuleNotFoundError as exc:
        if exc.name != "viberr_app.scheduler_progress":
            raise
        return {}
    return read_progress()


def timestamp(value):
    if type(value) in (int, float) and 0 < value < MAX_EPOCH:
        return datetime.fromtimestamp(value, UTC)
    return None


def fresh(observed_at, now, max_age):
    return observed_at is not None and timedelta(0) <= now - observed_at <= max_age


def count(value):
    if type(value) is int and 0 <= value < 2**63:
        return value
    return None


def reason(value):
    return value[:500] if isinstance(value, str) else ""


def connection_summary(report, now, max_age):
    observed = timestamp(report.get("connection_checked_at"))
    used = count(report.get("connection_records"))
    limit = count(report.get("connection_limit"))
    hold = reason(report.get("connection_recovery_reason"))
    cleanup_hold = reason(report.get("connection_blocking_reason"))
    if observed is None or used is None or not limit:
        status = "Unknown"
    elif not fresh(observed, now, max_age):
        status = "Stale"
    elif used >= limit:
        status = "Full"
    elif hold or (count(report.get("connection_unresolved")) or 0) > 0:
        status = "Recovering"
    elif used * 10 >= limit * 9:
        status = "Near capacity"
    else:
        status = "Available"
    return {
        "status": status,
        "used": used,
        "limit": limit,
        "observed_at": observed,
        "cleanup_at": timestamp(report.get("connection_last_cleanup_at")),
        "removed": count(report.get("connection_removed")),
        "finished": count(report.get("connection_finished")),
        "unresolved": count(report.get("connection_unresolved")),
        "hold": hold,
        "cleanup_hold": cleanup_hold,
    }


def qualification_summary(report, now, max_age):
    observed = timestamp(report.get("worker_qualification_checked_at"))
    status = QUALIFICATION.get(reason(report.get("worker_qualification")), "Unknown")
    if observed is None:
        status = "Unknown"
    elif not fresh(observed, now, max_age):
        status = "Stale"
    return {"status": status, "observed_at": observed}


def owned_runs(entries):
    owners = {}
    for entry in entries:
        if isinstance(entry.report, dict):
            try:
                owners[entry.runner_id] = UUID(str(entry.report.get("run_id")))
            except ValueError:
                continue
    if not owners:
        return {}
    return {
        run.runner_id: run
        for run in Run.objects.select_related("item").filter(pk__in=owners.values())
        if owners.get(run.runner_id) == run.pk
    }


def runner_reports(now, profiles, redaction):
    entries = list(
        RunnerHealth.objects.select_related("runner").order_by("-received_at", "-pk")[
            : REPORT_LIMIT + 1
        ]
    )
    runs = owned_runs(entries[:REPORT_LIMIT])
    polling = {}
    for profile in profiles:
        interval = profile.polling_interval_seconds
        polling[profile.identity_id] = min(
            polling.get(profile.identity_id, interval), interval
        )
    for entry in entries[:REPORT_LIMIT]:
        data = entry.report if isinstance(entry.report, dict) else {}
        # Only known bounded fields enter the shared rendering path.
        payload = {
            key: (
                reason(data.get(key))
                if key.endswith("reason") or key == "worker_qualification"
                else count(data.get(key))
            )
            for key in (
                "free_bytes",
                "minimum_free_bytes",
                "blocking_reason",
                "connection_records",
                "connection_finished",
                "connection_unresolved",
                "connection_limit",
                "connection_checked_at",
                "connection_last_cleanup_at",
                "connection_removed",
                "connection_blocking_reason",
                "connection_recovery_reason",
                "worker_qualification",
                "worker_qualification_checked_at",
            )
        }
        safe, error = redaction.present(
            [entry.runner.name, payload], run=runs.get(entry.runner_id)
        )
        entry.runner.name = safe[0] if safe is not None else "Runner"
        entry.report = safe[1] if safe is not None else {}
        entry.presentation_error = error
        max_age = timedelta(seconds=max(180, 3 * polling.get(entry.runner_id, 60)))
        entry.connections = connection_summary(entry.report, now, max_age)
        entry.qualification = qualification_summary(entry.report, now, max_age)
        entry.stale = not fresh(entry.received_at, now, max_age)
    return entries[:REPORT_LIMIT], len(entries) > REPORT_LIMIT


def diagnostics(now, profiles, redaction: WorkspaceRedaction):
    reports, truncated = runner_reports(now, profiles, redaction)
    progress = read_scheduler_progress()
    return {
        "health_reports": reports,
        "health_reports_truncated": truncated,
        "operator_guide": GUIDE,
        "scheduler_reports": [
            {
                "name": name,
                "status": progress.get(key, {}).get("status", "unknown").capitalize(),
                **{
                    field: timestamp(progress.get(key, {}).get(field))
                    for field in ("progress_at", "completed_at", "observed_at")
                },
            }
            for key, name in SCHEDULERS.items()
        ],
    }
