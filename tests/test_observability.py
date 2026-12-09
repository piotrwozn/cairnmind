"""Tests for configurable structured logging, Prometheus/OTLP metrics, and audit stream (#810)."""
from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from cairnmind.config import Settings
from cairnmind.mcp import mcp_server
from cairnmind.memory import memory_egress
from cairnmind.observability import (
    AUDIT_CATEGORIES,
    DISABLED_HUB,
    FORBIDDEN_KEYS,
    LOG_CATEGORIES,
    METRIC_GROUPS,
    ObservabilityHub,
    clear_active_hub,
    hub_for,
    parse_observability,
    sanitize_fields,
    set_active_hub,
)
from cairnmind.observability.metrics import OtlpMetricsExporter
from cairnmind.service import create_app
from cairnmind.storage.store_writer import take_over
from cairnmind.store import Store


class _FakeModel:
    async def models(self):
        return {"models": []}

    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]

    async def chat(self, messages, tools=None, **kwargs):
        return {"message": {"content": json.dumps({"answer": "Brak", "citations": [], "unknowns": ["No evidence"]})}}


def _sqlite_workspace(tmp_path: Path, *, observability: dict | None = None):
    settings = Settings.load(tmp_path / "data", create=True, backend="sqlite")
    if observability is not None:
        settings.observability = observability
        settings.save()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    for args in (
        ("init",),
        ("config", "user.email", "obs@example.invalid"),
        ("config", "user.name", "ObsFixture"),
        ("add", "."),
        ("commit", "-m", "init"),
    ):
        subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)
    store = Store(settings.data_dir, settings=settings, backend="sqlite")
    project = store.add_project("demo", repo)
    return settings, store, project


def test_default_disabled_zero_overhead_and_closed_metrics(tmp_path):
    settings = Settings.load(tmp_path / "data", create=True, backend="sqlite")
    hub = ObservabilityHub.from_settings(settings)
    assert hub is DISABLED_HUB
    assert not hub.enabled
    assert not (settings.data_dir / "logs").exists()
    assert hub.log("http", "ignored", method="GET") is None
    assert hub.audit_event("person_proof", "verify", "allowed") is None

    store = Store(settings.data_dir, settings=settings, backend="sqlite")
    try:
        with TestClient(create_app(settings, start_worker=False, ollama=_FakeModel(), store=store)) as client:
            assert client.get("/metrics").status_code == 401
            authed = client.get("/metrics", headers={"Authorization": f"Bearer {settings.token}"})
            assert authed.status_code == 404
            assert not (settings.data_dir / "logs").exists()
    finally:
        store.close()


def test_config_validation_transport_security_and_symlink_guards(tmp_path):
    cfg_invalid = parse_observability(
        {
            "logging": {"enabled": True, "format": "xml", "level": "TRACE", "sinks": ["file", "syslog"],
                        "file_path": "relative.log", "categories": ["http", "unknown_cat"]},
            "metrics": {
                "enabled": True,
                "groups": ["http", "bogus_group"],
                "otlp": {"enabled": True, "endpoint": "http://collector.example.com/v1/metrics",
                         "credential_ref": "raw-secret-not-env"},
            },
            "audit": {"enabled": True, "categories": ["person_proof", "bogus_audit"]},
        },
        data_dir=tmp_path,
    )
    assert cfg_invalid.logging.format == "json"
    assert cfg_invalid.logging.level == "INFO"
    assert cfg_invalid.logging.categories == frozenset({"http"})
    assert cfg_invalid.metrics.groups == frozenset({"http"})
    assert not cfg_invalid.metrics.otlp.enabled
    assert cfg_invalid.audit.categories == frozenset({"person_proof"})
    assert len(cfg_invalid.problems) >= 6

    link_path = tmp_path / "sym.jsonl"
    target = tmp_path / "real.jsonl"
    target.write_text("", encoding="utf-8")
    link_path.symlink_to(target)
    cfg_link = parse_observability({"logging": {"enabled": True, "sinks": ["file"], "file_path": str(link_path)}}, tmp_path)
    assert any("symbolic links" in p for p in cfg_link.problems)
    assert "file" not in cfg_link.logging.sinks

    # Remote OTLP without allow_remote is refused; with https + allow_remote + env: ref it is allowed.
    cfg_no_consent = parse_observability(
        {"metrics": {"enabled": True, "otlp": {"enabled": True, "endpoint": "https://otlp.example.com/v1/metrics"}}},
        tmp_path,
    )
    assert not cfg_no_consent.metrics.otlp.enabled
    assert any("allow_remote" in p for p in cfg_no_consent.problems)

    cfg_remote_ok = parse_observability(
        {
            "metrics": {
                "enabled": True,
                "otlp": {
                    "enabled": True,
                    "endpoint": "https://otlp.example.com/v1/metrics",
                    "allow_remote": True,
                    "credential_ref": "env:OTLP_TOKEN",
                },
            }
        },
        tmp_path,
    )
    assert cfg_remote_ok.metrics.otlp.enabled
    assert cfg_remote_ok.problems == ()

    cfg_local_ok = parse_observability(
        {"metrics": {"enabled": True, "otlp": {"enabled": True, "endpoint": "http://127.0.0.1:4318/v1/metrics"}}},
        tmp_path,
    )
    assert cfg_local_ok.metrics.otlp.enabled


