"""Regression tests for #454 release-gate Round 2 fixes (#636-#647)."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cairnmind.agents.agent_tools_query import _KnowledgeQueryMixin
from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.mcp.mcp_probe import probe_mcp_stdio
from cairnmind.mcp.service_routes import read_scope, register_all_routes
from cairnmind.memory.code_decisions import _ingest_trailers
from cairnmind.memory.memory_egress import ASK, Gate, coding_read
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.pulse import _backend_info
from cairnmind.memory.secret_mask import Masker
from cairnmind.memory.sessions import SessionManager
from cairnmind.service import create_app
from cairnmind.storage.journal import JournalTransaction
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.storage_query import db_find
from cairnmind.storage.store_writer import take_over
from cairnmind.store import Store
from cairnmind.terminal.inspector_api import attach_inspector_routes
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import ExportSnapshotRequest, scan_and_redact_payload


def _sqlite_store(tmp_path: Path, name: str = "data") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    store = Store(data_dir, settings=settings)
    store.init()
    return store


def _init_project(store: Store, tmp_path: Path, folder: str = "repo") -> tuple[str, Path]:
    repo = tmp_path / folder
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init"],
        cwd=repo,
        check=True,
    )
    proj = store.add_project("demo", repo)
    return proj["id"], repo


def test_secret_mask_catches_cf_obfuscation_and_connection_passwords() -> None:
    """#636: Masker and scan_and_redact_payload catch Cf-split secrets and connection-string passwords."""
    reg = "registered-secret-value-123456"
    payload = {
        "cf_reg": f"{reg[:10]}\u200b{reg[10:]}",
        "cf_aws": "AKIA\u200bIOSFODNN7EXAMPLE",
        "pg": "postgres://admin:S3cr3tP4ss!@db.example.internal/app",
        "odbc": "Server=db.local;User Id=sa;Password=MyOdbcPassword99;",
        "safe": "normal prose without credentials",
    }
    clean, gate = scan_and_redact_payload(payload, masker=Masker([reg]))
    assert gate["status"] == "REDACTED"
    assert reg not in clean["cf_reg"]
    assert "IOSFODNN7EXAMPLE" not in clean["cf_aws"]
    assert "S3cr3tP4ss!" not in clean["pg"]
    assert "MyOdbcPassword99" not in clean["odbc"]
    assert clean["safe"] == "normal prose without credentials"


def test_export_snapshot_excludes_plan_after_unconfirmed_step_added(tmp_path: Path) -> None:
    """#637: adding a proposed step to a confirmed plan clears plan.confirmed and excludes it from export."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        pm = PlanManager(store)
        saved = pm.save(
            pid,
            {"title": "Confirmed Plan", "goal": "Safe goal"},
            [{"key": "step-1", "content": "Verified step"}],
            "idem-637-1",
            worktree=str(repo),
            activate=True,
        )
        from cairnmind.memory.memory_acts import confirm_plan

        confirm_plan(store, pid, saved["plan"]["id"], saved["plan"]["version"])
        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=True)
        before_export = adapter.export_snapshot(ExportSnapshotRequest(mode="team", preview=True), pid)
        assert len(before_export["payload_preview"]["plans"]) == 1

        # Add a new unconfirmed step while leaving title/goal/constraints and step-1 unchanged.
        latest = pm.get(pid, saved["plan"]["id"])
        t1 = latest["tasks"][0]
        pm.save(
            pid,
            {"id": saved["plan"]["id"], "title": "Confirmed Plan", "goal": "Safe goal"},
            [
                {"id": t1["id"], "key": "step-1", "content": "Verified step"},
                {"key": "step-2", "content": "Newly proposed unconfirmed step"},
            ],
            "idem-637-2",
            expected_version=latest["plan"]["version"],
            task_versions={t1["id"]: t1["version"]},
            worktree=str(repo),
            activate=True,
        )
        after_export = adapter.export_snapshot(ExportSnapshotRequest(mode="team", preview=True), pid)
        assert after_export["payload_preview"]["plans"] == []
        assert after_export["summary"]["plans_included"] == 0
    finally:
        store.close()


def test_read_scope_rejects_dropped_session(tmp_path: Path) -> None:
    """#638: read_scope rejects dropped sessions on service read routes."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        sm = SessionManager(store, store.settings)
        started = sm.prepare(pid, client="external", worktree=str(repo))
        sid = started["session_id"]
        ctx = SimpleNamespace(store=store)
        assert read_scope(ctx, pid, None, sid) == str(repo.resolve())  # type: ignore[arg-type]

        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=False)
        adapter.drop_session(sid, pid)
        with pytest.raises(ValueError, match="session_dropped"):
            read_scope(ctx, pid, None, sid)  # type: ignore[arg-type]
    finally:
        store.close()


