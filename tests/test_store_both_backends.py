"""The guarantees of the store hold on both backends, proved by the same test (#489, #491, #492, #493, graph #483).

Each test runs once on ArcadeDB and once on SQLite: a restore with a vector index, the way out of a store a failed
restore refused, the refusal of a half-restored store by a read-only opening, a reader installation (backup, export
and the refusal of a write by name), a filter of more than 400 ids on a read-only store, and a restore that fails
with any kind of error.
"""
import json
import os
import sqlite3
import sys

import pytest
from test_store_writer import second_installation

from cairnmind.config import Settings
from cairnmind.pal.private_files import is_private_stat
from cairnmind.storage import restore_groups, restore_staged
from cairnmind.storage.restore_staged import RestoreFailed, RestoreUnfinished
from cairnmind.storage.sql import utc_now
from cairnmind.storage.storage_query import col, is_in
from cairnmind.storage.store_writer import StoreNotWriter, StoreWriterLost, read_writer, take_over
from cairnmind.store import Store

COLLECTIONS = ("projects", "sources", "chunks")  # a backup carries no vectors, and a restore resets the journal


@pytest.fixture(params=["arcade", "sqlite"])
def kind(request):
    return request.param


def open_store(tmp_path, kind, name="first"):
    if kind == "arcade":
        return Store(tmp_path / name)
    settings = Settings.load(tmp_path / name, create=True)
    settings.storage_backend, settings.knowledge_agent = "sqlite", "disabled"
    settings.save()
    return Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False))


def other_installation(tmp_path, kind, first):
    """The data directory of a second installation whose configuration names the first one's database."""
    if kind == "arcade":
        return second_installation(tmp_path, first)
    data_dir = tmp_path / "second"
    data_dir.mkdir(mode=0o700)
    (data_dir / "config.json").write_text(json.dumps({"storage_backend": "sqlite", "db_path": str(first.backend.db_path)}))
    return data_dir


def seeded(store, tmp_path, vector=True):
    root = tmp_path / "repo"
    root.mkdir(exist_ok=True)
    project = store.add_project("demo", root)
    for number in range(3):
        store.snapshot(project["id"], f"note://n{number}", f"text {number}", "note", {})
    if vector:
        assert store.backend.ensure_vector_index(project["id"], "ns", 4, "model")
    return project["id"]


def counts(store):
    return {name: store.count(name) for name in COLLECTIONS}


def stuck_mark(store, tmp_path, backup):
    """The mark a restore that failed and could not put the store back leaves (what #489 left on SQLite)."""
    before = store.backup(tmp_path / "before")
    mark = {"backup": str(backup), "before": str(before), "before_sha256": restore_staged._file_sha256(before),
            "installation_id": store.installation.id, "before_installation": store.installation.id,
            "started_at": utc_now(), "undoing": True}
    restore_staged.write_mark(store, mark)


def test_a_restore_of_a_store_with_a_vector_index_restores_the_backup(tmp_path, kind):
    store = open_store(tmp_path, kind)
    seeded(store, tmp_path)
    backup = store.backup(tmp_path / "backups")
    before = counts(store)
    store.add_project("later", tmp_path)  # a row the backup does not have: the restore must remove it
    store.restore(backup)
    assert counts(store) == before and store.count("projects") == 1
    assert restore_staged.unfinished(store.client) is None
    assert not Store(store.data_dir, settings=store.settings).read_only


def test_a_store_refused_after_a_failed_undo_is_freed_by_the_restore_the_message_names(tmp_path, kind):
    store = open_store(tmp_path, kind)
    seeded(store, tmp_path)
    backup = store.backup(tmp_path / "backups")
    before = counts(store)
    stuck_mark(store, tmp_path, backup)
    with pytest.raises(RestoreUnfinished):
        Store(store.data_dir, settings=store.settings)
    Store(store.data_dir, settings=store.settings, for_restore=True).restore(backup)
    assert restore_staged.unfinished(store.client) is None
    again = Store(store.data_dir, settings=store.settings)
    assert not again.read_only and counts(again) == before


def test_a_read_only_opening_of_a_half_restored_store_is_refused(tmp_path, kind):
    store = open_store(tmp_path, kind)
    seeded(store, tmp_path, vector=False)
    stuck_mark(store, tmp_path, tmp_path / "somewhere.cairnmind-backup.gz")
    with pytest.raises(RestoreUnfinished, match="did not finish"):
        Store.open_readonly(store.settings)


