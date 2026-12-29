import math
from datetime import timedelta
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from credentials.models import Credential
from viberr_app.api import read_body
from viberr_runner.gates import (
    DEFAULT_USAGE_MAX_AGE_SECONDS,
    MAX_GATE_REPORT_BYTES,
    MAX_GATE_REPORT_READINGS,
)
from viberr_runner.token_budgets import (
    WINDOW_MINUTES,
    subscription_limits,
    valid_policy,
)

from .auth import runner_api_view
from .gate_models import RunnerGateEvidence
from .models import Run, RunnerIdentity
from .configuration import shared_configuration
from .plan_presentation import (
    GATE_BUDGET_FIELDS,
    GATE_DRAIN_FIELDS,
    incomplete_codex_ready,
    present_gate_payload,
    report_run,
)


REPORT_FIELDS = {
    "schema_version",
    "allowed",
    "reasons",
    "checked_at",
    "checkpoint",
    "run_id",
    "configuration_revision",
    "interval",
    "next_boundary",
    "next_check_at",
    "reserve_enabled",
    "minimum_remaining_usage_percent",
    "readings",
    "tasks_started",
}
REASONS = {
    "release_disabled",
    "disabled",
    "paused",
    "outside_window",
    "resume_owned_run_first",
    "ownership_unknown",
    "claim_accounting_unknown",
    "checkpoint_expired",
    "reconciliation_required",
    "capacity",
    "window_limit",
    "usage_missing_accounts",
    "usage_missing",
    "usage_unsupported",
    "usage_unavailable",
    "usage_invalid",
    "usage_stale",
    "usage_reserve",
    "usage_unverified",
    "usage_conflict",
    "usage_disconnected",
    "usage_selection_changed",
}
STATUSES = {
    "ready",
    "missing",
    "unsupported",
    "unavailable",
    "invalid",
    "stale",
    "reserve",
    "unverified",
    "conflict",
    "disconnected",
}


def invalid():
    raise ValidationError(
        {"report": "Send a bounded gate report using a supported schema version."}
    )


def keys(value, fields):
    if not isinstance(value, dict) or set(value) != fields:
        invalid()


def text(value, limit=120):
    if not isinstance(value, str) or not value or len(value) > limit:
        invalid()


def timestamp(value, nullable=False):
    if nullable and value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        invalid()
    try:
        parsed = parse_datetime(value)
    except ValueError:
        invalid()
    if parsed is None or timezone.is_naive(parsed):
        invalid()
    return parsed


def percent(value, nullable=False):
    if nullable and value is None:
        return
    if (
        type(value) not in (int, float)
        or not 0 <= value <= 100
        or not math.isfinite(value)
    ):
        invalid()


def validate_budget(budget):
    drain_hours = 0
    if budget is not None:
        has_drain = isinstance(budget, dict) and bool(
            GATE_DRAIN_FIELDS.intersection(budget)
        )
        keys(
            budget,
            GATE_BUDGET_FIELDS | (GATE_DRAIN_FIELDS if has_drain else set()),
        )
        if type(budget["id"]) is not int or not 1 <= budget["id"] < 2**63:
            invalid()
        text(budget["name"], 100)
        percent(budget["weekly_remaining_percent"])
        percent(budget["five_hour_remaining_percent"])
        if has_drain:
            drain_hours = budget["drain_at_hours"]
            target = budget["drain_remaining_percent"]
            if (
                type(drain_hours) is not int
                or not 0 <= drain_hours <= 167
                or type(target) is not int
                or not 0 <= target <= 100
                or drain_hours
                and target > budget["weekly_remaining_percent"]
            ):
                invalid()
    return drain_hours


