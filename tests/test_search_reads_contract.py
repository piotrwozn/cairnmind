"""What a search and the definitions of an answer read, on both storage backends (#406, #408, #424, #428).

The reads that make a search cost a fraction of its requests are methods of the storage layer, so each runs on
ArcadeDB and on SQLite and gives the same rows: the sources of many hits in one statement, a ranking read without a
list of every current source, equal scores in the order stored, the state of the embed jobs in one query, the definitions of
an answer from one read for each kind of match. The statements of a search or an answer are counted the way
test_round_trips counts the requests of ArcadeDB, and bounded for each backend by what was measured.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import contextmanager
from math import ceil
from pathlib import Path
from uuid import uuid4

import pytest
from test_definitions import COCKPIT, CONFIG
from test_knowledge import FakeOllama
from test_storage_contract import _FakeEmbedOllama, _seed_project, contract_store  # noqa: F401  (contract_store: fixture)

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.retrieval import VECTORS_BUILDING, Retriever
from cairnmind.config import Settings
from cairnmind.scip import definitions as definitions_module
from cairnmind.scip.definitions import find_definitions
from cairnmind.scip.ingest import index_project
from cairnmind.storage import arcade
from cairnmind.storage.sqlite_backend import SQLITE_SCHEMA_VERSION, SQLiteBackend
from cairnmind.storage.storage_query import SQLITE_TEMP_TABLE_THRESHOLD
from cairnmind.store import Store

QUESTION = "On which port does the cockpit listen by default?"
HITS = [{"source_id": "none", "text": 'getattr(settings, "cockpit_port", 1)'}]
# The statements of one search (full text only) and of the checks of the files of twelve hits, measured on this tree on
# 28 November 2026 (see the round-trip table of #428). Neither grows with the number of hits.
SEARCH_STATEMENTS = {"arcade": 7, "sqlite": 7}
DEFINITION_STATEMENTS = {"arcade": 20, "sqlite": 20}


@contextmanager
def statements(store):
    """The statements the backend of ``store`` runs while the block runs: ArcadeDB's requests (backticks left out of
    the names), SQLite's statements without PRAGMAs, transaction control and the "-- " lines SQLite itself traces for
    what a virtual table (FTS5) reads inside one statement (nothing there is a round trip)."""
    seen: list[str] = []
    patch = pytest.MonkeyPatch()
    backend = store.backend
    if backend.backend_kind == "arcade":
        real = arcade.ArcadeClient._request

        def counted(client, method, path, **kwargs):
            seen.append(str((kwargs.get("json") or {}).get("command", path)).replace("`", ""))
            return real(client, method, path, **kwargs)
        patch.setattr(arcade.ArcadeClient, "_request", counted)
        try:
            yield seen
        finally:
            patch.undo()
        return

    def trace(sql):
        text = " ".join(sql.split())
        if text.startswith('INSERT OR IGNORE INTO "_cm_in_'):  # one executemany of a temp table of ids: one call
            text = text.split("(")[0]
            if seen and seen[-1] == text.replace('"', ""):
                return
        if not text.upper().startswith(("--", "PRAGMA", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")):
            seen.append(text.replace('"', ""))
    opened = backend._open_connection

    def traced():
        conn = opened()
        conn.set_trace_callback(trace)
        return conn
    patch.setattr(backend, "_open_connection", traced)
    with backend._all_conns_lock:
        known = list(backend._all_conns)
    for conn in known:
        conn.set_trace_callback(trace)
    try:
        yield seen
    finally:
        patch.undo()
        with backend._all_conns_lock:
            for conn in backend._all_conns:
                conn.set_trace_callback(None)


def reads_of(seen, table):
    return [sql for sql in seen if re.search(rf"FROM {table}\b", sql)]


def _write(root: Path, count: int) -> None:
    (root / "pkg").mkdir(exist_ok=True)
    for index in range(count):
        (root / "pkg" / f"limit_{index:02d}.py").write_text(f"def limit_{index}():\n    return 'retry budget {index}'\n")


def _retriever(store):
    return Retriever(store, store.settings, FakeOllama())


def test_sources_read_together_are_the_rows_read_one_by_one(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    _write(root, 5)
    index_project(store, project["id"])
    ids = [row["id"] for row in store.backend.find("sources", {"project_id": project["id"]})]
    assert len(ids) == 5
    with statements(store) as seen:
        together = store.get_sources([*ids, ids[0], "missing"])
    assert together == {identifier: store.get_source(identifier) for identifier in ids}
    assert len(seen) == 1, seen  # one statement for the ids, on either backend
    assert store.get_sources([]) == {}
    # More ids than one statement takes: one more statement for each stretch of SQLITE_TEMP_TABLE_THRESHOLD, no temp table.
    many = [f"absent-{number}" for number in range(SQLITE_TEMP_TABLE_THRESHOLD + 1)] + ids
    with statements(store) as seen:
        assert set(store.get_sources(many)) == set(ids)
    assert len(seen) == ceil(len(many) / SQLITE_TEMP_TABLE_THRESHOLD) == 2, seen


def test_a_search_costs_the_same_statements_for_a_few_hits_and_for_many(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    _write(root, 2)
    index_project(store, project["id"])
    retriever = _retriever(store)
    retriever.search(project["id"], "retry budget", 8)  # the first search may set things up
    with statements(store) as seen:
        few = retriever.search(project["id"], "retry budget", 8)
    in_a_search = len(seen)
    _write(root, 20)
    index_project(store, project["id"])
    with statements(store) as seen:
        many = retriever.search(project["id"], "retry budget", 8)
    assert len(few) == 2 and len(many) == 8
    kind = store.backend.backend_kind
    assert len(seen) == in_a_search <= SEARCH_STATEMENTS[kind], (kind, seen)  # the same for many hits as for few
    # no source read for each hit, and no list of every current source
    assert len(reads_of(seen, "sources")) <= 2 and not any("metadata.root" in sql and "FROM sources" in sql for sql in seen), seen
    print(f"{kind}: a search takes {in_a_search} statements")


def test_the_hits_of_a_search_are_the_same_with_or_without_a_list_of_every_source(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    second = tmp_path / "a-second-worktree"
    (second / "pkg").mkdir(parents=True)
    for index in range(30):  # they rank first: much more of the query's words
        (second / "pkg" / f"budget_{index:02d}.py").write_text("budget budget budget retry retry budget\n")
    store.add_project_root(project["id"], second)
    _write(root, 1)
    (root / "pkg" / "limit_00.py").write_text("def limit_00():\n    return 'budget'\n")
    index_project(store, project["id"])
    retriever = _retriever(store)
    found = [hit["id"] for hit in retriever.search(project["id"], "retry budget", 8, worktree=str(root))]
    pid, scope_root, roots = retriever._scope(project["id"], str(root))
    eligible = sorted(retriever._source_ids(pid, scope_root, roots))
    wanted = [row["id"] for row in store.backend.search_chunks_fts(pid, ["retry", "budget"], eligible, 24)][:8]
    assert found == wanted and len(found) == 1  # the small worktree's one file, though the other ranks 30 above it
    assert len(retriever.search(project["id"], "retry budget", 8, worktree=str(second))) == 8


def _chunks_of_equal_text(store, project, root, count=12):
    text = "def retry_limit():\n    return 'retry budget'\n"
    source = store.snapshot(project["id"], str(root / "same.py"), text, "code", metadata={"path": str(root / "same.py")})
    ids = sorted(str(uuid4()) for _ in range(count))
    with store.transaction() as tx:
        for chunk_id in reversed(ids):  # stored in the opposite order to the rule: the engine's own order is not by id
            store.backend.insert_document(tx, "chunks", {
                "id": chunk_id, "project_id": project["id"], "source_id": source["id"], "text": text,
                "line_start": 1, "line_end": 2, "metadata": {}, "is_current": True})
    return source, ids


def test_a_ranking_read_without_a_source_filter_is_the_filtered_one_and_ties_go_as_stored(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    source, ids = _chunks_of_equal_text(store, project, root)
    stored = list(reversed(ids))
    words = ["retry", "budget"]
    everything = store.backend.search_chunks_fts(project["id"], words, None, 5)
    assert [row["id"] for row in everything] == stored[:5]  # equal scores: stored first, also at the cut
    assert everything == store.backend.search_chunks_fts(project["id"], words, [source["id"]], 5)
    assert store.backend.search_chunks_fts(project["id"], words, [], 5) == []  # no eligible source is not "all of them"
    assert store.backend.search_chunks_fts(project["id"], [], None, 5) == []
    records = [store.remember(project["id"], {"kind": "decision", "key": f"same-{number}",
                                              "content": "retry budget stays"}, [source["id"]])["id"]
               for number in range(6)]
    found = store.backend.search_records_fts(project["id"], words, records, 4)
    assert [row["id"] for row in found] == records[:4]  # a tie of records: stored first, also at the cut


def test_vectors_read_without_a_source_filter_are_the_filtered_ones(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    source, ids = _chunks_of_equal_text(store, project, root, count=6)
    retriever = Retriever(store, store.settings, ollama=_FakeEmbedOllama({"retry": [1.0, 0.0, 0.0, 0.0]}))
    for chunk_id in ids:
        asyncio.run(retriever.embed_pending({"project_id": project["id"], "payload": {"chunk_id": chunk_id}}))
    vector = [0.9, 0.1, 0.0, 0.0]
    namespace = retriever.embedding_key
    present, unfiltered, warning = store.backend.search_vectors(project["id"], namespace, vector, None, 4)
    assert present is True and warning is None and len(unfiltered) == 4
    _, filtered, _ = store.backend.search_vectors(project["id"], namespace, vector, [source["id"]], 4)
    assert {row["chunk_id"] for row in unfiltered} <= set(ids) and len(filtered) == 4
    assert [round(row["distance"], 6) for row in unfiltered] == [round(row["distance"], 6) for row in filtered]
    with statements(store) as empty_seen:
        present_empty, none_eligible, warning_empty = store.backend.search_vectors(project["id"], namespace, vector, [], 4)
    assert present_empty is True and none_eligible == [] and warning_empty is None
    assert len(empty_seen) == 1  # vector_indexes check only: no neighbor search sent when eligible_sources is empty
    # In a search the equal distances come in the order of the chunk ids, whatever order the index gave them in.
    found = retriever.search(project["id"], "unrelated words", 4, vector, namespace)
    assert [hit["id"] for hit in found] == ids[:4]


def test_the_state_of_the_embed_jobs_is_one_query(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    source, ids = _chunks_of_equal_text(store, project, root, count=3)
    retriever = Retriever(store, store.settings, ollama=_FakeEmbedOllama({"retry": [1.0, 0.0, 0.0, 0.0]}))
    asyncio.run(retriever.embed_pending({"project_id": project["id"], "payload": {"chunk_id": ids[0]}}))
    store.enqueue("embed", project["id"], {"chunk_id": ids[1]}, "embed-1")
    retriever.search(project["id"], "retry budget", 4, [1.0, 0.0, 0.0, 0.0], retriever.embedding_key)  # sets things up
    retriever.warnings.clear()
    with statements(store) as seen:
        retriever.search(project["id"], "retry budget", 4, [1.0, 0.0, 0.0, 0.0], retriever.embedding_key)
    assert len(reads_of(seen, "jobs")) == 1, seen  # pending and failed are told by the one read
    assert any(warning.startswith(VECTORS_BUILDING) for warning in retriever.warnings), retriever.warnings


def test_a_search_with_no_job_pending_or_failed_reads_the_jobs_once(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    source, ids = _chunks_of_equal_text(store, project, root, count=3)
    retriever = Retriever(store, store.settings, ollama=_FakeEmbedOllama({"retry": [1.0, 0.0, 0.0, 0.0]}))
    for chunk_id in ids:
        asyncio.run(retriever.embed_pending({"project_id": project["id"], "payload": {"chunk_id": chunk_id}}))
    vector = [1.0, 0.0, 0.0, 0.0]
    retriever.search(project["id"], "retry budget", 4, vector, retriever.embedding_key)  # sets things up
    retriever.warnings.clear()
    with statements(store) as seen:
        retriever.search(project["id"], "retry budget", 4, vector, retriever.embedding_key)
    assert len(reads_of(seen, "jobs")) == 1, seen  # main counted the pending ones, then read the failed ones again
    assert not retriever.warnings, retriever.warnings


def _project(store, tmp_path):
    project, root = _seed_project(store, tmp_path)
    (root / "pkg").mkdir()
    (root / "pkg" / "config.py").write_text(CONFIG)
    (root / "pkg" / "cockpit.py").write_text(COCKPIT)
    index_project(store, project["id"])
    return project, root


def test_the_definitions_of_an_answer_take_one_read_for_each_kind_and_list_no_sources(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, _root = _project(store, tmp_path)
    agent = KnowledgeAgent(store, store.settings, FakeOllama())
    with statements(store) as seen:
        found = agent._definitions(project["id"], QUESTION, HITS, {})
    assert found and any("5102" in item["text"] for item in found)
    kind = store.backend.backend_kind
    node_reads = reads_of(seen, "nodes")
    assert 1 <= len(node_reads) <= 4 and not any("source_id IN" in sql for sql in node_reads), node_reads  # one a kind
    assert not any("FROM sources" in sql and "metadata.root" in sql for sql in seen), seen  # the list of sources
    assert len(seen) <= DEFINITION_STATEMENTS[kind], (kind, len(seen), seen)
    print(f"{kind}: the definitions take {len(seen)} statements")


def test_a_kind_with_more_rows_than_the_read_takes_gives_the_same_definitions_on_both(contract_store, tmp_path, monkeypatch):  # noqa: F811
    store = contract_store
    project, _root = _project(store, tmp_path)
    agent = KnowledgeAgent(store, store.settings, FakeOllama())
    narrow = [item["text"] for item in agent._definitions(project["id"], QUESTION, HITS, {})]
    monkeypatch.setattr(definitions_module, "SCAN_ROWS", 1)  # every kind is read again, in the worktree's sources
    assert narrow and [item["text"] for item in agent._definitions(project["id"], QUESTION, HITS, {})] == narrow


def test_definition_nodes_read_without_a_source_filter_are_the_filtered_ones(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, _root = _project(store, tmp_path)
    retriever = _retriever(store)
    pid, root, roots = retriever._scope(project["id"])
    eligible = sorted(retriever._source_ids(pid, root, roots))
    backend = store.backend
    for kind in ({"mode": "code", "names": ["cockpit_port"]}, {"mode": "plain", "names": ["cockpit_port", "port"]},
                 {"mode": "pattern", "pattern": r"^(?:.*[_-])?port(?:[_-].*)?$"}):
        everything = backend.search_definition_nodes(pid, None, limit=50, **kind)
        assert everything and everything == backend.search_definition_nodes(pid, eligible, limit=50, **kind), kind
    assert backend.search_definition_nodes(pid, [], mode="code", names=["cockpit_port"]) == []
    rows = find_definitions(store, retriever, project["id"], QUESTION, [HITS[0]["text"]])
    assert ("Settings.cockpit_port", "pkg/config.py") in [(row["symbol"]["name"], row["path"]) for row in rows]


def test_the_checks_of_many_files_take_a_statement_each_not_a_dozen(contract_store, tmp_path):  # noqa: F811
    store = contract_store
    project, root = _seed_project(store, tmp_path)
    _write(root, 12)
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, store.settings, FakeOllama())
    hits = []
    for row in store.backend.find("chunks", {"project_id": project["id"], "is_current": True}):
        source = store.get_source(row["source_id"])
        hits.append({"id": row["id"], "source_id": row["source_id"], "text": row["text"], "line_start": 1,
                     "line_end": 2, "uri": source["uri"], "kind": "code"})
    assert len(hits) == 12
    scope = agent._check_scope(project["id"])
    with statements(store) as seen:
        shown = agent._hits(hits, project["id"], {}, None, "budget", False, checked={}, scope=scope)
    assert len(shown) == 12 and len(seen) <= 1 + len(hits), seen  # the rows of the sources together, one check a file
    with statements(store) as without:
        again = agent._hits(hits, project["id"], {}, None, "budget", False, checked={})
    assert again == shown and len(without) >= 8 * len(hits), len(without)  # what a check cost: the scope for each file


def test_the_index_of_the_kind_of_a_node_is_built_on_a_new_sqlite_store_and_on_an_upgrade(tmp_path):
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()

    def indexes(path):
        conn = sqlite3.connect(path)
        try:
            return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='nodes'")}
        finally:
            conn.close()
    store = Store(data_dir, settings=settings, backend="sqlite")
    project, root = _project(store, tmp_path)
    path = store.backend.db_path
    expected = [(row["label"], row["source_id"]) for row in store.backend.search_definition_nodes(
        project["id"], None, mode="code", names=["cockpit_port"], limit=50)]
    assert expected and "idx_nodes_kind" in indexes(path)  # a new store
    version = store.backend._conn().execute("PRAGMA user_version").fetchone()[0]
    store.close()
    # As a store of schema version 5, made before this index (#428): no index, the earlier version in both places.
    conn = sqlite3.connect(path)
    conn.execute("DROP INDEX idx_nodes_kind")
    conn.execute("PRAGMA user_version = 5")
    conn.execute("UPDATE devbrain_meta SET doc = ? WHERE name = 'schema_version'",
                 (json.dumps({"name": "schema_version", "value": 5}),))
    conn.commit()
    conn.close()
    assert "idx_nodes_kind" not in indexes(path)
    # The storage layer's reader builds nothing and reads the same definitions, slower.
    reader = SQLiteBackend(path, read_only=True)
    try:
        read = [(row["label"], row["source_id"]) for row in reader.search_definition_nodes(
            project["id"], None, mode="code", names=["cockpit_port"], limit=50)]
    finally:
        reader.close()
    assert read == expected and "idx_nodes_kind" not in indexes(path)
    # The writer's next start builds it and stamps version 6.
    reopened = Store(data_dir, settings=settings, backend="sqlite")
    try:
        assert "idx_nodes_kind" in indexes(path)
        assert reopened.backend._conn().execute("PRAGMA user_version").fetchone()[0] == version == SQLITE_SCHEMA_VERSION
        assert [(row["label"], row["source_id"]) for row in reopened.backend.search_definition_nodes(
            project["id"], None, mode="code", names=["cockpit_port"], limit=50)] == expected
    finally:
        reopened.close()
