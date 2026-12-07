"""Runtime container tying structured logging, metrics, and audit stream together (#810)."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from cairnmind.observability.audit import AuditStream
from cairnmind.observability.config import ObservabilityConfig, parse_observability
from cairnmind.observability.logging_sink import StructuredLogger
from cairnmind.observability.metrics import MetricsRegistry, OtlpMetricsExporter
from cairnmind.pal.path_spelling import canonical_disk_path

if TYPE_CHECKING:
    from cairnmind.memory.secret_mask import Masker

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_HUBS: dict[str, ObservabilityHub] = {}


class ObservabilityHub:
    """Single facade for logging, Prometheus/OTLP metrics, and audit events."""

    def __init__(
        self,
        config: ObservabilityConfig,
        *,
        stderr_stream: TextIO | None = None,
        masker: Masker | None = None,
    ) -> None:
        self.config = config
        self.logger = StructuredLogger(config.logging, stderr_stream=stderr_stream, masker=masker)
        self.metrics = MetricsRegistry(config.metrics)
        self.audit = AuditStream(config.audit, stderr_stream=stderr_stream, masker=masker)
        self.otlp_exporter = (
            OtlpMetricsExporter(self.metrics, config.metrics.otlp)
            if (config.metrics.enabled and config.metrics.otlp.enabled)
            else None
        )

    @property
    def enabled(self) -> bool:
        return self.config.any_enabled

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        stderr_stream: TextIO | None = None,
    ) -> ObservabilityHub:
        raw = getattr(settings, "observability", None) if settings is not None else None
        data_dir = getattr(settings, "data_dir", None) if settings is not None else None
        cfg = parse_observability(raw, Path(data_dir) if data_dir is not None else None)
        if not cfg.any_enabled and not cfg.problems and stderr_stream is None:
            return DISABLED_HUB
        masker = None
        if settings is not None:
            from cairnmind.memory.secret_mask import Masker, ingest_masker

            try:
                masker = ingest_masker(settings)
            except (OSError, ValueError):
                fallback = [
                    v
                    for v in (getattr(settings, "token", None), getattr(settings, "arcade_password", None))
                    if isinstance(v, str) and v
                ]
                masker = Masker(fallback)
        return cls(cfg, stderr_stream=stderr_stream, masker=masker)

    def log(self, category: str, event: str, *, level: str = "INFO", **fields: Any) -> str | None:
        return self.logger.emit(category, event, level=level, **fields)

    def audit_event(
        self,
        category: str,
        action: str,
        outcome: str,
        *,
        actor: str = "service",
        installation_id: str | None = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        return self.audit.record(
            category,
            action,
            outcome,
            actor=actor,
            installation_id=installation_id,
            **fields,
        )

    def inc(self, group: str, name: str, amount: float = 1.0, **labels: Any) -> None:
        self.metrics.inc(group, name, amount=amount, **labels)

    def set_gauge(self, group: str, name: str, value: float, **labels: Any) -> None:
        self.metrics.set_gauge(group, name, value, **labels)

    def observe(self, group: str, name: str, value: float, **labels: Any) -> None:
        self.metrics.observe(group, name, value, **labels)

    def close(self) -> None:
        """Close/release runtime resources (sinks flush synchronously per line)."""


DISABLED_HUB = ObservabilityHub(ObservabilityConfig())


def _dir_key(data_dir: Path | str) -> str:
    try:
        return str(canonical_disk_path(Path(data_dir)))
    except (OSError, ValueError):
        return str(data_dir)


def set_active_hub(data_dir: Path | str | None, hub: ObservabilityHub) -> None:
    if data_dir is None:
        return
    with _ACTIVE_LOCK:
        _ACTIVE_HUBS[_dir_key(data_dir)] = hub


def clear_active_hub(data_dir: Path | str | None) -> None:
    if data_dir is None:
        return
    with _ACTIVE_LOCK:
        _ACTIVE_HUBS.pop(_dir_key(data_dir), None)


def hub_for(settings: Any = None, *, data_dir: Path | str | None = None) -> ObservabilityHub:
    """Return active service hub when registered, else O(1) disabled or settings-derived hub."""
    target_dir = data_dir if data_dir is not None else (getattr(settings, "data_dir", None) if settings is not None else None)
    if target_dir is not None:
        with _ACTIVE_LOCK:
            existing = _ACTIVE_HUBS.get(_dir_key(target_dir))
            if existing is not None:
                return existing
    if settings is None:
        return DISABLED_HUB
    if not getattr(settings, "observability", None):
        return DISABLED_HUB
    return ObservabilityHub.from_settings(settings)
