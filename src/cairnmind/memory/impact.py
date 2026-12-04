"""Records worth re-checking after a code change. Read-only: no model, no service, no write.

``build_impact`` takes what changed in a worktree since a commit and follows two kinds of
stored links from the changed files and symbols to records:

- ``relates_to``: extraction linked the record to a file or to a symbol because the quoted
  evidence names it; a symbol whose name is a plain word (``current``, ``status``) counts only
  when the quote writes it as code, by the rule documentation mentions follow (``impact_docs``);
- ``supported_by``: the record cites a snapshot of the file as its evidence.

A link means "worth checking", not that the record is wrong. The report is derived each
time and stored nowhere, so repeating it cannot duplicate anything, and it never touches
a record, a task state or a check result.

What changed is taken from Git and from the files themselves, not from the index: tracked
files that differ from the commit, files Git does not track yet, and, inside a file, every
definition whose text (with its decorators) differs between the commit and the worktree.
Which record is linked to what is taken from the index, so it is as fresh as the last
indexing and the last extraction.

Documentation files that mention a changed definition are listed too, even when no record points
at them (see ``cairnmind.memory.impact_docs`` for what counts as a mention).
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

from cairnmind.memory.brief import _git_out, _line, _scoped_records, _title
from cairnmind.memory.evidence import _FILE_KINDS, _QUOTE, THIRD_PARTY_WRITTEN, _metadata, evidence_states
from cairnmind.memory.impact_core import (
    MAX_FILE_BYTES,
    _definitions,
    _new_text,
    annotate,
    verdict_line,
)
from cairnmind.memory.impact_core import (
    _span as _span,
)
from cairnmind.memory.impact_docs import documentation_lines, documentation_mentions, written_as_code
from cairnmind.memory.memory_paths import git_pathspec
from cairnmind.pal.path_spelling import canonical_disk_path, resolve_under_roots, same_path
from cairnmind.scip.code_graph import CODE_GRAPH_NOT_BUILT, code_graph_pending
from cairnmind.storage.storage_query import db_find, eq, is_in

_STATUS = {"A": "added", "M": "modified", "D": "deleted", "T": "modified", "R": "renamed", "C": "added"}
_SYMBOL = {"modified": "its definition changed", "removed": "it is no longer defined there",
           "added": "it is newly defined there", "moved": "it is now defined in the renamed file",
           None: "its definition could not be compared"}


def _changes(root, commit, nested=()):
    """``{path relative to root: {"change", ...}}``: tracked differences with renames detected, and untracked files."""
    # A published memory snapshot is Cairnmind's own state, not a change to the code (#158), and so is
    # the memory of a project registered below this root (``nested``, #174).
    pathspec = git_pathspec(nested)
    raw = _git_out(root, "diff", "--name-status", "-M", "-z", "--relative", commit, *pathspec)
    untracked = _git_out(root, "ls-files", "--others", "--exclude-standard", "-z", *pathspec)
    if raw is None or untracked is None:
        raise ValueError("Cannot compare the worktree with that commit")
    parts = [part for part in raw.split("\0") if part]
    changed, index = {}, 0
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
    # A nested repository is listed as one directory; what changed inside it is not this comparison's to say.
    loose = {name for name in untracked.split("\0") if name and not name.endswith("/")}
    for name in loose:
        changed.setdefault(name, {"change": "added", "untracked": True})
    for name, entry in list(changed.items()):
        # Git compares its index: a path it calls deleted or renamed away can exist again as an untracked file.
        if name in loose and (entry["change"] == "deleted" or "renamed_to" in entry):
            if "renamed_to" in entry:
                changed[entry["renamed_to"]] = {"change": "added"}
            changed[name] = {"change": "modified", "untracked": True}
    return changed


def _old_text(root, commit, name):
    spec = f"{commit}:./{name}"
    size = _git_out(root, "cat-file", "-s", spec)
    if size is None or not size.isdigit() or int(size) > MAX_FILE_BYTES:
        return None
    # Read without trimming, by the same rules as the file on disk, so that both sides compare byte for byte.
    try:
        shown = subprocess.run(["git", "-C", str(root), "show", spec], capture_output=True, timeout=15, check=False,
                               env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
        return None if shown.returncode or b"\0" in shown.stdout else shown.stdout.decode("utf-8")
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return None


def _symbol_changes(root, commit, changed):
    """Per changed path: ``{symbol name: how it changed}``, or None when symbols cannot be compared."""
    result = {}
    for name, entry in changed.items():
        if "renamed_from" in entry:
            old_name, new_name = entry["renamed_from"], name
        elif "renamed_to" in entry:
            old_name, new_name = name, entry["renamed_to"]
        else:
            old_name = new_name = name
        old = _definitions(old_name, None if entry["change"] == "added" else _old_text(root, commit, old_name))
        new = _definitions(new_name, None if entry["change"] == "deleted" else _new_text(root, new_name))
        if entry["change"] == "deleted":
            result[name] = None if old is None else {key: "removed" for key in old}
        elif entry["change"] == "added":
            result[name] = None if new is None else {key: "added" for key in new}
        elif "renamed_to" in entry:
            # Nothing is defined at the earlier path any more, whether or not the text changed.
            result[name] = None if old is None else {
                key: "removed" if new is None or key not in new else "moved" if old[key] == new[key] else "modified"
                for key in old}
        elif old is None or new is None:
            result[name] = None
        else:
            result[name] = {key: "removed" if key not in new else "added" if key not in old else "modified"
                            for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    return result


def _relative(path, root, roots):
    """A stored absolute path as a path relative to ``root``, or None when it belongs to another registered root."""
    if not isinstance(path, str) or not path or "\x00" in path or not Path(path).is_absolute():
        return None
    resolved = resolve_under_roots(path, roots)
    if resolved is None or not same_path(resolved[0], root):
        return None
    return resolved[1]


def _batches(items, size=500):
    items = list(items)
    for offset in range(0, len(items), size):
        yield items[offset:offset + size]


def _change_text(entry):
    if "renamed_to" in entry:
        return f"renamed to {entry['renamed_to']}"
    if "renamed_from" in entry:
        return f"renamed from {entry['renamed_from']}"
    return "added (not tracked by Git yet)" if entry.get("untracked") else entry["change"]


def _count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def build_impact(store, project_id, since, worktree=None, *, pending=False):
    """The records linked to what changed in the worktree since commit ``since``, as rows and as text.

    Each row carries the ``fingerprint`` of the entry and a person's ``verdict`` on it, or None
    (see ``cairnmind.memory.impact_verdicts``). ``pending`` leaves out the rows that have a verdict.
    """
    from cairnmind.memory.memory_paths import (
        bound_metadata,
        foreign_memory_bindings,
        imported_source_ids,
        memory_bindings,
        nested_reserved,
        normalize_file_uri_path,
        record_is_imported,
        source_expected_sha256,
    )
    from cairnmind.memory.verification import _root
    project = store.resolve_project(project_id)
    root = _root(store, project["id"], worktree)
    if not isinstance(since, str) or not since.strip() or since.startswith(("-", "^")):
        raise ValueError("--since needs a commit, a tag or a branch name")
    if _git_out(root, "rev-parse", "--is-inside-work-tree") != "true":
        raise ValueError(f"Git could not be read in {_line(root)}; impact needs a Git worktree")
    commit = _git_out(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{since}^{{commit}}")
    # Anything but one object name (a negated revision, a range) would make the reads below mean something else.
    if not commit or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) is None:
        raise ValueError(f"Git does not know the commit {_line(since, 80)!r} in {_line(root)}")
    changed = _changes(root, commit, nested_reserved(store, root))
    symbols = _symbol_changes(root, commit, changed)
    roots = {canonical_disk_path(row["path"]) for row in db_find(
        store, "project_roots", {"project_id": project["id"]}, columns=("path",))} | {canonical_disk_path(root)}
    all_b = memory_bindings(store, project["id"])
    for_b = foreign_memory_bindings(store, project["id"], bindings=all_b, registered_roots=roots) if all_b else []
    imp = imported_source_ids(store, project["id"]) if all_b else set()

    def local_name(path, *, imported: bool = False, meta_root=None):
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
            # Apply memory bindings before local-root resolution so bound imported sources never
            # fall back onto an identically structured local root (#766).
            mapped = bound_metadata(store, project["id"], {"path": path}, bindings=eff_b).get("path")
            if isinstance(mapped, str) and mapped:
                path = mapped
        return _relative(path, root, roots)

    records = {record["id"]: record for record in _scoped_records(store, project["id"], root)
               if record.get("status") != "superseded"}
    links: dict[str, list[dict]] = {}

    def add(record_id, link):
        if link not in links.setdefault(record_id, []):
            links[record_id].append(link)

    # Links that extraction drew from a record to a file or a symbol named in its evidence.
    edges = [edge for edge in db_find(
        store, "edges", {"project_id": project["id"], "kind": "relates_to"},
        columns=("from_id", "to_id", "status", "source_id")) if str(edge.get("from_id", "")).startswith("record:")
        and edge["from_id"][7:] in records]
    nodes = {}
    for batch in _batches(sorted({edge["to_id"] for edge in edges})):
        nodes.update({row["id"]: row for row in db_find(
            store, "nodes", [eq("project_id", project["id"]), is_in("id", batch)],
            columns=("id", "kind", "label", "metadata", "source_id", "origin"))})
    for edge in edges:
        node = nodes.get(edge["to_id"])
        if not node or node.get("kind") not in ("file", "symbol"):
            continue
        rec_id = edge["from_id"][7:]
        is_imp = bool(
            all_b
            and (
                node.get("source_id") in imp
                or edge.get("source_id") in imp
                or node.get("origin") == "portable_import"
                or record_is_imported(records[rec_id], imp)
            )
        )
        n_meta = _metadata(node)
        raw_npath = n_meta.get("path")
        if isinstance(raw_npath, str) and raw_npath:
            if "\x00" in raw_npath:
                continue
            if not raw_npath.strip():
                raw_npath = node.get("label")
        else:
            raw_npath = node.get("label")
        name = local_name(raw_npath, imported=is_imp, meta_root=n_meta.get("root"))
        if name not in changed:
            continue
        link = {"via": "relates_to", "path": name, "change": _change_text(changed[name]),
                "link_status": edge.get("status") or "observed"}
        if node["kind"] == "symbol":
            known = symbols.get(name)
            if known is not None and node["label"] not in known:
                continue  # the file changed, but the definition this record names did not
            if not written_as_code(node["label"], _metadata(records[edge["from_id"][7:]]).get("evidence")):
                continue  # a plain word of the quote ("current", "status"), not the definition of that name
            link.update(symbol=node["label"], symbol_change=None if known is None else known[node["label"]])
        add(edge["from_id"][7:], link)

    # Records that cite a snapshot of a changed file as their evidence.
    cited = sorted({source_id for record in records.values() for source_id in record.get("source_ids") or []
                    if isinstance(source_id, str)})
    sources = {}
    for batch in _batches(cited):
        sources.update({row["id"]: row for row in db_find(
            store, "sources", [eq("project_id", project["id"]), is_in("id", batch)],
            columns=("id", "uri", "kind", "sha256", "metadata", "is_current", "created_at"))
            if row.get("kind") in _FILE_KINDS})
    digests = {}

    def worktree_digest(name):
        if name not in digests:
            text = _new_text(root, changed[name].get("renamed_to", name))
            digests[name] = None if text is None else hashlib.sha256(text.encode()).hexdigest()
        return digests[name]

    for record in records.values():
        for source_id in dict.fromkeys(record.get("source_ids") or []):
            source = sources.get(source_id) if isinstance(source_id, str) else None
            if source is None:
                continue
            s_meta = _metadata(source)
            raw_spath = s_meta.get("path")
            if isinstance(raw_spath, str) and raw_spath:
                if "\x00" in raw_spath:
                    continue
                if not raw_spath.strip():
                    raw_spath = source.get("uri")
            else:
                raw_spath = source.get("uri")
            name = local_name(raw_spath, imported=source_id in imp, meta_root=s_meta.get("root"))
            if name not in changed:
                continue
            if "renamed_to" not in changed[name] and source_expected_sha256(source) == worktree_digest(name):
                continue  # the record was written from the file as it is now: there is nothing newer to check
            add(record["id"], {"via": "supported_by", "path": name, "change": _change_text(changed[name]),
                               "snapshot": str(source.get("created_at") or "")[:10],
                               "snapshot_is_current": bool(source.get("is_current"))})
    states = evidence_states(store, project["id"], [records[record_id] for record_id in links
                                                    if any(link["via"] == "supported_by" for link in links[record_id])])
    rows = []
    for record_id in sorted(links, key=lambda item: (records[item]["kind"], item)):
        record = records[record_id]
        row = {"id": record_id, "kind": record["kind"], "status": record["status"], "title": _title(record),
               "links": sorted(links[record_id], key=lambda link: (link["via"], link["path"], link.get("symbol") or ""))}
        if record["kind"] == "task":
            row["task_state"] = _metadata(record).get("state", "todo")
        if record_id in states:
            row.update(evidence_state=states[record_id]["evidence_state"],
                       quote_survives=states[record_id]["quote_survives"])
            if "degraded_by" in states[record_id]:
                row["degraded_by"] = states[record_id]["degraded_by"]
        rows.append(row)
    annotate(store, project["id"], root, changed, records, rows)
    shown = [row for row in rows if not (pending and row["verdict"])]
    # A rename is one changed file, known under two names.
    files = {name for name, entry in changed.items() if "renamed_to" not in entry}
    linked_files = {changed[link["path"]].get("renamed_to", link["path"]) for row in rows for link in row["links"]}
    lines = [f"Records worth re-checking in {_line(project['name'], 60)} ({_line(root)}) after the changes since "
             f"{_line(since, 60)} ({commit[:12]})",
             "A link means \"worth checking\", not that the record is wrong. Nothing was written. "
             "Links are as fresh as the last indexing."]
    warnings = [CODE_GRAPH_NOT_BUILT] if code_graph_pending(project) else []  # the symbols it links to are rebuilt by indexing (#286)
    lines += warnings
    if not changed:
        lines.append("Nothing in this worktree differs from that commit.")
    elif not rows:
        lines.append(f"No record is linked to the {_count(len(files), 'changed file')}.")
    for row in shown:
        state = f", {_line(row['task_state'], 30)}" if "task_state" in row else ""
        lines += ["", f"[{row['kind']}] {row['status']}{state}: {row['title']} ({_line(row['id'], 60)})"]
        for link in row["links"]:
            where = f"{_line(link['path'], 120)}, which was {_line(link['change'], 140)}"
            if link["via"] == "relates_to":
                proposed = "" if link["link_status"] == "observed" else f" (link {_line(link['link_status'], 20)})"
                if "symbol" in link:
                    lines.append(f"  - names {_line(link['symbol'], 80)} in {where}; "
                                 f"{_SYMBOL[link['symbol_change']]}{proposed}")
                else:
                    lines.append(f"  - names the file {where}{proposed}")
            else:
                evidence = ""
                if row.get("evidence_state") == "evidence_replaced":
                    evidence = f"; {_QUOTE[row['quote_survives']]}"
                elif row.get("evidence_state") == "orphaned":
                    evidence = "; no supporting source has a current version"
                elif row.get("evidence_state") == "degraded" and row.get("degraded_by") == "third_party_tool":
                    evidence = "; " + THIRD_PARTY_WRITTEN[0].lower() + THIRD_PARTY_WRITTEN[1:] + ", never verified"
                elif row.get("evidence_state") == "degraded":
                    evidence = "; written by, or resting only on, an external client's session, never verified"
                snapshot = f" from {_line(link['snapshot'], 10)}" if link["snapshot"] else ""
                lines.append(f"  - rests on a snapshot{snapshot} of {where}{evidence}")
        checked = verdict_line(row, _line)
        if checked:
            lines.append(checked)
    # Pages no record points at: documentation that mentions a definition changed in this range.
    documentation = documentation_mentions(root, changed, symbols)
    lines += documentation_lines(documentation)
    if changed and rows:
        rest = len(files) - len(linked_files)
        lines += ["", f"{_count(len(rows), 'record')} linked to {len(linked_files)} of "
                      f"{_count(len(files), 'changed file')}"
                      + (f"; {_count(rest, 'changed file')} with no linked record" if rest else "")]
    if len(shown) < len(rows):
        lines.append(f"{_count(len(rows) - len(shown), 'record')} already checked and not shown (--pending)")
    return {"project": {"id": project["id"], "name": project["name"]}, "worktree": str(root), "since": since,
            "commit": commit,
            "changed_files": [{"path": name, **entry, "symbols": symbols.get(name)}
                              for name, entry in sorted(changed.items(), key=lambda item: PurePosixPath(item[0]).parts)],
            "records": shown, "text": "\n".join(lines), "documentation": documentation,
            **({"warnings": warnings} if warnings else {})}
