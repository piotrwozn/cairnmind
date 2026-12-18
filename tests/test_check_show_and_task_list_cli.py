"""Fast-tier CLI tests for `check show`, `check list --limit`, and `task list --plan/--state` (zero ArcadeDB)."""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from cairnmind.cli import app
from cairnmind.cli_cmds import io as cli_io
from cairnmind.memory import verification
from cairnmind.storage.storage_query import (
    FieldCondition,
    normalize_columns,
    normalize_order_by,
    normalize_where,
)
from cairnmind.store import TASK_STATES, Store

HEAD_A = "a" * 40
MAN_A = "1" * 64
FP_A = "f" * 64
PROF_A = "p" * 64


def _plain(text: str) -> str:
    cleaned = re.sub(r"\x1b\[[0-9;]*m", "", text)
    cleaned = re.sub(r"[│┌┐└┘─┬┴├┤┼]+", " ", cleaned)
    return " ".join(cleaned.split())


def _state(status: str = "fresh") -> dict[str, Any]:
    return {"status": status, "head": HEAD_A, "manifest_hash": MAN_A, "fingerprint": FP_A}


def _run(
    run_id: str,
    *,
    project_id: str = "pid-1",
    origin: str = "local_runner",
    profile_id: str = "unit",
    task_id: str = "task-1",
    worktree: str | None = None,
    returncode: int = 0,
    passed: bool = True,
    outcome: str = "completed",
    ended_at: str = "2026-12-01T10:00:00+00:00",
    source_ids: dict[str, str] | None = None,
    portable_provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "@rid": f"#1:{run_id}",
        "id": run_id,
        "project_id": project_id,
        "origin": origin,
        "profile_id": profile_id,
        "profile_hash": PROF_A,
        "task_id": task_id,
        "task_definition_hash": "t" * 64,
        "worktree": worktree,
        "code_before": _state(),
        "code_after": _state(),
        "returncode": returncode,
        "passed": passed,
        "outcome": outcome,
        "started_at": "2026-12-01T09:59:00+00:00",
        "ended_at": ended_at,
        "source_ids": dict(source_ids or {}),
    }
    if portable_provenance is not None:
        row["portable_provenance"] = portable_provenance
    return row


