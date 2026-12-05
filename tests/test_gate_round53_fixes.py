"""Release-gate Round 53 regression tests (#838)."""
from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from conftest import own_module

from cairnmind.agents.api_providers import ProviderError, make_provider
from cairnmind.agents.ollama import Ollama
from cairnmind.config import Settings
from cairnmind.memory.memory_openai import ollama_reply
from cairnmind.pal import process_identity
from cairnmind.storage import engine
from cairnmind.storage.arcade import ArcadeError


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
        "id": "p-r53",
        "client": "api",
        "label": "R53",
        "provider": provider,
        "model": "m-r53",
        "base_url": "http://127.0.0.1:11434" if provider == "ollama" else "https://provider.test/v1",
    }


def test_posix_stop_engine_waits_for_process_exit_and_escalates_on_sigterm_ignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        def _spawn_trap_script(mode: str, ready_file: Path, state: Path) -> subprocess.Popen[str]:
            code = (
                "import pathlib, signal, sys, time\n"
                "done = [False]\n"
                f"mode = {mode!r}\n"
                "def on_term(signum, frame):\n"
                "    if mode == 'delay':\n"
                "        time.sleep(0.4)\n"
                "        done[0] = True\n"
                "if mode == 'delay':\n"
                "    signal.signal(signal.SIGTERM, on_term)\n"
                "else:\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"pathlib.Path({str(ready_file)!r}).write_text('ready')\n"
                "while not done[0]:\n"
                "    time.sleep(0.02)\n"
            )
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    code,
                    f"-Darcadedb.server.rootPath={state}",
                    "com.arcadedb.server.ArcadeDBServer",
                ],
                start_new_session=True,
                text=True,
            )
            deadline = time.monotonic() + 10
            while not ready_file.exists():
                if proc.poll() is not None:
                    raise AssertionError(f"helper exited early: {proc.returncode}")
                assert time.monotonic() < deadline
                time.sleep(0.01)
            return proc

        # 1. Process stops serving HTTP immediately (available=False) but takes 0.4s to flush & exit on SIGTERM
        s1 = Settings.load(tmp_path / "m1", create=True)
        state1 = s1.data_dir / "arcade"
        state1.mkdir(parents=True)
        p1 = _spawn_trap_script("delay", tmp_path / "ready1", state1)
        try:
            (state1 / "process.json").write_text(json.dumps({"pid": p1.pid}), encoding="utf-8")
            monkeypatch.setattr(engine, "engine_status", lambda _s: {"available": False})
            monkeypatch.setattr(
                process_identity,
                "command_line",
                lambda pid: [
                    sys.executable,
                    f"-Darcadedb.server.rootPath={state1}",
                    "com.arcadedb.server.ArcadeDBServer",
                ]
                if pid == p1.pid
                else None,
            )
            t0 = time.monotonic()
            res1 = engine.stop_engine(s1)
            elapsed = time.monotonic() - t0
            assert res1 == {"stopping": True}
            assert elapsed >= 0.3, f"stop_engine returned too early ({elapsed:.3f}s)"
            assert not (state1 / "process.json").exists()
            assert p1.wait(timeout=5) == 0
        finally:
            if p1.poll() is None:
                p1.kill()
                p1.wait()

        # 2. Process ignores SIGTERM -> escalates to SIGKILL and removes process.json once dead
        s2 = Settings.load(tmp_path / "m2", create=True)
        state2 = s2.data_dir / "arcade"
        state2.mkdir(parents=True)
        p2 = _spawn_trap_script("ignore", tmp_path / "ready2", state2)
        try:
            (state2 / "process.json").write_text(json.dumps({"pid": p2.pid}), encoding="utf-8")
            monkeypatch.setattr(engine, "POSIX_STOP_SECONDS", 0.3)
            monkeypatch.setattr(
                process_identity,
                "command_line",
                lambda pid: [
                    sys.executable,
                    f"-Darcadedb.server.rootPath={state2}",
                    "com.arcadedb.server.ArcadeDBServer",
                ]
                if pid == p2.pid
                else None,
            )
            res2 = engine.stop_engine(s2)
            assert res2 == {"stopping": True}
            assert not (state2 / "process.json").exists()
            assert p2.wait(timeout=5) == -signal.SIGKILL
        finally:
            if p2.poll() is None:
                p2.kill()
                p2.wait()

    # 3. If process refuses to die even after SIGKILL window, process.json stays and ArcadeError is raised
    s3 = Settings.load(tmp_path / "m3", create=True)
    state3 = s3.data_dir / "arcade"
    state3.mkdir(parents=True)
    (state3 / "process.json").write_text(json.dumps({"pid": 999999}), encoding="utf-8")
    monkeypatch.setattr(engine, "IS_WINDOWS", False)
    monkeypatch.setattr(engine, "engine_status", lambda _s: {"available": False})
    monkeypatch.setattr(engine, "POSIX_STOP_SECONDS", 0.05)
    monkeypatch.setattr(engine, "STOP_KILL_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(engine, "_posix_engine_running", lambda _pid, _birth: True)
    monkeypatch.setattr(
        process_identity,
        "command_line",
        lambda pid: [sys.executable, f"-Darcadedb.server.rootPath={state3}", "com.arcadedb.server.ArcadeDBServer"],
    )
    monkeypatch.setattr(process_identity, "start", lambda _pid, running=False: "1234.000001")
    own_module(monkeypatch, engine, "signal", SIGTERM=15, SIGKILL=9)
    own_module(monkeypatch, engine, "os", kill=lambda _pid, _sig: None)
    with pytest.raises(ArcadeError, match="did not stop"):
        engine.stop_engine(s3)
    assert (state3 / "process.json").exists()

    # 3b. Cross-platform SIGTERM -> SIGKILL escalation removes process.json once _posix_engine_running clears
    killed_signals: list[int] = []
    running = {"flag": True}
    s3b = Settings.load(tmp_path / "m3b", create=True)
    state3b = s3b.data_dir / "arcade"
    state3b.mkdir(parents=True)
    (state3b / "process.json").write_text(json.dumps({"pid": 999998}), encoding="utf-8")
    monkeypatch.setattr(engine, "POSIX_STOP_SECONDS", 0.02)
    monkeypatch.setattr(engine, "STOP_KILL_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(engine, "_posix_engine_running", lambda _pid, _birth: running["flag"])
    monkeypatch.setattr(
        process_identity,
        "command_line",
        lambda pid: [sys.executable, f"-Darcadedb.server.rootPath={state3b}", "com.arcadedb.server.ArcadeDBServer"],
    )
    monkeypatch.setattr(process_identity, "start", lambda _pid, running=False: "1234.000002")

    def _escalate_kill(_pid: int, sig: int) -> None:
        killed_signals.append(sig)
        if sig == 9:
            running["flag"] = False

    own_module(monkeypatch, engine, "os", kill=_escalate_kill)
    assert engine.stop_engine(s3b) == {"stopping": True}
    assert killed_signals == [15, 9]
    assert not (state3b / "process.json").exists()


def test_posix_stop_engine_treats_zombie_and_recycled_post_timeout_as_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. birth is None initially; after SIGTERM the process turns into a zombie (alive=True, start(running=True)=None)
    s1 = Settings.load(tmp_path / "z1", create=True)
    state1 = s1.data_dir / "arcade"
    state1.mkdir(parents=True)
    (state1 / "process.json").write_text(json.dumps({"pid": 999991}), encoding="utf-8")
    zombied = {"flag": False}
    signals: list[int] = []

    def fake_start_1(_pid: int, running: bool = False) -> str | None:
        if zombied["flag"]:
            return None if running else "1234.0001"
        return None

    def fake_kill_1(_pid: int, sig: int) -> None:
        signals.append(sig)
        if sig == 15:
            zombied["flag"] = True

    engine_argv1 = [sys.executable, f"-Darcadedb.server.rootPath={state1}", "com.arcadedb.server.ArcadeDBServer"]

    monkeypatch.setattr(engine, "IS_WINDOWS", False)
    monkeypatch.setattr(engine, "engine_status", lambda _s: {"available": False})
    monkeypatch.setattr(engine, "POSIX_STOP_SECONDS", 5.0)
    monkeypatch.setattr(process_identity, "alive", lambda _pid: True)
    monkeypatch.setattr(process_identity, "start", fake_start_1)
    monkeypatch.setattr(process_identity, "group_running", lambda _pid: not zombied["flag"])
    monkeypatch.setattr(process_identity, "command_line", lambda _pid: None if zombied["flag"] else engine_argv1)
    own_module(monkeypatch, engine, "signal", SIGTERM=15, SIGKILL=9)
    own_module(monkeypatch, engine, "os", kill=fake_kill_1)

    t0 = time.monotonic()
    assert engine.stop_engine(s1) == {"stopping": True}
    assert time.monotonic() - t0 < 1.0
    assert signals == [15]
    assert not (state1 / "process.json").exists()

    # 2. birth is known, wait times out, and process transitions to zombie/recycled right as command_line returns None
    s2 = Settings.load(tmp_path / "z2", create=True)
    state2 = s2.data_dir / "arcade"
    state2.mkdir(parents=True)
    (state2 / "process.json").write_text(json.dumps({"pid": 999992}), encoding="utf-8")
    engine_argv2 = [sys.executable, f"-Darcadedb.server.rootPath={state2}", "com.arcadedb.server.ArcadeDBServer"]
    cmd_calls = {"n": 0}
    post_cmd = {"after": False}

    def fake_start_2(_pid: int, running: bool = False) -> str | None:
        return None if post_cmd["after"] else "5678.0002"

    def fake_cmd_2(_pid: int) -> list[str] | None:
        cmd_calls["n"] += 1
        if cmd_calls["n"] == 1:
            return engine_argv2
        post_cmd["after"] = True
        return None

    monkeypatch.setattr(engine, "POSIX_STOP_SECONDS", 0.02)
    monkeypatch.setattr(process_identity, "alive", lambda _pid: True)
    monkeypatch.setattr(process_identity, "start", fake_start_2)
    monkeypatch.setattr(process_identity, "command_line", fake_cmd_2)
    own_module(monkeypatch, engine, "os", kill=lambda _pid, _sig: None)

    assert engine.stop_engine(s2) == {"stopping": True}
    assert not (state2 / "process.json").exists()


@pytest.mark.asyncio
async def test_api_providers_accept_nullable_json_fields_and_reject_invalid_types() -> None:
    chat = make_provider(_profile("openai_compatible"), "k")

    # Non-stream OpenAI-compatible response with "tool_calls": null
    r_chat = await chat._chat(
        {
            "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": "ok", "tool_calls": None}}
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        },
        None,
        None,
    )
    assert r_chat["text"] == "ok" and r_chat["tool_calls"] == []

    # Streaming OpenAI-compatible response with "tool_calls": null, "delta": null, "function": null, and "choices": null usage chunk
    r_stream = await chat._chat(
        None,
        _resp([
            _sse({"choices": [{"index": None, "delta": {"content": "hello", "tool_calls": None}}]}),
            _sse({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": None}]}}]}),
            _sse({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "search", "arguments": "{}"}}]}}]}),
            _sse({"choices": [{"index": 0, "delta": None, "finish_reason": "tool_calls"}]}),
            _sse({"choices": None, "usage": {"prompt_tokens": 5, "completion_tokens": 3}}),
        ]),
        None,
    )
    assert r_stream["text"] == "hello"
    assert len(r_stream["tool_calls"]) == 1 and r_stream["tool_calls"][0]["name"] == "search"
    assert r_stream["usage"] == {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}

    # Wrong non-null types still rejected strictly as invalid_response
    for bad_stream in (
        {"choices": ""},
        {"choices": 0},
        {"choices": False},
        {"choices": [{"index": 0, "delta": "bad"}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": "bad"}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": 0}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": "bad"}]}}]},
    ):
        with pytest.raises(ProviderError) as exc:
            await chat._chat(None, _resp([_sse(bad_stream)]), None)
        assert exc.value.code == "invalid_response"

    # Anthropic stream with "usage": null and intermediate "stop_reason": null
    anth = make_provider(_profile("anthropic"), "k")
    r_anth = await anth._anthropic(
        None,
        _resp([
            _sse({"type": "message_start", "message": {"usage": None}}),
            _sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": None}}),
            _sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}}),
            _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": None}),
            _sse({"type": "message_delta", "delta": {"stop_reason": None}, "usage": None}),
            _sse({"type": "message_stop"}),
        ]),
        None,
    )
    assert r_anth["text"] == "hi"

    # Ollama stream with "message": null, "content": null, "tool_calls": null, "index": null
    oll = make_provider(_profile("ollama"), "k")
    r_oll = await oll._ollama(
        None,
        _resp(
            [
                _ndjson({"message": {"content": None, "tool_calls": None}, "done": False}),
                _ndjson({
                    "message": {
                        "content": "ok",
                        "tool_calls": [{"index": None, "function": {"name": "search", "arguments": {"q": "a"}}}],
                    },
                    "done": False,
                }),
                _ndjson({"message": None, "done": True}),
            ],
            content_type="application/x-ndjson",
        ),
        None,
    )
    assert r_oll["text"] == "ok"
    assert len(r_oll["tool_calls"]) == 1 and r_oll["tool_calls"][0]["name"] == "search"

    for bad_oll in (
        {"message": "bad", "done": True},
        {"message": {"content": "", "tool_calls": "bad"}, "done": True},
        {"message": {"content": 5}, "done": True},
    ):
        with pytest.raises(ProviderError) as exc:
            await oll._ollama(None, _resp([_ndjson(bad_oll)], content_type="application/x-ndjson"), None)
        assert exc.value.code == "invalid_response"


@pytest.mark.asyncio
async def test_ollama_model_identity_and_memory_openai_nullable_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Ollama(Settings.load(tmp_path / "m_oll", create=True))
    try:
        async def fake_models():
            return {"models": [None, "bad", {"name": "m1", "digest": "sha256:" + "a" * 64}]}

        monkeypatch.setattr(client, "models", fake_models)
        assert await client.model_identity("m1") == "m1@sha256:" + "a" * 64
    finally:
        await client.aclose()

    parsed = ollama_reply({
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "function": {"name": None, "arguments": None}}],
            },
        }],
        "usage": None,
    })
    assert parsed["message"]["content"] == ""
    assert parsed["message"]["tool_calls"][0]["function"] == {"name": "", "arguments": {}}