def validate_report(report):
    version = report.get("schema_version") if isinstance(report, dict) else None
    if type(version) is not int or version not in {1, 2}:
        invalid()
    keys(
        report,
        REPORT_FIELDS
        | ({"token_budget"} if version == 1 and "token_budget" in report else set()),
    )
    drain_hours = validate_budget(report.get("token_budget"))
    if version == 1 and "token_budget" in report and report["token_budget"] is None:
        invalid()
    if type(report["allowed"]) is not bool:
        invalid()
    if type(report["reserve_enabled"]) is not bool:
        invalid()
    if not isinstance(report["reasons"], list) or len(report["reasons"]) > len(REASONS):
        invalid()
    if any(
        not isinstance(reason, str) or reason not in REASONS
        for reason in report["reasons"]
    ):
        invalid()
    if report["allowed"] != (not report["reasons"]):
        invalid()
    checkpoints = {"claim", "stage", "model", "periodic"}
    if version == 2:
        checkpoints.add("idle")
    if report["checkpoint"] not in checkpoints:
        invalid()
    text(report["configuration_revision"], 64)
    if report["run_id"] is not None:
        try:
            UUID(report["run_id"])
        except (ValueError, TypeError, AttributeError):
            invalid()
    if (
        report["checkpoint"] in {"stage", "model", "periodic"}
        and report["run_id"] is None
    ):
        invalid()
    if report["checkpoint"] == "idle" and report["run_id"] is not None:
        invalid()
    checked = timestamp(report["checked_at"])
    if checked > timezone.now() + timedelta(seconds=5):
        invalid()
    timestamp(report["next_boundary"], nullable=True)
    next_check = timestamp(report["next_check_at"])
    if next_check < checked:
        invalid()
    percent(report["minimum_remaining_usage_percent"])
    if (
        type(report["tasks_started"]) is not int
        or not 0 <= report["tasks_started"] <= 2**63 - 1
    ):
        invalid()
    interval = report["interval"]
    if interval is not None:
        keys(interval, {"id", "start", "end"})
        text(interval["id"])
        if timestamp(interval["start"]) >= timestamp(interval["end"]):
            invalid()
    readings = report["readings"]
    if not isinstance(readings, list) or len(readings) > MAX_GATE_REPORT_READINGS:
        invalid()
    seen = set()
    for reading in readings:
        validate_reading(reading, checked, next_check, drain_hours, version=version)
        key = reading["backend"], reading["credential_id"]
        if version == 2 and key in seen:
            invalid()
        seen.add(key)
    return checked


def validate_reading(reading, checked, next_check, drain_hours, *, version):
    has_drain = isinstance(reading, dict) and "weekly_drain" in reading
    has_limits = (
        version == 2 and isinstance(reading, dict) and "window_limits" in reading
    )
    has_capability = (
        version == 2 and isinstance(reading, dict) and "window_capability" in reading
    )
    keys(
        reading,
        {"backend", "credential_id", "status", "windows"}
        | ({"weekly_drain"} if has_drain else set())
        | ({"window_limits"} if has_limits else set())
        | ({"window_capability"} if has_capability else set())
        | ({"token_budget"} if version == 2 else set()),
    )
    text(reading["backend"], 30)
    reference = reading["credential_id"]
    if reference is not None and (
        type(reference) is not int or not 1 <= reference < 2**63
    ):
        invalid()
    modern = version == 2 and valid_policy(reading["token_budget"])
    if version == 2:
        if reading["backend"] not in {"codex", "claude", "opencode"}:
            invalid()
        if modern:
            if reading["backend"] == "opencode" or has_drain:
                invalid()
        else:
            drain_hours = validate_budget(reading["token_budget"])
            if has_limits:
                invalid()
    if reading["status"] not in STATUSES:
        invalid()
    windows = reading["windows"]
    if not isinstance(windows, list) or len(windows) > (2 if version == 2 else 32):
        invalid()
    for window in windows:
        keys(
            window,
            {
                "window_id",
                "remaining_percent",
                "observed_at",
                "reset_at",
                "unit",
                "status",
            },
        )
        text(window["window_id"], 100)
        percent(window["remaining_percent"], nullable=True)
        timestamp(window["observed_at"])
        timestamp(window["reset_at"], nullable=True)
        text(window["unit"], 30)
        if window["status"] not in STATUSES:
            invalid()
        if version == 2 and (
            window["window_id"] not in {"weekly", "five_hour"}
            or window["unit"] != "percent"
        ):
            invalid()
    if version == 2 and incomplete_codex_ready(reading):
        invalid()
    if modern:
        validate_window_limits(reading, checked)
    if has_drain:
        required_windows = {"weekly"} if has_capability else {"weekly", "five_hour"}
        drain = reading["weekly_drain"]
        has_suppression = isinstance(drain, dict) and "suppressed_until" in drain
        keys(
            drain,
            {"starts_at", "active"}
            | ({"suppressed_until"} if has_suppression else set()),
        )
        start = timestamp(drain["starts_at"])
        if has_suppression:
            until = timestamp(drain["suppressed_until"])
            if (
                until <= checked
                or until - checked > timedelta(hours=167)
                or version == 1
                and next_check > until
            ):
                invalid()
        by_id = {window["window_id"]: window for window in windows}
        if (
            not drain_hours
            or type(drain["active"]) is not bool
            or reading["status"] not in {"ready", "reserve"}
            or len(windows) != len(required_windows)
            or set(by_id) != required_windows
        ):
            invalid()
        for window in windows:
            reset = timestamp(window["reset_at"])
            if (
                window["status"] not in {"ready", "reserve"}
                or window["unit"] != "percent"
                or window["remaining_percent"] is None
                or reset <= checked
                or version == 1
                and reset < next_check
            ):
                invalid()
        reset = timestamp(by_id["weekly"]["reset_at"])
        if (
            reset - start != timedelta(hours=drain_hours)
            or drain["active"] != (not has_suppression and start <= checked < reset)
            or version == 1
            and checked < start < next_check
        ):
            invalid()
    if has_capability:
        validate_weekly_only(reading, checked)


