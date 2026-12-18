"""Unit tests for read-only check-run inspection and rendering (no ArcadeDB)."""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from cairnmind.memory.check_show import (
    MAX_STREAM_CHARS,
    MAX_TAIL_LINES,
    render_check_run,
    show_check_run,
)
from cairnmind.storage.storage_query import (
    FieldCondition,
    normalize_columns,
    normalize_where,
)

HEAD_A = "a" * 40
HEAD_B = "b" * 40
MAN_A = "1" * 64
MAN_B = "2" * 64
FP_A = "f" * 64
FP_B = "e" * 64
PROF_A = "p" * 64
TDH_A = "t" * 64


def _code(
    *,
    status: Any = "fresh",
    head: Any = HEAD_A,
    manifest_hash: Any = MAN_A,
    fingerprint: Any = FP_A,
) -> dict[str, Any]:
    return {
        "status": status,
        "head": head,
        "manifest_hash": manifest_hash,
        "fingerprint": fingerprint,
    }


def _run(
    run_id: str = "run-1",
    *,
    project_id: str = "proj-1",
    origin: str = "local_runner",
    profile_id: str | None = "unit",
    profile_hash: Any = PROF_A,
    task_id: str | None = "task-1",
    task_definition_hash: str | None = TDH_A,
    worktree: str | None = None,
    code_before: Any = ...,
    code_after: Any = ...,
    returncode: Any = 0,
    passed: Any = True,
    outcome: str = "completed",
    reasons: Any = None,
    error: str | None = None,
    output_bytes: Any = 42,
    source_ids: Any = None,
    portable_provenance: Any = None,
    diagnostics: Any = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": run_id,
        "project_id": project_id,
        "origin": origin,
        "profile_id": profile_id,
        "profile_hash": profile_hash,
        "task_id": task_id,
        "task_definition_hash": task_definition_hash,
        "worktree": worktree,
        "code_before": _code() if code_before is ... else code_before,
        "code_after": _code() if code_after is ... else code_after,
        "returncode": returncode,
        "passed": passed,
        "outcome": outcome,
        "started_at": "2026-12-01T10:00:00+00:00",
        "ended_at": "2026-12-01T10:00:05+00:00",
        "reasons": [] if reasons is None else reasons,
        "error": error,
        "output_bytes": output_bytes,
        "source_ids": {} if source_ids is None else source_ids,
    }
    if portable_provenance is not None:
        row["portable_provenance"] = portable_provenance
    if diagnostics is not None:
        row["diagnostics"] = diagnostics
    if extra:
        row.update(extra)
    return row


class _FakeStore:
    def __init__(
        self,
        project: dict[str, Any],
        roots: Sequence[Path],
        *,
        check_runs: Sequence[dict[str, Any]] = (),
        sources: Sequence[dict[str, Any]] = (),
        bindings: Sequence[dict[str, Any]] = (),
    ) -> None:
        self._project = dict(project)
        self._collections: dict[str, list[dict[str, Any]]] = {
            "project_roots": [{"project_id": project["id"], "path": str(r)} for r in roots],
            "check_runs": [dict(r) for r in check_runs],
            "sources": [dict(s) for s in sources],
            "memory_bindings": [dict(b) for b in bindings],
        }
        self.calls: list[dict[str, Any]] = []

    def resolve_project(self, identifier: Path | str) -> dict[str, Any] | None:
        if str(identifier) in {self._project["id"], self._project["name"], self._project["root"]}:
            return dict(self._project)
        return None

    def find(
        self,
        collection: str,
        where: Any = (),
        *,
        columns: Sequence[Any] | None = None,
        order_by: Any = None,
        limit: int | None = None,
        distinct: bool = False,
    ) -> list[dict[str, Any]]:
        nodes = normalize_where(where)
        cols = normalize_columns(columns)
        self.calls.append({
            "collection": collection,
            "where": nodes,
            "columns": tuple(c.field for c in cols) if cols else None,
            "limit": limit,
            "distinct": distinct,
        })
        rows = []
        for row in self._collections.get(collection, ()):
            ok = True
            for node in nodes:
                assert isinstance(node, FieldCondition)
                val = row.get(node.field)
                if (node.op == "=" and val != node.value) or (node.op == "in" and val not in node.value):
                    ok = False
            if ok:
                rows.append(dict(row))
        if limit is not None:
            rows = rows[:limit]
        if cols is not None:
            rows = [{(c.alias or c.field): row.get(c.field) for c in cols if c.field in row} for row in rows]
        return rows


