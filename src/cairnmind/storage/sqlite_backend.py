"""Embedded zero-dependency SQLite StorageBackend (PR #7 / Faza 4b, ADR-01/03/05).

Provides full behavioral parity with ArcadeBackend across all 28 collections:
- WAL mode, synchronous=NORMAL, foreign_keys=ON, busy_timeout=5000
- BEGIN IMMEDIATE write transactions with jittered SQLITE_BUSY retry + telemetry counter
- Read-only mode via URI ``?mode=ro`` + ``PRAGMA query_only=ON``
- Versioned schema via ``PRAGMA user_version`` with automatic ``pre-vN.bak`` backup
- FTS5 (``chunks_fts``, ``records_fts``) over ``fts_text`` words (``unicode61 tokenchars '_.:'``) and safe token quoting
- Cycle-guarded ``WITH RECURSIVE`` bounded graph BFS (``instr(path, '|' || dst || '|') = 0``)
- Canonical ``float32`` BLOB embeddings + native ``sqlite-vec`` ``vec0`` ANN / exact cosine fallback
"""
from __future__ import annotations

import logging
import math
import os
import random
import sqlite3
import stat
import tempfile
import threading
import time
import weakref
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any, cast

from cairnmind.pal.private_files import (
    atomic_replace,
    ensure_private_dir,
    is_link,
    make_private,
    make_private_best_effort,
    make_private_fd,
    open_no_follow,
    owner_uid_mismatch,
)
from cairnmind.pal.system_links import passes_planted_link
from cairnmind.storage import sqlite_vectors as _vec
from cairnmind.storage.domain_types import (
    BackendKind,
    EmbeddingRecord,
    SQLiteMetricsSnapshot,
    VectorIndexRecord,
    VectorNeighbor,
)
from cairnmind.storage.sqlite_crud import _SQLiteCrudMixin
from cairnmind.storage.sqlite_graph import _SQLiteGraphMixin
from cairnmind.storage.sqlite_measure import _SQLiteMeasureMixin
from cairnmind.storage.sqlite_schema import (
    _COLLECTION_COLUMNS as _COLLECTION_COLUMNS,
)
from cairnmind.storage.sqlite_schema import (
    _LOOKUP_INDEXES as _LOOKUP_INDEXES,
)
from cairnmind.storage.sqlite_schema import (
    _RAW_SQL_DISABLED as _RAW_SQL_DISABLED,
)
from cairnmind.storage.sqlite_schema import (
    BUSY_TIMEOUT_MS as BUSY_TIMEOUT_MS,
)
from cairnmind.storage.sqlite_schema import (
    MAX_BUSY_RETRIES as MAX_BUSY_RETRIES,
)
from cairnmind.storage.sqlite_schema import (
    SQLITE_SCHEMA_VERSION as SQLITE_SCHEMA_VERSION,
)
from cairnmind.storage.sqlite_schema import (
    SQLiteTransaction as SQLiteTransaction,
)
from cairnmind.storage.sqlite_schema import (
    _is_busy_error as _is_busy_error,
)
from cairnmind.storage.sqlite_schema import (
    _sql_col_value as _sql_col_value,
)
from cairnmind.storage.sqlite_schema import (
    _SQLiteClientProxy as _SQLiteClientProxy,
)
from cairnmind.storage.sqlite_schema import (
    _table_column_names as _table_column_names,
)
from cairnmind.storage.sqlite_schema import (
    init_sqlite_schema,
    refuse_newer_schema,
)
from cairnmind.storage.sqlite_schema import (
    quote_fts5_query as quote_fts5_query,
)
from cairnmind.storage.sqlite_vectors import (
    cosine_distance as cosine_distance,
)
from cairnmind.storage.sqlite_vectors import (
    pack_vector as pack_vector,
)
from cairnmind.storage.sqlite_vectors import (
    unpack_vector as unpack_vector,
)
from cairnmind.storage.storage_query import eq, is_null

log = logging.getLogger(__name__)


def _ensure_db_parent(parent: Path) -> None:
    try:
        if passes_planted_link(parent):
            raise ValueError("Directory must belong to the user and be private.")
        if not parent.exists():
            ensure_private_dir(parent)
        else:
            st = parent.lstat()
            if (
                not stat.S_ISDIR(st.st_mode)
                or owner_uid_mismatch(parent) is not None
                or (os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o002))
            ):
                raise ValueError("Directory must belong to the user and be private.")
    except (OSError, RuntimeError):
        raise ValueError("Directory must belong to the user and be private.") from None


