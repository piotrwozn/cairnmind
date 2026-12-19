"""Read-only inspection of what a verification check profile hashes.

Reuses ``verification._capture_code_state_with_manifest`` so scope reporting
matches the exact Git listing, reserved-directory exclusions, and additive
``extra_inputs`` semantics of ``run_check`` without duplicating logic or
mutating disk/store state.  Imports stay strictly unidirectional from
``verification`` into ``verification_scope``.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cairnmind.memory.check_profile_messages import unknown_profile_message
from cairnmind.memory.memory_paths import (
    RESERVED_DIRECTORIES,
    is_reserved_below,
    is_reserved_memory,
    nested_reserved,
)
from cairnmind.memory.verification import (
    _capture_code_state_with_manifest,
    _names_git,
    _root,
    load_profiles,
)
from cairnmind.pal.path_spelling import canonical_disk_path, ignores_case, relative_path_within
from cairnmind.pal.private_files import is_link
from cairnmind.pal.safe_git import safe_git_argv, safe_git_env
from cairnmind.pal.terminal_safe import safe_text

SCOPE_MODEL = "whole_worktree_bytes"
SCOPE_SUMMARY = (
    "Hashes raw file bytes and modes across the entire registered Git worktree root "
    "(tracked files, non-gitignored untracked files, and additive extra_inputs), "
    "excluding .git and reserved .memory directories."
)
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_MAX_SYMLINK_HOPS = 16


def _clean(value: object) -> str:
    return safe_text(value).replace("\n", "\\n").replace("\t", "\\t")


def _path_result(
    path: str,
    included: bool,
    reason: str,
    *,
    sources: Sequence[str] = (),
    matched_patterns: Sequence[str] = (),
    detail: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": path,
        "included": included,
        "reason": reason,
        "sources": list(sources),
        "matched_patterns": list(matched_patterns),
    }
    if detail:
        result["detail"] = detail
    return result


def _strip_win_extended_prefix(raw_target: str) -> str:
    if sys.platform == "win32" and raw_target.startswith("\\\\?\\"):
        stripped = raw_target[4:]
        if stripped.upper().startswith("UNC\\"):
            return "\\\\" + stripped[4:]
        return stripped
    return raw_target


def _normalize_link_target(base_dir: Path, raw_target: str) -> Path:
    cleaned = _strip_win_extended_prefix(raw_target)
    target = Path(cleaned)
    if not target.is_absolute():
        target = base_dir / target
    return Path(os.path.normpath(str(target)))


def _relative_parts_lexically(candidate: Path, base: Path, *, icase: bool) -> tuple[str, ...] | None:
    cand_parts = Path(os.path.normpath(str(candidate))).parts
    base_parts = Path(os.path.normpath(str(base))).parts
    if len(cand_parts) < len(base_parts):
        return None
    if icase:
        head_match = tuple(p.casefold() for p in cand_parts[: len(base_parts)]) == tuple(
            p.casefold() for p in base_parts
        )
    else:
        head_match = cand_parts[: len(base_parts)] == base_parts
    return cand_parts[len(base_parts) :] if head_match else None


def _resolve_internal_dir(canon_root: Path, parts: Sequence[str], *, icase: bool) -> bool:
    """Return True if any directory segment in ``parts`` links outside ``canon_root``.

    Reads only symlink targets stored inside ``canon_root`` via ``os.readlink``
    and never calls ``stat`` on any target outside ``canon_root``.
    """
    pending = list(parts)
    cur_parts: list[str] = []
    hops = 0
    while pending:
        segment = pending.pop(0)
        cur_parts.append(segment)
        cur_path = canon_root.joinpath(*cur_parts)
        if not os.path.lexists(cur_path):
            return False
        if not is_link(cur_path):
            continue
        hops += 1
        if hops > _MAX_SYMLINK_HOPS:
            return True
        try:
            raw_target = os.readlink(cur_path)
        except OSError:
            return True
        normalized = _normalize_link_target(cur_path.parent, raw_target)
        rel_parts = _relative_parts_lexically(normalized, canon_root, icase=icase)
        if rel_parts is None:
            return True
        pending = [*rel_parts, *pending]
        cur_parts = []
    return False


def _path_sources(
    path: str,
    tracked: set[str],
    untracked: set[str],
    extra_keys: set[str],
) -> list[str]:
    tags: list[str] = []
    if path in tracked:
        tags.append("tracked")
    if path in untracked:
        tags.append("untracked")
    if path in extra_keys:
        tags.append("extra_input")
    return tags


def explain_scope_path(
    root: Path,
    inspect_path: str,
    *,
    sources: tuple[Mapping[str, str], set[str], Mapping[str, list[str]]] | None,
    unknowns: Sequence[str],
    nested: tuple[Path, ...] = (),
    icase: bool | None = None,
) -> dict[str, Any]:
    """Explain whether ``inspect_path`` is hashed under ``root`` and why."""
    raw_clean = inspect_path.replace("\\", "/")
    while len(raw_clean) > 1 and raw_clean.endswith("/"):
        raw_clean = raw_clean[:-1]
    if raw_clean.startswith("/") or _DRIVE_PREFIX.match(raw_clean):
        return _path_result(raw_clean, False, "outside_root")
    parts: list[str] = []
    for segment in raw_clean.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                return _path_result(raw_clean, False, "outside_root")
            parts.pop()
        else:
            parts.append(segment)
    if not parts:
        return _path_result(".", False, "directory")
    rel = "/".join(parts)

    canon_root = canonical_disk_path(root)
    use_icase = (
        icase
        if icase is not None
        else (ignores_case(canon_root) if canon_root.exists() else (os.name == "nt" or sys.platform == "darwin"))
    )
    if _resolve_internal_dir(canon_root, parts[:-1], icase=use_icase):
        return _path_result(rel, False, "outside_root")
    if _names_git(rel):
        return _path_result(rel, False, "git_dir")
    if is_reserved_memory(rel):
        return _path_result(rel, False, "reserved_memory")
    if is_reserved_below(rel, nested, root=canon_root):
        return _path_result(rel, False, "nested_subproject_reserved")
    if sources is None:
        return _path_result(rel, False, "unknown")

    tracked_modes, untracked_paths, extra_matches = sources
    tracked = set(tracked_modes)
    untracked = set(untracked_paths)
    extra_keys = set(extra_matches)
    all_set = tracked | untracked | extra_keys
    canon_rel: str | None
    if rel in all_set:
        canon_rel = rel
    elif use_icase:
        by_fold: dict[str, str] = {}
        for item in sorted(all_set):
            by_fold.setdefault(item.casefold(), item)
        canon_rel = by_fold.get(rel.casefold())
    else:
        canon_rel = None

    if canon_rel is not None:
        tags = _path_sources(canon_rel, tracked, untracked, extra_keys)
        matched_patterns = extra_matches.get(canon_rel, [])
        matched_unknown = next(
            (u for u in unknowns if u.endswith(f": {canon_rel}") or f": {canon_rel} (" in u),
            None,
        )
        if matched_unknown is not None:
            return _path_result(
                canon_rel, False, "unknown",
                sources=tags, matched_patterns=matched_patterns, detail=matched_unknown,
            )
        reason = "tracked" if canon_rel in tracked else ("untracked" if canon_rel in untracked else "extra_input")
        return _path_result(canon_rel, True, reason, sources=tags, matched_patterns=matched_patterns)

    candidate = canon_root / rel
    if not os.path.lexists(candidate):
        return _path_result(rel, False, "missing")
    try:
        proc = subprocess.run(
            safe_git_argv(canon_root, "check-ignore", "-q", "--no-index", "--", rel),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=10,
            env=safe_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is not None and proc.returncode == 0:
        return _path_result(rel, False, "gitignored")
    if not is_link(candidate) and candidate.is_dir():
        return _path_result(rel, False, "directory")
    return _path_result(rel, False, "unknown")


def inspect_check_scope(
    store: Any,
    project_id: str,
    *,
    profile_id: str | None = None,
    worktree: str | Path | None = None,
    include_files: bool = False,
    limit: int = 100,
    inspect_path: str | None = None,
) -> dict[str, Any]:
    """Return a read-only summary of the verification fingerprint scope for ``project_id``."""
    if type(limit) is not int or not 1 <= limit <= 10_000:
        raise ValueError("limit must be an integer between 1 and 10000")
    if inspect_path is not None and (not isinstance(inspect_path, str) or not inspect_path or "\0" in inspect_path):
        raise ValueError("inspect_path must be a non-empty string without NUL bytes")

    project = store.resolve_project(project_id)
    pid = project["id"]
    root = _root(store, pid, worktree)

    if profile_id is not None:
        profiles = load_profiles(store, pid, root)
        if profile_id not in profiles:
            raise ValueError(unknown_profile_message(profile_id, profiles))
        profile = profiles[profile_id]
        patterns = list(profile["extra_inputs"])
        profile_hash: str | None = profile["hash"]
    else:
        patterns = []
        profile_hash = None

    captured = _capture_code_state_with_manifest(store, pid, root, patterns)
    state = captured.state
    nested = nested_reserved(store, root)
    excluded: set[str] = {".git", *(d.as_posix() for d in RESERVED_DIRECTORIES)}
    for entry in nested:
        target = entry if entry.is_absolute() else root / entry
        rel_entry = relative_path_within(target, root)
        excluded.add(rel_entry if rel_entry is not None else entry.as_posix())
    excluded_reserved = sorted(excluded)

    if captured.sources is None:
        tracked: set[str] = set()
        untracked: set[str] = set()
        extra_keys: set[str] = set()
        all_paths: list[str] = []
    else:
        tracked_modes, untracked_paths, extra_matches = captured.sources
        tracked = set(tracked_modes)
        untracked = set(untracked_paths)
        extra_keys = set(extra_matches)
        all_paths = sorted(tracked | untracked | extra_keys)

    counts = {
        "tracked": len(tracked),
        "untracked": len(untracked),
        "extra_inputs_matched": len(extra_keys),
        "extra_inputs_only": len(extra_keys - tracked - untracked),
        "total": len(all_paths),
    }

    report: dict[str, Any] = {
        "project": {"id": pid, "name": project["name"]},
        "worktree": str(root),
        "profile": profile_id,
        "profile_hash": profile_hash,
        "extra_inputs": patterns,
        "scope_model": SCOPE_MODEL,
        "scope_summary": SCOPE_SUMMARY,
        "head": state["head"],
        "branch": state["branch"],
        "status": state["status"],
        "manifest_hash": state["manifest_hash"],
        "fingerprint": state["fingerprint"],
        "unknowns": list(state["unknowns"]),
        "counts": counts,
        "excluded_reserved": excluded_reserved,
    }
    if include_files:
        report["files"] = [
            {"path": p, "sources": _path_sources(p, tracked, untracked, extra_keys)}
            for p in all_paths[:limit]
        ]
        report["files_limit"] = limit
        report["files_truncated"] = len(all_paths) > limit
    if inspect_path is not None:
        report["path_check"] = explain_scope_path(
            root,
            inspect_path,
            sources=captured.sources,
            unknowns=state["unknowns"],
            nested=nested,
        )
    return report


def render_check_scope(report: Mapping[str, Any]) -> str:
    """Render a sanitized, human-readable summary of ``inspect_check_scope``."""
    raw_project = report.get("project")
    project = raw_project if isinstance(raw_project, Mapping) else {}
    proj_name = _clean(project.get("name", "unknown"))
    proj_id = _clean(project.get("id", "unknown"))
    profile = report.get("profile")
    profile_hash = report.get("profile_hash")
    profile_line = (
        f"{_clean(profile)} ({_clean(profile_hash)})"
        if isinstance(profile, str) and profile
        else "none (base worktree)"
    )
    raw_extra = report.get("extra_inputs")
    extra_items = [_clean(p) for p in raw_extra] if isinstance(raw_extra, list) else []
    head = report.get("head")
    branch = report.get("branch")
    raw_counts = report.get("counts")
    counts = raw_counts if isinstance(raw_counts, Mapping) else {}
    raw_excluded = report.get("excluded_reserved")
    excluded_items = [_clean(p) for p in raw_excluded] if isinstance(raw_excluded, list) else []

    lines = [
        f"Verification scope: {proj_name} ({proj_id})",
        f"worktree:     {_clean(report.get('worktree', ''))}",
        f"profile:      {profile_line}",
        f"extra_inputs: {', '.join(extra_items) if extra_items else 'none'}",
        f"model:        {_clean(report.get('scope_model', SCOPE_MODEL))} — {_clean(report.get('scope_summary', ''))}",
        (
            f"git:          head={_clean(head) if head else 'none'} "
            f"branch={_clean(branch) if branch else 'detached'} "
            f"status={_clean(report.get('status', 'unknown'))}"
        ),
        f"fingerprint:  {_clean(report['fingerprint']) if report.get('fingerprint') else 'none'}",
        f"manifest:     {_clean(report['manifest_hash']) if report.get('manifest_hash') else 'none'}",
        (
            f"counts:       total={counts.get('total', 0)} "
            f"(tracked={counts.get('tracked', 0)}, untracked={counts.get('untracked', 0)}, "
            f"extra_inputs_matched={counts.get('extra_inputs_matched', 0)}, "
            f"extra_inputs_only={counts.get('extra_inputs_only', 0)})"
        ),
        f"excluded:     {', '.join(excluded_items) if excluded_items else 'none'}",
    ]
    raw_unknowns = report.get("unknowns")
    if isinstance(raw_unknowns, list) and raw_unknowns:
        lines.append("unknowns:")
        for item in raw_unknowns:
            lines.append(f"  - {_clean(item)}")
    raw_check = report.get("path_check")
    if isinstance(raw_check, Mapping):
        verdict = "included" if raw_check.get("included") else "excluded"
        check_sources = raw_check.get("sources")
        src_part = f", sources=[{', '.join(_clean(s) for s in check_sources)}]" if check_sources else ""
        check_patterns = raw_check.get("matched_patterns")
        pat_part = f", patterns=[{', '.join(_clean(p) for p in check_patterns)}]" if check_patterns else ""
        detail = raw_check.get("detail")
        det_part = f" — {_clean(detail)}" if isinstance(detail, str) and detail else ""
        lines.append(
            f"path check:   {_clean(raw_check.get('path', ''))} -> "
            f"{verdict} ({_clean(raw_check.get('reason', 'unknown'))}{src_part}{pat_part}){det_part}"
        )
    raw_files = report.get("files")
    if isinstance(raw_files, list):
        total = int(counts.get("total", len(raw_files)))
        lines.append(f"files ({len(raw_files)} shown of {total}):")
        for entry in raw_files:
            if isinstance(entry, Mapping):
                tags = entry.get("sources")
                tag_text = ", ".join(_clean(t) for t in tags) if isinstance(tags, list) else ""
                lines.append(f"  - {_clean(entry.get('path', ''))} [{tag_text}]")
        if report.get("files_truncated"):
            remaining = max(0, total - len(raw_files))
            lines.append(f"  (+{remaining} more)")
    return "\n".join(lines)