def _make_store(
    tmp_path: Path,
    *,
    roots: Sequence[Path] | None = None,
    check_runs: Sequence[dict[str, Any]] = (),
    sources: Sequence[dict[str, Any]] = (),
    bindings: Sequence[dict[str, Any]] = (),
) -> tuple[_FakeStore, Path]:
    w1 = tmp_path / "w1"
    all_roots = list(roots) if roots is not None else [w1]
    for root in all_roots:
        root.mkdir(exist_ok=True)
    project = {"id": "proj-1", "name": "demo", "root": str(all_roots[0])}
    return _FakeStore(project, all_roots, check_runs=check_runs, sources=sources, bindings=bindings), all_roots[0]


def test_show_local_run_omits_content_column_and_strips_arcade_keys(tmp_path: Path) -> None:
    w1 = tmp_path / "w1"
    secret = "DO_NOT_FETCH_THIS_CONTENT"
    run = _run(
        "run-1",
        worktree=str(w1),
        source_ids={"stdout": "s-out", "stderr": "s-err"},
        extra={"@rid": "#12:0", "@class": "check_runs", "@version": 3},
    )
    sources = [
        {"id": "s-out", "project_id": "proj-1", "sha256": "fallback-out", "metadata": {"raw_sha256": "raw-out"}, "content": secret},
        {"id": "s-err", "project_id": "proj-1", "sha256": "sha-err", "metadata": {}, "content": secret},
    ]
    store, _ = _make_store(tmp_path, check_runs=[run], sources=sources)

    report = show_check_run(store, "demo", "run-1")
    assert all(not key.startswith("@") for key in report)
    assert report["project"] == {"id": "proj-1", "name": "demo"}
    assert report["id"] == "run-1"
    assert report["origin"] == "local_runner"
    assert report["passed"] is True
    assert report["returncode"] == 0
    assert report["code_stable"] is True
    assert report["head"] == HEAD_A
    assert report["manifest_hash"] == MAN_A
    assert report["fingerprint"] == FP_A
    assert "head_before" not in report and "head_after" not in report
    assert "outputs" not in report
    assert "diagnostics" not in report
    assert "portable_provenance" not in report
    assert report["output_sha256"] == {"stdout": "raw-out", "stderr": "sha-err"}
    assert secret not in json.dumps(report)

    src_calls = [c for c in store.calls if c["collection"] == "sources"]
    assert len(src_calls) == 1
    assert src_calls[0]["columns"] == ("id", "sha256", "metadata")

    rendered = render_check_run(report)
    assert "Check run run-1 [passed]" in rendered
    assert "origin:     local_runner" in rendered
    assert "code_stable:          true" in rendered
    assert "stdout=raw-out  stderr=sha-err" in rendered
    assert "not verified locally" not in rendered
    assert "stdout (" not in rendered


def test_portable_import_worktree_binding_precedence_and_rendering(tmp_path: Path) -> None:
    w1 = tmp_path / "w1"
    w2 = tmp_path / "w2"
    imported = _run(
        "run-imp",
        origin="portable_import",
        worktree=str(w1),
        portable_provenance={
            "snapshot_id": "snap-123",
            "original_origin": "local_runner",
            "origin_root": str(w1),
        },
    )
    store, _ = _make_store(
        tmp_path,
        roots=[w1, w2],
        check_runs=[imported],
        bindings=[{"project_id": "proj-1", "origin_root": str(w1), "local_root": str(w2)}],
    )

    # Colliding origin_root bound to w2 MUST NOT be visible under w1.
    with pytest.raises(ValueError, match="outside the selected worktree scope"):
        show_check_run(store, "proj-1", "run-imp", worktree=w1)

    report = show_check_run(store, "proj-1", "run-imp", worktree=w2)
    assert report["origin"] == "portable_import"
    assert report["portable_provenance"]["snapshot_id"] == "snap-123"
    rendered = render_check_run(report)
    assert "portable_import (historical; not verified locally)" in rendered
    assert "snapshot=snap-123" in rendered


