"""Pure, bounded diagnostic helpers for failed verification check runs.

This module performs no filesystem, Git, subprocess, or store I/O and never
includes file contents or secret values in its output.  Imports stay strictly
unidirectional: ``verification`` imports ``verification_diagnostics``, never
the reverse.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cairnmind.pal.terminal_safe import safe_text

MAX_DIFF_PATHS = 50
MAX_PATH_CHARS = 500
MAX_UNKNOWNS = 50
MAX_HINT_PATHS = 10
MAX_HINT_UNKNOWNS = 10

_REASON_CODE_CHANGED = "code changed during check"
_REASON_CODE_UNKNOWN = "code state unknown"


def _bound_path(path: str) -> str:
    if len(path) > MAX_PATH_CHARS:
        return path[: MAX_PATH_CHARS - 3] + "..."
    return path


def _clean(value: object) -> str:
    return safe_text(value).replace("\n", "\\n").replace("\t", "\\t")


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _round_robin_indices(lengths: Sequence[int], cap: int) -> list[list[int]]:
    chosen: list[list[int]] = [[] for _ in lengths]
    cursors = [0] * len(lengths)
    selected = 0
    while selected < cap:
        progressed = False
        for bucket_idx, length in enumerate(lengths):
            pos = cursors[bucket_idx]
            if pos < length and selected < cap:
                chosen[bucket_idx].append(pos)
                cursors[bucket_idx] = pos + 1
                selected += 1
                progressed = True
        if not progressed:
            break
    return chosen


def diff_manifests(
    before_entries: Sequence[Mapping[str, Any]] | None,
    after_entries: Sequence[Mapping[str, Any]] | None,
    *,
    before_head: str | None = None,
    after_head: str | None = None,
    limit: int = MAX_DIFF_PATHS,
) -> dict[str, Any]:
    """Return a bounded, deterministic diff between two pinned manifest lists."""
    head_changed = before_head != after_head
    if before_entries is None or after_entries is None:
        return {
            "head_changed": head_changed,
            "head_before": before_head,
            "head_after": after_head,
            "added": [],
            "modified": [],
            "removed": [],
            "total_added": 0,
            "total_modified": 0,
            "total_removed": 0,
            "total_changed": 0,
            "truncated": False,
            "paths_unavailable": True,
        }
    before_map = {str(entry["path"]): entry for entry in before_entries}
    after_map = {str(entry["path"]): entry for entry in after_entries}
    added_all = sorted(after_map.keys() - before_map.keys())
    modified_all = sorted(p for p in before_map.keys() & after_map.keys() if before_map[p] != after_map[p])
    removed_all = sorted(before_map.keys() - after_map.keys())
    cap = max(0, limit)
    picked = _round_robin_indices((len(added_all), len(modified_all), len(removed_all)), cap)
    added = sorted(_bound_path(added_all[i]) for i in picked[0])
    modified = sorted(_bound_path(modified_all[i]) for i in picked[1])
    removed = sorted(_bound_path(removed_all[i]) for i in picked[2])
    total_changed = len(added_all) + len(modified_all) + len(removed_all)
    return {
        "head_changed": head_changed,
        "head_before": before_head,
        "head_after": after_head,
        "added": added,
        "modified": modified,
        "removed": removed,
        "total_added": len(added_all),
        "total_modified": len(modified_all),
        "total_removed": len(removed_all),
        "total_changed": total_changed,
        "truncated": (len(added) + len(modified) + len(removed)) < total_changed,
    }


def build_check_diagnostics(
    reasons: Sequence[str],
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    before_entries: Sequence[Mapping[str, Any]] | None = None,
    after_entries: Sequence[Mapping[str, Any]] | None = None,
    before_capture_change: Mapping[str, Any] | None = None,
    after_capture_change: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build bounded diagnostics for code-drift or unknown-state failures, else None."""
    has_change = _REASON_CODE_CHANGED in reasons
    has_unknown = _REASON_CODE_UNKNOWN in reasons
    if not has_change and not has_unknown:
        return None
    diagnostics: dict[str, Any] = {}
    if has_change:
        diagnostics["code_change"] = diff_manifests(
            before_entries,
            after_entries,
            before_head=before.get("head"),
            after_head=after.get("head"),
        )
    for key, state in (("unknowns_before", before), ("unknowns_after", after)):
        raw = state.get("unknowns")
        if isinstance(raw, list) and raw:
            items = [str(item) for item in raw]
            diagnostics[key] = items[:MAX_UNKNOWNS]
            if len(items) > MAX_UNKNOWNS:
                diagnostics[f"{key}_truncated"] = True
    if before_capture_change is not None:
        diagnostics["capture_change_before"] = dict(before_capture_change)
    if after_capture_change is not None:
        diagnostics["capture_change_after"] = dict(after_capture_change)
    return diagnostics or None


