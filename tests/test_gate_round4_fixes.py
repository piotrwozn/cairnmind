"""Regression tests for #454 release-gate Round 4 fixes (#657-#661)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cairnmind.config import Settings, resolved_backend
from cairnmind.memory.confirmation_upgrade import META_NAME, mark_confirmed_before_rule
from cairnmind.storage import migration, sqlite_vectors, store_jobs, store_writer
from cairnmind.storage.arcade import ArcadeClient
from cairnmind.storage.database_mode import connect_only
from cairnmind.storage.storage_query import db_delete_where, db_find_one
from cairnmind.storage.store_writer import StoreWriterLost
from cairnmind.store import Store, StoreMoved
from cairnmind.terminal.inspector_api import create_inspector_router, event_stream


def _sqlite_settings(data_dir: Path, *, db_path: str = "", pinned: bool = True) -> Settings:
    settings = Settings.load(data_dir, create=True)
    settings.knowledge_agent = "disabled"
    if pinned:
        settings.storage_backend = "sqlite"
    if db_path:
        settings.db_path = db_path
    settings.save()
    return Settings.load(data_dir, create=False)


def _init_project(store: Store, tmp_path: Path, folder: str = "repo") -> str:
    repo = tmp_path / folder
    repo.mkdir(parents=True, exist_ok=True)
    return store.add_project("demo", repo)["id"]


def test_unpinned_arcade_to_sqlite_interrupted_migration_keeps_arcade_until_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#657: creating state.db before cutover does not flip unpinned resolved_backend or block abort."""
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.knowledge_agent = "disabled"
    settings.save()
    unpinned = Settings.load(data_dir, create=False)
    assert unpinned.storage_backend == "" and unpinned.db_path == ""
    assert resolved_backend(unpinned) == "arcade"

    # Simulate partial target SQLite creation before Step 5 cutover.
    partial_store = Store(data_dir, backend="sqlite", settings=unpinned)
    partial_store.close()
    assert (data_dir / "state.db").is_file()

    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "mid-copy",
            "direction": "arcade_to_sqlite",
            "status": "running",
            "started_at": "2026-12-01T12:00:00+00:00",
            "target_db_path": str(data_dir / "state.db"),
            "cutover_done": False,
            "completed_collections": [],
            "rows_copied": {},
        },
    )
    migration._atomic_write_json(
        migration.migration_marker_path(data_dir),
        {"migration_id": "mid-copy", "direction": "arcade_to_sqlite"},
    )

    # Inference stays pinned to source until cutover finishes, even without arcade/databases/.
    assert resolved_backend(Settings.load(data_dir, create=False)) == "arcade"

    # Resuming must not falsely take the post-cutover cleanup branch on unpinned config.
    monkeypatch.setattr(migration, "_open_store_for_backend", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        migration.migrate(Settings.load(data_dir, create=False), resume=True)

    aborted = migration.abort_migration(Settings.load(data_dir, create=False))
    assert aborted["aborted"] is True and aborted["cleaned_target"] is True
    assert not (data_dir / "state.db").exists()
    assert resolved_backend(Settings.load(data_dir, create=False)) == "arcade"


def test_preflight_failure_cleans_newly_created_target_sqlite_and_keeps_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#657: failed preflight removes newly created target state.db and leaves unpinned backend unchanged."""
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.knowledge_agent = "disabled"
    settings.save()
    unpinned = Settings.load(data_dir, create=False)

    fake_source = SimpleNamespace(
        client=object(),
        backend=SimpleNamespace(collection_counts=lambda _c: {}),
        held=lambda: migration.ExitStack(),
        close=lambda: None,
    )

    def fake_open(s: Settings, *, backend: str, database: str | None = None, db_path: str | None = None):
        if backend == "arcade":
            return fake_source, s
        real_target = Store(s.data_dir, backend="sqlite", settings=replace(s, storage_backend="sqlite", db_path=db_path or ""))
        real_target.not_writer = "other-writer"
        return real_target, real_target.settings

    monkeypatch.setattr(migration, "_open_store_for_backend", fake_open)
    monkeypatch.setattr(migration, "_source_size_bytes", lambda *a, **k: 1024)

    with pytest.raises(migration.MigrationRefused) as exc:
        migration.migrate(unpinned, to="sqlite", force=True)
    assert exc.value.code == "target_not_writer"
    assert not (data_dir / "state.db").exists()
    assert not migration.is_migration_in_progress(data_dir)
    assert resolved_backend(Settings.load(data_dir, create=False)) == "arcade"


@pytest.mark.arcade
def test_unpinned_sqlite_to_arcade_interrupted_migration_preserves_backend_and_resumes(
    tmp_path: Path, arcade_test_engine
) -> None:
    """#657: unpinned sqlite -> arcade crash keeps resolved_backend='sqlite', supports abort, and resumes full copy."""
    _engine_settings, prefix, _template = arcade_test_engine
    data_dir = tmp_path / "unpinned-mig"
    settings = Settings.load(data_dir, create=True)
    settings.knowledge_agent = "disabled"
    settings.arcade_database = f"{prefix}_{uuid4().hex[:10]}"
    settings.save()
    assert settings.storage_backend == ""

    # Initialize SQLite without pinning storage_backend in config.json.
    sqlite_store = Store(data_dir, backend="sqlite", settings=settings)
    pid = _init_project(sqlite_store, tmp_path, folder="repo-mig")
    src = sqlite_store.snapshot(pid, "note://mig", "Round 4 migration check", "note")
    sqlite_store.remember(pid, {"kind": "fact", "key": "mig-key", "content": "Unpinned migration stays resumable."}, [src["id"]])
    sqlite_store.close()

    unpinned = Settings.load(data_dir, create=False)
    assert unpinned.storage_backend == "" and resolved_backend(unpinned) == "sqlite"

    def crash_on_first_batch(collection: str, count: int) -> None:
        raise KeyboardInterrupt(f"interrupted at {collection}:{count}")

    with pytest.raises(KeyboardInterrupt):
        migration.migrate(unpinned, to="server", on_batch_written=crash_on_first_batch)

    probe_after = ArcadeClient(replace(unpinned, storage_backend="arcade"))
    try:
        assert probe_after.database_exists()
    finally:
        probe_after.close()
    # Even when a local managed engine creates data_dir/arcade/databases/<db>, resolved_backend stays sqlite.
    local_db_dir = data_dir / "arcade" / "databases" / settings.arcade_database
    local_db_dir.mkdir(parents=True, exist_ok=True)
    after_crash = Settings.load(data_dir, create=False)
    assert after_crash.storage_backend == ""
    assert resolved_backend(after_crash) == "sqlite"

    resumed = migration.migrate(after_crash, resume=True)
    assert resumed["migrated"] is True
    assert resumed.get("resumed_cleanup") is None
    assert resumed["parity_verified"] is True
    assert resolved_backend(Settings.load(data_dir, create=False)) == "arcade"

    # Also verify abort cleans the target database/collections and restores unpinned SQLite resolution.
    data_abort = tmp_path / "unpinned-abort"
    abort_cfg = Settings.load(data_abort, create=True)
    abort_cfg.knowledge_agent = "disabled"
    abort_cfg.arcade_database = f"{prefix}_{uuid4().hex[:10]}"
    abort_cfg.save()
    s2 = Store(data_abort, backend="sqlite", settings=abort_cfg)
    pid2 = _init_project(s2, tmp_path, folder="repo-abort")
    s2.snapshot(pid2, "note://abort", "Abort check", "note")
    s2.close()

    with pytest.raises(KeyboardInterrupt):
        migration.migrate(Settings.load(data_abort, create=False), to="server", on_batch_written=crash_on_first_batch)
    assert resolved_backend(Settings.load(data_abort, create=False)) == "sqlite"

    abort_loaded = Settings.load(data_abort, create=False)
    abort_res = migration.abort_migration(abort_loaded)
    assert abort_res["aborted"] is True and abort_res["cleaned_target"] is True
    target_probe = ArcadeClient(replace(abort_loaded, storage_backend="arcade"))
    try:
        if connect_only(abort_loaded):
            assert target_probe.query("SELECT FROM sources") == []
        else:
            assert not target_probe.database_exists()
            assert not (_engine_settings.data_dir / "arcade" / "databases" / abort_cfg.arcade_database).exists()
    finally:
        target_probe.close()
    assert resolved_backend(Settings.load(data_abort, create=False)) == "sqlite"


def test_confirmation_upgrade_zero_marks_enforces_writer_fence(tmp_path: Path) -> None:
    """#658: mark_confirmed_before_rule enforces check_head even when marked == 0 and only devbrain_meta changes."""
    shared_db = str(tmp_path / "shared.db")
    s1 = _sqlite_settings(tmp_path / "inst-1", db_path=shared_db)
    s2 = _sqlite_settings(tmp_path / "inst-2", db_path=shared_db)

    store1 = Store(s1.data_dir, settings=s1)
    try:
        store2 = Store(s2.data_dir, settings=s2)
        store_writer.take_over(store2)
        store2.close()
        writer2 = Store(s2.data_dir, settings=s2)
        try:
            with writer2.transaction() as tx:
                db_delete_where(tx, "devbrain_meta", {"name": META_NAME})
            with pytest.raises(StoreWriterLost):
                mark_confirmed_before_rule(store1)
            assert db_find_one(writer2, "devbrain_meta", {"name": META_NAME}) is None
        finally:
            writer2.close()
    finally:
        store1.close()


def test_sqlite_vec0_synced_cache_is_not_poisoned_on_rollback_or_writer_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#659: _vec0_synced / synced_tables are populated only after the enclosing transaction commits."""
    shared_db = str(tmp_path / "vec.db")
    s1 = _sqlite_settings(tmp_path / "inst-1", db_path=shared_db)
    s2 = _sqlite_settings(tmp_path / "inst-2", db_path=shared_db)

    store1 = Store(s1.data_dir, settings=s1)
    try:
        pid = _init_project(store1, tmp_path)
        store2 = Store(s2.data_dir, settings=s2)
        monkeypatch.setattr(store1.backend, "_sqlite_vec_available", True)
        monkeypatch.setattr(
            sqlite_vectors,
            "backfill_vec0_table",
            lambda _conn, proj, ns, dim, tname: (sqlite_vectors.vec0_table_name(tname), 0),
        )
        store_writer.take_over(store2)
        store2.close()
        with pytest.raises(StoreWriterLost):
            store1.backend.ensure_vector_index(pid, "default", 3, "stub-model")
        expected_vec = sqlite_vectors.vec0_table_name(sqlite_vectors.vector_type_name(pid, "default", 3))
        assert expected_vec not in store1.backend._vec0_synced

        writer2 = Store(s2.data_dir, settings=s2)
        try:
            # Rolled-back enclosing transaction must not leave synced_tables populated via search_vectors either.
            idx = writer2.backend.ensure_vector_index(pid, "default", 3, "stub-model")
            assert idx is not None
            monkeypatch.setattr(sqlite_vectors, "vec0_table_exists", lambda _conn, _tbl: False)
            monkeypatch.setattr(sqlite_vectors, "_vec0_is_synchronized", lambda *a, **k: True)
            synced: set[str] = set()
            conn = writer2.backend._conn()
            with pytest.raises(RuntimeError, match="abort outer tx"), writer2.transaction():
                assert conn.in_transaction
                with pytest.raises(sqlite3.OperationalError):
                    sqlite_vectors.search_vectors(
                        conn,
                        pid,
                        "default",
                        [1.0, 0.0, 0.0],
                        None,
                        5,
                        sqlite_vec_available=True,
                        read_only=False,
                        synced_tables=synced,
                    )
                assert expected_vec not in synced
                raise RuntimeError("abort outer tx")
            assert expected_vec not in synced
        finally:
            writer2.close()
    finally:
        store1.close()


def test_inspector_events_stream_rebinds_journal_across_store_reload(tmp_path: Path) -> None:
    """#660: router.rebind updates active /events Journal instances so reloads do not poll closed stores."""
    s1 = _sqlite_settings(tmp_path / "inst-1")
    s2 = _sqlite_settings(tmp_path / "inst-2")
    store1 = Store(s1.data_dir, settings=s1)
    store2 = Store(s2.data_dir, settings=s2)
    try:
        pid2 = _init_project(store2, tmp_path, folder="repo-2")
        router = create_inspector_router(store1, s1)
        events_endpoint = next(route.endpoint for route in router.routes if getattr(route, "path", "") == "/events")

        class FakeRequest:
            def __init__(self, steps: int) -> None:
                self._remaining = steps
                self.rebound_after_first = False

            async def is_disconnected(self) -> bool:
                if self._remaining == 1 and not self.rebound_after_first:
                    self.rebound_after_first = True
                    router.rebind(store2, s2)
                    store1.close()
                if self._remaining <= 0:
                    return True
                self._remaining -= 1
                return False

        async def run_stream() -> list[str]:
            req = FakeRequest(steps=2)
            resp = await events_endpoint(request=req, after=None, project=None, once=False, last_event_id=None)
            chunks: list[str] = []
            async for item in resp.body_iterator:
                chunks.append(item.decode() if isinstance(item, bytes) else item)
            return chunks

        chunks = asyncio.run(run_stream())
        assert len(chunks) >= 2
        assert "event: reset" in chunks[0]
        assert any(pid2 in chunk for chunk in chunks[1:]) or any("event: reset" in chunk for chunk in chunks[1:])

        # Also verify mid-poll StoreMoved triggers transparent retry when journal.store was rebound.
        class FlakyJournal:
            def __init__(self) -> None:
                self.store = store1
                self.calls = 0

            def read(self, after=None, project_id=None, limit=200):
                self.calls += 1
                if self.calls == 1:
                    self.store = store2
                    raise StoreMoved("store moved during poll")
                return {"epoch": str(uuid4()), "cursor": {"epoch": str(uuid4()), "seq": 1}, "events": [], "reset_required": True}

        async def run_retry() -> list[str]:
            req = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
            out: list[str] = []
            async for chunk in event_stream(FlakyJournal(), req, once=True):
                out.append(chunk)
            return out

        retry_chunks = asyncio.run(run_retry())
        assert len(retry_chunks) == 1 and "event: reset" in retry_chunks[0]
    finally:
        store1.close()
        store2.close()


def test_store_jobs_monotonic_timestamps_preserve_order_under_same_clock_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#661: same-tick job enqueues receive strictly increasing timestamps for deterministic list_jobs order."""
    s = _sqlite_settings(tmp_path / "jobs")
    store = Store(s.data_dir, settings=s)
    try:
        pid = _init_project(store, tmp_path)
        fixed = datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC)

        class FrozenDatetime:
            @classmethod
            def now(cls, tz=None):
                return fixed if tz is None else fixed.astimezone(tz)

        monkeypatch.setattr(store_jobs, "datetime", FrozenDatetime)
        monkeypatch.setattr(store_jobs, "_LAST_JOB_DT", None)

        with store.transaction() as tx:
            embed_id = store.enqueue_new(tx, "embed", pid, {"chunk_id": "chk-1"}, "embed:chk-1")
            extract_id = store.enqueue_new(tx, "extract", pid, {"source_id": "src-1"}, "extract:src-1")

        listed = store.list_jobs(pid)
        assert [row["id"] for row in listed] == [extract_id, embed_id]
        assert listed[0]["created_at"] > listed[1]["created_at"]
        assert json.loads(json.dumps(listed[0]["updated_at"])) > json.loads(json.dumps(listed[1]["updated_at"]))
    finally:
        store.close()
