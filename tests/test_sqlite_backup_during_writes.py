"""A backup of a SQLite store taken while another thread writes restores whole (#575).

The same guarantee as on ArcadeDB, through the storage layer's own backup (the online path inside one transaction,
never a copy of the file): the restored store holds every write acknowledged before the backup began, and a write is
there whole or not at all. The vector index is checked beside it: it is usable on the store that was backed up, and
the restored store (a backup carries no vectors, #187) takes a vector index again, opens and searches.
"""
import hashlib
import importlib.util
import threading
import time

from cairnmind.config import Settings
from cairnmind.storage import store_backup
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.store import Store

HAS_SQLITE_VEC = importlib.util.find_spec("sqlite_vec") is not None
NAMESPACE = "ns@v1"


def sqlite_store(tmp_path, name):
    settings = Settings.load(tmp_path / name, create=True)
    settings.storage_backend, settings.knowledge_agent = "sqlite", "disabled"
    settings.save()
    return Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False))


def seed_with_vector(store, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    project = store.add_project("demo", root)["id"]
    source = store.snapshot(project, "note://seed", "seed text", "note", {})
    index = store.backend.ensure_vector_index(project, NAMESPACE, 4, "model")
    assert index
    with store.transaction() as tx:
        store.backend.insert_document(tx, "chunks", {"id": "chk-seed", "project_id": project, "source_id": source["id"],
                                                     "text": "seed text", "line_start": 1, "line_end": 1,
                                                     "is_current": True, "metadata": {}})
        store.backend.upsert_embedding(tx, {"id": "emb-seed", "project_id": project, "source_id": source["id"],
                                            "chunk_id": "chk-seed", "namespace": NAMESPACE, "dimension": 4,
                                            "vector": [1.0, 0.0, 0.0, 0.0], "is_current": True}, index)
    return project, source["id"]


def nearest(store, project, source_id):
    present, neighbors, warning = store.backend.search_vectors(project, NAMESPACE, [1.0, 0.0, 0.0, 0.0], [source_id], 3)
    return present, [n["chunk_id"] for n in neighbors], warning


def test_a_backup_taken_while_another_thread_writes_restores_whole(tmp_path, monkeypatch):
    store = sqlite_store(tmp_path, "live")
    project, seed_source = seed_with_vector(store, tmp_path)
    acknowledged, failures, stop = [], [], threading.Event()
    first_page = threading.Event()

    def writer():
        number = 0
        while not stop.is_set():
            try:
                with store.transaction() as tx:  # two sources and a chunk of one, read by the backup at different times
                    ids = [store.snapshot(project, f"note://w{number}{half}", f"written {number}{half}", "note", {})["id"]
                           for half in "ab"]
                    store.backend.insert_document(tx, "chunks", {"id": f"chk-w{number}", "project_id": project,
                                                                 "source_id": ids[0], "text": "t", "line_start": 1,
                                                                 "line_end": 1, "is_current": True, "metadata": {}})
            except Exception as failure:  # the test reports it: a write that fails is not a torn backup
                failures.append(failure)
                return
            acknowledged.append(number)
            number += 1

    real_pages = store.backend._iter_backup_pages_conn
    held = []

    def slow_pages(conn, collection, **kwargs):
        if not first_page.is_set():  # the writer meets the backup's transaction, and waits for it
            first_page.set()
            held.append(len(acknowledged))
            time.sleep(0.6)
            held.append(len(acknowledged))
        yield from real_pages(conn, collection, **kwargs)

    monkeypatch.setattr(store.backend, "_iter_backup_pages_conn", slow_pages)
    monkeypatch.setattr(store_backup, "PAGE_ROWS", 2)  # a pair of rows spans pages, so a read outside one snapshot tears it
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while len(acknowledged) < 5 and time.monotonic() < deadline and not failures:
            time.sleep(0.01)
        before = list(acknowledged)
        assert len(before) >= 5, failures
        backup = store.backup(tmp_path / "backups")
        assert first_page.is_set()
        resumed_at = len(acknowledged)
        deadline = time.monotonic() + 30
        while len(acknowledged) <= resumed_at and time.monotonic() < deadline and not failures:
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(30)
    assert not failures and not thread.is_alive()
    assert held[1] - held[0] <= 1  # while the backup held the store, no write was acknowledged (one may be in flight)
    assert len(acknowledged) > resumed_at  # the writes went on after the backup: it did not stop the writer for good
    written = {f"note://w{n}{half}" for n in acknowledged for half in "ab"}
    present, found, warning = nearest(store, project, seed_source)
    assert (present, found, warning) == (True, ["chk-seed"], None)  # the index of the store backed up still answers
    if HAS_SQLITE_VEC:
        assert store.backend.metrics_snapshot()["vec_ann_queries"] >= 1
    assert isinstance(store.backend, SQLiteBackend)
    store.close()

    restored = sqlite_store(tmp_path, "restored")
    restored.restore(backup)
    try:
        sources = restored.find("sources")
        uris = {row["uri"] for row in sources}
        for row in sources:  # no torn row: the text of every source is the text its hash was taken from
            assert hashlib.sha256(row["content"].encode()).hexdigest() == row["sha256"], row["uri"]
        wanted = {f"note://w{n}{half}" for n in before for half in "ab"}
        assert wanted <= uris, sorted(wanted - uris)  # every write acknowledged before the backup began
        assert uris <= written | {"note://seed"}  # nothing that was never written
        chunks = {row["id"] for row in restored.find("chunks")}
        for number in acknowledged:  # a write is there whole or not at all, across collections
            assert (f"note://w{number}a" in uris) == (f"note://w{number}b" in uris) == (f"chk-w{number}" in chunks), number
        assert restored.count("projects") == 1
        assert not restored.read_only
        # The restored store opens, and takes a vector index again: the one of the backup's registry is usable.
        index = restored.backend.ensure_vector_index(project, NAMESPACE, 4, "model")
        assert index
        seed = next(row for row in sources if row["uri"] == "note://seed")["id"]
        with restored.transaction() as tx:
            restored.backend.insert_document(tx, "chunks", {"id": "chk-after", "project_id": project, "source_id": seed,
                                                            "text": "after", "line_start": 1, "line_end": 1,
                                                            "is_current": True, "metadata": {}})
            restored.backend.upsert_embedding(tx, {"id": "emb-after", "project_id": project, "source_id": seed,
                                                   "chunk_id": "chk-after", "namespace": NAMESPACE, "dimension": 4,
                                                   "vector": [1.0, 0.0, 0.0, 0.0], "is_current": True}, index)
        assert nearest(restored, project, seed) == (True, ["chk-after"], None)
        if HAS_SQLITE_VEC:
            assert restored.backend.metrics_snapshot()["vec_ann_queries"] >= 1
    finally:
        restored.close()
