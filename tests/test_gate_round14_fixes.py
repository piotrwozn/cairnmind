"""Release-gate Round 14 regression tests (#730-#736)."""
from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from pathlib import Path

import pytest
from conftest import own_module
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.agents.evaluation import run_evaluation
from cairnmind.agents.extraction_input import source_text
from cairnmind.agents.memory_evaluation import run_memory_evaluation
from cairnmind.agents.repository_evaluation import run_repository_evaluation
from cairnmind.agents.vcr import VcrOllama, deterministic_uuid4, normalize_for_key, request_key
from cairnmind.config import Settings
from cairnmind.mcp import service_workers
from cairnmind.memory.code_decisions import set_decision_source
from cairnmind.memory.confirmation import MARK as CONFIRMATION_MARK
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.quote_healing import heal_project_quotes
from cairnmind.scip.ingest import index_project
from cairnmind.service import create_app
from cairnmind.storage import migration
from cairnmind.storage.arcade_backend import ArcadeBackend
from cairnmind.storage.storage_query import db_find_one, db_insert_document
from cairnmind.storage.store_writer import StoreNotWriter, StoreWriterLost
from cairnmind.store import Store, StoreMoved
from cairnmind.terminal.person_proof import _PROVEN
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import MAX_UI_FILE_BYTES, CreateFactRequest
from cairnmind.ui.server import attach_ui_routes


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(tmp_path: Path, files: dict[str, str], *, name: str = "repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# #730 — Migration preflight/abort target safety & connect_only_configured
# ---------------------------------------------------------------------------


def test_migration_preflight_refusal_and_abort_preserve_preexisting_target_and_writer_fence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    src_db = tmp_path / "source.db"
    dst_db = tmp_path / "target.db"

    # Seed a source DB (used as dummy source for preflight tests).
    src_settings = Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(src_db), token="t")
    src_store = Store(data_dir, settings=src_settings)
    try:
        src_store.add_project("src-proj", _init_repo(tmp_path, {"a.py": "x = 1\n"}, name="src_repo")[0])
    finally:
        src_store.close()

    # Seed a pre-existing populated target SQLite DB.
    dst_settings = Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(dst_db), token="t")
    dst_store = Store(data_dir, settings=dst_settings)
    try:
        dst_proj = dst_store.add_project("existing-target", _init_repo(tmp_path, {"b.py": "y = 2\n"}, name="dst_repo")[0])
        dst_store.snapshot(dst_proj["id"], "manual://keep", "Keep me intact", kind="manual")
    finally:
        dst_store.close()

    # Configure reverse migration (arcade -> sqlite) with pre-existing populated target SQLite.
    cfg_settings = Settings(
        data_dir=data_dir,
        storage_backend="arcade",
        arcade_connect_url="https://arcade.example:2480",
        db_path=str(dst_db),
        token="t",
    )
    cfg_settings.save()

    class StubSourceStore:
        def __init__(self) -> None:
            self.client = self
            self.backend = self

        def iter_collection(self, *args, **kwargs):
            return []

        def collection_counts(self, *args):
            return {}

        def close(self) -> None:
            pass

    monkeypatch.setattr(migration, "_check_arcade_server", lambda _s: {"version": "26.11.1", "_database_exists": True})

    def fake_open(settings: Settings, *, backend: str, database: str | None = None, db_path: str | None = None):
        if backend == "arcade":
            return StubSourceStore(), settings
        return Store(settings.data_dir, backend="sqlite", db_path=db_path or str(dst_db)), settings

    monkeypatch.setattr(migration, "_open_store_for_backend", fake_open)
    monkeypatch.setattr(migration, "_source_size_bytes", lambda *a, **kw: 1024)
    monkeypatch.setattr("cairnmind.storage.storage_query.db_count", lambda *a, **kw: 0)

    with pytest.raises(migration.MigrationRefused) as exc_info:
        migration.migrate(Settings.load(data_dir, create=False), to="sqlite")
    assert exc_info.value.code == "target_not_empty"
    assert dst_db.is_file()
    assert not migration.migration_state_path(data_dir).exists()

    # Preflight crash checkpoint with created_target_sqlite=False must NOT unlink pre-existing target_db on abort.
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "mid-1",
            "direction": "arcade_to_sqlite",
            "status": "preflight",
            "target_db_path": str(dst_db),
            "created_target_database": False,
            "created_target_sqlite": False,
            "cutover_done": False,
            "overwrite": False,
        },
    )
    aborted = migration.abort_migration(Settings.load(data_dir, create=False))
    assert aborted["aborted"] is True
    assert dst_db.is_file()
    assert not migration.migration_state_path(data_dir).exists()

    # Verify ArcadeBackend.wipe_all_collections refuses not_writer / _writer_lost BEFORE touching _client.transaction.
    class SpyClient:
        def transaction(self, *args, **kwargs):
            raise AssertionError("wipe_all_collections must not open a transaction when writer fence fails")

    class FencedStore:
        def __init__(self, *, not_writer: str | None = None, writer_lost: str | None = None) -> None:
            self.client = SpyClient()
            self.not_writer = not_writer
            self._writer_lost = writer_lost
            self.read_only = False

    with pytest.raises(StoreWriterLost):
        ArcadeBackend(FencedStore(writer_lost="taken over")).wipe_all_collections(("sources",))
    with pytest.raises(StoreNotWriter):
        ArcadeBackend(FencedStore(not_writer="other installation writes")).wipe_all_collections(("sources",))

    # Live require_writer fence: even when _writer_lost and not_writer are None in memory after another
    # installation runs takeover, both SQLiteBackend and ArcadeBackend wipe_all_collections refuse cleanly.
    from cairnmind.storage.store_writer import take_over_at

    shared_db = tmp_path / "shared-fence.db"
    inst1_dir = tmp_path / "inst1"
    inst2_dir = tmp_path / "inst2"
    inst1_cfg = Settings(data_dir=inst1_dir, storage_backend="sqlite", db_path=str(shared_db), token="t")
    inst1_cfg.save()
    s1 = Store(inst1_dir, settings=inst1_cfg)
    try:
        p1 = s1.add_project("fence-proj", _init_repo(tmp_path, {"f.py": "F = 1\n"}, name="fence_repo")[0])
        s1.snapshot(p1["id"], "manual://keep", "Keep across takeover", kind="manual")
        assert take_over_at(inst2_dir, backend="sqlite", db_path=str(shared_db))["taken_over"] is True
        assert s1._writer_lost is None and s1.not_writer is None

        with pytest.raises(StoreWriterLost):
            s1.backend.wipe_all_collections(("sources", "records"))
        assert len(s1.list_projects()) == 1  # rows preserved

        # Clear _writer_lost only in memory to verify ArcadeBackend also checks live DB require_writer before SpyClient.
        s1._writer_lost = None
        arcade_proxy = ArcadeBackend(SpyClient())
        arcade_proxy._store = s1  # type: ignore[assignment]
        with pytest.raises(StoreWriterLost):
            arcade_proxy.wipe_all_collections(("sources",))

        ro = Store.open_readonly(inst1_cfg)
        try:
            with pytest.raises(StoreNotWriter):
                ro.backend.wipe_all_collections(("sources",))
        finally:
            ro.close()
    finally:
        s1.close()


