"""Deterministic evidence anchoring for unarchived external MCP writes (#624)."""
from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cairnmind.pal.path_spelling import canonical_disk_path, path_within, same_path
from cairnmind.pal.private_files import is_link, open_no_follow
from cairnmind.scip.ingest_walk import MAX_FILE_BYTES
from cairnmind.storage.storage_query import db_find, db_find_one
from cairnmind.storage.store_validation import (
    ORIGIN_EVIDENCE_ANCHORED,
    ORIGIN_EVIDENCE_DEGRADED,
    degraded_origin,
    is_synthetic_external_wrapper,
)

_REPO_SOURCE_KINDS = frozenset({"code", "document", "file"})


def _source_meta(source: Mapping[str, Any]) -> dict[str, Any]:
    raw = source.get("metadata")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _live_indexed_file_fresh(tx: Any, project_id: str, source: Mapping[str, Any]) -> bool:
    """Return True only when an indexed repository file source matches the live file on disk."""
    if source.get("project_id") != project_id or source.get("is_current") is not True:
        return False
    if source.get("kind") not in _REPO_SOURCE_KINDS:
        return False
    meta = _source_meta(source)
    if degraded_origin(meta):
        return False
    if source.get("origin") == "portable_import" or meta.get("origin") == "portable_import":
        return False
    if meta.get("snapshot") != "working_tree":
        return False
    raw_path = meta.get("path")
    raw_root = meta.get("root")
    if (
        not isinstance(raw_path, str)
        or not raw_path.strip()
        or "\x00" in raw_path
        or not isinstance(raw_root, str)
        or not raw_root.strip()
        or "\x00" in raw_root
    ):
        return False
    roots = [
        row["path"]
        for row in db_find(tx, "project_roots", {"project_id": project_id}, columns=("path",))
        if isinstance(row.get("path"), str) and row["path"].strip()
    ]
    matched_root = next((r for r in roots if same_path(r, raw_root)), None)
    if matched_root is None:
        return False
    file_path = Path(raw_path)
    root_path = Path(matched_root)
    if not file_path.is_absolute() or not root_path.is_absolute():
        return False
    try:
        real_root = root_path.resolve()
        real_file = file_path.resolve()
        if not path_within(real_file, real_root):
            return False
        if not path_within(canonical_disk_path(file_path), canonical_disk_path(root_path)):
            return False
        if is_link(file_path) or not file_path.is_file():
            return False
        if file_path.stat().st_size > MAX_FILE_BYTES:
            return False
        with os.fdopen(open_no_follow(file_path, os.O_RDONLY, private_on_create=False), "rb") as handle:
            raw_bytes = handle.read(MAX_FILE_BYTES + 1)
    except (OSError, ValueError, RuntimeError):
        return False
    if len(raw_bytes) > MAX_FILE_BYTES or b"\x00" in raw_bytes:
        return False
    try:
        live_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return hashlib.sha256(live_text.encode("utf-8")).hexdigest() == source.get("sha256")


def _quote_matches_source(raw_quote: Any, source: Mapping[str, Any]) -> bool:
    """Deterministically verify that ``raw_quote`` matches ``source`` via ``locate_quote``."""
    if not isinstance(raw_quote, str) or not raw_quote.strip():
        return False
    from cairnmind.agents.agent_tools_query import MIN_QUOTE_CHARS
    from cairnmind.agents.citation_match import locate_quote, quote_weight
    from cairnmind.agents.extraction_input import source_text

    text = source_text(dict(source))
    minimum = min(MIN_QUOTE_CHARS, quote_weight(text))
    if minimum <= 0 or quote_weight(raw_quote) < minimum:
        return False
    return locate_quote(raw_quote, text, minimum=minimum) is not None