class _FakeStore:
    def __init__(
        self,
        project_id: str,
        name: str,
        roots: Sequence[Path],
        *,
        check_runs: Sequence[dict[str, Any]] = (),
        bindings: Sequence[dict[str, Any]] = (),
        sessions: Sequence[dict[str, Any]] = (),
        sources: Sequence[dict[str, Any]] = (),
        records: Sequence[dict[str, Any]] = (),
    ) -> None:
        self.project_id = project_id
        self.name = name
        self.roots = [str(r) for r in roots]
        self._collections: dict[str, list[dict[str, Any]]] = {
            "project_roots": [{"project_id": project_id, "path": str(r)} for r in roots],
            "check_runs": [dict(r) for r in check_runs],
            "memory_bindings": [dict(b) for b in bindings],
            "sessions": [dict(s) for s in sessions],
            "sources": [dict(s) for s in sources],
            "records": [dict(r) for r in records],
        }
        self.seen_kinds: list[frozenset[str]] = []
        self.calls: list[dict[str, Any]] = []

    def resolve_project(self, ref: str) -> dict[str, str]:
        if ref in (self.project_id, self.name, self.roots[0]):
            return {"id": self.project_id, "name": self.name, "root": self.roots[0]}
        raise ValueError(f"Unknown project: {ref}")

    def list_records(self, project_id: str) -> list[dict[str, Any]]:
        assert project_id == self.project_id
        return [dict(r) for r in self._collections["records"]]

    def read_consistently(self, fn, kinds):
        self.seen_kinds.append(frozenset(kinds))
        _, value = fn()
        return value

    def find(self, collection: str, where=(), *, columns=None, order_by=None, limit=None, distinct=False):
        nodes = normalize_where(where)
        cols = normalize_columns(columns)
        orders = normalize_order_by(order_by)
        self.calls.append({
            "collection": collection,
            "where": {n.field: n.value for n in nodes if isinstance(n, FieldCondition)},
            "columns": [c.field for c in cols] if cols is not None else None,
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
        for spec in reversed(orders):
            rows.sort(
                key=lambda r: (r.get(spec.field) is None, str(r.get(spec.field) or "")),
                reverse=spec.desc,
            )
        if limit is not None:
            rows = rows[:limit]
        if cols is not None:
            rows = [{(c.alias or c.field): row.get(c.field) for c in cols if c.field in row} for row in rows]
        return rows


def test_read_kinds_entries_for_check_show_and_brief() -> None:
    assert cli_io.READ_KINDS["check show"] == frozenset(
        {"project", "scope", "session", "check", "source", "memory"}
    )
    assert cli_io.READ_KINDS["brief"] == frozenset(
        {"project", "scope", "session", "record", "plan", "check", "source", "memory"}
    )


def test_check_show_cli_readonly_output_tail_worktree_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w1 = tmp_path / "w1"
    w2 = tmp_path / "w2"
    w1.mkdir()
    w2.mkdir()
    data_dir = tmp_path / "data"

    run_local = _run(
        "run-1",
        worktree=str(w1),
        source_ids={"stdout": "src-out", "stderr": "src-err"},
    )
    run_imported = _run(
        "run-imp",
        origin="portable_import",
        worktree=str(w1),
        portable_provenance={"origin_root": str(w1), "snapshot_id": "snap-1", "original_origin": "local_runner"},
    )
    sources = [
        {
            "id": "src-out",
            "project_id": "pid-1",
            "sha256": "deadbeef",
            "metadata": {"raw_sha256": "rawout123", "raw_bytes": 20},
            "content": "line1\nline2\nline3\nline4\n",
        },
        {
            "id": "src-err",
            "project_id": "pid-1",
            "sha256": "cafebabe",
            "metadata": {},
            "content": "warn-a\nwarn-b\nwarn-c\n",
        },
    ]
    store = _FakeStore(
        "pid-1",
        "demo",
        [w1, w2],
        check_runs=[run_local, run_imported],
        bindings=[{"project_id": "pid-1", "origin_root": str(w1), "local_root": str(w2)}],
        sources=sources,
    )
    monkeypatch.setattr(Store, "__init__", lambda *a, **k: pytest.fail("check show must not prepare Store"))
    monkeypatch.setattr(cli_io, "store_for", lambda *a, **k: pytest.fail("check show must use store_for_read"))
    monkeypatch.setattr(cli_io, "store_for_read", lambda _settings: store)
    runner = CliRunner()

    # Plain text without --output omits "content" column from sources query.
    res_txt = runner.invoke(app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1"])
    assert res_txt.exit_code == 0, res_txt.output
    assert "Check run run-1 [passed]" in res_txt.stdout
    assert "rawout123" in res_txt.stdout
    assert "line1" not in res_txt.stdout
    src_call = [c for c in store.calls if c["collection"] == "sources"][-1]
    assert src_call["columns"] is not None and "content" not in src_call["columns"]
    assert store.seen_kinds[-1] == cli_io.READ_KINDS["check show"]

    # --json without --output omits outputs and strips @rid.
    res_json = runner.invoke(app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1", "--json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["id"] == "run-1"
    assert payload["passed"] is True
    assert "@rid" not in payload
    assert "outputs" not in payload

    # --json --output includes stream text and requests "content".
    res_out = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1", "--output", "--json"]
    )
    assert res_out.exit_code == 0, res_out.output
    payload_out = json.loads(res_out.stdout)
    assert payload_out["outputs"]["stdout"]["text"] == "line1\nline2\nline3\nline4\n"
    assert payload_out["outputs"]["stdout"]["truncated"] is False
    src_call_out = [c for c in store.calls if c["collection"] == "sources"][-1]
    assert src_call_out["columns"] is not None and "content" in src_call_out["columns"]

    # --output --tail 2 returns only the last 2 lines per stream.
    res_tail = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "check", "show", "demo", "run-1", "--output", "--tail", "2", "--json"],
    )
    assert res_tail.exit_code == 0, res_tail.output
    payload_tail = json.loads(res_tail.stdout)
    assert payload_tail["outputs"]["stdout"]["text"] == "line3\nline4"
    assert payload_tail["outputs"]["stdout"]["truncated"] is True
    assert payload_tail["outputs"]["stderr"]["text"] == "warn-b\nwarn-c"
    assert payload_tail["outputs"]["stderr"]["truncated"] is True

    # --worktree honors scope and memory_bindings precedence.
    res_w1 = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1", "--worktree", str(w1), "--json"]
    )
    assert res_w1.exit_code == 0, res_w1.output

    res_w2_local = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1", "--worktree", str(w2)]
    )
    assert res_w2_local.exit_code == 2
    assert "outside" in _plain(res_w2_local.output).lower()

    res_w2_imp = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-imp", "--worktree", str(w2), "--json"]
    )
    assert res_w2_imp.exit_code == 0, res_w2_imp.output

    res_w1_imp = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-imp", "--worktree", str(w1)]
    )
    assert res_w1_imp.exit_code == 2

    # Missing run ID and unknown project exit 2.
    res_missing = runner.invoke(app, ["--data-dir", str(data_dir), "check", "show", "demo", "no-such-run"])
    assert res_missing.exit_code == 2
    assert "not found" in _plain(res_missing.output).lower()

    res_unknown_proj = runner.invoke(app, ["--data-dir", str(data_dir), "check", "show", "nope", "run-1"])
    assert res_unknown_proj.exit_code == 2


