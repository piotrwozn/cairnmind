"""A migration moves everything or refuses, with writers excluded, and an abort never deletes the live store (#490, #495, #496, #547).

The checks do not use the product's own parity pass: every collection is counted and every row compared by this file,
there and back, over a store that holds one row of each collection, an edge, a revision, a confirmation, a vector, the
journal and the rows of devbrain_meta that belong to the data.

ArcadeDB only: it is a migration between ArcadeDB and SQLite, so it needs the engine.
"""
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import own_module
from said_both import both
from test_phase5_migrate_e2e import _seed_rich_store, _sqlite_settings_with_arcade_env

from cairnmind.config import Settings, resolved_backend
from cairnmind.pal.file_locks import lock_exclusive
from cairnmind.storage import migration
from cairnmind.storage.storage_backend import ALL_COLLECTIONS
from cairnmind.store import Store, StoreMoved

META = {
    "forgotten_projects": {"name": "forgotten_projects", "history": [{"project": "gone", "at": "2026-11-01T00:00:00Z"}]},
}


def everything(store):
    """Every row of every collection, canonical and sorted, and the data's own rows of devbrain_meta."""
    rows = {name: sorted((migration.canonical_row(row) for row in store.find(name)), key=lambda row: json.dumps(row, sort_keys=True))
            for name in ALL_COLLECTIONS}
    rows["devbrain_meta"] = {row["name"]: migration.canonical_row(row) for row in store.find("devbrain_meta")
                             if row["name"] in (*META, "person_marks_before_rule")}
    return rows


def store_with_one_of_everything(tmp_path, engine, name):
    settings = _sqlite_settings_with_arcade_env(tmp_path, engine, name=name)
    store = Store(settings.data_dir, settings=settings)
    seeded = _seed_rich_store(store, tmp_path / f"repo-{name}")
    for collection in ALL_COLLECTIONS:
        if not store.count(collection):
            store.backend.import_migration_batch(collection, [{"id": f"{collection}-1", "project_id": seeded["project_id"],
                                                               "marker": collection}])
    for row in META.values():
        store.backend.upsert_meta_row(row)
    return settings, store, seeded


@pytest.mark.time_limit(900)
def test_a_migration_there_and_back_moves_every_row_of_every_collection(tmp_path, arcade_test_engine):
    settings, store, _ = store_with_one_of_everything(tmp_path, arcade_test_engine, "everything")
    before = everything(store)
    counted = {name: store.count(name) for name in ALL_COLLECTIONS}
    assert all(counted.values()), counted  # one of each, and the edge among them
    assert before["devbrain_meta"].keys() >= set(META)
    store.close()

    migration.migrate(settings, to="server", batch_size=7)
    arcade = Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False))
    try:
        assert arcade.backend.backend_kind == "arcade"
        assert {name: arcade.count(name) for name in ALL_COLLECTIONS} == counted
        assert everything(arcade) == before
    finally:
        arcade.close()

    migration.migrate(Settings.load(settings.data_dir, create=False), to="sqlite", force=True, batch_size=7)
    back = Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False))
    try:
        assert back.backend.backend_kind == "sqlite"
        assert {name: back.count(name) for name in ALL_COLLECTIONS} == counted
        assert everything(back) == before
    finally:
        back.close()


def test_a_target_that_differs_is_refused_before_the_cutover_and_both_stores_stay_as_they_were(tmp_path, arcade_test_engine, monkeypatch):
    settings, store, _ = store_with_one_of_everything(tmp_path, arcade_test_engine, "parity")
    before = everything(store)
    store.close()
    real = migration._write_batch_to_target

    def losing(target_store, target_backend, collection, rows):
        real(target_store, target_backend, collection, rows[1:] if collection == "edges" else rows)  # one edge is lost

    monkeypatch.setattr(migration, "_write_batch_to_target", losing)
    with pytest.raises(migration.MigrationParityError, match="edges") as refused:
        migration.migrate(settings, to="server")
    assert refused.value.code == "parity_mismatch"
    assert "Weryfikacja zgodności nie powiodła się" in both(refused.value, "edges")[1]  # #579
    after = Settings.load(settings.data_dir, create=False)
    assert resolved_backend(after) == "sqlite" and (settings.data_dir / "state.db").is_file()
    assert not list(settings.data_dir.glob("state.db.migrated-*"))
    assert migration.load_migration_state(settings.data_dir)["status"] == "parity_failed"
    monkeypatch.setattr(migration, "_write_batch_to_target", real)
    again = Store(settings.data_dir, settings=after)
    try:
        assert everything(again) == before
    finally:
        again.close()