def _summarize_change(label: str, change: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    head_changed = bool(change.get("head_changed"))
    if head_changed:
        head_before = _clean(change["head_before"]) if change.get("head_before") is not None else "none"
        head_after = _clean(change["head_after"]) if change.get("head_after") is not None else "none"
        lines.append(f"{label}: HEAD changed from {head_before} to {head_after}.")
    if change.get("paths_unavailable"):
        lines.append(f"{label}: manifest diff unavailable (exact changed paths were not captured).")
        return lines
    buckets = (
        ("added", "+", list(change.get("added") or ())),
        ("modified", "~", list(change.get("modified") or ())),
        ("removed", "-", list(change.get("removed") or ())),
    )
    totals = [int(change.get(f"total_{name}", len(paths))) for name, _, paths in buckets]
    total_changed = int(change.get("total_changed", sum(totals)))
    if total_changed > 0:
        counts = [f"{total} {name}" for (name, _, _), total in zip(buckets, totals, strict=True) if total]
        picked = _round_robin_indices([len(paths) for _, _, paths in buckets], MAX_HINT_PATHS)
        samples = [
            f"{marker}{_clean(_bound_path(str(paths[idx])))}"
            for (_, marker, paths), chosen in zip(buckets, picked, strict=True)
            for idx in chosen
        ]
        remaining = total_changed - len(samples)
        if samples:
            suffix = f" (+{remaining} more)" if remaining > 0 else ""
            lines.append(f"{label}: {', '.join(counts)} ({', '.join(samples)}{suffix}).")
        else:
            lines.append(f"{label}: {', '.join(counts)}.")
    elif not head_changed:
        lines.append(f"{label}: fingerprint changed without recorded file or HEAD differences.")
    return lines


def format_check_failure_hints(run: Mapping[str, Any], *, project: str | None = None) -> list[str]:
    """Return sanitized, single-line stderr remediation hints for drift/unknown check failures."""
    if run.get("passed") is True:
        return []
    raw_reasons = run.get("reasons")
    reasons = raw_reasons if isinstance(raw_reasons, list) else []
    has_change = _REASON_CODE_CHANGED in reasons
    has_unknown = _REASON_CODE_UNKNOWN in reasons
    if not has_change and not has_unknown:
        return []
    diagnostics = _mapping(run.get("diagnostics"))
    hints: list[str] = []
    if has_change:
        raw_change = diagnostics.get("code_change")
        if isinstance(raw_change, Mapping):
            code_change = raw_change
        else:
            before_state = _mapping(run.get("code_before"))
            after_state = _mapping(run.get("code_after"))
            code_change = diff_manifests(
                None,
                None,
                before_head=before_state.get("head"),
                after_head=after_state.get("head"),
            )
        hints.extend(_summarize_change("Code changed during check", code_change))
        project_label = _clean(project) if project else "PROJECT"
        profile_id = run.get("profile_id")
        profile_flag = f" --profile {_clean(profile_id)}" if isinstance(profile_id, str) and profile_id else ""
        hints.append(
            "Hint: add generated caches or build artifacts to .gitignore (for example pass python -B or "
            "avoid rewriting tracked files mid-run), check for concurrent edits, and use extra_inputs in "
            ".cairnmind/checks.toml only when intentionally hashing a gitignored artifact. "
            f"Inspect hashed files with: cairnmind check scope {project_label}{profile_flag}"
        )
    if has_unknown:
        for phase, diag_key, trunc_key, state_key, cap_key in (
            ("before", "unknowns_before", "unknowns_before_truncated", "code_before", "capture_change_before"),
            ("after", "unknowns_after", "unknowns_after_truncated", "code_after", "capture_change_after"),
        ):
            diag_items = diagnostics.get(diag_key)
            if isinstance(diag_items, list):
                items = diag_items
                is_truncated = bool(diagnostics.get(trunc_key))
            else:
                state_items = _mapping(run.get(state_key)).get("unknowns")
                items = state_items if isinstance(state_items, list) else []
                is_truncated = False
            if items:
                shown = [_clean(item) for item in items[:MAX_HINT_UNKNOWNS]]
                remaining = len(items) - len(shown)
                if remaining > 0:
                    suffix = f" (+{remaining}+ more)" if is_truncated else f" (+{remaining} more)"
                elif is_truncated:
                    suffix = " (+more)"
                else:
                    suffix = ""
                hints.append(f"Code state unknown ({phase}): {'; '.join(shown)}{suffix}.")
            cap_change = diagnostics.get(cap_key)
            if isinstance(cap_change, Mapping):
                hints.extend(_summarize_change(f"Worktree changed during capture ({phase})", cap_change))
        hints.append(
            "Hint: check for an unmatched extra_inputs glob in .cairnmind/checks.toml, external symlinks, "
            "Git submodules, unmerged index entries, or concurrent edits during capture."
        )
    return hints
