"""Release-gate Round 45 regression tests (#830)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.agents.agent_memory import AgentMemoryClient
from cairnmind.agents.client_runtime import NativeRuntime
from cairnmind.cli_cmds import io as _io
from cairnmind.config import Settings
from cairnmind.pal.url_paths import safe_path_segment, validate_relative_api_path
from cairnmind.storage.arcade import ArcadeClient
from cairnmind.terminal.cockpit import create_cockpit_app
from cairnmind.terminal.cockpit_handlers import enrich_run
from cairnmind.terminal.terminal_client import BrokerClient

ORIGIN = "http://127.0.0.1:8766"


class _DummyRuntime:
    def diagnostics(self):
        return {"tmux": {"available": True}}

    def list_runs(self, project_id=None):
        return []

    async def aclose(self):
        return None


def test_url_paths_validators_accept_safe_and_reject_traversal() -> None:
    assert safe_path_segment("job-1", "job_id") == "job-1"
    assert safe_path_segment("record:abc_123", "record_id") == "record:abc_123"
    assert safe_path_segment("v1.0~2", "id") == "v1.0~2"

    assert validate_relative_api_path("/jobs/job-1") == "/jobs/job-1"
    assert validate_relative_api_path("/inspector/sources/src%3A1") == "/inspector/sources/src%3A1"
    assert validate_relative_api_path("/api/v1/server?mode=basic", allow_query=True) == "/api/v1/server?mode=basic"

    bad_segments = [
        "",
        ".",
        "..",
        "../inspector/records",
        "a/b",
        "a\\b",
        "a?b=1",
        "a#frag",
        "%2e%2e",
        "%2f",
        "user@host",
        "bad id",
        "bad\nid",
        "bad\x00id",
    ]
    for bad in bad_segments:
        with pytest.raises(ValueError):
            safe_path_segment(bad, "id")

    bad_paths = [
        "",
        "jobs/1",
        "/",
        "//evil.example/a",
        "/jobs/",
        "/jobs//1",
        "/jobs/../inspector/records",
        "/jobs/./1",
        "/jobs/%2e%2e/plans",
        "/jobs/%252e%252e/plans",
        "/jobs/%2f/plans",
        "/jobs/a%5cb",
        "/jobs/a\\b",
        "/jobs/a?project=x",
        "/jobs/a#frag",
        "/jobs/user@host",
        "/jobs/a b",
        "/jobs/a\nb",
        "/jobs/a\x00b",
    ]
    for bad in bad_paths:
        with pytest.raises(ValueError):
            validate_relative_api_path(bad)


def test_cli_jobs_and_session_show_reject_traversal_before_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    calls: list[tuple] = []

    with monkeypatch.context() as mp:
        mp.delenv("CAIRNMIND_SESSION_ID", raising=False)
        mp.delenv("DEVBRAIN_SESSION_ID", raising=False)
        mp.setattr(_io, "request", lambda *a, **k: calls.append((a, k)) or {})

        runner = CliRunner()
        for argv in (
            ["jobs", "show", "proj", "../inspector/records"],
            ["jobs", "show", "proj", "../sessions/other"],
            ["jobs", "retry", "proj", "../shutdown#", "--expected-attempts", "0"],
            ["jobs", "retry", "proj", "../ingest#", "--expected-attempts", "0"],
            ["jobs", "retry", "proj", "%2e%2e", "--expected-attempts", "0"],
            ["session", "show", "../status"],
            ["session", "show", "other%2F..%2Fstatus"],
        ):
            res = runner.invoke(cli.app, ["--data-dir", str(data_dir), *argv])
            assert res.exit_code != 0, f"Expected refusal for {argv}"
        assert calls == []

    def _forbidden_client(*args, **kwargs):
        raise AssertionError("httpx.Client should never be opened for invalid path")

    monkeypatch.setattr(httpx, "Client", _forbidden_client)
    for bad in (
        "/jobs/../inspector/records",
        "/jobs/%2e%2e/plans",
        "/jobs/a?b=1",
        "/jobs/a#x",
        "/sessions/%252e%252e",
    ):
        with pytest.raises(ValueError):
            _io.request(settings, "GET", bad, start_service=False)


def test_cockpit_proxy_upstream_and_enrich_run_reject_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings.load(tmp_path / "data", create=True)
    upstream_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        upstream_seen.append((request.method, request.url.path))
        if request.url.path == "/projects":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        "cairnmind.agents.client_auth.probe_client",
        lambda client, **kwargs: {
            "client": client,
            "installation": "installed",
            "auth": "reported_signed_in",
            "ready_to_launch": True,
        },
    )
    app = create_cockpit_app(
        settings,
        runtime=_DummyRuntime(),
        proxy_transport=httpx.MockTransport(handler),
        public_url=ORIGIN,
    )
    with TestClient(app, base_url=ORIGIN) as client:
        ticket = app.state.browser_sessions.ticket()
        ex = client.post("/auth/exchange", json={"ticket": ticket}, headers={"Origin": ORIGIN})
        assert ex.status_code == 200

        for bad_url in (
            "/api/plans/..%2Finspector%2Frecords",
            "/api/plans/..",
            "/api/plans/%252e%252e",
        ):
            r = client.get(bad_url)
            assert r.status_code in (400, 404)

        r_slash = client.get("/api/inspector/records//foo")
        assert r_slash.status_code == 404

    assert upstream_seen == []

    # Direct cockpit.upstream rejection (captured from FastAPI route closure isn't exposed directly,
    # so construct a CockpitContext-compatible call via create_cockpit_app router endpoint/enrich_run)
    class _Ctx:
        def __init__(self) -> None:
            self.readiness: dict = {}
            self.calls = 0

        async def upstream_fn(self, method: str, path: str) -> httpx.Response:
            self.calls += 1
            return httpx.Response(200, json={})

    ctx = _Ctx()
    enriched = asyncio.run(enrich_run(ctx, {"id": "r1", "session_id": "../status"}))  # type: ignore[arg-type]
    assert enriched["memory"]["status"] == "unavailable"
    assert ctx.calls == 0

    # Verify cockpit.upstream raises HTTPException(400) directly when called through handler
    from cairnmind.terminal import cockpit as cockpit_mod

    app2 = create_cockpit_app(
        settings,
        runtime=_DummyRuntime(),
        proxy_transport=httpx.MockTransport(handler),
        public_url=ORIGIN,
    )
    # Grab the upstream closure bound on the /api/plans/{plan_id} endpoint or test validate_relative_api_path via cockpit
    assert cockpit_mod is not None
    # Invoke plan_detail with a raw MockTransport test on /api/plans/good vs direct HTTPException test
    with TestClient(app2, base_url=ORIGIN) as client2:
        t2 = app2.state.browser_sessions.ticket()
        client2.post("/auth/exchange", json={"ticket": t2}, headers={"Origin": ORIGIN})
        # Bypass Starlette path routing by testing /api/plans/x?y=1 is allowed (query stays on params)
        ok_res = client2.get("/api/plans/plan:123")
        assert ok_res.status_code == 200
        # Test enrich_run with valid id calls upstream_fn once
        ctx_ok = _Ctx()
        asyncio.run(enrich_run(ctx_ok, {"id": "r2", "session_id": "sess-1"}))  # type: ignore[arg-type]
        assert ctx_ok.calls == 1
        # Verify the upstream function inside app2 rejects invalid path directly
        detail_route = next(r for r in app2.routes if getattr(r, "path", None) == "/api/plans/{plan_id}")
        upstream_fn = None
        for cell in detail_route.endpoint.__closure__ or ():
            val = cell.cell_contents
            if getattr(val, "upstream_fn", None) is not None:
                upstream_fn = val.upstream_fn
                break
        assert upstream_fn is not None
        for bad in ("/plans/../status", "/plans/%2e%2e/status", "/plans/a?b=1"):
            with pytest.raises(HTTPException) as exc_info:
                asyncio.run(upstream_fn("GET", bad))
            assert exc_info.value.status_code == 400


def test_broker_client_memory_client_runtime_and_arcade_reject_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings.load(tmp_path / "data", create=True)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        "cairnmind.terminal.cockpit.cockpit_status",
        lambda s: {"available": True, "url": ORIGIN, "version_matches": True, "pid": 1, "birth": "x"},
    )
    monkeypatch.setattr(
        "cairnmind.terminal.cockpit.ensure_cockpit",
        lambda s: {"available": True, "url": ORIGIN, "version_matches": True, "pid": 1, "birth": "x"},
    )

    assert validate_relative_api_path("/api/stage?project=p1", allow_query=True) == "/api/stage?project=p1"

    broker = BrokerClient(settings, transport=httpx.MockTransport(handler))
    try:
        for bad in (
            "/api/plans/../state",
            "/api/inspector/records/..%2F..%2Ffindings/review",
            "/api/stage/../status?project=p1",
            "/api/state#x",
            "/api/%252e%252e/state",
        ):
            with pytest.raises(ValueError):
                broker.request("POST", bad, json={})
        assert seen == []
        with pytest.raises(ValueError):
            async def _bad_ws():
                async with broker.terminal("../other", 1):
                    pass
            asyncio.run(_bad_ws())
    finally:
        broker.close()

    # ClientRuntime._memory_identity
    monkeypatch.setattr(httpx, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not fetch")))
    runtime = NativeRuntime(settings)
    assert runtime._memory_identity({"session_id": "../status"}) == {}
    assert runtime._memory_identity({"session_id": "sess%2fother"}) == {}

    # AgentMemoryClient._request & status
    mem_client = AgentMemoryClient(
        settings,
        project_id="p1",
        worktree=str(tmp_path),
        session_id="sess-1",
        client="api",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ValueError):
        asyncio.run(mem_client._request("GET", "/sessions/../status"))
    mem_client.session_id = "../status"
    with pytest.raises(ValueError):
        asyncio.run(mem_client.status())
    assert seen == []

    # ArcadeClient._request
    arcade = ArcadeClient(settings, transport=httpx.MockTransport(handler))
    try:
        for bad in ("/api/v1/query/../server", "/api/v1/%2e%2e/server", "/api/v1/%252e%252e/server"):
            with pytest.raises(ValueError):
                arcade._request("GET", bad)
        assert seen == []
        res = arcade._request("GET", "/api/v1/server?mode=basic")
        assert res.status_code == 200
        assert len(seen) == 1
    finally:
        arcade.close()
