"""Hits with an equal score come in an order that does not depend on the process (issue #424).

Their order was the engine's (it promises none at a tie, also at its own LIMIT) and the order was not a stated rule.
The rule now: in each full-text ranking, after the score, the chunk or record that was stored first (the record id of the
engine, the rowid of SQLite: each grows with every insert; not the random uuid, which would give a store of the same
content another order every time), applied where the ranking is made, so that the cut to the limit is stable too. A
definition goes by the id of its node, the vector ranking by chunk id. The fusion keeps its old rule: a hit of the
full-text ranking beats a vector hit of the same score, and that one a record. The vector stand-in below is ordered
by a set to show that the code sorts whatever order the index gives; the parent was not shown to differ between seeds.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from test_knowledge import FakeOllama, workspace  # noqa: F401  (workspace is a fixture)

from cairnmind.agents.retrieval import Retriever
from cairnmind.scip.definitions import rank_definitions

TEXT = "def retry_limit():\n    return 'retry budget'\n"
QUESTION = "retry budget"

# Run by a subprocess with its own hash seed: the same searches, the ids of their hits in order.
SCRIPT = '''
import json, sys
from pathlib import Path
from cairnmind.config import Settings
from cairnmind.agents.retrieval import Retriever
from cairnmind.store import Store

store = Store(Path(sys.argv[1]))
settings, project = store.settings, sys.argv[2]
retriever = Retriever(store, settings, None)
text = [hit["id"] for hit in retriever.search(project, "retry budget", 5)]
ids = [row["id"] for row in store.query("SELECT id FROM chunks WHERE is_current=true")]
real = store.query


def query(sql, params=None, *args, **kwargs):
    if "vector.neighbors" in sql:  # a stand-in vector ranking: equal distances, in the order of a set (hash seed)
        return [{"chunk_id": chunk, "distance": 0.5} for chunk in set(ids)]
    return real(sql, params, *args, **kwargs)


store.query = query
fused = [hit["id"] for hit in retriever.search(project, "retry budget", 5, [1.0, 0.0, 0.0], "ns")]
print(json.dumps({"text": text, "fused": fused}))
'''


def _project(workspace):  # noqa: F811
    store, project, settings = workspace
    root = Path(project["root"])
    source = store.snapshot(project["id"], str(root / "same.py"), TEXT, "code", metadata={"path": str(root / "same.py")})
    ids = sorted(str(uuid4()) for _ in range(12))
    for chunk_id in reversed(ids):  # stored in the opposite order to the ids: the rule is the order of storing, not the id
        store.command("INSERT INTO chunks CONTENT :doc", {"doc": {
            "id": chunk_id, "project_id": project["id"], "source_id": source["id"], "text": TEXT,
            "line_start": 1, "line_end": 2, "metadata": {}, "is_current": True}})
    store.command("INSERT INTO vector_indexes CONTENT :doc", {"doc": {
        "id": "registry", "project_id": project["id"], "model": settings.embedding_model, "namespace": "ns",
        "dimension": 3, "type_name": "absent", "index_name": "absent[vector]"}})
    return store, project, settings, ids


def test_chunks_with_an_equal_score_are_cut_and_ordered_as_stored(workspace):  # noqa: F811
    store, project, settings, ids = _project(workspace)
    found = Retriever(store, settings, FakeOllama()).search(project["id"], QUESTION, 5)
    assert [hit["id"] for hit in found] == list(reversed(ids))[:5]


def test_a_fused_tie_goes_to_the_full_text_hit_not_to_the_smaller_id(workspace):  # noqa: F811
    store, project, settings, ids = _project(workspace)
    source_id = store.query("SELECT source_id FROM chunks WHERE id=:id", {"id": ids[0]})[0]["source_id"]
    smaller = "00000000-0000-4000-8000-000000000000"  # sorts before every chunk id of the full-text ranking
    store.command("INSERT INTO chunks CONTENT :doc", {"doc": {
        "id": smaller, "project_id": project["id"], "source_id": source_id, "text": "unrelated words",
        "line_start": 1, "line_end": 1, "metadata": {}, "is_current": True}})
    real = store.query
    store.query = lambda sql, params=None, *a, **k: (
        [{"chunk_id": smaller, "distance": 0.1}] if "vector.neighbors" in sql else real(sql, params, *a, **k))
    found = Retriever(store, settings, FakeOllama()).search(project["id"], QUESTION, 1, [1.0, 0.0, 0.0], "ns")
    assert [hit["id"] for hit in found] == [ids[-1]]  # both score 1/61; the full-text ranking came first (stored first: ids[-1])


def test_definitions_with_every_key_equal_are_ordered_by_node_id():
    def row(node_id):
        return {"node_id": node_id, "source_id": "s", "path": "pkg/a.py",
                "symbol": {"name": "RETRY_LIMIT", "kind": "constant", "line_start": 3}}
    first = rank_definitions("What is the retry limit?", [row("n2"), row("n3"), row("n1")])
    again = rank_definitions("What is the retry limit?", [row("n3"), row("n1"), row("n2")])
    assert [item["node_id"] for item in first] == [item["node_id"] for item in again] == ["n1", "n2", "n3"]


def test_the_same_search_in_two_processes_with_other_hash_seeds_gives_the_same_order(workspace):  # noqa: F811
    store, project, settings, ids = _project(workspace)
    runs = []
    for seed in ("1", "2"):
        done = subprocess.run([sys.executable, "-c", SCRIPT, str(settings.data_dir), project["id"]],
                              env={**os.environ, "PYTHONHASHSEED": seed}, capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stderr[-2000:]
        runs.append(json.loads(done.stdout.strip().splitlines()[-1]))
    assert runs[0] == runs[1]
    assert runs[0]["text"] == list(reversed(ids))[:5] and len(runs[0]["fused"]) == 5
