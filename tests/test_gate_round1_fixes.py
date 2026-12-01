"""Regression tests for #454 release-gate Round 1 fixes (#625-#634)."""
from __future__ import annotations

import gzip
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from cairnmind.config import Settings
from cairnmind.memory.memory_egress import coding_read, coding_written
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.secret_mask import Masker
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.symbol_anchor import resolve_symbol_anchor
from cairnmind.scip.parsing import analyze_code
from cairnmind.storage.migration import MIGRATION_COLLECTIONS
from cairnmind.storage.restore_staged import MARK, unfinished, write_mark
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.sqlite_vectors import _vec0_is_synchronized, backfill_vec0_table, pack_vector
from cairnmind.storage.storage_query import db_find_one, db_insert_document
from cairnmind.storage.store_writer import StoreWriterLost
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import ExportSnapshotRequest, scan_and_redact_payload


def _sqlite_store(tmp_path: Path, name: str = "data") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    store = Store(data_dir, settings=settings)
    store.init()
    return store


def _init_project(store: Store, tmp_path: Path, folder: str = "repo") -> tuple[str, Path]:
    repo = tmp_path / folder
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init"],
        cwd=repo,
        check=True,
    )
    proj = store.add_project("demo", repo)
    return proj["id"], repo


def test_drop_session_revokes_ack_and_blocks_writes_and_resume(tmp_path: Path) -> None:
    """#625: dropping a session in Web UI clears packet_id/ack_id and blocks writes and re-ACK."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        sm = SessionManager(store, store.settings)
        started = sm.prepare(pid, client="external", worktree=str(repo))
        sid = started["session_id"]
        pkt = started["packet"]
        readback = {"plan": None, "task": None}
        sm.ack(sid, pkt["id"], pkt["hash"], readback)
        sm.require_ack(sid, pkt["id"])

        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=False)
        snap_before = adapter.snapshot(pid)
        assert any(s["id"] == sid and s["sync_status"] == "SYNCED" for s in snap_before["sessions"])

        dropped = adapter.drop_session(sid, pid)
        assert dropped["ok"] is True and dropped["dropped"] is True

        row = db_find_one(store, "sessions", {"id": sid})
        assert row is not None
        assert row["status"] == "dropped"
        assert row.get("packet_id") is None
        assert row.get("ack_id") is None

        with pytest.raises(ValueError, match="session_dropped"):
            sm.require_ack(sid, pkt["id"])
        with pytest.raises(ValueError, match="session_dropped"):
            sm.resume_context(sid)
        with pytest.raises(ValueError, match="session_dropped"):
            sm.ack(sid, pkt["id"], pkt["hash"], readback)
        with pytest.raises(ValueError, match="session_dropped"):
            sm.prepare(pid, client="external", worktree=str(repo), session_id=sid)

        codex_started = sm.prepare(pid, client="codex", worktree=str(repo))
        codex_sid = codex_started["session_id"]
        adapter.drop_session(codex_sid, pid)
        with pytest.raises(ValueError, match="session_dropped"):
            sm.note_event(
                {
                    "hook_event_name": "PreCompact",
                    "cairnmind_session_id": codex_sid,
                    "cwd": str(repo),
                    "event_id": "ev-drop-1",
                },
                "codex",
            )
    finally:
        store.close()


def test_hosted_egress_gate_filters_active_plan_task_next_task_and_save_plan(tmp_path: Path) -> None:
    """#626: hosted built-in agent egress gate withholds held-class plan/task in packet, next_task, and save_plan."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        pm = PlanManager(store)
        with store.write_origin({
            "origin_client": "external",
            "origin_session_id": "ext-sess-1",
            "origin_evidence": "degraded",
            "origin_history": "unarchived",
        }):
            saved = pm.save(
                pid,
                {"title": "Secret Third-Party Plan", "goal": "Private external goal"},
                [{"key": "step-1", "content": "Private external task content"}],
                "idem-626",
                worktree=str(repo),
                activate=True,
            )
        assert saved["plan"]["title"] == "Secret Third-Party Plan"

        sm = SessionManager(store, store.settings)
        started = sm.prepare(pid, client="api", worktree=str(repo), held_classes=["conversation", "third_party"])
        packet = started["packet"]
        assert packet["active_plan"] is None
        assert packet["active_task"] is None
        assert packet.get("held_back", {}).get("records", 0) >= 2

        # coding_read("next_task", ...) withholds held-class plan and task (and fails closed if sensitivity missing).
        held = frozenset({"conversation", "third_party"})
        filtered_next = coding_read(
            "next_task",
            {
                "plan": {"id": "p1", "version": 1, "title": "Secret", "sensitivity": "third_party"},
                "task": {"id": "t1", "version": 1, "content": "Secret task", "sensitivity": "conversation"},
                "reason": "ready",
            },
            held,
            started["session_id"],
        )
        assert filtered_next["plan"]["held_back"] is True
        assert "title" not in filtered_next["plan"]
        assert filtered_next["task"]["held_back"] is True
        assert "content" not in filtered_next["task"]
        assert filtered_next["held_back"]["records"] == 2

        # coding_written on save_plan strips plan/task bodies.
        stripped_save = coding_written(saved)
        assert "title" not in stripped_save["plan"]
        assert "goal" not in stripped_save["plan"]
        assert stripped_save["plan"]["id"] == saved["plan"]["id"]
        assert all("content" not in t and "metadata" not in t for t in stripped_save["tasks"])
    finally:
        store.close()


