"""Read-only operator summary of the queue and saved runner evidence."""

from collections import Counter
from datetime import timedelta
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from credentials.models import APISettings, Credential, SubscriptionLogin
from runner_control.configuration import shared_configuration
from runner_control.findings import active_findings
from runner_control.models import Run, RunnerGateEvidence
from runner_control.plan_presentation import (
    GATE_WAIT_REASONS,
    eligible_queue_items,
    gate_account_key,
    gate_account_revisions,
    gate_timestamp,
    present_configuration_payload,
    usage_observation_expired,
)
from runner_control.settings_models import RunnerSettings
from vibearr_runner.gates import (
    WAIT_FOR_PROCESSING_CONTROLS,
    WAIT_FOR_SUBSCRIPTION_RESERVES,
    permits_active_prompt,
)
from work_queue.models import QueueItem

from .dashboard_publications import contributions
from .models import ValidationChecks
from .overview import (
    PULL_RECONCILIATION_WAIT,
    overview_projects,
    unconfirmed_active_pull,
)
from .views import project_list

PERIODS = {"24h": 1, "7d": 7, "30d": 30}
QUEUE_FILTERS = ("q", "status", "project", "priority")
PROJECT_FILTERS = ("search", "workflow", "view")
USAGE_STATES = {
    "ready": ("Available", "success"),
    "reserve": ("At reserve", "warning"),
    "unsupported": ("Unsupported", "neutral"),
    "unavailable": ("Unavailable", "warning"),
    "stale": ("Stale", "warning"),
    "invalid": ("Invalid reading", "warning"),
    "unverified": ("Unverified subscription", "warning"),
    "conflict": ("Budget needs attention", "warning"),
    "disconnected": ("Disconnected", "warning"),
}
CONTRIBUTION_LABELS = {
    "pr": "Opened PR",
    "review": "Reviewed PR",
    "issue": "Filed issue",
}
WINDOWS = (("weekly", "Weekly"), ("five_hour", "Five-hour"))


def _url(route, **query):
    return f"{reverse(route)}?{urlencode(query)}" if query else reverse(route)


