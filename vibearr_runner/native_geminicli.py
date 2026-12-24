"""Read Antigravity CLI's pinned one-turn headless stream without exposing diagnostics."""

import json
import math
import re
from uuid import UUID

from .native_codex import MAX_EVENTS, MAX_OUTPUT
from .native_sessions import NativeSessionError


TOKEN_FIELDS = {
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
}
STEP_FIELDS = {
    "conversation_id",
    "step_index",
    "step_type",
    "state",
    "text_delta",
    "duration_seconds",
    "usage",
}
RESULT_FIELDS = {
    "conversation_id",
    "status",
    "response",
    "duration_seconds",
    "num_turns",
    "usage",
    "error",
}
FAILED_STATUSES = ("ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING")
UNSAFE_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
GREETING = re.compile(
    r"(?:hello|hi|hey|greetings)(?: there)?[.!]?", re.IGNORECASE | re.ASCII
)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON field.")
        value[key] = item
    return value


def _invalid_constant(_value):
    raise ValueError("Nonfinite JSON constant.")


def _finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite JSON number.")
    return number


def _json(content):
    return json.loads(
        content,
        object_pairs_hook=_unique_object,
        parse_constant=_invalid_constant,
        parse_float=_finite_number,
    )


def _duration(event):
    if "duration_seconds" not in event:
        return
    duration = event["duration_seconds"]
    if type(duration) not in (int, float) or not 0 <= duration < 2**63:
        raise NativeSessionError("GeminiCLI reported an invalid duration.")


def _usage(value):
    if (
        not isinstance(value, dict)
        or value.keys() != TOKEN_FIELDS
        or any(
            type(count) is not int or not 0 <= count < 2**63 for count in value.values()
        )
    ):
        raise NativeSessionError("GeminiCLI reported invalid token usage.")
    return value


def _text(value):
    if not isinstance(value, str) or UNSAFE_TEXT.search(value):
        raise NativeSessionError("GeminiCLI emitted invalid response text.")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise NativeSessionError("GeminiCLI emitted invalid response text.") from None
    return value


def _failure_reason(error):
    description = error.casefold()
    if any(
        term in description
        for term in ("resource_exhausted", "quota", "rate limit", "rate_limit", "429")
    ):
        return "GeminiCLI allowance or capacity is unavailable. Refresh the allowance before retrying."
    if any(
        term in description
        for term in (
            "authentication",
            "unauthorized",
            "login required",
            "token expired",
            "401",
        )
    ):
        return (
            "GeminiCLI login is unavailable or expired. Reconnect the selected account."
        )
    return "GeminiCLI reported an unsuccessful turn."