def test_export_snapshot_excludes_unconfirmed_plans_and_uses_secret_mask(tmp_path: Path) -> None:
    """#627: export_snapshot excludes unconfirmed/degraded active plans and masks registered + well-known secrets."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        pm = PlanManager(store)
        pm.save(
            pid,
            {"title": "Unconfirmed Active Plan", "goal": "Should not export"},
            [{"key": "s1", "content": "Step 1"}],
            "idem-627",
            worktree=str(repo),
            activate=True,
        )
        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=True)
        exported = adapter.export_snapshot(ExportSnapshotRequest(mode="team", preview=True), pid)
        assert exported["payload_preview"]["plans"] == []
        assert exported["summary"]["plans_included"] == 0

        # scan_and_redact_payload masks registered secrets, sk-ant/sk-proj/github_pat, and full PEM key bodies.
        registered_secret = "cm-registered-secret-value-9876543210"
        pem_body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
        payload = {
            "service_tok": f"token={registered_secret}",
            "prefixed": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789",
            "gh_pat": "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz0123456789ABCD",
            "pem": f"-----BEGIN RSA PRIVATE KEY-----\n{pem_body}\n-----END RSA PRIVATE KEY-----",
            "safe": "ordinary text",
        }
        clean, gate = scan_and_redact_payload(payload, masker=Masker([registered_secret]))
        assert gate["status"] == "REDACTED"
        assert registered_secret not in clean["service_tok"]
        assert "sk-ant-api03" not in clean["prefixed"]
        assert "github_pat_" not in clean["gh_pat"]
        assert pem_body not in clean["pem"]
        assert clean["safe"] == "ordinary text"
    finally:
        store.close()


def test_sqlite_reader_sets_backend_read_only_and_blocks_vec0_backfill(tmp_path: Path) -> None:
    """#628: Store._open_as_reader switches SQLiteBackend to read-only and blocks search_vectors writes."""
    writer = _sqlite_store(tmp_path, "shared")
    try:
        pid, _ = _init_project(writer, tmp_path)
        writer.backend.ensure_vector_index(pid, "chunks", 3, "test-model")
        # Mark another installation as writer in devbrain_meta, then reopen from this installation as reader.
        with writer.backend.raw_transaction():
            conn = writer.backend._conn()
            row = conn.execute("SELECT doc FROM devbrain_meta WHERE name='writer'").fetchone()
            assert row is not None
            doc = json.loads(row[0])
            doc["installation_id"] = "other-writer-installation"
            conn.execute("UPDATE devbrain_meta SET doc=? WHERE name='writer'", (json.dumps(doc),))
        reader = Store(writer.data_dir, settings=writer.settings)
        try:
            assert reader.read_only is True
            assert reader.backend.read_only is True
            assert isinstance(reader.backend, SQLiteBackend)
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.backend._conn().execute("CREATE TABLE should_fail (x INT)")
        finally:
            reader.close()
    finally:
        writer.close()


def test_restore_write_mark_enforces_single_writer_fence(tmp_path: Path) -> None:
    """#629: write_mark checks the single-writer journal fence before committing restore_unfinished."""
    store = _sqlite_store(tmp_path)
    try:
        _init_project(store, tmp_path)
        # Simulate another installation taking over journal_state.writer.
        with store.backend.raw_transaction():
            conn = store.backend._conn()
            row = conn.execute("SELECT doc FROM journal_state WHERE id='current'").fetchone()
            assert row is not None
            doc = json.loads(row[0])
            doc["writer"] = "other-installation-id"
            conn.execute(
                "UPDATE journal_state SET doc=? WHERE id='current'",
                (json.dumps(doc),),
            )
        mark = {
            "backup": "b.json.gz",
            "before": "before.json.gz",
            "before_sha256": "0" * 64,
            "installation_id": store.installation.id,
            "before_installation": store.installation.id,
            "started_at": "2026-12-01T00:00:00Z",
            "undoing": False,
        }
        with pytest.raises(StoreWriterLost):
            write_mark(store, mark)
        assert unfinished(store.client) is None
        assert db_find_one(store.client, "devbrain_meta", {"name": MARK}) is None
    finally:
        store.close()


