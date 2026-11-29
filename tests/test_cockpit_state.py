from __future__ import annotations

import sys
import time

import pytest
from conftest import assert_private, make_symlink_or_skip, make_world_readable, own_module

from cairnmind.config import Settings
from cairnmind.terminal.cockpit_state import CockpitState, ProjectDiscovery, normalize_path


def test_preferences_are_local_private_and_validate_native_profiles(tmp_path):
    settings = Settings.load(tmp_path / "data")
    state = CockpitState(settings)
    assert len(state.load()["default_slots"]) == 2
    assert not settings.data_dir.exists()
    root = tmp_path / "repos"
    root.mkdir()
    saved = state.update({"scan_roots": [str(root)], "profiles": [
        {"id": "codex", "client": "codex", "label": "Code", "model": "gpt-6.1"},
        {"id": "claude", "client": "claude", "label": "Review"}],
        "project_slots": {"project": [{"id": "first", "profile_id": "codex"},
                                      {"id": "second", "profile_id": "codex"}]}})
    assert saved == state.load()
    assert_private(state.path)
    assert saved["project_slots"]["project"][1]["id"] == "second"
    before = state.path.read_bytes()
    for changes in ({"api_key": "secret"}, {"default_slots": [{"id": "x", "profile_id": []}]},
                    {"profiles": [{"id": "codex", "client": "shell", "label": "Shell"}]},
                    {"profiles": [{"id": "codex", "client": "codex", "label": "Code", "model": "--skip-permissions"}]},
                    {"default_slots": []}):
        with pytest.raises(ValueError):
            state.update(changes)
        assert state.path.read_bytes() == before


def test_selected_roots_only_discovery_ignores_dependency_and_symlink_trees(tmp_path):
    root = tmp_path / "selected"
    root.mkdir()
    repo = root / "actual"
    (repo / ".git").mkdir(parents=True)
    (repo / ".memory/devbrain").mkdir(parents=True)
    (repo / ".memory/devbrain/manifest.json").write_text("{}")
    (root / "node_modules" / "not-project" / ".git").mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / ".git").mkdir(parents=True)
    make_symlink_or_skip(root / "linked", outside, target_is_directory=True)
    scanner = ProjectDiscovery()
    scanner.start([str(root)])
    deadline = time.monotonic() + 20
    while scanner.status()["state"] == "running" and time.monotonic() < deadline:
        time.sleep(.01)
    result = scanner.status()
    assert result["state"] == "completed"
    assert [row["root"] for row in result["projects"]] == [str(repo)]
    assert result["projects"][0]["memory_snapshot"] == str(repo / ".memory/devbrain")
    assert result["projects"] == result["candidates"]
    assert not (tmp_path / "data").exists()


def test_discovery_budget_reports_incomplete_scan(tmp_path):
    for i in range(4):
        (tmp_path / str(i) / ".git").mkdir(parents=True)
    scanner = ProjectDiscovery()
    scanner.start([str(tmp_path)], max_directories=1)
    deadline = time.monotonic() + 20
    while scanner.status()["state"] == "running" and time.monotonic() < deadline:
        time.sleep(.01)
    assert scanner.status()["truncated"] is True
    assert scanner.status()["state"] == "cancelled"


@pytest.mark.skipif(sys.platform == "win32", reason="WSL wslpath conversion is not used on native Windows")
def test_explicit_windows_path_conversion_uses_no_shell(monkeypatch):
    def missing(*args, **kwargs):
        assert args[0] == ["wslpath", "-u", r"C:\Users\piotr\My Projects"]
        assert "shell" not in kwargs
        raise FileNotFoundError
    own_module(monkeypatch, "cairnmind.terminal.cockpit_state", "subprocess", run=missing)
    assert str(normalize_path(r"C:\Users\piotr\My Projects")) == "/mnt/c/Users/piotr/My Projects"


def test_preferences_refuse_symlink_or_shared_runtime_directory(tmp_path):
    settings = Settings.load(tmp_path / "data")
    settings.data_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    directory = settings.data_dir / "cockpit"
    make_symlink_or_skip(directory, outside, target_is_directory=True)
    with pytest.raises(ValueError):
        CockpitState(settings).update({"last_project": None})
    assert not list(outside.iterdir())
    if sys.platform == "win32" and not directory.is_symlink():
        directory.rmdir()
    else:
        directory.unlink()
    directory.mkdir(mode=0o755)
    make_world_readable(directory, directory=True)
    with pytest.raises(ValueError):
        CockpitState(settings).update({"last_project": None})


def test_plan_stage_map_is_a_validated_owner_preference(tmp_path):
    settings = Settings.load(tmp_path / "data")
    state = CockpitState(settings)
    assert state.load()["project_stages"] == {}
    from cairnmind.pal import private_files
    private_files.ensure_private_dir(state.path.parent)
    # A preferences file written before stages existed still loads and keeps working.
    state.path.write_text('{"version": 2, "language": "pl"}', encoding="utf-8")
    private_files.make_private(state.path)
    assert state.load()["project_stages"] == {} and state.load()["language"] == "pl"
    stages = {"project": {"implement": "codex", "review": "claude", "test": "unit tests"}}
    saved = state.update({"project_stages": stages})
    assert saved["project_stages"] == stages == state.load()["project_stages"]
    assert state.update({"view": "cockpit"})["project_stages"] == stages
    before = state.path.read_bytes()
    for bad in ({"project": {"deploy": "codex"}}, {"project": {"implement": "two words"}},
                {"project": {"review": None}}, {"project": {"test": "--all"}}, {"": {}}, ["project"]):
        with pytest.raises(ValueError):
            state.update({"project_stages": bad})
        assert state.path.read_bytes() == before
    # Removing the assistant a stage names keeps the map: the router reports it as unknown.
    kept = state.update({"project_slots": {"project": [{"id": "codex", "profile_id": "codex"}]}})
    assert kept["project_stages"] == stages