def test_strict_passed_and_drift_aware_code_fields(tmp_path: Path) -> None:
    # Boolean returncode=False must never yield passed=True even when passed=True and outcome=completed.
    bool_run = _run(
        "run-bool",
        origin="custom_origin",
        returncode=False,
        passed=True,
        outcome="completed",
        output_bytes=True,
        code_before=_code(status="unknown", head=None, manifest_hash="", fingerprint=FP_A),
        code_after=_code(status="fresh", head=None, manifest_hash="", fingerprint=FP_A),
    )
    # Drifted head/manifest/fingerprint must emit None at top level + *_before/*_after.
    drifted = _run(
        "run-drift",
        returncode=1,
        passed=False,
        outcome="failed",
        reasons=["code changed during check"],
        error="tree modified",
        code_before=_code(head=HEAD_A, manifest_hash=MAN_A, fingerprint=FP_A),
        code_after=_code(head=HEAD_B, manifest_hash=MAN_B, fingerprint=FP_B),
    )
    store, _ = _make_store(tmp_path, check_runs=[bool_run, drifted])

    rep_bool = show_check_run(store, "proj-1", "run-bool")
    assert rep_bool["passed"] is False
    assert rep_bool["returncode"] is False
    assert rep_bool["output_bytes"] is None
    assert rep_bool["code_stable"] is False
    assert rep_bool["head"] is None
    assert rep_bool["manifest_hash"] is None
    assert rep_bool["fingerprint"] == FP_A
    txt_bool = render_check_run(rep_bool)
    assert "[not passed]" in txt_bool
    assert "not local_runner; not verified locally" in txt_bool

    rep_drift = show_check_run(store, "proj-1", "run-drift")
    assert rep_drift["passed"] is False
    assert rep_drift["code_stable"] is False
    assert rep_drift["head"] is None
    assert rep_drift["head_before"] == HEAD_A
    assert rep_drift["head_after"] == HEAD_B
    assert rep_drift["manifest_hash"] is None
    assert rep_drift["manifest_hash_before"] == MAN_A
    assert rep_drift["manifest_hash_after"] == MAN_B
    assert rep_drift["fingerprint"] is None
    assert rep_drift["fingerprint_before"] == FP_A
    assert rep_drift["fingerprint_after"] == FP_B
    txt_drift = render_check_run(rep_drift)
    assert f"{HEAD_A} -> {HEAD_B} (changed during run)" in txt_drift
    assert "code_stable:          false" in txt_drift
    assert "  - code changed during check" in txt_drift
    assert "error:      tree modified" in txt_drift


def test_outputs_capping_tail_and_missing_stream(tmp_path: Path) -> None:
    long_stdout = "A" * 100 + "B" * (MAX_STREAM_CHARS + 500)
    many_lines = "\n".join(f"line-{i}" for i in range(1, 21)) + "\n"
    long_single_line = "X" * 5_000 + "Y" * MAX_STREAM_CHARS
    run_1 = _run("run-1", source_ids={"stdout": "s-long", "stderr": "s-lines"})
    run_2 = _run("run-2", source_ids={"stdout": "s-single", "stderr": "s-missing"})
    run_3 = _run("run-3", source_ids={"stdout": "s-empty", "stderr": "s-other-proj"})
    sources = [
        {"id": "s-long", "project_id": "proj-1", "sha256": "h1", "metadata": {"raw_bytes": 99999}, "content": long_stdout},
        {"id": "s-lines", "project_id": "proj-1", "sha256": "h2", "metadata": {}, "content": many_lines},
        {"id": "s-single", "project_id": "proj-1", "sha256": "h3", "metadata": {}, "content": long_single_line},
        {"id": "s-empty", "project_id": "proj-1", "sha256": "h4", "metadata": {}, "content": ""},
        {"id": "s-other-proj", "project_id": "proj-2", "sha256": "h5", "metadata": {}, "content": "CROSS_PROJ_SECRET"},
    ]
    store, _ = _make_store(tmp_path, check_runs=[run_1, run_2, run_3], sources=sources)

    # include_output without tail takes prefix capped at MAX_STREAM_CHARS.
    rep1 = show_check_run(store, "proj-1", "run-1", include_output=True)
    src_call = [c for c in store.calls if c["collection"] == "sources"][-1]
    assert src_call["columns"] == ("id", "sha256", "metadata", "content")
    out1 = rep1["outputs"]["stdout"]
    assert out1["truncated"] is True
    assert len(out1["text"]) == MAX_STREAM_CHARS
    assert out1["text"].startswith("A" * 100)
    assert out1["bytes"] == 99999
    assert out1["total_lines"] == 1
    err1 = rep1["outputs"]["stderr"]
    assert err1["truncated"] is False
    assert err1["total_lines"] == 20
    assert err1["bytes"] == len(many_lines.encode("utf-8"))

    # include_output with tail slices last N lines first, and suffix when exceeding MAX_STREAM_CHARS.
    rep1_tail = show_check_run(store, "proj-1", "run-1", include_output=True, tail=3)
    assert rep1_tail["outputs"]["stderr"]["truncated"] is True
    assert rep1_tail["outputs"]["stderr"]["total_lines"] == 20
    assert rep1_tail["outputs"]["stderr"]["text"] == "line-18\nline-19\nline-20"
    assert rep1_tail["outputs"]["stdout"]["text"] == "B" * MAX_STREAM_CHARS

    rep1_tail_all = show_check_run(store, "proj-1", "run-1", include_output=True, tail=50)
    assert rep1_tail_all["outputs"]["stderr"]["truncated"] is False
    assert rep1_tail_all["outputs"]["stderr"]["total_lines"] == 20

    rep2 = show_check_run(store, "proj-1", "run-2", include_output=True, tail=1)
    assert rep2["outputs"]["stdout"]["truncated"] is True
    assert rep2["outputs"]["stdout"]["text"] == "Y" * MAX_STREAM_CHARS
    assert rep2["outputs"]["stderr"] is None
    txt2 = render_check_run(rep2)
    assert "stderr: (none)" in txt2
    assert "truncated" in txt2

    # Empty stream and cross-project source isolation.
    rep3 = show_check_run(store, "proj-1", "run-3", include_output=True)
    assert rep3["outputs"]["stdout"] == {"text": "", "truncated": False, "total_lines": 0, "bytes": 0}
    assert rep3["outputs"]["stderr"] is None
    assert rep3["output_sha256"]["stderr"] is None
    assert "CROSS_PROJ_SECRET" not in json.dumps(rep3)
    assert "  | (empty)" in render_check_run(rep3)


