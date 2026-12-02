"""Release-gate Round 10 regression tests (#704-#709)."""
from __future__ import annotations

import json
import subprocess
import unicodedata
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.agents.subject import _not_own, mentions, missing_subject
from cairnmind.config import Settings
from cairnmind.memory.code_decisions import ingest_project_decisions, set_decision_source
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.quote_healing import heal_project_quotes, plan_snapshot_healing
from cairnmind.memory.quote_healing_apply import (
    HealOutcome,
    PlannedHealAction,
    _file_source,
    _relative_source_path,
)
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip import ingest
from cairnmind.scip.parsing import analyze_code
from cairnmind.storage import migration
from cairnmind.storage.storage_query import db_update_where
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.graph import safe_read_file_context
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import (
    MAX_UI_FILE_BYTES,
    resolve_safe_ui_file,
    safe_file_fingerprint,
    safe_read_ui_file,
)


def _sqlite_store(base_dir: Path) -> Store:
    data_dir = base_dir / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings, backend="sqlite")


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Cairnmind Dev")
    _git(repo, "config", "user.email", "dev@example.invalid")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# #704: Post-cutover migration target preservation + effective_ns persistence
# ---------------------------------------------------------------------------

def test_migration_preserves_target_sqlite_when_health_or_reload_fails(tmp_path: Path, monkeypatch) -> None:
    seed_dir = tmp_path / "seed"
    src_store = _sqlite_store(seed_dir)
    proj = src_store.add_project("alpha", str(tmp_path / "repo"))
    src = src_store.snapshot(pid := proj["id"], "doc.md", "Keep SQLite target safe", "document", {})
    src_store.remember(pid, {"kind": "decision", "content": "Keep SQLite target safe"}, [src["id"]])
    rows_by_col = {col: src_store.find(col) for col in migration.MIGRATION_COLLECTIONS}
    meta_rows = [r for r in src_store.find("devbrain_meta") if r.get("name") != "writer"]
    src_store.close()

    class _FakeArcadeBackend:
        backend_kind = "arcade"

        def collection_counts(self, _client):
            return {c: len(rows_by_col[c]) for c in migration.MIGRATION_COLLECTIONS}

        def iter_collection(self, _client, col, batch_size=1000):
            if rows_by_col[col]:
                yield list(rows_by_col[col])

        def find(self, col, where=None, *, columns=None, order_by=None, limit=None, distinct=False, reader=None):
            if col == "devbrain_meta":
                if isinstance(where, dict) and "name" in where:
                    return [r for r in meta_rows if r.get("name") == where["name"]]
                return list(meta_rows)
            return list(rows_by_col.get(col, []))

        def count(self, col, where=None):
            return len(rows_by_col.get(col, []))

    class _FakeArcadeStore:
        def __init__(self):
            self.backend = _FakeArcadeBackend()
            self.client = self
            self.not_writer = False
            self._writer_lost = False
            self._local = SimpleNamespace(lock_held=False)

        def query(self, _sql, params=None):
            if isinstance(params, dict) and params:
                vals = set(params.values())
                return [r for r in meta_rows if r.get("name") in vals]
            return list(meta_rows)

        def count(self, col, where=None):
            return len(rows_by_col.get(col, []))

        def held(self):
            return nullcontext()

        def close(self):
            pass

    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "arcade"
    settings.save()

    real_open = migration._open_store_for_backend
    monkeypatch.setattr(
        migration,
        "_open_store_for_backend",
        lambda st, *, backend, database=None, db_path=None: (
            (_FakeArcadeStore(), st)
            if backend == "arcade"
            else real_open(st, backend=backend, database=database, db_path=db_path)
        ),
    )
    monkeypatch.setattr(migration, "_check_arcade_server", lambda _st: {})
    monkeypatch.setattr(migration, "_source_size_bytes", lambda *_a, **_kw: 1024)

    # Case 1: evaluate_sqlite_health raises -> returns healthy=False diagnostic without dropping target DB.
    target_db = tmp_path / "custom-target.db"
    settings.db_path = str(target_db)
    settings.save()
    monkeypatch.setattr(migration, "_notify_service_reload", lambda _s: {"reloaded": False})
    monkeypatch.setattr(
        migration, "evaluate_sqlite_health", lambda _s: (_ for _ in ()).throw(RuntimeError("health boom")),
    )
    res = migration.migrate(settings, to="sqlite")
    assert res["migrated"] is True
    assert res["sqlite_health"] == {"healthy": False, "error": "health boom"}
    assert target_db.is_file()
    saved_cfg = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert saved_cfg["storage_backend"] == "sqlite"
    assert saved_cfg["db_path"] == str(target_db.resolve())

    # Case 2: _notify_service_reload raises after cutover -> target DB must NOT be unlinked!
    data_dir2 = tmp_path / "data2"
    target_db2 = tmp_path / "custom-target-2.db"
    settings2 = Settings.load(data_dir2, create=True)
    settings2.storage_backend = "arcade"
    settings2.db_path = str(target_db2)
    settings2.save()
    monkeypatch.setattr(
        migration, "_notify_service_reload", lambda _s: (_ for _ in ()).throw(RuntimeError("reload boom")),
    )
    with pytest.raises(RuntimeError, match="reload boom"):
        migration.migrate(settings2, to="sqlite")
    assert target_db2.is_file()
    assert not migration.migration_state_path(data_dir2).exists()
    assert not migration.migration_marker_path(data_dir2).exists()