def validate_weekly_only(reading, checked):
    if (
        reading["window_capability"] != "weekly_only"
        or reading["backend"] != "codex"
        or reading["credential_id"] is None
        or len(reading["windows"]) != 1
    ):
        invalid()
    window = reading["windows"][0]
    observed = timestamp(window["observed_at"])
    reset = timestamp(window["reset_at"])
    budget = reading["token_budget"]
    if valid_policy(budget):
        incompatible = bool(
            budget["five_hour"]["reserve"] or budget["five_hour"]["drains"]
        )
        threshold = (
            reading.get("window_limits", {})
            .get("weekly", {})
            .get("target_percent", budget["weekly"]["reserve"] or 0)
        )
    else:
        five_hour = budget["five_hour_remaining_percent"] if budget is not None else 0
        if type(five_hour) is not int:
            invalid()
        incompatible = bool(five_hour)
        threshold = budget["weekly_remaining_percent"] if budget is not None else 0
        if reading.get("weekly_drain", {}).get("active"):
            threshold = budget["drain_remaining_percent"]
    remaining = window["remaining_percent"]
    if (
        window["window_id"] != "weekly"
        or window["status"] not in {"ready", "reserve"}
        or remaining is None
        or window["status"] != ("ready" if remaining > threshold else "reserve")
        or observed > timezone.now()
        or checked - observed >= timedelta(seconds=DEFAULT_USAGE_MAX_AGE_SECONDS)
        or reset <= max(checked, observed)
        or reading["status"] != ("conflict" if incompatible else window["status"])
    ):
        invalid()


def validate_window_limits(reading, checked):
    limits = reading.get("window_limits", {})
    windows = {window["window_id"]: window for window in reading["windows"]}
    if not isinstance(limits, dict) or len(windows) != len(reading["windows"]):
        invalid()
    budget = reading["token_budget"]
    weekly_only = reading.get("window_capability") == "weekly_only"
    expected = {"weekly"} if weekly_only else set(WINDOW_MINUTES)
    usable = {
        key
        for key, window in windows.items()
        if window["status"] in {"ready", "reserve"}
    }
    capability_conflict = weekly_only and bool(
        budget["five_hour"]["reserve"] or budget["five_hour"]["drains"]
    )
    if (
        set(limits) != (set() if capability_conflict else usable)
        or set(windows) - expected
    ):
        invalid()
    if (
        not capability_conflict
        and reading["status"] in {"ready", "reserve"}
        and (
            usable != expected
            or reading["status"]
            != (
                "reserve"
                if any(window["status"] == "reserve" for window in windows.values())
                else "ready"
            )
        )
    ):
        invalid()
    for key, limit in limits.items():
        keys(
            limit,
            {"target_percent", "drain_active", "next_change_at", "suppressed_until"},
        )
        window = windows[key]
        observed = timestamp(window["observed_at"])
        reset = timestamp(window["reset_at"])
        next_change = timestamp(limit["next_change_at"])
        suppression = timestamp(limit["suppressed_until"], nullable=True)
        remaining = window["remaining_percent"]
        if (
            remaining is None
            or type(limit["target_percent"]) is not int
            or type(limit["drain_active"]) is not bool
            or observed > timezone.now()
            or checked - observed >= timedelta(seconds=DEFAULT_USAGE_MAX_AGE_SECONDS)
            or reset <= max(checked, observed)
            or suppression is not None
            and not checked
            < suppression
            < checked + timedelta(minutes=WINDOW_MINUTES[key])
        ):
            invalid()
        expected_limit = subscription_limits(budget, key, checked, reset, suppression)
        if (
            limit["target_percent"] != expected_limit["target_percent"]
            or limit["drain_active"] != expected_limit["drain_active"]
            or next_change != timestamp(expected_limit["next_change_at"])
            or window["status"]
            != ("ready" if remaining > limit["target_percent"] else "reserve")
        ):
            invalid()