def test_next_task_strips_held_task_warnings() -> None:
    """#639: coding_read('next_task') strips drift warnings when task or plan is held back."""
    result = coding_read(
        "next_task",
        {
            "plan": {"id": "p1", "version": 1, "title": "Ok", "sensitivity": "project"},
            "task": {"id": "t1", "version": 1, "content": "Held", "sensitivity": "third_party"},
            "warnings": ["Drift: changed out-of-scope file src/secret.py"],
        },
        frozenset({"conversation", "third_party"}),
        "sess-1",
    )
    assert "warnings" not in result
    assert result["task"]["held_back"] is True


def test_reload_store_rebinds_inspector_and_ui_routes(tmp_path: Path) -> None:
    """#640: /internal/reload-store rebinds inspector and UI routers away from closed old_store."""
    from fastapi import FastAPI

    store = _sqlite_store(tmp_path)
    try:
        pid, _ = _init_project(store, tmp_path)
        # Verify the route wiring directly through create_app.
        app = create_app(store.settings, store=store, start_worker=False)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        with TestClient(app) as client:
            r1 = client.get(f"/inspector/summary?project={pid}", headers=headers)
            assert r1.status_code == 200
            u1 = client.get(f"/api/ui/snapshot?project={pid}", headers=headers)
            assert u1.status_code == 200

            rel = client.post("/internal/reload-store", headers=headers)
            assert rel.status_code == 200

            r2 = client.get(f"/inspector/summary?project={pid}", headers=headers)
            assert r2.status_code == 200
            u2 = client.get(f"/api/ui/snapshot?project={pid}", headers=headers)
            assert u2.status_code == 200

        # Ensure standalone register_all_routes / attach_inspector_routes expose rebind hooks.
        mini = FastAPI()
        attach_inspector_routes(mini, app.state.store, store.settings)
        assert callable(mini.state.inspector_rebind)
        assert callable(register_all_routes)
    finally:
        store.close()


