"""Plan, task, fact, and version-history endpoints for `LiveCockpitMixin`."""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import HTTPException

from cairnmind.memory.memory_paths import (
    bound_metadata,
    foreign_memory_bindings,
    has_control_chars,
    imported_source_ids,
    is_reserved_memory,
    memory_bindings,
    normalize_file_uri_path,
    origin_relative_parts,
    record_is_imported,
    source_expected_sha256,
)
from cairnmind.pal.path_spelling import canonical_disk_path, has_alias, relative_path_within
from cairnmind.pal.private_files import is_link
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest_walk import _is_secret, excluded_directory
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.storage_query import (
    asc,
    db_find,
    db_find_one,
    desc,
    eq,
    is_in,
    is_null,
)
from cairnmind.ui.graph import _sha256_bytes, find_quote_lines_in_text
from cairnmind.ui.schemas import (
    TASK_OF_A_PLAN_REFUSED,
    CloneVersionRequest,
    CreateFactRequest,
    CreatePlanRequest,
    CreateTaskRequest,
    PromotePlanRequest,
    UpdatePlanRequest,
    classify_record_origin,
    compute_snapshot_diff,
    inspect_ui_file,
    make_origin,
    person_act_refused,
    utc_now,
)

log = logging.getLogger(__name__)


def _has_explicit_line_bounds(meta: Mapping[str, Any]) -> bool:
    """Return True if metadata or quote_ref carries explicit positive integer line bounds."""
    qref = meta.get("quote_ref")
    if isinstance(qref, dict):
        qstart = qref.get("line_start")
        qend = qref.get("line_end")
        if (type(qstart) is int and qstart >= 1) or (type(qend) is int and qend >= 1):
            return True
    if (
        (type(meta.get("line_start")) is int and meta["line_start"] >= 1)
        or (type(meta.get("line_end")) is int and meta["line_end"] >= 1)
    ):
        return True
    pinned = meta.get("evidence_lines")
    return (
        isinstance(pinned, list)
        and len(pinned) == 2
        and all(type(x) is int and x >= 1 for x in pinned)
    )


def normalized_line_bounds(meta: dict[str, Any]) -> tuple[int, int]:
    """Return validated 1-based inclusive line bounds from record metadata or healed `quote_ref`."""
    qref = meta.get("quote_ref")
    if isinstance(qref, dict) and type(qref.get("line_start")) is int and qref["line_start"] >= 1:
        raw_start: Any = qref.get("line_start")
        raw_end: Any = qref.get("line_end")
    else:
        raw_start = meta.get("line_start")
        raw_end = meta.get("line_end")
        if not (type(raw_start) is int and raw_start >= 1):
            pinned = meta.get("evidence_lines")
            if isinstance(pinned, list) and len(pinned) == 2 and all(type(x) is int and x >= 1 for x in pinned):
                raw_start, raw_end = pinned[0], pinned[1]
    line_start = raw_start if type(raw_start) is int and raw_start >= 1 else 1
    line_end = max(line_start, raw_end) if type(raw_end) is int and raw_end >= 1 else max(line_start, 20)
    return line_start, line_end


