"""Release-gate Round 32 regression tests (#784-#789)."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.agent_tools_query import _KnowledgeQueryMixin
from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.memory.brief import build_brief
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_egress import ASK, Gate
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import _write_chunks, current_source, index_project
from cairnmind.service import create_app
from cairnmind.storage.inspector_graph import held as graph_held
from cairnmind.storage.sql import utc_now
from cairnmind.storage.storage_query import db_insert_document
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector


def _sqlite_store(
    tmp_path: Path,
    name: str = "db",
    *,
    token: str | None = None,
    remote_classes: list[str] | None = None,
) -> Store:
    data_dir = tmp_path / name
    settings = Settings(
        data_dir=data_dir,
        storage_backend="sqlite",
        token=token,
        memory_remote_classes=["project"] if remote_classes is None else list(remote_classes),
    )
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


def test_get_checks_enforces_project_held_beyond_limit_and_profile_source_id(tmp_path: Path) -> None:
    """#784: GET /checks enforces held_classes across verification_status, criteria, profile_source_id, and >100 runs."""
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "app.py": "VAL = 1\n",
            ".cairnmind/checks.toml": (
                '[checks.unit]\nargv = ["python3", "-c", "print(1)"]\n\n'
                '[checks.lint]\nargv = ["python3", "-c", "print(2)"]\n'
            ),
        },
    )
    store = _sqlite_store(tmp_path, token="test-token", remote_classes=["conversation"])
    try:
        pid = store.add_project("r32-checks", repo)["id"]
        c_repo = str(canonical_disk_path(repo))
        conv_src = store.snapshot(pid, "transcript://task-conv", "conversation task", "transcript")
        prof_src = store.snapshot(
            pid,
            (Path(c_repo) / ".cairnmind" / "checks.toml").as_uri(),
            "[checks.unit]\n",
            "check_profile",
            {"root": c_repo},
        )
        out_src = store.snapshot(
            pid,
            "check://out/1",
            "ok",
            "check_output",
            {"root": c_repo},
        )

        task = store.remember(
            pid,
            {
                "kind": "task",
                "key": "conv-task",
                "content": "Conversation task with checks",
                "metadata": {
                    "root": c_repo,
                    "state": "in_progress",
                    "requires_test": True,
                    "required_profiles": ["unit"],
                    "acceptance_criteria": ["UNIT_CRIT"],
                    "criterion_checks": {"UNIT_CRIT": "unit"},
                    "scope": ["secret_scope/*.py"],
                },
            },
            [conv_src["id"]],
        )
        tid = task["id"]

        with store.transaction() as tx:
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "run-old-001",
                    "project_id": pid,
                    "task_id": tid,
                    "profile_id": "unit",
                    "profile_source_id": prof_src["id"],
                    "worktree": c_repo,
                    "outcome": "completed",
                    "passed": True,
                    "returncode": 0,
                    "started_at": "2026-01-01T00:00:00Z",
                    "ended_at": "2026-01-01T00:00:01Z",
                    "source_ids": {},
                    "origin": "local_runner",
                },
            )
            for idx in range(105):
                db_insert_document(
                    tx,
                    "check_runs",
                    {
                        "id": f"run-new-{idx:03d}",
                        "project_id": pid,
                        "task_id": tid,
                        "profile_id": "lint",
                        "profile_source_id": prof_src["id"],
                        "worktree": c_repo,
                        "outcome": "completed",
                        "passed": True,
                        "returncode": 0,
                        "started_at": "2026-02-01T00:00:00Z",
                        "ended_at": f"2026-02-01T00:02:{idx:02d}Z" if idx < 60 else f"2026-02-01T00:03:{idx - 60:02d}Z",
                        "source_ids": {"stdout": out_src["id"]} if idx % 2 else {},
                        "origin": "local_runner",
                    },
                )

        sm = SessionManager(store, store.settings)
        hosted_sid = sm.prepare(
            pid,
            client="api",
            worktree=c_repo,
            held_classes=["project", "third_party"],
        )["session_id"]

        app = create_app(store.settings, store=store, start_worker=False)
        headers = {"Authorization": "Bearer test-token"}
        with TestClient(app) as client:
            res = client.get(
                "/checks",
                params={"project": pid, "task_id": tid, "worktree": c_repo, "session_id": hosted_sid},
                headers=headers,
            )
            assert res.status_code == 200
            body = res.json()
            assert body["checks"] == []
            verif = body["verification"]
            assert verif["status"] == "unknown"
            assert verif["run_ids"] == []
            assert "held back" in verif["reasons"][0].lower()
            assert "scope_drift" not in verif
            assert all(c["status"] == "machine_unknown" and c["run_id"] is None for c in verif["criteria"])
            assert "run-old-001" not in res.text
            assert body.get("held_back", {}).get("sources", 0) > 0

            res_list = client.get(
                "/checks",
                params={"project": pid, "worktree": c_repo, "session_id": hosted_sid},
                headers=headers,
            )
            assert res_list.status_code == 200
            assert res_list.json()["checks"] == []
            assert res_list.json().get("held_back", {}).get("sources", 0) > 0
    finally:
        store.close()