def test_abort_migration_wipes_partial_preexisting_sqlite_and_does_not_mask_preflight_drop_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    pre_db = tmp_path / "preexisting.db"

    pre_store = Store(data_dir, settings=Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(pre_db), token="t"))
    try:
        proj = pre_store.add_project("partial", _init_repo(tmp_path, {"p.py": "P = 1\n"}, name="partial_repo")[0])
        pre_store.snapshot(proj["id"], "manual://partial", "Partial transfer row", kind="manual")
    finally:
        pre_store.close()

    cfg = Settings(
        data_dir=data_dir,
        storage_backend="arcade",
        arcade_connect_url="https://arcade.example:2480",
        db_path=str(pre_db),
        token="t",
    )
    cfg.save()
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "mid-partial-sqlite",
            "direction": "arcade_to_sqlite",
            "status": "running",
            "target_db_path": str(pre_db),
            "created_target_database": False,
            "created_target_sqlite": False,
            "cutover_done": False,
            "overwrite": False,
            "rows_copied": {"sources": 1},
        },
    )
    aborted = migration.abort_migration(Settings.load(data_dir, create=False))
    assert aborted["aborted"] is True and aborted["cleaned_target"] is True
    assert pre_db.is_file()  # Pre-existing SQLite file preserved
    check = Store(data_dir, settings=Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(pre_db), token="t"))
    try:
        assert check.backend.collection_counts(check.client)["sources"] == 0
    finally:
        check.close()

    # Preflight sqlite_to_arcade with created_target_database=True and drop returning False must NOT report cleaned_target=True.
    cfg_sq = Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(pre_db), token="t")
    cfg_sq.save()
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "mid-preflight-drop-fail",
            "direction": "sqlite_to_arcade",
            "status": "preflight",
            "target_namespace": "cairnmind",
            "created_target_database": True,
            "created_target_sqlite": False,
            "cutover_done": False,
            "overwrite": False,
        },
    )
    monkeypatch.setattr(migration, "_drop_created_arcade_database", lambda _s, _ns: False)
    with pytest.raises(migration.MigrationRefused) as exc_info:
        migration.abort_migration(Settings.load(data_dir, create=False))
    assert exc_info.value.code == "cleanup_failed"
    assert migration.migration_state_path(data_dir).is_file()


def test_unpinned_backend_flip_risk_recognizes_remote_arcade_url_connect_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # Unpinned storage_backend, non-empty state.db, remote HTTPS arcade_url (no arcade_connect_url set).
    settings = Settings(data_dir=data_dir, arcade_url="https://remote-arcade.example:2480", token="t")
    settings.save()
    (data_dir / "state.db").write_bytes(b"sqlite-placeholder")

    assert migration._unpinned_backend_flip_risk(settings, "arcade_to_sqlite") is False

    # Preflight abort on that unpinned remote arcade_url setup succeeds without CLEANUP_FAILED.
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "mid-remote",
            "direction": "arcade_to_sqlite",
            "status": "preflight",
            "target_db_path": str(data_dir / "state.db"),
            "created_target_sqlite": False,
            "created_target_database": False,
            "cutover_done": False,
        },
    )
    res = migration.abort_migration(Settings.load(data_dir, create=False))
    assert res["aborted"] is True
    assert (data_dir / "state.db").is_file()


# ---------------------------------------------------------------------------
# #731 — Forward --backend / --db-path across takeover, Settings.load, Store, ensure_service
# ---------------------------------------------------------------------------


