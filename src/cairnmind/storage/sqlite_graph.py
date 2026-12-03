"""SQLite FTS5 search, graph operations, bounded recursive BFS, and symbol/URI search mixin."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import deque
from itertools import islice
from typing import TYPE_CHECKING, Any

from cairnmind.storage.sqlite_schema import fts_text, quote_fts5_query
from cairnmind.storage.storage_query import folded_nfc, graph_node_order_key, sqlite_id_filter_sql


class _SQLiteGraphMixin:
    """Mixin implementing FTS5, graph mutations/BFS, and symbol/URI queries for SQLiteBackend."""

    if TYPE_CHECKING:
        _fts_latencies_ms: deque[float]
        _graph_latencies_ms: deque[float]

        def _conn(self) -> sqlite3.Connection: ...

        def insert_document(self, tx: Any, collection: str, data: dict[str, Any]) -> dict[str, Any]: ...

        def update_where(
            self,
            tx: Any,
            collection: str,
            *,
            set_fields: dict[str, Any] | None = None,
            remove_fields: Any = (),
            where: Any = (),
        ) -> list[dict[str, Any]]: ...

        def delete_where(
            self,
            tx: Any,
            collection: str,
            where: Any = (),
            *,
            limit: int | None = None,
        ) -> list[dict[str, Any]]: ...

    # --- Full-Text Search (FTS5 + BM25, TEMP TABLE safe for large eligible lists) ---

    def search_chunks_fts(
        self,
        project_id: str,
        words: list[str],
        eligible_sources: list[str] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """The best ``limit`` current chunks, a tie decided by the engine's record order (``rowid``, #424), of
        ``eligible_sources``; ``None`` reads the ranking of the whole project (the caller keeps the chunks whose
        source it accepts). The rowid grows with every insert, so here it is the order of storing."""
        if not words or (eligible_sources is not None and not eligible_sources):
            return []
        fts_query = quote_fts5_query([fts_text(word) for word in words])
        if not fts_query:
            return []
        from cairnmind.storage.storage_query import sqlite_id_filter_sql
        t0 = time.monotonic()
        conn = self._conn()
        src_clause, src_params = (
            ("1=1", []) if eligible_sources is None else sqlite_id_filter_sql(conn, "c.source_id", eligible_sources, slot=0))
        rows = conn.execute(
            f"SELECT c.doc, -bm25(chunks_fts) AS score "
            f"FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.id "
            f"WHERE chunks_fts MATCH ? AND c.project_id = ? AND c.is_current = 1 "
            f"AND {src_clause} "
            f"ORDER BY bm25(chunks_fts) ASC, c.rowid ASC LIMIT ?",
            [fts_query, project_id, *src_params, int(limit)],
        ).fetchall()
        self._fts_latencies_ms.append((time.monotonic() - t0) * 1000.0)
        return [{**json.loads(row[0]), "search_score": float(row[1])} for row in rows]

    def search_records_fts(
        self,
        project_id: str,
        words: list[str],
        eligible_records: list[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        if not words or not eligible_records:
            return []
        fts_query = quote_fts5_query([fts_text(word) for word in words])
        if not fts_query:
            return []
        from cairnmind.storage.storage_query import sqlite_id_filter_sql
        t0 = time.monotonic()
        conn = self._conn()
        rec_clause, rec_params = sqlite_id_filter_sql(conn, "r.id", eligible_records, slot=0)
        rows = conn.execute(
            f"SELECT r.doc, -bm25(records_fts) AS score "
            f"FROM records_fts JOIN records r ON r.id = records_fts.id "
            f"WHERE records_fts MATCH ? AND r.project_id = ? AND r.status <> 'superseded' "
            f"AND {rec_clause} "
            f"ORDER BY bm25(records_fts) ASC, r.rowid ASC LIMIT ?",  # a tie: the record stored first (#424)
            [fts_query, project_id, *rec_params, int(limit)],
        ).fetchall()
        self._fts_latencies_ms.append((time.monotonic() - t0) * 1000.0)
        return [{**json.loads(row[0]), "search_score": float(row[1])} for row in rows]

    def words_in_current_chunks(self, project_id: str, words: list[str]) -> list[str]:
        words = list(dict.fromkeys(str(word) for word in words if str(word).strip()))
        if not words:
            return []
        pairs = [[word, q] for word in words if (q := quote_fts5_query([fts_text(word)]))]
        if not pairs:
            return []
        rows = self._conn().execute(
            "SELECT json_extract(j.value, '$[0]') FROM json_each(?) AS j "
            "WHERE EXISTS (SELECT 1 FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.id "
            "WHERE chunks_fts MATCH json_extract(j.value, '$[1]') AND c.project_id = ? AND c.is_current = 1)",
            (json.dumps(pairs), project_id),
        ).fetchall()
        matched = {row[0] for row in rows}
        return [word for word in words if word in matched]

    # --- Graph (Vertices, Edges, Cycle-Guarded WITH RECURSIVE Bounded BFS) ---

    def upsert_vertex(self, tx: Any, node: dict[str, Any], *, existing: bool = False) -> dict[str, Any]:
        if existing:
            self.update_where(tx, "nodes", set_fields=node, where={"id": node["id"]})
        elif hasattr(tx, "create_vertex"):
            tx.create_vertex("nodes", node)
        else:
            self.insert_document(tx, "nodes", node)
        return node

    def upsert_edge(
        self,
        tx: Any,
        edge: dict[str, Any],
        *,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if existing:
            if any(existing.get(k) != edge[k] for k in ("project_id", "from_id", "to_id")):
                self.delete_where(tx, "edges", {"id": edge["id"]})
            else:
                self.update_where(tx, "edges", set_fields=edge, where={"id": edge["id"]})
                return edge
        if hasattr(tx, "create_edge"):
            tx.create_edge("edges", edge)
        else:
            self.insert_document(tx, "edges", edge)
        return edge

    def write_graph_batch(
        self,
        tx: Any,
        project_id: str,
        created_nodes: list[dict[str, Any]],
        updated_nodes: list[dict[str, Any]],
        created_edges: list[dict[str, Any]],
    ) -> None:
        for node in created_nodes:
            self.upsert_vertex(tx, node, existing=False)
        for node in updated_nodes:
            self.upsert_vertex(tx, node, existing=True)
        for edge in created_edges:
            self.upsert_edge(tx, edge, existing=None)

    def delete_graph_nodes(
        self,
        tx: Any,
        project_id: str,
        node_ids: list[str],
    ) -> list[dict[str, Any]]:
        if not node_ids:
            return [{"count": 0}]
        from cairnmind.storage.storage_query import eq, is_in
        return self.delete_where(tx, "nodes", [eq("project_id", project_id), is_in("id", list(node_ids))])

    def delete_graph_edges(
        self,
        tx: Any,
        project_id: str,
        edge_ids: list[str],
        *,
        kinds: Any = None,
    ) -> list[dict[str, Any]]:
        if not edge_ids:
            return [{"count": 0}]
        from cairnmind.storage.storage_query import eq, is_in
        conds: list[Any] = [is_in("id", list(edge_ids))]
        if kinds is not None:
            conds = [eq("project_id", project_id), is_in("kind", list(kinds)), *conds]
        return self.delete_where(tx, "edges", conds)

    def search_graph_seeds(
        self,
        project_id: str,
        exact_query: str,
        seed_sources: list[str],
        words: list[str],
        eligible_nodes: list[str],
        limit: int = 7,
    ) -> list[dict[str, Any]]:
        cap = int(limit)
        if not eligible_nodes or cap <= 0:
            return []
        conn = self._conn()
        elig_clause, elig_params = sqlite_id_filter_sql(conn, "id", eligible_nodes, slot=0)
        seed_source_set = set(seed_sources)
        folded_words = [folded_nfc(str(w)) for w in words if str(w)]

        def matches(node_id: Any, source_id: Any, label: Any) -> bool:
            if node_id == exact_query or source_id in seed_source_set:
                return True
            if not folded_words:
                return False
            folded_label = folded_nfc(str(label or ""))
            return any(term in folded_label for term in folded_words)

        rows = conn.execute(
            f"SELECT id, kind, source_id, label, json_extract(doc, '$.metadata') FROM nodes "
            f"WHERE project_id = ? AND is_current = 1 "
            f"AND {elig_clause} "
            f"AND (json_extract(doc, '$.metadata.status') IS NULL "
            f"     OR json_extract(doc, '$.metadata.status') <> 'superseded')",
            [project_id, *elig_params],
        ).fetchall()
        matched = [r for r in rows if matches(r[0], r[2], r[3])]
        matched.sort(key=lambda r: graph_node_order_key(r[1], r[2], r[3], r[4], r[0]))
        return [{"id": row[0]} for row in matched[:cap]]

    def traverse_graph(
        self,
        project_id: str,
        seed_ids: list[str],
        eligible_nodes: list[str],
        eligible_edges: list[str],
        *,
        max_depth: int = 4,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Cycle-safe vertex-deduplicated bounded BFS over SQLite nodes and edges."""
        cap, max_d = int(limit), int(max_depth)
        if not seed_ids or not eligible_nodes or cap <= 0 or max_d < 0:
            return []
        t0 = time.monotonic()
        conn = self._conn()
        seed_clause, seed_params = sqlite_id_filter_sql(conn, "id", seed_ids, slot=0)
        node_clause, node_params = sqlite_id_filter_sql(conn, "id", eligible_nodes, slot=1)
        seed_rows = conn.execute(
            f"SELECT id, kind, source_id, label, json_extract(doc, '$.metadata') FROM nodes "
            f"WHERE project_id = ? AND is_current = 1 "
            f"AND {seed_clause} AND {node_clause} "
            f"AND (json_extract(doc, '$.metadata.status') IS NULL "
            f"     OR json_extract(doc, '$.metadata.status') <> 'superseded')",
            [project_id, *seed_params, *node_params],
        ).fetchall()
        seed_rows.sort(key=lambda r: graph_node_order_key(r[1], r[2], r[3], r[4], r[0]))
        seed_rows = seed_rows[:cap]
        visited: dict[str, int] = {row[0]: 0 for row in seed_rows}
        frontier: list[str] = [row[0] for row in seed_rows]
        if frontier and eligible_edges and len(visited) < cap:
            edge_clause, edge_params = sqlite_id_filter_sql(conn, "e.id", eligible_edges, slot=2)
            vn_clause, vn_params = sqlite_id_filter_sql(conn, "n.id", eligible_nodes, slot=1)
            for depth in range(1, max_d + 1):
                if not frontier or len(visited) >= cap:
                    break
                from_clause, from_params = sqlite_id_filter_sql(conn, "e.from_id", frontier, slot=3)
                to_clause, to_params = sqlite_id_filter_sql(conn, "e.to_id", frontier, slot=4)
                neighbor_rows = conn.execute(
                    f"""
                    SELECT DISTINCT n.id, n.kind, n.source_id, n.label, json_extract(n.doc, '$.metadata')
                    FROM (
                        SELECT e.to_id AS dst FROM edges e
                        WHERE e.project_id = ? AND e.is_current = 1 AND e.status <> 'superseded'
                          AND {edge_clause} AND {from_clause}
                        UNION
                        SELECT e.from_id AS dst FROM edges e
                        WHERE e.project_id = ? AND e.is_current = 1 AND e.status <> 'superseded'
                          AND {edge_clause} AND {to_clause}
                    ) step
                    JOIN nodes n ON n.id = step.dst
                    WHERE n.project_id = ? AND n.is_current = 1
                      AND {vn_clause}
                      AND (json_extract(n.doc, '$.metadata.status') IS NULL
                           OR json_extract(n.doc, '$.metadata.status') <> 'superseded')
                    """,
                    [
                        project_id, *edge_params, *from_params,
                        project_id, *edge_params, *to_params,
                        project_id, *vn_params,
                    ],
                ).fetchall()
                neighbor_rows.sort(key=lambda r: graph_node_order_key(r[1], r[2], r[3], r[4], r[0]))
                next_frontier: list[str] = []
                for nid, *_ in neighbor_rows:
                    if nid not in visited:
                        visited[nid] = depth
                        next_frontier.append(nid)
                        if len(visited) >= cap:
                            break
                frontier = next_frontier
        selected = list(visited.items())[:cap]
        if not selected:
            self._graph_latencies_ms.append((time.monotonic() - t0) * 1000.0)
            return []
        sel_clause, sel_params = sqlite_id_filter_sql(conn, "id", [nid for nid, _ in selected], slot=0)
        doc_rows = conn.execute(
            f"SELECT id, doc FROM nodes WHERE project_id = ? AND {sel_clause}",
            [project_id, *sel_params],
        ).fetchall()
        docs = {row[0]: json.loads(row[1]) for row in doc_rows}
        self._graph_latencies_ms.append((time.monotonic() - t0) * 1000.0)
        return [{**docs[nid], "distance": dist} for nid, dist in selected if nid in docs]

    # --- Symbol & URI Search ---

    def search_definition_nodes(
        self,
        project_id: str,
        eligible_sources: list[str] | None,
        *,
        mode: str,
        pattern: str | None = None,
        names: list[str] | None = None,
        owner: str | None = None,
        file_pattern: str | None = None,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        """The first ``limit`` symbol nodes of a kind of match, by label, path, line and id, of ``eligible_sources``;
        ``None`` reads them of the whole project, for a caller that filters the rows' sources itself (#408)."""
        if eligible_sources is not None and not eligible_sources:
            return []
        from cairnmind.storage.storage_query import sqlite_id_filter_sql
        conn = self._conn()
        src_clause, src_params = (
            ("1=1", []) if eligible_sources is None else sqlite_id_filter_sql(conn, "source_id", eligible_sources, slot=0))
        rows = conn.execute(
            f"SELECT doc FROM nodes WHERE project_id = ? AND is_current = 1 AND kind = 'symbol' "
            f"AND {src_clause} "
            f"ORDER BY label, json_extract(doc, '$.metadata.path'), json_extract(doc, '$.metadata.line_start'), id",
            [project_id, *src_params],
        )
        # The rows are read one at a time and the reading stops at `limit` matches, as ArcadeDB's LIMIT does: the
        # symbols of the project are never all held at once (#498). shortcut: a pattern is matched here in Python,
        # so a search that matches nothing still reads every row, one by one; push it into SQL if that ever hurts.
        docs = (json.loads(row[0]) for row in rows)
        if mode in {"code", "plain"}:
            if not names:
                return []
            target_set = set(names)

            def test(doc: dict[str, Any]) -> bool:
                meta = doc.get("metadata") or {}
                return (mode == "code" or meta.get("kind") in {"constant", "field"}) and (
                    doc.get("label") in target_set or meta.get("member") in target_set
                )
        elif mode == "pattern":
            if not pattern:
                return []
            rx = re.compile(pattern)

            def test(doc: dict[str, Any]) -> bool:
                meta = doc.get("metadata") or {}
                mkind = meta.get("kind")
                member = str(meta.get("member") or "").lower()
                label = str(doc.get("label") or "").lower()
                return (mkind in {"field", "parameter"} and bool(rx.fullmatch(member))) or (
                    mkind == "constant" and bool(rx.fullmatch(label))
                )
        elif mode == "context":
            if not pattern or not owner or not file_pattern:
                return []
            rx_name = re.compile(pattern)
            rx_owner = re.compile(owner)
            rx_file = re.compile(file_pattern)

            def test(doc: dict[str, Any]) -> bool:
                meta = doc.get("metadata") or {}
                mkind = meta.get("kind")
                member = str(meta.get("member") or "").lower()
                label = str(doc.get("label") or "").lower()
                mowner = str(meta.get("owner") or "").lower()
                mpath = str(meta.get("path") or "").lower()
                return (
                    mkind == "field"
                    and bool(rx_name.fullmatch(member))
                    and bool(rx_owner.fullmatch(mowner) or rx_file.fullmatch(mpath))
                ) or (mkind == "constant" and bool(rx_name.fullmatch(label)) and bool(rx_file.fullmatch(mpath)))
        else:
            raise ValueError(f"Unknown definition search mode: {mode!r}")

        return [
            {k: doc.get(k) for k in ("id", "label", "source_id", "metadata")}
            for doc in islice((doc for doc in docs if test(doc)), int(limit))
        ]

    def search_sources_by_uri_substring(
        self,
        project_id: str,
        substring: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = self._conn()
        cap = int(limit)
        if cap <= 0:
            return []
        folded = folded_nfc(substring)
        rows = conn.execute(
            "SELECT uri FROM sources WHERE project_id = ? AND is_current = 1 ORDER BY id",
            (project_id,),
        )
        matched: list[dict[str, Any]] = []
        for row in rows:
            uri = str(row[0] or "")
            if folded in folded_nfc(uri):
                matched.append({"uri": uri})
                if len(matched) >= cap:
                    break
        return matched
