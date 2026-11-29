"""The Copilot SDK is an optional extra since 0.13.0 (0.12.0 installed it with the package): a Copilot connection that
worked before the upgrade is told, by name, the command that brings it back (#562). No engine is needed."""
from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.agents import api_runtime, copilot_adapter
from cairnmind.agents.api_profiles import normalize_profile
from cairnmind.agents.copilot_adapter import SDK_MISSING, CopilotError
from cairnmind.config import Settings
from cairnmind.memory import integrations
from cairnmind.storage import store_writer
from cairnmind.terminal.terminal_connection_hints import connection_hint
from cairnmind.terminal.terminal_i18n import tr

COMMAND = 'uv tool install --python 3.12 --reinstall ".[copilot]"'  # installed from the release folder, not an index


def test_the_sentence_names_the_command_in_english_and_in_polish():
    polish = tr(SDK_MISSING, "pl")
    assert polish != SDK_MISSING and "GitHub Copilot" in polish and "zainstalowane" in polish
    for sentence in (SDK_MISSING, polish):
        assert COMMAND in sentence


def test_the_client_error_carries_it():
    assert str(CopilotError("copilot_sdk_missing")) == "copilot_sdk_missing: " + SDK_MISSING


def test_the_launch_hint_carries_it_in_the_panels_language():
    assert connection_hint(["copilot_sdk_missing"], lambda text: text) == SDK_MISSING
    assert connection_hint(["copilot_sdk_missing"], lambda text: tr(text, "pl")) == tr(SDK_MISSING, "pl")


def test_a_launch_without_the_sdk_says_what_to_run(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot_adapter, "runtime_status", lambda settings=None: {"available": False,
                                                                                 "code": "copilot_sdk_missing"})
    settings = Settings.load(tmp_path / "data", create=True)
    (tmp_path / "project").mkdir()
    runner = api_runtime.RuntimeSupervisor(settings, "/tmp/tmux")
    profile = normalize_profile({"id": "c", "client": "copilot", "label": "Copilot", "model": "auto"})
    with pytest.raises(ValueError, match="copilot_sdk_missing") as error:
        runner.start_agent({"id": "project", "root": str(tmp_path / "project")}, profile, slot_id="slot")
    assert COMMAND in str(error.value)


@pytest.fixture
def doctor(monkeypatch, tmp_path):
    directory = tmp_path / "memory"
    directory.mkdir()
    (directory / "config.json").write_text(json.dumps({"port": 1, "knowledge_agent": "disabled"}))
    Settings.load(directory, create=True)
    state = {"profiles": [], "code": "ready"}
    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    monkeypatch.setattr(integrations, "doctor", lambda settings: {"python": "3.12", "clients": {}})
    monkeypatch.setattr(store_writer, "inspect", lambda settings: {"role": "writer"})
    monkeypatch.setattr(api_runtime, "coding_profiles_status",
                        lambda settings: {"profiles": state["profiles"], "observed_only": True})
    monkeypatch.setattr(copilot_adapter, "runtime_status", lambda settings=None: {"code": state["code"]})
    monkeypatch.setattr(cli, "store_for_read", lambda settings: (_ for _ in ()).throw(ValueError("no store")))
    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: False)

    def run(profiles, code):
        state.update(profiles=profiles, code=code)
        result = CliRunner().invoke(cli.app, ["--data-dir", str(directory), "doctor"])
        return json.loads(result.stdout)["environment_notes"]
    return run


def test_doctor_names_the_command_for_a_copilot_connection_without_the_sdk(doctor):
    copilot = [{"id": "c", "client": "copilot"}]
    assert SDK_MISSING in doctor(copilot, "copilot_sdk_missing")
    assert SDK_MISSING not in doctor(copilot, "ready")
    assert SDK_MISSING not in doctor([{"id": "a", "client": "api"}], "copilot_sdk_missing")
    assert SDK_MISSING not in doctor([], "copilot_sdk_missing")  # nobody uses it: no note
