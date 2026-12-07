"""What counts as an absolute command on Windows, and the autostart fallback command (#524, #526)."""
from __future__ import annotations

import sys

import pytest

from cairnmind.mcp import mcp_servers
from cairnmind.memory import importers


@pytest.mark.parametrize("module", [mcp_servers, importers])
def test_on_windows_only_a_drive_path_is_absolute(module, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    for command in ("C:\\tools\\srv.exe", "c:/tools/srv.exe", "D:\\x"):
        assert module._is_absolute_command(command), command
    for command in ("/tools/srv.exe", "\\tools\\srv.exe", "//host/share/x", "\\\\host\\share\\x", "C:tools\\srv.exe",
                    "srv.exe", "C:\\tools\\..\\srv.exe"):
        assert not module._is_absolute_command(command), command


@pytest.mark.parametrize("module", [mcp_servers, importers])
def test_on_posix_a_rooted_path_is_absolute(module, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert module._is_absolute_command("/usr/bin/tool")
    assert not module._is_absolute_command("//host/x") and not module._is_absolute_command("tool")
    assert not module._is_absolute_command("/usr/../bin/tool") and not module._is_absolute_command("C:\\x")


def test_a_stored_server_that_is_no_longer_valid_does_not_block_an_unrelated_preference(tmp_path):
    import json

    from cairnmind.config import Settings
    from cairnmind.terminal.cockpit_state import CockpitState

    state = CockpitState(Settings.load(tmp_path / "data", create=True))
    state.update({"language": "en"})
    stored = state.load()
    stored["project_mcp_servers"] = {"proj-a": [{"id": "srv", "command": "relative-srv", "args": [], "env": {}}]}
    state.path.write_text(json.dumps(stored), encoding="utf-8")
    assert state.update({"language": "pl"})["language"] == "pl"  # was refused with the server's message
    assert state.load()["project_mcp_servers"] == stored["project_mcp_servers"]
    with pytest.raises(ValueError):  # a change of the server lists still judges them
        state.update({"project_mcp_servers": stored["project_mcp_servers"]})


def test_the_autostart_fallback_command_runs_the_module_that_has_a_main(tmp_path, monkeypatch):
    import subprocess

    from conftest import own_module

    from cairnmind.config import Settings
    from cairnmind.pal import service_autostart

    own_module(monkeypatch, service_autostart, "shutil", which=lambda name: None)
    command, arguments = service_autostart.resolve_service_command(Settings.load(tmp_path / "data", create=True))
    assert command == sys.executable and arguments.startswith("-I -m cairnmind --data-dir ")
    # `cairnmind.cli` has no main guard: run that way it imports and exits 0 without serving anything.
    done = subprocess.run([command, "-I", "-m", "cairnmind", "--help"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "serve" in done.stdout