def test_migration_persists_env_arcade_database_and_never_drops_on_post_cutover_error(tmp_path: Path, monkeypatch) -> None:
    src_store = _sqlite_store(tmp_path)
    src_store.add_project("alpha", str(tmp_path / "repo"))
    src_store.close()

    data_dir = tmp_path / "data"
    monkeypatch.setenv("CAIRNMIND_ARCADE_DATABASE", "env_target_ns")
    settings = Settings.load(data_dir, create=False)

    fake_arcade_rows: dict[str, list[dict]] = {c: [] for c in migration.MIGRATION_COLLECTIONS}
    fake_meta_rows: list[dict] = []
    dropped: list[str] = []

    class _FakeArcadeBackend:
        backend_kind = "arcade"

        def collection_counts(self, _client):
            return {c: len(fake_arcade_rows[c]) for c in migration.MIGRATION_COLLECTIONS}

        def wipe_all_collections(self, cols):
            for c in cols:
                fake_arcade_rows[c].clear()

        def import_migration_batch(self, col, rows):
            existing_ids = {r.get("id") for r in fake_arcade_rows[col] if r.get("id") is not None}
            fake_arcade_rows[col].extend(r for r in rows if r.get("id") not in existing_ids)

        def iter_collection(self, _client, col, batch_size=1000):
            if fake_arcade_rows[col]:
                yield list(fake_arcade_rows[col])

        def find(self, col, where=None, *, columns=None, order_by=None, limit=None, distinct=False, reader=None):
            if col == "devbrain_meta":
                return list(fake_meta_rows)
            return list(fake_arcade_rows.get(col, []))

        def upsert_meta_row(self, row):
            fake_meta_rows[:] = [r for r in fake_meta_rows if r.get("name") != row.get("name")]
            fake_meta_rows.append(row)

    class _FakeArcadeStore:
        def __init__(self):
            self.backend = _FakeArcadeBackend()
            self.client = self
            self.not_writer = False
            self._writer_lost = False
            self._local = SimpleNamespace(lock_held=False)

        def query(self, _sql, params=None):
            return list(fake_meta_rows)

        def close(self):
            pass

    real_open = migration._open_store_for_backend
    monkeypatch.setattr(
        migration,
        "_open_store_for_backend",
        lambda st, *, backend, database=None, db_path=None: (
            (_FakeArcadeStore(), st)
            if backend == "arcade"
            else real_open(st, backend=backend, database=database, db_path=db_path)
        ),
    )
    monkeypatch.setattr(migration, "_check_arcade_server", lambda _st: {"_database_exists": False})
    monkeypatch.setattr(migration, "_drop_created_arcade_database", lambda _s, ns: dropped.append(ns))
    monkeypatch.setattr(migration, "_archive_sqlite_file", lambda _p: None)
    monkeypatch.setattr(
        migration, "_notify_service_reload", lambda _s: (_ for _ in ()).throw(RuntimeError("post-cutover fail")),
    )

    with pytest.raises(RuntimeError, match="post-cutover fail"):
        migration.migrate(settings, to="server")

    assert dropped == []
    saved = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert saved["storage_backend"] == "arcade"
    assert saved["arcade_database"] == "env_target_ns"


