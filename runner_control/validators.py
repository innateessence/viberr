import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError


BACKENDS = ["codex", "claude", "opencode"]
MAX_SCHEDULE_WINDOWS = 32
WINDOW_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
STAGE_FIELDS = ("backend", "model", "instructions", "credential_id")
OVERRIDE_FIELDS = tuple(
    f"{stage}_{field}" for stage in ("implementation",) for field in STAGE_FIELDS
)
OVERRIDE_FIELDS += (
    "setup_commands",
    "validation_commands",
    "issue_credential_id",
    "repository_credential_id",
    "execution_policy",
    "factory",
)


def validate_timezone(value):
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError(
            "Enter an IANA timezone, such as America/Los_Angeles."
        ) from None


def validate_windows(value):
    if not isinstance(value, list) or len(value) > MAX_SCHEDULE_WINDOWS:
        raise ValidationError(
            f"Enter a list of at most {MAX_SCHEDULE_WINDOWS} windows."
        )
    for window in value:
        if not isinstance(window, dict) or set(window) != {"days", "start", "end"}:
            raise ValidationError("Each window needs days, start and end.")
        days = window["days"]
        if not valid_window_days(days):
            raise ValidationError(
                "Days must contain weekday numbers 0 (Monday) through 6 (Sunday)."
            )
        if not all(valid_window_time(window[key]) for key in ("start", "end")):
            raise ValidationError("Window times must use HH:MM.")
        if window["start"] == window["end"]:
            raise ValidationError(
                "Window start and end must differ; use continuous for all day."
            )


def valid_window_days(days):
    if not isinstance(days, list) or not days:
        return False
    return all(type(day) is int and day in range(7) for day in days)


def valid_window_time(value):
    return isinstance(value, str) and WINDOW_TIME.fullmatch(value) is not None


def validate_commands(value):
    if not isinstance(value, list) or len(value) > 100:
        raise ValidationError("Enter a list of at most 100 commands.")
    if any(
        not isinstance(command, str) or not command.strip() or len(command) > 4000
        for command in value
    ):
        raise ValidationError(
            "Commands must be nonempty strings of at most 4000 characters."
        )
    for command in value:
        validate_json_text(command)


def validate_json_text(value):
    if "\x00" in value:
        raise ValidationError("Text cannot contain null characters.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValidationError("Enter valid Unicode text.") from None


def validate_execution_policy(value):
    from vibearr_runner.policy import ExecutionPolicy, PolicyError

    try:
        ExecutionPolicy.from_data(value)
    except PolicyError as exc:
        raise ValidationError(str(exc)) from None


def validate_overrides(value):
    if not isinstance(value, dict) or set(value) - set(OVERRIDE_FIELDS):
        raise ValidationError("Enter supported project override fields.")
    for key, entry in value.items():
        if not isinstance(entry, dict) or entry.get("mode") not in (
            "inherit",
            "replace",
            "clear",
        ):
            raise ValidationError(
                "Each override needs an inherit, replace or clear mode."
            )
        if set(entry) - {"mode", "value"}:
            raise ValidationError("Unknown override property.")
        if key in {"execution_policy", "factory"} and entry["mode"] == "clear":
            raise ValidationError(
                "Execution policy cannot be cleared; inherit or replace it."
            )
        if entry["mode"] != "replace":
            continue
        replacement = entry.get("value")
        if key == "execution_policy":
            validate_execution_policy(replacement)
        elif key == "factory":
            from .factory_configuration import validate_factory_configuration

            validate_factory_configuration(replacement)
        elif key.endswith("commands"):
            validate_commands(replacement)
        elif key.endswith("credential_id"):
            if type(replacement) is not int or replacement < 1:
                raise ValidationError("Choose a saved credential.")
        elif (
            not isinstance(replacement, str)
            or not replacement.strip()
            or len(replacement) > 20000
        ):
            raise ValidationError(
                "Replacement text must be nonempty and at most 20000 characters."
            )
        elif key.endswith("backend") and replacement not in BACKENDS:
            raise ValidationError("Choose a supported backend.")
        else:
            validate_json_text(replacement)


def validate_backend_model(backend, model):
    if not model:
        return
    if backend == "claude":
        if (
            len(model) > 200
            or re.fullmatch(r"claude-[a-z0-9]+(?:-[a-z0-9]+)*", model) is None
        ):
            raise ValidationError(
                "Enter a Claude API model ID, such as claude-sonnet-5-5; endpoint URLs and CLI aliases are unsupported."
            )
        return

    from vibearr_runner.opencode_connection import valid_model

    if not valid_model(model):
        if backend == "opencode":
            raise ValidationError(
                "Enter a provider model ID, such as qwen3-coder:30b; URLs, whitespace and CLI arguments are unsupported."
            )
        raise ValidationError(
            "Enter a model ID without URLs, whitespace or CLI arguments."
        )
    if backend == "codex" and (
        model.lower().startswith("claude-") or ":" in model or "/" in model
    ):
        raise ValidationError("Enter a Codex model ID, such as gpt-6.3-astra.")
