"""Fast-tier CLI tests for `cairnmind check compare` and `cairnmind check list` (zero ArcadeDB)."""
from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from cairnmind.cli import app
from cairnmind.cli_cmds import io as cli_io
from cairnmind.memory import check_compare, verification
from cairnmind.memory.memory import _load_snapshot
from cairnmind.storage.storage_query import (
    FieldCondition,
    normalize_columns,
    normalize_order_by,
    normalize_where,
)
from cairnmind.store import Store

SAMPLE_SNAPSHOT = Path(__file__).resolve().parents[1] / "examples" / "sample-project" / ".memory" / "cairnmind"

HEAD_A = "a" * 40
MAN_A = "1" * 64
FP_A = "f" * 64
PROF_A = "p" * 64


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
    status: str = "fresh",
    ended_at: str = "2026-12-01T10:00:00+00:00",
    portable_provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": run_id,
        "project_id": project_id,
        "origin": origin,
        "profile_id": profile_id,
        "profile_hash": PROF_A,
        "task_id": task_id,
        "task_definition_hash": "t" * 64,
        "worktree": worktree,
        "code_before": _state(status),
        "code_after": _state(status),
        "returncode": returncode,
        "passed": passed,
        "outcome": outcome,
        "started_at": "2026-12-01T09:59:00+00:00",
        "ended_at": ended_at,
        "source_ids": {},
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
        }
        self.seen_kinds: list[frozenset[str]] = []
        self.calls: list[dict[str, Any]] = []

    def resolve_project(self, ref: str) -> dict[str, str]:
        if ref in (self.project_id, self.name, self.roots[0]):
            return {"id": self.project_id, "name": self.name, "root": self.roots[0]}
        raise ValueError(f"Unknown project: {ref}")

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
            rows.sort(key=lambda r: (r.get(spec.field) is None, str(r.get(spec.field) or "")), reverse=spec.desc)
        if limit is not None:
            rows = rows[:limit]
        if cols is not None:
            rows = [{(c.alias or c.field): row.get(c.field) for c in cols if c.field in row} for row in rows]
        return rows


def test_check_compare_cli_readonly_text_json_strict_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli_io.READ_KINDS["check compare"] == frozenset({"project", "scope", "session", "check", "source", "memory"})
    w1 = tmp_path / "w1"
    w1.mkdir()
    data_dir = tmp_path / "data"
    exp_ok = _run("exp-ok", origin="portable_import", worktree=str(w1))
    loc_ok = _run("loc-ok", origin="local_runner", worktree=str(w1))
    exp_bad = _run("exp-bad", origin="portable_import", profile_id="lint", worktree=str(w1))
    loc_bad = _run("loc-bad", origin="local_runner", profile_id="lint", worktree=str(w1), returncode=1, passed=False, outcome="failed")
    exp_miss = _run("exp-miss", origin="portable_import", profile_id="smoke", worktree=str(w1))
    exp_unk = _run("exp-unk", origin="portable_import", profile_id="unk", worktree=str(w1), status="unknown")
    loc_unk = _run("loc-unk", origin="local_runner", profile_id="unk", worktree=str(w1))
    store = _FakeStore("pid-1", "demo", [w1], check_runs=[exp_ok, loc_ok, exp_bad, loc_bad, exp_miss, exp_unk, loc_unk])

    monkeypatch.setattr(Store, "__init__", lambda *a, **k: pytest.fail("check compare must not prepare Store"))
    monkeypatch.setattr(cli_io, "store_for", lambda *a, **k: pytest.fail("check compare must use store_for_read"))
    monkeypatch.setattr(cli_io, "store_for_read", lambda _settings: store)
    runner = CliRunner()

    # Text & JSON on reproduced pair; --strict exits 0.
    res_txt = runner.invoke(app, ["--data-dir", str(data_dir), "check", "compare", "demo", "--profile", "unit"])
    assert res_txt.exit_code == 0, res_txt.output
    assert "REPRODUCED (both passed)" in res_txt.stdout
    assert res_txt.stderr == ""
    assert not data_dir.exists()

    res_json = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "compare", "demo", "--profile", "unit", "--strict", "--json"]
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["schema_version"] == 1
    assert payload["summary"]["reproduced"] == 1
    assert all(k == cli_io.READ_KINDS["check compare"] for k in store.seen_kinds)

    # Empty result under --strict exits 0.
    res_empty = runner.invoke(app, ["--data-dir", str(data_dir), "check", "compare", "demo", "--profile", "none", "--strict"])
    assert res_empty.exit_code == 0

    # Without --strict, mismatch exits 0; with --strict, mismatch / missing_local / unknown exit 1.
    assert runner.invoke(app, ["--data-dir", str(data_dir), "check", "compare", "demo", "--profile", "lint"]).exit_code == 0
    for prof in ("lint", "smoke", "unk"):
        res_fail = runner.invoke(
            app, ["--data-dir", str(data_dir), "check", "compare", "demo", "--profile", prof, "--strict", "--json"]
        )
        assert res_fail.exit_code == 1, (prof, res_fail.output)
        assert json.loads(res_fail.stdout)["summary"]["compared"] == 1

    # Invalid usage / ValueError -> exit 2 with empty stdout.
    tampered = tmp_path / "tampered"
    shutil.copytree(SAMPLE_SNAPSHOT, tampered)
    mf = tampered / "manifest.json"
    bad_mf = json.loads(mf.read_text(encoding="utf-8"))
    bad_mf["origin_root"] = "/tampered"
    mf.write_text(json.dumps(bad_mf), encoding="utf-8")

    for bad_args in (
        ["--limit", "0"],
        ["--limit", "201"],
        ["--exported-run", "loc-ok"],
        ["--exported-run", "exp-ok", "--local-run", "exp-bad"],
        ["--exported-run", "does-not-exist"],
        ["--local-run", "does-not-exist"],
        ["--snapshot", str(tmp_path / "missing-snap")],
        ["--snapshot", str(tampered)],
    ):
        bad = runner.invoke(app, ["--data-dir", str(data_dir), "check", "compare", "demo", *bad_args, "--json"])
        assert bad.exit_code == 2, (bad_args, bad.output)
        assert bad.stdout == ""


