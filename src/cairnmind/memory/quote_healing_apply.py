"""Phase 1+2 planning and Phase 3 CAS application for quote self-healing (store and snapshot packages)."""
from __future__ import annotations

import hashlib
import os
import sys
import unicodedata
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from cairnmind.memory.memory_paths import (
    has_control_chars,
    is_reserved_memory,
    normalize_file_uri_path,
    origin_relative_parts,
)
from cairnmind.memory.quote_healing_git import (
    _FILE_KINDS,
    HEAL_AUDIT_ORIGIN,
    HEAL_AUDIT_PREFIX,
    DiffHunk,
    HealingPlan,
    HealOutcome,
    PlannedHealAction,
    QuoteCASConflict,
    commit_exists,
    git_diff_hunks,
    git_read_file,
    normalize_newlines,
    read_worktree_file,
    resolve_commit,
    scan_git_changes,
    sha256_quote,
)
from cairnmind.memory.quote_healing_locate import (
    _find_exact_occurrences,
    _validated_line_bounds,
    locate_and_validate_quote,
)
from cairnmind.pal.path_spelling import canonical_disk_path, relative_on_disk, same_path
from cairnmind.pal.private_files import is_link
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.storage.sql import json_text, utc_now
from cairnmind.storage.storage_query import db_find_one, desc

MAX_HEALED_FILE_CHUNKS = 90  # chunks and their jobs stay far below the events one transaction may carry


def _rel_lexists_within_root(root: Path, rel: str) -> bool:
    """True when `rel` exists under `root` without traversing past any intermediate symlink."""
    cur = root
    parts = Path(rel).parts
    for idx, part in enumerate(parts):
        cur = cur / part
        if not os.path.lexists(cur):
            return False
        if idx + 1 < len(parts) and is_link(cur):
            return True
    return True


def _matches_origin_root(candidate_root: Any, origin_roots: list[str]) -> bool:
    """True when `candidate_root` canonically matches one of `origin_roots`."""
    if not isinstance(candidate_root, str) or not candidate_root.strip():
        return False
    for orig in origin_roots:
        if not isinstance(orig, str) or not orig.strip():
            continue
        if origin_relative_parts(candidate_root, orig) == ():
            return True
        cand_p, orig_p = Path(candidate_root), Path(orig)
        if cand_p.is_absolute() and orig_p.is_absolute() and same_path(cand_p, orig_p):
            return True
    return False


def _is_os_absolute(path: str) -> bool:
    win = PureWindowsPath(path)
    return (
        Path(path).is_absolute()
        or PurePosixPath(path).is_absolute()
        or win.is_absolute()
        or bool(win.drive)
        or bool(win.root)
    )


