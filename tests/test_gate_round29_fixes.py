"""Release-gate Round 29 regression tests (#767, #768, #769)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from uuid import uuid4

from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.scan import scan_diff
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import _write_chunks, current_source, index_project
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector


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


def test_scan_diff_applies_bindings_before_local_roots_and_decodes_file_uris(tmp_path: Path) -> None:
    wt2 = tmp_path / "wt2"
    wt1 = tmp_path / "wt1"
    app_v1 = "def foo():\n    return 1\n"
    _init_git_repo(wt2, {"app.py": app_v1})
    _git(wt2, "worktree", "add", "-q", "-b", "wt1-r29", str(wt1))

    src_data = tmp_path / "src_db"
    src_settings = Settings(data_dir=src_data, storage_backend="sqlite")
    src_settings.save()
    src_store = Store(src_data, settings=src_settings)
    try:
        proj = src_store.add_project("r29-scan", wt2)
        pid = proj["id"]
        c_wt2 = canonical_disk_path(wt2)
        note_src = src_store.snapshot(pid, "notes://r29-scan", "note about foo", "manual")
        rec = src_store.remember(
            pid,
            {"kind": "fact", "key": "foo-note", "content": "foo returns 1", "metadata": {"evidence": "foo()"}},
            [note_src["id"]],
        )
        sym_node_id = f"symbol:{uuid4()}"
        src_store.upsert_node({
            "id": sym_node_id,
            "project_id": pid,
            "kind": "symbol",
            "label": "foo",
            "metadata": {"path": str(c_wt2 / "app.py"), "symbol_kind": "function"},
            "is_current": True,
        })
        src_store.upsert_edge({
            "id": f"rel:{uuid4()}",
            "project_id": pid,
            "from_id": f"record:{rec['id']}",
            "to_id": sym_node_id,
            "kind": "relates_to",
            "status": "observed",
            "is_current": True,
        })
        exported = MemoryManager(src_store).snapshot(pid, worktree=wt2, profile="full", include_transcripts=True)
    finally:
        src_store.close()

    dst_data = tmp_path / "dst_db"
    dst_settings = Settings(data_dir=dst_data, storage_backend="sqlite")
    dst_settings.save()
    dst_store = Store(dst_data, settings=dst_settings)
    try:
        MemoryManager(dst_store).import_snapshot(Path(exported["path"]), wt1)
        dst_store.add_project_root(pid, wt2)
        c_wt2 = canonical_disk_path(wt2)

        # Modify wt2/app.py while keeping wt1/app.py unchanged: wt2 scan must ignore wt2->wt1 bound symbol node.
        (wt2 / "app.py").write_text("def foo():\n    return 999\n", encoding="utf-8", newline="\n")
        res_wt2_only = scan_diff(dst_store, pid, "HEAD", worktree=wt2)
        assert res_wt2_only["exit_code"] == 0, res_wt2_only
        assert res_wt2_only["records"] == []

        # Also check a local file:// URI symbol node is detected only in its own worktree.
        uri_rec_src = dst_store.snapshot(pid, "notes://r29-local-uri", "local uri note", "manual")
        uri_rec = dst_store.remember(
            pid,
            {"kind": "fact", "key": "uri-foo", "content": "foo via file URI", "metadata": {"evidence": "foo()"}},
            [uri_rec_src["id"]],
        )
        local_sym_id = f"symbol:{uuid4()}"
        dst_store.upsert_node({
            "id": local_sym_id,
            "project_id": pid,
            "kind": "symbol",
            "label": "foo",
            "metadata": {"path": (c_wt2 / "app.py").as_uri(), "symbol_kind": "function"},
            "is_current": True,
        })
        dst_store.upsert_edge({
            "id": f"rel:{uuid4()}",
            "project_id": pid,
            "from_id": f"record:{uri_rec['id']}",
            "to_id": local_sym_id,
            "kind": "relates_to",
            "status": "observed",
            "is_current": True,
        })
        res_wt1_clean = scan_diff(dst_store, pid, "HEAD", worktree=wt1)
        assert res_wt1_clean["exit_code"] == 0, res_wt1_clean
        res_wt2_uri = scan_diff(dst_store, pid, "HEAD", worktree=wt2)
        assert res_wt2_uri["exit_code"] == 1
        assert [f["id"] for f in res_wt2_uri["records"]] == [uri_rec["id"]]

        # Restore wt2, modify wt1/app.py: bound imported record triggers on wt1.
        (wt2 / "app.py").write_text(app_v1, encoding="utf-8", newline="\n")
        (wt1 / "app.py").write_text("def foo():\n    return 555\n", encoding="utf-8", newline="\n")
        res_wt1_hit = scan_diff(dst_store, pid, "HEAD", worktree=wt1)
        assert res_wt1_hit["exit_code"] == 1
        assert any(f["id"] == rec["id"] and f["state"] == "symbol_changed" for f in res_wt1_hit["records"])
    finally:
        dst_store.close()


def test_imported_file_sources_without_metadata_path_fail_closed_and_verify_locally(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    cfg_v1 = "PORT = 7777\n"
    _init_git_repo(repo_a, {"config.py": cfg_v1, "other.py": "OK = 1\n"})
    _init_git_repo(repo_b, {"config.py": cfg_v1, "other.py": "OK = 1\n"})

    src_data = tmp_path / "src_db"
    src_settings = Settings(data_dir=src_data, storage_backend="sqlite")
    src_settings.save()
    src_store = Store(src_data, settings=src_settings)
    try:
        proj = src_store.add_project("r29-no-path", repo_a)
        pid = proj["id"]
        c_a = canonical_disk_path(repo_a)
        uri_src = src_store.snapshot(pid, (c_a / "config.py").as_uri(), cfg_v1, "code", {})
        rel_src = src_store.snapshot(pid, "config.py", cfg_v1, "code", {})
        rel_root_src = src_store.snapshot(pid, "config.py", cfg_v1, "code", {"root": str(c_a)})
        note_v1 = src_store.snapshot(pid, "note://design", "first wording", "document")
        rec_uri = src_store.remember(
            pid, {"kind": "fact", "key": "cfg-uri", "content": "PORT is 7777 via URI", "metadata": {"evidence": "PORT = 7777"}}, [uri_src["id"]]
        )
        rec_rel = src_store.remember(
            pid, {"kind": "fact", "key": "cfg-rel", "content": "PORT is 7777 via rel", "metadata": {"evidence": "PORT = 7777"}}, [rel_src["id"]]
        )
        rec_rel_root = src_store.remember(
            pid,
            {"kind": "fact", "key": "cfg-rel-root", "content": "PORT is 7777 via rel+root", "metadata": {"evidence": "PORT = 7777"}},
            [rel_root_src["id"]],
        )
        rec_note = src_store.remember(
            pid, {"kind": "decision", "key": "note-design", "content": "Follow design note"}, [note_v1["id"]]
        )
        src_store.snapshot(pid, "note://design", "second wording", "document")
        exported_team = MemoryManager(src_store).snapshot(pid, worktree=repo_a, profile="team")
    finally:
        src_store.close()

    dst_data = tmp_path / "dst_db"
    dst_settings = Settings(data_dir=dst_data, storage_backend="sqlite")
    dst_settings.save()
    dst_store = Store(dst_data, settings=dst_settings)
    try:
        imp = MemoryManager(dst_store).import_snapshot(Path(exported_team["path"]), repo_b)
        assert imp["status"] == "imported"
        stored_uri = dst_store.get_source(uri_src["id"])
        stored_rel = dst_store.get_source(rel_src["id"])
        stored_rel_root = dst_store.get_source(rel_root_src["id"])
        assert stored_uri["is_current"] is False
        assert stored_rel["is_current"] is False
        assert stored_rel_root["is_current"] is False

        # Before local indexing: file-backed sources are unverified and note:// superseded remains evidence_replaced.
        recs = [
            dst_store.client.find_one("records", {"id": rec_uri["id"]}, required=True),
            dst_store.client.find_one("records", {"id": rec_rel["id"]}, required=True),
            dst_store.client.find_one("records", {"id": rec_rel_root["id"]}, required=True),
        ]
        note_rec_row = dst_store.client.find_one("records", {"id": rec_note["id"]}, required=True)
        assert note_rec_row is not None
        ev_pending = evidence_states(dst_store, pid, [*recs, note_rec_row])
        assert ev_pending[rec_uri["id"]]["evidence_state"] == "unverified"
        assert ev_pending[rec_rel["id"]]["evidence_state"] == "unverified"
        assert ev_pending[rec_rel_root["id"]]["evidence_state"] == "unverified"
        assert ev_pending[rec_note["id"]]["evidence_state"] == "evidence_replaced"

        cur_uri_pending = current_source(dst_store, uri_src["id"])
        cur_rel_pending = current_source(dst_store, rel_src["id"])
        cur_rel_root_pending = current_source(dst_store, rel_root_src["id"])
        assert cur_uri_pending["is_current"] is False
        assert cur_rel_pending["is_current"] is False
        assert cur_rel_root_pending["is_current"] is False
        assert "historical" in cur_uri_pending.get("freshness_warning", "").lower()
        assert "historical" in cur_rel_pending.get("freshness_warning", "").lower()
        assert "historical" in cur_rel_root_pending.get("freshness_warning", "").lower()

        # Index repo_b with matching content: all three become anchored and current_source returns local file.
        index_project(dst_store, pid)
        ev_ok = evidence_states(dst_store, pid, [*recs, note_rec_row])
        assert ev_ok[rec_uri["id"]]["evidence_state"] == "anchored"
        assert ev_ok[rec_rel["id"]]["evidence_state"] == "anchored"
        assert ev_ok[rec_rel_root["id"]]["evidence_state"] == "anchored"
        assert ev_ok[rec_note["id"]]["evidence_state"] == "evidence_replaced"
        c_b = canonical_disk_path(repo_b)
        cur_uri_ok = current_source(dst_store, uri_src["id"])
        cur_rel_ok = current_source(dst_store, rel_src["id"])
        cur_rel_root_ok = current_source(dst_store, rel_root_src["id"])
        assert cur_uri_ok["is_current"] is True and cur_uri_ok["uri"] == str(c_b / "config.py")
        assert cur_rel_ok["is_current"] is True and cur_rel_ok["uri"] == str(c_b / "config.py")
        assert cur_rel_root_ok["is_current"] is True and cur_rel_root_ok["uri"] == str(c_b / "config.py")

        # Mutate local file -> evidence_replaced.
        (repo_b / "config.py").write_text("PORT = 9999\n", encoding="utf-8", newline="\n")
        index_project(dst_store, pid)
        ev_rep = evidence_states(dst_store, pid, recs)
        assert ev_rep[rec_uri["id"]]["evidence_state"] == "evidence_replaced"
        assert ev_rep[rec_rel["id"]]["evidence_state"] == "evidence_replaced"
        assert ev_rep[rec_rel_root["id"]]["evidence_state"] == "evidence_replaced"

        # Delete local file -> orphaned.
        (repo_b / "config.py").unlink()
        index_project(dst_store, pid)
        ev_gone = evidence_states(dst_store, pid, recs)
        assert ev_gone[rec_uri["id"]]["evidence_state"] == "orphaned"
        assert ev_gone[rec_rel["id"]]["evidence_state"] == "orphaned"
        assert ev_gone[rec_rel_root["id"]]["evidence_state"] == "orphaned"

        # Also verify a local rootless file:// URI source refreshes/deletes properly via current_source.
        local_file = repo_b / "local_mod.py"
        local_file.write_text("FLAG = 1\n", encoding="utf-8", newline="\n")
        index_project(dst_store, pid)
        local_uri_src = dst_store.snapshot(pid, (canonical_disk_path(repo_b) / "local_mod.py").as_uri(), "FLAG = 1\n", "code", {})
        local_file.unlink()
        deleted_src = current_source(dst_store, local_uri_src["id"])
        assert deleted_src["is_current"] is False
        assert deleted_src.get("deleted") is True
    finally:
        dst_store.close()


def test_retriever_and_inspector_isolate_rootless_file_uris_across_worktrees(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"common.py": "WT1_VALUE = 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-r29", str(wt2))
    (wt2 / "secret_wt2.py").write_text("SECRET_WT2_MARKER = 999\n", encoding="utf-8", newline="\n")

    data_dir = tmp_path / "db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r29-ret", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)

        wt2_uri_src = store.snapshot(
            pid,
            (c_wt2 / "secret_wt2.py").as_uri(),
            "SECRET_WT2_MARKER = 999\n",
            "code",
            {},
        )
        _write_chunks(store, pid, wt2_uri_src["id"], wt2_uri_src["content"], {"source_kind": "code", "role": "code"})
        wt2_rec = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "wt2-secret-fact",
                "content": "wt2-fact defines SECRET_WT2_MARKER",
                "metadata": {"evidence": "SECRET_WT2_MARKER = 999"},
            },
            [wt2_uri_src["id"]],
        )

        retriever = Retriever(store, settings)
        assert retriever.source_in_scope(wt2_uri_src, pid, worktree=wt1) is False
        assert retriever.source_in_scope(wt2_uri_src, pid, worktree=wt2) is True

        hits_wt1 = retriever.search(pid, "SECRET_WT2_MARKER", limit=8, worktree=wt1)
        assert hits_wt1 == []
        hits_wt2 = retriever.search(pid, "SECRET_WT2_MARKER", limit=8, worktree=wt2)
        assert any(h.get("source_id") == wt2_uri_src["id"] for h in hits_wt2)

        graph_wt1 = retriever.graph(pid, "SECRET_WT2_MARKER", limit=20, worktree=wt1)
        assert graph_wt1["sources"] == []
        assert not any(n["id"] == f"source:{wt2_uri_src['id']}" for n in graph_wt1["nodes"])
        graph_wt2 = retriever.graph(pid, "wt2-fact", limit=20, worktree=wt2)
        assert any(s["id"] == wt2_uri_src["id"] for s in graph_wt2["sources"])

        wt1_blank_path_src = store.snapshot(
            pid,
            (c_wt1 / "common.py").as_uri(),
            "WT1_VALUE = 1\n",
            "code",
            {"path": ""},
        )
        insp = Inspector(store)
        src_ids_wt1 = {row["id"] for row in insp.page("sources", pid, worktree=str(c_wt1))["items"]}
        src_ids_wt2 = {row["id"] for row in insp.page("sources", pid, worktree=str(c_wt2))["items"]}
        assert wt2_uri_src["id"] not in src_ids_wt1
        assert wt1_blank_path_src["id"] in src_ids_wt1
        assert wt2_uri_src["id"] in src_ids_wt2

        g_page_wt1 = insp.graph(pid, worktree=str(c_wt1), _full=False)
        g_full_wt1 = insp.graph(pid, worktree=str(c_wt1), _full=True)
        assert {n["id"] for n in g_page_wt1["nodes"]} == {n["id"] for n in g_full_wt1["nodes"]}
        assert any(n["id"] == f"source:{wt1_blank_path_src['id']}" for n in g_page_wt1["nodes"])
        assert not any(n["id"] == f"source:{wt2_uri_src['id']}" for n in g_page_wt1["nodes"])
        assert not any(n["id"] == f"source:{wt2_uri_src['id']}" for n in g_full_wt1["nodes"])
        assert g_page_wt1["counts"] == g_full_wt1["counts"]
        groups_wt1 = insp.groups(pid, worktree=str(c_wt1))
        assert groups_wt1["items"] == g_full_wt1["groups"]
        assert wt2_rec["id"] in {row["id"] for row in insp.page("records", pid, worktree=str(c_wt2))["items"]}
    finally:
        store.close()