def _short_age(then, now):
    minutes = int((now - then).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 1440:
        return f"{minutes // 60} hr ago"
    return f"{minutes // 1440} d ago"


def _active_run():
    return (
        Run.objects.filter(active_slot=1)
        .select_related("item__project", "runner")
        .annotate(pull_reconciliation_wait=PULL_RECONCILIATION_WAIT)
        .first()
    )


def _run_title(run):
    item = run.item
    if item.source == QueueItem.Source.PULL and item.pull_number:
        return f"Reviewing PR #{item.pull_number}"
    if item.source == QueueItem.Source.ANALYSIS:
        return "Analyzing project"
    if item.source == QueueItem.Source.GITHUB and item.issue_number:
        return f"Working on issue #{item.issue_number}"
    return run.source_snapshot.get("title") or item.title


def _run_model(run, effective):
    factory = effective.get("factory") or {}
    role = (factory.get("roles") or {}).get(run.stage)
    if role and (factory.get("enabled") is True or run.stage == Run.Stage.INTAKE):
        return role.get("model", "")
    if factory.get("enabled") is True and run.stage == Run.Stage.REVIEW:
        # A factory review can invoke several roles with different models.
        return ""
    return effective.get("implementation_model") or ""


def _gate_reason(reasons, default):
    return next(
        (label for codes, label in GATE_WAIT_REASONS if reasons.intersection(codes)),
        default,
    )


def _active_gate_wait(run, reports):
    for report in reports:
        data = report["data"]
        if (
            report["runner_id"] != run.runner_id
            or not report["fresh"]
            or data.get("run_id") != str(run.pk)
            or data.get("allowed") is not False
            or data.get("checkpoint") not in {"stage", "model", "periodic"}
        ):
            continue
        reasons = set(data.get("reasons", ()))
        if data["checkpoint"] != "periodic" or not permits_active_prompt(reasons):
            return _gate_reason(reasons, "The runner blocked this checkpoint.")
    return ""


def _current_work(run, settings, reports, queued, now):
    work = {"url": reverse("runner_activity")}
    if run is not None:
        profile = settings.get(
            run.configuration_snapshot.get("runner_configuration_id")
        )
        effective = run.configuration_snapshot.get("effective") or {}
        reason = run.wait_reason
        if reason in {"", WAIT_FOR_PROCESSING_CONTROLS, WAIT_FOR_SUBSCRIPTION_RESERVES}:
            reason = _active_gate_wait(run, reports) or reason
        waiting = run.stage == Run.Stage.WAITING or bool(reason)
        state = "Waiting" if waiting else "Running"
        if run.cancellation_requested_at:
            state = "Stopping"
        return {
            **work,
            "run": run,
            "state": state,
            "tone": "warning" if state != "Running" else "success",
            "stage": run.get_stage_display(),
            "title": _run_title(run),
            "reason": reason,
            "started": _short_age(run.created_at, now),
            "url": reverse("runner_plan_detail", args=[run.pk]),
            "runner": profile.name if profile else run.runner.name,
            "account_id": effective.get("implementation_credential_id"),
            "backend": dict(Credential.Provider.choices).get(
                effective.get("implementation_backend")
            ),
            "model": _run_model(run, effective),
        }
    enabled = [
        profile
        for profile in settings.values()
        if profile.enabled and profile.identity_id and profile.identity.enabled
    ]
    state = "Idle"
    if not enabled:
        title = "Processing is disabled"
    elif all(profile.paused for profile in enabled):
        state, title = "Paused", "Processing is paused"
    elif not queued:
        title = "No queued work"
    elif not eligible_queue_items().exists():
        title = "No eligible queued work"
    else:
        waiting = [
            report
            for report in reports
            if report["active_profile"]
            and report["fresh"]
            and report["data"].get("checkpoint") == "claim"
        ]
        state = "Waiting"
        if not waiting:
            title = "Waiting for a current runner report"
        elif any(report["data"].get("allowed") is True for report in waiting):
            title = "Queued work is waiting for a claim"
        else:
            reasons = {
                reason
                for report in waiting
                for reason in report["data"].get("reasons", [])
            }
            title = _gate_reason(reasons, "Queued work is waiting for a claim")
            if reasons == {"outside_window"}:
                boundaries = (
                    gate_timestamp(report["data"].get("next_boundary"))
                    for report in waiting
                )
                work["next_at"] = min(
                    (when for when in boundaries if when and when > now), default=None
                )
    return {**work, "state": state, "tone": "neutral", "title": title}


def _gate_reports(run, now):
    reports = []
    for evidence in (
        RunnerGateEvidence.objects.filter(runner__enabled=True, checked_at__lte=now)
        .select_related("runner")
        .order_by("-checked_at", "-pk")
    ):
        data = evidence.report
        if not isinstance(data, dict) or data.get("schema_version") not in {1, 2}:
            continue
        try:
            configuration = shared_configuration(evidence.runner, read_only=True)
        except (ValidationError, ValueError):
            continue
        revision = data.get("configuration_revision")
        profiles = configuration["profiles"]
        profile = next(
            (entry for entry in profiles if entry["revision"] == revision), None
        )
        controls = profile["global"] if profile else configuration["global"]
        current = profile is not None or revision == configuration["revision"]
        if data.get("run_id"):
            current = (
                run is not None
                and run.runner_id == evidence.runner_id
                and data["run_id"] == str(run.pk)
                and profile is not None
                and profile["runner_configuration_id"]
                == run.configuration_snapshot.get("runner_configuration_id")
            )
        next_check = gate_timestamp(data.get("next_check_at"))
        fresh = (
            current
            and gate_timestamp(data.get("checked_at")) == evidence.checked_at
            and next_check is not None
            and now
            < min(
                next_check,
                evidence.checked_at
                + timedelta(seconds=controls["polling_interval_seconds"]),
            )
        )
        enabled_profiles = [
            entry
            for entry in profiles
            if entry["global"]["enabled"] and not entry["global"]["paused"]
        ]
        reports.append(
            {
                "data": data,
                "fresh": fresh,
                "checked": evidence.checked_at,
                "runner_id": evidence.runner_id,
                "account_revisions": gate_account_revisions(configuration),
                "active_profile": len(enabled_profiles) == 1
                and profile in enabled_profiles,
            }
        )
    return reports


def _percent(value):
    return value if type(value) in (int, float) and 0 <= value <= 100 else None


def _capacity_window(window, label, reserve, report_fresh, now):
    observed = gate_timestamp(window.get("observed_at"))
    reset = gate_timestamp(window.get("reset_at"))
    status = window.get("status", "missing")
    if not report_fresh or usage_observation_expired(observed, now, reset):
        status = "stale"
    remaining = None
    if status in {"ready", "reserve"} and observed and observed <= now:
        remaining = _percent(window.get("remaining_percent"))
    if remaining is None and status in {"ready", "reserve"}:
        status = "missing"
    return {
        "label": label,
        "remaining": remaining,
        "status": (
            USAGE_STATES.get(status, ("Unknown", "neutral"))[0]
            if remaining is None
            else ""
        ),
        "reserve": _percent(reserve) if report_fresh else None,
        "reset": reset if remaining is not None else None,
        "observed": observed,
    }


def _account_capacity(credentials, reports, now):
    readings = {}
    disconnected = set(
        SubscriptionLogin.objects.filter(disconnected_at__isnull=False).values_list(
            "credential_id", flat=True
        )
    )
    for report in reports:
        data = report["data"]
        if data.get("schema_version") == 2:
            rows = []
            for entry in data.get("account_readings", []):
                checked = gate_timestamp(entry.get("checked_at"))
                if checked is None or checked > now:
                    continue
                revisions = report["account_revisions"].get(
                    gate_account_key(entry["reading"]), ()
                )
                fresh = entry.get(
                    "configuration_revision"
                ) in revisions and not usage_observation_expired(checked, now)
                rows.append(
                    ({**report, "fresh": fresh, "checked": checked}, entry["reading"])
                )
            present = {
                (reading["backend"], reading["credential_id"]) for _, reading in rows
            }
            rows.extend(
                (report, reading)
                for reading in data.get("readings", [])
                if (reading["backend"], reading["credential_id"]) not in present
            )
        else:
            rows = [(report, reading) for reading in data.get("readings", [])]
        for saved, reading in rows:
            key = (reading.get("backend"), reading.get("credential_id"))
            previous = readings.get(key)
            if previous is None or (saved["fresh"], saved["checked"]) > (
                previous[0]["fresh"],
                previous[0]["checked"],
            ):
                readings[key] = saved, reading
    accounts = []
    for credential in credentials:
        if credential.provider == Credential.Provider.GITHUB:
            continue
        account = {
            "pk": credential.pk,
            "name": credential.name,
            "local": credential.provider == Credential.Provider.OPENCODE,
            "status": (
                "Connection unknown"
                if credential.provider == Credential.Provider.OPENCODE
                else "Unknown"
            ),
            "tone": "neutral",
            "drain": None,
        }
        match = readings.get((credential.provider, credential.pk))
        if credential.revoked_at or credential.pk in disconnected:
            account.update(status="Disconnected", tone="warning")
        elif match:
            report, reading = match
            account["checked"] = report["checked"]
            account["age"] = _short_age(report["checked"], now)
            status = reading.get("status") if report["fresh"] else "stale"
            account["status"], account["tone"] = USAGE_STATES.get(
                status, ("Unknown", "neutral")
            )
            if account["local"] and status in {"unsupported", "missing"}:
                account["status"] = "Connection unknown"
            if reading.get("windows"):
                gate = report["data"]
                budget = (
                    reading.get("token_budget")
                    if gate.get("schema_version") == 2
                    else gate.get("token_budget")
                ) or {}
                legacy_reserve = (
                    gate.get("minimum_remaining_usage_percent")
                    if gate.get("schema_version") == 1 and gate.get("reserve_enabled")
                    else None
                )
                windows = {
                    window["window_id"]: window for window in reading.get("windows", [])
                }
                account["windows"] = [
                    _capacity_window(
                        window,
                        label,
                        budget.get(f"{key}_remaining_percent", legacy_reserve),
                        report["fresh"],
                        now,
                    )
                    for key, label in WINDOWS
                    if (window := windows.get(key)) is not None
                    and window.get("unit") == "percent"
                ]
                if any(window["status"] == "Stale" for window in account["windows"]):
                    account.update(status="Stale", tone="warning")
                if (
                    report["fresh"]
                    and account["status"] in {"Available", "At reserve"}
                    and (reading.get("weekly_drain") or {}).get("active") is True
                ):
                    account["drain"] = _percent(budget.get("drain_remaining_percent"))
        accounts.append(account)
    return accounts


def _project_rows(projects, run, names, has_import_connection):
    findings: Counter[int] = Counter()
    if any(
        project.review_monitoring_enabled or project.analysis_monitoring_enabled
        for project in projects
    ):
        for group in active_findings(read_only=True):
            findings[group["project_id"]] += len(group["findings"])

    attention = []
    rows = []
    uncertain_pull = unconfirmed_active_pull(run)
    for project in projects:
        queue_url = _url("index", project=project.pk, status="queued")
        project_url = reverse("edit_project", args=[project.pk])
        active = run and run.item.project_id == project.pk
        reason = link = label = ""
        if active and uncertain_pull:
            reason, link, label = (
                "Pull request publication is unconfirmed.",
                reverse("runner_plan_detail", args=[run.pk]),
                "View run",
            )
        elif active and run.native_status.get("validation_status") == "failed":
            reason, link, label = (
                "Required checks failed.",
                reverse("runner_plan_detail", args=[run.pk]),
                "View run",
            )
        if not reason:
            if project.uncertain_post:
                reason, link, label = (
                    "A GitHub posting outcome is unconfirmed.",
                    reverse("runner_plan_detail", args=[project.uncertain_post]),
                    "View run",
                )
            elif project.sync_enabled and not has_import_connection:
                reason, link, label = (
                    "GitHub import access is missing.",
                    reverse("api_settings"),
                    "Review settings",
                )
            elif project.issue_monitoring_enabled and project.sync_error:
                reason, link, label = (
                    "GitHub issue sync failed.",
                    _url("index", project=project.pk),
                    "View queue",
                )
            elif project.review_monitoring_enabled and project.sync_review_failed:
                reason, link, label = (
                    "GitHub pull request discovery failed.",
                    project_url,
                    "View project",
                )
            elif project.analysis_monitoring_enabled and project.sync_analysis_failed:
                reason, link, label = (
                    "Scheduled base branch sync failed.",
                    project_url,
                    "View project",
                )
            elif project.pending_count and (
                (
                    project.fix_issues
                    and project.validation_profile == ValidationChecks.UNSUPPORTED
                )
                or (
                    project.analysis_monitoring_enabled
                    and project.validation_profile != ValidationChecks.STDLIB
                )
            ):
                reason, link, label = (
                    "Work needs supported checks.",
                    project_url,
                    "View project",
                )
            elif project.failed_work:
                reason, link, label = (
                    "A work item failed.",
                    _url("index", project=project.pk, status="failed"),
                    "View failed work",
                )
        row = {
            "name": names[project.pk],
            "url": project_url,
            "queue_url": queue_url,
            "pending": project.pending_count,
            "monitored": project.monitored,
            "findings": findings[project.pk],
            "findings_url": _url("findings", project=project.pk),
            "active": bool(active),
            "attention": bool(reason),
        }
        if reason:
            attention.append({**row, "reason": reason, "link": link, "label": label})
        rows.append(row)
    rows.sort(
        key=lambda row: (
            not row["active"],
            not row["attention"],
            not row["findings"],
            not row["pending"],
            not row["monitored"],
            row["name"].casefold(),
        )
    )
    attention.sort(key=lambda row: (not row["active"], row["name"].casefold()))
    return rows[:5], attention


def _redact(projects, credentials, work, records):
    names = {project.pk: project.name for project in projects}
    active_run = work.get("run")
    runs = [record.evidence.run for record in records]
    if active_run:
        runs.append(active_run)
    for run in runs:
        if run.item_id is not None:
            names.setdefault(run.item.project_id, run.item.project.name)
    account_names = {credential.pk: credential.name for credential in credentials}
    details = [work.get(field, "") for field in ("title", "runner", "model", "reason")]
    labels = [
        [
            record.evidence.run.source_snapshot.get("title")
            or (record.evidence.run.item.title if record.evidence.run.item_id else ""),
            record.url,
        ]
        for record in records
    ]
    references = Credential.all_objects.values_list("pk", flat=True).order_by()
    safe, error = present_configuration_payload(
        {"credentials": [{"id": pk} for pk in references]},
        [list(names.values()), list(account_names.values()), details, labels],
        runs=runs,
        lock_credentials=False,
    )
    if error:
        return (
            {pk: f"Project #{pk}" for pk in names},
            {pk: f"Connection #{pk}" for pk in account_names},
            ["Work details unavailable", "", "", ""] if active_run else details,
            [["", ""] for _ in records],
        )
    return (
        dict(zip(names, safe[0])),
        dict(zip(account_names, safe[1])),
        safe[2],
        safe[3],
    )


def _context(period):
    now = timezone.now()
    projects = list(overview_projects())
    queued = sum(project.pending_count for project in projects)
    has_import_connection = APISettings.objects.filter(
        pk=1,
        github_credential__revoked_at__isnull=True,
        github_credential__deleted_at__isnull=True,
        github_credential__isnull=False,
    ).exists()
    settings = {
        profile.pk: profile
        for profile in RunnerSettings.objects.select_related("identity")
    }
    run = _active_run()
    reports = _gate_reports(run, now)
    work = _current_work(run, settings, reports, queued, now)
    credentials = list(Credential.objects.defer("encrypted_payload"))
    counts, records, unavailable = contributions(
        now - timedelta(days=PERIODS[period]), now
    )
    names, account_names, details, labels = _redact(
        projects, credentials, work, records
    )
    if run:
        work.update(zip(("title", "runner", "model", "reason"), details))
        work["project"] = names[run.item.project_id]
        work["connection"] = account_names.get(work["account_id"], work["backend"])
    recent = []
    for record, (title, url) in zip(records, labels, strict=True):
        evidence = record.evidence
        item = evidence.run.item
        recent.append(
            {
                "kind": record.kind,
                "title": title
                or f"{CONTRIBUTION_LABELS[record.kind]} #{record.number}",
                "label": f"{CONTRIBUTION_LABELS[record.kind]} #{record.number}",
                "project": names[item.project_id] if item else "",
                "href": record.url if url == record.url else "",
                "history_url": reverse("runner_plan_detail", args=[evidence.run_id]),
                "when": evidence.created_at,
                "age": _short_age(evidence.created_at, now),
            }
        )
    accounts = _account_capacity(credentials, reports, now)
    for account in accounts:
        account["name"] = account_names[account["pk"]]
    rows, attention = _project_rows(projects, run, names, has_import_connection)
    return {
        "work": work,
        "period": period,
        "periods": PERIODS,
        "counts": counts,
        "recent": recent,
        "contribution_history_unavailable": unavailable,
        "accounts": accounts,
        "projects": rows,
        "project_total": len(projects),
        "monitored": sum(project.monitored for project in projects),
        "queued": queued,
        "attention": attention[:3],
        "attention_total": len(attention),
        "setup": not projects
        and not any(profile.enabled for profile in settings.values()),
        "now": now,
    }


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def home(request):
    if request.method == "POST":
        return project_list(request)
    if any(key in request.GET for key in QUEUE_FILTERS):
        target, ignored = "index", PROJECT_FILTERS
    elif any(key in request.GET for key in PROJECT_FILTERS):
        target, ignored = "project_list", QUEUE_FILTERS
    else:
        period = request.GET.getlist("period")
        selected = period[0] if len(period) == 1 and period[0] in PERIODS else "24h"
        return render(request, "projects/dashboard.html", _context(selected))
    query = request.GET.copy()
    for key in (*ignored, "period"):
        query.pop(key, None)
    return redirect(f"{reverse(target)}?{query.urlencode()}")
