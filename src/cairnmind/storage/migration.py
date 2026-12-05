"""Lossless bidirectional storage migration (`sqlite <-> arcade` / server) — PR #8 / Faza 5.

Implements the 5-step crash-safe migration protocol (ADR-01, ADR-02, ADR-04, ADR-05):
1. **Preflight:** refuses inside coding sessions, validates direction, target reachability &
   version, free disk space (`>= 2x` source size), SQLite scale thresholds on reverse migration
   (unless `--force`), and non-empty target protection (unless `--overwrite` or `--target-namespace`).
2. **Quiesce:** acquires exclusive `migration.lock`, writes `migration-in-progress` marker
   (causing any running HTTP service to answer 503 `migration_in_progress`), and holds
   `database-writer.lock` until the configuration is saved: every writer of the installation, the
   service's workers included, waits on it, and one that had the store open before the migration
   is refused (StoreMoved) when it gets the lock, as the configuration then names another storage.
   So no row reaches the source after the copy began, and none is written to the old one after.
   The rows of `devbrain_meta` that belong to the data (the history of forgotten projects, the
   one-time markers of upgrade steps) are copied and compared too.
3. **Idempotent batched streaming (`batch_size=1000`):** streams all 28 collections in
   dependency-safe order (`nodes` before `edges`) with durable checkpoints in
   `data_dir/runtime/migration-state.json` supporting `--resume` and `--abort`, optional
   `--include-cache`, and ADR-04 `person_confirmations` policy (`role=writer` keeps
   confirmations without requiring `tmux`; `role=reader` downgrades via `BackupClaims`).
4. **Canonical parity verification (before cutover):** compares exact per-collection counts
   and canonical SHA-256 digests across all 28 collections; any mismatch aborts before cutover.
5. **Atomic cutover & cleanup:** closes all SQLite connections (required on Windows), atomically
   updates `data_dir/config.json`, archives `state.db` -> `state.db.migrated-<timestamp>.bak`
   when migrating to server, removes markers/checkpoints, and reloads any running HTTP service
   via `/internal/reload-store` so MCP / client configs stay unchanged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from cairnmind.config import Settings, env_names, resolved_backend, sqlite_db_path, tls_verify
from cairnmind.pal.file_locks import lock_exclusive
from cairnmind.pal.private_files import make_private, make_private_best_effort
from cairnmind.storage import migration_messages as messages
from cairnmind.storage import store_writer
from cairnmind.storage.arcade import RESTORE_COMMIT_TIMEOUT
from cairnmind.storage.database_credentials import DATABASE_NAME
from cairnmind.storage.graph_transactions import await_vertices
from cairnmind.storage.restore_claims import BackupClaims
from cairnmind.storage.restore_staged import MARK
from cairnmind.storage.said import Said
from cairnmind.storage.sql import clean_row, utc_now
from cairnmind.storage.sqlite_schema import SchemaTooNew
from cairnmind.storage.sqlite_telemetry import DEFAULT_THRESHOLDS, evaluate_sqlite_health
from cairnmind.storage.storage_backend import ALL_COLLECTIONS, META_COLLECTION
from cairnmind.storage.store_readonly import StoreNotReady

MIGRATION_LOCK_FILE = "migration.lock"
log = logging.getLogger(__name__)
MIGRATION_MARKER_FILE = "migration-in-progress"
MIGRATION_STATE_REL = Path("runtime") / "migration-state.json"
DEFAULT_BATCH_SIZE = 1000
MIN_FREE_DISK_BYTES = 16 * 1024 * 1024

# Dependency-safe order: `nodes` precedes `edges`; `vector_indexes` precedes `embeddings`.
_ordered_collections = [c for c in ALL_COLLECTIONS if c != "vector_indexes"]
_embeddings_idx = _ordered_collections.index("embeddings")
MIGRATION_COLLECTIONS: tuple[str, ...] = tuple(
    [*_ordered_collections[:_embeddings_idx], "vector_indexes", *_ordered_collections[_embeddings_idx:]]
)


class MigrationError(ValueError):
    """Base error for refused or failed storage migrations. The message is a ``Said`` sentence (English as text, and
    the key and values the command line says in the person's language, #579) except the engine's own version problem."""

    def __init__(self, message: str, *, code: str = "migration_error") -> None:
        super().__init__(message)
        self.code = code


class MigrationRefused(MigrationError):
    """Preflight or safety gate refused the migration without changing source data (``source_in_use`` comes after
    the cutover: the configuration is saved and only the cleanup of the old file is left to ``--resume``)."""


class MigrationParityError(MigrationError):
    """Canonical count or SHA-256 parity check failed; cutover aborted."""


def _safe_data_dir(data_dir: Path) -> Path:
    try:
        return Path(data_dir).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return Path(data_dir)


def migration_marker_path(data_dir: Path) -> Path:
    return _safe_data_dir(data_dir) / MIGRATION_MARKER_FILE


def migration_state_path(data_dir: Path) -> Path:
    return _safe_data_dir(data_dir) / MIGRATION_STATE_REL


def is_migration_in_progress(data_dir: Path) -> bool:
    try:
        return migration_marker_path(data_dir).exists()
    except (OSError, RuntimeError, ValueError):
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        with suppress(OSError):
            make_private(tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def load_migration_state(data_dir: Path) -> dict[str, Any] | None:
    path = migration_state_path(data_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _canonical_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _canonical_value(v) for k, v in sorted(value.items()) if v is not None}
    if isinstance(value, list):
        return [_canonical_value(v) for v in value]
    return value


def canonical_row(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize a row across ArcadeDB and SQLite for deterministic SHA-256 parity checks."""
    cleaned = clean_row(row)
    return _canonical_value(cleaned)


def compute_store_parity(
    store: Any,
    *,
    collections: tuple[str, ...] = MIGRATION_COLLECTIONS,
    batch_size: int = DEFAULT_BATCH_SIZE,
    transform: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, int], dict[str, str], str]:
    """Compute exact per-collection counts, per-collection SHA-256, and overall dataset SHA-256."""
    counts: dict[str, int] = {}
    digests: dict[str, str] = {}
    overall = hashlib.sha256()

    for collection in collections:
        col_hash = hashlib.sha256()
        count = 0
        for batch in store.backend.iter_collection(store.client, collection, batch_size=batch_size):
            for row in batch:
                effective = transform(collection, row) if transform is not None else row
                norm = canonical_row(effective)
                line = json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                col_hash.update(f"{collection}\0{line}\n".encode())
                count += 1
        col_hex = col_hash.hexdigest()
        counts[collection] = count
        digests[collection] = col_hex
        overall.update(f"{collection}:{count}:{col_hex}\n".encode())

    return counts, digests, overall.hexdigest()


