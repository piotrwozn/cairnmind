"""What the checks of one question's files share (issue #416).

The check of a hit's file on disk (``KnowledgeAgent._source``) needs the project, its registered folders, the memory
bindings and the sources an import brought. They are the same for every file of a question, and the checks read them
again for each file: about a dozen database requests each. ``check_scope`` reads them once, when a question starts, and
every check of that question is handed the result. It is made for one question and dropped with it, so a root added or
removed meanwhile is seen by the next question. It is a snapshot for the checks before the model's first call and
for the calls of one tool step; each step the model takes makes a new one (#423), so a root removed in the minutes
a question lasts is not read from by the later steps (the file itself is still read and hashed at each check).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cairnmind.memory import project_folders
from cairnmind.memory.memory_paths import imported_source_ids, memory_bindings
from cairnmind.pal.path_spelling import canonical_disk_path, match_registered_root
from cairnmind.storage.sql import unregistered_root
from cairnmind.storage.storage_query import db_find


@dataclass(frozen=True)
class CheckScope:
    project: dict  # the project row, read-only by use
    root: Path  # the worktree the question is asked in
    roots: tuple  # the project's registered roots, resolved
    bindings: tuple
    folders: tuple  # project_folders.folder_states: the state of each registered folder, read once
    imported: frozenset  # ids of the sources an imported archive brought
    ignore_matchers: dict[Path, Any] = field(default_factory=dict, compare=False, repr=False)


def check_scope(store, project_id, worktree=None) -> CheckScope:
    project = store.resolve_project(project_id)
    rows = db_find(store, "project_roots", {"project_id": project["id"]}, columns=("id", "path", "machine", "host"))
    roots = tuple(canonical_disk_path(row["path"]) for row in rows)
    requested = worktree if worktree is not None else project["root"]
    matched = match_registered_root(requested, [row["path"] for row in rows])
    if matched is None:
        raise ValueError(unregistered_root(Path(requested).expanduser().resolve(), project))
    root = canonical_disk_path(matched)
    return CheckScope(project, root, roots, tuple(memory_bindings(store, project["id"])),
                      tuple(project_folders.folder_states(store, project, rows)),
                      frozenset(imported_source_ids(store, project["id"])))
