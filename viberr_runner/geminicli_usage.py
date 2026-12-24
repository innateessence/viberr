"""Parse the observed Antigravity CLI quota format for a verified weekly model group."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from .gates import UsageReading, UsageWindow, utc


def _weekly_bucket(groups: object) -> dict[str, Any]:
    expected = {"Gemini Models": "gemini-weekly", "Claude and GPT models": "3p-weekly"}
    fields = {
        "id",
        "name",
        "description",
        "window",
        "remaining_fraction",
        "reset_time",
        "disabled",
    }
    seen = set()
    weekly = None
    if not isinstance(groups, list) or not 1 <= len(groups) <= len(expected):
        raise ValueError("GeminiCLI usage groups are missing or unsupported.")
    for group in groups:
        name = group.get("name") if isinstance(group, dict) else None
        if not isinstance(name, str) or name not in expected or name in seen:
            raise ValueError("GeminiCLI usage groups are ambiguous or unsupported.")
        seen.add(name)
        buckets = group.get("buckets")
        if not isinstance(buckets, list) or len(buckets) != 1:
            raise ValueError("GeminiCLI quota limits are missing or unsupported.")
        bucket = buckets[0]
        if (
            not isinstance(bucket, dict)
            or bucket.get("id") != expected[name]
            or bucket.get("window") != "weekly"
            or bucket.get("disabled", False) is not False
            or bucket.keys() - fields
        ):
            raise ValueError("GeminiCLI quota limits are ambiguous or unsupported.")
        if name == "Gemini Models":
            weekly = bucket
    if weekly is None:
        raise ValueError("GeminiCLI weekly quota is missing.")
    return weekly


def parse_geminicli_usage(
    payload: object,
    *,
    model_id: str,
    weekly_models: frozenset[str],
    observed_at: datetime,
) -> UsageReading:
    """Normalize one successful usage read using an independently verified model mapping.

    The caller supplies the current account's exact model IDs for the Gemini weekly
    bucket and the query start time. The CLI descriptions only contain display names.
    The claim or prompt gate checks the reading's age at the point of use.
    """
    if (
        not model_id
        or not isinstance(weekly_models, frozenset)
        or model_id not in weekly_models
    ):
        raise ValueError("GeminiCLI weekly quota does not cover the selected model.")
    if (
        not isinstance(payload, dict)
        or payload.get("status") != "SUCCESS"
        or payload.get("error")
    ):
        raise ValueError("GeminiCLI usage did not succeed.")
    turns = payload.get("num_turns")
    usage = payload.get("usage")
    if (
        type(turns) is not int
        or turns != 0
        or payload.get("conversation_id", "") != ""
        or not isinstance(usage, dict)
        or not {"input_tokens", "output_tokens", "total_tokens"} <= usage.keys()
        or any(type(count) is not int or count != 0 for count in usage.values())
    ):
        raise ValueError("GeminiCLI usage must complete without a model turn.")
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise ValueError("GeminiCLI usage command result is missing.")
    data = command.get("data")
    weekly = _weekly_bucket(data.get("groups") if isinstance(data, dict) else None)
    remaining = weekly.get("remaining_fraction")
    if (
        not isinstance(remaining, (int, float))
        or isinstance(remaining, bool)
        or not 0 <= remaining <= 1
    ):
        raise ValueError("GeminiCLI weekly quota fraction is invalid.")
    reset = weekly.get("reset_time")
    if not isinstance(reset, str) or not 1 <= len(reset) <= 40:
        raise ValueError("GeminiCLI weekly quota reset is missing.")
    try:
        observed = utc(observed_at)
        reset_at = utc(datetime.fromisoformat(reset))
    except (AttributeError, OverflowError, ValueError):
        raise ValueError(
            "GeminiCLI quota times must include valid timezones."
        ) from None
    if reset_at <= observed:
        raise ValueError("GeminiCLI weekly quota reset has passed.")
    # Binary float multiplication can put a fraction exactly at reserve above it.
    percent = float(Decimal(str(remaining)) * 100)
    return UsageReading(True, (UsageWindow("weekly", percent, observed, reset_at),))
