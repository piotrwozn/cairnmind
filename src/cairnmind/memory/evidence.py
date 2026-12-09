"""Whether a record's evidence still exists in current memory.

The state is derived when it is read and never stored: a source can change or
disappear without any write to the records that cite it, and a stored value would
go stale, change the portable state hash and travel wrongly to another machine.

- ``anchored``: at least one supporting source still stands. A file version stands
  when it is current, or when identical content is current at the same address or,
  after a move or rename, at another address of the project. Notes, conversations,
  plan snapshots and check outputs are statements made once and always stand.
- ``evidence_replaced``: no supporting version stands and at least one supporting
  file has different content now; other supporting files may be gone
  (``sources_gone``). ``quote_survives`` says whether the passage quoted when the
  record was written still occurs in the changed file. It is ``None`` when no quote
  was stored or when the stored quote does not occur in the cited version.
- ``orphaned``: no supporting source has a current version at all.
- ``unverified``: the record rests on file snapshots imported from another machine,
  and the local files have not been indexed yet, so nothing can be said; or it rests only on
  sources imported from a published memory directory (``unverified_by: published_elsewhere``),
  which were seen on another machine and never here. Once `memory import-commit` compared such a
  file source with the code of a commit (#172), it stands or is gone like a local one: anchored when
  the quoted passage (or, without one, the same content) is there, orphaned when it is not.
- ``degraded``: an external client's session (whose conversation Cairnmind cannot read)
  wrote the record, or the record rests only on sources such a session wrote; or the built-in
  agent wrote it, or the text it rests on, after a third-party MCP tool result in its session
  (``degraded_by: third_party_tool``). It is never ``anchored``, whatever its sources: nothing it
  says has been verified.

The state is only as fresh as the last indexing of the project's files.
"""
from __future__ import annotations

import sys
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import unquote

from cairnmind.memory.memory_paths import (
    bound_metadata,
    foreign_memory_bindings,
    has_control_chars,
    imported_source_ids,
    is_file_backed_source,
    memory_bindings,
    normalize_file_uri_path,
    origin_relative_parts,
    record_is_imported,
    source_expected_sha256,
)
from cairnmind.pal.path_spelling import canonical_disk_path, path_within, same_path
from cairnmind.storage.storage_query import db_find, eq, is_in, is_null
from cairnmind.store import anchored_external_origin, degraded_origin, is_synthetic_external_wrapper

STATES = ("anchored", "evidence_replaced", "orphaned", "unverified", "degraded")
_FILE_KINDS = ("code", "document", "file")


def _metadata(row):
    from cairnmind.agents.retrieval import json_value
    value = json_value(row.get("metadata"), {})
    return value if isinstance(value, dict) else {}


def _text(source):
    from cairnmind.agents.agent import source_text
    return source_text(source)


def _is_audit(source):
    # A review adds its own audit note as a source. The note says that someone reviewed
    # the record, not why the record is true, so it cannot keep a record anchored. A review
    # published elsewhere (#170) neither anchors a record nor counts against it either.
    return ((str(source.get("uri", "")).startswith("review://")
             and _metadata(source).get("origin") == "local_user_review")
            # The note of a command line confirmation, or of an evaluation's seed (#177): the same kind of note.
            or _metadata(source).get("origin") in ("cli_person", "evaluation_seed")
            or (str(source.get("uri", "")).startswith("heal://")
                and _metadata(source).get("origin") == "quote_self_healing")
            or (source.get("kind") == "published" and _metadata(source).get("origin") == "publication_review"))


def _load_binding_ctx(
    store,
    project_id: str,
    cache: dict[str, Any] | None = None,
    *,
    has_imported: bool = False,
) -> tuple[list[Any], list[Any], set[str]]:
    if cache is not None and "ctx" in cache:
        return cache["ctx"]
    imp = imported_source_ids(store, project_id)
    if imp or has_imported:
        all_b = memory_bindings(store, project_id)
        for_b = foreign_memory_bindings(store, project_id, bindings=all_b) if all_b else []
    else:
        all_b, for_b = [], []
    ctx = (all_b, for_b, imp)
    if cache is not None:
        cache["ctx"] = ctx
    return ctx


def _canon_root_str(val: Any) -> str | None:
    if not isinstance(val, str) or not val.strip() or "\x00" in val or not _is_os_absolute(val.strip()):
        return None
    return str(canonical_disk_path(val)) if Path(val).is_absolute() else val


def _same_path_val(a: str, b: str) -> bool:
    if Path(a).is_absolute() and Path(b).is_absolute():
        return same_path(a, b)
    return a.strip().replace("\\", "/").casefold() == b.strip().replace("\\", "/").casefold()


def _under_meta_root(abs_path: str, m_root: str) -> bool:
    if origin_relative_parts(abs_path, m_root) is not None:
        return True
    return (
        Path(abs_path).is_absolute()
        and Path(m_root).is_absolute()
        and path_within(canonical_disk_path(abs_path), canonical_disk_path(m_root))
    )


def _source_cand_path_and_blocked(source: dict[str, Any]) -> tuple[str | None, bool]:
    meta = _metadata(source)
    meta_root = meta.get("root")
    if meta_root is not None and (
        not isinstance(meta_root, str)
        or has_control_chars(meta_root)
        or (meta_root.strip() and not _is_os_absolute(meta_root.strip()))
    ):
        return None, True
    meta_path = meta.get("path")
    if meta_path is not None and (not isinstance(meta_path, str) or has_control_chars(meta_path)):
        return None, True
    raw_uri = source.get("uri")
    if raw_uri is not None and (not isinstance(raw_uri, str) or has_control_chars(raw_uri)):
        return None, True

    if isinstance(meta_path, str) and meta_path.strip():
        if "://" in meta_path:
            if has_control_chars(unquote(meta_path)):
                return None, True
            m_val = normalize_file_uri_path(meta_path)
            if m_val is None:
                return None, True
        else:
            m_val = meta_path.strip()

        if isinstance(raw_uri, str) and raw_uri.strip():
            if "://" in raw_uri:
                if has_control_chars(unquote(raw_uri)):
                    return None, True
                u_val = normalize_file_uri_path(raw_uri)
                if u_val is None:
                    return None, True
            else:
                u_val = raw_uri.strip()
            m_abs = _is_os_absolute(m_val)
            u_abs = _is_os_absolute(u_val)
            if m_abs and u_abs:
                if not _same_path_val(m_val, u_val):
                    return None, True
            elif m_abs != u_abs:
                abs_v, rel_v = (m_val, u_val) if m_abs else (u_val, m_val)
                rel_norm = PurePosixPath(rel_v.strip().replace("\\", "/"))
                if (
                    rel_norm.is_absolute()
                    or not rel_norm.parts
                    or ".." in rel_norm.parts
                    or rel_norm.as_posix() == "."
                ):
                    return None, True
                if not (isinstance(meta_root, str) and meta_root.strip()):
                    return None, True
                orig_parts = origin_relative_parts(abs_v, meta_root)
                if orig_parts is not None:
                    if tuple(p.casefold() for p in orig_parts) != tuple(p.casefold() for p in rel_norm.parts):
                        return None, True
                elif Path(abs_v).is_absolute() and Path(meta_root).is_absolute():
                    if not same_path(canonical_disk_path(Path(meta_root) / rel_norm), canonical_disk_path(abs_v)):
                        return None, True
                else:
                    return None, True
            elif (
                PurePosixPath(m_val.replace("\\", "/")).as_posix()
                != PurePosixPath(u_val.replace("\\", "/")).as_posix()
            ):
                return None, True
        if _is_os_absolute(m_val) and isinstance(meta_root, str) and meta_root.strip() and not _under_meta_root(m_val, meta_root):
            return None, True
        return m_val, False

    if not isinstance(raw_uri, str) or not raw_uri.strip():
        return None, False
    if "://" in raw_uri:
        decoded = normalize_file_uri_path(raw_uri)
        if decoded is not None:
            if _is_os_absolute(decoded) and isinstance(meta_root, str) and meta_root.strip() and not _under_meta_root(decoded, meta_root):
                return None, True
            return decoded, False
        if has_control_chars(unquote(raw_uri)):
            return None, True
        return None, False
    u_stripped = raw_uri.strip()
    if _is_os_absolute(u_stripped) and isinstance(meta_root, str) and meta_root.strip() and not _under_meta_root(u_stripped, meta_root):
        return None, True
    return u_stripped, False