def test_takeover_and_empty_db_path_override_propagation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)

    data_dir = tmp_path / "data"
    cfg_db = tmp_path / "configured.db"
    custom_db = tmp_path / "custom.db"

    # Persist custom db_path in config.json.
    cfg = Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(cfg_db), token="t")
    cfg.save()

    # 1. Settings.load(..., db_path="") must clear db_path on the returned object without corrupting config.json.
    loaded = Settings.load(data_dir, create=True, backend="sqlite", db_path="")
    assert loaded.db_path == ""
    assert json.loads((data_dir / "config.json").read_text(encoding="utf-8"))["db_path"] == str(cfg_db)

    # 2. Store(data_dir, backend="sqlite", db_path="") must resolve to data_dir / "state.db", not cwd.
    default_store = Store(data_dir, backend="sqlite", db_path="")
    try:
        assert Path(default_store.backend.db_path) == (data_dir / "state.db").resolve()
    finally:
        default_store.close()

    # 3. CLI `cairnmind --backend sqlite --db-path <custom.db> store takeover --yes` targets custom.db.
    foreign_dir = tmp_path / "foreign-data"
    foreign = Store(foreign_dir, backend="sqlite", db_path=str(custom_db))
    foreign.close()

    monkeypatch.delenv("SESSION_ID", raising=False)
    monkeypatch.delenv("DEVERB_SESSION_ID", raising=False)
    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        ["--data-dir", str(data_dir), "--backend", "sqlite", "--db-path", str(custom_db), "store", "takeover", "--yes"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["taken_over"] is True

    # Ensure configured.db was never created or taken over by the --db-path custom takeover.
    assert not cfg_db.exists()

    # 4. service.create_app with Settings.load(..., db_path="") respects empty db_path (opens state.db).
    monkeypatch.delenv("CAIRNMIND_MODELS", raising=False)
    app = create_app(loaded, start_worker=False)
    try:
        assert Path(app.state.store.backend.db_path) == (data_dir / "state.db").resolve()
    finally:
        app.state.store.close()

    # 5. ensure_service forwards `--db-path ""` when loaded settings cleared config.json's db_path.
    seen_commands: list[list[str]] = []

    class DummyProc:
        pid = 99999

        def poll(self):
            return 0

    from cairnmind.cli_cmds import io as cli_io

    monkeypatch.setattr(cli_io, "service_alive", lambda *a, **kw: False)
    monkeypatch.setattr(cli_io, "wait_for_running_service", lambda *a, **kw: False)
    monkeypatch.setattr(cli_io, "_wait_for_start", lambda *a, **kw: True)
    own_module(monkeypatch, cli_io, "subprocess", Popen=lambda cmd, **kw: (seen_commands.append(cmd), DummyProc())[1])
    cli_io.ensure_service(loaded)
    assert seen_commands
    idx = seen_commands[0].index("--db-path")
    assert seen_commands[0][idx + 1] == ""


# ---------------------------------------------------------------------------
# #732 — Closed SQLiteBackend refuses reopening + workers survive StoreMoved
# ---------------------------------------------------------------------------


def test_closed_sqlite_backend_raises_store_moved_and_workers_ignore_reload(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="t")
    settings.save()
    store = Store(data_dir, settings=settings)
    db_file = Path(store.backend.db_path)
    assert db_file.is_file()
    # store.client.close() releases pooled connections while keeping the backend reusable (ArcadeClient parity).
    store.client.close()
    assert len(store.list_projects()) == 0
    store.close()
    # Second close() is idempotent.
    store.close()
    db_file.unlink()

    # Same thread AND worker thread must raise StoreMoved and never recreate state.db.
    with pytest.raises(StoreMoved):
        store.list_projects()
    thread_errors: list[BaseException] = []

    def worker_probe() -> None:
        try:
            store.list_projects()
        except BaseException as exc:
            thread_errors.append(exc)

    t = threading.Thread(target=worker_probe)
    t.start()
    t.join(timeout=5)
    assert len(thread_errors) == 1 and isinstance(thread_errors[0], StoreMoved)
    assert not db_file.exists()

    # Service workers (scanner) survive StoreMoved without recording scan errors.
    async def run_reload_test() -> None:
        fresh_store = Store(data_dir, settings=Settings.load(data_dir, create=False))
        from cairnmind.agents.agent import KnowledgeAgent
        from cairnmind.agents.retrieval import Retriever
        from cairnmind.memory.plans import PlanManager
        from cairnmind.memory.sessions import SessionManager

        cfg = Settings.load(data_dir, create=False)

        class DummyOllama:
            async def embed(self, texts):
                return [[0.5, 0.5] for _ in texts]

            async def chat(self, *a, **kw):
                return {"message": {"content": "{}"}}

        ollama = DummyOllama()
        ret = Retriever(fresh_store, cfg, ollama)
        ctx = service_workers.ServiceContext(
            settings=cfg,
            store=fresh_store,
            model=ollama,
            retriever=ret,
            agent=KnowledgeAgent(fresh_store, cfg, ollama=ollama, retriever=ret),
            plans=PlanManager(fresh_store),
            sessions=SessionManager(fresh_store, cfg),
            memory=MemoryManager(fresh_store),
            inference=service_workers.InferenceQueue(),
            models_on=False,
            start_worker=True,
            background_inference=False,
        )
        try:
            calls = {"n": 0}

            def flaky_drain(_settings, s):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise StoreMoved("reloaded")
                return {"errors": []}

            backup_dir = data_dir / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_file = backup_dir / "100.cairnmind.bak"
            backup_file.write_bytes(b"ok")
            monkeypatch.setattr("cairnmind.memory.integrations.drain_hook_spool", flaky_drain)
            monkeypatch.setattr("cairnmind.scip.ingest.poll_imports", lambda _s: {"errors": []})
            monkeypatch.setattr("cairnmind.scip.ingest.forget_missing_projects", lambda *a: None)
            monkeypatch.setattr("cairnmind.scip.ingest.index_pending_sources", lambda _s: {"errors": []})
            monkeypatch.setattr("cairnmind.memory.verification.recover_interrupted_runs", lambda *a: None)
            monkeypatch.setattr("cairnmind.mcp.service_workers.daily_backups", lambda _d: [backup_file])

            task = asyncio.create_task(service_workers.run_scanner(ctx))
            try:
                for _ in range(40):
                    await asyncio.sleep(0.05)
                    if calls["n"] >= 2 and ctx.background_status.get("last_scan_at"):
                        break
                assert calls["n"] >= 2
                assert ctx.background_status.get("scanner_error") is None
                assert ctx.background_status.get("scan_errors") == []
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            ctx.store.close()

    asyncio.run(run_reload_test())


# ---------------------------------------------------------------------------
# #733 — Multi-root claim resolution, too_large/blocked safety, & create_fact quote drift
# ---------------------------------------------------------------------------


def test_live_ui_secondary_worktree_large_file_redaction_and_create_fact_drift(tmp_path: Path) -> None:
    primary, _ = _init_repo(tmp_path, {"main.py": "MAIN_VAL = 1\n"}, name="wt-main")
    secondary, _ = _init_repo(
        tmp_path,
        {
            "worker.py": "WORKER_SECRET_KEY = 'demo'\nLINE_TWO = 42\n",
            "large.py": "X" * (MAX_UI_FILE_BYTES + 64),
            ".env": "API_SECRET=supersecret\n",
        },
        name="wt-secondary",
    )
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="t")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("multi-wt", primary)
        pid = proj["id"]
        store.add_project_root(pid, secondary)
        index_project(store, pid)

        sec_src = store.snapshot(
            pid,
            str(secondary / "worker.py"),
            (secondary / "worker.py").read_text(encoding="utf-8"),
            kind="code",
            metadata={"path": str(secondary / "worker.py"), "root": str(secondary), "relative_path": "worker.py"},
        )
        # Deactivate manual double if index already indexed worker.py; make sure current_key matches.
        sec_claim = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "wt-fact",
                "content": "Secondary worktree constant is 42",
                "metadata": {"evidence": "LINE_TWO = 42"},
            },
            [sec_src["id"]],
        )

        # Anchored claim whose disk file exceeds MAX_UI_FILE_BYTES ("too_large") must remain UNVERIFIED.
        large_src = store.snapshot(
            pid,
            str(secondary / "large.py"),
            "placeholder indexed content",
            kind="code",
            metadata={"path": str(secondary / "large.py"), "root": str(secondary), "relative_path": "large.py"},
        )
        large_claim = store.remember(
            pid,
            {"kind": "fact", "key": "large-fact", "content": "Large file claim"},
            [large_src["id"]],
        )

        # Blocked secret path (.env) must keep source_path == "" and never collapse to VERIFIED.
        secret_src = store.snapshot(
            pid,
            str(secondary / ".env"),
            "placeholder",
            kind="file",
            metadata={"path": str(secondary / ".env"), "root": str(secondary), "relative_path": ".env"},
        )
        secret_claim = store.remember(
            pid,
            {"kind": "fact", "key": "secret-fact", "content": "Secret claim"},
            [secret_src["id"]],
        )

        adapter = LiveUiAdapter(store, settings, UiEventBus(), default_project=pid)
        created = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="ui-fact",
                title="Main constant",
                content="Main uses MAIN_VAL = 1",
                source_path="main.py",
                line_start=1,
                line_end=1,
                verbatim_quote="MAIN_VAL = 1",
            ),
            project_arg=pid,
        )

        # Blocked .env create_fact must neither persist nor echo source_path, while secondary worktree-only files hash cleanly.
        created_wt = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="ui-wt-fact",
                title="Worker constant",
                content="Secondary worktree LINE_TWO is 42",
                source_path="worker.py",
                line_start=2,
                line_end=2,
                verbatim_quote="LINE_TWO = 42",
            ),
            project_arg=pid,
        )
        assert created_wt["claim"]["source_path"] == "worker.py"
        assert len(created_wt["claim"]["recorded_sha256"]) == 64

        blocked_create = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="ui-blocked-fact",
                title="Secret create attempt",
                content="Should not echo .env",
                source_path=".env",
                verbatim_quote="API_SECRET",
            ),
            project_arg=pid,
        )
        assert blocked_create["claim"]["source_path"] == ""

        # Re-indexed claim whose quote is broken on v2 then restored on v3 must follow live disk_quote_survives.
        src_main_v1 = db_find_one(
            store, "sources", {"project_id": pid, "uri": str(primary / "main.py"), "is_current": True}, required=True
        )
        assert src_main_v1 is not None
        reindexed_claim = store.remember(
            pid,
            {"kind": "fact", "key": "reindexed-fact", "content": "MAIN_VAL starts as 1", "metadata": {"evidence": "MAIN_VAL = 1"}},
            [src_main_v1["id"]],
        )
        restored_claim = store.remember(
            pid,
            {"kind": "fact", "key": "restored-fact", "content": "MAIN_VAL keeps 1 across restore", "metadata": {"evidence": "MAIN_VAL = 1"}},
            [src_main_v1["id"]],
        )
        (primary / "main.py").write_text("# v2 comment breaks quote briefly\nMAIN_VAL = 2\n", encoding="utf-8")
        index_project(store, pid)

        # Create a claim for a nonexistent relative path before it appears in primary root: must not pin to secondary root.
        deferred_claim = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="deferred-primary",
                title="Deferred file",
                content="created_later has LATER = 7",
                source_path="created_later.py",
                line_start=1,
                line_end=1,
                verbatim_quote="LATER = 7",
            ),
            project_arg=pid,
        )
        assert deferred_claim["claim"]["source_path"] == "created_later.py"
        (primary / "created_later.py").write_text("LATER = 7\n", encoding="utf-8")

        # On v3 (unindexed), break MAIN_VAL on disk for reindexed_claim, OR restore quote while modifying another file?
        # Keep v2's MAIN_VAL=2 for reindexed check after v2-keep check, and test restored_claim separately on secondary!
        # Here restore main.py quote with an extra line so restored_claim sees disk_quote_survives=True (FILE_DRIFT_QUOTE_INTACT),
        # and also keep another claim whose v2 index had quote intact while v3 mutates it:
        worker_v1 = db_find_one(
            store, "sources", {"project_id": pid, "uri": str(secondary / "worker.py"), "is_current": True}, required=True
        )
        assert worker_v1 is not None
        worker_v2_claim = store.remember(
            pid,
            {"kind": "fact", "key": "worker-v2-fact", "content": "Worker keeps LINE_TWO = 42 in v2", "metadata": {"evidence": "LINE_TWO = 42"}},
            [worker_v1["id"]],
        )
        (secondary / "worker.py").write_text("# v2 keeps LINE_TWO = 42\nWORKER_SECRET_KEY = 'demo'\nLINE_TWO = 42\n", encoding="utf-8")
        index_project(store, pid)

        # v3: restore MAIN_VAL = 1 in main.py (+ extra comment -> drift with quote intact) and mutate LINE_TWO = 43 in worker.py.
        (primary / "main.py").write_text("# v3 restored\nMAIN_VAL = 1\n", encoding="utf-8")
        (secondary / "worker.py").write_text("WORKER_SECRET_KEY = 'demo'\nLINE_TWO = 43\n", encoding="utf-8")

        snap = adapter.snapshot(pid)
        by_id = {c["id"]: c for c in snap["claims"]}

        assert by_id[deferred_claim["claim"]["id"]]["source_path"] == "created_later.py"
        assert by_id[deferred_claim["claim"]["id"]]["quote_survives"] is True
        assert by_id[deferred_claim["claim"]["id"]]["drift_kind"] == "MATCH"

        assert by_id[restored_claim["id"]]["quote_survives"] is True
        assert by_id[restored_claim["id"]]["provenance_status"] == "STALE"
        assert by_id[restored_claim["id"]]["drift_kind"] == "FILE_DRIFT_QUOTE_INTACT"

        assert by_id[sec_claim["id"]]["source_path"] == "worker.py"
        assert by_id[sec_claim["id"]]["quote_survives"] is False
        assert by_id[sec_claim["id"]]["provenance_status"] == "STALE"
        assert by_id[sec_claim["id"]]["drift_kind"] == "QUOTE_MUTATED"

        assert by_id[created_wt["claim"]["id"]]["source_path"] == "worker.py"
        assert by_id[created_wt["claim"]["id"]]["quote_survives"] is False
        assert by_id[created_wt["claim"]["id"]]["provenance_status"] == "STALE"
        assert by_id[created_wt["claim"]["id"]]["drift_kind"] == "QUOTE_MUTATED"

        assert by_id[worker_v2_claim["id"]]["quote_survives"] is False
        assert by_id[worker_v2_claim["id"]]["provenance_status"] == "STALE"
        assert by_id[worker_v2_claim["id"]]["drift_kind"] == "QUOTE_MUTATED"

        # Break main.py quote too to verify reindexed_claim switches back to QUOTE_MUTATED dynamically.
        (primary / "main.py").write_text("# v4 mutated\nMAIN_VAL = 999\n", encoding="utf-8")
        snap2 = adapter.snapshot(pid)
        by_id2 = {c["id"]: c for c in snap2["claims"]}
        assert by_id2[reindexed_claim["id"]]["quote_survives"] is False
        assert by_id2[reindexed_claim["id"]]["drift_kind"] == "QUOTE_MUTATED"

        assert by_id[large_claim["id"]]["source_path"] == "large.py"
        assert by_id[large_claim["id"]]["current_disk_sha256"] == ""
        assert by_id[large_claim["id"]]["provenance_status"] == "UNVERIFIED"

        assert by_id[secret_claim["id"]]["source_path"] == ""
        assert by_id[secret_claim["id"]]["current_disk_sha256"] == ""
        assert by_id[secret_claim["id"]]["provenance_status"] == "UNVERIFIED"

        ui_c = by_id2[created["claim"]["id"]]
        assert ui_c["quote_survives"] is False
        assert ui_c["provenance_status"] == "STALE"
        assert ui_c["drift_kind"] == "QUOTE_MUTATED"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #734 — Project-scoped UiEventBus SSE and audit stream isolation
