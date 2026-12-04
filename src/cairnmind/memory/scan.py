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
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from cairnmind.memory.brief import _git_out, _line, _scoped_records, _title
from cairnmind.memory.evidence import _metadata
from cairnmind.memory.impact import _STATUS, _batches, _change_text, _changes, _new_text, _old_text, _relative
from cairnmind.memory.impact_docs import written_as_code
from cairnmind.memory.memory_paths import (
    bound_metadata,
    foreign_memory_bindings,
    git_pathspec,
    imported_source_ids,
    is_file_backed_source,
    memory_bindings,
    nested_reserved,
    normalize_file_uri_path,
    record_is_imported,
)
from cairnmind.memory.symbol_anchor import (
    SYMBOL_ANCHOR_KINDS,
    find_symbol_in_analysis,
    posix_path,
    validate_symbol_anchor,
)
from cairnmind.pal.path_spelling import canonical_disk_path, same_path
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


def _diff_commits(root: Path, base: str, target: str, nested=()) -> dict[str, dict[str, Any]]:
    """Diff two committed trees ``base`` -> ``target`` with rename detection."""
    pathspec = git_pathspec(nested)
    raw = _git_out(root, "diff", "--name-status", "-M", "-z", "--relative", base, target, *pathspec)
    if raw is None:
        raise ValueError("Cannot compare those Git revisions")
    parts = [part for part in raw.split("\0") if part]
    changed: dict[str, dict[str, Any]] = {}
    index = 0
    while index < len(parts):
        code = parts[index][:1]
        if code in "RC" and index + 2 < len(parts):
            old, new = parts[index + 1], parts[index + 2]
            if code == "R":
                changed[old] = {"change": "renamed", "renamed_to": new}
                changed[new] = {"change": "renamed", "renamed_from": old}
            else:
                changed[new] = {"change": "added"}
            index += 3
        elif index + 1 < len(parts):
            changed[parts[index + 1]] = {"change": _STATUS.get(code, "modified")}
            index += 2
        else:
            break
    return changed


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

    roots = {
        canonical_disk_path(row["path"])
        for row in db_find(store, "project_roots", {"project_id": project["id"]}, columns=("path",))
        if isinstance(row.get("path"), str) and row["path"]
    } | {canonical_disk_path(root)}
    all_b = memory_bindings(store, project["id"])
    for_b = foreign_memory_bindings(store, project["id"], bindings=all_b, registered_roots=roots) if all_b else []
    imp = imported_source_ids(store, project["id"]) if all_b else set()

    def local_name(path: Any, *, imported: bool = False, meta_root: Any = None) -> str | None:
        eff_b = all_b if imported else for_b
        if isinstance(meta_root, str) and meta_root:
            if "\x00" in meta_root:
                return None
            if meta_root.strip():
                eff_root = (
                    bound_metadata(store, project["id"], {"root": meta_root}, bindings=eff_b).get("root")
                    if eff_b
                    else meta_root
                )
                if isinstance(eff_root, str) and eff_root.strip() and not same_path(eff_root, root):
                    return None
        if not isinstance(path, str) or not path or "\x00" in path:
            return None
        if "://" in path:
            path = normalize_file_uri_path(path)
            if not isinstance(path, str) or not path:
                return None
        if eff_b:
            mapped = bound_metadata(store, project["id"], {"path": path}, bindings=eff_b).get("path")
            if isinstance(mapped, str) and mapped:
                path = mapped
        return _relative(path, root, roots)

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

    def _safe_rel_cand(cand: Any) -> str | None:
        if not isinstance(cand, str) or "\x00" in cand or not cand.strip():
            return None
        norm = cand.strip().replace("\\", "/")
        p = PurePosixPath(norm)
        w = PureWindowsPath(norm)
        if (
            p.is_absolute()
            or not p.parts
            or ".." in p.parts
            or w.is_absolute()
            or bool(w.drive)
            or bool(w.root)
        ):
            return None
        out = p.as_posix()
        return None if not out or out == "." else out

    def _cited_source_local_rel(record: dict[str, Any], src: dict[str, Any]) -> str | None:
        src_meta = _metadata(src)
        src_imp = bool(
            all_b
            and (
                src["id"] in imp
                or src.get("origin") == "portable_import"
                or record_is_imported(record, imp)
            )
        )
        eff_b = all_b if src_imp else for_b
        meta_root = src_meta.get("root")
        root_matches = False
        if isinstance(meta_root, str) and meta_root:
            if "\x00" in meta_root:
                return None
            if meta_root.strip():
                eff_root = (
                    bound_metadata(store, project["id"], {"root": meta_root}, bindings=eff_b).get("root")
                    if eff_b
                    else meta_root
                )
                if isinstance(eff_root, str) and eff_root.strip():
                    if not same_path(eff_root, root):
                        return None
                    root_matches = True

        raw_p: str | None = None
        mp = src_meta.get("path")
        if isinstance(mp, str) and mp:
            if "\x00" in mp:
                return None
            if mp.strip():
                raw_p = mp
        if raw_p is None:
            u = src.get("uri")
            if isinstance(u, str) and u:
                if "\x00" in u:
                    return None
                if "://" in u:
                    raw_p = normalize_file_uri_path(u)
                    if raw_p is None:
                        return None
                elif u.strip():
                    raw_p = u

        if isinstance(raw_p, str) and raw_p:
            win_p = PureWindowsPath(raw_p)
            is_abs = (
                Path(raw_p).is_absolute()
                or PurePosixPath(raw_p).is_absolute()
                or win_p.is_absolute()
                or bool(win_p.drive)
                or bool(win_p.root)
            )
            if is_abs:
                rel = local_name(raw_p, imported=src_imp, meta_root=meta_root)
                return posix_path(rel) if isinstance(rel, str) and rel else None

        rel_candidates: list[Any] = [raw_p, src_meta.get("relative_path")]
        for ref_key in ("evidence_ref", "portable_ref"):
            ref_val = src_meta.get(ref_key)
            if isinstance(ref_val, dict):
                rel_candidates.append(ref_val.get("file_path"))
        safe_rel = next((r for r in (_safe_rel_cand(c) for c in rel_candidates) if r is not None), None)
        if safe_rel is None:
            return None
        if root_matches:
            return safe_rel
        if src_imp and eff_b:
            local_targets = {canonical_disk_path(loc) for _, loc in eff_b}
            return safe_rel if len(local_targets) == 1 and same_path(next(iter(local_targets)), root) else None
        return safe_rel if len(roots) == 1 and same_path(next(iter(roots)), root) else None

    for record_id in sorted(records, key=lambda rid: (records[rid]["kind"], rid)):
        record = records[record_id]
        own = _metadata(record)
        anchor = validate_symbol_anchor(own.get("symbol_anchor"))
        if anchor is None:
            continue
        path = posix_path(anchor["path"])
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
            has_exact_match = any(rel == path for _, rel in resolved_rels)
            has_code_cited = any(s.get("kind") in ("code", "file") for s in file_cited)
            has_doc_in_root = (not has_code_cited) and any(rel is not None for _, rel in resolved_rels)
            if not (has_exact_match or has_doc_in_root):
                continue
        elif not has_explicit_rec_scope and record_is_imported(record, imp) and all_b:
            local_targets = {canonical_disk_path(loc) for _, loc in all_b}
            if not any(same_path(loc, root) for loc in local_targets):
                continue
        if path not in changed:
            continue
        handled_record_ids.add(record_id)
        entry = changed[path]
        target_path = entry.get("renamed_to", path)
        if entry.get("change") == "deleted":
            state = "symbol_gone"
        else:
            analysis = new_analysis(path)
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
        if not isinstance(name, str) or name not in changed:
            continue
        sym_label = str(node.get("label") or "")
        if not written_as_code(sym_label, _metadata(record).get("evidence")):
            continue
        entry = changed[name]
        old_a = old_analysis(name)
        new_a = new_analysis(name)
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
                f"  [{item['state']}] [{item['kind']}] {item['status']}: {item['title']} "
                f"({item['symbol']} in {item['path']}, {item['file_change']}) [{item['id']}]"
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
