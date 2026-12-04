"""Release-gate Round 30 regression tests (#770-#776)."""
from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cairnmind.config import Settings
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_egress import coding_read
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.scan import scan_diff
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.snapshot_privacy import _safe_rel_posix, _source_rel_path, apply_snapshot_privacy
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import index_project
from cairnmind.service import create_app
from cairnmind.storage.backup_reader import opened_backup
from cairnmind.storage.sql import json_text
from cairnmind.storage.storage_query import db_find, db_group_counts, is_in, not_in
from cairnmind.store import RESTORE_TYPES, Store
from cairnmind.terminal.inspector import Inspector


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


def _seal_backup(envelope: dict, payload: dict) -> bytes:
    updated = {
        **envelope,
        "payload": payload,
        "sha256": hashlib.sha256(json_text(payload).encode()).hexdigest(),
    }
    return gzip.compress(json_text(updated).encode())


def test_sqlite_group_counts_and_where_preserve_json_types(tmp_path: Path) -> None:
    """#770: SQLite group counts and WHERE filters preserve bool/int/dict/list/str types."""
    store = _sqlite_store(tmp_path)
    try:
        repo = tmp_path / "repo"
        repo.mkdir()
        pid = store.add_project("r30-groups", repo)["id"]
        s_bool = store.snapshot(pid, "tr://b1", "bool client", "transcript", {"client": True, "session_id": "s1"})
        s_int = store.snapshot(pid, "tr://i1", "int client", "transcript", {"client": 1, "session_id": "s1"})
        s_flt = store.snapshot(pid, "tr://f1", "float client", "transcript", {"client": 1.0, "session_id": "s1"})
        s_dict = store.snapshot(pid, "tr://d1", "dict client", "transcript", {"client": {"a": 1}, "session_id": "s1"})
        s_dstr = store.snapshot(pid, "tr://d2", "str dict", "transcript", {"client": '{"a":1}', "session_id": "s1"})
        s_empty = store.snapshot(pid, "tr://e1", "empty dict", "transcript", {"client": {}, "session_id": "s1"})
        s_estr = store.snapshot(pid, "tr://e2", "empty str", "transcript", {"client": "{}", "session_id": "s1"})
        s_list = store.snapshot(pid, "tr://l1", "list client", "transcript", {"client": ["x"], "session_id": True})
        s_miss = store.snapshot(pid, "tr://n1", "missing client", "transcript", {"session_id": "s-null"})
        s_null = store.snapshot(pid, "tr://n2", "explicit null", "transcript", {"client": None, "session_id": "s-null"})

        insp = Inspector(store)
        graph = insp.graph(pid)
        group_ids = {row["id"] for row in graph["groups"]}
        assert "group:session:True:s1" in group_ids
        assert "group:session:1:s1" in group_ids
        assert "group:session:1.0:s1" in group_ids
        assert "group:session:unknown:s1" in group_ids
        assert "group:session:{}:s1" in group_ids
        assert "group:session:['x']:True" in group_ids

        # Calling neighbors on each source must resolve its exact group without KeyError.
        for src in (s_bool, s_int, s_flt, s_dict, s_dstr, s_empty, s_estr, s_list, s_miss, s_null):
            nb = insp.neighbors(pid, f"source:{src['id']}")
            assert nb["edges"], f"missing structural edge for {src['id']}"

        g_bool = insp.graph(pid, group="group:session:True:s1")
        assert [n["id"] for n in g_bool["nodes"]] == [f"source:{s_bool['id']}"]
        g_int = insp.graph(pid, group="group:session:1:s1")
        assert [n["id"] for n in g_int["nodes"]] == [f"source:{s_int['id']}"]
        g_flt = insp.graph(pid, group="group:session:1.0:s1")
        assert [n["id"] for n in g_flt["nodes"]] == [f"source:{s_flt['id']}"]
        g_empty = insp.graph(pid, group="group:session:unknown:s1")
        assert [n["id"] for n in g_empty["nodes"]] == [f"source:{s_empty['id']}"]
        g_estr = insp.graph(pid, group="group:session:{}:s1")
        assert [n["id"] for n in g_estr["nodes"]] == [f"source:{s_estr['id']}"]

        # Verify in / not_in type isolation and missing vs explicit null group merging.
        in_bool = db_find(store, "sources", [is_in("metadata.client", [True])], columns=("id",))
        assert [r["id"] for r in in_bool] == [s_bool["id"]]
        in_dict = db_find(store, "sources", [is_in("metadata.client", [{"a": 1}])], columns=("id",))
        assert [r["id"] for r in in_dict] == [s_dict["id"]]
        not_in_bool = {
            r["id"] for r in db_find(store, "sources", [not_in("metadata.client", [True])], columns=("id",))
        }
        assert s_int["id"] in not_in_bool and s_flt["id"] in not_in_bool and s_bool["id"] not in not_in_bool

        null_groups = db_group_counts(
            store,
            "sources",
            [("metadata.client", "client")],
            {"project_id": pid, "metadata.session_id": "s-null"},
            count_alias="n",
        )
        assert null_groups == [{"client": None, "n": 2}]
    finally:
        store.close()