# ---------------------------------------------------------------------------


def test_ui_event_bus_and_sse_isolate_projects(tmp_path: Path) -> None:
    repo_a, _ = _init_repo(tmp_path, {"a.py": "A = 1\n"}, name="repo-a")
    repo_b, _ = _init_repo(tmp_path, {"b.py": "B = 2\n"}, name="repo-b")
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="t")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj_a = store.add_project("proj-a", repo_a)
        proj_b = store.add_project("proj-b", repo_b)
        bus = UiEventBus()
        adapter = LiveUiAdapter(store, settings, bus, default_project=proj_a["id"])

        async def verify_sse_isolation() -> None:
            tok_a = bus.subscribe(project_id=proj_a["id"])
            tok_b = bus.subscribe(project_id=proj_b["id"])
            _, qa = tok_a
            _, qb = tok_b
            try:
                adapter.reverify(project_arg=proj_a["id"])
                bus.record_audit(
                    {
                        "session_id": "sa",
                        "client": "mcp",
                        "mcp_tool": "cairnmind_remember",
                        "verdict": "REJECTED",
                        "reason_code": "OK",
                        "message": "project A only",
                        "target_id": "t1",
                        "arguments": {},
                        "violation_detail": {},
                    },
                    project_id=proj_a["id"],
                )
                await asyncio.sleep(0.05)
                assert not qa.empty()
                assert qb.empty()
            finally:
                bus.unsubscribe(tok_a)
                bus.unsubscribe(tok_b)

        asyncio.run(verify_sse_isolation())

        # Record >= 60 audit entries in project A and verify project B snapshot has 0 A entries
        # and still reads its own persisted session_events.
        for i in range(60):
            bus.record_audit(
                {
                    "session_id": f"s-a-{i}",
                    "client": "mcp",
                    "mcp_tool": "tool",
                    "verdict": "ACCEPTED",
                    "reason_code": "OK",
                    "message": f"audit-a-{i}",
                },
                project_id=proj_a["id"],
            )
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "session_events",
                {
                    "id": "sev-b-1",
                    "project_id": proj_b["id"],
                    "session_id": "sess-b",
                    "kind": "session_dropped_ui",
                    "detail": "Event belonging to project B",
                    "recorded_at": "2026-12-03T10:00:00Z",
                },
            )

        snap_b = adapter.snapshot(proj_b["id"])
        audit_msgs_b = [item["message"] for item in snap_b["audit_log"]]
        assert "Event belonging to project B" in audit_msgs_b
        assert not any("audit-a-" in msg or "project A only" in msg for msg in audit_msgs_b)

        # Verify SSE endpoint with unknown project returns 404 and valid project succeeds.
        app = FastAPI()
        attach_ui_routes(app, store, settings, bus=bus)
        client = TestClient(app)
        bad = client.get("/api/ui/events?project=nonexistent-project-id")
        assert bad.status_code == 404
        ok = client.get(f"/api/ui/events?project={proj_b['id']}&once=1")
        assert ok.status_code == 200
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #735 — Mask secrets on tasks update --evidence & source_text for verification
# ---------------------------------------------------------------------------


