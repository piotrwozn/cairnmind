"""A store an earlier release left in ArcadeDB moves to SQLite whole: from the oldest fixtures, end to end (#575).

The migration tests of test_phase5_migrate_e2e.py and test_migration_everything.py seed a store of the current
release. Here the store is one restored raw from a release fixture (the oldest schema, and the oldest release), opened
by this release so that ArcadeDB upgrades it, and then migrated to SQLite: every row kept, field by field, by this
file's own comparison and not the product's parity pass.
"""
import json
import re

import pytest
from test_migration_everything import everything
from test_release_contracts import RELEASES_DIR, _load_raw_release_database, _normalize_export_rows

from cairnmind.config import Settings, resolved_backend
from cairnmind.storage import migration
from cairnmind.storage.storage_backend import ALL_COLLECTIONS
from cairnmind.store import EXPORT_TYPES, Store


@pytest.mark.no_schema_template
@pytest.mark.time_limit(900)
@pytest.mark.parametrize("release", ["schema_v3", "0.10.0"])
def test_a_store_of_the_oldest_releases_is_migrated_to_sqlite_with_every_row(tmp_path, release):
    release_dir = RELEASES_DIR / release
    settings = Settings.load(tmp_path / "data", create=True)
    _load_raw_release_database(settings, release_dir)

    store = Store(settings.data_dir)  # ArcadeDB brings it to the current schema, with its own safety copy
    try:
        assert store.backend.backend_kind == "arcade"
        on_arcade = everything(store)
        counts = {name: store.count(name) for name in ALL_COLLECTIONS}
    finally:
        store.close()
    assert counts["projects"] and counts["sources"] and counts["records"]

    report = migration.migrate(Settings.load(settings.data_dir, create=False), to="sqlite", batch_size=50)
    assert report["migrated"] and report["parity_verified"] and report["direction"] == "arcade_to_sqlite"
    assert resolved_backend(Settings.load(settings.data_dir, create=False)) == "sqlite"

    moved = Store(settings.data_dir, settings=Settings.load(settings.data_dir, create=False))
    try:
        assert moved.backend.backend_kind == "sqlite"
        assert {name: moved.count(name) for name in ALL_COLLECTIONS} == counts
        assert everything(moved) == on_arcade
        expected = _normalize_export_rows(json.loads((release_dir / "expected_export.json").read_text(encoding="utf-8")))
        actual = _normalize_export_rows(moved.export())
        for collection in EXPORT_TYPES:  # every field of every row the release recorded
            for row_id, row in expected[collection].items():
                assert row_id in actual[collection], (release, collection, row_id)
                changed = {field: (value, actual[collection][row_id].get(field)) for field, value in row.items()
                           if actual[collection][row_id].get(field) != value}
                assert not changed, (release, collection, row_id, changed)
        chunk = next((row for row in moved.find("chunks") if row.get("is_current") and re.search(r"[A-Za-z_]{4,}", row["text"])), None)
        assert (chunk is not None) == bool(counts["chunks"])  # schema_v3 has no chunks; 0.10.0 has
        if chunk:  # the full-text index of the new database was built by the migration
            word = re.search(r"[A-Za-z_]{4,}", chunk["text"]).group(0)
            hits = moved.backend.search_chunks_fts(chunk["project_id"], [word], [chunk["source_id"]], 20)
            assert chunk["id"] in {hit["id"] for hit in hits}
    finally:
        moved.close()