def test_check_show_rejects_bad_tail_before_opening_store_and_propagates_open_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    opened = 0

    def fail_open(_settings):
        nonlocal opened
        opened += 1
        raise RuntimeError("engine down")

    monkeypatch.setattr(cli_io, "store_for_read", fail_open)
    runner = CliRunner()

    # --tail without --output exits 2 before store_for_read.
    res_no_out = runner.invoke(app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1", "--tail", "5"])
    assert res_no_out.exit_code == 2
    assert "--tail requires --output" in _plain(res_no_out.output)

    # Out-of-range --tail exits 2 before store_for_read.
    for bad_tail in ("0", "5001"):
        res_bad = runner.invoke(
            app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1", "--output", "--tail", bad_tail]
        )
        assert res_bad.exit_code == 2, (bad_tail, res_bad.output)
    assert opened == 0

    # store_for_read lives outside the ValueError try block so open failures propagate untouched.
    res_open = runner.invoke(app, ["--data-dir", str(data_dir), "check", "show", "demo", "run-1"])
    assert opened == 1
    assert isinstance(res_open.exception, RuntimeError)
    assert str(res_open.exception) == "engine down"


def test_check_list_limit_default_bounds_and_scoped_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w1 = tmp_path / "w1"
    w2 = tmp_path / "w2"
    w1.mkdir()
    w2.mkdir()
    data_dir = tmp_path / "data"

    runs = [
        _run("r1", worktree=str(w1), ended_at="2026-12-01T10:01:00+00:00"),
        _run("r2", worktree=str(w1), ended_at="2026-12-01T10:02:00+00:00"),
        _run("other-1", worktree=str(w2), ended_at="2026-12-01T10:03:00+00:00"),
        _run("other-2", worktree=str(w2), ended_at="2026-12-01T10:04:00+00:00"),
    ]
    store = _FakeStore("pid-1", "demo", [w1, w2], check_runs=runs)
    store_calls = 0

    def get_store(_settings):
        nonlocal store_calls
        store_calls += 1
        return store

    monkeypatch.setattr(cli_io, "initialize_settings", lambda ctx, **kw: ctx.obj)
    monkeypatch.setattr(cli_io, "store_for", get_store)
    monkeypatch.setattr(verification, "recover_interrupted_runs", lambda *a, **k: None)
    runner = CliRunner()

    # Invalid --limit values exit 2 without opening store.
    for bad_limit in ("0", "1001"):
        res_bad = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--limit", bad_limit])
        assert res_bad.exit_code == 2, (bad_limit, res_bad.output)
    assert store_calls == 0

    # Default limit queries 101 unscoped.
    res_def = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo"])
    assert res_def.exit_code == 0, res_def.output
    last_call = [c for c in store.calls if c["collection"] == "check_runs"][-1]
    assert last_call["limit"] == 101
    assert "truncated" not in json.loads(res_def.stdout)

    # Unscoped --limit 2 with 4 runs queries limit=3, returns newest 2, sets truncated=True.
    res_lim2 = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--limit", "2"])
    assert res_lim2.exit_code == 0, res_lim2.output
    last_call = [c for c in store.calls if c["collection"] == "check_runs"][-1]
    assert last_call["limit"] == 3
    data_lim2 = json.loads(res_lim2.stdout)
    assert [r["id"] for r in data_lim2["checks"]] == ["other-2", "other-1"]
    assert data_lim2["truncated"] is True

    # Unscoped --limit 4 with 4 runs omits truncated.
    res_lim4 = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--limit", "4"])
    assert res_lim4.exit_code == 0, res_lim4.output
    data_lim4 = json.loads(res_lim4.stdout)
    assert len(data_lim4["checks"]) == 4
    assert "truncated" not in data_lim4

    # Scoped --worktree w1 --limit 2 sees only 2 w1 runs (no SQL limit, no truncated).
    res_scoped_exact = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "list", "demo", "--worktree", str(w1), "--limit", "2"]
    )
    assert res_scoped_exact.exit_code == 0, res_scoped_exact.output
    last_call = [c for c in store.calls if c["collection"] == "check_runs"][-1]
    assert last_call["limit"] is None
    data_scoped_exact = json.loads(res_scoped_exact.stdout)
    assert [r["id"] for r in data_scoped_exact["checks"]] == ["r2", "r1"]
    assert "truncated" not in data_scoped_exact

    # Adding a 3rd w1 run triggers truncated=True at --limit 2.
    store._collections["check_runs"].append(_run("r3", worktree=str(w1), ended_at="2026-12-01T10:05:00+00:00"))
    res_scoped_trunc = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "list", "demo", "--worktree", str(w1), "--limit", "2"]
    )
    assert res_scoped_trunc.exit_code == 0, res_scoped_trunc.output
    data_scoped_trunc = json.loads(res_scoped_trunc.stdout)
    assert [r["id"] for r in data_scoped_trunc["checks"]] == ["r3", "r2"]
    assert data_scoped_trunc["truncated"] is True