def _source_cand_path(source: dict[str, Any]) -> str | None:
    return _source_cand_path_and_blocked(source)[0]


def _is_os_absolute(path: str) -> bool:
    win = PureWindowsPath(path)
    return (
        Path(path).is_absolute()
        or PurePosixPath(path).is_absolute()
        or win.is_absolute()
        or bool(win.drive)
        or bool(win.root)
    )


def _has_unresolvable_scheme_uri(source: dict[str, Any]) -> bool:
    raw_uri = source.get("uri")
    return isinstance(raw_uri, str) and "://" in raw_uri and normalize_file_uri_path(raw_uri) is None


def _safe_rel_source_path(source: dict[str, Any], cand_path: str | None) -> str | None:
    if cand_path is None and _has_unresolvable_scheme_uri(source):
        return None
    meta = _metadata(source)
    candidates: list[Any] = []
    if isinstance(cand_path, str) and cand_path.strip():
        if _is_os_absolute(cand_path):
            return None
        if "://" not in cand_path:
            candidates.append(cand_path)
    candidates.append(meta.get("relative_path"))
    for key in ("evidence_ref", "portable_ref"):
        ref_val = meta.get(key)
        if isinstance(ref_val, dict):
            candidates.append(ref_val.get("file_path"))
    for cand in candidates:
        if not isinstance(cand, str) or "\x00" in cand or not cand.strip():
            continue
        raw = cand.strip().replace("\\", "/")
        win_r = PureWindowsPath(raw)
        pos_r = PurePosixPath(raw)
        if (
            pos_r.is_absolute()
            or win_r.is_absolute()
            or bool(win_r.drive)
            or not pos_r.parts
            or pos_r.as_posix() == "."
            or ".." in pos_r.parts
        ):
            continue
        return pos_r.as_posix()
    return None


def _resolve_rel_owner_root(
    store,
    project_id: str,
    source_id: str,
    source: dict[str, Any],
    *,
    imported: set[str],
    eff_b: list[Any],
    binding_cache: dict[str, Any] | None,
) -> str | None:
    metadata = _metadata(source)
    root_val = metadata.get("root")
    if eff_b:
        bound_r = bound_metadata(store, project_id, {"root": root_val}, bindings=eff_b).get("root")
        root_val = bound_r or root_val
    if isinstance(root_val, str) and root_val:
        return _canon_root_str(root_val)
    if source_id in imported and eff_b:
        locals_ = {str(canonical_disk_path(local)) for _, local in eff_b}
        if len(locals_) == 1:
            return next(iter(locals_))
    regs = _load_registered_roots(store, project_id, binding_cache)
    if len(regs) == 1:
        return regs[0][1]
    return None


