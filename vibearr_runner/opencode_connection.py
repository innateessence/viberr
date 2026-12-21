"""Validate native model identifiers without commands or endpoints."""

import re
from typing import Any


def valid_model(value: Any) -> bool:
    component = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
    pattern = component + r"(?:/" + component + r")*(?::" + component + r")?"
    return (
        isinstance(value, str)
        and len(value) <= 200
        and re.fullmatch(pattern, value) is not None
    )


def valid_backend_model(backend: str | None, model: Any) -> bool:
    if not valid_model(model):
        return False
    if backend == "claude":
        return re.fullmatch(r"claude-[a-z0-9]+(?:-[a-z0-9]+)*", model) is not None
    if backend == "codex":
        return not (model.lower().startswith("claude-") or ":" in model or "/" in model)
    return True