def test_migration_resumed_cleanup_preserves_target_and_cutover_done_ignores_env(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()

    # Env var alone must not cause an uncommitted checkpoint to look cutover_done.
    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "arcade")
    env_loaded = Settings.load(data_dir, create=False)
    pre_cutover_state = {
        "migration_id": "m-pre",
        "direction": "sqlite_to_arcade",
        "status": "running",
        "cutover_done": False,
        "created_target_database": True,
    }
    assert migration._cutover_done(env_loaded, pre_cutover_state, "arcade") is False

    # Resumed cleanup after real cutover must set cutover_committed so _notify_service_reload error never drops target.
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    post_cfg = Settings.load(data_dir, create=False)
    post_cfg.storage_backend = "arcade"
    post_cfg.arcade_database = "resumed_ns"
    post_cfg.save()
    src_db = tmp_path / "source.db"
    src_db.write_bytes(b"sqlite")
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "m-post",
            "direction": "sqlite_to_arcade",
            "status": "verified",
            "cutover_done": True,
            "target_namespace": "resumed_ns",
            "created_target_database": True,
            "source_db_path": str(src_db),
            "started_at": "2026-12-02T00:00:00Z",
        },
    )
    dropped: list[str] = []
    monkeypatch.setattr(migration, "_archive_sqlite_file", lambda _p: None)
    monkeypatch.setattr(migration, "_drop_created_arcade_database", lambda _s, ns: dropped.append(ns))
    monkeypatch.setattr(
        migration, "_notify_service_reload", lambda _s: (_ for _ in ()).throw(RuntimeError("reload boom")),
    )
    with pytest.raises(RuntimeError, match="reload boom"):
        migration.migrate(Settings.load(data_dir, create=False), resume=True)
    assert dropped == []


# ---------------------------------------------------------------------------
# #705: Explicit Settings assignments clear _origin kept & environment overrides
# ---------------------------------------------------------------------------

def test_settings_explicit_assignment_persists_even_when_matching_env_override(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    seed = Settings.load(data_dir, create=True)
    seed.storage_backend = "sqlite"
    seed.arcade_database = "old_ns"
    seed.host = "127.0.0.1"
    seed.save()

    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "arcade")
    monkeypatch.setenv("CAIRNMIND_ARCADE_DATABASE", "env_ns")
    monkeypatch.setenv("CAIRNMIND_HOST", "0.0.0.0")

    loaded = Settings.load(data_dir, create=False)
    # Without explicit assignment, unchanged env overrides keep original config.json values.
    loaded.save()
    cfg1 = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg1["storage_backend"] == "sqlite"
    assert cfg1["arcade_database"] == "old_ns"
    assert cfg1["host"] == "127.0.0.1"

    # Explicit assignment of the exact env-matching value clears kept/environment tracking copy-on-write.
    loaded.storage_backend = "arcade"
    loaded.arcade_database = "env_ns"
    loaded.save()
    cfg2 = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg2["storage_backend"] == "arcade"
    assert cfg2["arcade_database"] == "env_ns"
    assert cfg2["host"] == "127.0.0.1"


def test_cli_init_backend_persists_when_matching_env_var(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "cli-data"
    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "sqlite")
    result = CliRunner().invoke(cli.app, ["--data-dir", str(data_dir), "init", "--backend", "sqlite"])
    assert result.exit_code == 0, result.output
    cfg = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["storage_backend"] == "sqlite"


# ---------------------------------------------------------------------------
# #706: Unified UI file gate across snapshot, fingerprint, and plan checks
# ---------------------------------------------------------------------------