class SQLiteBackend(_SQLiteCrudMixin, _SQLiteGraphMixin, _SQLiteMeasureMixin):
    """Embedded SQLite implementation of ``StorageBackend`` (WAL + FTS5 + CTE + float32 vectors)."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        read_only: bool = False,
        store: Any = None,
    ) -> None:
        self._store_ref: weakref.ref[Any] | None = None
        self._store_fallback: Any = None
        if store is not None:
            try:
                self._store_ref = weakref.ref(store)
            except TypeError:
                self._store_fallback = store
        self._read_only = bool(read_only)
        self._is_memory = str(db_path) == ":memory:"
        if self._is_memory:
            self.db_path = Path(":memory:")
        else:
            try:
                raw_abs = Path(os.path.abspath(Path(db_path).expanduser()))
                if passes_planted_link(raw_abs):
                    raise ValueError("Directory must belong to the user and be private.")
                self.db_path = raw_abs.resolve()
            except (OSError, RuntimeError):
                raise ValueError("Directory must belong to the user and be private.") from None
        self._local = threading.local()
        self._all_conns_lock = threading.RLock()
        self._all_conns: list[sqlite3.Connection] = []
        self._ro_uri_conns: set[int] = set()
        self._closed = False
        self._memory_conn: sqlite3.Connection | None = None
        self._memory_lock = threading.RLock()
        self._sqlite_vec_available = False
        self._vec0_synced: set[str] = set()
        self._vec_ann_queries: int = 0
        self._vec_fallback_queries: int = 0
        # Telemetry counters (consumed by PR #8 doctor scale detection)
        self.busy_retries: int = 0
        self._busy_timestamps: deque[float] = deque(maxlen=1000)
        self._fts_latencies_ms: deque[float] = deque(maxlen=500)
        self._graph_latencies_ms: deque[float] = deque(maxlen=500)
        self._last_metrics_persisted: float = 0.0

    @property
    def _store(self) -> Any:
        if self._store_ref is not None:
            return self._store_ref()
        return self._store_fallback

    def _metrics_data_dir(self) -> Path | None:
        if self._is_memory or self._read_only:
            return None
        if self._store is not None and getattr(self._store, "data_dir", None):
            return Path(self._store.data_dir)
        return self.db_path.parent

    def persist_metrics(self, *, force: bool = False) -> None:
        """Persist rolling latency and busy-retry counters to ``data_dir/runtime/sqlite-metrics.json``."""
        data_dir = self._metrics_data_dir()
        if data_dir is None:
            return
        now = time.monotonic()
        if not force and (now - self._last_metrics_persisted) < 30.0:
            return
        self._last_metrics_persisted = now
        try:
            from cairnmind.storage.sqlite_telemetry import record_sqlite_metrics

            record_sqlite_metrics(data_dir, cast(dict[str, Any], self.metrics_snapshot()))
        except (OSError, ValueError, TypeError) as exc:
            log.debug("Failed to persist SQLite metrics: %s", exc)

    @property
    def backend_kind(self) -> BackendKind:
        return "sqlite"

    @property
    def read_only(self) -> bool:
        if self._read_only:
            return True
        if self._store is not None and not getattr(self._store, "_in_takeover", False):
            return bool(
                getattr(self._store, "read_only", False)
                or getattr(self._store, "_writer_lost", None) is not None
            )
        return False

    def _require_writable(self, *, create_db: bool = False) -> None:
        from cairnmind.storage.store_readonly import ReadOnlyStoreError

        msg = (
            "A store opened for reading cannot create the database"
            if create_db
            else "A store opened for reading cannot run a database command"
        )
        in_takeover = getattr(self._store, "_in_takeover", False) if self._store is not None else False
        if self._store is not None and not in_takeover and getattr(self._store, "read_only", False):
            not_writer = getattr(self._store, "not_writer", None)
            if not_writer:
                from cairnmind.storage.store_writer import StoreNotWriter

                raise StoreNotWriter(not_writer)
        if self._read_only:
            raise ReadOnlyStoreError(msg)
        if self._store is not None and not in_takeover:
            writer_lost = getattr(self._store, "_writer_lost", None)
            if writer_lost:
                from cairnmind.storage.store_writer import StoreWriterLost

                raise StoreWriterLost(writer_lost)
        if getattr(self._local, "tx_read_only", False) or (
            self._store is not None and not in_takeover and getattr(self._store, "read_only", False)
        ):
            raise ReadOnlyStoreError(msg)

    def set_read_only(self) -> None:
        """Switch this backend and all open connections to read-only mode."""
        self._read_only = True
        with self._all_conns_lock:
            conns = list(self._all_conns)
        for conn in conns:
            with suppress(sqlite3.Error):
                conn.execute("PRAGMA query_only=ON")

    def set_writable(self) -> None:
        """Restore write access on this backend and reopen any ``?mode=ro`` connections as writable."""
        self._read_only = False
        with self._all_conns_lock:
            ro_conns = [c for c in self._all_conns if id(c) in self._ro_uri_conns]
            self._all_conns = [c for c in self._all_conns if id(c) not in self._ro_uri_conns]
            self._ro_uri_conns.clear()
        local_conn = getattr(self._local, "conn", None)
        if local_conn is not None and any(local_conn is c for c in ro_conns):
            self._local.conn = None
        for conn in ro_conns:
            with suppress(sqlite3.Error):
                conn.close()
        with self._all_conns_lock:
            rw_conns = list(self._all_conns)
        for conn in rw_conns:
            with suppress(sqlite3.Error):
                conn.execute("PRAGMA query_only=OFF")

    @property
    def sqlite_vec_loaded(self) -> bool:
        return self._sqlite_vec_available

    def metrics_snapshot(self) -> SQLiteMetricsSnapshot:
        """Return live SQLite telemetry for doctor/scale checks (PR #8)."""
        now = time.time()
        recent_busy = sum(1 for ts in self._busy_timestamps if now - ts <= 600.0)

        def _p95(samples: deque[float]) -> float:
            if not samples:
                return 0.0
            ordered = sorted(samples)
            idx = min(len(ordered) - 1, max(0, int(math.ceil(0.95 * len(ordered))) - 1))
            return round(ordered[idx], 2)

        db_bytes = 0
        if not self._is_memory and self.db_path.exists():
            try:
                db_bytes = self.db_path.stat().st_size
                wal = Path(str(self.db_path) + "-wal")
                if wal.exists():
                    db_bytes += wal.stat().st_size
            except OSError:
                pass
        return {
            "backend": "sqlite",
            "db_path": ":memory:" if self._is_memory else str(self.db_path),
            "db_bytes": db_bytes,
            "busy_retries_total": self.busy_retries,
            "busy_retries_10m": recent_busy,
            "fts_p95_ms": _p95(self._fts_latencies_ms),
            "graph_p95_ms": _p95(self._graph_latencies_ms),
            "sqlite_vec_loaded": self._sqlite_vec_available,
            "vec_ann_queries": self._vec_ann_queries,
            "vec_fallback_queries": self._vec_fallback_queries,
        }

    def _raise_if_closed(self) -> None:
        if self._closed:
            from cairnmind.store import StoreMoved
            raise StoreMoved("SQLite store handle has been closed")

    def _open_connection(self) -> sqlite3.Connection:
        with self._all_conns_lock:
            self._raise_if_closed()
            opened_ro_uri = False
            if self._is_memory:
                conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            elif self._read_only:
                for suffix in ("", "-wal", "-shm"):
                    if is_link(f"{self.db_path}{suffix}"):
                        raise ValueError("Database path must belong to the user and be private.")
                uri = self.db_path.as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
                opened_ro_uri = True
            else:
                _ensure_db_parent(self.db_path.parent)
                for suffix in ("", "-wal", "-shm"):
                    if is_link(f"{self.db_path}{suffix}"):
                        raise ValueError("Database path must belong to the user and be private.")
                if not self.db_path.exists():
                    fd = open_no_follow(self.db_path, os.O_CREAT | os.O_RDWR, 0o600)
                    try:
                        make_private_fd(fd, self.db_path)
                    finally:
                        os.close(fd)
                conn = sqlite3.connect(str(self.db_path), isolation_level=None, check_same_thread=False)
            try:
                conn.row_factory = sqlite3.Row
                if hasattr(conn, "setconfig"):
                    for dqs_attr in ("SQLITE_DBCONFIG_DQS_DML", "SQLITE_DBCONFIG_DQS_DDL"):
                        dqs_flag = getattr(sqlite3, dqs_attr, None)
                        if isinstance(dqs_flag, int):
                            with suppress(sqlite3.Error):
                                conn.setconfig(dqs_flag, False)
                conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA case_sensitive_like=ON")
                refuse_newer_schema(conn)  # before journal_mode or any write: a refused store keeps its bytes
                if self._read_only:
                    conn.execute("PRAGMA query_only=ON")
                else:
                    if not self._is_memory:
                        # The store holds every source and record: owner-only whatever the umask or folder (#497). A -wal or
                        # -shm SQLite creates takes the mode of the database file, so the file goes first; those an earlier
                        # release left at 0644 are changed after. By path, never by opening the file: closing any descriptor
                        # of a database file drops the POSIX locks this process holds on it, and writes are lost.
                        with suppress(OSError):
                            make_private(self.db_path)  # chmod on POSIX (no descriptor), the DACL on Windows
                        conn.execute("PRAGMA journal_mode=WAL")
                        for suffix in ("", "-wal", "-shm"):
                            with suppress(OSError):
                                make_private(str(self.db_path) + suffix)
                    conn.execute("PRAGMA synchronous=NORMAL")
                # Optional sqlite-vec acceleration (ADR-03): load cleanly if installed, never fail if absent.
                try:
                    import sqlite_vec  # type: ignore[import-not-found]
                    conn.enable_load_extension(True)
                    sqlite_vec.load(conn)
                    conn.enable_load_extension(False)
                    self._sqlite_vec_available = True
                except (ImportError, OSError, sqlite3.Error, AttributeError) as exc:
                    log.debug("Optional sqlite-vec extension unavailable: %s", exc)
                self._all_conns.append(conn)
                if opened_ro_uri:
                    self._ro_uri_conns.add(id(conn))
            except BaseException:
                conn.close()
                raise
            return conn

    def _conn(self) -> sqlite3.Connection:
        self._raise_if_closed()
        if self._is_memory:
            with self._memory_lock:
                self._raise_if_closed()
                if self._memory_conn is None:
                    self._memory_conn = self._open_connection()
                return self._memory_conn
        with self._all_conns_lock:
            self._raise_if_closed()
            conn = getattr(self._local, "conn", None)
            if conn is not None and conn not in self._all_conns:
                conn = None
                self._local.conn = None
            if conn is None:
                conn = self._open_connection()
                self._local.conn = conn
            return conn

    def _close_pool(self, *, mark_closed: bool) -> None:
        if not self._closed and not self._read_only and not self._is_memory and (
            self.busy_retries or self._fts_latencies_ms or self._graph_latencies_ms
        ):
            self.persist_metrics(force=True)
        with self._all_conns_lock:
            if mark_closed:
                self._closed = True
            conns = list(self._all_conns)
            self._all_conns.clear()
            self._ro_uri_conns.clear()
            for conn in conns:
                try:
                    conn.close()
                except (sqlite3.Error, OSError) as exc:
                    log.debug("Failed to close SQLite connection: %s", exc)
            self._memory_conn = None
            self._vec0_synced.clear()
            if hasattr(self._local, "conn"):
                delattr(self._local, "conn")

    def close_connections(self) -> None:
        """Close pooled file connections while keeping the backend reusable on next access."""
        if self._is_memory or self._closed:
            return
        self._close_pool(mark_closed=False)

    def close(self) -> None:
        self._close_pool(mark_closed=True)

    def ensure_database(self) -> None:
        self._require_writable(create_db=True)
        if not self._is_memory:
            _ensure_db_parent(self.db_path.parent)
        self._conn()

    def database_exists(self) -> bool:
        if self._is_memory:
            return self._memory_conn is not None
        return self.db_path.is_file()

    def list_collections(self, reader: Any = None) -> set[str]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}

    def server_time_ms(self, reader: Any = None) -> int:
        return int(time.time() * 1000)

    def _backup_before_schema_upgrade(self, old_version: int) -> Path | None:
        if self._is_memory or not self.db_path.exists():
            return None
        backup = self.db_path.with_name(f"{self.db_path.name}.pre-v{old_version}.bak")
        if is_link(backup):
            raise ValueError("Database backup path cannot be a symbolic link.")
        if not backup.exists():
            # The online backup API reads the pages still in the WAL; a file copy of state.db alone would not (#499).
            fd, tmp_name = tempfile.mkstemp(prefix=f".{backup.name}.", dir=backup.parent)
            os.close(fd)
            tmp_path = Path(tmp_name)
            copy: sqlite3.Connection | None = None
            try:
                make_private(tmp_path)
                copy = sqlite3.connect(str(tmp_path), isolation_level=None)
                self._conn().backup(copy)
                copy.close()
                copy = None
                make_private_best_effort(tmp_path)
                if is_link(backup):
                    raise ValueError("Database backup path cannot be a symbolic link.")
                atomic_replace(tmp_path, backup)
            finally:
                if copy is not None:
                    with suppress(sqlite3.Error, OSError):
                        copy.close()
                tmp_path.unlink(missing_ok=True)  # a half copy must not stand for the safety copy next time
        return backup

    def _live_fence_store(self) -> Any:
        store = self._store
        if (
            store is not None
            and not getattr(store, "_in_init", False)
            and not getattr(store, "_in_takeover", False)
            and getattr(store, "installation", None) is not None
        ):
            return store
        return None

    def init_schema(self, store: Any = None) -> None:
        """Create or migrate all 28 collections, FTS5 tables, and indexes."""
        fenced = self._live_fence_store()
        if fenced is not None:
            writer_lost = getattr(fenced, "_writer_lost", None)
            if writer_lost:
                from cairnmind.storage.store_writer import StoreWriterLost

                raise StoreWriterLost(writer_lost)
        if self.read_only:
            return
        if fenced is not None:
            from cairnmind.storage.store_writer import require_writer

            lock_cm = fenced._lock() if hasattr(fenced, "_lock") else nullcontext()
            with lock_cm:
                require_writer(fenced)
        init_sqlite_schema(self, self._conn())

    @contextmanager
    def raw_transaction(self, commit_timeout: float = 30.0, *, commit: bool = True) -> Iterator[SQLiteTransaction]:
        """Low-level SQLite transaction with BEGIN IMMEDIATE + jittered SQLITE_BUSY retry.

        ``commit=False`` is a reader's: deferred (no write lock taken from the writer) and always rolled back."""
        conn = self._conn()
        if commit:
            self._require_writable()
        reading = self.read_only or not commit
        fenced = None if reading else self._live_fence_store()
        mem_lock = self._memory_lock if self._is_memory else None
        if mem_lock is not None:
            mem_lock.acquire()
        try:
            if conn.in_transaction:
                tx = SQLiteTransaction(self, conn, read_only=reading)
                if fenced is not None:
                    from cairnmind.storage.store_writer import verify_wipe_writer_in_tx

                    verify_wipe_writer_in_tx(fenced, tx, self.list_collections())
                yield tx
                return
            writer_lock = (
                fenced._lock()
                if fenced is not None and hasattr(fenced, "_lock")
                else (
                    fenced.hold_writer_lock()
                    if fenced is not None and hasattr(fenced, "hold_writer_lock")
                    else nullcontext()
                )
            )
            with writer_lock:
                begin_sql = "BEGIN DEFERRED" if reading else "BEGIN IMMEDIATE"
                for attempt in range(MAX_BUSY_RETRIES):
                    try:
                        conn.execute(begin_sql)
                        break
                    except sqlite3.OperationalError as exc:
                        if _is_busy_error(exc) and attempt < MAX_BUSY_RETRIES - 1:
                            self.busy_retries += 1
                            self._busy_timestamps.append(time.time())
                            delay = (0.015 * (2 ** attempt)) + random.uniform(0.0, 0.025)  # noqa: S311 - retry jitter, non-crypto
                            time.sleep(delay)
                            continue
                        raise
                tx = SQLiteTransaction(self, conn, read_only=reading)
                prev_tx_ro = getattr(self._local, "tx_read_only", False)
                self._local.tx_read_only = reading
                try:
                    if fenced is not None:
                        from cairnmind.storage.store_writer import verify_wipe_writer_in_tx

                        verify_wipe_writer_in_tx(fenced, tx, self.list_collections())
                    yield tx
                    if reading:
                        conn.execute("ROLLBACK")
                    else:
                        conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    self._local.tx_read_only = prev_tx_ro
        finally:
            if mem_lock is not None:
                mem_lock.release()

    def transaction(self, commit_timeout: float = 30.0) -> AbstractContextManager[Any]:
        if self._store is not None:
            return self._store.transaction(commit_timeout=commit_timeout)
        return self.raw_transaction(commit_timeout=commit_timeout)

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        raise NotImplementedError(_RAW_SQL_DISABLED)

    def command(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self._require_writable()
        raise NotImplementedError(_RAW_SQL_DISABLED)

    # --- Vectors (ADR-03: native sqlite-vec vec0 KNN + float32 BLOB exact cosine fallback) ---

    def ensure_vector_index(
        self,
        project_id: str,
        namespace: str,
        dimension: int,
        model: str,
    ) -> VectorIndexRecord | None:
        if not 1 <= dimension <= _vec.VEC0_MAX_DIM:
            raise ValueError("Unsupported embedding dimension")
        conn = self._conn()
        if not conn.execute("SELECT id FROM projects WHERE id=? AND removed_at IS NULL", (project_id,)).fetchone():
            return None
        type_name = _vec.vector_type_name(project_id, namespace, dimension)
        values: VectorIndexRecord = {
            "id": type_name,
            "project_id": project_id,
            "model": model,
            "namespace": namespace,
            "dimension": dimension,
            "type_name": type_name,
            "index_name": f"{type_name}[vector]",
        }
        vec_table_built: str | None = None
        with self.transaction() as tx:
            if hasattr(tx, "require_fence"):
                tx.require_fence()
            if not self._find_one_row(conn, "projects", [eq("id", project_id), is_null("removed_at")], columns=("id",)):
                return None
            self.upsert_document(tx, "vector_indexes", cast(dict[str, Any], values), key_field="id")
            if self._sqlite_vec_available and not self.read_only:
                vec_table_built, _ = _vec.backfill_vec0_table(conn, project_id, namespace, dimension, type_name)
        if vec_table_built is not None and not conn.in_transaction:
            self._vec0_synced.add(vec_table_built)
        return values

    def has_vector_embedding(
        self,
        project_id: str,
        namespace: str,
        chunk_id: str,
        dimension: int,
        identifier: str,
    ) -> bool:
        conn = self._conn()
        row = conn.execute(
            "SELECT id FROM embeddings WHERE id=? AND project_id=? AND namespace=? AND dimension=? "
            "AND vector_blob IS NOT NULL",
            (identifier, project_id, namespace, int(dimension)),
        ).fetchone()
        return row is not None

    def upsert_embedding(
        self,
        tx: Any,
        values: EmbeddingRecord | Mapping[str, Any],
        index_info: VectorIndexRecord | Mapping[str, Any] | None = None,
    ) -> None:
        self.upsert_document(tx, "embeddings", {**values, "is_current": True}, key_field="id")

    def search_vectors(
        self,
        project_id: str,
        namespace: str,
        query_vector: list[float],
        eligible_sources: list[str] | None,
        limit: int,
    ) -> tuple[bool, list[VectorNeighbor], str | None]:
        """As ``search_chunks_fts``: ``None`` for ``eligible_sources`` is the whole project."""
        conn = self._conn()
        tx_factory = self._store.transaction if self._store is not None else self.raw_transaction
        present, neighbors, warning, used_vec0 = _vec.search_vectors(
            conn,
            project_id,
            namespace,
            query_vector,
            eligible_sources,
            limit,
            sqlite_vec_available=self._sqlite_vec_available,
            read_only=self.read_only,
            synced_tables=self._vec0_synced,
            raw_tx_factory=tx_factory,
        )
        if present and (eligible_sources is None or eligible_sources) and int(limit) > 0:
            if used_vec0:
                self._vec_ann_queries += 1
            else:
                self._vec_fallback_queries += 1
        return present, neighbors, warning

    def delete_vectors_for_sources(self, tx: Any, source_ids: list[str]) -> None:
        if not source_ids:
            return
        from cairnmind.storage.storage_query import is_in
        self.delete_where(tx, "embeddings", is_in("source_id", list(source_ids)))

    def delete_vectors_for_project(self, tx: Any, project_id: str) -> None:
        self.delete_where(tx, "embeddings", {"project_id": project_id})

    # --- Read-only client proxy compatibility for Store ---

    def as_client_proxy(self) -> _SQLiteClientProxy:
        return _SQLiteClientProxy(self)
