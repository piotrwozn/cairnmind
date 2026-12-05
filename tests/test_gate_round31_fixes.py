"""Release-gate Round 31 regression tests (#777-#783)."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.config import Settings
from cairnmind.memory import verification
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.impact import build_impact
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.scan import scan_diff
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import index_project
from cairnmind.service import create_app
from cairnmind.storage.storage_query import col, db_find
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


def _sqlite_store(tmp_path: Path, name: str = "db", *, token: str | None = None) -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token=token)
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def test_sqlite_find_distinct_merges_explicit_null_and_omitted_field(tmp_path: Path) -> None:
    """#777: SQLite SELECT DISTINCT merges explicit JSON null and omitted fields."""
    store = _sqlite_store(tmp_path)
    try:
        repo = tmp_path / "repo"
        repo.mkdir()
        pid = store.add_project("r31-distinct", repo)["id"]
        store.snapshot(pid, "tr://1", "a", "transcript", {"root": "r1", "worktree": None})
        store.snapshot(pid, "tr://2", "b", "transcript", {"root": "r1"})
        store.snapshot(pid, "tr://3", "c", "transcript", {"root": "r1", "worktree": "w1"})

        rows = db_find(
            store,
            "sources",
            {"project_id": pid},
            columns=[col("metadata.worktree", "worktree")],
            distinct=True,
        )
        assert len(rows) == 2
        assert {r["worktree"] for r in rows} == {None, "w1"}

        paired = db_find(
            store,
            "sources",
            {"project_id": pid},
            columns=[col("metadata.root", "root"), col("metadata.worktree", "worktree")],
            distinct=True,
            limit=2,
        )
        assert len(paired) == 2
        assert {(r["root"], r["worktree"]) for r in paired} == {("r1", None), ("r1", "w1")}
    finally:
        store.close()


