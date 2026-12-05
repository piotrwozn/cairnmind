"""Release-gate Round 56 regression tests (#841)."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

from cairnmind.agents import api_runtime, client_runtime
from cairnmind.agents.ollama import OllamaUnavailable
from cairnmind.config import Settings
from cairnmind.memory import memory_openai, remember_input
from cairnmind.memory.memory_published_check import check_files, format_bytes
from cairnmind.service import create_app
from cairnmind.storage.store_validation import RecordRefused
from cairnmind.store import Store
from cairnmind.terminal import cockpit_handlers


@pytest.mark.asyncio
async def test_native_runtime_subscribe_rolls_back_on_cancel_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt: Any = client_runtime.NativeRuntime.__new__(client_runtime.NativeRuntime)
    rt._channels = {}
    rt._closing = set()

    closed_channels: list[str] = []

    class _ChannelStub:
        def __init__(self, _rt, row) -> None:
            self.attachments: dict[str, Any] = {}
            self.controller: str | None = None
            self.closed = False
            self._close_task = None
            self.row = dict(row)
            self.tty = "/dev/ttys996"
            self.process = SimpleNamespace(poll=lambda: None)

        def publish(self, _event) -> None:
            pass

        async def close(self) -> None:
            self.closed = True
            closed_channels.append(self.tty)

    monkeypatch.setattr(client_runtime, "_Channel", _ChannelStub)
    rt._guard = lambda _rid, _gen, live=False: {"id": _rid, "lifecycle": "running", "generation": 1}
    rt._pane = lambda _row: {"dead": False}

    # 1. TimeoutExpired during refresh-client rolls back attachment/controller/channel
    def _timeout_tmux(*_a, **_kw):
        raise subprocess.TimeoutExpired("tmux", 5)

    rt._tmux = _timeout_tmux
    with pytest.raises(subprocess.TimeoutExpired):
        await rt.subscribe("run_t", 1, "conn_timeout")
    assert closed_channels == ["/dev/ttys996"]
    assert rt._channels["run_t"].attachments == {}
    assert rt._channels["run_t"].controller is None

    # 2. CancelledError while refresh-client is suspended rolls back attachment/controller/channel
    started = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _blocking_tmux(*_a, **_kw):
        import time

        loop.call_soon_threadsafe(started.set)
        deadline = time.monotonic() + 2.0
        while not release.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)

    rt._tmux = _blocking_tmux
    sub_task = asyncio.create_task(rt.subscribe("run_c", 1, "conn_cancel"))
    await started.wait()
    sub_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sub_task
    release.set()
    assert closed_channels == ["/dev/ttys996", "/dev/ttys996"]
    assert rt._channels["run_c"].attachments == {}
    assert rt._channels["run_c"].controller is None


def test_start_project_and_ws_route_catch_subprocess_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = Settings.load(tmp_path / "r56_rt", create=True)
    rt: Any = client_runtime.NativeRuntime.__new__(client_runtime.NativeRuntime)
    rt.settings = s
    rt.diagnostics = lambda: {"available": True}
    monkeypatch.setattr(client_runtime, "canonical_disk_path", lambda p: Path(p))
    monkeypatch.setattr(
        "cairnmind.memory.integrations.install_integrations",
        lambda *_a, **_kw: {"clients": {}, "warnings": []},
    )
    rt.start = lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("tmux", 5))
    res_native = rt.start_project(
        {"id": "p1", "root": str(tmp_path)},
        clients=["codex"],
        slots=[{"id": "codex", "client": "codex"}],
    )
    assert res_native["runs"] == []
    assert res_native["errors"][0]["code"] == "native_launch_failed"

    art: Any = api_runtime.RuntimeSupervisor.__new__(api_runtime.RuntimeSupervisor)
    art.settings = s
    art.diagnostics = lambda: {"available": True}
    monkeypatch.setattr(api_runtime, "canonical_disk_path", lambda p: Path(p))
    monkeypatch.setattr(
        "cairnmind.memory.integrations.install_integrations",
        lambda *_a, **_kw: {"clients": {}, "warnings": []},
    )
    monkeypatch.setattr(
        "cairnmind.terminal.cockpit_state.CockpitState.load",
        lambda _self: {"profiles": []},
    )
    art.start = lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("tmux", 5))
    res_api = art.start_project(
        {"id": "p1", "root": str(tmp_path)},
        slots=[{"id": "codex", "client": "codex"}],
    )
    assert res_api["runs"] == []
    assert res_api["errors"][0]["code"] == "agent_launch_failed"

    # WebSocket route closes with 1008 cleanly on subprocess.TimeoutExpired from subscribe
    class _TimeoutRuntime:
        def get_run(self, _run_id: str) -> dict:
            return {"generation": 1}

        async def subscribe(self, _run_id: str, _gen: int, _cid: str):
            raise subprocess.TimeoutExpired("tmux", 5)

    app = FastAPI()
    ctx: Any = SimpleNamespace(
        cookie_name="cm_sid",
        browser={"tok": {"csrf": "csrf1"}},
        runtime=_TimeoutRuntime(),
    )
    monkeypatch.setattr(cockpit_handlers, "origin_allowed", lambda _ctx, _hdrs: True)
    cockpit_handlers.register_run_and_terminal_routes(app, ctx)
    client = TestClient(app)
    client.cookies.set("cm_sid", "tok")
    with (
        pytest.raises(WebSocketDisconnect) as ws_exc,
        client.websocket_connect("/api/client-runs/run_1/terminal?generation=1&csrf=csrf1"),
    ):
        pass
    assert ws_exc.value.code == 1008


@pytest.mark.asyncio
async def test_memory_openai_rejects_malformed_types_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_payloads = [
        "not-a-dict",
        {"choices": [{"message": {"role": "assistant", "content": 123}}]},
        {"choices": [{"message": {"role": "assistant", "content": "ok", "tool_calls": 123}}]},
        {"choices": [{"message": {"role": "assistant", "content": "ok", "tool_calls": "bad"}}]},
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "ok",
                    "tool_calls": [{"function": {"name": 42, "arguments": "{}"}}],
                }
            }]
        },
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "ok",
                    "tool_calls": [{"function": {"name": "search", "arguments": 99}}],
                }
            }]
        },
        {"choices": [{"finish_reason": 99, "message": {"role": "assistant", "content": "ok"}}]},
    ]
    for bad in bad_payloads:
        with pytest.raises(OllamaUnavailable) as exc:
            memory_openai.ollama_reply(bad)  # type: ignore[arg-type]
        assert exc.value.error_code == "invalid_response"

    # Also verify OpenAICompatible._chat normalizes ValueError/TypeError into OllamaUnavailable
    s = Settings.load(tmp_path / "oa56", create=True)
    model = memory_openai.OpenAICompatible(
        s,
        "chat",
        {"id": "p", "provider": "openai_compatible", "base_url": "http://127.0.0.1:11434/v1"},
    )

    async def _fake_request(*_a, **_kw):
        return {"choices": [{"message": {"role": "assistant", "content": "ok", "tool_calls": True}}]}

    monkeypatch.setattr(model, "_request", _fake_request)
    with pytest.raises(OllamaUnavailable) as exc2:
        await model._chat([{"role": "user", "content": "hi"}])
    assert exc2.value.error_code == "invalid_response"

    # Also verify OpenAICompatible._chat normalizes unexpected ValueError/TypeError from ollama_reply
    monkeypatch.setattr(
        memory_openai,
        "ollama_reply",
        lambda _d: (_ for _ in ()).throw(TypeError("unexpected parser failure")),
    )
    with pytest.raises(OllamaUnavailable) as exc3:
        await model._chat([{"role": "user", "content": "hi"}])
    assert exc3.value.error_code == "invalid_response"


def test_published_check_reports_gitignore_gitattributes_decode_errors() -> None:
    fmt = format_bytes("11111111-1111-4111-8111-111111111111")
    files = {
        "FORMAT.json": fmt,
        ".gitignore": b"\xff\xfe",
        ".gitattributes": b"\xef\xbb\xbf* text eol=lf\n",
    }
    res, errors = check_files(files)
    assert res is None
    names = [name for name, _msg in errors]
    assert ".gitignore" in names and ".gitattributes" in names


def test_remember_rejects_non_string_worktree_before_same_path_or_preflight(
    tmp_path: Path, workspace_person: dict[str, str]
) -> None:
    class _NoModel:
        async def models(self):
            return []

        async def chat(self, *args, **kwargs):
            raise AssertionError("No model call expected")

        async def embed(self, *args, **kwargs):
            raise AssertionError("No model call expected")

    for bad_wt in (123, True, False, 0, ["/tmp"], {"path": "/tmp"}):
        err = remember_input.record_error({"kind": "fact", "content": "ok", "worktree": bad_wt})
        assert err is not None and "worktree" in err
    assert remember_input.record_error({"kind": "fact", "content": "ok", "worktree": None}) is None
    assert remember_input.record_error({"kind": "fact", "content": "ok", "worktree": "/tmp"}) is None

    # Direct Store.remember rejects non-str worktree with RecordRefused before completion preflight _root
    data_dir = tmp_path / "st56"
    s = Settings.load(data_dir, create=True)
    s.storage_backend = "sqlite"
    s.save()
    store = Store(data_dir, settings=s)
    try:
        proj = store.add_project("p56", tmp_path)
        with store.transaction() as tx:
            src = store.new_source(
                tx,
                proj["id"],
                "notes://r56",
                "note body",
                kind="note",
                metadata={"origin": "human", "role": "person"},
            )
        with pytest.raises(RecordRefused, match="worktree"):
            store.remember(
                proj["id"],
                {
                    "kind": "task",
                    "content": "done check",
                    "metadata": {"state": "done", "requires_test": True},
                    "worktree": 123,
                },
                [src["id"]],
            )

        # POST /remember returns HTTP 400 with refusal="record" instead of HTTP 500 TypeError
        app = create_app(s, start_worker=False, ollama=_NoModel(), store=store)
        headers = {"Authorization": f"Bearer {s.token}", **workspace_person}
        with TestClient(app) as client:
            resp = client.post(
                "/remember",
                headers=headers,
                json={
                    "project": proj["id"],
                    "record": {"kind": "fact", "content": "hello", "worktree": 123},
                    "sources": [src["id"]],
                },
            )
            assert resp.status_code == 400, resp.text
            assert resp.json().get("refusal") == "record"
    finally:
        store.close()