def test_knowledge_check_status_withholds_cross_worktree_imported_checks_when_project_held(tmp_path: Path) -> None:
    """#785: KnowledgeAgent._check_status does not leak cross-worktree portable_import or profile_source_id checks."""
    wt_a = tmp_path / "wt_a"
    wt_b = tmp_path / "wt_b"
    _init_git_repo(wt_a, {"a.py": "A = 1\n"})
    _init_git_repo(wt_b, {"b.py": "B = 1\n"})
    store = _sqlite_store(tmp_path, remote_classes=["conversation"])
    try:
        proj = store.add_project("r32-ask-check", wt_a)
        pid = proj["id"]
        store.add_project_root(pid, wt_b)
        c_a = str(canonical_disk_path(wt_a))
        c_b = str(canonical_disk_path(wt_b))

        conv_src = store.snapshot(pid, "transcript://task", "Conversation task", "transcript")
        prof_src = store.snapshot(pid, "check://profile/b", "[checks.unit]", "check_profile", {"root": c_b})
        task = store.remember(
            pid,
            {
                "kind": "task",
                "key": "global-conv-task",
                "content": "Global conversation task",
                "metadata": {"state": "in_progress"},
            },
            [conv_src["id"]],
        )
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "imp-run-wtb",
                    "project_id": pid,
                    "task_id": task["id"],
                    "profile_id": "unit",
                    "profile_source_id": prof_src["id"],
                    "worktree": c_b,
                    "outcome": "completed",
                    "passed": True,
                    "returncode": 0,
                    "started_at": utc_now(),
                    "ended_at": utc_now(),
                    "source_ids": {},
                    "origin": "portable_import",
                },
            )

        agent = KnowledgeAgent(store, store.settings)
        gate = Gate(store, frozenset({"project", "third_party"}))
        token = ASK.set(gate)
        try:
            out = _KnowledgeQueryMixin._check_status(agent, pid, task["id"], {}, worktree=c_a)
        finally:
            ASK.reset(token)

        assert out["status"] == "unknown"
        assert out["runs"] == []
        assert out["run_ids"] == []
        assert "imported machine checks" not in " ".join(out["reasons"]).lower()
        assert "held back" in out["reasons"][0].lower()
        assert gate.summary() is not None and gate.summary()["sources"] >= 1
    finally:
        store.close()


