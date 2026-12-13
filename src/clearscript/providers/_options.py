"""Shared request validation at the boundary between provider kwargs and the SDKs."""

from __future__ import annotations

import math
from collections.abc import Mapping

from clearscript.providers.base import ChatMessage

DEFAULT_MAX_TOKENS = 8192


def token_limit(value: object) -> int:
    """Keep integer strings and provider-specific values such as Ollama's -1."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError("max_tokens must be an integer")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("max_tokens must be an integer")
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError("max_tokens must be an integer") from exc


def temperature(options: Mapping[str, object]) -> float:
    value = options.get("temperature", 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError("temperature must be a finite number")
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("temperature must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError("temperature must be a finite number")
    return result


def system_instruction(messages: list[ChatMessage]) -> str | None:
    parts = [m.content for m in messages if m.role == "system"]
    return "\n\n".join(parts) if parts else None
