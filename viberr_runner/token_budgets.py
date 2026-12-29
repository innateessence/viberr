"""Shared policy validation and threshold calculation for subscription windows."""

from datetime import datetime, timedelta


WINDOW_MINUTES = {"weekly": 7 * 24 * 60, "five_hour": 5 * 60}


def valid_policy(policy):
    if not isinstance(policy, dict) or policy.keys() != WINDOW_MINUTES.keys():
        return False
    for window, duration in WINDOW_MINUTES.items():
        entry = policy[window]
        if not isinstance(entry, dict) or entry.keys() != {"reserve", "drains"}:
            return False
        reserve, drains = entry["reserve"], entry["drains"]
        if reserve is not None and (
            type(reserve) is not int or not 0 <= reserve <= 100
        ):
            return False
        if not isinstance(drains, list) or drains and reserve is None:
            return False
        prior_minutes, prior_target = duration, reserve
        for stage in drains:
            if not isinstance(stage, list) or len(stage) != 2:
                return False
            minutes, target = stage
            if (
                type(minutes) is not int
                or not 0 < minutes < prior_minutes
                or type(target) is not int
                or prior_target is None
                or not 0 <= target <= prior_target
            ):
                return False
            prior_minutes, prior_target = minutes, target
    return True


def subscription_limits(
    policy,
    window,
    now: datetime,
    reset: datetime,
    suppressed_until: datetime | None = None,
):
    entry = policy[window]
    target = entry["reserve"] or 0
    active = False
    next_change = reset
    if suppressed_until is not None and now < suppressed_until:
        next_change = min(reset, suppressed_until)
    else:
        suppressed_until = None
        for minutes, stage_target in entry["drains"]:
            start = reset - timedelta(minutes=minutes)
            if now < start:
                next_change = start
                break
            target = stage_target
            active = True
    return {
        "target_percent": target,
        "drain_active": active,
        "next_change_at": next_change.isoformat(),
        "suppressed_until": suppressed_until.isoformat() if suppressed_until else None,
    }


def has_active_drain(reading):
    return reading.get("weekly_drain", {}).get("active") is True or any(
        limits.get("drain_active") is True
        for limits in reading.get("window_limits", {}).values()
    )