def test_task_list_plan_and_state_filters_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    data_dir = tmp_path / "data"

    records = [
        {"id": "note-1", "kind": "note", "metadata": {"plan_id": "plan-a", "state": "todo"}},
        {"id": "t-ref-todo", "kind": "task", "metadata": {"plan_ref": "plan-a", "state": "todo"}},
        {"id": "t-id-done", "kind": "task", "metadata": {"plan_id": "plan-a", "state": "done"}},
        {"id": "t-id-default", "kind": "task", "metadata": {"plan_id": "plan-a"}},
        {"id": "t-other-done", "kind": "task", "metadata": {"plan_ref": "plan-b", "state": "done"}},
        {"id": "t-nometa", "kind": "task", "metadata": None},
    ]
    store = _FakeStore("pid-1", "demo", [root], records=records)
    opened = 0
    verified_ids: list[str] = []

    def open_read(_settings):
        nonlocal opened
        opened += 1
        return store

    def fake_verify(_store, task, _scope):
        verified_ids.append(task["id"])
        return {"ok": True}

    monkeypatch.setattr(Store, "__init__", lambda *a, **k: pytest.fail("task list must not prepare Store"))
    monkeypatch.setattr(cli_io, "store_for", lambda *a, **k: pytest.fail("task list must use store_for_read"))
    monkeypatch.setattr(cli_io, "store_for_read", open_read)
    monkeypatch.setattr(verification, "verification_status", fake_verify)
    runner = CliRunner()

    # Invalid --state values fail with exit 2 BEFORE opening store.
    for bad_state in ("bogus", ""):
        res_bad = runner.invoke(app, ["--data-dir", str(data_dir), "task", "list", "demo", "--state", bad_state])
        assert res_bad.exit_code == 2, (bad_state, res_bad.output)
        assert "--state" in _plain(res_bad.output)
        for valid in TASK_STATES:
            assert valid in _plain(res_bad.output)
    assert opened == 0
    assert verified_ids == []

    # No filters -> returns all 5 tasks in order and verifies each.
    res_all = runner.invoke(app, ["--data-dir", str(data_dir), "task", "list", "demo"])
    assert res_all.exit_code == 0, res_all.output
    ids_all = [t["id"] for t in json.loads(res_all.stdout)]
    assert ids_all == ["t-ref-todo", "t-id-done", "t-id-default", "t-other-done", "t-nometa"]
    assert verified_ids == ids_all
    assert store.seen_kinds[-1] == cli_io.READ_KINDS["task list"]

    # --plan matches both plan_ref and plan_id, calling verification_status only on matches.
    verified_ids.clear()
    res_plan = runner.invoke(app, ["--data-dir", str(data_dir), "task", "list", "demo", "--plan", "plan-a"])
    assert res_plan.exit_code == 0, res_plan.output
    assert [t["id"] for t in json.loads(res_plan.stdout)] == ["t-ref-todo", "t-id-done", "t-id-default"]
    assert verified_ids == ["t-ref-todo", "t-id-done", "t-id-default"]

    # --state todo includes explicit "todo" and tasks missing "state" (including metadata=None).
    verified_ids.clear()
    res_todo = runner.invoke(app, ["--data-dir", str(data_dir), "task", "list", "demo", "--state", "todo"])
    assert res_todo.exit_code == 0, res_todo.output
    assert [t["id"] for t in json.loads(res_todo.stdout)] == ["t-ref-todo", "t-id-default", "t-nometa"]
    assert verified_ids == ["t-ref-todo", "t-id-default", "t-nometa"]

    # Combining --plan and --state intersects both and verifies only matching tasks.
    verified_ids.clear()
    res_both = runner.invoke(
        app, ["--data-dir", str(data_dir), "task", "list", "demo", "--plan", "plan-a", "--state", "done"]
    )
    assert res_both.exit_code == 0, res_both.output
    assert [t["id"] for t in json.loads(res_both.stdout)] == ["t-id-done"]
    assert verified_ids == ["t-id-done"]

    # No matching tasks -> empty list, zero verification_status calls.
    verified_ids.clear()
    res_none = runner.invoke(app, ["--data-dir", str(data_dir), "task", "list", "demo", "--plan", "missing"])
    assert res_none.exit_code == 0, res_none.output
    assert json.loads(res_none.stdout) == []
    assert verified_ids == []