def test_the_rows_kept_beside_the_collections_are_compared_too(tmp_path, arcade_test_engine, monkeypatch):
    settings, store, _ = store_with_one_of_everything(tmp_path, arcade_test_engine, "meta")
    store.close()
    monkeypatch.setattr(migration, "_carry_meta", lambda source, target: None)
    with pytest.raises(migration.MigrationParityError, match="devbrain_meta") as refused:
        migration.migrate(settings, to="server")
    assert "wiersze trzymane obok kolekcji różnią się" in both(refused.value, "devbrain_meta")[1]  # #579
    assert resolved_backend(Settings.load(settings.data_dir, create=False)) == "sqlite"


def test_no_writer_of_the_installation_gets_in_while_a_migration_copies_and_verifies(tmp_path, arcade_test_engine):
    settings, store, _ = store_with_one_of_everything(tmp_path, arcade_test_engine, "writers")
    store.close()
    attempts = []

    def a_writer_tries(collection, copied):
        with (settings.data_dir / "database-writer.lock").open("a", encoding="utf-8") as handle:
            try:
                lock_exclusive(handle, blocking=False)
            except BlockingIOError:
                attempts.append("kept out")
            else:
                attempts.append("got in")

    migration.migrate(settings, to="server", batch_size=50, on_batch_written=a_writer_tries)
    assert attempts and set(attempts) == {"kept out"}
    with (settings.data_dir / "database-writer.lock").open("a", encoding="utf-8") as handle:
        lock_exclusive(handle, blocking=False)  # and it is free again afterwards


def a_stale_writer_during(stale, project_id, uri, run_migration):
    """What a process does that opened the store before a migration and writes while it copies: the outcome it was told."""
    told = []

    def write():
        try:
            stale.snapshot(project_id, uri, "Written while the migration copies.", "note", {})
            told.append("written")
        except StoreMoved as exc:
            told.append(str(exc))

    writer = threading.Thread(target=write)

    def start_once(collection, copied):
        if writer.ident is None:
            writer.start()
            time.sleep(0.5)  # it is now waiting for database-writer.lock

    result = run_migration(start_once)
    writer.join(60)
    assert not writer.is_alive()
    return told, result


def test_a_database_another_process_holds_open_is_left_in_place_and_the_migration_says_so(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sources (id INTEGER)")
    conn.execute("INSERT INTO sources VALUES (1)")
    conn.commit()
    conn.close()

    def refused_with(winerror):
        def held(source, target):
            exc = PermissionError(13, "The file cannot be moved", None, winerror)
            exc.winerror = winerror  # the argument is ignored off Windows
            raise exc
        return held

    own_module(monkeypatch, migration, "os", replace=refused_with(32))  # 32: a sharing violation
    with pytest.raises(migration.MigrationRefused, match="still open in another process.*--resume") as refused:
        migration._archive_sqlite_file(db)
    assert refused.value.code == "source_in_use"
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT count(*) FROM sources").fetchone()[0] == 1
    conn.close()
    # any other refusal of the move is not said to be another process
    own_module(monkeypatch, migration, "os", replace=refused_with(5))
    with pytest.raises(PermissionError):
        migration._archive_sqlite_file(db)


def test_a_process_that_had_the_store_open_before_a_migration_is_refused_and_no_row_is_lost_silently(tmp_path, arcade_test_engine):
    settings, stale, seeded = store_with_one_of_everything(tmp_path, arcade_test_engine, "stale")
    before, counted = everything(stale), stale.count("sources")
    def migrate_to_server(hook):
        return migration.migrate(settings, to="server", batch_size=50, on_batch_written=hook)

    def refused_at_the_archive(hook):  # a file the stale process holds open is not archived, and it is said
        with pytest.raises(migration.MigrationRefused, match="still open in another process"):
            migrate_to_server(hook)

    told, done = a_stale_writer_during(stale, seeded["project_id"], "note://late-to-server",
                                       refused_at_the_archive if sys.platform == "win32" else migrate_to_server)
    assert len(told) == 1 and "migrated to arcade" in told[0], told  # told, not "written"
    if sys.platform == "win32":  # closed, --resume does the cleanup
        stale.close()
        done = migration.migrate(Settings.load(settings.data_dir, create=False), resume=True)
    arcade = Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False))
    archive = sqlite3.connect(done["archived_sqlite"])
    try:
        assert arcade.count("sources") == counted == archive.execute("SELECT count(*) FROM sources").fetchone()[0]
        assert everything(arcade) == before
        stale_arcade = Store(settings.data_dir, settings=arcade.settings)
        told, _ = a_stale_writer_during(
            stale_arcade, seeded["project_id"], "note://late-to-sqlite",
            lambda hook: migration.migrate(Settings.load(settings.data_dir, create=False), to="sqlite", force=True,
                                           batch_size=50, on_batch_written=hook))
    finally:
        archive.close()
        arcade.close()
    assert len(told) == 1 and "migrated to sqlite" in told[0], told
    back = Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False))
    try:
        assert back.count("sources") == counted and everything(back) == before
    finally:
        back.close()


