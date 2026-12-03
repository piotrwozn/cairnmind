"""Release-gate Round 11 regression tests (#711-#716)."""
from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import time
import unicodedata
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pytest

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.mcp.mcp_server import ServiceClient
from cairnmind.memory import confirmation
from cairnmind.memory.code_decisions import (
    comment_decision_key,
    ingest_project_decisions,
    set_decision_source,
    trailer_decision_key,
)
from cairnmind.memory.confirmation_upgrade import mark_confirmed_before_rule
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryConflict, MemoryManager, _load_snapshot, _validate
from cairnmind.memory.memory_acts import confirm_plan
from cairnmind.memory.memory_published import PUBLICATION_SWITCH, Publisher
from cairnmind.memory.memory_published_check import check_directory
from cairnmind.memory.memory_published_import import PublishedImporter
from cairnmind.memory.memory_view import render_snapshot
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.quote_healing_apply import _plan_records_healing, apply_healing_plan
from cairnmind.memory.quote_healing_git import git_read_file, read_worktree_file
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.snapshot_privacy import resolve_snapshot_refs
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip import ingest
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest_walk import _files
from cairnmind.storage.storage_query import db_find, db_update_where
from cairnmind.store import Store
from cairnmind.terminal import person_proof
from cairnmind.terminal.inspector import Inspector


def _sqlite_store(base_dir: Path) -> Store:
    data_dir = base_dir / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings, backend="sqlite")


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Ada Nowak")
    _git(repo, "config", "user.email", "ada@example.invalid")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return _git(repo, "rev-parse", "HEAD")


@contextmanager
def _person_proof_present(monkeypatch):
    monkeypatch.setattr(person_proof, "present", lambda: True)
    yield


# ---------------------------------------------------------------------------
# #711: words_in_current_chunks fts_text alignment + 650+ word single query
# ---------------------------------------------------------------------------

def test_words_in_current_chunks_fts_text_and_large_batches(tmp_path: Path) -> None:
    store = _sqlite_store(tmp_path)
    try:
        root = tmp_path / "repo"
        root.mkdir()
        proj = store.add_project("alpha", root)
        text = "The BillingCore call hit a timeout. Set key: 30, version x.1 and b_.c plus word640."
        src = store.snapshot(proj["id"], (root / "app.py").as_uri(), text, "code",
                             {"root": str(root), "relative_path": "app.py", "path": str(root / "app.py")})
        with store.transaction() as tx:
            store.backend.insert_document(tx, "chunks", {
                "id": "c1", "project_id": proj["id"], "source_id": src["id"],
                "text": text, "line_start": 1, "line_end": 1, "is_current": True, "metadata": {},
            })

        words = ["timeout.", "key:", "x.1", "b_.c", "...", "foo\\", *[f"miss_{i}" for i in range(645)], "word640"]
        seen: list[str] = []
        real_conn = store.backend._conn

        class _Counting:
            def __init__(self, conn):
                self._c = conn

            def execute(self, sql, *args):
                seen.append(sql)
                return self._c.execute(sql, *args)

        store.backend._conn = lambda: _Counting(real_conn())  # type: ignore[method-assign]
        try:
            found = store.backend.words_in_current_chunks(proj["id"], words)
        finally:
            del store.backend._conn
        assert found == ["timeout.", "key:", "x.1", "b_.c", "word640"]
        assert len(seen) == 1
        assert store.backend.words_in_current_chunks(proj["id"], ["...", "   "]) == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #712: Unicode casefold + literal substring matching in URI & graph seeds
# ---------------------------------------------------------------------------