def test_brief_withholds_verification_and_commits_when_project_held(tmp_path: Path) -> None:
    """#786: build_brief / GET /brief withhold _verification, scope_drift, and _commits when project is held."""
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "app.py": "VAL = 1\n",
            ".cairnmind/checks.toml": '[checks.unit]\nargv = ["python3", "-c", "print(1)"]\n',
        },
    )
    (repo / "secret_dir").mkdir()
    (repo / "secret_dir" / "leak.py").write_text("SECRET = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "commit secret file")

    store = _sqlite_store(tmp_path, remote_classes=["conversation"])
    try:
        pid = store.add_project("r32-brief", repo)["id"]
        c_repo = str(canonical_disk_path(repo))
        conv_src = store.snapshot(pid, "transcript://brief-conv", "Conv step", "transcript")
        out_src = store.snapshot(pid, "check://out/brief", "ok", "check_output", {"root": c_repo})
        store.checkpoint(pid, {"summary": "Paused work"})
        step = store.remember(
            pid,
            {
                "kind": "task",
                "key": "active-conv-step",
                "content": "Active conversation step",
                "metadata": {
                    "root": c_repo,
                    "state": "in_progress",
                    "requires_test": True,
                    "scope": ["secret_dir/*.py"],
                },
            },
            [conv_src["id"]],
        )
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "brief-run-1",
                    "project_id": pid,
                    "task_id": step["id"],
                    "profile_id": "unit",
                    "worktree": c_repo,
                    "outcome": "completed",
                    "passed": False,
                    "returncode": 1,
                    "started_at": utc_now(),
                    "ended_at": utc_now(),
                    "source_ids": {"stdout": out_src["id"]},
                    "origin": "local_runner",
                },
            )

        out = build_brief(store, pid, c_repo, held_classes={"project", "third_party"})
        assert "Checks stale" not in out["text"]
        assert "Checks fresh" not in out["text"]
        assert "secret_dir" not in out["text"]
        assert "commit secret file" not in out["text"]
        assert out.get("held_back", {}).get("sources", 0) >= 1
    finally:
        store.close()


