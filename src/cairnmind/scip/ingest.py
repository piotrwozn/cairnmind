"""Incremental, source-preserving ingestion of project files and CLI histories.

The archive is independent of inference. Graph relationships here come from
syntax, never from filename resemblance or generated answers.
"""
from __future__ import annotations

import hashlib
import os
import subprocess  # noqa: F401 - kept on module for tests patching ingest.subprocess.run
import sys
import time
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import unquote

from cairnmind.memory import project_folders
from cairnmind.memory.memory_paths import (
    bound_metadata,
    has_control_chars,
    imported_source_ids,
    is_memory_path,
    is_under_origin,
    memory_bindings,
    normalize_file_uri_path,
    origin_relative_parts,
)
from cairnmind.memory.secret_mask import ingest_masker, masked_metadata  # noqa: F401
from cairnmind.pal import memory_release
from cairnmind.pal.file_locks import lock_exclusive, unlock  # noqa: F401
from cairnmind.pal.path_spelling import (
    canonical_disk_path,
    has_alias,
    lies_in,
    path_identity,
    path_within,
    relative_on_disk,
    relative_path_within,
    same_or_below,
    same_path,
)
from cairnmind.pal.private_files import is_link
from cairnmind.pal.system_links import system_spelling
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.scip import ingest_batch as _ingest_batch
from cairnmind.scip import ingest_graph as _ingest_graph
from cairnmind.scip import ingest_history as _ingest_history
from cairnmind.scip import ingest_walk as _ingest_walk
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest_batch import (  # noqa: F401 - re-exported for callers and tests
    _KEPT_EDGE_KINDS,
    _KEPT_NODE_KINDS,
    _deactivate_source,
    _deactivate_together,
    _hanging_events,
    _source_before,
    _TooManyEvents,
    _vector_tables,
)
from cairnmind.scip.ingest_graph import (  # noqa: F401 - re-exported for callers and tests
    GRAPH_EDGE_KINDS,
    GRAPH_NODE_KINDS,
    _code_nodes,
    _graph_as_remembered,
    _graph_markers,
    _node_digest,
    _resolve_import,
    _stored_graph_is,
    _union,
)
from cairnmind.scip.ingest_history import (  # noqa: F401 - re-exported for callers and tests
    _CLAUDE_OPTIONAL_FIELDS,
    _CLAUDE_TECHNICAL_FIELDS,
    _POLLED,
    CLAUDE_TECHNICAL_RECORDS,
    CODEX_TECHNICAL_RECORDS,
    TRANSCRIPT_PARSER_REVISION,
    UNKNOWN_TRANSCRIPT_WARNING,
    _at_end,
    _claude_technical_metadata,
    _codex_technical_metadata,
    _event_cwd,
    _event_text,
    _fingerprint,
    _save_cursor,
    _source_project,
    _technical_metadata_client,
    _validate_reparse_options,
)
from cairnmind.scip.ingest_walk import (  # noqa: F401 - re-exported for callers and tests
    _BACKUP_MARKERS,
    _MANAGED_MCP_FILES,
    EXCLUDED_DIRS,
    MANAGED_FILES,
    MAX_FILE_BYTES,
    SECRET_NAMES,
    SECRET_SUFFIXES,
    _chunks,
    _file_identity,
    _files,
    _git,
    _identifier,
    _indexed_spans,
    _is_managed_mcp_config,
    _is_secret,
    _json,
    _metadata,
    _NestedMemory,
    _now,
    _roots,
    _walk_args,
    excluded_directory,
)
from cairnmind.scip.parsing import analyze_code, parser_identity
from cairnmind.storage import graph_duplicates
from cairnmind.storage.graph_transactions import GraphTransactions, await_vertices  # noqa: F401
from cairnmind.storage.journal import MAX_TRANSACTION_EVENTS
from cairnmind.storage.storage_query import col, db_find, db_update_where, eq, is_in

FILES_PER_TRANSACTION = 8
EVENTS_PER_TRANSACTION = 200  # far below the number at which the journal stops naming single rows

# The tree signature of the last complete indexing done by this process, per store and project.
_INDEXED: dict[tuple[str, str], str] = {}
# Bumped whenever the index of a store is changed outside `index_project`.
_INVALIDATIONS: dict[str, int] = {}
# A signature is trusted only when every file was last touched at least this long before
# it was taken (git's "racy clean" rule): on a filesystem with coarse timestamps a second
# write of the same size inside one tick would otherwise look like no change.
RACY_WINDOW_NS = 2_000_000_000
# What the last indexing by this process learned, per store and project: the identity on disk of
# every file with what indexing derived from it, and the graph it wrote. The next indexing then
# opens only files whose identity changed and writes only graph rows that differ. It is a hint
# and never the truth: each reuse is first checked against the database, and anything that
# does not match is indexed in full.
_REMEMBERED: dict[tuple[str, str], dict] = {}


def _ingestion_lock(
    store,
    category: str,
    identity: str,
    *,
    deadline: float | None = None,
    waited: list | None = None,
):
    return _ingest_batch._ingestion_lock(
        store,
        category,
        identity,
        deadline=deadline,
        waited=waited,
        lock_exclusive_fn=lock_exclusive,
        time_mod=time,
    )


def _write_chunks(store, project_id: str, source_id: str, text: str, metadata: dict | None = None) -> int:
    return _ingest_batch._write_chunks(
        store,
        project_id,
        source_id,
        text,
        metadata,
        ingestion_lock_fn=_ingestion_lock,
        chunks_fn=_chunks,
    )


def _within_limit(tx, limit: int | None = None) -> None:
    _ingest_batch._within_limit(tx, EVENTS_PER_TRANSACTION if limit is None else limit)


def _groups(items: list, cost) -> list[list]:
    return _ingest_batch._groups(items, cost, events_per_tx=EVENTS_PER_TRANSACTION)


def _deactivate_sources(store, source_ids: list[str]) -> None:
    _ingest_batch._deactivate_sources(
        store,
        source_ids,
        files_per_tx=FILES_PER_TRANSACTION,
        events_per_tx=EVENTS_PER_TRANSACTION,
        hanging_events_fn=_hanging_events,
        deactivate_source_fn=_deactivate_source,
        within_limit_fn=_within_limit,
    )


def _write_files(store, project_id: str, batch: list[dict]) -> list:
    return _ingest_batch._write_files(
        store,
        project_id,
        batch,
        events_per_tx=EVENTS_PER_TRANSACTION,
        write_files_once_fn=_write_files_once,
        write_files_fn=_write_files,
    )


def _write_files_once(store, project_id: str, batch: list[dict], limit: int | None = None) -> list:
    return _ingest_batch._write_files_once(
        store,
        project_id,
        batch,
        EVENTS_PER_TRANSACTION if limit is None else limit,
        within_limit_fn=_within_limit,
    )


def index_pending_sources(store, limit: int = 100) -> dict:
    return _ingest_batch.index_pending_sources(store, limit, write_chunks_fn=_write_chunks)


def _tree_state(store, project_id: str, listing: dict | None = None) -> tuple[str, int, bool, list[dict]]:
    return _ingest_walk._tree_state(
        store,
        project_id,
        listing,
        files_fn=_files,
        parser_identity_fn=parser_identity,
    )


def _stored_analyses(store, source_ids: list[str]) -> dict[str, dict | None]:
    return _ingest_graph._stored_analyses(store, source_ids, parser_identity_fn=parser_identity)