def test_scan_diff_impact_and_extract_isolate_relates_to_across_worktrees(tmp_path: Path) -> None:
    """#778: scan_diff section 2, build_impact, and _link_candidates isolate worktrees."""
    wt2 = tmp_path / "wt2"
    wt1 = tmp_path / "wt1"
    app_v1 = "def compute():\n    return 1\n"
    adr_v1 = "---\ntitle: Compute ADR\n---\nCalls `compute()` safely.\n"
    _init_git_repo(wt2, {"app.py": app_v1, "docs/adr/0001.md": adr_v1})
    _git(wt2, "worktree", "add", "-q", "-b", "wt1-r31", str(wt1))

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r31-relates", wt1)["id"]
        store.add_project_root(pid, wt2)
        index_project(store, pid)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)

        sym_wt1 = next(
            n
            for n in db_find(store, "nodes", {"project_id": pid, "kind": "symbol", "label": "compute"})
            if n.get("metadata", {}).get("path") == str(c_wt1 / "app.py")
        )
        s_wt2_code = store.snapshot(
            pid,
            str(c_wt2 / "app.py"),
            app_v1,
            "code",
            {"root": str(c_wt2), "relative_path": "app.py", "path": str(c_wt2 / "app.py")},
        )
        s_wt2_tr = store.snapshot(
            pid,
            "transcript://wt2-s1",
            "discussed compute()",
            "transcript",
            {"worktree": str(c_wt2)},
        )
        s_wt1_doc = store.snapshot(
            pid,
            str(c_wt1 / "docs/adr/0001.md"),
            adr_v1,
            "document",
            {"root": str(c_wt1), "relative_path": "docs/adr/0001.md", "path": str(c_wt1 / "docs/adr/0001.md")},
        )
        s_unscoped = store.snapshot(pid, "notes://shared-wt1", "note on compute()", "manual")

        rec_wt2_anch = store.remember(
            pid,
            {"kind": "fact", "key": "wt2-anch", "content": "wt2 anchored", "metadata": {"evidence": "compute()"}},
            [s_wt2_code["id"]],
        )
        assert "symbol_anchor" in rec_wt2_anch["metadata"]
        rec_wt2_tr = store.remember(
            pid,
            {"kind": "fact", "key": "wt2-tr", "content": "wt2 transcript", "metadata": {"evidence": "compute()"}},
            [s_wt2_tr["id"]],
        )
        rec_wt1_adr = store.remember(
            pid,
            {"kind": "decision", "key": "wt1-adr", "content": "wt1 adr", "metadata": {"evidence": "compute()"}},
            [s_wt1_doc["id"]],
        )
        rec_unscoped = store.remember(
            pid,
            {"kind": "fact", "key": "wt1-note", "content": "unscoped note", "metadata": {"evidence": "compute()"}},
            [s_unscoped["id"]],
        )

        # Simulate cross-worktree relates_to edges pointing to wt1 symbol node.
        for rec, esid in (
            (rec_wt2_anch, s_wt2_code["id"]),
            (rec_wt2_tr, s_wt2_tr["id"]),
            (rec_wt1_adr, s_wt1_doc["id"]),
            (rec_unscoped, s_unscoped["id"]),
        ):
            store.upsert_edge({
                "id": f"rel:{uuid4()}",
                "project_id": pid,
                "from_id": f"record:{rec['id']}",
                "to_id": sym_wt1["id"],
                "kind": "relates_to",
                "source_id": esid,
                "status": "proposed",
                "is_current": True,
            })

        # Verify KnowledgeAgent._link_candidates filters to the source's own worktree.
        agent = object.__new__(KnowledgeAgent)
        agent.store = store
        src_root = agent._source_root_for_link(pid, s_wt2_code)
        assert src_root == c_wt2
        cands = agent._link_candidates(pid, "compute()", source_root=src_root)
        assert cands and sym_wt1["id"] not in {c["id"] for c in cands}

        # Modify wt1/app.py only -> wt1 adr and unscoped note trigger; wt2 records do not leak.
        (wt1 / "app.py").write_text("def compute():\n    return 2\n", encoding="utf-8", newline="\n")
        scan_res = scan_diff(store, pid, "HEAD", worktree=wt1)
        assert scan_res["exit_code"] == 1
        scan_ids = {r["id"] for r in scan_res["records"]}
        assert rec_wt1_adr["id"] in scan_ids
        assert rec_unscoped["id"] in scan_ids
        assert rec_wt2_anch["id"] not in scan_ids
        assert rec_wt2_tr["id"] not in scan_ids

        imp_res = build_impact(store, pid, "HEAD", worktree=wt1)
        imp_ids = {r["id"] for r in imp_res["records"]}
        assert rec_wt1_adr["id"] in imp_ids
        assert rec_unscoped["id"] in imp_ids
        assert rec_wt2_anch["id"] not in imp_ids
        assert rec_wt2_tr["id"] not in imp_ids
    finally:
        store.close()


