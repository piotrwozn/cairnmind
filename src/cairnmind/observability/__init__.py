"""Configurable structured logging, Prometheus/OTel metrics, and audit events (#810)."""
from __future__ import annotations

from cairnmind.observability.audit import AuditStream
from cairnmind.observability.config import (
    AUDIT_CATEGORIES,
    LOG_CATEGORIES,
    METRIC_GROUPS,
    AuditConfig,
    LoggingConfig,
    MetricsConfig,
    ObservabilityConfig,
    OtlpConfig,
    parse_observability,
)
from cairnmind.observability.logging_sink import StructuredLogger
from cairnmind.observability.metrics import DEFAULT_DURATION_BUCKETS, MetricsRegistry, OtlpMetricsExporter
from cairnmind.observability.privacy import FORBIDDEN_KEYS, mask_and_sanitize_text, sanitize_fields
from cairnmind.observability.runtime import (
    DISABLED_HUB,
    ObservabilityHub,
    clear_active_hub,
    hub_for,
    set_active_hub,
)

__all__ = [
    "AUDIT_CATEGORIES",
    "AuditConfig",
    "AuditStream",
    "DEFAULT_DURATION_BUCKETS",
    "DISABLED_HUB",
    "FORBIDDEN_KEYS",
    "LOG_CATEGORIES",
    "LoggingConfig",
    "METRIC_GROUPS",
    "MetricsConfig",
    "MetricsRegistry",
    "ObservabilityConfig",
    "ObservabilityHub",
    "OtlpConfig",
    "OtlpMetricsExporter",
    "StructuredLogger",
    "clear_active_hub",
    "hub_for",
    "mask_and_sanitize_text",
    "parse_observability",
    "sanitize_fields",
    "set_active_hub",
]