def test_check_compare_snapshot_session_authorization_and_no_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, manifest, _ = _load_snapshot(SAMPLE_SNAPSHOT)
    snap_id = manifest["snapshot_id"]
    snap_pid = manifest["project"]["id"]
    w1 = tmp_path / "w1"
    w1.mkdir()
    data_dir = tmp_path / "data"
    session_row = {"id": "sess-1", "project_id": snap_pid, "worktree": str(w1), "status": "active"}
    store_same = _FakeStore(snap_pid, "trail-notes", [w1], sessions=[session_row])
    store_other = _FakeStore(
        "other-pid",
        "other",
        [w1],
        sessions=[{"id": "sess-1", "project_id": "other-pid", "worktree": str(w1), "status": "active"}],
    )
    current_store = {"s": store_same}
    inspect_calls: list[dict[str, Any]] = []
    inspect_reply: dict[str, Any] = {"snapshot_id": snap_id}

    def fake_request(settings, method, endpoint, **kwargs):
        inspect_calls.append({"method": method, "endpoint": endpoint, **kwargs})
        return inspect_reply

    monkeypatch.setattr(cli_io, "store_for_read", lambda _settings: current_store["s"])
    monkeypatch.setattr(cli_io, "request", fake_request)
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", "sess-1")
    runner = CliRunner()

    # Valid session authorization: calls POST /memory/inspect with start_service=False and exact absolute path.
    res_ok = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "check", "compare", "trail-notes", "--snapshot", str(SAMPLE_SNAPSHOT), "--json"],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert len(inspect_calls) == 1
    assert inspect_calls[0]["method"] == "POST"
    assert inspect_calls[0]["endpoint"] == "/memory/inspect"
    assert inspect_calls[0]["start_service"] is False
    assert inspect_calls[0]["json"] == {"path": str(SAMPLE_SNAPSHOT.expanduser().absolute())}

    # Snapshot ID mismatch (TOCTOU) -> exit 2.
    inspect_reply = {"snapshot_id": "0" * 64}
    res_toctou = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "check", "compare", "trail-notes", "--snapshot", str(SAMPLE_SNAPSHOT), "--json"],
    )
    assert res_toctou.exit_code == 2
    assert "changed while it was being authorized" in res_toctou.stderr

    # Missing snapshot_id in inspect reply -> exit 2.
    inspect_reply = {}
    res_noid = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "check", "compare", "trail-notes", "--snapshot", str(SAMPLE_SNAPSHOT), "--json"],
    )
    assert res_noid.exit_code == 2

    # Foreign project snapshot under SESSION_ID -> exit 2.
    inspect_reply = {"snapshot_id": snap_id}
    current_store["s"] = store_other
    res_foreign = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "check", "compare", "other", "--snapshot", str(SAMPLE_SNAPSHOT), "--json"],
    )
    assert res_foreign.exit_code == 2
    assert "does not belong to this project" in res_foreign.stderr

    # Confirm Path.resolve is never called on --snapshot argument (relative/absolute string preserved).
    captured: list[Any] = []

    def fake_compare(store, pid, **kwargs):
        captured.append(kwargs["snapshot"])
        return {
            "schema_version": 1,
            "project": {"id": pid, "name": "other"},
            "worktree": str(w1),
            "mode": "snapshot",
            "snapshot": None,
            "attestation_note": "",
            "limit": 50,
            "total_exported": 0,
            "truncated": False,
            "summary": {
                "compared": 0, "reproduced": 0, "reproduced_both_passed": 0,
                "mismatch": 0, "unknown": 0, "missing_local": 0, "unmatched_local": 0,
            },
            "comparisons": [],
        }

    monkeypatch.setattr(check_compare, "compare_checks", fake_compare)
    raw_link_path = tmp_path / "symlink-snap"
    res_cap = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "check", "compare", "other", "--snapshot", str(raw_link_path), "--json"],
    )
    assert res_cap.exit_code == 0, res_cap.output
    assert captured == [str(raw_link_path.expanduser().absolute())]


