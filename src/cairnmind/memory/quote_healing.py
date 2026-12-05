"""Self-healing quote references for Cairnmind snapshots and records.

Automatically updates file-backed quote references when code moves across commits
using Git diffs, tree-sitter AST scope/token analysis, and surrounding context matching,
while strictly enforcing content immutability via SHA-256 verification and optimistic
concurrency (CAS).

Phases:
1. Detection & change mapping: scan Git diffs (with rename detection and unified diff
   hunks), extract AST enclosing scopes, tokens, and surrounding context lines to
   locate relocated quote blocks.
2. Content integrity validation: verify that the SHA-256 checksum of the original
   normalized quote matches the located candidate verbatim; any content modification
   invalidates the reference (`stale_ref`), and partial-line edits are explicitly
   rejected without guessing (`validation_failed`). Duplicate identical blocks without
   unique surrounding/AST context raise an ambiguity conflict (`ambiguous_context`).
3. Reference rewrite & audit: atomically rewrite record/snapshot quote metadata
   (new `commit_sha`, `line_start`, `line_end`, `path`), bump the record version under
   optimistic concurrency CAS (`expected_version`), and write an immutable audit log
   entry (`heal://<uuid>`).
"""
from __future__ import annotations

import json
import sys
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote

from cairnmind.memory.memory_paths import has_control_chars, normalize_file_uri_path
from cairnmind.memory.quote_healing_apply import (
    _ensure_healed_file_source as _ensure_healed_file_source,
)
from cairnmind.memory.quote_healing_apply import (
    _is_os_absolute as _is_os_absolute,
)
from cairnmind.memory.quote_healing_apply import (
    _plan_records_healing as _plan_records_healing,
)
from cairnmind.memory.quote_healing_apply import (
    _relative_source_path as _relative_source_path,
)
from cairnmind.memory.quote_healing_apply import (
    _select_quote_source as _select_quote_source,
)
from cairnmind.memory.quote_healing_apply import (
    apply_healing_plan as apply_healing_plan,
)
from cairnmind.memory.quote_healing_apply import (
    heal_snapshot_package_impl,
    hold_moves_the_index_lacks,
)
from cairnmind.memory.quote_healing_git import (
    _AST_SCOPE_KINDS as _AST_SCOPE_KINDS,
)
from cairnmind.memory.quote_healing_git import (
    _FALLBACK_TOKEN as _FALLBACK_TOKEN,
)
from cairnmind.memory.quote_healing_git import (
    _FILE_KINDS as _FILE_KINDS,
)
from cairnmind.memory.quote_healing_git import (
    _HEX_COMMIT as _HEX_COMMIT,
)
from cairnmind.memory.quote_healing_git import (
    _HUNK_HEADER as _HUNK_HEADER,
)
from cairnmind.memory.quote_healing_git import (
    _MEANINGFUL_TOKEN as _MEANINGFUL_TOKEN,
)
from cairnmind.memory.quote_healing_git import (
    _TREE_SITTER_LANGUAGES as _TREE_SITTER_LANGUAGES,
)
from cairnmind.memory.quote_healing_git import (
    CONTEXT_WINDOW as CONTEXT_WINDOW,
)
from cairnmind.memory.quote_healing_git import (
    FAILURE_STATUSES as FAILURE_STATUSES,
)
from cairnmind.memory.quote_healing_git import (
    HEAL_AUDIT_ORIGIN as HEAL_AUDIT_ORIGIN,
)
from cairnmind.memory.quote_healing_git import (
    HEAL_AUDIT_PREFIX as HEAL_AUDIT_PREFIX,
)
from cairnmind.memory.quote_healing_git import (
    HEAL_STATUSES as HEAL_STATUSES,
)
from cairnmind.memory.quote_healing_git import (
    MAX_HEAL_FILE_BYTES as MAX_HEAL_FILE_BYTES,
)
from cairnmind.memory.quote_healing_git import (
    CodeToken as CodeToken,
)
from cairnmind.memory.quote_healing_git import (
    DiffHunk as DiffHunk,
)
from cairnmind.memory.quote_healing_git import (
    HealingPlan as HealingPlan,
)
from cairnmind.memory.quote_healing_git import (
    HealOutcome as HealOutcome,
)
from cairnmind.memory.quote_healing_git import (
    PlannedHealAction as PlannedHealAction,
)
from cairnmind.memory.quote_healing_git import (
    QuoteAmbiguityConflict as QuoteAmbiguityConflict,
)
from cairnmind.memory.quote_healing_git import (
    QuoteCASConflict as QuoteCASConflict,
)
from cairnmind.memory.quote_healing_git import (
    _byte_to_char_offsets as _byte_to_char_offsets,
)
from cairnmind.memory.quote_healing_git import (
    _git_run as _git_run,
)
from cairnmind.memory.quote_healing_git import (
    _line_tokens as _line_tokens,
)
from cairnmind.memory.quote_healing_git import (
    _meaningful_tokens as _meaningful_tokens,
)
from cairnmind.memory.quote_healing_git import (
    _parse_tree_sitter as _parse_tree_sitter,
)
from cairnmind.memory.quote_healing_git import (
    _scope_label as _scope_label,
)
from cairnmind.memory.quote_healing_git import (
    ast_enclosing_scope as ast_enclosing_scope,
)
from cairnmind.memory.quote_healing_git import (
    commit_exists as commit_exists,
)
from cairnmind.memory.quote_healing_git import (
    compute_line_hunks as compute_line_hunks,
)
from cairnmind.memory.quote_healing_git import (
    git_diff_hunks as git_diff_hunks,
)
from cairnmind.memory.quote_healing_git import (
    git_read_file as git_read_file,
)
from cairnmind.memory.quote_healing_git import (
    is_healing_audit_source as is_healing_audit_source,
)
from cairnmind.memory.quote_healing_git import (
    normalize_newlines as normalize_newlines,
)
from cairnmind.memory.quote_healing_git import (
    parse_unified_diff_hunks as parse_unified_diff_hunks,
)
from cairnmind.memory.quote_healing_git import (
    project_line_range as project_line_range,
)
from cairnmind.memory.quote_healing_git import (
    resolve_commit as resolve_commit,
)
from cairnmind.memory.quote_healing_git import (
    scan_git_changes as scan_git_changes,
)
from cairnmind.memory.quote_healing_git import (
    sha256_quote as sha256_quote,
)
from cairnmind.memory.quote_healing_git import (
    tokenize_code as tokenize_code,
)
from cairnmind.memory.quote_healing_git import (
    validate_quote_checksum as validate_quote_checksum,
)
from cairnmind.memory.quote_healing_locate import (
    _context_lines as _context_lines,
)
from cairnmind.memory.quote_healing_locate import (
    _context_overlap as _context_overlap,
)
from cairnmind.memory.quote_healing_locate import (
    _context_score as _context_score,
)
from cairnmind.memory.quote_healing_locate import (
    _detect_partial_modification as _detect_partial_modification,
)
from cairnmind.memory.quote_healing_locate import (
    _find_exact_occurrences as _find_exact_occurrences,
)
from cairnmind.memory.quote_healing_locate import (
    _find_token_matches as _find_token_matches,
)
from cairnmind.memory.quote_healing_locate import (
    _is_partial_line_edit as _is_partial_line_edit,
)
from cairnmind.memory.quote_healing_locate import (
    locate_and_validate_quote as locate_and_validate_quote,
)
from cairnmind.pal.path_spelling import canonical_disk_path, resolve_under_roots, same_path
from cairnmind.storage.sql import clean_row
from cairnmind.storage.storage_query import db_find, db_find_one, desc, eq, is_in