def evidence_data(evidence):
    if evidence is None:
        return None
    report = evidence.report
    if "account_readings" in report:
        report = {
            **report,
            "account_readings": sorted(
                report["account_readings"],
                key=lambda row: row["checked_at"],
                reverse=True,
            )[:MAX_GATE_REPORT_READINGS],
        }
    safe, error = present_gate_payload(
        shared_configuration(evidence.runner, for_reports=True),
        report,
        run=report_run(evidence),
    )
    if error:
        raise ValidationError(error)
    return {"report": safe[1], "received_at": evidence.received_at.isoformat()}


def account_readings(previous, report):
    def identity(row):
        reading = row["reading"]
        revision = (
            row["configuration_revision"]
            if valid_policy(reading.get("token_budget"))
            else None
        )
        return reading["backend"], reading["credential_id"], revision

    readings = {identity(row): row for row in previous.get("account_readings", [])}
    for reading in report["readings"]:
        row = {
            "reading": reading,
            "checked_at": report["checked_at"],
            "configuration_revision": report["configuration_revision"],
        }
        readings[identity(row)] = row
    credentials = set(
        Credential.objects.filter(
            id__in={reference for _, reference, _ in readings}, deleted_at__isnull=True
        ).values_list("provider", "id")
    )
    return sorted(
        (row for key, row in readings.items() if key[:2] in credentials),
        key=lambda row: row["checked_at"],
        reverse=True,
    )[:MAX_GATE_REPORT_READINGS]


def scoped_report(report):
    for reading in report["readings"]:
        budget = reading["token_budget"]
        if budget is not None and not valid_policy(budget):
            budget["name"] = f"Budget #{budget['id']}"
    return report


@runner_api_view("GET")
def gates(request):
    evidence = RunnerGateEvidence.objects.filter(runner=request.runner_identity).first()
    return JsonResponse({"schema_version": 1, "evidence": evidence_data(evidence)})


@runner_api_view("POST")
def report(request):
    if len(request.body) > MAX_GATE_REPORT_BYTES:
        invalid()
    try:
        data = read_body(request, ["report"])
        checked = validate_report(data.get("report"))
        run_id = data["report"]["run_id"]
        if (
            run_id
            and not Run.objects.filter(
                pk=run_id, runner=request.runner_identity, state=Run.State.ACTIVE
            ).exists()
        ):
            raise ValidationError(
                {"report": "Report checkpoints only for an owned active run."}
            )
    except (TypeError, RecursionError, OverflowError):
        invalid()
    with transaction.atomic():
        RunnerIdentity.objects.select_for_update().get(pk=request.runner_identity.pk)
        evidence = RunnerGateEvidence.objects.filter(
            runner=request.runner_identity
        ).first()
        previous = evidence.report if evidence else {}
        incoming = data["report"]
        if incoming["schema_version"] == 2:
            incoming = scoped_report(incoming)
        if (
            evidence is not None
            and checked == evidence.checked_at
            and {
                key: value
                for key, value in previous.items()
                if key != "account_readings"
            }
            != incoming
        ):
            return JsonResponse(
                {"error": "Gate timestamp already has different evidence."}, status=409
            )
        if evidence is None or checked > evidence.checked_at:
            stored = incoming
            if incoming["schema_version"] == 2:
                stored = {
                    **incoming,
                    "account_readings": account_readings(previous, incoming),
                }
            evidence, _ = RunnerGateEvidence.objects.update_or_create(
                runner=request.runner_identity,
                defaults={"report": stored, "checked_at": checked},
            )
    return JsonResponse({"schema_version": 1, "evidence": evidence_data(evidence)})
