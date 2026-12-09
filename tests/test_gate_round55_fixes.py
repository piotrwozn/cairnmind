"""Release-gate Round 55 regression tests (#840)."""
from __future__ import annotations

import asyncio
import contextlib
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


def test_pass4_resource_cleanup_on_private_fd_and_sqlite_upgrade_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from cairnmind.storage import sqlite_backend, store_backup

    # 1. engine.write_root_password closes fd if make_private_fd raises
    s = Settings.load(tmp_path / "pw_leak", create=True)
    (s.data_dir / "arcade").mkdir(parents=True, exist_ok=True)
    pw_fds: list[int] = []
    real_open = engine.open_no_follow

    def _track_pw_open(path: Path, flags: int, mode: int = 0o600) -> int:
        fd = real_open(path, flags, mode)
        pw_fds.append(fd)
        return fd

    monkeypatch.setattr(engine, "open_no_follow", _track_pw_open)
    monkeypatch.setattr(engine, "make_private_fd", lambda _fd, _p: (_ for _ in ()).throw(OSError("pw fail")))
    with pytest.raises(OSError, match="pw fail"):
        engine.write_root_password(s)
    assert len(pw_fds) == 1
    with pytest.raises(OSError):
        os.fstat(pw_fds[0])

    # 2. store_backup.write_temporary closes fd and unlinks temp file if make_private_fd raises
    dst = tmp_path / "backups" / "out.tar.gz"
    bak_fds: list[int] = []
    real_mkstemp = store_backup.tempfile.mkstemp

    def _track_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        bak_fds.append(fd)
        return fd, name

    own_module(monkeypatch, store_backup, "tempfile", mkstemp=_track_mkstemp)
    monkeypatch.setattr(store_backup, "make_private_fd", lambda _fd, _p: (_ for _ in ()).throw(OSError("bak fail")))
    with pytest.raises(OSError, match="bak fail"):
        store_backup.write_temporary(dst, {"ok": True})
    assert len(bak_fds) == 1
    with pytest.raises(OSError):
        os.fstat(bak_fds[0])
    assert list((tmp_path / "backups").glob(f"{store_backup.TEMPORARY_PREFIX}*")) == []

    # 3. sqlite_backend._backup_before_schema_upgrade removes temp file if make_private or sqlite3.connect raises
    db_file = tmp_path / "db_dir" / "state.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    backend = sqlite_backend.SQLiteBackend(db_file)
    try:
        monkeypatch.setattr(sqlite_backend, "make_private", lambda _p: (_ for _ in ()).throw(OSError("acl fail")))
        with pytest.raises(OSError, match="acl fail"):
            backend._backup_before_schema_upgrade(3)
        assert list(db_file.parent.glob("*.pre-v3.bak.*")) == []
    finally:
        backend.close()


def test_pass5_atomic_temp_file_cleanup_on_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from cairnmind.agents import answer_log
    from cairnmind.memory import integrations

    # 1. integrations.hook unlinks .tmp on atomic_replace error
    hs = Settings.load(tmp_path / "hook_tmp", create=True)
    monkeypatch.setattr(integrations, "atomic_replace", lambda _s, _d: (_ for _ in ()).throw(OSError("hook replace fail")))
    with pytest.raises(OSError, match="hook replace fail"):
        integrations.hook(hs, {"hook_event_name": "SessionEnd", "cwd": str(tmp_path)}, "claude")
    assert list((hs.data_dir / "hook-events").glob("*.tmp")) == []

    # 2. answer_log._rewrite unlinks .answers-*.tmp on atomic_replace error
    ans_dir = tmp_path / "ans_tmp"
    ans_dir.mkdir(parents=True)
    monkeypatch.setattr(answer_log, "atomic_replace", lambda _s, _d: (_ for _ in ()).throw(OSError("ans replace fail")))
    with pytest.raises(OSError, match="ans replace fail"):
        answer_log._rewrite(ans_dir, [b'{"ok":1}\n'])
    assert list(ans_dir.glob(".answers-*.tmp")) == []

    # 3. native_worker.main unlinks .started-* on os.replace error (POSIX)
    if sys.platform != "win32":
        from cairnmind.terminal import native_worker

        spec_path = tmp_path / "worker.spec.json"
        spec_path.write_text(
            json.dumps({"command": [sys.executable, "-V"], "environment": {"PATH": os.environ.get("PATH", "")},
                        "run_id": "r1", "generation": 1, "cwd": str(tmp_path)}),
            encoding="utf-8",
        )
        os.chmod(spec_path, 0o600)
        monkeypatch.setattr(sys, "argv", ["native_worker", "--spec", str(spec_path)])
        own_module(monkeypatch, native_worker, "os", replace=lambda _s, _d: (_ for _ in ()).throw(OSError("worker replace fail")))
        with pytest.raises(OSError, match="worker replace fail"):
            native_worker.main()
        assert list(tmp_path.glob(".started-*")) == []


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


