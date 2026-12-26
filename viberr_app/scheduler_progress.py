"""Bounded, local progress reports shared by the application and schedulers."""

import json
import time
from pathlib import Path


REPORT_DIRECTORY = Path("/tmp")
STALE_SECONDS = {"imports": 180, "publications": 180, "login_cleanup": 30}
TIMESTAMPS = ("progress_at", "completed_at", "observed_at")
STATUSES = ("starting", "working", "idle", "retrying", "stale")


def report_path(workload):
    return REPORT_DIRECTORY / f"viberr-scheduler-{workload}.json"


def read_report(workload):
    report = dict.fromkeys(TIMESTAMPS)
    report["status"] = "unknown"
    try:
        with report_path(workload).open("rb") as stream:
            raw = stream.read(513)
        if len(raw) > 512:
            return report
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("status") not in STATUSES:
            return report
        for field in TIMESTAMPS:
            stamp = value.get(field)
            if stamp is not None and (
                isinstance(stamp, bool)
                or not isinstance(stamp, (float, int))
                or not 0 < stamp < 1e11
            ):
                return report
        if value.get("observed_at") is None:
            return report
        report.update({field: value.get(field) for field in TIMESTAMPS})
        report["status"] = value["status"]
    except (OSError, ValueError, RecursionError):
        pass
    return report


def write_report(workload, status, *, progress=False, completed=False):
    now = time.time()
    report = read_report(workload)
    report.update(status=status, observed_at=now)
    if progress:
        report["progress_at"] = now
    if completed:
        report["completed_at"] = now
    path = report_path(workload)
    # The supervisor and workload take turns owning this file. A fixed temp
    # name bounds storage even when a worker is killed during the write.
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(report))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_scheduler_progress():
    now = time.time()
    reports = {}
    for workload, deadline in STALE_SECONDS.items():
        report = read_report(workload)
        observed_at = report["observed_at"]
        if observed_at is not None and not 0 <= now - observed_at < deadline:
            report["status"] = "stale"
        reports[workload] = report
    return reports