def plan_snapshot_healing(
    payload: dict[str, list[dict[str, Any]]],
    root: str | Path,
    *,
    origin_root: str | None = None,
    root_aliases: list[str] | tuple[str, ...] = (),
    snapshot_id: str | None = None,
    target_commit: str = "HEAD",
) -> HealingPlan:
    """Plan Phase 1 + Phase 2 quote healing for a portable memory payload prior to import."""
    import unicodedata
    from pathlib import PureWindowsPath

    from cairnmind.memory.memory_paths import is_reserved_memory, origin_relative_parts
    from cairnmind.memory.quote_healing_apply import _matches_origin_root, hold_moves_the_index_lacks
    from cairnmind.pal.path_spelling import ignores_case

    sources_list = [row for row in payload.get("sources", []) if isinstance(row, dict) and "id" in row]
    sources_by_id = {row["id"]: row for row in sources_list}
    canon_root = canonical_disk_path(root)
    try:
        resolved_root_str = str(Path(root).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        resolved_root_str = str(canon_root)
    origin_roots: list[str] = list(dict.fromkeys(
        r
        for r in [origin_root, *root_aliases, str(canon_root), resolved_root_str]
        if isinstance(r, str)
    ))
    fold_case = ignores_case(canon_root) or any(
        bool(PureWindowsPath(r).drive or r.startswith("\\\\")) for r in origin_roots
    )

    def _norm_parts(parts: tuple[str, ...]) -> tuple[str, ...]:
        if fold_case:
            return tuple(unicodedata.normalize("NFC", p).casefold() for p in parts)
        return tuple(unicodedata.normalize("NFC", p) for p in parts)

    nested_subroots: list[tuple[str, ...]] = []
    for src in sources_list:
        raw_smeta = src.get("metadata")
        s_meta = raw_smeta if isinstance(raw_smeta, dict) else {}
        s_root = s_meta.get("root")
        if not isinstance(s_root, str) or not s_root.strip():
            continue
        for orig in origin_roots:
            parts = origin_relative_parts(s_root, orig)
            if parts:
                s_parts = _norm_parts(parts)
                if s_parts not in nested_subroots:
                    nested_subroots.append(s_parts)

    def _snapshot_rel_in_scope(rel: str) -> bool:
        cand = PurePosixPath(rel.replace("\\", "/"))
        if not rel or cand.is_absolute() or ".." in cand.parts or is_reserved_memory(cand.as_posix()):
            return False
        c_parts = _norm_parts(cand.parts)
        return not any(
            c_parts == s_parts or (len(c_parts) > len(s_parts) and c_parts[: len(s_parts)] == s_parts)
            for s_parts in nested_subroots
        )

    def _snapshot_record_in_scope(rec: dict[str, Any]) -> bool:
        raw_meta = rec.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        for field in ("root", "worktree", "worktree_root"):
            val = meta.get(field)
            if val is not None and not _matches_origin_root(val, origin_roots):
                return False
        return True

    scoped_records = [rec for rec in payload.get("records", []) if isinstance(rec, dict) and _snapshot_record_in_scope(rec)]
    plan = _plan_records_healing(
        scoped_records,
        sources_by_id,
        canon_root,
        origin_roots=origin_roots,
        snapshot_id=snapshot_id,
        target_commit=target_commit,
        rel_in_scope=_snapshot_rel_in_scope,
    )
    hold_moves_the_index_lacks(plan)
    return plan


def heal_project_quotes(
    store,
    project_id: str,
    worktree: str | Path | None = None,
    *,
    target_commit: str = "HEAD",
    dry_run: bool = False,
    expected_versions: dict[str, int] | None = None,
    expected_snapshot_id: str | None = None,
    record_ids: list[str] | tuple[str, ...] | None = None,
    actor: str = "self_healing_engine",
    authorize: Any = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Run quote self-healing on a project's stored records against `target_commit`.

    Phase 1 & 2 (Git diff + tree-sitter AST + SHA-256 verification) execute outside
    the database writer lock; Phase 3 commits atomically under optimistic concurrency CAS.
    """
    from cairnmind.memory.memory import MemoryManager
    from cairnmind.memory.memory_paths import (
        bound_metadata,
        imported_source_ids,
        is_reserved_below,
        is_reserved_memory,
        memory_bindings,
        nested_reserved,
        record_is_imported,
    )

    project, root = MemoryManager(store)._scope(project_id, worktree)
    canon_root = canonical_disk_path(root)
    pid = project["id"]
    if expected_versions is not None and (
        not isinstance(expected_versions, dict)
        or any(not isinstance(k, str) or type(v) is not int or v < 1 for k, v in expected_versions.items())
    ):
        raise ValueError("expected_versions must map record IDs to positive integer versions")

    if not dry_run:
        # The store's version of every file is the one on disk before a quote is moved onto it: healing writes no
        # source over another one.
        from cairnmind.scip.ingest import index_project
        index_project(store, pid)

    imported_ids = imported_source_ids(store, pid)
    bindings = memory_bindings(store, pid) if imported_ids else []
    registered_roots = {
        canonical_disk_path(row["path"])
        for row in db_find(store, "project_roots", {"project_id": pid}, columns=("path",))
        if isinstance(row.get("path"), str) and row["path"]
    } | {canon_root}
    nested = nested_reserved(store, canon_root)
    record_id_set = set(record_ids) if record_ids is not None else None

    def _record_in_scope(rec: dict[str, Any]) -> bool:
        if record_id_set is not None and rec["id"] not in record_id_set:
            return False
        raw_rmeta = rec.get("metadata")
        rmeta = raw_rmeta if isinstance(raw_rmeta, dict) else {}
        if bindings and record_is_imported(rec, imported_ids):
            rmeta = bound_metadata(store, pid, rmeta, bindings=bindings)
        for field in ("root", "worktree", "worktree_root"):
            val = rmeta.get(field)
            if val is not None and (
                not isinstance(val, str)
                or not val
                or has_control_chars(val)
                or not Path(val).is_absolute()
                or not same_path(val, canon_root)
            ):
                return False
        return True

    records = [r for r in store.list_records(pid) if _record_in_scope(r)]
    source_ids = sorted({
        sid for r in records for sid in (
            *(r.get("source_ids") or []),
            ((r.get("metadata") or {}).get("quote_ref") or {}).get("source_id"),
            ((r.get("metadata") or {}).get("quote_ref") or {}).get("original_source_id"),
        )
        if isinstance(sid, str)
    })
    sources_by_id: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(source_ids), 500):
        for row in db_find(
            store,
            "sources",
            [eq("project_id", pid), is_in("id", source_ids[offset:offset + 500])],
        ):
            cleaned = clean_row(row)
            sources_by_id[cleaned["id"]] = cleaned

    local_origin_candidates: list[str] = [
        str(canon_root),
        *([str(project["root"])]
          if isinstance(project.get("root"), str) and project["root"] and same_path(project["root"], canon_root)
          else []),
    ]
    local_origin_roots: list[str] = list(dict.fromkeys(local_origin_candidates))
    bound_origin_roots: list[str] = list(
        dict.fromkeys([
            *local_origin_roots,
            *[str(origin) for origin, local in bindings if same_path(local, canon_root)],
        ])
    )

    def _rel_in_scope(rel: str) -> bool:
        cand = PurePosixPath(rel.replace("\\", "/"))
        if not rel or cand.is_absolute() or ".." in cand.parts or is_reserved_memory(cand.as_posix()):
            return False
        if is_reserved_below(cand.as_posix(), nested, root=canon_root):
            return False
        owned = resolve_under_roots(canon_root / cand, registered_roots)
        return owned is not None and same_path(owned[0], canon_root)

    def _source_rel_in_scope(source: dict[str, Any]) -> str | None:
        raw_s_meta = source.get("metadata")
        s_meta = raw_s_meta if isinstance(raw_s_meta, dict) else {}
        src_is_imp = bool(isinstance(source.get("id"), str) and source["id"] in imported_ids)
        raw_meta_path = s_meta.get("path")
        if raw_meta_path is not None and not isinstance(raw_meta_path, str):
            return None
        raw_uri = source.get("uri")
        if raw_uri is not None and not isinstance(raw_uri, str):
            return None
        if isinstance(raw_meta_path, str) and has_control_chars(raw_meta_path):
            return None
        if isinstance(raw_uri, str) and has_control_chars(raw_uri):
            return None

        raw_rel = s_meta.get("relative_path")
        if raw_rel is not None:
            if not isinstance(raw_rel, str) or has_control_chars(raw_rel):
                return None
            if raw_rel.strip() and ("://" in raw_rel or _is_os_absolute(raw_rel)):
                return None
        rel_clean = (
            PurePosixPath(raw_rel.strip().replace("\\", "/")).as_posix()
            if isinstance(raw_rel, str) and raw_rel.strip()
            else None
        )

        roots_for_src = bound_origin_roots if (src_is_imp and bindings) else local_origin_roots
        raw_root_meta = bound_metadata(
            store, pid, {"root": s_meta.get("root")}, bindings=bindings
        ).get("root") if (src_is_imp and bindings) else s_meta.get("root")
        if raw_root_meta is not None:
            if not isinstance(raw_root_meta, str) or has_control_chars(raw_root_meta):
                return None
            if raw_root_meta.strip() and (not Path(raw_root_meta).is_absolute() or not same_path(raw_root_meta, canon_root)):
                return None

        def _decode_val(raw: Any) -> str | None:
            if not isinstance(raw, str) or not raw.strip():
                return None
            stripped = raw.strip()
            if "://" in stripped:
                if has_control_chars(unquote(stripped)):
                    return None
                return normalize_file_uri_path(stripped)
            return stripped

        resolved_rels: list[str] = []
        has_abs = False
        for raw_val in (raw_meta_path, raw_uri):
            if not (isinstance(raw_val, str) and raw_val.strip()):
                continue
            cand = _decode_val(raw_val)
            if cand is None:
                return None
            eff = bound_metadata(store, pid, {"path": cand}, bindings=bindings).get("path") if (src_is_imp and bindings) else cand
            if isinstance(eff, str) and eff and _is_os_absolute(eff):
                has_abs = True
                if not Path(eff).is_absolute():
                    return None
                owned = resolve_under_roots(eff, registered_roots)
                if owned is None or not same_path(owned[0], canon_root):
                    return None
                rel_p = owned[1]
                if rel_p == "." or not _rel_in_scope(rel_p):
                    return None
                resolved_rels.append(rel_p)
            else:
                rel_s = _relative_source_path(
                    {"uri": raw_val, "metadata": {"root": s_meta.get("root")}},
                    roots_for_src,
                )
                if rel_s is None or not _rel_in_scope(rel_s):
                    return None
                resolved_rels.append(rel_s)

        if resolved_rels:
            norm_rels = [unicodedata.normalize("NFC", rel) for rel in resolved_rels] if (sys.platform == "darwin" or src_is_imp) else resolved_rels
            if len(set(norm_rels)) != 1:
                return None
            chosen = unicodedata.normalize("NFC", resolved_rels[0]) if (sys.platform == "darwin" or src_is_imp) else resolved_rels[0]
            norm_clean = unicodedata.normalize("NFC", rel_clean) if (rel_clean is not None and (sys.platform == "darwin" or src_is_imp)) else rel_clean
            if norm_clean is not None and norm_clean != chosen:
                return None
            if not has_abs and not (isinstance(raw_root_meta, str) and raw_root_meta.strip()):
                if src_is_imp and bindings:
                    locals_ = {canonical_disk_path(local) for _, local in bindings}
                    if len(locals_) != 1 or not same_path(next(iter(locals_)), canon_root):
                        return None
                elif len(registered_roots) != 1:
                    return None
            return chosen

        if not (isinstance(raw_root_meta, str) and raw_root_meta.strip()):
            if src_is_imp and bindings:
                locals_ = {canonical_disk_path(local) for _, local in bindings}
                if len(locals_) != 1 or not same_path(next(iter(locals_)), canon_root):
                    return None
            elif len(registered_roots) != 1:
                return None
        rel = _relative_source_path(source, roots_for_src)
        if rel is None:
            return None
        if sys.platform == "darwin" or src_is_imp:
            rel = unicodedata.normalize("NFC", rel)
        return rel if _rel_in_scope(rel) else None

    tip = db_find_one(
        store,
        "memory_snapshots",
        {"project_id": pid},
        columns=("snapshot_id",),
        order_by=(desc("created_at"), desc("id")),
    )

    plan = _plan_records_healing(
        records,
        sources_by_id,
        canon_root,
        origin_roots=local_origin_roots,
        snapshot_id=tip["snapshot_id"] if tip else None,
        target_commit=target_commit,
        nested=nested,
        source_rel_resolver=_source_rel_in_scope,
        rel_in_scope=_rel_in_scope,
    )
    if dry_run:
        hold_moves_the_index_lacks(plan)
        return {"project_id": pid, "worktree": str(canon_root), "dry_run": True, **plan.preview()}

    # Validate explicit expected_versions and session ACK inside the write transaction (#801).
    if authorize is not None and hasattr(authorize, "refresh"):
        authorize.refresh()
    auth_code = getattr(authorize, "_code", None)
    if not (isinstance(auth_code, dict) and "error" in auth_code):
        from cairnmind.memory.quote_healing_apply import preflight_indexed_files

        preflight_indexed_files(plan)
    with store.transaction() as tx:
        if authorize is not None:
            authorize()
        from cairnmind.memory.sessions import session_write_mark

        _, mark = session_write_mark(store, pid, session_id)
        with store.write_origin(mark), store.session_write(session_id):
            if expected_versions:
                for rec_id, exp_ver in expected_versions.items():
                    current = db_find_one(
                        tx, "records", {"id": rec_id, "project_id": pid}, columns=("version",),
                    )
                    if not current or current["version"] != exp_ver:
                        raise QuoteCASConflict(
                            f"Optimistic concurrency CAS conflict for record {rec_id}: "
                            f"expected version {exp_ver}, found {current['version'] if current else 'missing'}."
                        )
            applied = apply_healing_plan(
                store, tx, pid, plan,
                expected_versions=expected_versions,
                expected_snapshot_id=expected_snapshot_id,
                actor=actor,
            )
    from cairnmind.scip.ingest import forget_index_signature
    forget_index_signature(store, pid)  # a source healing wrote is read again by the next indexing
    return {"project_id": pid, "worktree": str(root), "dry_run": False, **applied}


def heal_snapshot_package(
    snapshot_path: str | Path,
    root: str | Path,
    *,
    expected_snapshot_id: str | None = None,
    target_commit: str = "HEAD",
    dry_run: bool = False,
    actor: str = "snapshot_package_healer",
) -> dict[str, Any]:
    """Heal quote references directly in a portable snapshot package under manifest CAS.

    Rewrites snapshot record metadata (new `commit_sha`, `line_start`, `line_end`),
    appends immutable `record_revisions` + `heal://` audit sources, recomputes object
    hashes and `state_hash`, and replaces `manifest.json` atomically only if the manifest
    on disk still matches the expected snapshot bytes (optimistic concurrency CAS).
    """
    return heal_snapshot_package_impl(
        snapshot_path,
        root,
        plan_snapshot_fn=plan_snapshot_healing,
        expected_snapshot_id=expected_snapshot_id,
        target_commit=target_commit,
        dry_run=dry_run,
        actor=actor,
    )


def healing_audit_log(
    store,
    project_id: str,
    *,
    record_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return immutable quote self-healing audit log entries, newest first."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Audit log limit must be between 1 and 1000")
    project = store.resolve_project(project_id)
    pid = project["id"]
    where = [
        eq("project_id", pid),
        eq("kind", "manual"),
        eq("metadata.healing_audit", True),
    ]
    if record_id:
        where.append(eq("metadata.record_id", record_id))
    rows = db_find(
        store,
        "sources",
        where,
        columns=("id", "uri", "kind", "content", "metadata", "created_at"),
        order_by=(desc("created_at"), desc("id")),
        limit=limit,
    )
    entries: list[dict[str, Any]] = []
    for row in rows:
        cleaned = clean_row(row)
        if not is_healing_audit_source(cleaned):
            continue
        try:
            doc = json.loads(cleaned["content"])
        except (TypeError, ValueError):
            continue
        if isinstance(doc, dict):
            entries.append({"audit_source_id": cleaned["id"], "uri": cleaned["uri"], **doc})
    return entries