def test_backup_validation_rejects_malformed_vector_data_and_indexes_before_restore(tmp_path: Path) -> None:
    """#771: StreamedBackup and _validated_backup reject invalid vector_data/vector_indexes before restore mutates."""
    store = _sqlite_store(tmp_path)
    try:
        repo = tmp_path / "repo"
        repo.mkdir()
        pid = store.add_project("r30-vec", repo)["id"]
        keep_src = store.snapshot(pid, "manual://keep", "Keep me safe", "manual")
        keep_rec = store.remember(pid, {"kind": "fact", "key": "keep", "content": "Must survive refused restore"}, [keep_src["id"]])
        base_path = tmp_path / "base.cairnmind.json.gz"
        store.backup(base_path)
        envelope = json.loads(gzip.decompress(base_path.read_bytes()))
        valid_payload = envelope["payload"]
        vec_name = "vector_0123456789abcdef01234567"
        reg_entry = {
            "id": vec_name,
            "project_id": pid,
            "namespace": "test@1",
            "dimension": 3,
            "type_name": vec_name,
        }

        bad_cases: list[tuple[str, dict, str]] = [
            ("bad-key", {**valid_payload, "vector_data": {"bad_key": []}}, "Invalid vector type in backup"),
            ("bad-ident", {**valid_payload, "vector_data": {"vector_bad!name": [{"id": "v1"}]}}, "Invalid vector type in backup"),
            ("non-list-int", {**valid_payload, "vector_indexes": [reg_entry], "vector_data": {vec_name: 123}}, "Backup vector data is invalid"),
            ("non-list-str", {**valid_payload, "vector_indexes": [reg_entry], "vector_data": {vec_name: "abc"}}, "Backup vector data is invalid"),
            ("bad-elem", {**valid_payload, "vector_indexes": [reg_entry], "vector_data": {vec_name: [123]}}, "Backup vector data is invalid"),
            ("unregistered", {**valid_payload, "vector_indexes": [], "vector_data": {vec_name: [{"id": "v1"}]}}, "Invalid vector type in backup"),
            ("bad-index-dim", {**valid_payload, "vector_indexes": [{**reg_entry, "dimension": 0}], "vector_data": {}}, "Invalid vector namespace in backup"),
            ("bad-index-name", {**valid_payload, "vector_indexes": [{**reg_entry, "type_name": "bad_name"}], "vector_data": {}}, "Invalid vector namespace in backup"),
            ("bad-index-row", {**valid_payload, "vector_indexes": [123], "vector_data": {}}, "Backup is missing collection vector_indexes"),
        ]

        copies_before = set((store.data_dir / "backups").glob("before-restore-*"))
        for label, bad_payload, msg in bad_cases:
            bad_file = tmp_path / f"{label}.cairnmind.json.gz"
            bad_file.write_bytes(_seal_backup(envelope, bad_payload))

            with pytest.raises(ValueError, match=msg):
                Store._validated_backup(bad_file)
            with (
                pytest.raises(ValueError, match=msg),
                opened_backup(bad_file, Store._validated_backup, RESTORE_TYPES),
            ):
                pass
            with pytest.raises(ValueError, match=msg):
                store.restore(bad_file)

        assert set((store.data_dir / "backups").glob("before-restore-*")) == copies_before
        assert [r["id"] for r in store.list_records(pid)] == [keep_rec["id"]]
    finally:
        store.close()