def test_a_reader_installation_backs_up_exports_and_refuses_a_write_by_name(tmp_path, kind):
    first = open_store(tmp_path, kind)
    seeded(first, tmp_path, vector=False)
    reader = Store(other_installation(tmp_path, kind, first))
    assert reader.read_only and "only reads this store" in reader.not_writer
    assert reader.backup(tmp_path / "from-reader").is_file()
    assert reader.export()["projects"]
    with pytest.raises(StoreNotWriter, match=first.installation.id[:8]):
        reader.add_project("other", tmp_path)
    with pytest.raises(StoreNotWriter, match="cairnmind store takeover --yes"), reader.transaction() as tx:
        tx.insert_document("projects", {"id": "never", "name": "never", "root": str(tmp_path)})
    assert first.count("projects") == 1


def test_a_takeover_moves_writing_and_the_previous_writer_stops_at_its_next_write(tmp_path, kind):
    first = open_store(tmp_path, kind)
    pid = seeded(first, tmp_path, vector=False)
    second = Store(other_installation(tmp_path, kind, first))
    assert second.read_only
    result = take_over(second, "first laptop retired")
    assert result["taken_over"] is True and result["previous"] == first.installation.id
    row = read_writer(second.client)
    assert row["installation_id"] == second.installation.id and row["history"][-1]["how"] == "takeover"
    before = counts(first)
    with pytest.raises(StoreWriterLost, match=second.installation.id[:8]):
        first.snapshot(pid, "note://late", "Written after the takeover.", "note")
    with pytest.raises(StoreWriterLost):
        first.add_project("other", tmp_path)
    assert counts(first) == before and first.writer_state()["role"] == "lost"
    assert Store(first.data_dir, settings=first.settings).read_only
    writer = Store(second.data_dir)
    assert not writer.read_only
    writer.snapshot(pid, "note://new-writer", "Written by the new writer.", "note")


def test_a_read_only_store_filters_by_more_than_400_ids(tmp_path, kind):
    store = open_store(tmp_path, kind)
    seeded(store, tmp_path, vector=False)
    real = [row["id"] for row in store.find("sources")]
    reader = Store.open_readonly(store.settings)
    for count in (10, 400, 401, 450):
        wanted = [*real, *(f"absent-{number}" for number in range(count))]
        assert sorted(row["id"] for row in reader.find("sources", [is_in("id", wanted)])) == sorted(real)
        assert reader.count("sources", [is_in("id", wanted)]) == len(real)
    assert reader.find("sources", [is_in("id", [f"absent-{number}" for number in range(450)])]) == []


def test_columns_give_what_the_whole_row_holds_and_distinct_and_limit_are_the_databases(tmp_path, kind):
    store = open_store(tmp_path, kind)
    pid = seeded(store, tmp_path, vector=False)
    store.snapshot(pid, "note://with-root", "text", "document", {"root": "r1"})
    whole = store.find("sources", order_by=("uri",))
    asked = store.find("sources", columns=("uri", "kind", "is_current", "metadata", col("metadata.root", "root")),
                       order_by=("uri",))
    assert len(asked) == len(whole) == 4

    def held(row, name):
        return (row.get("metadata") or {}).get("root") if name == "root" else row.get(name)
    for want, got in zip(whole, asked, strict=True):
        assert got["uri"] == want["uri"] and got["kind"] == want["kind"]
        assert got["is_current"] is True and want["is_current"] is True  # a boolean stays a boolean
        assert (got["metadata"] or {}) == (want.get("metadata") or {}) and got.get("root") == held(want, "root")
    assert sorted(row["kind"] for row in store.find("sources", columns=("kind",), distinct=True)) == ["document", "note"]
    assert len(store.find("sources", columns=("uri",), order_by=("uri",), limit=2)) == 2


def sqlite_in_open_folder(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir()
    folder.chmod(0o755)
    settings = Settings.load(tmp_path / "data", create=True)
    settings.storage_backend, settings.knowledge_agent, settings.db_path = "sqlite", "disabled", str(folder / "state.db")
    settings.save()
    return Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False)), folder


def test_the_sqlite_database_and_its_copies_are_private_whatever_the_folder_and_umask(tmp_path):
    old = os.umask(0o022)
    try:
        store, folder = sqlite_in_open_folder(tmp_path)
        seeded(store, tmp_path, vector=False)
        store.backend._backup_before_schema_upgrade(3)
    finally:
        os.umask(old)
    names = sorted(path.name for path in folder.iterdir())
    assert "state.db" in names and "state.db.pre-v3.bak" in names and "state.db-wal" in names
    for path in folder.iterdir():
        assert is_private_stat(path.stat(), path), path.name  # 0600 and ours on POSIX, the DACL on Windows


