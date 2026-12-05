"""Release-gate Round 28 regression tests (#765, #766)."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from conftest import person_proven

from cairnmind.config import Settings
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.impact import build_impact
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_paths import source_expected_sha256
from cairnmind.memory.memory_published import Held, source_ref
from cairnmind.memory.pulse import run_pulse
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import index_project
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def test_portable_ref_expected_sha256_for_stale_and_working_tree_stubs(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    app_text = "VALUE = 42\n"
    app_sha = hashlib.sha256(app_text.encode("utf-8")).hexdigest()
    empty_sha = hashlib.sha256(b"").hexdigest()

    _init_git_repo(repo_a, {"app.py": "VALUE = 999\n"})
    (repo_a / "app.py").write_text(app_text, encoding="utf-8", newline="\n")
    _git(repo_a, "add", "app.py")
    _git(repo_a, "commit", "-qm", "set value 42")

    repo_b = tmp_path / "repo_b"
    _init_git_repo(repo_b, {"app.py": "VALUE = 999\n"})

    dirty_text = "DIRTY = 2\n"
    dirty_sha = hashlib.sha256(dirty_text.encode("utf-8")).hexdigest()
    (repo_a / "dirty.py").write_text(dirty_text, encoding="utf-8", newline="\n")

    data_a = tmp_path / "data_a"
    settings_a = Settings(data_dir=data_a, storage_backend="sqlite")
    settings_a.save()
    store_a = Store(data_a, settings=settings_a)
    try:
        proj = store_a.add_project("r28-pref", repo_a)
        pid = proj["id"]
        src_app = store_a.snapshot(
            pid,
            str(repo_a / "app.py"),
            app_text,
            "code",
            {"root": str(repo_a), "path": str(repo_a / "app.py"), "relative_path": "app.py"},
        )
        src_dirty = store_a.snapshot(
            pid,
            str(repo_a / "dirty.py"),
            dirty_text,
            "code",
            {"root": str(repo_a), "path": str(repo_a / "dirty.py"), "relative_path": "dirty.py"},
        )
        rec_app = store_a.remember(
            pid,
            {
                "kind": "fact",
                "key": "app-value-42",
                "content": "VALUE is 42 in app.py",
                "metadata": {"evidence": "VALUE = 42", "worktree": str(repo_a)},
            },
            [src_app["id"]],
        )
        rec_dirty = store_a.remember(
            pid,
            {
                "kind": "fact",
                "key": "dirty-value-2",
                "content": "DIRTY is 2 in dirty.py",
                "metadata": {"evidence": "DIRTY = 2", "worktree": str(repo_a)},
            },
            [src_dirty["id"]],
        )
        with person_proven():
            insp_a = Inspector(store_a)
            insp_a.review(pid, rec_app["id"], "confirm", rec_app["version"])
            insp_a.review(pid, rec_dirty["id"], "confirm", rec_dirty["version"])
        exported = MemoryManager(store_a).snapshot(pid, worktree=repo_a, profile="team", skip_uncommitted=True)
    finally:
        store_a.close()

    data_b = tmp_path / "data_b"
    settings_b = Settings(data_dir=data_b, storage_backend="sqlite")
    settings_b.save()
    store_b = Store(data_b, settings=settings_b)
    try:
        imp_res = MemoryManager(store_b).import_snapshot(Path(exported["path"]), repo_b)
        assert len(imp_res["stale_refs"]) == 1

        stored_app = store_b.get_source(src_app["id"])
        stored_dirty = store_b.get_source(src_dirty["id"])
        assert stored_app["sha256"] == empty_sha
        assert stored_dirty["sha256"] == empty_sha
        assert source_expected_sha256(stored_app) == app_sha
        assert source_expected_sha256(stored_dirty) == dirty_sha

        # Backup and restore invariants remain intact with sha256("") in DB.
        backup_path = tmp_path / "backup_b.json.gz"
        store_b.backup(backup_path)
        data_c = tmp_path / "data_c"
        settings_c = Settings(data_dir=data_c, storage_backend="sqlite")
        settings_c.save()
        restored = Store(data_c, settings=settings_c)
        try:
            restored.restore(backup_path)
        finally:
            restored.close()

        # Bring repo_b to matching content (committed app.py and matching committed dirty.py).
        (repo_b / "app.py").write_text(app_text, encoding="utf-8", newline="\n")
        _git(repo_b, "add", "app.py")
        _git(repo_b, "commit", "-qm", "set app.py to 42")
        (repo_b / "dirty.py").write_text(dirty_text, encoding="utf-8", newline="\n")
        _git(repo_b, "add", "dirty.py")
        _git(repo_b, "commit", "-qm", "add matching dirty.py")
        index_project(store_b, pid)

        pulse_ok = run_pulse(settings_b, pid, worktree=repo_b, store=store_b)
        assert pulse_ok["status"] == "healthy", pulse_ok
        assert pulse_ok["drift_files"] == []

        rec_b_app = store_b.client.find_one("records", {"id": rec_app["id"]}, required=True)
        rec_b_dirty = store_b.client.find_one("records", {"id": rec_dirty["id"]}, required=True)
        assert rec_b_app is not None and rec_b_dirty is not None
        ev_ok = evidence_states(store_b, pid, [rec_b_app, rec_b_dirty])
        assert ev_ok[rec_app["id"]]["evidence_state"] == "anchored"
        assert ev_ok[rec_dirty["id"]]["evidence_state"] == "anchored"

        snap_ui = LiveUiAdapter(store_b, settings_b, bus=UiEventBus()).snapshot(pid)
        claims = {c["id"]: c for c in snap_ui["claims"]}
        assert claims[rec_app["id"]]["provenance_status"] == "VERIFIED"
        assert claims[rec_app["id"]]["recorded_sha256"] == app_sha
        assert claims[rec_dirty["id"]]["provenance_status"] == "VERIFIED"
        assert claims[rec_dirty["id"]]["recorded_sha256"] == dirty_sha

        c_repo_a = canonical_disk_path(repo_a)
        c_repo_b = canonical_disk_path(repo_b)
        pub_ref, _ = source_ref(
            stored_app,
            c_repo_b,
            bindings=[(Path(c_repo_a), Path(c_repo_b))],
            imported_ids={src_app["id"]},
        )
        assert pub_ref["sha256"] == app_sha

        impact = build_impact(store_b, pid, "HEAD~2", worktree=repo_b)
        assert not any(
            row["id"] == rec_app["id"] and any(link["via"] == "supported_by" for link in row["links"])
            for row in impact["records"]
        )

        # Real drift to empty content must trigger drift/replaced rather than matching sha256("").
        (repo_b / "app.py").write_text("", encoding="utf-8", newline="\n")
        _git(repo_b, "add", "app.py")
        _git(repo_b, "commit", "-qm", "clear app.py")
        index_project(store_b, pid)
        pulse_empty = run_pulse(settings_b, pid, worktree=repo_b, store=store_b)
        assert pulse_empty["status"] == "drift", pulse_empty
        assert "app.py" in pulse_empty["drift_files"]
        ev_empty = evidence_states(store_b, pid, [rec_b_app])
        assert ev_empty[rec_app["id"]]["evidence_state"] == "evidence_replaced"
    finally:
        store_b.close()


def test_evidence_states_isolates_bound_imported_sources_and_file_uris_across_worktrees(tmp_path: Path) -> None:
    wt2 = tmp_path / "wt2"
    wt1 = tmp_path / "wt1"
    app_v1 = "def foo():\n    return 1\n"
    _init_git_repo(wt2, {"app.py": app_v1})
    _git(wt2, "worktree", "add", "-q", "-b", "wt1-r28", str(wt1))

    src_data = tmp_path / "src_db"
    src_settings = Settings(data_dir=src_data, storage_backend="sqlite")
    src_settings.save()
    src_store = Store(src_data, settings=src_settings)
    try:
        proj = src_store.add_project("r28-ev", wt2)
        pid = proj["id"]
        index_project(src_store, pid)
        c_wt2 = canonical_disk_path(wt2)
        src_file = src_store.client.find_one(
            "sources", {"project_id": pid, "uri": str(c_wt2 / "app.py"), "is_current": True}
        )
        assert src_file is not None
        rec = src_store.remember(
            pid,
            {
                "kind": "decision",
                "key": "foo-returns-one",
                "content": "foo returns 1",
                "metadata": {
                    "evidence": "return 1",
                    "worktree": str(c_wt2),
                },
            },
            [src_file["id"]],
        )
        assert rec["metadata"]["symbol_anchor"]["symbol"] == "foo"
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
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)

        # Modify wt2 while leaving wt1 untouched; index both roots.
        (wt2 / "app.py").write_text("def foo():\n    return 999\n", encoding="utf-8", newline="\n")
        index_project(dst_store, pid)

        insp = Inspector(dst_store)
        rec_row = dst_store.client.find_one("records", {"id": rec["id"]}, required=True)
        assert rec_row is not None
        ev1 = evidence_states(dst_store, pid, [rec_row])
        assert ev1[rec["id"]]["evidence_state"] == "anchored"
        assert ev1[rec["id"]]["symbol_state"] == "unchanged"
        assert insp.record(pid, rec["id"], worktree=str(c_wt1))["evidence"]["evidence_state"] == "anchored"
        page1 = {i["id"]: i for i in insp.page("records", pid, worktree=str(c_wt1))["items"]}
        assert page1[rec["id"]]["evidence_state"] == "anchored"

        # Also test a file:// URI imported source with empty metadata (no metadata.path).
        uri_src = dst_store.snapshot(pid, (c_wt2 / "app.py").as_uri(), app_v1, "code", {})
        with dst_store.transaction() as tx:
            tx.update_where("sources", set_fields={"is_current": False, "current_key": None}, where={"id": uri_src["id"]})
            tx.insert_document(
                "memory_imports",
                {"id": str(uuid4()), "project_id": pid, "source_ids": [uri_src["id"]]},
            )
        uri_rec = dst_store.remember(
            pid,
            {
                "kind": "fact",
                "key": "uri-fact",
                "content": "URI fact",
                "metadata": {
                    "evidence": "return 1",
                    "symbol_anchor": dict(rec["metadata"]["symbol_anchor"]),
                },
            },
            [uri_src["id"]],
        )
        ev_uri = evidence_states(dst_store, pid, [uri_rec])
        assert ev_uri[uri_rec["id"]]["evidence_state"] == "anchored"
        assert ev_uri[uri_rec["id"]]["symbol_state"] == "unchanged"

        ui = LiveUiAdapter(dst_store, dst_settings, bus=UiEventBus())
        (wt1 / "app.py").write_text(app_v1, encoding="utf-8", newline="\n")
        snap_before = {c["id"]: c for c in ui.snapshot(pid)["claims"]}
        assert snap_before[uri_rec["id"]]["source_path"] == "app.py"
        assert snap_before[uri_rec["id"]]["provenance_status"] == "VERIFIED"
        ctx_uri = ui.file_context("app.py", 1, 10, project_arg=pid, claim_id=uri_rec["id"])
        assert "return 1" in "\n".join(line["text"] for line in ctx_uri["lines"])

        # Bound file:// URI source works cleanly in run_pulse as well.
        (wt1 / "app.py").write_text(app_v1, encoding="utf-8", newline="\n")
        pulse_uri_ok = run_pulse(dst_settings, pid, worktree=wt1, store=dst_store)
        assert pulse_uri_ok["status"] == "healthy", pulse_uri_ok

        # build_impact on wt2 (modified) must not falsely link imported wt2->wt1 bound records.
        imp_wt2 = build_impact(dst_store, pid, "HEAD", worktree=wt2)
        imp_ids_wt2 = {row["id"] for row in imp_wt2["records"]}
        assert rec["id"] not in imp_ids_wt2
        assert uri_rec["id"] not in imp_ids_wt2

        # Delete wt1/app.py while wt2/app.py is modified (and then restored): wt1 must report orphaned/symbol_gone.
        (wt1 / "app.py").unlink()
        index_project(dst_store, pid)
        ev2 = evidence_states(dst_store, pid, [rec_row, uri_rec])
        assert ev2[rec["id"]]["evidence_state"] == "orphaned"
        assert ev2[rec["id"]]["sources_gone"] == 1
        assert ev2[rec["id"]]["symbol_state"] == "symbol_gone"
        assert ev2[uri_rec["id"]]["evidence_state"] == "orphaned"
        assert ev2[uri_rec["id"]]["symbol_state"] == "symbol_gone"

        (wt2 / "app.py").write_text(app_v1, encoding="utf-8", newline="\n")
        index_project(dst_store, pid)
        ev3 = evidence_states(dst_store, pid, [rec_row, uri_rec])
        assert ev3[rec["id"]]["evidence_state"] == "orphaned"
        assert ev3[rec["id"]]["symbol_state"] == "symbol_gone"
        assert ev3[uri_rec["id"]]["evidence_state"] == "orphaned"
        assert ev3[uri_rec["id"]]["symbol_state"] == "symbol_gone"
        assert insp.record(pid, rec["id"], worktree=str(c_wt1))["evidence"]["evidence_state"] == "orphaned"
    finally:
        dst_store.close()


def test_local_rootless_file_uri_isolated_across_worktrees(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    app_wt1 = "def foo():\n    return 1\n"
    app_wt2 = "def foo():\n    return 77\n"
    _init_git_repo(wt1, {"app.py": app_wt1})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-r28", str(wt2))
    (wt2 / "app.py").write_text(app_wt2, encoding="utf-8", newline="\n")
    _git(wt2, "add", "app.py")
    _git(wt2, "commit", "-qm", "wt2 custom return")

    data_dir = tmp_path / "local_db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r28-local-uri", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        index_project(store, pid)

        c_wt2 = canonical_disk_path(wt2)
        wt2_cur = store.client.find_one(
            "sources", {"project_id": pid, "uri": str(c_wt2 / "app.py"), "is_current": True}, required=True
        )
        assert wt2_cur is not None
        # Local non-imported source stored with file:// URI and empty metadata.
        local_uri_src = store.snapshot(pid, (c_wt2 / "app.py").as_uri(), app_wt2, "code", {})
        with store.transaction() as tx:
            tx.update_where("sources", set_fields={"is_current": False, "current_key": None}, where={"id": local_uri_src["id"]})

        local_rec = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "local-uri-fact",
                "content": "Local URI returns 77",
                "metadata": {
                    "evidence": "return 77",
                    "symbol_anchor": {
                        "path": "app.py",
                        "symbol": "foo",
                        "kind": "function",
                        "body_hash": wt2_cur["metadata"]["analysis"]["symbols"][0]["body_hash"],
                    },
                },
            },
            [local_uri_src["id"]],
        )

        ev_ok = evidence_states(store, pid, [local_rec])
        assert ev_ok[local_rec["id"]]["evidence_state"] == "anchored"
        assert ev_ok[local_rec["id"]]["symbol_state"] == "unchanged"

        ui = LiveUiAdapter(store, settings, bus=UiEventBus())
        snap = {c["id"]: c for c in ui.snapshot(pid)["claims"]}
        assert snap[local_rec["id"]]["source_path"] == "app.py"
        assert snap[local_rec["id"]]["provenance_status"] == "VERIFIED"
        ctx = ui.file_context("app.py", 1, 10, project_arg=pid, claim_id=local_rec["id"])
        assert "return 77" in "\n".join(line["text"] for line in ctx["lines"])

        # Deleting wt2/app.py while wt1/app.py exists must report orphaned/symbol_gone without falling back to wt1.
        (wt2 / "app.py").unlink()
        index_project(store, pid)
        ev_gone = evidence_states(store, pid, [local_rec])
        assert ev_gone[local_rec["id"]]["evidence_state"] == "orphaned"
        assert ev_gone[local_rec["id"]]["symbol_state"] == "symbol_gone"

        snap_gone = {c["id"]: c for c in ui.snapshot(pid)["claims"]}
        assert snap_gone[local_rec["id"]]["source_path"] == "app.py"
        assert snap_gone[local_rec["id"]]["provenance_status"] == "STALE"
        assert snap_gone[local_rec["id"]]["drift_kind"] == "FILE_MISSING"

        # Deleting the entire wt2 directory still yields STALE/FILE_MISSING without falling back to wt1.
        shutil.rmtree(wt2)
        index_project(store, pid)
        ev_rmdir = evidence_states(store, pid, [local_rec])
        assert ev_rmdir[local_rec["id"]]["evidence_state"] == "orphaned"
        snap_rmdir = {c["id"]: c for c in ui.snapshot(pid)["claims"]}
        assert snap_rmdir[local_rec["id"]]["source_path"] == "app.py"
        assert snap_rmdir[local_rec["id"]]["provenance_status"] == "STALE"
        assert snap_rmdir[local_rec["id"]]["drift_kind"] == "FILE_MISSING"
    finally:
        store.close()


def test_nested_root_and_nul_file_uri_edge_cases(tmp_path: Path) -> None:
    wt1 = tmp_path / "repo"
    wt2 = wt1 / "packages" / "sub"
    _init_git_repo(
        wt1,
        {
            "root.py": "ROOT = 1\n",
            "packages/sub/app.py": "def sub_fn():\n    return 55\n",
        },
    )

    data_dir = tmp_path / "nested_db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r28-nested", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        index_project(store, pid)

        c_wt2 = canonical_disk_path(wt2)
        sub_src = store.snapshot(
            pid, (c_wt2 / "app.py").as_uri(), "def sub_fn():\n    return 55\n", "code", {}
        )
        with store.transaction() as tx:
            tx.update_where("sources", set_fields={"is_current": False, "current_key": None}, where={"id": sub_src["id"]})
        nested_rec = store.remember(
            pid,
            {"kind": "fact", "key": "nested-fact", "content": "Nested sub_fn returns 55", "metadata": {"evidence": "return 55"}},
            [sub_src["id"]],
        )

        # Percent-encoded NUL byte in file:// URI must fail closed cleanly without crashing canonical_disk_path.
        nul_uri = (c_wt2 / "app.py").as_uri().replace("app.py", "app%00.py")
        nul_src = store.snapshot(pid, nul_uri, "x", "code", {})
        with store.transaction() as tx:
            tx.update_where("sources", set_fields={"is_current": False, "current_key": None}, where={"id": nul_src["id"]})
        nul_rec = store.remember(
            pid,
            {"kind": "fact", "key": "nul-fact", "content": "Bad URI", "metadata": {"evidence": "x"}},
            [nul_src["id"]],
        )

        task_rec = store.remember(
            pid,
            {
                "kind": "task",
                "key": "nested-task",
                "title": "Nested task",
                "content": "Work inside packages/sub",
                "metadata": {"scope": ["app.py"], "root": str(c_wt2)},
            },
            [sub_src["id"]],
        )

        ui = LiveUiAdapter(store, settings, bus=UiEventBus())
        snap_nested = ui.snapshot(pid)
        claims = {c["id"]: c for c in snap_nested["claims"]}
        tasks = {t["id"]: t for t in snap_nested["tasks"]}
        assert claims[nested_rec["id"]]["source_path"] == "app.py"
        assert claims[nested_rec["id"]]["provenance_status"] == "VERIFIED"
        assert task_rec["id"] in claims[nested_rec["id"]]["task_ids"]
        assert nested_rec["id"] in tasks[task_rec["id"]]["claim_ids"]
        ctx = ui.file_context("app.py", 1, 10, project_arg=pid, claim_id=nested_rec["id"])
        assert "return 55" in "\n".join(line["text"] for line in ctx["lines"])

        assert claims[nul_rec["id"]]["provenance_status"] == "UNVERIFIED"
        assert claims[nul_rec["id"]]["source_path"] == ""
        ev_nul = evidence_states(store, pid, [nul_rec])
        assert ev_nul[nul_rec["id"]]["evidence_state"] == "orphaned"
        with pytest.raises(Held):
            source_ref(nul_src, c_wt2)

        # Raw and percent-encoded control characters in file:// URIs must fail closed and never alias app.py.
        wt2_cur = store.client.find_one(
            "sources", {"project_id": pid, "uri": str(c_wt2 / "app.py"), "is_current": True}, required=True
        )
        assert wt2_cur is not None
        sub_body_hash = wt2_cur["metadata"]["analysis"]["symbols"][0]["body_hash"]

        ctrl_sources = []
        ctrl_records = []
        for idx, (suffix, s_meta) in enumerate(
            (
                ("app\n.py", {}),
                ("app%0a.py", {"root": str(c_wt2)}),
                ("app%1b.py", {"root": str(c_wt2)}),
            )
        ):
            c_uri = (c_wt2 / "app.py").as_uri().replace("app.py", suffix)
            c_src = store.snapshot(pid, c_uri, "def sub_fn():\n    return 55\n", "code", s_meta)
            with store.transaction() as tx:
                tx.update_where("sources", set_fields={"is_current": False, "current_key": None}, where={"id": c_src["id"]})
            c_rec = store.remember(
                pid,
                {"kind": "fact", "key": f"ctrl-{idx}", "content": "Control URI", "metadata": {"evidence": "return 55"}},
                [c_src["id"]],
            )
            ctrl_sources.append(c_src)
            ctrl_records.append(c_rec)

        # NUL metadata.path and control-char file:// URI must fail closed in evidence and never leak into pulse drift_files.
        c_wt1 = canonical_disk_path(wt1)
        pulse_ctrl_path_src = store.snapshot(
            pid, "root_alias_1.py", "ROOT = 1\n", "code", {"path": str(c_wt1 / "root\x00.py")}
        )
        pulse_ctrl_uri_src = store.snapshot(
            pid, (c_wt1 / "root.py").as_uri().replace("root.py", "root%0a.py"), "ROOT = 1\n", "code", {}
        )
        with store.transaction() as tx:
            tx.update_where(
                "sources",
                set_fields={"is_current": False, "current_key": None},
                where={"id": pulse_ctrl_path_src["id"]},
            )
            tx.update_where(
                "sources",
                set_fields={"is_current": False, "current_key": None},
                where={"id": pulse_ctrl_uri_src["id"]},
            )
        pulse_ctrl_rec = store.remember(
            pid,
            {"kind": "fact", "key": "pulse-ctrl", "content": "Pulse ctrl guard", "metadata": {"evidence": "ROOT = 1"}},
            [pulse_ctrl_path_src["id"], pulse_ctrl_uri_src["id"]],
        )

        # NUL bytes in metadata.root and metadata.path must fail closed across evidence, publish, and impact.
        bad_meta_src = store.snapshot(
            pid,
            "file://invalid-host/unused.py",
            "x",
            "code",
            {"root": f"{c_wt2}\x00", "path": str(c_wt2 / "app\x00.py")},
        )
        with store.transaction() as tx:
            tx.update_where("sources", set_fields={"is_current": False, "current_key": None}, where={"id": bad_meta_src["id"]})
        bad_meta_rec = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "bad-meta-nul",
                "content": "Bad meta NUL",
                "metadata": {
                    "evidence": "return 55",
                    "symbol_anchor": {"path": "app.py", "symbol": "sub_fn", "kind": "function", "body_hash": sub_body_hash},
                },
            },
            [bad_meta_src["id"]],
        )

        claims2 = {c["id"]: c for c in ui.snapshot(pid)["claims"]}
        for c_rec in ctrl_records:
            assert claims2[c_rec["id"]]["provenance_status"] == "UNVERIFIED"
            assert claims2[c_rec["id"]]["source_path"] == ""
        for c_src in ctrl_sources:
            with pytest.raises(Held):
                source_ref(c_src, c_wt2)
        ev_ctrl = evidence_states(store, pid, [*ctrl_records, pulse_ctrl_rec, bad_meta_rec])
        for c_rec in ctrl_records:
            assert ev_ctrl[c_rec["id"]]["evidence_state"] == "orphaned"
        assert ev_ctrl[pulse_ctrl_rec["id"]]["evidence_state"] == "orphaned"
        assert ev_ctrl[bad_meta_rec["id"]]["evidence_state"] == "orphaned"
        with pytest.raises(Held):
            source_ref(bad_meta_src, c_wt2)
        pulse_ok = run_pulse(settings, pid, worktree=wt1, store=store)
        assert pulse_ok["status"] == "healthy", pulse_ok
        assert pulse_ok["drift_files"] == []

        # Poisoned metadata.root (NUL) must prevent build_impact from linking even if root.py changed.
        (wt1 / "root.py").write_text("ROOT = 2\n", encoding="utf-8", newline="\n")
        poison_root_src = store.snapshot(
            pid,
            "poison-root-src",
            "ROOT = 1\n",
            "code",
            {"root": f"{c_wt1}\x00", "path": str(c_wt1 / "root.py")},
        )
        with store.transaction() as tx:
            tx.update_where(
                "sources",
                set_fields={"is_current": False, "current_key": None},
                where={"id": poison_root_src["id"]},
            )
        poison_root_rec = store.remember(
            pid,
            {"kind": "fact", "key": "poison-root", "content": "Poison root guard", "metadata": {"evidence": "ROOT = 1"}},
            [poison_root_src["id"]],
        )
        impact_res = build_impact(store, pid, "HEAD", worktree=wt1)
        assert poison_root_rec["id"] not in {row["id"] for row in impact_res["records"]}
    finally:
        store.close()