def test_scan_diff_scopes_symbol_anchor_records_across_worktrees_and_bindings(tmp_path: Path) -> None:
    """#772: scan_diff section 1 checks cited file sources against worktree and bindings."""
    wt2 = tmp_path / "wt2"
    wt1 = tmp_path / "wt1"
    app_v1 = "def compute():\n    return 1\n"
    adr_v1 = "---\ntitle: Compute\nsymbols: [app.py:compute]\n---\nCompute returns 1.\n"
    _init_git_repo(wt2, {"app.py": app_v1, "docs/adr/0001.md": adr_v1})
    _git(wt2, "worktree", "add", "-q", "-b", "wt1-r30", str(wt1))

    src_store = _sqlite_store(tmp_path, "src_db")
    try:
        spid = src_store.add_project("r30-scan", wt2)["id"]
        c_wt2 = canonical_disk_path(wt2)
        src_wt2 = src_store.snapshot(spid, str(c_wt2 / "app.py"), app_v1, "code", {"root": str(c_wt2), "relative_path": "app.py", "path": str(c_wt2 / "app.py")})
        rec_bound = src_store.remember(
            spid,
            {"kind": "fact", "key": "bound-compute", "content": "compute returns 1 on wt2", "metadata": {"evidence": "return 1"}},
            [src_wt2["id"]],
        )
        assert "symbol_anchor" in rec_bound["metadata"]
        exported = MemoryManager(src_store).snapshot(spid, worktree=wt2, profile="full", include_transcripts=True)
    finally:
        src_store.close()

    store = _sqlite_store(tmp_path, "dst_db")
    try:
        MemoryManager(store).import_snapshot(Path(exported["path"]), wt2)
        pid = store.resolve_project("r30-scan")["id"]
        store.add_project_root(pid, wt1)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)

        s1 = store.snapshot(pid, str(c_wt1 / "app.py"), app_v1, "code", {"root": str(c_wt1), "relative_path": "app.py", "path": str(c_wt1 / "app.py")})
        rec_wt1 = store.remember(pid, {"kind": "fact", "key": "wt1-compute", "content": "wt1 compute returns 1", "metadata": {"evidence": "return 1"}}, [s1["id"]])

        s2 = store.snapshot(pid, str(c_wt2 / "app.py"), app_v1, "code", {"root": str(c_wt2), "relative_path": "app.py", "path": str(c_wt2 / "app.py")})
        rec_wt2 = store.remember(pid, {"kind": "fact", "key": "wt2-compute", "content": "wt2 compute returns 1", "metadata": {"evidence": "return 1"}}, [s2["id"]])

        s_foreign = store.snapshot(pid, "file:///foreign_repo/app.py", app_v1, "code", {})
        rec_foreign = store.remember(pid, {"kind": "fact", "key": "foreign-compute", "content": "foreign compute returns 1", "metadata": {"evidence": "return 1"}}, [s_foreign["id"]])

        s_adr = store.snapshot(pid, str(c_wt1 / "docs/adr/0001.md"), adr_v1, "document", {"root": str(c_wt1), "relative_path": "docs/adr/0001.md", "path": str(c_wt1 / "docs/adr/0001.md")})
        with store.transaction() as tx:
            rec_adr = store._remember(
                tx,
                pid,
                {"kind": "decision", "key": "adr-compute", "content": "ADR compute returns 1", "metadata": {}},
                [s_adr["id"]],
                symbol_anchor=dict(rec_wt1["metadata"]["symbol_anchor"]),
            )
        assert "symbol_anchor" in rec_adr["metadata"]

        # Edit wt1/app.py -> only rec_wt1 and rec_adr match; wt2, bound->wt2, and foreign are excluded.
        (wt1 / "app.py").write_text("def compute():\n    return 2\n", encoding="utf-8", newline="\n")
        res1 = scan_diff(store, pid, "HEAD", worktree=wt1)
        assert res1["exit_code"] == 1
        hit_ids1 = {row["id"] for row in res1["records"]}
        assert hit_ids1 == {rec_wt1["id"], rec_adr["id"]}, hit_ids1
        assert rec_foreign["id"] not in hit_ids1
        assert rec_wt2["id"] not in hit_ids1
        assert rec_bound["id"] not in hit_ids1

        # Restore wt1 and edit wt2/app.py -> rec_wt2 and imported rec_bound match.
        (wt1 / "app.py").write_text(app_v1, encoding="utf-8", newline="\n")
        (wt2 / "app.py").write_text("def compute():\n    return 9\n", encoding="utf-8", newline="\n")
        res2 = scan_diff(store, pid, "HEAD", worktree=wt2)
        assert res2["exit_code"] == 1
        hit_ids2 = {row["id"] for row in res2["records"]}
        assert {rec_wt2["id"], rec_bound["id"]} <= hit_ids2
        assert rec_wt1["id"] not in hit_ids2 and rec_adr["id"] not in hit_ids2
    finally:
        store.close()


