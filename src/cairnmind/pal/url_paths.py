"""Helpers for validating relative internal API paths and path segments."""
from __future__ import annotations

from urllib.parse import quote, unquote

_FORBIDDEN_SEGMENT_CHARS = frozenset("/\\?#%@")
_FORBIDDEN_DECODED_CHARS = frozenset("/\\?#@")
_MAX_UNQUOTE_PASSES = 8


def _has_forbidden_control_or_space(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value)


def safe_path_segment(value: object, label: str = "identifier") -> str:
    """Validate and quote a single API URL path segment."""
    if (not isinstance(value, str) or not value or value in {".", ".."}
            or any(ch in _FORBIDDEN_SEGMENT_CHARS for ch in value)
            or _has_forbidden_control_or_space(value)):
        raise ValueError(f"Invalid {label}")
    return quote(value, safe="-._~:")


def validate_relative_api_path(path: object, *, allow_query: bool = False) -> str:
    """Reject traversal, protocol-relative paths, queries (unless allowed), fragments, or control chars."""
    if (not isinstance(path, str) or not path or not path.startswith("/")
            or _has_forbidden_control_or_space(path)
            or "\\" in path or "#" in path or "@" in path):
        raise ValueError("Request requires a safe relative API path")
    if allow_query:
        path_part, _, _ = path.partition("?")
    else:
        if "?" in path:
            raise ValueError("Request requires a safe relative API path")
        path_part = path
    if (not path_part.startswith("/") or path_part == "/"
            or path_part.startswith("//") or "//" in path_part or path_part.endswith("/")):
        raise ValueError("Request requires a safe relative API path")
    for seg in path_part[1:].split("/"):
        if not seg:
            raise ValueError("Request requires a safe relative API path")
        cur = seg
        for _ in range(_MAX_UNQUOTE_PASSES):
            if (cur in {".", ".."}
                    or any(ch in _FORBIDDEN_DECODED_CHARS for ch in cur)
                    or _has_forbidden_control_or_space(cur)):
                raise ValueError("Request requires a safe relative API path")
            nxt = unquote(cur)
            if nxt == cur:
                break
            cur = nxt
        else:
            raise ValueError("Request requires a safe relative API path")
    return path
