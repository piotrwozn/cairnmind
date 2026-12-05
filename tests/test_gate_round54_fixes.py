"""Release-gate Round 54 regression tests (#839)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import own_module

from cairnmind.agents import client_runtime
from cairnmind.agents.api_providers import ProviderError, make_provider
from cairnmind.cli_cmds import upgrade_mark
from cairnmind.config import Settings
from cairnmind.pal import process_identity
from cairnmind.storage import engine
from cairnmind.storage.arcade import ArcadeError
from cairnmind.terminal import terminal_preview, workspace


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


def _ndjson(obj: dict) -> bytes:
    return (json.dumps(obj) + "\n").encode("utf-8")


def _profile(provider: str) -> dict:
    return {
        "id": "p-r54",
        "client": "api",
        "label": "R54",
        "provider": provider,
        "model": "m-r54",
        "base_url": "http://127.0.0.1:11434" if provider == "ollama" else "https://provider.test/v1",
    }


def test_engine_native_pid_and_stop_engine_treat_posix_zombie_as_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = Settings.load(tmp_path / "eng", create=True)
    state = s.data_dir / "arcade"
    state.mkdir(parents=True)
    process_file = state / "process.json"
    process_file.write_text(json.dumps({"pid": 999991}), encoding="utf-8")

    monkeypatch.setattr(engine, "IS_WINDOWS", False)
    monkeypatch.setattr(engine, "engine_status", lambda _s: {"available": False})
    monkeypatch.setattr(process_identity, "command_line", lambda _pid: None)
    monkeypatch.setattr(process_identity, "alive", lambda _pid: True)
    monkeypatch.setattr(
        process_identity,
        "group_running",
        lambda _pid: (_ for _ in ()).throw(AssertionError("group_running must not be called")),
    )
    monkeypatch.setattr(
        process_identity,
        "start",
        lambda _pid, running=False: None if running else "1234.0001",
    )

    assert engine.native_engine_pid(s) is None
    assert engine.stop_engine(s) == {"stopping": True}
    assert not process_file.exists()

    # Non-zombie live unreadable process must still fail closed.
    process_file.write_text(json.dumps({"pid": 999991}), encoding="utf-8")
    monkeypatch.setattr(process_identity, "start", lambda _pid, running=False: "1234.0001")
    with pytest.raises(ArcadeError):
        engine.native_engine_pid(s)
    with pytest.raises(ArcadeError):
        engine.stop_engine(s)


def test_upgrade_mark_and_workspace_supervisor_treat_posix_zombie_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mark = tmp_path / "index-build-in-progress"
    mark.write_bytes(b"999993\n1234.0001\n")

    own_module(monkeypatch, upgrade_mark, "sys", platform="linux")
    monkeypatch.setattr(process_identity, "alive", lambda _pid: True)
    monkeypatch.setattr(process_identity, "command_line", lambda _pid: None)
    monkeypatch.setattr(process_identity, "executable", lambda _pid: None)
    monkeypatch.setattr(
        process_identity,
        "start",
        lambda _pid, running=False: None if running else "1234.0001",
    )

    assert upgrade_mark.mark_state(mark, lambda _args: True, lambda _exe: True) == ("stale", 999993)

    # Non-zombie unreadable process must still classify as running.
    monkeypatch.setattr(process_identity, "start", lambda _pid, running=False: "1234.0001")
    assert upgrade_mark.mark_state(mark, lambda _args: True, lambda _exe: True) == ("running", 999993)

    # WorkspaceManager._supervisor_info must require running=True so zombies are not treated as alive.
    settings = Settings.load(tmp_path / "ws", create=True)
    ws = workspace.WorkspaceManager(settings)
    ws.directory.mkdir(parents=True, exist_ok=True)
    (ws.directory / "supervisor.json").write_text(
        json.dumps({"workspace_id": ws.workspace_id, "pid": 999994, "birth": "5678.0001"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        workspace,
        "process_start",
        lambda _pid, running=False: None if running else "5678.0001",
    )
    assert ws._supervisor_info() is None

    monkeypatch.setattr(workspace, "process_start", lambda _pid, running=False: "5678.0001")
    info = ws._supervisor_info()
    assert isinstance(info, dict) and info["pid"] == 999994


def test_channel_init_and_close_cleanup_fds_and_process_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    opened_pairs: list[tuple[int, int]] = []

    def _pipe_pair() -> tuple[int, int]:
        r_fd, w_fd = os.pipe()
        opened_pairs.append((r_fd, w_fd))
        return w_fd, r_fd

    def _assert_all_closed() -> None:
        for a, b in opened_pairs:
            with pytest.raises(OSError):
                os.fstat(a)
            with pytest.raises(OSError):
                os.fstat(b)

    class _Loop:
        def __init__(self, *, fail_add: bool = False, fail_remove: bool = False) -> None:
            self.fail_add = fail_add
            self.fail_remove = fail_remove
            self.removed: list[int] = []

        def add_reader(self, _fd: int, _cb) -> None:
            if self.fail_add:
                raise RuntimeError("add_reader boom")

        def remove_reader(self, fd: int) -> None:
            self.removed.append(fd)
            if self.fail_remove:
                raise OSError("remove_reader boom")

    class _DummyProc:
        def __init__(self, *, wait_timeout: bool = False) -> None:
            self.wait_timeout = wait_timeout
            self.terminated = 0
            self.killed = 0
            self.waits = 0

        def poll(self):
            return None

        def terminate(self) -> None:
            self.terminated += 1

        def kill(self) -> None:
            self.killed += 1

        def wait(self, timeout=None) -> int:
            self.waits += 1
            if self.wait_timeout and self.killed == 0:
                raise subprocess.TimeoutExpired("dummy", timeout or 3)
            return 0

    own_module(monkeypatch, client_runtime, "sys", platform="linux")
    monkeypatch.setattr(client_runtime, "termios", SimpleNamespace(TIOCSWINSZ=0))
    own_module(
        monkeypatch,
        client_runtime,
        "os",
        openpty=_pipe_pair,
        ttyname=lambda _fd: "/dev/ttys999",
        set_blocking=lambda _fd, _b: None,
    )

    runtime = SimpleNamespace(binary="tmux", socket="/tmp/s.sock", _tmux=lambda *a, **kw: None)
    row = {"tmux_session": "cm-test"}

    # 1. ioctl failure before Popen closes both master and slave
    loop1 = _Loop()
    own_module(monkeypatch, client_runtime, "asyncio", get_running_loop=lambda: loop1)
    monkeypatch.setattr(
        client_runtime,
        "fcntl",
        SimpleNamespace(ioctl=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("ioctl failed"))),
    )
    with pytest.raises(OSError, match="ioctl failed"):
        client_runtime._Channel(runtime, row)
    _assert_all_closed()

    # 2. Popen failure closes both master and slave
    monkeypatch.setattr(client_runtime, "fcntl", SimpleNamespace(ioctl=lambda *_a, **_kw: None))
    own_module(
        monkeypatch,
        client_runtime,
        "subprocess",
        Popen=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("popen failed")),
    )
    with pytest.raises(OSError, match="popen failed"):
        client_runtime._Channel(runtime, row)
    _assert_all_closed()

    # 3. add_reader failure after Popen closes master+slave AND terminates/waits process
    proc3 = _DummyProc(wait_timeout=True)
    loop3 = _Loop(fail_add=True)
    own_module(monkeypatch, client_runtime, "asyncio", get_running_loop=lambda: loop3)
    own_module(monkeypatch, client_runtime, "subprocess", Popen=lambda *_a, **_kw: proc3)
    with pytest.raises(RuntimeError, match="add_reader boom"):
        client_runtime._Channel(runtime, row)
    _assert_all_closed()
    assert proc3.terminated == 1 and proc3.killed == 1 and proc3.waits == 2

    # 4. close() still closes master fd and stops process when remove_reader & _tmux raise
    proc4 = _DummyProc()
    loop4 = _Loop(fail_remove=True)
    runtime4 = SimpleNamespace(
        binary="tmux",
        socket="/tmp/s.sock",
        _tmux=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("tmux dead")),
    )
    own_module(monkeypatch, client_runtime, "asyncio", get_running_loop=lambda: loop4)
    own_module(monkeypatch, client_runtime, "subprocess", Popen=lambda *_a, **_kw: proc4)
    ch = client_runtime._Channel(runtime4, row)
    asyncio.run(ch.close())
    _assert_all_closed()
    assert proc4.terminated == 1 and proc4.waits == 1


def test_preview_terminal_init_and_close_cleanup_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    opened_pairs: list[tuple[int, int]] = []

    def _pipe_pair() -> tuple[int, int]:
        r_fd, w_fd = os.pipe()
        opened_pairs.append((r_fd, w_fd))
        return w_fd, r_fd

    def _assert_all_closed() -> None:
        for a, b in opened_pairs:
            with pytest.raises(OSError):
                os.fstat(a)
            with pytest.raises(OSError):
                os.fstat(b)

    class _DummyProc:
        def __init__(self, *, fail_wait: bool = False) -> None:
            self.fail_wait = fail_wait
            self.terminated = 0
            self.killed = 0

        def poll(self):
            return None

        def terminate(self) -> None:
            self.terminated += 1

        def kill(self) -> None:
            self.killed += 1

        def wait(self, timeout=None) -> int:
            if self.fail_wait:
                raise OSError("wait failed")
            return 0

    own_module(monkeypatch, terminal_preview, "sys", platform="linux")
    monkeypatch.setattr(terminal_preview, "fcntl", SimpleNamespace(ioctl=lambda *_a, **_kw: None))
    monkeypatch.setattr(terminal_preview, "termios", SimpleNamespace(TIOCSWINSZ=0))
    own_module(
        monkeypatch,
        terminal_preview,
        "os",
        openpty=_pipe_pair,
        set_blocking=lambda _fd, _b: None,
    )
    manager = SimpleNamespace(binary="tmux", socket=Path("/tmp/p.sock"))

    # 1. Popen failure closes master and slave
    own_module(
        monkeypatch,
        terminal_preview,
        "subprocess",
        Popen=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("popen failed")),
    )
    with pytest.raises(OSError, match="popen failed"):
        terminal_preview.PreviewTerminal(manager)
    _assert_all_closed()

    # 2. Thread start failure stops process and closes master and slave
    proc2 = _DummyProc()
    own_module(monkeypatch, terminal_preview, "subprocess", Popen=lambda *_a, **_kw: proc2)

    class _FailThread:
        def __init__(self, **_kw) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("thread boom")

    own_module(monkeypatch, terminal_preview, "threading", Thread=_FailThread)
    with pytest.raises(RuntimeError, match="thread boom"):
        terminal_preview.PreviewTerminal(manager)
    _assert_all_closed()
    assert proc2.terminated == 1

    # 2b. Even if _stop_preview_process raises during __init__ rollback, FDs still close
    proc2b = _DummyProc(fail_wait=True)
    own_module(monkeypatch, terminal_preview, "subprocess", Popen=lambda *_a, **_kw: proc2b)
    with pytest.raises(OSError, match="wait failed"):
        terminal_preview.PreviewTerminal(manager)
    _assert_all_closed()
    assert proc2b.terminated == 1

    # 3. close() still sets stopped, joins thread, and closes FDs even if wait raises
    proc3 = _DummyProc(fail_wait=True)
    joined = {"n": 0}

    class _OkThread:
        def __init__(self, **_kw) -> None:
            pass

        def start(self) -> None:
            pass

        def join(self, _timeout=None) -> None:
            joined["n"] += 1

    own_module(monkeypatch, terminal_preview, "subprocess", Popen=lambda *_a, **_kw: proc3)
    own_module(monkeypatch, terminal_preview, "threading", Thread=_OkThread)
    pt = terminal_preview.PreviewTerminal(manager)
    with pytest.raises(OSError, match="wait failed"):
        pt.close()
    assert pt.stopped.is_set() and joined["n"] == 1
    _assert_all_closed()


@pytest.mark.asyncio
async def test_api_providers_allow_falsy_error_fields_in_chat_sse_and_ollama() -> None:
    chat = make_provider(_profile("openai_compatible"), "k")
    r_chat = await chat._chat(
        None,
        _resp([
            _sse({"error": None, "choices": [{"index": 0, "delta": {"content": "ok"}}]}),
            _sse({"error": False, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
            _sse({"error": "", "choices": None, "usage": {"prompt_tokens": 2, "completion_tokens": 1}}),
        ]),
        None,
    )
    assert r_chat["text"] == "ok"
    assert r_chat["usage"] == {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3}

    with pytest.raises(ProviderError) as exc_chat:
        await chat._chat(
            None,
            _resp([_sse({"error": {"message": "rejected"}})]),
            None,
        )
    assert exc_chat.value.code == "provider_error"

    ol = make_provider(_profile("ollama"), "k")
    r_ol_plain = await ol._ollama(
        {"error": None, "message": {"role": "assistant", "content": "hi"}, "done": True},
        None,
        None,
    )
    assert r_ol_plain["text"] == "hi" and r_ol_plain["tool_calls"] == []

    r_ol_stream = await ol._ollama(
        None,
        _resp(
            [
                _ndjson({"error": None, "message": {"role": "assistant", "content": "stream"}, "done": False}),
                _ndjson({"error": "", "done": True, "done_reason": "stop"}),
            ],
            content_type="application/x-ndjson",
        ),
        None,
    )
    assert r_ol_stream["text"] == "stream" and r_ol_stream["tool_calls"] == []

    with pytest.raises(ProviderError) as exc_ol:
        await ol._ollama({"error": "upstream down"}, None, None)
    assert exc_ol.value.code == "provider_error"


def test_win32_processes_never_classify_as_posix_zombie(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_identity, "alive", lambda _pid: True)
    monkeypatch.setattr(
        process_identity,
        "start",
        lambda _pid, running=False: None if running else "1234.0001",
    )
    monkeypatch.setattr(engine, "IS_WINDOWS", True)
    monkeypatch.setattr(upgrade_mark.sys, "platform", "win32")

    assert engine._is_posix_zombie(999991) is False
    assert upgrade_mark._mark_process_alive(999991) is True