def select_record_file_source(
    store: Any,
    pid: str,
    rec: Mapping[str, Any],
    sources_by_id: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Pick the authoritative file source for `rec`: pinned `quote_ref` -> latest `is_current` -> latest file source."""
    file_kinds = {"code", "document", "file"}

    def _get_src(sid: Any) -> dict[str, Any] | None:
        if not isinstance(sid, str) or not sid:
            return None
        src = sources_by_id.get(sid) if sources_by_id is not None else None
        if src is None and store is not None:
            try:
                src = db_find_one(
                    store,
                    "sources",
                    {"id": sid, "project_id": pid},
                    columns=["id", "uri", "kind", "sha256", "is_current", "metadata"],
                )
            except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
                src = None
        return src if isinstance(src, dict) and src.get("kind") in file_kinds else None

    raw_meta = rec.get("metadata")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    qref = meta.get("quote_ref")
    if isinstance(qref, dict):
        pinned = _get_src(qref.get("source_id"))
        if pinned is not None:
            return pinned

    file_srcs: list[dict[str, Any]] = []
    for sid in rec.get("source_ids") or ():
        src = _get_src(sid)
        if src is not None:
            file_srcs.append(src)
    for src in reversed(file_srcs):
        if src.get("is_current"):
            return src
    return file_srcs[-1] if file_srcs else None


def safe_display_rel_path(
    candidates: Iterable[Any],
    root_path: Path,
    *,
    ignore_matcher: Any = None,
) -> str:
    """Validate an unreadable/deleted candidate relative path without traversing outside `root_path`."""
    for cand_disp in candidates:
        if not isinstance(cand_disp, str) or has_control_chars(cand_disp) or not cand_disp.strip():
            continue
        raw_disp = cand_disp.strip()
        native_disp = Path(raw_disp)
        if native_disp.is_absolute():
            rel_cand = (
                relative_path_within(native_disp, root_path)
                if (root_path.is_dir() or (not root_path.exists() and not is_link(root_path)))
                else None
            )
            if not rel_cand or rel_cand == ".":
                continue
            disp_rel = PurePosixPath(rel_cand)
        else:
            win_disp = PureWindowsPath(raw_disp)
            if PurePosixPath(raw_disp).is_absolute() or win_disp.is_absolute() or win_disp.drive:
                continue
            disp_rel = PurePosixPath(raw_disp.replace("\\", "/"))
            if disp_rel.is_absolute() or not disp_rel.parts or disp_rel.as_posix() == ".":
                continue
        if (
            ".." in disp_rel.parts
            or any(part.casefold() == ".git" for part in disp_rel.parts)
            or _is_secret(Path(disp_rel.as_posix()))
            or is_reserved_memory(disp_rel.as_posix())
            or any(excluded_directory(part) for part in disp_rel.parts[:-1])
            or (ignore_matcher is not None and ignore_matcher.is_ignored(disp_rel.as_posix()))
        ):
            continue
        cur_disp = root_path
        linked = False
        for part in disp_rel.parts:
            cur_disp = cur_disp / part
            if is_link(cur_disp):
                linked = True
                break
        if linked or has_alias(root_path / Path(disp_rel.as_posix()), root_path):
            continue
        if root_path.is_dir() and (root_path / Path(disp_rel.as_posix())).exists():
            continue
        return disp_rel.as_posix()
    return ""


def collect_project_roots(
    store: Any,
    pid: str,
    primary_root: Path,
    primary_ignore: Any = None,
) -> list[tuple[Path, Any]]:
    """Collect deduplicated `(root_path, IgnoreMatcher)` pairs across primary and secondary worktree roots."""
    roots: list[tuple[Path, Any]] = [(primary_root, primary_ignore)]
    seen = {primary_root}
    try:
        rows = db_find(store, "project_roots", {"project_id": pid}, columns=["path"])
    except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
        return roots
    for row in rows:
        raw = row.get("path")
        if not isinstance(raw, str) or not raw.strip():
            continue
        cand = canonical_disk_path(raw)
        if cand in seen:
            continue
        seen.add(cand)
        matcher = IgnoreMatcher(cand) if cand.is_dir() else None
        roots.append((cand, matcher))
    return roots


def _roots_for_target(
    roots: Sequence[tuple[Path, Any]],
    target_path: str,
    preferred_root: str | None = None,
) -> list[tuple[Path, Any]]:
    ordered = list(roots)
    if isinstance(preferred_root, str) and preferred_root.strip():
        if "\x00" in preferred_root:
            return []
        win_pref = PureWindowsPath(preferred_root)
        if not Path(preferred_root).is_absolute() and (
            win_pref.is_absolute() or bool(win_pref.drive) or bool(win_pref.root)
        ):
            return []
        pref_canon = canonical_disk_path(preferred_root)
        matched_pref = [item for item in ordered if item[0] == pref_canon]
        if not matched_pref:
            return []
        ordered = matched_pref
    raw = target_path.strip()
    if "\x00" in raw:
        return ordered[:1]
    if raw and Path(raw).is_absolute():
        nat = Path(raw)
        in_roots = [
            item
            for item in ordered
            if (item[0].is_dir() or (not item[0].exists() and not is_link(item[0])))
            and relative_path_within(nat, item[0]) not in (None, ".")
        ]
        in_roots.sort(key=lambda item: (-len(item[0].parts), str(item[0])))
        return in_roots or ordered[:1]
    return ordered


def _quote_present_in_text(quote: str, text: str) -> bool:
    norm_quote = quote.strip().replace("\r\n", "\n").replace("\r", "\n")
    if not norm_quote:
        return True
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    if norm_quote in norm_text:
        return True
    from cairnmind.agents.citation_match import locate_quote

    return locate_quote(norm_quote, norm_text) is not None


def _inspect_claim_target_with_root(
    roots: Sequence[tuple[Path, Any]],
    target_path: str,
    *,
    preferred_root: str | None = None,
    fallback_candidates: Iterable[Any] = (),
) -> tuple[str, str, bytes | None, Path | None]:
    """Inspect a claim file reference across matching roots and return `(status, rel_path, raw_bytes, matched_root)`."""
    raw = target_path.strip()
    if not raw:
        return "no_file", "", None, None
    candidates = _roots_for_target(roots, raw, preferred_root=preferred_root)
    first_missing: tuple[Path, Any] | None = None
    first_missing_rel: str | None = None
    for cand_root, cand_ignore in candidates:
        status, rel_posix, raw_bytes = inspect_ui_file(
            cand_root,
            raw,
            ignore_matcher=cand_ignore,
            allow_in_root_absolute=True,
            distinct_ignored_missing=True,
        )
        if status == "ok" and rel_posix is not None and raw_bytes is not None:
            return "ok", rel_posix, raw_bytes, cand_root
        if status in {"too_large", "io_error"} and rel_posix is not None:
            return status, rel_posix, None, cand_root
        if status == "forbidden":
            return "blocked", "", None, None
        if status == "ignored_missing":
            continue
        if status in {"not_found", "missing_root"} and first_missing is None:
            first_missing = (cand_root, cand_ignore)
            first_missing_rel = rel_posix
    if first_missing is not None:
        cand_root, cand_ignore = first_missing
        rel_path = first_missing_rel or safe_display_rel_path(
            (*fallback_candidates, raw),
            cand_root,
            ignore_matcher=cand_ignore,
        )
        return ("not_found", rel_path, None, cand_root) if rel_path else ("blocked", "", None, None)
    return "blocked", "", None, None


def _inspect_claim_target(
    roots: Sequence[tuple[Path, Any]],
    target_path: str,
    *,
    preferred_root: str | None = None,
    fallback_candidates: Iterable[Any] = (),
) -> tuple[str, str, bytes | None]:
    """Inspect a claim file reference across matching roots without leaking forbidden paths."""
    status, rel_path, raw_bytes, _ = _inspect_claim_target_with_root(
        roots,
        target_path,
        preferred_root=preferred_root,
        fallback_candidates=fallback_candidates,
    )
    return status, rel_path, raw_bytes


def _effective_bindings_and_imported(
    store: Any,
    pid: str,
    bindings: Any,
    imported_ids: set[str] | None,
) -> tuple[Any, set[str]]:
    eff_bindings = bindings
    if eff_bindings is None:
        if store is None:
            return (), set()
        try:
            eff_bindings = memory_bindings(store, pid)
        except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
            return (), set()
    if not eff_bindings:
        return eff_bindings, set()
    if imported_ids is not None:
        return eff_bindings, imported_ids
    if store is None:
        return eff_bindings, set()
    try:
        return eff_bindings, imported_source_ids(store, pid)
    except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
        return eff_bindings, set()


def _effective_binding_state(
    store: Any,
    pid: str,
    bindings: Any,
    imported_ids: set[str] | None,
) -> tuple[Any, Any, set[str]]:
    eff_bindings, eff_imported = _effective_bindings_and_imported(store, pid, bindings, imported_ids)
    if not eff_bindings:
        return eff_bindings, (), set()
    if store is None:
        return eff_bindings, (), eff_imported
    try:
        eff_for_bindings = foreign_memory_bindings(store, pid, bindings=eff_bindings)
    except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
        eff_for_bindings = ()
    return eff_bindings, eff_for_bindings, eff_imported


def _source_raw_fs_path(smeta: Mapping[str, Any], src: Mapping[str, Any]) -> tuple[str, bool]:
    """Return `(fs_path, blocked_uri)` for a file source, decoding `file://` URIs when `metadata.path` is absent."""
    meta_root = smeta.get("root")
    if isinstance(meta_root, str) and has_control_chars(meta_root):
        return "", True
    meta_path = smeta.get("path")
    if isinstance(meta_path, str) and meta_path:
        if has_control_chars(meta_path):
            return "", True
        if meta_path.strip():
            return meta_path, False
    raw_uri = src.get("uri")
    if not isinstance(raw_uri, str) or not raw_uri:
        return "", False
    if has_control_chars(raw_uri):
        return "", True
    if not raw_uri.strip():
        return "", False
    if "://" in raw_uri:
        decoded = normalize_file_uri_path(raw_uri)
        if isinstance(decoded, str) and decoded.strip() and not has_control_chars(decoded):
            return decoded, False
        return "", True
    return raw_uri, False


def _match_registered_root_for_path(
    store: Any,
    pid: str,
    fs_path: str,
    *,
    roots: Sequence[tuple[Path, Any]] | None = None,
) -> str | None:
    """Resolve the deepest registered project root containing absolute `fs_path`, if any."""
    if not fs_path or "\x00" in fs_path or not Path(fs_path).is_absolute():
        return None
    canon_fs = str(canonical_disk_path(fs_path))
    raw_roots: list[str] = []
    if roots is not None:
        raw_roots = [str(item[0]) for item in roots]
    else:
        if store is None:
            return None
        try:
            rows = db_find(store, "project_roots", {"project_id": pid}, columns=["path"])
            raw_roots.extend(row["path"] for row in rows if isinstance(row.get("path"), str) and row["path"].strip())
            proj = db_find_one(store, "projects", [eq("id", pid), is_null("removed_at")], columns=["root"])
            if isinstance(proj, dict) and isinstance(proj.get("root"), str) and proj["root"].strip():
                raw_roots.append(proj["root"])
        except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
            return None
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_root in raw_roots:
        if "\x00" in raw_root:
            continue
        canon_root = str(canonical_disk_path(raw_root)) if Path(raw_root).is_absolute() else raw_root
        if canon_root in seen:
            continue
        seen.add(canon_root)
        candidates.append((raw_root, canon_root))
    candidates.sort(key=lambda item: (-len(Path(item[1]).parts), item[1]))
    for raw_root, canon_root in candidates:
        if (
            origin_relative_parts(fs_path, raw_root) is not None
            or origin_relative_parts(canon_fs, canon_root) is not None
        ):
            return canon_root
    return None


def preferred_claim_root(
    store: Any,
    pid: str,
    rec: Mapping[str, Any],
    sources_by_id: Mapping[str, dict[str, Any]] | None = None,
    *,
    bindings: Any = None,
    imported_ids: set[str] | None = None,
) -> str | None:
    """Resolve the preferred registered root string associated with a claim record, if any."""
    raw_meta = rec.get("metadata")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    eff_bindings, eff_for_bindings, eff_imported = _effective_binding_state(store, pid, bindings, imported_ids)
    src = select_record_file_source(store, pid, rec, sources_by_id)
    if src is not None:
        raw_smeta = src.get("metadata")
        smeta = raw_smeta if isinstance(raw_smeta, dict) else {}
        src_id = src.get("id")
        raw_target, blocked_uri = _source_raw_fs_path(smeta, src)
        if not blocked_uri:
            src_b = eff_bindings if (isinstance(src_id, str) and src_id in eff_imported) else eff_for_bindings
            if src_b:
                bound_src = bound_metadata(
                    store,
                    pid,
                    {"path": raw_target, "root": smeta.get("root")},
                    bindings=src_b,
                )
                pref_root = bound_src.get("root") or smeta.get("root")
                if not (isinstance(pref_root, str) and pref_root.strip()) and raw_target:
                    for origin, local in src_b:
                        if origin_relative_parts(raw_target, origin) is not None:
                            pref_root = str(local)
                            break
            else:
                pref_root = smeta.get("root")
            if not (isinstance(pref_root, str) and pref_root.strip()) and raw_target:
                pref_root = _match_registered_root_for_path(store, pid, raw_target)
            if isinstance(pref_root, str) and pref_root.strip() and not has_control_chars(pref_root):
                return pref_root.strip()
    rec_b = eff_bindings if record_is_imported(rec, eff_imported) else eff_for_bindings
    if rec_b:
        bound_meta = bound_metadata(
            store,
            pid,
            {"root": meta.get("root"), "worktree": meta.get("worktree")},
            bindings=rec_b,
        )
        pref_meta = bound_meta.get("root") or bound_meta.get("worktree") or meta.get("root") or meta.get("worktree")
    else:
        pref_meta = meta.get("root") or meta.get("worktree")
    if isinstance(pref_meta, str) and pref_meta.strip() and not has_control_chars(pref_meta):
        return pref_meta.strip()
    return None


def safe_multi_root_file_fingerprint(
    roots: Sequence[tuple[Path, Any]],
    path: str,
    *,
    preferred_root: str | None = None,
) -> tuple[bool, str | None]:
    """Resolve the first passing UI file fingerprint across registered project roots."""
    for cand_root, cand_ignore in _roots_for_target(roots, path, preferred_root=preferred_root):
        status, _, raw = inspect_ui_file(
            cand_root,
            path,
            ignore_matcher=cand_ignore,
            allow_in_root_absolute=False,
            distinct_ignored_missing=True,
        )
        if status == "forbidden":
            return False, None
        if status == "ok" and raw is not None:
            return True, _sha256_bytes(raw)
    return False, None


def _resolve_claim_source_details_with_root(
    store: Any,
    pid: str,
    rec: dict[str, Any],
    sources_by_id: dict[str, dict[str, Any]],
    root_path: Path,
    *,
    bindings: Any = None,
    ignore_matcher: Any = None,
    project_roots: Sequence[tuple[Path, Any]] | None = None,
    imported_ids: set[str] | None = None,
) -> tuple[str, int, int, str, str, str, bool | None, Path | None]:
    """Resolve safe `(source_path, line_start, line_end, recorded_sha256, current_disk_sha256, disk_status, disk_quote_survives, matched_root)`."""
    raw_meta = rec.get("metadata")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    quote = str(meta.get("evidence") or "")
    eff_bindings, eff_for_bindings, eff_imported = _effective_binding_state(store, pid, bindings, imported_ids)
    file_src = select_record_file_source(store, pid, rec, sources_by_id)
    roots = (
        list(project_roots)
        if project_roots is not None
        else collect_project_roots(store, pid, root_path, ignore_matcher)
    )
    rel_path = ""
    recorded_sha = str(meta.get("recorded_sha256") or "")
    disk_sha = ""
    disk_status = "no_file"
    disk_quote_survives: bool | None = None
    matched_root: Path | None = None
    line_start, line_end = normalized_line_bounds(meta)
    if file_src:
        raw_smeta = file_src.get("metadata")
        smeta = raw_smeta if isinstance(raw_smeta, dict) else {}
        src_id = file_src.get("id")
        raw_target, blocked_uri = _source_raw_fs_path(smeta, file_src)
        recorded_sha = source_expected_sha256(file_src)
        if blocked_uri:
            disk_status, rel_path, raw_bytes, matched_root = "blocked", "", None, None
        else:
            src_b = eff_bindings if (isinstance(src_id, str) and src_id in eff_imported) else eff_for_bindings
            if src_b:
                bound_src = bound_metadata(
                    store,
                    pid,
                    {"path": raw_target, "root": smeta.get("root")},
                    bindings=src_b,
                )
                target_path = str(bound_src.get("path") or "")
                pref_root = bound_src.get("root") or smeta.get("root")
                if not (isinstance(pref_root, str) and pref_root.strip()) and raw_target:
                    for origin, local in src_b:
                        if origin_relative_parts(raw_target, origin) is not None:
                            pref_root = str(local)
                            break
            else:
                target_path = str(raw_target)
                pref_root = smeta.get("root")
            if not (isinstance(pref_root, str) and pref_root.strip()) and target_path:
                pref_root = _match_registered_root_for_path(store, pid, target_path, roots=roots)
            disk_status, rel_path, raw_bytes, matched_root = _inspect_claim_target_with_root(
                roots,
                target_path,
                preferred_root=pref_root if isinstance(pref_root, str) else None,
                fallback_candidates=(smeta.get("relative_path"),),
            )
        if disk_status == "ok" and raw_bytes is not None:
            disk_sha = _sha256_bytes(raw_bytes)
            text = raw_bytes.decode("utf-8", errors="replace")
            if quote.strip():
                disk_quote_survives = _quote_present_in_text(quote, text)
                if disk_quote_survives:
                    line_start, line_end = find_quote_lines_in_text(text, quote)
                elif not _has_explicit_line_bounds(meta) and store is not None:
                    arch_text = file_src.get("content")
                    if not isinstance(arch_text, str) and isinstance(src_id, str) and src_id:
                        try:
                            full_src = db_find_one(
                                store,
                                "sources",
                                {"id": src_id, "project_id": pid},
                                columns=["content"],
                            )
                            arch_text = full_src.get("content") if isinstance(full_src, dict) else None
                        except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
                            arch_text = None
                    if isinstance(arch_text, str) and arch_text and _quote_present_in_text(quote, arch_text):
                        line_start, line_end = find_quote_lines_in_text(arch_text, quote)
    else:
        meta_path = meta.get("source_path")
        if isinstance(meta_path, str) and meta_path.strip():
            rec_b = eff_bindings if record_is_imported(rec, eff_imported) else eff_for_bindings
            if rec_b:
                bound_meta = bound_metadata(
                    store,
                    pid,
                    {"root": meta.get("root"), "worktree": meta.get("worktree"), "path": meta_path.strip()},
                    bindings=rec_b,
                )
                target_path = str(bound_meta.get("path") or meta_path.strip()).strip()
                pref_root = bound_meta.get("root") or bound_meta.get("worktree") or meta.get("root") or meta.get("worktree")
            else:
                target_path = meta_path.strip()
                pref_root = meta.get("root") or meta.get("worktree")
            disk_status, rel_path, raw_bytes, matched_root = _inspect_claim_target_with_root(
                roots,
                target_path,
                preferred_root=pref_root if isinstance(pref_root, str) else None,
            )
            if disk_status == "ok" and raw_bytes is not None:
                disk_sha = _sha256_bytes(raw_bytes)
                if quote.strip():
                    text = raw_bytes.decode("utf-8", errors="replace")
                    disk_quote_survives = _quote_present_in_text(quote, text)
                    if disk_quote_survives:
                        line_start, line_end = find_quote_lines_in_text(text, quote)
    return rel_path, line_start, line_end, recorded_sha, disk_sha, disk_status, disk_quote_survives, matched_root


def resolve_claim_source_details(
    store: Any,
    pid: str,
    rec: dict[str, Any],
    sources_by_id: dict[str, dict[str, Any]],
    root_path: Path,
    *,
    bindings: Any = None,
    ignore_matcher: Any = None,
    project_roots: Sequence[tuple[Path, Any]] | None = None,
    imported_ids: set[str] | None = None,
) -> tuple[str, int, int, str, str, str, bool | None]:
    """Resolve safe `(source_path, line_start, line_end, recorded_sha256, current_disk_sha256, disk_status, disk_quote_survives)`."""
    rel_path, line_start, line_end, recorded_sha, disk_sha, disk_status, disk_quote_survives, _ = (
        _resolve_claim_source_details_with_root(
            store,
            pid,
            rec,
            sources_by_id,
            root_path,
            bindings=bindings,
            ignore_matcher=ignore_matcher,
            project_roots=project_roots,
            imported_ids=imported_ids,
        )
    )
    return rel_path, line_start, line_end, recorded_sha, disk_sha, disk_status, disk_quote_survives


def resolve_claim_source_location(
    store: Any,
    pid: str,
    rec: dict[str, Any],
    sources_by_id: dict[str, dict[str, Any]],
    root_path: Path,
    *,
    bindings: Any = None,
    ignore_matcher: Any = None,
    project_roots: Sequence[tuple[Path, Any]] | None = None,
) -> tuple[str, int, int, str, str]:
    """Resolve safe `(source_path, line_start, line_end, recorded_sha256, current_disk_sha256)` for a claim."""
    rel_path, line_start, line_end, recorded_sha, disk_sha, _, _ = resolve_claim_source_details(
        store,
        pid,
        rec,
        sources_by_id,
        root_path,
        bindings=bindings,
        ignore_matcher=ignore_matcher,
        project_roots=project_roots,
    )
    return rel_path, line_start, line_end, recorded_sha, disk_sha


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _project_claim_title(rec: dict[str, Any], meta: dict[str, Any]) -> str:
    title = meta.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    return str(rec.get("content") or "")[:120]


def _clamp_with_suffix(base: str, suffix: str, max_len: int) -> str:
    clean_base = base.strip() or "item"
    clean_suffix = suffix.strip()
    if not clean_suffix:
        return clean_base[:max_len]
    head_limit = max(1, max_len - len(clean_suffix) - 1)
    return f"{clean_base[:head_limit]} {clean_suffix}"[:max_len]


class _LivePlansMixin:
    """Plan, task, fact, and version endpoints mixed into `LiveCockpitMixin`."""

    if TYPE_CHECKING:
        store: Any
        settings: Any
        bus: Any
        read_only: bool

        def _resolve_project(self, project_arg: str | None) -> dict[str, Any]: ...
        def _state_rev(self, project_id: str) -> int: ...
        def snapshot(self, project_arg: str | None = None) -> dict[str, Any]: ...
        def _require_writable(self) -> None: ...

    def _project_plans(
        self,
        pid: str,
        root_path: Path,
        tasks_out: list[dict[str, Any]],
        *,
        ignore_matcher: Any = None,
        plan_rows: list[dict[str, Any]] | None = None,
        project_roots: Sequence[tuple[Path, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        roots = (
            list(project_roots)
            if project_roots is not None
            else collect_project_roots(self.store, pid, root_path, ignore_matcher)
        )
        rows = (
            list(plan_rows)
            if plan_rows is not None
            else db_find(
                self.store,
                "plans",
                {"project_id": pid},
                order_by=[desc("updated_at")],
                limit=50,
            )
        )
        active_plan_id: str | None = None
        try:
            wt_rows = db_find(
                self.store,
                "worktree_states",
                {"project_id": pid, "worktree": str(root_path)},
                columns=["active_plan_id"],
                limit=1,
            )
            if wt_rows:
                active_plan_id = wt_rows[0].get("active_plan_id")
            else:
                all_wt = db_find(
                    self.store,
                    "worktree_states",
                    {"project_id": pid},
                    columns=["worktree", "active_plan_id"],
                    limit=10,
                )
                for row in all_wt:
                    if not row.get("worktree"):
                        active_plan_id = row.get("active_plan_id")
                        break
        except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            log.debug("Failed to read active plan from worktree_states for %s: %s", pid, exc)

        tasks_by_plan: dict[str, list[dict[str, Any]]] = {}
        for t in tasks_out:
            tasks_by_plan.setdefault(t["plan_id"], []).append(t)

        out: list[dict[str, Any]] = []
        for row in rows:
            plan_id = row["id"]
            raw_meta = row.get("metadata")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            raw_status = row.get("status") or meta.get("status")
            if raw_status in {"draft", "active", "archived"}:
                plan_status = raw_status
            elif active_plan_id and plan_id == active_plan_id:
                plan_status = "active"
            else:
                plan_status = "active" if not active_plan_id and not out else "draft"

            plan_tasks = tasks_by_plan.get(plan_id, [])
            steps = meta.get("steps") or [
                {
                    "key": t["step_key"],
                    "title": t["title"],
                    "depends_on": list(t["depends_on"]),
                    "scope": list(t["source_paths"]),
                    "acceptance_criteria": list(t["acceptance_criteria"]),
                }
                for t in plan_tasks
            ]
            linked = list(
                dict.fromkeys(
                    list(meta.get("linked_files") or [])
                    + [p for t in plan_tasks for p in t.get("source_paths") or []]
                )
            )
            fps = dict(meta.get("file_fingerprints") or {})
            for path in linked:
                if path not in fps:
                    ok, sha = safe_multi_root_file_fingerprint(roots, path)
                    if ok and sha:
                        fps[path] = sha
            out.append({
                "id": plan_id,
                "title": str(row.get("title") or plan_id),
                "goal": str(row.get("goal") or ""),
                "status": plan_status,
                "version": int(row.get("version") or 1),
                "external_ref": meta.get("external_ref") or row.get("external_ref"),
                "constraints": list(row.get("constraints") or []),
                "linked_files": linked,
                "file_fingerprints": fps,
                "steps": steps,
                "origin": classify_record_origin(row, provenance_status="VERIFIED"),
                "created_at": str(row.get("created_at") or utc_now()),
                "updated_at": str(row.get("updated_at") or row.get("created_at") or utc_now()),
            })
        return out

    def create_plan(self, req: CreatePlanRequest, project_arg: str | None = None) -> dict[str, Any]:
        raise person_act_refused()

    def update_plan(self, plan_id: str, req: UpdatePlanRequest, project_arg: str | None = None) -> dict[str, Any]:
        raise person_act_refused()

    def promote_plan(self, plan_id: str, req: PromotePlanRequest, project_arg: str | None = None) -> dict[str, Any]:
        raise person_act_refused()

    def _remember_proposed(self, pid: str, record: dict[str, Any]) -> dict[str, Any]:
        """Store a record through the Store, as proposed (a person confirms it in the workspace), on a note of its text."""
        from cairnmind.memory.secret_mask import (
            note_metadata,  # known secrets replaced in the note's indexed view (#182)
        )
        try:
            note_meta = note_metadata(self.store.settings, record["content"], {"origin": "cockpit"})
        except ValueError:
            raise HTTPException(503, "The saved secrets cannot be read, so nothing is stored.") from None
        record = {**record, "metadata": {**record["metadata"], "origin": "cockpit"}}
        # One transaction: a refused record leaves no note behind. Mark unreviewed cockpit drafts as degraded
        # evidence so evidence_states() never upgrades unlinked/unscoped proposals to anchored/VERIFIED.
        with (
            self.store.write_origin({
                "origin_client": "cockpit",
                "origin_session_id": "",
                "origin_history": "unarchived",
                "origin_evidence": "degraded",
            }),
            self.store.transaction() as tx,
        ):
            note = self.store.new_source(tx, pid, f"ui://record/{uuid4()}", record["content"], "manual", note_meta)
            return self.store._remember(tx, pid, record, [note["id"]])

    def create_task(self, req: CreateTaskRequest, project_arg: str | None = None) -> dict[str, Any]:
        self._require_writable()
        if req.status == "confirmed":
            raise person_act_refused()
        if req.plan_id:
            raise HTTPException(403, TASK_OF_A_PLAN_REFUSED)
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        step_key = (req.step_key or re.sub(r"[^a-z0-9]+", "-", req.title.lower()).strip("-") or uuid4().hex[:8])[:64]
        scope = [p.strip() for p in req.scope if p.strip()]
        metadata = {
            "scope": scope,
            "acceptance_criteria": [c.strip() for c in req.acceptance_criteria if c.strip()],
            "external_ref": req.external_ref.strip() if req.external_ref else None,
        }
        try:
            saved = self._remember_proposed(
                pid, {"kind": "task", "key": step_key, "content": req.title.strip(), "metadata": metadata},
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        rev = self._state_rev(pid)
        self.bus.publish(
            "state.updated",
            {"state_rev": rev, "reason": "task_created", "task_id": saved["id"]},
            project_id=pid,
        )
        return {
            "ok": True,
            "task": {
                "id": saved["id"],
                "step_key": step_key,
                "title": saved["content"],
                "plan_id": "standalone-drafts",
                "plan_title": "Standalone Quick Tasks",
                "status": saved["status"],
                "state": "todo",
                "version": saved["version"],
                "evidence_verified": 0,
                "evidence_total": max(1, len(scope)),
                "evidence_status": "UNVERIFIED",
                "test_gate": {"profile_name": "default", "status": "MISSING", "sha256_short": None, "run_id": None, "ran_at": None},
                "updated_at": saved["updated_at"],
                "claim_ids": [],
                "source_paths": scope,
                "depends_on": [],
                "acceptance_criteria": metadata["acceptance_criteria"],
                "origin": classify_record_origin(saved, provenance_status="UNVERIFIED"),
                "external_ref": metadata["external_ref"],
            },
            "state_rev": rev,
        }

    def create_fact(
        self,
        req: CreateFactRequest,
        project_arg: str | None = None,
        *,
        preferred_root: str | None = None,
    ) -> dict[str, Any]:
        self._require_writable()
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        root_path = canonical_disk_path(proj["root"])
        path = (req.source_path or "").strip()
        disk_sha = ""
        stored_path = ""
        matched_root: Path | None = None
        if path:
            roots = collect_project_roots(self.store, pid, root_path)
            pref_canon = (
                canonical_disk_path(preferred_root)
                if isinstance(preferred_root, str) and preferred_root.strip()
                else None
            )
            registered_roots = {r for r, _ in roots}
            target_status, rel_path, raw_bytes, found_root = _inspect_claim_target_with_root(
                roots, path, preferred_root=preferred_root
            )
            explicit_anchor = (
                (pref_canon is not None and pref_canon in registered_roots)
                or (
                    found_root is not None
                    and Path(path).is_absolute()
                    and found_root.is_dir()
                    and relative_path_within(Path(path), found_root) not in (None, ".")
                )
            )
            if target_status == "ok" and raw_bytes is not None:
                stored_path = rel_path
                disk_sha = _sha256_bytes(raw_bytes)
                matched_root = found_root
            elif target_status != "blocked" and rel_path:
                stored_path = rel_path
                if target_status in {"too_large", "io_error"} or (
                    target_status == "not_found" and explicit_anchor
                ):
                    matched_root = found_root
        quote = req.verbatim_quote.strip()
        line_end = max(req.line_start, req.line_end)
        metadata: dict[str, Any] = {
            "title": req.title.strip(),
            "source_path": stored_path,
            "line_start": req.line_start,
            "line_end": line_end,
            "evidence": quote,
            "recorded_sha256": disk_sha,
            "requires_person_confirmation": True,
        }
        if matched_root is not None:
            metadata["root"] = str(matched_root)
        try:
            saved = self._remember_proposed(
                pid, {"kind": req.kind, "key": req.key.strip(), "content": req.content.strip(), "metadata": metadata},
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        rev = self._state_rev(pid)
        self.bus.publish(
            "state.updated",
            {"state_rev": rev, "reason": "fact_created", "claim_id": saved["id"]},
            project_id=pid,
        )
        return {
            "ok": True,
            "claim": {
                "id": saved["id"],
                "kind": req.kind,
                "key": saved["key"],
                "title": metadata["title"],
                "content": saved["content"],
                "status": saved["status"],
                "provenance_status": "UNVERIFIED",
                "source_path": stored_path,
                "line_start": req.line_start,
                "line_end": line_end,
                "verbatim_quote": quote,
                "recorded_sha256": disk_sha,
                "current_disk_sha256": disk_sha,
                "quote_survives": None,
                "drift_kind": "MATCH",
                "updated_at": saved["updated_at"],
                "task_ids": [],
                "version": saved["version"],
                "origin": classify_record_origin(saved, provenance_status="UNVERIFIED"),
            },
            "state_rev": rev,
        }

    def _project_version_snapshot(
        self,
        entity_kind: str,
        raw_snap: dict[str, Any],
        *,
        pid: str,
        origin: dict[str, Any],
        root_path: Path,
        sources_by_id: dict[str, dict[str, Any]],
        bindings: Any,
        ignore_matcher: Any,
        project_roots: Sequence[tuple[Path, Any]] | None = None,
        imported_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Project a stored `plan_revisions` / `record_revisions` snapshot into a uniform UI DTO shape."""
        if entity_kind == "plan":
            plan_row = _as_dict(raw_snap.get("plan")) or raw_snap
            if "step_count" in plan_row and "steps" in plan_row:
                return dict(plan_row)
            tasks_val = raw_snap.get("tasks")
            raw_tasks = tasks_val if isinstance(tasks_val, list) else []
            pmeta = _as_dict(plan_row.get("metadata"))
            task_steps: list[dict[str, Any]] = []
            for t in raw_tasks:
                if not isinstance(t, dict):
                    continue
                tmeta = _as_dict(t.get("metadata"))
                task_steps.append({
                    "key": str(tmeta.get("step_key") or t.get("key") or t.get("id") or ""),
                    "title": str(t.get("content") or "")[:160],
                    "depends_on": list(tmeta.get("depends_on") or []),
                    "scope": list(tmeta.get("scope") or []),
                    "acceptance_criteria": list(tmeta.get("acceptance_criteria") or []),
                })
            raw_steps = pmeta.get("steps")
            steps = raw_steps if isinstance(raw_steps, list) and raw_steps else task_steps
            linked_files = list(
                dict.fromkeys(
                    list(pmeta.get("linked_files") or [])
                    + [
                        p
                        for s in steps
                        if isinstance(s, dict)
                        for p in (s.get("scope") or [])
                        if isinstance(p, str)
                    ]
                )
            )
            return {
                "id": str(plan_row.get("id") or ""),
                "title": str(plan_row.get("title") or ""),
                "goal": str(plan_row.get("goal") or ""),
                "status": str(plan_row.get("status") or pmeta.get("status") or "draft"),
                "version": int(plan_row.get("version") or 1),
                "external_ref": plan_row.get("external_ref") or pmeta.get("external_ref"),
                "constraints": list(plan_row.get("constraints") or pmeta.get("constraints") or []),
                "linked_files": linked_files,
                "steps": steps,
                "step_count": len(steps),
                "updated_at": str(plan_row.get("updated_at") or plan_row.get("created_at") or utc_now()),
                "origin": origin,
            }

        if entity_kind == "task":
            if "source_paths" in raw_snap and "metadata" not in raw_snap:
                return dict(raw_snap)
            meta = _as_dict(raw_snap.get("metadata"))
            return {
                "id": str(raw_snap.get("id") or ""),
                "step_key": str(meta.get("step_key") or raw_snap.get("key") or raw_snap.get("id") or ""),
                "title": str(raw_snap.get("content") or raw_snap.get("title") or "")[:160],
                "plan_id": str(meta.get("plan_ref") or "standalone-drafts"),
                "status": str(raw_snap.get("status") or "proposed"),
                "state": str(meta.get("state") or "todo"),
                "version": int(raw_snap.get("version") or 1),
                "updated_at": str(raw_snap.get("updated_at") or raw_snap.get("created_at") or utc_now()),
                "source_paths": list(meta.get("scope") or []),
                "depends_on": list(meta.get("depends_on") or []),
                "acceptance_criteria": list(meta.get("acceptance_criteria") or []),
                "origin": origin,
                "external_ref": meta.get("external_ref"),
            }

        if "verbatim_quote" in raw_snap and "metadata" not in raw_snap:
            return dict(raw_snap)
        meta = _as_dict(raw_snap.get("metadata"))
        rel_path, line_start, line_end, recorded_sha, _, disk_status, _, matched_root = (
            _resolve_claim_source_details_with_root(
                self.store,
                pid,
                raw_snap,
                sources_by_id,
                root_path,
                bindings=bindings,
                ignore_matcher=ignore_matcher,
                project_roots=project_roots,
                imported_ids=imported_ids,
            )
        )
        explicit_pref = preferred_claim_root(
            self.store,
            pid,
            raw_snap,
            sources_by_id,
            bindings=bindings,
            imported_ids=imported_ids,
        )
        carry_source_root = matched_root is not None and (disk_status != "not_found" or bool(explicit_pref))
        return {
            "id": str(raw_snap.get("id") or ""),
            "kind": str(raw_snap.get("kind") or "fact"),
            "key": str(raw_snap.get("key") or raw_snap.get("id") or ""),
            "title": _project_claim_title(raw_snap, meta),
            "content": str(raw_snap.get("content") or ""),
            "status": str(raw_snap.get("status") or "proposed"),
            "source_path": rel_path,
            "line_start": line_start,
            "line_end": line_end,
            "verbatim_quote": str(meta.get("evidence") or ""),
            "recorded_sha256": recorded_sha,
            **({"source_root": str(matched_root)} if carry_source_root else {}),
            "updated_at": str(raw_snap.get("updated_at") or raw_snap.get("created_at") or utc_now()),
            "version": int(raw_snap.get("version") or 1),
            "origin": origin,
        }

    def get_versions(
        self,
        entity_kind: str,
        entity_id: str,
        *,
        from_version: int | None = None,
        to_version: int | None = None,
        project_arg: str | None = None,
    ) -> dict[str, Any]:
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        root_path = canonical_disk_path(proj["root"])
        ignore_matcher = IgnoreMatcher(root_path) if root_path.is_dir() else None
        project_roots = collect_project_roots(self.store, pid, root_path, ignore_matcher)
        bindings = memory_bindings(self.store, pid)
        _, imported_ids = _effective_bindings_and_imported(self.store, pid, bindings, None)
        versions: list[dict[str, Any]] = []
        if entity_kind == "plan":
            rev_rows = db_find(
                self.store,
                "plan_revisions",
                {"project_id": pid, "plan_id": entity_id},
                order_by=[asc("version")],
            )
            for r in rev_rows:
                raw_wrapper = _as_dict(r.get("snapshot"))
                plan_snap = _as_dict(raw_wrapper.get("plan")) or raw_wrapper
                origin = classify_record_origin(plan_snap)
                projected = self._project_version_snapshot(
                    "plan",
                    raw_wrapper,
                    pid=pid,
                    origin=origin,
                    root_path=root_path,
                    sources_by_id={},
                    bindings=bindings,
                    ignore_matcher=ignore_matcher,
                )
                versions.append({
                    "version": int(r.get("version") or 1),
                    "timestamp": str(r.get("recorded_at") or utc_now()),
                    "reason": str(r.get("reason") or "save"),
                    "actor_type": "human" if origin["category"] == "HUMAN_REPO" else "agent",
                    "actor_label": origin["source_label"],
                    "origin": origin,
                    "audit_entry_id": None,
                    "summary": f"Plan revision v{r.get('version', 1)} ({r.get('reason', 'save')}).",
                    "snapshot": projected,
                })
        else:
            rev_rows = db_find(
                self.store,
                "record_revisions",
                {"project_id": pid, "record_id": entity_id},
                order_by=[asc("version")],
            )
            source_ids_set: set[str] = set()
            for r in rev_rows:
                snap_obj = _as_dict(r.get("snapshot"))
                for sid in snap_obj.get("source_ids") or []:
                    if isinstance(sid, str):
                        source_ids_set.add(sid)
                qref = _as_dict(_as_dict(snap_obj.get("metadata")).get("quote_ref"))
                qsid = qref.get("source_id")
                if isinstance(qsid, str) and qsid:
                    source_ids_set.add(qsid)
            source_ids = sorted(source_ids_set)
            source_rows = (
                db_find(
                    self.store,
                    "sources",
                    [is_in("id", source_ids)],
                    columns=["id", "uri", "kind", "sha256", "is_current", "metadata"],
                )
                if source_ids
                else []
            )
            sources_by_id = {row["id"]: row for row in source_rows}
            for r in rev_rows:
                raw_snap = _as_dict(r.get("snapshot"))
                origin = classify_record_origin(raw_snap)
                projected = self._project_version_snapshot(
                    entity_kind,
                    raw_snap,
                    pid=pid,
                    origin=origin,
                    root_path=root_path,
                    sources_by_id=sources_by_id,
                    bindings=bindings,
                    ignore_matcher=ignore_matcher,
                    project_roots=project_roots,
                    imported_ids=imported_ids,
                )
                versions.append({
                    "version": int(r.get("version") or 1),
                    "timestamp": str(r.get("recorded_at") or raw_snap.get("updated_at") or utc_now()),
                    "reason": "record_revision",
                    "actor_type": "human" if origin["category"] == "HUMAN_REPO" else "agent",
                    "actor_label": origin["source_label"],
                    "origin": origin,
                    "audit_entry_id": None,
                    "summary": f"Revision v{r.get('version', 1)}",
                    "snapshot": projected,
                })

        if not versions:
            snap = self.snapshot(pid)
            pool = snap.get("plans", []) if entity_kind == "plan" else snap["tasks"] if entity_kind == "task" else snap["claims"]
            found = next((item for item in pool if item["id"] == entity_id), None)
            if found is None:
                raise HTTPException(404, f"{entity_kind} not found: {entity_id}")
            origin = found.get("origin") or make_origin("ENGINE_VERIFIED", "verified")
            versions = [{
                "version": int(found.get("version") or 1),
                "timestamp": str(found.get("updated_at") or utc_now()),
                "reason": "current_state",
                "actor_type": "human" if origin["category"] == "HUMAN_REPO" else "agent",
                "actor_label": origin["source_label"],
                "origin": origin,
                "audit_entry_id": None,
                "summary": "Current state.",
                "snapshot": found,
            }]

        versions.sort(key=lambda v: v["version"])
        latest = versions[-1]["version"]
        to_v = to_version or latest
        from_v = from_version or (versions[-2]["version"] if len(versions) >= 2 else latest)
        from_entry = next((v for v in versions if v["version"] == from_v), versions[0])
        to_entry = next((v for v in versions if v["version"] == to_v), versions[-1])
        return {
            "entity_kind": entity_kind,
            "entity_id": entity_id,
            "current_version": latest,
            "from_version": from_entry["version"],
            "to_version": to_entry["version"],
            "versions": versions,
            "diff": compute_snapshot_diff(from_entry["snapshot"], to_entry["snapshot"]),
        }

    def clone_version_as_draft(
        self,
        entity_kind: str,
        entity_id: str,
        req: CloneVersionRequest,
        project_arg: str | None = None,
    ) -> dict[str, Any]:
        self._require_writable()
        if entity_kind == "plan":
            raise person_act_refused()
        history = self.get_versions(entity_kind, entity_id, project_arg=project_arg)
        chosen = next((v for v in history["versions"] if v["version"] == req.source_version), None)
        if chosen is None:
            raise HTTPException(404, f"Version v{req.source_version} not found")
        snap = chosen["snapshot"]
        meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
        suffix = req.title_suffix or f"(restored from v{req.source_version})"
        if entity_kind == "claim":
            raw_key = str(snap.get("key") or entity_id).strip() or entity_id
            key_suffix = f".v{req.source_version}-draft"
            draft_key = f"{raw_key[:max(1, 160 - len(key_suffix))]}{key_suffix}"
            title_base = str(snap.get("title") or meta.get("title") or snap.get("content") or entity_id)
            content_val = str(snap.get("content") or title_base or entity_id).strip() or entity_id
            raw_source_path = snap.get("source_path") if "source_path" in snap else meta.get("source_path")
            source_path = str(raw_source_path).strip()[:1024] if isinstance(raw_source_path, str) and raw_source_path.strip() else None
            quote_val = str(snap.get("verbatim_quote") if "verbatim_quote" in snap else (meta.get("evidence") or ""))[:4000]
            line_start, line_end = normalized_line_bounds({
                "line_start": snap.get("line_start", meta.get("line_start")),
                "line_end": snap.get("line_end", meta.get("line_end")),
            })
            pref_root = snap.get("source_root") or meta.get("root") or meta.get("worktree")
            if not (isinstance(pref_root, str) and pref_root.strip()) and chosen.get("reason") == "current_state":
                proj_row = self._resolve_project(project_arg)
                rec = db_find_one(self.store, "records", {"id": entity_id, "project_id": proj_row["id"]})
                if rec is not None:
                    pref_root = preferred_claim_root(self.store, proj_row["id"], rec)
            created = self.create_fact(
                CreateFactRequest(
                    kind=(
                        "decision"
                        if snap.get("kind") == "decision"
                        else "constraint"
                        if snap.get("kind") == "constraint"
                        else "fact"
                    ),
                    key=draft_key,
                    title=_clamp_with_suffix(title_base, suffix, 300),
                    content=content_val[:4000],
                    source_path=source_path,
                    line_start=line_start,
                    line_end=line_end,
                    verbatim_quote=quote_val,
                ),
                project_arg=project_arg,
                preferred_root=str(pref_root).strip() if isinstance(pref_root, str) and pref_root.strip() else None,
            )
            return {
                "ok": True,
                "source_version": req.source_version,
                "draft_claim": created["claim"],
                "state_rev": created["state_rev"],
            }
        title_base = str(snap.get("title") or snap.get("content") or meta.get("title") or entity_id)
        raw_scope = snap.get("source_paths") if "source_paths" in snap else meta.get("scope")
        raw_criteria = snap.get("acceptance_criteria") if "acceptance_criteria" in snap else meta.get("acceptance_criteria")
        raw_ext_ref = snap.get("external_ref") if "external_ref" in snap else meta.get("external_ref")
        ext_ref = str(raw_ext_ref).strip()[:256] if isinstance(raw_ext_ref, str) and raw_ext_ref.strip() else None
        created = self.create_task(
            CreateTaskRequest(
                title=_clamp_with_suffix(title_base, suffix, 500),
                external_ref=ext_ref,
                scope=[str(p) for p in (raw_scope or []) if isinstance(p, str)],
                acceptance_criteria=[str(c) for c in (raw_criteria or []) if isinstance(c, str)],
                status="draft",
            ),
            project_arg=project_arg,
        )
        return {
            "ok": True,
            "source_version": req.source_version,
            "draft_task": created["task"],
            "state_rev": created["state_rev"],
        }
