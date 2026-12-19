"""Tests for `cairnmind doctor` pre-flight integration (Pulse, MCP presets, --check-mcp, host/mount checks)."""
from __future__ import annotations

import json
import sys
import time
from pathlib import PurePosixPath
from types import SimpleNamespace

from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.cli_cmds import doctor_attention, doctor_preflight
from cairnmind.config import MCP_PROBE_MAX_TIMEOUT, MCP_PROBE_TIMEOUT, Settings
from cairnmind.mcp import mcp_presets
from cairnmind.memory import integrations
from cairnmind.pal import process_identity

runner = CliRunner()


def test_doctor_json_and_summary_include_preflight_and_check_mcp(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.chdir(repo)

    data_dir = tmp_path / "memory"
    settings = Settings.load(data_dir, create=True)

    # Write a project Cursor preset so doctor discovers it.
    mcp_presets.generate_preset("cursor", settings, repo, scope="project", write=True, home=home)

    # Stub doctor's heavy probes so this runs in the fast tier without ArcadeDB/Ollama.
    monkeypatch.setattr(integrations, "doctor", lambda s: {
        "python": "3.12.3",
        "python_executable": "/usr/bin/python3",
        "openssl": "OpenSSL 3.0",
        "platform": "Linux",
        "wsl": False,
        "data_dir": str(s.data_dir),
        "clients": {"codex": {"installed": False, "verified_resume": False, "checks": {}, "notes": []},
                    "claude": {"installed": False, "verified_resume": False, "checks": {}, "notes": []}},
        "ollama": {"available": False, "url": s.ollama_url},
        "service": {"available": False},
        "arcadedb": {"available": True, "database_available": True, "version_matches": True, "url": s.arcade_url},
        "java": {"on_path": True, "compatible": True, "major": 21},
        "tmux": {"available": False},
        "memory_models": {},
    })
    monkeypatch.setattr("cairnmind.agents.knowledge_mode.doctor_fields", lambda s: {"knowledge_agent": "disabled (deterministic-only mode)"})
    monkeypatch.setattr("cairnmind.storage.store_writer.inspect", lambda s: {"role": "writer"})
    monkeypatch.setattr(cli, "service_alive", lambda s: False)
    monkeypatch.setattr(cli, "store_for_read", lambda s: (_ for _ in ()).throw(RuntimeError("no engine in fast test")))

    real_probe = doctor_preflight.probe_mcp_stdio  # the real child imports the whole package: the 5 s cap is for a person
    monkeypatch.setattr(doctor_preflight, "probe_mcp_stdio", lambda *a, **k: real_probe(*a, **{**k, "timeout": 60.0}))
    res = runner.invoke(cli.app, ["--data-dir", str(data_dir), "doctor", "--check-mcp", "--json"])
    assert res.exit_code == 0, res.output
    report = json.loads(res.stdout)

    assert "pulse" in report
    assert any(p["client"] == "cursor" and p["configured"] for p in report["mcp_presets"])
    assert report["mcp_handshake"]["ok"] is True
    assert report["mcp_handshake"]["stdout_clean"] is True
    assert report["security_guards"]["read_before_write_ack"] is True
    assert report["storage_preflight"]["writable"] is True

    lines = doctor_attention.summary(report)
    rendered = "\n".join(lines)
    assert "Pre-flight:" in rendered
    assert "MCP Clients:" in rendered and "cursor" in rendered
    assert "MCP Handshake: OK" in rendered
    assert "Security Guards: Read-before-write ACK ON" in rendered


def test_doctor_check_mcp_exits_1_when_handshake_fails(tmp_path, monkeypatch):
    data_dir = tmp_path / "memory"
    Settings.load(data_dir, create=True)
    monkeypatch.setattr(integrations, "doctor", lambda s: {
        "python": "3.12.3", "data_dir": str(s.data_dir), "clients": {}, "ollama": {"available": False},
        "service": {"available": False},
        "arcadedb": {"available": True, "database_available": True, "version_matches": True, "url": s.arcade_url},
        "java": {"on_path": True, "compatible": True, "major": 21}, "tmux": {}, "memory_models": {},
    })
    monkeypatch.setattr("cairnmind.agents.knowledge_mode.doctor_fields", lambda s: {"knowledge_agent": "disabled (deterministic-only mode)"})
    monkeypatch.setattr("cairnmind.storage.store_writer.inspect", lambda s: {"role": "writer"})
    monkeypatch.setattr(cli, "service_alive", lambda s: False)
    monkeypatch.setattr(cli, "store_for_read", lambda s: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(
        doctor_preflight,
        "doctor_mcp_handshake",
        lambda s, project_root=None, timeout=15.0: {
            "ok": False, "latency_ms": 5000, "stdout_clean": False, "error": "Dirty stdout: banner"
        },
    )

    res = runner.invoke(cli.app, ["--data-dir", str(data_dir), "doctor", "--check-mcp", "--json"])
    assert res.exit_code == 1
    report = json.loads(res.stdout)
    assert report["mcp_handshake"]["ok"] is False
    assert any("MCP Handshake failed" in line for line in doctor_attention.required_missing(report))


def test_storage_preflight_warns_on_wsl_mnt_network_fs_and_uid_mismatch(tmp_path, monkeypatch):
    wsl_path = PurePosixPath("/mnt/c/Users/alice/cairnmind-data")
    fake_data = SimpleNamespace(expanduser=lambda: SimpleNamespace(resolve=lambda: wsl_path))
    settings = SimpleNamespace(data_dir=fake_data)
    monkeypatch.setattr(doctor_preflight.platform_hints, "is_wsl", lambda: True)
    monkeypatch.setattr(doctor_preflight, "_check_writable", lambda p: (True, False, "UID mismatch warning"))
    monkeypatch.setattr(doctor_preflight, "_mount_fs_type", lambda p: "nfs4")

    report = doctor_preflight.storage_preflight(settings, project_root=tmp_path)
    assert report["writable"] is False
    assert report["uid_mismatch"] is True
    assert report["wsl_windows_mount"] is True
    assert report["network_fs"] == "nfs4"
    assert any("/mnt/" in w for w in report["warnings"])
    assert any("not writable" in w for w in report["warnings"])
    assert any("UID mismatch" in w for w in report["warnings"])


def test_doctor_attention_renders_pulse_status_and_marks_broken_as_missing():
    base = {
        "data_dir": "/tmp/cm",
        "environment_notes": [],
        "environment_blockers": [],
        "store_writer": {"role": "writer"},
        "arcadedb": {"available": True, "database_available": True, "version_matches": True, "url": "http://127.0.0.1:2480"},
        "pulse": {"status": "healthy", "drift_files": [], "stale_test_tasks": [], "degraded_entities": []},
        "security_guards": {"read_before_write_ack": True, "snapshot_profile": "team"},
    }
    assert doctor_attention.required_missing(base) == []
    text = "\n".join(doctor_attention.summary(base))
    assert "Memory Pulse: HEALTHY (0 drift, 0 stale tests, 0 degraded)" in text
    assert "snapshot profile=team" in text

    broken = {**base, "pulse": {"status": "broken", "integrity_errors": ["Blocked migration lock present"]}}
    missing = doctor_attention.required_missing(broken)
    assert any("Memory Pulse: BROKEN" in line for line in missing)


def _stand_in_mcp(tmp_path, monkeypatch, *, delay):
    """A stdio server that answers `initialize` after `delay` seconds (never, when delay is None); it writes its pid."""
    script = tmp_path / "slow_mcp.py"
    script.write_text(
        "import json, os, sys, time\n"
        f"open({str(tmp_path / 'child.pid')!r}, 'w').write(str(os.getpid()))\n"
        f"delay = {delay!r}\n"
        "tools = ['ask', 'remember', 'checkpoint', 'save_plan', 'next_task', 'resume_context', 'ack_resume', 'check_status']\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('id') == 1:\n"
        "        time.sleep(delay if delay is not None else 3600)\n"
        "        result = {'protocolVersion': '2024-11-05', 'serverInfo': {'name': 'stand-in'}}\n"
        "    elif msg.get('id') == 2:\n"
        "        result = {'tools': [{'name': t} for t in tools]}\n"
        "    else:\n"
        "        continue\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(doctor_preflight, "build_server_entry",
                        lambda *a, **k: ({"command": sys.executable, "args": [str(script)], "env": None}, None))
    return Settings.load(tmp_path / "memory", create=True)


def test_doctor_check_mcp_waits_for_a_server_that_answers_after_six_seconds(tmp_path, monkeypatch):
    settings = _stand_in_mcp(tmp_path, monkeypatch, delay=6)
    result = doctor_preflight.doctor_mcp_handshake(settings, tmp_path)
    assert result["ok"] is True, result["error"]


def test_doctor_check_mcp_names_the_wait_and_leaves_no_child_when_the_server_never_answers(tmp_path, monkeypatch):
    settings = _stand_in_mcp(tmp_path, monkeypatch, delay=None)
    result = doctor_preflight.doctor_mcp_handshake(settings, tmp_path, timeout=1.0)
    assert result["ok"] is False
    assert "after 1 s" in result["error"]
    pid = int((tmp_path / "child.pid").read_text())
    deadline = time.monotonic() + 10
    while process_identity.alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not process_identity.alive(pid)


def test_doctor_check_mcp_wait_is_bounded_by_the_upper_limit(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(doctor_preflight, "probe_mcp_stdio", lambda *a, **k: seen.update(k) or {})
    monkeypatch.setattr(doctor_preflight, "build_server_entry",
                        lambda *a, **k: ({"command": "x", "args": [], "env": None}, None))
    settings = Settings.load(tmp_path / "memory", create=True)
    doctor_preflight.doctor_mcp_handshake(settings, tmp_path, timeout=600)
    assert seen["timeout"] == MCP_PROBE_MAX_TIMEOUT
    doctor_preflight.doctor_mcp_handshake(settings, tmp_path)
    assert seen["timeout"] == MCP_PROBE_TIMEOUT


def test_doctor_check_mcp_command_gives_the_probe_the_default_wait(tmp_path, monkeypatch):
    data_dir = tmp_path / "memory"
    Settings.load(data_dir, create=True)
    seen = {}
    monkeypatch.setattr(doctor_preflight, "probe_mcp_stdio",
                        lambda *a, **k: seen.update(k) or {"ok": True, "latency_ms": 1, "stdout_clean": True})
    monkeypatch.setattr(doctor_preflight, "build_server_entry",
                        lambda *a, **k: ({"command": "x", "args": [], "env": None}, None))
    runner.invoke(cli.app, ["--data-dir", str(data_dir), "doctor", "--check-mcp", "--json"])
    assert seen["timeout"] == MCP_PROBE_TIMEOUT


def test_mcp_test_connection_waits_by_default_and_accepts_up_to_the_upper_limit(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr("cairnmind.mcp.mcp_probe.probe_mcp_stdio",
                        lambda *a, **k: seen.update(k) or {"ok": True, "latency_ms": 1})
    base = ["--data-dir", str(tmp_path / "memory"), "mcp", "test-connection", "--project", str(tmp_path), "--json"]
    assert runner.invoke(cli.app, base).exit_code == 0
    assert seen["timeout"] == MCP_PROBE_TIMEOUT
    assert runner.invoke(cli.app, [*base, "--timeout", str(int(MCP_PROBE_MAX_TIMEOUT))]).exit_code == 0
    assert seen["timeout"] == MCP_PROBE_MAX_TIMEOUT
    assert runner.invoke(cli.app, [*base, "--timeout", str(int(MCP_PROBE_MAX_TIMEOUT) + 1)]).exit_code == 2


def test_doctor_attention_preflight_extracts_mcp_basename_cross_os():
    report = {
        "mcp_presets": [
            {"client": "cursor", "configured": True, "path": "/home/alice/.cursor/mcp.json"},
            {"client": "antigravity", "configured": True, "path": r"C:\Users\alice\.gemini\config\mcp_config.json"},
            {"client": "vscode", "configured": True, "path": r"C:\Users\alice/.vscode\mcp.json"},
            {"client": "zed", "configured": True, "path": "settings.json"},
            {"client": "trailing", "configured": True, "path": r"C:\Users\alice\dir\\"},
            {"client": "empty", "configured": True, "path": ""},
            {"client": "slashes", "configured": True, "path": "///"},
            {"client": "unconfigured", "configured": False, "path": r"C:\ignored\file.json"},
        ],
    }
    rendered = "\n".join(doctor_attention._preflight_summary(report))
    assert (
        "cursor (mcp.json), antigravity (mcp_config.json), vscode (mcp.json), "
        "zed (settings.json), trailing (dir), empty, slashes (///)"
    ) in rendered
    assert "unconfigured" not in rendered


def test_doctor_attention_quotes_duplicate_graph_project_with_quote_arg(monkeypatch):
    from cairnmind.pal import process_control

    report = {
        "data_dir": "/tmp/cm",
        "required_present": ["store"],
        "required_missing": [],
        "optional_broken": [],
        "optional_off": [],
        "optional_on": [],
        "notes": [],
        "projects": 1,
        "graphs_stored_twice": [{"project": "my app", "vertices": 2, "edges": 1}],
    }
    monkeypatch.setattr(process_control, "IS_WINDOWS", True)
    win_text = "\n".join(doctor_attention.summary(report))
    assert 'cairnmind index "my app"' in win_text and "cairnmind index 'my app'" not in win_text

    monkeypatch.setattr(process_control, "IS_WINDOWS", False)
    posix_text = "\n".join(doctor_attention.summary(report))
    assert "cairnmind index 'my app'" in posix_text
