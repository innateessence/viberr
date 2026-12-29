"""Processing policy only; callers still need release, ownership, and sandbox checks."""

import hashlib
import json
import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Callable, Protocol, cast
from zoneinfo import ZoneInfo

from .journal import Journal, JournalError
from .token_budgets import subscription_limits, valid_policy


AccountKey = tuple[str, int | None]
SUBSCRIPTION_BACKENDS = {"codex", "claude", "geminicli"}
DEFAULT_USAGE_MAX_AGE_SECONDS = 300
MAX_GATE_REPORT_BYTES = 65536
MAX_GATE_REPORT_READINGS = 128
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
class CodexWeeklyOnly:
    """Authenticated capability from the same account allowance reading."""

    account: str
    observed_at: datetime


@dataclass(frozen=True)
class UsageReading:
    supported: bool
    windows: tuple[UsageWindow, ...] = ()
    codex_weekly_only: CodexWeeklyOnly | None = None


@dataclass(frozen=True)
class SubscriptionBinding:
    key: str
    credential_ids: tuple[int, ...]


class UsageAdapter(Protocol):
    def read_usage(self, account: dict[str, Any], now: datetime) -> UsageReading: ...


class VerifiedUsageAdapter(Protocol):
    def bind(self, account: dict[str, Any]) -> SubscriptionBinding: ...

    def read_usage(
        self, account: dict[str, Any], now: datetime, *, binding: SubscriptionBinding
    ) -> UsageReading: ...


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
    schema_version: int = 1
    accounts: tuple[dict[str, Any], ...] = ()

    @property
    def permits_active_prompt(self) -> bool:
        return permits_active_prompt(self.reasons)

    def data(self) -> dict[str, Any]:
        result = asdict(self)
        result.pop("accounts")
        result["reasons"] = list(self.reasons)
        result["readings"] = list(self.readings)
        if self.token_budget is None:
            result.pop("token_budget")
        return result

    def report_data(self) -> dict[str, Any]:
        report = self.data()
        if self.schema_version == 1:
            return report
        report["readings"] = []
        available = MAX_GATE_REPORT_BYTES - len(json.dumps({"report": report}).encode())
        for reading in self.readings[:MAX_GATE_REPORT_READINGS]:
            size = len(json.dumps(reading).encode()) + 2
            if size > available:
                break
            available -= size
            report["readings"].append(reading)
        return report


def permits_active_prompt(reasons: Iterable[str]) -> bool:
    ignorable = {
        "checkpoint_expired",
        "usage_missing",
        "usage_unsupported",
        "usage_unavailable",
        "usage_invalid",
        "usage_stale",
        "usage_reserve",
    }
    return all(reason in ignorable for reason in reasons)


def account_key(account: dict[str, Any]) -> AccountKey:
    return account["backend"], account.get("credential_id")


def effective_account(effective: dict[str, Any]) -> dict[str, Any] | None:
    backend = effective.get("implementation_backend")
    return (
        None
        if not backend
        else {
            "backend": backend,
            "credential_id": effective.get("implementation_credential_id"),
        }
    )


