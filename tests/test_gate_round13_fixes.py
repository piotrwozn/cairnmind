"""Release-gate Round 13 regression tests (#723-#728)."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import own_package
from fastapi.testclient import TestClient
from textual.app import App, ComposeResult
from textual.widgets import Button, TextArea
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings, resolved_backend
from cairnmind.memory import secret_mask
from cairnmind.memory.code_decisions import set_decision_source
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.quote_healing import heal_project_quotes, heal_snapshot_package
from cairnmind.memory.scan import scan_diff
from cairnmind.scip.ingest import index_project
from cairnmind.service import create_app
from cairnmind.storage import migration
from cairnmind.storage.storage_query import db_find
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import CreateFactRequest, CreateTaskRequest
from cairnmind.ui.server import create_ui_app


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


def _sqlite_store(tmp_path: Path, name: str = "data") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="test-token")
    settings.save()
    return Store(data_dir, settings=settings)


# ---------------------------------------------------------------------------
# #723 — Forward --backend / --db-path across deferred CLI calls, init, serve
# ---------------------------------------------------------------------------


def test_init_backend_sqlite_does_not_persist_connect_url_or_echo_saved_note(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "https://remote.example:2490")
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)

    runner = CliRunner()
    fresh = tmp_path / "fresh-sqlite"
    res = runner.invoke(cli.app, ["--data-dir", str(fresh), "init", "--backend", "sqlite", "--json"])
    assert res.exit_code == 0, res.output
    cfg = json.loads((fresh / "config.json").read_text(encoding="utf-8"))
    assert cfg["storage_backend"] == "sqlite"
    assert cfg.get("arcade_connect_url", "") == ""
    assert "db.example" not in res.stderr
    assert "remote.example" not in res.stderr

    bad_dir = tmp_path / "bad-init"
    bad = runner.invoke(cli.app, ["--data-dir", str(bad_dir), "init", "--backend", "invalid-kind"])
    assert bad.exit_code != 0
    assert not (bad_dir / "config.json").exists()


def test_deferred_cli_writes_preserve_backend_and_db_path_overrides(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "https://remote.example:2490")
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)

    data_dir = tmp_path / "data"
    alt_db = tmp_path / "alt.db"
    alt_settings = Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(alt_db))
    repo, _ = _init_repo(tmp_path, {"src/app.py": "# DECISION: Keep override\ndef f():\n    return 1\n"})
    alt_store = Store(data_dir, settings=alt_settings)
    try:
        alt_store.add_project("demo", repo)
    finally:
        alt_store.close()

    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "--data-dir",
            str(data_dir),
            "--backend",
            "sqlite",
            "--db-path",
            str(alt_db),
            "memory",
            "decisions",
            "demo",
            "comments",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["decision_source"] == "comments"
    cfg = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg.get("arcade_connect_url", "") == ""
    assert not (data_dir / "state.db").exists()
    assert alt_db.is_file()

    # Importer list/add/remove on fresh dir with --backend sqlite must not persist env CAIRNMIND_ARCADE_CONNECT_URL.
    imp_dir = tmp_path / "imp-data"
    imp_res = runner.invoke(cli.app, ["--data-dir", str(imp_dir), "--backend", "sqlite", "importer", "list", "--json"])
    assert imp_res.exit_code == 0, imp_res.output
    imp_cfg = json.loads((imp_dir / "config.json").read_text(encoding="utf-8"))
    assert imp_cfg.get("storage_backend", "") == ""
    assert imp_cfg.get("arcade_connect_url", "") == ""


def test_ensure_service_forwards_overridden_backend_and_db_path(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)
    data_dir = tmp_path / "svc-data"
    base = Settings(data_dir=data_dir, storage_backend="arcade", engine_mode="managed", token="test-token")
    base.save()
    alt_db = tmp_path / "override.db"
    overridden = Settings(data_dir=data_dir, storage_backend="sqlite", db_path=str(alt_db), token="test-token")

    answers = iter([False, True])
    monkeypatch.setattr(cli, "service_alive", lambda s: next(answers))
    spawned: list[list[str]] = []

    class Proc:
        pid = 99999

        def poll(self):
            return None

    def popen(command, **kwargs):
        spawned.append(list(command))
        return Proc()

    own_package(monkeypatch, "cairnmind", "subprocess", Popen=popen)
    monkeypatch.setattr(cli, "_wait_for_start", lambda *a, **kw: True)
    monkeypatch.setattr("cairnmind.storage.store_writer.inspect", lambda s: {"role": "writer"})

    assert cli.ensure_service(overridden) is True
    assert len(spawned) == 1
    cmd = spawned[0]
    assert cmd[:7] == [sys.executable, "-I", "-m", "cairnmind", "--data-dir", str(data_dir), "--backend"]
    assert cmd[7] == "sqlite"
    assert "--db-path" in cmd and str(alt_db) in cmd
    assert cmd.index("--backend") < cmd.index("serve")
    assert cmd.index("--db-path") < cmd.index("serve")

    # End-to-end: create_app(overridden) must open the overridden SQLite db_path instead of config.json's ArcadeDB.
    class _NoInference:
        async def models(self):
            return []

        async def chat(self, *args, **kwargs):
            return {}

        async def embed(self, *args, **kwargs):
            return []

    svc_app = create_app(overridden, start_worker=False, ollama=_NoInference())
    try:
        assert svc_app.state.store.settings.storage_backend == "sqlite"
        assert svc_app.state.store.settings.db_path == str(alt_db)
        assert alt_db.is_file()
    finally:
        svc_app.state.store.close()

    # Bare Settings(data_dir=..., token=...) (arcade_database=="") must hydrate from config.json/env cleanly.
    bare_dir = tmp_path / "bare-svc"
    bare_cfg = Settings.load(bare_dir, create=True, backend="sqlite")
    bare_cfg.save()
    bare_settings = Settings(data_dir=bare_dir, token=bare_cfg.token)
    assert bare_settings.arcade_database == ""
    bare_app = create_app(bare_settings, start_worker=False, ollama=_NoInference())
    try:
        assert bare_app.state.store.settings.arcade_database != ""
    finally:
        bare_app.state.store.close()


# ---------------------------------------------------------------------------
# #724 — Migration _cutover_done, reload-before-archive ordering, failed cleanup
# ---------------------------------------------------------------------------


def test_migration_cutover_done_false_does_not_skip_or_refuse_abort(tmp_path: Path) -> None:
    data_dir = tmp_path / "mig-data"
    cfg = Settings(data_dir=data_dir, storage_backend="arcade", engine_mode="managed")
    cfg.save()
    running_state = {
        "migration_id": "m1",
        "direction": "sqlite_to_arcade",
        "status": "running",
        "cutover_done": False,
        "target_namespace": cfg.arcade_database,
    }
    assert migration._cutover_done(cfg, running_state, "arcade") is False
    cutting_over_state = {**running_state, "status": "cutting_over"}
    assert migration._cutover_done(cfg, cutting_over_state, "arcade") is True
    # Legacy checkpoint without cutover_done preserves pre-existing fallback.
    legacy_state = {"migration_id": "m0", "direction": "sqlite_to_arcade", "status": "running"}
    assert migration._cutover_done(cfg, legacy_state, "arcade") is True


def test_migration_resumed_cleanup_reloads_service_before_archiving_sqlite(
    tmp_path: Path,
    monkeypatch,
) -> None:
    data_dir = tmp_path / "mig-order"
    settings = Settings(data_dir=data_dir, storage_backend="arcade")
    settings.save()
    db_file = data_dir / "state.db"
    db_file.write_bytes(b"sqlite-bytes")

    events: list[tuple[str, bool]] = []
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "m-order",
            "direction": "sqlite_to_arcade",
            "status": "cutover_done",
            "started_at": "2026-12-03T00:00:00+00:00",
            "cutover_done": True,
            "target_namespace": settings.arcade_database,
            "source_db_path": str(db_file),
            "total_rows": 3,
            "sha256": "abc",
        },
    )
    migration._atomic_write_json(
        migration.migration_marker_path(data_dir),
        {"migration_id": "m-order", "direction": "sqlite_to_arcade"},
    )

    monkeypatch.setattr(
        migration,
        "_notify_service_reload",
        lambda s: events.append(("reload", migration.is_migration_in_progress(data_dir))) or {"reloaded": True},
    )

    def fake_archive(path: Path) -> Path:
        events.append(("archive", migration.is_migration_in_progress(data_dir)))
        dst = path.with_name(path.name + ".migrated-test")
        path.replace(dst)
        return dst

    monkeypatch.setattr(migration, "_archive_sqlite_file", fake_archive)

    res = migration.migrate(settings, resume=True)
    assert res["resumed_cleanup"] is True
    assert events == [("reload", False), ("archive", False)]


def test_abort_migration_keeps_state_pinned_when_arcade_cleanup_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    data_dir = tmp_path / "unpinned-mig"
    cfg = Settings(data_dir=data_dir, storage_backend="")
    cfg.save()
    (data_dir / "state.db").write_bytes(b"sqlite")
    (data_dir / "arcade" / "databases" / "cairnmind").mkdir(parents=True)
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "m-abort",
            "direction": "sqlite_to_arcade",
            "status": "running",
            "cutover_done": False,
            "target_namespace": "cairnmind",
            "created_target_database": True,
        },
    )
    migration._atomic_write_json(
        migration.migration_marker_path(data_dir),
        {"migration_id": "m-abort", "direction": "sqlite_to_arcade"},
    )
    monkeypatch.setattr(
        migration,
        "_drop_created_arcade_database",
        lambda s, ns: (_ for _ in ()).throw(RuntimeError("engine unreachable")),
    )
    monkeypatch.setattr(
        migration,
        "_open_store_for_backend",
        lambda s, **kw: (_ for _ in ()).throw(RuntimeError("engine unreachable")),
    )

    with pytest.raises(migration.MigrationRefused) as exc_info:
        migration.abort_migration(Settings.load(data_dir, create=False))
    assert exc_info.value.code == "cleanup_failed"
    # Critical: checkpoint stays on disk so resolved_backend does not flip to incomplete ArcadeDB.
    assert migration.migration_state_path(data_dir).is_file()
    assert resolved_backend(Settings.load(data_dir, create=False)) == "sqlite"


def test_abort_migration_keeps_state_when_target_sqlite_unlink_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    data_dir = tmp_path / "unpinned-rev"
    cfg = Settings(data_dir=data_dir, storage_backend="")
    cfg.save()
    target_db = data_dir / "state.db"
    target_db.write_bytes(b"partial-sqlite")
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "m-rev",
            "direction": "arcade_to_sqlite",
            "status": "running",
            "cutover_done": False,
            "target_db_path": str(target_db),
        },
    )
    migration._atomic_write_json(
        migration.migration_marker_path(data_dir),
        {"migration_id": "m-rev", "direction": "arcade_to_sqlite"},
    )
    orig_unlink = Path.unlink

    def fail_target_unlink(self: Path, missing_ok: bool = False):
        if self == target_db:
            raise PermissionError("held open")
        return orig_unlink(self, missing_ok=missing_ok)

    class _LockedTargetPath(type(Path())):
        def unlink(self, missing_ok: bool = False) -> None:
            fail_target_unlink(self, missing_ok=missing_ok)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(migration, "Path", _LockedTargetPath)
        with pytest.raises(migration.MigrationRefused) as exc_info:
            migration.abort_migration(Settings.load(data_dir, create=False))
    assert exc_info.value.code == "cleanup_failed"
    assert migration.migration_state_path(data_dir).is_file()
    assert resolved_backend(Settings.load(data_dir, create=False)) == "arcade"


# ---------------------------------------------------------------------------
# #725 — Live UI provenance, degraded drafts, drift_monitor, scoping, export 503
# ---------------------------------------------------------------------------


def test_live_ui_deleted_file_degraded_drafts_drift_monitor_plan_limit_and_export_503(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo, _ = _init_repo(
        tmp_path,
        {
            "src/app.py": "def run():\n    return 'ok'\n",
            "src/temp.py": "TEMP = 1\n",
        },
    )
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("ui-r13", repo)
        pid = proj["id"]
        bus = UiEventBus()
        adapter = LiveUiAdapter(store, store.settings, bus)

        # 1. Create unlinked task and unscoped/scoped cockpit facts -> must stay UNVERIFIED & degraded on snapshot!
        t_resp = adapter.create_task(CreateTaskRequest(title="Stand-alone draft"), pid)
        assert t_resp["task"]["evidence_status"] == "UNVERIFIED"
        f_unscoped = adapter.create_fact(
            CreateFactRequest(kind="fact", key="ui.unscoped", title="Unscoped", content="Manual claim"),
            pid,
        )
        assert f_unscoped["claim"]["provenance_status"] == "UNVERIFIED"
        f_file = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="ui.temp",
                title="Temp rule",
                content="TEMP is 1",
                source_path="src/temp.py",
                line_start=1,
                line_end=1,
                verbatim_quote="TEMP = 1",
            ),
            pid,
        )

        # Delete src/temp.py -> both snapshot() and reverify() must report STALE / FILE_MISSING, NOT VERIFIED/MATCH.
        (repo / "src/temp.py").unlink()
        rev = adapter.reverify(pid)
        assert rev["stale_claims"] >= 1
        snap = adapter.snapshot(pid)
        claims_by_id = {c["id"]: c for c in snap["claims"]}
        assert claims_by_id[f_file["claim"]["id"]]["provenance_status"] == "STALE"
        assert claims_by_id[f_file["claim"]["id"]]["drift_kind"] == "FILE_MISSING"
        assert claims_by_id[f_unscoped["claim"]["id"]]["provenance_status"] == "UNVERIFIED"
        assert claims_by_id[f_unscoped["claim"]["id"]]["origin"]["origin_evidence"] == "degraded"

        tasks_by_id = {t["id"]: t for t in snap["tasks"]}
        created_task = tasks_by_id[t_resp["task"]["id"]]
        assert created_task["evidence_status"] == "UNVERIFIED"
        assert created_task["evidence_verified"] == 0

        # 2. Unconfirmed plan (even if active) must NOT appear as drift_monitor().approved_plan.
        pm = PlanManager(store)
        p1 = pm.save(pid, {"title": "Unconfirmed active", "goal": "g"}, [{"key": "step-1", "content": "s1"}], "p1")
        pm.activate(pid, p1["plan"]["id"], worktree=str(repo.resolve()))
        dm = adapter.drift_monitor(project_arg=pid)
        assert dm["approved_plan"] is None

        # 3. 23 plans: tasks linked to the oldest plan (#23) must not collapse to Standalone Tasks.
        for idx in range(2, 24):
            pm.save(pid, {"title": f"Plan {idx}", "goal": "g"}, [{"key": f"s-{idx}", "content": f"do {idx}"}], f"p-{idx}")
        snap_many = adapter.snapshot(pid)
        assert len(snap_many["plans"]) == 23
        p1_tasks = [t for t in snap_many["tasks"] if t["plan_id"] == p1["plan"]["id"]]
        assert p1_tasks and p1_tasks[0]["plan_title"] == "Unconfirmed active"

        # 4. export_snapshot raises 503 (never 500 or 400) when secret_mask cannot read credentials.
        monkeypatch.setattr(secret_mask, "registered_secrets", lambda _s: (_ for _ in ()).throw(ValueError("bad secrets")))
        ui_app = create_ui_app(store=store, settings=store.settings, default_project=pid)
        with TestClient(ui_app, base_url="http://127.0.0.1:4310") as client:
            headers = {"Authorization": f"Bearer {ui_app.state.ui_auth.session_token}"}
            resp = client.post("/api/ui/actions/export-snapshot", json={"mode": "team", "preview": True}, headers=headers)
            assert resp.status_code == 503
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #726 — Consistent 404 from resolve_project across service HTTP routes
# ---------------------------------------------------------------------------


def test_service_routes_return_404_for_unknown_projects(tmp_path: Path) -> None:
    class _NoInference:
        async def models(self):
            pytest.fail("must not call models")

        async def chat(self, *args, **kwargs):
            pytest.fail("must not call chat")

        async def embed(self, *args, **kwargs):
            pytest.fail("must not call embed")

    store = _sqlite_store(tmp_path, "routes-data")
    try:
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        with TestClient(create_app(store.settings, start_worker=False, ollama=_NoInference(), store=store)) as client:
            for unknown in ("no-such-project", "stale-project-version"):
                routes = [
                    ("GET", "/status", {"project": unknown}),
                    ("GET", "/project-roots", {"project": unknown}),
                    ("GET", "/jobs", {"project": unknown}),
                    ("GET", "/jobs/missing-job", {"project": unknown}),
                    ("GET", "/memory/heal-audit", {"project": unknown}),
                    ("GET", "/memory/status", {"project": unknown}),
                    ("GET", "/plans", {"project": unknown}),
                    ("GET", "/plans/missing-plan", {"project": unknown}),
                    ("GET", "/context", {"project": unknown}),
                    ("GET", "/brief", {"project": unknown}),
                    ("GET", "/checks", {"project": unknown}),
                ]
                for method, path, params in routes:
                    resp = client.request(method, path, params=params, headers=headers)
                    assert resp.status_code == 404, (method, path, unknown, resp.status_code, resp.text)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #727 — Quote healing: leading-comment symbol_anchor, rename comment_anchor, ambiguous_context revert
# ---------------------------------------------------------------------------


def test_quote_healing_leading_comment_symbol_anchor_rename_and_ambiguous_revert(tmp_path: Path) -> None:
    repo, c1 = _init_repo(
        tmp_path,
        {
            "src/auth.py": "# DECISION: Enforce token length\ndef verify(tok: str) -> bool:\n    return len(tok) == 32\n",
            "src/old_mod.py": "def inner_fn():\n    # DECISION: Keep invariant\n    return 1\n",
            "README.md": "# Guide\n\nStable handbook note.\n",
        },
        name="heal-r13",
    )
    store = _sqlite_store(tmp_path, "heal-data")
    try:
        proj = store.add_project("heal-r13", repo)
        pid = proj["id"]
        set_decision_source(store, pid, "comments")
        index_project(store, pid)

        recs = store.list_records(pid)
        lead_rec = next(r for r in recs if "Enforce token length" in r["content"])
        inner_rec = next(r for r in recs if "Keep invariant" in r["content"])
        assert lead_rec["metadata"]["symbol_anchor"]["symbol"] == "verify"

        # 1. Shift leading comment + rename old_mod.py -> new_mod.py, then heal both.
        (repo / "src/auth.py").write_text(
            "# header\n# DECISION: Enforce token length\ndef verify(tok: str) -> bool:\n    return len(tok) == 32\n",
            encoding="utf-8",
        )
        _git(repo, "add", "src/auth.py")
        _git(repo, "mv", "src/old_mod.py", "src/new_mod.py")
        _git(repo, "commit", "--quiet", "-m", "shift and rename")
        c2 = _git(repo, "rev-parse", "HEAD")

        res = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        healed_ids = {item["record_id"] for item in res["healed"]}
        assert lead_rec["id"] in healed_ids
        assert inner_rec["id"] in healed_ids

        # Leading comment kept symbol_anchor; editing verify() body triggers scan_diff & evidence_states!
        after_lead = db_find(store, "records", {"id": lead_rec["id"]})[0]
        assert after_lead["metadata"]["symbol_anchor"]["symbol"] == "verify"

        # Renamed file updated comment_anchor.path to src/new_mod.py -> evidence_states stays anchored / present!
        after_inner = db_find(store, "records", {"id": inner_rec["id"]})[0]
        assert after_inner["metadata"]["comment_anchor"]["path"] == "src/new_mod.py"
        index_project(store, pid)
        st_inner = evidence_states(store, pid, [after_inner])[after_inner["id"]]
        assert st_inner["comment_state"] == "present"
        assert st_inner["evidence_state"] == "anchored"

        (repo / "src/auth.py").write_text(
            "# header\n# DECISION: Enforce token length\ndef verify(tok: str) -> bool:\n    return len(tok) == 64\n",
            encoding="utf-8",
        )
        _git(repo, "add", "src/auth.py")
        _git(repo, "commit", "--quiet", "-m", "mutate verify")
        index_project(store, pid)
        st_lead = evidence_states(store, pid, [after_lead])[after_lead["id"]]
        assert st_lead["symbol_state"] == "symbol_changed"
        diff_res = scan_diff(store, pid, c2, worktree=repo)
        assert any(r["id"] == lead_rec["id"] for r in diff_res["records"])

        # Snapshot package healing preserves leading-comment symbol_anchor and updates comment_anchor on rename.
        snap_repo, _ = _init_repo(
            tmp_path,
            {
                "src/auth.py": "# DECISION: Enforce token length\ndef verify(tok: str) -> bool:\n    return len(tok) == 32\n",
                "src/old_mod.py": "def inner_fn():\n    # DECISION: Keep invariant\n    return 1\n",
            },
            name="pkg-repo",
        )
        snap_store = _sqlite_store(tmp_path, "pkg-data")
        try:
            s_proj = snap_store.add_project("pkg-r13", snap_repo)
            spid = s_proj["id"]
            set_decision_source(snap_store, spid, "comments")
            index_project(snap_store, spid)
            MemoryManager(snap_store).snapshot(spid, snap_repo)
            manifest_path = snap_repo / ".memory" / "cairnmind" / "manifest.json"
            (snap_repo / "src/auth.py").write_text(
                "# header\n# DECISION: Enforce token length\ndef verify(tok: str) -> bool:\n    return len(tok) == 32\n",
                encoding="utf-8",
            )
            _git(snap_repo, "add", "src/auth.py")
            _git(snap_repo, "mv", "src/old_mod.py", "src/new_mod.py")
            _git(snap_repo, "commit", "--quiet", "-m", "pkg shift and rename")
            pkg_out = heal_snapshot_package(manifest_path, snap_repo, target_commit="HEAD", dry_run=False)
            assert len(pkg_out["healed"]) == 2
            healed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            rec_objs = [
                json.loads((manifest_path.parent / desc["path"]).read_text(encoding="utf-8"))
                for desc in healed_manifest["objects"]["records"]
            ]
            pkg_lead = next(r for r in rec_objs if "Enforce token length" in r["content"])
            pkg_inner = next(r for r in rec_objs if "Keep invariant" in r["content"])
            assert pkg_lead["metadata"]["symbol_anchor"]["symbol"] == "verify"
            assert pkg_inner["metadata"]["comment_anchor"]["path"] == "src/new_mod.py"
        finally:
            snap_store.close()

        # 2. ambiguous_context non-AST quote on c1 + unrelated commit c2 restores cleanly to healed on revert.
        c1_readme = "# Guide\n\nStable handbook note.\n"
        readme_src = store.snapshot(
            pid,
            str((repo / "README.md").resolve()),
            c1_readme,
            kind="document",
            metadata={
                "path": str((repo / "README.md").resolve()),
                "root": str(repo.resolve()),
                "relative_path": "README.md",
                "git_commit": c1,
            },
        )
        md_rec = store.remember(
            pid,
            {"kind": "fact", "key": "md.ambig", "content": "Handbook is stable.", "metadata": {"evidence": "Stable handbook note."}},
            [readme_src["id"]],
        )
        (repo / "README.md").write_text("# Guide\n\nStable handbook note.\n\nStable handbook note.\n", encoding="utf-8")
        amb = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert any(item["record_id"] == md_rec["id"] for item in amb["ambiguous_context"])
        (repo / "README.md").write_text(c1_readme, encoding="utf-8")
        restored = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert any(item["record_id"] == md_rec["id"] for item in restored["healed"])
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #728 — settle() waits for call_later()-queued Textual workers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_worker_settle_drains_call_later_worker() -> None:
    from test_api_worker import settle
    from textual import work

    class QueuedWorkerApp(App[None]):
        def __init__(self) -> None:
            super().__init__()
            self._queued = False
            self._busy = False
            self.finished = False

        def compose(self) -> ComposeResult:
            yield TextArea("", id="p")
            yield Button("Go", id="go")

        def on_button_pressed(self, _event: Button.Pressed) -> None:
            self._queued = True
            self.query_one("#p", TextArea).call_later(self._start)

        def _start(self) -> None:
            self._queued = False
            self.run_it()

        @work(exclusive=True)
        async def run_it(self) -> None:
            self._busy = True
            try:
                await asyncio.sleep(0.02)
                self.finished = True
            finally:
                self._busy = False

    app = QueuedWorkerApp()
    async with app.run_test() as pilot:
        await pilot.click("#go")
        await settle(app, pilot)
        assert app.finished is True