def _clean_rel_posix(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    if has_control_chars(raw) or "://" in raw or _is_os_absolute(raw):
        return None
    candidate = PurePosixPath(raw.strip().replace("\\", "/"))
    if (
        candidate.is_absolute()
        or not candidate.parts
        or candidate.as_posix() == "."
        or ".." in candidate.parts
        or is_reserved_memory(candidate.as_posix())
    ):
        return None
    return candidate.as_posix()


def _decode_path_or_file_uri(raw: str) -> str | None:
    stripped = raw.strip()
    if "://" in stripped:
        if has_control_chars(unquote(stripped)):
            return None
        return normalize_file_uri_path(stripped)
    return stripped


def _resolve_origin_rel(raw: str, origin_roots: list[str]) -> str | None:
    decoded = _decode_path_or_file_uri(raw)
    if decoded is None:
        return None
    if _is_os_absolute(decoded):
        for base in origin_roots:
            if not isinstance(base, str) or not base.strip():
                continue
            rel_parts = origin_relative_parts(decoded, base)
            if rel_parts:
                cleaned = _clean_rel_posix(PurePosixPath(*rel_parts).as_posix())
                if cleaned is not None:
                    return cleaned
        return None
    return _clean_rel_posix(decoded)


def _relative_source_path(source: dict[str, Any], origin_roots: list[str]) -> str | None:
    """Resolve a file source's project-relative POSIX path without touching foreign host symlinks."""
    raw_meta = source.get("metadata")
    metadata = raw_meta if isinstance(raw_meta, dict) else {}
    src_root = metadata.get("root")
    if src_root is not None:
        if not isinstance(src_root, str) or has_control_chars(src_root):
            return None
        if src_root.strip() and not _matches_origin_root(src_root, origin_roots):
            return None
    meta_path = metadata.get("path")
    if meta_path is not None and not isinstance(meta_path, str):
        return None
    raw_uri = source.get("uri")
    if raw_uri is not None and not isinstance(raw_uri, str):
        return None
    if isinstance(meta_path, str) and has_control_chars(meta_path):
        return None
    if isinstance(raw_uri, str) and has_control_chars(raw_uri):
        return None

    raw_rel = metadata.get("relative_path")
    if raw_rel is not None and not isinstance(raw_rel, str):
        return None
    cleaned_rel: str | None = None
    if isinstance(raw_rel, str) and raw_rel.strip():
        cleaned_rel = _clean_rel_posix(raw_rel)
        if cleaned_rel is None:
            return None

    rel_meta = _resolve_origin_rel(meta_path, origin_roots) if isinstance(meta_path, str) and meta_path.strip() else None
    if isinstance(meta_path, str) and meta_path.strip() and rel_meta is None:
        return None
    rel_uri = _resolve_origin_rel(raw_uri, origin_roots) if isinstance(raw_uri, str) and raw_uri.strip() else None
    if isinstance(raw_uri, str) and raw_uri.strip() and rel_uri is None:
        return None
    if rel_meta is not None and sys.platform == "darwin":
        rel_meta = unicodedata.normalize("NFC", rel_meta)
    if rel_uri is not None and sys.platform == "darwin":
        rel_uri = unicodedata.normalize("NFC", rel_uri)
    if rel_meta is not None and rel_uri is not None and rel_meta != rel_uri:
        return None

    resolved = rel_meta if rel_meta is not None else rel_uri
    if resolved is not None:
        norm_clean = (
            unicodedata.normalize("NFC", cleaned_rel)
            if (cleaned_rel is not None and sys.platform == "darwin")
            else cleaned_rel
        )
        if norm_clean is not None and norm_clean != resolved:
            return None
        return unicodedata.normalize("NFC", resolved) if sys.platform == "darwin" else resolved
    if cleaned_rel is not None and sys.platform == "darwin":
        return unicodedata.normalize("NFC", cleaned_rel)
    return cleaned_rel


def _select_quote_source(
    record: dict[str, Any],
    sources_by_id: dict[str, dict[str, Any]],
    origin_roots: list[str],
    *,
    source_rel_resolver: Callable[[dict[str, Any]], str | None] | None = None,
    rel_in_scope: Callable[[str], bool] | None = None,
) -> tuple[dict[str, Any], str, str, int | None, int | None, str | None] | None:
    """Return `(source, relative_path, quote_text, old_start, old_end, old_commit)` for a record, or None."""
    if record.get("status") == "superseded":
        return None
    raw_meta = record.get("metadata")
    metadata = raw_meta if isinstance(raw_meta, dict) else {}
    quote = metadata.get("evidence")
    if not isinstance(quote, str) or not quote.strip():
        return None
    norm_quote = normalize_newlines(quote)
    resolve_rel = (
        source_rel_resolver
        if source_rel_resolver is not None
        else (lambda src: _relative_source_path(src, origin_roots))
    )

    # If the record already carries a quote_ref, prefer that pinned source and line coordinates.
    existing_ref = metadata.get("quote_ref")
    if isinstance(existing_ref, dict):
        src_id = existing_ref.get("source_id")
        if isinstance(src_id, str) and src_id in sources_by_id:
            source = sources_by_id[src_id]
            if source.get("kind") in _FILE_KINDS:
                src_rel = resolve_rel(source)
                if src_rel is None:
                    return None
                ref_path = existing_ref.get("path")
                rel = ref_path if isinstance(ref_path, str) and ref_path == src_rel else src_rel
                if rel_in_scope is not None and not rel_in_scope(rel):
                    return None
                if isinstance(rel, str) and rel:
                    raw_s_meta = source.get("metadata")
                    s_meta = raw_s_meta if isinstance(raw_s_meta, dict) else {}
                    old_commit = existing_ref.get("commit_sha") or s_meta.get("git_commit")
                    body_lines = normalize_newlines(str(source.get("content") or "")).split("\n")
                    ref_start, ref_end = _validated_line_bounds(
                        body_lines, norm_quote, existing_ref.get("line_start"), existing_ref.get("line_end")
                    )
                    return (
                        source, rel, norm_quote,
                        ref_start,
                        ref_end,
                        old_commit if isinstance(old_commit, str) else None,
                    )

    # Otherwise derive from the cited file source that literally contains the quote.
    pinned_lines = metadata.get("evidence_lines")
    if (isinstance(pinned_lines, list) and len(pinned_lines) == 2
            and all(type(x) is int and x >= 1 for x in pinned_lines)
            and pinned_lines[0] <= pinned_lines[1]):
        pinned_start: int | None = pinned_lines[0]
        pinned_end: int | None = pinned_lines[1]
    else:
        pinned_start, pinned_end = None, None

    for source_id in dict.fromkeys(record.get("source_ids") or []):
        source = sources_by_id.get(source_id)
        if not isinstance(source, dict) or source.get("kind") not in _FILE_KINDS:
            continue
        rel = resolve_rel(source)
        if not rel or (rel_in_scope is not None and not rel_in_scope(rel)):
            continue
        body = normalize_newlines(str(source.get("content") or ""))
        if norm_quote not in body:
            continue
        src_start, src_end = _validated_line_bounds(body.split("\n"), norm_quote, pinned_start, pinned_end)
        raw_s_meta = source.get("metadata")
        s_meta = raw_s_meta if isinstance(raw_s_meta, dict) else {}
        old_commit = s_meta.get("git_commit")
        return (source, rel, norm_quote, src_start, src_end, old_commit if isinstance(old_commit, str) else None)
    return None


def _restored_match_outcome(
    *,
    new_content: str,
    quote_text: str,
    old_start: int | None,
    old_end: int | None,
    old_path: str,
    new_path: str,
    old_commit: str | None,
    target_sha: str,
) -> HealOutcome | None:
    """Build a healed outcome directly when disk matches the cited source after a prior failure."""
    norm_new = normalize_newlines(new_content)
    norm_quote = normalize_newlines(quote_text)
    quote_sha = sha256_quote(norm_quote)
    new_lines = norm_new.split("\n")
    resolved_start, resolved_end = _validated_line_bounds(new_lines, norm_quote, old_start, old_end)
    if resolved_start is None or resolved_end is None:
        hits = _find_exact_occurrences(norm_new, norm_quote, full_lines=False)
        if len(hits) == 1:
            resolved_start, resolved_end, _ = hits[0]
    if resolved_start is None or resolved_end is None:
        return None
    return HealOutcome(
        status="healed",
        ref_status="valid",
        stale_ref=False,
        validation_status="passed",
        requires_intervention=False,
        old_path=old_path,
        new_path=new_path,
        old_commit_sha=old_commit,
        new_commit_sha=target_sha,
        old_line_start=resolved_start,
        old_line_end=resolved_end,
        new_line_start=resolved_start,
        new_line_end=resolved_end,
        quote_sha256=quote_sha,
        candidate_sha256=quote_sha,
        strategy="restored_match",
        reason="Working-tree file matches cited quote; cleared prior stale marker.",
    )


def _plan_records_healing(
    records: list[dict[str, Any]],
    sources_by_id: dict[str, dict[str, Any]],
    root: Path,
    *,
    origin_roots: list[str],
    snapshot_id: str | None = None,
    target_commit: str = "HEAD",
    nested: tuple[Path, ...] = (),
    source_rel_resolver: Callable[[dict[str, Any]], str | None] | None = None,
    rel_in_scope: Callable[[str], bool] | None = None,
) -> HealingPlan:
    """Compute Phase 1 + Phase 2 healing plan for records against Git `target_commit` in `root`."""
    resolved_root = canonical_disk_path(root)
    target_sha = resolve_commit(resolved_root, target_commit)
    if target_sha is None:
        return HealingPlan(
            root=resolved_root,
            target_commit_sha=None,
            snapshot_id=snapshot_id,
            actions=[],
            unchanged=[],
            skipped_reason="not_a_git_repository",
        )

    diff_cache: dict[str, dict[str, dict[str, Any]]] = {}
    blob_cache: dict[tuple[str, str], str | None] = {}
    hunk_cache: dict[tuple[str, str, str | None], list[DiffHunk]] = {}
    actions: list[PlannedHealAction] = []
    unchanged: list[str] = []

    def changes_since(old_sha: str) -> dict[str, dict[str, Any]]:
        if old_sha not in diff_cache:
            diff_cache[old_sha] = scan_git_changes(resolved_root, old_sha, target_sha, nested)
        return diff_cache[old_sha]

    def read_blob(commit: str, rel_path: str) -> str | None:
        key = (commit, rel_path)
        if key not in blob_cache:
            blob_cache[key] = git_read_file(resolved_root, commit, rel_path)
        return blob_cache[key]

    def read_hunks(old_sha: str, old_path: str, new_path: str | None) -> list[DiffHunk]:
        key = (old_sha, old_path, new_path)
        if key not in hunk_cache:
            hunk_cache[key] = git_diff_hunks(resolved_root, old_sha, target_sha, old_path, new_path)
        return hunk_cache[key]

    from cairnmind.scip.ignore_rules import IgnoreMatcher, is_unicode_insensitive
    from cairnmind.scip.ingest_walk import is_excluded_rel_path

    norm_nfc = is_unicode_insensitive(resolved_root)
    ignore_matcher = IgnoreMatcher(resolved_root)

    for record in sorted(records, key=lambda r: str(r.get("id", ""))):
        selected = _select_quote_source(
            record,
            sources_by_id,
            origin_roots,
            source_rel_resolver=source_rel_resolver,
            rel_in_scope=rel_in_scope,
        )
        if selected is None:
            continue
        source, old_path, quote_text, old_start, old_end, old_commit = selected
        old_content = str(source.get("content") or "")
        old_norm = normalize_newlines(old_content)
        old_sha256 = hashlib.sha256(old_content.encode("utf-8")).hexdigest()

        # Check Git diff between old_commit and target_sha when old_commit is reachable.
        new_path: str | None = old_path
        git_old_path = old_path
        git_new_path: str | None = old_path
        hunks: list[DiffHunk] | None = None
        entry: dict[str, Any] | None = None
        if old_commit and commit_exists(resolved_root, old_commit) and old_commit != target_sha:
            changed = changes_since(old_commit)
            entry = changed.get(old_path)
            if entry is None and norm_nfc:
                nfc_old = unicodedata.normalize("NFC", old_path)
                for changed_key, changed_val in changed.items():
                    if unicodedata.normalize("NFC", changed_key) == nfc_old:
                        git_old_path = changed_key
                        entry = changed_val
                        break
            if entry is not None:
                git_new_path = entry.get("new_path")
                new_path = (
                    unicodedata.normalize("NFC", git_new_path)
                    if (norm_nfc and isinstance(git_new_path, str))
                    else git_new_path
                )
        if new_path is not None:
            excluded = is_excluded_rel_path(resolved_root, new_path, ignore_matcher=ignore_matcher, check_ignore=True)
            if (rel_in_scope is not None and not rel_in_scope(new_path)) or (excluded and new_path != old_path):
                actions.append(PlannedHealAction(
                    record_id=record["id"],
                    expected_version=record["version"],
                    old_source_id=source["id"],
                    new_file_content=None,
                    new_file_kind=source.get("kind") or "code",
                    outcome=HealOutcome(
                        status="stale_ref",
                        ref_status="stale_ref",
                        stale_ref=True,
                        validation_status="needs_person",
                        requires_intervention=True,
                        old_path=old_path,
                        new_path=None,
                        old_commit_sha=old_commit,
                        new_commit_sha=target_sha,
                        old_line_start=old_start,
                        old_line_end=old_end,
                        new_line_start=None,
                        new_line_end=None,
                        quote_sha256=hashlib.sha256(quote_text.encode("utf-8")).hexdigest(),
                        strategy="moved_outside_worktree_scope",
                        reason=(
                            "Cited file moved outside this worktree root scope "
                            "(into another registered root or excluded path); review manually."
                        ),
                    ),
                ))
                continue
            if excluded:
                if _rel_lexists_within_root(resolved_root, new_path):
                    actions.append(PlannedHealAction(
                        record_id=record["id"],
                        expected_version=record["version"],
                        old_source_id=source["id"],
                        new_file_content=None,
                        new_file_kind=source.get("kind") or "code",
                        outcome=HealOutcome(
                            status="stale_ref",
                            ref_status="stale_ref",
                            stale_ref=True,
                            validation_status="needs_person",
                            requires_intervention=True,
                            old_path=old_path,
                            new_path=old_path,
                            old_commit_sha=old_commit,
                            new_commit_sha=target_sha,
                            old_line_start=old_start,
                            old_line_end=old_end,
                            new_line_start=None,
                            new_line_end=None,
                            quote_sha256=hashlib.sha256(quote_text.encode("utf-8")).hexdigest(),
                            candidate_sha256=None,
                            candidate_lines=(),
                            strategy="store_differs_from_disk",
                            reason=(
                                "The index holds no current version of the file as it is on disk "
                                "(it is left out of the index, or the index is behind); "
                                "index the project and heal again."
                            ),
                        ),
                    ))
                    continue
            elif entry is not None and old_commit:
                # Use Git unified diff hunks when the archived source matches old_commit's blob.
                committed_old = read_blob(old_commit, git_old_path)
                if committed_old is not None and normalize_newlines(committed_old) == old_norm:
                    hunks = read_hunks(old_commit, git_old_path, git_new_path)
        # The file as it is on disk, never the committed text: an evidence state is a statement about the file.
        new_content = read_worktree_file(resolved_root, new_path, ignore_matcher=ignore_matcher) if new_path is not None else None
        if hunks is not None and git_new_path is not None:
            committed_new = read_blob(target_sha, git_new_path)
            if (
                new_content is None
                or committed_new is None
                or normalize_newlines(new_content) != normalize_newlines(committed_new)
            ):
                hunks = None  # the diff between commits does not describe an edited file

        existing_ref = (record.get("metadata") or {}).get("quote_ref")
        existing_status = existing_ref.get("status") if isinstance(existing_ref, dict) else None

        # If target file has identical content to the cited archived source, nothing drifted
        # (unless a prior failed heal marker needs to be cleared now that disk matches again).
        if new_content is not None and new_path == old_path:
            new_sha256 = hashlib.sha256(new_content.encode("utf-8")).hexdigest()
            if new_sha256 == old_sha256 or normalize_newlines(new_content) == old_norm:
                if existing_status in (None, "healed", "unchanged"):
                    unchanged.append(record["id"])
                    continue
                restored = _restored_match_outcome(
                    new_content=new_content,
                    quote_text=quote_text,
                    old_start=old_start,
                    old_end=old_end,
                    old_path=old_path,
                    new_path=old_path,
                    old_commit=old_commit,
                    target_sha=target_sha,
                )
                if restored is not None:
                    actions.append(PlannedHealAction(
                        record_id=record["id"],
                        expected_version=record["version"],
                        old_source_id=source["id"],
                        new_file_content=new_content,
                        new_file_kind=source.get("kind") or "code",
                        outcome=restored,
                    ))
                    continue

        outcome = locate_and_validate_quote(
            old_content=old_content,
            new_content=new_content,
            quote_text=quote_text,
            old_line_start=old_start,
            old_line_end=old_end,
            old_path=old_path,
            new_path=new_path,
            old_commit_sha=old_commit,
            new_commit_sha=target_sha,
            diff_hunks=hunks,
            trust_alignment=hunks is not None,
        )
        if outcome.status == "unchanged":
            if existing_status not in (None, "healed", "unchanged"):
                outcome = replace(
                    outcome,
                    status="healed",
                    ref_status="valid",
                    stale_ref=False,
                    validation_status="passed",
                    requires_intervention=False,
                    strategy="restored_match",
                    reason="Working-tree file matches cited quote; cleared prior stale marker.",
                )
            else:
                unchanged.append(record["id"])
                continue
        actions.append(PlannedHealAction(
            record_id=record["id"],
            expected_version=record["version"],
            old_source_id=source["id"],
            new_file_content=new_content,
            new_file_kind=source.get("kind") or "code",
            outcome=outcome,
        ))

    return HealingPlan(
        root=resolved_root,
        target_commit_sha=target_sha,
        snapshot_id=snapshot_id,
        actions=actions,
        unchanged=unchanged,
    )


def _build_audit_doc(
    *,
    outcome: HealOutcome,
    record_id: str,
    project_id: str,
    snapshot_id: str | None,
    old_source_id: str,
    new_source_id: str | None,
    old_version: int,
    new_version: int,
    actor: str,
    now: str,
) -> dict[str, Any]:
    return {
        "action": "quote_self_heal",
        "outcome": outcome.status,
        "ref_status": outcome.ref_status,
        "stale_ref": outcome.stale_ref,
        "validation_status": outcome.validation_status,
        "requires_intervention": outcome.requires_intervention,
        "record_id": record_id,
        "project_id": project_id,
        "snapshot_id": snapshot_id,
        "source_id": old_source_id,
        "new_source_id": new_source_id,
        "previous_version": old_version,
        "new_version": new_version,
        "old_path": outcome.old_path,
        "new_path": outcome.new_path,
        "old_commit_sha": outcome.old_commit_sha,
        "new_commit_sha": outcome.new_commit_sha,
        "old_lines": [outcome.old_line_start, outcome.old_line_end] if outcome.old_line_start else None,
        "new_lines": [outcome.new_line_start, outcome.new_line_end] if outcome.new_line_start else None,
        "quote_sha256": outcome.quote_sha256,
        "candidate_sha256": outcome.candidate_sha256,
        "candidate_lines": [[s, e] for s, e in outcome.candidate_lines],
        "strategy": outcome.strategy,
        "reason": outcome.reason,
        "actor": actor,
        "at": now,
    }


def _build_audit_metadata(
    *,
    record_id: str,
    outcome: HealOutcome,
    snapshot_id: str | None,
    actor: str,
) -> dict[str, Any]:
    return {
        "origin": HEAL_AUDIT_ORIGIN,
        "healing_audit": True,
        "record_id": record_id,
        "outcome": outcome.status,
        "ref_status": outcome.ref_status,
        "snapshot_id": snapshot_id,
        "actor": actor,
    }


def _build_quote_ref(
    *,
    outcome: HealOutcome,
    old_source_id: str,
    new_source_id: str | None,
    audit_source_id: str,
    now: str,
) -> dict[str, Any]:
    quote_ref: dict[str, Any] = {
        "source_id": new_source_id or old_source_id,
        "original_source_id": old_source_id,
        "path": outcome.new_path if outcome.status == "healed" and outcome.new_path else outcome.old_path,
        "target_path": outcome.new_path,
        "commit_sha": outcome.new_commit_sha if outcome.status == "healed" else outcome.old_commit_sha,
        "checked_commit_sha": outcome.new_commit_sha,
        "line_start": outcome.new_line_start if outcome.status == "healed" else outcome.old_line_start,
        "line_end": outcome.new_line_end if outcome.status == "healed" else outcome.old_line_end,
        "quote_sha256": outcome.quote_sha256,
        "candidate_sha256": outcome.candidate_sha256,
        "candidate_lines": [[s, e] for s, e in outcome.candidate_lines],
        "status": outcome.status,
        "ref_status": outcome.ref_status,
        "stale_ref": outcome.stale_ref,
        "validation_status": outcome.validation_status,
        "requires_intervention": outcome.requires_intervention,
        "strategy": outcome.strategy,
        "reason": outcome.reason,
        "healed_at": now,
        "audit_source_id": audit_source_id,
    }
    if outcome.status == "healed":
        quote_ref["previous_commit_sha"] = outcome.old_commit_sha
        quote_ref["previous_path"] = outcome.old_path
        quote_ref["previous_lines"] = (
            [outcome.old_line_start, outcome.old_line_end] if outcome.old_line_start else None
        )
    return quote_ref


def _file_source(db, project_id: str, root: Path, action: PlannedHealAction, walked: dict) -> tuple[dict | None, bool]:
    """(the store's current source of a healed quote location, whether the quote may move onto the file). It may when
    that source is the file as it is on disk, or when the store has none and the index would read the file: what a
    person excluded (`.gitignore`, `.cairnmindignore`, secret names) is never read by healing either."""
    if action.new_file_content is None or action.outcome.new_path is None:
        raise ValueError("Healed file source requires new_file_content and new_path")
    path = canonical_disk_path(root / action.outcome.new_path)
    existing = db_find_one(db, "sources", {"current_key": json_text([project_id, str(path)]), "is_current": True})
    if existing is None and sys.platform == "darwin":
        on_disk = relative_on_disk(path, root)
        if on_disk is not None:
            disk_candidate = root / on_disk
            if str(disk_candidate) != str(path):
                existing = db_find_one(
                    db,
                    "sources",
                    {"current_key": json_text([project_id, str(disk_candidate)]), "is_current": True},
                )
    if existing:
        raw_emeta = existing.get("metadata")
        emeta = raw_emeta if isinstance(raw_emeta, dict) else {}
        meta_root = emeta.get("root")
        if meta_root is not None and (
            not isinstance(meta_root, str)
            or has_control_chars(meta_root)
            or (meta_root.strip() and (not Path(meta_root).is_absolute() or not same_path(meta_root, root)))
        ):
            return None, False
        return existing, existing.get("sha256") == hashlib.sha256(action.new_file_content.encode("utf-8")).hexdigest()
    return None, _indexed(root, path, walked)


def _indexed(root: Path, path: Path, walked: dict) -> bool:
    """Whether indexing reads the file (`walked` caches the walk of `root`)."""
    from cairnmind.scip.ingest_walk import _files

    if root not in walked:
        walked[root] = {canonical_disk_path(item) for item in _files(root)}
    return canonical_disk_path(path) in walked[root]


def _store_differs(outcome: HealOutcome) -> HealOutcome:
    """The outcome of a move onto a file the index does not hold as it is on disk: no move, a person decides."""
    return replace(
        outcome, status="stale_ref", ref_status="stale_ref", stale_ref=True,
        validation_status="needs_person", requires_intervention=True,
        new_line_start=None, new_line_end=None,
        candidate_lines=((outcome.new_line_start, outcome.new_line_end),),
        strategy="store_differs_from_disk",
        reason="The index holds no current version of the file as it is on disk (it is left out of the index, "
               "or the index is behind); index the project and heal again.",
    )


def preflight_indexed_files(plan: HealingPlan) -> None:
    """Populate `plan.indexed_files` outside any database transaction when healed moves exist."""
    if plan.indexed_files is not None:
        return
    if not any(a.outcome.status == "healed" and a.outcome.new_path is not None for a in plan.actions):
        return
    from cairnmind.scip.ingest_walk import _files

    plan.indexed_files = {canonical_disk_path(item) for item in _files(plan.root)}


def hold_moves_the_index_lacks(plan: HealingPlan) -> None:
    """A preview says what the real run will do: the real run indexes first, so a move onto a file the index
    leaves out is shown as the stale reference it will become."""
    walked: dict = {plan.root: plan.indexed_files} if plan.indexed_files is not None else {}
    plan.actions = [
        replace(action, outcome=_store_differs(action.outcome))
        if action.outcome.status == "healed" and action.outcome.new_path is not None
        and not _indexed(plan.root, canonical_disk_path(plan.root / action.outcome.new_path), walked)
        else action
        for action in plan.actions
    ]
    if plan.root in walked and plan.indexed_files is None:
        plan.indexed_files = walked[plan.root]


def hold_moves_behind_store(tx, project_id: str, plan: HealingPlan) -> None:
    """Align dry-run preview with `apply_healing_plan` when existing destination sources or chunk budgets block moves."""
    from cairnmind.scip.ingest_walk import _chunks

    budget = MAX_HEALED_FILE_CHUNKS
    walked: dict = {plan.root: plan.indexed_files} if plan.indexed_files is not None else {}
    created_shas: dict[Path, str] = {}
    updated_actions: list[PlannedHealAction] = []
    for action in plan.actions:
        outcome = action.outcome
        if outcome.status == "healed" and action.new_file_content is not None and outcome.new_path is not None:
            abs_path = canonical_disk_path(plan.root / outcome.new_path)
            digest = hashlib.sha256(action.new_file_content.encode("utf-8")).hexdigest()
            if abs_path in created_shas:
                if created_shas[abs_path] != digest:
                    outcome = _store_differs(outcome)
            else:
                existing, allowed = _file_source(tx, project_id, plan.root, action, walked)
                if not allowed:
                    outcome = _store_differs(outcome)
                elif existing is None:
                    pieces = list(_chunks(action.new_file_content, str(abs_path)))
                    if len(pieces) > budget:
                        outcome = _store_differs(outcome)
                    else:
                        budget -= len(pieces)
                        created_shas[abs_path] = digest
            if outcome is not action.outcome:
                action = replace(action, outcome=outcome)
        updated_actions.append(action)
    plan.actions = updated_actions


def _ensure_healed_file_source(
    store, tx, project_id: str, root: Path, action: PlannedHealAction, budget: list[int], walked: dict
) -> dict[str, Any] | None:
    """The current file source of a healed quote location, reused or, for a file the index would read but has not,
    created with its chunks inside `tx`. None when no quote may move onto the file (see `_file_source`): healing
    never replaces a source (indexing does, with its graph and chunks) and never leaves one without chunks."""
    from cairnmind.scip.ingest_walk import _chunks, _identifier
    from cairnmind.scip.parsing import analyze_code, parser_identity
    from cairnmind.storage.storage_query import db_insert_document

    existing, allowed = _file_source(tx, project_id, root, action, walked)
    if not allowed:
        return None
    if existing:
        return existing
    new_path, content = action.outcome.new_path, action.new_file_content
    if new_path is None or content is None:
        return None  # a healed location always has both; no quote moves without them
    abs_path = canonical_disk_path(root / new_path)
    uri = str(abs_path)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    pieces = list(_chunks(content, uri))
    if len(pieces) > budget[0]:
        return None  # too much for the one transaction that also writes the records: indexing reads the file
    budget[0] -= len(pieces)
    analysis = analyze_code(abs_path, content)
    kind = "code" if analysis["language"] != "text" else (action.new_file_kind if action.new_file_kind in _FILE_KINDS else "document")
    metadata = {
        "path": uri,
        "root": str(root),
        "relative_path": action.outcome.new_path,
        "git_commit": action.outcome.new_commit_sha,
        "content_hash": digest,
        "analysis": analysis,
        "analysis_version": parser_identity(),
        "language": analysis["language"],
        "snapshot": "working_tree",
    }
    source = store.new_source(tx, project_id, uri, content, kind, metadata)
    for number, (text, first, last) in enumerate(pieces):
        chunk_id = _identifier(project_id, source["id"], number, first, last, text)
        db_insert_document(tx, "chunks", {
            "id": chunk_id, "project_id": project_id, "source_id": source["id"], "text": text,
            "line_start": first, "line_end": last, "metadata": {"language": analysis["language"]}, "is_current": True,
        })
        store.enqueue_new(tx, "embed", project_id, {"chunk_id": chunk_id}, f"embed:{chunk_id}")
    return source


def _select_tagged_comment(
    old_comment: dict[str, Any],
    outcome: HealOutcome,
    analysis: dict[str, Any] | None,
) -> dict[str, Any] | None:
    tagged = (analysis.get("tagged_comments") or []) if isinstance(analysis, dict) else []
    tag = old_comment.get("tag")
    text_sha = old_comment.get("text_sha256")
    candidates = [
        item for item in tagged
        if isinstance(item, dict) and item.get("tag") == tag and item.get("text_sha256") == text_sha
    ]
    if (
        isinstance(outcome.new_line_start, int)
        and isinstance(outcome.new_line_end, int)
        and candidates
    ):
        overlapping = [
            item for item in candidates
            if isinstance(item.get("line_start"), int)
            and isinstance(item.get("line_end"), int)
            and min(item["line_end"], outcome.new_line_end) >= max(item["line_start"], outcome.new_line_start)
        ]
        if overlapping:
            return overlapping[0]
    if len(candidates) == 1:
        return candidates[0]
    return None


def _reanchor_comment_anchor(
    old_comment: dict[str, Any],
    outcome: HealOutcome,
    analysis: dict[str, Any] | None,
    new_symbol_anchor: dict[str, Any] | None,
    new_rel_path: str,
    chosen: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update `comment_anchor` path, span, and bound symbol after quote healing."""
    updated = dict(old_comment)
    updated["path"] = new_rel_path
    if chosen is None:
        chosen = _select_tagged_comment(old_comment, outcome, analysis)
    if chosen is not None:
        if isinstance(chosen.get("line_start"), int):
            updated["line_start"] = chosen["line_start"]
        if isinstance(chosen.get("line_end"), int):
            updated["line_end"] = chosen["line_end"]
        updated["symbol"] = chosen.get("symbol")
    else:
        if isinstance(outcome.new_line_start, int):
            updated["line_start"] = outcome.new_line_start
        if isinstance(outcome.new_line_end, int):
            updated["line_end"] = outcome.new_line_end
        if new_symbol_anchor is not None:
            updated["symbol"] = new_symbol_anchor.get("symbol")
    return updated


def _reanchor_healed_anchors(
    old_metadata: Mapping[str, Any] | None,
    outcome: HealOutcome,
    new_file_content: str | None,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Recompute `symbol_anchor`, `comment_anchor`, and `adr_anchor` when healing moves or updates a quote."""
    if outcome.status != "healed" or outcome.new_path is None:
        return False, None, None, None
    from cairnmind.memory.symbol_anchor import posix_path, resolve_symbol_anchor, validate_symbol_anchor
    from cairnmind.scip.parsing import analyze_code

    meta = old_metadata if isinstance(old_metadata, Mapping) else {}
    norm = (lambda value: unicodedata.normalize("NFC", value)) if sys.platform == "darwin" else (lambda value: value)
    old_pos = posix_path(outcome.old_path)
    old_pos_cmp = norm(old_pos)
    new_pos = posix_path(outcome.new_path)
    new_pos_cmp = norm(new_pos)

    old_anchor = validate_symbol_anchor(meta.get("symbol_anchor"))
    need_symbol = (
        old_anchor is not None
        and norm(posix_path(old_anchor["path"])) == old_pos_cmp
        and new_file_content is not None
    )

    raw_comment = meta.get("comment_anchor")
    need_comment = (
        isinstance(raw_comment, dict)
        and bool(raw_comment.get("tag"))
        and bool(raw_comment.get("text_sha256"))
        and norm(posix_path(raw_comment.get("path") or "")) == old_pos_cmp
    )

    raw_adr = meta.get("adr_anchor")
    updated_adr: dict[str, Any] | None = None
    if (
        isinstance(raw_adr, dict)
        and bool(raw_adr.get("path"))
        and bool(raw_adr.get("text_sha256"))
        and norm(posix_path(raw_adr["path"])) == old_pos_cmp
        and new_pos_cmp != old_pos_cmp
    ):
        updated_adr = {**raw_adr, "path": new_pos}

    analysis = (
        analyze_code(Path(outcome.new_path), new_file_content)
        if (need_symbol or need_comment) and new_file_content is not None
        else None
    )
    chosen_comment = (
        _select_tagged_comment(raw_comment, outcome, analysis)
        if need_comment and isinstance(raw_comment, dict)
        else None
    )

    anchor_changed = False
    new_symbol_anchor: dict[str, Any] | None = None
    if need_symbol and new_file_content is not None and old_anchor is not None:
        quote_text = ""
        if (
            isinstance(outcome.new_line_start, int)
            and isinstance(outcome.new_line_end, int)
            and 1 <= outcome.new_line_start <= outcome.new_line_end
        ):
            file_lines = new_file_content.splitlines()
            if outcome.new_line_start <= len(file_lines):
                quote_text = "\n".join(file_lines[outcome.new_line_start - 1 : outcome.new_line_end])
        if not quote_text and isinstance(meta.get("evidence"), str):
            quote_text = meta["evidence"]

        explicit_symbol = meta.get("symbol")
        preferred_symbol = (
            explicit_symbol.strip()
            if isinstance(explicit_symbol, str) and explicit_symbol.strip()
            else None
        )
        if need_comment:
            if chosen_comment is not None:
                comment_sym = chosen_comment.get("symbol")
                if isinstance(comment_sym, str) and comment_sym.strip():
                    new_symbol_anchor = resolve_symbol_anchor(
                        outcome.new_path,
                        new_file_content,
                        analysis,
                        quote=quote_text,
                        symbol_name=comment_sym.strip(),
                    )
                    if new_symbol_anchor is None:
                        new_symbol_anchor = resolve_symbol_anchor(
                            outcome.new_path,
                            new_file_content,
                            analysis,
                            quote=quote_text,
                            symbol_name=None,
                        )
                else:
                    new_symbol_anchor = None
            else:
                new_symbol_anchor = resolve_symbol_anchor(
                    outcome.new_path,
                    new_file_content,
                    analysis,
                    quote=quote_text,
                    symbol_name=preferred_symbol or old_anchor.get("symbol"),
                )
                if new_symbol_anchor is None:
                    new_symbol_anchor = resolve_symbol_anchor(
                        outcome.new_path,
                        new_file_content,
                        analysis,
                        quote=quote_text,
                        symbol_name=None,
                    )
        else:
            new_symbol_anchor = resolve_symbol_anchor(
                outcome.new_path,
                new_file_content,
                analysis,
                quote=quote_text,
                symbol_name=preferred_symbol or old_anchor.get("symbol"),
            )
            if new_symbol_anchor is None and preferred_symbol is None:
                new_symbol_anchor = resolve_symbol_anchor(
                    outcome.new_path,
                    new_file_content,
                    analysis,
                    quote=quote_text,
                    symbol_name=None,
                )
        anchor_changed = True

    updated_comment: dict[str, Any] | None = None
    if need_comment and isinstance(raw_comment, dict):
        updated_comment = _reanchor_comment_anchor(
            raw_comment,
            outcome,
            analysis,
            new_symbol_anchor if anchor_changed else old_anchor,
            new_pos,
            chosen=chosen_comment,
        )

    return anchor_changed, new_symbol_anchor, updated_comment, updated_adr


def _reanchor_healed_symbol(
    old_metadata: Mapping[str, Any] | None,
    outcome: HealOutcome,
    new_file_content: str | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Recompute or clear `symbol_anchor` when healing relocates an anchored quote."""
    anchor_changed, new_symbol_anchor, _, _ = _reanchor_healed_anchors(
        old_metadata, outcome, new_file_content
    )
    return anchor_changed, new_symbol_anchor


def apply_healing_plan(
    store,
    tx,
    project_id: str,
    plan: HealingPlan,
    *,
    expected_versions: dict[str, int] | None = None,
    expected_snapshot_id: str | None = None,
    actor: str = "self_healing_engine",
) -> dict[str, Any]:
    """Phase 3: apply planned healing updates under optimistic concurrency CAS + immutable audit log."""
    if expected_snapshot_id is not None:
        tip = db_find_one(
            tx,
            "memory_snapshots",
            {"project_id": project_id},
            columns=("snapshot_id",),
            order_by=(desc("created_at"), desc("id")),
        )
        imp = db_find_one(
            tx,
            "memory_imports",
            {"project_id": project_id},
            columns=("snapshot_id",),
            order_by=(desc("imported_at"), desc("id")),
        )
        current_tip = (tip or imp or {}).get("snapshot_id")
        if current_tip != expected_snapshot_id:
            raise QuoteCASConflict(
                f"Optimistic concurrency CAS conflict: expected snapshot {expected_snapshot_id}, "
                f"found {current_tip or 'none'}."
            )

    grouped: dict[str, list[dict[str, Any]]] = {
        "healed": [], "stale_ref": [], "validation_failed": [], "ambiguous_context": [],
    }
    audit_entries: list[dict[str, Any]] = []
    chunk_budget = [MAX_HEALED_FILE_CHUNKS]
    walked: dict = {plan.root: plan.indexed_files} if plan.indexed_files is not None else {}

    for action in plan.actions:
        outcome = action.outcome
        old = db_find_one(tx, "records", {"id": action.record_id, "project_id": project_id})
        expected_ver = (
            expected_versions[action.record_id]
            if expected_versions and action.record_id in expected_versions
            else action.expected_version
        )
        if not old:
            raise QuoteCASConflict(f"CAS conflict: record {action.record_id} no longer exists.")
        if type(expected_ver) is not int or old["version"] != expected_ver:
            raise QuoteCASConflict(
                f"Optimistic concurrency CAS conflict for record {action.record_id}: "
                f"expected version {expected_ver}, found version {old['version']}."
            )

        now = utc_now()
        new_version = old["version"] + 1
        new_source_id: str | None = None
        sources = list(dict.fromkeys(old.get("source_ids") or []))
        if outcome.status == "healed" and action.new_file_content is not None and outcome.new_path is not None:
            new_source = _ensure_healed_file_source(store, tx, project_id, plan.root, action, chunk_budget, walked)
            if new_source is None:
                outcome = _store_differs(outcome)
            else:
                new_source_id = new_source["id"]
                if new_source_id not in sources:
                    sources.append(new_source_id)

        audit_doc = _build_audit_doc(
            outcome=outcome, record_id=old["id"], project_id=project_id, snapshot_id=plan.snapshot_id,
            old_source_id=action.old_source_id, new_source_id=new_source_id,
            old_version=old["version"], new_version=new_version, actor=actor, now=now,
        )
        audit_source = store.new_source(
            tx,
            project_id,
            f"{HEAL_AUDIT_PREFIX}{uuid4()}",
            json_text(audit_doc),
            "manual",
            _build_audit_metadata(record_id=old["id"], outcome=outcome, snapshot_id=plan.snapshot_id, actor=actor),
        )
        quote_ref = _build_quote_ref(
            outcome=outcome, old_source_id=action.old_source_id, new_source_id=new_source_id,
            audit_source_id=audit_source["id"], now=now,
        )

        update_payload: dict[str, Any] = {"id": old["id"], "expected_version": expected_ver}
        if old["kind"] == "task" and (old.get("metadata") or {}).get("plan_ref"):
            plan_row = db_find_one(
                tx,
                "plans",
                {"id": old["metadata"]["plan_ref"], "project_id": project_id},
                columns=("version",),
            )
            if plan_row:
                update_payload["expected_plan_version"] = plan_row["version"]

        anchor_changed, new_symbol_anchor, new_comment_anchor, new_adr_anchor = _reanchor_healed_anchors(
            old.get("metadata"), outcome, action.new_file_content
        )
        try:
            saved = store._remember(
                tx,
                project_id,
                update_payload,
                sources,
                quote_ref=quote_ref,
                symbol_anchor=new_symbol_anchor if anchor_changed and new_symbol_anchor is not None else None,
                clear_symbol_anchor=bool(anchor_changed and new_symbol_anchor is None),
                comment_anchor=new_comment_anchor,
                adr_anchor=new_adr_anchor,
            )
        except ValueError as exc:
            if "version conflict" in str(exc).lower():
                raise QuoteCASConflict(str(exc)) from None
            raise

        audit_entries.append({"audit_source_id": audit_source["id"], **audit_doc})
        summary_entry = {
            "record_id": saved["id"],
            "previous_version": old["version"],
            "version": saved["version"],
            "audit_source_id": audit_source["id"],
            **outcome.as_dict(),
        }
        if outcome.status in grouped:
            grouped[outcome.status].append(summary_entry)

    status = (
        "skipped" if plan.skipped_reason
        else "unchanged" if not plan.actions
        else "completed"
    )
    result: dict[str, Any] = {
        "status": status,
        "target_commit_sha": plan.target_commit_sha,
        "unchanged_count": len(plan.unchanged),
        **grouped,
        "audit_entries": audit_entries,
    }
    if plan.skipped_reason:
        result["reason"] = plan.skipped_reason
    return result


def heal_snapshot_package_impl(
    snapshot_path: str | Path,
    root: str | Path,
    *,
    plan_snapshot_fn: Callable[..., HealingPlan],
    expected_snapshot_id: str | None = None,
    target_commit: str = "HEAD",
    dry_run: bool = False,
    actor: str = "snapshot_package_healer",
) -> dict[str, Any]:
    """Heal quote references directly in a portable snapshot package under manifest CAS."""
    from cairnmind.memory import memory as portable
    from cairnmind.memory.snapshot_privacy import apply_snapshot_privacy, resolve_snapshot_refs

    path, previous_raw, manifest, payload = portable._load_snapshot(snapshot_path)
    snapshot_id = manifest["snapshot_id"]
    if expected_snapshot_id is not None and expected_snapshot_id != snapshot_id:
        raise QuoteCASConflict(
            f"Snapshot CAS conflict: expected snapshot {expected_snapshot_id}, found {snapshot_id}."
        )
    project_id = manifest["project"]["id"]
    planning_payload = deepcopy(payload)
    resolve_snapshot_refs(planning_payload, Path(root))
    plan = plan_snapshot_fn(
        planning_payload,
        root,
        origin_root=manifest.get("origin_root"),
        root_aliases=manifest.get("root_aliases", ()),
        snapshot_id=snapshot_id,
        target_commit=target_commit,
    )
    if dry_run or not plan.actions:
        return {"snapshot_id": snapshot_id, "dry_run": dry_run, **plan.preview()}

    updated_payload = deepcopy(payload)
    records_by_id = {r["id"]: r for r in updated_payload["records"]}
    sources_by_id = {s["id"]: s for s in updated_payload["sources"]}
    nodes_by_id = {n["id"]: n for n in updated_payload["nodes"]}
    edges_by_id = {e["id"]: e for e in updated_payload["edges"]}

    grouped: dict[str, list[dict[str, Any]]] = {
        "healed": [], "stale_ref": [], "validation_failed": [], "ambiguous_context": [],
    }
    audit_entries: list[dict[str, Any]] = []

    for action in plan.actions:
        outcome = action.outcome
        rec = records_by_id[action.record_id]
        if rec["version"] != action.expected_version:
            raise QuoteCASConflict(
                f"Snapshot record CAS conflict for {rec['id']}: "
                f"expected version {action.expected_version}, found {rec['version']}."
            )
        now = utc_now()
        old_version = rec["version"]
        new_version = old_version + 1
        new_source_id: str | None = None
        if outcome.status == "healed" and action.new_file_content is not None and outcome.new_path is not None:
            abs_path = str(canonical_disk_path(plan.root / outcome.new_path))
            content = action.new_file_content
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            # A package carries no chunks (import derives them for each current source), so this source needs none.
            # Deactivate any existing current source with the same URI in the package.
            for existing_src in updated_payload["sources"]:
                existing_uri = existing_src.get("uri")
                if existing_src.get("is_current") and (
                    existing_uri == abs_path
                    or (
                        existing_src.get("kind") in _FILE_KINDS
                        and isinstance(existing_uri, str)
                        and Path(existing_uri).is_absolute()
                        and same_path(existing_uri, abs_path)
                    )
                ):
                    existing_src["is_current"] = False
            new_source = {
                "id": str(uuid4()),
                "project_id": project_id,
                "uri": abs_path,
                "kind": action.new_file_kind if action.new_file_kind in _FILE_KINDS else "code",
                "content": content,
                "sha256": digest,
                "metadata": {
                    "path": abs_path,
                    "root": str(plan.root),
                    "relative_path": outcome.new_path,
                    "git_commit": outcome.new_commit_sha,
                    "content_hash": digest,
                    "snapshot": "git_commit",
                },
                "is_current": True,
                "created_at": now,
            }
            updated_payload["sources"].append(new_source)
            sources_by_id[new_source["id"]] = new_source
            new_source_id = new_source["id"]
            if new_source_id not in rec["source_ids"]:
                rec["source_ids"].append(new_source_id)
            src_node_id = f"source:{new_source_id}"
            if src_node_id not in nodes_by_id:
                src_node = {
                    "id": src_node_id, "project_id": project_id, "kind": "source",
                    "label": abs_path, "source_id": new_source_id,
                    "metadata": {"source_id": new_source_id, "source_kind": new_source["kind"]},
                }
                updated_payload["nodes"].append(src_node)
                nodes_by_id[src_node_id] = src_node
            rec_node_id = f"record:{rec['id']}"
            edge_id = hashlib.sha256(f"{rec_node_id}\0supported_by\0{src_node_id}".encode()).hexdigest()
            if edge_id not in edges_by_id:
                edge = {
                    "id": edge_id, "project_id": project_id,
                    "from_id": rec_node_id, "to_id": src_node_id,
                    "kind": "supported_by", "source_id": new_source_id, "status": "observed",
                }
                updated_payload["edges"].append(edge)
                edges_by_id[edge_id] = edge

        audit_doc = _build_audit_doc(
            outcome=outcome, record_id=rec["id"], project_id=project_id, snapshot_id=snapshot_id,
            old_source_id=action.old_source_id, new_source_id=new_source_id,
            old_version=old_version, new_version=new_version, actor=actor, now=now,
        )
        audit_text = json_text(audit_doc)
        audit_source = {
            "id": str(uuid4()),
            "project_id": project_id,
            "uri": f"{HEAL_AUDIT_PREFIX}{uuid4()}",
            "kind": "manual",
            "content": audit_text,
            "sha256": hashlib.sha256(audit_text.encode("utf-8")).hexdigest(),
            "metadata": _build_audit_metadata(record_id=rec["id"], outcome=outcome, snapshot_id=snapshot_id, actor=actor),
            "is_current": True,
            "created_at": now,
        }
        updated_payload["sources"].append(audit_source)

        quote_ref = _build_quote_ref(
            outcome=outcome, old_source_id=action.old_source_id, new_source_id=new_source_id,
            audit_source_id=audit_source["id"], now=now,
        )

        rec["version"] = new_version
        rec["updated_at"] = now
        anchor_changed, new_symbol_anchor, new_comment_anchor, new_adr_anchor = _reanchor_healed_anchors(
            rec.get("metadata"), outcome, action.new_file_content
        )
        new_meta = {**(rec.get("metadata") or {}), "quote_ref": quote_ref}
        if anchor_changed:
            if new_symbol_anchor is not None:
                new_meta["symbol_anchor"] = new_symbol_anchor
            else:
                new_meta.pop("symbol_anchor", None)
        if new_comment_anchor is not None:
            new_meta["comment_anchor"] = new_comment_anchor
        if new_adr_anchor is not None:
            new_meta["adr_anchor"] = new_adr_anchor
        rec["metadata"] = new_meta
        updated_payload["record_revisions"].append({
            "id": f"{rec['id']}:{new_version}",
            "project_id": project_id,
            "record_id": rec["id"],
            "version": new_version,
            "snapshot": deepcopy(rec),
            "recorded_at": now,
        })
        rec_node = nodes_by_id.get(f"record:{rec['id']}")
        if rec_node is not None:
            rec_node["metadata"] = {**rec["metadata"], "record_id": rec["id"], "status": rec["status"]}

        audit_entries.append({"audit_source_id": audit_source["id"], **audit_doc})
        if outcome.status in grouped:
            grouped[outcome.status].append({
                "record_id": rec["id"],
                "previous_version": old_version,
                "version": new_version,
                "audit_source_id": audit_source["id"],
                **outcome.as_dict(),
            })

    for table in portable.TABLES:
        updated_payload[table].sort(key=lambda r: r["id"])
    profile = manifest.get("profile")
    privacy_meta: dict[str, Any] | None = None
    if profile in {"team", "full"}:
        aliases = [
            x
            for x in [manifest.get("origin_root"), *(manifest.get("root_aliases") or ())]
            if isinstance(x, str) and x.strip()
        ]
        privacy_meta = apply_snapshot_privacy(
            updated_payload,
            plan.root,
            profile=profile,
            include_transcripts=bool(manifest.get("contains_transcripts")),
            redact=bool(manifest.get("redacted")),
            root_aliases=aliases,
        )
        for table in portable.TABLES:
            updated_payload[table].sort(key=lambda r: r["id"])
    portable._validate(updated_payload, project_id, manifest.get("active_plan_id"))

    objects = portable._descriptors(updated_payload)
    ancestors = list(dict.fromkeys([snapshot_id, *manifest.get("ancestors", [])]))[:4096]
    new_manifest = {
        **manifest,
        **({"contains_transcripts": privacy_meta["contains_transcripts"], "redacted": privacy_meta["redacted"]}
           if privacy_meta is not None else {}),
        "parent_id": snapshot_id,
        "ancestors": ancestors,
        "counts": {table: len(updated_payload[table]) for table in portable.TABLES},
        "state_hash": portable._state_hash(updated_payload),
        "objects": objects,
        "created_at": utc_now(),
    }
    captured_subset = {
        k: v for k, v in new_manifest.items()
        if k not in {"format", "format_version", "objects", "created_at", "parent_id", "ancestors",
                     "content_hash", "snapshot_id", "processing", "completeness"}
    }
    new_manifest["content_hash"] = portable._digest({**captured_subset, "objects": objects})
    new_manifest.pop("snapshot_id", None)
    new_manifest["snapshot_id"] = portable._manifest_id(new_manifest)
    raw = portable._bytes(new_manifest)

    folder = path.parent
    for table, rows in updated_payload.items():
        for descriptor, row in zip(objects[table], rows, strict=True):
            target = folder / descriptor["path"]
            data = portable._bytes(row)
            if not target.exists():
                portable._write_whole(target, data)
    portable._sync_directory(folder / "objects")
    portable._atomic_write(folder / "manifests" / f"{new_manifest['snapshot_id']}.json", raw)

    # CAS check immediately before replacing the mutable manifest pointer.
    current_raw = portable._read(path, portable.MAX_MANIFEST_BYTES)
    if current_raw != previous_raw:
        raise QuoteCASConflict(
            f"Snapshot CAS conflict: manifest at {safe_text(str(path))} was modified concurrently."
        )
    portable._atomic_write(path, raw)
    return {
        "status": "completed",
        "previous_snapshot_id": snapshot_id,
        "snapshot_id": new_manifest["snapshot_id"],
        "target_commit_sha": plan.target_commit_sha,
        "unchanged_count": len(plan.unchanged),
        **grouped,
        "audit_entries": audit_entries,
    }