def drain_hours(budget: dict[str, Any] | None) -> int:
    hours = (budget or {}).get("drain_at_hours")
    return hours if type(hours) is int and 1 <= hours <= 167 else 0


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
        selected_accounts: list[dict[str, Any]] | None = None,
        alternatives: bool = False,
        usage_cache: dict[str, UsageReading] | None = None,
    ) -> GateDecision:
        owned_checkpoint = checkpoint in {"stage", "model", "periodic"}
        if checkpoint not in {"claim", "idle"} and not owned_checkpoint:
            raise ValueError("Unknown gate checkpoint.")
        if owned_checkpoint and not run_id:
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
        if owned_checkpoint and owned != run_id:
            reasons.append("ownership_unknown")
        elif owned_checkpoint and run_id not in gate["attempts"]:
            reasons.append("claim_accounting_unknown")
        if (
            capacity < 1
            or active_count < 0
            or checkpoint == "claim"
            and active_count >= capacity
        ):
            reasons.append("capacity")
        started = 0 if interval is None else gate["counts"].get(interval.id, 0)
        budget = controls.get("token_budget")
        version = configuration.get("schema_version", 1)
        allowed_accounts = []
        if version == 2:
            frozen = (
                pending.get("accounts", [])
                if retrying
                else (
                    gate.get("attempt_accounts", {}).get(run_id, []) if run_id else None
                )
            )
            readings, usage_reasons, allowed_accounts = self._subscription_usage(
                configuration,
                gate,
                now,
                selected_accounts,
                frozen,
                alternatives,
                {} if usage_cache is None else usage_cache,
            )
        else:
            readings, usage_reasons = self._legacy_usage(
                configuration, gate, now, pending if retrying else None, run_id
            )
            allowed_accounts = [
                {"backend": row["backend"], "credential_id": row["credential_id"]}
                for row in readings
            ]
        reasons.extend(usage_reasons)
        poll = timedelta(seconds=controls["polling_interval_seconds"])
        next_check = now + poll
        if next_boundary is not None:
            next_check = min(next_check, next_boundary)
        permitted_keys = {account_key(account) for account in allowed_accounts}
        for reading in readings:
            if (
                alternatives
                and permitted_keys
                and account_key(reading) not in permitted_keys
            ):
                continue
            next_check = min((next_check, *self.usage_check_boundaries(reading, now)))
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
            controls.get("reserve_enabled", False)
            or budget is not None
            or any(
                row.get("token_budget") is not None or row["backend"] == "geminicli"
                for row in readings
            ),
            controls.get("minimum_remaining_usage_percent", 0),
            tuple(readings),
            started,
            budget,
            version,
            tuple(allowed_accounts),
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

    def usage_check_boundaries(
        self, reading: dict[str, Any], now: datetime
    ) -> Iterable[datetime]:
        drain = reading.get("weekly_drain", {})
        changes = [drain.get("starts_at"), drain.get("suppressed_until")]
        changes.extend(
            limits["next_change_at"]
            for limits in reading.get("window_limits", {}).values()
        )
        for change in changes:
            if change and (at := datetime.fromisoformat(change)) > now:
                yield at
        for window in reading["windows"]:
            if window["status"] not in {"ready", "reserve"}:
                continue
            expiry = datetime.fromisoformat(window["observed_at"]) + timedelta(
                seconds=self.max_usage_age_seconds
            )
            if expiry > now:
                yield expiry
            if (
                window["reset_at"]
                and (reset := datetime.fromisoformat(window["reset_at"])) > now
            ):
                yield reset

    def _legacy_usage(self, configuration, gate, now, pending, run_id):
        usage_configuration = {
            **configuration,
            "accounts": list(configuration["accounts"]),
        }
        if pending:
            usage_configuration["accounts"].extend(pending.get("accounts", []))
        if run_id:
            original_accounts = gate.get("attempt_accounts", {}).get(run_id, [])
            usage_configuration["accounts"].extend(original_accounts)
        return self._usage(usage_configuration, gate, now)

    def _subscription_usage(
        self, configuration, gate, now, selected, frozen, alternatives, usage
    ):
        accounts = {
            account_key(account): account for account in configuration["accounts"]
        }
        disconnected = {
            row["id"]
            for row in configuration.get("credentials", [])
            if row.get("revoked_at")
        }
        fixed = {account_key(account): account for account in (frozen or [])}
        refs = dict.fromkeys(
            account_key(account)
            for account in (
                selected if selected is not None else configuration["accounts"]
            )
        )
        history = {
            key: entry
            for key, entry in gate.get("weekly_drain_history", {}).items()
            if now < datetime.fromisoformat(entry["reset_at"])
        }
        replay_cutoff = now - timedelta(seconds=self.max_usage_age_seconds)
        window_history = {}
        for key, entries in gate.get("subscription_window_history", {}).items():
            live = {
                window: entry
                for window, entry in entries.items()
                if replay_cutoff < datetime.fromisoformat(entry["reset_at"])
            }
            if live:
                window_history[key] = live
        reports, reasons, permitted = [], [], []
        for key in refs:
            account = None if key[1] in disconnected else accounts.get(key)
            budget = account.get("token_budget") if account else None
            if isinstance(budget, dict) and "id" in budget:
                budget = {**budget, "name": f"Budget #{budget['id']}"}
            report = {
                "backend": key[0],
                "credential_id": key[1],
                "status": "missing",
                "windows": [],
                "token_budget": budget,
            }
            pin = {"backend": key[0], "credential_id": key[1]}
            reason = self._subscription_account(
                account,
                report,
                pin,
                now,
                history,
                window_history,
                None if frozen is None else fixed.get(key, {}),
                usage,
            )
            if reason:
                reasons.append(reason)
            else:
                permitted.append(pin)
            reports.append(report)
        if frozen is not None and not refs:
            reasons.append("usage_selection_changed")
        if alternatives and permitted:
            reasons.clear()
        if history:
            gate["weekly_drain_history"] = history
        else:
            gate.pop("weekly_drain_history", None)
        if window_history:
            gate["subscription_window_history"] = window_history
        else:
            gate.pop("subscription_window_history", None)
        return reports, reasons, permitted

    def _subscription_account(
        self, account, report, pin, now, history, window_history, fixed, usage
    ):
        if fixed is not None and not fixed:
            report["status"] = "disconnected"
            return "usage_selection_changed"
        if account is None:
            report["status"] = "disconnected"
            return "usage_disconnected"
        if account["backend"] not in SUBSCRIPTION_BACKENDS:
            report["status"] = "unsupported"
            return None
        if account.get("budget_conflict"):
            report["status"] = "conflict"
            return "usage_conflict"
        if account.get("subscription_verified") is not True:
            report["status"] = "unverified"
            return "usage_unverified"
        budget = report["token_budget"]
        gemini = account["backend"] == "geminicli"
        is_codex = account["backend"] == "codex"
        staged = budget is not None and (
            not isinstance(budget, dict) or "id" not in budget
        )
        if staged and not valid_policy(budget):
            report.update(status="conflict", token_budget=None)
            return "usage_conflict"
        if (
            gemini
            and staged
            and (
                budget["weekly"]["drains"]
                or budget["five_hour"]["reserve"]
                or budget["five_hour"]["drains"]
            )
        ):
            report["status"] = "conflict"
            return "usage_conflict"
        if gemini and budget is not None and not staged:
            weekly_reserve = budget.get("weekly_remaining_percent")
            five_hour_reserve = budget.get("five_hour_remaining_percent")
            configured_drain = budget.get("drain_at_hours", 0)
            if (
                type(weekly_reserve) is not int
                or not 0 <= weekly_reserve <= 100
                or type(five_hour_reserve) is not int
                or five_hour_reserve != 0
                or type(configured_drain) is not int
                or configured_drain != 0
            ):
                report["status"] = "conflict"
                return "usage_conflict"
        candidate = self.adapters.get(account_key(account))
        if getattr(candidate, "bind", None) is None:
            return "usage_missing" if fixed is None else "usage_selection_changed"
        adapter = cast(VerifiedUsageAdapter, candidate)
        try:
            binding = adapter.bind(account)
        except Exception:
            # A missing authority grant cannot authenticate a subscription.
            report["status"] = "unavailable"
            return (
                "usage_selection_changed" if fixed is not None else "usage_unavailable"
            )
        history_key = f"subscription:{account['backend']}:{binding.key}"
        pin["subscription_key"] = history_key
        if fixed is not None and fixed.get("subscription_key") != history_key:
            report["status"] = "disconnected"
            return "usage_selection_changed"
        previous = (
            None
            if gemini
            else self._fold_drain_history(history, history_key, account, binding)
        )
        if staged and previous is not None:
            windows = window_history.setdefault(history_key, {})
            windows["weekly"] = {
                **self._merge_drain_history(
                    windows.get("weekly"), history.pop(history_key)
                ),
                "drain_started": True,
            }
        hours = 0 if gemini else drain_hours(budget)
        target = budget.get("drain_remaining_percent", 0) if budget else 0
        try:
            if history_key not in usage:
                usage[history_key] = adapter.read_usage(account, now, binding=binding)
            reading = usage[history_key]
            if gemini and reading.supported and len(reading.windows) > 1:
                report["status"] = "invalid"
                return "usage_invalid"
            checked_at = utc(self.clock())
            capability = reading.codex_weekly_only if is_codex else None
            if capability is not None:
                status = self._codex_capability_error(
                    reading, capability, binding, checked_at
                )
                if status:
                    report["status"] = status
                    return f"usage_{status}"
            required_windows = (
                ("weekly",) if gemini or capability else ("weekly", "five_hour")
            )
            if staged:
                thresholds = {
                    window: budget[window]["reserve"] or 0
                    for window in required_windows
                }
            else:
                thresholds = {
                    window: budget[f"{window}_remaining_percent"] if budget else 0
                    for window in required_windows
                }
            valid = self._reading(
                report,
                reading,
                checked_at,
                0,
                thresholds,
                prioritize_unusable=staged or is_codex or bool(hours),
                require_reset=True,
            )
            if capability is not None and valid:
                five_hour_reserve = (
                    budget["five_hour"]["reserve"] or 0
                    if staged
                    else (budget.get("five_hour_remaining_percent") if budget else 0)
                )
                if (
                    reading.windows[0].observed_at != capability.observed_at
                    or type(five_hour_reserve) is not int
                    or not 0 <= five_hour_reserve <= 100
                ):
                    report.update(status="invalid", windows=[])
                    return "usage_invalid"
                report["window_capability"] = "weekly_only"
                if five_hour_reserve > 0 or staged and budget["five_hour"]["drains"]:
                    report["status"] = "conflict"
                    valid = False
        except Exception:
            report["status"] = "unavailable"
            report["windows"] = []
        else:
            if staged:
                self._apply_window_limits(
                    report, now, window_history, history_key, valid
                )
            elif hours or previous:
                current = self._track_weekly_drain(
                    report, now, hours, target, valid, previous
                )
                if current:
                    history[history_key] = current
        if (
            report["status"] == "conflict"
            and report.get("window_capability") == "weekly_only"
        ):
            # A reserve edit blocks new prompts while the running prompt may finish.
            return "usage_reserve"
        return (
            f"usage_{report['status']}"
            if (gemini or budget is not None) and report["status"] != "ready"
            else None
        )

    def _apply_window_limits(self, report, now, history, history_key, valid):
        policy = report["token_budget"]
        account = history.get(history_key, {})
        limits_by_window = {}
        conflict = report["status"] == "conflict"
        for window in report["windows"]:
            if window["status"] not in {"ready", "reserve"}:
                continue
            name = window["window_id"]
            observed = datetime.fromisoformat(window["observed_at"])
            reset = datetime.fromisoformat(window["reset_at"])
            remaining = window["remaining_percent"]
            previous = account.get(name)
            if previous:
                original_reset = datetime.fromisoformat(previous["reset_at"])
                # A replay cannot lower a target or demonstrate a new allowance cycle.
                if (
                    observed < datetime.fromisoformat(previous["observed_at"])
                    or observed < original_reset <= now
                ):
                    window["status"] = "stale"
                    if report.pop("window_capability", None) or valid:
                        report["status"] = "stale"
                    valid = False
                    continue
                if original_reset <= now:
                    previous = None
            drain_started = bool(previous and previous["drain_started"])
            refilled = drain_started and (
                previous["suppressed"] or remaining > previous["remaining_percent"]
            )
            suppressed_until = (
                datetime.fromisoformat(previous["reset_at"]) if refilled else None
            )
            limits = subscription_limits(policy, name, now, reset, suppressed_until)
            account[name] = {
                "observed_at": window["observed_at"],
                "remaining_percent": remaining,
                # Provider corrections during a drain do not move its original refill deadline.
                "reset_at": (
                    previous["reset_at"] if drain_started else window["reset_at"]
                ),
                "drain_started": drain_started or limits["drain_active"],
                "suppressed": refilled,
            }
            if not conflict:
                limits_by_window[name] = limits
                window["status"] = (
                    "ready" if remaining > limits["target_percent"] else "reserve"
                )
        if account:
            history[history_key] = account
        if limits_by_window:
            report["window_limits"] = limits_by_window
        if valid:
            report["status"] = next(
                (
                    window["status"]
                    for window in report["windows"]
                    if window["status"] != "ready"
                ),
                "ready",
            )

    def _codex_capability_error(self, reading, capability, binding, now):
        if (
            capability.account != binding.key
            or not reading.supported
            or len(reading.windows) != 1
            or reading.windows[0].window_id != "weekly"
        ):
            return "invalid"
        try:
            observed = utc(capability.observed_at)
        except (AttributeError, ValueError):
            return "invalid"
        if (
            observed > now
            or (now - observed).total_seconds() >= self.max_usage_age_seconds
        ):
            return "stale"
        return None

    def _merge_drain_history(self, previous, other):
        if previous is None or previous == other:
            return other
        # Conflicting records may disagree about an in-progress refill.
        return {
            **max((previous, other), key=lambda entry: entry["observed_at"]),
            "reset_at": max(previous["reset_at"], other["reset_at"]),
            "suppressed": True,
        }

    def _fold_drain_history(self, history, history_key, account, binding):
        previous = history.get(history_key)
        for reference in binding.credential_ids:
            old = history.pop(f"{account['backend']}:{reference}", None)
            if old is None:
                continue
            previous = self._merge_drain_history(previous, old)
        if previous:
            history[history_key] = previous
        return previous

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
            if key[0] == "geminicli":
                # Legacy configurations do not bind a verified subscription account.
                report["status"] = "unsupported"
                reports.append(report)
                reasons.append("usage_unsupported")
                continue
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
                    prioritize_unusable=bool(drain_hours),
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
        prioritize_unusable=False,
        require_reset=False,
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
            try:
                observed = utc(window.observed_at)
                reset = None if window.reset_at is None else utc(window.reset_at)
            except (AttributeError, ValueError):
                statuses.append("invalid")
                continue
            remaining = window.remaining_percent
            status = "ready"
            if (
                window.window_id in seen
                or window.unit != "percent"
                or threshold is None
                or require_reset
                and reset is None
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
            if require_reset and (threshold is None or window.unit != "percent"):
                continue
            if require_reset and status == "invalid":
                original = next(
                    (
                        row
                        for row in report["windows"]
                        if row["window_id"] == window.window_id
                    ),
                    None,
                )
                if original:
                    original.update(status="invalid", remaining_percent=None)
                    continue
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
            if prioritize_unusable and unusable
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
        if weekly["reset_at"] is None:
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
        opening = datetime.fromisoformat(weekly["reset_at"]) - timedelta(hours=hours)
        inside_drain = bool(hours and opening <= checked_at)
        if (
            new_observation
            and not suppressed_until
            and (active or inside_drain or previous)
        ):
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
        self,
        state: dict[str, Any],
        run_id: str,
        decision: GateDecision,
        *,
        selection=None,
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
            "accounts": list(decision.accounts),
            "configuration_revision": decision.configuration_revision,
        }
        if selection is not None:
            gate["pending_claim"]["selection"] = selection.data()
        self.journal.save(state)

    def record_claim(
        self, state: dict[str, Any], run_id: str, account: dict[str, Any] | None = None
    ) -> None:
        gate = state["gates"]
        if run_id in gate["attempts"]:
            return
        pending = gate.get("pending_claim")
        if not pending or pending["run_id"] != run_id:
            raise JournalError("Reconcile the original claim interval before counting.")
        identity = pending["interval_id"]
        gate["attempts"][run_id] = identity
        gate["counts"][identity] = gate["counts"].get(identity, 0) + 1
        gate.setdefault("attempt_accounts", {})[run_id] = [
            row
            for row in pending["accounts"]
            if account is None or account_key(row) == account_key(account)
        ]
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