def test_task_update_evidence_masks_secrets_and_extraction_reads_masked_view(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo, _ = _init_repo(tmp_path, {"app.py": "def run():\n    return True\n"})
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="t")
    settings.save()
    secret_val = "sk_test_topsecretvalue_round14_99887766"
    monkeypatch.setenv("TEST_SERVICE_API_KEY", secret_val)

    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("masked-ev", repo)
        pid = proj["id"]
        src = store.snapshot(pid, "manual://t", "Task seed", kind="manual")
        task = store.remember(pid, {"kind": "task", "key": "verify-me", "content": "Check run"}, [src["id"]])
    finally:
        store.close()

    ev_file = tmp_path / "pytest-output.log"
    ev_file.write_text(f"FAILED auth test with token {secret_val}\n", encoding="utf-8")

    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "--data-dir",
            str(data_dir),
            "task",
            "update",
            "masked-ev",
            task["id"],
            "needs_review",
            "--evidence",
            str(ev_file),
            "--test-passed",
        ],
    )
    assert res.exit_code == 0, res.output

    check_store = Store(data_dir, settings=Settings.load(data_dir, create=False))
    try:
        updated = next(r for r in check_store.list_records(pid) if r["id"] == task["id"])
        ev_source_id = updated["metadata"]["test_source_ids"][0]
        ev_source = check_store.get_source(ev_source_id)
        assert ev_source["kind"] == "verification"
        assert ev_source["metadata"]["path"] == str(ev_file.resolve())
        assert ev_source["metadata"]["masked"]
        extracted = source_text(ev_source)
        assert secret_val not in extracted
        assert "[REDACTED]" in extracted
    finally:
        check_store.close()


