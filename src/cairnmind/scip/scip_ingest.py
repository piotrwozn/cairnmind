"""Translate binary SCIP indexes into Cairnmind code-graph analyses and persist them in ArcadeDB.

Zero ArcadeDB schema migration is needed: SCIP analyses are stored in
``sources.metadata.analysis`` with ``analysis_version = "scip-v1:<indexer>@<version>:<digest>"``
and ``source = "scip"``. ``ingest._graph_parts`` consumes these pre-resolved symbols,
imports, external modules, calls, and references to emit standard Cairnmind graph nodes
and edges (``defines``, ``imports``, ``test_imports``, ``calls``, ``references``).
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote

from cairnmind.config import Settings
from cairnmind.memory.memory_paths import (
    has_control_chars,
    imported_source_ids,
    normalize_file_uri_path,
)
from cairnmind.pal.path_spelling import canonical_disk_path, match_registered_root, path_within, same_path
from cairnmind.scip import scip_consent
from cairnmind.scip.scip_manager import ScipError, cleanup_temp_index, ensure_indexer, run_indexer
from cairnmind.scip.scip_proto import (
    CALLABLE_KINDS,
    ROLE_DEFINITION,
    ROLE_FORWARD_DEFINITION,
    ROLE_IMPORT,
    ScipIndex,
    ScipSymbolInfo,
    is_local_symbol,
    parse_scip_file,
    parse_scip_symbol,
)
from cairnmind.scip.scip_registry import (
    EXTENSION_TO_LANGUAGE,
    INDEXERS,
    LANGUAGE_TO_INDEXER,
    detect_project_languages,
    indexers_for_languages,
)
from cairnmind.storage.storage_query import col, db_find, db_update_where, eq, is_in, is_null

SCIP_ANALYSIS_PREFIX = "scip-v1:"
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


def is_scip_analysis_version(version: Any) -> bool:
    """True when ``version`` marks a SCIP-produced source analysis."""
    return isinstance(version, str) and version.startswith(SCIP_ANALYSIS_PREFIX)


def _normalize_language(doc_lang: str, path: Path) -> str:
    raw = (doc_lang or "").strip().lower()
    aliases = {
        "golang": "go",
        "c++": "cpp",
        "c#": "csharp",
        "cs": "csharp",
        "kt": "kotlin",
        "rs": "rust",
        "rb": "ruby",
    }
    if raw in aliases:
        return aliases[raw]
    if raw in LANGUAGE_TO_INDEXER:
        return raw
    return EXTENSION_TO_LANGUAGE.get(path.suffix.lower(), raw or "code")


def _enclosing_symbol(line: int, symbols: list[dict[str, Any]]) -> tuple[str, int] | None:
    """Find the innermost non-parameter symbol covering 1-based ``line``."""
    best: dict[str, Any] | None = None
    best_span = 1 << 60
    for sym in symbols:
        if sym.get("kind") == "parameter":
            continue
        start = sym["line_start"]
        end = sym["line_end"]
        if start <= line <= end:
            span = end - start
            if span < best_span:
                best = sym
                best_span = span
    if best is None:
        return None
    return best["name"], best["line_start"]


def scip_to_file_analyses(
    index: ScipIndex,
    root: Path,
    *,
    indexer: str = "",
    version: str = "",
) -> dict[Path, dict[str, Any]]:
    """Convert a decoded ``ScipIndex`` into Cairnmind per-file analysis dicts keyed by resolved Path."""
    try:
        real_root = Path(root).resolve()
    except (OSError, ValueError, RuntimeError):
        return {}
    tool_name = indexer or index.metadata.tool_info.name or "scip"
    tool_version = version or index.metadata.tool_info.version or "unknown"

    # Build lookup of SymbolInformation across documents and external_symbols.
    sym_info: dict[str, ScipSymbolInfo] = {}
    for info in index.external_symbols:
        if info.symbol:
            sym_info[info.symbol] = info

    doc_paths: list[tuple[Path, Any]] = []
    for doc in index.documents:
        for info in doc.symbols:
            if info.symbol:
                sym_info[info.symbol] = info
        if not doc.relative_path:
            continue
        try:
            candidate = (real_root / PurePosixPath(doc.relative_path)).resolve()
            candidate.relative_to(real_root)
        except (OSError, ValueError, RuntimeError):
            continue  # Never allow a SCIP document to escape the registered project root.
        doc_paths.append((canonical_disk_path(candidate), doc))

    # Pass 1: collect canonical definitions for every non-local SCIP symbol.
    definitions: dict[str, dict[str, Any]] = {}
    file_symbols: dict[Path, list[dict[str, Any]]] = {}
    file_symbol_dedupe: dict[Path, set[tuple[str, int]]] = {}

    for abs_path, doc in doc_paths:
        syms = file_symbols.setdefault(abs_path, [])
        seen_keys = file_symbol_dedupe.setdefault(abs_path, set())
        for occ in doc.occurrences:
            if not occ.symbol or is_local_symbol(occ.symbol):
                continue
            is_def = bool(occ.symbol_roles & ROLE_DEFINITION)
            is_fwd = bool(occ.symbol_roles & ROLE_FORWARD_DEFINITION)
            if not is_def and not is_fwd:
                continue
            if is_fwd and occ.symbol in definitions:
                continue

            line_start = max(1, occ.start_line + 1)
            raw_end = (occ.enclosing_end_line + 1) if occ.enclosing_end_line is not None else (occ.end_line + 1)
            line_end = max(line_start, raw_end)
            parsed = parse_scip_symbol(occ.symbol, sym_info.get(occ.symbol))
            name = parsed["name"]
            if not name:
                continue

            key = (name, line_start)
            if key not in seen_keys:
                seen_keys.add(key)
                sym_entry: dict[str, Any] = {
                    "name": name,
                    "kind": parsed["kind"],
                    "line_start": line_start,
                    "line_end": line_end,
                    "scip_symbol": occ.symbol,
                }
                if parsed.get("owner"):
                    sym_entry["owner"] = parsed["owner"]
                if parsed.get("member"):
                    sym_entry["member"] = parsed["member"]
                syms.append(sym_entry)

            if is_def or occ.symbol not in definitions:
                definitions[occ.symbol] = {
                    "path": str(abs_path),
                    "name": name,
                    "line_start": line_start,
                    "kind": parsed["kind"],
                    "package": parsed.get("package", ""),
                }

    # Pass 2: resolve imports, external modules, calls, and references per document.
    analyses: dict[Path, dict[str, Any]] = {}
    for abs_path, doc in doc_paths:
        syms = sorted(file_symbols.get(abs_path, []), key=lambda s: (s["line_start"], s["name"]))
        lang = _normalize_language(doc.language, abs_path)

        resolved_imports_map: dict[str, int] = {}
        external_imports_map: dict[str, int] = {}
        resolved_calls: list[dict[str, Any]] = []
        resolved_refs: list[dict[str, Any]] = []
        seen_calls: set[tuple[str | None, int | None, str, str, int, int]] = set()
        seen_refs: set[tuple[str | None, int | None, str, str, int, int]] = set()

        for occ in doc.occurrences:
            if not occ.symbol or is_local_symbol(occ.symbol):
                continue
            line = max(1, occ.start_line + 1)
            is_def = bool(occ.symbol_roles & ROLE_DEFINITION)
            is_imp = bool(occ.symbol_roles & ROLE_IMPORT)
            defn = definitions.get(occ.symbol)

            if is_def:
                continue

            if defn is None:
                if is_imp:
                    parsed = parse_scip_symbol(occ.symbol, sym_info.get(occ.symbol))
                    module_label = parsed.get("package") or parsed.get("name")
                    if module_label and module_label not in external_imports_map:
                        external_imports_map[module_label] = line
                continue

            target_path = defn["path"]
            if target_path != str(abs_path):
                prev_line = resolved_imports_map.get(target_path)
                if prev_line is None or line < prev_line:
                    resolved_imports_map[target_path] = line

            if is_imp:
                continue

            owner = _enclosing_symbol(line, syms)
            owner_name, owner_line = owner if owner else (None, None)
            # Avoid noisy self-edges on a symbol's own declaration header.
            if (
                target_path == str(abs_path)
                and owner_name == defn["name"]
                and owner_line == defn["line_start"]
                and line == defn["line_start"]
            ):
                continue

            edge_key = (owner_name, owner_line, target_path, defn["name"], defn["line_start"], line)
            payload = {
                "line": line,
                "owner_name": owner_name,
                "owner_line": owner_line,
                "target_path": target_path,
                "target_name": defn["name"],
                "target_line": defn["line_start"],
            }
            if defn["kind"] in CALLABLE_KINDS:
                if edge_key not in seen_calls:
                    seen_calls.add(edge_key)
                    resolved_calls.append(payload)
            else:
                if edge_key not in seen_refs:
                    seen_refs.add(edge_key)
                    resolved_refs.append(payload)

        # Also incorporate explicit SymbolInformation.relationships (e.g. implements / overrides).
        sym_by_scip = {s["scip_symbol"]: s for s in syms if s.get("scip_symbol")}
        for info in doc.symbols:
            owner_sym = sym_by_scip.get(info.symbol)
            if not owner_sym:
                continue
            for rel in info.relationships:
                if not rel.symbol or is_local_symbol(rel.symbol):
                    continue
                target_def = definitions.get(rel.symbol)
                if not target_def:
                    continue
                if target_def["path"] != str(abs_path) and target_def["path"] not in resolved_imports_map:
                    resolved_imports_map[target_def["path"]] = owner_sym["line_start"]
                edge_key = (
                    owner_sym["name"],
                    owner_sym["line_start"],
                    target_def["path"],
                    target_def["name"],
                    target_def["line_start"],
                    owner_sym["line_start"],
                )
                if edge_key not in seen_refs:
                    seen_refs.add(edge_key)
                    resolved_refs.append(
                        {
                            "line": owner_sym["line_start"],
                            "owner_name": owner_sym["name"],
                            "owner_line": owner_sym["line_start"],
                            "target_path": target_def["path"],
                            "target_name": target_def["name"],
                            "target_line": target_def["line_start"],
                        }
                    )

        resolved_imports = [
            {"target_path": target, "line": line}
            for target, line in sorted(resolved_imports_map.items(), key=lambda item: (item[1], item[0]))
        ]
        external_imports = [
            {"module": mod, "line": line}
            for mod, line in sorted(external_imports_map.items(), key=lambda item: (item[1], item[0]))
        ]

        core_payload = {
            "language": lang,
            "source": "scip",
            "symbols": syms,
            "imports": [],
            "calls": [],
            "resolved_imports": resolved_imports,
            "external_imports": external_imports,
            "resolved_calls": resolved_calls,
            "resolved_references": resolved_refs,
        }
        digest = hashlib.sha256(
            json.dumps(core_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:12]
        core_payload["scip_version"] = f"{SCIP_ANALYSIS_PREFIX}{tool_name}@{tool_version}:{digest}"
        analyses[abs_path] = core_payload

    return analyses


def _validate_registered_root(store, project_id: str, root: Path) -> Path:
    rows = db_find(
        store,
        "project_roots",
        {"project_id": project_id},
        columns=("path",),
    )
    matched = match_registered_root(root, [r["path"] for r in rows if isinstance(r.get("path"), str)])
    if matched is None:
        resolved = canonical_disk_path(root)
        raise ValueError(f"Root {resolved} is not registered for project {project_id}")
    return canonical_disk_path(matched)


def stale_scip_files(store) -> dict[str, int]:
    """Per project, the files edited since an indexer described them: no SCIP symbols or edges until it runs again."""
    active = {
        row["id"]
        for row in db_find(store, "projects", [is_null("removed_at")], columns=("id",))
        if isinstance(row.get("id"), str)
    }
    if not active:
        return {}
    counts: dict[str, int] = {}
    for row in db_find(store, "sources", (eq("is_current", True), eq("metadata.scip_stale", True)),
                       columns=("project_id",)):
        pid = row.get("project_id")
        if isinstance(pid, str) and pid in active:
            counts[pid] = counts.get(pid, 0) + 1
    return counts


def _current_sources(store, project_id: str, *, root: Path | None = None) -> dict[Path, dict[str, Any]]:
    canon_root = canonical_disk_path(root) if root is not None else None
    imported = imported_source_ids(store, project_id)
    rows = db_find(
        store,
        "sources",
        [eq("project_id", project_id), eq("is_current", True), is_in("kind", ("code", "document", "file"))],
        columns=(
            "id",
            "uri",
            "kind",
            "sha256",
            "origin",
            col("metadata.path", "path"),
            col("metadata.root", "root"),
            col("metadata.analysis_version", "analysis_version"),
        ),
    )

    def _decode_abs(raw: Any) -> tuple[Path | None, bool]:
        if raw is None:
            return None, False
        if not isinstance(raw, str) or has_control_chars(raw):
            return None, True
        val = raw.strip()
        if not val:
            return None, False
        if "://" in val:
            if has_control_chars(unquote(val)):
                return None, True
            dec = normalize_file_uri_path(val)
            if dec is None or not Path(dec).is_absolute():
                return None, True
            return Path(dec), False
        if not Path(val).is_absolute():
            return None, True
        return Path(val), False

    def _score(item: dict[str, Any], target_uri: str) -> tuple[int, int]:
        uri_rank = 1 if item.get("uri") == target_uri else 0
        kind_rank = {"code": 2, "document": 1}.get(str(item.get("kind") or ""), 0)
        return (uri_rank, kind_rank)

    found: dict[Path, dict[str, Any]] = {}
    for row in rows:
        if row.get("origin") == "portable_import" or row.get("id") in imported:
            continue
        r_root = row.get("root")
        if r_root is not None:
            if not isinstance(r_root, str) or has_control_chars(r_root):
                continue
            if r_root.strip():
                if not Path(r_root).is_absolute():
                    continue
                if canon_root is not None and not same_path(r_root, canon_root):
                    continue
        fs_path, bad_path = _decode_abs(row.get("path"))
        fs_uri, bad_uri = _decode_abs(row.get("uri"))
        if bad_path or bad_uri:
            continue
        chosen = fs_path if fs_path is not None else fs_uri
        if chosen is None:
            continue
        if fs_path is not None and fs_uri is not None and not same_path(fs_path, fs_uri):
            continue
        try:
            canon = canonical_disk_path(chosen)
        except OSError:
            continue
        if canon_root is not None and not path_within(canon, canon_root):
            continue
        if isinstance(r_root, str) and r_root.strip() and not path_within(canon, canonical_disk_path(r_root)):
            continue
        prev = found.get(canon)
        target_uri = str(canon)
        if prev is not None and _score(prev, target_uri) >= _score(row, target_uri):
            continue
        found[canon] = row
    return found


def _inside(root: Path, relative: str) -> Path:
    """The resolved path of a repository-relative ``relative``; ValueError when it leaves ``root``."""
    try:
        real_root = Path(root).resolve()
        path = (real_root / PurePosixPath(relative)).resolve()
        path.relative_to(real_root)
    except (OSError, ValueError, RuntimeError):
        raise ValueError(f"The path {relative!r} lies outside the repository.") from None
    return canonical_disk_path(path)


def read_manifest(manifest: Path, root: Path) -> dict[Path, str]:
    """A manifest (JSON list of ``{"path", "sha256"}``: the SHA-256 of each file the index was built from) as
    resolved path -> hash. A path that leaves ``root`` refuses the whole manifest."""
    root = canonical_disk_path(root)
    with Path(manifest).open("rb") as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("The manifest is too large.")
    try:
        rows = json.loads(raw)
    except ValueError:
        raise ValueError("The manifest is not JSON.") from None
    hashes: dict[Path, str] = {}
    for row in rows if isinstance(rows, list) else [None]:
        digest = row.get("sha256") if isinstance(row, dict) else None
        if not (isinstance(row, dict) and isinstance(row.get("path"), str) and isinstance(digest, str)
                and re.fullmatch(r"[0-9a-f]{64}", digest.lower())):
            raise ValueError("The manifest must be a list of entries with a path and a SHA-256.")
        hashes[_inside(root, row["path"])] = digest.lower()
    return hashes


def write_manifest(scip_path: Path, root: Path) -> tuple[Path, int]:
    """Write the manifest of the files the index at ``scip_path`` names, as hashed in ``root`` now, beside it."""
    root = canonical_disk_path(root)
    rows = []
    for doc in parse_scip_file(scip_path).documents:
        try:
            path = _inside(root, doc.relative_path)
        except ValueError:
            continue
        if path.is_file():  # a document without its file stays unnamed, and is named when imported
            rows.append({"path": doc.relative_path, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    out = Path(scip_path).with_name(Path(scip_path).name + ".manifest.json")
    out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    return out, len(rows)


def _lookup_path_key(mapping: Mapping[Path, Any], path: Path) -> Any:
    if path in mapping:
        return mapping[path]
    target = unicodedata.normalize("NFC", str(path))
    matches = [k for k in mapping if unicodedata.normalize("NFC", str(k)) == target]
    return mapping[matches[0]] if len(matches) == 1 else None


def _screen_documents(decoded: ScipIndex, root: Path, by_path: dict[Path, dict[str, Any]],
                      content_hashes: Mapping[Path, str | None] | None) -> tuple[list[Any], list[dict[str, str]]]:
    """The documents that describe the stored content, and the others with the reason each is left out."""
    kept: list[Any] = []
    skipped: list[dict[str, str]] = []
    for doc in decoded.documents:
        try:
            path = canonical_disk_path((root / PurePosixPath(doc.relative_path)).resolve())
        except (OSError, ValueError, RuntimeError):
            kept.append(doc)  # scip_to_file_analyses refuses it
            continue
        row = _lookup_path_key(by_path, path)
        if row is not None:
            resolved_path = next((k for k in by_path if by_path[k] is row), path)
            reason = _mismatch(doc, resolved_path, row, content_hashes)
        else:  # no stored copy: counted as unmatched, but with hashes given the tree is still checked
            reason = None if content_hashes is None else _unstored_mismatch(path, content_hashes)
        if reason:
            skipped.append({"path": doc.relative_path, "reason": reason})
        else:
            kept.append(doc)
    return kept, skipped


def _mismatch(doc: Any, path: Path, row: dict[str, Any], content_hashes: Mapping[Path, str | None] | None) -> str | None:
    # By the file's own extension: the language an untrusted index declares for it decides nothing.
    if EXTENSION_TO_LANGUAGE.get(path.suffix.lower()) not in LANGUAGE_TO_INDEXER:
        return "not a source file of a SCIP language"
    if content_hashes is not None:
        if path not in content_hashes:
            return "no hash was given for the file"
        if content_hashes[path] != row.get("sha256"):
            return "the file differs from what the indexer read"
    try:
        raw = path.read_bytes()
    except OSError:
        return "the file is absent or cannot be read"
    if hashlib.sha256(raw).hexdigest() != row.get("sha256"):
        return "the file on disk is not the stored copy"
    last = max((max(o.start_line, o.end_line, o.enclosing_end_line or 0) for o in doc.occurrences), default=0)
    if last >= raw.count(b"\n") + 1:
        return "the index names lines the file does not have"
    return None


def _unstored_mismatch(path: Path, content_hashes: Mapping[Path, str | None]) -> str | None:
    if path not in content_hashes:
        return "no hash was given for the file"
    try:
        raw = path.read_bytes()
    except OSError:
        return "the file is absent or cannot be read"
    if hashlib.sha256(raw).hexdigest() != content_hashes[path]:
        return "the file differs from what the indexer read"
    return None


def apply_scip_index(
    store,
    project_id: str,
    root: Path,
    scip_path: Path,
    *,
    indexer: str = "",
    version: str = "",
    content_hashes: Mapping[Path, str | None] | None = None,
    stated_by_person: bool = False,
) -> dict[str, Any]:
    """Decode ``scip_path``, persist SCIP analyses on matching project sources, and rebuild the graph.

    A document is attached only to a source it describes: ``content_hashes`` (path -> SHA-256 of the file when the
    indexer started, given by a run Cairnmind made itself) and the file on disk must both equal the stored copy,
    and no line it names may lie beyond the file. The others are left out and listed in ``skipped``. An index
    imported from elsewhere carries its hashes in a manifest (``content_hashes``); without one only the person's
    statement that the index matches the tree (``stated_by_person``) lets it in, and it is recorded in the result.
    Only the command line sets that flag: the service, MCP and agents never reach it."""
    from cairnmind.scip.ingest import forget_index_signature, index_project

    if content_hashes is None and not stated_by_person:
        raise ValueError("An index is imported only with a manifest of the hashes of its files or the person's "
                         "statement that it matches the current tree.")

    project = store.resolve_project(project_id)
    pid = project["id"]
    resolved_root = _validate_registered_root(store, pid, root)

    decoded = parse_scip_file(scip_path)
    tool_name = indexer or decoded.metadata.tool_info.name or "imported"
    tool_version = version or decoded.metadata.tool_info.version or "external"

    # Ensure source rows exist before attaching SCIP analyses.
    by_resolved_path = _current_sources(store, pid, root=resolved_root)
    if not by_resolved_path:
        index_project(store, pid)
        by_resolved_path = _current_sources(store, pid, root=resolved_root)
    kept_documents, skipped = _screen_documents(decoded, resolved_root, by_resolved_path, content_hashes)
    analyses = scip_to_file_analyses(
        ScipIndex(metadata=decoded.metadata, documents=kept_documents, external_symbols=decoded.external_symbols),
        resolved_root, indexer=tool_name, version=tool_version)

    updated = 0
    unchanged = 0
    unmatched = 0
    symbols_total = 0
    calls_total = 0
    refs_total = 0

    for abs_path, analysis in analyses.items():
        row = _lookup_path_key(by_resolved_path, abs_path)
        if not row:
            unmatched += 1
            continue
        symbols_total += len(analysis["symbols"])
        calls_total += len(analysis["resolved_calls"])
        refs_total += len(analysis["resolved_references"])
        scip_ver = analysis["scip_version"]
        if row.get("analysis_version") == scip_ver and row.get("kind") == "code":
            unchanged += 1
            continue
        db_update_where(
            store,
            "sources",
            set_fields={
                "kind": "code",
                "metadata.analysis": analysis,
                "metadata.analysis_version": scip_ver,
                "metadata.language": analysis["language"],
                "metadata.scip_stale": False,
            },
            where={"id": row["id"]},
        )
        updated += 1

    forget_index_signature(store, pid)
    graph_result = index_project(store, pid)
    return {
        "project_id": pid,
        "root": str(resolved_root),
        "indexer": tool_name,
        "version": tool_version,
        "documents": len(decoded.documents),
        "files_updated": updated,
        "files_unchanged": unchanged,
        "files_unmatched": unmatched,
        "files_skipped": len(skipped),
        "skipped": skipped[:20],
        "skipped_not_listed": max(0, len(skipped) - 20),
        "tree_match": "hashes" if content_hashes is not None else "stated by the person",
        "symbols": symbols_total,
        "calls": calls_total,
        "references": refs_total,
        "graph": {
            "nodes": graph_result.get("nodes", 0),
            "edges": graph_result.get("edges", 0),
            "graph_unchanged": graph_result.get("graph_unchanged", False),
        },
    }


def index_project_scip(
    store,
    settings: Settings,
    project_id: str,
    *,
    languages: list[str] | None = None,
    worktree: Path | str | None = None,
    allow_download: bool = True,
    background: bool = False,
) -> dict[str, Any]:
    """Detect supported SCIP languages in a project, download/run indexers, and ingest into ArcadeDB.

    ``background`` is the service worker: it installs nothing and runs only the indexers (exact version) the
    person enabled the project for with `cairnmind scip enable`."""
    project = store.resolve_project(project_id)
    pid = project["id"]
    root = _validate_registered_root(store, pid, Path(worktree) if worktree else Path(project["root"]))

    detected = detect_project_languages(root)
    if languages:
        requested = [lang.strip().lower() for lang in languages if lang.strip()]
        selected_langs = requested
    else:
        selected_langs = [item["language"] for item in detected]
        if settings.scip_languages:
            allowed = {str(lang).strip().lower() for lang in settings.scip_languages}
            selected_langs = [lang for lang in selected_langs if lang in allowed]

    indexer_ids = indexers_for_languages(selected_langs)
    results: list[dict[str, Any]] = []
    errors: list[str] = []

    for indexer_id in indexer_ids:
        spec = INDEXERS[indexer_id]
        if background and not scip_consent.covers(settings, pid, indexer_id):
            results.append({"indexer": indexer_id, "version": spec.version, "status": "not_enabled",
                            "detail": "Not run in the background: `cairnmind scip enable` was not confirmed for this "
                                      "indexer and version."})
            continue
        try:
            installed = ensure_indexer(settings, indexer_id, allow_download=allow_download and not background)
        except Exception as exc:
            errors.append(f"{indexer_id}: {exc}")
            results.append(
                {"indexer": indexer_id, "version": spec.version, "status": "install_failed", "error": str(exc)}
            )
            continue

        if installed.status not in {"ready", "docker"}:
            results.append(
                {
                    "indexer": indexer_id,
                    "version": spec.version,
                    "status": installed.status,
                    "missing_tools": installed.missing_tools,
                    "detail": installed.detail,
                }
            )
            continue

        scip_file: Path | None = None
        try:
            from cairnmind.scip.ingest import index_project_if_changed

            # The stored copies are brought up to the disk first: what the indexer reads is then what they hold.
            index_project_if_changed(store, pid)
            before = {path: row.get("sha256") for path, row in _current_sources(store, pid).items()}
            scip_file = run_indexer(settings, indexer_id, root, installed=installed)
            applied = apply_scip_index(
                store, pid, root, scip_file, indexer=indexer_id, version=spec.version, content_hashes=before
            )
            results.append({"indexer": indexer_id, "version": spec.version, "status": "indexed", **applied})
        except (ScipError, ValueError, OSError) as exc:
            errors.append(f"{indexer_id}: {exc}")
            results.append(
                {"indexer": indexer_id, "version": spec.version, "status": "failed", "error": str(exc)}
            )
        finally:
            if scip_file is not None:
                cleanup_temp_index(scip_file)

    return {
        "project_id": pid,
        "root": str(root),
        "detected_languages": detected,
        "selected_languages": selected_langs,
        "indexers": results,
        "errors": errors,
    }


def enqueue_project_scip(
    store,
    settings: Settings,
    project_id: str,
    root: Path,
    *,
    dedupe_suffix: str = "initial",
) -> dict[str, Any]:
    """Detect SCIP languages and enqueue a non-blocking ``scip_index`` job, only for a project that a person enabled."""
    if settings.scip_mode == "off" or not scip_consent.allowed(settings, project_id):
        return {"mode": settings.scip_mode, "detected_languages": [], "queued": False, "job_id": None}
    detected = detect_project_languages(root)
    langs = [item["language"] for item in detected]
    if settings.scip_languages:
        allowed = {str(lang).strip().lower() for lang in settings.scip_languages}
        langs = [lang for lang in langs if lang in allowed]
    if not langs:
        return {
            "mode": settings.scip_mode,
            "detected_languages": langs,
            "queued": False,
            "job_id": None,
        }
    resolved_root = str(canonical_disk_path(root))
    key = f"scip:{project_id}:{resolved_root}:{dedupe_suffix}"
    job_id = store.enqueue(
        "scip_index",
        project_id,
        {"root": resolved_root, "languages": langs},
        key,
    )
    return {
        "mode": settings.scip_mode,
        "detected_languages": langs,
        "queued": True,
        "job_id": job_id,
    }
