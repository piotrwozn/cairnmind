"""Release-gate Round 36 regression tests (#800-#806)."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.memory import project_removal
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory_published_carrier import checkout_path
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.definitions import find_definitions
from cairnmind.scip.ingest import index_project
from cairnmind.scip.scip_ingest import _current_sources, apply_scip_index
from cairnmind.scip.scip_proto import (
    ROLE_DEFINITION,
    ScipDocument,
    ScipIndex,
    ScipMetadata,
    ScipOccurrence,
    ScipSymbolInfo,
    ScipToolInfo,
    encode_scip_index,
)
from cairnmind.service import create_app
from cairnmind.storage.sql import utc_now
from cairnmind.storage.storage_query import db_find_one, db_insert_document
from cairnmind.store import ORIGIN_METADATA, Store
from cairnmind.terminal.inspector import Inspector
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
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


def _readback(packet: dict) -> dict:
    return {
        key: ({"id": packet[field]["id"], "version": packet[field]["version"]} if packet.get(field) else None)
        for key, field in (("plan", "active_plan"), ("task", "active_task"))
    }


def test_ui_and_carrier_ignore_soft_removed_projects(tmp_path: Path) -> None:
    """#800: LiveUiAdapter._resolve_project and published carrier ignore soft-removed project rows."""
    p_rem_dir = tmp_path / "p_rem"
    p_act_dir = tmp_path / "p_act"
    chk_dir = tmp_path / "checkout"
    _init_git_repo(p_rem_dir, {"a.py": "A = 1\n"})
    _init_git_repo(p_act_dir, {"b.py": "B = 1\n"})
    _init_git_repo(chk_dir, {"README.md": "mem\n"})

    store = _sqlite_store(tmp_path)
    try:
        p_rem = store.add_project("rem-proj", p_rem_dir)
        plan = project_removal.plan(store.settings, store, p_rem)
        project_removal.apply(store, plan)

        # With only a soft-removed project in DB, default resolution returns 404 (not KeyError 500).
        adapter = LiveUiAdapter(store, store.settings, UiEventBus())
        with pytest.raises(HTTPException) as exc_info:
            adapter.snapshot(None)
        assert exc_info.value.status_code == 404

        # Add an active project and also insert a removed row with lowest UUID so asc("id") hits it first.
        p_act = store.add_project("act-proj", p_act_dir)
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "projects",
                {
                    "id": "00000000-0000-0000-0000-000000000000",
                    "name": None,
                    "root": None,
                    "removed_at": utc_now(),
                    "removed_name": "oldest-removed",
                    "removed_root": str(p_rem_dir),
                    "removed_roots": [],
                },
            )
        snap = adapter.snapshot(None)
        assert snap["project"]["id"] == p_act["id"]
        assert checkout_path(store, p_act["id"], str(chk_dir)) == canonical_disk_path(chk_dir)
    finally:
        store.close()