# ---------------------------------------------------------------------------
# #736 — Renamed-symbol comment heal, snapshot dry-run parity, & VCR determinism
# ---------------------------------------------------------------------------


def test_renamed_symbol_comment_anchor_heals_for_proposed_and_confirmed(tmp_path: Path) -> None:
    repo, _ = _init_repo(
        tmp_path,
        {
            "mod.py": (
                "class Auth:\n"
                "    # INVARIANT: Use deterministic timeout\n"
                "    def old_a(self):\n"
                "        return 5\n\n"
                "    # INVARIANT: Reject blank tokens\n"
                "    def old_b(self):\n"
                "        return 6\n"
            ),
        },
    )
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="t")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("heal-comment", repo)
        pid = proj["id"]
        set_decision_source(store, pid, "comments")
        index_project(store, pid)

        recs = [r for r in store.list_records(pid) if (r.get("metadata") or {}).get("comment_anchor")]
        assert len(recs) == 2
        by_old_sym = {r["metadata"]["symbol"]: r for r in recs}
        rec_prop = by_old_sym["Auth.old_a"]
        rec_conf = by_old_sym["Auth.old_b"]

        src = db_find_one(store, "sources", {"project_id": pid, "uri": str(repo / "mod.py"), "is_current": True}, required=True)
        assert src is not None
        audit_src = store.snapshot(
            pid,
            "review://r14-test",
            "Reviewed by person",
            kind="manual",
            metadata={"origin": "local_user_review"},
        )
        tok = _PROVEN.set(True)
        try:
            with store.person_act("inspector_review", audit_src["id"]):
                rec_conf = store.remember(
                    pid,
                    {
                        "id": rec_conf["id"],
                        "expected_version": rec_conf["version"],
                        "status": "confirmed",
                    },
                    [src["id"], audit_src["id"]],
                )
        finally:
            _PROVEN.reset(tok)
        assert (rec_conf["metadata"].get(CONFIRMATION_MARK) or {}).get("by") == "person"

        # Rename both methods while preserving the structured leading comments inside class Auth.
        (repo / "mod.py").write_text(
            "class Auth:\n"
            "    # INVARIANT: Use deterministic timeout\n"
            "    def new_a(self):\n"
            "        return 5\n\n"
            "    # INVARIANT: Reject blank tokens\n"
            "    def new_b(self):\n"
            "        return 6\n",
            encoding="utf-8",
        )
        _git(repo, "add", "mod.py")
        _git(repo, "commit", "--quiet", "-m", "rename methods")
        index_project(store, pid)

        healed = heal_project_quotes(store, pid)
        assert healed["status"] == "completed"
        assert len(healed["healed"]) == 2

        states = evidence_states(store, pid, store.list_records(pid), quotes=True)
        recs_by_id = {r["id"]: r for r in store.list_records(pid)}
        expected_new = {rec_prop["id"]: "Auth.new_a", rec_conf["id"]: "Auth.new_b"}
        for rec_id, new_sym in expected_new.items():
            rec = recs_by_id[rec_id]
            assert rec["metadata"]["symbol_anchor"]["symbol"] == new_sym
            assert rec["metadata"]["comment_anchor"]["symbol"] == new_sym
            assert states[rec_id]["evidence_state"] == "anchored"
            assert states[rec_id]["symbol_state"] == "unchanged"

        # CRLF-encoded Python comment nodes must not retain trailing `\r` -> `\n` in extracted evidence.
        crlf_path = repo / "crlf_mod.py"
        crlf_path.write_bytes(
            b"class CrlfAuth:\r\n"
            b"    # INVARIANT: Preserve CRLF comment evidence\r\n"
            b"    def old_crlf(self):\r\n"
            b"        return 1\r\n"
        )
        _git(repo, "add", "crlf_mod.py")
        _git(repo, "commit", "--quiet", "-m", "add crlf file")
        index_project(store, pid)
        crlf_rec = next(
            r for r in store.list_records(pid)
            if (r.get("metadata") or {}).get("symbol") == "CrlfAuth.old_crlf"
        )
        assert not crlf_rec["metadata"]["evidence"].endswith(("\r", "\n"))
        crlf_path.write_bytes(
            b"class CrlfAuth:\r\n"
            b"    # INVARIANT: Preserve CRLF comment evidence\r\n"
            b"    def new_crlf(self):\r\n"
            b"        return 1\r\n"
        )
        _git(repo, "add", "crlf_mod.py")
        _git(repo, "commit", "--quiet", "-m", "rename crlf method")
        index_project(store, pid)
        healed_crlf = heal_project_quotes(store, pid)
        assert any(item["record_id"] == crlf_rec["id"] for item in healed_crlf["healed"])
    finally:
        store.close()


