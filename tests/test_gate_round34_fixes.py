"""Release-gate Round 34 regression tests (#793-#796)."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.impact import build_impact
from cairnmind.memory.scan import scan_diff
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import _write_chunks, current_source, index_project
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector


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


def test_ingest_validates_uri_path_agreement_and_meta_root(tmp_path: Path) -> None:
    """#793: current_source and index_project fail closed on mismatched URI/path/root metadata."""
    repo = tmp_path / "repo"
    wt2 = tmp_path / "wt2"
    _init_git_repo(repo, {"present.py": "OK = 1\n"})
    _init_git_repo(wt2, {"app.py": "WT2 = 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r34-ingest", repo)["id"]
        c_wt1 = str(canonical_disk_path(repo))
        c_wt2 = str(canonical_disk_path(wt2))

        s_https_relpath = store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            "VAL = 1\n",
            "code",
            {"path": "app.py", "relative_path": "app.py"},
        )
        s_https_abspath = store.snapshot(
            pid,
            "https://foreign.invalid/repo/present.py",
            "OK = 1\n",
            "code",
            {"path": str(Path(c_wt1) / "present.py")},
        )
        with pytest.raises(ValueError, match="outside registered roots"):
            current_source(store, s_https_relpath["id"])
        with pytest.raises(ValueError, match="outside registered roots"):
            current_source(store, s_https_abspath["id"])

        # index_project on single-root must not deactivate the foreign-scheme sources.
        index_project(store, pid)
        assert store.get_source(s_https_relpath["id"])["is_current"] is True
        assert store.get_source(s_https_abspath["id"])["is_current"] is True

        # Add second worktree and test mismatched root / URI across worktrees.
        store.add_project_root(pid, wt2)
        s_wt_mismatch = store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            "VAL = 2\n",
            "code",
            {"root": c_wt1, "path": "app.py", "relative_path": "app.py"},
        )
        s_root_mismatch = store.snapshot(
            pid,
            (Path(c_wt1) / "present.py").as_uri(),
            "OK = 2\n",
            "code",
            {"root": c_wt2, "path": str(Path(c_wt1) / "present.py")},
        )
        for bad in (s_wt_mismatch, s_root_mismatch):
            with pytest.raises(ValueError, match="outside registered roots"):
                current_source(store, bad["id"])
        index_project(store, pid)
        assert store.get_source(s_wt_mismatch["id"])["is_current"] is True
        assert store.get_source(s_root_mismatch["id"])["is_current"] is True

        # Multi-root non-imported relative metadata.path + foreign URI must fail closed before Source no longer indexed.
        s_multi_rel_evil = store.snapshot(
            pid,
            "file:///outside/evil.py",
            "EVIL = 1\n",
            "code",
            {"path": "app.py"},
        )
        with pytest.raises(ValueError, match="outside registered roots"):
            current_source(store, s_multi_rel_evil["id"])

        # Cross-OS imported source without bindings carrying relative metadata.path + matching Win URI returns historical.
        from cairnmind.storage.sql import utc_now
        from cairnmind.storage.storage_query import db_insert_document

        with store.transaction() as tx:
            db_insert_document(
                tx,
                "sources",
                {
                    "id": "src-win-imp-r34",
                    "project_id": pid,
                    "kind": "code",
                    "uri": "C:\\foreign\\repo\\app.py",
                    "sha256": hashlib.sha256(b"WIN = 1\n").hexdigest(),
                    "content": "WIN = 1\n",
                    "created_at": utc_now(),
                    "is_current": False,
                    "origin": "portable_import",
                    "metadata": {"root": "C:\\foreign\\repo", "path": "app.py"},
                },
            )
            db_insert_document(
                tx,
                "memory_imports",
                {
                    "id": "imp-rec-r34",
                    "project_id": pid,
                    "snapshot_id": "snap-r34",
                    "state_hash": "h-r34",
                    "ancestors": [],
                    "origin_root": "C:\\foreign\\repo",
                    "local_root": c_wt1,
                    "source_ids": ["src-win-imp-r34"],
                    "imported_at": utc_now(),
                },
            )
        win_res = current_source(store, "src-win-imp-r34")
        assert win_res["is_current"] is False
        assert "historical" in (win_res.get("freshness_warning") or "").lower()

        # Bound imported source with relative metadata.path + metadata.root + origin URI succeeds cleanly (#793).
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "memory_bindings",
                {
                    "id": "bind-r34",
                    "project_id": pid,
                    "origin_root": "/foreign/repo",
                    "local_root": c_wt2,
                    "created_at": utc_now(),
                },
            )
            db_insert_document(
                tx,
                "sources",
                {
                    "id": "src-bound-rel-r34",
                    "project_id": pid,
                    "kind": "code",
                    "uri": "file:///foreign/repo/app.py",
                    "sha256": hashlib.sha256(b"WT2 = 1\n").hexdigest(),
                    "content": "WT2 = 1\n",
                    "created_at": utc_now(),
                    "is_current": False,
                    "origin": "portable_import",
                    "metadata": {"root": "/foreign/repo", "path": "app.py"},
                },
            )
            db_insert_document(
                tx,
                "sources",
                {
                    "id": "src-imp-bad-root-r34",
                    "project_id": pid,
                    "kind": "code",
                    "uri": (Path(c_wt1) / "present.py").as_uri(),
                    "sha256": hashlib.sha256(b"OK = 3\n").hexdigest(),
                    "content": "OK = 3\n",
                    "created_at": utc_now(),
                    "is_current": False,
                    "origin": "portable_import",
                    "metadata": {"root": "/other/repo", "path": str(Path(c_wt1) / "present.py")},
                },
            )
            db_insert_document(
                tx,
                "sources",
                {
                    "id": "src-imp-rel-root-r34",
                    "project_id": pid,
                    "kind": "code",
                    "uri": "present.py",
                    "sha256": hashlib.sha256(b"OK = 4\n").hexdigest(),
                    "content": "OK = 4\n",
                    "created_at": utc_now(),
                    "is_current": False,
                    "origin": "portable_import",
                    "metadata": {"root": repo.name, "path": "present.py"},
                },
            )
            db_insert_document(
                tx,
                "memory_imports",
                {
                    "id": "imp-rec-r34-2",
                    "project_id": pid,
                    "snapshot_id": "snap-r34-2",
                    "state_hash": "h-r34-2",
                    "ancestors": [],
                    "origin_root": "/foreign/repo",
                    "local_root": c_wt2,
                    "source_ids": ["src-bound-rel-r34", "src-imp-bad-root-r34", "src-imp-rel-root-r34"],
                    "imported_at": utc_now(),
                },
            )
        bound_res = current_source(store, "src-bound-rel-r34")
        assert bound_res["id"] != ""
        for bad_imp_id in ("src-imp-bad-root-r34", "src-imp-rel-root-r34"):
            with pytest.raises(ValueError, match="outside registered roots"):
                current_source(store, bad_imp_id)
    finally:
        store.close()


