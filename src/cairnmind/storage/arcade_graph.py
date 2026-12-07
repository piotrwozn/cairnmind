"""ArcadeDB FTS, vector, native graph, and symbol/URI search mixin for ArcadeBackend."""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.sql import IDENTIFIER, clean_row, json_text, quote_name
from cairnmind.storage.storage_query import folded_nfc, graph_node_order_key

GRAPH_ROWS_PER_REQUEST = 250
WORDS_PER_FTS_BATCH = 200


def vector_type_name(project_id: str, namespace: str, dimension: int) -> str:
    identity = json.dumps([project_id, namespace, dimension], separators=(",", ":"))
    return "vector_" + hashlib.sha256(identity.encode()).hexdigest()[:24]


def _lucene_fts_query(words: list[str]) -> str:
    phrases = [
        f'"{clean}"'
        for raw in words
        if (clean := str(raw).replace("\x00", "").replace("\\", " ").replace('"', " ").strip())
    ]
    return " OR ".join(phrases)


class _ArcadeGraphMixin:
    """Mixin providing FTS, vector, graph, and symbol/URI queries for ArcadeBackend."""

    if TYPE_CHECKING:
        _store: Any
        _vector_indexes: dict[str, dict[str, Any]]

        def update_document(
            self,
            tx: Any,
            collection: str,
            data: dict[str, Any],
            where: str,
            params: dict[str, Any],
        ) -> list[dict[str, Any]]: ...

        def upsert_document(
            self,
            tx: Any,
            collection: str,
            data: dict[str, Any],
            key_field: str = "id",
        ) -> dict[str, Any]: ...

    # --- Full-Text Search ---

    def search_chunks_fts(
        self,
        project_id: str,
        words: list[str],
        eligible_sources: list[str] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """The best ``limit`` current chunks, a tie decided by the engine's record order (``@rid``, #424), of
        ``eligible_sources``; ``None`` reads the ranking of the whole project (the caller keeps the chunks whose
        source it accepts). That order is stable for a store and is the order of storing until a deletion frees a
        slot in the type's one bucket, which a later insert reuses."""
        if not words or (eligible_sources is not None and not eligible_sources):
            return []
        expression = _lucene_fts_query(words)
        if not expression:
            return []
        return self._store.query(
            "SELECT *, $score AS search_score FROM chunks "
            "WHERE SEARCH_INDEX('chunks[text]', :query)=true AND project_id=:project AND is_current=true "
            + ("" if eligible_sources is None else "AND source_id IN :eligible_sources ")
            + f"ORDER BY $score DESC, @rid LIMIT {int(limit)}",
            {"query": expression, "project": project_id}
            | ({} if eligible_sources is None else {"eligible_sources": eligible_sources}),
        )

    def search_records_fts(
        self,
        project_id: str,
        words: list[str],
        eligible_records: list[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        if not words or not eligible_records:
            return []
        expression = _lucene_fts_query(words)
        if not expression:
            return []
        return self._store.query(
            "SELECT *, $score AS search_score FROM records "
            "WHERE SEARCH_INDEX('records[content]', :query)=true AND project_id=:project AND status<>'superseded' "
            "AND id IN :eligible_records "
            f"ORDER BY $score DESC, @rid LIMIT {int(limit)}",  # a tie: the record stored first (#424)
            {"query": expression, "project": project_id, "eligible_records": eligible_records},
        )

    def words_in_current_chunks(self, project_id: str, words: list[str]) -> list[str]:
        words = list(dict.fromkeys(str(word) for word in words if str(word).strip()))
        if not words:
            return []
        pairs = [
            (word, f'"{clean}"')
            for word in words
            if (clean := str(word).replace("\x00", "").replace("\\", " ").replace('"', " ").strip())
        ]
        if not pairs:
            return []
        matched: set[str] = set()
        for start in range(0, len(pairs), WORDS_PER_FTS_BATCH):
            batch = pairs[start:start + WORDS_PER_FTS_BATCH]
            lets = ", ".join(
                f"$w{i} = (SELECT id FROM chunks WHERE SEARCH_INDEX('chunks[text]', :w{i})=true "
                "AND project_id=:project AND is_current=true LIMIT 1)"
                for i in range(len(batch))
            )
            shown = ", ".join(f"$w{i} AS w{i}" for i in range(len(batch)))
            rows = self._store.query(
                f"SELECT {shown} FROM projects LET {lets} WHERE id=:project LIMIT 1",
                {"project": project_id, **{f"w{i}": phrase for i, (_, phrase) in enumerate(batch)}},
            )
            if rows:
                matched.update(word for i, (word, _) in enumerate(batch) if rows[0].get(f"w{i}"))
        return [word for word in words if word in matched]

    # --- Vectors ---

    def ensure_vector_index(
        self,
        project_id: str,
        namespace: str,
        dimension: int,
        model: str,
    ) -> dict[str, Any] | None:
        if not 1 <= dimension <= 8192:
            raise ValueError("Unsupported embedding dimension")
        type_name = vector_type_name(project_id, namespace, dimension)
        index_name = f"{type_name}[vector]"
        if not self._store.query("SELECT id FROM projects WHERE id=:id AND removed_at IS NULL", {"id": project_id}):
            self._vector_indexes.pop(type_name, None)
            return None
        if type_name in self._vector_indexes:
            if self._store.query("SELECT id FROM vector_indexes WHERE id=:id", {"id": type_name}):
                return self._vector_indexes[type_name]
            self._vector_indexes.pop(type_name, None)
        self._store.command(f"CREATE DOCUMENT TYPE {type_name} IF NOT EXISTS")
        self._store.command(f"CREATE PROPERTY {type_name}.id IF NOT EXISTS STRING")
        self._store.command(f"CREATE PROPERTY {type_name}.vector IF NOT EXISTS ARRAY_OF_FLOATS")
        self._store.command(f"CREATE INDEX IF NOT EXISTS ON {type_name}(id) UNIQUE")
        self._store.command(
            f"CREATE INDEX IF NOT EXISTS ON {type_name}(vector) LSM_VECTOR "
            f"METADATA {{dimensions:{dimension}, similarity:'COSINE', idPropertyName:'id'}}"
        )
        values = {
            "id": type_name,
            "project_id": project_id,
            "model": model,
            "namespace": namespace,
            "dimension": dimension,
            "type_name": type_name,
            "index_name": index_name,
        }
        with self._store.transaction() as tx:
            try:
                self._store._require_project(tx, project_id)
            except ValueError:
                self._vector_indexes.pop(type_name, None)
                return None
            self.upsert_document(tx, "vector_indexes", values, key_field="id")
        self._vector_indexes[type_name] = values
        return values

    def has_vector_embedding(
        self,
        project_id: str,
        namespace: str,
        chunk_id: str,
        dimension: int,
        identifier: str,
    ) -> bool:
        type_name = vector_type_name(project_id, namespace, dimension)
        return bool(
            self._store.query(
                f"SELECT id FROM {quote_name(type_name)} WHERE id=:id AND is_current=true",
                {"id": identifier},
            )
        )

    def upsert_embedding(
        self,
        tx: Any,
        values: dict[str, Any],
        index_info: dict[str, Any] | None = None,
    ) -> None:
        self.upsert_document(tx, "embeddings", values, key_field="id")
        type_name = (index_info or {}).get("type_name") or vector_type_name(
            values["project_id"], values["namespace"], int(values["dimension"])
        )
        self.upsert_document(tx, type_name, {**values, "is_current": True}, key_field="id")

    def search_vectors(
        self,
        project_id: str,
        namespace: str,
        query_vector: list[float],
        eligible_sources: list[str] | None,
        limit: int,
    ) -> tuple[bool, list[dict[str, Any]], str | None]:
        """As ``search_chunks_fts``: ``None`` for ``eligible_sources`` is the whole project."""
        indexes = self._store.query(
            "SELECT FROM vector_indexes WHERE project_id=:project AND namespace=:namespace AND dimension=:dimension",
            {"project": project_id, "namespace": namespace, "dimension": len(query_vector)},
        )
        if not indexes:
            return False, [], None
        if (eligible_sources is not None and not eligible_sources) or int(limit) <= 0:
            return True, [], None
        expected = vector_type_name(project_id, namespace, len(query_vector))
        index_name = f"{expected}[vector]"
        try:
            neighbors = self._store.query(
                "SELECT expand(`vector.neighbors`(:index_name, :query_vector, :count, "
                "{efSearch: :ef_search,where: :scope,filter:(SELECT @rid FROM "
                + expected
                + " WHERE project_id=:project AND namespace=:namespace AND is_current=true"
                + ("" if eligible_sources is None else " AND source_id IN :eligible_sources")
                + ")}))",
                {
                    "index_name": index_name,
                    "query_vector": query_vector,
                    "count": int(limit),
                    "ef_search": max(200, int(limit)),
                    "scope": {
                        "project_id": project_id,
                        "namespace": namespace,
                        "is_current": True,
                    },
                    "project": project_id,
                    "namespace": namespace,
                }
                | ({} if eligible_sources is None else {"eligible_sources": eligible_sources}),
            )
            return True, neighbors, None
        except ArcadeError as exc:
            return True, [], f"Native vector search unavailable: {type(exc).__name__}"

    def delete_vectors_for_sources(self, tx: Any, source_ids: list[str]) -> None:
        if not source_ids:
            return
        tx.command("DELETE FROM embeddings WHERE source_id IN :ids", {"ids": source_ids})
        for row in tx.query("SELECT FROM vector_indexes"):
            name = row.get("type_name")
            if name and IDENTIFIER.fullmatch(name) and name.startswith("vector_"):
                tx.command(f"DELETE FROM {quote_name(name)} WHERE source_id IN :ids", {"ids": source_ids})

    def delete_vectors_for_project(self, tx: Any, project_id: str) -> None:
        source_ids = [r["id"] for r in tx.query("SELECT id FROM sources WHERE project_id=:project", {"project": project_id})]
        self.delete_vectors_for_sources(tx, source_ids)
        tx.command("DELETE FROM embeddings WHERE project_id=:project", {"project": project_id})

    # --- Graph (Vertices, Edges, Bounded BFS) ---

    def upsert_vertex(self, tx: Any, node: dict[str, Any], *, existing: bool = False) -> dict[str, Any]:
        if existing:
            self.update_document(tx, "nodes", node, "id=:id", {"id": node["id"], "project_id": node["project_id"]})
        elif hasattr(tx, "create_vertex"):
            tx.create_vertex("nodes", node)
        else:
            tx.command(f"CREATE VERTEX nodes CONTENT {json_text(node)}")
        return node

    def upsert_edge(
        self,
        tx: Any,
        edge: dict[str, Any],
        *,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if existing:
            mine = {"id": edge["id"], "project_id": edge["project_id"]}
            if any(existing.get(k) != edge[k] for k in ("project_id", "from_id", "to_id")):
                tx.command("DELETE FROM edges WHERE id=:id", mine)
            else:
                self.update_document(tx, "edges", edge, "id=:id", mine)
                return edge
        if hasattr(tx, "create_edge"):
            tx.create_edge("edges", edge)
        else:
            tx.command(
                "CREATE EDGE edges FROM (SELECT FROM nodes WHERE id=:from_id) "
                f"TO (SELECT FROM nodes WHERE id=:to_id) CONTENT {json_text(edge)}",
                {"from_id": edge["from_id"], "to_id": edge["to_id"]},
            )
        return edge

    def write_graph_batch(
        self,
        tx: Any,
        project_id: str,
        created_nodes: list[dict[str, Any]],
        updated_nodes: list[dict[str, Any]],
        created_edges: list[dict[str, Any]],
    ) -> None:
        for offset in range(0, len(created_nodes), GRAPH_ROWS_PER_REQUEST):
            part = created_nodes[offset:offset + GRAPH_ROWS_PER_REQUEST]
            stored = tx.command("CREATE VERTEX nodes CONTENT :rows", {"rows": part, "project_id": project_id})
            if len(stored) != len(part):
                raise RuntimeError("The database did not create every graph vertex of a group")
        for offset in range(0, len(updated_nodes), GRAPH_ROWS_PER_REQUEST):
            statements: list[str] = []
            params: dict[str, Any] = {}
            for index, node in enumerate(updated_nodes[offset:offset + GRAPH_ROWS_PER_REQUEST]):
                statements.append(
                    f"UPDATE nodes SET {','.join(f'{quote_name(key)}=:u{index}_{key}' for key in node)} "
                    f"WHERE id=:w{index}"
                )
                params.update({f"u{index}_{key}": value for key, value in node.items()})
                params[f"w{index}"] = node["id"]
            tx.script(statements, params, project_id)
        for offset in range(0, len(created_edges), GRAPH_ROWS_PER_REQUEST):
            part = created_edges[offset:offset + GRAPH_ROWS_PER_REQUEST]
            edge_statements: list[str] = []
            edge_params: dict[str, Any] = {"ids": [edge["id"] for edge in part]}
            for index, edge in enumerate(part):
                edge_statements.append(
                    f"CREATE EDGE edges FROM (SELECT FROM nodes WHERE id=:f{index}) "
                    f"TO (SELECT FROM nodes WHERE id=:t{index}) CONTENT :e{index}"
                )
                edge_params.update({f"f{index}": edge["from_id"], f"t{index}": edge["to_id"], f"e{index}": edge})
            edge_statements.append("SELECT count(*) AS n FROM edges WHERE id IN :ids")
            found = tx.script(edge_statements, edge_params, project_id)
            if not found or found[0].get("n") != len(part):
                raise RuntimeError("The database did not create every graph edge of a group")

    def delete_graph_nodes(
        self,
        tx: Any,
        project_id: str,
        node_ids: list[str],
    ) -> list[dict[str, Any]]:
        if not node_ids:
            return [{"count": 0}]
        return list(
            tx.command(
                "DELETE FROM nodes WHERE project_id=:project AND id IN :ids",
                {"project": project_id, "ids": list(node_ids)},
            )
        )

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
        if kinds is None:
            return list(
                tx.command(
                    "DELETE FROM edges WHERE id IN :ids",
                    {"project": project_id, "ids": list(edge_ids)},
                )
            )
        return list(
            tx.command(
                "DELETE FROM edges WHERE project_id=:project AND kind IN :kinds AND id IN :ids",
                {"project": project_id, "kinds": list(kinds), "ids": list(edge_ids)},
            )
        )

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
        seed_source_set = set(seed_sources)
        folded_words = [folded_nfc(str(w)) for w in words if str(w)]

        def matches(row: dict[str, Any]) -> bool:
            if row.get("id") == exact_query or row.get("source_id") in seed_source_set:
                return True
            if not folded_words:
                return False
            folded_label = folded_nfc(str(row.get("label") or ""))
            return any(term in folded_label for term in folded_words)

        rows = self._store.query(
            "SELECT id, kind, source_id, label, metadata FROM nodes WHERE project_id=:project AND is_current=true "
            "AND id IN :eligible_nodes "
            "AND (metadata.status IS NULL OR metadata.status<>'superseded')",
            {"project": project_id, "eligible_nodes": eligible_nodes},
        )
        matched = [r for r in rows if matches(r)]
        matched.sort(
            key=lambda r: graph_node_order_key(
                r.get("kind"), r.get("source_id"), r.get("label"), r.get("metadata"), r.get("id")
            )
        )
        return [{"id": row["id"]} for row in matched[:cap]]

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
        cap, max_d = int(limit), int(max_depth)
        if not seed_ids or not eligible_nodes or cap <= 0 or max_d < 0:
            return []
        eligible_node_set = {s for s in eligible_nodes if isinstance(s, str)}
        seed_cands = sorted({s for s in seed_ids if isinstance(s, str) and s in eligible_node_set})
        if not seed_cands:
            return []
        seed_rows = self._store.query(
            "SELECT id, kind, source_id, label, metadata FROM nodes WHERE project_id=:project AND is_current=true "
            "AND id IN :cands "
            "AND (metadata.status IS NULL OR metadata.status<>'superseded')",
            {"project": project_id, "cands": seed_cands},
        )
        seed_rows.sort(
            key=lambda r: graph_node_order_key(
                r.get("kind"), r.get("source_id"), r.get("label"), r.get("metadata"), r.get("id")
            )
        )
        seed_rows = seed_rows[:cap]
        visited: dict[str, int] = {str(r["id"]): 0 for r in seed_rows if isinstance(r.get("id"), str)}
        frontier: list[str] = list(visited)
        eligible_edge_set = {e for e in eligible_edges if isinstance(e, str)}
        if frontier and eligible_edge_set and len(visited) < cap:
            for depth in range(1, max_d + 1):
                if not frontier or len(visited) >= cap:
                    break
                frontier_set = set(frontier)
                edge_rows = self._store.query(
                    "SELECT id, from_id, to_id FROM edges WHERE project_id=:project AND is_current=true "
                    "AND status<>'superseded' AND (from_id IN :frontier OR to_id IN :frontier)",
                    {"project": project_id, "frontier": frontier},
                )
                cand_ids = sorted({
                    dst
                    for r in edge_rows
                    if r.get("id") in eligible_edge_set
                    for src, dst in ((r.get("from_id"), r.get("to_id")), (r.get("to_id"), r.get("from_id")))
                    if src in frontier_set and isinstance(dst, str) and dst not in visited and dst in eligible_node_set
                })
                if not cand_ids:
                    break
                valid_rows = self._store.query(
                    "SELECT id, kind, source_id, label, metadata FROM nodes WHERE project_id=:project AND is_current=true "
                    "AND id IN :cands "
                    "AND (metadata.status IS NULL OR metadata.status<>'superseded')",
                    {"project": project_id, "cands": cand_ids},
                )
                valid_rows.sort(
                    key=lambda r: graph_node_order_key(
                        r.get("kind"), r.get("source_id"), r.get("label"), r.get("metadata"), r.get("id")
                    )
                )
                next_frontier: list[str] = []
                for row in valid_rows:
                    nid = row.get("id")
                    if isinstance(nid, str) and nid not in visited:
                        visited[nid] = depth
                        next_frontier.append(nid)
                        if len(visited) >= cap:
                            break
                frontier = next_frontier
        selected = list(visited.items())[:cap]
        if not selected:
            return []
        doc_rows = self._store.query(
            "SELECT * FROM nodes WHERE project_id=:project AND id IN :selected_ids",
            {"project": project_id, "selected_ids": [nid for nid, _ in selected]},
        )
        docs = {str(r["id"]): clean_row(r) for r in doc_rows if isinstance(r.get("id"), str)}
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
        select = (
            "SELECT id,label,source_id,metadata FROM nodes WHERE project_id=:project AND is_current=true "
            "AND kind='symbol' AND " + ("" if eligible_sources is None else "source_id IN :eligible AND ")
        )
        order = "ORDER BY label, metadata.path, metadata.line_start, id"
        base_params: dict[str, Any] = {"project": project_id} | (
            {} if eligible_sources is None else {"eligible": eligible_sources})
        if mode == "code":
            if not names:
                return []
            return self._store.query(
                select + f"(label IN :names OR metadata.member IN :names) {order} LIMIT {int(limit)}",
                {**base_params, "names": names},
            )
        if mode == "plain":
            if not names:
                return []
            return self._store.query(
                select
                + "(label IN :names OR metadata.member IN :names) AND metadata.kind IN ['constant', 'field'] "
                + f"{order} LIMIT {int(limit)}",
                {**base_params, "names": names},
            )
        if mode == "pattern":
            if not pattern:
                return []
            return self._store.query(
                select
                + "((metadata.kind IN ['field', 'parameter'] AND metadata.member.toLowerCase() MATCHES :pattern) "
                + "OR (metadata.kind = 'constant' AND label.toLowerCase() MATCHES :pattern)) "
                + f"{order} LIMIT {int(limit)}",
                {**base_params, "pattern": pattern},
            )
        if mode == "context":
            if not pattern or not owner or not file_pattern:
                return []
            return self._store.query(
                select
                + "((metadata.kind = 'field' AND metadata.member.toLowerCase() MATCHES :name "
                + "AND (metadata.owner.toLowerCase() MATCHES :owner OR metadata.path.toLowerCase() MATCHES :file)) "
                + "OR (metadata.kind = 'constant' AND label.toLowerCase() MATCHES :name "
                + "AND metadata.path.toLowerCase() MATCHES :file)) "
                + f"{order} LIMIT {int(limit)}",
                {**base_params, "name": pattern, "file": file_pattern, "owner": owner},
            )
        raise ValueError(f"Unknown definition search mode: {mode!r}")

    def search_sources_by_uri_substring(
        self,
        project_id: str,
        substring: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        cap = int(limit)
        if cap <= 0:
            return []
        folded = folded_nfc(substring)
        rows = self._store.query(
            "SELECT uri FROM sources WHERE project_id=:project AND is_current=true ORDER BY id ASC",
            {"project": project_id},
        )
        matched: list[dict[str, Any]] = []
        for row in rows:
            uri = str(row.get("uri") or "")
            if folded in folded_nfc(uri):
                matched.append({"uri": uri})
                if len(matched) >= cap:
                    break
        return matched
