"""Processing policy only; callers still need release, ownership, and sandbox checks."""

import hashlib
import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Callable, Protocol
from zoneinfo import ZoneInfo

from .journal import Journal, JournalError


AccountKey = tuple[str, int | None]
DEFAULT_USAGE_MAX_AGE_SECONDS = 300
WAIT_FOR_PROCESSING_CONTROLS = (
    "Waiting for processing controls to allow this operation."
)
WAIT_FOR_SUBSCRIPTION_RESERVES = (
    "Waiting for fresh subscription readings above the configured reserves."
)


class CheckpointExpired(JournalError):
    pass


def utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("An aware clock is required.")
    return value.astimezone(UTC)


def stamp(value: datetime | None) -> str | None:
    return None if value is None else utc(value).isoformat()


@dataclass(frozen=True)
class UsageWindow:
    window_id: str
    remaining_percent: float
    observed_at: datetime
    reset_at: datetime | None = None
    unit: str = "percent"


@dataclass(frozen=True)
class UsageReading:
    supported: bool
    windows: tuple[UsageWindow, ...] = ()


class UsageAdapter(Protocol):
    def read_usage(self, account: dict[str, Any], now: datetime) -> UsageReading: ...


@dataclass(frozen=True)
class Interval:
    id: str
    start: datetime
    end: datetime

    def data(self) -> dict[str, Any]:
        return {"id": self.id, "start": stamp(self.start), "end": stamp(self.end)}


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reasons: tuple[str, ...]
    checked_at: str
    checkpoint: str
    run_id: str | None
    configuration_revision: str
    interval: dict[str, Any] | None
    next_boundary: str | None
    next_check_at: str
    reserve_enabled: bool
    minimum_remaining_usage_percent: float
    readings: tuple[dict[str, Any], ...]
    tasks_started: int
    token_budget: dict[str, Any] | None = None

    @property
    def permits_active_prompt(self) -> bool:
        return permits_active_prompt(self.reasons, self.token_budget)

    def data(self) -> dict[str, Any]:
        result = asdict(self)
        result["schema_version"] = 1
        result["reasons"] = list(self.reasons)
        result["readings"] = list(self.readings)
        if self.token_budget is None:
            result.pop("token_budget")
        return result


def permits_active_prompt(
    reasons: Iterable[str], token_budget: dict[str, Any] | None
) -> bool:
    ignorable = {"checkpoint_expired"}
    hours = (token_budget or {}).get("drain_at_hours")
    if type(hours) is int and 1 <= hours <= 167:
        # A preflight prompt can still be running when the drain's cap exception ends.
        ignorable.add("window_limit")
    return all(reason in ignorable or reason.startswith("usage_") for reason in reasons)


def boundary(day: date, text: str, zone: ZoneInfo, opening: bool) -> datetime:
    local = datetime.combine(day, time.fromisoformat(text))
    # Minute precision matches configuration; also handles a skipped calendar day.
    for _ in range(2881):
        candidates = []
        for fold in (0, 1):
            value = local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if value.astimezone(zone).replace(tzinfo=None) == local:
                candidates.append(value)
        if candidates:
            return min(candidates) if opening else max(candidates)
        local += timedelta(minutes=1)
    raise ValueError("Timezone boundary cannot be resolved.")


