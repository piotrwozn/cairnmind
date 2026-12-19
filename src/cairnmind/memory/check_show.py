"""Read-only inspection and terminal-safe rendering of a single recorded check run.

Fetches one ``check_runs`` row (stripped via ``clean_row``), honors worktree scoping
including ``memory_bindings`` precedence via ``check_compare.run_matches_worktree``,
computes strict pass status and drift-aware code fields, resolves ``stdout``/``stderr``
digests, and loads bounded stream text only when explicitly requested.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cairnmind.memory.check_compare import run_matches_worktree
from cairnmind.memory.memory_paths import memory_bindings
from cairnmind.memory.verification import _root
from cairnmind.pal.terminal_safe import one_line, safe_text
from cairnmind.storage.sql import clean_row
from cairnmind.storage.storage_query import db_find, db_find_one, eq, is_in

MAX_STREAM_CHARS = 16_000
MAX_TAIL_LINES = 5_000
CODE_FIELDS = ("head", "manifest_hash", "fingerprint")
_LINE_LIMIT = 512
_STREAMS = ("stdout", "stderr")


def _as_mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _line(value: object, *, limit: int = _LINE_LIMIT) -> str:
    return one_line(value, limit=limit)


def _fmt_opt(value: object) -> str:
    return "null" if value is None else _line(value)


def _source_digest(row: Mapping[str, Any]) -> str | None:
    metadata = _as_mapping(row.get("metadata"))
    raw_sha = metadata.get("raw_sha256")
    if isinstance(raw_sha, str) and raw_sha:
        return raw_sha
    sha = row.get("sha256")
    return sha if isinstance(sha, str) and sha else None


def _extract_code_fields(run: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    before = _as_mapping(run.get("code_before"))
    after = _as_mapping(run.get("code_after"))
    both_fresh = before.get("status") == "fresh" and after.get("status") == "fresh"
    fields: dict[str, Any] = {}
    all_stable = True
    for field in CODE_FIELDS:
        b_val = _opt_str(before.get(field))
        a_val = _opt_str(after.get(field))
        if b_val == a_val:
            fields[field] = b_val
            if b_val is None:
                all_stable = False
        else:
            fields[field] = None
            fields[f"{field}_before"] = b_val
            fields[f"{field}_after"] = a_val
            all_stable = False
    return both_fresh and all_stable, fields


def _slice_stream(row: Mapping[str, Any], *, tail: int | None) -> dict[str, Any]:
    raw_content = row.get("content")
    content = raw_content if isinstance(raw_content, str) else ""
    metadata = _as_mapping(row.get("metadata"))
    raw_bytes = metadata.get("raw_bytes")
    byte_count = raw_bytes if type(raw_bytes) is int and raw_bytes >= 0 else len(content.encode("utf-8"))

    lines = content.replace("\r\n", "\n").splitlines()
    total_lines = len(lines)
    line_cut = False
    if tail is not None:
        if total_lines > tail:
            lines = lines[-tail:]
            line_cut = True
        selected = "\n".join(lines)
    else:
        selected = content

    char_cut = len(selected) > MAX_STREAM_CHARS
    if char_cut:
        text = selected[-MAX_STREAM_CHARS:] if tail is not None else selected[:MAX_STREAM_CHARS]
    else:
        text = selected
    return {
        "text": text,
        "truncated": line_cut or char_cut,
        "total_lines": total_lines,
        "bytes": byte_count,
    }


def show_check_run(
    store: Any,
    project_id: Path | str,
    run_id: str,
    *,
    worktree: Path | str | None = None,
    include_output: bool = False,
    tail: int | None = None,
) -> dict[str, Any]:
    """Return read-only details (and optional bounded output) for one recorded check run."""
    if tail is not None and (type(tail) is not int or not 1 <= tail <= MAX_TAIL_LINES):
        raise ValueError(f"tail must be an integer between 1 and {MAX_TAIL_LINES}")

    project = store.resolve_project(project_id)
    if project is None:
        raise ValueError(f"Unknown project: {project_id}")
    pid = str(project["id"])
    project_name = str(project.get("name") or "")
    scope = str(_root(store, pid, worktree)) if worktree is not None else None

    raw_run = db_find_one(store, "check_runs", {"id": run_id, "project_id": pid})
    if raw_run is None:
        raise ValueError(f"Check run not found: {run_id}")
    run = clean_row(raw_run)

    if scope is not None:
        bindings = memory_bindings(store, pid)
        if not run_matches_worktree(run, scope, bindings):
            raise ValueError("Check run is outside the selected worktree scope")

    code = run.get("returncode")
    passed = (
        run.get("passed") is True
        and run.get("outcome") == "completed"
        and type(code) is int
        and code == 0
    )
    code_stable, code_fields = _extract_code_fields(run)

    source_ids = _as_mapping(run.get("source_ids"))
    stream_ids: dict[str, str | None] = {stream: _opt_str(source_ids.get(stream)) for stream in _STREAMS}
    unique_ids = sorted({sid for sid in stream_ids.values() if sid is not None})
    sources_by_id: dict[str, Mapping[str, Any]] = {}
    if unique_ids:
        columns: tuple[str, ...] = (
            ("id", "sha256", "metadata", "content")
            if include_output
            else ("id", "sha256", "metadata")
        )
        rows = db_find(
            store,
            "sources",
            [eq("project_id", pid), is_in("id", unique_ids)],
            columns=columns,
        )
        for row in rows:
            sid = row.get("id")
            if isinstance(sid, str) and sid:
                sources_by_id[sid] = row

    output_sha256: dict[str, str | None] = {}
    for stream in _STREAMS:
        sid = stream_ids[stream]
        src = sources_by_id.get(sid) if sid is not None else None
        output_sha256[stream] = _source_digest(src) if src is not None else None

    raw_reasons = run.get("reasons")
    raw_output_bytes = run.get("output_bytes")
    report: dict[str, Any] = {
        "project": {"id": pid, "name": project_name},
        "id": _opt_str(run.get("id")) or run_id,
        "profile_id": _opt_str(run.get("profile_id")),
        "profile_hash": _opt_str(run.get("profile_hash")),
        "task_id": _opt_str(run.get("task_id")),
        "task_definition_hash": _opt_str(run.get("task_definition_hash")),
        "worktree": _opt_str(run.get("worktree")),
        "origin": _opt_str(run.get("origin")) or "unknown",
        "outcome": _opt_str(run.get("outcome")),
        "returncode": code,
        "passed": passed,
        "started_at": _opt_str(run.get("started_at")),
        "ended_at": _opt_str(run.get("ended_at")),
        "reasons": [str(item) for item in raw_reasons] if isinstance(raw_reasons, list) else [],
        "error": _opt_str(run.get("error")),
        "output_bytes": raw_output_bytes if type(raw_output_bytes) is int else None,
        "code_stable": code_stable,
        **code_fields,
        "output_sha256": output_sha256,
    }
    raw_prov = run.get("portable_provenance")
    if isinstance(raw_prov, Mapping):
        report["portable_provenance"] = dict(raw_prov)
    if "diagnostics" in run and run["diagnostics"] is not None:
        raw_diag = run["diagnostics"]
        report["diagnostics"] = dict(raw_diag) if isinstance(raw_diag, Mapping) else raw_diag

    if include_output:
        outputs: dict[str, dict[str, Any] | None] = {}
        for stream in _STREAMS:
            sid = stream_ids[stream]
            src = sources_by_id.get(sid) if sid is not None else None
            outputs[stream] = _slice_stream(src, tail=tail) if src is not None else None
        report["outputs"] = outputs

    return report


def _render_change_block(label: str, change: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    if change.get("head_changed"):
        hb = _fmt_opt(change.get("head_before"))
        ha = _fmt_opt(change.get("head_after"))
        lines.append(f"  {label}: HEAD changed {hb} -> {ha}")
    if change.get("paths_unavailable"):
        lines.append(f"  {label}: manifest diff unavailable")
        return lines
    buckets = (("added", "+"), ("modified", "~"), ("removed", "-"))
    parts: list[str] = []
    samples: list[str] = []
    for key, marker in buckets:
        raw_items = change.get(key)
        items = list(raw_items) if isinstance(raw_items, list) else []
        raw_total = change.get(f"total_{key}")
        total = raw_total if type(raw_total) is int else len(items)
        if total > 0:
            parts.append(f"{total} {key}")
            samples.extend(f"{marker}{_line(item)}" for item in items)
    if parts:
        suffix = " (truncated)" if change.get("truncated") is True else ""
        detail = f": {', '.join(samples)}" if samples else ""
        lines.append(f"  {label}: {', '.join(parts)}{suffix}{detail}")
    elif not change.get("head_changed"):
        lines.append(f"  {label}: fingerprint changed without recorded file or HEAD differences")
    return lines


def _render_diagnostics(diagnostics: object) -> list[str]:
    if not isinstance(diagnostics, Mapping):
        return ["diagnostics:", f"  {_line(diagnostics)}"]
    lines = ["diagnostics:"]
    handled: set[str] = set()
    for key, label in (
        ("code_change", "code_change"),
        ("capture_change_before", "capture_change_before"),
        ("capture_change_after", "capture_change_after"),
    ):
        raw = diagnostics.get(key)
        if isinstance(raw, Mapping):
            handled.add(key)
            lines.extend(_render_change_block(label, raw))
    for key in ("unknowns_before", "unknowns_after"):
        raw = diagnostics.get(key)
        if isinstance(raw, list) and raw:
            handled.add(key)
            trunc_key = f"{key}_truncated"
            handled.add(trunc_key)
            suffix = " (truncated)" if diagnostics.get(trunc_key) is True else ""
            lines.append(f"  {key}{suffix}: {'; '.join(_line(item) for item in raw)}")
    for key, value in diagnostics.items():
        if key in handled:
            continue
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) if isinstance(value, (Mapping, list)) else value
        lines.append(f"  {_line(key)}: {_line(rendered)}")
    return lines if len(lines) > 1 else []


def _sanitize_output_lines(text: str) -> list[str]:
    if not text:
        return ["  | (empty)"]
    sanitized = safe_text(text.replace("\r\n", "\n"))
    sanitized = sanitized.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    body = sanitized[:-1] if sanitized.endswith("\n") else sanitized
    return [f"  | {line}" for line in body.split("\n")]


def render_check_run(report: Mapping[str, Any]) -> str:
    """Render a check-run report as concise, terminal-safe plain text."""
    project = _as_mapping(report.get("project"))
    origin = _opt_str(report.get("origin")) or "unknown"
    status = "passed" if report.get("passed") is True else "not passed"
    if origin == "portable_import":
        origin_text = "portable_import (historical; not verified locally)"
    elif origin == "local_runner":
        origin_text = "local_runner"
    else:
        origin_text = f"{_line(origin)} (not local_runner; not verified locally)"

    lines = [
        f"Check run {_line(report.get('id') or '?')} [{status}]",
        f"project:    {_line(project.get('name') or '')} ({_line(project.get('id') or '')})",
        f"profile:    {_fmt_opt(report.get('profile_id'))}",
        f"task:       {_fmt_opt(report.get('task_id'))}",
        f"origin:     {origin_text}",
        f"worktree:   {_fmt_opt(report.get('worktree'))}",
        f"outcome:    {_fmt_opt(report.get('outcome'))}  returncode={_fmt_opt(report.get('returncode'))}",
        f"started:    {_fmt_opt(report.get('started_at'))}",
        f"ended:      {_fmt_opt(report.get('ended_at'))}",
    ]
    prov = _as_mapping(report.get("portable_provenance"))
    if prov:
        lines.append(
            "provenance: "
            f"snapshot={_fmt_opt(prov.get('snapshot_id'))}  "
            f"original_origin={_fmt_opt(prov.get('original_origin'))}  "
            f"origin_root={_fmt_opt(prov.get('origin_root'))}"
        )
    lines.append(f"profile_hash:         {_fmt_opt(report.get('profile_hash'))}")
    if report.get("task_definition_hash") is not None:
        lines.append(f"task_definition_hash: {_fmt_opt(report.get('task_definition_hash'))}")
    lines.append(f"code_stable:          {'true' if report.get('code_stable') is True else 'false'}")
    for field in CODE_FIELDS:
        before_key = f"{field}_before"
        after_key = f"{field}_after"
        if before_key in report or after_key in report:
            value_text = (
                f"{_fmt_opt(report.get(before_key))} -> {_fmt_opt(report.get(after_key))} "
                "(changed during run)"
            )
        else:
            value_text = _fmt_opt(report.get(field))
        lines.append(f"{field + ':':<22}{value_text}")

    raw_reasons = report.get("reasons")
    reasons = [item for item in raw_reasons] if isinstance(raw_reasons, list) else []
    if reasons:
        lines.append("reasons:")
        lines.extend(f"  - {_line(reason)}" for reason in reasons)
    if report.get("error") is not None:
        lines.append(f"error:      {_line(report['error'])}")

    sha_map = _as_mapping(report.get("output_sha256"))
    lines.append(f"output_sha256:        stdout={_fmt_opt(sha_map.get('stdout'))}  stderr={_fmt_opt(sha_map.get('stderr'))}")
    if report.get("output_bytes") is not None:
        lines.append(f"output_bytes:         {_line(report['output_bytes'])}")

    if "diagnostics" in report and report["diagnostics"] is not None:
        diag_lines = _render_diagnostics(report["diagnostics"])
        if diag_lines:
            lines.extend(["", *diag_lines])

    if "outputs" in report and isinstance(report["outputs"], Mapping):
        outputs = report["outputs"]
        for stream in _STREAMS:
            raw_entry = outputs.get(stream)
            if not isinstance(raw_entry, Mapping):
                lines.extend(["", f"{stream}: (none)"])
                continue
            meta = [
                f"{_line(raw_entry.get('total_lines', 0))} lines",
                f"{_line(raw_entry.get('bytes', 0))} bytes",
            ]
            if raw_entry.get("truncated") is True:
                meta.append("truncated")
            lines.extend(["", f"{stream} ({', '.join(meta)}):"])
            raw_text = raw_entry.get("text")
            lines.extend(_sanitize_output_lines(raw_text if isinstance(raw_text, str) else ""))
    return "\n".join(lines)
