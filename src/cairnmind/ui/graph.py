"""Safe repository file-context reader, quote locator, and 4-column provenance graph builder."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from cairnmind.ui.schemas import inspect_ui_file, safe_read_ui_file

MAX_CONTEXT_FILE_BYTES = 1_048_576
MAX_CONTEXT_LINES = 400


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_git_segment(parts: tuple[str, ...]) -> bool:
    return any(part.casefold() == ".git" for part in parts)


def safe_read_file_context(
    repo_root: str | Path,
    relative_path: str,
    line_start: int = 1,
    line_end: int = 60,
    *,
    masker: Any = None,
) -> dict[str, Any]:
    """Read a bounded, path-sanitized line window inside `repo_root` with live disk SHA-256."""
    status, rel_posix, raw = inspect_ui_file(
        repo_root,
        relative_path,
        max_bytes=MAX_CONTEXT_FILE_BYTES,
        allow_in_root_absolute=False,
    )
    if status == "bad_request":
        if not isinstance(relative_path, str) or not relative_path.strip():
            raise HTTPException(400, "path is required")
        raise HTTPException(400, "Invalid path")
    if status == "missing_root":
        raise HTTPException(404, "Repository root does not exist")
    if status == "forbidden":
        raise HTTPException(
            403,
            "This file is private to the project (secret file, excluded, ignored, outside root, or a link) and is not shown.",
        )
    if status == "not_found":
        normalized = relative_path.replace("\\", "/").strip()
        raise HTTPException(404, f"File not found: {normalized}")
    if status == "too_large":
        raise HTTPException(413, "File exceeds 1 MiB inspection limit")
    if status != "ok" or rel_posix is None or raw is None:
        raise HTTPException(500, "Cannot read file")
    if b"\x00" in raw[:8192]:
        raise HTTPException(415, "Binary files cannot be displayed as quote context")
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    all_lines = text.split("\n")
    total_lines = len(all_lines)
    start = max(1, min(int(line_start), total_lines))
    end = max(start, min(int(line_end), total_lines, start + MAX_CONTEXT_LINES - 1))
    texts = masker.mask_lines(all_lines, start=start - 1, end=end) if masker is not None else all_lines[start - 1 : end]
    lines = [{"number": start + offset, "text": txt} for offset, txt in enumerate(texts)]
    return {
        "path": rel_posix,
        "line_start": start,
        "line_end": end,
        "total_lines": total_lines,
        "current_disk_sha256": _sha256_bytes(raw),
        "lines": lines,
    }


def _classify_reason_code(message: str) -> str:
    lower = message.lower()
    if any(tok in lower for tok in ("resume_required", "ack", "packet", "conflict", "stale")):
        return "OCC_STALE_RESUME_PACKET"
    if "quote" in lower or "evidence" in lower:
        return "VERBATIM_QUOTE_NOT_FOUND"
    if "fingerprint" in lower or "hash" in lower:
        return "FILE_FINGERPRINT_MISMATCH"
    if "test" in lower or "check" in lower or "verification" in lower:
        return "TEST_GATE_UNVERIFIED"
    return "OCC_STALE_RESUME_PACKET"


def find_quote_lines_in_text(text: str, quote: str) -> tuple[int, int]:
    """Locate 1-based line bounds of `quote` inside already-validated decoded text."""
    if not quote:
        return 1, 25
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    norm_quote = quote.replace("\r\n", "\n").replace("\r", "\n")
    idx = norm_text.find(norm_quote)
    span: tuple[int, int] | None = (idx, idx + len(norm_quote)) if idx >= 0 else None
    stripped = norm_quote.strip()
    if span is None and stripped:
        s_idx = norm_text.find(stripped)
        if s_idx >= 0:
            span = (s_idx, s_idx + len(stripped))
        else:
            from cairnmind.agents.citation_match import locate_quote

            span = locate_quote(stripped, norm_text)
    if span is None:
        return 1, min(30, max(1, norm_text.count("\n") + 1))
    span_start, span_end = span
    start = norm_text[:span_start].count("\n") + 1
    end = start + norm_text[span_start:span_end].rstrip("\n").count("\n")
    return start, max(start, end)


def _find_quote_lines(file_path: Path, quote: str) -> tuple[int, int]:
    if not quote:
        return 1, 25
    target = Path(file_path)
    loaded = safe_read_ui_file(
        target.parent,
        target.name,
        max_bytes=MAX_CONTEXT_FILE_BYTES,
        allow_in_root_absolute=False,
    )
    if loaded is None:
        return 1, 25
    _, raw = loaded
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return find_quote_lines_in_text(text, quote)


def _build_graph_from_entities(
    claims: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    *,
    primary_root: str | None = None,
    claim_roots: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    seen_edges: set[str] = set()

    def add_node(node: dict[str, Any]) -> None:
        if node["id"] not in seen_nodes:
            seen_nodes.add(node["id"])
            nodes.append(node)

    def add_edge(source: str, target: str, kind: str, status: str) -> None:
        eid = f"{source}->{target}"
        if eid not in seen_edges:
            seen_edges.add(eid)
            edges.append({"id": eid, "source": source, "target": target, "kind": kind, "status": status})

    roots_by_path: dict[str, set[str]] = {}
    if claim_roots:
        for claim in claims:
            p = claim.get("source_path")
            r = claim_roots.get(claim["id"])
            if p and isinstance(r, str) and r:
                roots_by_path.setdefault(p, set()).add(r)

    for claim in claims:
        path = claim.get("source_path")
        ev_status = "REJECTED" if claim.get("drift_kind") == "QUOTE_MUTATED" else claim.get("provenance_status", "VERIFIED")
        croot = claim_roots.get(claim["id"]) if claim_roots else None
        file_nid = ""
        if path:
            if (
                not isinstance(croot, str)
                or not croot
                or (primary_root is not None and croot == primary_root)
                or (primary_root is None and len(roots_by_path.get(path, ())) <= 1)
            ):
                file_nid = f"file:{path}"
                file_subtitle = path
            else:
                file_nid = f"file:{croot}:{path}"
                file_subtitle = f"{Path(croot).name}:{path}"
            file_meta: dict[str, Any] = {"sha256_short": (claim.get("current_disk_sha256") or "")[:7]}
            if isinstance(croot, str) and croot:
                file_meta["worktree_root"] = croot
            add_node({
                "id": file_nid,
                "column": 0,
                "category": "source_file",
                "label": Path(path).name,
                "subtitle": file_subtitle,
                "status": ev_status,
                "ref_id": path,
                "meta": file_meta,
            })
        ev_id = f"ev:quote:{claim['id']}"
        add_node({
            "id": ev_id,
            "column": 1,
            "category": "evidence",
            "label": f"Quote L{claim['line_start']}-{claim['line_end']}",
            "subtitle": claim.get("drift_kind", "MATCH"),
            "status": ev_status,
            "ref_id": claim["id"],
            "meta": {"evidence_type": "quote", "source_path": path or ""},
        })
        if path and file_nid:
            add_edge(file_nid, ev_id, "anchors_quote", ev_status)
        claim_nid = f"claim:{claim['id']}"
        claim_origin = claim.get("origin") or {}
        add_node({
            "id": claim_nid,
            "column": 2,
            "category": "claim",
            "label": claim["key"],
            "subtitle": claim["title"],
            "status": claim.get("provenance_status", "VERIFIED"),
            "ref_id": claim["id"],
            "meta": {
                "kind": claim["kind"],
                "version": claim["version"],
                "origin_category": claim_origin.get("category", "ENGINE_VERIFIED"),
                "origin_evidence": claim_origin.get("origin_evidence", "verified"),
                "origin_client": claim_origin.get("origin_client"),
            },
        })
        add_edge(ev_id, claim_nid, "supports_claim", ev_status)

    for task in tasks:
        gate = task["test_gate"]
        task_status = (
            "REJECTED" if gate["status"] == "FAIL"
            else "STALE" if task["evidence_status"] == "STALE" or gate["status"] in {"STALE_CODE", "MISSING"}
            else "VERIFIED"
        )
        tnid = f"task:{task['id']}"
        task_origin = task.get("origin") or {}
        add_node({
            "id": tnid,
            "column": 3,
            "category": "task",
            "label": f"{task['id']} · {task['state']}",
            "subtitle": task["title"],
            "status": task_status,
            "ref_id": task["id"],
            "meta": {
                "profile": gate["profile_name"],
                "gate_status": gate["status"],
                "origin_category": task_origin.get("category", "ENGINE_VERIFIED"),
                "origin_evidence": task_origin.get("origin_evidence", "verified"),
                "origin_client": task_origin.get("origin_client"),
            },
        })
        for cid in task.get("claim_ids") or []:
            if f"claim:{cid}" in seen_nodes:
                add_edge(f"claim:{cid}", tnid, "informs_task", task_status)

    return {"nodes": nodes, "edges": edges}