def _source_size_bytes(
    settings: Settings,
    source_backend: str,
    source_store: Any,
    source_db_path: Path | str | None = None,
) -> int:
    if source_backend == "sqlite":
        db_path = source_db_path if source_db_path is not None else sqlite_db_path(settings)
        if str(db_path) != ":memory:" and Path(db_path).is_file():
            total = Path(db_path).stat().st_size
            wal = Path(str(db_path) + "-wal")
            if wal.is_file():
                total += wal.stat().st_size
            return total
        return 0
    # ArcadeDB: measure local database directory if present, else estimate from row counts.
    db_dir = settings.data_dir / "arcade" / "databases" / settings.arcade_database
    if db_dir.is_dir():
        total = 0
        for root, _, files in os.walk(db_dir):
            for fname in files:
                with suppress(OSError):
                    total += (Path(root) / fname).stat().st_size
        if total > 0:
            return total
    counts = source_store.backend.collection_counts(source_store.client)
    return sum(counts.values()) * 512


def _non_bootstrap_rows(counts: dict[str, int]) -> dict[str, int]:
    """Return collections with real data (excluding the 1-row bootstrap journal_state)."""
    non_empty: dict[str, int] = {}
    for col, count in counts.items():
        if count <= 0:
            continue
        if col == "journal_state" and count == 1:
            continue
        non_empty[col] = count
    return non_empty


def _check_arcade_server(target_settings: Settings) -> dict[str, Any]:
    """Verify target ArcadeDB server reachability & pinned release version."""
    from cairnmind.storage.arcade import ArcadeClient, ArcadeError
    from cairnmind.storage.database_mode import connect_only
    from cairnmind.storage.engine import ensure_engine, version_problem

    is_connect_only = connect_only(target_settings)
    if not is_connect_only:
        ensure_engine(target_settings)
    client = ArcadeClient(target_settings)
    try:
        try:
            info = client.server_info()
        except ArcadeError as exc:
            raise MigrationRefused(
                Said(messages.TARGET_UNREACHABLE, url=target_settings.arcade_url, reason=str(exc)),
                code="target_unreachable",
            ) from exc
        problem = version_problem(target_settings, info)
        if problem:
            raise MigrationRefused(problem, code="target_version_mismatch")
        if not is_connect_only:
            with suppress(ArcadeError):
                info = {**info, "_database_exists": client.database_exists()}
        return info
    finally:
        client.close()


def _open_store_for_backend(
    settings: Settings,
    *,
    backend: str,
    database: str | None = None,
    db_path: str | None = None,
) -> tuple[Any, Settings]:
    from cairnmind.store import Store

    target = replace(
        settings,
        storage_backend=backend,
        arcade_database=database or settings.arcade_database,
        db_path=db_path if db_path is not None else ("" if backend == "arcade" else settings.db_path),
    )
    return Store(target.data_dir, settings=target), target


def _wipe_target_collections(target_store: Any, target_backend: str) -> None:
    """Clear all 28 collections in target store (edges before nodes for ArcadeDB)."""
    target_store.backend.wipe_all_collections(MIGRATION_COLLECTIONS)


def _write_batch_to_target(
    target_store: Any,
    target_backend: str,
    collection: str,
    rows: list[dict[str, Any]],
) -> None:
    """Idempotently write one batch into target store using raw transactions (preserves journal verbatim)."""
    if not rows:
        return
    target_store.backend.import_migration_batch(collection, rows)


def _sync_writer_meta(source_store: Any, target_store: Any, target_backend: str, source_role: str, me_id: str) -> None:
    """Preserve installation writer metadata on target when migrating same-installation writer."""
    if source_role != "writer":
        return
    writer_row = store_writer.read_writer(source_store.client)
    if not writer_row:
        return
    target_store.backend.upsert_meta_row(writer_row)


def _migration_row_transform(
    claims: BackupClaims | None,
    reader_writer_id: str | None,
) -> Callable[[str, dict[str, Any]], dict[str, Any]] | None:
    """Return per-row transform for reader migrations (claims downgrade + local writer head stamp)."""
    if claims is None and reader_writer_id is None:
        return None

    def _transform(collection: str, row: dict[str, Any]) -> dict[str, Any]:
        if collection == "journal_state" and reader_writer_id is not None:
            return {**row, "writer": reader_writer_id}
        if claims is not None:
            return claims.turn(collection, row)
        return row

    return _transform


# The rows of devbrain_meta the target makes for itself or that name the source's own state.
_META_NOT_CARRIED = frozenset({"schema_version", "lookup_indexes", "writer", MARK})


def _carried_meta(store: Any) -> list[dict[str, Any]]:
    """The rows of devbrain_meta that belong to the data and not to the engine: the history of forgotten projects,
    the one-time markers of upgrade steps (#496). Sorted by name, in the canonical form the parity pass compares."""
    from cairnmind.storage.storage_query import db_find
    rows = [canonical_row(row) for row in db_find(store.client, META_COLLECTION) if row.get("name") not in _META_NOT_CARRIED]
    return sorted(rows, key=lambda row: str(row.get("name")))


def _carry_meta(source_store: Any, target_store: Any) -> None:
    for row in _carried_meta(source_store):
        target_store.backend.upsert_meta_row(row)


def _verify_verdict_cache(data_dir: Path) -> dict[str, Any]:
    cache_path = data_dir / "verdict_cache.sqlite3"
    if not cache_path.is_file():
        return {"present": False, "rows": 0}
    conn = sqlite3.connect(str(cache_path))
    try:
        row = conn.execute("SELECT count(*) FROM verdicts").fetchone()
        return {"present": True, "path": str(cache_path), "rows": int(row[0]) if row else 0}
    except sqlite3.Error:
        return {"present": True, "path": str(cache_path), "rows": 0}
    finally:
        conn.close()