def test_ui_gates_block_secret_ignored_symlink_oversize_and_foreign_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside.txt"
    outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

    (repo / "src").mkdir(parents=True)
    (repo / "src" / "safe.py").write_text("ANSWER = 42\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET_KEY=123456\n", encoding="utf-8")
    (repo / "key.pem").write_text("PRIVATE\n", encoding="utf-8")
    (repo / "ignored.py").write_text("IGNORED_SECRET = 1\n", encoding="utf-8")
    (repo / ".cairnmindignore").write_text("ignored.py\n", encoding="utf-8")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("x=1;\n", encoding="utf-8")
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (repo / ".cairnmind").mkdir()
    (repo / ".cairnmind" / "leak.txt").write_text("internal\n", encoding="utf-8")
    (repo / ".memory" / "cairnmind-published").mkdir(parents=True)
    (repo / ".memory" / "cairnmind-published" / "rec.json").write_text('{"secret":"1"}\n', encoding="utf-8")
    nfd_name = unicodedata.normalize("NFD", "Café.py")
    (repo / unicodedata.normalize("NFC", nfd_name)).write_text("CAFE = 1\n", encoding="utf-8")
    (repo / "huge.py").write_bytes(b"a" * (MAX_UI_FILE_BYTES + 1))
    try:
        (repo / "sym_out.py").symlink_to(outside)
        (repo / "sym_env.py").symlink_to(repo / ".env")
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    assert safe_file_fingerprint(repo, "src/safe.py")[0] is True
    # NFD input resolves against NFC on disk on macOS and all platforms cleanly.
    assert resolve_safe_ui_file(repo, nfd_name) is not None
    assert safe_file_fingerprint(repo, nfd_name)[0] is True

    for bad in (
        ".env",
        "key.pem",
        "ignored.py",
        "node_modules/pkg/index.js",
        ".git/config",
        ".cairnmind/leak.txt",
        ".memory/cairnmind-published/rec.json",
        "huge.py",
        "sym_out.py",
        "sym_env.py",
        str(outside),
        "C:\\Windows\\System32\\drivers\\etc\\hosts",
    ):
        assert safe_file_fingerprint(repo, bad) == (False, None), bad
        assert safe_read_ui_file(repo, bad) is None, bad

    # Direct callers of safe_read_file_context and LiveUiAdapter.file_context enforce secret/reserved/ignored/symlink gates.
    for blocked in (".env", ".memory/cairnmind-published/rec.json", "ignored.py", "sym_out.py", "sym_env.py"):
        with pytest.raises(HTTPException) as exc_info:
            safe_read_file_context(repo, blocked, 1, 10)
        assert exc_info.value.status_code == 403

    class _CtxStore:
        def resolve_project(self, _arg):
            return {"id": "p1", "root": str(repo)}

    adapter = LiveUiAdapter(_CtxStore(), None, UiEventBus())
    with pytest.raises(HTTPException) as exc_ctx:
        adapter.file_context(".memory/cairnmind-published/rec.json", 1, 10, project_arg="p1")
    assert exc_ctx.value.status_code == 403


