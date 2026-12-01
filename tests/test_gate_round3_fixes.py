"""Regression tests for #454 release-gate Round 3 fixes (#649-#655)."""
from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from cairnmind.config import Settings
from cairnmind.mcp.service_routes import register_all_routes
from cairnmind.memory.memory_egress import coding_held_classes
from cairnmind.memory.memory_models import profile as model_profile
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.secret_mask import Masker
from cairnmind.memory.sessions import SessionManager
from cairnmind.service import create_app
from cairnmind.storage import migration, migration_messages
from cairnmind.storage.migration import MigrationRefused, _migration_row_transform
from cairnmind.storage.restore_claims import BackupClaims
from cairnmind.storage.said import Said
from cairnmind.storage.sql import utc_now
from cairnmind.storage.storage_query import db_insert_document
from cairnmind.storage.store_readonly import StoreNotReady
from cairnmind.store import Store
from cairnmind.terminal.terminal_i18n import tr_said
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.mock_state import MockUiState
from cairnmind.ui.schemas import SimulateConflictRequest, SimulateFileEditRequest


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


def test_file_context_masks_multiline_private_key_across_full_and_partial_windows(tmp_path: Path) -> None:
    """#649: multi-line private key body lines are redacted across full and mid-block line windows."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
        end = "-----END " + "RSA PRIVATE KEY-----"
        body1 = "MIIEowIBAAKCAQEA7V5k9Qm3xLz8Wp2Nr4Yt6Uv1Xz9AbCdEfGhIjKlMnOpQrSt"
        body2 = "UvWxYz0123456789+/AaBbCcDdEeFfGgHhIiJjKkLlMmNnOoPpQqRrSsTtUuVvWw"
        (repo / "notes.py").write_text(
            "\n".join(["BEFORE_OK = True", begin, body1, body2, end, "AFTER_OK = True"]),
            encoding="utf-8",
        )
        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=True)

        full_ctx = adapter.file_context("notes.py", 1, 10, pid)
        assert [row["number"] for row in full_ctx["lines"]] == [1, 2, 3, 4, 5, 6]
        assert full_ctx["lines"][0]["text"] == "BEFORE_OK = True"
        assert full_ctx["lines"][5]["text"] == "AFTER_OK = True"
        joined_full = "\n".join(row["text"] for row in full_ctx["lines"])
        assert begin not in joined_full and body1 not in joined_full and body2 not in joined_full and end not in joined_full

        mid_ctx = adapter.file_context("notes.py", 3, 4, pid)
        assert [row["number"] for row in mid_ctx["lines"]] == [3, 4]
        assert all(row["text"] == "[REDACTED]" for row in mid_ctx["lines"])

        assert Masker().mask_lines(["safe", begin, body1, end], start=1, end=3) == ["[REDACTED]", "[REDACTED]"]
    finally:
        store.close()


def test_mock_simulation_routes_enforce_read_only_mode(tmp_path: Path) -> None:
    """#650: simulate-conflict and simulate-file-edit refuse writes when UI routes are read-only."""
    bus = UiEventBus()
    state = MockUiState(bus, read_only=True)
    with pytest.raises(HTTPException) as conflict_exc:
        state.simulate_conflict(SimulateConflictRequest(plan_id="pln-1", client="external"))
    assert conflict_exc.value.status_code == 403
    with pytest.raises(HTTPException) as edit_exc:
        state.simulate_file_edit(SimulateFileEditRequest(file_path="src/auth/login.py"))
    assert edit_exc.value.status_code == 403

    store = _sqlite_store(tmp_path)
    try:
        pid, _ = _init_project(store, tmp_path)
        app = create_app(store.settings, store=store, start_worker=False)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        events_before = app.state.ui_event_bus._seq
        with TestClient(app) as client:
            r1 = client.post(
                f"/api/ui/mock/simulate-conflict?mock=1&project={pid}",
                json={"plan_id": "pln-checkout-auth", "client": "external"},
                headers=headers,
            )
            assert r1.status_code == 403
            r2 = client.post(
                f"/api/ui/mock/simulate-file-edit?mock=1&project={pid}",
                json={"file_path": "src/auth/login.py"},
                headers=headers,
            )
            assert r2.status_code == 403
        assert app.state.ui_event_bus._seq == events_before
    finally:
        store.close()