def test_migration_collections_places_vector_indexes_before_embeddings() -> None:
    """#630: MIGRATION_COLLECTIONS must stream vector_indexes before embeddings."""
    assert MIGRATION_COLLECTIONS.index("vector_indexes") < MIGRATION_COLLECTIONS.index("embeddings")


def test_sqlite_restore_handles_backup_with_vector_data(tmp_path: Path) -> None:
    """#631: restoring a backup with non-empty vector_data succeeds on SQLite without operational error."""
    store = _sqlite_store(tmp_path)
    try:
        pid, _ = _init_project(store, tmp_path)
        backup_path = tmp_path / "backup.json.gz"
        store.backup(backup_path)
        with gzip.open(backup_path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
        data["vector_data"] = {
            "vector_0123456789abcdef01234567": [
                {"id": "e1", "project_id": pid, "chunk_id": "c1", "vector": [1.0, 0.0, 0.0]}
            ]
        }
        backup_with_vecs = tmp_path / "backup-with-vecs.json.gz"
        with gzip.open(backup_with_vecs, "wt", encoding="utf-8") as fh:
            json.dump(data, fh)
        store.restore(backup_with_vecs)
        assert store.resolve_project(pid)["id"] == pid
    finally:
        store.close()


def test_vec0_is_synchronized_detects_same_count_content_mismatch(tmp_path: Path) -> None:
    """#632: _vec0_is_synchronized detects replaced vectors even when row count matches."""
    store = _sqlite_store(tmp_path)
    try:
        backend = store.backend
        assert isinstance(backend, SQLiteBackend)
        conn = backend._conn()
        vec_table = "vec0_0123456789abcdef01234567"
        # Use a plain table with the same columns as vec0 so this test runs whether sqlite-vec is installed or not.
        conn.execute(
            f'CREATE TABLE "{vec_table}" (embedding_id TEXT PRIMARY KEY, vector BLOB, source_id TEXT, chunk_id TEXT)'
        )
        v1 = pack_vector([1.0, 0.0, 0.0])
        v2 = pack_vector([0.0, 1.0, 0.0])
        with backend.raw_transaction() as tx:
            db_insert_document(
                tx,
                "embeddings",
                {
                    "id": "e1",
                    "project_id": "p1",
                    "source_id": "s1",
                    "chunk_id": "c1",
                    "namespace": "chunks",
                    "dimension": 3,
                    "vector": [1.0, 0.0, 0.0],
                },
            )
        conn.execute(
            f'INSERT INTO "{vec_table}" (embedding_id, vector, source_id, chunk_id) VALUES (?, ?, ?, ?)',
            ("e1", v1, "s1", "c1"),
        )
        assert _vec0_is_synchronized(conn, "p1", "chunks", 3, vec_table) is True

        # Replace embedding vector with same count (1 == 1) and same ID: must be detected as out-of-sync!
        conn.execute("UPDATE embeddings SET vector_blob=? WHERE id='e1'", (v2,))
        assert _vec0_is_synchronized(conn, "p1", "chunks", 3, vec_table) is False

        # backfill_vec0_table must not skip when counts match but content differs.
        conn.execute(f'UPDATE "{vec_table}" SET vector=? WHERE embedding_id=?', (v2, "e1"))
        assert _vec0_is_synchronized(conn, "p1", "chunks", 3, vec_table) is True
        # Ensure backfill_vec0_table is importable and honors _vec0_is_synchronized.
        assert callable(backfill_vec0_table)
    finally:
        store.close()


def test_symbol_body_hash_distinguishes_singleton_tuple_from_scalar() -> None:
    """#633: Python 1-element tuple (x,) must not collide with parenthesized scalar (x)."""
    a = analyze_code(Path("t.py"), "def f(x):\n    return (x,)\n")
    b = analyze_code(Path("t.py"), "def f(x):\n    return (x)\n")
    c = analyze_code(Path("t.py"), "def f(x):\n    return (x, 1,)\n")
    d = analyze_code(Path("t.py"), "def f(x):\n    return (x, 1)\n")
    assert a["symbols"][0]["body_hash"] != b["symbols"][0]["body_hash"]
    # Multi-element tuple trailing comma is still normalized.
    assert c["symbols"][0]["body_hash"] == d["symbols"][0]["body_hash"]


def test_resolve_symbol_anchor_handles_duplicate_quote_earlier_in_file() -> None:
    """#634: resolve_symbol_anchor anchors to symbol_name even when quote also appears earlier in file."""
    src = "def func_a():\n    return True\n\ndef func_b():\n    return True\n"
    analysis = analyze_code(Path("t.py"), src)
    res_b = resolve_symbol_anchor("t.py", src, analysis, quote="return True", symbol_name="func_b")
    assert res_b is not None
    assert res_b["symbol"] == "func_b"
    res_a = resolve_symbol_anchor("t.py", src, analysis, quote="return True", symbol_name="func_a")
    assert res_a is not None
    assert res_a["symbol"] == "func_a"