def test_import_snapshot_dry_run_matches_apply_when_destination_store_differs(tmp_path: Path) -> None:
    initial_files = {"mod.py": "TIMEOUT = 30\nALPHA = 1\n"}
    dst_repo, _ = _init_repo(tmp_path, initial_files, name="dst-repo")
    dst_dir = tmp_path / "dst-data"
    dst_settings = Settings(data_dir=dst_dir, storage_backend="sqlite", token="t2")
    dst_settings.save()
    dst_store = Store(dst_dir, settings=dst_settings)
    src_repo, _ = _init_repo(tmp_path, initial_files, name="src-repo")
    src_dir = tmp_path / "src-data"
    src_settings = Settings(data_dir=src_dir, storage_backend="sqlite", token="t1")
    src_settings.save()
    src_store = Store(src_dir, settings=src_settings)
    try:
        proj = dst_store.add_project("snap-heal", dst_repo)
        pid = proj["id"]
        index_project(dst_store, pid)
        file_src = db_find_one(
            dst_store, "sources", {"project_id": pid, "uri": str(dst_repo / "mod.py"), "is_current": True}, required=True
        )
        assert file_src is not None
        dst_store.remember(
            pid,
            {"kind": "fact", "key": "timeout-fact", "content": "Timeout is 30", "metadata": {"evidence": "TIMEOUT = 30"}},
            [file_src["id"]],
        )
        snap1 = MemoryManager(dst_store).snapshot(pid, worktree=dst_repo)

        # Src store imports snap1, adds a second fact, and exports continuation snapshot snap2.
        base_import = MemoryManager(src_store).import_snapshot(Path(snap1["path"]), src_repo)
        assert base_import["code_graph"]["state"] == "not_built"
        n2 = src_store.snapshot(pid, "manual://gen2", "Generation 2 note", kind="manual")
        src_store.remember(pid, {"kind": "fact", "key": "gen-2", "content": "Second fact"}, [n2["id"]])
        snap2 = MemoryManager(src_store).snapshot(pid, worktree=src_repo)

        # Shift TIMEOUT = 30 down in dst_repo in Git WITHOUT re-indexing dst_store (so dst_store's
        # existing current source for mod.py still holds the old sha256).
        (dst_repo / "mod.py").write_text("# header comment\n# extra line\nTIMEOUT = 30\nALPHA = 1\n", encoding="utf-8")
        _git(dst_repo, "add", "mod.py")
        _git(dst_repo, "commit", "--quiet", "-m", "shift mod.py lines")

        dry = MemoryManager(dst_store).import_snapshot(Path(snap2["path"]), dst_repo, dry_run=True, heal_quotes=True)
        applied = MemoryManager(dst_store).import_snapshot(Path(snap2["path"]), dst_repo, dry_run=False, heal_quotes=True)
        assert len(dry["quote_healing"]["healed"]) == len(applied["quote_healing"]["healed"]) == 0
        assert len(dry["quote_healing"]["stale_ref"]) == len(applied["quote_healing"]["stale_ref"]) == 1
        assert dry["quote_healing"]["stale_ref"][0]["strategy"] == "store_differs_from_disk"
        assert applied["quote_healing"]["stale_ref"][0]["strategy"] == "store_differs_from_disk"
        assert base_import["code_graph"]["state"] == "not_built"
    finally:
        src_store.close()
        dst_store.close()