def test_privacy_sanitizer_and_private_rotating_sinks(tmp_path):
    raw = {key: f"sensitive-{key}" for key in FORBIDDEN_KEYS}
    raw.update({
        "user_password": "secret-pw",
        "nested": {"a": 1},
        "project_id": "proj-1",
        "count": 3,
        "status_note": "ghp_123456789012345678901234567890123456 line\x1b[31m",
        "classes": ["project", "ghp_123456789012345678901234567890123456"],
    })
    clean = sanitize_fields(raw)
    assert "project_id" in clean and clean["count"] == 3
    for key in FORBIDDEN_KEYS:
        assert key not in clean
    assert "user_password" not in clean
    assert "nested" not in clean
    assert "ghp_" not in json.dumps(clean)
    assert "\x1b" not in json.dumps(clean)
    assert "[REDACTED]" in clean["classes"][1]

    log_file = tmp_path / "rot.jsonl"
    stderr_buf = io.StringIO()
    cfg = parse_observability(
        {
            "logging": {
                "enabled": True,
                "format": "json",
                "sinks": ["stderr", "file"],
                "file_path": str(log_file),
                "max_bytes": 65536,
                "backup_count": 2,
                "categories": ["http"],
            }
        },
        tmp_path,
    )
    hub = ObservabilityHub(cfg, stderr_stream=stderr_buf)
    assert hub.log("ask", "skipped_cat", project_id="p1") is None
    emitted = hub.log("http", "http_request", method="GET", route="/status", prompt="SECRET PROMPT TEXT", status=200)
    assert emitted is not None
    parsed = json.loads(emitted)
    assert parsed["category"] == "http" and "prompt" not in parsed
    assert "SECRET PROMPT TEXT" not in stderr_buf.getvalue()
    if os.name != "nt":
        assert stat.S_IMODE(log_file.stat().st_mode) == 0o600

    # Text format check + disabled_categories check
    cfg_text = parse_observability(
        {
            "logging": {
                "enabled": True,
                "format": "text",
                "sinks": ["stderr"],
                "disabled_categories": ["http"],
            }
        },
        tmp_path,
    )
    text_buf = io.StringIO()
    text_hub = ObservabilityHub(cfg_text, stderr_stream=text_buf)
    assert text_hub.log("http", "nope") is None
    line = text_hub.log("store", "write_done", operation="remember", duration_ms=4.5)
    assert line is not None and "[store] write_done" in line and "duration_ms=4.5" in line