def _verified_check_run(
    run: Mapping[str, Any] | None,
    project_id: str,
    *,
    task_id: str | None = None,
    definition_hash: str | None = None,
    source_id: str | None = None,
    live_state: Mapping[str, Any] | None = None,
    tx: Any = None,
    bound_tasks: Mapping[str, Mapping[str, Any]] | None = None,
) -> bool:
    """Return True when ``run`` is a passed ``local_runner`` check run with matching fresh fingerprints."""
    if not run or run.get("project_id") != project_id:
        return False
    if run.get("origin") != "local_runner" or run.get("outcome") != "completed":
        return False
    if type(run.get("returncode")) is not int or run.get("returncode") != 0 or run.get("passed") is not True:
        return False
    if task_id is not None and run.get("task_id") != task_id:
        return False
    if definition_hash is not None and run.get("task_definition_hash") != definition_hash:
        return False
    if task_id is None and definition_hash is None:
        run_tid = run.get("task_id")
        if not isinstance(run_tid, str) or not run_tid:
            return False
        bound_task = bound_tasks.get(run_tid) if bound_tasks is not None else (
            db_find_one(tx, "records", {"id": run_tid, "project_id": project_id}) if tx is not None else None
        )
        if not bound_task or bound_task.get("status") == "superseded":
            return False
        from cairnmind.memory.verification import task_definition_hash

        if task_definition_hash(dict(bound_task)) != run.get("task_definition_hash"):
            return False
    if source_id is not None:
        run_sources = run.get("source_ids")
        if not isinstance(run_sources, Mapping) or source_id not in run_sources.values():
            return False
    before = run.get("code_before")
    after = run.get("code_after")
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        return False
    if before.get("status") != "fresh" or after.get("status") != "fresh":
        return False
    before_fp, after_fp = before.get("fingerprint"), after.get("fingerprint")
    if not isinstance(before_fp, str) or not before_fp or before_fp != after_fp:
        return False

    from cairnmind.memory.verification import _COMPLETION_PREFLIGHT

    state_ctx = live_state if live_state is not None else _COMPLETION_PREFLIGHT.get()
    if (
        not isinstance(state_ctx, Mapping)
        or state_ctx.get("project_id") != project_id
        or state_ctx.get("profiles_error") is not None
    ):
        return False
    ctx_root = state_ctx.get("root")
    run_wt = run.get("worktree")
    if not isinstance(ctx_root, str) or not isinstance(run_wt, str) or not same_path(run_wt, ctx_root):
        return False
    raw_profiles = state_ctx.get("profiles")
    profiles = raw_profiles if isinstance(raw_profiles, Mapping) else {}
    raw_after = state_ctx.get("after_profiles")
    after_profiles = raw_after if isinstance(raw_after, Mapping) else profiles
    profile_id = run.get("profile_id")
    if not isinstance(profile_id, str) or profile_id not in profiles:
        return False
    after_entry = after_profiles.get(profile_id)
    if not isinstance(after_entry, Mapping) or after_entry.get("hash") != run.get("profile_hash"):
        return False
    cap = (state_ctx.get("captures") or {}).get(profile_id)
    return isinstance(cap, Mapping) and cap.get("status") == "fresh" and cap.get("fingerprint") == after_fp


def external_evidence_anchored(
    store: Any,
    tx: Any,
    project_id: str,
    *,
    record_id: str,
    kind: str,
    content: str,
    key: str,
    sources: list[str],
    source_rows: Mapping[str, Mapping[str, Any]],
    metadata: Mapping[str, Any],
) -> bool:
    """Return True if an external MCP write is anchored in live indexed repo sources or verified check runs."""
    del store  # reserved for future extensions; all reads stay inside tx
    for sid in sources:
        src = source_rows.get(sid)
        if src is not None and degraded_origin(_source_meta(src)) and not is_synthetic_external_wrapper(src):
            return False

    quote = metadata.get("evidence")
    for sid in sources:
        src = source_rows.get(sid)
        if not src or src.get("project_id") != project_id:
            continue
        if _live_indexed_file_fresh(tx, project_id, src) and _quote_matches_source(quote, src):
            return True

    def_hash: str | None = None
    if kind == "task":
        from cairnmind.memory.verification import task_definition_hash

        def_hash = task_definition_hash({"content": content, "key": key, "metadata": metadata})
        run_ids = metadata.get("check_run_ids")
        if isinstance(run_ids, list) and any(isinstance(rid, str) and rid for rid in run_ids):
            for rid in run_ids:
                if not isinstance(rid, str) or not rid:
                    continue
                run = db_find_one(tx, "check_runs", {"id": rid, "project_id": project_id})
                if _verified_check_run(run, project_id, task_id=record_id, definition_hash=def_hash):
                    return True

    for sid in sources:
        src = source_rows.get(sid)
        if not src or src.get("project_id") != project_id or src.get("kind") != "check_output":
            continue
        src_meta = _source_meta(src)
        if degraded_origin(src_meta):
            continue
        run_id = src_meta.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            continue
        if not str(src.get("uri", "")).startswith(f"check://{run_id}/"):
            continue
        run = db_find_one(tx, "check_runs", {"id": run_id, "project_id": project_id})
        if not _verified_check_run(run, project_id, source_id=sid, tx=tx):
            continue
        if def_hash is not None and run is not None and run.get("task_id") == record_id and run.get("task_definition_hash") != def_hash:
            continue
        if _quote_matches_source(quote, src):
            return True

    return False


def resolve_external_origin(
    store: Any,
    tx: Any,
    project_id: str,
    base_origin: Mapping[str, str] | None,
    *,
    record_id: str,
    kind: str,
    content: str,
    key: str,
    sources: list[str],
    source_rows: Mapping[str, Mapping[str, Any]],
    metadata: Mapping[str, Any],
) -> dict[str, str] | None:
    """Resolve final ``origin_*`` mark for a record write.

    External MCP writes (``origin_client == "external"``, ``origin_history == "unarchived"``)
    keep ``origin_history: "unarchived"`` and promote ``origin_evidence`` to ``"anchored"``
    only when deterministically verified against live repository sources or ``check_runs``.
    Third-party tool contamination (``mcp:*``) and ``checkpoint`` records stay ``"degraded"``.
    """
    if not base_origin:
        return None
    resolved = dict(base_origin)
    if (
        resolved.get("origin_client") != "external"
        or resolved.get("origin_history") != "unarchived"
        or kind == "checkpoint"
    ):
        return resolved
    anchored = external_evidence_anchored(
        store,
        tx,
        project_id,
        record_id=record_id,
        kind=kind,
        content=content,
        key=key,
        sources=sources,
        source_rows=source_rows,
        metadata=metadata,
    )
    resolved["origin_evidence"] = ORIGIN_EVIDENCE_ANCHORED if anchored else ORIGIN_EVIDENCE_DEGRADED
    return resolved