def test_a_database_an_earlier_release_left_readable_by_others_is_private_with_its_wal_and_shm(tmp_path):
    old = os.umask(0o022)
    try:
        store, folder = sqlite_in_open_folder(tmp_path)
        pid = seeded(store, tmp_path, vector=False)
        for path in folder.iterdir():
            path.chmod(0o644)  # what 0.12.0 left: state.db, and the -wal and -shm that open connections keep
        reopened = Store(store.data_dir, settings=store.settings)
        reopened.snapshot(pid, "note://after-upgrade", "text", "note", {})
    finally:
        os.umask(old)
    assert {"state.db", "state.db-wal", "state.db-shm"} <= {path.name for path in folder.iterdir()}
    for path in folder.iterdir():
        assert is_private_stat(path.stat(), path), path.name


def test_a_find_with_columns_distinct_and_limit_runs_them_in_sql_and_a_definition_search_stops_at_its_limit(tmp_path, monkeypatch):
    from cairnmind.storage import sqlite_graph
    store, _ = sqlite_in_open_folder(tmp_path)
    pid = seeded(store, tmp_path, vector=False)
    source = store.find("sources")[0]["id"]
    with store.transaction() as tx:
        for number in range(20):
            tx.insert_document("nodes", {"id": f"sym-{number}", "project_id": pid, "source_id": source, "kind": "symbol",
                                         "label": "same", "is_current": True, "metadata": {"path": "a.py", "line_start": number}})
    seen = []
    conn = store.backend._conn()
    conn.set_trace_callback(seen.append)
    store.find("sources", columns=("kind",), distinct=True, limit=2)
    conn.set_trace_callback(None)
    select = next(sql for sql in seen if sql.startswith("SELECT"))
    assert "DISTINCT" in select and "LIMIT 2" in select and not select.startswith("SELECT doc"), select
    loaded, real = [], sqlite_graph.json.loads
    monkeypatch.setattr(sqlite_graph.json, "loads", lambda text, *a, **k: loaded.append(1) or real(text, *a, **k))
    found = store.backend.search_definition_nodes(pid, [source], mode="code", names=["same"], limit=3)
    assert len(found) == 3 and len(loaded) == 3  # 20 symbols match: three were read, not twenty


def test_a_wal_the_checkpoint_could_not_empty_travels_with_the_archived_database(tmp_path):
    from cairnmind.storage.migration import MigrationRefused, _archive_sqlite_file
    store, folder = sqlite_in_open_folder(tmp_path)
    pid = seeded(store, tmp_path, vector=False)
    reader = sqlite3.connect(folder / "state.db")
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM sources").fetchone()  # a read snapshot: the checkpoint cannot finish
    store.snapshot(pid, "note://after-the-reader", "text", "note", {})
    try:
        if sys.platform == "win32":  # no file another handle holds open is moved there, so no busy checkpoint is archived
            with pytest.raises(MigrationRefused, match="still open in another process"):
                _archive_sqlite_file(folder / "state.db")
            assert (folder / "state.db").is_file()
            return
        archived = _archive_sqlite_file(folder / "state.db")
    finally:
        reader.close()
    wal = folder / f"{archived.name}-wal"
    assert wal.stat().st_size > 0
    alone = sqlite3.connect(archived)
    try:
        assert alone.execute("SELECT count(*) FROM sources").fetchone()[0] == 4
    finally:
        alone.close()
    assert not (folder / "state.db-wal").exists()


def test_the_copy_taken_before_a_schema_upgrade_holds_what_is_still_in_the_wal(tmp_path):
    store, folder = sqlite_in_open_folder(tmp_path)
    seeded(store, tmp_path, vector=False)
    assert (folder / "state.db-wal").stat().st_size > 0  # the commits are in the WAL, not yet in state.db
    copy = store.backend._backup_before_schema_upgrade(3)
    alone = sqlite3.connect(copy)
    try:
        assert alone.execute("SELECT count(*) FROM sources").fetchone()[0] == 3
    finally:
        alone.close()


@pytest.mark.parametrize("error", [MemoryError("no memory"), AssertionError("a bug"), AttributeError("a bug")])
def test_a_restore_that_fails_with_any_error_leaves_the_store_undone_or_marked(tmp_path, kind, monkeypatch, error):
    store = open_store(tmp_path, kind)
    seeded(store, tmp_path)
    backup = store.backup(tmp_path / "backups")
    store.add_project("later", tmp_path)
    before = counts(store)
    real, calls = restore_groups.write_restored, []

    def failing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:  # the restore; the undo that follows writes normally
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(restore_groups, "write_restored", failing)
    with pytest.raises(RestoreFailed, match="put back as it was before"):
        store.restore(backup)
    assert restore_staged.unfinished(store.client) is None and counts(store) == before
