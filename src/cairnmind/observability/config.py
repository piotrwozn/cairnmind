"""Validated configuration schema for structured logging, metrics, and audit streams (#810)."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cairnmind.pal.system_links import passes_planted_link

LOG_CATEGORIES: tuple[str, ...] = (
    "http",
    "mcp",
    "store",
    "index",
    "extract",
    "ask",
    "jobs",
    "egress",
    "backup_restore",
    "acts",
)

METRIC_GROUPS: tuple[str, ...] = (
    "http",
    "mcp",
    "store",
    "retrieval",
    "llm",
    "jobs",
    "security",
    "backup_restore",
)

AUDIT_CATEGORIES: tuple[str, ...] = (
    "person_proof",
    "confirmation",
    "project_lifecycle",
    "backup_restore",
    "writer_takeover",
    "egress",
)

LOG_FORMATS = frozenset({"text", "json"})
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
LOG_LEVEL_VALUES: dict[str, int] = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}
LOG_SINKS = frozenset({"stderr", "file"})
AUDIT_SINKS = frozenset({"stderr", "file"})

MIN_ROTATE_BYTES = 65536
MAX_ROTATE_BYTES = 1024 * 1024 * 1024
DEFAULT_ROTATE_BYTES = 10 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5
MAX_BACKUP_COUNT = 50
DEFAULT_MAX_LABEL_SERIES = 256
MAX_LABEL_SERIES_CAP = 4096

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ENV_REF_RE = re.compile(r"^env:([A-Za-z_][A-Za-z0-9_]*)$")


@dataclass(frozen=True)
class LoggingConfig:
    enabled: bool = False
    format: str = "json"
    level: str = "INFO"
    sinks: tuple[str, ...] = ("stderr",)
    file_path: str = ""
    max_bytes: int = DEFAULT_ROTATE_BYTES
    backup_count: int = DEFAULT_BACKUP_COUNT
    categories: frozenset[str] = field(default_factory=lambda: frozenset(LOG_CATEGORIES))


@dataclass(frozen=True)
class OtlpConfig:
    enabled: bool = False
    endpoint: str = ""
    export_interval_seconds: float = 30.0
    timeout_seconds: float = 5.0
    allow_remote: bool = False
    credential_ref: str = ""


@dataclass(frozen=True)
class MetricsConfig:
    enabled: bool = False
    prometheus: bool = True
    groups: frozenset[str] = field(default_factory=lambda: frozenset(METRIC_GROUPS))
    max_label_series: int = DEFAULT_MAX_LABEL_SERIES
    otlp: OtlpConfig = field(default_factory=OtlpConfig)


@dataclass(frozen=True)
class AuditConfig:
    enabled: bool = False
    sinks: tuple[str, ...] = ("file",)
    file_path: str = ""
    max_bytes: int = DEFAULT_ROTATE_BYTES
    backup_count: int = DEFAULT_BACKUP_COUNT
    categories: frozenset[str] = field(default_factory=lambda: frozenset(AUDIT_CATEGORIES))


@dataclass(frozen=True)
class ObservabilityConfig:
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    audit: AuditConfig = field(default_factory=AuditConfig)
    problems: tuple[str, ...] = ()

    @property
    def any_enabled(self) -> bool:
        return self.logging.enabled or self.metrics.enabled or self.audit.enabled


def _clamp_int(raw: Any, default: int, minimum: int, maximum: int, name: str, problems: list[str]) -> int:
    if raw is None:
        return default
    if type(raw) is not int or raw < minimum or raw > maximum:
        problems.append(f"observability.{name} must be an integer between {minimum} and {maximum}.")
        return default
    return raw


def _parse_float(raw: Any, default: float, minimum: float, maximum: float, name: str, problems: list[str]) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        problems.append(f"observability.{name} must be a number between {minimum} and {maximum}.")
        return default
    val = float(raw)
    if not math.isfinite(val) or val < minimum or val > maximum:
        problems.append(f"observability.{name} must be between {minimum} and {maximum}.")
        return default
    return val


def _parse_subset(
    raw: Any,
    disabled_raw: Any,
    allowed: tuple[str, ...],
    section: str,
    field_name: str,
    problems: list[str],
) -> frozenset[str]:
    allowed_set = frozenset(allowed)
    if raw is None or raw == "all":
        selected = set(allowed)
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        unknown = [item for item in raw if item not in allowed_set]
        if unknown:
            problems.append(f"observability.{section}.{field_name} contains unknown values: {', '.join(unknown)}.")
        selected = {item for item in raw if item in allowed_set}
    else:
        problems.append(f"observability.{section}.{field_name} must be 'all' or a list of known names.")
        selected = set(allowed)
    if disabled_raw is not None:
        if isinstance(disabled_raw, list) and all(isinstance(item, str) for item in disabled_raw):
            selected -= {item for item in disabled_raw if item in allowed_set}
        else:
            problems.append(f"observability.{section}.disabled_{field_name} must be a list of known names.")
    return frozenset(selected)


def _parse_sinks(
    raw: Any,
    default: tuple[str, ...],
    allowed: frozenset[str],
    section: str,
    problems: list[str],
) -> tuple[str, ...]:
    if raw is None:
        return default
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        problems.append(f"observability.{section}.sinks must be a list containing 'stderr' and/or 'file'.")
        return default
    valid: list[str] = []
    for item in raw:
        if item not in allowed:
            problems.append(f"observability.{section}.sinks contains unsupported sink {item!r}.")
        elif item not in valid:
            valid.append(item)
    return tuple(valid)


def _resolve_log_path(
    raw_path: Any,
    default_name: str,
    data_dir: Path | None,
    section: str,
    problems: list[str],
) -> str:
    if raw_path is None or raw_path == "":
        if data_dir is None:
            return ""
        candidate = data_dir / "logs" / default_name
    else:
        if not isinstance(raw_path, str):
            problems.append(f"observability.{section}.file_path must be an absolute path string.")
            return ""
        if not Path(raw_path).is_absolute():
            problems.append(f"observability.{section}.file_path must be an absolute path.")
            return ""
        candidate = Path(raw_path)
    if passes_planted_link(candidate):
        problems.append(f"observability.{section}.file_path refuses symbolic links.")
        return ""
    return str(candidate)


def _parse_otlp(raw: Any, problems: list[str]) -> OtlpConfig:
    if raw is None:
        return OtlpConfig()
    if not isinstance(raw, dict):
        problems.append("observability.metrics.otlp must be an object.")
        return OtlpConfig()
    enabled = bool(raw.get("enabled", False))
    endpoint_raw = raw.get("endpoint") or ""
    if not isinstance(endpoint_raw, str):
        problems.append("observability.metrics.otlp.endpoint must be a URL string.")
        endpoint_raw = ""
    endpoint = endpoint_raw.strip()
    allow_remote = bool(raw.get("allow_remote", False))
    cred_raw = raw.get("credential_ref") or ""
    credential_ref = ""
    if cred_raw:
        if isinstance(cred_raw, str) and _ENV_REF_RE.fullmatch(cred_raw.strip()):
            credential_ref = cred_raw.strip()
        else:
            problems.append("observability.metrics.otlp.credential_ref must use the form 'env:VARIABLE_NAME'.")
            enabled = False
    interval = _parse_float(raw.get("export_interval_seconds"), 30.0, 1.0, 3600.0, "metrics.otlp.export_interval_seconds", problems)
    timeout = _parse_float(raw.get("timeout_seconds"), 5.0, 0.5, 60.0, "metrics.otlp.timeout_seconds", problems)

    if enabled:
        if not endpoint:
            problems.append("observability.metrics.otlp.endpoint is required when OTLP export is enabled.")
            enabled = False
        elif any(mark in endpoint for mark in "@?#"):
            problems.append("observability.metrics.otlp.endpoint must not carry userinfo, query parameters, or fragments.")
            enabled = False
        else:
            parsed = urlparse(endpoint)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                problems.append("observability.metrics.otlp.endpoint must start with http:// or https:// and name a host.")
                enabled = False
            elif parsed.hostname not in _LOOPBACK_HOSTS:
                if parsed.scheme != "https":
                    problems.append("observability.metrics.otlp.endpoint for another host must use https://.")
                    enabled = False
                elif not allow_remote:
                    problems.append("observability.metrics.otlp.allow_remote must be true for a non-loopback endpoint.")
                    enabled = False

    return OtlpConfig(
        enabled=enabled,
        endpoint=endpoint,
        export_interval_seconds=interval,
        timeout_seconds=timeout,
        allow_remote=allow_remote,
        credential_ref=credential_ref,
    )


def parse_observability(raw: Any, data_dir: Path | None = None) -> ObservabilityConfig:
    """Parse and validate `Settings.observability` without performing filesystem writes."""
    if raw is None or raw == {}:
        return ObservabilityConfig()
    if not isinstance(raw, dict):
        return ObservabilityConfig(problems=("observability must be an object in config.json.",))

    problems: list[str] = []

    # 1. Logging
    raw_log = raw.get("logging")
    log_cfg = LoggingConfig()
    if raw_log is not None:
        if not isinstance(raw_log, dict):
            problems.append("observability.logging must be an object.")
        else:
            enabled = bool(raw_log.get("enabled", False))
            fmt = str(raw_log.get("format", "json")).lower()
            if fmt not in LOG_FORMATS:
                problems.append("observability.logging.format must be 'json' or 'text'.")
                fmt = "json"
            level = str(raw_log.get("level", "INFO")).upper()
            if level not in LOG_LEVEL_VALUES:
                problems.append("observability.logging.level must be DEBUG, INFO, WARNING, or ERROR.")
                level = "INFO"
            sinks = _parse_sinks(raw_log.get("sinks"), ("stderr",), LOG_SINKS, "logging", problems)
            file_path = ""
            if "file" in sinks or raw_log.get("file_path"):
                file_path = _resolve_log_path(raw_log.get("file_path"), "cairnmind.jsonl", data_dir, "logging", problems)
                if "file" in sinks and not file_path:
                    sinks = tuple(s for s in sinks if s != "file")
            max_bytes = _clamp_int(raw_log.get("max_bytes"), DEFAULT_ROTATE_BYTES, MIN_ROTATE_BYTES, MAX_ROTATE_BYTES, "logging.max_bytes", problems)
            backup_count = _clamp_int(raw_log.get("backup_count"), DEFAULT_BACKUP_COUNT, 0, MAX_BACKUP_COUNT, "logging.backup_count", problems)
            categories = _parse_subset(
                raw_log.get("categories"),
                raw_log.get("disabled_categories"),
                LOG_CATEGORIES,
                "logging",
                "categories",
                problems,
            )
            log_cfg = LoggingConfig(
                enabled=enabled,
                format=fmt,
                level=level,
                sinks=sinks,
                file_path=file_path,
                max_bytes=max_bytes,
                backup_count=backup_count,
                categories=categories,
            )

    # 2. Metrics
    raw_metrics = raw.get("metrics")
    metrics_cfg = MetricsConfig()
    if raw_metrics is not None:
        if not isinstance(raw_metrics, dict):
            problems.append("observability.metrics must be an object.")
        else:
            enabled = bool(raw_metrics.get("enabled", False))
            prometheus = bool(raw_metrics.get("prometheus", True))
            groups = _parse_subset(
                raw_metrics.get("groups"),
                raw_metrics.get("disabled_groups"),
                METRIC_GROUPS,
                "metrics",
                "groups",
                problems,
            )
            max_series = _clamp_int(
                raw_metrics.get("max_label_series"),
                DEFAULT_MAX_LABEL_SERIES,
                8,
                MAX_LABEL_SERIES_CAP,
                "metrics.max_label_series",
                problems,
            )
            otlp_cfg = _parse_otlp(raw_metrics.get("otlp"), problems)
            metrics_cfg = MetricsConfig(
                enabled=enabled,
                prometheus=prometheus,
                groups=groups,
                max_label_series=max_series,
                otlp=otlp_cfg,
            )

    # 3. Audit stream
    raw_audit = raw.get("audit")
    audit_cfg = AuditConfig()
    if raw_audit is not None:
        if not isinstance(raw_audit, dict):
            problems.append("observability.audit must be an object.")
        else:
            enabled = bool(raw_audit.get("enabled", False))
            sinks = _parse_sinks(raw_audit.get("sinks"), ("file",), AUDIT_SINKS, "audit", problems)
            file_path = ""
            if "file" in sinks or raw_audit.get("file_path"):
                file_path = _resolve_log_path(raw_audit.get("file_path"), "audit.jsonl", data_dir, "audit", problems)
                if "file" in sinks and not file_path:
                    sinks = tuple(s for s in sinks if s != "file")
            max_bytes = _clamp_int(raw_audit.get("max_bytes"), DEFAULT_ROTATE_BYTES, MIN_ROTATE_BYTES, MAX_ROTATE_BYTES, "audit.max_bytes", problems)
            backup_count = _clamp_int(raw_audit.get("backup_count"), DEFAULT_BACKUP_COUNT, 0, MAX_BACKUP_COUNT, "audit.backup_count", problems)
            categories = _parse_subset(
                raw_audit.get("categories"),
                raw_audit.get("disabled_categories"),
                AUDIT_CATEGORIES,
                "audit",
                "categories",
                problems,
            )
            audit_cfg = AuditConfig(
                enabled=enabled,
                sinks=sinks,
                file_path=file_path,
                max_bytes=max_bytes,
                backup_count=backup_count,
                categories=categories,
            )

    return ObservabilityConfig(
        logging=log_cfg,
        metrics=metrics_cfg,
        audit=audit_cfg,
        problems=tuple(problems),
    )