def test_hosted_session_held_classes_enforced_on_ask_context_and_brief(tmp_path: Path) -> None:
    """#779: POST /ask, GET /context, and GET /brief enforce session held_classes."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "PUBLIC_VAL = 1\n"})
    store = _sqlite_store(tmp_path, token="test-token")
    try:
        pid = store.add_project("r31-held", repo)["id"]
        c_repo = canonical_disk_path(repo)
        index_project(store, pid)

        code_src = store.snapshot(
            pid,
            str(c_repo / "app.py"),
            "PUBLIC_VAL = 1\n",
            "code",
            {"root": str(c_repo), "relative_path": "app.py", "path": str(c_repo / "app.py")},
        )
        conv_src = store.snapshot(
            pid,
            "transcript://secret-chat",
            "TOP_SECRET_CHAT_TOKEN = 987654",
            "transcript",
        )
        store.remember(
            pid,
            {"kind": "decision", "key": "pub-dec", "content": "PUBLIC_DECISION_OK"},
            [code_src["id"]],
        )
        store.remember(
            pid,
            {"kind": "decision", "key": "sec-dec", "content": "SECRET_DECISION_LEAK"},
            [conv_src["id"]],
        )
        with store.write_origin({
            "origin_client": "external",
            "origin_session_id": "ext-r31",
            "origin_evidence": "degraded",
            "origin_history": "unarchived",
        }):
            PlanManager(store).save(
                pid,
                {"title": "SECRET_PLAN_TITLE", "goal": "Secret plan goal"},
                [{"key": "step-1", "content": "Secret plan step"}],
                "idem-r31-held",
                worktree=str(repo),
                activate=True,
            )

        sm = SessionManager(store, store.settings)
        hosted_sid = sm.prepare(
            pid, client="api", worktree=str(repo), held_classes=["conversation", "third_party"]
        )["session_id"]
        codex_sid = sm.prepare(pid, client="codex", worktree=str(repo))["session_id"]

        app = create_app(store.settings, store=store, start_worker=False)
        headers = {"Authorization": "Bearer test-token"}
        with TestClient(app) as client:
            ask_held = client.post(
                "/ask",
                json={"project": pid, "worktree": str(repo), "session_id": hosted_sid, "question": "TOP_SECRET_CHAT_TOKEN"},
                headers=headers,
            ).json()
            assert "TOP_SECRET_CHAT_TOKEN" not in repr(ask_held)
            assert (ask_held.get("diagnostics") or {}).get("held_back")

            ctx_held = client.get(
                "/context",
                params={"project": pid, "worktree": str(repo), "session_id": hosted_sid},
                headers=headers,
            ).json()
            assert "SECRET_DECISION_LEAK" not in repr(ctx_held)
            assert "SECRET_PLAN_TITLE" not in repr(ctx_held)
            assert "PUBLIC_DECISION_OK" in repr(ctx_held)
            assert ctx_held.get("held_back")

            brief_held = client.get(
                "/brief",
                params={"project": pid, "worktree": str(repo), "session_id": hosted_sid},
                headers=headers,
            ).json()
            assert "SECRET_DECISION_LEAK" not in brief_held["text"]
            assert "SECRET_PLAN_TITLE" not in brief_held["text"]
            assert brief_held.get("held_back")

            # External CLI session remains ungated per docs/EXTERNAL_CLIENTS.md.
            ctx_codex = client.get(
                "/context",
                params={"project": pid, "worktree": str(repo), "session_id": codex_sid},
                headers=headers,
            ).json()
            assert "SECRET_DECISION_LEAK" in repr(ctx_codex)
    finally:
        store.close()


def test_ui_roots_for_target_fails_closed_for_unregistered_preferred_root(tmp_path: Path) -> None:
    """#780: UI claim inspection and file_context never fall back to local root on foreign preferred_root."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "LOCAL_SECRET_LINE = 12345\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r31-ui-root", repo)["id"]
        src_foreign = store.snapshot(
            pid,
            "app.py",
            "LOCAL_SECRET_LINE = 12345\n",
            "code",
            {"root": "/unregistered/foreign_repo", "worktree": "/unregistered/foreign_repo", "relative_path": "app.py"},
        )
        rec = store.remember(
            pid,
            {"kind": "fact", "key": "foreign-claim", "content": "foreign claim", "metadata": {"evidence": "LOCAL_SECRET_LINE = 12345"}},
            [src_foreign["id"]],
        )
        adapter = LiveUiAdapter(store, store.settings, UiEventBus())
        snap = adapter.snapshot(pid)
        claim = next(c for c in snap["claims"] if c["id"] == rec["id"])
        assert claim["provenance_status"] == "UNVERIFIED"
        assert not claim["current_disk_sha256"]

        with pytest.raises(HTTPException) as exc_info:
            adapter.file_context("app.py", 1, 5, project_arg=pid, claim_id=rec["id"])
        assert exc_info.value.status_code == 404

        # Unscoped file_context without claim_id still resolves registered local root.
        ok = adapter.file_context("app.py", 1, 5, project_arg=pid)
        assert "LOCAL_SECRET_LINE = 12345" in "\n".join(line["text"] for line in ok["lines"])
    finally:
        store.close()