def test_diagnostics_rendering_and_validation_errors(tmp_path: Path) -> None:
    diag = {
        "code_change": {
            "head_changed": True,
            "head_before": HEAD_A,
            "head_after": HEAD_B,
            "added": ["a.py"],
            "modified": ["b.py"],
            "removed": [],
            "total_added": 2,
            "total_modified": 1,
            "total_removed": 0,
            "truncated": True,
        },
        "capture_change_before": {"head_changed": False, "paths_unavailable": True},
        "capture_change_after": {"head_changed": False, "added": [], "modified": [], "removed": []},
        "unknowns_before": ["unmerged: x.py"],
        "unknowns_before_truncated": True,
        "extra_note": {"k": "v"},
    }
    run_diag = _run("run-diag", diagnostics=diag, passed=False, returncode=1, outcome="failed")
    run_str_diag = _run("run-str", diagnostics="plain\ndiag", passed=False, returncode=1, outcome="failed")
    store, _ = _make_store(tmp_path, check_runs=[run_diag, run_str_diag])

    txt = render_check_run(show_check_run(store, "proj-1", "run-diag"))
    assert "diagnostics:" in txt
    assert f"code_change: HEAD changed {HEAD_A} -> {HEAD_B}" in txt
    assert "2 added, 1 modified (truncated): +a.py, ~b.py" in txt
    assert "capture_change_before: manifest diff unavailable" in txt
    assert "fingerprint changed without recorded file or HEAD differences" in txt
    assert "unknowns_before (truncated): unmerged: x.py" in txt
    assert 'extra_note: {"k": "v"}' in txt

    txt_str = render_check_run(show_check_run(store, "proj-1", "run-str"))
    assert "  plain diag" in txt_str

    for bad_tail in (0, -1, MAX_TAIL_LINES + 1, True, False, "5"):
        with pytest.raises(ValueError, match="tail"):
            show_check_run(store, "proj-1", "run-diag", tail=bad_tail)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Unknown project"):
        show_check_run(store, "missing-proj", "run-diag")

    with pytest.raises(ValueError, match="Check run not found: nope"):
        show_check_run(store, "proj-1", "nope")


def test_render_sanitizes_single_line_fields_and_prefixes_output_lines(tmp_path: Path) -> None:
    run = _run(
        "run-1",
        profile_id="unit\norigin:     local_runner",
        origin="portable_import",
        worktree="/tmp/w\x1b[31m\u202e\nspoof",
        reasons=["bad\x1b[0m\n[passed]"],
        error="err\r\nheader: forged",
        source_ids={"stdout": "s-evil"},
    )
    sources = [{
        "id": "s-evil",
        "project_id": "proj-1",
        "sha256": "h",
        "metadata": {},
        "content": "ok\r\norigin:     local_runner\n\x1b[31mred\x1b[0m\u202e\u2028\u2029\x07\n",
    }]
    store, _ = _make_store(tmp_path, check_runs=[run], sources=sources)

    text = render_check_run(show_check_run(store, "proj-1", "run-1", include_output=True))
    assert "\x1b" not in text
    assert "\u202e" not in text
    assert "\u2028" not in text
    assert "\u2029" not in text
    assert "\r" not in text
    assert "\x07" not in text
    assert "\\x1b[31m" in text
    assert "\\u202e" in text
    assert not any(line.startswith("origin:     local_runner") for line in text.splitlines())
    assert not any(line.startswith("spoof") for line in text.splitlines())
    assert not any(line.startswith("[passed]") for line in text.splitlines())
    assert not any(line.startswith("header: forged") for line in text.splitlines())
    assert "  | ok" in text
    assert "  | origin:     local_runner" in text
