"""Regression tests for Round 73 hardening (#859)."""
from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from pathlib import Path

import pytest

from cairnmind.config import Settings
from cairnmind.memory import project_removal
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.private_files import ensure_private_dir
from cairnmind.scip import ingest
from cairnmind.scip.ingest_history import register_default_histories
from cairnmind.storage.store_readonly import open_readonly
from cairnmind.store import Store

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-windows.ps1"


def test_install_windows_preserves_array_returns_and_wraps_native_calls() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    fn_start = text.index("function Get-LiveToolProcesses {")
    fn_end = text.index("\n}\n", fn_start) + 3
    live_fn = text[fn_start:fn_end]
    assert live_fn.count("return ,$pids") == 2
    assert "return $null" in live_fn
    assert "if ($null -ne $runs -and $runs.Count -gt 0)" in text

    assert "function Invoke-Native {" in text
    assert (
        "Invoke-Native { & uv tool install --python $installPython --reinstall "
        "--constraints $constraintsFile $packageSpec *> $installLog }"
    ) in text
    assert "Invoke-Native { & $cairnmindBin models list *> $null }" in text

    copilot_start = text.index("function Get-CopilotProfileState {")
    copilot_end = text.index("\n}\n", copilot_start) + 3
    copilot_fn = text[copilot_start:copilot_end]
    assert '$ErrorActionPreference = "Continue"' in copilot_fn
    assert "Invoke-Native" not in copilot_fn


def test_session_prepare_handles_non_dict_hook_spool_json(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    spool = data_dir / "hook-events"
    spool.mkdir()
    for idx, raw in enumerate(("[]", '"bad"', "123", "null")):
        (spool / f"bad_{idx}.json").write_text(raw, encoding="utf-8")

    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        prepared = SessionManager(store, settings).prepare(proj["id"], "codex")
        assert prepared["status"] in {"partial", "unavailable"}
        unknowns = " ".join(prepared.get("unknowns") or [])
        assert "Unreadable pending hook event; archive horizon is unknown" in unknowns
    finally:
        store.close()


def test_project_removal_handles_unreadable_subdirs_and_symlink_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    (repo / ".codex").mkdir(parents=True)
    (repo / ".codex" / "config.toml").write_text("[mcp_servers.cairnmind]\n", encoding="utf-8")
    (repo / "CLAUDE.md").write_text("Cairnmind instructions\n", encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"cairnmind": true}\n', encoding="utf-8")

    if sys.platform != "win32" and getattr(os, "geteuid", lambda: 1)() != 0:
        os.symlink(outside, repo / ".mcp.json")
        os.chmod(repo / ".codex", 0o000)
        try:
            files = project_removal._folder_files(str(repo))
            assert any(f.endswith("CLAUDE.md") for f in files)
            assert not any(f.endswith(".mcp.json") for f in files)

            store = Store(settings.data_dir, backend="sqlite")
            try:
                proj = store.add_project("demo", repo)
                planned = project_removal.plan(settings, store, proj)
                assert planned["project"]["id"] == proj["id"]
            finally:
                store.close()
        finally:
            os.chmod(repo / ".codex", 0o700)

    # Simulated RuntimeError symlink loop on base.resolve() does not crash _folder_files.
    orig_resolve = Path.resolve

    def sim_loop(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "loop_remove":
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    loop_dir = tmp_path / "loop_remove"
    loop_dir.mkdir()
    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", sim_loop)
        assert project_removal._folder_files(str(loop_dir)) == []


def test_register_default_histories_matches_case_and_unicode_variants_and_refuses_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no_claude"))

    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "Caf\u00e9Proj"
    repo.mkdir()

    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("cafe", repo)
        if sys.platform == "darwin":
            nfd_repo = tmp_path / unicodedata.normalize("NFD", "caf\u00e9proj")
            res = register_default_histories(store, proj["id"], nfd_repo)
            assert res["discovered"] == 0
        elif sys.platform == "win32":
            alt_repo = tmp_path / "CAF\u00c9PROJ"
            res = register_default_histories(store, proj["id"], alt_repo)
            assert res["discovered"] == 0
        else:
            res = register_default_histories(store, proj["id"], repo)
            assert res["discovered"] == 0

        with pytest.raises(ValueError, match="is not a registered project root"):
            register_default_histories(store, proj["id"], tmp_path / "other")
    finally:
        store.close()


def test_current_source_readonly_handles_ignored_deleted_and_modified_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("DEVBRAIN_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("DEVBRAIN_STORAGE_BACKEND", raising=False)
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    ign_file = repo / "ign.py"
    ign_file.write_text("I = 1\n", encoding="utf-8", newline="\n")
    del_file = repo / "gone.py"
    del_file.write_text("G = 1\n", encoding="utf-8", newline="\n")
    mod_file = repo / "mod.py"
    mod_file.write_text("M = 1\n", encoding="utf-8", newline="\n")

    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        ingest.index_project(store, proj["id"])
        ign_id = store.find("sources", {"uri": str(ign_file.resolve())})[0]["id"]
        del_id = store.find("sources", {"uri": str(del_file.resolve())})[0]["id"]
        mod_id = store.find("sources", {"uri": str(mod_file.resolve())})[0]["id"]
    finally:
        store.close()

    (repo / ".gitignore").write_text("ign.py\n", encoding="utf-8", newline="\n")
    del_file.unlink()
    mod_file.write_text("M = 2\n", encoding="utf-8", newline="\n")

    locks_dir = data_dir / "locks"
    shutil.rmtree(locks_dir, ignore_errors=True)
    ro_store = open_readonly(Store, settings)
    try:
        ign_res = ingest.current_source(ro_store, ign_id)
        assert ign_res["is_current"] is False
        assert "no longer indexed" in ign_res.get("freshness_warning", "")

        del_res = ingest.current_source(ro_store, del_id)
        assert del_res["is_current"] is False
        assert del_res.get("deleted") is True

        mod_res = ingest.current_source(ro_store, mod_id)
        assert mod_res["is_current"] is False
        assert "read-only" in mod_res.get("freshness_warning", "")
        assert not locks_dir.exists() or not any(locks_dir.iterdir())
    finally:
        ro_store.close()