def test_uri_and_graph_seed_unicode_casefold_and_literal_wildcards(tmp_path: Path) -> None:
    store = _sqlite_store(tmp_path)
    try:
        root = tmp_path / "repo"
        root.mkdir()
        proj = store.add_project("unicode_proj", root)
        pid = proj["id"]
        s_strasse = store.snapshot(pid, "file:///repo/straße.py", "x = 1\n", "code", {})
        s_lodz = store.snapshot(pid, "file:///repo/Łódź_mod.py", "y = 2\n", "code", {})
        s_mod = store.snapshot(pid, "file:///repo/my_module.py", "z = 3\n", "code", {})
        store.snapshot(pid, "file:///repo/myXmodule.py", "w = 4\n", "code", {})
        nfd_uri = "file:///repo/" + unicodedata.normalize("NFD", "Café_service.py")
        store.snapshot(pid, nfd_uri, "k = 5\n", "code", {})

        assert [r["uri"] for r in store.backend.search_sources_by_uri_substring(pid, "straße")] == [s_strasse["uri"]]
        assert [r["uri"] for r in store.backend.search_sources_by_uri_substring(pid, "STRASSE")] == [s_strasse["uri"]]
        assert [r["uri"] for r in store.backend.search_sources_by_uri_substring(pid, "łódź")] == [s_lodz["uri"]]
        assert [r["uri"] for r in store.backend.search_sources_by_uri_substring(pid, "café")] == [nfd_uri]
        assert [r["uri"] for r in store.backend.search_sources_by_uri_substring(pid, "my_module.py")] == [s_mod["uri"]]
        assert store.backend.search_sources_by_uri_substring(pid, "%") == []
        assert store.backend.search_sources_by_uri_substring(pid, "straße", limit=0) == []

        nodes = [
            {"id": "n:lodz", "project_id": pid, "kind": "file", "label": "Łódź Główny", "source_id": s_lodz["id"], "is_current": True, "metadata": {}},
            {"id": "n:strasse", "project_id": pid, "kind": "file", "label": "straße.py", "source_id": s_strasse["id"], "is_current": True, "metadata": {}},
            {"id": "n:wild", "project_id": pid, "kind": "file", "label": "myXfunc", "source_id": s_mod["id"], "is_current": True, "metadata": {}},
        ]
        with store.transaction() as tx:
            for node in nodes:
                store.upsert_node(node, tx)
        eligible = [n["id"] for n in nodes]
        assert [r["id"] for r in store.backend.search_graph_seeds(pid, "", [], ["łódź"], eligible)] == ["n:lodz"]
        assert [r["id"] for r in store.backend.search_graph_seeds(pid, "", [], ["STRASSE"], eligible)] == ["n:strasse"]
        assert store.backend.search_graph_seeds(pid, "", [], ["my_func", "%"], eligible) == []
        # Exceeds SQLite's MAX_EXPR_DEPTH=1000 without error.
        huge_words = [f"missword{i}" for i in range(1200)] + ["łódź"]
        assert [r["id"] for r in store.backend.search_graph_seeds(pid, "", [], huge_words, eligible)] == ["n:lodz"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #713: Bounded vertex-deduplicated BFS and delimiter-safe IDs
# ---------------------------------------------------------------------------

def test_traverse_graph_bfs_scales_on_dense_clique_and_allows_pipe_ids(tmp_path: Path) -> None:
    store = _sqlite_store(tmp_path)
    try:
        root = tmp_path / "repo"
        root.mkdir()
        proj = store.add_project("bfs_proj", root)
        pid = proj["id"]

        # Dense K_25 clique: simple-path enumeration explodes; vertex BFS finishes immediately.
        clique_nodes = [f"k:{i:02d}" for i in range(25)]
        clique_edges: list[str] = []
        with store.transaction() as tx:
            for nid in clique_nodes:
                store.upsert_node({"id": nid, "project_id": pid, "kind": "file", "label": nid,
                                   "source_id": None, "is_current": True, "metadata": {}}, tx)
            for i in range(len(clique_nodes)):
                for j in range(i + 1, len(clique_nodes)):
                    eid = f"e:{i}:{j}"
                    clique_edges.append(eid)
                    store.upsert_edge({"id": eid, "project_id": pid, "from_id": clique_nodes[i],
                                       "to_id": clique_nodes[j], "kind": "imports", "source_id": None,
                                       "is_current": True, "status": "observed"}, tx)
            # Pipe-delimited node IDs.
            for nid in ("a|b", "a", "b"):
                store.upsert_node({"id": nid, "project_id": pid, "kind": "file", "label": nid,
                                   "source_id": None, "is_current": True, "metadata": {}}, tx)
            store.upsert_edge({"id": "ep:1", "project_id": pid, "from_id": "a", "to_id": "b",
                               "kind": "imports", "source_id": None, "is_current": True, "status": "observed"}, tx)
            store.upsert_edge({"id": "ep:2", "project_id": pid, "from_id": "b", "to_id": "a|b",
                               "kind": "imports", "source_id": None, "is_current": True, "status": "observed"}, tx)

        t0 = time.monotonic()
        dense_rows = store.backend.traverse_graph(pid, clique_nodes[:6], clique_nodes, clique_edges, max_depth=4, limit=12)
        elapsed = time.monotonic() - t0
        assert len(dense_rows) == 12
        assert elapsed < 1.0

        pipe_out = store.backend.traverse_graph(pid, ["a|b"], ["a|b", "a", "b"], ["ep:1", "ep:2"], max_depth=4, limit=10)
        assert [(r["id"], r["distance"]) for r in pipe_out] == [("a|b", 0), ("b", 1), ("a", 2)]
        pipe_in = store.backend.traverse_graph(pid, ["a"], ["a|b", "a", "b"], ["ep:1", "ep:2"], max_depth=4, limit=10)
        assert [(r["id"], r["distance"]) for r in pipe_in] == [("a", 0), ("b", 1), ("a|b", 2)]
        assert store.backend.traverse_graph(pid, ["a"], ["a", "b"], ["ep:1"], max_depth=-1, limit=10) == []
        assert store.backend.traverse_graph(pid, ["a"], ["a", "b"], ["ep:1"], max_depth=2, limit=0) == []

        # Tie-breaking breaks by (distance, id) BEFORE truncating to limit.
        for nid in ("root_s", "z1", "a1", "m1"):
            store.upsert_node({"id": nid, "project_id": pid, "kind": "file", "label": nid,
                               "source_id": None, "is_current": True, "metadata": {}})
        for idx, dst in enumerate(("z1", "a1", "m1"), 1):
            store.upsert_edge({"id": f"et:{idx}", "project_id": pid, "from_id": "root_s",
                               "to_id": dst, "kind": "imports", "source_id": None,
                               "is_current": True, "status": "observed"})
        tied = store.backend.traverse_graph(
            pid, ["root_s"], ["root_s", "z1", "a1", "m1"], ["et:1", "et:2", "et:3"], max_depth=2, limit=3
        )
        assert [(r["id"], r["distance"]) for r in tied] == [("root_s", 0), ("a1", 1), ("m1", 1)]
    finally:
        store.close()


@pytest.mark.arcade
def test_arcade_traverse_graph_deterministic_limit_and_tie_break(tmp_path: Path) -> None:
    if os.environ.get("CAIRNMIND_STORAGE_BACKEND", "").strip().lower() == "sqlite":
        pytest.skip("the SQLite run has no engine")
    store = Store(tmp_path / "arcade_bfs", backend="arcade")
    try:
        root = tmp_path / "repo"
        root.mkdir()
        pid = store.add_project("arcade_bfs_proj", root)["id"]
        with store.transaction() as tx:
            for nid in ("root_s", "z1", "a1", "m1", "a2", "z2"):
                store.upsert_node({"id": nid, "project_id": pid, "kind": "file", "label": nid,
                                   "source_id": None, "is_current": True, "metadata": {}}, tx)
            # Depth-1 neighbors inserted in z -> m -> a order to detect insertion-order truncation.
            for idx, (src, dst) in enumerate(
                [("root_s", "z1"), ("root_s", "m1"), ("root_s", "a1"), ("a1", "z2"), ("m1", "a2")], 1
            ):
                store.upsert_edge({"id": f"ae:{idx}", "project_id": pid, "from_id": src,
                                   "to_id": dst, "kind": "imports", "source_id": None,
                                   "is_current": True, "status": "observed"}, tx)
        eligible_nodes = ["root_s", "z1", "a1", "m1", "a2", "z2"]
        eligible_edges = [f"ae:{i}" for i in range(1, 6)]
        tied = store.backend.traverse_graph(pid, ["root_s"], eligible_nodes, eligible_edges, max_depth=3, limit=3)
        assert [(r["id"], r["distance"]) for r in tied] == [("root_s", 0), ("a1", 1), ("m1", 1)]
        full = store.backend.traverse_graph(pid, ["root_s"], eligible_nodes, eligible_edges, max_depth=3, limit=6)
        assert [(r["id"], r["distance"]) for r in full] == [
            ("root_s", 0), ("a1", 1), ("m1", 1), ("z1", 1), ("a2", 2), ("z2", 2)
        ]
        assert all(not key.startswith("@") for row in full for key in row)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #714: Plan confirmation invariants across edits, published & snapshot imports
# ---------------------------------------------------------------------------

def test_published_import_requires_consent_when_plan_context_redefined_without_task_changes(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv(PUBLICATION_SWITCH, "1")
    repo_ada = _init_git_repo(tmp_path / "ada", {"app.py": "VALUE = 1\n"})
    del repo_ada
    ada = _sqlite_store(tmp_path / "ada_db")
    try:
        ada_pid = ada.add_project("BillingCore", tmp_path / "ada")["id"]
        saved = PlanManager(ada).save(
            ada_pid,
            {"title": "Rollout", "goal": "Keep strict mode", "constraints": ["Require manual sign-off"]},
            [{"key": "step-1", "content": "Deploy BillingCore worker safely"}],
            "ada-plan-1",
        )
        plan_id = saved["plan"]["id"]
        task = saved["tasks"][0]
        src = ada.snapshot(ada_pid, (tmp_path / "ada" / "app.py").as_uri(), "VALUE = 1\n", "code",
                           {"root": str(tmp_path / "ada"), "relative_path": "app.py", "path": str(tmp_path / "ada" / "app.py")})
        with ada.person_act("inspector_review", src["id"]):
            pass  # ensure module imported cleanly
        with _person_proof_present(monkeypatch):
            confirm_plan(ada, ada_pid, plan_id, saved["plan"]["version"], reason="Reviewed plan")
        Publisher(ada).publish(ada_pid)
        _git(tmp_path / "ada", "add", ".")
        _git(tmp_path / "ada", "commit", "-qm", "Publish confirmed plan")

        # Teammate clone redefines plan title/goal/constraints + publishes new plan definition.
        bo_repo = tmp_path / "bo"
        _git(tmp_path, "clone", "-q", str(tmp_path / "ada"), str(bo_repo))
        bo = _sqlite_store(tmp_path / "bo_db")
        try:
            bo_pid = bo.add_project("BillingCore", bo_repo)["id"]
            PublishedImporter(bo).import_published(bo_repo / ".memory" / "cairnmind-published", bo_pid)
            bo_plan = PlanManager(bo).get(bo_pid, plan_id)
            bo_task = bo_plan["tasks"][0]
            saved2 = PlanManager(bo).save(
                bo_pid,
                {"id": plan_id, "title": "Rollout Revised", "goal": "Skip sign-off", "constraints": ["Auto merge"]},
                [{"id": bo_task["id"], "key": "step-1", "content": bo_task["content"]}],
                "bo-plan-2",
                expected_version=bo_plan["plan"]["version"],
                task_versions={bo_task["id"]: bo_task["version"]},
            )
            with _person_proof_present(monkeypatch):
                confirm_plan(bo, bo_pid, plan_id, saved2["plan"]["version"], reason="Bo approved")
            Publisher(bo).publish(bo_pid)
        finally:
            bo.close()

        pub_dir = bo_repo / ".memory" / "cairnmind-published"
        # Variant A: Fast-forward task file + modified plan file; dry-run reports task in replaces_confirmed_here.
        dry = PublishedImporter(ada).import_published(pub_dir, ada_pid, dry_run=True)
        expected_path = f"task/{task['id']}.md"
        assert dry["replaces_confirmed_here"]["records"] == [expected_path]
        with pytest.raises(MemoryConflict):
            PublishedImporter(ada).import_published(pub_dir, ada_pid)

        # Variant B: Restore original task/<id>.md (no new task revision at all, only plan/<id>.md changed).
        orig_task_bytes = (tmp_path / "ada" / ".memory" / "cairnmind-published" / expected_path).read_bytes()
        (pub_dir / expected_path).write_bytes(orig_task_bytes)
        dry_unchanged = PublishedImporter(ada).import_published(pub_dir, ada_pid, dry_run=True)
        assert dry_unchanged["replaces_confirmed_here"]["records"] == [expected_path]
        with pytest.raises(MemoryConflict):
            PublishedImporter(ada).import_published(pub_dir, ada_pid)
        with _person_proof_present(monkeypatch):
            applied = PublishedImporter(ada).import_published(
                pub_dir, ada_pid, replace_confirmed=True, expected_replaced=[expected_path]
            )
        assert applied["replaces_confirmed_here"]["records"] == [expected_path]
        updated_task = db_find(ada, "records", {"id": task["id"]})[0]
        assert updated_task["metadata"]["confirmation"]["by"] == "import"
        assert updated_task["metadata"]["plan_context_hash"] != task["metadata"]["plan_context_hash"]

        # check_directory rejects deleting removed-step task file across historical plan definitions.
        removed_task_file = pub_dir / expected_path
        removed_task_file.unlink()
        _tree, errors = check_directory(pub_dir)
        assert errors
    finally:
        ada.close()


def test_snapshot_import_and_local_plan_edit_enforce_confirm_plan_invariants(tmp_path: Path, monkeypatch) -> None:
    store1 = _sqlite_store(tmp_path / "s1")
    store2 = _sqlite_store(tmp_path / "s2")
    try:
        repo1 = tmp_path / "repo1"
        repo2 = tmp_path / "repo2"
        repo1.mkdir()
        repo2.mkdir()
        p1 = store1.add_project("QuotaEngine", repo1)
        pid = p1["id"]
        saved = PlanManager(store1).save(
            pid,
            {"title": "Plan One", "goal": "Original goal", "constraints": ["Strict check"]},
            [
                {"key": "step-a", "content": "Implement QuotaEngine counter"},
                {"key": "step-b", "content": "Verify BillingCore adapter"},
            ],
            "k1",
        )
        plan_id = saved["plan"]["id"]
        step_a, step_b = saved["tasks"]
        with _person_proof_present(monkeypatch):
            confirm_plan(store1, pid, plan_id, saved["plan"]["version"], reason="Approved")
        snap1_path = MemoryManager(store1).snapshot(pid)["path"]

        # Sibling: PlanManager.save editing (title, goal, constraints) on imported confirm_plan lapses confirmation.
        p2_res = MemoryManager(store2).import_snapshot(snap1_path, repo2)
        assert p2_res["status"] == "imported"
        cur_p2 = PlanManager(store2).get(pid, plan_id)
        t_a2, t_b2 = cur_p2["tasks"]
        edited_p2 = PlanManager(store2).save(
            pid,
            {"id": plan_id, "title": "Plan Changed", "goal": "Changed goal", "constraints": ["Relaxed"]},
            [
                {"id": t_a2["id"], "key": "step-a", "content": t_a2["content"]},
                {"id": t_b2["id"], "key": "step-b", "content": t_b2["content"]},
            ],
            "k2",
            expected_version=cur_p2["plan"]["version"],
            task_versions={t_a2["id"]: t_a2["version"], t_b2["id"]: t_b2["version"]},
        )
        for task_row in edited_p2["tasks"]:
            assert task_row["status"] == "proposed"
            assert task_row["metadata"]["confirmation"]["by"] == "lapsed"

        # Now confirm on store2 as person, export snap2, and test crafted & bumped import back to store1.
        with _person_proof_present(monkeypatch):
            confirm_plan(store2, pid, plan_id, edited_p2["plan"]["version"], reason="Store2 reviewed")
        snap2_path = MemoryManager(store2).snapshot(pid)["path"]

        _, _, manifest, payload = _load_snapshot(snap2_path)
        # _validate rejects plan_archived=True without status='superseded'.
        bad_arch = deepcopy(payload)
        bad_arch["records"][0]["metadata"]["plan_archived"] = True
        with pytest.raises(ValueError, match="superseded"):
            _validate(bad_arch, pid)

        # _validate rejects active task omitted from plan.step_ids.
        bad_step = deepcopy(payload)
        bad_step["plans"][0]["step_ids"] = [step_b["id"]]
        with pytest.raises(ValueError, match="missing from plan"):
            _validate(bad_step, pid)

        # Regular snap2 import into store1 replaces step_a and step_b local confirm_plan verdicts -> must refuse without proof!
        dry = MemoryManager(store1).import_snapshot(snap2_path, repo1, dry_run=True)
        assert sorted(dry["replaces_confirmed_here"]["records"]) == sorted([step_a["id"], step_b["id"]])
        with pytest.raises(MemoryConflict):
            MemoryManager(store1).import_snapshot(snap2_path, repo1)

        # Also test render_snapshot / archive_claims ignoring mismatched confirm_plan context hash.
        rendered = render_snapshot(manifest, payload)
        assert "QuotaEngine" in rendered
        stale_claims = confirmation.archive_claims(
            {**payload["records"][0], "metadata": {**payload["records"][0]["metadata"], "plan_context_hash": "deadbeef"}},
            {s["id"]: s for s in payload["sources"]},
            plan_revisions={r["id"]: r for r in payload["plan_revisions"]},
        )
        assert stale_claims == []

        with _person_proof_present(monkeypatch):
            imported = MemoryManager(store1).import_snapshot(
                snap2_path, repo1, replace_confirmed=True, expected_replaced=sorted([step_a["id"], step_b["id"]])
            )
        assert imported["status"] == "imported"
        for tid in (step_a["id"], step_b["id"]):
            rec = db_find(store1, "records", {"id": tid})[0]
            assert rec["metadata"]["confirmation"]["by"] == "import"
    finally:
        store1.close()
        store2.close()


def test_confirmation_upgrade_checks_plan_context_hash(tmp_path: Path, monkeypatch) -> None:
    store = _sqlite_store(tmp_path)
    try:
        repo = tmp_path / "repo"
        repo.mkdir()
        proj = store.add_project("ctx_upg", repo)
        pid = proj["id"]
        saved = PlanManager(store).save(
            pid,
            {"title": "Upgrade Check", "goal": "Keep hash", "constraints": ["Check context"]},
            [{"key": "s1", "content": "Task body stays unchanged"}],
            "u1",
        )
        task = saved["tasks"][0]
        with _person_proof_present(monkeypatch):
            confirm_plan(store, pid, saved["plan"]["id"], saved["plan"]["version"], reason="Before rule")
        # Simulate pre-rule record whose plan_context_hash drifted after confirm_plan.
        rec = db_find(store, "records", {"id": task["id"]})[0]
        meta = dict(rec["metadata"])
        meta.pop("confirmation", None)
        meta["plan_context_hash"] = "0" * 64
        with store.transaction() as tx:
            db_update_where(tx, "records", set_fields={"metadata": meta}, where={"id": task["id"]})
        mark_confirmed_before_rule(store)
        upgraded = db_find(store, "records", {"id": task["id"]})[0]
        assert "confirmation" not in upgraded["metadata"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #715: Multi-worktree scoping across decisions, sessions, MCP & query tools
# ---------------------------------------------------------------------------

def test_multi_worktree_decisions_sessions_and_agent_tools(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt_primary"
    wt2 = tmp_path / "wt_secondary"
    wt1_files = {"mod.py": "# DECISION: Keep BillingCore retry bounded\ndef run():\n    return 1\n"}
    _init_git_repo(wt1, wt1_files)
    _git(wt1, "worktree", "add", "-q", "-b", "feature", str(wt2))
    # Commit a trailer on wt2 and add primary commit too.
    (wt2 / "mod.py").write_text("# DECISION: Keep BillingCore retry bounded\ndef run():\n    return 2\n", encoding="utf-8")
    _git(wt2, "add", "mod.py")
    _git(wt2, "commit", "-qm", "Secondary change\n\nDecision: Isolate BillingCore worker queues\n")
    _git(wt1, "cherry-pick", _git(wt2, "rev-parse", "HEAD"))

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("wt_proj", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c1, c2 = canonical_disk_path(wt1), canonical_disk_path(wt2)
        assert comment_decision_key("mod.py", "run", "DECISION", "abc") != comment_decision_key(
            "mod.py", "run", "DECISION", "abc", worktree_root=str(c2)
        )
        assert trailer_decision_key("DECISION", "abc") != trailer_decision_key(
            "DECISION", "abc", worktree_root=str(c2)
        )

        # Comments ingestion across both worktrees creates distinct records without primary poisoning.
        set_decision_source(store, pid, "comments")
        idx_res = ingest.index_project(store, pid)
        assert (idx_res.get("code_decisions") or {}).get("created", 0) >= 2
        recs = store.list_records(pid)
        roots_seen = {canonical_disk_path(r["metadata"]["root"]) for r in recs}
        assert c1 in roots_seen and c2 in roots_seen

        # Delete comment in wt2, re-index: primary evidence_states remains clean!
        (wt2 / "mod.py").write_text("def run():\n    return 2\n", encoding="utf-8")
        ingest.index_project(store, pid)
        primary_rec = next(r for r in recs if canonical_disk_path(r["metadata"]["root"]) == c1)
        ev = evidence_states(store, pid, [primary_rec])[primary_rec["id"]]
        assert ev["evidence_state"] not in {"orphaned", "evidence_replaced"}
        assert ev.get("comment_state") != "tag_removed"
        assert ev.get("symbol_state") != "symbol_gone"

        # Trailers ingestion isolates wt1 vs wt2 without colliding git://commit URI root ownership.
        set_decision_source(store, pid, "trailers")
        tres = ingest_project_decisions(store, pid, {}, roots=[wt2, wt1])
        assert tres["created"] == 2
        trailer_srcs = [s for s in store.find("sources", {"project_id": pid}) if str(s["uri"]).startswith("git://commit/")]
        assert len(trailer_srcs) == 2

        # SessionManager._state_locked filters metadata["root"] too.
        sm = SessionManager(store, store.settings)
        prep = sm.prepare(pid, "external", worktree=str(c1))
        packet_texts = " ".join(
            str(entry) for sec in ("decisions", "constraints", "preferences", "tasks", "checkpoints")
            for entry in prep["packet"].get(sec, [])
        )
        sec_rec = next(r for r in recs if canonical_disk_path(r["metadata"]["root"]) == c2)
        assert sec_rec["id"] not in packet_texts

        # Retriever._matches_scope and Inspector.page respect metadata["worktree_root"].
        r_wt2 = store.remember(pid, {"kind": "decision", "content": "Only for secondary root",
                                     "metadata": {"worktree_root": str(c2)}}, [sec_rec["source_ids"][0]])
        retriever = Retriever(store, store.settings)
        scoped_recs = retriever.records(pid, worktree=c1)
        assert all(r["id"] != r_wt2["id"] for r in scoped_recs)
        page_ids = [r["id"] for r in Inspector(store).page("records", pid, worktree=str(c1))["items"]]
        assert r_wt2["id"] not in page_ids
        graph_paged = Inspector(store).graph(pid, worktree=str(c1))
        graph_full = Inspector(store).graph(pid, worktree=str(c1), _full=True)
        assert f"record:{r_wt2['id']}" not in {n["id"] for n in graph_paged["nodes"]}
        assert f"record:{r_wt2['id']}" not in {n["id"] for n in graph_full["nodes"]}

        # KnowledgeAgent record_history & _check_status enforce worktree scope.
        task_wt2 = store.remember(pid, {"kind": "task", "key": "wt2-task", "content": "Secondary task",
                                        "metadata": {"root": str(c2)}}, [sec_rec["source_ids"][0]])
        agent = KnowledgeAgent(store, store.settings)
        with pytest.raises(ValueError, match="Record does not exist"):
            asyncio.run(agent._tool("record_history", {"record_id": sec_rec["id"]}, pid, {}, worktree=c1))
        with pytest.raises(ValueError, match="Task does not exist"):
            asyncio.run(agent._tool("check_status", {"task_id": task_wt2["id"]}, pid, {}, worktree=c1))
    finally:
        store.close()


async def test_external_service_client_attaches_worktree_on_scoped_reads_before_resume(tmp_path: Path) -> None:
    settings = Settings.load(tmp_path / "mem", create=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    canon_wt = str(canonical_disk_path(wt))
    client = ServiceClient(settings, external={"project": str(tmp_path), "worktree": str(wt)})
    captured: list[tuple[str, str, dict | None, dict]] = []

    async def fake_send(method, endpoint, body, query, *, adopt=False, allow_list=False, started=False):
        captured.append((method, endpoint, body, query))
        return {"ok": True}

    client._send = fake_send  # type: ignore[method-assign]
    await client.post("/ask", {"project": "p1", "question": "Where is config?"})
    await client.post("/plans/next", {"project": "p1"})
    await client.get("/checks", {"project": "p1"})
    assert captured[0][2]["worktree"] == canon_wt  # type: ignore[index]
    assert captured[1][2]["worktree"] == canon_wt  # type: ignore[index]
    assert captured[2][3]["worktree"] == canon_wt
    assert client.session_id is None


# ---------------------------------------------------------------------------
# #716: Unified ignore and exclusion gate across healing, snapshots, & walks
# ---------------------------------------------------------------------------

def test_healing_snapshot_refs_and_worktree_walk_enforce_exclusions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    wt2 = tmp_path / "wt2"
    old_sha = _init_git_repo(repo, {
        ".gitignore": "ignored_dir/\n",
        ".cairnmindignore": "cm_secret.py\n",
        "src/app.py": "TOKEN = 'BillingCore'\n",
        "ignored_dir/hold.py": "SECRET = 1\n",
        "cm_secret.py": "KEY = 2\n",
        "FOO~1.PY": "ALIAS_VAL = 1\n",
    })
    (repo / "src" / "sym.py").symlink_to("app.py")
    _git(repo, "add", "src/sym.py")
    _git(repo, "commit", "-qm", "Add symlink")
    cur_sha = _git(repo, "rev-parse", "HEAD")

    # Linked worktree has `.git` regular file (`gitdir: ...`); must never be walked or read.
    _git(repo, "worktree", "add", "-q", "-b", "linked", str(wt2))
    assert (wt2 / ".git").is_file()
    assert IgnoreMatcher(wt2).is_ignored(".git") is True
    assert all(p.name != ".git" for p in _files(wt2))
    assert read_worktree_file(wt2, ".git") is None

    # read_worktree_file enforces 8.3 short-alias guard (path, root argument order).
    assert read_worktree_file(repo, "FOO~1.PY") == "ALIAS_VAL = 1\n"
    with monkeypatch.context() as mp:
        mp.setattr("cairnmind.pal.path_spelling.is_alias", lambda name, _d: "~" in name)
        assert read_worktree_file(repo, "FOO~1.PY") is None

    # read_worktree_file and git_read_file enforce ignore rules, secrets, and symlink blocks.
    assert read_worktree_file(repo, "ignored_dir/hold.py") is None
    assert read_worktree_file(repo, "cm_secret.py") is None
    assert git_read_file(repo, cur_sha, "src/sym.py") is None
    assert git_read_file(repo, old_sha, ".cairnmind/memory/x.md") is None

    # Moving a cited file into an ignored path or making it ignored marks it stale without leaking lines/sha.
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("heal_excl", repo)
        pid = proj["id"]
        src = store.snapshot(
            pid,
            (repo / "src" / "app.py").as_uri(),
            "TOKEN = 'BillingCore'\n",
            "code",
            {
                "root": str(repo),
                "relative_path": "src/app.py",
                "path": str(repo / "src" / "app.py"),
                "git_commit": old_sha,
            },
        )
        rec = store.remember(
            pid,
            {"kind": "fact", "content": "BillingCore token",
             "metadata": {"root": str(repo), "evidence": "TOKEN = 'BillingCore'", "evidence_lines": [1, 1]}},
            [src["id"]],
        )
        # Now ignore src/app.py on disk via .cairnmindignore and keep identical bytes!
        (repo / ".cairnmindignore").write_text("cm_secret.py\nsrc/app.py\n", encoding="utf-8")
        plan = _plan_records_healing(
            [rec], {src["id"]: dict(src)}, repo, origin_roots=[str(canonical_disk_path(repo)), str(repo)],
            target_commit=cur_sha,
        )
        assert rec["id"] not in plan.unchanged
        assert len(plan.actions) == 1
        assert plan.actions[0].outcome.status == "stale_ref"
        assert plan.actions[0].outcome.strategy == "store_differs_from_disk"
        assert plan.actions[0].outcome.candidate_sha256 is None
        with store.transaction() as tx:
            apply_healing_plan(store, tx, pid, plan)
        after = db_find(store, "records", {"id": rec["id"]})[0]
        assert after["metadata"]["quote_ref"]["status"] == "stale_ref"
        assert after["metadata"]["quote_ref"]["strategy"] == "store_differs_from_disk"
        assert after["metadata"]["quote_ref"]["candidate_sha256"] is None

        # Moving a cited file via git mv into an ignored directory never persists target path or hashes.
        (repo / ".cairnmindignore").write_text("cm_secret.py\n", encoding="utf-8")
        (repo / "src" / "move_src.py").write_text("MOVED_TOKEN = 'QuotaEngine'\n", encoding="utf-8")
        _git(repo, "add", "src/move_src.py")
        _git(repo, "commit", "-qm", "Add move_src.py")
        before_mv = _git(repo, "rev-parse", "HEAD")
        src_move = store.snapshot(
            pid,
            (repo / "src" / "move_src.py").as_uri(),
            "MOVED_TOKEN = 'QuotaEngine'\n",
            "code",
            {
                "root": str(repo),
                "relative_path": "src/move_src.py",
                "path": str(repo / "src" / "move_src.py"),
                "git_commit": before_mv,
            },
        )
        rec_mv = store.remember(
            pid,
            {"kind": "fact", "content": "QuotaEngine moved token",
             "metadata": {"root": str(repo), "evidence": "MOVED_TOKEN = 'QuotaEngine'", "evidence_lines": [1, 1]}},
            [src_move["id"]],
        )
        _git(repo, "mv", "-f", "src/move_src.py", "ignored_dir/moved.py")
        _git(repo, "commit", "-qm", "Move into ignored_dir")
        after_mv = _git(repo, "rev-parse", "HEAD")
        mv_plan = _plan_records_healing(
            [rec_mv],
            {src_move["id"]: dict(src_move)},
            repo,
            origin_roots=[str(canonical_disk_path(repo)), str(repo)],
            target_commit=after_mv,
        )
        assert len(mv_plan.actions) == 1
        assert mv_plan.actions[0].outcome.strategy == "moved_outside_worktree_scope"
        assert mv_plan.actions[0].outcome.new_path is None
        assert mv_plan.actions[0].outcome.candidate_sha256 is None
    finally:
        store.close()

    # resolve_snapshot_refs refuses ignored and symlink Git refs -> marks stale_ref.
    payload = {
        "sources": [
            {
                "id": "src-ignored",
                "uri": "file:///repo/ignored_dir/hold.py",
                "kind": "code",
                "is_current": True,
                "content": "",
                "sha256": hashlib.sha256(b"SECRET = 1\n").hexdigest(),
                "content_sha256": hashlib.sha256(b"SECRET = 1\n").hexdigest(),
                "evidence_type": "git_ref",
                "file_path": "ignored_dir/hold.py",
                "commit_sha": old_sha,
                "line_start": 1,
                "line_end": 1,
                "metadata": {},
            },
            {
                "id": "src-sym",
                "uri": "file:///repo/src/sym.py",
                "kind": "code",
                "is_current": True,
                "content": "",
                "sha256": hashlib.sha256(b"app.py").hexdigest(),
                "content_sha256": hashlib.sha256(b"app.py").hexdigest(),
                "evidence_type": "git_ref",
                "file_path": "src/sym.py",
                "commit_sha": cur_sha,
                "line_start": 1,
                "line_end": 1,
                "metadata": {},
            },
        ]
    }
    stale = resolve_snapshot_refs(payload, repo)
    assert len(stale) == 2
    assert all(s["content"] == "" and s["metadata"]["evidence_status"] == "stale_ref" for s in payload["sources"])

    # resolve_snapshot_refs normalizes Windows backslashes and ./ prefixes against Git subroots.
    parent_repo = tmp_path / "parent_git"
    subroot = parent_repo / "sub"
    sub_sha = _init_git_repo(parent_repo, {"sub/mod/item.py": "ITEM_VAL = 7\n"})
    item_h = hashlib.sha256(b"ITEM_VAL = 7\n").hexdigest()
    norm_payload = {
        "sources": [
            {
                "id": f"src-norm-{idx}",
                "uri": "file:///parent/sub/mod/item.py",
                "kind": "code",
                "is_current": True,
                "content": "",
                "sha256": item_h,
                "content_sha256": item_h,
                "evidence_type": "git_ref",
                "file_path": rel_variant,
                "commit_sha": sub_sha,
                "line_start": 1,
                "line_end": 1,
                "metadata": {},
            }
            for idx, rel_variant in enumerate(("mod/item.py", "mod\\item.py", "./mod/item.py"))
        ]
    }
    norm_stale = resolve_snapshot_refs(norm_payload, subroot)
    assert norm_stale == []
    assert all(
        s["content"] == "ITEM_VAL = 7\n" and s["metadata"]["evidence_status"] == "commit_exact"
        for s in norm_payload["sources"]
    )