def test_live_adapter_snapshot_scopes_task_checks_to_task_worktree(tmp_path: Path) -> None:
    """#781: LiveUiAdapter.snapshot scopes task checks and verification_status to task worktree."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    checks_cfg = '[checks.unit]\nargv = ["python3", "-c", "import sys; sys.exit(0)"]\n'
    _init_git_repo(wt1, {"app.py": "X = 1\n", ".cairnmind/checks.toml": checks_cfg})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-r31", str(wt2))

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r31-checks", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        s1 = store.snapshot(pid, str(c_wt1 / "app.py"), "X = 1\n", "code", {"root": str(c_wt1), "relative_path": "app.py", "path": str(c_wt1 / "app.py")})
        task_wt1 = store.remember(
            pid,
            {
                "kind": "task",
                "key": "t-wt1",
                "content": "Task on wt1",
                "metadata": {"worktree": str(c_wt1), "root": str(c_wt1), "state": "in_progress", "required_profiles": ["unit"]},
            },
            [s1["id"]],
        )

        # Direct run_check on wt2 is refused for a wt1-scoped task; a wt2 check run row must leave wt1 task MISSING.
        with pytest.raises(ValueError, match="Check task must be an active task in the project"):
            verification.run_check(store, store.settings, pid, "unit", task_wt1["id"], worktree=str(wt2))

        probe_wt2 = store.remember(
            pid,
            {
                "kind": "task",
                "key": "t-probe-wt2",
                "content": "Unscoped probe",
                "metadata": {"state": "in_progress", "required_profiles": ["unit"]},
            },
            [s1["id"]],
        )
        chk_wt2 = verification.run_check(store, store.settings, pid, "unit", probe_wt2["id"], worktree=str(wt2))
        assert chk_wt2["passed"] is True
        verification._insert_run(
            store,
            {
                **chk_wt2,
                "id": str(uuid4()),
                "task_id": task_wt1["id"],
                "task_definition_hash": verification.task_definition_hash(task_wt1),
            },
        )

        adapter = LiveUiAdapter(store, store.settings, UiEventBus())
        snap1 = adapter.snapshot(pid)
        tview1 = next(t for t in snap1["tasks"] if t["id"] == task_wt1["id"])
        assert tview1["test_gate"]["status"] == "MISSING"

        # Now run passing check on wt1 -> PASS.
        chk_wt1 = verification.run_check(store, store.settings, pid, "unit", task_wt1["id"], worktree=str(wt1))
        assert chk_wt1["passed"] is True
        snap2 = adapter.snapshot(pid)
        tview2 = next(t for t in snap2["tasks"] if t["id"] == task_wt1["id"])
        assert tview2["test_gate"]["status"] == "PASS"
        assert tview2["test_gate"]["run_id"] == chk_wt1["id"]
    finally:
        store.close()


def test_index_project_deactivates_symlink_replaced_local_files(tmp_path: Path) -> None:
    """#782: index_project deactivates indexed local files replaced by symlinks."""
    repo = tmp_path / "repo"
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 99\n", encoding="utf-8", newline="\n")
    _init_git_repo(repo, {
        "live.py": "def f1():\n    return 1\n",
        "broken.py": "def f2():\n    return 2\n",
        "sub/child.py": "def f3():\n    return 3\n",
        "same_a.py": "SAME = 1\n",
        "same_b.py": "SAME = 1\n",
    })
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r31-symlink", repo)["id"]
        index_project(store, pid)
        c_repo = canonical_disk_path(repo)

        tracked: dict[str, tuple[dict, dict]] = {}
        for name, ev in (
            ("live.py", "return 1"),
            ("broken.py", "return 2"),
            ("sub/child.py", "return 3"),
            ("same_a.py", "SAME = 1"),
        ):
            src = next(
                s
                for s in db_find(store, "sources", {"project_id": pid, "is_current": True})
                if s["uri"] == str(c_repo / name)
            )
            rec = store.remember(pid, {"kind": "fact", "key": f"k-{name}", "content": f"fact {name}", "metadata": {"evidence": ev}}, [src["id"]])
            tracked[name] = (src, rec)

        (repo / "live.py").unlink()
        (repo / "live.py").symlink_to(outside)
        (repo / "broken.py").unlink()
        (repo / "broken.py").symlink_to(tmp_path / "missing_outside" / "none.py")
        (repo / "sub" / "child.py").unlink()
        (repo / "sub").rmdir()
        (repo / "sub").symlink_to(tmp_path)
        (repo / "same_a.py").unlink()
        (repo / "same_a.py").symlink_to(repo / "same_b.py")

        res = index_project(store, pid)
        assert res["deleted"] == 4

        recs = [
            row
            for _, r in tracked.values()
            if (row := store.client.find_one("records", {"id": r["id"]}, required=True)) is not None
        ]
        ev = evidence_states(store, pid, recs)
        for name, (src, rec) in tracked.items():
            assert store.get_source(src["id"])["is_current"] is False, name
            if name == "same_a.py":
                assert not any(
                    n.get("kind") in ("file", "symbol") and "same_a.py" in str(n)
                    for n in db_find(store, "nodes", {"project_id": pid, "is_current": True})
                )
            else:
                assert ev[rec["id"]]["evidence_state"] == "orphaned", name
    finally:
        store.close()