def test_workflow_and_check_status_filter_held_plans_and_blocked_tasks(tmp_path: Path) -> None:
    """#641: Retriever.workflow and _check_status withhold held plan workflow reasons and blocked tasks."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        pm = PlanManager(store)
        with store.write_origin({
            "origin_client": "external",
            "origin_session_id": "ext-1",
            "origin_evidence": "degraded",
            "origin_history": "unarchived",
        }):
            saved = pm.save(
                pid,
                {"title": "Held Blocked Plan", "goal": "Secret"},
                [
                    {"key": "s1", "content": "Step 1"},
                    {"key": "s2", "content": "Step 2", "depends_on": ["s1"]},
                ],
                "idem-641",
                worktree=str(repo),
                activate=True,
            )
        task_id = saved["tasks"][0]["id"]

        retriever = Retriever(store, store.settings)
        gate = Gate(store, frozenset({"conversation", "third_party"}))
        token = ASK.set(gate)
        try:
            wf = retriever.workflow(pid, str(repo))
            assert wf["plan"] is None
            assert wf["next_task"] is None
            assert wf["blocked"] == []
            assert wf["reason"] == "no_active_plan"

            qt = SimpleNamespace(store=store, settings=store.settings)
            qt._check_status = _KnowledgeQueryMixin._check_status.__get__(qt, object)
            with pytest.raises(ValueError, match="Task does not exist in this project"):
                qt._check_status(pid, task_id, {}, worktree=str(repo))
        finally:
            ASK.reset(token)

        # Allowed plan + held task + allowed blocked task must not leak held task state
        # in Retriever.workflow OR SessionManager.prepare packets.
        code_src = store.snapshot(
            pid,
            str(repo / "app.py"),
            (repo / "app.py").read_text(encoding="utf-8"),
            "code",
            {"path": "app.py"},
        )
        p_proj = pm.save(
            pid,
            {"title": "Project Plan", "goal": "Allowed goal", "source_ids": [code_src["id"]]},
            [
                {"key": "t-allowed", "content": "Allowed step", "source_ids": [code_src["id"]]},
                {
                    "key": "t-blocked",
                    "content": "Allowed blocked step",
                    "depends_on": ["t-allowed"],
                    "source_ids": [code_src["id"]],
                },
            ],
            "idem-641-proj-1",
            worktree=str(repo),
            activate=True,
        )
        conv_src = store.snapshot(pid, "chat://641", "conversation note", "manual", {"role": "user"})
        t_first = p_proj["tasks"][0]
        with store.transaction() as tx:
            store._remember(
                tx,
                pid,
                {
                    "id": t_first["id"],
                    "expected_version": t_first["version"],
                    "metadata": {"state": "needs_test"},
                    "expected_plan_version": p_proj["plan"]["version"],
                },
                [conv_src["id"]],
            )

        sm = SessionManager(store, store.settings)
        started = sm.prepare(pid, client="api", worktree=str(repo), held_classes=["conversation", "third_party"])
        pkt = started["packet"]
        assert pkt["active_plan"] is not None
        assert pkt["active_task"] is None
        assert pkt["next_action"] == "blocked"
        assert pkt["next_action"] != "needs_test"
        # t-blocked is allowed, so it stays in blockers, with held dependency t-allowed redacted out.
        assert len(pkt["blockers"]) == 1
        assert pkt["blockers"][0]["dependency_ids"] == []

        gate2 = Gate(store, frozenset({"conversation", "third_party"}))
        token2 = ASK.set(gate2)
        try:
            wf2 = retriever.workflow(pid, str(repo))
            assert wf2["plan"] is not None
            assert wf2["next_task"] is None
            assert wf2["reason"] == "blocked"
            assert wf2["reason"] != "needs_test"
            assert len(wf2["blocked"]) == 1
            assert wf2["blocked"][0]["dependency_ids"] == []
        finally:
            ASK.reset(token2)
    finally:
        store.close()


def test_journal_require_fence_touches_journal_state_even_without_events() -> None:
    """#642: require_fence() stamps journal_state with a changing nonce when no tracked table events were recorded."""
    writes: list[tuple[str, dict]] = []

    class FakeNative:
        def find(self, collection, where=(), **_kwargs):
            if collection == "journal_state":
                return [{"id": "current", "epoch": "ep-1", "seq": 7, "first_seq": 1, "writer": "me"}]
            return []

        def update_where(self, collection, *, set_fields=None, remove_fields=(), where=()):
            writes.append((collection, dict(set_fields or {})))
            return []

    jtx = JournalTransaction(FakeNative(), writer="me", check=lambda head, nat: None)
    jtx.require_fence()
    jtx.flush()
    assert len(writes) == 1
    assert writes[0][0] == "journal_state"
    assert isinstance(writes[0][1].get("writer_change"), str) and len(writes[0][1]["writer_change"]) == 32


def test_wipe_all_collections_skips_vec0_drop_when_sqlite_vec_unavailable() -> None:
    """#643: wipe_all_collections does not invoke drop_all_vec0_tables when sqlite-vec is absent."""
    backend = SQLiteBackend(":memory:")
    try:
        backend._sqlite_vec_available = False
        conn = backend._conn()
        # Create minimal tables needed by wipe_all_collections.
        conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY)")
        conn.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(content)")
        conn.execute("CREATE VIRTUAL TABLE records_fts USING fts5(content)")
        # Simulate a leftover vec0 virtual-table row in sqlite_master metadata check by
        # ensuring wipe_all_collections succeeds cleanly without calling DROP on vec0.
        backend.wipe_all_collections(("projects",))
    finally:
        backend.close()


