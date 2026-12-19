"""Unit tests for bounded exported-vs-local check-run comparison (no ArcadeDB)."""
from __future__ import annotations

import json
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import pytest

from cairnmind.memory.check_compare import (
    ATTESTATION_NOTE,
    SCHEMA_VERSION,
    SOURCE_BATCH_SIZE,
    _load_store_source_digests,
    compare_checks,
    render_check_comparison,
    run_matches_worktree,
)
from cairnmind.memory.memory import _load_snapshot
from cairnmind.storage.storage_query import (
    AndGroup,
    FieldCondition,
    OrGroup,
    normalize_columns,
    normalize_order_by,
    normalize_where,
)

SAMPLE_SNAPSHOT = Path(__file__).resolve().parents[1] / "examples" / "sample-project" / ".memory" / "cairnmind"

HEAD_A = "a" * 40
HEAD_B = "b" * 40
MAN_A = "1" * 64
MAN_B = "2" * 64
FP_A = "f" * 64
FP_B = "e" * 64
PROF_A = "p" * 64
PROF_B = "q" * 64
TDH_A = "t" * 64
TDH_B = "u" * 64


def _code_state(
    *,
    status: Any = "fresh",
    head: Any = HEAD_A,
    manifest_hash: Any = MAN_A,
    fingerprint: Any = FP_A,
    worktree: str = "/builder/repo",
) -> dict[str, Any]:
    return {
        "status": status,
        "head": head,
        "manifest_hash": manifest_hash,
        "fingerprint": fingerprint,
        "worktree": worktree,
        "branch": "main",
        "unknowns": [],
    }


