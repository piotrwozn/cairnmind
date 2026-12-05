"""Regression tests for Round 75 hardening (#861)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import own_module

from cairnmind.config import Settings
from cairnmind.mcp import mcp_presets, mcp_probe, mcp_servers
from cairnmind.memory.sessions import SessionManager, _empty_scope, _hash
from cairnmind.pal import private_files
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.pal.private_files import ensure_private_dir
from cairnmind.scip import ignore_rules, ingest, ingest_history, ingest_walk, scip_registry
from cairnmind.scip.ignore_rules import IgnoreMatcher, load_spec_file
from cairnmind.scip.ingest_history import register_default_histories
from cairnmind.scip.ingest_walk import _files
from cairnmind.scip.scip_registry import detect_project_languages
from cairnmind.storage import store_writer
from cairnmind.store import Store


def test_store_writer_handles_path_resolution_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "win32":
        with pytest.raises(ValueError, match="Directory must belong to the user and be private"):
            store_writer.installation("~nonexistent_user_r75_missing/data")

    orig_expanduser = Path.expanduser

    def fail_expanduser(self: Path) -> Path:
        if str(self).startswith("~nonexistent_user_r75_missing"):
            raise RuntimeError("Could not determine home directory.")
        return orig_expanduser(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "expanduser", fail_expanduser)
        with pytest.raises(ValueError, match="Directory must belong to the user and be private"):
            store_writer.installation("~nonexistent_user_r75_missing/data")

    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    canon_dir = canonical_disk_path(data_dir)

    inst = store_writer.installation(data_dir, original_dir="~nonexistent_user_r75_missing/orig")
    assert inst.id

    inst_nul = store_writer.installation(data_dir, original_dir="bad\x00orig")
    assert inst_nul.id

    orig_resolve = Path.resolve

    def bad_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if "r75_loop" in str(self):
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", bad_resolve)
    inst_loop = store_writer.installation(data_dir, original_dir=tmp_path / "r75_loop")
    assert inst_loop.id

    cfg_path = canon_dir / "config.json"
    for bad_data_dir in ("~nonexistent_user_r75_missing/cfg", "bad\x00cfg", str(tmp_path / "r75_loop")):
        cfg_path.write_text(json.dumps({"data_dir": bad_data_dir}), encoding="utf-8", newline="\n")
        fps = store_writer._legacy_fingerprints(canon_dir, canon_dir)
        assert fps


def test_mcp_helpers_fail_closed_or_tolerate_path_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    definition = {"id": "srv1", "command": sys.executable, "args": ["-m", "http.server"], "env": {}}
    orig_resolve = Path.resolve

    def loop_worktree(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "loop_wt_r75":
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", loop_worktree)
    assert mcp_servers.inside_worktree(definition, tmp_path / "loop_wt_r75") is True
    kept, problems = mcp_servers.frozen_servers({"project_mcp_servers": {"p1": [definition]}}, "p1", "bad\x00wt")
    assert kept == []
    assert problems == [{"server_id": "srv1", "code": "definition_refused"}]

    # probe_mcp_stdio does not crash when project_root.resolve() raises RuntimeError.
    def fail_popen(*_args: object, **_kwargs: object) -> Any:
        raise OSError("spawn disabled in test")

    own_module(monkeypatch, mcp_probe, "subprocess", Popen=fail_popen)
    probe_res = mcp_probe.probe_mcp_stdio(
        "nonexistent-cmd-r75",
        [],
        project_root=tmp_path / "loop_wt_r75",
    )
    assert probe_res["ok"] is False
    assert probe_res["project"] == str(tmp_path / "loop_wt_r75")
    monkeypatch.undo()

    # mcp_presets _is_temp_path and resolve_executable tolerate resolve/expanduser/abspath errors.
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, *a, **kw: (_ for _ in ()).throw(RuntimeError("tempdir loop"))
        if str(self) == mcp_presets.tempfile.gettempdir()
        else orig_resolve(self, *a, **kw),  # type: ignore[arg-type]
    )
    assert mcp_presets._is_temp_path(Path("/tmp/example/python")) is True

    monkeypatch.setattr(
        Path,
        "expanduser",
        lambda self: (_ for _ in ()).throw(RuntimeError("bad user")) if str(self).startswith("~") else self,
    )
    resolved_exe, _warnings = mcp_presets.resolve_executable("~nonexistent_user_r75/bin/python")
    assert resolved_exe


def test_sessions_catch_runtime_error_on_symlink_loops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        mgr = SessionManager(store, settings)
        prepared = mgr.prepare(proj["id"], "codex")
        sid = prepared["session_id"]
        pkt = prepared["packet"]
        assert pkt is not None
        mgr.ack(sid, pkt["id"], pkt["hash"], {"plan": None, "task": None})

        orig_resolve = Path.resolve

        def loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
            if self.name == "repo":
                raise RuntimeError("Symlink loop from test")
            return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "resolve", loop_resolve)

        eligible, digest, _paths = _empty_scope(str(repo), settings, proj)
        assert eligible is False
        assert digest == _hash("unreadable-scope")

        with monkeypatch.context() as mp:
            mp.setattr(mgr, "_root", lambda _pid, _wt: (_ for _ in ()).throw(RuntimeError("Symlink loop in root")))
            code = mgr._code(mgr._session(sid))
            assert isinstance(code.get("error"), RuntimeError)

        with monkeypatch.context() as mp:
            mp.setattr(
                mgr,
                "_state_locked",
                lambda _s, _c: (_ for _ in ()).throw(RuntimeError("Symlink loop in state_locked")),
            )
            with pytest.raises(ValueError, match="resume_required: current project scope cannot be restored"):
                mgr._acknowledged_state(sid, pkt["id"], None)

            with pytest.raises(ValueError, match="resume_required: current project scope cannot be restored"):
                mgr.exact_context(sid, pkt["id"])

            with pytest.raises(ValueError, match="resume_required: current project scope cannot be restored"):
                mgr.ack(sid, pkt["id"], pkt["hash"], {"plan": None, "task": None})

            st = mgr.status(sid)
            assert st["acknowledged"] is False
            assert st["stale"] is True

        # resume_context swallows RuntimeError during staleness check and refreshes.
        orig_state = mgr._state
        state_calls = {"count": 0}

        def fail_once_state(sess: dict[str, Any], code_arg: dict[str, Any] | None = None) -> dict[str, Any]:
            state_calls["count"] += 1
            if state_calls["count"] == 1:
                raise RuntimeError("Symlink loop in state")
            return orig_state(sess, code_arg)

        monkeypatch.setattr(mgr, "_state", fail_once_state)
        refreshed = mgr.resume_context(sid)
        assert state_calls["count"] == 2
        assert refreshed["epoch"] >= prepared["epoch"]
    finally:
        monkeypatch.undo()
        store.close()


def test_scip_and_ignore_rules_handle_posix_0400_and_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("*.tmp\n", encoding="utf-8", newline="\n")
    (repo / "good.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8", newline="\n")
    (repo / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8", newline="\n")
    ro_dir = repo / "ro_dir"
    (ro_dir / "nested").mkdir(parents=True)
    (ro_dir / ".gitignore").write_text("*.log\n", encoding="utf-8", newline="\n")
    ro_file = ro_dir / "a.py"
    ro_file.write_text("X = 42\n", encoding="utf-8", newline="\n")

    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        initial = ingest.index_project(store, proj["id"])
        assert initial["files"] >= 2

        if os.name != "nt" and getattr(os, "geteuid", lambda: 1)() != 0:
            os.chmod(ro_dir, 0o400)
            try:
                walk_errors: list[OSError] = []
                seen = list(_files(repo, errors=walk_errors))
                assert canonical_disk_path(repo / "good.py") in {canonical_disk_path(p) for p in seen}
                assert all("ro_dir" not in p.parts for p in seen)
                assert any(isinstance(err, PermissionError) for err in walk_errors)

                reindexed = ingest.index_project(store, proj["id"])
                assert reindexed["deleted"] == 0
                assert load_spec_file(ro_dir / ".gitignore") is None

                matcher = IgnoreMatcher(repo)
                assert matcher.is_ignored("ro_dir/a.py") is False
                assert IgnoreMatcher(repo).is_ignored("good.py") is False

                langs = detect_project_languages(repo)
                assert any(item.get("language") == "go" for item in langs)
            finally:
                os.chmod(ro_dir, 0o700)

        # Cross-platform simulation of PermissionError from is_link/is_reparse_point.
        orig_link = private_files.is_link
        orig_reparse = private_files.is_reparse_point

        def deny_ro_dir_link(p: Path | str) -> bool:
            path = Path(p)
            if "ro_dir" in path.parts and path.name != "ro_dir":
                raise PermissionError(13, "Permission denied", str(path))
            return orig_link(path)

        def deny_ro_dir_reparse(p: Path | str) -> bool:
            path = Path(p)
            if "ro_dir" in path.parts and path.name != "ro_dir":
                raise PermissionError(13, "Permission denied", str(path))
            return orig_reparse(path)

        with monkeypatch.context() as mp:
            mp.setattr(ingest_walk, "is_link", deny_ro_dir_link)
            mp.setattr(ignore_rules, "is_link", deny_ro_dir_link)
            mp.setattr(ignore_rules, "is_reparse_point", deny_ro_dir_reparse)
            mp.setattr(scip_registry, "is_link", deny_ro_dir_link)
            mp.setattr(scip_registry, "is_reparse_point", deny_ro_dir_reparse)

            walk_errors = []
            seen = list(_files(repo, errors=walk_errors))
            assert any(isinstance(err, PermissionError) for err in walk_errors)
            assert canonical_disk_path(repo / "good.py") in {canonical_disk_path(p) for p in seen}
            assert load_spec_file(ro_dir / ".gitignore") is None
            matcher = IgnoreMatcher(repo)
            assert matcher.is_ignored("ro_dir/a.py") is False
            langs = detect_project_languages(repo)
            assert any(item.get("language") == "go" for item in langs)
    finally:
        store.close()


def test_register_default_histories_handles_0400_and_is_link_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    codex_home = tmp_path / "codex_home"
    claude_home = tmp_path / "claude_home"
    bad_dir = codex_home / "sessions" / "unreadable"
    good_dir = codex_home / "sessions" / "readable"
    bad_dir.mkdir(parents=True)
    good_dir.mkdir(parents=True)
    bad_jsonl = bad_dir / "s_bad.jsonl"
    good_jsonl = good_dir / "s_good.jsonl"
    event_line = json.dumps({"type": "session_meta", "payload": {"cwd": str(repo)}}) + "\n"
    bad_jsonl.write_text(event_line, encoding="utf-8", newline="\n")
    good_jsonl.write_text(event_line, encoding="utf-8", newline="\n")

    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))

    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        if os.name != "nt" and getattr(os, "geteuid", lambda: 1)() != 0:
            os.chmod(bad_dir, 0o400)
            try:
                res = register_default_histories(store, proj["id"], repo)
                assert res["registered"] == 1
                assert any("s_bad.jsonl" in err for err in res["errors"])
            finally:
                os.chmod(bad_dir, 0o700)

        orig_link = private_files.is_link

        def fail_bad_link(p: Path | str) -> bool:
            if Path(p).name == "s_bad.jsonl":
                raise PermissionError(13, "Permission denied", str(p))
            return orig_link(p)

        with monkeypatch.context() as mp:
            mp.setattr(ingest_history, "is_link", fail_bad_link)
            res2 = register_default_histories(store, proj["id"], repo)
            assert res2["registered"] == 1
            assert any("s_bad.jsonl" in err for err in res2["errors"])
    finally:
        store.close()