def _load_registered_roots(
    store,
    project_id: str,
    cache: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    if cache is not None and "reg_roots" in cache:
        return cache["reg_roots"]
    raw_roots = [
        row["path"]
        for row in db_find(store, "project_roots", {"project_id": project_id}, columns=("path",))
        if isinstance(row.get("path"), str) and row["path"].strip()
    ]
    if not raw_roots:
        raw_roots = [
            row["root"]
            for row in db_find(store, "projects", [eq("id", project_id), is_null("removed_at")], columns=("root",), limit=1)
            if isinstance(row.get("root"), str) and row["root"].strip()
        ]
    seen: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for raw_r in raw_roots:
        canon_r = str(canonical_disk_path(raw_r)) if Path(raw_r).is_absolute() else raw_r
        if canon_r in seen:
            continue
        seen.add(canon_r)
        pairs.append((raw_r, canon_r))
    pairs.sort(key=lambda item: (-len(Path(item[1]).parts), item[1]))
    if cache is not None:
        cache["reg_roots"] = pairs
    return pairs


def _match_reg_root(cand_path: str | None, reg_roots: list[tuple[str, str]]) -> str | None:
    if not isinstance(cand_path, str) or not cand_path or not Path(cand_path).is_absolute():
        return None
    canon_fs = str(canonical_disk_path(cand_path))
    for raw_r, canon_r in reg_roots:
        if (
            origin_relative_parts(cand_path, raw_r) is not None
            or origin_relative_parts(canon_fs, canon_r) is not None
        ):
            return canon_r
    return None


def _file_verdicts(store, project_id, stale, *, binding_cache: dict[str, Any] | None = None):
    """Classify non-current file sources with a fixed number of queries, whatever their count."""
    from cairnmind.storage.sql import json_text
    all_b, for_b, full_imp = _load_binding_ctx(store, project_id, binding_cache)
    imported = full_imp & set(stale)
    addresses = {}
    blocked_ids: set[str] = set()
    for source_id, source in stale.items():
        raw_uri = source.get("uri")
        cand_path, is_blocked = _source_cand_path_and_blocked(source)
        if is_blocked:
            blocked_ids.add(source_id)
            addresses[source_id] = []
            continue
        eff_b = all_b if source_id in imported else for_b
        bound_val = (
            bound_metadata(store, project_id, {"path": cand_path}, bindings=eff_b).get("path")
            if (eff_b and isinstance(cand_path, str) and cand_path)
            else None
        )
        # Once a binding maps a source path onto a local root, keep only the mapped local path
        # so multi-worktree projects never inspect another registered worktree's copy (#766).
        if isinstance(bound_val, str) and bound_val and bound_val != cand_path:
            canon_local = str(canonical_disk_path(bound_val)) if Path(bound_val).is_absolute() else bound_val
            addresses[source_id] = list(dict.fromkeys((bound_val, canon_local)))
        else:
            uris: list[str] = []
            rel_path = (
                _safe_rel_source_path(source, cand_path)
                if (cand_path is None or not _is_os_absolute(cand_path))
                else None
            )
            if rel_path:
                owner_root = _resolve_rel_owner_root(
                    store,
                    project_id,
                    source_id,
                    source,
                    imported=imported,
                    eff_b=eff_b,
                    binding_cache=binding_cache,
                )
                if owner_root and Path(owner_root).is_absolute():
                    full_local = Path(owner_root) / PurePosixPath(rel_path)
                    uris.append(str(full_local))
                    uris.append(str(canonical_disk_path(full_local)))
            if isinstance(cand_path, str) and cand_path:
                uris.append(cand_path)
                if Path(cand_path).is_absolute():
                    uris.append(str(canonical_disk_path(cand_path)))
            if isinstance(raw_uri, str) and raw_uri:
                uris.append(raw_uri)
            addresses[source_id] = list(dict.fromkeys(uris))
    keys = sorted({json_text([project_id, uri]) for uris in addresses.values() for uri in uris})
    # current_key is the unique index the store keeps for "the current version at this address".
    current = {
        row["current_key"]: row
        for row in db_find(
            store,
            "sources",
            [is_in("current_key", keys), eq("is_current", True)],
            columns=("id", "kind", "uri", "sha256", "current_key", "metadata"),
        )
        if not (row.get("id") in full_imp and is_file_backed_source(row))
    } if keys else {}
    verdicts, unmatched = {}, {}
    for source_id, source in stale.items():
        if source_id in blocked_ids:
            verdicts[source_id] = ("gone", None)
            continue
        found = next((current[key] for key in (json_text([project_id, uri]) for uri in addresses[source_id])
                      if key in current), None)
        if found is None:
            unmatched[source_id] = source
        elif found.get("sha256") == source_expected_sha256(source):
            verdicts[source_id] = ("current", None)
        else:
            verdicts[source_id] = ("replaced", found["id"])
    if unmatched:
        # A moved or renamed file keeps its content: identical current content elsewhere in the
        # same root still stands. Another worktree's copy of the file is not this evidence.
        def home(source_id, source):
            cand_path, is_blocked = _source_cand_path_and_blocked(source)
            if is_blocked:
                return None
            eff_b = all_b if source_id in imported else for_b
            if cand_path is None:
                if _safe_rel_source_path(source, None) is None:
                    return None
                return _resolve_rel_owner_root(
                    store,
                    project_id,
                    source_id,
                    source,
                    imported=imported,
                    eff_b=eff_b,
                    binding_cache=binding_cache,
                )
            metadata = _metadata(source)
            root_val = metadata.get("root")
            if eff_b:
                bound_r = bound_metadata(store, project_id, {"root": root_val}, bindings=eff_b).get("root")
                root_val = bound_r or root_val
            if isinstance(root_val, str) and root_val:
                return _canon_root_str(root_val)
            if eff_b and isinstance(cand_path, str) and cand_path:
                for origin, local in eff_b:
                    if origin_relative_parts(cand_path, origin) is not None:
                        return _canon_root_str(str(local))
            if Path(cand_path).is_absolute():
                matched = _match_reg_root(cand_path, _load_registered_roots(store, project_id, binding_cache))
                if matched is not None:
                    return matched
            if not _is_os_absolute(cand_path) and _safe_rel_source_path(source, cand_path) is not None:
                return _resolve_rel_owner_root(
                    store,
                    project_id,
                    source_id,
                    source,
                    imported=imported,
                    eff_b=eff_b,
                    binding_cache=binding_cache,
                )
            return None

        hashes = sorted({h for source in unmatched.values() if (h := source_expected_sha256(source))})
        moved = {
            (row["sha256"], _canon_root_str(_metadata(row).get("root")))
            for row in db_find(
                store,
                "sources",
                [eq("project_id", project_id), eq("is_current", True), is_in("kind", _FILE_KINDS), is_in("sha256", hashes)],
                columns=("id", "kind", "uri", "sha256", "metadata"),
            )
            if not (row.get("id") in full_imp and is_file_backed_source(row))
        } if hashes else set()
        indexed = None
        for source_id, source in unmatched.items():
            home_root = home(source_id, source)
            expected_sha = source_expected_sha256(source)
            if home_root is not None and expected_sha and (expected_sha, home_root) in moved:
                verdicts[source_id] = ("current", None)
                continue
            if source_id in imported and is_file_backed_source(source):
                if indexed is None:
                    indexed = any(
                        row.get("id") not in full_imp and is_file_backed_source(row)
                        for row in db_find(
                            store,
                            "sources",
                            [eq("project_id", project_id), eq("is_current", True), is_in("kind", _FILE_KINDS)],
                            columns=("id", "kind", "uri", "metadata"),
                        )
                    )
                if not indexed:
                    verdicts[source_id] = ("pending", None)
                    continue
            verdicts[source_id] = ("gone", None)
    return verdicts


def _symbol_and_comment_states(store, project_id, records, cited_sources, verdicts, *, binding_cache: dict[str, Any] | None = None):
    """Derive symbol_state / symbol_change (#411) and comment_state (#412) in one bulk query."""
    from cairnmind.memory.symbol_anchor import find_symbol_in_analysis, posix_path, validate_symbol_anchor
    from cairnmind.scip.parsing import analyze_code

    all_b, for_b, imported = _load_binding_ctx(store, project_id, binding_cache)
    anchors: dict[str, dict] = {}
    comments: dict[str, dict] = {}
    wanted_paths: set[str] = set()
    replacement_ids: set[str] = set()

    def _add_wanted(rel_path: str, is_imp: bool) -> None:
        wanted_paths.add(rel_path)
        if sys.platform == "darwin" or is_imp:
            wanted_paths.add(unicodedata.normalize("NFC", rel_path))
            wanted_paths.add(unicodedata.normalize("NFD", rel_path))

    for record in records:
        own = _metadata(record)
        rec_is_imp = record_is_imported(record, imported)
        anchor = validate_symbol_anchor(own.get("symbol_anchor"))
        if anchor is not None:
            anchors[record["id"]] = anchor
            _add_wanted(anchor["path"], rec_is_imp)
        comment = own.get("comment_anchor")
        if (isinstance(comment, dict) and isinstance(comment.get("tag"), str)
                and isinstance(comment.get("path"), str) and isinstance(comment.get("text_sha256"), str)):
            clean_comment = {**comment, "path": posix_path(comment["path"])}
            comments[record["id"]] = clean_comment
            if clean_comment["path"]:
                _add_wanted(clean_comment["path"], rec_is_imp)
        if record["id"] in anchors or record["id"] in comments:
            for source_id in record.get("source_ids") or []:
                if isinstance(source_id, str) and source_id in verdicts:
                    _, repl = verdicts[source_id]
                    if isinstance(repl, str):
                        replacement_ids.add(repl)

    if not anchors and not comments:
        return {}

    current_rows = db_find(
        store,
        "sources",
        [
            eq("project_id", project_id),
            eq("is_current", True),
            is_in("kind", _FILE_KINDS),
            is_in("metadata.relative_path", sorted(wanted_paths)),
        ],
        columns=("id", "uri", "kind", "sha256", "created_at", "metadata"),
    ) if wanted_paths else []

    by_rel_root: dict[tuple[str, str], dict] = {}
    by_rel: dict[str, dict] = {}
    by_id: dict[str, dict] = {}
    roots_for_rel: dict[str, set[str]] = {}
    by_rel_root_nfc: dict[tuple[str, str], dict] = {}
    by_rel_nfc: dict[str, dict] = {}
    roots_for_rel_nfc: dict[str, set[str]] = {}

    def register_current(row):
        if row.get("id") in imported and is_file_backed_source(row):
            return
        if _source_cand_path_and_blocked(row)[1] or _has_unresolvable_scheme_uri(row):
            return
        by_id[row["id"]] = row
        meta = _metadata(row)
        rel = meta.get("relative_path")
        if isinstance(rel, str) and rel.strip():
            norm = posix_path(rel)
            nfc_norm = unicodedata.normalize("NFC", norm)
            by_rel.setdefault(norm, row)
            by_rel_nfc.setdefault(nfc_norm, row)
            root = meta.get("root")
            if isinstance(root, str) and root.strip() and "\x00" not in root and Path(root).is_absolute():
                canon_r = str(canonical_disk_path(root))
                by_rel_root[(norm, root)] = row
                by_rel_root[(norm, canon_r)] = row
                roots_for_rel.setdefault(norm, set()).add(canon_r)
                by_rel_root_nfc[(nfc_norm, root)] = row
                by_rel_root_nfc[(nfc_norm, canon_r)] = row
                roots_for_rel_nfc.setdefault(nfc_norm, set()).add(canon_r)

    for row in current_rows:
        register_current(row)
    missing_repl = sorted(replacement_ids - set(by_id))
    if missing_repl:
        for row in db_find(
                store,
                "sources",
                [is_in("id", missing_repl), eq("is_current", True)],
                columns=("id", "uri", "kind", "sha256", "created_at", "metadata")):
            if row.get("project_id", project_id) == project_id:
                register_current(row)

    parsed_cache: dict[str, dict | None] = {}

    def analysis_for(source_row, fallback_rel: str) -> dict | None:
        sid = source_row["id"]
        if sid in parsed_cache:
            return parsed_cache[sid]
        meta = _metadata(source_row)
        analysis = meta.get("analysis") if isinstance(meta.get("analysis"), dict) else None
        has_hashes = bool(
            analysis
            and (
                any(isinstance(sym.get("body_hash"), str) for sym in (analysis.get("symbols") or []))
                or "tagged_comments" in analysis
            )
        )
        if not has_hashes:
            full = store.get_source(sid)
            rel = meta.get("relative_path") or fallback_rel or source_row.get("uri") or ""
            analysis = analyze_code(Path(str(rel)), str(full.get("content") or ""))
        parsed_cache[sid] = analysis
        return analysis

    def current_for(record, target_path: str):
        own = _metadata(record)
        preferred_roots: list[str] = []
        seen_pref: set[str] = set()

        def _add_pref(candidate: object) -> None:
            if (
                not isinstance(candidate, str)
                or not candidate.strip()
                or "\x00" in candidate
                or not Path(candidate).is_absolute()
            ):
                return
            canon = str(canonical_disk_path(candidate))
            for item in (candidate, canon):
                if item not in seen_pref:
                    seen_pref.add(item)
                    preferred_roots.append(item)

        eff_rec_b = all_b if (all_b and record_is_imported(record, imported)) else for_b
        scope_own = bound_metadata(store, project_id, own, bindings=eff_rec_b) if eff_rec_b else own
        for field in ("root", "worktree", "worktree_root"):
            rec_val = scope_own.get(field)
            if rec_val is None:
                continue
            if not isinstance(rec_val, str) or has_control_chars(rec_val):
                return None
            if rec_val.strip():
                if not Path(rec_val).is_absolute():
                    return None
                _add_pref(rec_val)
        unmapped_foreign = False
        has_valid_local_source = False
        for source_id in record.get("source_ids") or []:
            src = cited_sources.get(source_id)
            if src is not None:
                cand_path, is_blocked = _source_cand_path_and_blocked(src)
                if is_blocked:
                    unmapped_foreign = True
                    continue
                if cand_path is None:
                    if src.get("kind") in _FILE_KINDS:
                        if _has_unresolvable_scheme_uri(src):
                            unmapped_foreign = True
                        else:
                            s_meta = _metadata(src)
                            eff_src_b = all_b if (all_b and source_id in imported) else for_b
                            if isinstance(s_meta.get("root"), str) and s_meta.get("root"):
                                target_root = (
                                    bound_metadata(store, project_id, {"root": s_meta.get("root")}, bindings=eff_src_b).get("root")
                                    if eff_src_b
                                    else s_meta.get("root")
                                )
                                if isinstance(target_root, str) and Path(target_root).is_absolute() and (
                                    _match_reg_root(target_root, _load_registered_roots(store, project_id, binding_cache))
                                    is not None
                                ):
                                    _add_pref(target_root)
                                    has_valid_local_source = True
                                else:
                                    unmapped_foreign = True
                            elif _safe_rel_source_path(src, None) is not None:
                                if source_id in imported and eff_src_b:
                                    locals_ = {str(canonical_disk_path(local)) for _, local in eff_src_b}
                                    if len(locals_) == 1:
                                        _add_pref(next(iter(locals_)))
                                        has_valid_local_source = True
                                    else:
                                        unmapped_foreign = True
                                else:
                                    regs = _load_registered_roots(store, project_id, binding_cache)
                                    if len(regs) != 1:
                                        unmapped_foreign = True
                                    else:
                                        has_valid_local_source = True
                    continue
                s_meta = _metadata(src)
                eff_src_b = all_b if (all_b and source_id in imported) else for_b
                if isinstance(s_meta.get("root"), str) and s_meta.get("root"):
                    target_root = (
                        bound_metadata(store, project_id, {"root": s_meta.get("root")}, bindings=eff_src_b).get("root")
                        if eff_src_b
                        else s_meta.get("root")
                    )
                    if isinstance(target_root, str) and Path(target_root).is_absolute() and (
                        _match_reg_root(target_root, _load_registered_roots(store, project_id, binding_cache))
                        is not None
                    ):
                        _add_pref(target_root)
                        has_valid_local_source = True
                    else:
                        unmapped_foreign = True
                else:
                    matched_b = False
                    if eff_src_b and isinstance(cand_path, str) and cand_path:
                        for origin, local in eff_src_b:
                            if origin_relative_parts(cand_path, origin) is not None:
                                _add_pref(str(local))
                                matched_b = True
                                has_valid_local_source = True
                                break
                    if not matched_b and isinstance(cand_path, str) and cand_path:
                        if Path(cand_path).is_absolute():
                            matched_root = _match_reg_root(
                                cand_path,
                                _load_registered_roots(store, project_id, binding_cache),
                            )
                            if matched_root is not None:
                                _add_pref(matched_root)
                                has_valid_local_source = True
                            else:
                                unmapped_foreign = True
                        elif _is_os_absolute(cand_path):
                            unmapped_foreign = True
                        else:
                            if source_id in imported and eff_src_b:
                                locals_ = {str(canonical_disk_path(local)) for _, local in eff_src_b}
                                if len(locals_) == 1:
                                    _add_pref(next(iter(locals_)))
                                    has_valid_local_source = True
                                else:
                                    unmapped_foreign = True
                            else:
                                regs = _load_registered_roots(store, project_id, binding_cache)
                                if len(regs) != 1:
                                    unmapped_foreign = True
                                else:
                                    has_valid_local_source = True

        if not preferred_roots and not unmapped_foreign and record_is_imported(record, imported) and all_b:
            locals_ = {str(canonical_disk_path(local)) for _, local in all_b}
            if len(locals_) == 1:
                _add_pref(next(iter(locals_)))
            else:
                unmapped_foreign = True

        if unmapped_foreign and not has_valid_local_source:
            return None

        def _matches_preferred(row: dict) -> bool:
            if not preferred_roots:
                return not unmapped_foreign
            r_meta = _metadata(row)
            eff_row_b = all_b if (all_b and row.get("id") in imported) else for_b
            cands: list[Any] = (
                [bound_metadata(store, project_id, {"root": r_meta.get("root")}, bindings=eff_row_b).get("root")]
                if eff_row_b
                else [r_meta.get("root")]
            )
            if any(
                v is not None and (not isinstance(v, str) or has_control_chars(v) or (v.strip() and not Path(v).is_absolute()))
                for v in cands
            ):
                return False
            str_cands = [v for v in cands if isinstance(v, str) and v.strip()]
            if not str_cands:
                return True
            expanded = {
                item
                for c in str_cands
                for item in (c, str(canonical_disk_path(c)))
            }
            return bool(expanded & seen_pref)

        def _find_with_map(key: str, *, use_nfc: bool) -> dict | None:
            rel_root_map = by_rel_root_nfc if use_nfc else by_rel_root
            rel_map = by_rel_nfc if use_nfc else by_rel
            rel_roots_map = roots_for_rel_nfc if use_nfc else roots_for_rel
            for root in preferred_roots:
                hit = rel_root_map.get((key, root))
                if hit is not None:
                    return hit

            # Fall back to the replacement source ID if the cited file was updated in place.
            for source_id in record.get("source_ids") or []:
                if source_id in verdicts:
                    _, repl = verdicts[source_id]
                    if isinstance(repl, str) and repl in by_id and _matches_preferred(by_id[repl]):
                        repl_row = by_id[repl]
                        repl_rel = posix_path(_metadata(repl_row).get("relative_path") or "")
                        if repl_rel:
                            cmp_repl = unicodedata.normalize("NFC", repl_rel) if use_nfc else repl_rel
                            if cmp_repl == key:
                                return repl_row
                        else:
                            cited_src = cited_sources.get(source_id)
                            cited_rel = (
                                posix_path(_metadata(cited_src).get("relative_path") or "")
                                if cited_src is not None
                                else ""
                            )
                            cmp_cited = unicodedata.normalize("NFC", cited_rel) if use_nfc else cited_rel
                            if not cited_rel or cmp_cited == key:
                                return repl_row
                src = cited_sources.get(source_id)
                if src is not None and src.get("is_current") and src.get("kind") in _FILE_KINDS:
                    meta = _metadata(src)
                    src_rel = posix_path(meta.get("relative_path") or "")
                    cmp_rel = unicodedata.normalize("NFC", src_rel) if use_nfc else src_rel
                    if cmp_rel == key and _matches_preferred(src):
                        return src
            if preferred_roots or unmapped_foreign:
                return None
            if len(rel_roots_map.get(key, ())) <= 1:
                return rel_map.get(key)
            return None

        if sys.platform == "darwin":
            return _find_with_map(unicodedata.normalize("NFC", target_path), use_nfc=True)
        exact = _find_with_map(target_path, use_nfc=False)
        if exact is not None:
            return exact
        if record_is_imported(record, imported):
            return _find_with_map(unicodedata.normalize("NFC", target_path), use_nfc=True)
        return None

    def cited_commit_for(record) -> str | None:
        own = _metadata(record)
        qref = own.get("quote_ref")
        if isinstance(qref, dict):
            qcommit = qref.get("commit_sha")
            if isinstance(qcommit, str) and qcommit:
                return qcommit
            qsid = qref.get("source_id")
            if isinstance(qsid, str):
                qsrc = cited_sources.get(qsid)
                if qsrc is not None and qsrc.get("kind") in _FILE_KINDS:
                    commit = _metadata(qsrc).get("git_commit")
                    if isinstance(commit, str) and commit:
                        return commit
        file_srcs: list[dict] = []
        for source_id in record.get("source_ids") or []:
            src = cited_sources.get(source_id)
            if src is not None and src.get("kind") in _FILE_KINDS:
                file_srcs.append(src)
        for src in reversed(file_srcs):
            if src.get("is_current"):
                commit = _metadata(src).get("git_commit")
                if isinstance(commit, str) and commit:
                    return commit
        for src in reversed(file_srcs):
            commit = _metadata(src).get("git_commit")
            if isinstance(commit, str) and commit:
                return commit
        return None

    derived: dict[str, dict] = {}
    for record in records:
        rid = record["id"]
        anchor = anchors.get(rid)
        comment = comments.get(rid)
        if anchor is None and comment is None:
            continue
        info: dict = {}
        if anchor is not None:
            cur = current_for(record, anchor["path"])
            info["symbol_anchor"] = anchor
            if cur is None:
                info["symbol_state"] = "symbol_gone"
                info["symbol_change"] = {
                    "symbol": anchor["symbol"],
                    "kind": anchor["kind"],
                    "path": anchor["path"],
                    "commit": None,
                    "changed_at": None,
                }
            else:
                analysis = analysis_for(cur, anchor["path"])
                found = find_symbol_in_analysis(analysis, anchor["symbol"], anchor["kind"])
                cur_meta = _metadata(cur)
                cur_commit = cur_meta.get("git_commit") if isinstance(cur_meta.get("git_commit"), str) else None
                cited_commit = cited_commit_for(record)
                diff_commit = cur_commit if cur_commit and cur_commit != cited_commit else None
                if found is None:
                    info["symbol_state"] = "symbol_gone"
                    info["symbol_change"] = {
                        "symbol": anchor["symbol"],
                        "kind": anchor["kind"],
                        "path": anchor["path"],
                        "commit": diff_commit,
                        "changed_at": cur.get("created_at"),
                    }
                elif found.get("body_hash") == anchor["body_hash"]:
                    info["symbol_state"] = "unchanged"
                else:
                    info["symbol_state"] = "symbol_changed"
                    info["symbol_change"] = {
                        "symbol": anchor["symbol"],
                        "kind": anchor["kind"],
                        "path": anchor["path"],
                        "commit": diff_commit,
                        "changed_at": cur.get("created_at"),
                    }
        if comment is not None:
            cur = current_for(record, comment["path"])
            info["comment_anchor"] = comment
            if cur is None:
                info["comment_state"] = "tag_removed"
            else:
                analysis = analysis_for(cur, comment["path"]) or {}
                tagged = analysis.get("tagged_comments") or []
                matched = any(
                    isinstance(item, dict)
                    and item.get("tag") == comment["tag"]
                    and item.get("text_sha256") == comment["text_sha256"]
                    for item in tagged
                )
                info["comment_state"] = "present" if matched else "tag_removed"
        derived[rid] = info
    return derived


def _live_state_for_run(
    live_check_states: dict[str, dict[str, Any] | None],
    run: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(run, dict):
        return None
    run_wt = run.get("worktree")
    return live_check_states.get(run_wt) if isinstance(run_wt, str) else None


def evidence_states(store, project_id, records, *, quotes=True):
    """Return ``{record_id: state}``; reads sources in bulk and writes nothing.

    ``quotes=False`` skips loading file bodies and leaves ``quote_survives`` as ``None``;
    callers that only need the state use it.
    """
    records = list(records)
    source_ids_set: set[str] = set()
    for record in records:
        for source_id in record.get("source_ids") or []:
            if isinstance(source_id, str) and source_id:
                source_ids_set.add(source_id)
        qref = _metadata(record).get("quote_ref")
        if isinstance(qref, dict):
            qsid = qref.get("source_id")
            if isinstance(qsid, str) and qsid:
                source_ids_set.add(qsid)
    source_ids = sorted(source_ids_set)
    rows = db_find(
        store, "sources", [is_in("id", source_ids)],
        columns=("id", "project_id", "uri", "kind", "sha256", "is_current", "created_at", "metadata"),
    ) if source_ids else []
    sources = {row["id"]: row for row in rows if row.get("project_id") == project_id}
    ext_run_ids: set[str] = set()
    for record in records:
        own_meta = _metadata(record)
        if not degraded_origin(own_meta) and anchored_external_origin(own_meta):
            if record.get("kind") == "task":
                raw_rids = own_meta.get("check_run_ids")
                if isinstance(raw_rids, list):
                    ext_run_ids.update(rid for rid in raw_rids if isinstance(rid, str) and rid)
            for sid in record.get("source_ids") or ():
                if isinstance(sid, str):
                    src = sources.get(sid)
                    if src is not None and src.get("kind") == "check_output":
                        run_id = _metadata(src).get("run_id")
                        if isinstance(run_id, str) and run_id:
                            ext_run_ids.add(run_id)
    check_runs: dict[str, dict[str, Any]] = {}
    bound_tasks: dict[str, dict[str, Any]] = {}
    live_check_states: dict[str, dict[str, Any] | None] = {}
    if ext_run_ids:
        from cairnmind.memory.external_anchoring import _verified_check_run
        from cairnmind.memory.verification import preflight_completion, task_definition_hash

        for row in db_find(
            store,
            "check_runs",
            [is_in("id", sorted(ext_run_ids)), eq("project_id", project_id)],
        ):
            check_runs[row["id"]] = row
        bound_ids = sorted(
            {
                r["task_id"]
                for r in check_runs.values()
                if isinstance(r.get("task_id"), str) and r["task_id"]
            }
        )
        if bound_ids:
            for row in db_find(store, "records", [is_in("id", bound_ids), eq("project_id", project_id)]):
                if row.get("status") != "superseded":
                    bound_tasks[row["id"]] = row
        for run_row in check_runs.values():
            run_wt = run_row.get("worktree")
            if isinstance(run_wt, str) and run_wt and run_wt not in live_check_states:
                try:
                    live_check_states[run_wt] = preflight_completion(store, project_id, worktree=run_wt)
                except ValueError:
                    live_check_states[run_wt] = None
    binding_cache: dict[str, Any] = {}
    has_imported_rec = any(record_is_imported(record, frozenset()) for record in records)
    has_file_sources = any(s.get("kind") in _FILE_KINDS for s in sources.values())
    if has_file_sources or has_imported_rec:
        _, _, full_imp = _load_binding_ctx(store, project_id, binding_cache, has_imported=has_imported_rec)
    else:
        full_imp = set()
    stale = {
        source_id: source
        for source_id, source in sources.items()
        if source.get("kind") in _FILE_KINDS
        and (
            not source.get("is_current")
            or _source_cand_path_and_blocked(source)[1]
            or (source_id in full_imp and is_file_backed_source(source))
        )
    }
    verdicts = _file_verdicts(store, project_id, stale, binding_cache=binding_cache) if stale else {}
    anchored = _symbol_and_comment_states(store, project_id, records, sources, verdicts, binding_cache=binding_cache)
    bodies = {}

    def body(source_id):
        if source_id not in bodies:
            bodies[source_id] = _text(store.get_source(source_id))
        return bodies[source_id]

    def survival(quote, replaced, squash=None):
        # A client can store any text as "evidence". Only a quote that really occurs in
        # the cited version can be said to have survived or to be gone.
        verified = [
            replacement for original, replacement in replaced if replacement is not None and quote in body(original)
        ]
        if not verified:
            return None
        if squash is None:
            return any(quote in body(replacement) for replacement in verified)
        wanted = squash(quote)
        return any(any(run == wanted for run in _runs(squash(body(replacement)), len(wanted)))
                   for replacement in verified)

    def formatting(text):
        # What a formatter changes: whitespace and the quote character, line by line. A reworded or extended
        # comment is not that.
        return [" ".join(line.replace('"', "'").split()) for line in text.split("\n") if line.strip()]

    result = {}
    for record in records:
        own_meta = _metadata(record)
        is_ext_anchored = not degraded_origin(own_meta) and anchored_external_origin(own_meta)
        cited = [source_id for source_id in dict.fromkeys(record.get("source_ids") or []) if isinstance(source_id, str)]
        counts = {"current": 0, "replaced": 0, "gone": 0, "pending": 0}
        replaced, external, non_synthetic_external, third_party, published, compared, statements = [], 0, 0, 0, 0, 0, 0
        for source_id in cited:
            source = sources.get(source_id)
            if source is not None and _is_audit(source):
                continue
            if source is not None and degraded_origin(_metadata(source)):
                # An external session's own statement cannot keep anything anchored, its own records
                # or a record another session based on it (except synthetic wrappers on anchored #624 tasks).
                external += 1
                third_party += third_party_origin(_metadata(source))
                if not is_synthetic_external_wrapper(source):
                    non_synthetic_external += 1
                continue
            if is_ext_anchored and source is not None and source.get("kind") == "check_output":
                from cairnmind.memory.external_anchoring import _verified_check_run

                run_id = _metadata(source).get("run_id")
                run = check_runs.get(run_id) if isinstance(run_id, str) else None
                if _verified_check_run(
                    run,
                    project_id,
                    source_id=source_id,
                    live_state=_live_state_for_run(live_check_states, run),
                    bound_tasks=bound_tasks,
                ):
                    verdict, replacement = ("current", None)
                elif run is not None:
                    verdict, replacement = ("replaced", None)
                else:
                    verdict, replacement = ("gone", None)
            elif source is not None and source.get("kind") == "published":
                # A source imported from a published directory (#170) was seen elsewhere, not here: only a
                # re-check against the code of an imported commit (#172) can anchor it.
                verdict, replacement = published_verdict(_metadata(source), _metadata(record).get("evidence")), None
                published += verdict == "pending"
                compared += verdict != "pending"
                statements += verdict == "pending" and not _published_file(_metadata(source))
            else:
                verdict, replacement = (("gone", None) if source is None else verdicts.get(source_id, ("current", None)))
            counts[verdict] += 1
            if verdict == "replaced":
                replaced.append((source_id, replacement))
        # A statement seen elsewhere (a conversation, a note) can never be compared; once an imported file
        # source was compared with a commit's code (#172), such statements no longer hold the record back.
        pending = counts["pending"] - (statements if compared else 0)
        state = ("degraded" if degraded_origin(own_meta) or (is_ext_anchored and non_synthetic_external > 0)
                 else "anchored" if counts["current"] else "evidence_replaced" if counts["replaced"]
                 else "unverified" if pending else "degraded" if external else "orphaned")
        if (
            state in ("degraded", "orphaned")
            and not degraded_origin(own_meta)
            and is_ext_anchored
            and non_synthetic_external == 0
            and record.get("kind") == "task"
            and check_runs
        ):
            from cairnmind.memory.external_anchoring import _verified_check_run
            from cairnmind.memory.verification import task_definition_hash

            raw_rids = own_meta.get("check_run_ids")
            if isinstance(raw_rids, list) and raw_rids:
                def_hash = task_definition_hash(record)
                if any(
                    _verified_check_run(
                        (r := check_runs.get(rid)),
                        project_id,
                        task_id=record["id"],
                        definition_hash=def_hash,
                        live_state=_live_state_for_run(live_check_states, r),
                    )
                    for rid in raw_rids
                    if isinstance(rid, str) and rid
                ):
                    state = "anchored"
                elif any(isinstance(rid, str) and rid in check_runs for rid in raw_rids):
                    state = "evidence_replaced"
        quote = _metadata(record).get("evidence")
        quote = quote.replace("\r\n", "\n").replace("\r", "\n") if isinstance(quote, str) and quote.strip() else None

        extra = anchored.get(record["id"])
        if extra and state not in ("degraded", "unverified"):
            sym_state = extra.get("symbol_state")
            com_state = extra.get("comment_state")
            if sym_state == "unchanged" and com_state != "tag_removed":
                # Extra evidence, never an override: a quote whose words are no longer in the file (the hash does
                # not see a reworded comment) stands as gone; only a formatting change leaves it anchored.
                # Without a quote nothing says the symbol is what the record rests on, so it never lifts a record
                # whose cited sources are replaced or gone.
                if state == "anchored" or (state == "evidence_replaced" and quote is not None
                                           and survival(quote, replaced, formatting)):
                    state = "anchored"
            elif sym_state == "symbol_changed":
                state = "evidence_replaced"
            elif sym_state == "symbol_gone":
                state = "orphaned"
            elif com_state == "tag_removed" and state != "orphaned":
                state = "evidence_replaced"
        survives = survival(quote, replaced) if quotes and state == "evidence_replaced" and quote is not None else None
        own = _metadata(record)
        raw_quote_ref = own.get("quote_ref")
        quote_ref = raw_quote_ref if isinstance(raw_quote_ref, dict) else None
        ref_failure = quote_ref.get("status") if (quote_ref and quote_ref.get("status") in (
            "stale_ref", "validation_failed", "ambiguous_context")) else None
        if ref_failure and state != "degraded" and counts["current"] == 0:
            state = ref_failure
            if ref_failure in ("stale_ref", "validation_failed"):
                survives = False
        entry = {"evidence_state": state, "quote_survives": survives,
                 "sources_current": counts["current"], "sources_replaced": counts["replaced"],
                 "sources_gone": counts["gone"], "sources_unverified": counts["pending"]}
        if extra:
            entry.update(extra)
        if ref_failure and state == ref_failure and quote_ref is not None:
            entry["quote_ref_status"] = ref_failure
            entry["ref_status"] = quote_ref.get("ref_status", ref_failure)
            entry["requires_intervention"] = bool(quote_ref.get("requires_intervention", True))
        result[record["id"]] = entry
        if state == "unverified" and published:
            result[record["id"]]["unverified_by"] = "published_elsewhere"
        if state == "degraded" and (third_party_origin(own) if degraded_origin(own) else external == third_party):
            # Only for this cause, so every other result stays exactly what it was.
            result[record["id"]]["degraded_by"] = "third_party_tool"
    return result


def _runs(lines, size):
    return (lines[start:start + size] for start in range(len(lines) - size + 1))


def _published_file(metadata):
    reference = metadata.get("published") if isinstance(metadata, dict) else None
    return isinstance(reference, dict) and reference.get("kind") in _FILE_KINDS


def published_verdict(metadata, quote):
    """The verdict on an imported source stub (#172): pending until `memory import-commit` compared it with the
    code of a commit. Then the record's quoted passage decides when it was compared (still there: current;
    gone: gone); without one, the file decides (same content: current; changed: replaced; gone: gone)."""
    checked = metadata.get("rechecked") if isinstance(metadata, dict) else None
    if not isinstance(checked, dict):
        return "pending"
    if checked.get("file") == "gone":
        return "gone"
    raw_quotes = checked.get("quotes")
    quotes = raw_quotes if isinstance(raw_quotes, dict) else {}
    if isinstance(quote, str) and quote.strip():
        from cairnmind.memory.memory_published_format import sha256_text
        found = quotes.get(sha256_text(quote.replace("\r\n", "\n")))
        if isinstance(found, bool):
            return "current" if found else "gone"
    file_status = checked.get("file")
    return {"same": "current", "changed": "replaced"}.get(file_status, "pending") if isinstance(file_status, str) else "pending"


THIRD_PARTY_WRITTEN = ("Written after a third-party tool result in a built-in agent session, or resting only "
                       "on such text")


def third_party_origin(metadata) -> bool:
    """Whether a degraded mark comes from a built-in agent session after a third-party MCP tool result
    (origin_client ``mcp:<server>``) rather than from an external client's session."""
    return isinstance(metadata, dict) and str(metadata.get("origin_client", "")).startswith("mcp:")


def unanchored(store, project_id, records, *, quotes=True):
    """Records whose evidence does not stand, each with its state; orphaned first."""
    records = [record for record in records if record.get("status") != "superseded"]
    states = evidence_states(store, project_id, records, quotes=quotes)
    order = {"orphaned": 0, "stale_ref": 1, "validation_failed": 2, "ambiguous_context": 3,
             "evidence_replaced": 4, "unverified": 5, "degraded": 6}
    found = [{"record": record, **states[record["id"]]} for record in records
             if states[record["id"]]["evidence_state"] != "anchored"]
    found.sort(key=lambda row: (order.get(row["evidence_state"], 99), row["record"]["kind"], row["record"]["id"]))
    return found


_QUOTE = {True: "the quoted passage is still there", False: "the quoted passage is gone",
          None: "no verified quoted passage to compare"}


def orphans_report(store, project, root, records):
    """The records whose evidence does not stand, as rows and as ready text for the command line."""
    from cairnmind.pal.terminal_safe import safe_text

    def clean(value, limit=100):
        text = " ".join(safe_text(value).split())
        return text if len(text) <= limit else text[:limit - 1] + "…"

    found = unanchored(store, project["id"], records)
    rows = [{"id": row["record"]["id"], "kind": row["record"]["kind"], "status": row["record"]["status"],
             "version": row["record"]["version"],
             "title": clean(str(row["record"].get("content", "")).strip().split("\n", 1)[0]),
             **{key: value for key, value in row.items() if key != "record"}} for row in found]
    groups = {state: [row for row in rows if row["evidence_state"] == state] for state in STATES[1:]}
    lines = [f"Evidence of {clean(project['name'], 60)} in {clean(root, 160)}, as of the last indexing of the project's files"]
    if not rows:
        lines.append("Every record has a supporting source that still stands.")

    def entry(row):
        return f"  [{row['kind']}] {row['status']}, version {row['version']}: {row['title']} ({clean(row['id'])})"

    def symbol_note(row):
        notes = []
        sym_state = row.get("symbol_state")
        change = row.get("symbol_change") if isinstance(row.get("symbol_change"), dict) else {}
        if sym_state == "symbol_changed":
            sym = clean(change.get("symbol") or "", 80)
            path = clean(change.get("path") or "", 120)
            commit = clean(str(change.get("commit") or "")[:12], 12)
            day = clean(str(change.get("changed_at") or "")[:19], 19)
            when = f"commit {commit}" if commit else (day if day else "code edited")
            notes.append(f"symbol {sym} in {path} changed ({when})")
        elif sym_state == "symbol_gone":
            sym = clean(change.get("symbol") or "", 80)
            path = clean(change.get("path") or "", 120)
            notes.append(f"symbol {sym} is gone from {path}")
        if row.get("comment_state") == "tag_removed":
            ca = row.get("comment_anchor") if isinstance(row.get("comment_anchor"), dict) else {}
            tag = clean(ca.get("tag") or "comment", 20)
            path = clean(ca.get("path") or "", 120)
            notes.append(f"{tag}: comment removed from {path}")
        return ("; " + "; ".join(notes)) if notes else ""

    if groups["orphaned"]:
        lines += ["", f"Orphaned: no supporting source has a current version ({len(groups['orphaned'])})"]
        lines += [entry(row) + symbol_note(row) for row in groups["orphaned"]]
    for heal_state, heading in (
        ("stale_ref", "Stale quote references: the quoted text changed or no longer stands where it was; a person decides"),
        ("validation_failed", "Quote validation failed: partial line modification rejected; intervention required"),
        ("ambiguous_context", "Ambiguous quote context: multiple identical blocks found without unique context"),
    ):
        matched = [row for row in rows if row["evidence_state"] == heal_state]
        if matched:
            lines += ["", f"{heading} ({len(matched)})"]
            lines += [entry(row) for row in matched]
    if groups["evidence_replaced"]:
        lines += ["", f"No supporting version is current and a supporting file changed ({len(groups['evidence_replaced'])})"]
        lines += [entry(row) + f"; {_QUOTE[row['quote_survives']]}" + symbol_note(row)
                  + (f"; {row['sources_gone']} other supporting source{'' if row['sources_gone'] == 1 else 's'} gone"
                     if row["sources_gone"] else "") for row in groups["evidence_replaced"]]
    if groups["unverified"]:
        lines += ["", f"Imported file evidence not yet compared with local files ({len(groups['unverified'])}); "
                      "index the project first"]
        lines += [entry(row) for row in groups["unverified"]]
    external = [row for row in groups["degraded"] if row.get("degraded_by") != "third_party_tool"]
    third_party = [row for row in groups["degraded"] if row.get("degraded_by") == "third_party_tool"]
    if external:
        lines += ["", f"Written by, or resting only on, an external client's session; never verified "
                      f"({len(external)})"]
        lines += [entry(row) for row in external]
    if third_party:
        lines += ["", f"{THIRD_PARTY_WRITTEN}; never verified ({len(third_party)})"]
        lines += [entry(row) for row in third_party]
    return {"project": {"id": project["id"], "name": project["name"]}, "worktree": str(root),
            **{state: len(groups[state]) for state in STATES[1:]}, "records": rows, "text": "\n".join(lines)}
