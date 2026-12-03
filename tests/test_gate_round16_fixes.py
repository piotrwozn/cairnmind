"""Release-gate Round 16 regression tests (#741-#743)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from said_both import both

from cairnmind.agents.agent_validate import _KnowledgeValidationMixin
from cairnmind.agents.retrieval import Retriever, public_source_metadata
from cairnmind.agents.vcr import deterministic_uuid4, eval_json_len, eval_norm_text, eval_slice, request_key
from cairnmind.config import Settings
from cairnmind.memory import verification
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.quote_healing_git import read_worktree_file
from cairnmind.memory.snapshot_privacy import SnapshotPrivacyError, apply_snapshot_privacy
from cairnmind.memory.verification import run_check
from cairnmind.scip import ingest_walk
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest import index_project
from cairnmind.storage import migration
from cairnmind.storage.migration import MigrationRefused
from cairnmind.storage.storage_query import db_find_one
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.graph import find_quote_lines_in_text
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.live_cockpit_plans import _resolve_claim_source_details_with_root
from cairnmind.ui.schemas import CloneVersionRequest, CreateFactRequest


def _init_repo(root: Path, files: dict[str, str], *, name: str = "repo") -> tuple[Path, str]:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    env_git = [
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@localhost",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), *env_git, "commit", "--quiet", "-m", "init"], check=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return repo, head.stdout.strip()


# ---------------------------------------------------------------------------
# #741: Refuse ephemeral :memory: SQLite paths in migration
# ---------------------------------------------------------------------------


def test_migrate_refuses_in_memory_db_path_in_both_languages(tmp_path: Path) -> None:
    sqlite_data = tmp_path / "sqlite-inst"
    sqlite_settings = Settings(data_dir=sqlite_data, storage_backend="sqlite")
    sqlite_settings.save()
    s_init = Store(sqlite_data, settings=sqlite_settings)
    try:
        s_init.add_project("mem-guard-sq", tmp_path)
    finally:
        s_init.close()

    with pytest.raises(MigrationRefused) as exc_to_srv:
        migration.migrate(replace(sqlite_settings, db_path=":memory:"), to="server")
    assert exc_to_srv.value.code == "invalid_db_path"
    both(exc_to_srv.value, ":memory:", "--db-path")

    # Resumed checkpoint referencing :memory: must also be refused cleanly.
    migration._atomic_write_json(
        migration.migration_state_path(sqlite_data),
        {
            "migration_id": "mem-resume-1",
            "direction": "sqlite_to_arcade",
            "status": "running",
            "started_at": "2026-12-03T10:00:00Z",
            "source_db_path": ":memory:",
            "target_db_path": None,
        },
    )
    with pytest.raises(MigrationRefused) as exc_resume:
        migration.migrate(sqlite_settings, resume=True)
    assert exc_resume.value.code == "invalid_db_path"


@pytest.mark.arcade
def test_migrate_refuses_in_memory_target_from_arcade(tmp_path: Path) -> None:
    if os.environ.get("CAIRNMIND_STORAGE_BACKEND", "").strip().lower() == "sqlite":
        pytest.skip("the SQLite run has no engine")
    arc_data = tmp_path / "arc-inst"
    st_arcade = Store(arc_data, backend="arcade")
    try:
        st_arcade.add_project("mem-guard-arc", tmp_path)
        arc_settings = st_arcade.settings
        arc_settings.save()
    finally:
        st_arcade.close()
    before_cfg = (arc_data / "config.json").read_text(encoding="utf-8")
    with pytest.raises(MigrationRefused) as exc_to_sq:
        migration.migrate(replace(arc_settings, db_path=":memory:"), to="sqlite")
    assert exc_to_sq.value.code == "invalid_db_path"
    assert (arc_data / "config.json").read_text(encoding="utf-8") == before_cfg


# ---------------------------------------------------------------------------
# #742: Fail-closed verification gate, missing-file worktree anchor, quote lines
# ---------------------------------------------------------------------------


def test_live_ui_snapshot_and_drift_monitor_fail_closed_on_unknown_or_error(tmp_path: Path, monkeypatch) -> None:
    repo, _ = _init_repo(
        tmp_path,
        {
            "app.py": "X = 1\n",
            ".cairnmind/checks.toml": (
                f'[checks.unit]\nargv = {json.dumps([sys.executable, "-c", "print(\'ok\')"])}\n'
                'cwd = "."\ntimeout_seconds = 30\noutput_limit_bytes = 65536\nextra_inputs = []\n'
            ),
        },
        name="gate_fail_closed",
    )
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="ui-tok")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("gate-ui", repo)
        PlanManager(store).save(
            proj["id"],
            {"title": "Fail-closed plan", "goal": "Verify unknown gate fails closed", "constraints": []},
            [{"key": "s1", "content": "Step"}],
            idempotency_key="fc-plan",
            activate=True,
        )
        task_id = next(r for r in store.list_records(proj["id"]) if r["kind"] == "task")["id"]
        run_res = run_check(store, settings, proj["id"], "unit", task_id, worktree=repo)
        assert run_res["passed"] is True

        adapter = LiveUiAdapter(store, settings, UiEventBus())
        assert adapter.snapshot(proj["id"])["tasks"][0]["test_gate"]["status"] == "PASS"

        # Case 1: Real verification_status returns "unknown" when checks.toml disappears -> fail closed to STALE_CODE / STALE
        (repo / ".cairnmind" / "checks.toml").unlink()
        snap_unknown = adapter.snapshot(proj["id"])
        assert snap_unknown["tasks"][0]["test_gate"]["status"] == "STALE_CODE"
        assert adapter.drift_monitor(project_arg=proj["id"])["test_freshness"][0]["freshness"] == "STALE"

        # Case 2: verification_status raises -> ver is None -> fail closed to STALE_CODE
        def _boom(*_a, **_kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(verification, "verification_status", _boom)
        snap_err = adapter.snapshot(proj["id"])
        assert snap_err["tasks"][0]["test_gate"]["status"] == "STALE_CODE"

        # Case 3: legacy mock {"stale": False} (no status key) & explicit {"status": "fresh"} -> PASS
        monkeypatch.setattr(verification, "verification_status", lambda *_a, **_kw: {"stale": False})
        assert adapter.snapshot(proj["id"])["tasks"][0]["test_gate"]["status"] == "PASS"

        monkeypatch.setattr(
            verification,
            "verification_status",
            lambda *_a, **_kw: {"status": "fresh", "reasons": [], "run_ids": ["r1"]},
        )
        assert adapter.snapshot(proj["id"])["tasks"][0]["test_gate"]["status"] == "PASS"
    finally:
        store.close()


def test_create_fact_and_clone_version_preserve_secondary_worktree_root_when_missing(tmp_path: Path) -> None:
    primary, _ = _init_repo(tmp_path, {"mod.py": "PRIM = 1\n", "both.py": "VER = 'primary'\n"}, name="primary_wt")
    wt2 = tmp_path / "wt2"
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "--quiet", "-b", "feat", str(wt2)], check=True)
    (wt2 / "both.py").write_text("VER = 'secondary'\n", encoding="utf-8", newline="\n")

    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="ui-tok")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("wt-missing", primary)
        store.add_project_root(proj["id"], wt2)
        adapter = LiveUiAdapter(store, settings, UiEventBus())

        # Explicitly targeted via in-root absolute path when missing in wt2 -> metadata["root"] must keep wt2.
        created_abs = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="missing-abs-wt2",
                title="Missing in wt2",
                content="Should bind to wt2 even before file exists",
                source_path=str(wt2 / "missing_only_wt2.py"),
                line_start=1,
                line_end=1,
                verbatim_quote="",
            ),
            proj["id"],
        )
        abs_rec = db_find_one(store, "records", {"id": created_abs["claim"]["id"], "project_id": proj["id"]})
        assert abs_rec is not None
        assert abs_rec["metadata"].get("root") == str(wt2.resolve())

        # Unanchored relative path missing in both roots -> must NOT arbitrarily pin metadata["root"] to wt2.
        created_rel = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="missing-rel-unanchored",
                title="Future file",
                content="Unanchored missing file",
                source_path="future_rel.py",
                line_start=1,
                line_end=1,
                verbatim_quote="",
            ),
            proj["id"],
        )
        rel_rec = db_find_one(store, "records", {"id": created_rel["claim"]["id"], "project_id": proj["id"]})
        assert rel_rec is not None
        assert "root" not in rel_rec["metadata"]

        # Claim existing on wt2/both.py, then deleted in wt2 -> clone_version_as_draft preserves wt2 root.
        orig = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="wt2-both-claim",
                title="Secondary claim",
                content="Bound to wt2/both.py",
                source_path=str(wt2 / "both.py"),
                line_start=1,
                line_end=1,
                verbatim_quote="VER = 'secondary'",
            ),
            proj["id"],
        )
        cid = orig["claim"]["id"]
        (wt2 / "both.py").unlink()
        cloned = adapter.clone_version_as_draft("claim", cid, CloneVersionRequest(source_version=1), proj["id"])
        draft_id = cloned["draft_claim"]["id"]
        draft_rec = db_find_one(store, "records", {"id": draft_id, "project_id": proj["id"]})
        assert draft_rec is not None
        assert draft_rec["metadata"].get("root") == str(wt2.resolve())

        snap_after = adapter.snapshot(proj["id"])
        draft_claim = next(c for c in snap_after["claims"] if c["id"] == draft_id)
        assert draft_claim["drift_kind"] == "FILE_MISSING"
    finally:
        store.close()


def test_quote_mutated_preserves_or_recovers_line_bounds_instead_of_1_to_30(tmp_path: Path) -> None:
    cr_text = "\r".join(f"line_{i}" for i in range(1, 51))
    assert find_quote_lines_in_text(cr_text, "line_45") == (45, 45)
    # Whitespace-collapsed quote resolved via locate_quote instead of falling back to (1, 30)
    spaced_text = "\n".join(f"def f_{i}(): return {i}" for i in range(1, 50))
    assert find_quote_lines_in_text(spaced_text, "def  f_42():   return   42") == (42, 42)

    lines = [f"ITEM_{i} = {i}" for i in range(1, 56)]
    orig_text = "\n".join(lines) + "\n"
    repo, _ = _init_repo(tmp_path, {"mod.py": orig_text}, name="quote_mutated_repo")
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("qm-proj", repo)
        index_project(store, proj["id"])
        src = db_find_one(store, "sources", {"project_id": proj["id"], "kind": "code"})
        assert src is not None

        # Mutate line 45 on disk so quote triggers QUOTE_MUTATED
        lines[44] = "ITEM_45 = 9999"
        (repo / "mod.py").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

        # 1) With explicit line_start/line_end in meta -> preserved (45, 45) instead of overwritten with (1, 30)
        rec_with_bounds = {
            "id": "rec-with-bounds",
            "source_ids": [src["id"]],
            "metadata": {"evidence": "ITEM_45 = 45", "line_start": 45, "line_end": 45},
        }
        details_a = _resolve_claim_source_details_with_root(
            store, proj["id"], rec_with_bounds, {src["id"]: src}, repo
        )
        assert details_a[1:3] == (45, 45)
        assert details_a[6] is False

        # 2) Without line_start/line_end in meta -> recovered (45, 45) from archived source snapshot
        src_no_content = {k: v for k, v in src.items() if k != "content"}
        rec_no_bounds = {
            "id": "rec-no-bounds",
            "source_ids": [src["id"]],
            "metadata": {"evidence": "ITEM_45 = 45"},
        }
        details_b = _resolve_claim_source_details_with_root(
            store, proj["id"], rec_no_bounds, {src["id"]: src_no_content}, repo
        )
        assert details_b[1:3] == (45, 45)
        assert details_b[6] is False
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #743: Deterministic graph seed/BFS/edge selection, TMPDIR-invariant eval budgets, IgnoreMatcher
# ---------------------------------------------------------------------------


def _assert_dense_graph_deterministic(tmp_path: Path, backend: str) -> None:
    short_base = tmp_path / "s"
    long_base = tmp_path / ("very long nested temporary directory path with spaces " * 2).strip()
    mod_a = "\n".join(f"def item_fn_{i:02d}():\n    return {i}\n" for i in range(12))
    mod_b = "from a import " + ", ".join(f"item_fn_{i:02d}" for i in range(12)) + "\n"
    mod_c = "from b import " + ", ".join(f"item_fn_{i:02d}" for i in range(12)) + "\n"
    files = {"a.py": mod_a, "b.py": mod_b, "c.py": mod_c}

    r_short, _ = _init_repo(short_base, files, name="cairnmind-repo-eval-11111111")
    r_long, _ = _init_repo(long_base, files, name="cairnmind-repo-eval-22222222")

    with deterministic_uuid4(f"det-graph-{backend}"):
        store1 = Store(tmp_path / f"{backend}_1", backend=backend)
        try:
            p1 = store1.add_project(f"g-{backend}", r_short)
            index_project(store1, p1["id"])
            g1 = Retriever(store1, store1.settings).graph(p1["id"], "item_fn", limit=8)
        finally:
            store1.close()
    with deterministic_uuid4(f"det-graph-{backend}"):
        store2 = Store(tmp_path / f"{backend}_2", backend=backend)
        try:
            p2 = store2.add_project(f"g-{backend}", r_long)
            index_project(store2, p2["id"])
            g2 = Retriever(store2, store2.settings).graph(p2["id"], "item_fn", limit=8)
        finally:
            store2.close()

    assert g1["nodes"] and g1["edges"], f"{backend}: expected non-empty graph"
    k1 = request_key("chat", {"messages": [{"role": "tool", "content": json.dumps(g1)}]})
    k2 = request_key("chat", {"messages": [{"role": "tool", "content": json.dumps(g2)}]})
    assert k1 == k2, f"{backend}: graph selection differed across temp dirs"


def test_graph_seed_bfs_and_edge_selection_deterministic_sqlite(tmp_path: Path) -> None:
    _assert_dense_graph_deterministic(tmp_path, "sqlite")


@pytest.mark.arcade
def test_graph_seed_bfs_and_edge_selection_deterministic_arcade(tmp_path: Path) -> None:
    if os.environ.get("CAIRNMIND_STORAGE_BACKEND", "").strip().lower() == "sqlite":
        pytest.skip("the SQLite run has no engine")
    _assert_dense_graph_deterministic(tmp_path, "arcade")


def test_eval_budgets_and_public_source_metadata_invariant_to_tmpdir_length(tmp_path: Path) -> None:
    long_prefix = "/private/var/folders" + ("/long/nested/spaced eval root directory" * 3)
    short_root = "/tmp/cairnmind-repo-eval-11111111/" + ("a/" * 74) + "target.py"
    long_root = f"{long_prefix}/cairnmind-repo-eval-22222222/" + ("a/" * 74) + "target.py"
    meta_short = {
        "path": short_root,
        "root": "/tmp/cairnmind-repo-eval-11111111",
        "relative_path": ("a/" * 74) + "target.py",
        "language": "python",
        "content_hash": "f" * 64,
    }
    meta_long = {
        "path": long_root,
        "root": f"{long_prefix}/cairnmind-repo-eval-22222222",
        "relative_path": ("a/" * 74) + "target.py",
        "language": "python",
        "content_hash": "f" * 64,
    }
    pub_short = public_source_metadata(meta_short)
    pub_long = public_source_metadata(meta_long)
    assert request_key("chat", {"messages": [{"role": "tool", "content": json.dumps(pub_short)}]}) == request_key(
        "chat", {"messages": [{"role": "tool", "content": json.dumps(pub_long)}]}
    )

    # Non-eval paths keep exact raw slicing behavior; eval Windows paths normalize cleanly too.
    assert eval_slice("plain/" + "x" * 200, 180) == ("plain/" + ("x" * 174), True)
    win_a = r"C:\Temp\cairnmind-eval-11111111\repo\file.py"
    win_b = r"C:\Users\runneradmin\AppData\Local\Temp\spaced eval dir\cairnmind-eval-22222222\repo\file.py"
    assert eval_norm_text(win_a) == eval_norm_text(win_b)
    assert eval_json_len({"path": win_a}) == eval_json_len({"path": win_b})

    # _citation_catalog and _compact_repair invariance across short vs long temp roots right at 240/2500 bounds.
    class _DummyValidator(_KnowledgeValidationMixin):
        settings = Settings(data_dir=tmp_path)
        retriever = type("R", (), {"source_in_scope": staticmethod(lambda *_a: True)})()

    validator = _DummyValidator()
    short_uri = "/tmp/cairnmind-repo-eval-11111111/" + "f" * 235
    long_uri = "/var/folders" + ("/deep/nested/spaced dir" * 4) + "/cairnmind-repo-eval-22222222/" + "f" * 235
    src_id = "s-border-1"
    ev_short = {
        src_id: {
            "id": src_id,
            "project_id": "p1",
            "uri": short_uri,
            "_catalog_excerpt": "ALPHA = 1",
            "_catalog_passages": [(0, "ALPHA = 1")],
        }
    }
    ev_long = {
        src_id: {
            "id": src_id,
            "project_id": "p1",
            "uri": long_uri,
            "_catalog_excerpt": "ALPHA = 1",
            "_catalog_passages": [(0, "ALPHA = 1")],
        }
    }
    cat_short = validator._citation_catalog("p1", ev_short, budget=800, excerpt_chars=120)
    cat_long = validator._citation_catalog("p1", ev_long, budget=800, excerpt_chars=120)
    assert cat_short and request_key("chat", {"catalog": cat_short}) == request_key("chat", {"catalog": cat_long})

    pad = "x" * 2380
    state_short = {"project": {"root": "/tmp/cairnmind-repo-eval-11111111/r"}, "pad": pad}
    state_long = {
        "project": {"root": "/var/folders" + ("/long/spaced/path" * 5) + "/cairnmind-repo-eval-22222222/r"},
        "pad": pad,
    }
    repair_short = validator._compact_repair("q", state_short, "draft", ["err"], cat_short, None, 60000)
    repair_long = validator._compact_repair("q", state_long, "draft", ["err"], cat_long, None, 60000)
    assert repair_short is not None and repair_long is not None
    assert json.loads(repair_short[0][1]["content"])["state_truncated"] is False
    assert json.loads(repair_long[0][1]["content"])["state_truncated"] is False
    assert request_key("chat", {"messages": repair_short[0]}) == request_key("chat", {"messages": repair_long[0]})


def test_ignore_matcher_enforces_ancestor_directory_pruning(tmp_path: Path) -> None:
    repo = tmp_path / "ignore_parity"
    repo.mkdir()
    (repo / ".cairnmindignore").write_text("secrets/\n!secrets/keep.txt\npriv/\n", encoding="utf-8", newline="\n")
    (repo / ".gitignore").write_text("hidden/\n!hidden/sub.txt\n", encoding="utf-8", newline="\n")
    (repo / "secrets").mkdir()
    (repo / "secrets" / "keep.txt").write_text("TOP_SECRET_CM\n", encoding="utf-8", newline="\n")
    (repo / "priv").mkdir()
    (repo / "priv" / ".cairnmindignore").write_text("!token.txt\n", encoding="utf-8", newline="\n")
    (repo / "priv" / "token.txt").write_text("NESTED_SECRET\n", encoding="utf-8", newline="\n")
    (repo / "hidden").mkdir()
    (repo / "hidden" / "sub.txt").write_text("GIT_HIDDEN_SECRET\n", encoding="utf-8", newline="\n")
    (repo / "sub").mkdir()
    (repo / "sub" / ".cairnmindignore").write_text("!kept.md\n", encoding="utf-8", newline="\n")
    (repo / "sub" / "kept.md").write_text("allowed note\n", encoding="utf-8", newline="\n")
    (repo / "visible.py").write_text("OK = 1\n", encoding="utf-8", newline="\n")

    walked = {p.relative_to(repo).as_posix() for p in ingest_walk._files(repo)}
    assert "secrets/keep.txt" not in walked
    assert "priv/token.txt" not in walked
    assert "hidden/sub.txt" not in walked
    assert "sub/kept.md" in walked

    matcher = IgnoreMatcher(repo)
    assert matcher.is_ignored("secrets/keep.txt") is True
    assert matcher.is_ignored("priv/token.txt") is True
    assert matcher.is_ignored("hidden/sub.txt") is True
    assert matcher.is_ignored("sub/kept.md") is False
    assert matcher.is_ignored("visible.py") is False

    # Confirm callers obey IgnoreMatcher ancestor pruning
    assert read_worktree_file(repo, "secrets/keep.txt") is None
    assert read_worktree_file(repo, "priv/token.txt") is None
    assert read_worktree_file(repo, "sub/kept.md") == "allowed note\n"

    unreferenced_manifest = {
        "records": [
            {"id": "r2", "kind": "fact", "key": "vis", "content": "c", "source_ids": ["s-vis"], "metadata": {}},
        ],
        "plans": [],
        "nodes": [],
        "edges": [],
        "chunks": [],
        "sources": [
            {"id": "s-sec", "uri": "secrets/keep.txt", "kind": "document", "content": "TOP_SECRET_CM", "metadata": {}},
            {"id": "s-vis", "uri": "visible.py", "kind": "code", "content": "OK = 1\n", "metadata": {}},
        ],
    }
    apply_snapshot_privacy(unreferenced_manifest, repo, profile="team")
    kept_sources = {s["id"] for s in unreferenced_manifest["sources"]}
    assert "s-sec" not in kept_sources and "s-vis" in kept_sources

    referenced_manifest = {
        "records": [
            {"id": "r1", "kind": "fact", "key": "sec", "content": "c", "source_ids": ["s-sec"], "metadata": {}},
        ],
        "plans": [],
        "nodes": [],
        "edges": [],
        "chunks": [],
        "sources": [
            {"id": "s-sec", "uri": "secrets/keep.txt", "kind": "document", "content": "TOP_SECRET_CM", "metadata": {}},
        ],
    }
    with pytest.raises(SnapshotPrivacyError):
        apply_snapshot_privacy(referenced_manifest, repo, profile="team")