def test_retriever_and_inspector_fail_closed_on_unresolvable_uris_and_rootless_files(tmp_path: Path) -> None:
    """#787: Retriever and Inspector reject foreign scheme URIs, file:// with relative_path, and multi-root rootless files."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"local1.py": "LOCAL_1 = 1\n"})
    _init_git_repo(wt2, {"local2.py": "LOCAL_2 = 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r32-scope", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = str(canonical_disk_path(wt1))
        c_wt2 = str(canonical_disk_path(wt2))

        s_unc = store.snapshot(
            pid,
            "file://foreign-host/share/app.py",
            "UNIQUE_UNC_TOKEN_R32 = 1\n",
            "code",
            {"relative_path": "app.py"},
        )
        s_https = store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            "UNIQUE_HTTPS_TOKEN_R32 = 1\n",
            "code",
            {"relative_path": "app.py"},
        )
        s_rel = store.snapshot(pid, "app.py", "UNIQUE_REL_TOKEN_R32 = 1\n", "code", {})
        s_rel_rooted = store.snapshot(
            pid,
            "rooted_only_wt1.py",
            "UNIQUE_ROOTED_WT1_R32 = 1\n",
            "code",
            {"root": c_wt1},
        )
        s_two_multi = store.snapshot(pid, "file://b.py", "UNIQUE_TWO_MULTI_R32 = 1\n", "document", {})
        s_note = store.snapshot(pid, "note://design", "UNIQUE_NOTE_TOKEN_R32 = 1\n", "document", {})

        for row in (s_unc, s_https, s_rel, s_rel_rooted, s_two_multi, s_note):
            _write_chunks(store, pid, row["id"], row["content"])

        retriever = Retriever(store, store.settings)
        inspector = Inspector(store)

        for target_wt in (c_wt1, c_wt2):
            for bad in (s_unc, s_https, s_rel, s_two_multi):
                assert retriever.source_in_scope(bad, pid, worktree=target_wt) is False
            assert retriever.source_in_scope(s_note, pid, worktree=target_wt) is True
            assert retriever.source_in_scope(s_rel_rooted, pid, worktree=target_wt) is (target_wt == c_wt1)

            assert retriever.search(pid, "UNIQUE_UNC_TOKEN_R32", worktree=target_wt) == []
            assert retriever.search(pid, "UNIQUE_HTTPS_TOKEN_R32", worktree=target_wt) == []
            assert retriever.search(pid, "UNIQUE_REL_TOKEN_R32", worktree=target_wt) == []
            assert retriever.search(pid, "UNIQUE_TWO_MULTI_R32", worktree=target_wt) == []
            assert retriever.search(pid, "UNIQUE_NOTE_TOKEN_R32", worktree=target_wt)

            page = inspector.page("sources", pid, worktree=target_wt)
            page_ids = {item["id"] for item in page["items"]}
            for bad in (s_unc, s_https, s_rel, s_two_multi):
                assert bad["id"] not in page_ids
            assert s_note["id"] in page_ids
            assert (s_rel_rooted["id"] in page_ids) is (target_wt == c_wt1)

            graph_paged = inspector.graph(pid, worktree=target_wt)
            graph_full = inspector.graph(pid, worktree=target_wt, _full=True)
            node_ids_paged = {n["id"] for n in graph_paged["nodes"]}
            node_ids_full = {n["id"] for n in graph_full["nodes"]}
            for bad in (s_unc, s_https, s_rel, s_two_multi):
                assert f"source:{bad['id']}" not in node_ids_paged
                assert f"source:{bad['id']}" not in node_ids_full
            assert (f"source:{s_rel_rooted['id']}" in node_ids_paged) is (target_wt == c_wt1)
            assert (f"source:{s_rel_rooted['id']}" in node_ids_full) is (target_wt == c_wt1)

        scope = inspector._scope(pid, c_wt1)
        assert graph_held(inspector, scope) is None
    finally:
        store.close()


def test_current_source_rejects_relative_path_fallback_for_non_file_schemes(tmp_path: Path) -> None:
    """#788: current_source ignores relative_path/evidence_ref/portable_ref on non-file URI schemes."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"other.py": "OK = 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r32-uri", repo)["id"]
        s_https_rel = store.snapshot(
            pid,
            "https://example.invalid/repo/app.py",
            "REMOTE = 1\n",
            "code",
            {"relative_path": "app.py"},
        )
        s_https_ev = store.snapshot(
            pid,
            "https://example.invalid/repo/ev.py",
            "REMOTE_EV = 1\n",
            "code",
            {"evidence_ref": {"file_path": "app.py", "sha256": "0" * 64}},
        )
        s_note = store.snapshot(pid, "note://design", "Design note", "document", {})

        for src in (s_https_rel, s_https_ev, s_note):
            cur = current_source(store, src["id"])
            assert cur["id"] == src["id"]
            assert cur["is_current"] is True
            assert not cur.get("deleted")

        # Even if a same-named local file exists on disk with different content, non-file scheme is not swapped.
        (repo / "app.py").write_text("LOCAL_ONLY = 999\n", encoding="utf-8", newline="\n")
        index_project(store, pid)
        for src in (s_https_rel, s_https_ev):
            cur_after = current_source(store, src["id"])
            assert cur_after["id"] == src["id"]
            assert cur_after["content"] == src["content"]
            assert cur_after["is_current"] is True
    finally:
        store.close()


