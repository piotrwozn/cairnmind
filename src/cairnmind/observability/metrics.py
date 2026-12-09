"""Bounded-cardinality Prometheus and OpenTelemetry OTLP metrics registry (#810)."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

from cairnmind import __version__
from cairnmind.config import tls_verify
from cairnmind.observability.config import METRIC_GROUPS, MetricsConfig, OtlpConfig
from cairnmind.observability.privacy import MAX_LABEL_CHARS
from cairnmind.pal.terminal_safe import safe_text

log = logging.getLogger(__name__)

DEFAULT_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)


@dataclass(frozen=True)
class MetricSpec:
    name: str
    group: str
    kind: str  # "counter" | "gauge" | "histogram"
    help_text: str
    label_names: tuple[str, ...] = ()
    buckets: tuple[float, ...] = DEFAULT_DURATION_BUCKETS
    unit: str = "1"


BUILTIN_METRICS: tuple[MetricSpec, ...] = (
    MetricSpec(
        "cairnmind_http_requests_total",
        "http",
        "counter",
        "Total authenticated and health HTTP requests handled by the knowledge service.",
        ("method", "route", "status_class"),
    ),
    MetricSpec(
        "cairnmind_http_request_duration_seconds",
        "http",
        "histogram",
        "Latency distribution of HTTP requests handled by the knowledge service.",
        ("method", "route"),
        unit="s",
    ),
    MetricSpec(
        "cairnmind_mcp_tool_calls_total",
        "mcp",
        "counter",
        "Total MCP bridge tool invocations by tool name and outcome.",
        ("tool", "outcome"),
    ),
    MetricSpec(
        "cairnmind_mcp_tool_duration_seconds",
        "mcp",
        "histogram",
        "Duration distribution of MCP bridge tool invocations.",
        ("tool",),
        unit="s",
    ),
    MetricSpec(
        "cairnmind_store_operations_total",
        "store",
        "counter",
        "Total memory store write operations by operation, backend, and outcome.",
        ("operation", "backend", "outcome"),
    ),
    MetricSpec(
        "cairnmind_retrieval_queries_total",
        "retrieval",
        "counter",
        "Total ask and search retrieval operations by mode and answer status.",
        ("mode", "status"),
    ),
    MetricSpec(
        "cairnmind_retrieval_duration_seconds",
        "retrieval",
        "histogram",
        "Duration distribution of retrieval and answer synthesis operations.",
        ("mode",),
        unit="s",
    ),
    MetricSpec(
        "cairnmind_llm_calls_total",
        "llm",
        "counter",
        "Total knowledge agent model calls by role and outcome.",
        ("role", "outcome"),
    ),
    MetricSpec(
        "cairnmind_llm_duration_seconds",
        "llm",
        "histogram",
        "Latency distribution of knowledge agent model calls.",
        ("role",),
        unit="s",
    ),
    MetricSpec(
        "cairnmind_jobs_total",
        "jobs",
        "counter",
        "Total background pipeline jobs processed by kind and outcome.",
        ("kind", "outcome"),
    ),
    MetricSpec(
        "cairnmind_jobs_queue_depth",
        "jobs",
        "gauge",
        "Current observed queue depth for background pipeline jobs.",
        ("kind",),
    ),
    MetricSpec(
        "cairnmind_security_events_total",
        "security",
        "counter",
        "Security and privacy gate events by kind and outcome.",
        ("kind", "outcome"),
    ),
    MetricSpec(
        "cairnmind_backup_restore_total",
        "backup_restore",
        "counter",
        "Total store backup and restore operations by operation and outcome.",
        ("operation", "outcome"),
    ),
    MetricSpec(
        "cairnmind_backup_restore_duration_seconds",
        "backup_restore",
        "histogram",
        "Duration distribution of store backup and restore operations.",
        ("operation",),
        unit="s",
    ),
)


def _prom_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(names: tuple[str, ...], values: tuple[str, ...], extra: tuple[str, str] | None = None) -> str:
    pairs = [f'{name}="{_prom_escape(val)}"' for name, val in zip(names, values, strict=True)]
    if extra is not None:
        pairs.append(f'{extra[0]}="{_prom_escape(extra[1])}"')
    return "{" + ",".join(pairs) + "}" if pairs else ""


class MetricsRegistry:
    """Thread-safe metrics recorder supporting Prometheus text exposition and OTLP/HTTP JSON."""

    def __init__(self, config: MetricsConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._start_ns = time.time_ns()
        self._specs: dict[str, MetricSpec] = {spec.name: spec for spec in BUILTIN_METRICS}
        self._counters: dict[str, dict[tuple[str, ...], float]] = {}
        self._gauges: dict[str, dict[tuple[str, ...], float]] = {}
        self._histograms: dict[str, dict[tuple[str, ...], list[Any]]] = {}

    def accepts(self, group: str) -> bool:
        return self.config.enabled and group in self.config.groups

    def _bound_labels(
        self,
        series_map: dict[tuple[str, ...], Any],
        spec: MetricSpec,
        labels: dict[str, Any],
    ) -> tuple[str, ...]:
        raw_tuple = tuple(
            safe_text(str(labels.get(name, "") or "unknown"), limit=MAX_LABEL_CHARS)
            for name in spec.label_names
        )
        if raw_tuple in series_map:
            return raw_tuple
        if len(series_map) >= self.config.max_label_series:
            return tuple("other" for _ in spec.label_names)
        return raw_tuple

    def inc(self, group: str, name: str, amount: float = 1.0, **labels: Any) -> None:
        if not self.accepts(group):
            return
        delta = float(amount)
        if not math.isfinite(delta) or delta < 0:
            return
        spec = self._specs.get(name)
        if spec is None or spec.group != group or spec.kind != "counter":
            return
        with self._lock:
            series = self._counters.setdefault(name, {})
            key = self._bound_labels(series, spec, labels)
            series[key] = series.get(key, 0.0) + delta

    def set_gauge(self, group: str, name: str, value: float, **labels: Any) -> None:
        if not self.accepts(group):
            return
        val = float(value)
        if not math.isfinite(val):
            return
        spec = self._specs.get(name)
        if spec is None or spec.group != group or spec.kind != "gauge":
            return
        with self._lock:
            series = self._gauges.setdefault(name, {})
            key = self._bound_labels(series, spec, labels)
            series[key] = val

    def observe(self, group: str, name: str, value: float, **labels: Any) -> None:
        if not self.accepts(group):
            return
        raw_val = float(value)
        if not math.isfinite(raw_val):
            return
        spec = self._specs.get(name)
        if spec is None or spec.group != group or spec.kind != "histogram":
            return
        val = max(0.0, raw_val)
        with self._lock:
            series = self._histograms.setdefault(name, {})
            key = self._bound_labels(series, spec, labels)
            state = series.get(key)
            if state is None:
                # [per_bucket_counts_list, +Inf_count, sum, total_count]
                state = [[0] * len(spec.buckets), 0, 0.0, 0]
                series[key] = state
            bucket_counts: list[int] = state[0]
            placed = False
            for idx, bound in enumerate(spec.buckets):
                if val <= bound:
                    bucket_counts[idx] += 1
                    placed = True
                    break
            if not placed:
                state[1] += 1
            state[2] += val
            state[3] += 1

    def snapshot(self) -> tuple[
        dict[str, dict[tuple[str, ...], float]],
        dict[str, dict[tuple[str, ...], float]],
        dict[str, dict[tuple[str, ...], tuple[tuple[int, ...], int, float, int]]],
    ]:
        with self._lock:
            counters = {name: dict(series) for name, series in self._counters.items()}
            gauges = {name: dict(series) for name, series in self._gauges.items()}
            histograms = {
                name: {
                    lbl: (tuple(state[0]), int(state[1]), float(state[2]), int(state[3]))
                    for lbl, state in series.items()
                }
                for name, series in self._histograms.items()
            }
        return counters, gauges, histograms

    def render_prometheus(self) -> str:
        """Render active metric groups in Prometheus text exposition format 0.0.4."""
        if not self.config.enabled or not self.config.prometheus:
            return ""
        counters, gauges, histograms = self.snapshot()
        lines: list[str] = []
        group_order = {group: idx for idx, group in enumerate(METRIC_GROUPS)}
        ordered_specs = sorted(
            (spec for spec in self._specs.values() if spec.group in self.config.groups),
            key=lambda s: (group_order.get(s.group, 99), s.name),
        )
        for spec in ordered_specs:
            lines.append(f"# HELP {spec.name} {spec.help_text}")
            lines.append(f"# TYPE {spec.name} {spec.kind}")
            if spec.kind == "counter":
                series = counters.get(spec.name, {})
                for key in sorted(series):
                    lbl = _format_labels(spec.label_names, key)
                    val = int(series[key]) if series[key].is_integer() else series[key]
                    lines.append(f"{spec.name}{lbl} {val}")
            elif spec.kind == "gauge":
                series = gauges.get(spec.name, {})
                for key in sorted(series):
                    lbl = _format_labels(spec.label_names, key)
                    val = int(series[key]) if series[key].is_integer() else series[key]
                    lines.append(f"{spec.name}{lbl} {val}")
            elif spec.kind == "histogram":
                hseries = histograms.get(spec.name, {})
                for key in sorted(hseries):
                    per_bucket, _overflow, total_sum, total_count = hseries[key]
                    cumulative = 0
                    for idx, bound in enumerate(spec.buckets):
                        cumulative += per_bucket[idx]
                        lbl = _format_labels(spec.label_names, key, ("le", str(bound)))
                        lines.append(f"{spec.name}_bucket{lbl} {cumulative}")
                    lbl_inf = _format_labels(spec.label_names, key, ("le", "+Inf"))
                    lines.append(f"{spec.name}_bucket{lbl_inf} {total_count}")
                    lbl_base = _format_labels(spec.label_names, key)
                    lines.append(f"{spec.name}_sum{lbl_base} {total_sum:.6f}")
                    lines.append(f"{spec.name}_count{lbl_base} {total_count}")
        return "\n".join(lines) + "\n"

    def build_otlp_payload(self) -> dict[str, Any]:
        """Build OTLP/HTTP JSON ExportMetricsServiceRequest payload for active groups."""
        now_ns = time.time_ns()
        start_str, now_str = str(self._start_ns), str(now_ns)
        counters, gauges, histograms = self.snapshot()
        metrics_list: list[dict[str, Any]] = []

        def _attrs(names: tuple[str, ...], values: tuple[str, ...]) -> list[dict[str, Any]]:
            return [{"key": k, "value": {"stringValue": v}} for k, v in zip(names, values, strict=True)]

        for spec in self._specs.values():
            if spec.group not in self.config.groups:
                continue
            if spec.kind == "counter":
                series = counters.get(spec.name, {})
                if not series:
                    continue
                metrics_list.append({
                    "name": spec.name,
                    "description": spec.help_text,
                    "unit": spec.unit,
                    "sum": {
                        "aggregationTemporality": 2,
                        "isMonotonic": True,
                        "dataPoints": [
                            {
                                "attributes": _attrs(spec.label_names, key),
                                "startTimeUnixNano": start_str,
                                "timeUnixNano": now_str,
                                "asDouble": float(val),
                            }
                            for key, val in sorted(series.items())
                        ],
                    },
                })
            elif spec.kind == "gauge":
                series = gauges.get(spec.name, {})
                if not series:
                    continue
                metrics_list.append({
                    "name": spec.name,
                    "description": spec.help_text,
                    "unit": spec.unit,
                    "gauge": {
                        "dataPoints": [
                            {
                                "attributes": _attrs(spec.label_names, key),
                                "timeUnixNano": now_str,
                                "asDouble": float(val),
                            }
                            for key, val in sorted(series.items())
                        ],
                    },
                })
            elif spec.kind == "histogram":
                hseries = histograms.get(spec.name, {})
                if not hseries:
                    continue
                metrics_list.append({
                    "name": spec.name,
                    "description": spec.help_text,
                    "unit": spec.unit,
                    "histogram": {
                        "aggregationTemporality": 2,
                        "dataPoints": [
                            {
                                "attributes": _attrs(spec.label_names, key),
                                "startTimeUnixNano": start_str,
                                "timeUnixNano": now_str,
                                "count": str(total_count),
                                "sum": float(total_sum),
                                "explicitBounds": list(spec.buckets),
                                "bucketCounts": [str(c) for c in per_bucket] + [str(overflow)],
                            }
                            for key, (per_bucket, overflow, total_sum, total_count) in sorted(hseries.items())
                        ],
                    },
                })

        return {
            "resourceMetrics": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "cairnmind"}},
                            {"key": "service.version", "value": {"stringValue": __version__}},
                        ]
                    },
                    "scopeMetrics": [
                        {
                            "scope": {"name": "cairnmind.observability", "version": __version__},
                            "metrics": metrics_list,
                        }
                    ],
                }
            ]
        }


class OtlpMetricsExporter:
    """Periodic non-fatal OTLP/HTTP JSON exporter using `httpx`."""

    def __init__(self, registry: MetricsRegistry, config: OtlpConfig, *, transport: Any = None) -> None:
        self.registry = registry
        self.config = config
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.config.credential_ref.startswith("env:"):
            var_name = self.config.credential_ref[4:]
            secret = os.environ.get(var_name, "")
            if secret:
                headers["Authorization"] = f"Bearer {secret}"
        return headers

    async def export_once(self, client: Any | None = None) -> bool:
        """Push one OTLP metrics batch; returns True on 2xx and never raises."""
        if not self.config.enabled or not self.config.endpoint:
            return False
        payload = self.registry.build_otlp_payload()
        scope_metrics = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        if not scope_metrics:
            return True
        import httpx

        if client is None:
            http_client = httpx.AsyncClient(
                timeout=self.config.timeout_seconds,
                trust_env=False,
                verify=tls_verify(self.config.endpoint),
                transport=self._transport,
            )
            owns_client = True
        else:
            http_client = client
            owns_client = False
        try:
            response = await http_client.post(self.config.endpoint, json=payload, headers=self._headers())
            return 200 <= response.status_code < 300
        except (httpx.HTTPError, OSError, ValueError) as exc:
            log.debug("OTLP metrics export skipped: %s", type(exc).__name__)
            return False
        finally:
            if owns_client:
                await http_client.aclose()

    async def run_loop(self) -> None:
        """Run periodic OTLP export until cancelled."""
        while True:
            await asyncio.sleep(self.config.export_interval_seconds)
            await self.export_once()