def test_evidence_states_isolates_unmapped_foreign_windows_and_posix_paths(tmp_path: Path) -> None:
    """#773: unmapped foreign Windows/POSIX paths with relative_path never fall back to local root."""
    src_repo = tmp_path / "src_repo"
    dst_repo = tmp_path / "dst_repo"
    app_v1 = "def check(flag: bool) -> bool:\n    return flag\n"
    _init_git_repo(src_repo, {"app.py": app_v1})
    _init_git_repo(dst_repo, {"app.py": app_v1})

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r30-foreign", dst_repo)["id"]
        index_project(store, pid)

        s_win_same = store.snapshot(pid, "file:///C:/foreign_repo/app.py", app_v1, "code", {"relative_path": "app.py"})
        s_posix_same = store.snapshot(pid, "file:///foreign_repo/app.py", app_v1, "code", {"relative_path": "app.py"})
        local_src = store.snapshot(pid, str(canonical_disk_path(dst_repo) / "app.py"), app_v1, "code", {"root": str(canonical_disk_path(dst_repo)), "relative_path": "app.py", "path": str(canonical_disk_path(dst_repo) / "app.py")})
        base_anchor = store.remember(pid, {"kind": "fact", "key": "tmp-anchor", "content": "temp", "metadata": {"evidence": "return flag"}}, [local_src["id"]])["metadata"]["symbol_anchor"]

        # Simulate imported / non-current unmapped foreign sources whose sha256 matches local app.py.
        with store.transaction() as tx:
            store.backend.update_where(tx, "sources", set_fields={"is_current": False}, where={"id": s_win_same["id"]})
            store.backend.update_where(tx, "sources", set_fields={"is_current": False}, where={"id": s_posix_same["id"]})

        with store.transaction() as tx:
            rec_win = store._remember(
                tx,
                pid,
                {"kind": "fact", "key": "win-foreign", "content": "win check", "metadata": {"evidence": "return flag"}},
                [s_win_same["id"]],
                symbol_anchor=dict(base_anchor),
            )
            rec_posix = store._remember(
                tx,
                pid,
                {"kind": "fact", "key": "posix-foreign", "content": "posix check", "metadata": {"evidence": "return flag"}},
                [s_posix_same["id"]],
                symbol_anchor=dict(base_anchor),
            )

        rows = [
            store.client.find_one("records", {"id": rec_win["id"]}, required=True),
            store.client.find_one("records", {"id": rec_posix["id"]}, required=True),
        ]
        ev = evidence_states(store, pid, rows)
        assert ev[rec_win["id"]]["evidence_state"] == "orphaned"
        assert ev[rec_posix["id"]]["evidence_state"] == "orphaned"
        assert ev[rec_win["id"]]["symbol_state"] == "symbol_gone"
        assert ev[rec_posix["id"]]["symbol_state"] == "symbol_gone"
    finally:
        store.close()