def test_live_adapter_snapshot_gates_claims_and_plan_fingerprints(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_LINE", encoding="utf-8")
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "safe.py").write_text("SAFE = True\n", encoding="utf-8")
    (repo / ".env").write_text("TOKEN=secret_line\n", encoding="utf-8")
    (repo / "ignored.py").write_text("HIDDEN_QUOTE\n", encoding="utf-8")
    (repo / ".cairnmindignore").write_text("ignored.py\n", encoding="utf-8")
    try:
        (repo / "link_out.py").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    class _MockStore:
        backend_name = "sqlite"
        read_only = False

        def resolve_project(self, _arg):
            return {"id": "p1", "name": "demo", "root": str(repo)}

        def query(self, sql, params=None):
            if "FROM projects" in sql:
                return [{"id": "p1", "name": "demo", "root": str(repo)}]
            if "FROM project_roots" in sql:
                return [{"path": str(repo)}]
            if "FROM records" in sql:
                if "count(*)" in sql:
                    return [{"c": 5}]
                return [
                    {"id": "c-safe", "kind": "fact", "key": "k1", "content": "safe", "status": "confirmed", "version": 1, "source_ids": ["s-safe"], "metadata": {"evidence": "SAFE = True"}},
                    {"id": "c-env", "kind": "fact", "key": "k2", "content": "env", "status": "confirmed", "version": 1, "source_ids": ["s-env"], "metadata": {"evidence": "TOKEN=secret_line"}},
                    {"id": "c-ign", "kind": "fact", "key": "k3", "content": "ign", "status": "confirmed", "version": 1, "source_ids": ["s-ign"], "metadata": {"evidence": "HIDDEN_QUOTE"}},
                    {"id": "c-sym", "kind": "fact", "key": "k4", "content": "sym", "status": "confirmed", "version": 1, "source_ids": ["s-sym"], "metadata": {"evidence": "OUTSIDE_LINE"}},
                    {"id": "c-foreign", "kind": "fact", "key": "k5", "content": "for", "status": "confirmed", "version": 1, "source_ids": ["s-for"], "metadata": {"evidence": "OUTSIDE_LINE"}},
                    {"id": "c-gone", "kind": "fact", "key": "k6", "content": "gone", "status": "confirmed", "version": 1, "source_ids": ["s-gone"], "metadata": {"evidence": "x"}},
                ]
            if "FROM sources" in sql:
                return [
                    {"id": "s-safe", "uri": "src/safe.py", "kind": "code", "sha256": "a" * 64, "is_current": True, "metadata": {"path": "src/safe.py"}},
                    {"id": "s-env", "uri": ".env", "kind": "file", "sha256": "b" * 64, "is_current": False, "metadata": {"path": ".env"}},
                    {"id": "s-ign", "uri": "ignored.py", "kind": "code", "sha256": "c" * 64, "is_current": False, "metadata": {"path": "ignored.py"}},
                    {"id": "s-sym", "uri": "link_out.py", "kind": "code", "sha256": "d" * 64, "is_current": False, "metadata": {"path": "link_out.py"}},
                    {"id": "s-for", "uri": str(outside), "kind": "code", "sha256": "e" * 64, "is_current": False, "metadata": {"path": str(outside)}},
                    {"id": "s-gone", "uri": "deleted.py", "kind": "code", "sha256": "f" * 64, "is_current": False, "metadata": {"path": "deleted.py"}},
                ]
            if "FROM plans" in sql:
                return [{"id": "plan-1", "title": "P", "goal": "G", "status": "draft", "version": 1, "metadata": {"linked_files": ["src/safe.py", ".env", "ignored.py", "link_out.py"]}}]
            return []

    monkeypatch.setattr("cairnmind.memory.evidence.evidence_states", lambda *_a, **_kw: {})
    monkeypatch.setattr("cairnmind.memory.verification.capture_code_state", lambda *_a: {"branch": None, "head": None, "fingerprint": None})
    snap = LiveUiAdapter(_MockStore(), SimpleNamespace(), UiEventBus()).snapshot()
    claims = {c["id"]: c for c in snap["claims"]}
    assert claims["c-safe"]["current_disk_sha256"] != ""
    for blocked in ("c-env", "c-ign", "c-sym", "c-foreign"):
        assert claims[blocked]["current_disk_sha256"] == ""
    assert claims["c-foreign"]["source_path"] == ""
    assert claims["c-env"]["source_path"] == ""
    assert claims["c-ign"]["source_path"] == ""
    assert claims["c-sym"]["source_path"] == ""
    assert claims["c-gone"]["source_path"] == "deleted.py"
    assert claims["c-gone"]["drift_kind"] == "FILE_MISSING"
    fps = snap["plans"][0]["file_fingerprints"]
    assert "src/safe.py" in fps
    assert ".env" not in fps and "ignored.py" not in fps and "link_out.py" not in fps


# ---------------------------------------------------------------------------
# #707: Cross-root move & multi-root snapshot isolation in quote healing
# ---------------------------------------------------------------------------