def test_get_checks_enforces_session_held_classes(tmp_path: Path) -> None:
    """#651: GET /checks hides held-class tasks, criteria, scope, and check runs from hosted sessions."""
    store = _sqlite_store(tmp_path)
    try:
        pid, repo = _init_project(store, tmp_path)
        (repo / ".cairnmind").mkdir(exist_ok=True)
        (repo / ".cairnmind" / "checks.toml").write_text(
            '[unit]\ncommand = "python3 -c \'print(1)\'"\n',
            encoding="utf-8",
        )
        held_src_id = "src-transcript-651"
        proj_src_id = "src-project-651"
        run_held_src_id = "src-run-held-651"
        now = utc_now()
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "sources",
                {
                    "id": held_src_id,
                    "project_id": pid,
                    "kind": "agent_transcript",
                    "uri": "transcript://held",
                    "sha256": "1" * 64,
                    "created_at": now,
                    "is_current": True,
                    "metadata": {"sensitivity": "conversation"},
                },
            )
            db_insert_document(
                tx,
                "sources",
                {
                    "id": run_held_src_id,
                    "project_id": pid,
                    "kind": "agent_transcript",
                    "uri": "transcript://run-held",
                    "sha256": "2" * 64,
                    "created_at": now,
                    "is_current": True,
                    "metadata": {"sensitivity": "third_party"},
                },
            )
            db_insert_document(
                tx,
                "sources",
                {
                    "id": proj_src_id,
                    "project_id": pid,
                    "kind": "file",
                    "uri": "repo://app.py",
                    "sha256": "3" * 64,
                    "created_at": now,
                    "is_current": True,
                    "metadata": {"sensitivity": "project"},
                },
            )

        pm = PlanManager(store)
        with store.write_origin({
            "origin_client": "external",
            "origin_session_id": "ext-651",
            "origin_evidence": "degraded",
            "origin_history": "unarchived",
        }):
            held_plan = pm.save(
                pid,
                {"title": "Held Plan", "goal": "Secret held goal"},
                [{
                    "key": "held-step",
                    "content": "Sensitive conversation step",
                    "metadata": {
                        "requires_test": True,
                        "acceptance_criteria": ["SECRET_CRITERION_TOKEN_651"],
                        "criterion_checks": {"SECRET_CRITERION_TOKEN_651": "unit"},
                        "scope": ["secret_dir/*.py"],
                    },
                }],
                "idem-651-held",
                worktree=str(repo),
            )
        with store.write_origin(None):
            proj_plan = pm.save(
                pid,
                {"title": "Project Plan", "goal": "Allowed goal"},
                [{
                    "key": "proj-step",
                    "content": "Project code step",
                    "metadata": {
                        "requires_test": True,
                        "acceptance_criteria": ["PUBLIC_CRITERION_OK"],
                        "criterion_checks": {"PUBLIC_CRITERION_OK": "unit"},
                    },
                }],
                "idem-651-proj",
                worktree=str(repo),
            )
        held_task_id = held_plan["tasks"][0]["id"]
        proj_task_id = proj_plan["tasks"][0]["id"]

        with store.transaction() as tx:
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "chk-held-651",
                    "project_id": pid,
                    "task_id": held_task_id,
                    "profile_id": "unit",
                    "worktree": str(repo),
                    "outcome": "passed",
                    "passed": True,
                    "returncode": 0,
                    "started_at": now,
                    "ended_at": now,
                    "source_ids": {},
                    "reasons": ["SECRET_RUN_REASON_651"],
                },
            )
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "chk-proj-hidden-src-651",
                    "project_id": pid,
                    "task_id": proj_task_id,
                    "profile_id": "unit",
                    "worktree": str(repo),
                    "outcome": "passed",
                    "passed": True,
                    "returncode": 0,
                    "started_at": now,
                    "ended_at": now,
                    "source_ids": {"stdout": run_held_src_id},
                    "reasons": ["HIDDEN_RUN_STDOUT_651"],
                },
            )
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "chk-proj-malformed-src-651",
                    "project_id": pid,
                    "task_id": proj_task_id,
                    "profile_id": "unit",
                    "worktree": str(repo),
                    "outcome": "passed",
                    "passed": True,
                    "returncode": 0,
                    "started_at": now,
                    "ended_at": now,
                    "source_ids": ["not-a-mapping"],
                    "reasons": ["MALFORMED_RUN_651"],
                },
            )
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "chk-proj-ok-651",
                    "project_id": pid,
                    "task_id": proj_task_id,
                    "profile_id": "unit",
                    "worktree": str(repo),
                    "outcome": "passed",
                    "passed": True,
                    "returncode": 0,
                    "started_at": now,
                    "ended_at": now,
                    "source_ids": {"stdout": proj_src_id},
                    "reasons": ["PUBLIC_RUN_OK"],
                },
            )

        sm = SessionManager(store, store.settings)
        hosted_held = coding_held_classes(
            store.settings,
            "api",
            model_profile(store.settings, "chat") or {"base_url": "https://api.example.com/v1"},
        )
        assert "conversation" in hosted_held
        sess = sm.prepare(pid, "api", str(repo), session_id="hosted-651", held_classes=hosted_held)

        app = create_app(store.settings, store=store, start_worker=False)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        with TestClient(app) as client:
            r_held = client.get(
                "/checks",
                params={"project": pid, "task_id": held_task_id, "session_id": sess["session_id"]},
                headers=headers,
            )
            assert r_held.status_code == 400
            assert r_held.json()["detail"] == "Task does not exist in this project"
            assert "SECRET_CRITERION_TOKEN_651" not in r_held.text
            assert "secret_dir" not in r_held.text

            r_list = client.get(
                "/checks",
                params={"project": pid, "session_id": sess["session_id"]},
                headers=headers,
            )
            assert r_list.status_code == 200
            returned_ids = [row["id"] for row in r_list.json()["checks"]]
            assert returned_ids == ["chk-proj-ok-651"]

            r_proj = client.get(
                "/checks",
                params={"project": pid, "task_id": proj_task_id, "session_id": sess["session_id"]},
                headers=headers,
            )
            assert r_proj.status_code == 200
            proj_body = r_proj.json()
            assert [row["id"] for row in proj_body["checks"]] == ["chk-proj-ok-651"]
            assert "chk-proj-hidden-src-651" not in proj_body["verification"].get("run_ids", [])
            assert "chk-proj-malformed-src-651" not in proj_body["verification"].get("run_ids", [])
            assert any(c["text"] == "PUBLIC_CRITERION_OK" for c in proj_body["verification"]["criteria"])

            # Without a hosted session (owner / external), full checks remain visible.
            r_owner = client.get("/checks", params={"project": pid, "task_id": held_task_id}, headers=headers)
            assert r_owner.status_code == 200
            assert [row["id"] for row in r_owner.json()["checks"]] == ["chk-held-651"]
    finally:
        store.close()