def test_snapshot_privacy_canonicalizes_relative_paths_and_rejects_dot_segments(tmp_path: Path) -> None:
    """#774: _source_rel_path and _safe_rel_posix canonicalize ./, //, /. segments and reject dot-only paths."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"root.py": "R = 1\n", "dir/app.py": "A = 2\n"})

    assert _safe_rel_posix("./.") is False
    assert _safe_rel_posix("   ") is False
    assert _source_rel_path({"uri": "./root.py", "kind": "code", "metadata": {}}, repo) == "root.py"
    assert _source_rel_path({"uri": "dir//app.py", "kind": "code", "metadata": {"relative_path": "dir/./app.py"}}, repo) == "dir/app.py"
    assert _source_rel_path({"uri": "root.py/.", "kind": "code", "metadata": {}}, repo) == "root.py"
    assert _source_rel_path({"uri": "./.", "kind": "code", "metadata": {}}, repo) is None

    payload = {
        "sources": [
            {"id": "s1", "kind": "code", "uri": "./root.py", "sha256": hashlib.sha256(b"R = 1\n").hexdigest(), "content": "R = 1\n", "metadata": {}},
            {"id": "s2", "kind": "code", "uri": "dir//app.py", "sha256": hashlib.sha256(b"A = 2\n").hexdigest(), "content": "A = 2\n", "metadata": {"relative_path": "dir/./app.py"}},
        ],
        "chunks": [],
        "records": [{"id": "r1", "kind": "fact", "source_ids": ["s1", "s2"], "metadata": {}}],
        "nodes": [],
        "edges": [],
    }
    clean = apply_snapshot_privacy(payload, repo, profile="team")
    assert clean["profile"] == "team"
    by_id = {s["id"]: s for s in payload["sources"]}
    assert by_id["s1"]["evidence_type"] == "git_ref"
    assert by_id["s1"]["file_path"] == "root.py"
    assert by_id["s2"]["evidence_type"] == "git_ref"
    assert by_id["s2"]["file_path"] == "dir/app.py"


def test_plans_next_and_coding_read_filter_held_workflow_and_blockers(tmp_path: Path) -> None:
    """#775: /plans/next and coding_read('next_task') filter held blocked items, dependency_ids, and reason."""
    store = _sqlite_store(tmp_path, token="test-token")
    try:
        repo = tmp_path / "repo"
        _init_git_repo(repo, {"app.py": "X = 1\n"})
        pid = store.add_project("r30-egress", repo)["id"]
        c_repo = canonical_disk_path(repo)
        proj_src = store.snapshot(pid, str(c_repo / "app.py"), "X = 1\n", "code", {"root": str(c_repo), "relative_path": "app.py", "path": str(c_repo / "app.py")})
        conv_src = store.snapshot(pid, "chat://r30", "conversation note", "transcript")

        pm = PlanManager(store)
        saved = pm.save(
            pid,
            {"title": "Allowed Plan", "goal": "Public goal", "source_ids": [proj_src["id"]]},
            [
                {"key": "t-ready", "content": "Held active task", "source_ids": [proj_src["id"]]},
                {"key": "t-blocked-ok", "content": "Allowed blocked", "depends_on": ["t-ready"], "source_ids": [proj_src["id"]]},
                {"key": "t-blocked-held", "content": "Held blocked", "depends_on": ["t-ready"], "source_ids": [conv_src["id"]]},
            ],
            "idem-r30-1",
            worktree=str(repo),
            activate=True,
        )
        t_ready = saved["tasks"][0]
        t_blocked_ok = saved["tasks"][1]
        t_blocked_held = saved["tasks"][2]
        with store.transaction() as tx:
            store._remember(
                tx,
                pid,
                {"id": t_ready["id"], "expected_version": t_ready["version"], "metadata": {"state": "needs_test"}, "expected_plan_version": saved["plan"]["version"]},
                [conv_src["id"]],
            )
            store._remember(
                tx,
                pid,
                {"id": t_blocked_held["id"], "expected_version": t_blocked_held["version"], "expected_plan_version": saved["plan"]["version"] + 1},
                [conv_src["id"]],
            )

        sm = SessionManager(store, store.settings)
        started = sm.prepare(pid, client="api", worktree=str(repo), held_classes=["conversation", "third_party"])
        app = create_app(store.settings, store=store, start_worker=False)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        with TestClient(app) as client:
            resp = client.post("/plans/next", json={"project": pid, "worktree": str(repo), "session_id": started["session_id"]}, headers=headers)
            assert resp.status_code == 200
            body = resp.json()

        assert body["plan"] is not None
        assert body["task"] is None
        assert body["reason"] == "blocked"
        assert [b["task_id"] for b in body["blocked"]] == [t_blocked_ok["id"]]
        assert body["blocked"][0]["dependency_ids"] == []
        assert body["held_back"]["records"] >= 2

        read_res = coding_read("next_task", body, frozenset({"conversation", "third_party"}), started["session_id"])
        assert read_res["task"] is None
        assert read_res["reason"] == "blocked"
        assert [b["task_id"] for b in read_res["blocked"]] == [t_blocked_ok["id"]]
        assert read_res["blocked"][0]["dependency_ids"] == []
        assert "dependency_sensitivities" not in read_res["blocked"][0]

        # Direct defensive fail-closed check on held plan & unannotated blocked entries in coding_read.
        held_direct = coding_read(
            "next_task",
            {
                "plan": {"id": "p-held", "version": 1, "sensitivity": "conversation"},
                "task": {"id": "t-ok", "version": 1, "sensitivity": "project"},
                "reason": "needs_test",
                "blocked": [{"task_id": t_blocked_held["id"], "dependency_ids": ["t-dep"], "reasons": ["waiting"]}],
            },
            frozenset({"conversation", "third_party"}),
            "sess-r30",
        )
        assert held_direct["plan"]["held_back"] is True
        assert held_direct["reason"] == "no_active_plan"
        assert held_direct["blocked"] == []

        fail_closed_blocked = coding_read(
            "next_task",
            {
                "plan": {"id": "p-ok", "version": 1, "sensitivity": "project"},
                "task": {"id": "t-held", "version": 1, "sensitivity": "conversation"},
                "reason": "needs_test",
                "blocked": [{"task_id": "t-raw", "dependency_ids": ["t-dep"], "reasons": ["waiting"]}],
            },
            frozenset({"conversation", "third_party"}),
            "sess-r30",
        )
        assert fail_closed_blocked["blocked"] == []
        assert fail_closed_blocked["reason"] == "no_ready_task"
    finally:
        store.close()


