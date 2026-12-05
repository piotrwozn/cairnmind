"""Regression tests for Round 71 hardening (#857): mcp generate escaping, preset parse bounds, cross-drive relpath."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from conftest import own_module
from typer.testing import CliRunner

from cairnmind.cli import app
from cairnmind.cli_cmds import io as _io
from cairnmind.config import Settings
from cairnmind.mcp.mcp_presets import (
    CLIENT_SPECS,
    ConfigSyntaxError,
    _inspect_preset_file,
    discover_configured_presets,
    generate_preset,
)
from cairnmind.pal.private_files import ensure_private_dir
from cairnmind.store import Store

EVIL = "\x1b]0;PWN\x07\x1b[31mbad\x9b31m\u202ereversed\x1b[0m"
FORBIDDEN = ("\x1b", "\x07", "\x9b", "\u202e")


def _assert_clean_terminal(text: str) -> None:
    for seq in FORBIDDEN:
        assert seq not in text, f"Unexpected raw terminal control {seq!r} in {text!r}"


def test_mcp_generate_sanitizes_terminal_output_while_preserving_piped_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    (repo / ".vscode").mkdir(parents=True)
    c1_bidi = "\x9b31m\u202ereversed"
    (repo / ".vscode" / "mcp.json").write_text(
        f"// comment {EVIL}\n{{\n  \"servers\": {{\"other{c1_bidi}\": {{\"command\": \"node\"}}}}\n}}\n",
        encoding="utf-8",
    )

    store = Store(data_dir, backend="sqlite")
    try:
        store.add_project("demo", repo)
    finally:
        store.close()

    runner = CliRunner()
    dry_res = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--backend", "sqlite", "mcp", "generate", "--client", "vscode", "--project", "demo"],
    )
    assert dry_res.exit_code == 0, dry_res.output
    _assert_clean_terminal(dry_res.output)

    auto_res = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--backend", "sqlite", "mcp", "generate", "--auto", "--dry-run", "--project", "demo"],
    )
    assert auto_res.exit_code == 0, auto_res.output
    _assert_clean_terminal(auto_res.output)

    bidi_repo = tmp_path / "proj_\u202ebidi"
    bidi_repo.mkdir()
    with monkeypatch.context() as mp:
        mp.setattr(_io, "_stdout_is_terminal", lambda: True)
        tty_res = runner.invoke(
            app,
            [
                "--data-dir",
                str(data_dir),
                "--backend",
                "sqlite",
                "mcp",
                "generate",
                "--client",
                "generic",
                "--project",
                str(bidi_repo),
            ],
        )
        assert tty_res.exit_code == 0, tty_res.output
        _assert_clean_terminal(tty_res.output)
        assert "\\u202e" in tty_res.output

    with monkeypatch.context() as mp:
        mp.setattr(_io, "_stdout_is_terminal", lambda: False)
        pipe_res = runner.invoke(
            app,
            [
                "--data-dir",
                str(data_dir),
                "--backend",
                "sqlite",
                "mcp",
                "generate",
                "--client",
                "generic",
                "--project",
                str(bidi_repo),
            ],
        )
        assert pipe_res.exit_code == 0, pipe_res.output
        parsed = json.loads(pipe_res.stdout)
        args = parsed["mcpServers"]["cairnmind"]["args"]
        assert any("\u202e" in str(arg) for arg in args)


def test_preset_inspection_and_generation_handle_bad_utf8_and_recursion_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))

    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    (repo / ".vscode").mkdir(parents=True)
    (repo / ".codex").mkdir(parents=True)

    utf16_cfg = repo / ".vscode" / "mcp.json"
    utf16_cfg.write_bytes(b"\xff\xfe{\x00}\x00")
    deep_toml = repo / ".codex" / "config.toml"
    deep_toml.write_text("a = " + "[" * 1500 + "]" * 1500 + "\n", encoding="utf-8")

    inspected_bin = _inspect_preset_file(utf16_cfg, CLIENT_SPECS["vscode"])
    assert inspected_bin is not None and inspected_bin["configured"] is False
    inspected_deep = _inspect_preset_file(deep_toml, CLIENT_SPECS["codex"])
    assert inspected_deep is not None and inspected_deep["configured"] is False

    discovered = discover_configured_presets(project_root=repo, home=home, env=dict(os.environ))
    assert any(item["client"] == "vscode" and not item["configured"] for item in discovered)
    assert any(item["client"] == "codex" and not item["configured"] for item in discovered)

    with pytest.raises(ConfigSyntaxError):
        generate_preset("vscode", settings, repo, write=False)
    with pytest.raises(ConfigSyntaxError):
        generate_preset("codex", settings, repo, write=False)

    runner = CliRunner()
    probe_bad = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "--backend",
            "sqlite",
            "mcp",
            "test-connection",
            "--client",
            "vscode",
            "--project",
            str(repo),
        ],
    )
    assert probe_bad.exit_code != 0


def test_install_mcp_client_handles_cross_drive_relpath_valueerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(home))

    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    repo.mkdir()

    store = Store(data_dir, backend="sqlite")
    try:
        store.add_project("demo", repo)
    finally:
        store.close()

    orig_relpath = os.path.relpath

    def cross_drive_relpath(path: os.PathLike[str] | str, start: os.PathLike[str] | str = os.curdir) -> str:
        resolved = Path(path).resolve()
        root_resolved = Path(start).resolve()
        if not resolved.is_relative_to(root_resolved):
            raise ValueError("path is on mount 'C:', start on mount 'D:'")
        return orig_relpath(path, start)

    own_module(monkeypatch, "cairnmind.cli_cmds.sessions", "os.path", relpath=cross_drive_relpath)
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--backend", "sqlite", "install", "demo", "--mcp-client", "claude-desktop"],
    )
    assert res.exit_code == 0, res.output
    assert "claude_desktop_config.json" in res.output
