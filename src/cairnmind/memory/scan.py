"""Serverless, read-only diff scan for CI (#413).

Compares a Git diff (``--diff REVISION`` or ``BASE...HEAD`` / ``BASE..HEAD``) against
records anchored to symbols (`metadata.symbol_anchor` or `relates_to` symbol links).
Read-only: starts no service or model, takes no locks, and writes nothing to the store.

Exit codes (enforced by the CLI command):
- ``0``: no anchored record has a changed or removed symbol in the diff;
- ``1``: at least one record has ``symbol_changed`` or ``symbol_gone``;
- ``2``: usage error, invalid Git revision/worktree, unknown project, or unready store.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any

from cairnmind.memory.brief import _git_out, _line, _scoped_records, _title
from cairnmind.memory.evidence import _metadata
from cairnmind.memory.impact import (
    _apply_git_diff_entries,
    _batches,
    _change_text,
    _changes,
    _local_name,
    _new_text,
    _old_text,
    _resolve_source_local_rel,
    _source_in_root,
)
from cairnmind.memory.impact_docs import written_as_code
from cairnmind.memory.memory_paths import (
    foreign_memory_bindings,
    git_pathspec,
    imported_source_ids,
    is_file_backed_source,
    memory_bindings,
    nested_reserved,
    record_is_imported,
)
from cairnmind.memory.symbol_anchor import (
    SYMBOL_ANCHOR_KINDS,
    find_symbol_in_analysis,
    posix_path,
    validate_symbol_anchor,
)
from cairnmind.pal.path_spelling import canonical_disk_path, ignores_case, same_path
from cairnmind.scip.ignore_rules import git_ignore_case, is_unicode_insensitive
from cairnmind.scip.parsing import analyze_code
from cairnmind.storage.storage_query import db_find, eq, is_in

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")


def _resolve_commit(root: Path, ref: str, label: str = "revision") -> str:
    if not isinstance(ref, str) or not ref.strip() or ref.startswith(("-", "^")):
        raise ValueError(f"--diff needs a Git commit, branch, tag or range (got invalid {label})")
    commit = _git_out(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
    if not commit or _COMMIT_SHA_RE.fullmatch(commit) is None:
        raise ValueError(f"Git does not know the {label} {_line(ref, 80)!r} in {_line(root)}")
    return commit


def _diff_commits(root: Path, base: str, target: str, nested=(), *, ignore_matcher=None) -> dict[str, dict[str, Any]]:
    """Diff two committed trees ``base`` -> ``target`` with rename detection."""
    pathspec = git_pathspec(nested, root=root)
    raw = _git_out(root, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-M", "-z", "--relative", base,
                   target, *pathspec)
    if raw is None:
        raise ValueError("Cannot compare those Git revisions")
    return _apply_git_diff_entries(raw, root, nested, loose=None, ignore_matcher=ignore_matcher)


def _parse_diff_spec(root: Path, diff_rev: str) -> tuple[str, str | None]:
    """Return ``(base_commit, target_commit_or_None)`` for a single ref or ``A...B`` / ``A..B`` range."""
    if not isinstance(diff_rev, str) or not diff_rev.strip() or diff_rev.startswith(("-", "^")):
        raise ValueError("--diff needs a Git commit, branch, tag or range")
    spec = diff_rev.strip()
    if "..." in spec:
        left, right = spec.split("...", 1)
        left_sha = _resolve_commit(root, left or "HEAD", "base revision")
        right_sha = _resolve_commit(root, right or "HEAD", "target revision")
        base = _git_out(root, "merge-base", left_sha, right_sha)
        if not base or _COMMIT_SHA_RE.fullmatch(base) is None:
            raise ValueError(f"Git found no merge-base for {_line(spec, 80)!r} in {_line(root)}")
        return base, right_sha
    if ".." in spec:
        left, right = spec.split("..", 1)
        left_sha = _resolve_commit(root, left or "HEAD", "base revision")
        right_sha = _resolve_commit(root, right or "HEAD", "target revision")
        return left_sha, right_sha
    return _resolve_commit(root, spec, "revision"), None


def _analyze_or_none(name: str, text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    analysis = analyze_code(Path(name), text)
    if analysis["language"] == "text" or any(str(err).startswith("Parser unavailable") for err in analysis["errors"]):
        return None
    return analysis


def scan_diff(store, project_id: str, diff_rev: str, worktree=None) -> dict[str, Any]:
    """Scan anchored records against a Git diff. Strictly read-only."""
    from cairnmind.memory.verification import _root

    project = store.resolve_project(project_id)
    root = _root(store, project["id"], worktree)
    if _git_out(root, "rev-parse", "--is-inside-work-tree") != "true":
        raise ValueError(f"Git could not be read in {_line(root)}; scan needs a Git worktree")

    base_commit, target_commit = _parse_diff_spec(root, diff_rev)
    nested = nested_reserved(store, root)
    if target_commit is None:
        changed = _changes(root, base_commit, nested)
    else:
        changed = _diff_commits(root, base_commit, target_commit, nested)
    norm_nfc = is_unicode_insensitive(root)
    fold_case = ignores_case(root) or git_ignore_case(root, default=ignores_case(root))
    changed_by_nfc: dict[str, str] = {}
    changed_by_folded: dict[str, str] = {}
    if norm_nfc or fold_case:
        for ck in sorted(changed):
            nfc_ck = unicodedata.normalize("NFC", ck) if norm_nfc else ck
            if norm_nfc:
                changed_by_nfc.setdefault(nfc_ck, ck)
            if fold_case:
                changed_by_folded.setdefault(nfc_ck.casefold(), ck)

    def _resolve_changed_key(raw_name: Any) -> str | None:
        if not isinstance(raw_name, str) or not raw_name:
            return None
        if raw_name in changed:
            return raw_name
        nfc_name = unicodedata.normalize("NFC", raw_name) if norm_nfc else raw_name
        if norm_nfc:
            hit = changed_by_nfc.get(nfc_name)
            if hit is not None:
                return hit
        if fold_case:
            return changed_by_folded.get(nfc_name.casefold())
        return None

    def _paths_match(rel: str | None, expected: str) -> bool:
        if rel is None:
            return False
        norm_rel = unicodedata.normalize("NFC", rel) if norm_nfc else rel
        return norm_rel == expected or (fold_case and norm_rel.casefold() == expected.casefold())

    roots = {
        canonical_disk_path(row["path"])
        for row in db_find(store, "project_roots", {"project_id": project["id"]}, columns=("path",))
        if isinstance(row.get("path"), str) and row["path"]
    } | {canonical_disk_path(root)}
    all_b = memory_bindings(store, project["id"])
    for_b = foreign_memory_bindings(store, project["id"], bindings=all_b, registered_roots=roots) if all_b else []
    imp = imported_source_ids(store, project["id"]) if all_b else set()

    def local_name(path: Any, *, imported: bool = False, meta_root: Any = None) -> str | None:
        return _local_name(
            store,
            project["id"],
            root,
            roots,
            all_b,
            for_b,
            path,
            imported=imported,
            meta_root=meta_root,
        )

    # Lazily parse old & new versions of touched files only when referenced by at least one record.
    old_cache: dict[str, dict[str, Any] | None] = {}
    new_cache: dict[str, dict[str, Any] | None] = {}

    def old_analysis(path: str) -> dict[str, Any] | None:
        if path not in old_cache:
            entry = changed.get(path) or {}
            if entry.get("change") == "added":
                old_cache[path] = None
            else:
                src_path = entry.get("renamed_from", path)
                old_cache[path] = _analyze_or_none(src_path, _old_text(root, base_commit, src_path))
        return old_cache[path]

    def new_analysis(path: str) -> dict[str, Any] | None:
        if path not in new_cache:
            entry = changed.get(path) or {}
            if entry.get("change") == "deleted":
                new_cache[path] = None
            else:
                dst_path = entry.get("renamed_to", path)
                text = _new_text(root, dst_path) if target_commit is None else _old_text(root, target_commit, dst_path)
                new_cache[path] = _analyze_or_none(dst_path, text)
        return new_cache[path]

    records = {
        rec["id"]: rec
        for rec in _scoped_records(store, project["id"], root)
        if rec.get("status") != "superseded"
    }

    findings: list[dict[str, Any]] = []
    seen_finding: set[tuple[str, str, str]] = set()
    unchanged_count = 0
    handled_record_ids: set[str] = set()

    # 1. Records with an explicit normalised symbol_anchor (#411, #412).
    anchor_source_ids: set[str] = set()
    for rec in records.values():
        rec_own = _metadata(rec)
        if validate_symbol_anchor(rec_own.get("symbol_anchor")) is None:
            continue
        for sid in rec.get("source_ids") or []:
            if isinstance(sid, str) and sid:
                anchor_source_ids.add(sid)
        rec_qref = rec_own.get("quote_ref")
        if isinstance(rec_qref, dict):
            qsid = rec_qref.get("source_id")
            if isinstance(qsid, str) and qsid:
                anchor_source_ids.add(qsid)
    anchor_sources: dict[str, dict[str, Any]] = {}
    for batch in _batches(sorted(anchor_source_ids)):
        anchor_sources.update({
            row["id"]: row
            for row in db_find(
                store,
                "sources",
                [eq("project_id", project["id"]), is_in("id", batch)],
                columns=("id", "uri", "kind", "metadata", "origin"),
            )
        })

    def _cited_source_local_rel(record: dict[str, Any], src: dict[str, Any]) -> str | None:
        return _resolve_source_local_rel(
            store,
            project["id"],
            record,
            src,
            root=root,
            roots=roots,
            all_b=all_b,
            for_b=for_b,
            imp=imp,
            local_name_fn=local_name,
            metadata_fn=_metadata,
        )

    for record_id in sorted(records, key=lambda rid: (records[rid]["kind"], rid)):
        record = records[record_id]
        own = _metadata(record)
        anchor = validate_symbol_anchor(own.get("symbol_anchor"))
        if anchor is None:
            continue
        handled_record_ids.add(record_id)
        path = posix_path(anchor["path"])
        norm_path = unicodedata.normalize("NFC", path) if norm_nfc else path
        cited_ids = list(dict.fromkeys([
            *(sid for sid in (record.get("source_ids") or []) if isinstance(sid, str) and sid),
            *(
                [qsid]
                if isinstance(qref := own.get("quote_ref"), dict) and isinstance(qsid := qref.get("source_id"), str) and qsid
                else []
            ),
        ]))
        cited_rows = [anchor_sources[sid] for sid in cited_ids if sid in anchor_sources]
        file_cited = [
            s
            for s in cited_rows
            if s.get("kind") in ("code", "document", "file") and is_file_backed_source(s)
        ]
        has_explicit_rec_scope = any(
            isinstance(own.get(field), str) and own[field].strip()
            for field in ("root", "worktree", "worktree_root")
        )
        if file_cited:
            resolved_rels = [(s, _cited_source_local_rel(record, s)) for s in file_cited]
            has_exact_match = any(_paths_match(rel, norm_path) for _, rel in resolved_rels)
            has_code_cited = any(s.get("kind") in ("code", "file") for s in file_cited)
            has_doc_in_root = (not has_code_cited) and any(rel is not None for _, rel in resolved_rels)
            if not (has_exact_match or has_doc_in_root):
                continue
        elif not has_explicit_rec_scope and record_is_imported(record, imp) and all_b:
            local_targets = {canonical_disk_path(loc) for _, loc in all_b}
            if not any(same_path(loc, root) for loc in local_targets):
                continue
        changed_key = _resolve_changed_key(path)
        if changed_key is None:
            continue
        entry = changed[changed_key]
        target_path = entry.get("renamed_to", changed_key)
        if entry.get("change") == "deleted":
            state = "symbol_gone"
        else:
            analysis = new_analysis(changed_key)
            if analysis is None:
                # Could not parse target file (binary/unsupported/missing) -> treat as gone if missing on disk.
                raw_text = _new_text(root, target_path) if target_commit is None else _old_text(root, target_commit, target_path)
                state = "symbol_gone" if raw_text is None else "symbol_changed"
            else:
                found = find_symbol_in_analysis(analysis, anchor["symbol"], anchor["kind"])
                if found is None:
                    state = "symbol_gone"
                elif found.get("body_hash") == anchor["body_hash"]:
                    state = "unchanged"
                else:
                    state = "symbol_changed"

        if state == "unchanged":
            unchanged_count += 1
            continue

        dedupe = (record_id, path, anchor["symbol"])
        if dedupe in seen_finding:
            continue
        seen_finding.add(dedupe)
        findings.append({
            "id": record_id,
            "kind": record["kind"],
            "status": record["status"],
            "title": _title(record),
            "state": state,
            "symbol": anchor["symbol"],
            "symbol_kind": anchor["kind"],
            "path": path,
            "target_path": target_path,
            "file_change": _change_text(entry),
            "via": "symbol_anchor",
        })

    # 2. Records without a symbol_anchor that still carry relates_to edges to symbol nodes.
    edges = [
        edge
        for edge in db_find(
            store,
            "edges",
            {"project_id": project["id"], "kind": "relates_to"},
            columns=("from_id", "to_id", "status", "source_id"),
        )
        if str(edge.get("from_id", "")).startswith("record:")
        and edge["from_id"][7:] in records
        and edge["from_id"][7:] not in handled_record_ids
    ]
    all_sources = dict(anchor_sources)
    extra_source_ids: set[str] = set()
    for edge in edges:
        esid = edge.get("source_id")
        if isinstance(esid, str) and esid and esid not in all_sources:
            extra_source_ids.add(esid)
        rec = records[edge["from_id"][7:]]
        for sid in rec.get("source_ids") or []:
            if isinstance(sid, str) and sid and sid not in all_sources:
                extra_source_ids.add(sid)
        rqref = _metadata(rec).get("quote_ref")
        if isinstance(rqref, dict) and isinstance(qsid := rqref.get("source_id"), str) and qsid not in all_sources:
            extra_source_ids.add(qsid)
    for batch in _batches(sorted(extra_source_ids)):
        all_sources.update({
            row["id"]: row
            for row in db_find(
                store,
                "sources",
                [eq("project_id", project["id"]), is_in("id", batch)],
                columns=("id", "uri", "kind", "metadata", "origin"),
            )
        })
    nodes: dict[str, dict[str, Any]] = {}
    for batch in _batches(sorted({edge["to_id"] for edge in edges})):
        nodes.update({
            row["id"]: row
            for row in db_find(
                store,
                "nodes",
                [eq("project_id", project["id"]), is_in("id", batch)],
                columns=("id", "kind", "label", "metadata", "source_id", "origin"),
            )
        })
    for edge in edges:
        node = nodes.get(edge["to_id"])
        if not node or node.get("kind") != "symbol":
            continue
        node_meta = _metadata(node)
        sym_kind = node_meta.get("symbol_kind")
        if sym_kind and sym_kind not in SYMBOL_ANCHOR_KINDS:
            continue
        record_id = edge["from_id"][7:]
        record = records[record_id]
        esid = edge.get("source_id")
        if isinstance(esid, str) and esid in all_sources:
            edge_scope = _source_in_root(
                store, project["id"], record, all_sources[esid],
                root=root, roots=roots, all_b=all_b, for_b=for_b, imp=imp,
                local_name_fn=local_name, metadata_fn=_metadata,
            )
            if edge_scope is False:
                continue
        rec_cited_ids: list[str] = [
            sid for sid in (record.get("source_ids") or []) if isinstance(sid, str) and sid
        ]
        rqref = _metadata(record).get("quote_ref")
        if isinstance(rqref, dict):
            qsid = rqref.get("source_id")
            if isinstance(qsid, str) and qsid:
                rec_cited_ids.append(qsid)
        rec_cited_ids = list(dict.fromkeys(rec_cited_ids))
        scoped_statuses = [
            st
            for sid in rec_cited_ids
            if sid in all_sources
            and (
                st := _source_in_root(
                    store, project["id"], record, all_sources[sid],
                    root=root, roots=roots, all_b=all_b, for_b=for_b, imp=imp,
                    local_name_fn=local_name, metadata_fn=_metadata,
                )
            ) is not None
        ]
        if scoped_statuses and not any(scoped_statuses):
            continue
        is_imp = bool(
            all_b
            and (
                node.get("source_id") in imp
                or edge.get("source_id") in imp
                or node.get("origin") == "portable_import"
                or record_is_imported(record, imp)
            )
        )
        raw_npath = node_meta.get("path")
        if isinstance(raw_npath, str) and raw_npath:
            if "\x00" in raw_npath:
                continue
            if not raw_npath.strip():
                raw_npath = node.get("label")
        else:
            raw_npath = node.get("label")
        name = local_name(raw_npath, imported=is_imp, meta_root=node_meta.get("root"))
        if not isinstance(name, str):
            continue
        changed_key = _resolve_changed_key(name)
        if changed_key is None:
            continue
        sym_label = str(node.get("label") or "")
        if not written_as_code(sym_label, _metadata(record).get("evidence")):
            continue
        entry = changed[changed_key]
        old_a = old_analysis(changed_key)
        new_a = new_analysis(changed_key)
        old_sym = find_symbol_in_analysis(old_a, sym_label, sym_kind)
        new_sym = find_symbol_in_analysis(new_a, sym_label, sym_kind)
        if old_sym is None and new_sym is None:
            continue
        if old_sym is not None and new_sym is None:
            state = "symbol_gone"
        elif old_sym is not None and new_sym is not None:
            if old_sym.get("body_hash") == new_sym.get("body_hash"):
                unchanged_count += 1
                continue
            state = "symbol_changed"
        else:
            continue

        dedupe = (record_id, name, sym_label)
        if dedupe in seen_finding:
            continue
        seen_finding.add(dedupe)
        findings.append({
            "id": record_id,
            "kind": record["kind"],
            "status": record["status"],
            "title": _title(record),
            "state": state,
            "symbol": (old_sym.get("qualified_name") if old_sym else None) or sym_label,
            "symbol_kind": (old_sym.get("kind") if old_sym else sym_kind) or "symbol",
            "path": name,
            "target_path": entry.get("renamed_to", name),
            "file_change": _change_text(entry),
            "via": "relates_to",
        })

    findings.sort(key=lambda item: (0 if item["state"] == "symbol_gone" else 1, item["path"], item["symbol"], item["id"]))
    changed_count = sum(1 for item in findings if item["state"] == "symbol_changed")
    gone_count = sum(1 for item in findings if item["state"] == "symbol_gone")
    files = sorted(
        (name for name, entry in changed.items() if "renamed_to" not in entry),
        key=lambda item: PurePosixPath(item).parts,
    )

    target_label = target_commit[:12] if target_commit else "working tree"
    lines = [
        f"Cairnmind scan for {_line(project['name'], 60)} ({_line(root)})",
        f"Diff: {_line(diff_rev, 80)} ({base_commit[:12]} -> {target_label}); {len(files)} changed file(s)",
    ]
    if not findings:
        lines.append(
            f"Clean: 0 drifted records ({unchanged_count} anchored symbol(s) unchanged in this diff)."
        )
    else:
        lines.append(
            f"Found {len(findings)} record(s) needing review "
            f"({changed_count} symbol_changed, {gone_count} symbol_gone; {unchanged_count} unchanged):"
        )
        for item in findings:
            lines.append(
                f"  [{_line(item['state'])}] [{_line(item['kind'])}] {_line(item['status'])}: {item['title']} "
                f"({_line(item['symbol'])} in {_line(item['path'])}, {_line(item['file_change'])}) [{_line(item['id'])}]"
            )

    return {
        "project": {"id": project["id"], "name": project["name"]},
        "worktree": str(root),
        "diff": diff_rev,
        "base_commit": base_commit,
        "target_commit": target_commit,
        "changed_files": files,
        "records": findings,
        "counts": {
            "total": len(findings),
            "symbol_changed": changed_count,
            "symbol_gone": gone_count,
            "unchanged": unchanged_count,
        },
        "exit_code": 1 if findings else 0,
        "text": "\n".join(lines),
    }
