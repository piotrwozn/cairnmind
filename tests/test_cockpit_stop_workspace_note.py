"""`cockpit stop` with a workspace open says that the workspace starts the broker again (#483)."""
from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.cli_cmds import first_start
from cairnmind.terminal import cockpit, terminal_i18n, workspace


@pytest.fixture
def stop(monkeypatch, tmp_path):
    memory = tmp_path / "memory"
    monkeypatch.setattr(cockpit, "stop_cockpit", lambda settings, stop_clients=False: {"stopping": True})

    def invoke(workspace_open, language="en", terminal=False):
        monkeypatch.setattr(workspace, "workspace_status", lambda settings: {"available": workspace_open})
        monkeypatch.setattr(terminal_i18n, "language_for", lambda settings: language)
        monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: terminal)
        return CliRunner().invoke(cli.app, ["--data-dir", str(memory), "cockpit", "stop"])
    return invoke


def test_an_open_workspace_is_named_in_json_in_both_languages(stop):
    for language in ("en", "pl"):
        result = stop(True, language)
        value = json.loads(result.stdout)
        assert value["stopping"] is True and value["workspace_open"] is True
        assert value["note"] == terminal_i18n.tr(
            first_start.WORKSPACE_RESTARTS_BROKER, language, command=value["note"].split("`")[1])
        assert "workspace stop" in value["note"] and "--data-dir" in value["note"]
    assert stop(True, "pl").stdout != stop(True, "en").stdout


def test_in_a_terminal_it_is_also_a_sentence(stop):
    result = stop(True, "en", terminal=True)
    assert "starts the interface broker again" in result.stderr
    assert json.loads(result.stdout)["workspace_open"] is True


def test_without_a_workspace_it_says_what_it_said_before(stop):
    result = stop(False, terminal=True)
    assert json.loads(result.stdout) == {"stopping": True}
    assert result.stderr == "" and result.exit_code == 0