@pytest.mark.asyncio
async def test_inference_queue_survives_operation_cancelled_error_and_cancels_inflight_on_shutdown() -> None:
    from cairnmind.mcp.service_workers import InferenceQueue

    q = InferenceQueue()
    worker = asyncio.create_task(q.run())
    try:
        async def _self_cancelling_op() -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await q.submit(_self_cancelling_op, priority=1)

        await asyncio.sleep(0)
        assert not worker.done()

        async def _ok_op() -> str:
            return "healthy"

        result = await asyncio.wait_for(q.submit(_ok_op, priority=1), timeout=1.0)
        assert result == "healthy"

        started = asyncio.Event()
        cancelled_child = asyncio.Event()

        async def _inflight_op() -> str:
            started.set()
            try:
                await asyncio.sleep(60)
                return "never"
            except asyncio.CancelledError:
                cancelled_child.set()
                raise

        inflight_future = asyncio.create_task(q.submit(_inflight_op, priority=1))
        await started.wait()
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert cancelled_child.is_set()
        assert inflight_future.cancelled() or inflight_future.done()
    finally:
        if not worker.done():
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker


def test_store_writer_stamp_detects_evicted_page_head_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairnmind.storage import store_writer
    from cairnmind.storage.arcade import ArcadeError
    from cairnmind.storage.storage_query import db_find_one, db_update_where
    from cairnmind.store import Store

    data_dir = tmp_path / "sw_drift"
    shared_db = tmp_path / "sw_shared.db"
    s = Settings.load(data_dir, create=True, backend="sqlite")
    store = Store(data_dir, settings=s, backend="sqlite", db_path=shared_db)
    try:
        with store.backend.transaction() as tx:
            head_before = db_find_one(tx, "journal_state", {"id": "current"})
            assert head_before is not None
            store_writer.stamp(tx, store.installation.id, store_writer._head_signature(head_before))
            with pytest.raises(ArcadeError) as exc_info:
                store_writer.stamp(tx, store.installation.id, ("stale-epoch", 0, "other", "stale-nonce"))
            assert exc_info.value.status_code == 503
            assert "ConcurrentModificationException" in exc_info.value.exception_name
    finally:
        store.close()

    other_dir = tmp_path / "sw_drift_other"
    Settings.load(other_dir, create=True, backend="sqlite")

    real_stamp = store_writer.stamp

    def _drifting_stamp(tx: Any, installation_id: str, expected_head: Any = store_writer._UNSET_HEAD) -> None:
        db_update_where(
            tx,
            "journal_state",
            set_fields={"writer": "concurrent-winner", "writer_change": "concurrent-nonce"},
            where={"id": "current"},
        )
        real_stamp(tx, installation_id, expected_head)

    monkeypatch.setattr(store_writer, "stamp", _drifting_stamp)
    with pytest.raises(store_writer.StoreNotWriter) as takeover_exc:
        store_writer.take_over_at(other_dir, backend="sqlite", db_path=shared_db)
    assert str(takeover_exc.value) == store_writer.REFUSED_TAKEOVER