def merged(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    result: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def covers_week(windows: list[dict[str, Any]]) -> bool:
    minutes: set[int] = set()
    for window in windows:
        start = time.fromisoformat(window["start"])
        end = time.fromisoformat(window["end"])
        first = start.hour * 60 + start.minute
        last = end.hour * 60 + end.minute
        duration = (last - first) % 1440
        for day in window["days"]:
            minutes.update(
                (day * 1440 + first + offset) % 10080 for offset in range(duration)
            )
    return len(minutes) == 10080


def schedule(
    controls: dict[str, Any], now: datetime
) -> tuple[Interval | None, datetime | None]:
    zone = ZoneInfo(controls["timezone"])
    today = now.astimezone(zone).date()
    mode = controls["schedule_mode"]
    windows = controls["windows"]
    if mode not in {"continuous", "windows"}:
        raise ValueError("Unknown schedule mode.")
    if mode == "continuous" or covers_week(windows):
        start = boundary(today, "00:00", zone, True)
        end = boundary(today + timedelta(days=1), "00:00", zone, True)
        identity = f"day:{zone.key}:{today.isoformat()}"
        return Interval(identity, start, end), end
    span = 8
    while True:
        intervals = schedule_intervals(windows, zone, today, span)
        for start, end in merged(intervals):
            if start <= now < end:
                first = today - timedelta(days=span - 1)
                last = today + timedelta(days=span)
                # DST can erase the only weekly gap and join two weeks.
                if (
                    start.astimezone(zone).date() <= first
                    or end.astimezone(zone).date() >= last
                ):
                    break
                identity = f"{zone.key}:{stamp(start)}:{stamp(end)}"
                digest = hashlib.sha256(identity.encode()).hexdigest()
                return Interval(f"window:{digest}", start, end), end
            if start > now:
                return None, start
        else:
            return None, None
        span *= 2


def schedule_intervals(windows, zone, today, span):
    intervals = []
    for offset in range(-span, span + 1):
        day = today + timedelta(days=offset)
        for window in windows:
            if day.weekday() not in window["days"]:
                continue
            end_day = day + timedelta(days=window["end"] <= window["start"])
            start = boundary(day, window["start"], zone, True)
            end = boundary(end_day, window["end"], zone, False)
            intervals.append((start, end))
    return intervals


class GateEvaluator:
    def __init__(
        self,
        journal: Journal,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        adapters: dict[AccountKey, UsageAdapter] | None = None,
        max_usage_age_seconds: int = DEFAULT_USAGE_MAX_AGE_SECONDS,
    ):
        if max_usage_age_seconds <= 0:
            raise ValueError("Usage freshness must be positive.")
        self.journal = journal
        self.clock = clock
        self.adapters = {} if adapters is None else adapters
        self.max_usage_age_seconds = max_usage_age_seconds

    def current(self, decision: GateDecision) -> bool:
        return (
            datetime.fromisoformat(decision.checked_at)
            <= utc(self.clock())
            < datetime.fromisoformat(decision.next_check_at)
        )

    def processing_window_open(self, configuration) -> bool:
        interval, _ = schedule(configuration["global"], utc(self.clock()))
        return interval is not None

    def evaluate(
        self,
        configuration: dict[str, Any],
        state: dict[str, Any],
        checkpoint: str = "claim",
        run_id: str | None = None,
        active_count: int = 0,
        capacity: int = 1,
        retry_claim_id: str | None = None,
    ) -> GateDecision:
        if checkpoint not in {"claim", "stage", "model", "periodic"}:
            raise ValueError("Unknown gate checkpoint.")
        if checkpoint != "claim" and not run_id:
            raise ValueError("Owned checkpoints require a run ID.")
        now = utc(self.clock())
        controls = configuration["global"]
        gate = state.setdefault("gates", {"counts": {}, "attempts": {}, "waits": {}})
        interval, next_boundary = schedule(controls, now)
        reasons = []
        if not configuration.get("execution_ready", False):
            reasons.append("release_disabled")
        if not controls["enabled"]:
            reasons.append("disabled")
        if controls["paused"]:
            reasons.append("paused")
        if interval is None:
            reasons.append("outside_window")
        owned = state.get("remote_active_run_id") or gate.get("owned_run_id")
        retrying = retry_claim_id is not None
        pending = gate.get("pending_claim") or {}
        operation = state.get("operation") or {}
        valid_operation = (
            not operation
            or operation.get("kind") == "claim"
            and operation.get("run_id") == retry_claim_id
        )
        if retrying and (
            checkpoint != "claim"
            or pending.get("run_id") != retry_claim_id
            or not valid_operation
        ):
            raise JournalError(
                "Claim retry must match the original pending reconciliation intent."
            )
        if checkpoint == "claim" and not retrying and (pending or operation):
            reasons.append("reconciliation_required")
        if checkpoint == "claim" and owned:
            reasons.append("resume_owned_run_first")
        if checkpoint != "claim" and owned != run_id:
            reasons.append("ownership_unknown")
        elif checkpoint != "claim" and run_id not in gate["attempts"]:
            reasons.append("claim_accounting_unknown")
        if (
            capacity < 1
            or active_count < 0
            or checkpoint == "claim"
            and active_count >= capacity
        ):
            reasons.append("capacity")
        started = 0 if interval is None else gate["counts"].get(interval.id, 0)
        usage_configuration = {
            **configuration,
            "accounts": list(configuration["accounts"]),
        }
        if retrying:
            usage_configuration["accounts"].extend(pending.get("accounts", []))
        if run_id:
            original_accounts = gate.get("attempt_accounts", {}).get(run_id, [])
            usage_configuration["accounts"].extend(original_accounts)
        readings, usage_reasons = self._usage(usage_configuration, gate, now)
        all_draining = bool(readings) and all(
            reading.get("weekly_drain", {}).get("active") for reading in readings
        )
        if (
            checkpoint == "claim"
            and started >= controls["tasks_per_window"]
            and not all_draining
        ):
            reasons.append("window_limit")
        reasons.extend(usage_reasons)
        poll = timedelta(seconds=controls["polling_interval_seconds"])
        next_check = now + poll
        if next_boundary is not None:
            next_check = min(next_check, next_boundary)
        for reading in readings:
            drain = reading.get("weekly_drain")
            if drain:
                start = datetime.fromisoformat(drain["starts_at"])
                if now < start:
                    next_check = min(next_check, start)
                if drain.get("suppressed_until"):
                    next_check = min(
                        next_check, datetime.fromisoformat(drain["suppressed_until"])
                    )
            for window in reading["windows"]:
                expiry = datetime.fromisoformat(window["observed_at"]) + timedelta(
                    seconds=self.max_usage_age_seconds
                )
                if now < expiry:
                    next_check = min(next_check, expiry)
                if window["reset_at"] and now < datetime.fromisoformat(
                    window["reset_at"]
                ):
                    next_check = min(
                        next_check, datetime.fromisoformat(window["reset_at"])
                    )
        if not now <= utc(self.clock()) < next_check:
            reasons.append("checkpoint_expired")
        decision = GateDecision(
            not reasons,
            tuple(dict.fromkeys(reasons)),
            stamp(now) or "",
            checkpoint,
            run_id,
            configuration["revision"],
            None if interval is None else interval.data(),
            stamp(next_boundary),
            stamp(next_check) or "",
            controls["reserve_enabled"] or controls.get("token_budget") is not None,
            controls["minimum_remaining_usage_percent"],
            tuple(readings),
            started,
            controls.get("token_budget"),
        )
        gate["checkpoint"] = decision.data()
        if run_id:
            waiting = (
                None
                if checkpoint == "periodic" and decision.permits_active_prompt
                else decision
            )
            self._wait(gate, run_id, waiting, now)
        self.journal.save(state)
        return decision

    def _usage(self, configuration: dict[str, Any], gate, now: datetime):
        controls = configuration["global"]
        budget = controls.get("token_budget")
        enforced = controls["reserve_enabled"] or budget is not None
        reserve = controls["minimum_remaining_usage_percent"]
        thresholds = (
            None
            if budget is None
            else {
                "weekly": budget["weekly_remaining_percent"],
                "five_hour": budget["five_hour_remaining_percent"],
            }
        )
        drain_hours, drain_target = 0, 0
        if budget is not None:
            hours = budget.get("drain_at_hours")
            target = budget.get("drain_remaining_percent")
            if (
                type(hours) is int
                and 1 <= hours <= 167
                and type(target) is int
                and 0 <= target <= min(100, budget["weekly_remaining_percent"])
            ):
                drain_hours, drain_target = hours, target
        drain_history = {
            key: entry
            for key, entry in gate.get("weekly_drain_history", {}).items()
            if now < datetime.fromisoformat(entry["reset_at"])
        }
        reports = []
        reasons = []
        accounts = configuration["accounts"]
        if enforced and not accounts:
            reasons.append("usage_missing_accounts")
        seen = set()
        for account in accounts:
            key = (account["backend"], account["credential_id"])
            if key in seen:
                continue
            seen.add(key)
            report = {
                "backend": key[0],
                "credential_id": key[1],
                "status": "missing",
                "windows": [],
            }
            adapter = self.adapters.get(key)
            if adapter is None:
                reports.append(report)
                if enforced:
                    reasons.append("usage_missing")
                continue
            try:
                reading = adapter.read_usage(account, now)
                valid = self._reading(
                    report,
                    reading,
                    utc(self.clock()),
                    reserve,
                    thresholds,
                    drain_enabled=bool(drain_hours),
                )
            except Exception:
                # Provider errors never become an unlimited allowance or leak provider text.
                report["status"] = "unavailable"
            else:
                history_key = f"{key[0]}:{key[1]}"
                previous = drain_history.get(history_key)
                if drain_hours or previous:
                    current = self._track_weekly_drain(
                        report, now, drain_hours, drain_target, valid, previous
                    )
                    if current:
                        drain_history[history_key] = current
            reports.append(report)
            if enforced and report["status"] != "ready":
                reasons.append(f"usage_{report['status']}")
        if drain_history:
            gate["weekly_drain_history"] = drain_history
        else:
            gate.pop("weekly_drain_history", None)
        return reports, reasons

    def _reading(
        self,
        report,
        reading: UsageReading,
        now: datetime,
        reserve: float,
        thresholds=None,
        *,
        drain_enabled=False,
    ) -> bool:
        if not reading.supported:
            report["status"] = "unsupported"
            return False
        if not reading.windows:
            report["status"] = "missing"
            return False
        statuses = []
        seen = set()
        for window in reading.windows:
            if (
                not isinstance(window.window_id, str)
                or not 1 <= len(window.window_id) <= 100
                or not isinstance(window.unit, str)
                or not 1 <= len(window.unit) <= 30
            ):
                statuses.append("invalid")
                continue
            threshold = (
                reserve if thresholds is None else thresholds.get(window.window_id)
            )
            observed = utc(window.observed_at)
            reset = None if window.reset_at is None else utc(window.reset_at)
            remaining = window.remaining_percent
            status = "ready"
            if (
                window.window_id in seen
                or window.unit != "percent"
                or threshold is None
            ):
                status = "invalid"
            elif (
                type(remaining) not in (int, float)
                or not math.isfinite(remaining)
                or not 0 <= remaining <= 100
            ):
                status = "invalid"
            elif (
                observed > now
                or (now - observed).total_seconds() >= self.max_usage_age_seconds
            ):
                status = "stale"
            elif reset is not None and reset <= now:
                status = "stale"
            elif remaining <= threshold:
                status = "reserve"
            seen.add(window.window_id)
            statuses.append(status)
            safe_remaining = remaining if status != "invalid" else None
            report["windows"].append(
                {
                    "window_id": window.window_id,
                    "remaining_percent": safe_remaining,
                    "observed_at": stamp(observed),
                    "reset_at": stamp(reset),
                    "unit": window.unit,
                    "status": status,
                }
            )
        if thresholds is not None and not set(thresholds).issubset(seen):
            statuses.append("missing")
        unusable = next(
            (status for status in statuses if status not in {"ready", "reserve"}), None
        )
        report["status"] = (
            unusable
            if drain_enabled and unusable
            else next((status for status in statuses if status != "ready"), "ready")
        )
        return unusable is None

    def _track_weekly_drain(self, report, checked_at, hours, target, valid, previous):
        weekly_windows = [
            window for window in report["windows"] if window["window_id"] == "weekly"
        ]
        # The weekly signal can arrive while the 5-hour reading is unusable.
        if len(weekly_windows) != 1:
            return previous
        weekly = weekly_windows[0]
        if weekly["status"] not in {"ready", "reserve"}:
            return previous
        observed = weekly["observed_at"]
        remaining = weekly["remaining_percent"]
        new_observation = previous is None or datetime.fromisoformat(
            observed
        ) >= datetime.fromisoformat(previous["observed_at"])
        if (
            previous
            and not previous["suppressed"]
            and new_observation
            and remaining > previous["remaining_percent"]
        ):
            previous = {**previous, "suppressed": True}
        suppressed_until = (
            previous["reset_at"] if previous and previous["suppressed"] else None
        )
        active = False
        if valid and hours:
            active = self._apply_weekly_drain(
                report, checked_at, hours, target, suppressed_until
            )
        if new_observation and not suppressed_until and (active or previous):
            return {
                "observed_at": observed,
                "remaining_percent": remaining,
                # Keep the first active reset through provider corrections.
                "reset_at": previous["reset_at"] if previous else weekly["reset_at"],
                "suppressed": False,
            }
        return previous

    def _apply_weekly_drain(self, report, checked_at, hours, target, suppressed_until):
        windows = {window["window_id"]: window for window in report["windows"]}
        if any(window["reset_at"] is None for window in windows.values()):
            return False
        weekly = windows["weekly"]
        reset = datetime.fromisoformat(weekly["reset_at"])
        start = reset - timedelta(hours=hours)
        active = suppressed_until is None and start <= checked_at < reset
        report["weekly_drain"] = {"starts_at": stamp(start), "active": active}
        if suppressed_until is not None:
            report["weekly_drain"]["suppressed_until"] = suppressed_until
        if active:
            weekly["status"] = (
                "ready" if weekly["remaining_percent"] > target else "reserve"
            )
            report["status"] = next(
                (
                    window["status"]
                    for window in windows.values()
                    if window["status"] != "ready"
                ),
                "ready",
            )
        return active

    def prepare_claim(
        self, state: dict[str, Any], run_id: str, decision: GateDecision
    ) -> None:
        if (
            not decision.allowed
            or decision.checkpoint != "claim"
            or decision.interval is None
        ):
            raise JournalError("An allowed claim checkpoint is required.")
        gate = state["gates"]
        if not self.current(decision):
            raise CheckpointExpired("The claim checkpoint has expired.")
        if gate.get("pending_claim"):
            raise JournalError("Reconcile the pending claim first.")
        if gate.get("checkpoint") != decision.data():
            raise JournalError("The claim checkpoint has been superseded.")
        gate.setdefault("interval_ends", {})[decision.interval["id"]] = (
            decision.interval["end"]
        )
        gate["pending_claim"] = {
            "run_id": run_id,
            "interval_id": decision.interval["id"],
            "accounts": [
                {"backend": row["backend"], "credential_id": row["credential_id"]}
                for row in decision.readings
            ],
        }
        self.journal.save(state)

    def record_claim(self, state: dict[str, Any], run_id: str) -> None:
        gate = state["gates"]
        if run_id in gate["attempts"]:
            return
        pending = gate.get("pending_claim")
        if not pending or pending["run_id"] != run_id:
            raise JournalError("Reconcile the original claim interval before counting.")
        identity = pending["interval_id"]
        gate["attempts"][run_id] = identity
        gate["counts"][identity] = gate["counts"].get(identity, 0) + 1
        gate.setdefault("attempt_accounts", {})[run_id] = pending["accounts"]
        gate["owned_run_id"] = run_id
        gate["pending_claim"] = None
        gate["checkpoint"] = None
        self.journal.save(state)

    def abandon_claim(self, state: dict[str, Any], run_id: str) -> None:
        gate = state["gates"]
        pending = gate.get("pending_claim")
        if not pending or pending["run_id"] != run_id:
            raise JournalError("Claim reconciliation does not match.")
        gate["pending_claim"] = None
        self.journal.save(state)

    def complete_run(self, state: dict[str, Any], run_id: str) -> None:
        gate = state["gates"]
        if gate.get("owned_run_id") != run_id:
            raise JournalError("Completion does not match the owned run.")
        self._wait(gate, run_id, None, utc(self.clock()))
        gate["owned_run_id"] = None
        if state.get("remote_active_run_id") == run_id:
            state["remote_active_run_id"] = None
        self.journal.save(state)

    def _wait(self, gate, run_id, decision, now):
        wait = gate["waits"].setdefault(
            run_id, {"paused_seconds": 0, "started_at": None}
        )
        if decision is not None and not decision.allowed:
            if wait["started_at"] is None:
                wait["started_at"] = stamp(now)
            wait["checkpoint"] = decision.checkpoint
            wait["reasons"] = list(decision.reasons)
            return
        if wait["started_at"] is not None:
            start = datetime.fromisoformat(wait["started_at"])
            wait["paused_seconds"] += max(0, (now - start).total_seconds())
            wait["started_at"] = None
        wait["reasons"] = []

    def paused_seconds(self, state: dict[str, Any], run_id: str) -> float:
        wait = state.get("gates", {}).get("waits", {}).get(run_id, {})
        elapsed = wait.get("paused_seconds", 0)
        if wait.get("started_at"):
            start = datetime.fromisoformat(wait["started_at"])
            elapsed += max(0, (utc(self.clock()) - start).total_seconds())
        return elapsed