def _archive_sqlite_file(db_path: Path) -> Path | None:
    """Archive migrated SQLite file to ``state.db.migrated-<timestamp>.bak`` (after all handles are closed)."""
    if not db_path.is_file():
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = db_path.with_name(f"{db_path.name}.migrated-{stamp}.bak")
    counter = 1
    while backup.exists():
        backup = db_path.with_name(f"{db_path.name}.migrated-{stamp}-{counter}.bak")
        counter += 1
    # Checkpoint WAL if sidecar still exists before moving.
    wal = Path(str(db_path) + "-wal")
    shm = Path(str(db_path) + "-shm")
    if wal.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
        except sqlite3.Error as exc:
            log.debug("The WAL of the migrated database was not checkpointed: %s", exc)
    try:
        os.replace(db_path, backup)
    except PermissionError as exc:
        if getattr(exc, "winerror", None) != 32:  # only a sharing violation means another process holds the file
            raise
        raise MigrationRefused(Said(messages.SOURCE_IN_USE, name=db_path.name), code="source_in_use") from exc
    # A checkpoint that failed or was busy leaves commits only in the WAL: it travels with the copy, under its name,
    # so the copy opens whole (#500).
    if wal.is_file() and wal.stat().st_size:
        os.replace(wal, Path(str(backup) + "-wal"))
    wal.unlink(missing_ok=True)
    shm.unlink(missing_ok=True)
    make_private_best_effort(backup)
    make_private_best_effort(str(backup) + "-wal")
    return backup


def _notify_service_reload(settings: Settings) -> dict[str, Any]:
    """Ask a running Cairnmind HTTP service to reload its Store handle transparently."""
    if not settings.token:
        return {"reloaded": False, "reason": "no_token"}
    try:
        with httpx.Client(trust_env=False, timeout=5.0, verify=tls_verify(settings.url)) as client:
            health = client.get(settings.url + "/health")
            if not health.is_success:
                return {"reloaded": False, "reason": "service_not_running"}
            resp = client.post(
                settings.url + "/internal/reload-store",
                headers={"Authorization": f"Bearer {settings.token}"},
            )
            if resp.is_success:
                return {"reloaded": True, "response": resp.json()}
            return {"reloaded": False, "status_code": resp.status_code}
    except (httpx.HTTPError, ValueError):
        return {"reloaded": False, "reason": "service_not_running"}


@contextmanager
def _writers_excluded(source_store: Any, target_store: Any) -> Iterator[None]:
    """Hold database-writer.lock of the data directory. Both stores of a migration lock that same file on every write
    of their own (an index, a command), so the target counts it as held by this thread, as the source does."""
    with source_store.held():
        target_store._local.lock_held = True
        try:
            yield
        finally:
            target_store._local.lock_held = False


def _configured_backend(settings: Settings) -> str | None:
    cfg_path = Path(settings.data_dir) / "config.json"
    with suppress(OSError, ValueError):
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                chosen = str(raw.get("storage_backend") or "").strip().lower()
                return chosen if chosen in {"sqlite", "arcade"} else None
    kept = (getattr(settings, "_origin", None) or {}).get("kept")
    if isinstance(kept, dict) and "storage_backend" in kept:
        stored = kept["storage_backend"][0]
        chosen = str(stored or "").strip().lower()
        return chosen if chosen in {"sqlite", "arcade"} else None
    chosen = (getattr(settings, "storage_backend", "") or "").strip().lower()
    if chosen in {"sqlite", "arcade"}:
        return chosen
    return None