def _graph_parts(project_id: str, indexed: dict[Path, dict], reuse: dict) -> tuple[dict, dict, dict]:
    return _ingest_graph._graph_parts(project_id, indexed, reuse, node_digest_fn=_node_digest)


def _build_graph(
    store,
    project_id: str,
    indexed: dict[Path, dict],
    remembered: dict | None = None,
    state: dict | None = None,
    retried: bool = False,
    links: tuple = (),
) -> dict:
    return _ingest_graph._build_graph(
        store,
        project_id,
        indexed,
        remembered,
        state,
        retried,
        links,
        parser_identity_fn=parser_identity,
        await_vertices_fn=await_vertices,
        graph_parts_fn=_graph_parts,
        stored_graph_is_fn=_stored_graph_is,
        build_graph_fn=_build_graph,
        time_mod=time,
    )


def reparse_history_sources(
    store,
    path: Path,
    project_id: str,
    client: str = "auto",
    limit: int = 1000,
    *,
    deadline: float | None = None,
) -> dict:
    return _ingest_history.reparse_history_sources(
        store,
        path,
        project_id,
        client,
        limit,
        deadline=deadline,
        ingestion_lock_fn=_ingestion_lock,
        reparse_locked_fn=_reparse_history_sources_locked,
    )


def _reparse_history_sources_locked(
    store,
    path: Path,
    project_id: str | None,
    client: str = "auto",
    limit: int = 1000,
    *,
    deadline: float | None = None,
) -> dict:
    return _ingest_history._reparse_history_sources_locked(
        store,
        path,
        project_id,
        client,
        limit,
        deadline=deadline,
        technical_metadata_client_fn=_technical_metadata_client,
        source_project_fn=_source_project,
        chunks_fn=_chunks,
        max_file_bytes=MAX_FILE_BYTES,
        time_mod=time,
    )


def import_history(store, path: Path, project_id: str | None, client: str = "auto") -> dict:
    return _ingest_history.import_history(
        store,
        path,
        project_id,
        client,
        ingestion_lock_fn=_ingestion_lock,
        import_locked_fn=_import_history_locked,
    )


def _import_history_locked(store, path: Path, project_id: str | None, client: str = "auto") -> dict:
    return _ingest_history._import_history_locked(
        store,
        path,
        project_id,
        client,
        import_history_fn=import_history,
        ingest_masker_fn=ingest_masker,
        reparse_locked_fn=_reparse_history_sources_locked,
        source_project_fn=_source_project,
        event_text_fn=_event_text,
        write_chunks_fn=_write_chunks,
        save_cursor_fn=_save_cursor,
    )


def poll_imports(store) -> dict:
    return _ingest_history.poll_imports(
        store,
        polled=_POLLED,
        ingest_masker_fn=ingest_masker,
        import_history_fn=import_history,
    )


def register_default_histories(store, project_id: str, root: Path) -> dict:
    return _ingest_history.register_default_histories(
        store,
        project_id,
        root,
        import_history_fn=import_history,
    )


def tree_signature(store, project_id: str) -> str:
    """What indexing would read, described without opening the files themselves.

    Every file the index would visit contributes its path, size, modification time and
    inode change time. Writing a file changes its change time even when a tool restores
    the modification time. `index_project` records a signature only when it can be trusted;
    see `RACY_WINDOW_NS`.
    """
    return _tree_state(store, project_id)[0]


def forget_index_signature(store, project_id: str | None = None) -> None:
    """Make the next `index_project_if_changed` index again, for one project or for all.

    Call it after changing code or document sources outside `index_project`. An indexing
    already in flight does not record its signature either.
    """
    _INVALIDATIONS[str(store.data_dir)] = _INVALIDATIONS.get(str(store.data_dir), 0) + 1
    for remembered in (_INDEXED, _REMEMBERED):
        # A snapshot of the keys: indexing in another thread adds and removes entries meanwhile.
        for key in [key for key in list(remembered) if key[0] == str(store.data_dir) and project_id in (None, key[1])]:
            remembered.pop(key, None)


def forget_missing_projects(store, project_ids) -> None:
    """Drop what is remembered about projects of this store that no longer exist.

    A project can be deleted by another process, which cannot reach this one's memory.
    """
    live = set(project_ids)
    for remembered in (_INDEXED, _REMEMBERED):
        for key in [key for key in list(remembered) if key[0] == str(store.data_dir) and key[1] not in live]:
            remembered.pop(key, None)


def index_project(store, project_id: str, walk: tuple | None = None) -> dict:
    """Snapshot changed files, update chunks, and bring the derived code graph up to date.

    Files that this process indexed before and whose identity on disk is unchanged are not
    opened again, and only graph rows that differ are written. The result is the index a
    run that reads every file would produce; the first run of a process is such a run.
    `walk` is the walk that `index_project_if_changed` made just before: the invalidations and the time
    taken before it, and what it found. It is used only when the lock was free: after waiting for another
    indexing, the sources it read are newer than the walk, and a file created meanwhile would be seen as deleted (#409).
    """
    project_id = store.resolve_project(project_id)["id"]
    key = (str(store.data_dir), project_id)
    waited: list[bool] = []
    with _ingestion_lock(store, "project", project_id, waited=waited):
        if waited:
            walk = None
        # No signature while indexing runs or after it raises: a concurrent or later caller
        # then waits for the lock and indexes, instead of trusting a half-written index.
        _INDEXED.pop(key, None)
        previous = _REMEMBERED.pop(key, None)
        if walk is None:
            invalidations = _INVALIDATIONS.get(key[0], 0)
            # Taken before any file is read: a file edited during indexing then differs next time.
            started, listing = time.time_ns(), {}
            tree = _tree_state(store, project_id, listing)
        else:
            invalidations, started, tree, listing = walk
        signature, newest, complete, _ = tree
        state: dict = {}
        result = _index_project_locked(store, project_id, previous, state, started, listing)
        if _INVALIDATIONS.get(key[0], 0) == invalidations:
            _REMEMBERED[key] = state
            # A folder that is not here is no reason to index again: its sentence is only repeated (#371).
            if (len(result.get("errors", [])) == len(result.get("unavailable", [])) + bool(state.get("graph_kept")) and complete
                    and newest < started - RACY_WINDOW_NS):
                _INDEXED[key] = signature
    memory_release.release_freed()  # the pass built the whole graph and let it go: its pages go back (#410)
    return result


def index_project_if_changed(store, project_id: str) -> dict:
    """Index only when the tree differs from the one this process last indexed completely.

    An unchanged tree costs one directory walk with a `stat` per file. Apart from the
    `.gitignore` files that steer the walk, no file is opened, no source is looked up and
    the graph is not rebuilt. Files touched within `RACY_WINDOW_NS` of an indexing are
    indexed once more, because their timestamps cannot yet prove that nothing changed.
    """
    project_id = store.resolve_project(project_id)["id"]
    recorded = _INDEXED.get((str(store.data_dir), project_id))
    walk = None
    if recorded is not None:
        invalidations, started, listing = _INVALIDATIONS.get(str(store.data_dir), 0), time.time_ns(), {}
        tree = _tree_state(store, project_id, listing)
        signature, _, complete, away = tree
        walk = invalidations, started, tree, listing
        if complete and signature == recorded:
            skipped = {"files": 0, "changed": 0, "unchanged": 0, "deleted": 0, "chunks": 0, "errors": [], "skipped": True}
            if away:
                project = store.resolve_project(project_id)
                skipped["errors"] = [project_folders.message(project, folder) for folder in away]
                skipped["unavailable"] = [project_folders.entry(project, folder) for folder in away]
                kept = (_REMEMBERED.get((str(store.data_dir), project_id)) or {}).get("graph_kept")
                if kept:
                    skipped["errors"].append(kept)
            return skipped
    return index_project(store, project_id, walk)