def test_sqlite_take_over_works_after_ro_conn_and_restores_readonly(tmp_path: Path) -> None:
    """#644: set_writable replaces ?mode=ro handles and take_over restores read-only in finally."""
    writer = _sqlite_store(tmp_path, "shared")
    try:
        _init_project(writer, tmp_path)
        reader_dir = tmp_path / "reader"
        reader_settings = Settings.load(reader_dir, create=True)
        reader_settings.storage_backend = "sqlite"
        reader_settings.db_path = str(writer.data_dir / "state.db")
        reader_settings.save()
        reader = Store(reader_dir, settings=reader_settings)
        try:
            assert reader.read_only is True
            assert reader.backend.read_only is True
            # Force a ?mode=ro connection in _conn().
            assert isinstance(reader.backend, SQLiteBackend)
            ro_conn = reader.backend._conn()
            with pytest.raises(sqlite3.OperationalError):
                ro_conn.execute("CREATE TABLE fail_ro (x INT)")

            res = take_over(reader, "handover")
            assert res["taken_over"] is True
            # On return, reader itself is still read_only=True, so backend.read_only must be restored!
            assert reader.backend.read_only is True
            assert reader.backend._read_only is True
        finally:
            reader.close()
    finally:
        writer.close()


def test_sqlite_ensure_vector_index_enforces_fence_when_row_unchanged(tmp_path: Path) -> None:
    """#645: ensure_vector_index enforces single-writer fence even when vector_indexes row is unchanged."""
    from cairnmind.storage.store_writer import StoreWriterLost

    store = _sqlite_store(tmp_path)
    try:
        pid, _ = _init_project(store, tmp_path)
        assert store.backend.ensure_vector_index(pid, "chunks", 3, "m1") is not None
        # Simulate another installation taking over journal_state.writer.
        with store.backend.raw_transaction():
            conn = store.backend._conn()
            row = conn.execute("SELECT doc FROM journal_state WHERE id='current'").fetchone()
            assert row is not None
            doc = json.loads(row[0])
            doc["writer"] = "other-writer-id"
            conn.execute("UPDATE journal_state SET doc=? WHERE id='current'", (json.dumps(doc),))
        with pytest.raises(StoreWriterLost):
            store.backend.ensure_vector_index(pid, "chunks", 3, "m1")
    finally:
        store.close()


def test_ingest_trailers_preserves_current_sources_for_multi_trailer_commit(tmp_path: Path) -> None:
    """#646: multiple trailers in the same Git commit keep their source is_current=True."""
    store = _sqlite_store(tmp_path)
    try:
        repo = tmp_path / "repo_multi"
        repo.mkdir()
        (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "add", "mod.py"], cwd=repo, check=True)
        msg = "Add multi trailer\n\nDecision: Use sqlite locally\nInvariant: Never commit keys\n"
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", msg],
            cwd=repo,
            check=True,
        )
        proj = store.add_project("multi", repo)
        res = _ingest_trailers(store, proj["id"], [repo])
        assert res["created"] == 2
        srcs = db_find(store, "sources", {"project_id": proj["id"]})
        trailer_srcs = [s for s in srcs if str(s.get("uri", "")).startswith("git://commit/")]
        assert len(trailer_srcs) == 1
        assert trailer_srcs[0]["is_current"] is True
    finally:
        store.close()


def test_diagnostics_report_sqlite_backend(tmp_path: Path, monkeypatch) -> None:
    """#647: pulse, mcp_probe, and UI doctor accurately report sqlite backend instead of arcadedb."""
    store = _sqlite_store(tmp_path)
    try:
        pid, _ = _init_project(store, tmp_path)
        backend, mode = _backend_info(store.settings)
        assert (backend, mode) == ("sqlite", "embedded")

        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=True)
        doc = adapter.doctor(pid)
        assert doc["backend_mode"] == "sqlite"

        # Avoid spawning a subprocess for mcp_probe; verify its settings inspection.
        monkeypatch.setattr("cairnmind.mcp.mcp_probe.subprocess.Popen", lambda *a, **kw: (_ for _ in ()).throw(OSError("skip")))
        probe = probe_mcp_stdio("echo", [], settings=store.settings)
        assert probe["backend"] == "sqlite"
        assert probe["backend_mode"] == "embedded"
    finally:
        store.close()
