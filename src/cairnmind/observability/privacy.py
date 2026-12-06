"""Strict metadata-only sanitizer for structured logs and audit events (#810).

Ensures operational logs and audit streams never emit source text, prompts, questions,
quotes, excerpts, credentials, or raw request/tool payloads.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cairnmind.memory.secret_mask import Masker
from cairnmind.pal.terminal_safe import safe_text

MAX_FIELD_CHARS = 200
MAX_LIST_ITEMS = 16
MAX_LABEL_CHARS = 64

FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "content",
    "text",
    "body",
    "prompt",
    "prompts",
    "question",
    "quote",
    "quotes",
    "excerpt",
    "excerpts",
    "raw",
    "transcript",
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "credentials",
    "headers",
    "source_text",
    "answer",
    "messages",
    "diff",
    "patch",
    "payload",
    "arguments",
    "args",
    "note",
})

_FORBIDDEN_SUBSTRINGS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "credential",
    "authorization",
    "cookie",
    "quote",
    "prompt",
    "transcript",
    "content",
)

_SCALAR_NUMBERS = (int, float, bool)
_PATTERN_MASKER = Masker()


def _is_forbidden_key(key: str) -> bool:
    normalized = key.strip().lower()
    if not normalized or normalized in FORBIDDEN_KEYS:
        return True
    return any(part in normalized for part in _FORBIDDEN_SUBSTRINGS)


def mask_and_sanitize_text(value: str, *, limit: int = MAX_FIELD_CHARS, masker: Masker | None = None) -> str:
    """Mask secret patterns and strip terminal control / bidi characters."""
    active_masker = masker or _PATTERN_MASKER
    masked, _kinds = active_masker.mask(value, fragments=False)
    return safe_text(masked, limit=limit)


def _sanitize_scalar(value: Any, *, masker: Masker | None = None) -> Any:
    if value is None or isinstance(value, _SCALAR_NUMBERS):
        return value
    if isinstance(value, str):
        return mask_and_sanitize_text(value, limit=MAX_FIELD_CHARS, masker=masker)
    return None


def sanitize_fields(fields: Mapping[str, Any] | None, *, masker: Masker | None = None) -> dict[str, Any]:
    """Filter mapping down to privacy-safe metadata scalars and bounded string lists."""
    if not fields:
        return {}
    clean: dict[str, Any] = {}
    for raw_key, raw_val in fields.items():
        if not isinstance(raw_key, str):
            continue
        if _is_forbidden_key(raw_key):
            continue
        key = safe_text(raw_key.strip(), limit=MAX_LABEL_CHARS)
        if not key or _is_forbidden_key(key):
            continue
        if raw_val is None or isinstance(raw_val, _SCALAR_NUMBERS):
            clean[key] = raw_val
        elif isinstance(raw_val, str):
            clean[key] = mask_and_sanitize_text(raw_val, limit=MAX_FIELD_CHARS, masker=masker)
        elif isinstance(raw_val, (list, tuple)):
            items: list[Any] = []
            for item in raw_val[:MAX_LIST_ITEMS]:
                sanitized = _sanitize_scalar(item, masker=masker)
                if sanitized is not None or item is None:
                    items.append(sanitized)
            clean[key] = items
    return clean