def _index_project_locked(store, project_id: str, previous: dict | None = None, state: dict | None = None,
                          started: int | None = None, listing: dict | None = None) -> dict:
    """Index under the project lock. `previous` is what an earlier run remembered; `state` receives this run's.
    `listing` is the walk that was made for the signature: the folders it found are not walked again (#409)."""
    project = store.resolve_project(project_id)
    project_id = project["id"]
    counts: dict[str, Any] = {"files": 0, "changed": 0, "unchanged": 0, "deleted": 0, "chunks": 0, "errors": [],
                              "read": 0}
    indexed: dict[Path, dict] = {}
    walk_errors: list[OSError] = list((listing or {}).get("errors", []))
    links: list[tuple[str, str]] = list((listing or {}).get("links", []))
    folders = project_folders.folder_states(store, project)
    registered_roots = [Path(folder["root"]) for folder in folders]
    available_roots = [canonical_disk_path(folder["root"]) for folder in folders if folder["state"] == "available"]
    commits_by_root = {
        avail: (_git(avail, "rev-parse", "HEAD") or None)
        for avail in available_roots
    }
    away = {folder["root"] for folder in folders if folder["state"] != "available"}
    walked: list[str] = []  # rows of folders without a machine that this run reads, stamped when it was complete
    started = time.time_ns() if started is None else started
    known = previous["files"] if previous and previous.get("parser") == parser_identity() else {}
    files: dict[str, dict] = {}
    # Read before the walk: a remembered file is reused only while the database still holds
    # the very source that was remembered for it. Sources written below are all in `seen`.
    every = db_find(
        store,
        "sources",
        {"project_id": project_id, "is_current": True},
        columns=("id", "uri", "kind", "sha256", "origin", col("metadata.path", "path"), col("metadata.root", "root"),
                 col("metadata.relative_path", "relative_path"), col("metadata.snapshot", "snapshot"),
                 col("metadata.analysis_version", "analysis_version"), col("metadata.scip_stale", "scip_stale")),
    )
    file_rows = [row for row in every if row.get("kind") in ("code", "document", "file")]
    rows = [row for row in file_rows if row.get("kind") in ("code", "document")]
    # Sources an indexer described, or that are still marked stale since it did: when one of them is replaced by an
    # edit, what the indexer knew of it is stale (#9005).
    scip_sources = {row["id"] for row in every
                    if str(row.get("analysis_version") or "").startswith("scip-v1:") or row.get("scip_stale")}
    stale: list[str] = []
    current = {row["uri"]: row["id"] for row in rows}
    stored_versions = {row["uri"]: row.get("analysis_version") for row in rows}
    # A path with no current source of any kind needs no lookup of its own, and its source, chunks
    # and jobs can be written together with those of its neighbours. So does a path whose current
    # source has other content: it is replaced in a group, which checks that this source is still current.
    present = {row["uri"]: (row["id"], row.get("sha256")) for row in every}
    nfd_present: dict[str, tuple[str, str | None]] = {}
    if sys.platform == "darwin":
        for row in rows:
            raw_uri = row.get("uri")
            if isinstance(raw_uri, str) and raw_uri and Path(raw_uri).is_absolute():
                nfc_uri = unicodedata.normalize("NFC", raw_uri)
                if nfc_uri != raw_uri and nfc_uri not in present:
                    nfd_present.setdefault(nfc_uri, (row["id"], row.get("sha256")))
    indexed_canon: dict[Path, tuple[str, str | None]] = {}
    canon_registered_roots = [canonical_disk_path(r) for r in registered_roots]
    canon_project_root = canonical_disk_path(project["root"])
    away_canon = {str(canonical_disk_path(folder["root"])) for folder in folders if folder["state"] != "available"}
    waiting: list[dict] = []
    replaced_ids: set[str] = set()

    def finish(path, root, name, identity, settled, source, analysis, chunks: int, extract: bool):
        counts["chunks"] += chunks
        resolved = path.resolve()
        # Only what the graph needs is kept; the content stays in the database.
        entry = {"source": {"id": source["id"], "uri": source["uri"], "kind": source["kind"]}, "analysis": analysis}
        indexed[resolved] = {**entry, "root": root}
        indexed_canon[canonical_disk_path(resolved)] = (source["id"], source.get("sha256"))
        # The path has a current source from here on: reached again through another root, it is looked up.
        present[name] = (source["id"], source.get("sha256"))
        # Idempotent enqueue also repairs a crash between source write and
        # queue write. Code facts themselves are already represented by syntax.
        if extract:
            store.enqueue("extract", project_id, {"source_id": source["id"]}, f"extract:{source['id']}")
        # Remembered only after its chunks and jobs are written, so a reuse never skips a repair.
        if settled:
            files[name] = {"identity": identity, "root": root, "resolved": resolved, "entry": entry}

    def one_by_one(item):
        source = store.snapshot(project_id, item["uri"], item["content"], kind=item["kind"], metadata=item["metadata"])
        if item.get("replaces"):
            replaced_ids.add(item["replaces"])
        written = _write_chunks(store, project_id, source["id"], item["content"], item["chunk_metadata"])
        path, root, name, identity, settled = item["place"]
        finish(path, root, name, identity, settled, source, item["analysis"], written, item["extract"])

    vectors: list[int] = []  # how many vector tables there are, read once, when a replacement first needs it

    def write_waiting():
        """Everything is written, and remembered, in the order in which the files were walked."""
        batch = waiting[:]
        del waiting[:]
        replaced = [item["replaces"] for item in batch if item.get("replaces")]
        if replaced and not vectors:
            vectors.append(_vector_tables(store))
        # What the old sources leave behind is counted before the write, so a group fits on its first attempt.
        weights = _hanging_events(store, replaced, vectors[0]) if replaced else {}

        def cost(item):
            return item["cost"] + weights.get(item.get("replaces"), 1) - 1  # the old source is in both
        for group in _groups(batch, cost):
            if cost(group[0]) > MAX_TRANSACTION_EVENTS:
                one_by_one(group[0])  # too large even alone: as before, so its events stay named where they were
                continue
            while group:
                written = _write_files(store, project_id, group)
                for item, source in zip(group, written, strict=False):
                    if source is None:
                        one_by_one(item)  # another writer was first, or the file is too large to share: as before
                    else:
                        if item.get("replaces"):
                            replaced_ids.add(item["replaces"])
                        path, root, name, identity, settled = item["place"]
                        finish(path, root, name, identity, settled, source, item["analysis"], len(item["chunks"]), False)
                group = group[len(written):]  # what a group too large to commit left over

    for folder in folders:
        root = Path(folder["root"])
        if folder["state"] != "available":
            counts["errors"].append(project_folders.message(project, folder))
            continue
        if lies_in(root, store.data_dir):
            # Registered by 0.12.0, before #295 refused it: the walk leaves the data directory out, so it
            # would report 0 files. Named, not removed.
            from cairnmind.pal.process_control import quote_arg
            quoted = quote_arg(safe_text(project["name"]))
            head = (f"Project {project['name']!r} has a folder inside the data directory, which Cairnmind never "
                    f"indexes: {root}; this registration is left as it is. Move the files to a folder outside it, ")
            counts["errors"].append(head + (
                f"then `cairnmind project remove {quoted} --yes` unregisters this one and keeps its memory (this folder cannot be added again), and "
                f"`cairnmind project add {quoted} NEWFOLDER` registers the new folder as a new project"
                if root == registered_roots[0] else
                f"add that with `cairnmind project root {quoted} NEWFOLDER`, and remove this one with "
                f"`cairnmind project remove {quoted} --root {quote_arg(safe_text(str(root)))} --yes`"))
            continue
        commit = _git(root, "rev-parse", "HEAD") or None
        fallback_root = canonical_disk_path(root)
        if folder["adopt"]:
            walked.append(folder["row_id"])
        walked_here = (listing or {}).get("files", {}).get(folder["root"])
        for path in walked_here if walked_here is not None else _files(root, *_walk_args(store, root, walk_errors, links)):
            disk_path = path
            if sys.platform == "darwin" and disk_path.is_relative_to(root):
                rel_nfc = Path(*(unicodedata.normalize("NFC", part) for part in disk_path.relative_to(root).parts))
                canon_path = fallback_root / rel_nfc
            else:
                canon_path = (
                    fallback_root / disk_path.relative_to(root)
                    if disk_path.is_relative_to(root)
                    else canonical_disk_path(disk_path)
                )
            stored_path = canon_path if sys.platform == "darwin" else disk_path
            name = str(stored_path)
            owners = [candidate for candidate in available_roots if path_within(canon_path, candidate)]
            owner_root = max(owners, key=lambda candidate: len(candidate.parts)) if owners else fallback_root
            if canon_path.is_relative_to(owner_root):
                owner_rel = canon_path.relative_to(owner_root).as_posix()
            else:
                rel_disk = relative_on_disk(canon_path, owner_root)
                owner_rel = (
                    rel_disk.as_posix()
                    if rel_disk is not None
                    else relative_path_within(canon_path, owner_root) or canon_path.name
                )
            owner_commit = commits_by_root.get(owner_root, commit)
            try:
                # Before the file is opened: an edit made while it is read then shows as a new identity.
                status = disk_path.stat()
            except OSError as exc:
                counts["errors"].append(f"{stored_path}: {exc}")
                continue
            from cairnmind.pal.private_files import change_time_ns
            ctime_ns = change_time_ns(disk_path, status)
            identity = _file_identity(status, ctime_ns)
            # A file touched this recently can change again without its times moving (see RACY_WINDOW_NS).
            settled = max(status.st_mtime_ns, ctime_ns) < started - RACY_WINDOW_NS
            remembered = known.get(name)
            if remembered and remembered["identity"] == identity and remembered["root"] == owner_root:
                entry = remembered["entry"]
                if entry is None:  # not indexable when it was read: too large, binary or not UTF-8
                    files[name] = remembered
                    continue
                # Reused only while the stored analysis is the one remembered: an indexer run by another process
                # rewrites it on the same source, and the graph must follow it, not this process's memory (#9005).
                held = (entry["analysis"] or {}).get("scip_version", parser_identity())
                if current.get(name) == entry["source"]["id"] and stored_versions.get(name) == held:
                    write_waiting()
                    files[name] = remembered
                    counts["files"] += 1
                    counts["unchanged"] += 1
                    indexed[remembered["resolved"]] = {**entry, "root": owner_root}
                    indexed_canon[canonical_disk_path(remembered["resolved"])] = (
                        entry["source"]["id"],
                        present.get(name, (None, None))[1],
                    )
                    continue
            try:
                if status.st_size > MAX_FILE_BYTES or not disk_path.is_file():
                    raw = None
                else:
                    counts["read"] += 1
                    raw = disk_path.read_bytes()
                content = None if raw is None or b"\x00" in raw else raw.decode("utf-8")
            except UnicodeDecodeError:
                content = None
            except OSError as exc:
                counts["errors"].append(f"{stored_path}: {exc}")
                continue
            if content is None:
                if settled:
                    files[name] = {"identity": identity, "root": owner_root, "entry": None}
                continue
            counts["files"] += 1
            digest = hashlib.sha256(content.encode()).hexdigest()
            before, replaces = None, None
            if name in present:
                known_id, known_digest = present[name]
                if known_digest is not None and known_digest != digest:
                    replaces = known_id
                else:
                    write_waiting()
                    before = _source_before(store, project_id, name)
                    if before and before["sha256"] != digest:
                        replaces = before["id"]
            if before and before["sha256"] == digest:
                source = before
                metadata = _metadata(source["metadata"])
                stored_version = metadata.get("analysis_version")
                analysis = metadata.get("analysis") if (
                    stored_version == parser_identity()
                    or (isinstance(stored_version, str) and stored_version.startswith("scip-v1:"))
                ) else None
                updates: dict[str, Any] = {}
                if not analysis:
                    analysis = analyze_code(stored_path, content)
                    updates["metadata.analysis"] = analysis
                    updates["metadata.analysis_version"] = parser_identity()
                raw_mroot = metadata.get("root")
                if (
                    not isinstance(raw_mroot, str)
                    or not Path(raw_mroot).is_absolute()
                    or not same_path(raw_mroot, owner_root)
                    or metadata.get("relative_path") != owner_rel
                ):
                    updates["metadata.root"] = str(owner_root)
                    updates["metadata.relative_path"] = owner_rel
                    updates["metadata.git_commit"] = owner_commit
                if updates:
                    db_update_where(store, "sources", set_fields=updates, where={"id": source["id"]})
                counts["unchanged"] += 1
            else:
                analysis = analyze_code(stored_path, content)
                metadata = {
                    "path": str(stored_path), "root": str(owner_root), "relative_path": owner_rel,
                    "git_commit": owner_commit, "content_hash": digest, "analysis": analysis,
                    "analysis_version": parser_identity(), "language": analysis["language"], "snapshot": "working_tree",
                }
                if replaces in scip_sources or (sys.platform == "darwin" and nfd_present.get(name, (None,))[0] in scip_sources):
                    metadata["scip_stale"] = True  # said below and by doctor; cleared when an indexer describes it again
                    stale.append(name)
                counts["changed"] += 1
                item = {"uri": str(stored_path), "content": content, "metadata": metadata, "analysis": analysis,
                        "kind": "code" if analysis["language"] != "text" else "document",
                        "chunk_metadata": {"language": analysis["language"]},
                        "extract": stored_path.suffix.lower() in {".md", ".mdx", ".rst", ".txt"},
                        "place": (stored_path, owner_root, name, identity, settled)}
                if name in present and replaces is None:
                    write_waiting()
                    one_by_one(item)  # its source vanished since the walk began: the ordinary path decides
                    continue
                item["replaces"] = replaces
                item["chunks"] = list(_chunks(content, name))
                # Journal events known from the file: source, chunks, their jobs, an extraction job and the old
                # source. What hangs on the old source is counted before the group is written (write_waiting).
                cost = 2 + 2 * len(item["chunks"]) + (1 if replaces else 0)
                if cost > EVENTS_PER_TRANSACTION:
                    # Too large to share a transaction: written as before, each part in its own.
                    write_waiting()
                    one_by_one(item)
                    continue
                if sum(entry["cost"] for entry in waiting) + cost > EVENTS_PER_TRANSACTION:
                    write_waiting()
                item["cost"] = cost
                waiting.append(item)
                if len(waiting) >= FILES_PER_TRANSACTION:
                    write_waiting()
                continue
            written = _write_chunks(store, project_id, source["id"], content, {"language": analysis["language"]})
            finish(stored_path, owner_root, name, identity, settled, source, analysis, written,
                   stored_path.suffix.lower() in {".md", ".mdx", ".rst", ".txt"})
        write_waiting()

    if stale:
        counts["scip_stale"] = len(stale)
    counts["errors"].extend(f"Cannot list {error.filename}: {error.strerror or error}" for error in walk_errors)
    seen = {str(p) for p in indexed}
    seen_canon = set(indexed_canon.keys())

    def _safe_rel(val: str) -> PurePosixPath | None:
        if has_control_chars(val) or not val.strip():
            return None
        norm = val.strip().replace("\\", "/")
        p = PurePosixPath(norm)
        w = PureWindowsPath(norm)
        if p.is_absolute() or not p.parts or ".." in p.parts or w.is_absolute() or bool(w.drive) or bool(w.root):
            return None
        if p.as_posix() == ".":
            return None
        return p

    def _resolve_local_file_row(row: dict[str, Any]) -> tuple[Path | None, Path | None, bool]:
        r_path = row.get("path")
        r_uri = row.get("uri")
        r_root = row.get("root")
        r_rel = row.get("relative_path")
        matched_reg: Path | None = None
        unreg_root: str | None = None
        if r_root is not None:
            if not isinstance(r_root, str) or has_control_chars(r_root):
                return None, None, False
            if r_root.strip():
                if not Path(r_root).is_absolute():
                    return None, None, False
                matched_reg = next((cr for cr in canon_registered_roots if same_path(r_root, cr)), None)
                if matched_reg is None:
                    if row.get("origin") == "portable_import" or row.get("snapshot") != "working_tree":
                        return None, None, False
                    unreg_root = r_root

        def _decode_local(raw: Any) -> tuple[Path | None, bool]:
            if raw is None:
                return None, False
            if not isinstance(raw, str) or has_control_chars(raw):
                return None, True
            if not raw.strip():
                return None, False
            if "://" in raw:
                if has_control_chars(unquote(raw)):
                    return None, True
                decoded = normalize_file_uri_path(raw)
                if decoded is None or not Path(decoded).is_absolute():
                    return None, True
                return Path(os.path.normpath(decoded)), False
            if Path(raw).is_absolute():
                return Path(os.path.normpath(raw)), False
            owner_hint = matched_reg or (
                canon_project_root if (len(canon_registered_roots) == 1 and unreg_root is None) else None
            )
            sr = _safe_rel(raw)
            if owner_hint is None or sr is None:
                return None, True
            return Path(os.path.normpath(owner_hint / sr)), False

        fs_path, bad_path = _decode_local(r_path)
        fs_uri, bad_uri = _decode_local(r_uri)
        if bad_path or bad_uri:
            return None, None, False
        if (
            fs_path is not None
            and fs_uri is not None
            and not (same_path(fs_path, fs_uri) or canonical_disk_path(fs_path) == canonical_disk_path(fs_uri))
        ):
            return None, None, False
        if unreg_root is not None:
            if (
                fs_path is None
                or fs_uri is None
                or not Path(fs_path).is_absolute()
                or not Path(fs_uri).is_absolute()
            ):
                return None, None, False
            canon_dropped = canonical_disk_path(unreg_root)
            cand_fs = canonical_disk_path(fs_path)
            if not path_within(cand_fs, canon_dropped):
                return None, None, False
            return cand_fs, canon_dropped, False
        raw_fs: Path | None = fs_path if fs_path is not None else fs_uri
        if raw_fs is None and isinstance(r_rel, str) and r_rel.strip():
            owner_hint = matched_reg or (canon_project_root if len(canon_registered_roots) == 1 else None)
            sr = _safe_rel(r_rel)
            if owner_hint is not None and sr is not None:
                raw_fs = Path(os.path.normpath(owner_hint / sr))
        if raw_fs is None:
            return None, None, False
        spelled_fs = system_spelling(raw_fs)
        lex_pairs: list[tuple[Path, Path, Path]] = []
        for reg_r, canon_r in zip(registered_roots, canon_registered_roots, strict=True):
            for base_r in dict.fromkeys((canon_r, system_spelling(reg_r))):
                lp = _lexical_path_under_root(spelled_fs, base_r)
                if lp is not None:
                    lex_pairs.append((canon_r, base_r, lp))
                    break
        if lex_pairs:
            owner_canon, base_r, lex_path = max(lex_pairs, key=lambda pair: len(pair[0].parts))
            if matched_reg is not None and not same_path(owner_canon, matched_reg):
                return None, None, False
            try:
                has_link = _has_link_below(lex_path, base_r)
            except OSError:
                has_link = False
            if has_link:
                return lex_path, owner_canon, True
        cand_fs = canonical_disk_path(raw_fs)
        owners = [cr for cr in canon_registered_roots if path_within(cand_fs, cr)]
        if not owners:
            return None, None, False
        owner_canon = max(owners, key=lambda cr: len(cr.parts))
        if matched_reg is not None and not same_path(owner_canon, matched_reg):
            return None, None, False
        return cand_fs, owner_canon, False

    resolved_map: dict[str, tuple[Path | None, Path | None, bool]] = {
        row["id"]: _resolve_local_file_row(row) for row in file_rows
    }
    # A directory that could not be listed says nothing about its files: do not deactivate anything.
    registered = {str(canonical_disk_path(root)) for root in registered_roots}

    def _can_deactivate(owner_canon: Path) -> bool:
        return not walk_errors and str(owner_canon) not in away_canon and (
            owner_canon.is_dir() or str(owner_canon) not in registered
        )

    deleted: list[str] = []
    superseded_aliases: list[str] = []
    for row in file_rows:
        cand_fs, owner_canon, is_symlinked = resolved_map[row["id"]]
        if cand_fs is None or owner_canon is None:
            continue
        if is_symlinked:
            if _can_deactivate(owner_canon):
                deleted.append(row["id"])
        elif cand_fs in seen_canon:
            canon_sid, canon_sha = indexed_canon[cand_fs]
            is_darwin_nfd_twin = (
                sys.platform == "darwin"
                and isinstance(row.get("uri"), str)
                and unicodedata.normalize("NFC", row["uri"]) == str(cand_fs)
                and row["uri"] != str(cand_fs)
            )
            if (
                row["id"] != canon_sid
                and row["id"] not in replaced_ids
                and canon_sha is not None
                and (row.get("sha256") != canon_sha or is_darwin_nfd_twin)
            ):
                superseded_aliases.append(row["id"])
        elif _can_deactivate(owner_canon):
            deleted.append(row["id"])
    to_deactivate = [*deleted, *superseded_aliases]
    if to_deactivate:
        _deactivate_sources(store, to_deactivate)
    counts["deleted"] += len(deleted)
    # The graph follows every current file source of the registered folders, not only the files this run read:
    # a folder that is away or a subfolder that could not be listed keeps its files in the graph, from the
    # analysis stored with their source (#371). A file whose read failed is deactivated above, as before.
    gone = set(deleted) | set(superseded_aliases)
    kept = [
        row
        for row in rows
        if row.get("path")
        and row["path"] not in seen
        and resolved_map[row["id"]][0] is not None
        and resolved_map[row["id"]][1] is not None
        and not resolved_map[row["id"]][2]
        and resolved_map[row["id"]][0] not in seen_canon
        and row["id"] not in gone
        and str(resolved_map[row["id"]][1]) in registered
    ]
    analyses = _stored_analyses(store, [row["id"] for row in kept])
    graph: dict = {}
    if any(analyses[row["id"]] is None for row in kept):
        # A file that was not read here and whose stored analysis is of another parser version cannot be
        # analysed again: rebuilding would drop it, so the graph stays as it is and the result says so.
        stuck = [row for row in kept if analyses[row["id"]] is None]
        counts["errors"].append(project_folders.GRAPH_KEPT.format(project=safe_text(project["name"]), count=len(stuck)))
        if state is not None and all(str(resolved_map[row["id"]][1]) in away_canon for row in stuck):
            # Only folders that are away hold them: nothing changes until the signature does (a folder comes
            # back or this machine's parser changes), so the next idle round may skip and repeat the sentence.
            state["graph_kept"] = counts["errors"][-1]
        counts.update(_graph_markers(store, project_id))
    else:
        for row in kept:
            cand_fs, owner_canon, _ = resolved_map[row["id"]]
            if cand_fs is not None and owner_canon is not None:
                r_path, r_root = row.get("path"), row.get("root")
                if (
                    str(owner_canon) in away_canon
                    and isinstance(r_path, str)
                    and isinstance(r_root, str)
                    and "://" not in r_path
                    and "://" not in r_root
                    and Path(r_path).is_absolute()
                    and Path(r_root).is_absolute()
                    and ".." not in Path(r_path).parts
                    and ".." not in Path(r_root).parts
                ):
                    indexed[Path(os.path.normpath(r_path))] = {
                        "source": {"id": row["id"], "uri": row["uri"], "kind": row["kind"]},
                        "analysis": analyses[row["id"]],
                        "root": Path(os.path.normpath(r_root)),
                    }
                else:
                    indexed[cand_fs] = {
                        "source": {"id": row["id"], "uri": row["uri"], "kind": row["kind"]},
                        "analysis": analyses[row["id"]],
                        "root": owner_canon,
                    }
        counts.update(_build_graph(store, project_id, indexed, previous.get("graph") if previous else None, graph,
                                    False, tuple(links)))
        if counts.get("graph_unchanged") and graph_duplicates.stored_twice(store, project_id):
            # A pass that wrote nothing leaves a row stored twice where it is (#456): the graph is written once more, whole.
            with store.transaction() as tx:
                db_update_where(tx, "projects", set_fields={"graph_fingerprint": None}, where={"id": project_id})
            counts.update(_build_graph(store, project_id, indexed, None, graph, False, tuple(links)))
        for key, sentence in (("graph_duplicates_removed", graph_duplicates.REPAIRED),
                              ("graph_duplicate_edges_removed", graph_duplicates.EDGES_REPAIRED)):
            if counts.get(key):
                counts["errors"].append(sentence.format(count=counts[key], project=safe_text(project["name"])))
    if away:
        counts["unavailable"] = [project_folders.entry(project, folder) for folder in folders
                                 if folder["root"] in away]
    if not walk_errors and not away:
        project_folders.adopt(store, walked)
    from cairnmind.memory.code_decisions import ingest_project_decisions
    available_roots = [Path(folder["root"]) for folder in folders if folder["state"] == "available"]
    decisions_result = ingest_project_decisions(store, project_id, indexed, roots=available_roots)
    if decisions_result.get("source") != "off":
        counts["code_decisions"] = decisions_result
    if state is not None:
        state.update(parser=parser_identity(), files=files, graph=graph)
    return counts