def test_check_list_origin_bindings_precedence_and_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w1 = tmp_path / "w1"
    w2 = tmp_path / "w2"
    w1.mkdir()
    w2.mkdir()
    data_dir = tmp_path / "data"

    loc_w1 = _run("loc-w1", origin="local_runner", worktree=str(w1))
    imp_bound = _run(
        "imp-bound",
        origin="portable_import",
        worktree=str(w1),
        portable_provenance={"origin_root": str(w1), "snapshot_id": "s1", "original_origin": "local_runner"},
    )
    store = _FakeStore(
        "pid-1",
        "demo",
        [w1, w2],
        check_runs=[loc_w1, imp_bound],
        bindings=[{"project_id": "pid-1", "origin_root": str(w1), "local_root": str(w2)}],
    )
    monkeypatch.setattr(cli_io, "initialize_settings", lambda ctx, **kw: ctx.obj)
    monkeypatch.setattr(cli_io, "store_for", lambda _settings: store)
    monkeypatch.setattr(verification, "recover_interrupted_runs", lambda *a, **k: None)
    runner = CliRunner()

    # Invalid --origin exits 2 without opening/querying check_runs.
    bad = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--origin", "bogus"])
    assert bad.exit_code == 2
    assert not any(c["collection"] == "check_runs" for c in store.calls)

    # --origin all omits origin from SQL where.
    res_all = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--origin", "all"])
    assert res_all.exit_code == 0, res_all.output
    assert "origin" not in [c for c in store.calls if c["collection"] == "check_runs"][-1]["where"]
    assert "truncated" not in json.loads(res_all.stdout)

    # --origin portable_import pushes origin into SQL where.
    res_imp = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--origin", "portable_import"])
    assert res_imp.exit_code == 0
    assert [c for c in store.calls if c["collection"] == "check_runs"][-1]["where"].get("origin") == "portable_import"
    assert [r["id"] for r in json.loads(res_imp.stdout)["checks"]] == ["imp-bound"]

    # --origin local_runner pushes origin into SQL where.
    res_loc = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--origin", "local_runner"])
    assert res_loc.exit_code == 0
    assert [r["id"] for r in json.loads(res_loc.stdout)["checks"]] == ["loc-w1"]

    # --worktree honors memory_bindings precedence and omits SQL worktree filter.
    res_w1 = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--worktree", str(w1)])
    assert res_w1.exit_code == 0
    assert "worktree" not in [c for c in store.calls if c["collection"] == "check_runs"][-1]["where"]
    assert [r["id"] for r in json.loads(res_w1.stdout)["checks"]] == ["loc-w1"]

    res_w2 = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--worktree", str(w2)])
    assert res_w2.exit_code == 0
    assert [r["id"] for r in json.loads(res_w2.stdout)["checks"]] == ["imp-bound"]

    # Empty store matches exact frozen check_list.json shape (no truncated key).
    store._collections["check_runs"] = []
    res_empty = runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo"])
    assert res_empty.exit_code == 0
    assert json.loads(res_empty.stdout) == {"checks": []}

    # Exactly 100 rows -> no truncated key; 101 rows -> truncated: True (both unscoped and scoped).
    store._collections["check_runs"] = [
        _run(f"r-{i:03d}", worktree=str(w1), ended_at=f"2026-12-01T10:{i // 60:02d}:{i % 60:02d}+00:00")
        for i in range(100)
    ]
    data_100 = json.loads(runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo"]).stdout)
    assert len(data_100["checks"]) == 100 and "truncated" not in data_100

    store._collections["check_runs"].append(_run("r-100", worktree=str(w1), ended_at="2026-12-01T12:00:00+00:00"))
    data_101 = json.loads(runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo"]).stdout)
    assert len(data_101["checks"]) == 100 and data_101["truncated"] is True

    data_101_scoped = json.loads(
        runner.invoke(app, ["--data-dir", str(data_dir), "check", "list", "demo", "--worktree", str(w1)]).stdout
    )
    assert len(data_101_scoped["checks"]) == 100 and data_101_scoped["truncated"] is True
