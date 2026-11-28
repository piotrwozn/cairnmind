"""A SQLite store stamped with a schema version newer than this release reads is refused by every way of opening it,
and nothing is written: its bytes stay as they were (#573)."""
import sqlite3
from pathlib import Path

import pytest

from cairnmind.config import Settings, sqlite_db_path
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.sqlite_schema import SQLITE_SCHEMA_VERSION, SchemaTooNew
from cairnmind.storage.store_readonly import StoreNotReady, open_readonly
from cairnmind.store import Store

AHEAD = SQLITE_SCHEMA_VERSION + 1


@pytest.fixture
def ahead(tmp_path):
    settings = Settings.load(tmp_path / "data", create=True)
    settings.storage_backend, settings.knowledge_agent = "sqlite", "disabled"
    settings.save()
    settings = Settings.load(settings.data_dir, create=False)
    db = Path(sqlite_db_path(settings))
    Store(settings.data_dir, settings=settings).close()
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.execute(f"PRAGMA user_version = {AHEAD}")
    conn.close()
    return settings, db, db.read_bytes()


def assert_untouched(db, before, sidecars=False):
    assert db.read_bytes() == before
    # a reader of a WAL database may leave its empty -wal and -shm; a refused writer leaves none
    assert sidecars or not [p for p in db.parent.iterdir() if p.name.startswith(db.name + "-")]
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == AHEAD
    finally:
        conn.close()


SENTENCE = f"schema version {AHEAD} and this release reads version {SQLITE_SCHEMA_VERSION}"


def test_the_writer_refuses_a_store_one_version_ahead(ahead):
    settings, db, before = ahead
    with pytest.raises(SchemaTooNew, match=SENTENCE):
        Store(settings.data_dir, settings=settings)
    assert_untouched(db, before)


def test_the_schema_init_of_a_backend_refuses_a_store_one_version_ahead(ahead):
    _, db, before = ahead
    backend = SQLiteBackend(db)
    with pytest.raises(SchemaTooNew, match=SENTENCE):
        backend.init_schema()
    backend.close()
    assert_untouched(db, before)


def test_the_reader_refuses_a_store_one_version_ahead_as_not_ready(ahead):
    settings, db, before = ahead
    with pytest.raises(StoreNotReady, match=SENTENCE):
        open_readonly(Store, settings)
    assert_untouched(db, before, sidecars=True)
