"""Durable metadata-only invalidations committed with their domain mutations.

The cursor is a database epoch plus a monotonic sequence. Events are hints to
refetch authoritative rows; they never contain document, model or PTY content.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from cairnmind.storage.domain_types import JournalCursor
from cairnmind.storage.sql import _arcade_ident, json_text, quote_name

JOURNAL_TYPES = ("journal_state", "journal_events")
MAX_EVENTS = 50_000
MAX_TRANSACTION_EVENTS = 500
EVENTS_PER_STATEMENT = 250
TABLE_TYPES = {
    "nodes": "node", "edges": "edge",
    "projects": "project", "project_roots": "scope", "sources": "source", "chunks": "chunk",
    "records": "record", "record_revisions": "record", "plans": "plan", "plan_revisions": "plan",
    "plan_requests": "plan_request", "worktree_states": "scope", "jobs": "job", "embeddings": "embedding",
    "vector_indexes": "embedding_index", "import_cursors": "import", "ingestion_inbox": "inbox",
    "sessions": "session", "resume_packets": "session", "resume_acks": "session", "session_events": "session",
    "check_runs": "check", "memory_settings": "memory", "memory_snapshots": "memory",
    "memory_imports": "memory", "memory_bindings": "memory",
}
_MUTATION = re.compile(r"^\s*(INSERT\s+INTO|UPDATE|DELETE\s+FROM|CREATE\s+VERTEX|CREATE\s+EDGE)\s+`?([A-Za-z_][A-Za-z0-9_]*)`?\b", re.I)
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _clean(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if not key.startswith("@") and key not in {"in", "out"}}


def mutation(sql: str) -> tuple[str, str] | None:
    match = _MUTATION.match(sql)
    if not match:
        return None
    operation, table = " ".join(match[1].upper().split()), match[2]
    if table not in TABLE_TYPES and not table.startswith("vector_"):
        return None
    return operation, table


def _where(sql: str) -> str:
    quote, depth, index = None, 0, 0
    while index < len(sql):
        char = sql[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}" :
            depth -= 1
        elif depth == 0 and (index == 0 or not sql[index - 1].isalnum()) and sql[index:index + 5].upper() == "WHERE":
            end = index + 5
            if end == len(sql) or not sql[end].isalnum():
                return sql[end:].strip()
        index += 1
    return ""


def _inserted(sql: str, params: dict[str, Any], result: list[Any]) -> list[dict[str, Any]]:
    # These forms cover both the helper DAL and the direct importer statements.
    content = re.search(r"\bCONTENT\s+(.*)$", sql, re.I | re.S)
    if content:
        value = content[1].strip()
        if value.startswith(":"):
            row = params.get(value[1:])
        else:
            try:
                row = json.loads(value)
            except (ValueError, TypeError):
                row = None
        if isinstance(row, dict):
            return [_clean(row)]
    rows = [_clean(row) for row in result if isinstance(row, dict) and isinstance(row.get("id"), str)]
    if rows:
        return rows
    assignments = re.findall(r"(?:\bSET\s+|,)\s*`?([A-Za-z_][A-Za-z0-9_]*)`?\s*=\s*:([A-Za-z_][A-Za-z0-9_]*)", sql, re.I)
    row = {column: deepcopy(params[key]) for column, key in assignments if key in params}
    return [row] if isinstance(row.get("id"), str) else []


def _event_key(table: str, row: Mapping[str, Any]) -> tuple[str | None, str, str | None]:
    entity_type = TABLE_TYPES.get(table, "embedding")
    identifier = row.get("id")
    project = identifier if table == "projects" else row.get("project_id")
    if table == "record_revisions":
        identifier = row.get("record_id")
    elif table == "plan_revisions":
        identifier = row.get("plan_id")
    elif table in {"resume_packets", "resume_acks", "session_events"}:
        identifier = row.get("session_id")
    elif entity_type == "memory":
        identifier = None
    if not isinstance(project, str):
        project = None
    if not isinstance(identifier, str) or len(identifier) > 512:
        identifier = None
    return project, entity_type, identifier


class JournalTransaction:
    """A Store transaction proxy; structured mutations and the final outbox share one commit.

    Structured methods (``insert_document``, ``insert_documents``, ``update_document``,
    ``upsert_document``, ``delete_documents``, ``create_vertex``, ``create_edge``) record
    journal diffs directly from explicit collection/row metadata without regex SQL parsing.
    ``command(sql, params)`` remains supported for backward compatibility.
    """

    def __init__(
        self,
        native: Any,
        *,
        writer: str | None = None,
        check: Callable[[dict[str, Any] | None, Any], Any] | None = None,
        after_check: Callable[[dict[str, Any] | None, Any], Any] | None = None,
    ) -> None:
        self.native = native
        # The writing installation (#70): carried into a recreated journal head, and ``check(head, native)``
        # refuses the commit when the head read in flush names another writer (store_writer.check_head).
        self.writer = writer
        self.check = check
        self.after_check = after_check
        self.changes: dict[tuple[str, str], list[dict[str, Any] | None]] = {}
        self.explicit: dict[tuple[str | None, str, str | None], str] = {}
        self.graph_resets: set[str | None] = set()
        self.reset_reason: str | None = None
        self._fence_required = False
        # Facts read earlier in this transaction (Store.prefetch_graph). None means nothing is remembered.
        # Any write to these tables that is not made by the code that keeps them current forgets them all.
        self.known: dict[str, Any] | None = None
        self.keeps_known = False

    def require_fence(self) -> None:
        """Force the single-writer journal fence check in flush() even if no tracked table was written."""
        self._fence_required = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self.native, name)

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return self.native.query(sql, params)

    def find(
        self,
        collection: str,
        where: Any = (),
        *,
        columns: Any = None,
        order_by: Any = (),
        limit: int | None = None,
        distinct: bool = False,
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import _build_arcade_select
        if hasattr(self.native, "find"):
            return self.native.find(
                collection, where, columns=columns, order_by=order_by, limit=limit, distinct=distinct
            )
        sql, params = _build_arcade_select(
            collection, where, columns=columns, order_by=order_by, limit=limit, distinct=distinct
        )
        return [_clean(row) for row in self.query(sql, params)]

    def find_one(
        self,
        collection: str,
        where: Any = (),
        *,
        columns: Any = None,
        order_by: Any = (),
        required: bool = False,
    ) -> dict[str, Any] | None:
        from cairnmind.storage.storage_query import missing_row_message
        rows = self.find(collection, where, columns=columns, order_by=order_by, limit=1)
        if not rows:
            if required:
                raise ValueError(missing_row_message(collection))
            return None
        return rows[0]

    def count(self, collection: str, where: Any = ()) -> int:
        from cairnmind.storage.storage_query import compile_arcade_where
        if hasattr(self.native, "count"):
            return int(self.native.count(collection, where))
        where_sql, params = compile_arcade_where(where)
        clause = f" WHERE {where_sql}" if where_sql else ""
        rows = self.query(f"SELECT count(*) AS total FROM {_arcade_ident(collection)}{clause}", params)
        return int(rows[0]["total"]) if rows and rows[0].get("total") is not None else 0

    def group_counts(
        self,
        collection: str,
        group_by: Any,
        where: Any = (),
        *,
        count_alias: str = "total",
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import (
            compile_arcade_where,
            normalize_columns,
            quote_arcade_field,
        )
        if hasattr(self.native, "group_counts"):
            return self.native.group_counts(collection, group_by, where, count_alias=count_alias)
        specs = normalize_columns(group_by) or ()  # a field, or (field, alias) to name a nested field's column
        fields = [quote_arcade_field(spec.field) for spec in specs]
        where_sql, params = compile_arcade_where(where)
        clause = f" WHERE {where_sql}" if where_sql else ""
        group_expr = ", ".join(fields)
        named = ", ".join(f"{field} AS {_arcade_ident(spec.alias)}" if spec.alias else field
                          for field, spec in zip(fields, specs, strict=True))
        rows = self.query(
            f"SELECT {named}, count(*) AS {_arcade_ident(count_alias)} "
            f"FROM {_arcade_ident(collection)}{clause} GROUP BY {group_expr}",
            params,
        )
        return [_clean(row) for row in rows]

    def update_where(
        self,
        collection: str,
        *,
        set_fields: dict[str, Any] | None = None,
        remove_fields: Any = (),
        where: Any = (),
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import (
            FieldCondition,
            compile_arcade_where,
            is_in,
            normalize_where,
            quote_arcade_field,
        )
        self._invalidate_known(collection)
        project = None
        for cond in normalize_where(where):
            if isinstance(cond, FieldCondition) and cond.field in {"project_id", "project"} and cond.op == "=":
                project = cond.value
                break
        tracked = (
            self._is_tracked(collection)
            and self.reset_reason is None
            and not self._skip_graph_row_tracking(collection, project)
        )
        before = self.find(collection, where) if tracked else []
        if hasattr(self.native, "update_where"):
            result = self.native.update_where(
                collection, set_fields=set_fields, remove_fields=remove_fields, where=where
            )
        else:
            where_sql, params = compile_arcade_where(where)
            clause = f" WHERE {where_sql}" if where_sql else ""
            result = []
            if set_fields:
                assignments = []
                set_params = dict(params)
                for idx, (field, value) in enumerate(set_fields.items()):
                    pname = f"set_{idx}"
                    assignments.append(f"{quote_arcade_field(field)}=:{pname}")
                    set_params[pname] = value
                result = list(
                    self.native.command(
                        f"UPDATE {_arcade_ident(collection)} SET {', '.join(assignments)}{clause}",
                        set_params,
                    )
                )
            if remove_fields:
                rem = ", ".join(quote_arcade_field(f) for f in remove_fields)
                result = list(self.native.command(f"UPDATE {_arcade_ident(collection)} REMOVE {rem}{clause}", params))
        if tracked:
            identifiers = {row["id"] for row in before if isinstance(row.get("id"), str)}
            identifiers.update(row["id"] for row in result if isinstance(row, dict) and isinstance(row.get("id"), str))
            if set_fields and isinstance(set_fields.get("id"), str):
                identifiers.add(set_fields["id"])
            after = (
                self.find(collection, is_in("id", list(identifiers)))
                if identifiers
                else self.find(collection, where)
            )
            self._record(collection, before, after)
        return result

    def delete_where(
        self,
        collection: str,
        where: Any = (),
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import FieldCondition, compile_arcade_where, normalize_where
        self._invalidate_known(collection)
        project = None
        for cond in normalize_where(where):
            if isinstance(cond, FieldCondition) and cond.field in {"project_id", "project"} and cond.op == "=":
                project = cond.value
                break
        tracked = (
            self._is_tracked(collection)
            and self.reset_reason is None
            and not self._skip_graph_row_tracking(collection, project)
        )
        before = self.find(collection, where, limit=limit) if tracked else []
        if hasattr(self.native, "delete_where"):
            result = self.native.delete_where(collection, where, limit=limit)
        else:
            where_sql, params = compile_arcade_where(where)
            clause = f" WHERE {where_sql}" if where_sql else ""
            lim = f" LIMIT {max(0, int(limit))}" if limit is not None else ""
            result = list(self.native.command(f"DELETE FROM {_arcade_ident(collection)}{clause}{lim}", params))
        if tracked:
            if collection == "nodes":
                for row in before:
                    self.touch(row.get("project_id"), "graph", op="reset")
            self._record(collection, before, [])
        return result

    def server_time_ms(self) -> int:
        from cairnmind.storage.storage_query import db_server_time_ms
        return db_server_time_ms(self.native)

    def list_collections(self) -> set[str]:
        from cairnmind.storage.storage_query import db_list_collections
        return db_list_collections(self.native)

    def iter_backup_pages(
        self,
        collection: str,
        *,
        page_rows: int = 1000,
        page_bytes: int = 2 * 1024 * 1024,
    ) -> Any:
        return self.native.iter_backup_pages(collection, page_rows=page_rows, page_bytes=page_bytes)

    @staticmethod
    def _is_tracked(table: str) -> bool:
        return table in TABLE_TYPES or table.startswith("vector_")

    def _invalidate_known(self, table: str) -> None:
        if self.known is not None and not self.keeps_known and table in {"projects", "sources", "nodes", "edges"}:
            self.known = None

    def _skip_graph_row_tracking(self, table: str, project: Any) -> bool:
        return table in {"nodes", "edges"} and project in self.graph_resets

    def _record(
        self,
        table: str,
        before: list[dict[str, Any]],
        after: list[dict[str, Any]],
    ) -> None:
        first = {row["id"]: _clean(row) for row in before if isinstance(row.get("id"), str)}
        last = {row["id"]: _clean(row) for row in after if isinstance(row.get("id"), str)}
        for identifier in first.keys() | last.keys():
            key = table, identifier
            if key not in self.changes:
                self.changes[key] = [deepcopy(first.get(identifier)), None]
            self.changes[key][1] = deepcopy(last.get(identifier))

    def record_mutation(
        self,
        table: str,
        before: list[dict[str, Any]],
        after: list[dict[str, Any]],
        *,
        project: Any = None,
    ) -> None:
        """Explicitly record a structured mutation without regex SQL parsing."""
        self._invalidate_known(table)
        if not self._is_tracked(table) or self.reset_reason is not None:
            return
        if self._skip_graph_row_tracking(table, project):
            return
        self._record(table, before, after)

    def insert_document(self, collection: str, data: dict[str, Any]) -> dict[str, Any]:
        self._invalidate_known(collection)
        if hasattr(self.native, "insert_document"):
            self.native.insert_document(collection, data)
        else:
            self.native.command(f"INSERT INTO {_arcade_ident(collection)} CONTENT {json_text(data)}")
        if self._is_tracked(collection) and self.reset_reason is None:
            project = data.get("id") if collection == "projects" else data.get("project_id")
            if not self._skip_graph_row_tracking(collection, project):
                if isinstance(data.get("id"), str):
                    self._record(collection, [], [_clean(data)])
                else:
                    self.touch(project, TABLE_TYPES.get(collection, "embedding"), op="reset")
        return data

    def insert_documents(self, collection: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self._invalidate_known(collection)
        if hasattr(self.native, "insert_documents"):
            stored = self.native.insert_documents(collection, rows)
            if not isinstance(stored, list) or len(stored) != len(rows):
                raise RuntimeError(f"The database did not store every row of a group in {collection}")
            if self._is_tracked(collection) and self.reset_reason is None and rows:
                cleaned = [_clean(row) for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]
                if cleaned:
                    first_project = cleaned[0].get("id") if collection == "projects" else cleaned[0].get("project_id")
                    if not self._skip_graph_row_tracking(collection, first_project):
                        self._record(collection, [], cleaned)
            return stored
        stored = self.command(f"INSERT INTO {_arcade_ident(collection)} CONTENT :rows", {"rows": rows})
        if not isinstance(stored, list) or len(stored) != len(rows):
            raise RuntimeError(f"The database did not store every row of a group in {collection}")
        return stored

    def update_document(
        self,
        collection: str,
        data: dict[str, Any],
        where: str,
        params: dict[str, Any],
    ) -> list[dict[str, Any]]:
        self._invalidate_known(collection)
        params = params or {}
        project = params.get("project_id", params.get("project"))
        tracked = (
            self._is_tracked(collection)
            and self.reset_reason is None
            and not self._skip_graph_row_tracking(collection, project)
        )
        selection = f"SELECT FROM {quote_name(collection)}" + (f" WHERE {where}" if where else "")
        before = self.native.query(selection, params) if tracked else []
        if hasattr(self.native, "update_document"):
            result = self.native.update_document(collection, data, where, params)
        else:
            assignments = ",".join(f"{quote_name(key)}=:value_{key}" for key in data)
            result = self.native.command(
                f"UPDATE {quote_name(collection)} SET {assignments} WHERE {where}",
                {**params, **{f"value_{key}": value for key, value in data.items()}},
            )
        if tracked:
            identifiers = {row["id"] for row in before if isinstance(row.get("id"), str)}
            identifiers.update(row["id"] for row in result if isinstance(row, dict) and isinstance(row.get("id"), str))
            if isinstance(data.get("id"), str):
                identifiers.add(data["id"])
            after = (
                self.native.query(
                    f"SELECT FROM {quote_name(collection)} WHERE id IN :journal_ids",
                    {"journal_ids": list(identifiers)},
                )
                if identifiers
                else self.native.query(selection, params)
            )
            self._record(collection, before, after)
        return result

    def upsert_document(self, collection: str, data: dict[str, Any], key_field: str = "id") -> dict[str, Any]:
        from cairnmind.storage.storage_query import db_find, extract_field_value, quote_arcade_field
        self._invalidate_known(collection)
        key_val = extract_field_value(data, key_field)
        project = data.get("id") if collection == "projects" else data.get("project_id")
        tracked = (
            self._is_tracked(collection)
            and self.reset_reason is None
            and not self._skip_graph_row_tracking(collection, project)
        )
        before = db_find(self.native, collection, {key_field: key_val}) if tracked else []
        if hasattr(self.native, "upsert_document"):
            self.native.upsert_document(collection, data, key_field=key_field)
        else:
            setters = ",".join(f"{quote_name(key)}=:value_{key}" for key in data)
            params = {f"value_{key}": value for key, value in data.items()}
            params["upsert_key"] = key_val
            self.native.command(
                f"UPDATE {quote_name(collection)} SET {setters} UPSERT WHERE {quote_arcade_field(key_field)}=:upsert_key",
                params,
            )
        if tracked:
            after = db_find(self.native, collection, {key_field: key_val})
            self._record(collection, before, after or [_clean(data)])
        return data

    def delete_documents(
        self,
        collection: str,
        where: str = "",
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self._invalidate_known(collection)
        params = params or {}
        project = params.get("project_id", params.get("project"))
        tracked = (
            self._is_tracked(collection)
            and self.reset_reason is None
            and not self._skip_graph_row_tracking(collection, project)
        )
        selection = f"SELECT FROM {quote_name(collection)}" + (f" WHERE {where}" if where else "")
        before = self.native.query(selection, params) if tracked else []
        if hasattr(self.native, "delete_documents"):
            result = self.native.delete_documents(collection, where, params)
        else:
            clause = f" WHERE {where}" if where else ""
            result = self.native.command(f"DELETE FROM {quote_name(collection)}{clause}", params)
        if tracked:
            if collection == "nodes":
                for row in before:
                    self.touch(row.get("project_id"), "graph", op="reset")
            self._record(collection, before, [])
        return result

    def create_vertex(self, collection: str, node: dict[str, Any]) -> dict[str, Any]:
        self._invalidate_known(collection)
        if hasattr(self.native, "create_vertex"):
            self.native.create_vertex(collection, node)
        else:
            self.native.command(f"CREATE VERTEX {quote_name(collection)} CONTENT {json_text(node)}")
        if self._is_tracked(collection) and self.reset_reason is None:
            project = node.get("project_id")
            if not self._skip_graph_row_tracking(collection, project) and isinstance(node.get("id"), str):
                self._record(collection, [], [_clean(node)])
        return node

    def create_edge(self, collection: str, edge: dict[str, Any]) -> dict[str, Any]:
        self._invalidate_known(collection)
        if hasattr(self.native, "create_edge"):
            self.native.create_edge(collection, edge)
        else:
            self.native.command(
                f"CREATE EDGE {quote_name(collection)} FROM (SELECT FROM nodes WHERE id=:from_id) "
                f"TO (SELECT FROM nodes WHERE id=:to_id) CONTENT {json_text(edge)}",
                {"from_id": edge["from_id"], "to_id": edge["to_id"]},
            )
        if self._is_tracked(collection) and self.reset_reason is None:
            project = edge.get("project_id")
            if not self._skip_graph_row_tracking(collection, project) and isinstance(edge.get("id"), str):
                self._record(collection, [], [_clean(edge)])
        return edge

    def command(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        params = params or {}
        parsed = mutation(sql)
        if self.known is not None and not self.keeps_known and parsed is not None \
                and parsed[1] in {"projects", "sources", "nodes", "edges"}:
            self.known = None
        if parsed is None or self.reset_reason is not None:
            return self.native.command(sql, params)
        operation, table = parsed
        project = params.get("project_id", params.get("project"))
        if table in {"nodes", "edges"} and project in self.graph_resets:
            return self.native.command(sql, params)
        where = _where(sql)
        selection = f"SELECT FROM `{table}`" + (f" WHERE {where}" if where else "")
        before = self.native.query(selection, params) if operation in {"UPDATE", "DELETE FROM"} else []
        result = self.native.command(sql, params)
        if operation == "DELETE FROM":
            after = []
        elif operation == "UPDATE":
            identifiers = {row["id"] for row in before if isinstance(row.get("id"), str)}
            identifiers.update(row["id"] for row in result if isinstance(row, dict) and isinstance(row.get("id"), str))
            # CAS predicates commonly stop matching after a successful update.
            # Read the affected IDs, never infer deletion from the old predicate.
            prefix = sql[:len(sql) - len(where)] if where else sql
            assignment = re.search(r"(?:\bSET\s+|,)\s*`?id`?\s*=\s*:([A-Za-z_][A-Za-z0-9_]*)", prefix, re.I)
            if assignment and isinstance(params.get(assignment[1]), str):
                identifiers.add(params[assignment[1]])
            after = (self.native.query(f"SELECT FROM `{table}` WHERE id IN :journal_ids", {"journal_ids": list(identifiers)})
                     if identifiers else self.native.query(selection, params))
        else:
            after = _inserted(sql, params, result)
        if table == "nodes" and operation == "DELETE FROM":
            for row in before:
                self.touch(row.get("project_id"), "graph", op="reset")
        if not before and not after and operation != "DELETE FROM" and operation != "UPDATE":
            self.touch(project, TABLE_TYPES.get(table, "embedding"), op="reset")
        self._record(table, before, after)
        return result

    def script(
        self,
        statements: list[str],
        params: dict[str, Any] | None,
        project_id: str | None,
    ) -> list[dict[str, Any]]:
        """Graph statements of one project sent in one request, the last of which may be a SELECT that checks them.

        Only in a transaction that reports that project's graph as reset: the journal then names no single
        node or edge of it, so it needs none of the rows these statements write (see ``command``).
        """
        if self.reset_reason is None and project_id not in self.graph_resets:
            raise ValueError("Grouped graph statements need a transaction that reports the project's graph as reset")
        if not isinstance(statements, list) or not statements:
            raise ValueError("Grouped graph statements require a list of statements")
        for index, sql in enumerate(statements):
            parsed = mutation(sql) if isinstance(sql, str) else None
            checking = isinstance(sql, str) and index == len(statements) - 1 and sql.lstrip().upper().startswith("SELECT ")
            if (not checking and (parsed is None or parsed[1] not in {"nodes", "edges"})) or ";" in sql:
                raise ValueError("Grouped graph statements may only write nodes and edges")
        if self.known is not None and not self.keeps_known:
            self.known = None
        return self.native.script(";\n".join(statements), params)

    def touch(
        self,
        project_id: str | None,
        entity_type: str,
        entity_id: str | None = None,
        op: str = "upsert",
    ) -> None:
        if (not isinstance(entity_type, str) or not _IDENTIFIER.fullmatch(entity_type)
                or op not in {"upsert", "delete", "reset"}
                or (project_id is not None and not isinstance(project_id, str))
                or (entity_id is not None and not isinstance(entity_id, str))):
            raise ValueError("Invalid journal invalidation")
        self.explicit[(project_id, entity_type, entity_id)] = op
        if entity_type == "graph" and op == "reset":
            self.graph_resets.add(project_id)

    def reset(self, reason: str = "reset") -> None:
        if not isinstance(reason, str) or not _IDENTIFIER.fullmatch(reason):
            raise ValueError("Invalid journal reset reason")
        self.reset_reason = reason
        self.changes.clear()
        self.explicit.clear()

    def pending(self) -> dict[tuple[str | None, str, str | None], str]:
        """The events this transaction would write now, before a fold into resets; empty after a reset."""
        events: dict[tuple[str | None, str, str | None], str] = {}
        if self.reset_reason is None:
            for (table, _), (before, after) in self.changes.items():
                if before == after:
                    continue
                if table in {"nodes", "edges"} and any(
                        row is not None and row.get("project_id") in self.graph_resets for row in (before, after)):
                    continue
                if before is not None and (after is None or _event_key(table, before) != _event_key(table, after)):
                    events[_event_key(table, before)] = "delete"
                if after is not None:
                    events[_event_key(table, after)] = "upsert"
            events.update(self.explicit)
        return events

    def flush(self) -> None:
        from cairnmind.storage.storage_query import (
            db_delete_where,
            db_find,
            db_insert_document,
            db_insert_documents,
            db_update_where,
            eq,
            lt,
        )
        events = self.pending()
        if not events and self.reset_reason is None:
            if self._fence_required:
                state = db_find(self.native, "journal_state", {"id": "current"})
                if self.check is not None:
                    self.check(state[0] if state else None, self.native)
                if state:
                    # Touch journal_state with a fresh nonce so ArcadeDB REPEATABLE_READ MVCC marks the
                    # row dirty and aborts on a write-write conflict if take_over() commits concurrently.
                    db_update_where(
                        self.native,
                        "journal_state",
                        set_fields={"writer_change": uuid4().hex},
                        where={"id": "current"},
                    )
                elif self.writer is not None:
                    db_insert_document(
                        self.native,
                        "journal_state",
                        {"id": "current", "epoch": str(uuid4()), "seq": 0, "first_seq": 1, "writer": self.writer},
                    )
                if self.after_check is not None:
                    self.after_check(state[0] if state else None, self.native)
            return
        state = db_find(self.native, "journal_state", {"id": "current"})
        if self.check is not None:
            # The head is updated below in this same commit: a takeover committed after this read makes
            # the commit fail with a conflict, one committed before it is seen here.
            self.check(state[0] if state else None, self.native)
        if self.reset_reason is not None or not state:
            epoch = str(uuid4())
            sequence = 0
            db_delete_where(self.native, "journal_events")
            db_delete_where(self.native, "journal_state")
            head: dict[str, Any] = {"id": "current", "epoch": epoch, "seq": 0, "first_seq": 1}
            if self.writer is not None:
                head["writer"] = self.writer
            db_insert_document(self.native, "journal_state", head)
            events = {(None, "reset", None): "reset"}
        else:
            epoch, sequence = state[0]["epoch"], state[0]["seq"]
        if len(events) > MAX_TRANSACTION_EVENTS:
            events = {(project, entity_type, None): "reset" for project, entity_type, _ in events}
        at = datetime.now(UTC).isoformat(timespec="microseconds")
        rows = []
        for (project, entity_type, entity_id), operation in sorted(events.items(), key=lambda item: _json(item[0])):
            sequence += 1
            rows.append({"id": f"{epoch}:{sequence}", "epoch": epoch, "seq": sequence, "project_id": project,
                         "entity_type": entity_type, "entity_id": entity_id, "op": operation, "at": at})
        # One statement stores a list of events. The engine returns each row it stored; fewer than were
        # sent would be events lost without a word, so the transaction fails instead.
        for offset in range(0, len(rows), EVENTS_PER_STATEMENT):
            part = rows[offset:offset + EVENTS_PER_STATEMENT]
            stored = db_insert_documents(self.native, "journal_events", part)
            stored_seqs = [row["seq"] for row in stored if isinstance(row, dict) and row.get("seq") is not None] if isinstance(stored, list) else []
            if not isinstance(stored, list) or len(stored_seqs) != len(stored) or sorted(stored_seqs) != \
                    [row["seq"] for row in part]:
                raise RuntimeError("The journal did not store every event of the transaction")
        first = max(1, sequence - MAX_EVENTS + 1)
        db_update_where(self.native, "journal_state", set_fields={"seq": sequence, "first_seq": first}, where={"id": "current"})
        if first > 1:
            db_delete_where(self.native, "journal_events", [eq("epoch", epoch), lt("seq", first)])
        if self.after_check is not None:
            self.after_check(state[0] if state else None, self.native)


class Journal:
    def __init__(self, store: Any) -> None:
        self.store = store

    def cursor(self, reader: Any = None) -> JournalCursor:
        from cairnmind.storage.storage_query import db_find_one
        row = db_find_one(reader or self.store, "journal_state", {"id": "current"}, columns=("epoch", "seq"))
        if not row:
            raise ValueError("Journal state is unavailable")
        return {"epoch": row["epoch"], "seq": row["seq"]}

    @staticmethod
    def touch(
        tx: Any,
        project_id: str | None,
        entity_type: str,
        entity_id: str | None = None,
        op: str = "upsert",
    ) -> None:
        if not isinstance(tx, JournalTransaction):
            raise ValueError("Journal changes require a Store transaction")
        tx.touch(project_id, entity_type, entity_id, op)

    @staticmethod
    def reset(tx: Any, project_id: str | None = None, reason: str = "reset") -> None:
        if not isinstance(tx, JournalTransaction):
            raise ValueError("Journal reset requires a Store transaction")
        tx.reset(reason)

    def read(
        self,
        after: JournalCursor | Mapping[str, Any] | str | None = None,
        project_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        from cairnmind.storage.storage_query import (
            FilterNode,
            any_of,
            asc,
            db_find,
            db_find_one,
            eq,
            gt,
            is_null,
        )
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Journal limit must be between 1 and 1000")
        if project_id is not None and not isinstance(project_id, str):
            raise ValueError("Invalid journal project")
        parsed_after: dict[str, Any] | None = None
        if isinstance(after, str):
            try:
                epoch, sequence = after.rsplit(":", 1)
                parsed_after = {"epoch": epoch, "seq": int(sequence)}
            except (ValueError, TypeError) as exc:
                raise ValueError("Invalid journal cursor") from exc
        elif after is not None:
            if not isinstance(after, Mapping):
                raise ValueError("Invalid journal cursor")
            parsed_after = dict(after)
        if parsed_after is not None:
            if (set(parsed_after) != {"epoch", "seq"}
                    or type(parsed_after.get("seq")) is not int or parsed_after["seq"] < 0):
                raise ValueError("Invalid journal cursor")
            try:
                if str(UUID(parsed_after["epoch"])) != parsed_after["epoch"]:
                    raise ValueError("Noncanonical journal epoch")
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError("Invalid journal epoch") from exc
        with self.store.transaction() as tx:
            state = db_find_one(tx, "journal_state", {"id": "current"}, required=True)
            if state is None:
                raise ValueError("Journal state is unavailable")
            head: JournalCursor = {"epoch": state["epoch"], "seq": state["seq"]}
            if (parsed_after is None or parsed_after["epoch"] != head["epoch"] or parsed_after["seq"] > head["seq"]
                    or parsed_after["seq"] < state.get("first_seq", 1) - 1):
                return {"epoch": head["epoch"], "cursor": head, "events": [], "reset_required": True}
            conds: list[FilterNode] = [eq("epoch", head["epoch"]), gt("seq", parsed_after["seq"])]
            if project_id is not None:
                conds.append(any_of(eq("project_id", project_id), is_null("project_id")))
            rows = db_find(tx, "journal_events", conds, order_by=(asc("seq"),), limit=limit + 1)
            more = len(rows) > limit
            events = [{key: row.get(key) for key in ("epoch", "seq", "project_id", "entity_type", "entity_id", "op", "at")}
                      for row in rows[:limit]]
            last_seq = events[-1]["seq"] if more and events else None
            next_seq: int = last_seq if isinstance(last_seq, int) else head["seq"]
            cursor: JournalCursor = {"epoch": head["epoch"], "seq": next_seq}
            return {"epoch": head["epoch"], "cursor": cursor, "events": events, "reset_required": False}