def _make_run(
    run_id: str,
    *,
    project_id: str = "proj-1",
    origin: str = "local_runner",
    profile_id: str | None = "unit",
    profile_hash: Any = PROF_A,
    task_id: str | None = "task-1",
    task_definition_hash: str | None = TDH_A,
    worktree: str | None = None,
    head: Any = HEAD_A,
    manifest_hash: Any = MAN_A,
    fingerprint: Any = FP_A,
    code_before: Any = ...,
    code_after: Any = ...,
    returncode: Any = 0,
    passed: Any = True,
    outcome: str = "completed",
    started_at: str = "2026-12-01T10:00:00+00:00",
    ended_at: str = "2026-12-01T10:00:05+00:00",
    source_ids: Any = None,
    portable_provenance: Any = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    wt = worktree if worktree is not None else "/builder/repo"
    before = _code_state(head=head, manifest_hash=manifest_hash, fingerprint=fingerprint, worktree=wt) if code_before is ... else code_before
    after = _code_state(head=head, manifest_hash=manifest_hash, fingerprint=fingerprint, worktree=wt) if code_after is ... else code_after
    row: dict[str, Any] = {
        "id": run_id,
        "project_id": project_id,
        "origin": origin,
        "profile_id": profile_id,
        "profile_hash": profile_hash,
        "task_id": task_id,
        "task_definition_hash": task_definition_hash,
        "worktree": worktree,
        "code_before": before,
        "code_after": after,
        "returncode": returncode,
        "passed": passed,
        "outcome": outcome,
        "started_at": started_at,
        "ended_at": ended_at,
        "source_ids": {} if source_ids is None else source_ids,
    }
    if portable_provenance is not None:
        row["portable_provenance"] = portable_provenance
    if extra:
        row.update(extra)
    return row


def _eval_node(row: Mapping[str, Any], node: Any) -> bool:
    if isinstance(node, FieldCondition):
        val = row.get(node.field)
        if node.op == "=":
            return val == node.value
        if node.op == "in":
            return val in node.value
        raise AssertionError(f"Unexpected operator in test stub: {node.op}")
    if isinstance(node, AndGroup):
        return all(_eval_node(row, child) for child in node.conditions)
    if isinstance(node, OrGroup):
        return any(_eval_node(row, child) for child in node.conditions)
    raise AssertionError(f"Unexpected node in test stub: {node!r}")


class _FakeStore:
    """In-memory read-only store stub evaluating storage_query ASTs directly."""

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
        text = str(identifier)
        if text in {self._project["id"], self._project["name"], self._project["root"]}:
            return dict(self._project)
        return None

    def find(
        self,
        collection: str,
        where: Any = (),
        *,
        columns: Sequence[Any] | None = None,
        order_by: Sequence[Any] | None = None,
        limit: int | None = None,
        distinct: bool = False,
    ) -> list[dict[str, Any]]:
        nodes = normalize_where(where)
        cols = normalize_columns(columns)
        orders = normalize_order_by(order_by)
        self.calls.append({
            "collection": collection,
            "where": nodes,
            "columns": tuple(c.field for c in cols) if cols else None,
            "order_by": orders,
            "limit": limit,
            "distinct": distinct,
        })
        rows = [
            dict(row)
            for row in self._collections.get(collection, ())
            if all(_eval_node(row, node) for node in nodes)
        ]
        for spec in reversed(orders):
            rows.sort(key=lambda r: (r.get(spec.field) is None, str(r.get(spec.field) or "")), reverse=spec.desc)
        if limit is not None:
            rows = rows[:limit]
        if cols is not None:
            rows = [{(c.alias or c.field): row.get(c.field) for c in cols if c.field in row} for row in rows]
        return rows


def _make_store(
    tmp_path: Path,
    *,
    project_id: str = "proj-1",
    name: str = "demo",
    roots: Sequence[Path] | None = None,
    check_runs: Sequence[dict[str, Any]] = (),
    sources: Sequence[dict[str, Any]] = (),
    bindings: Sequence[dict[str, Any]] = (),
) -> tuple[_FakeStore, Path]:
    w1 = tmp_path / "w1"
    w1.mkdir(exist_ok=True)
    all_roots = list(roots) if roots is not None else [w1]
    for root in all_roots:
        root.mkdir(exist_ok=True)
    project = {"id": project_id, "name": name, "root": str(all_roots[0])}
    return _FakeStore(project, all_roots, check_runs=check_runs, sources=sources, bindings=bindings), all_roots[0]


def test_reproduced_both_passed_and_both_failed(tmp_path: Path) -> None:
    secret_stdout = "SUPER_SECRET_STDOUT_TOKEN_12345"
    secret_stderr = "SUPER_SECRET_STDERR_TOKEN_67890"
    w1 = tmp_path / "w1"
    exp_pass = _make_run(
        "exp-pass",
        origin="portable_import",
        worktree="/builder/repo",
        portable_provenance={"snapshot_id": "snap-1", "original_origin": "local_runner", "origin_root": "/builder/repo"},
        source_ids={"stdout": "s-exp-out", "stderr": "s-exp-err"},
        ended_at="2026-12-01T10:00:10+00:00",
        extra={"@rid": "#1:0"},
    )
    loc_pass = _make_run(
        "loc-pass",
        origin="local_runner",
        worktree=str(w1),
        source_ids={"stdout": "s-loc-out", "stderr": "s-loc-err"},
        ended_at="2026-12-01T11:00:10+00:00",
    )
    exp_fail = _make_run(
        "exp-fail",
        origin="portable_import",
        profile_id="lint",
        returncode=1,
        passed=False,
        outcome="failed",
        worktree="/builder/repo",
        portable_provenance={"snapshot_id": "snap-1", "original_origin": "local_runner", "origin_root": "/builder/repo"},
        ended_at="2026-12-01T10:00:05+00:00",
    )
    loc_fail = _make_run(
        "loc-fail",
        origin="local_runner",
        profile_id="lint",
        returncode=1,
        passed=False,
        outcome="failed",
        worktree=str(w1),
        ended_at="2026-12-01T11:00:05+00:00",
    )
    loc_zero_not_passed = _make_run(
        "loc-zero-np",
        origin="local_runner",
        profile_id="smoke",
        returncode=0,
        passed=False,
        outcome="failed",
        worktree=str(w1),
    )
    exp_zero_passed = _make_run(
        "exp-zero-p",
        origin="portable_import",
        profile_id="smoke",
        returncode=0,
        passed=True,
        outcome="completed",
        ended_at="2026-12-01T09:00:00+00:00",
    )
    unmatched = _make_run("loc-extra", origin="local_runner", profile_id="bench", worktree=str(w1))
    sources = [
        {"id": "s-exp-out", "project_id": "proj-1", "sha256": "fallback-1", "metadata": {"raw_sha256": "raw-exp-out"}, "content": secret_stdout},
        {"id": "s-exp-err", "project_id": "proj-1", "sha256": "fallback-exp-err", "metadata": {"raw_sha256": ""}, "content": secret_stderr},
        {"id": "s-loc-out", "project_id": "proj-1", "sha256": "sha-loc-out", "metadata": None, "content": secret_stdout},
        {"id": "s-loc-err", "project_id": "proj-1", "sha256": "cross-ignore", "metadata": {"raw_sha256": "raw-loc-err"}, "content": secret_stderr},
        {"id": "s-other-proj", "project_id": "proj-2", "sha256": "leak", "metadata": {"raw_sha256": "leak"}},
    ]
    store, _ = _make_store(
        tmp_path,
        check_runs=[exp_pass, loc_pass, exp_fail, loc_fail, exp_zero_passed, loc_zero_not_passed, unmatched],
        sources=sources,
    )

    report = compare_checks(store, "demo")
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["project"] == {"id": "proj-1", "name": "demo"}
    assert report["worktree"] is None
    assert report["mode"] == "imported"
    assert report["snapshot"] is None
    assert report["attestation_note"] == ATTESTATION_NOTE
    assert report["limit"] == 50
    assert report["total_exported"] == 3
    assert report["truncated"] is False
    assert report["summary"] == {
        "compared": 3,
        "reproduced": 3,
        "reproduced_both_passed": 1,
        "mismatch": 0,
        "unknown": 0,
        "missing_local": 0,
        "unmatched_local": 1,
    }

    first, second, third = report["comparisons"]
    assert first["verdict"] == "reproduced"
    assert first["both_passed"] is True
    assert first["mismatched_fields"] == []
    assert first["diagnostic"] is None
    assert first["exported"]["source_kind"] == "portable_import"
    assert first["exported"]["claimed_origin"] == "local_runner"
    assert first["exported"]["snapshot_id"] is None
    assert first["exported"]["portable_provenance"]["snapshot_id"] == "snap-1"
    assert first["exported"]["output_sha256"] == {"stdout": "raw-exp-out", "stderr": "fallback-exp-err"}
    assert first["local"]["source_kind"] == "local_runner"
    assert first["local"]["origin"] == "local_runner"
    assert first["local"]["output_sha256"] == {"stdout": "sha-loc-out", "stderr": "raw-loc-err"}
    assert all(first["fields"][k]["match"] is True for k in ("head", "manifest_hash", "profile_hash", "returncode"))

    assert second["verdict"] == "reproduced"
    assert second["both_passed"] is False
    assert second["fields"]["returncode"] == {"exported": 1, "local": 1, "match": True, "reason": "match"}

    assert third["verdict"] == "reproduced"
    assert third["both_passed"] is False
    assert third["exported"]["claimed_origin"] == "unknown"

    serialized = json.dumps(report)
    rendered = render_check_comparison(report)
    assert secret_stdout not in serialized and secret_stderr not in serialized
    assert secret_stdout not in rendered and secret_stderr not in rendered
    assert "REPRODUCED (both passed)" in rendered
    assert "REPRODUCED (both failed, rc=1)" in rendered
    assert "output_sha256 stdout: exported=raw-exp-out local=sha-loc-out" in rendered


def test_newer_failing_rerun_beats_older_passing_rerun(tmp_path: Path) -> None:
    """Safety invariant: returncode must never enter auto-pairing scoring."""
    w1 = tmp_path / "w1"
    exported = _make_run("exp-1", origin="portable_import", returncode=0, passed=True, outcome="completed")
    older_pass = _make_run(
        "loc-0-old-pass",
        origin="local_runner",
        worktree=str(w1),
        returncode=0,
        passed=True,
        outcome="completed",
        ended_at="2026-12-01T10:00:00+00:00",
    )
    newer_fail = _make_run(
        "loc-9-new-fail",
        origin="local_runner",
        worktree=str(w1),
        returncode=1,
        passed=False,
        outcome="failed",
        ended_at="2026-12-01T12:00:00+00:00",
    )
    store, _ = _make_store(tmp_path, check_runs=[exported, older_pass, newer_fail])

    report = compare_checks(store, "proj-1")
    comp = report["comparisons"][0]
    assert comp["local"]["run_id"] == "loc-9-new-fail"
    assert comp["verdict"] == "mismatch"
    assert comp["mismatched_fields"] == ["returncode"]
    assert comp["both_passed"] is False
    assert "environment difference" in comp["diagnostic"]
    assert report["summary"]["unmatched_local"] == 1

    # Explicit --local-run still allows selecting the older passing run.
    pinned = compare_checks(store, "proj-1", local_run_id="loc-0-old-pass")
    assert pinned["comparisons"][0]["local"]["run_id"] == "loc-0-old-pass"
    assert pinned["comparisons"][0]["verdict"] == "reproduced"
    assert pinned["comparisons"][0]["both_passed"] is True


def test_pairing_tie_breaks_by_ascending_id_and_priority_order(tmp_path: Path) -> None:
    w1 = tmp_path / "w1"
    exported = _make_run("exp-1", origin="portable_import", task_id="task-1", task_definition_hash=TDH_A)
    unfresh = _make_run(
        "loc-0-unfresh",
        worktree=str(w1),
        code_before=_code_state(status="unknown"),
        ended_at="2026-12-09T00:00:00+00:00",
    )
    wrong_task = _make_run("loc-1-other-task", worktree=str(w1), task_id="task-2", ended_at="2026-12-08T00:00:00+00:00")
    wrong_tdh = _make_run("loc-2-other-tdh", worktree=str(w1), task_definition_hash=TDH_B, ended_at="2026-12-07T00:00:00+00:00")
    fewer_fields = _make_run("loc-3-fewer", worktree=str(w1), head=HEAD_B, ended_at="2026-12-06T00:00:00+00:00")
    tie_b = _make_run("loc-b", worktree=str(w1), ended_at="2026-12-05T00:00:00+00:00")
    tie_a = _make_run("loc-a", worktree=str(w1), ended_at="2026-12-05T00:00:00+00:00")
    store, _ = _make_store(tmp_path, check_runs=[exported, unfresh, wrong_task, wrong_tdh, fewer_fields, tie_b, tie_a])

    report = compare_checks(store, "proj-1")
    assert report["comparisons"][0]["local"]["run_id"] == "loc-a"


@pytest.mark.parametrize(
    ("overrides", "expected_field", "expected_hint"),
    [
        ({"head": HEAD_B}, "head", "Git commit object"),
        ({"manifest_hash": MAN_B}, "manifest_hash", "uncommitted edits"),
        ({"profile_hash": PROF_B}, "profile_hash", "argv"),
        ({"returncode": 2, "passed": False, "outcome": "failed"}, "returncode", "flakiness"),
    ],
)
def test_single_field_mismatches(
    tmp_path: Path, overrides: dict[str, Any], expected_field: str, expected_hint: str
) -> None:
    exported = _make_run("exp-1", origin="portable_import")
    local = _make_run("loc-1", origin="local_runner", **overrides)
    store, _ = _make_store(tmp_path, check_runs=[exported, local])

    report = compare_checks(store, "proj-1")
    comp = report["comparisons"][0]
    assert comp["verdict"] == "mismatch"
    assert comp["mismatched_fields"] == [expected_field]
    assert comp["both_passed"] is False
    assert comp["fields"][expected_field]["match"] is False
    assert expected_hint in comp["diagnostic"]
    assert "MISMATCH" in render_check_comparison(report)


def test_multi_field_mismatch_and_explicit_cross_profile_pairing(tmp_path: Path) -> None:
    exported = _make_run("exp-1", origin="portable_import", profile_id="unit")
    local = _make_run(
        "loc-1",
        origin="local_runner",
        profile_id="integration",
        head=HEAD_B,
        manifest_hash=MAN_B,
        profile_hash=PROF_B,
        returncode=3,
        passed=False,
        outcome="failed",
    )
    store, _ = _make_store(tmp_path, check_runs=[exported, local])

    # Auto-pairing does not match across profile_id.
    auto = compare_checks(store, "proj-1")
    assert auto["comparisons"][0]["verdict"] == "missing_local"
    assert auto["comparisons"][0]["local"] is None
    assert auto["comparisons"][0]["both_passed"] is False
    assert "MISSING_LOCAL" in render_check_comparison(auto)

    # Explicit --local-run pairs across differing profile_id for mismatch inspection.
    explicit = compare_checks(store, "proj-1", local_run_id="loc-1")
    comp = explicit["comparisons"][0]
    assert comp["verdict"] == "mismatch"
    assert comp["mismatched_fields"] == ["head", "manifest_hash", "profile_hash", "returncode"]
    assert "Multiple core fields differ" in comp["diagnostic"]


@pytest.mark.parametrize(
    ("exp_kwargs", "loc_kwargs", "expected_unknown", "reason_fragment"),
    [
        ({"code_before": None}, {}, "head", "missing code_before/code_after"),
        ({}, {"code_after": _code_state(status="unknown")}, "head", "not fresh"),
        ({"code_before": _code_state(fingerprint="")}, {}, "head", "missing code fingerprint"),
        ({"code_after": _code_state(fingerprint=FP_B)}, {}, "manifest_hash", "fingerprint changed"),
        ({"code_after": _code_state(head=HEAD_B)}, {}, "head", "head changed"),
        ({"code_after": _code_state(manifest_hash=MAN_B)}, {}, "manifest_hash", "manifest_hash changed"),
        ({"code_before": _code_state(head="")}, {}, "head", "missing head"),
        ({"profile_hash": ""}, {}, "profile_hash", "profile_hash"),
        ({"returncode": False, "passed": True, "outcome": "completed"}, {"returncode": 0}, "returncode", "boolean"),
        ({"returncode": 0}, {"returncode": True}, "returncode", "boolean"),
        ({"returncode": None}, {"returncode": "0"}, "returncode", "missing or invalid returncode"),
        ({"code_before": _code_state(status=123)}, {"code_after": _code_state(status=None)}, "head", "not fresh"),
    ],
)
def test_unknown_verdict_cases_and_bool_rejection(
    tmp_path: Path,
    exp_kwargs: dict[str, Any],
    loc_kwargs: dict[str, Any],
    expected_unknown: str,
    reason_fragment: str,
) -> None:
    exported = _make_run("exp-1", origin="portable_import", **exp_kwargs)
    local = _make_run("loc-1", origin="local_runner", **loc_kwargs)
    store, _ = _make_store(tmp_path, check_runs=[exported, local])

    report = compare_checks(store, "proj-1")
    comp = report["comparisons"][0]
    assert comp["verdict"] == "unknown"
    assert comp["both_passed"] is False
    assert comp["fields"][expected_unknown]["match"] is None
    assert reason_fragment in comp["fields"][expected_unknown]["reason"]
    assert reason_fragment in comp["diagnostic"]
    assert "UNKNOWN" in render_check_comparison(report)


def test_missing_local_when_exported_has_no_profile_id_and_invalid_field(tmp_path: Path) -> None:
    exported = _make_run("exp-noprof", origin="portable_import", profile_id=None, returncode=False)
    local = _make_run("loc-noprof", origin="local_runner", profile_id=None)
    store, _ = _make_store(tmp_path, check_runs=[exported, local])

    report = compare_checks(store, "proj-1")
    comp = report["comparisons"][0]
    assert comp["verdict"] == "missing_local"
    assert "no matching local run" in comp["fields"]["head"]["reason"]
    assert "boolean" in comp["fields"]["returncode"]["reason"]
    assert report["summary"]["unmatched_local"] == 1


def test_provenance_and_validation_refusals(tmp_path: Path) -> None:
    w1 = tmp_path / "w1"
    w2 = tmp_path / "w2"
    exp_1 = _make_run("exp-1", origin="portable_import", worktree=str(w1))
    exp_2 = _make_run("exp-2", origin="portable_import", worktree=str(w2))
    loc_1 = _make_run("loc-1", origin="local_runner", worktree=str(w1))
    loc_2 = _make_run("loc-2", origin="local_runner", worktree=str(w2))
    bogus = _make_run("bogus", origin="forged", worktree=str(w1))
    store, _ = _make_store(tmp_path, roots=[w1, w2], check_runs=[exp_1, exp_2, loc_1, loc_2, bogus])

    for bad_limit in (0, -5, 201, True, False, "10"):
        with pytest.raises(ValueError, match="limit"):
            compare_checks(store, "proj-1", limit=bad_limit)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Unknown project"):
        compare_checks(store, "does-not-exist")

    with pytest.raises(ValueError, match="snapshot mode"):
        compare_checks(store, "proj-1", expected_snapshot_id="abc")

    with pytest.raises(ValueError, match="Exported check run not found in project"):
        compare_checks(store, "proj-1", exported_run_id="missing")

    with pytest.raises(ValueError, match="origin 'portable_import'"):
        compare_checks(store, "proj-1", exported_run_id="loc-1")

    with pytest.raises(ValueError, match="origin 'portable_import'"):
        compare_checks(store, "proj-1", exported_run_id="bogus")

    with pytest.raises(ValueError, match="outside the selected worktree scope"):
        compare_checks(store, "proj-1", worktree=w1, exported_run_id="exp-2")

    with pytest.raises(ValueError, match="Local check run not found in project"):
        compare_checks(store, "proj-1", local_run_id="missing")

    with pytest.raises(ValueError, match="origin 'local_runner'"):
        compare_checks(store, "proj-1", exported_run_id="exp-1", local_run_id="exp-2")

    with pytest.raises(ValueError, match="origin 'local_runner'"):
        compare_checks(store, "proj-1", local_run_id="bogus")

    with pytest.raises(ValueError, match="outside the selected worktree scope"):
        compare_checks(store, "proj-1", worktree=w1, local_run_id="loc-2")

    # Unknown origin is silently excluded from both auto-comparison pools.
    res = compare_checks(store, "proj-1", worktree=w1)
    assert [c["exported"]["run_id"] for c in res["comparisons"]] == ["exp-1"]
    assert res["comparisons"][0]["local"]["run_id"] == "loc-1"
    assert res["worktree"] == str(w1)


def test_run_matches_worktree_and_binding_precedence(tmp_path: Path) -> None:
    w1 = tmp_path / "w1"
    w2 = tmp_path / "w2"
    w1.mkdir()
    w2.mkdir()

    # scope=None always matches.
    assert run_matches_worktree({"origin": "portable_import"}, None, ()) is True

    # Non-imported requires matching worktree string.
    assert run_matches_worktree({"origin": "local_runner", "worktree": str(w1)}, w1, ()) is True
    assert run_matches_worktree({"origin": "local_runner", "worktree": str(w2)}, w1, ()) is False
    assert run_matches_worktree({"origin": "local_runner", "worktree": None}, w1, ()) is False
    assert run_matches_worktree({"origin": "local_runner", "worktree": ""}, w1, ()) is False

    # Critical precedence: foreign origin_root colliding with w1 but bound to w2 MUST match w2, NOT w1!
    colliding = {
        "origin": "portable_import",
        "worktree": str(w1),
        "portable_provenance": {"origin_root": str(w1), "snapshot_id": "s1", "original_origin": "local_runner"},
    }
    bindings_win_or_posix = [(PureWindowsPath(str(w1)) if w1.drive else PurePosixPath(str(w1)), w2)]
    assert run_matches_worktree(colliding, w2, bindings_win_or_posix) is True
    assert run_matches_worktree(colliding, w1, bindings_win_or_posix) is False

    # Foreign POSIX origin_root mapped via binding works on every OS (including Windows).
    foreign_posix = {
        "origin": "portable_import",
        "worktree": "/builder/trail-notes",
        "portable_provenance": {"origin_root": "/builder/trail-notes"},
    }
    posix_bindings = [(PurePosixPath("/builder/trail-notes"), w2)]
    assert run_matches_worktree(foreign_posix, w2, posix_bindings) is True
    assert run_matches_worktree(foreign_posix, w1, posix_bindings) is False

    # When no binding matches, falls back to absolute run["worktree"].
    unbound_abs = {"origin": "portable_import", "worktree": str(w1)}
    assert run_matches_worktree(unbound_abs, w1, ()) is True
    assert run_matches_worktree(unbound_abs, w2, ()) is False

    # Relative, empty, missing, or NUL worktree never matches unbound.
    for bad_wt in (None, "", "relative/path", f"{w1}\x00evil"):
        assert run_matches_worktree({"origin": "portable_import", "worktree": bad_wt}, w1, ()) is False

    # End-to-end binding lookup inside compare_checks.
    exp_run = _make_run(
        "exp-bound",
        origin="portable_import",
        worktree=str(w1),
        portable_provenance={"origin_root": str(w1), "snapshot_id": "s1", "original_origin": "local_runner"},
    )
    store, _ = _make_store(
        tmp_path,
        roots=[w1, w2],
        check_runs=[exp_run],
        bindings=[{"project_id": "proj-1", "origin_root": str(w1), "local_root": str(w2)}],
    )
    assert compare_checks(store, "proj-1", worktree=w1)["total_exported"] == 0
    assert compare_checks(store, "proj-1", worktree=w2)["total_exported"] == 1


def test_limit_truncation_sorting_and_filters(tmp_path: Path) -> None:
    runs = [
        _make_run("exp-b", origin="portable_import", ended_at="2026-12-01T10:00:00+00:00", task_id="t1", profile_id="unit"),
        _make_run("exp-a", origin="portable_import", ended_at="2026-12-01T10:00:00+00:00", task_id="t1", profile_id="unit"),
        _make_run("exp-c", origin="portable_import", ended_at="2026-12-02T10:00:00+00:00", task_id="t1", profile_id="unit"),
        _make_run("exp-other-task", origin="portable_import", task_id="t2", profile_id="unit"),
        _make_run("exp-other-prof", origin="portable_import", task_id="t1", profile_id="lint"),
        _make_run("loc-other-task", origin="local_runner", task_id="t2", profile_id="unit"),
        _make_run("loc-other-prof", origin="local_runner", task_id="t1", profile_id="lint"),
    ]
    store, _ = _make_store(tmp_path, check_runs=runs)

    report = compare_checks(store, "proj-1", task_id="t1", profile_id="unit", limit=2)
    assert report["total_exported"] == 3
    assert report["truncated"] is True
    assert report["limit"] == 2
    assert [c["exported"]["run_id"] for c in report["comparisons"]] == ["exp-c", "exp-a"]
    assert report["summary"]["unmatched_local"] == 0
    assert "truncated: showing 2 of 3 exported runs (limit=2)" in render_check_comparison(report)

    empty = compare_checks(store, "proj-1", profile_id="none")
    assert empty["comparisons"] == []
    assert "No exported check runs to compare." in render_check_comparison(empty)


def test_source_digest_batching_chunks_of_500_without_content_column(tmp_path: Path) -> None:
    total = 1201
    ids = [f"src-{i:04d}" for i in range(total)]
    sources = [{"id": sid, "project_id": "proj-1", "sha256": f"sha-{sid}", "content": "SECRET"} for sid in ids]
    store, _ = _make_store(tmp_path, sources=sources)

    # Empty list issues zero queries.
    assert _load_store_source_digests(store, "proj-1", []) == {}
    assert store.calls == []

    # Duplicates collapse and query strictly in chunks of 500 without fetching content.
    digests = _load_store_source_digests(store, "proj-1", [*ids, "src-0000", "src-0001"])
    assert len(digests) == total
    assert SOURCE_BATCH_SIZE == 500
    chunk_sizes = []
    for call in store.calls:
        assert call["collection"] == "sources"
        assert call["columns"] == ("id", "sha256", "metadata")
        in_cond = next(c for c in call["where"] if isinstance(c, FieldCondition) and c.op == "in")
        chunk_sizes.append(len(in_cond.value))
    assert chunk_sizes == [500, 500, 201]

    # Malformed source_ids in a run produces None digests safely.
    run_bad_sids = _make_run("exp-bad", origin="portable_import", source_ids=["not-a-dict"])
    store2, _ = _make_store(tmp_path, check_runs=[run_bad_sids])
    res = compare_checks(store2, "proj-1")
    assert res["comparisons"][0]["exported"]["output_sha256"] == {"stdout": None, "stderr": None}


def test_snapshot_mode_against_real_sample_project_without_hardcoded_profile_hash(tmp_path: Path) -> None:
    _, _, manifest, payload = _load_snapshot(SAMPLE_SNAPSHOT)
    snap_id = manifest["snapshot_id"]
    snap_proj_id = manifest["project"]["id"]
    sample_run = payload["check_runs"][0]
    assert sample_run["origin"] == "local_runner"

    # Cross-project local store (different project_id, no local runs): offline snapshot load works,
    # builder's origin: "local_runner" is strictly demoted to source_kind: "portable_snapshot",
    # and snapshot runs are NOT filtered out by reviewer's local worktree scope.
    w1 = tmp_path / "reviewer-wt"
    store_cross, _ = _make_store(tmp_path, project_id="reviewer-proj", name="reviewer", roots=[w1])
    report_missing = compare_checks(store_cross, "reviewer-proj", worktree=w1, snapshot=str(SAMPLE_SNAPSHOT))
    assert report_missing["mode"] == "snapshot"
    assert report_missing["snapshot"]["snapshot_id"] == snap_id
    assert report_missing["snapshot"]["project"]["id"] == snap_proj_id
    assert report_missing["total_exported"] == len(payload["check_runs"])
    comp = report_missing["comparisons"][0]
    assert comp["verdict"] == "missing_local"
    assert comp["exported"]["source_kind"] == "portable_snapshot"
    assert comp["exported"]["claimed_origin"] == "local_runner"
    assert comp["exported"]["snapshot_id"] == snap_id
    assert comp["exported"]["portable_provenance"] is None
    assert comp["exported"]["output_sha256"]["stdout"] is not None
    assert comp["exported"]["output_sha256"]["stderr"] is not None
    # Raw output from sample snapshot is never emitted.
    assert "Ran 2 tests" not in json.dumps(report_missing)

    # Independent local rerun matching the sample run's live fields -> reproduced.
    matching_local = _make_run(
        "loc-repro",
        project_id="reviewer-proj",
        origin="local_runner",
        profile_id=sample_run["profile_id"],
        profile_hash=sample_run["profile_hash"],
        task_id="local-task-99",
        task_definition_hash=sample_run["task_definition_hash"],
        worktree=str(w1),
        code_before=sample_run["code_before"],
        code_after=sample_run["code_after"],
        returncode=sample_run["returncode"],
        passed=sample_run["passed"],
        outcome=sample_run["outcome"],
    )
    store_repro, _ = _make_store(
        tmp_path, project_id="reviewer-proj", name="reviewer", roots=[w1], check_runs=[matching_local]
    )
    repro = compare_checks(
        store_repro,
        "reviewer-proj",
        worktree=w1,
        task_id="local-task-99",
        snapshot=SAMPLE_SNAPSHOT,
        expected_snapshot_id=snap_id,
        expected_snapshot_project_id=snap_proj_id,
    )
    assert repro["comparisons"][0]["verdict"] == "reproduced"
    assert repro["comparisons"][0]["both_passed"] is True
    assert repro["comparisons"][0]["exported"]["source_kind"] == "portable_snapshot"
    assert repro["comparisons"][0]["local"]["source_kind"] == "local_runner"

    # Explicit exported_run_id & profile_id filter & snapshot-matching task_id in cross-project mode.
    by_id = compare_checks(store_repro, "reviewer-proj", snapshot=SAMPLE_SNAPSHOT, exported_run_id=sample_run["id"])
    assert by_id["total_exported"] == 1
    by_prof = compare_checks(store_repro, "reviewer-proj", snapshot=SAMPLE_SNAPSHOT, profile_id="nonexistent")
    assert by_prof["total_exported"] == 0
    if sample_run.get("task_id"):
        by_snap_task = compare_checks(
            store_repro, "reviewer-proj", snapshot=SAMPLE_SNAPSHOT, task_id=sample_run["task_id"]
        )
        assert by_snap_task["total_exported"] >= 1

    # Same-project snapshot strictly filters by task_id even when absent.
    store_same, _ = _make_store(tmp_path, project_id=snap_proj_id, name="trail-notes", roots=[w1])
    same_filtered = compare_checks(
        store_same, snap_proj_id, snapshot=SAMPLE_SNAPSHOT, task_id="absent-task"
    )
    assert same_filtered["total_exported"] == 0

    # TOCTOU snapshot_id, project_id pin, and missing exported_run_id refusals.
    with pytest.raises(ValueError, match="Memory package changed while it was being authorized"):
        compare_checks(store_same, snap_proj_id, snapshot=SAMPLE_SNAPSHOT, expected_snapshot_id="wrong")
    with pytest.raises(ValueError, match="Snapshot does not belong to this project"):
        compare_checks(store_cross, "reviewer-proj", snapshot=SAMPLE_SNAPSHOT, expected_snapshot_project_id="reviewer-proj")
    with pytest.raises(ValueError, match="Exported check run not found in snapshot"):
        compare_checks(store_same, snap_proj_id, snapshot=SAMPLE_SNAPSHOT, exported_run_id="nope")

    # Tampered snapshot copy is rejected by _load_snapshot.
    tampered = tmp_path / "tampered-snap"
    shutil.copytree(SAMPLE_SNAPSHOT, tampered)
    manifest_file = tampered / "manifest.json"
    tampered_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    tampered_manifest["origin_root"] = "/tampered/root"
    manifest_file.write_text(json.dumps(tampered_manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        compare_checks(store_same, snap_proj_id, snapshot=tampered)

    # Rendered snapshot header includes snapshot info.
    text = render_check_comparison(repro)
    assert f"snapshot:  {snap_id}" in text
    assert f"worktree:  {w1}" in text
    assert "source:    " in text


def test_snapshot_mode_does_not_boost_same_task_across_different_projects(tmp_path: Path) -> None:
    _, _, _, payload = _load_snapshot(SAMPLE_SNAPSHOT)
    sample_run = payload["check_runs"][0]
    w1 = tmp_path / "w1"
    older_same_task = _make_run(
        "loc-old",
        project_id="other-proj",
        profile_id=sample_run["profile_id"],
        task_id=sample_run.get("task_id"),
        task_definition_hash=sample_run["task_definition_hash"],
        worktree=str(w1),
        ended_at="2026-12-01T09:00:00+00:00",
    )
    newer_diff_task = _make_run(
        "loc-new",
        project_id="other-proj",
        profile_id=sample_run["profile_id"],
        task_id="different-local-task",
        task_definition_hash=sample_run["task_definition_hash"],
        worktree=str(w1),
        ended_at="2026-12-01T12:00:00+00:00",
    )
    store, _ = _make_store(
        tmp_path, project_id="other-proj", roots=[w1], check_runs=[older_same_task, newer_diff_task]
    )
    report = compare_checks(store, "other-proj", snapshot=SAMPLE_SNAPSHOT)
    assert report["comparisons"][0]["local"]["run_id"] == "loc-new"


def test_render_sanitizes_ansi_bidi_and_newlines() -> None:
    evil = "unit\x1b[31mRED\x1b[0m\u202eFORGED\n[REPRODUCED]"
    report = {
        "mode": "snapshot",
        "project": {"id": "p\x1b[2J", "name": "n\u2028m"},
        "worktree": "/tmp/a\rb",
        "snapshot": {
            "snapshot_id": "s\x07id",
            "origin_root": "/evil\x1b[32m/root",
            "project": {"id": "sp", "name": "sn"},
        },
        "attestation_note": ATTESTATION_NOTE,
        "summary": {"compared": 1, "reproduced": 0, "reproduced_both_passed": 0, "mismatch": 1, "unknown": 0, "missing_local": 0, "unmatched_local": 0},
        "comparisons": [
            {
                "profile_id": evil,
                "verdict": "mismatch",
                "both_passed": False,
                "diagnostic": "bad\x1b[1m\nfake line",
                "exported": {
                    "source_kind": "portable_snapshot",
                    "claimed_origin": "local_runner\x1b[0m",
                    "run_id": "r1\x1b[33m",
                    "output_sha256": {"stdout": "aa\x1b[31m", "stderr": None},
                },
                "local": {
                    "source_kind": "local_runner",
                    "run_id": "l1",
                    "output_sha256": {"stdout": None, "stderr": None},
                },
                "fields": {
                    "head": {"exported": "a\x1b[31m", "local": "b", "match": False, "reason": "mismatch"},
                    "manifest_hash": {"exported": "1", "local": "1", "match": True, "reason": "match"},
                    "profile_hash": {"exported": "p", "local": "p", "match": True, "reason": "match"},
                    "returncode": {"exported": 0, "local": 0, "match": True, "reason": "match"},
                },
            }
        ],
    }
    text = render_check_comparison(report)
    assert "\x1b" not in text
    assert "\u202e" not in text
    assert "\u2028" not in text
    assert "\r" not in text
    assert "\x07" not in text
    assert "\\x1b[31m" in text
    assert "\\u202e" in text
    assert not any(line.startswith("[REPRODUCED]") for line in text.splitlines())
    assert not any(line.startswith("fake line") for line in text.splitlines())
