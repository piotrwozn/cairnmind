"""SQLite row operations, FTS5/vec0 write synchronization, and declarative CRUD mixin."""
from __future__ import annotations

import json
import sqlite3
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any

from cairnmind.storage import sqlite_vectors as _vec
from cairnmind.storage.sql import clean_row, json_text
from cairnmind.storage.sqlite_schema import (
    _COLLECTION_COLUMNS,
    _RAW_SQL_DISABLED,
    _sql_col_value,
    _table_column_names,
    fts_text,
)
from cairnmind.storage.sqlite_vectors import pack_vector
from cairnmind.storage.storage_backend import META_COLLECTION


def _json_value(value: Any, kind: str | None) -> Any:
    """The value json_extract gave, as the document holds it: ``kind`` is json_type of the same path."""
    if kind in ("object", "array"):
        return json.loads(value)
    return {"true": True, "false": False}.get(kind or "", value)


class _SQLiteCrudMixin:
    """Mixin implementing row persistence, FTS5/vec0 sync, and declarative CRUD for SQLiteBackend."""

    if TYPE_CHECKING:
        _read_only: bool
        _sqlite_vec_available: bool

        def _conn(self) -> sqlite3.Connection: ...

        def _require_writable(self, *, create_db: bool = False) -> None: ...

        def _live_fence_store(self) -> Any: ...

        def list_collections(self, reader: Any = None) -> set[str]: ...

        def raw_transaction(self, commit_timeout: float = 30.0, *, commit: bool = True) -> AbstractContextManager[Any]: ...

    # --- Internal Row Operations + FTS5 Sync ---

    def _sync_fts_upsert(self, conn: sqlite3.Connection, collection: str, row: dict[str, Any]) -> None:
        if collection == "chunks":
            row_id = row.get("id")
            if isinstance(row_id, str):
                conn.execute("DELETE FROM chunks_fts WHERE id = ?", (row_id,))
                if row.get("is_current", True) and isinstance(row.get("text"), str):
                    conn.execute(
                        "INSERT INTO chunks_fts(id, project_id, text) VALUES (?, ?, ?)",
                        (row_id, row.get("project_id") or "", fts_text(row["text"])),
                    )
        elif collection == "records":
            row_id = row.get("id")
            if isinstance(row_id, str):
                conn.execute("DELETE FROM records_fts WHERE id = ?", (row_id,))
                if row.get("status") != "superseded" and isinstance(row.get("content"), str):
                    conn.execute(
                        "INSERT INTO records_fts(id, project_id, content) VALUES (?, ?, ?)",
                        (row_id, row.get("project_id") or "", fts_text(row["content"])),
                    )

    def _sync_fts_delete(self, conn: sqlite3.Connection, collection: str, row_ids: list[str]) -> None:
        if not row_ids:
            return
        if collection == "chunks":
            conn.executemany("DELETE FROM chunks_fts WHERE id = ?", [(rid,) for rid in row_ids])
        elif collection == "records":
            conn.executemany("DELETE FROM records_fts WHERE id = ?", [(rid,) for rid in row_ids])

    def _insert_row(self, conn: sqlite3.Connection, collection: str, data: dict[str, Any]) -> None:
        row = clean_row(data)
        doc_str = json_text(row)
        if collection == META_COLLECTION:
            try:
                conn.execute(
                    f"INSERT INTO {META_COLLECTION}(name, doc) VALUES (?, ?)",
                    (row["name"], doc_str),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Duplicate key in {collection}: {exc}") from exc
            return
        cols = ["id"] + [c for c, _ in _COLLECTION_COLUMNS.get(collection, ())]
        vals: list[Any] = [row.get("id")]
        for c, _ in _COLLECTION_COLUMNS.get(collection, ()):
            vals.append(_sql_col_value(row.get(c)))
        if collection == "embeddings":
            cols.append("vector_blob")
            vec = row.get("vector")
            vals.append(pack_vector(vec) if isinstance(vec, list) and vec else None)
        cols.append("doc")
        vals.append(doc_str)
        quoted_cols = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join("?" for _ in cols)
        try:
            conn.execute(f'INSERT INTO "{collection}" ({quoted_cols}) VALUES ({placeholders})', vals)
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"Duplicate key in {collection}: {exc}") from exc
        self._sync_fts_upsert(conn, collection, row)
        if collection == "embeddings":
            _vec.sync_vec_upsert(
                conn,
                row,
                sqlite_vec_available=self._sqlite_vec_available,
                read_only=self._read_only,
            )

    def _upsert_row(
        self,
        conn: sqlite3.Connection,
        collection: str,
        data: dict[str, Any],
        *,
        key_field: str = "id",
    ) -> None:
        from cairnmind.storage.storage_query import compile_sqlite_where, validate_field_path

        validate_field_path(key_field)
        row = clean_row(data)
        key_val: Any = row
        for part in key_field.split("."):
            key_val = key_val.get(part) if isinstance(key_val, dict) else None
        if collection == META_COLLECTION:
            doc_str = json_text(row)
            conn.execute(
                f"INSERT INTO {META_COLLECTION}(name, doc) VALUES (?, ?) "
                f"ON CONFLICT(name) DO UPDATE SET doc=excluded.doc",
                (row["name"], doc_str),
            )
            return
        # Check if existing row matches key_field and merge/replace cleanly.
        table_cols = _table_column_names(collection)
        where_sql, params = compile_sqlite_where(conn, table_cols, {key_field: key_val})
        existing = conn.execute(
            f'SELECT id, doc FROM "{collection}" WHERE {where_sql} LIMIT 1',
            params,
        ).fetchone()
        if existing is not None:
            merged = {**json.loads(existing["doc"]), **row}
            merged["id"] = row.get("id") or existing["id"]
            self._replace_row_by_id(conn, collection, existing["id"], merged)
            return
        self._insert_row(conn, collection, row)

    def _replace_row_by_id(
        self,
        conn: sqlite3.Connection,
        collection: str,
        old_id: str,
        row: dict[str, Any],
    ) -> None:
        row = clean_row(row)
        doc_str = json_text(row)
        if collection == META_COLLECTION:
            conn.execute(
                f"UPDATE {META_COLLECTION} SET name=?, doc=? WHERE name=?",
                (row["name"], doc_str, old_id),
            )
            return
        cols = ["id"] + [c for c, _ in _COLLECTION_COLUMNS.get(collection, ())]
        vals: list[Any] = [row.get("id")]
        for c, _ in _COLLECTION_COLUMNS.get(collection, ()):
            vals.append(_sql_col_value(row.get(c)))
        if collection == "embeddings":
            cols.append("vector_blob")
            vec = row.get("vector")
            vals.append(pack_vector(vec) if isinstance(vec, list) and vec else None)
        cols.append("doc")
        vals.append(doc_str)
        vals.append(old_id)
        setters = ", ".join(f'"{c}"=?' for c in cols)
        try:
            conn.execute(f'UPDATE "{collection}" SET {setters} WHERE id=?', vals)
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"Duplicate key in {collection}: {exc}") from exc
        if old_id != row.get("id"):
            self._sync_fts_delete(conn, collection, [old_id])
            if collection == "embeddings":
                _vec.sync_vec_delete_rows(
                    conn,
                    [(old_id, row.get("project_id"), row.get("namespace"), row.get("dimension"))],
                    sqlite_vec_available=self._sqlite_vec_available,
                    read_only=self._read_only,
                )
        self._sync_fts_upsert(conn, collection, row)
        if collection == "embeddings":
            _vec.sync_vec_upsert(
                conn,
                row,
                sqlite_vec_available=self._sqlite_vec_available,
                read_only=self._read_only,
            )

    # --- StorageBackend Protocol Document CRUD ---

    def _fenced_direct_check(self) -> Any:
        self._require_writable()
        conn = self._conn()
        if self._live_fence_store() is not None and not conn.in_transaction:
            return None
        if conn.in_transaction and (fenced := self._live_fence_store()) is not None:
            from cairnmind.storage.store_writer import verify_wipe_writer_in_tx

            verify_wipe_writer_in_tx(fenced, self, self.list_collections())
        return conn

    def insert_document(self, tx: Any, collection: str, data: dict[str, Any]) -> dict[str, Any]:
        if hasattr(tx, "insert_document") and tx is not self:
            return tx.insert_document(collection, data)
        conn = self._fenced_direct_check()
        if conn is None:
            with self.raw_transaction() as rtx:
                return rtx.insert_document(collection, data)
        self._insert_row(conn, collection, data)
        return data

    def insert_documents(self, tx: Any, collection: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if hasattr(tx, "insert_documents") and tx is not self:
            return tx.insert_documents(collection, rows)
        conn = self._fenced_direct_check()
        if conn is None:
            with self.raw_transaction() as rtx:
                return rtx.insert_documents(collection, rows)
        for row in rows:
            self._insert_row(conn, collection, row)
        return list(rows)

    def update_document(
        self,
        tx: Any,
        collection: str,
        data: dict[str, Any],
        where: str,
        params: dict[str, Any],
    ) -> list[dict[str, Any]]:
        self._require_writable()
        raise NotImplementedError(_RAW_SQL_DISABLED)

    def upsert_document(
        self,
        tx: Any,
        collection: str,
        data: dict[str, Any],
        key_field: str = "id",
    ) -> dict[str, Any]:
        if hasattr(tx, "upsert_document") and tx is not self:
            return tx.upsert_document(collection, data, key_field=key_field)
        conn = self._fenced_direct_check()
        if conn is None:
            with self.raw_transaction() as rtx:
                return rtx.upsert_document(collection, data, key_field=key_field)
        self._upsert_row(conn, collection, data, key_field=key_field)
        return data

    def delete_documents(
        self,
        tx: Any,
        collection: str,
        where: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self._require_writable()
        raise NotImplementedError(_RAW_SQL_DISABLED)

    def get_by_id(self, reader: Any, collection: str, row_id: str) -> dict[str, Any] | None:
        conn = self._conn()
        row = conn.execute(f'SELECT doc FROM "{collection}" WHERE id=?', (row_id,)).fetchone()
        return clean_row(json.loads(row[0])) if row else None

    # --- Declarative Backend-Neutral Queries & Mutations (Native SQLite, zero SQL transpilation) ---

    def _find_rows(
        self,
        conn: sqlite3.Connection,
        collection: str,
        where: Any = (),
        *,
        columns: Any = None,
        order_by: Any = (),
        limit: int | None = None,
        distinct: bool = False,
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import (
            compile_sqlite_where,
            normalize_columns,
            normalize_order_by,
            sqlite_field_expr,
        )
        table_cols = _table_column_names(collection)
        where_sql, params = compile_sqlite_where(conn, table_cols, where)
        order_specs = normalize_order_by(order_by)
        order_sql = ""
        if order_specs:
            order_parts = [
                f"{sqlite_field_expr(table_cols, spec.field)} {'DESC' if spec.desc else 'ASC'}"
                for spec in order_specs
            ]
            order_sql = " ORDER BY " + ", ".join(order_parts)
        limit_sql = f" LIMIT {max(0, int(limit))}" if limit is not None else ""
        col_specs = normalize_columns(columns)
        where_order_limit = (f" WHERE {where_sql}" if where_sql else "") + order_sql + limit_sql
        if not col_specs:
            rows = conn.execute(f'SELECT doc FROM "{collection}"' + where_order_limit, params).fetchall()
            return [clean_row(json.loads(r[0])) for r in rows]
        # Only the columns asked for are read, each with its JSON type (the value alone cannot tell a boolean from
        # 1, or an object from its text), and DISTINCT and LIMIT are the database's, as ArcadeDB's are (#498).
        paths = [f"'$.{spec.field}'" for spec in col_specs]  # a field path is checked: letters, digits, _ and dots
        select = ", ".join(f"json_extract(doc, {path}), NULLIF(json_type(doc, {path}), 'null')" for path in paths)
        rows = conn.execute(
            f'SELECT {"DISTINCT " if distinct else ""}{select} FROM "{collection}"' + where_order_limit, params
        ).fetchall()
        keys = [spec.alias or spec.field.split(".")[-1] for spec in col_specs]
        return [{key: _json_value(row[2 * number], row[2 * number + 1]) for number, key in enumerate(keys)} for row in rows]

    def _find_one_row(
        self,
        conn: sqlite3.Connection,
        collection: str,
        where: Any = (),
        *,
        columns: Any = None,
        order_by: Any = (),
        required: bool = False,
    ) -> dict[str, Any] | None:
        from cairnmind.storage.storage_query import missing_row_message
        rows = self._find_rows(conn, collection, where, columns=columns, order_by=order_by, limit=1)
        if not rows:
            if required:
                raise ValueError(missing_row_message(collection))
            return None
        return rows[0]

    def _count_rows(self, conn: sqlite3.Connection, collection: str, where: Any = ()) -> int:
        from cairnmind.storage.storage_query import compile_sqlite_where
        table_cols = _table_column_names(collection)
        where_sql, params = compile_sqlite_where(conn, table_cols, where)
        sql = f'SELECT count(*) FROM "{collection}"' + (f" WHERE {where_sql}" if where_sql else "")
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    def _group_count_rows(
        self,
        conn: sqlite3.Connection,
        collection: str,
        group_by: Any,
        where: Any = (),
        *,
        count_alias: str = "total",
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import (
            compile_sqlite_where,
            normalize_columns,
            sqlite_field_expr,
            validate_field_path,
        )
        table_cols = _table_column_names(collection)
        where_sql, params = compile_sqlite_where(conn, table_cols, where)
        specs = normalize_columns(group_by) or ()  # a field, or (field, alias) to name a nested field's column
        select_parts: list[str] = []
        group_parts: list[str] = []
        decoders: list[tuple[str, int, bool]] = []
        col_idx = 0
        for spec in specs:
            name = spec.alias or spec.field.split(".")[-1]
            if "." not in spec.field and spec.field in table_cols and spec.field != "is_current":
                expr = sqlite_field_expr(table_cols, spec.field)
                select_parts.append(f'{expr} AS "{name}"')
                group_parts.append(expr)
                decoders.append((name, col_idx, False))
                col_idx += 1
            else:
                validate_field_path(spec.field)
                path = f"'$.{spec.field}'"
                val_expr = f"json_extract(doc, {path})"
                type_expr = f"NULLIF(json_type(doc, {path}), 'null')"
                select_parts.append(f"{val_expr}, {type_expr}")
                group_parts.extend((val_expr, type_expr))
                decoders.append((name, col_idx, True))
                col_idx += 2
        select_sql = (", ".join(select_parts) + ", ") if select_parts else ""
        group_sql = f" GROUP BY {', '.join(group_parts)}" if group_parts else ""
        sql = (
            f'SELECT {select_sql}count(*) AS "{count_alias}" FROM "{collection}"'
            + (f" WHERE {where_sql}" if where_sql else "")
            + group_sql
        )
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                **{
                    name: (_json_value(row[pos], row[pos + 1]) if is_json else row[pos])
                    for name, pos, is_json in decoders
                },
                count_alias: int(row[col_idx]),
            }
            for row in rows
        ]

    def _update_where_rows(
        self,
        conn: sqlite3.Connection,
        collection: str,
        *,
        set_fields: dict[str, Any] | None = None,
        remove_fields: Any = (),
        where: Any = (),
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import apply_nested_updates, compile_sqlite_where
        pk = "name" if collection == META_COLLECTION else "id"
        table_cols = _table_column_names(collection)
        where_sql, params = compile_sqlite_where(conn, table_cols, where)
        sql = f'SELECT "{pk}", doc FROM "{collection}"' + (f" WHERE {where_sql}" if where_sql else "")
        rows = conn.execute(sql, params).fetchall()
        updated_docs: list[dict[str, Any]] = []
        for row in rows:
            doc = apply_nested_updates(json.loads(row["doc"]), set_fields=set_fields, remove_fields=remove_fields)
            self._replace_row_by_id(conn, collection, row[pk], doc)
            updated_docs.append(doc)
        return updated_docs

    def _delete_where_rows(
        self,
        conn: sqlite3.Connection,
        collection: str,
        where: Any = (),
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        from cairnmind.storage.storage_query import compile_sqlite_where, sqlite_id_filter_sql
        pk = "name" if collection == META_COLLECTION else "id"
        table_cols = _table_column_names(collection)
        where_sql, params = compile_sqlite_where(conn, table_cols, where)
        deleted_embeddings: list[tuple[str, str | None, str | None, int | None]] = []
        if limit is not None:
            lim = max(0, int(limit))
            if lim == 0:
                return [{"count": 0}]
            if collection == "embeddings":
                sql = (
                    'SELECT id, project_id, namespace, dimension FROM "embeddings"'
                    + (f" WHERE {where_sql}" if where_sql else "")
                    + f" LIMIT {lim}"
                )
                emb_rows = conn.execute(sql, params).fetchall()
                deleted_embeddings = [(str(r[0]), r[1], r[2], r[3]) for r in emb_rows]
                ids = [r[0] for r in deleted_embeddings]
            else:
                sql = f'SELECT "{pk}" FROM "{collection}"' + (f" WHERE {where_sql}" if where_sql else "") + f" LIMIT {lim}"
                ids = [row[0] for row in conn.execute(sql, params).fetchall()]
            if ids:
                clause, id_params = sqlite_id_filter_sql(conn, f'"{pk}"', ids, slot=7)
                conn.execute(f'DELETE FROM "{collection}" WHERE {clause}', id_params)
        else:
            if collection == "embeddings":
                sql = (
                    'SELECT id, project_id, namespace, dimension FROM "embeddings"'
                    + (f" WHERE {where_sql}" if where_sql else "")
                )
                emb_rows = conn.execute(sql, params).fetchall()
                deleted_embeddings = [(str(r[0]), r[1], r[2], r[3]) for r in emb_rows]
                ids = [r[0] for r in deleted_embeddings]
            else:
                sql = f'SELECT "{pk}" FROM "{collection}"' + (f" WHERE {where_sql}" if where_sql else "")
                ids = [row[0] for row in conn.execute(sql, params).fetchall()]
            if where_sql:
                conn.execute(f'DELETE FROM "{collection}" WHERE {where_sql}', params)
            else:
                conn.execute(f'DELETE FROM "{collection}"')
        if collection in {"chunks", "records"} and ids:
            self._sync_fts_delete(conn, collection, [str(x) for x in ids])
        elif collection == "embeddings" and deleted_embeddings:
            _vec.sync_vec_delete_rows(
                conn,
                deleted_embeddings,
                sqlite_vec_available=self._sqlite_vec_available,
                read_only=self._read_only,
            )
        return [{"count": len(ids)}]

    def find(
        self,
        collection: str,
        where: Any = (),
        *,
        columns: Any = None,
        order_by: Any = (),
        limit: int | None = None,
        distinct: bool = False,
        reader: Any = None,
    ) -> list[dict[str, Any]]:
        return self._find_rows(
            self._conn(), collection, where, columns=columns, order_by=order_by, limit=limit, distinct=distinct
        )

    def find_one(
        self,
        collection: str,
        where: Any = (),
        *,
        columns: Any = None,
        order_by: Any = (),
        required: bool = False,
        reader: Any = None,
    ) -> dict[str, Any] | None:
        return self._find_one_row(
            self._conn(), collection, where, columns=columns, order_by=order_by, required=required
        )

    def count(self, collection: str, where: Any = (), *, reader: Any = None) -> int:
        return self._count_rows(self._conn(), collection, where)

    def group_counts(
        self,
        collection: str,
        group_by: Any,
        where: Any = (),
        *,
        count_alias: str = "total",
        reader: Any = None,
    ) -> list[dict[str, Any]]:
        return self._group_count_rows(self._conn(), collection, group_by, where, count_alias=count_alias)

    def update_where(
        self,
        tx: Any,
        collection: str,
        *,
        set_fields: dict[str, Any] | None = None,
        remove_fields: Any = (),
        where: Any = (),
    ) -> list[dict[str, Any]]:
        if hasattr(tx, "update_where") and tx is not self:
            return tx.update_where(
                collection, set_fields=set_fields, remove_fields=remove_fields, where=where
            )
        conn = self._fenced_direct_check()
        if conn is None:
            with self.raw_transaction() as rtx:
                return rtx.update_where(
                    collection, set_fields=set_fields, remove_fields=remove_fields, where=where
                )
        return self._update_where_rows(
            conn, collection, set_fields=set_fields, remove_fields=remove_fields, where=where
        )

    def delete_where(
        self,
        tx: Any,
        collection: str,
        where: Any = (),
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if hasattr(tx, "delete_where") and tx is not self:
            return tx.delete_where(collection, where, limit=limit)
        conn = self._fenced_direct_check()
        if conn is None:
            with self.raw_transaction() as rtx:
                return rtx.delete_where(collection, where, limit=limit)
        return self._delete_where_rows(conn, collection, where, limit=limit)