def test_vcr_record_replay_determinism_for_run_memory_and_repo_eval(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "sqlite")

    class StubOllama:
        settings = Settings(data_dir=tmp_path)

        async def model_identity(self, name: str) -> str:
            return f"{name}@sha256:{'a' * 64}"

        async def model_digest(self, name: str) -> str:
            return "sha256:" + ("a" * 64)

        async def chat(self, messages, tools=None, **kwargs):
            text = "\n".join(str(m.get("content") or "") for m in messages if isinstance(m, dict))
            import re as _re
            m_fact = _re.search(r"(Durable project fact: [^\n]+)", text)
            if m_fact:
                return {"message": {"content": json.dumps({"proposals": [{"kind": "fact", "key": "k-fact", "content": m_fact.group(1), "evidence": m_fact.group(1)}]})}}
            m_dec = _re.search(r"(Explicit chosen decision: [^\n]+)", text)
            if m_dec:
                return {"message": {"content": json.dumps({"proposals": [{"kind": "decision", "key": "k-dec", "content": m_dec.group(1), "evidence": m_dec.group(1)}]})}}
            m_task = _re.search(r"(Explicit project task: [^\n]+)", text)
            if m_task:
                return {"message": {"content": json.dumps({"proposals": [{"kind": "task", "key": "k-task", "content": m_task.group(1), "evidence": m_task.group(1), "state": "needs_test"}]})}}
            return {"message": {"content": "{}"}}

        async def embed(self, texts):
            return [[0.5, 0.5] for _ in texts]

    # 1. eval run: record in short TMPDIR -> replay in long spaced TMPDIR (tests project_state_excerpt truncation too)
    import tempfile

    import cairnmind.agents.evaluation as evaluation_mod

    short_tmp = tmp_path / "t1"
    long_spaced_tmp = tmp_path / "spaced eval tmp"
    short_tmp.mkdir()
    long_spaced_tmp.mkdir()
    real_tmpdir_cls = tempfile.TemporaryDirectory

    cass_run = tmp_path / "run.json"
    own_module(
        monkeypatch,
        evaluation_mod,
        "tempfile",
        TemporaryDirectory=lambda prefix="cairnmind-eval-": real_tmpdir_cls(prefix=prefix, dir=short_tmp),
    )
    s1 = Settings(data_dir=tmp_path / "d1", storage_backend="sqlite", chat_model="m1", embedding_model="e1")
    rec_run = VcrOllama.record(StubOllama(), cass_run, suite="eval_run")
    run_evaluation(s1, ollama=rec_run)
    rec_run.save()

    own_module(
        monkeypatch,
        evaluation_mod,
        "tempfile",
        TemporaryDirectory=lambda prefix="cairnmind-eval-": real_tmpdir_cls(prefix=prefix, dir=long_spaced_tmp),
    )
    s2 = Settings(data_dir=tmp_path / "d2", storage_backend="sqlite", chat_model="m1", embedding_model="e1")
    rep_run = VcrOllama.replay(cass_run)
    run_evaluation(s2, ollama=rep_run)
    assert rep_run.replay_hits > 0

    # 2. eval memory: record -> replay in a fresh data dir
    cass_mem = tmp_path / "mem.json"
    rec_mem = VcrOllama.record(StubOllama(), cass_mem, suite="eval_memory")
    run_memory_evaluation(s1, ollama=rec_mem)
    rec_mem.save()

    rep_mem = VcrOllama.replay(cass_mem)
    run_memory_evaluation(s2, ollama=rep_mem)
    assert rep_mem.replay_hits > 0

    # 3. eval repository: record -> replay on a fresh repo/data dir
    eval_repo, _ = _init_repo(
        tmp_path,
        {
            "README.md": "# Demo Repo\nThe default retry limit is 5.\n",
            "q.json": json.dumps(
                {
                    "format_version": 1,
                    "questions": [
                        {
                            "id": "q1",
                            "question": "What is the default retry limit?",
                            "file": "README.md",
                            "answer": {"accepted": ["5"]},
                        }
                    ],
                }
            ),
        },
        name="eval-repo",
    )
    cass_repo = tmp_path / "repo.json"
    rec_repo = VcrOllama.record(StubOllama(), cass_repo, suite="eval_repository")
    run_repository_evaluation(s1, eval_repo, eval_repo / "q.json", ollama=rec_repo)
    rec_repo.save()

    rep_repo = VcrOllama.replay(cass_repo)
    run_repository_evaluation(s2, eval_repo, eval_repo / "q.json", ollama=rep_repo)
    assert rep_repo.replay_hits > 0

    # 4. Windows/POSIX temp paths containing spaces (raw and truncated JSON-escaped) must scrub to <EVAL_TMP>.
    assert normalize_for_key(
        r"Compare C:\repo\a and C:\Users\John Doe\AppData\Local\Temp\cairnmind-eval-abc123\worktree\README.md"
    ) == r"Compare C:\repo\a and <EVAL_TMP>\worktree\README.md"
    assert normalize_for_key(
        "Check /api/v1/health inside /tmp/my eval dir/cairnmind-memory-eval-xyz_9/worktree/README.md"
    ) == "Check /api/v1/health inside <EVAL_TMP>/worktree/README.md"

    win_short_state = json.dumps(
        {
            "project": {"root": r"C:\Users\runneradmin\AppData\Local\Temp\t1\cairnmind-eval-11111111\worktree"},
            "pad": "x" * 3000,
        },
        ensure_ascii=False,
    )[:2500]
    win_long_state = json.dumps(
        {
            "project": {
                "root": r"C:\Users\runneradmin\AppData\Local\Temp\pytest-of-runneradmin\pytest-0\popen-gw2\test_vcr_record_replay_determi0\spaced eval tmp\cairnmind-eval-22222222\worktree"
            },
            "pad": "x" * 3000,
        },
        ensure_ascii=False,
    )[:2500]
    for st_short, st_long in (
        (win_short_state, win_long_state),
        (
            json.dumps(
                {
                    "project": {"root": r"C:\Temp\t1\cairnmind-eval-11111111\worktree"},
                    "records": [
                        {
                            "created_at": "2026-12-03T18:58:14.289642+00:00",
                            "updated_at": "2026-12-03T18:58:15.123456+00:00",
                            "evidence_earliest": "2026-12-03T18:58:16.654321Z",
                            "evidence_latest": "2026-12-03T18:58:17+02:00",
                        }
                        for _ in range(12)
                    ],
                    "workflow": {"worktree": r"C:\Temp\t1\cairnmind-eval-11111111\worktree"},
                },
                ensure_ascii=False,
            )[:2500],
            json.dumps(
                {
                    "project": {
                        "root": r"C:\Users\runneradmin\AppData\Local\Temp\pytest-of-runneradmin\pytest-0\popen-gw2\test_vcr_record_replay_determi0\spaced eval tmp\cairnmind-eval-22222222\worktree"
                    },
                    "records": [
                        {
                            "created_at": "2026-12-03T18:58:14.289642+00:00",
                            "updated_at": "2026-12-03T18:58:15.123456+00:00",
                            "evidence_earliest": "2026-12-03T18:58:16.654321Z",
                            "evidence_latest": "2026-12-03T18:58:17+02:00",
                        }
                        for _ in range(12)
                    ],
                    "workflow": {
                        "worktree": r"C:\Users\runneradmin\AppData\Local\Temp\pytest-of-runneradmin\pytest-0\popen-gw2\test_vcr_record_replay_determi0\spaced eval tmp\cairnmind-eval-22222222\worktree"
                    },
                },
                ensure_ascii=False,
            )[:2500],
        ),
        (
            json.dumps(
                {
                    "project": {"root": r"C:\Temp\t1\cairnmind-eval-11111111\worktree"},
                    "records": [
                        {"created_at": "2026-12-03T18:58:14.289642+00:00", "updated_at": "2026-12-03T18:58:15.123456+00:00"}
                        for _ in range(12)
                    ],
                },
                ensure_ascii=False,
            )[:1000],
            json.dumps(
                {
                    "project": {
                        "root": r"C:\Users\runneradmin\AppData\Local\Temp\pytest-of-runneradmin\pytest-0\popen-gw2\test_vcr_record_replay_determi0\spaced eval tmp\cairnmind-eval-22222222\worktree"
                    },
                    "records": [
                        {"created_at": "2026-12-03T18:58:14.289642+00:00", "updated_at": "2026-12-03T18:58:15.123456+00:00"}
                        for _ in range(12)
                    ],
                },
                ensure_ascii=False,
            )[:1000],
        ),
    ):
        assert request_key(
            "chat",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"question": "q", "project_state_excerpt": st_short, "state_truncated": True},
                            ensure_ascii=False,
                        ),
                    }
                ]
            },
        ) == request_key(
            "chat",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"question": "q", "project_state_excerpt": st_long, "state_truncated": True},
                            ensure_ascii=False,
                        ),
                    }
                ]
            },
        )

    # 5. deterministic_uuid4 supplies strictly monotonic sql.utc_now timestamps and restores lazily imported modules.
    import sys
    import types

    from cairnmind.storage import sql as storage_sql

    probe_name = "cairnmind._vcr_lazy_test_probe"
    sys.modules.pop(probe_name, None)
    probe_mod = types.ModuleType(probe_name)
    probe_mod.utc_now = storage_sql.utc_now  # type: ignore[attr-defined]
    try:
        with deterministic_uuid4("vcr-clock-seed"):
            sys.modules[probe_name] = probe_mod
            probe_mod.utc_now = storage_sql.utc_now  # type: ignore[attr-defined]
            ts_a = storage_sql.utc_now()
            ts_b = probe_mod.utc_now()  # type: ignore[attr-defined]
        assert probe_mod.utc_now is storage_sql.utc_now  # type: ignore[attr-defined]
        assert not probe_mod.utc_now().startswith("2026-01-01T00:00:00.")  # type: ignore[attr-defined]
        with deterministic_uuid4("vcr-clock-seed"):
            ts_a2 = storage_sql.utc_now()
            ts_b2 = probe_mod.utc_now()  # type: ignore[attr-defined]
        assert ts_a == ts_a2 and ts_b == ts_b2 and ts_b > ts_a
        assert probe_mod.utc_now is storage_sql.utc_now  # type: ignore[attr-defined]
    finally:
        sys.modules.pop(probe_name, None)