def test_quote_healing_quarantines_move_into_nested_root_and_isolates_snapshot(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    sub = outer / "sub"
    c1 = _init_git_repo(outer, {"mod.py": "def f():\n    return 1\n", "sub/inner.py": "def g():\n    return 2\n"})

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("multi", str(outer))["id"]
        store.add_project_root(pid, str(sub))
        ingest.index_project(store, pid)

        canon_outer = canonical_disk_path(outer)
        src_row = store.snapshot(
            pid,
            str(canon_outer / "mod.py"),
            "def f():\n    return 1\n",
            "code",
            {"root": str(canon_outer), "relative_path": "mod.py", "git_commit": c1},
        )
        rec = store.remember(
            pid,
            {"kind": "fact", "content": "f returns 1", "metadata": {"evidence": "return 1", "root": str(canon_outer)}},
            [src_row["id"]],
        )

        # Move mod.py into registered nested subroot `sub/moved.py`.
        _git(outer, "mv", "mod.py", "sub/moved.py")
        _git(outer, "commit", "-qm", "move into nested subroot")

        plan_dry = heal_project_quotes(store, pid, worktree=outer, dry_run=True)
        stale_items = plan_dry["stale_ref"]
        assert len(stale_items) == 1
        assert stale_items[0]["strategy"] == "moved_outside_worktree_scope"
        assert stale_items[0]["requires_intervention"] is True
        assert stale_items[0]["new_path"] is None

        # Non-dry-run Phase 3 persistence also keeps moved-out-of-scope records quarantined cleanly.
        applied = heal_project_quotes(store, pid, worktree=outer, dry_run=False)
        assert len(applied["stale_ref"]) == 1
        assert len(applied["healed"]) == 0
        persisted = next(r for r in store.list_records(pid) if r["id"] == rec["id"])
        qref = (persisted.get("metadata") or {}).get("quote_ref") or {}
        assert qref["status"] == "stale_ref"
        assert qref["strategy"] == "moved_outside_worktree_scope"
        assert qref["target_path"] is None

        # Multi-root snapshot healing must isolate outer from inner sources/records (including without quote_ref).
        canon_sub = canonical_disk_path(sub)
        snapshot_payload = {
            "sources": [
                {"id": "s-outer", "kind": "code", "content": "def f():\n    return 1\n", "metadata": {"root": str(canon_outer), "relative_path": "mod.py", "git_commit": c1}},
                {"id": "s-inner", "kind": "code", "content": "def g():\n    return 2\n", "metadata": {"root": str(canon_sub), "relative_path": "inner.py", "git_commit": c1}},
                {"id": "s-outer-in-sub", "kind": "code", "content": "def g():\n    return 2\n", "metadata": {"root": str(canon_outer), "relative_path": "sub/inner.py", "git_commit": c1}},
            ],
            "records": [
                {"id": rec["id"], "kind": "fact", "version": 1, "source_ids": ["s-outer"], "metadata": {"evidence": "return 1", "root": str(canon_outer)}},
                {"id": "rec-inner", "kind": "fact", "version": 1, "source_ids": ["s-inner"], "metadata": {"evidence": "return 2", "root": str(canon_sub)}},
                {"id": "rec-nested-no-ref", "kind": "fact", "version": 1, "source_ids": ["s-outer-in-sub"], "metadata": {"evidence": "return 2", "root": str(canon_outer)}},
            ],
        }
        snap_plan = plan_snapshot_healing(snapshot_payload, outer)
        by_rec = {a.record_id: a for a in snap_plan.actions}
        assert "rec-inner" not in by_rec
        assert "rec-nested-no-ref" not in by_rec
        assert by_rec[rec["id"]].outcome.strategy == "moved_outside_worktree_scope"

        # Case-insensitive nested root isolation for portable Windows origins (`C:\Repo\Sub` vs lowercase `sub/inner.py`).
        win_payload = {
            "sources": [
                {"id": "w-sub", "kind": "code", "content": "def g():\n    return 2\n", "metadata": {"root": "C:\\Repo\\Sub", "relative_path": "inner.py", "git_commit": c1}},
                {"id": "w-outer", "kind": "code", "content": "def g():\n    return 2\n", "metadata": {"root": "C:\\Repo", "relative_path": "sub/inner.py", "git_commit": c1}},
            ],
            "records": [
                {"id": "rec-win-nested", "kind": "fact", "version": 1, "source_ids": ["w-outer"], "metadata": {"evidence": "return 2", "root": "C:\\Repo"}},
            ],
        }
        win_plan = plan_snapshot_healing(win_payload, outer, origin_root="C:\\Repo")
        assert all(a.record_id != "rec-win-nested" for a in win_plan.actions)

        # Mismatched source root rejected even when relative_path looks valid.
        assert _relative_source_path(snapshot_payload["sources"][1], [str(canon_outer)]) is None

        # Defense-in-depth in _file_source rejects existing current source from wrong root.
        store.snapshot(
            pid,
            str(canon_outer / "owned_by_sub.py"),
            "x = 1\n",
            "code",
            {"root": str(canon_sub), "relative_path": "owned_by_sub.py"},
        )
        dummy_action = PlannedHealAction(
            record_id=rec["id"],
            expected_version=1,
            old_source_id=src_row["id"],
            new_file_content="x = 1\n",
            new_file_kind="code",
            outcome=HealOutcome(
                status="healed", ref_status="healed", stale_ref=False, validation_status="valid",
                requires_intervention=False, old_path="mod.py", new_path="owned_by_sub.py",
                old_commit_sha=c1, new_commit_sha="head", old_line_start=1, old_line_end=1,
                new_line_start=1, new_line_end=1, quote_sha256="0" * 64,
            ),
        )
        with store.transaction() as tx:
            existing, allowed = _file_source(tx, pid, canon_outer, dummy_action, {})
        assert (existing, allowed) == (None, False)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #708: Worktree-scoped ADR anchoring & evidence resolution
# ---------------------------------------------------------------------------

def test_adr_anchoring_and_evidence_states_stay_scoped_to_owning_worktree(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    (wt1 / "src").mkdir(parents=True)
    (wt1 / "docs" / "adr").mkdir(parents=True)
    (wt2 / "src").mkdir(parents=True)
    (wt2 / "docs" / "adr").mkdir(parents=True)

    wt1_mod = wt1 / "src" / "mod.py"
    wt1_adr = wt1 / "docs" / "adr" / "0001-rule.md"
    wt2_mod = wt2 / "src" / "mod.py"
    wt2_adr = wt2 / "docs" / "adr" / "0001-rule.md"

    wt1_mod.write_text("def owned_in_wt1():\n    return 1\n", encoding="utf-8", newline="\n")
    wt1_adr.write_text("---\nsymbols: [\"src/mod.py:owned_in_wt1\"]\n---\n# ADR 1\n\n## Decision\nKeep wt1 isolated.\n", encoding="utf-8", newline="\n")
    wt2_mod.write_text("def other_fn():\n    return 2\n", encoding="utf-8", newline="\n")
    wt2_adr.write_text("---\nsymbols: [\"src/mod.py:owned_in_wt1\"]\n---\n# ADR 1\n\n## Decision\nKeep wt2 isolated too.\n", encoding="utf-8", newline="\n")

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("worktrees", str(wt1))["id"]
        store.add_project_root(pid, str(wt2))
        set_decision_source(store, pid, "adr")

        s_wt1_mod = store.snapshot(pid, str(canonical_disk_path(wt1_mod)), wt1_mod.read_text(), "code", {"root": str(canonical_disk_path(wt1)), "relative_path": "src/mod.py"})
        s_wt1_adr = store.snapshot(pid, str(canonical_disk_path(wt1_adr)), wt1_adr.read_text(), "document", {"root": str(canonical_disk_path(wt1)), "relative_path": "docs/adr/0001-rule.md"})
        s_wt2_mod = store.snapshot(pid, str(canonical_disk_path(wt2_mod)), wt2_mod.read_text(), "code", {"root": str(canonical_disk_path(wt2)), "relative_path": "src/mod.py"})
        s_wt2_adr = store.snapshot(pid, str(canonical_disk_path(wt2_adr)), wt2_adr.read_text(), "document", {"root": str(canonical_disk_path(wt2)), "relative_path": "docs/adr/0001-rule.md"})

        indexed = {
            canonical_disk_path(wt1_mod): {"root": str(canonical_disk_path(wt1)), "source": s_wt1_mod, "analysis": analyze_code(Path("src/mod.py"), wt1_mod.read_text())},
            canonical_disk_path(wt1_adr): {"root": str(canonical_disk_path(wt1)), "source": s_wt1_adr, "analysis": None},
            canonical_disk_path(wt2_mod): {"root": str(canonical_disk_path(wt2)), "source": s_wt2_mod, "analysis": analyze_code(Path("src/mod.py"), wt2_mod.read_text())},
            canonical_disk_path(wt2_adr): {"root": str(canonical_disk_path(wt2)), "source": s_wt2_adr, "analysis": None},
        }
        out = ingest_project_decisions(store, pid, indexed)
        assert out["created"] == 2

        recs = store.list_records(pid)
        by_root = {(rec.get("metadata") or {}).get("root"): rec for rec in recs}
        wt1_meta = by_root[str(canonical_disk_path(wt1))].get("metadata") or {}
        wt2_meta = by_root[str(canonical_disk_path(wt2))].get("metadata") or {}
        assert wt1_meta.get("symbol") == "owned_in_wt1"
        assert (wt1_meta.get("symbol_anchor") or {}).get("symbol") == "owned_in_wt1"
        assert wt2_meta.get("symbol") is None
        assert wt2_meta.get("symbol_anchor") is None

        # Evidence state: delete wt1's mod.py (deactivate current source) while wt2 still has current src/mod.py.
        # A symbol-anchored record owned by wt1 must report orphaned, NOT borrow wt2's current source.
        sym_hash = wt1_meta["symbol_anchor"]["body_hash"]
        old_wt1_gone = store.snapshot(
            pid,
            str(canonical_disk_path(wt1 / "src" / "only_wt1.py")),
            "def fn_x():\n    return 10\n",
            "code",
            {"root": str(canonical_disk_path(wt1)), "relative_path": "src/shared.py"},
        )
        # Deactivate wt1's source cleanly and create current source at same relative path ONLY in wt2.
        with store.transaction() as tx:
            db_update_where(tx, "sources", set_fields={"is_current": False}, where={"id": old_wt1_gone["id"]})
        _ = store.snapshot(
            pid,
            str(canonical_disk_path(wt2 / "src" / "shared.py")),
            "def fn_x():\n    return 10\n",
            "code",
            {"root": str(canonical_disk_path(wt2)), "relative_path": "src/shared.py"},
        )
        wt1_rec = store.remember(
            pid,
            {"kind": "decision", "content": "fn_x rule", "metadata": {"root": str(canonical_disk_path(wt1))}},
            [old_wt1_gone["id"]],
            symbol_anchor={"path": "src/shared.py", "symbol": "fn_x", "kind": "function", "body_hash": sym_hash},
        )
        states = evidence_states(store, pid, [wt1_rec])
        assert states[wt1_rec["id"]]["evidence_state"] == "orphaned"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #709: Subject _not_own across project_roots, segment boundaries, and NFC
# ---------------------------------------------------------------------------

def test_subject_not_own_covers_secondary_roots_segment_boundaries_and_nfc(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    apple_dir = tmp_path / "apple"
    wt2 = tmp_path / "wt2"
    cafe_nfd = unicodedata.normalize("NFD", "Cafe\u0301Service")
    cafe_nfc = unicodedata.normalize("NFC", cafe_nfd)

    (app_root / "main").mkdir(parents=True)
    (apple_dir / "billingcore").mkdir(parents=True)
    (wt2 / "telemetryhub").mkdir(parents=True)
    (wt2 / cafe_nfc).mkdir(parents=True)

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("alpha", str(app_root))["id"]
        store.add_project_root(pid, str(wt2))

        # Sibling `/apple/billingcore/mod.py` must NOT satisfy `/app` via raw string prefix!
        store.snapshot(pid, str(apple_dir / "billingcore" / "mod.py"), "x=1", "code", {"root": str(apple_dir)})
        assert _not_own(store, pid, ["BillingCore"], ["main logic"], False) == ["BillingCore"]

        # Directory in registered secondary worktree wt2 MUST count as own!
        store.snapshot(pid, str(wt2 / "telemetryhub" / "cli.py"), "x=1", "code", {"root": str(canonical_disk_path(wt2))})
        assert _not_own(store, pid, ["TelemetryHub", "wt2"], ["main logic"], False) == []

        # NFD / NFC spelling differences in directory / term match cleanly across mentions, missing_subject, & SQLite!
        assert mentions(unicodedata.normalize("NFD", "Café"), "Café") is True
        assert missing_subject("What is Cafe\u0301 port?", ["The Café port is 8080."]) == []
        store.snapshot(pid, str(wt2 / cafe_nfc / "routes.py"), "x=1", "code", {"root": str(canonical_disk_path(wt2))})
        assert _not_own(store, pid, [cafe_nfd], ["main logic"], False) == []

        # Non-ASCII uppercase directory in SQLite (Żółć) matches cleanly without ASCII LOWER() limitation.
        zolc_dir = wt2 / "ŻółćMod"
        zolc_dir.mkdir(parents=True)
        store.snapshot(pid, str(zolc_dir / "mod.py"), "x=1", "code", {"root": str(canonical_disk_path(wt2))})
        assert _not_own(store, pid, ["ŻółćMod"], ["main logic"], False) == []

        # Portable Windows NFD vs NFC paths on any OS.
        win_pid = store.add_project("win_p", str(tmp_path / "win_local"))["id"]
        with store.transaction() as tx:
            db_update_where(tx, "projects", set_fields={"root": "C:\\Repo"}, where={"id": win_pid})
            db_update_where(tx, "project_roots", set_fields={"path": "C:\\Repo"}, where={"project_id": win_pid})
        store.snapshot(win_pid, "C:\\Repo\\Cafe\u0301\\sub\\app.py", "x=1", "code", {"root": "C:\\Repo"})
        assert _not_own(store, win_pid, ["Café"], ["main logic"], False) == []
    finally:
        store.close()