def test_index_project_reconciles_file_uri_relative_uri_and_file_kind_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#776: local file://, relative-URI, and kind='file' sources deactivate on edit/delete while keeping query budget."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {
        "p1.py": "ONE = 1\n",
        "p2.py": "TWO = 2\n",
        "doc.md": "# Doc v1\n",
        "f.py": "F = 4\n",
        "a.py": "A = 5\n",
    })
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r30-reconcile", repo)["id"]
        c_repo = canonical_disk_path(repo)
        index_project(store, pid)

        s_uri_meta = store.snapshot(pid, f"file://{c_repo / 'p1.py'}", "ONE = 1\n", "code", {"root": str(c_repo), "relative_path": "p1.py", "path": str(c_repo / "p1.py")})
        s_uri_bare = store.snapshot(pid, (c_repo / "p2.py").as_uri(), "TWO = 2\n", "code", {})
        s_rel_doc = store.snapshot(pid, "doc.md", "# Doc v1\n", "document", {"root": str(c_repo)})
        s_file_kind = store.snapshot(pid, str(c_repo / "f.py"), "F = 4\n", "file", {"root": str(c_repo), "relative_path": "f.py", "path": str(c_repo / "f.py")})
        s_note = store.snapshot(pid, "note://design", "Keep design stable", "document")
        s_two_slash = store.snapshot(pid, "file://a.py", "A = 5\n", "code", {})

        r1 = store.remember(pid, {"kind": "fact", "key": "r1", "content": "ONE is 1", "metadata": {"evidence": "ONE = 1"}}, [s_uri_meta["id"]])
        r2 = store.remember(pid, {"kind": "fact", "key": "r2", "content": "TWO is 2", "metadata": {"evidence": "TWO = 2"}}, [s_uri_bare["id"]])
        r3 = store.remember(pid, {"kind": "fact", "key": "r3", "content": "Doc v1", "metadata": {"evidence": "# Doc v1"}}, [s_rel_doc["id"]])
        r4 = store.remember(pid, {"kind": "fact", "key": "r4", "content": "F is 4", "metadata": {"evidence": "F = 4"}}, [s_file_kind["id"]])
        r_note = store.remember(pid, {"kind": "decision", "key": "rnote", "content": "Follow note"}, [s_note["id"]])
        r_two = store.remember(pid, {"kind": "fact", "key": "rtwo", "content": "Two slash"}, [s_two_slash["id"]])

        # Edit p1, p2, doc.md -> evidence_replaced after index_project.
        (repo / "p1.py").write_text("ONE = 10\n", encoding="utf-8", newline="\n")
        (repo / "p2.py").write_text("TWO = 20\n", encoding="utf-8", newline="\n")
        (repo / "doc.md").write_text("# Doc v2\n", encoding="utf-8", newline="\n")
        index_project(store, pid)

        recs = [store.client.find_one("records", {"id": rid}, required=True) for rid in (r1["id"], r2["id"], r3["id"], r4["id"], r_note["id"], r_two["id"])]
        ev_edit = evidence_states(store, pid, [r for r in recs if r is not None])
        assert ev_edit[r1["id"]]["evidence_state"] == "evidence_replaced"
        assert ev_edit[r2["id"]]["evidence_state"] == "evidence_replaced"
        assert ev_edit[r3["id"]]["evidence_state"] == "evidence_replaced"
        assert ev_edit[r_note["id"]]["evidence_state"] == "anchored"
        assert ev_edit[r_two["id"]]["evidence_state"] == "anchored"

        # Delete p2, doc.md, f.py -> orphaned after index_project; synthetic note:// & 2-slash remain current.
        (repo / "p2.py").unlink()
        (repo / "doc.md").unlink()
        (repo / "f.py").unlink()
        index_project(store, pid)

        ev_del = evidence_states(store, pid, [r for r in recs if r is not None])
        assert ev_del[r2["id"]]["evidence_state"] == "orphaned"
        assert ev_del[r3["id"]]["evidence_state"] == "orphaned"
        assert ev_del[r4["id"]]["evidence_state"] == "orphaned"
        assert store.get_source(s_note["id"])["is_current"] is True
        assert store.get_source(s_two_slash["id"])["is_current"] is True

        # Verify query-count ceiling holds for local indexed sources (same <= 6 bound).
        queries: list[str] = []
        for fn_name in ("find", "find_one", "count"):
            orig = getattr(store, fn_name)
            monkeypatch.setattr(store, fn_name, lambda *a, _orig=orig, **k: (queries.append(a[0]), _orig(*a, **k))[1])
        evidence_states(store, pid, [r for r in recs[:1] if r is not None])
        assert len(queries) <= 6
    finally:
        store.close()