def test_evidence_states_blocks_rel_fallback_for_nonlocal_file_and_scheme_uris(tmp_path: Path) -> None:
    """#783: non-local file:// URIs with relative_path do not fall back to local root in evidence_states."""
    repo = tmp_path / "repo"
    app_v1 = "def check(x):\n    return x\n"
    _init_git_repo(repo, {"app.py": app_v1})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r31-unc", repo)["id"]
        index_project(store, pid)
        c_repo = canonical_disk_path(repo)
        local_src = next(
            s
            for s in db_find(store, "sources", {"project_id": pid, "is_current": True})
            if s["uri"] == str(c_repo / "app.py")
        )
        base_anchor = store.remember(
            pid,
            {"kind": "fact", "key": "base", "content": "base check", "metadata": {"evidence": "return x"}},
            [local_src["id"]],
        )["metadata"]["symbol_anchor"]

        sha = hashlib.sha256(app_v1.encode()).hexdigest()
        s_unc_rel = store.snapshot(pid, "file://foreign-host/share/app.py", app_v1, "code", {"relative_path": "app.py"})
        s_unc_ev = store.snapshot(pid, "file://foreign-host/share/other.py", app_v1, "code", {"evidence_ref": {"file_path": "app.py", "content_sha256": sha}})
        s_two_noncur = store.snapshot(pid, "file://b.py", app_v1, "code", {})
        with store.transaction() as tx:
            for sid in (s_unc_rel["id"], s_unc_ev["id"], s_two_noncur["id"]):
                store.backend.update_where(tx, "sources", set_fields={"is_current": False}, where={"id": sid})

        s_note_old = store.snapshot(pid, "note://design", "v1 note", "document")
        s_two_cur = store.snapshot(pid, "file://a.py", app_v1, "code", {})

        with store.transaction() as tx:
            r_unc_rel = store._remember(tx, pid, {"kind": "fact", "key": "u1", "content": "u1", "metadata": {"evidence": "return x"}}, [s_unc_rel["id"]], symbol_anchor=dict(base_anchor))
            r_unc_ev = store._remember(tx, pid, {"kind": "fact", "key": "u2", "content": "u2", "metadata": {"evidence": "return x"}}, [s_unc_ev["id"]], symbol_anchor=dict(base_anchor))
            r_two_noncur = store._remember(tx, pid, {"kind": "fact", "key": "u3", "content": "u3", "metadata": {"evidence": "return x"}}, [s_two_noncur["id"]], symbol_anchor=dict(base_anchor))

        r_note = store.remember(pid, {"kind": "decision", "key": "n1", "content": "follow note"}, [s_note_old["id"]])
        store.snapshot(pid, "note://design", "v2 note", "document")
        r_two_cur = store.remember(pid, {"kind": "fact", "key": "c1", "content": "two slash current"}, [s_two_cur["id"]])

        rows = [
            row
            for rid in (r_unc_rel["id"], r_unc_ev["id"], r_two_noncur["id"], r_note["id"], r_two_cur["id"])
            if (row := store.client.find_one("records", {"id": rid}, required=True)) is not None
        ]
        ev = evidence_states(store, pid, rows)
        assert ev[r_unc_rel["id"]]["evidence_state"] == "orphaned"
        assert ev[r_unc_rel["id"]]["symbol_state"] == "symbol_gone"
        assert ev[r_unc_ev["id"]]["evidence_state"] == "orphaned"
        assert ev[r_unc_ev["id"]]["symbol_state"] == "symbol_gone"
        assert ev[r_two_noncur["id"]]["evidence_state"] == "orphaned"
        assert ev[r_two_noncur["id"]]["symbol_state"] == "symbol_gone"
        assert ev[r_note["id"]]["evidence_state"] == "evidence_replaced"
        assert ev[r_two_cur["id"]]["evidence_state"] == "anchored"
    finally:
        store.close()