def _lexical_path_under_root(spelled: Path, root: Path) -> Path | None:
    """Map an expanded/system-spelled path lexically under ``root`` across case/NFC differences."""
    if spelled.is_relative_to(root):
        return spelled
    if len(spelled.parts) < len(root.parts):
        return None
    prefix = Path(*spelled.parts[:len(root.parts)])
    if not all(
        unicodedata.normalize("NFC", left).casefold() == unicodedata.normalize("NFC", right).casefold()
        for left, right in zip(prefix.parts, root.parts, strict=True)
    ):
        return None
    try:
        if any(is_link(Path(*spelled.parts[:idx])) for idx in range(2, len(prefix.parts) + 1)):
            return None
    except OSError:
        return None
    if not same_path(prefix, root):
        return None
    return root.joinpath(*spelled.parts[len(root.parts):])


def _safe_resolve_root(root: Path) -> Path | None:
    try:
        return root.resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _has_link_below(candidate: Path, root: Path) -> bool:
    cur = candidate
    while cur != root and cur.is_relative_to(root):
        if is_link(cur):
            return True
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def current_source(store, source_id: str, scope=None, row: dict | None = None) -> dict:
    """Refresh code/document evidence against disk; never read outside registered roots.

    ``scope`` (a ``CheckScope`` of this source's project) is what the checks of one question share: the project, its
    folders, the memory bindings and the imported sources, read once instead of for each file. ``row`` is the source
    as ``store.get_source`` returns it, when the caller has read it already."""
    source = dict(row) if row is not None else store.get_source(source_id)
    metadata = _metadata(source.get("metadata"))
    if source["kind"] not in {"code", "document", "file"}:
        return source
    meta_root = metadata.get("root")
    if meta_root is not None and (not isinstance(meta_root, str) or has_control_chars(meta_root)):
        raise ValueError("Source path is outside registered roots or excluded")
    meta_path = metadata.get("path")
    if meta_path is not None and (not isinstance(meta_path, str) or has_control_chars(meta_path)):
        raise ValueError("Source path is outside registered roots or excluded")
    raw_fs_path: str | None = None
    if isinstance(meta_path, str) and meta_path.strip():
        if "://" in meta_path:
            if has_control_chars(unquote(meta_path)):
                raise ValueError("Source path is outside registered roots or excluded")
            decoded_meta = normalize_file_uri_path(meta_path)
            if decoded_meta is None:
                raise ValueError("Source path is outside registered roots or excluded")
            raw_fs_path = decoded_meta
        else:
            raw_fs_path = meta_path.strip()

    ev_rel = metadata.get("relative_path")
    for ref_key in ("evidence_ref", "portable_ref"):
        if not (isinstance(ev_rel, str) and ev_rel.strip()):
            ref_val = metadata.get(ref_key)
            if isinstance(ref_val, dict):
                ev_rel = ref_val.get("file_path")

    raw_uri = source.get("uri")
    if raw_uri is not None and (not isinstance(raw_uri, str) or has_control_chars(raw_uri)):
        raise ValueError("Source path is outside registered roots or excluded")
    uri_fs_path: str | None = None
    if isinstance(raw_uri, str) and raw_uri.strip():
        if "://" in raw_uri:
            scheme = raw_uri.split("://", 1)[0].strip().lower()
            if scheme != "file":
                if has_control_chars(unquote(raw_uri)) or raw_fs_path is not None:
                    raise ValueError("Source path is outside registered roots or excluded")
                return source
            decoded_uri = normalize_file_uri_path(raw_uri)
            if decoded_uri is None:
                raise ValueError("Source path is outside registered roots or excluded")
            uri_fs_path = decoded_uri
        else:
            uri_fs_path = raw_uri.strip()

    has_meta_and_uri = raw_fs_path is not None and uri_fs_path is not None
    has_file_uri = isinstance(raw_uri, str) and raw_uri.strip().lower().startswith("file://")
    has_meta_root = isinstance(meta_root, str) and bool(meta_root.strip())
    imported = (
        source.get("origin") == "portable_import"
        or source_id in (scope.imported if scope else imported_source_ids(store, source["project_id"]))
    )
    explicit_file_ref = (
        raw_fs_path is not None
        or has_file_uri
        or source["kind"] == "file"
        or has_meta_root
        or imported
    )
    if raw_fs_path is None:
        if uri_fs_path is not None:
            raw_fs_path = uri_fs_path
        elif explicit_file_ref and isinstance(ev_rel, str) and ev_rel.strip():
            if has_control_chars(ev_rel):
                raise ValueError("Source path is outside registered roots or excluded")
            raw_fs_path = ev_rel
        else:
            return source

    if scope is not None and scope.project["id"] != source["project_id"]:
        scope = None  # another project's: read its own
    project = scope.project if scope else store.resolve_project(source["project_id"])
    # the registered folders, as _roots lists them
    folders = scope.folders if scope else project_folders.folder_states(store, project)
    roots = [canonical_disk_path(folder["root"]) for folder in folders]
    bindings = scope.bindings if scope else memory_bindings(store, project["id"])

    def _is_abs_str(cand: str) -> bool:
        w = PureWindowsPath(cand)
        return Path(cand).is_absolute() or w.is_absolute() or bool(w.drive) or bool(w.root)

    def _same_cmp_paths(p1: str, p2: str) -> bool:
        if imported and bindings:
            p1 = str(bound_metadata(store, project["id"], {"path": p1}, bindings=bindings)["path"])
            p2 = str(bound_metadata(store, project["id"], {"path": p2}, bindings=bindings)["path"])
        if Path(p1).is_absolute() and Path(p2).is_absolute():
            return same_path(p1, p2)
        return p1.replace("\\", "/").casefold() == p2.replace("\\", "/").casefold()

    bound_root_val = (
        bound_metadata(store, project["id"], {"root": meta_root}, bindings=bindings).get("root")
        if (imported and bindings and isinstance(meta_root, str) and meta_root.strip())
        else meta_root
    )
    bound_from_orig = bool(
        imported
        and bindings
        and isinstance(meta_root, str)
        and meta_root.strip()
        and (
            bound_root_val != meta_root
            or any(is_under_origin(meta_root, origin) for origin, _ in bindings)
        )
    )

    if isinstance(meta_root, str) and meta_root.strip() and not _is_abs_str(meta_root):
        raise ValueError("Source path is outside registered roots or excluded")

    if has_meta_and_uri and uri_fs_path is not None:
        meta_abs = _is_abs_str(raw_fs_path)
        uri_abs = _is_abs_str(uri_fs_path)
        if meta_abs and uri_abs:
            if not _same_cmp_paths(raw_fs_path, uri_fs_path):
                raise ValueError("Source path is outside registered roots or excluded")
        elif meta_abs != uri_abs:
            abs_v, rel_v = (raw_fs_path, uri_fs_path) if meta_abs else (uri_fs_path, raw_fs_path)
            rel_norm = PurePosixPath(rel_v.strip().replace("\\", "/"))
            if (
                rel_norm.is_absolute()
                or not rel_norm.parts
                or rel_norm.as_posix() == "."
                or ".." in rel_norm.parts
            ):
                raise ValueError("Source path is outside registered roots or excluded")
            if isinstance(meta_root, str) and meta_root.strip():
                orig_parts = origin_relative_parts(abs_v, meta_root)
                if orig_parts is not None:
                    if tuple(p.casefold() for p in orig_parts) != tuple(p.casefold() for p in rel_norm.parts):
                        raise ValueError("Source path is outside registered roots or excluded")
                elif Path(meta_root).is_absolute() and Path(abs_v).is_absolute():
                    if not same_path(str(canonical_disk_path(meta_root) / rel_norm.as_posix()), abs_v):
                        raise ValueError("Source path is outside registered roots or excluded")
                else:
                    raise ValueError("Source path is outside registered roots or excluded")
            else:
                owner_hint: Path | None = None
                if imported:
                    locals_ = {canonical_disk_path(local) for _, local in bindings} if bindings else set()
                    if len(locals_) == 1:
                        owner_hint = next(iter(locals_))
                    elif len(roots) == 1:
                        owner_hint = roots[0]
                elif len(roots) == 1:
                    owner_hint = roots[0]
                if owner_hint is None or not _same_cmp_paths(str(owner_hint / rel_norm.as_posix()), abs_v):
                    raise ValueError("Source path is outside registered roots or excluded")
        else:
            rel_m = PurePosixPath(raw_fs_path.strip().replace("\\", "/"))
            rel_u = PurePosixPath(uri_fs_path.strip().replace("\\", "/"))
            if rel_m.as_posix() != rel_u.as_posix():
                raise ValueError("Source path is outside registered roots or excluded")

    if _is_abs_str(raw_fs_path) and isinstance(meta_root, str) and meta_root.strip():
        in_meta_root = origin_relative_parts(raw_fs_path, meta_root) is not None or (
            Path(raw_fs_path).is_absolute()
            and Path(meta_root).is_absolute()
            and path_within(canonical_disk_path(raw_fs_path), canonical_disk_path(meta_root))
        )
        if not in_meta_root:
            raise ValueError("Source path is outside registered roots or excluded")

    rel_bound_from_origin = False
    if not _is_abs_str(raw_fs_path):
        rel_posix = PurePosixPath(raw_fs_path.strip().replace("\\", "/"))
        if (
            rel_posix.is_absolute()
            or not rel_posix.parts
            or rel_posix.as_posix() == "."
            or ".." in rel_posix.parts
        ):
            raise ValueError("Source path is outside registered roots or excluded")
        rel_str = rel_posix.as_posix()
        owner_r: Path | None = None
        if isinstance(bound_root_val, str) and bound_root_val.strip():
            if not Path(bound_root_val).is_absolute():
                if imported and _is_abs_str(bound_root_val):
                    return {
                        **source,
                        "is_current": False,
                        "freshness_warning": "Imported file snapshot is historical until the local checkout is indexed",
                    }
                raise ValueError("Source path is outside registered roots or excluded")
            owner_r = canonical_disk_path(bound_root_val)
            rel_bound_from_origin = bound_from_orig
        elif imported:
            locals_ = {canonical_disk_path(local) for _, local in bindings} if bindings else set()
            if len(locals_) == 1:
                owner_r = next(iter(locals_))
            elif len(roots) == 1:
                owner_r = roots[0]
            if owner_r is not None:
                latest_hit = _source_before(store, project["id"], str(owner_r / rel_str))
                if latest_hit and latest_hit["id"] != source_id:
                    return current_source(store, latest_hit["id"], scope)
            return {
                **source,
                "is_current": False,
                "freshness_warning": "Imported file snapshot is historical until the local checkout is indexed",
            }
        elif len(roots) == 1:
            owner_r = roots[0]
        else:
            return {**source, "is_current": False, "freshness_warning": "Source no longer indexed"}
        raw_fs_path = str(owner_r / rel_str)
    eff_meta = {**metadata, "path": raw_fs_path}
    path = Path(os.path.normpath(raw_fs_path))
    spelled_path = system_spelling(path)
    local = bound_metadata(store, project["id"], eff_meta, bindings=bindings)
    mapped_path = Path(local["path"])
    if imported:
        # A saved foreign URI is provenance, never a request to read that host
        # path. Only the actual local index can establish a current file source.
        latest = None
        if (
            mapped_path != path
            or rel_bound_from_origin
            or any(is_under_origin(raw_fs_path, origin) for origin, _ in bindings)
        ):
            for candidate_uri in dict.fromkeys((str(canonical_disk_path(mapped_path)), str(mapped_path))):
                latest = _source_before(store, project["id"], candidate_uri)
                if latest:
                    break
        if latest and latest["id"] != source_id:
            return current_source(store, latest["id"], scope)
        return {**source, "is_current": False,
                "freshness_warning": "Imported file snapshot is historical until the local checkout is indexed"}
    # A cited file under a folder this machine cannot read, or that belongs to another machine, is neither
    # deactivated nor indexed from a same-named path here (#371); the same sentence as a missing root.
    if (any(f["state"] != "available" and _lexical_path_under_root(spelled_path, canonical_disk_path(f["root"])) is not None
            for f in folders)
            and not any(f["state"] == "available"
                        and _lexical_path_under_root(spelled_path, canonical_disk_path(f["root"])) is not None
                        for f in folders)):
        return {**source, "freshness_warning": "Project root is unavailable; the current file cannot be checked"}
    try:
        real_resolved = path.resolve()
    except (OSError, ValueError, RuntimeError):
        raise ValueError("Source path is outside registered roots or excluded") from None
    resolved = canonical_disk_path(path)
    allowed_pairs = [
        (root, rooted)
        for root in roots
        if path.is_absolute()
        and (rooted := _lexical_path_under_root(spelled_path, root)) is not None
        and resolved.is_relative_to(root)
        and (resolved_root := _safe_resolve_root(root)) is not None
        and path_within(real_resolved, resolved_root)
    ]
    if isinstance(meta_root, str) and meta_root.strip():
        if not Path(meta_root).is_absolute():
            raise ValueError("Source path is outside registered roots or excluded")
        allowed_pairs = [(r, rooted) for r, rooted in allowed_pairs if same_path(r, meta_root)]
    allowed_roots = [root for root, _ in allowed_pairs]

    def _in_excluded_parts(candidate: Path, root: Path) -> bool:
        try:
            parts = candidate.relative_to(root).parts[:-1]
        except ValueError:
            return True
        if any(excluded_directory(part) for part in parts):
            return True
        on_disk = relative_on_disk(resolved, root)
        return on_disk is not None and any(excluded_directory(part) for part in on_disk.parts[:-1])

    in_excluded = any(
        _in_excluded_parts(rooted, root) or _in_excluded_parts(resolved, root)
        for root, rooted in allowed_pairs
    )
    # A short 8.3 alias (`SSH~1`) and a data directory spelled with other letter case are not seen by the
    # name checks; they are refused by spelling and by identity (#230).
    try:
        refused = (
            is_link(path) or not allowed_pairs
            or any(_has_link_below(rooted, root) for root, rooted in allowed_pairs)
            or _is_secret(path) or _is_secret(resolved) or in_excluded
            or any(has_alias(rooted, root) or has_alias(resolved, root) for root, rooted in allowed_pairs)
            or any(is_memory_path(spelled_path, root) or is_memory_path(resolved, root) for root in roots)
            or any(_NestedMemory(store, root).covers(rooted) or _NestedMemory(store, root).covers(resolved)
                   for root, rooted in allowed_pairs)
            or resolved.is_relative_to(store.data_dir)
            or same_or_below(resolved, path_identity(store.data_dir))
        )
    except (OSError, ValueError, RuntimeError):
        refused = True
    if refused:
        raise ValueError("Source path is outside registered roots or excluded")
    def _ignored_source_result() -> dict | None:
        for root, rooted in allowed_pairs:
            try:
                if scope is not None:
                    matcher = scope.ignore_matchers.get(root)
                    if matcher is None:
                        matcher = IgnoreMatcher(root)
                        scope.ignore_matchers[root] = matcher
                else:
                    matcher = IgnoreMatcher(root)
                rel_candidates = [
                    cand.relative_to(root).as_posix()
                    for cand in (rooted, resolved)
                    if cand.is_relative_to(root)
                ]
                is_ignored = bool(rel_candidates and matcher.ignored_set(rel_candidates))
            except (OSError, ValueError, RuntimeError):
                raise ValueError("Source path is outside registered roots or excluded") from None
            if is_ignored:
                if not getattr(store, "read_only", False):
                    active = db_find(
                        store,
                        "sources",
                        [eq("project_id", project["id"]), is_in("uri", candidate_uris), eq("is_current", True)],
                        columns=("id",),
                    )
                    for active_row in active:
                        _deactivate_source(store, active_row["id"])
                    forget_index_signature(store, project["id"])
                return {**source, "is_current": False, "freshness_warning": "Source no longer indexed"}
        return None

    candidate_uris = list(dict.fromkeys((str(resolved), str(source["uri"]))))
    try:
        if not path.is_file():
            if not any(root.is_dir() for root in allowed_roots):
                # As in index_project: an unavailable root is not a deletion of its files.
                return {**source, "freshness_warning": "Project root is unavailable; the current file cannot be checked"}
            if not explicit_file_ref and source["kind"] == "document" and not path.exists():
                ignored_result = _ignored_source_result()
                return ignored_result if ignored_result is not None else source
            if not getattr(store, "read_only", False):
                active = db_find(
                    store,
                    "sources",
                    [eq("project_id", project["id"]), is_in("uri", candidate_uris), eq("is_current", True)],
                    columns=("id",),
                )
                for row in active:
                    _deactivate_source(store, row["id"])
                # The index changed although no file's size or times did: if the file comes back
                # untouched (a parent directory renamed away and back), it must be indexed again.
                forget_index_signature(store, project["id"])
            return {**source, "is_current": False, "deleted": True}
    except OSError as exc:
        return {**source, "freshness_warning": str(exc)}
    ignored_result = _ignored_source_result()
    if ignored_result is not None:
        return ignored_result
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        return {**source, "freshness_warning": str(exc)}
    if file_size > MAX_FILE_BYTES:
        return {**source, "freshness_warning": "Current file exceeds indexing size limit"}
    try:
        # Preserve BOM and CRLF exactly as archived by index_project.
        content = path.read_bytes().decode("utf-8")
    except (UnicodeDecodeError, OSError) as exc:
        return {**source, "freshness_warning": str(exc)}
    digest = hashlib.sha256(content.encode()).hexdigest()
    for candidate_uri in candidate_uris:
        latest = _source_before(store, project["id"], candidate_uri)
        if latest and latest["sha256"] == digest:
            return latest
    if getattr(store, "read_only", False):
        return {**source, "is_current": False, "freshness_warning": "Source changed on disk and store is read-only"}
    index_project(store, project["id"])
    for candidate_uri in candidate_uris:
        refreshed = _source_before(store, project["id"], candidate_uri)
        if refreshed and refreshed.get("sha256") == digest:
            return refreshed
    return {**source, "is_current": False, "freshness_warning": "Source no longer indexed"}