def _configured_matches_target(settings: Settings, state: Mapping[str, Any], target_backend: str) -> bool:
    if _configured_backend(settings) != target_backend:
        return False
    if target_backend == "arcade":
        recorded_ns = state.get("target_namespace")
        if isinstance(recorded_ns, str) and recorded_ns.strip():
            return recorded_ns.strip() == (getattr(settings, "arcade_database", "") or "").strip()
    elif target_backend == "sqlite":
        recorded_db = state.get("target_db_path")
        if isinstance(recorded_db, str) and recorded_db.strip() and recorded_db.strip() != ":memory:":
            try:
                return str(sqlite_db_path(settings)) == str(Path(recorded_db.strip()).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                return False
    return True


def _cutover_done(settings: Settings, state: Mapping[str, Any] | None, target_backend: str) -> bool:
    if state is not None:
        if state.get("cutover_done") is True:
            return True
        if state.get("cutover_done") is False:
            return state.get("status") == "cutting_over" and _configured_matches_target(settings, state, target_backend)
    return _configured_backend(settings) == target_backend


def _unpinned_backend_flip_risk(settings: Settings, direction: str | None) -> bool:
    """Return True if unlinking migration-state.json on an unpinned config would silently switch resolved_backend."""
    from cairnmind.storage.database_mode import connect_only_configured

    data_dir = Path(settings.data_dir)
    if _configured_backend(settings) is not None or _persisted_sqlite_configured(data_dir):
        return False
    try:
        persisted = Settings.load(data_dir, create=False)
        is_connect_only = connect_only_configured(persisted) or connect_only_configured(settings)
    except (OSError, ValueError, RuntimeError):
        is_connect_only = connect_only_configured(settings)
    if direction == "sqlite_to_arcade":
        arcade_dbs = data_dir / "arcade" / "databases"
        with suppress(OSError):
            has_arcade_db = arcade_dbs.is_dir() and any(arcade_dbs.iterdir())
            if has_arcade_db and (data_dir / "state.db").is_file():
                return True
    elif direction == "arcade_to_sqlite":
        with suppress(OSError):
            if (data_dir / "state.db").is_file():
                arcade_dbs = data_dir / "arcade" / "databases"
                has_arcade_db = arcade_dbs.is_dir() and any(arcade_dbs.iterdir())
                if not has_arcade_db and not is_connect_only:
                    return True
    return False


def _drop_created_arcade_database(settings: Settings, namespace: str) -> bool:
    from cairnmind.storage.arcade import ArcadeClient
    from cairnmind.storage.database_credentials import require_safe_database
    from cairnmind.storage.database_mode import connect_only
    from cairnmind.storage.engine import ensure_engine

    target_settings = replace(settings, storage_backend="arcade", arcade_database=namespace)
    if connect_only(target_settings):
        return False
    ensure_engine(target_settings)
    client = ArcadeClient(target_settings)
    try:
        if not client.database_exists():
            return True
        client.server_command(f"drop database {require_safe_database(namespace)}")
        return True
    finally:
        client.close()


def _wipe_existing_target(settings: Settings, backend: str, **open_kwargs: Any) -> None:
    """Open an existing migration target as writer, wipe collections, and close it cleanly."""
    try:
        t_store, _ = _open_store_for_backend(settings, backend=backend, **open_kwargs)
    except (StoreNotReady, SchemaTooNew):
        raise MigrationRefused(Said(messages.TARGET_NOT_WRITER), code="target_not_writer") from None
    try:
        if getattr(t_store, "not_writer", None) or getattr(t_store, "_writer_lost", None):
            raise MigrationRefused(Said(messages.TARGET_NOT_WRITER), code="target_not_writer")
        _wipe_target_collections(t_store, backend)
    finally:
        t_store.close()


def _in_coding_session() -> bool:
    return any(os.environ.get(key) for name in ("SESSION_ID", "PACKET_ID") for key in env_names(name))


def abort_migration(settings: Settings) -> dict[str, Any]:
    """Abort an interrupted migration, cleaning partial target state while keeping source & config untouched."""
    if _in_coding_session():
        raise MigrationRefused(Said(messages.ABORT_IN_SESSION), code="in_session")
    data_dir = settings.data_dir
    state = load_migration_state(data_dir)
    marker = migration_marker_path(data_dir)
    if state is None and not marker.exists():
        raise MigrationRefused(Said(messages.NO_MIGRATION_TO_ABORT), code="no_migration_state")

    lock_path = data_dir / MIGRATION_LOCK_FILE
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cleaned_target = False
    with lock_path.open("a", encoding="utf-8") as lock:
        try:
            lock_exclusive(lock, blocking=False)
        except BlockingIOError as exc:
            raise MigrationRefused(Said(messages.LOCK_HELD_BY_ANOTHER_PROCESS), code="lock_held") from exc

        created_target_in_preflight = True
        if state is not None:
            direction = state.get("direction")
            status = str(state.get("status") or "")
            is_preflight = status == "preflight"
            created_target_in_preflight = bool(state.get("created_target_database")) or bool(
                state.get("created_target_sqlite")
            )
            target_backend = "arcade" if direction == "sqlite_to_arcade" else "sqlite"
            if _cutover_done(settings, state, target_backend):
                # The configuration is saved only after the copy was verified, so a configuration that names the
                # target means the cutover happened and the process stopped before its cleanup: the target is the
                # live store, and wiping it as "partial" would leave an empty one (#495). Nothing is removed.
                raise MigrationRefused(Said(messages.CUTOVER_DONE), code="cutover_done")
            if direction == "arcade_to_sqlite":
                target_db = state.get("target_db_path")
                if "created_target_sqlite" in state:
                    may_remove_sqlite = bool(state.get("created_target_sqlite")) or (
                        not is_preflight and bool(state.get("overwrite"))
                    )
                else:
                    may_remove_sqlite = not is_preflight
                may_wipe_sqlite = not is_preflight and (
                    bool(state.get("completed_collections"))
                    or bool(state.get("rows_copied"))
                    or ("status" not in state)
                )
                if target_db and target_db != ":memory:" and may_remove_sqlite:
                    p = Path(target_db)
                    try:
                        for candidate in (p, Path(str(p) + "-wal"), Path(str(p) + "-shm")):
                            candidate.unlink(missing_ok=True)
                        cleaned_target = not p.exists()
                    except OSError as exc:
                        log.debug("Failed to unlink target SQLite file during migration abort: %s", exc)
                        cleaned_target = False
                elif target_db and target_db != ":memory:" and may_wipe_sqlite and Path(target_db).exists():
                    try:
                        _wipe_existing_target(settings, "sqlite", db_path=target_db)
                        cleaned_target = True
                    except MigrationRefused:
                        raise
                    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                        log.debug("Failed to wipe target SQLite database during migration abort: %s", exc)
                        cleaned_target = False
                else:
                    cleaned_target = True
            elif direction == "sqlite_to_arcade":
                target_ns = state.get("target_namespace") or settings.arcade_database
                may_wipe_arcade = not is_preflight and (
                    bool(state.get("overwrite"))
                    or bool(state.get("completed_collections"))
                    or bool(state.get("rows_copied"))
                    or ("status" not in state)
                )
                try:
                    dropped_created = False
                    if state.get("created_target_database") is True:
                        dropped_created = _drop_created_arcade_database(settings, target_ns)
                    if dropped_created or (not state.get("created_target_database") and not may_wipe_arcade):
                        cleaned_target = True
                    elif is_preflight and state.get("created_target_database") is True:
                        cleaned_target = False
                    else:
                        _wipe_existing_target(settings, "arcade", database=target_ns)
                        cleaned_target = True
                except MigrationRefused:
                    raise
                except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
                    log.debug("Failed to wipe target ArcadeDB database during migration abort: %s", exc)
                    cleaned_target = False

            preflight_untouched = is_preflight and not created_target_in_preflight
            if not cleaned_target or (not preflight_untouched and _unpinned_backend_flip_risk(settings, str(direction or ""))):
                marker.unlink(missing_ok=True)
                raise MigrationRefused(Said(messages.CLEANUP_FAILED), code="cleanup_failed")

        migration_state_path(data_dir).unlink(missing_ok=True)
        marker.unlink(missing_ok=True)

    return {
        "aborted": True,
        "migration_id": (state or {}).get("migration_id"),
        "direction": (state or {}).get("direction"),
        "cleaned_target": cleaned_target,
        "config_unchanged": True,
    }


def _persisted_sqlite_configured(data_dir: Path) -> bool:
    """Return True if stored config.json explicitly pins SQLite or sets db_path."""
    cfg_path = data_dir / "config.json"
    with suppress(OSError, ValueError):
        if not cfg_path.is_file():
            return False
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return (
                str(raw.get("storage_backend") or "").strip().lower() == "sqlite"
                or bool(str(raw.get("db_path") or "").strip())
            )
    return False


def migrate(
    settings: Settings,
    *,
    to: str | None = None,
    resume: bool = False,
    overwrite: bool = False,
    target_namespace: str | None = None,
    include_cache: bool = False,
    force: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
    on_batch_written: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    """Migrate all 28 collections losslessly between embedded SQLite and ArcadeDB server."""
    if _in_coding_session():
        raise MigrationRefused(Said(messages.IN_SESSION), code="in_session")
    if batch_size < 1:
        raise MigrationRefused(Said(messages.INVALID_BATCH_SIZE), code="invalid_batch_size")
    if (getattr(settings, "db_path", "") or "").strip() == ":memory:":
        raise MigrationRefused(Said(messages.MEMORY_DB_UNSUPPORTED), code="invalid_db_path")

    data_dir = settings.data_dir
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    existing_state = load_migration_state(data_dir)

    resumed_target_db: str | None = None
    resumed_source_db: str | None = None
    if resume:
        if existing_state is None:
            raise MigrationRefused(Said(messages.NO_CHECKPOINT_TO_RESUME), code="no_migration_state")
        direction = str(existing_state["direction"])
        source_backend = "sqlite" if direction == "sqlite_to_arcade" else "arcade"
        target_backend = "arcade" if direction == "sqlite_to_arcade" else "sqlite"
        migration_id = str(existing_state["migration_id"])
        started_at = str(existing_state["started_at"])
        target_namespace = target_namespace or existing_state.get("target_namespace")
        resumed_target_db = existing_state.get("target_db_path")
        resumed_source_db = existing_state.get("source_db_path")
        explicit_db = (getattr(settings, "db_path", "") or "").strip()
        if explicit_db:
            expected_sqlite = resumed_source_db if source_backend == "sqlite" else resumed_target_db
            if expected_sqlite and str(sqlite_db_path(settings)) != str(expected_sqlite):
                raise MigrationRefused(
                    Said(messages.RESUME_DB_PATH_MISMATCH, expected=expected_sqlite),
                    code="resumed_db_path_mismatch",
                )
        include_cache = bool(include_cache or existing_state.get("include_cache"))
        overwrite = bool(overwrite or existing_state.get("overwrite"))
        completed_collections = set(existing_state.get("completed_collections") or [])
        rows_copied: dict[str, int] = dict(existing_state.get("rows_copied") or {})
    else:
        if existing_state is not None:
            raise MigrationRefused(
                Said(messages.MIGRATION_PENDING, migration_id=existing_state.get("migration_id")),
                code="migration_pending",
            )
        if to not in {"server", "sqlite"}:
            raise MigrationRefused(Said(messages.INVALID_TARGET), code="invalid_target")
        if (
            to == "sqlite"
            and not (getattr(settings, "storage_backend", "") or "").strip()
            and (getattr(settings, "db_path", "") or "").strip()
            and not _persisted_sqlite_configured(data_dir)
        ):
            # `--db-path` names the SQLite destination on an unpinned ArcadeDB installation (#670).
            current_backend = resolved_backend(replace(settings, db_path=""))
        else:
            current_backend = resolved_backend(settings)
        if to == "server":
            if current_backend != "sqlite":
                raise MigrationRefused(Said(messages.ALREADY_ON_SERVER), code="already_on_target")
            source_backend, target_backend, direction = "sqlite", "arcade", "sqlite_to_arcade"
        else:
            if current_backend != "arcade":
                raise MigrationRefused(Said(messages.ALREADY_ON_SQLITE), code="already_on_target")
            source_backend, target_backend, direction = "arcade", "sqlite", "arcade_to_sqlite"
        migration_id = uuid4().hex
        started_at = utc_now()
        completed_collections = set()
        rows_copied = {}

    if (
        resumed_source_db == ":memory:"
        or resumed_target_db == ":memory:"
        or ((source_backend == "sqlite" or target_backend == "sqlite") and str(sqlite_db_path(settings)) == ":memory:")
    ):
        raise MigrationRefused(Said(messages.MEMORY_DB_UNSUPPORTED), code="invalid_db_path")

    if target_namespace and (not isinstance(target_namespace, str) or not DATABASE_NAME.fullmatch(target_namespace)):
        raise MigrationRefused(Said(messages.INVALID_NAMESPACE, namespace=str(target_namespace)), code="invalid_namespace")

    effective_ns = target_namespace or settings.arcade_database

    # Lock exclusively so two migrations cannot overlap.
    lock_path = data_dir / MIGRATION_LOCK_FILE
    marker_path = migration_marker_path(data_dir)
    source_store = None
    target_store = None
    target_db_path_str = ""
    created_target_sqlite = bool(existing_state.get("created_target_sqlite")) if existing_state else False
    created_target_arcade_db = bool(existing_state.get("created_target_database")) if existing_state else False
    started_fresh_without_checkpoint = not resume
    entered_transfer = False
    cutover_committed = False
    hold = ExitStack()

    with lock_path.open("a", encoding="utf-8") as lock:
        try:
            lock_exclusive(lock, blocking=False)
        except BlockingIOError as exc:
            raise MigrationRefused(Said(messages.MIGRATION_RUNNING), code="lock_held") from exc

        try:
            if resume and existing_state is not None and _cutover_done(settings, existing_state, target_backend):
                # The process stopped after the configuration was saved (verified copy, cutover done) and before the
                # cleanup: the target is live. Unlink quiesce marker (and checkpoint when no SQLite archiving remains)
                # before reloading any running service, while reloading before archiving SQLite handles on Windows (#495).
                cutover_committed = True
                marker_path.unlink(missing_ok=True)
                if target_backend != "arcade":
                    migration_state_path(data_dir).unlink(missing_ok=True)
                service_reload = _notify_service_reload(settings)
                archived = None
                if target_backend == "arcade":
                    # The file the configuration named before the cutover (saved in the state), under the writer lock.
                    with (data_dir / "database-writer.lock").open("a", encoding="utf-8") as writers:
                        lock_exclusive(writers)
                        archived = _archive_sqlite_file(Path(existing_state.get("source_db_path") or data_dir / "state.db"))
                    migration_state_path(data_dir).unlink(missing_ok=True)
                return {"migrated": True, "migration_id": migration_id, "direction": direction, "resumed_cleanup": True,
                        "source_backend": source_backend, "target_backend": target_backend,
                        "collections": len(MIGRATION_COLLECTIONS), "total_rows": existing_state.get("total_rows", 0),
                        "sha256": existing_state.get("sha256", ""),
                        "source_role": existing_state.get("source_role", "writer"),
                        "person_confirmations": existing_state.get("person_confirmations", "kept"),
                        "archived_sqlite": str(archived) if archived else None,
                        "service_reload": service_reload}
            if target_backend == "arcade" and (not isinstance(effective_ns, str) or not DATABASE_NAME.fullmatch(effective_ns)):
                raise MigrationRefused(Said(messages.INVALID_NAMESPACE, namespace=str(effective_ns)), code="invalid_namespace")
            # --- Step 1: Preflight ---
            if source_backend == "sqlite":
                raw_src = resumed_source_db if (resume and resumed_source_db) else sqlite_db_path(settings)
                if str(raw_src) == ":memory:":
                    raise MigrationRefused(Said(messages.MEMORY_DB_UNSUPPORTED), code="invalid_db_path")
                source_db_path: Path | None = Path(raw_src)
                if not source_db_path.is_file():
                    raise MigrationRefused(Said(messages.SOURCE_MISSING, path=source_db_path), code="source_missing")
            else:
                source_db_path = None

            source_store, _ = _open_store_for_backend(
                settings,
                backend=source_backend,
                db_path=str(source_db_path) if source_db_path is not None else None,
            )
            source_bytes = _source_size_bytes(settings, source_backend, source_store, source_db_path=source_db_path)

            # Free disk space check (>= 2x source size)
            usage = disk_usage_fn(data_dir)
            required_bytes = max(MIN_FREE_DISK_BYTES, 2 * source_bytes)
            if int(usage.free) < required_bytes:
                raise MigrationRefused(
                    Said(messages.NOT_ENOUGH_DISK, directory=data_dir, free=usage.free, required=required_bytes),
                    code="insufficient_disk_space",
                )

            # Reverse migration threshold gate (arcade -> sqlite)
            if target_backend == "sqlite" and not force:
                from cairnmind.storage.storage_query import db_count, eq, is_in
                files_count = db_count(
                    source_store,
                    "sources",
                    [eq("is_current", True), is_in("kind", ("code", "file", "document"))],
                )
                edges_count = db_count(source_store, "edges", {"is_current": True})
                breaches = []
                if source_bytes > DEFAULT_THRESHOLDS["max_db_bytes"]:
                    breaches.append(Said(messages.BREACH_SIZE, size=round(source_bytes / (1024 * 1024), 1)))
                if files_count > DEFAULT_THRESHOLDS["max_files_count"]:
                    breaches.append(Said(messages.BREACH_FILES, count=f"{files_count:,}",
                                         limit=f"{int(DEFAULT_THRESHOLDS['max_files_count']):,}"))
                if edges_count > DEFAULT_THRESHOLDS["max_edges_count"]:
                    breaches.append(Said(messages.BREACH_EDGES, count=f"{edges_count:,}",
                                         limit=f"{int(DEFAULT_THRESHOLDS['max_edges_count']):,}"))
                if breaches:
                    raise MigrationRefused(
                        Said(messages.SQLITE_LIMITS_EXCEEDED, breaches=Said.joined(", ", breaches)),
                        code="sqlite_limits_exceeded",
                    )

            # Resolve target settings & check connectivity / non-empty target
            effective_ns = target_namespace or settings.arcade_database
            target_db_path_str = (
                (str(resumed_target_db) if (resume and resumed_target_db) else str(sqlite_db_path(settings)))
                if target_backend == "sqlite"
                else ""
            )
            try:
                if target_backend == "arcade":
                    from cairnmind.storage.database_mode import connect_only

                    target_probe_settings = replace(settings, storage_backend="arcade", arcade_database=effective_ns)
                    server_info = _check_arcade_server(target_probe_settings)
                    if (
                        not resume
                        and not connect_only(target_probe_settings)
                        and isinstance(server_info, dict)
                        and "_database_exists" in server_info
                    ):
                        created_target_arcade_db = not bool(server_info["_database_exists"])
                else:
                    if not resume and target_db_path_str != ":memory:" and not Path(target_db_path_str).exists():
                        created_target_sqlite = True
                if started_fresh_without_checkpoint:
                    _atomic_write_json(
                        migration_state_path(data_dir),
                        {
                            "migration_id": migration_id,
                            "direction": direction,
                            "status": "preflight",
                            "batch_size": batch_size,
                            "started_at": started_at,
                            "target_namespace": effective_ns if target_backend == "arcade" else None,
                            "target_db_path": target_db_path_str if target_backend == "sqlite" else None,
                            "created_target_database": created_target_arcade_db,
                            "created_target_sqlite": created_target_sqlite,
                            "cutover_done": False,
                            "include_cache": include_cache,
                            "overwrite": overwrite,
                            "source_db_path": str(source_db_path) if source_db_path is not None else None,
                            "completed_collections": [],
                            "current_collection": None,
                            "rows_copied": {},
                        },
                    )
                if target_backend == "arcade":
                    target_store, target_settings = _open_store_for_backend(
                        settings, backend="arcade", database=effective_ns
                    )
                else:
                    target_store, target_settings = _open_store_for_backend(
                        settings, backend="sqlite", db_path=target_db_path_str
                    )
            except (StoreNotReady, SchemaTooNew):
                raise MigrationRefused(Said(messages.TARGET_NOT_WRITER), code="target_not_writer") from None
            if getattr(target_store, "not_writer", None) or getattr(target_store, "_writer_lost", None):
                raise MigrationRefused(Said(messages.TARGET_NOT_WRITER), code="target_not_writer")

            if not resume:
                target_counts = target_store.backend.collection_counts(target_store.client)
                non_empty = _non_bootstrap_rows(target_counts)
                if non_empty and not overwrite:
                    names = ", ".join(f"{k}={v}" for k, v in sorted(non_empty.items())[:5])
                    raise MigrationRefused(Said(messages.TARGET_NOT_EMPTY, names=names), code="target_not_empty")
                if non_empty and overwrite:
                    _wipe_target_collections(target_store, target_backend)

            # ADR-04: Determine person_confirmations policy from writer role on source!
            me = store_writer.installation(data_dir)
            src_writer_row = store_writer.read_writer(source_store.client)
            if src_writer_row is None or src_writer_row.get("installation_id") == me.id:
                source_role = "writer"
                person_policy = "kept"
                claims: BackupClaims | None = None
            else:
                source_role = "reader"
                person_policy = "claims_of_the_migration"
                claims = BackupClaims(f"migration:{direction}", at=started_at)

            # --- Step 2: Quiesce ---
            # Every writer of this installation (another command, the service's workers) goes through
            # database-writer.lock: held from here to the saved configuration, no row can reach the source after
            # the copy began, whatever the marker below says (#490). Released in `finally`.
            hold.enter_context(_writers_excluded(source_store, target_store))
            _atomic_write_json(
                marker_path,
                {
                    "migration_id": migration_id,
                    "direction": direction,
                    "started_at": started_at,
                    "pid": os.getpid(),
                },
            )

            state: dict[str, Any] = {
                "migration_id": migration_id,
                "direction": direction,
                "status": "running",
                "batch_size": batch_size,
                "started_at": started_at,
                "target_namespace": effective_ns if target_backend == "arcade" else None,
                "target_db_path": target_db_path_str if target_backend == "sqlite" else None,
                "created_target_database": created_target_arcade_db,
                "created_target_sqlite": created_target_sqlite,
                "cutover_done": False,
                "include_cache": include_cache,
                "overwrite": overwrite,
                "source_db_path": str(source_db_path) if source_db_path is not None else None,
                "source_role": source_role,
                "person_confirmations": person_policy,
                "completed_collections": sorted(completed_collections),
                "current_collection": None,
                "rows_copied": rows_copied,
            }
            _atomic_write_json(migration_state_path(data_dir), state)
            entered_transfer = True

            step_transform = _migration_row_transform(claims, me.id if (source_role == "reader" or src_writer_row is None) else None)

            # --- Step 3: Idempotent batched streaming transfer ---
            migrated_node_ids: set[str] = set()
            for collection in MIGRATION_COLLECTIONS:
                if collection in completed_collections:
                    continue
                if collection == "edges" and target_backend == "arcade":
                    if not migrated_node_ids and "nodes" in completed_collections:
                        for nbatch in source_store.backend.iter_collection(
                            source_store.client, "nodes", batch_size=batch_size
                        ):
                            migrated_node_ids.update(
                                str(row["id"]) for row in nbatch if isinstance(row.get("id"), str) and row["id"]
                            )
                    if migrated_node_ids:
                        await_vertices(target_store, migrated_node_ids, RESTORE_COMMIT_TIMEOUT)
                state["current_collection"] = collection
                _atomic_write_json(migration_state_path(data_dir), state)

                copied_here = 0
                for batch in source_store.backend.iter_collection(
                    source_store.client, collection, batch_size=batch_size
                ):
                    transformed = (
                        [step_transform(collection, row) for row in batch]
                        if step_transform is not None
                        else batch
                    )
                    if collection == "nodes" and target_backend == "arcade":
                        migrated_node_ids.update(
                            str(row["id"]) for row in transformed if isinstance(row.get("id"), str) and row["id"]
                        )
                    _write_batch_to_target(target_store, target_backend, collection, transformed)
                    copied_here += len(transformed)
                    rows_copied[collection] = copied_here
                    state["rows_copied"] = rows_copied
                    _atomic_write_json(migration_state_path(data_dir), state)
                    if on_batch_written is not None:
                        on_batch_written(collection, copied_here)

                completed_collections.add(collection)
                state["completed_collections"] = sorted(completed_collections)
                state["rows_copied"] = rows_copied
                _atomic_write_json(migration_state_path(data_dir), state)

            _sync_writer_meta(source_store, target_store, target_backend, source_role, me.id)
            _carry_meta(source_store, target_store)

            # --- Step 4: Canonical parity verification (BEFORE cutover!) ---
            # Fresh deterministic BackupClaims instance (same `started_at`) so source parity computes the
            # exact same transformed rows whether this ran in one pass or after `--resume`.
            verify_claims = (
                BackupClaims(f"migration:{direction}", at=started_at)
                if source_role == "reader"
                else None
            )
            transform_fn = _migration_row_transform(verify_claims, me.id if (source_role == "reader" or src_writer_row is None) else None)
            src_counts, src_digests, src_sha = compute_store_parity(
                source_store, batch_size=batch_size, transform=transform_fn
            )
            dst_counts, dst_digests, dst_sha = compute_store_parity(
                target_store, batch_size=batch_size
            )

            mismatches = []
            failed_collections: list[str] = []
            # A row the target made for itself (a one-time marker its own opening wrote) is not a difference.
            target_meta = {row["name"]: row for row in _carried_meta(target_store)}
            if any(target_meta.get(row["name"]) != row for row in _carried_meta(source_store)):
                mismatches.append(Said(messages.PARITY_META_DIFFERS, collection=META_COLLECTION))
            for col in MIGRATION_COLLECTIONS:
                if src_counts[col] != dst_counts[col] or src_digests[col] != dst_digests[col]:
                    failed_collections.append(col)
                    mismatches.append(
                        f"{col}: source=({src_counts[col]}, {src_digests[col][:12]}) "
                        f"!= target=({dst_counts[col]}, {dst_digests[col][:12]})"
                    )
            if target_backend == "arcade" and dst_counts.get("vector_indexes", 0) > 0:
                import re

                from cairnmind.storage.storage_query import db_count

                expected_by_key: dict[tuple[Any, Any, Any], int] = {}
                for ebatch in target_store.backend.iter_collection(
                    target_store.client, "embeddings", batch_size=batch_size
                ):
                    for erow in ebatch:
                        if erow.get("vector"):
                            key = (erow.get("project_id"), erow.get("namespace"), erow.get("dimension"))
                            expected_by_key[key] = expected_by_key.get(key, 0) + 1
                for batch in target_store.backend.iter_collection(
                    target_store.client, "vector_indexes", batch_size=batch_size
                ):
                    for idx_row in batch:
                        tname = str(idx_row.get("type_name") or "")
                        if not re.fullmatch(r"vector_[0-9a-f]{24}", tname):
                            continue
                        key = (idx_row.get("project_id"), idx_row.get("namespace"), idx_row.get("dimension"))
                        expected_vecs = expected_by_key.get(key, 0)
                        actual_vecs = db_count(target_store.client, tname)
                        if actual_vecs != expected_vecs:
                            failed_collections.append("embeddings")
                            mismatches.append(
                                f"{tname}: expected {expected_vecs} vector rows, got {actual_vecs}"
                            )
            if mismatches or src_sha != dst_sha:
                for failed_col in failed_collections:
                    completed_collections.discard(failed_col)
                state["completed_collections"] = sorted(completed_collections)
                state["status"] = "parity_failed"
                _atomic_write_json(migration_state_path(data_dir), state)
                raise MigrationParityError(
                    Said(messages.PARITY_FAILED, details=Said.joined("; ", mismatches[:5])),
                    code="parity_mismatch",
                )

            cache_report = _verify_verdict_cache(data_dir) if include_cache else None
            # What a resume that finds the configuration already saved reports (#495).
            state.update(status="verified", sha256=dst_sha, total_rows=sum(dst_counts.values()))
            _atomic_write_json(migration_state_path(data_dir), state)

            # --- Step 5: Atomic cutover & cleanup ---
            # Close ALL SQLite/Arcade handles BEFORE moving files (critical on Windows!).
            source_store.close()
            source_store = None
            target_store.close()
            target_store = None

            from cairnmind.storage.database_mode import clear_connect_only_fields

            updated = Settings.load(data_dir, create=False)
            updated.storage_backend = target_backend
            if target_backend == "arcade":
                updated.db_path = ""
                updated.arcade_database = effective_ns
            else:
                clear_connect_only_fields(updated)
                if target_db_path_str and Path(target_db_path_str).resolve() != (data_dir.expanduser().resolve() / "state.db"):
                    updated.db_path = target_db_path_str
                else:
                    updated.db_path = ""
            state["status"] = "cutting_over"
            _atomic_write_json(migration_state_path(data_dir), state)
            updated.save()
            cutover_committed = True
            state["cutover_done"] = True
            state["status"] = "cutover_done"
            _atomic_write_json(migration_state_path(data_dir), state)

            # Release migration writer hold & clear quiesce marker (and checkpoint when no SQLite archiving remains),
            # then reload the live service BEFORE archiving SQLite so Windows service handles close first.
            hold.close()
            marker_path.unlink(missing_ok=True)
            if not (target_backend == "arcade" and source_db_path is not None):
                migration_state_path(data_dir).unlink(missing_ok=True)
            service_reload = _notify_service_reload(updated)

            archived_sqlite: Path | None = None
            if target_backend == "arcade" and source_db_path is not None:
                with (data_dir / "database-writer.lock").open("a", encoding="utf-8") as writers:
                    lock_exclusive(writers)
                    archived_sqlite = _archive_sqlite_file(Path(source_db_path))
                migration_state_path(data_dir).unlink(missing_ok=True)

            result: dict[str, Any] = {
                "migrated": True,
                "migration_id": migration_id,
                "direction": direction,
                "source_backend": source_backend,
                "target_backend": target_backend,
                "target_namespace": effective_ns if target_backend == "arcade" else None,
                "collections": len(MIGRATION_COLLECTIONS),
                "counts": dst_counts,
                "total_rows": sum(dst_counts.values()),
                "sha256": dst_sha,
                "parity_verified": True,
                "source_role": source_role,
                "person_confirmations": person_policy,
                "archived_sqlite": str(archived_sqlite) if archived_sqlite else None,
                "service_reload": service_reload,
            }
            if verify_claims is not None:
                result["confirmations_turned_into_claims"] = verify_claims.confirmations
                result["record_kinds_withdrawn"] = verify_claims.record_kinds
            if cache_report is not None:
                result["verdict_cache"] = cache_report
            if target_backend == "sqlite":
                try:
                    result["sqlite_health"] = evaluate_sqlite_health(updated)
                except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
                    result["sqlite_health"] = {"healthy": False, "error": str(exc)}
            return result
        except BaseException:
            # On preflight refusal before batch transfer started, clean up checkpoint, marker, and newly created target.
            # Never delete or drop the target once cutover has saved configuration (#704).
            if not cutover_committed and (
                (not entered_transfer and started_fresh_without_checkpoint)
                or not migration_state_path(data_dir).exists()
            ):
                if target_store is not None:
                    with suppress(OSError, RuntimeError, sqlite3.Error):
                        target_store.close()
                    target_store = None
                cleanup_ok = True
                if created_target_sqlite and target_db_path_str and target_db_path_str != ":memory:":
                    p = Path(target_db_path_str)
                    for candidate in (p, Path(str(p) + "-wal"), Path(str(p) + "-shm")):
                        with suppress(OSError):
                            candidate.unlink(missing_ok=True)
                    if p.exists():
                        cleanup_ok = False
                elif created_target_arcade_db:
                    dropped = False
                    with suppress(OSError, ValueError, RuntimeError, httpx.HTTPError):
                        dropped = _drop_created_arcade_database(settings, effective_ns)
                    if not dropped:
                        cleanup_ok = False
                created_anything = bool(created_target_sqlite or created_target_arcade_db)
                if cleanup_ok and created_anything and _unpinned_backend_flip_risk(settings, direction):
                    cleanup_ok = False
                if cleanup_ok and started_fresh_without_checkpoint and not entered_transfer:
                    migration_state_path(data_dir).unlink(missing_ok=True)
                marker_path.unlink(missing_ok=True)
            raise
        finally:
            hold.close()
            if source_store is not None:
                try:
                    source_store.close()
                except (OSError, RuntimeError, sqlite3.Error) as exc:
                    log.debug("Failed to close source store during migration cleanup: %s", exc)
            if target_store is not None:
                try:
                    target_store.close()
                except (OSError, RuntimeError, sqlite3.Error) as exc:
                    log.debug("Failed to close target store during migration cleanup: %s", exc)
