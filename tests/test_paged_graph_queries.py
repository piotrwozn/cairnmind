"""Regression tests for keyset-paged graph scans and connect-only/SQLite service announcements."""
from __future__ import annotations

from cairnmind.cli_cmds import first_start
from cairnmind.cli_cmds.io import say_service_started
from cairnmind.config import Settings
from cairnmind.scip import ingest, ingest_graph
from cairnmind.scip.ingest import forget_index_signature, index_project
from cairnmind.storage import graph_duplicates, storage_query
from cairnmind.storage.storage_query import ColumnSpec, db_find_paged
from cairnmind.store import Store


class _FakePagedTarget:
    """In-memory fake implementing `.find()` with keyset `>` filter, ORDER BY, and LIMIT."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.calls: list[dict] = []

    def find(self, collection, where=(), *, columns=None, order_by=None, limit=None, distinct=False):
        self.calls.append({
            "collection": collection,
            "where": where,
            "columns": columns,
            "order_by": order_by,
            "limit": limit,
            "distinct": distinct,
        })
        filtered = list(self.rows)
        for cond in where or ():
            if cond.op == "=":
                filtered = [r for r in filtered if r.get(cond.field) == cond.value]
            elif cond.op == ">":
                filtered = [r for r in filtered if r.get(cond.field) > cond.value]
        filtered.sort(key=lambda r: r["id"])
        if limit is not None:
            filtered = filtered[:limit]
        if columns is None:
            return [dict(r) for r in filtered]
        selected = [(c.field, c.alias or c.field) if isinstance(c, ColumnSpec) else (c, c) for c in columns]
        return [{alias: r.get(field) for field, alias in selected} for r in filtered]


def test_db_find_paged_collects_all_pages_and_strips_added_key() -> None:
    target = _FakePagedTarget([
        {"id": "e4", "kind": "calls", "project_id": "p1"},
        {"id": "e1", "kind": "imports", "project_id": "p1"},
        {"id": "e5", "kind": "defines", "project_id": "p1"},
        {"id": "e2", "kind": "calls", "project_id": "p2"},
        {"id": "e3", "kind": "imports", "project_id": "p1"},
    ])
    rows = db_find_paged(target, "edges", {"project_id": "p1"}, columns=("kind",), page_size=2)
    assert rows == [
        {"kind": "imports"},
        {"kind": "imports"},
        {"kind": "calls"},
        {"kind": "defines"},
    ]
    assert [c["limit"] for c in target.calls] == [2, 2, 2]

    rows_with_alias = db_find_paged(
        target, "edges", {"project_id": "p1"}, columns=(ColumnSpec("id", "edge_id"), "kind"), page_size=2
    )
    assert [r["edge_id"] for r in rows_with_alias] == ["e1", "e3", "e4", "e5"]


def test_db_find_paged_stops_if_cursor_does_not_advance() -> None:
    class _StuckTarget:
        def __init__(self) -> None:
            self.count = 0

        def find(self, *args, **kwargs):
            self.count += 1
            return [{"id": "same"}, {"id": "same"}]

    stuck = _StuckTarget()
    rows = db_find_paged(stuck, "edges", page_size=2)
    assert len(rows) == 4
    assert stuck.count == 2  # stops immediately once next_after == after


def test_stored_graph_is_and_build_graph_paginate_large_graphs(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for idx in range(6):
        (repo / f"mod_{idx}.py").write_text(
            f"def fn_{idx}():\n    return {idx}\n\ndef caller_{idx}():\n    return fn_{idx}()\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(ingest, "RACY_WINDOW_NS", -10**12)
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True, backend="sqlite", db_path=str(tmp_path / "store.db"))
    store = Store(data_dir, settings=settings)
    store.init()
    project = store.add_project("paged_proj", str(repo))
    index_project(store, project["id"])

    call_sizes: list[int] = []
    real_paged = db_find_paged

    def small_page_spy(target, collection, where=(), *, columns=None, page_size=5000, key="id"):
        rows = real_paged(target, collection, where, columns=columns, page_size=4, key=key)
        call_sizes.append(len(rows))
        return rows

    monkeypatch.setattr(ingest_graph, "db_find_paged", small_page_spy)
    monkeypatch.setattr(storage_query, "DEFAULT_PAGE_SIZE", 4)

    # Clear process-local remembered graph so index_project exercises _stored_graph_is across paged slices.
    forget_index_signature(store, project["id"])
    res = index_project(store, project["id"])
    assert res["graph_unchanged"] is True
    assert res["edges"] > 4 and res["nodes"] > 4
    assert any(size > 4 for size in call_sizes)

    # Modify one file after clearing signature so _build_graph runs paged stored/previous_nodes scans.
    call_sizes.clear()
    forget_index_signature(store, project["id"])
    (repo / "mod_0.py").write_text(
        "def fn_0():\n    return 99\n\ndef caller_0():\n    return fn_0()\n",
        encoding="utf-8",
    )
    res2 = index_project(store, project["id"])
    assert res2["graph_unchanged"] is False
    assert res2["edges"] > 4
    assert any(size > 4 for size in call_sizes)


def test_graph_duplicates_copies_paginates_by_rid() -> None:
    calls: list[tuple[str, dict | None]] = []

    class _Tx:
        def query(self, sql: str, params=None):
            calls.append((sql, params))
            if params and "rid" in params:
                if params["rid"] == "#1:1":
                    return [{"rid": "#1:2", "id": "dup"}, {"rid": "#1:3", "id": "uniq"}]
                assert params["rid"] == "#1:3"
                return []
            return [{"rid": "#1:0", "id": "dup"}, {"rid": "#1:1", "id": "other"}]

    copies = graph_duplicates._copies(_Tx(), "edges", "p1", page_size=2)
    assert copies == {"dup": ["#1:0", "#1:2"]}
    assert len(calls) == 3
    assert "ORDER BY @rid LIMIT 2" in calls[0][0]
    assert "@rid > :rid" in calls[1][0]


def test_say_service_started_tailors_engine_claim_by_mode(tmp_path, monkeypatch, capsys) -> None:
    for var in (
        "CAIRNMIND_ARCADE_CONNECT_URL",
        "DEVBRAIN_ARCADE_CONNECT_URL",
        "CAIRNMIND_ARCADE_URL",
        "DEVBRAIN_ARCADE_URL",
        "CAIRNMIND_BACKEND",
        "DEVBRAIN_BACKEND",
    ):
        monkeypatch.delenv(var, raising=False)
    managed = Settings.load(tmp_path / "managed", create=True)
    say_service_started(managed)
    assert "starts the database engine" in capsys.readouterr().err

    connect = Settings.load(tmp_path / "connect", create=True)
    connect.arcade_connect_url = "https://db.example.com:2490"
    say_service_started(connect)
    err_connect = capsys.readouterr().err
    assert "starts the database engine" not in err_connect
    assert first_start.SERVICE_STARTED_NO_ENGINE.format(url=connect.url, data_dir=connect.data_dir) in err_connect

    sqlite_cfg = Settings.load(tmp_path / "sqlite", create=True, backend="sqlite", db_path=str(tmp_path / "s.db"))
    say_service_started(sqlite_cfg)
    err_sqlite = capsys.readouterr().err
    assert "starts the database engine" not in err_sqlite
    assert first_start.SERVICE_STARTED_NO_ENGINE in first_start.MESSAGES