def test_metrics_prometheus_otlp_and_bounded_cardinality(tmp_path, monkeypatch):
    monkeypatch.setenv("OTLP_TOKEN", "test-otlp-token-value")
    cfg = parse_observability(
        {
            "metrics": {
                "enabled": True,
                "prometheus": True,
                "groups": ["http", "security", "jobs"],
                "max_label_series": 8,
                "otlp": {
                    "enabled": True,
                    "endpoint": "https://otlp.example.com/v1/metrics",
                    "allow_remote": True,
                    "credential_ref": "env:OTLP_TOKEN",
                },
            }
        },
        tmp_path,
    )
    hub = ObservabilityHub(cfg)
    assert set(LOG_CATEGORIES) >= {"http", "mcp", "store", "index", "extract", "ask", "jobs", "egress", "backup_restore", "acts"}
    assert set(METRIC_GROUPS) >= {"http", "mcp", "store", "retrieval", "llm", "jobs", "security", "backup_restore"}
    assert set(AUDIT_CATEGORIES) >= {"person_proof", "confirmation", "project_lifecycle", "backup_restore", "writer_takeover", "egress"}

    for idx in range(25):
        hub.inc("http", "cairnmind_http_requests_total", method="GET", route=f"/r/{idx}", status_class="2xx")
    hub.observe("http", "cairnmind_http_request_duration_seconds", 0.042, method="GET", route="/status")
    hub.set_gauge("jobs", "cairnmind_jobs_queue_depth", 7, kind="embed")
    # Disabled group ('llm') must be ignored cleanly.
    hub.inc("llm", "cairnmind_llm_calls_total", role="chat", outcome="ok")

    prom = hub.metrics.render_prometheus()
    assert "# TYPE cairnmind_http_requests_total counter" in prom
    assert 'route="other"' in prom
    assert 'cairnmind_jobs_queue_depth{kind="embed"} 7' in prom
    assert 'cairnmind_http_request_duration_seconds_bucket{method="GET",route="/status",le="+Inf"} 1' in prom
    assert "cairnmind_llm_calls_total" not in prom

    captured: list[tuple[dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((dict(request.headers), json.loads(request.content)))
        return httpx.Response(200, json={})

    exporter = OtlpMetricsExporter(hub.metrics, cfg.metrics.otlp, transport=httpx.MockTransport(handler))
    assert asyncio.run(exporter.export_once()) is True
    assert len(captured) == 1
    headers, payload = captured[0]
    assert headers.get("authorization") == "Bearer test-otlp-token-value"
    metric_names = {m["name"] for m in payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]}
    assert {"cairnmind_http_requests_total", "cairnmind_http_request_duration_seconds", "cairnmind_jobs_queue_depth"} <= metric_names
    assert "cairnmind_llm_calls_total" not in metric_names

    # OTLP error is non-fatal
    failing = OtlpMetricsExporter(
        hub.metrics,
        cfg.metrics.otlp,
        transport=httpx.MockTransport(lambda req: httpx.Response(503)),
    )
    assert asyncio.run(failing.export_once()) is False


def test_http_service_metrics_and_privacy_preserving_ask_logs(tmp_path):
    obs_cfg = {
        "logging": {"enabled": True, "format": "json", "sinks": ["file"], "categories": ["http", "ask", "store", "acts"]},
        "metrics": {"enabled": True, "prometheus": True, "groups": ["http", "retrieval", "store", "security"]},
        "audit": {"enabled": True, "sinks": ["file"]},
    }
    settings, store, project = _sqlite_workspace(tmp_path, observability=obs_cfg)
    try:
        with TestClient(create_app(settings, start_worker=False, ollama=_FakeModel(), store=store)) as client:
            auth = {"Authorization": f"Bearer {settings.token}"}
            assert client.get("/health").status_code == 200
            ask_resp = client.post(
                "/ask",
                json={"project": project["id"], "question": "UNIQUE_SENSITIVE_QUESTION_STRING"},
                headers=auth,
            )
            assert ask_resp.status_code == 200
            # Trigger a person_proof refusal on a person-only inspector route.
            refused = client.post(
                "/inspector/records/missing-id/review",
                json={"project": project["id"], "action": "confirm", "expected_version": 1},
                headers=auth,
            )
            assert refused.status_code == 403

            metrics_resp = client.get("/metrics", headers=auth)
            assert metrics_resp.status_code == 200
            assert "text/plain" in metrics_resp.headers["content-type"]
            body = metrics_resp.text
            assert 'cairnmind_http_requests_total{method="GET",route="/health",status_class="2xx"}' in body
            assert 'cairnmind_http_requests_total{method="POST",route="/ask",status_class="2xx"}' in body
            assert 'cairnmind_retrieval_queries_total{mode="llm",status=' in body
            assert 'cairnmind_security_events_total{kind="person_proof",outcome="refused"}' in body
            assert "UNIQUE_SENSITIVE_QUESTION_STRING" not in body

        log_lines = [json.loads(line) for line in (settings.data_dir / "logs" / "cairnmind.jsonl").read_text().splitlines()]
        assert any(row["category"] == "ask" and row["event"] == "ask_completed" for row in log_lines)
        raw_logs = (settings.data_dir / "logs" / "cairnmind.jsonl").read_text()
        assert "UNIQUE_SENSITIVE_QUESTION_STRING" not in raw_logs

        audit_lines = [json.loads(line) for line in (settings.data_dir / "logs" / "audit.jsonl").read_text().splitlines()]
        assert any(row["category"] == "person_proof" and row["outcome"] == "refused" for row in audit_lines)
        assert settings.token not in (settings.data_dir / "logs" / "audit.jsonl").read_text()
    finally:
        store.close()


def test_audit_stream_records_backup_restore_takeover_egress_and_mcp(tmp_path):
    obs_cfg = {
        "logging": {"enabled": True, "format": "json", "sinks": ["file"], "categories": ["mcp", "egress", "backup_restore", "acts"]},
        "metrics": {"enabled": True, "prometheus": True, "groups": ["mcp", "security", "backup_restore"]},
        "audit": {"enabled": True, "sinks": ["file"]},
    }
    settings, store, project = _sqlite_workspace(tmp_path / "w1", observability=obs_cfg)
    hub = ObservabilityHub.from_settings(settings)
    set_active_hub(settings.data_dir, hub)
    try:
        # 1. Hosted egress refusal audit event
        refused = memory_egress.coding_read(
            "read_source",
            {"sensitivity": "conversation", "source": {"kind": "transcript", "metadata": {}}},
            frozenset({"conversation"}),
            "sess-1",
            settings=settings,
        )
        assert refused["error_code"] == "held_back_by_class"

        # 2. Writer takeover audit event from a second installation
        settings2 = Settings.load(tmp_path / "w2" / "data", create=True, backend="sqlite", db_path=str(store.backend.db_path))
        settings2.observability = obs_cfg
        settings2.save()
        hub2 = ObservabilityHub.from_settings(settings2)
        set_active_hub(settings2.data_dir, hub2)
        store2 = Store(settings2.data_dir, settings=settings2, backend="sqlite", for_takeover=True, db_path=store.backend.db_path)
        try:
            taken = take_over(store2, note="PRIVATE_TAKEOVER_NOTE")
            assert taken["taken_over"] is True
        finally:
            store2.close()
            clear_active_hub(settings2.data_dir)

        audit_w1 = [json.loads(line) for line in (settings.data_dir / "logs" / "audit.jsonl").read_text().splitlines()]
        assert any(row["category"] == "egress" and row["outcome"] == "held" for row in audit_w1)

        audit_w2_raw = (settings2.data_dir / "logs" / "audit.jsonl").read_text()
        audit_w2 = [json.loads(line) for line in audit_w2_raw.splitlines()]
        assert any(row["category"] == "writer_takeover" and row["outcome"] == "ok" for row in audit_w2)
        assert "PRIVATE_TAKEOVER_NOTE" not in audit_w2_raw

        # 3. Backup/restore audit & metric hooks
        import contextlib

        import cairnmind.storage.store_backup_ops as sbops

        class _FakeBackupStore(sbops._StoreBackupMixin):
            def __init__(self, st, base_dir):
                self.settings = st
                self.data_dir = base_dir
                self.client = None
                self.installation = None
                self.backend = None

            def transaction(self):
                raise RuntimeError("unused")

        monkeypatch_backup = pytest.MonkeyPatch()
        try:
            monkeypatch_backup.setattr(sbops, "streamed_backup", lambda tx, dest, types, fmt: dest)
            monkeypatch_backup.setattr("cairnmind.storage.store_writer.require_writer", lambda s: None)
            monkeypatch_backup.setattr(sbops, "opened_backup", lambda p, v, r: contextlib.nullcontext(object()))
            monkeypatch_backup.setattr("cairnmind.storage.restore_staged.refuse_if_unfinished", lambda c: None)
            monkeypatch_backup.setattr("cairnmind.storage.restore_staged.staged_restore", lambda s, src, p, c: None)
            bstore = _FakeBackupStore(settings, settings.data_dir)
            bstore.backup(tmp_path / "out.cairnmind.json.gz")
            bstore.restore(tmp_path / "out.cairnmind.json.gz", claims=object())
        finally:
            monkeypatch_backup.undo()

        # 4. MCP tool telemetry via StrictFastMCP without recording arguments
        class _Bridge:
            external = None

            async def get(self, endpoint, params):
                return {"items": []}

            async def post(self, endpoint, body):
                return {"status": "ok"}

        server = mcp_server.create_server(settings, service=_Bridge())
        assert hub_for(settings).enabled
        with pytest.raises(Exception):
            asyncio.run(server.call_tool("check_status", {"project": project["id"], "undeclared_arg": "SECRET_VAL"}))
        asyncio.run(server.call_tool("check_status", {"project": project["id"]}))

        mcp_prom = hub.metrics.render_prometheus()
        assert 'cairnmind_mcp_tool_calls_total{tool="check_status",outcome="refused"} 1' in mcp_prom
        assert 'cairnmind_mcp_tool_calls_total{tool="check_status",outcome="ok"} 1' in mcp_prom
        assert 'cairnmind_backup_restore_total{operation="backup",outcome="ok"} 1' in mcp_prom
        assert 'cairnmind_backup_restore_total{operation="restore",outcome="ok"} 1' in mcp_prom
        assert "SECRET_VAL" not in (settings.data_dir / "logs" / "cairnmind.jsonl").read_text()
        audit_after = [json.loads(line) for line in (settings.data_dir / "logs" / "audit.jsonl").read_text().splitlines()]
        assert any(row["category"] == "backup_restore" and row["action"] == "backup" and row["outcome"] == "ok" for row in audit_after)
        assert any(row["category"] == "backup_restore" and row["action"] == "restore" and row["outcome"] == "ok" for row in audit_after)
    finally:
        clear_active_hub(settings.data_dir)
        store.close()


def test_non_finite_floats_rejected_across_observability_and_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import math

    for bad_float in (float("nan"), float("inf"), float("-inf")):
        cfg = parse_observability(
            {
                "metrics": {
                    "enabled": True,
                    "otlp": {
                        "enabled": True,
                        "endpoint": "http://127.0.0.1:4318/v1/metrics",
                        "export_interval_seconds": bad_float,
                        "timeout_seconds": bad_float,
                    },
                }
            },
            tmp_path,
        )
        assert len(cfg.problems) >= 2
        assert math.isfinite(cfg.metrics.otlp.export_interval_seconds) and cfg.metrics.otlp.export_interval_seconds == 30.0
        assert math.isfinite(cfg.metrics.otlp.timeout_seconds) and cfg.metrics.otlp.timeout_seconds == 5.0

    hub = ObservabilityHub(parse_observability({"metrics": {"enabled": True, "groups": ["http", "jobs"]}}, tmp_path))
    for bad_float in (float("nan"), float("inf"), float("-inf")):
        hub.inc("http", "cairnmind_http_requests_total", amount=bad_float, method="GET", route="/x", status_class="2xx")
        hub.set_gauge("jobs", "cairnmind_jobs_queue_depth", bad_float, kind="embed")
        hub.observe("http", "cairnmind_http_request_duration_seconds", bad_float, method="GET", route="/x")
    payload = hub.metrics.build_otlp_payload()
    assert json.dumps(payload, allow_nan=False)
    assert payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"] == []

    monkeypatch.setenv("CAIRNMIND_SCIP_TIMEOUT", "nan")
    with pytest.raises(ValueError, match="positive number of seconds"):
        Settings.load(tmp_path / "bad_env")
    monkeypatch.setenv("CAIRNMIND_SCIP_TIMEOUT", "inf")
    with pytest.raises(ValueError, match="positive number of seconds"):
        Settings.load(tmp_path / "bad_env")
    monkeypatch.delenv("CAIRNMIND_SCIP_TIMEOUT", raising=False)

    cfg_dir = tmp_path / "nan_json"
    cfg_dir.mkdir()
    (cfg_dir / "config.json").write_text('{"ask_timeout": NaN, "scip_timeout": Infinity}', encoding="utf-8")
    loaded = Settings.load(cfg_dir, create=False)
    assert math.isfinite(loaded.ask_timeout) and math.isfinite(loaded.scip_timeout)