def test_evidence_states_reject_mismatched_uri_path_and_root(tmp_path: Path) -> None:
    """#794: evidence_states refuses to match local files when URI scheme, path, or root disagree."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    code_v1 = "def compute():\n    return 1\n"
    _init_git_repo(wt1, {"app.py": code_v1})
    _init_git_repo(wt2, {"app.py": "def compute():\n    return 2\n"})
    body_hash = hashlib.sha256(code_v1.encode("utf-8")).hexdigest()
    anchor = {"path": "app.py", "symbol": "compute", "kind": "function", "body_hash": body_hash}

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r34-evidence", wt1)["id"]
        c_wt1 = str(canonical_disk_path(wt1))
        index_project(store, pid)

        s_https_rel = store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            code_v1,
            "code",
            {"path": "app.py", "relative_path": "app.py"},
        )
        s_https_abs = store.snapshot(
            pid,
            "https://foreign.invalid/repo/abs_app.py",
            code_v1,
            "code",
            {"path": str(Path(c_wt1) / "app.py")},
        )
        s_note = store.snapshot(pid, "note://design", "Plain design note\n", "document", {})

        for dead in (s_https_rel, s_https_abs):
            store.update_where(
                "sources",
                set_fields={"is_current": False},
                remove_fields=["current_key"],
                where={"id": dead["id"]},
            )
        with store.transaction() as tx:
            r1 = store._remember(tx, pid, {"kind": "fact", "key": "e-https-rel", "content": "c1"}, [s_https_rel["id"]], symbol_anchor=anchor)
            r2 = store._remember(tx, pid, {"kind": "fact", "key": "e-https-abs", "content": "c2"}, [s_https_abs["id"]], symbol_anchor=anchor)
        r_note = store.remember(pid, {"kind": "decision", "key": "e-note", "content": "note stands"}, [s_note["id"]])

        rows = [store.client.find_one("records", {"id": x["id"]}, required=True) for x in (r1, r2, r_note)]
        assert all(row is not None for row in rows)
        states_single = evidence_states(store, pid, [row for row in rows if row is not None])
        for rec in (r1, r2):
            assert states_single[rec["id"]]["evidence_state"] == "orphaned"
            assert states_single[rec["id"]]["symbol_state"] == "symbol_gone"
        assert states_single[r_note["id"]]["evidence_state"] == "anchored"

        # Now add wt2 and verify cross-worktree uri vs root/path mismatches also fail closed.
        store.add_project_root(pid, wt2)
        c_wt2 = str(canonical_disk_path(wt2))
        index_project(store, pid)

        s_wt_mismatch = store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            code_v1,
            "code",
            {"root": c_wt1, "path": "app.py", "relative_path": "app.py"},
        )
        s_root_mismatch = store.snapshot(
            pid,
            (Path(c_wt1) / "app.py").as_uri(),
            code_v1,
            "code",
            {"root": c_wt2, "path": str(Path(c_wt1) / "app.py")},
        )
        for dead in (s_wt_mismatch, s_root_mismatch):
            store.update_where(
                "sources",
                set_fields={"is_current": False},
                remove_fields=["current_key"],
                where={"id": dead["id"]},
            )
        with store.transaction() as tx:
            r3 = store._remember(tx, pid, {"kind": "fact", "key": "e-wt-mm", "content": "c3"}, [s_wt_mismatch["id"]], symbol_anchor=anchor)
            r4 = store._remember(tx, pid, {"kind": "fact", "key": "e-root-mm", "content": "c4"}, [s_root_mismatch["id"]], symbol_anchor=anchor)
        rows2 = [store.client.find_one("records", {"id": x["id"]}, required=True) for x in (r3, r4)]
        assert all(row is not None for row in rows2)
        states_multi = evidence_states(store, pid, [row for row in rows2 if row is not None])
        for rec in (r3, r4):
            assert states_multi[rec["id"]]["evidence_state"] == "orphaned"
            assert states_multi[rec["id"]]["symbol_state"] == "symbol_gone"
    finally:
        store.close()


def test_scan_and_impact_ignore_mismatched_uri_and_path_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#795: scan_diff and build_impact do not trigger on sources whose URI disagrees with metadata.path/root."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    code_v1 = "def compute():\n    return 1\n"
    _init_git_repo(wt1, {"app.py": code_v1})
    _init_git_repo(wt2, {"app.py": code_v1})
    body_hash = hashlib.sha256(code_v1.encode("utf-8")).hexdigest()
    anchor = {"path": "app.py", "symbol": "compute", "kind": "function", "body_hash": body_hash}

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r34-scan", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = str(canonical_disk_path(wt1))
        c_wt2 = str(canonical_disk_path(wt2))
        index_project(store, pid)

        s_https = store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            code_v1,
            "code",
            {"root": c_wt1, "path": "app.py", "relative_path": "app.py"},
        )
        s_wt2_uri = store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            code_v1,
            "code",
            {"root": c_wt1, "path": "app.py", "relative_path": "app.py"},
        )
        s_https_abs = store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            code_v1,
            "code",
            {"root": c_wt1, "path": str(Path(c_wt1) / "app.py")},
        )
        s_wt2_uri_abs = store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            "def compute():\n    return 2\n",
            "code",
            {"root": c_wt1, "path": str(Path(c_wt1) / "app.py")},
        )
        s_valid_rel = store.snapshot(
            pid,
            (Path(c_wt1) / "app.py").as_uri(),
            "def compute():\n    return 3\n",
            "code",
            {"root": c_wt1, "path": "app.py"},
        )
        with store.transaction() as tx:
            rec_https = store._remember(tx, pid, {"kind": "fact", "key": "s-https", "content": "c1"}, [s_https["id"]], symbol_anchor=anchor)
            rec_wt2_uri = store._remember(tx, pid, {"kind": "fact", "key": "s-wt2", "content": "c2"}, [s_wt2_uri["id"]], symbol_anchor=anchor)
            rec_https_abs = store._remember(tx, pid, {"kind": "fact", "key": "s-https-abs", "content": "c3"}, [s_https_abs["id"]])
            rec_wt2_abs = store._remember(tx, pid, {"kind": "fact", "key": "s-wt2-abs", "content": "c4"}, [s_wt2_uri_abs["id"]])
            rec_valid_rel = store._remember(tx, pid, {"kind": "fact", "key": "s-valid-rel", "content": "c5"}, [s_valid_rel["id"]])

        wt1_sym = store.find("nodes", {"project_id": pid, "kind": "symbol", "label": "compute"})
        wt1_node = next(n for n in wt1_sym if (n.get("metadata") or {}).get("path", "").startswith(c_wt1))
        for rec in (rec_https, rec_wt2_uri):
            store.upsert_node({"id": f"record:{rec['id']}", "project_id": pid, "kind": "fact", "label": rec["content"], "metadata": {}})
            store.upsert_edge({"id": f"edge:{rec['id']}", "project_id": pid, "from_id": f"record:{rec['id']}", "to_id": wt1_node["id"], "kind": "relates_to", "source_id": rec["source_ids"][0]})

        # Unguarded relative or non-str root on symbol node must fail closed (not match relative cwd).
        monkeypatch.chdir(tmp_path)
        s_note_rel = store.snapshot(pid, "notes://r34-rel-node", "unrelated note", "note")
        store.upsert_node({
            "id": "sym-rel-root",
            "project_id": pid,
            "kind": "symbol",
            "label": "compute",
            "metadata": {"root": wt1.name, "path": str(Path(c_wt1) / "app.py")},
        })
        rec_rel_node = store.remember(pid, {"kind": "fact", "key": "s-rel-node", "content": "compute() called"}, [s_note_rel["id"]])
        store.upsert_node({"id": f"record:{rec_rel_node['id']}", "project_id": pid, "kind": "fact", "label": "c6", "metadata": {}})
        store.upsert_edge({"id": "edge:rel-node", "project_id": pid, "from_id": f"record:{rec_rel_node['id']}", "to_id": "sym-rel-root", "kind": "relates_to"})

        (wt1 / "app.py").write_text("def compute():\n    return 99\n", encoding="utf-8", newline="\n")
        scan_res = scan_diff(store, pid, "HEAD", worktree=wt1)
        assert scan_res["exit_code"] == 0
        assert scan_res["records"] == []

        imp_res = build_impact(store, pid, "HEAD", worktree=wt1)
        imp_ids = {r["id"] for r in imp_res["records"]}
        assert rec_https["id"] not in imp_ids
        assert rec_wt2_uri["id"] not in imp_ids
        assert rec_https_abs["id"] not in imp_ids
        assert rec_wt2_abs["id"] not in imp_ids
        assert rec_rel_node["id"] not in imp_ids
        assert rec_valid_rel["id"] in imp_ids
    finally:
        store.close()


def test_retrieval_and_inspector_fail_closed_on_uri_vs_path_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#796: Retriever and Inspector reject sources whose URI disagrees with metadata.path with full graph parity."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"app.py": "WT1_LOCAL = 1\n"})
    _init_git_repo(wt2, {"app.py": "WT2_LOCAL = 2\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r34-ret", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = str(canonical_disk_path(wt1))
        c_wt2 = str(canonical_disk_path(wt2))

        s_https_abs = store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            "UNIQUE_HTTPS_ABS_R34 = 1\n",
            "code",
            {"path": str(Path(c_wt1) / "app.py")},
        )
        s_wt2_uri_wt1_path = store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            "UNIQUE_CROSS_URI_R34 = 1\n",
            "code",
            {"path": str(Path(c_wt1) / "app.py")},
        )
        s_ok = store.snapshot(
            pid,
            (Path(c_wt1) / "app.py").as_uri(),
            "UNIQUE_CLEAN_WT1_R34 = 1\n",
            "code",
            {"path": str(Path(c_wt1) / "app.py")},
        )
        for s in (s_https_abs, s_wt2_uri_wt1_path, s_ok):
            _write_chunks(store, pid, s["id"], s["content"])

        retriever = Retriever(store, store.settings)
        inspector = Inspector(store)

        for target in (c_wt1, c_wt2):
            assert retriever.source_in_scope(s_https_abs, pid, worktree=target) is False
            assert retriever.source_in_scope(s_wt2_uri_wt1_path, pid, worktree=target) is False
            assert retriever.source_in_scope(s_ok, pid, worktree=target) is (target == c_wt1)

            assert retriever.search(pid, "UNIQUE_HTTPS_ABS_R34", worktree=target) == []
            assert retriever.search(pid, "UNIQUE_CROSS_URI_R34", worktree=target) == []

            page_ids = {item["id"] for item in inspector.page("sources", pid, worktree=target)["items"]}
            assert s_https_abs["id"] not in page_ids
            assert s_wt2_uri_wt1_path["id"] not in page_ids
            assert (s_ok["id"] in page_ids) is (target == c_wt1)

            g_paged = {n["id"] for n in inspector.graph(pid, worktree=target)["nodes"]}
            g_full = {n["id"] for n in inspector.graph(pid, worktree=target, _full=True)["nodes"]}
            assert g_paged == g_full
            assert f"source:{s_https_abs['id']}" not in g_paged
            assert f"source:{s_wt2_uri_wt1_path['id']}" not in g_paged
            assert (f"source:{s_ok['id']}" in g_paged) is (target == c_wt1)

        # Relative metadata.root against cwd and whitespace+control chars must fail closed (#794, #796).
        monkeypatch.chdir(tmp_path)
        index_project(store, pid)
        s_rel_root = store.snapshot(
            pid,
            "app.py",
            "UNIQUE_REL_ROOT_R34 = 1\n",
            "code",
            {"root": wt1.name, "path": "app.py"},
        )
        store.update_where(
            "sources",
            set_fields={"is_current": False},
            remove_fields=["current_key"],
            where={"id": s_rel_root["id"]},
        )
        rec_rel_root = store.remember(
            pid,
            {"kind": "fact", "key": "k-rel-root-r34", "content": "rel root cwd"},
            [s_rel_root["id"]],
        )
        row_rel_root = store.client.find_one("records", {"id": rec_rel_root["id"]}, required=True)
        assert row_rel_root is not None
        s_ctrl_ws = store.snapshot(
            pid,
            "\n",
            "UNIQUE_CTRL_WS_R34 = 1\n",
            "code",
            {"root": c_wt1, "path": " \n", "relative_path": "app\n.py"},
        )
        assert evidence_states(store, pid, [row_rel_root])[rec_rel_root["id"]]["evidence_state"] == "orphaned"
        assert retriever.source_in_scope(s_rel_root, pid, worktree=c_wt1) is False
        assert retriever.source_in_scope(s_ctrl_ws, pid, worktree=c_wt1) is False
    finally:
        store.close()
