"""Structured operational logger (text | json) with per-category filtering (#810)."""
from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TextIO

from cairnmind.observability.config import LOG_LEVEL_VALUES, LoggingConfig
from cairnmind.observability.privacy import mask_and_sanitize_text, sanitize_fields
from cairnmind.observability.sinks import PrivateRotatingFileSink

if TYPE_CHECKING:
    from cairnmind.memory.secret_mask import Masker


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _format_text_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if value is None:
        return "null"
    if isinstance(value, list):
        return "[" + ",".join(_format_text_value(v) for v in value) + "]"
    text = str(value)
    if any(ch.isspace() or ch in ('"', "=") for ch in text) or not text:
        return json.dumps(text, ensure_ascii=False)
    return text


class StructuredLogger:
    """Category-filtered metadata logger writing JSONL or structured text lines."""

    def __init__(
        self,
        config: LoggingConfig,
        *,
        stderr_stream: TextIO | None = None,
        masker: Masker | None = None,
    ) -> None:
        self.config = config
        self._min_level = LOG_LEVEL_VALUES.get(config.level, 20)
        self._stderr_stream = stderr_stream
        self._stderr_lock = threading.Lock()
        self._masker = masker
        self._file_sink = (
            PrivateRotatingFileSink(
                config.file_path,
                max_bytes=config.max_bytes,
                backup_count=config.backup_count,
            )
            if (config.enabled and "file" in config.sinks and config.file_path)
            else None
        )

    def accepts(self, category: str, level: str = "INFO") -> bool:
        if not self.config.enabled:
            return False
        if LOG_LEVEL_VALUES.get(level.upper(), 20) < self._min_level:
            return False
        return category in self.config.categories

    def format_record(self, category: str, event: str, *, level: str = "INFO", **fields: Any) -> str:
        clean_event = mask_and_sanitize_text(str(event), limit=120, masker=self._masker)
        clean_fields = sanitize_fields(fields, masker=self._masker)
        ts = _utc_iso()
        lvl = level.upper()
        if self.config.format == "text":
            parts = [ts, lvl, f"[{category}]", clean_event]
            for key in sorted(clean_fields):
                parts.append(f"{key}={_format_text_value(clean_fields[key])}")
            return " ".join(parts)
        record: dict[str, Any] = {
            "ts": ts,
            "level": lvl,
            "category": category,
            "event": clean_event,
            "service": "cairnmind",
        }
        for key, value in clean_fields.items():
            record.setdefault(key, value)
        return json.dumps(record, ensure_ascii=False, separators=(",", ":"))

    def emit(self, category: str, event: str, *, level: str = "INFO", **fields: Any) -> str | None:
        """Format and dispatch a log event when enabled for `category` and `level`."""
        if not self.accepts(category, level):
            return None
        line = self.format_record(category, event, level=level, **fields)
        if "stderr" in self.config.sinks:
            stream = self._stderr_stream if self._stderr_stream is not None else sys.stderr
            with self._stderr_lock:
                try:
                    stream.write(line + "\n")
                    stream.flush()
                except OSError:
                    pass
        if self._file_sink is not None:
            self._file_sink.write_line(line)
        return line
