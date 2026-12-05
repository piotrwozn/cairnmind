"""Release-gate Round 55 regression tests (#840)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import own_module
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cairnmind.agents import client_runtime
from cairnmind.agents.api_providers import ProviderError, _arguments, _parse, make_provider
from cairnmind.config import Settings
from cairnmind.pal import process_identity
from cairnmind.storage import engine
from cairnmind.terminal import cockpit_handlers


class _RawStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def _resp(chunks: list[bytes], content_type: str = "text/event-stream") -> httpx.Response:
    return httpx.Response(200, headers={"content-type": content_type}, stream=_RawStream(chunks))


def _sse(obj: dict) -> bytes:
    return ("data: " + json.dumps(obj) + "\n\n").encode("utf-8")


def _profile(provider: str) -> dict:
    return {
        "id": "p-r55",
        "client": "api",
        "label": "R55",
        "provider": provider,
        "model": "m-r55",
        "base_url": "http://127.0.0.1:11434" if provider == "ollama" else "https://provider.test/v1",
    }


def test_start_engine_closes_log_fd_when_make_private_fd_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("DEVBRAIN_ARCADE_CONNECT_URL", raising=False)
    s = Settings.load(tmp_path / "eng55", create=True)
    home = tmp_path / "arc_home"
    (home / "lib").mkdir(parents=True)
    (home / "config").mkdir(parents=True)

    monkeypatch.setattr(engine, "engine_status", lambda _s: {"available": False})
    monkeypatch.setattr(engine, "runtime_dir", lambda _s: home)
    monkeypatch.setattr(engine, "resolve_java", lambda _s: "/usr/bin/java")
    monkeypatch.setattr(engine, "java_major", lambda _j: 21)
    monkeypatch.setattr(engine, "write_root_password", lambda _s: s.data_dir / "pw")
    monkeypatch.setattr(engine, "log_settings_problems", lambda _s: [])
    monkeypatch.setattr(engine, "rotate_log", lambda *_a: None)

    opened_fds: list[int] = []
    real_open_no_follow = engine.open_no_follow

    def _track_open(path: Path, flags: int, mode: int = 0o600) -> int:
        fd = real_open_no_follow(path, flags, mode)
        opened_fds.append(fd)
        return fd

    monkeypatch.setattr(engine, "open_no_follow", _track_open)
    monkeypatch.setattr(
        engine,
        "make_private_fd",
        lambda _fd, _path: (_ for _ in ()).throw(OSError("private fail")),
    )

    with pytest.raises(OSError, match="private fail"):
        engine.start_engine(s)

    assert len(opened_fds) == 1
    with pytest.raises(OSError):
        os.fstat(opened_fds[0])


def test_win32_birth_running_uses_wait_and_exit_code_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeKernel32:
        def __init__(self, *, allow_sync: bool, wait_rc: int, exit_code: int) -> None:
            self.allow_sync = allow_sync
            self.wait_rc = wait_rc
            self.exit_code = exit_code
            self.closed = 0
            self.accesses: list[int] = []

        def OpenProcess(self, access: int, _inherit: bool, _pid: int) -> int:
            self.accesses.append(access)
            if (access & process_identity._WIN_SYNCHRONIZE) and not self.allow_sync:
                return 0
            return 101

        def WaitForSingleObject(self, _handle: int, _ms: int) -> int:
            return self.wait_rc

        def GetExitCodeProcess(self, _handle: int, out_ptr) -> int:
            out_ptr._obj.value = self.exit_code
            return 1

        def GetProcessTimes(self, _handle: int, creation, _exit, _kernel, _user) -> int:
            creation._obj.value = 987654
            return 1

        def CloseHandle(self, _handle: int) -> int:
            self.closed += 1
            return 1

    # Case 1: TerminateProcess set exit_code != 259, but WaitForSingleObject is still WAIT_TIMEOUT (handles open)
    k1 = _FakeKernel32(allow_sync=True, wait_rc=process_identity._WIN_WAIT_TIMEOUT, exit_code=1)
    monkeypatch.setattr(process_identity, "_win32_libs", lambda: (k1, None, None))
    assert process_identity._win32_birth(42, running=True) == "987654"
    monkeypatch.setattr(sys, "platform", "win32")
    assert process_identity._win32_alive(42) is True

    # Case 2: Process exited with code 259 (_WIN_STILL_ACTIVE), but WaitForSingleObject is signalled (0 != WAIT_TIMEOUT)
    k2 = _FakeKernel32(allow_sync=True, wait_rc=0, exit_code=process_identity._WIN_STILL_ACTIVE)
    monkeypatch.setattr(process_identity, "_win32_libs", lambda: (k2, None, None))
    assert process_identity._win32_birth(42, running=True) is None
    assert process_identity._win32_birth(42, running=False) == "987654"
    assert process_identity._win32_alive(42) is False

    # Case 3: SYNCHRONIZE denied -> falls back to QUERY_LIMITED_INFORMATION + GetExitCodeProcess
    k3 = _FakeKernel32(allow_sync=False, wait_rc=0, exit_code=process_identity._WIN_STILL_ACTIVE)
    monkeypatch.setattr(process_identity, "_win32_libs", lambda: (k3, None, None))
    assert process_identity._win32_birth(42, running=True) == "987654"
    assert len(k3.accesses) == 2
    assert k1.closed >= 1 and k2.closed >= 3 and k3.closed == 1


@pytest.mark.asyncio
async def test_api_providers_accept_empty_tool_arguments_in_anthropic_and_openai() -> None:
    assert _arguments("") == {}
    assert _arguments("  ") == {}
    with pytest.raises(ProviderError):
        _parse("")

    anth = make_provider(_profile("anthropic"), "k")
    r_anth = await anth._anthropic(
        None,
        _resp([
            _sse({"type": "message_start", "message": {"usage": {"input_tokens": 1}}}),
            _sse({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "tu_1", "name": "resume_context", "input": {}},
            }),
            _sse({
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": ""},
            }),
            _sse({"type": "content_block_stop", "index": 0}),
            _sse({"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 2}}),
            _sse({"type": "message_stop"}),
        ]),
        None,
    )
    assert r_anth["tool_calls"] == [{"id": "tu_1", "name": "resume_context", "arguments": {}}]

    chat = make_provider(_profile("openai_compatible"), "k")
    r_chat_sse = await chat._chat(
        None,
        _resp([
            _sse({
                "choices": [{
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "resume_context", "arguments": ""}}]},
                    "finish_reason": "tool_calls",
                }],
            }),
        ]),
        None,
    )
    assert r_chat_sse["tool_calls"] == [{"id": "call_1", "name": "resume_context", "arguments": {}}]

    r_chat_plain = await chat._chat(
        {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "call_2", "function": {"name": "resume_context", "arguments": ""}}],
                },
            }],
        },
        None,
        None,
    )
    assert r_chat_plain["tool_calls"] == [{"id": "call_2", "name": "resume_context", "arguments": {}}]


@pytest.mark.asyncio
async def test_channel_close_awaits_in_flight_eof_cleanup_and_handles_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"")
    os.close(w_fd)
    own_module(monkeypatch, client_runtime, "sys", platform="linux")
    monkeypatch.setattr(client_runtime, "fcntl", SimpleNamespace(ioctl=lambda *_a, **_kw: None))
    monkeypatch.setattr(client_runtime, "termios", SimpleNamespace(TIOCSWINSZ=0))
    own_module(
        monkeypatch,
        client_runtime,
        "os",
        openpty=lambda: (r_fd, os.dup(r_fd)),
        ttyname=lambda _fd: "/dev/ttys998",
        set_blocking=lambda _fd, _b: None,
    )

    detach_entered = asyncio.Event()
    detach_release = asyncio.Event()

    class _Proc:
        def __init__(self) -> None:
            self.waits = 0

        def poll(self):
            return 0

        def terminate(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            self.waits += 1
            return 0

    proc = _Proc()
    own_module(monkeypatch, client_runtime, "subprocess", Popen=lambda *_a, **_kw: proc)

    def _blocking_tmux(*_a, **_kw) -> None:
        # Block via polling event so concurrent asyncio callers interleave during await to_thread
        import time

        loop.call_soon_threadsafe(detach_entered.set)
        deadline = time.monotonic() + 2.0
        while not detach_release.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_reader", lambda *_a: None)
    monkeypatch.setattr(loop, "remove_reader", lambda *_a: None)

    runtime = SimpleNamespace(binary="tmux", socket="/tmp/r55.sock", _tmux=_blocking_tmux)
    ch = client_runtime._Channel(runtime, {"tmux_session": "cm-r55"})

    # Trigger EOF _read() -> starts background _close_task
    ch._read()
    assert ch.closed is True and ch._close_task is not None
    await detach_entered.wait()

    # Subsequent close() callers must await completion, and cancelling one waiter must not cancel cleanup
    waiter1 = asyncio.create_task(ch.close())
    waiter2 = asyncio.create_task(ch.close())
    await asyncio.sleep(0.02)
    waiter1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter1

    # FD must not be closed yet while detach is blocked, then closes cleanly once detach finishes
    os.fstat(r_fd)
    detach_release.set()
    await waiter2
    with pytest.raises(OSError):
        os.fstat(r_fd)
    assert proc.waits == 1

    # Replaced closing channel in NativeRuntime.subscribe() must still be awaited by aclose()
    rt: Any = client_runtime.NativeRuntime.__new__(client_runtime.NativeRuntime)
    rt._channels = {}
    rt._closing = set()
    closed_calls: list[str] = []
    finished = asyncio.Event()

    class _FakeOldChannel:
        closed = True

        def __init__(self) -> None:
            self._close_task = None

        async def close(self) -> None:
            await finished.wait()
            closed_calls.append("old")

    class _FakeNewChannel:
        closed = False

        def __init__(self, _rt, _row) -> None:
            self.attachments = {}
            self.controller = None
            self.row = dict(_row)
            self.tty = "/dev/ttys997"
            self.process = SimpleNamespace(poll=lambda: 1)

        async def close(self) -> None:
            closed_calls.append("new")

    old_ch = _FakeOldChannel()
    rt._channels["run_1"] = old_ch
    rt._guard = lambda _rid, _gen, live=False: {"id": _rid, "lifecycle": "running"}
    rt._tmux = lambda *_a, **_kw: None
    monkeypatch.setattr(client_runtime, "_Channel", _FakeNewChannel)
    await rt.subscribe("run_1", 1, "conn1")
    assert old_ch in rt._closing

    aclose_task = asyncio.create_task(rt.aclose())
    await asyncio.sleep(0.01)
    assert "new" in closed_calls and "old" not in closed_calls
    finished.set()
    await aclose_task
    assert "old" in closed_calls


def test_cockpit_ws_closes_attachment_if_accept_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = {"n": 0}

    class _Attachment:
        async def close(self) -> None:
            closed["n"] += 1

    class _Runtime:
        def get_run(self, _run_id: str) -> dict:
            return {"generation": 1}

        async def subscribe(self, _run_id: str, _gen: int, _cid: str) -> _Attachment:
            return _Attachment()

    async def _fail_accept(*_a, **_kw) -> None:
        raise RuntimeError("accept failed")

    app = FastAPI()
    ctx: Any = SimpleNamespace(
        cookie_name="cm_sid",
        browser={"tok": {"csrf": "csrf1"}},
        runtime=_Runtime(),
    )
    monkeypatch.setattr(cockpit_handlers, "origin_allowed", lambda _ctx, _hdrs: True)
    monkeypatch.setattr(cockpit_handlers.WebSocket, "accept", _fail_accept)
    cockpit_handlers.register_run_and_terminal_routes(app, ctx)

    client = TestClient(app)
    client.cookies.set("cm_sid", "tok")
    try:
        with client.websocket_connect("/api/client-runs/run_1/terminal?generation=1&csrf=csrf1"):
            pass
    except Exception:
        pass
    assert closed["n"] == 1