def test_evidence_current_for_scopes_rootless_relative_file_sources(tmp_path: Path) -> None:
    """#789: evidence_states does not resolve rootless or empty-URI relative file sources from another worktree."""
    src_repo = tmp_path / "src_repo"
    _init_git_repo(
        src_repo,
        {
            "app.py": "def compute():\n    return 1\n",
            "other.py": "X = 1\n",
        },
    )
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"other.py": "X = 1\n"})
    _init_git_repo(wt2, {"app.py": "def compute():\n    return 2\n"})

    body_v1 = hashlib.sha256(b"def compute():\n    return 1\n").hexdigest()

    src_store = _sqlite_store(tmp_path, "src_db")
    try:
        src_pid = src_store.add_project("r32-ev-proj", src_repo)["id"]
        s_rel = src_store.snapshot(src_pid, "app.py", "def compute():\n    return 1\n", "code", {})
        anchor = {
            "path": "app.py",
            "symbol": "compute",
            "kind": "function",
            "body_hash": body_v1,
        }
        with src_store.transaction() as tx:
            rec_imp = src_store._remember(
                tx,
                src_pid,
                {"kind": "fact", "key": "imp-compute", "content": "compute returns 1"},
                [s_rel["id"]],
                symbol_anchor=anchor,
            )
        exported = MemoryManager(src_store).snapshot(src_pid, worktree=src_repo, profile="team")
    finally:
        src_store.close()

    dst_store = _sqlite_store(tmp_path, "dst_db")
    try:
        imp = MemoryManager(dst_store).import_snapshot(Path(exported["path"]), wt1)
        dst_pid = imp["project"]["id"]
        dst_store.add_project_root(dst_pid, wt2)
        index_project(dst_store, dst_pid)

        s_nonimp = dst_store.snapshot(dst_pid, "app.py", "def compute():\n    return 1\n", "code", {})
        dst_store.update_where(
            "sources",
            set_fields={"is_current": False},
            remove_fields=["current_key"],
            where={"id": s_nonimp["id"]},
        )
        s_empty_uri_id = "src-empty-uri-r32"
        s_empty_uri_rooted_id = "src-empty-uri-rooted-r32"
        empty_sha = hashlib.sha256(b"def compute():\n    return 1\n").hexdigest()
        with dst_store.transaction() as tx:
            db_insert_document(
                tx,
                "sources",
                {
                    "id": s_empty_uri_id,
                    "project_id": dst_pid,
                    "kind": "code",
                    "uri": "",
                    "sha256": empty_sha,
                    "content": "def compute():\n    return 1\n",
                    "created_at": utc_now(),
                    "is_current": False,
                    "metadata": {"relative_path": "app.py"},
                },
            )
            db_insert_document(
                tx,
                "sources",
                {
                    "id": s_empty_uri_rooted_id,
                    "project_id": dst_pid,
                    "kind": "code",
                    "uri": "",
                    "sha256": empty_sha,
                    "content": "def compute():\n    return 1\n",
                    "created_at": utc_now(),
                    "is_current": False,
                    "metadata": {"root": str(canonical_disk_path(wt1)), "relative_path": "app.py"},
                },
            )
        with dst_store.transaction() as tx:
            rec_nonimp = dst_store._remember(
                tx,
                dst_pid,
                {"kind": "fact", "key": "nonimp-compute", "content": "non-imported rootless compute returns 1"},
                [s_nonimp["id"]],
                symbol_anchor=anchor,
            )
            rec_empty = dst_store._remember(
                tx,
                dst_pid,
                {"kind": "fact", "key": "empty-uri-compute", "content": "empty URI compute returns 1"},
                [s_empty_uri_id],
                symbol_anchor=anchor,
            )
            rec_empty_rooted = dst_store._remember(
                tx,
                dst_pid,
                {"kind": "fact", "key": "empty-uri-rooted-compute", "content": "empty URI rooted compute returns 1"},
                [s_empty_uri_rooted_id],
                symbol_anchor=anchor,
            )

        imp_row = dst_store.client.find_one("records", {"id": rec_imp["id"]}, required=True)
        nonimp_row = dst_store.client.find_one("records", {"id": rec_nonimp["id"]}, required=True)
        empty_row = dst_store.client.find_one("records", {"id": rec_empty["id"]}, required=True)
        empty_rooted_row = dst_store.client.find_one("records", {"id": rec_empty_rooted["id"]}, required=True)
        assert imp_row is not None and nonimp_row is not None and empty_row is not None and empty_rooted_row is not None

        states = evidence_states(dst_store, dst_pid, [imp_row, nonimp_row, empty_row, empty_rooted_row])
        for rec in (rec_imp, rec_nonimp, rec_empty, rec_empty_rooted):
            assert states[rec["id"]]["evidence_state"] == "orphaned"
            assert states[rec["id"]]["symbol_state"] == "symbol_gone"
    finally:
        dst_store.close()