def test_post_memory_heal_stamps_origin_and_rechecks_ack_in_tx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#801: POST /memory/heal stamps external session origin_metadata and rechecks ACK inside tx."""
    repo = tmp_path / "repo"
    v1_code = "def moved_fn():\n    return 42\n"
    sha_v1 = _init_git_repo(repo, {"app.py": v1_code})
    (repo / "app.py").write_text("# shift1\n# shift2\n" + v1_code, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "shift")

    settings = Settings.load(tmp_path / "mem", create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    store = Store(settings.data_dir, settings=settings)
    try:
        pid = store.add_project("r36-heal", repo)["id"]
        c_repo = str(canonical_disk_path(repo))
        src = store.snapshot(
            pid,
            (Path(c_repo) / "app.py").as_uri(),
            v1_code,
            "code",
            {"root": c_repo, "path": str(Path(c_repo) / "app.py"), "git_commit": sha_v1},
        )
        quote = "    return 42"
        rec = store.remember(
            pid,
            {"kind": "fact", "key": "k-heal-r36", "content": "fn returns 42", "metadata": {"evidence": quote}},
            [src["id"]],
        )
        manager = SessionManager(store, settings)
        prep = manager.prepare(pid, "external", worktree=repo, timeout=0)
        assert prep["status"] == "ready"
        pkt = prep["packet"]
        manager.ack(prep["session_id"], pkt["id"], pkt["hash"], _readback(pkt))
        ext_sid = prep["session_id"]
    finally:
        store.close()

    with TestClient(
        create_app(settings, start_worker=False, ollama=object()),
        headers={"Authorization": f"Bearer {settings.token}"},
    ) as client:
        resp = client.post(
            "/memory/heal",
            json={
                "project": pid,
                "worktree": str(canonical_disk_path(repo)),
                "session_id": ext_sid,
                "packet_id": pkt["id"],
                "dry_run": False,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data["healed"]) == 1

    check_store = Store(settings.data_dir, settings=settings)
    try:
        healed_rec = db_find_one(check_store, "records", {"id": rec["id"]}, required=True)
        assert healed_rec is not None
        assert healed_rec["version"] == 2
        for k, v in (
            ("origin_client", "external"),
            ("origin_session_id", ext_sid),
            ("origin_history", "unarchived"),
            ("origin_evidence", "degraded"),
        ):
            assert healed_rec["metadata"].get(k) == v

        audit_src_id = healed_rec["metadata"]["quote_ref"]["audit_source_id"]
        audit_src = check_store.get_source(audit_src_id)
        for k in ORIGIN_METADATA:
            assert audit_src["metadata"].get(k) == healed_rec["metadata"].get(k)

        # index_project ran outside write_origin: on-disk current file source is NOT marked degraded.
        disk_src = check_store.find("sources", {"project_id": pid, "uri": str(canonical_disk_path(repo / "app.py")), "is_current": True})[0]
        assert "origin_evidence" not in disk_src["metadata"]

        # Re-test TOCTOU: drop external session between pre-check and tx in heal_project_quotes.
        v2_code = (repo / "app.py").read_text("utf-8")
        (repo / "app.py").write_text("# shift3\n" + v2_code, encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "shift again")

        mgr2 = SessionManager(check_store, settings)
        prep2 = mgr2.prepare(pid, "external", worktree=repo, timeout=0)
        assert prep2["status"] == "ready"
        pkt2 = prep2["packet"]
        mgr2.ack(prep2["session_id"], pkt2["id"], pkt2["hash"], _readback(pkt2))
        ext_sid2 = prep2["session_id"]

        import cairnmind.scip.ingest as ingest_mod

        orig_idx = ingest_mod.index_project

        def _drop_during_index(st, p_id, *args, **kwargs):
            res = orig_idx(st, p_id, *args, **kwargs)
            st.update_where("sessions", set_fields={"status": "dropped"}, where={"id": ext_sid2})
            return res

        monkeypatch.setattr(ingest_mod, "index_project", _drop_during_index)
    finally:
        check_store.close()

    with TestClient(
        create_app(settings, start_worker=False, ollama=object()),
        headers={"Authorization": f"Bearer {settings.token}"},
    ) as client2:
        resp2 = client2.post(
            "/memory/heal",
            json={
                "project": pid,
                "worktree": str(canonical_disk_path(repo)),
                "session_id": ext_sid2,
                "packet_id": pkt2["id"],
                "dry_run": False,
            },
        )
        assert resp2.status_code in (409, 400, 403), resp2.text


def test_evidence_states_ignore_polluted_current_sources_and_preferred_bypass(tmp_path: Path) -> None:
    """#802: register_current skips blocked/imported/relative rows and preferred_roots honors unmapped_foreign."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    v1_code = "def compute():\n    return 1\n"
    _init_git_repo(wt1, {"app.py": v1_code})
    _init_git_repo(wt2, {"app.py": "WT2 = 2\n"})
    body_v1 = hashlib.sha256(v1_code.encode("utf-8")).hexdigest()
    anchor = {"path": "app.py", "symbol": "compute", "kind": "function", "body_hash": body_v1}

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r36-ev", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = str(canonical_disk_path(wt1))
        c_wt2 = str(canonical_disk_path(wt2))
        index_project(store, pid)

        s_v1 = store.find("sources", {"project_id": pid, "uri": str(canonical_disk_path(wt1 / "app.py")), "is_current": True})[0]
        with store.transaction() as tx:
            rec_ok = store._remember(tx, pid, {"kind": "fact", "key": "k-ev-ok", "content": "compute v1"}, [s_v1["id"]], symbol_anchor=anchor)

        # Modify wt1/app.py and re-index so s_v1 becomes replaced on disk (v2).
        (wt1 / "app.py").write_text("def compute():\n    return 999\n", encoding="utf-8", newline="\n")
        index_project(store, pid)

        # Pollute current_rows with blocked https source and imported file-backed source carrying stale v1 analysis.
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "sources",
                {
                    "id": "src-imp-pollute-r36",
                    "project_id": pid,
                    "kind": "code",
                    "uri": "file:///foreign/repo/app.py",
                    "sha256": body_v1,
                    "content": v1_code,
                    "created_at": utc_now(),
                    "is_current": True,
                    "origin": "portable_import",
                    "metadata": {
                        "root": c_wt1,
                        "relative_path": "app.py",
                        "analysis": {
                            "symbols": [{"name": "compute", "kind": "function", "body_hash": body_v1}],
                            "tagged_comments": [],
                        },
                    },
                },
            )
            db_insert_document(
                tx,
                "memory_imports",
                {
                    "id": "imp-pollute-r36",
                    "project_id": pid,
                    "snapshot_id": "snap-pollute-r36",
                    "state_hash": "h-r36",
                    "ancestors": [],
                    "origin_root": "/foreign/repo",
                    "local_root": c_wt1,
                    "source_ids": ["src-imp-pollute-r36"],
                    "imported_at": utc_now(),
                },
            )
        store.snapshot(
            pid,
            "https://foreign.invalid/app.py",
            v1_code,
            "code",
            {
                "root": c_wt1,
                "relative_path": "app.py",
                "analysis": {"symbols": [{"name": "compute", "kind": "function", "body_hash": body_v1}], "tagged_comments": []},
            },
        )

        rec_ok_row = db_find_one(store, "records", {"id": rec_ok["id"]}, required=True)
        assert rec_ok_row is not None
        st_ok = evidence_states(store, pid, [rec_ok_row])[rec_ok["id"]]
        assert st_ok["evidence_state"] == "evidence_replaced"
        assert st_ok["symbol_state"] == "symbol_changed"

        # Case B: record with preferred metadata.root=c_wt1 citing mismatched/blocked source must stay orphaned / symbol_gone.
        s_wt_mm = store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            v1_code,
            "code",
            {"root": c_wt1, "path": "app.py", "relative_path": "app.py"},
        )
        store.update_where("sources", set_fields={"is_current": False}, remove_fields=["current_key"], where={"id": s_wt_mm["id"]})
        with store.transaction() as tx:
            rec_mm = store._remember(
                tx,
                pid,
                {"kind": "fact", "key": "k-ev-mm", "content": "mm scoped", "metadata": {"root": c_wt1}},
                [s_wt_mm["id"]],
                symbol_anchor=anchor,
            )
        rec_mm_row = db_find_one(store, "records", {"id": rec_mm["id"]}, required=True)
        assert rec_mm_row is not None
        st_mm = evidence_states(store, pid, [rec_mm_row])[rec_mm["id"]]
        assert st_mm["evidence_state"] == "orphaned"
        assert st_mm["symbol_state"] == "symbol_gone"
    finally:
        store.close()


def test_ingest_excludes_unresolved_non_local_rows_from_kept_graph(tmp_path: Path) -> None:
    """#803: index_project never passes preserved unresolved non-local rows into kept or _build_graph."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"app.py": "def alive():\n    return 1\n"})
    _init_git_repo(wt2, {"other.py": "OTHER = 2\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r36-kept", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = str(canonical_disk_path(wt1))

        # Foreign scheme with outside path & registered root (and stale/no analysis_version)
        store.snapshot(
            pid,
            "https://foreign.invalid/ghost.py",
            "GHOST = 1\n",
            "code",
            {"root": c_wt1, "path": "/outside/ghost.py"},
        )
        # Outside path + outside file:// URI
        store.snapshot(
            pid,
            "file:///outside/evil.py",
            "EVIL = 1\n",
            "code",
            {"path": "/outside/evil.py"},
        )
        res = index_project(store, pid)
        assert res["errors"] == []
        assert store.find("nodes", {"project_id": pid, "kind": "file", "label": "/outside/ghost.py"}) == []
        assert store.find("nodes", {"project_id": pid, "kind": "file", "label": "/outside/evil.py"}) == []
        assert store.find("nodes", {"project_id": pid, "kind": "symbol", "label": "alive"}) != []
    finally:
        store.close()


def test_retrieval_and_inspector_tighten_abs_rel_and_uri_scheme(tmp_path: Path) -> None:
    """#804: Retriever/Inspector reject suffix-only abs/rel mismatches and foreign schemes while preserving notes://retry."""
    wt1 = tmp_path / "wt1"
    _init_git_repo(wt1, {"app.py": "MAIN = 1\n", "sub/app.py": "SUB = 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r36-ret", wt1)["id"]
        c_wt1 = str(canonical_disk_path(wt1))

        # Single-root synthetic notes://retry with relative_path on document remains allowed.
        s_note_retry = store.snapshot(
            pid,
            "notes://retry",
            "The retry budget is five attempts per request.",
            "document",
            {"relative_path": "tests/test_retry.py"},
        )
        assert Retriever(store, store.settings).source_in_scope(s_note_retry, pid) is True

        # Add wt2 and test suffix-only mismatch + https code source.
        wt2 = tmp_path / "wt2"
        _init_git_repo(wt2, {"app.py": "WT2 = 1\n"})
        store.add_project_root(pid, wt2)

        s_suffix = store.snapshot(
            pid,
            "app.py",
            "SUFFIX_R36 = 1\n",
            "code",
            {"root": c_wt1, "path": str(Path(c_wt1) / "sub" / "app.py")},
        )
        s_https_code = store.snapshot(
            pid,
            "https://foreign.invalid/app.py",
            "HTTPS_CODE_R36 = 1\n",
            "code",
            {"root": c_wt1, "relative_path": "app.py"},
        )
        retriever = Retriever(store, store.settings)
        inspector = Inspector(store)
        assert retriever.source_in_scope(s_suffix, pid, worktree=c_wt1) is False
        assert retriever.source_in_scope(s_https_code, pid, worktree=c_wt1) is False

        page_ids = {item["id"] for item in inspector.page("sources", pid, worktree=c_wt1)["items"]}
        assert s_suffix["id"] not in page_ids
        assert s_https_code["id"] not in page_ids
        assert inspector.graph(pid, worktree=c_wt1)["nodes"] == inspector.graph(pid, worktree=c_wt1, _full=True)["nodes"]
    finally:
        store.close()


def test_scip_ingest_ignores_relative_cwd_and_non_code_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#805: scip_ingest ignores relative/manual/foreign sources and does not corrupt them on apply_scip_index."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"pkg/engine.go": "package pkg\n\nfunc Compute(x int) int {\n    return x\n}\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r36-scip", repo)["id"]
        c_repo = str(canonical_disk_path(repo))
        index_project(store, pid)

        s_manual_rel = store.snapshot(pid, "pkg/engine.go", "manual note", "manual", {})
        s_https_col = store.snapshot(
            pid,
            "https://foreign.invalid/pkg/engine.go",
            "foreign",
            "code",
            {"root": c_repo, "path": str(canonical_disk_path(repo / "pkg" / "engine.go"))},
        )
        s_file_col = store.snapshot(
            pid,
            canonical_disk_path(repo / "pkg" / "engine.go").as_uri(),
            "file scheme",
            "code",
            {"root": c_repo, "path": str(canonical_disk_path(repo / "pkg" / "engine.go"))},
        )
        monkeypatch.chdir(repo)
        found = _current_sources(store, pid, root=canonical_disk_path(repo))
        engine_path = canonical_disk_path(repo / "pkg" / "engine.go")
        assert engine_path in found
        assert found[engine_path]["id"] not in (s_manual_rel["id"], s_https_col["id"], s_file_col["id"])
        assert found[engine_path]["uri"] == str(engine_path)

        scip_bytes = encode_scip_index(
            ScipIndex(
                metadata=ScipMetadata(tool_info=ScipToolInfo(name="scip-go", version="0.1.0")),
                documents=[
                    ScipDocument(
                        relative_path="pkg/engine.go",
                        language="go",
                        occurrences=[
                            ScipOccurrence(
                                2, 5, 2, 12,
                                "scip-go gomod example.com/ex v0.1.0 pkg/Compute().",
                                ROLE_DEFINITION, 2, 4,
                            )
                        ],
                        symbols=[
                            ScipSymbolInfo(
                                symbol="scip-go gomod example.com/ex v0.1.0 pkg/Compute().",
                                kind=12,
                                display_name="Compute",
                            )
                        ],
                    )
                ],
            )
        )
        scip_path = tmp_path / "index.scip"
        scip_path.write_bytes(scip_bytes)
        res = apply_scip_index(store, pid, repo, scip_path, stated_by_person=True)
        assert res["files_updated"] == 1
        assert store.get_source(s_manual_rel["id"])["kind"] == "manual"
        assert "analysis_version" not in store.get_source(s_manual_rel["id"])["metadata"]
        assert "analysis_version" not in store.get_source(s_https_col["id"])["metadata"]
    finally:
        store.close()


def test_definitions_ignores_relative_and_tilde_symbol_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#806: find_definitions rejects relative and ~ symbol paths regardless of os.getcwd()."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "def target_setting():\n    return 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r36-def", repo)["id"]
        c_repo = str(canonical_disk_path(repo))
        index_project(store, pid)
        retriever = Retriever(store, store.settings)

        # Control passes before we inject relative/tilde symbol nodes (or remove valid node temporarily).
        baseline = find_definitions(store, retriever, pid, "Where is target_setting?", [])
        assert len(baseline) == 1

        src_row = store.find("sources", {"project_id": pid, "uri": str(canonical_disk_path(repo / "app.py")), "is_current": True})[0]
        store.upsert_node({
            "id": "sym-rel-r36",
            "project_id": pid,
            "kind": "symbol",
            "label": "shadow_setting",
            "source_id": src_row["id"],
            "metadata": {"root": c_repo, "path": "app.py", "line": 1, "end_line": 2, "symbol_kind": "function"},
        })
        store.upsert_node({
            "id": "sym-tilde-r36",
            "project_id": pid,
            "kind": "symbol",
            "label": "shadow_setting",
            "source_id": src_row["id"],
            "metadata": {"root": c_repo, "path": "~/app.py", "line": 1, "end_line": 2, "symbol_kind": "function"},
        })
        store.upsert_node({
            "id": "sym-ctrl-r36",
            "project_id": pid,
            "kind": "symbol",
            "label": "shadow_setting",
            "source_id": src_row["id"],
            "metadata": {"root": c_repo, "path": f"{c_repo}/app.py\n", "line": 1, "end_line": 2, "symbol_kind": "function"},
        })
        store.upsert_edge({"id": "e-def-rel", "project_id": pid, "from_id": "sym-rel-r36", "to_id": f"source:{src_row['id']}", "kind": "defined_in", "source_id": src_row["id"]})
        store.upsert_edge({"id": "e-def-tilde", "project_id": pid, "from_id": "sym-tilde-r36", "to_id": f"source:{src_row['id']}", "kind": "defined_in", "source_id": src_row["id"]})
        store.upsert_edge({"id": "e-def-ctrl", "project_id": pid, "from_id": "sym-ctrl-r36", "to_id": f"source:{src_row['id']}", "kind": "defined_in", "source_id": src_row["id"]})

        monkeypatch.chdir(repo)
        found = find_definitions(store, retriever, pid, "Where is shadow_setting?", [])
        assert found == []
    finally:
        store.close()
