"""Regression tests for Round 70 hardening (#856): hook CWD/loop safety & CLI/probe escape sanitization."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from cairnmind.cli import app
from cairnmind.cli_cmds import cli_entry, cli_human
from cairnmind.cli_cmds import io as _io
from cairnmind.config import Settings, env_names
from cairnmind.mcp.mcp_probe import probe_mcp_stdio
from cairnmind.memory import integrations
from cairnmind.memory.importers import ImporterExecutionError, execute_converter
from cairnmind.pal.private_files import ensure_private_dir
from cairnmind.store import Store

EVIL = "\x1b]0;PWN\x07\x1b[31mbad\x9b31m\u202ereversed\x1b[0m"
FORBIDDEN = ("\x1b", "\x07", "\x9b", "\u202e")


def _assert_clean_terminal(text: str) -> None:
    for seq in FORBIDDEN:
        assert seq not in text, f"Unexpected raw terminal control {seq!r} in {text!r}"


def test_hook_handles_deleted_cwd_and_symlink_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings(data_dir=data_dir)
    for name in ("SESSION_ID", "PACKET_ID"):
        for key in env_names(name):
            monkeypatch.delenv(key, raising=False)

    def missing_cwd() -> Path:
        raise FileNotFoundError(2, "No such file or directory")

    with monkeypatch.context() as mp:
        mp.setattr(Path, "cwd", staticmethod(missing_cwd))
        res = integrations.hook(settings, {"hook_event_name": "SessionStart"}, "codex")
        assert res["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        spooled = sorted((data_dir / "hook-events").glob("*.json"))
        assert len(spooled) == 1
        assert json.loads(spooled[0].read_text(encoding="utf-8"))["cwd"] == ""

    # Symlink loop RuntimeError in _transcript_watermark is recorded instead of crashing hook().
    orig_resolve = Path.resolve

    def sim_loop(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "loop.jsonl":
            raise RuntimeError("Symlink loop")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", sim_loop)
        integrations.hook(
            settings,
            {"hook_event_name": "Stop", "cwd": str(tmp_path), "transcript_path": str(tmp_path / "loop.jsonl")},
            "codex",
        )
    spooled_all = sorted((data_dir / "hook-events").glob("*.json"))
    assert any(
        json.loads(p.read_text(encoding="utf-8")).get("transcript_watermark_error") == "RuntimeError"
        for p in spooled_all
    )

    # _hook_startup_context fails closed to pending() when CWD is deleted even on ready packet.
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", "sess-1")
    monkeypatch.setenv("CAIRNMIND_PACKET_ID", "pkt-1")
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={
                "status": "ready",
                "session_id": "sess-1",
                "packet": {"id": "pkt-1", "session_id": "sess-1", "worktree": str(tmp_path)},
            },
        )
    )
    orig_client = httpx.Client

    def fake_client(*_args: object, **_kwargs: object) -> httpx.Client:
        return orig_client(transport=transport)

    with monkeypatch.context() as mp:
        mp.setattr(httpx, "Client", fake_client)
        mp.setattr(Path, "cwd", staticmethod(missing_cwd))
        ctx_res = integrations._hook_startup_context(settings, {"hook_event_name": "SessionStart"})
        assert "current working directory could not be determined" in ctx_res["hookSpecificOutput"]["additionalContext"]

    if sys.platform != "win32":
        orig_cwd = os.getcwd()
        vanished = tmp_path / "vanished_hook_cwd"
        vanished.mkdir()
        try:
            os.chdir(vanished)
            vanished.rmdir()
            posix_res = integrations.hook(settings, {"hook_event_name": "SessionStart"}, "codex")
            assert posix_res["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        finally:
            os.chdir(orig_cwd)


def test_cli_stderr_importer_probe_and_commands_sanitize_terminal_escapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli_human.strip_ansi("\x1b[31mBlocked\x1b[0m") == "Blocked"

    for no_color in (False, True):
        with monkeypatch.context() as mp:
            if no_color:
                mp.setenv("NO_COLOR", "1")
            else:
                mp.delenv("NO_COLOR", raising=False)
            formatted = _io._format_cli_stderr("Cairnmind: ", EVIL)
            _assert_clean_terminal(formatted)

    # Importer execution failure sanitizes raw stderr & entry name.
    bad_script = tmp_path / "bad_imp.py"
    bad_script.write_text(
        f"import sys; sys.stderr.write({EVIL!r}); sys.exit(3)\n",
        encoding="utf-8",
    )
    with pytest.raises(ImporterExecutionError) as exc_info:
        execute_converter(
            {"name": EVIL, "argv": [sys.executable, str(bad_script)], "timeout_seconds": 5, "output_limit_bytes": 1024},
            bad_script,
        )
    _assert_clean_terminal(str(exc_info.value))

    # probe_mcp_stdio sanitizes child stderr preview and error output.
    probe_res = probe_mcp_stdio(
        sys.executable,
        ["-c", f"import sys; sys.stderr.write({EVIL!r}); sys.exit(2)"],
        timeout=5.0,
    )
    assert not probe_res["ok"]
    _assert_clean_terminal(probe_res["stderr_preview"])
    _assert_clean_terminal(probe_res["error"] or "")

    # CLI commands: memory decisions, scan error, and models pull.
    data_dir = tmp_path / "cli_data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "proj_repo"
    repo.mkdir()
    store = Store(settings.data_dir, backend="sqlite")
    try:
        store.add_project(f"proj-{EVIL}", repo)
    finally:
        store.close()

    runner = CliRunner()
    dec_res = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--backend", "sqlite", "memory", "decisions", f"proj-{EVIL}"],
    )
    assert dec_res.exit_code == 0, dec_res.output
    _assert_clean_terminal(dec_res.output)

    with monkeypatch.context() as mp:
        mp.setattr("cairnmind.memory.scan.scan_diff", lambda *_a, **_k: (_ for _ in ()).throw(ValueError(EVIL)))
        scan_res = runner.invoke(
            app,
            ["--data-dir", str(data_dir), "--backend", "sqlite", "scan", f"proj-{EVIL}", "--diff", "HEAD"],
        )
        assert scan_res.exit_code == 2
        _assert_clean_terminal(scan_res.output)

    class _StreamResp:
        def __init__(self, lines: list[str]) -> None:
            self._lines = lines

        def __enter__(self) -> _StreamResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        def iter_lines(self) -> Any:
            return iter(self._lines)

    class _FakePullClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _FakePullClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def stream(self, *_args: object, **_kwargs: object) -> _StreamResp:
            return _StreamResp([json.dumps({"status": EVIL}), json.dumps({"error": EVIL})])

    with monkeypatch.context() as mp:
        mp.setenv("NO_COLOR", "1")
        mp.setenv("TERM", "dumb")
        mp.delenv("FORCE_COLOR", raising=False)
        mp.setattr("cairnmind.memory.memory_models.local_server", lambda _s: None)
        mp.setattr(httpx, "Client", _FakePullClient)
        pull_res = runner.invoke(
            app,
            ["--data-dir", str(data_dir), "--backend", "sqlite", "models", "pull"],
        )
        assert pull_res.exit_code != 0
        _assert_clean_terminal(pull_res.output)

    # Fast-path cli_entry._run_hook also sanitizes hook errors on stderr.
    err_buf = io.StringIO()
    with monkeypatch.context() as mp:
        mp.setattr(sys, "stdin", io.StringIO("{}"))
        mp.setattr(sys, "stderr", err_buf)
        cli_entry.entrypoint(["--data-dir", str(data_dir), "hook", "--client", EVIL])
    assert "Cairnmind hook:" in err_buf.getvalue()
    _assert_clean_terminal(err_buf.getvalue())
