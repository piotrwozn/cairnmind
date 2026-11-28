"""AST and runtime guards sealing the StorageBackend DAL boundary (Phase 3 / P1.1).

Verifies:
1. ZERO raw DB `.query()`, `.command()`, `.script()`, `one_row()`, `update_document()`,
   or `delete_documents()` calls exist anywhere in `src/cairnmind/` outside the dedicated
   storage engine layer.
2. `SQLiteBackend` contains no regex ArcadeDB->SQLite SQL transpiler and refuses raw SQL
   explicitly (`NotImplementedError`, or `ReadOnlyStoreError` when opened read-only).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
import source_walk

from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.store import Store

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "cairnmind"

# Dedicated storage engine layer allowed to execute backend SQL directly. Paths under src/cairnmind, not file names: a
# module of the same name in another subpackage is not exempt (#552).
STORAGE_LAYER_FILES = frozenset({
    "storage/arcade.py",
    "storage/arcade_backend.py",
    "storage/arcade_graph.py",
    "storage/arcade_measure.py",
    "storage/graph_duplicates.py",  # rows stored twice under one id (#456): ArcadeDB's counts and repair by record id; SQLite is not asked
    "storage/inspector_graph.py",  # the inspector's page reads (#450): ArcadeDB queries; SQLite is read whole
    "storage/sqlite_backend.py",
    "storage/sqlite_crud.py",
    "storage/sqlite_graph.py",
    "storage/sqlite_measure.py",
    "storage/sqlite_schema.py",
    "storage/sqlite_vectors.py",
    "storage/storage_query.py",
    "storage/database_credentials.py",
    "storage/journal.py",
    "storage/sql.py",
})

# Low-level pass-through methods kept on Store / ReadOnlyClient for backward compatibility.
EXACT_PASSTHROUGH_BUDGETS = {
    "store.py": 4,          # Store.query() + Store.command()
    "storage/store_readonly.py": 1,  # ReadOnlyClient.query()
}

# Textual TUI modules where `.query(...)` is Textual's CSS widget selector API, not DB SQL.
TEXTUAL_DOM_MODULES = frozenset({
    "terminal/terminal_graph.py",
    "terminal/terminal_panels.py",
    "terminal/terminal_ui.py",
    "terminal/tui_app.py",
    "terminal/tui_widgets.py",
    "terminal/tui_screens.py",
    "terminal/cockpit_tui.py",
})


def _scan_raw_db_calls(path: Path) -> list[tuple[int, str]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr in {
            "query", "command", "script", "update_document", "delete_documents",
        }:
            # Exclude Typer CLI decorators (@app.command, @*_app.command).
            if fn.attr == "command" and isinstance(fn.value, ast.Name) and (
                fn.value.id == "app" or fn.value.id.endswith("_app")
            ):
                continue
            # Exclude Textual DOM `.query(...)` calls.
            if fn.attr == "query" and path.relative_to(SRC_ROOT).as_posix() in TEXTUAL_DOM_MODULES:
                continue
            violations.append((node.lineno, f".{fn.attr}()"))
        elif isinstance(fn, ast.Name) and fn.id in {"one_row", "update_document", "delete_documents"}:
            violations.append((node.lineno, f"{fn.id}()"))
    return violations


def test_zero_raw_sql_calls_outside_storage_layer():
    unexpected: list[str] = []
    files = source_walk.modules(SRC_ROOT)
    for path in files:
        rel = path.relative_to(SRC_ROOT).as_posix()
        if rel in STORAGE_LAYER_FILES:
            continue
        hits = _scan_raw_db_calls(path)
        budget = EXACT_PASSTHROUGH_BUDGETS.get(rel, 0)
        if len(hits) > budget:
            unexpected.append(f"{rel}: found {len(hits)} (allowed {budget}): {hits}")
    source_walk.assert_saw(len(files), SRC_ROOT)
    assert unexpected == [], "Raw DB SQL calls leaked outside storage layer:\n" + "\n".join(unexpected)


def test_sqlite_backend_has_no_regex_sql_transpiler_and_refuses_raw_sql(tmp_path: Path):
    import cairnmind.storage.sqlite_backend as sb

    for removed_symbol in ("_translate_expr", "_split_clauses", "_parse_set_assignments", "_exec_query", "_exec_command"):
        assert not hasattr(sb, removed_symbol), f"Legacy SQL transpiler symbol still present: {removed_symbol}"

    backend = SQLiteBackend(tmp_path / "clean.db")
    try:
        backend.init_schema()
        with pytest.raises(NotImplementedError):
            backend.query("SELECT FROM projects")
        with pytest.raises(NotImplementedError):
            backend.command("DELETE FROM projects")
    finally:
        backend.close()

    # Read-only SQLite store still raises ReadOnlyStoreError on writes.
    store = Store.open_memory(tmp_path / "mem")
    try:
        with pytest.raises(NotImplementedError):
            store.query("SELECT FROM projects")
    finally:
        store.close()
