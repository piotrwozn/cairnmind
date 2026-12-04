"""Release-gate Round 38 regression tests (#811)."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cairnmind.config import Settings
from cairnmind.memory import project_removal
from cairnmind.storage.arcade_graph import _ArcadeGraphMixin, vector_type_name
from cairnmind.storage.arcade_measure import _ArcadeMeasureMixin
from cairnmind.store import Store


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    return Store(data_dir, settings=settings)


def test_sqlite_ensure_vector_index_rejects_soft_removed_project(tmp_path: Path) -> None:
    """#811: SQLiteBackend.ensure_vector_index returns None and writes no row for soft-removed projects."""
    root = tmp_path / "proj"
    root.mkdir()
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", root)
        pid = proj["id"]
        created = store.backend.ensure_vector_index(pid, "chunks", 4, "embed-model")
        assert created is not None and created["project_id"] == pid

        plan = project_removal.plan(store.settings, store, proj)
        project_removal.apply(store, plan)

        before = store.find("vector_indexes", {"project_id": pid})
        after_call = store.backend.ensure_vector_index(pid, "chunks_after_remove", 4, "embed-model")
        assert after_call is None
        assert store.find("vector_indexes", {"project_id": pid}) == before
    finally:
        store.close()


def test_arcade_ensure_vector_index_skips_ddl_and_evicts_cache_when_soft_removed() -> None:
    """#811: ArcadeBackend.ensure_vector_index checks removed_at IS NULL before cache hit or DDL."""
    pid = "11111111-1111-1111-1111-111111111111"
    tname = vector_type_name(pid, "chunks", 4)
    queries: list[tuple[str, dict[str, Any] | None]] = []
    commands: list[str] = []
    upserts: list[tuple[str, dict[str, Any]]] = []

    class _FakeArcade(_ArcadeGraphMixin):
        def __init__(self) -> None:
            self._vector_indexes: dict[str, dict[str, Any]] = {
                tname: {"id": tname, "project_id": pid, "namespace": "chunks", "dimension": 4}
            }
            self._store = SimpleNamespace(
                query=lambda sql, params=None: queries.append((sql, params)) or [],
                command=lambda sql: commands.append(sql) or [],
                transaction=lambda: nullcontext(object()),
                _require_project=lambda tx, p: None,
            )

        def upsert_document(self, tx: Any, collection: str, values: dict[str, Any], *, key_field: str = "id") -> dict[str, Any]:
            upserts.append((collection, values))
            return values

    backend = _FakeArcade()
    result = backend.ensure_vector_index(pid, "chunks", 4, "embed-model")
    assert result is None
    assert len(queries) == 1 and "removed_at IS NULL" in queries[0][0]
    assert tname not in backend._vector_indexes
    assert commands == []
    assert upserts == []


def test_arcade_import_migration_batch_restores_vector_types_without_ensure_vector_index() -> None:
    """#811: vector_indexes migration restores vector types directly so soft-removed projects keep types."""
    pid = "22222222-2222-2222-2222-222222222222"
    tname = vector_type_name(pid, "chunks", 8)
    restored_batches: list[list[dict[str, Any]]] = []
    ensure_calls: list[tuple[str, str, int, str]] = []

    class _FakeMeasure(_ArcadeMeasureMixin):
        def __init__(self) -> None:
            self._store = SimpleNamespace()

        def _check_measure_writable(self) -> Any:
            return self._store

        def _import_migration_batch_once(self, collection: str, rows: list[dict[str, Any]], ids: list[str]) -> None:
            return None

        def ensure_restored_vector_types(self, vector_indexes: list[dict[str, Any]]) -> None:
            restored_batches.append(vector_indexes)

        def ensure_vector_index(self, project_id: str, namespace: str, dimension: int, model: str) -> dict[str, Any] | None:
            ensure_calls.append((project_id, namespace, dimension, model))
            return None

    measure = _FakeMeasure()
    measure.import_migration_batch(
        "vector_indexes",
        [{"id": tname, "project_id": pid, "namespace": "chunks", "dimension": 8, "model": "m"}],
    )
    assert ensure_calls == []
    assert restored_batches == [[{"type_name": tname, "dimension": 8}]]
