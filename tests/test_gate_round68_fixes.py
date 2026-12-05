"""Release-gate Round 68 regression tests (#854)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cairnmind.cli_cmds.diagnostics import _log as _diag_log  # noqa: F401
from cairnmind.cli_cmds.doctor_preflight import resolve_doctor_project_root
from cairnmind.config import Settings, default_data_dir, sqlite_db_path
from cairnmind.memory import importers
from cairnmind.memory.importers import run_converter_import
from cairnmind.memory.quote_healing import plan_snapshot_healing
from cairnmind.memory.scan import scan_diff
from cairnmind.memory.snapshot_privacy import resolve_snapshot_refs
from cairnmind.pal.private_files import ensure_private_dir
from cairnmind.scip import ingest_history, scip_ingest, scip_manager, scip_registry
from cairnmind.scip.scip_manager import ScipRunError
from cairnmind.scip.scip_proto import ScipIndex
from cairnmind.service import create_app
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.store_readonly import open_readonly
from cairnmind.store import Store


def test_config_and_sqlite_reject_world_writable_planted_symlinks_and_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32" and getattr(os, "geteuid", lambda: 1)() != 0:
        open_777 = tmp_path / "open_777"
        open_777.mkdir()
        os.chmod(open_777, 0o777)  # noqa: S103
        try:
            with pytest.raises(ValueError, match="private"):
                Settings.load(open_777, create=True)

            bad_settings = Settings(data_dir=open_777)
            with pytest.raises(ValueError, match="private"):
                bad_settings.save()

            with pytest.raises(ValueError, match="private"):
                SQLiteBackend(open_777 / "state.db").ensure_database()

            priv = tmp_path / "priv"
            with pytest.raises(ValueError, match="private"):
                Store(priv, backend="sqlite", db_path=str(open_777 / "state.db"))
        finally:
            os.chmod(open_777, 0o700)

        # User-planted symlinks are rejected before Settings.load / sqlite_db_path / open_readonly resolve them.
        real_dir = tmp_path / "real_priv"
        ensure_private_dir(real_dir)
        sym_dir = tmp_path / "sym_dir"
        os.symlink(real_dir, sym_dir)

        with pytest.raises(ValueError, match="private"):
            Settings.load(sym_dir, create=False)
        with pytest.raises(ValueError, match="private"):
            Settings.load(sym_dir, create=True)
        with pytest.raises(ValueError, match="private"):
            sqlite_db_path(Settings(data_dir=sym_dir))

        outside_nested = tmp_path / "outside" / "nested"
        outside_nested.mkdir(parents=True)
        sym_escape = tmp_path / "sym_escape"
        os.symlink(outside_nested, sym_escape)
        loaded_dotdot = Settings.load(sym_escape / ".." / "sibling", create=False)
        assert loaded_dotdot.data_dir == (tmp_path / "sibling").resolve()
        with pytest.raises(ValueError, match="private"):
            sqlite_db_path(Settings(data_dir=real_dir, db_path=str(sym_dir / "state.db")))
        with pytest.raises(ValueError, match="private"):
            Store(real_dir, backend="sqlite", db_path=str(sym_dir / "state.db"))
        with pytest.raises(ValueError, match="private"):
            open_readonly(Store, Settings(data_dir=sym_dir, storage_backend="sqlite"))

    # Simulated RuntimeError symlink loops convert cleanly to ValueError across config and store_readonly.
    orig_resolve = Path.resolve

    def sim_loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "loop_cfg" or "loop_cfg" in self.parts:
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    loop_dir = tmp_path / "loop_cfg" / "sub"
    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", sim_loop_resolve)
        mp.setenv("CAIRNMIND_HOME", str(loop_dir))
        with pytest.raises(ValueError, match="private"):
            default_data_dir()
        with pytest.raises(ValueError, match="private"):
            Settings.load(loop_dir, create=False)
        with pytest.raises(ValueError, match="private"):
            sqlite_db_path(Settings(data_dir=loop_dir))
        with pytest.raises(ValueError, match="private"):
            sqlite_db_path(Settings(data_dir=tmp_path, db_path=str(loop_dir / "state.db")))
        with pytest.raises(ValueError, match="private"):
            open_readonly(Store, Settings(data_dir=loop_dir, storage_backend="sqlite"))


def test_doctor_deleted_cwd_and_scan_diff_ansi_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # resolve_doctor_project_root returns (None, None) when CWD no longer exists.
    class FakeStore:
        def find(self, *_a: object, **_k: object) -> list:
            return []

        def query(self, *_a: object, **_k: object) -> list:
            return []

    with monkeypatch.context() as mp:
        mp.setattr(Path, "cwd", classmethod(lambda _cls: (_ for _ in ()).throw(FileNotFoundError(2, "missing"))))
        assert resolve_doctor_project_root(FakeStore(), None) == (None, None)

    # scan_diff strips ANSI/control characters from symbol, path, file_change, and id.
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "false"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "tester@example.invalid"], check=True)
    target = repo / "app.py"
    target.write_text("def clean_fn():\n    return 1\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    target.write_text("def clean_fn():\n    return 2\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "edit"], check=True)

    store = Store(tmp_path / "scan-data", backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        note = store.snapshot(proj["id"], "chat://session/r68", "Discussed clean_fn.", kind="conversation")["id"]
        evil_sym = "clean_fn\x1b[31mRED\x1b[0m"
        store.remember(
            proj["id"],
            {
                "kind": "fact",
                "key": "k-r68",
                "content": "Note body about clean_fn",
            },
            [note],
            symbol_anchor={"path": "app.py", "symbol": evil_sym, "kind": "function", "body_hash": "a" * 64},
        )
        res = scan_diff(store, proj["id"], f"{base_sha}..HEAD", repo)
        text = res["text"]
        assert res["records"]
        assert "\x1b" not in text
        assert "\x07" not in text
        assert "RED" in text
    finally:
        store.close()


def test_scip_history_and_healing_handle_runtime_and_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8", newline="\n")
    if sys.platform != "win32" and getattr(os, "geteuid", lambda: 1)() != 0:
        build_dir = repo / "build"
        build_dir.mkdir()
        (build_dir / "compile_commands.json").write_text("[]", encoding="utf-8", newline="\n")
        try:
            os.chmod(build_dir, 0o000)
            assert scip_registry.find_compile_commands(repo) is None
            langs = scip_registry.detect_project_languages(repo)
            assert isinstance(langs, list)
        finally:
            os.chmod(build_dir, 0o700)

    orig_resolve = Path.resolve

    def sim_loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if "sim_loop" in self.parts or self.name == "sim_loop":
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    loop_root = tmp_path / "sim_loop"
    store = Store(tmp_path / "data", backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        app = create_app(store.settings, start_worker=False, store=store)
        client = TestClient(app, raise_server_exceptions=False)
        headers = {"Authorization": f"Bearer {store.settings.token}"}

        with monkeypatch.context() as mp:
            mp.setattr(Path, "resolve", sim_loop_resolve)

            assert scip_ingest.scip_to_file_analyses(ScipIndex(), loop_root) == {}
            with pytest.raises(ValueError, match="not registered"):
                scip_ingest._validate_registered_root(store, proj["id"], loop_root)

            assert scip_registry.find_compile_commands(loop_root) is None
            assert scip_registry.detect_project_languages(loop_root) == []

            with pytest.raises(ScipRunError, match="cannot be resolved"):
                scip_manager.run_indexer(store.settings, "scip-python", loop_root)

            # _path_indexer ignores symlink loops cleanly instead of raising RuntimeError.
            mp.setenv("PATH", str(loop_root))
            assert scip_manager._path_indexer("nonexistent-scip-bin") is None

            # ingest_history, importers, and POST /import fail closed with ValueError / HTTP 400 (not 500).
            with pytest.raises(ValueError, match="Invalid history path"):
                ingest_history.import_history(store, loop_root, proj["id"])
            with pytest.raises(ValueError, match="Invalid history path"):
                ingest_history.reparse_history_sources(store, loop_root, proj["id"])

            resp = client.post("/import", headers=headers, json={"path": str(loop_root)})
            assert resp.status_code == 400

            mp.setattr(
                importers,
                "get_importer",
                lambda *_a: {"name": "imp", "argv": [sys.executable], "timeout_seconds": 5, "output_limit_bytes": 1024},
            )
            with pytest.raises(ValueError, match="History does not exist"):
                run_converter_import(store, store.settings, loop_root, "imp")

            # quote_healing & snapshot_privacy tolerate symlink-loop roots cleanly.
            from cairnmind.memory.quote_healing_git import git_read_file, read_worktree_file
            from cairnmind.memory.sessions import SessionManager

            plan_res = plan_snapshot_healing(
                {"sources": [], "records": []},
                loop_root,
                origin_root=str(repo),
            )
            assert plan_res.skipped_reason == "not_a_git_repository"
            assert git_read_file(loop_root, "a" * 40, "app.py") is None
            assert read_worktree_file(loop_root, "app.py") is None
            assert "error" in SessionManager._target(str(loop_root), "codex")
            assert (
                SessionManager(store, store.settings)._recover_capture_target(
                    {"project_id": "p", "worktree": "w"},
                    {"path": str(loop_root), "client": "codex", "error": "Transcript EOF is unknown"},
                    9999999999.0,
                )
                is None
            )
            stale = resolve_snapshot_refs(
                {
                    "sources": [
                        {
                            "id": "s1",
                            "evidence_type": "git_ref",
                            "file_path": "app.py",
                            "commit_sha": "a" * 40,
                            "content_sha256": "b" * 64,
                        }
                    ]
                },
                loop_root,
            )
            assert len(stale) == 1
    finally:
        store.close()
