"""Dedicated security and compliance audit event stream (#810)."""
from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TextIO
from uuid import uuid4

from cairnmind.observability.config import AuditConfig
from cairnmind.observability.privacy import mask_and_sanitize_text, sanitize_fields
from cairnmind.observability.sinks import PrivateRotatingFileSink

if TYPE_CHECKING:
    from cairnmind.memory.secret_mask import Masker


class AuditStream:
    """Private JSONL audit stream for person acts, writer takeovers, backups, and egress refusals."""

    def __init__(
        self,
        config: AuditConfig,
        *,
        stderr_stream: TextIO | None = None,
        masker: Masker | None = None,
    ) -> None:
        self.config = config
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

    def accepts(self, category: str) -> bool:
        return self.config.enabled and category in self.config.categories

    def record(
        self,
        category: str,
        action: str,
        outcome: str,
        *,
        actor: str = "service",
        installation_id: str | None = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """Record a metadata-only audit event when enabled for `category`."""
        if not self.accepts(category):
            return None
        clean_fields = sanitize_fields(fields, masker=self._masker)
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "schema_version": 1,
            "event_id": uuid4().hex,
            "category": category,
            "action": mask_and_sanitize_text(str(action), limit=80, masker=self._masker),
            "outcome": mask_and_sanitize_text(str(outcome), limit=40, masker=self._masker),
            "actor": mask_and_sanitize_text(str(actor), limit=64, masker=self._masker),
        }
        if installation_id:
            entry["installation_id"] = mask_and_sanitize_text(str(installation_id), limit=64, masker=self._masker)
        for key, value in clean_fields.items():
            entry.setdefault(key, value)

        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        if self._file_sink is not None:
            self._file_sink.write_line(line)
        if "stderr" in self.config.sinks:
            stream = self._stderr_stream if self._stderr_stream is not None else sys.stderr
            with self._stderr_lock:
                try:
                    stream.write(line + "\n")
                    stream.flush()
                except OSError:
                    pass
        return entry