class GeminiEvents:
    def __init__(self, model, content):
        self.model = model
        self.events = []
        self.session_id = ""
        self.completed = False
        self.failed = False
        self.failure_reason = ""
        self.response = ""
        self.usage = {}
        self._turn_started = False
        self._step_index = -1
        self._step_type = ""
        self._step_done = True
        self._response_deltas = []
        self._read(content)

    def _read(self, content):
        if len(content) > MAX_OUTPUT:
            raise NativeSessionError("GeminiCLI output exceeds its byte limit.")
        if not content:
            return
        lines = content.split(b"\n")
        if lines.pop():
            raise NativeSessionError("GeminiCLI output ended mid-event.")
        if len(lines) > MAX_EVENTS:
            raise NativeSessionError("GeminiCLI event count exceeds its limit.")
        for line in lines:
            self._event(line)

    def _event(self, line):
        if self.completed or self.failed:
            raise NativeSessionError(
                "GeminiCLI emitted output after its terminal result."
            )
        try:
            event = _json(line.decode("utf-8"))
        except (ValueError, UnicodeError, RecursionError):
            # Worker logs combine stdout and stderr. Even a successful turn can issue a soft denial there.
            raise NativeSessionError(
                "GeminiCLI emitted a diagnostic or malformed event."
            ) from None
        if not isinstance(event, dict):
            raise NativeSessionError("GeminiCLI event must be an object.")
        kind = event.get("event")
        if kind == "init":
            self._init(event)
            return
        if kind not in ("step_update", "result") or event.keys() != {"event", kind}:
            raise NativeSessionError("GeminiCLI event type or fields are unsupported.")
        payload = event[kind]
        if (
            not isinstance(payload, dict)
            or payload.get("conversation_id") != self.session_id
        ):
            raise NativeSessionError("GeminiCLI conversation is missing or changed.")
        if kind == "result":
            self._result(payload)
        elif self.session_id:
            self._step(payload)
        else:
            raise NativeSessionError("GeminiCLI emitted a step before initialization.")

    def _init(self, event):
        if self.session_id or event.keys() != {"event", "conversation_id", "init"}:
            raise NativeSessionError(
                "GeminiCLI initialization is duplicate or malformed."
            )
        identity = event["conversation_id"]
        try:
            valid = (
                isinstance(identity, str)
                and len(identity) == 36
                and str(UUID(identity)) == identity
            )
        except ValueError:
            valid = False
        if not valid:
            raise NativeSessionError("GeminiCLI conversation identity is invalid.")
        init = event["init"]
        if not isinstance(init, dict) or init.keys() != {
            "cwd",
            "tools",
            "permission_mode",
            "model",
        }:
            raise NativeSessionError("GeminiCLI initialization fields are unsupported.")
        if not _text(init["cwd"]).startswith("/") or init["model"] != self.model:
            raise NativeSessionError(
                "GeminiCLI initialization differs from the selected model or working directory."
            )
        # The upstream stream describes available tools. Accept only a tool-free configuration for private work.
        if init["permission_mode"] != "request-review" or init["tools"] != []:
            raise NativeSessionError(
                "GeminiCLI advertised unsupported tool access or permissions."
            )
        self.session_id = identity
        self.events.append({"kind": "session.started", "session_id": identity})

    def _step(self, step):
        kind = step.get("step_type")
        if (
            kind not in ("user_input", "agent_response", "checkpoint")
            or step.keys() - STEP_FIELDS
        ):
            raise NativeSessionError(
                "GeminiCLI emitted tool activity or an unsupported step."
            )
        index, state = step.get("step_index"), step.get("state")
        if (
            type(index) is not int
            or not 0 <= index < 2**63
            or state not in ("ACTIVE", "DONE")
        ):
            raise NativeSessionError("GeminiCLI step index or state is invalid.")
        if index < self._step_index or (
            index == self._step_index and (self._step_done or kind != self._step_type)
        ):
            raise NativeSessionError(
                "GeminiCLI step regressed, changed type or repeated its completion."
            )
        if index > self._step_index:
            if not self._step_done:
                raise NativeSessionError(
                    "GeminiCLI started a step before the previous step completed."
                )
            if kind == "user_input":
                if self._turn_started:
                    raise NativeSessionError(
                        "GeminiCLI emitted more than one user turn."
                    )
                self._turn_started = True
                self.events.append({"kind": "turn.started"})
            elif not self._turn_started:
                raise NativeSessionError(
                    "GeminiCLI emitted a step before the user turn."
                )
            if kind == "agent_response" and self._response_deltas:
                raise NativeSessionError("GeminiCLI emitted multiple response steps.")
        if "text_delta" in step and kind != "agent_response":
            raise NativeSessionError("GeminiCLI emitted text outside a response step.")
        if kind == "agent_response":
            self._response_deltas.append(_text(step.get("text_delta", "")))
        _duration(step)
        if "usage" in step:
            _usage(step["usage"])
        self._step_index, self._step_type, self._step_done = (
            index,
            kind,
            state == "DONE",
        )

    def _result(self, result):
        status = result.get("status")
        turns = result.get("num_turns")
        if (
            result.keys() - RESULT_FIELDS
            or type(turns) is not int
            or turns not in (0, 1)
        ):
            raise NativeSessionError(
                "GeminiCLI terminal result fields or turn count are invalid."
            )
        _duration(result)
        self.usage = _usage(result["usage"]) if "usage" in result else {}
        response = _text(result.get("response", ""))
        if status in FAILED_STATUSES and (self.session_id or turns == 0):
            self.failed = True
            self.failure_reason = _failure_reason(_text(result.get("error", "")))
            self.events.append({"kind": "error", "text": self.failure_reason})
            return
        if (
            status != "SUCCESS"
            or "error" in result
            or turns != 1
            or not self.session_id
            or not self._step_done
        ):
            raise NativeSessionError(
                "GeminiCLI terminal result is invalid or inconsistent."
            )
        deltas = "".join(self._response_deltas)
        if not self.usage or not response.strip() or deltas != response:
            raise NativeSessionError(
                "GeminiCLI terminal response or usage is missing or inconsistent."
            )
        self.response = response
        self.completed = True
        self.events.append(
            {"kind": "turn.completed", "usage": dict(self.usage), "unit": "tokens"}
        )

    def validate_greeting(self):
        if GREETING.fullmatch(self.response.strip()) is None:
            raise NativeSessionError(
                "GeminiCLI authentication probe returned an invalid greeting."
            )

    def review_report(self, source):
        from vibearr_executor.artifacts import unpack

        from .review_contract import (
            MAX_REVIEW_REPORT,
            review_lines,
            review_source,
            validate_review_report,
        )

        if len(self.response.encode("utf-8")) >= MAX_REVIEW_REPORT:
            raise NativeSessionError(
                "GeminiCLI review response exceeds its byte limit."
            )
        try:
            bundle = _json(unpack(source)["review.json"][1].decode("utf-8"))
            if review_source(bundle) != source:
                raise ValueError("Review input is not canonical.")
            return validate_review_report(_json(self.response), review_lines(bundle))
        except (KeyError, TypeError, ValueError, UnicodeError, RecursionError):
            raise NativeSessionError(
                "GeminiCLI returned an invalid or unsafe private review."
            ) from None
