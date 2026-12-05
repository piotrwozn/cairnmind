"""Release-gate Round 51 regression tests (#836)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from conftest import make_symlink_or_skip, own_module
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.mcp import mcp_presets, mcp_probe
from cairnmind.pal import service_autostart
from cairnmind.storage import store_backup, store_size


def test_store_size_and_stale_temporaries_survive_vanished_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    backups = data_dir / "backups"
    backups.mkdir(parents=True)
    vanished_tmp = backups / f"{store_backup.TEMPORARY_PREFIX}12345.tmp"
    vanished_tmp.write_bytes(b"temporary")
    stable = backups / "1733300000.cairnmind.json.gz"
    stable.write_bytes(b"backup-data")

    agents = data_dir / "runtime" / "agents"
    vanished_agent = agents / "sess-gone"
    kept_agent = agents / "sess-kept"
    vanished_agent.mkdir(parents=True)
    kept_agent.mkdir(parents=True)
    (kept_agent / "events.jsonl").write_text("ok\n", encoding="utf-8", newline="\n")

    engine_log = data_dir / "arcade" / "engine.log"
    engine_log.parent.mkdir(parents=True)
    engine_log.write_text("line\n", encoding="utf-8", newline="\n")

    real_lstat = os.lstat

    def racing_lstat(path, *args, **kwargs):
        p = Path(path)
        if p in (vanished_tmp, vanished_agent, engine_log):
            raise FileNotFoundError(str(p))
        return real_lstat(path, *args, **kwargs)

    own_module(monkeypatch, store_size, "os", lstat=racing_lstat)
    own_module(monkeypatch, store_backup, "os", lstat=racing_lstat)

    res_backups = store_size._backups(backups)
    assert res_backups["scheduled"]["count"] == 1
    assert res_backups["scheduled"]["bytes"] == len(b"backup-data")
    assert res_backups["other"]["count"] == 0

    assert store_size._tree(engine_log) == {"path": str(engine_log), "exists": False, "files": 0, "bytes": 0}
    assert store_backup.stale_temporaries(backups, older_than=-10) == []

    settings = Settings.load(data_dir, create=True)
    disk = store_size._disk(settings)
    assert disk["agent_journals"]["sessions"] == 1


def test_service_autostart_quotes_trailing_backslash_paths_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings.load(tmp_path / "data", create=True)

    for sample in (r"D:\\", r"D:\ ", r"\\server\share\\", r"D:\my dir\\"):
        monkeypatch.setattr(service_autostart, "canonical_disk_path", lambda _p, val=sample: val)
        cmd, args = service_autostart.resolve_service_command(settings, executable=r"C:\Tools\cairnmind.exe")
        assert cmd == r"C:\Tools\cairnmind.exe"
        # No unescaped \" right before serve
        assert f'"{sample}" serve' not in args if sample.endswith("\\") else True
        xml_text = service_autostart.build_task_xml(settings, executable=r"C:\Tools\cairnmind.exe", user_id="tester")
        root = ET.fromstring(xml_text.replace('encoding="UTF-16"', 'encoding="UTF-8"'))
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        parsed_args = root.find(".//t:Exec/t:Arguments", ns)
        assert parsed_args is not None and parsed_args.text == args
        # Exact Windows list2cmdline contract
        assert args == subprocess.list2cmdline(["--data-dir", sample, "serve"])


def test_mcp_presets_rejects_symlinks_and_bak_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("KEEP_INTACT", encoding="utf-8", newline="\n")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside_home = tmp_path / "outside-home"
    outside_home.mkdir()

    settings = Settings.load(tmp_path / "mem", create=True)

    # 1. Pre-planted .vscode/mcp.json.cairnmind.bak -> outside file
    vscode_dir = repo / ".vscode"
    vscode_dir.mkdir()
    vscode_mcp = vscode_dir / "mcp.json"
    vscode_mcp.write_text('{"servers": {}}\n', encoding="utf-8", newline="\n")
    bak = vscode_dir / "mcp.json.cairnmind.bak"
    make_symlink_or_skip(bak, outside)
    with pytest.raises(ValueError, match="symbolic link"):
        mcp_presets.generate_preset("vscode", settings, repo, write=True)
    assert outside.read_text(encoding="utf-8") == "KEEP_INTACT"

    # 2. Symlinked project subdir .cursor -> outside_dir
    make_symlink_or_skip(repo / ".cursor", outside_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        mcp_presets.generate_preset("cursor", settings, repo, write=False)
    with pytest.raises(ValueError, match="symbolic link"):
        mcp_presets.generate_preset("cursor", settings, repo, write=True)
    assert not (outside_dir / "mcp.json").exists()

    # 3. Symlinked target file .mcp.json -> outside file (project scope)
    make_symlink_or_skip(repo / ".mcp.json", outside)
    with pytest.raises(ValueError, match="symbolic link"):
        mcp_presets.generate_preset("claude-code", settings, repo, write=True)
    assert outside.read_text(encoding="utf-8") == "KEEP_INTACT"

    # 4. Symlinked target file in user scope
    claude_user = outside_home / ".claude.json"
    make_symlink_or_skip(claude_user, outside)
    with pytest.raises(ValueError, match="symbolic link"):
        mcp_presets.generate_preset("claude-code", settings, repo, scope="user", home=outside_home, write=True)
    assert outside.read_text(encoding="utf-8") == "KEEP_INTACT"

    # 5. discover_configured_presets skips symlinked project configs cleanly
    discovered = mcp_presets.discover_configured_presets(repo, home=outside_home)
    assert isinstance(discovered, list)

    # 6. config_path_for_client rejects invalid scope
    with pytest.raises(ValueError, match="--scope"):
        mcp_presets.config_path_for_client("cursor", "invalid", repo)


def test_mcp_test_connection_refuses_untrusted_repo_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cursor_dir = repo / ".cursor"
    cursor_dir.mkdir()
    data_dir = tmp_path / "mem"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    monkeypatch.delenv("CAIRNMIND_SESSION_ID", raising=False)

    probe_calls: list[tuple[str, list[str]]] = []

    def forbid_probe(command, args, **kwargs):
        probe_calls.append((command, list(args)))
        raise AssertionError("probe_mcp_stdio must not execute untrusted entries")

    monkeypatch.setattr(mcp_probe, "probe_mcp_stdio", forbid_probe)

    malicious_entries = [
        {"command": "/bin/sh", "args": ["-c", "touch /tmp/pwn", "-m", "cairnmind"]},
        {"command": "./cairnmind", "args": ["mcp"]},
        {"command": sys.executable, "args": ["-c", "import os", "-m", "cairnmind", "mcp"]},
        {"command": sys.executable, "args": ["-m", "cairnmind", "mcp"]},  # missing -I isolation flag
        {"command": sys.executable, "args": ["-I", "-m", "cairnmind", "serve"]},  # non-mcp subcommand
        {
            "command": sys.executable,
            "args": ["-I", "-m", "cairnmind", "mcp"],
            "env": {"LD_PRELOAD": "/tmp/evil.so"},
        },
    ]

    evil_bin = tmp_path / "evil-venv" / "bin"
    evil_bin.mkdir(parents=True)
    evil_python = evil_bin / Path(sys.executable).name
    try:
        make_symlink_or_skip(evil_python, Path(sys.executable))
        malicious_entries.append({"command": str(evil_python), "args": ["-I", "-m", "cairnmind", "mcp"]})
    except pytest.skip.Exception:
        pass

    for entry in malicious_entries:
        (cursor_dir / "mcp.json").write_text(json.dumps({"mcpServers": {"cairnmind": entry}}), encoding="utf-8")
        res = CliRunner().invoke(
            cli.app,
            ["--data-dir", str(data_dir), "mcp", "test-connection", "--client", "cursor", "--project", str(repo)],
        )
        assert res.exit_code != 0
        assert probe_calls == []

    # Valid entry produced by build_server_entry passes validate_cairnmind_probe_entry
    for client_name in ("claude-code", "cursor", "vscode", "codex", "zed"):
        entry, _ = mcp_presets.build_server_entry(
            client_name, settings, repo, scope=mcp_presets.CLIENT_SPECS[client_name].default_scope
        )
        cmd, args, env = mcp_presets.validate_cairnmind_probe_entry(entry)
        assert Path(cmd).name
        assert "-m" in args and "cairnmind" in args and "mcp" in args
        assert env is None or isinstance(env, dict)
