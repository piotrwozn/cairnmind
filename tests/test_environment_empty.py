"""STABLE_CONTRACT.md: an empty CAIRNMIND_* variable counts as unset, for every variable Settings reads (#9007).

An empty value (a project file or a wrapper can forward one) never selects a different database, data directory,
port, address, program or mode: what config.json names stays.
"""
from __future__ import annotations

import inspect
import json
import os
import re

import pytest

from cairnmind.config import Settings, default_data_dir, derived_database, env_names, is_own_variable

# field, variable, a value config.json names that is not the default
STORED = [
    ("storage_backend", "BACKEND", "arcade"),
    ("storage_backend", "STORAGE_BACKEND", "arcade"),
    ("db_path", "DB_PATH", "/stored/state.db"),
    ("arcade_url", "ARCADE_URL", "http://127.0.0.1:2490"),
    ("arcade_user", "ARCADE_USER", "stored_user"),
    ("arcade_database", "ARCADE_DATABASE", "stored_database"),
    ("arcade_password_file", "ARCADE_PASSWORD_FILE", "/stored/password"),
    ("arcade_ca_file", "ARCADE_CA_FILE", "/stored/ca.pem"),
    ("arcade_connect_url", "ARCADE_CONNECT_URL", "https://db.example:2490"),
    ("java_executable", "JAVA_EXECUTABLE", "/stored/java"),
    ("tmux_executable", "TMUX_EXECUTABLE", "/stored/tmux"),
    ("port", "PORT", 9001),
    ("cockpit_port", "COCKPIT_PORT", 9002),
    ("ollama_url", "OLLAMA_URL", "http://127.0.0.1:1234"),
    ("scip_mode", "SCIP_MODE", "manual"),
    ("scip_timeout", "SCIP_TIMEOUT", 12.5),
    ("scip_docker_fallback", "SCIP_DOCKER_FALLBACK", False),
]


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in [key for key in os.environ if is_own_variable(key)]:
        monkeypatch.delenv(key)


def test_the_list_holds_every_variable_settings_load_reads():
    read = set(re.findall(r'\("(\w+)", "([A-Z_]+)"\)', inspect.getsource(Settings.load)))
    assert read == {(field, variable) for field, variable, _ in STORED}  # the password: database_credentials, below


@pytest.mark.parametrize("field, variable, stored", STORED)
@pytest.mark.parametrize("spelling", ["CAIRNMIND_", "DEVBRAIN_"])
def test_an_empty_variable_keeps_what_config_json_names(monkeypatch, tmp_path, field, variable, stored, spelling):
    root = tmp_path / "data"
    root.mkdir()
    (root / "config.json").write_text(json.dumps({field: stored}), encoding="utf-8")
    monkeypatch.setenv(spelling + variable, "")
    settings = Settings.load(root)
    assert getattr(settings, field) == stored
    assert field not in settings._origin["kept"] or settings._origin["kept"][field][1] == stored
    assert field not in settings._origin["environment"]


@pytest.mark.parametrize("spelling", ["CAIRNMIND_", "DEVBRAIN_"])
def test_an_empty_password_names_no_password_and_an_empty_prefix_no_prefix(monkeypatch, tmp_path, spelling):
    root = tmp_path / "data"
    root.mkdir()
    (root / "config.json").write_text(json.dumps({"arcade_password": "stored-secret"}), encoding="utf-8")
    monkeypatch.setenv(spelling + "ARCADE_PASSWORD", "")
    assert Settings.load(root).arcade_password == "stored-secret"
    before = derived_database(root.resolve())
    monkeypatch.setenv(spelling + "ARCADE_DB_PREFIX", "")
    assert derived_database(root.resolve()) == before
    assert Settings.load(tmp_path / "other").arcade_database.startswith("cairnmind_")


def test_an_empty_home_chooses_no_data_directory(monkeypatch, tmp_path):
    before = default_data_dir()
    for key in env_names("HOME"):
        monkeypatch.setenv(key, "")
    assert default_data_dir() == before