def test_a_resumed_cleanup_archives_the_database_the_configuration_named_before_the_cutover(tmp_path, arcade_test_engine, monkeypatch):
    settings, store, _ = store_with_one_of_everything(tmp_path, arcade_test_engine, "custom-path")
    store.close()
    custom = tmp_path / "elsewhere" / "mine.db"
    custom.parent.mkdir()
    (settings.data_dir / "state.db").rename(custom)
    for sidecar in ("-wal", "-shm"):
        (settings.data_dir / f"state.db{sidecar}").unlink(missing_ok=True)
    named = Settings.load(settings.data_dir, create=False)
    named.db_path = str(custom)
    named.save()
    stale_default = settings.data_dir / "state.db"
    stale_default.write_bytes(b"not the database")  # a file the configuration never named
    monkeypatch.setattr(migration, "_archive_sqlite_file", lambda path: (_ for _ in ()).throw(KeyboardInterrupt("power cut")))
    with pytest.raises(KeyboardInterrupt):
        migration.migrate(Settings.load(settings.data_dir, create=False), to="server")
    monkeypatch.undo()
    done = migration.migrate(Settings.load(settings.data_dir, create=False), resume=True)
    assert done["archived_sqlite"] and Path(done["archived_sqlite"]).name.startswith("mine.db.migrated-")
    assert not custom.exists() and stale_default.read_bytes() == b"not the database"


def test_an_abort_after_a_crash_in_the_cutover_deletes_nothing_and_a_resume_finishes_the_cleanup(tmp_path, arcade_test_engine, monkeypatch):
    settings, store, _ = store_with_one_of_everything(tmp_path, arcade_test_engine, "cutover")
    before = everything(store)
    store.close()

    def crash(path):
        raise KeyboardInterrupt("power cut")

    monkeypatch.setattr(migration, "_archive_sqlite_file", crash)
    with pytest.raises(KeyboardInterrupt):
        migration.migrate(settings, to="server")
    monkeypatch.undo()
    named = Settings.load(settings.data_dir, create=False)
    assert resolved_backend(named) == "arcade" and migration.load_migration_state(settings.data_dir)
    with pytest.raises(migration.MigrationRefused, match="already names the target") as refused:
        migration.abort_migration(named)
    assert refused.value.code == "cutover_done"
    live = Store(settings.data_dir, settings=named)
    try:
        assert everything(live) == before  # the store the configuration names is whole
    finally:
        live.close()
    done = migration.migrate(named, resume=True)
    assert done["migrated"] is True and done["archived_sqlite"] and Path(done["archived_sqlite"]).is_file()
    assert migration.load_migration_state(settings.data_dir) is None and not migration.is_migration_in_progress(settings.data_dir)
    assert not (settings.data_dir / "state.db").exists()


def test_an_abort_never_removes_the_sqlite_file_the_configuration_names(tmp_path, arcade_test_engine):
    settings, store, _ = store_with_one_of_everything(tmp_path, arcade_test_engine, "reverse")
    store.close()
    database = settings.data_dir / "state.db"
    migration._atomic_write_json(migration.migration_state_path(settings.data_dir), {
        "migration_id": "left-over", "direction": "arcade_to_sqlite", "status": "running", "target_db_path": str(database)})
    with pytest.raises(migration.MigrationRefused, match="already names the target"):
        migration.abort_migration(Settings.load(settings.data_dir, create=False))
    assert database.is_file()