def test_reload_store_rebinds_retriever_backend_and_clears_vector_cache(tmp_path: Path) -> None:
    """#652: /internal/reload-store rebinds Retriever.backend/embedding_key and clears _vector_indexes."""
    store = _sqlite_store(tmp_path)
    app = create_app(store.settings, store=store, start_worker=False)
    try:
        pid, _ = _init_project(store, tmp_path)
        old_backend = app.state.agent.retriever.backend
        app.state.agent.retriever._vector_indexes["stale"] = {"dimension": 3}

        updated_settings = replace(store.settings, embedding_model="reloaded-embed:1")
        updated_settings.save()

        headers = {"Authorization": f"Bearer {store.settings.token}"}
        with TestClient(app) as client:
            rel = client.post("/internal/reload-store", headers=headers)
            assert rel.status_code == 200

            retriever = app.state.agent.retriever
            assert retriever.store is app.state.store
            assert retriever.backend is app.state.store.backend
            assert retriever.backend is not old_backend
            assert retriever.embedding_key == "reloaded-embed:1"
            assert retriever._vector_indexes == {}

            hits = retriever.search(pid, "greet")
            assert isinstance(hits, list)
            assert callable(register_all_routes)
    finally:
        app.state.store.close()


def test_migration_row_transform_stamps_local_writer_for_reader_migrations() -> None:
    """#653: reader migrations rewrite journal_state.writer to local me.id alongside BackupClaims."""
    local_id = "local-inst-653"
    claims = BackupClaims("migration:sqlite_to_arcade", at="2026-12-01T00:00:00Z")
    tx_fn = _migration_row_transform(claims, local_id)
    assert tx_fn is not None

    j_out = tx_fn("journal_state", {"id": "current", "last_seq": 7, "writer": "foreign-inst-653"})
    assert j_out["writer"] == local_id
    assert j_out["last_seq"] == 7

    rec_out = tx_fn(
        "records",
        {
            "id": "rec-1",
            "status": "confirmed",
            "version": 1,
            "metadata": {
                "confirmation": {"by": "person", "actor_name": "piotr", "at": "2026-12-01T00:00:00Z"}
            },
        },
    )
    assert claims.confirmations == 1
    assert rec_out["metadata"]


def test_migrate_refuses_foreign_writer_and_unopenable_target_cleanly(tmp_path: Path, monkeypatch) -> None:
    """#654: target databases owned by another installation or unreadable schema raise MigrationRefused cleanly."""
    said = Said(migration_messages.TARGET_NOT_WRITER)
    en = tr_said(said, "en")
    pl = tr_said(said, "pl")
    assert "--target-namespace" in en and "`cairnmind store takeover --yes`" in en
    assert "--target-namespace" in pl and "`cairnmind store takeover --yes`" in pl

    # Simulate _open_store_for_backend encountering a target Store whose schema cannot be opened as reader.
    src_store = _sqlite_store(tmp_path, name="src654")
    try:
        src_settings = replace(src_store.settings, arcade_url="http://127.0.0.1:2480")
        src_settings.save()
        src_store.close()

        monkeypatch.setattr(migration, "_check_arcade_server", lambda _s: {"version": "26.11.1"})
        real_open = migration._open_store_for_backend

        def _raise_on_arcade_target(*args, **kwargs):
            if kwargs.get("backend") == "arcade":
                raise StoreNotReady("Target requires takeover")
            return real_open(*args, **kwargs)

        monkeypatch.setattr(migration, "_open_store_for_backend", _raise_on_arcade_target)
        with pytest.raises(MigrationRefused) as exc_info:
            migration.migrate(src_settings, to="server", overwrite=True)
        assert exc_info.value.code == "target_not_writer"
        assert isinstance(exc_info.value.args[0], Said)
    finally:
        src_store.close()
