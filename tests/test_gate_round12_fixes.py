"""Release-gate Round 12 regression tests (#718-#721)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import own_module
from fastapi import HTTPException
from typer.testing import CliRunner

import cairnmind.agents.evaluation as evaluation_mod
from cairnmind import cli
from cairnmind.agents.evaluation import _fixture_settings, _native_client, drop_fixture_database
from cairnmind.agents.injection_evaluation import run_injection_evaluation
from cairnmind.agents.memory_evaluation import run_memory_evaluation
from cairnmind.agents.repository_evaluation import _drop, _preflight, run_repository_evaluation
from cairnmind.agents.support import NAMES_SYSTEM, SUPPORT_SYSTEM
from cairnmind.cli_cmds import io as cli_io
from cairnmind.cli_cmds import topology
from cairnmind.config import Settings, is_own_variable, resolved_backend
from cairnmind.memory.code_decisions import comment_decision_key, set_decision_source
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.quote_healing import heal_project_quotes
from cairnmind.memory.scan import scan_diff
from cairnmind.scip.ingest import index_project
from cairnmind.storage import database_credentials, database_mode, engine, migration, store_size, store_writer
from cairnmind.storage.storage_query import db_find
from cairnmind.store import Store
from cairnmind.terminal import setup_change, setup_profiles, terminal_setup
from cairnmind.terminal.inspector import Inspector
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import CloneVersionRequest, CreateFactRequest, CreateTaskRequest

SHIPPED_INJECTION_FIXTURE = Path(__file__).resolve().parents[1] / "docs" / "evaluation" / "injection-fixture.json"


@pytest.fixture(autouse=True)
def _clean_cairnmind_env(monkeypatch):
    for key in [k for k in os.environ if is_own_variable(k)]:
        monkeypatch.delenv(key, raising=False)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


def _sqlite_store(base_dir: Path) -> Store:
    data_dir = base_dir / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings, backend="sqlite")


def _private_password_file(base_dir: Path, name: str = "db-pw.txt") -> str:
    pw_file = base_dir / name
    pw_file.write_text("S3cret-passphrase!\n", encoding="utf-8")
    os.chmod(pw_file, 0o600)
    return str(pw_file)


# ---------------------------------------------------------------------------
# Class 1 (#718): storage_backend / db_path / connect-only profile consistency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["storage_backend", "db_path"])
def test_setup_remote_db_from_sqlite_inspects_remote_and_clears_sqlite_fields(tmp_path: Path, monkeypatch, mode: str) -> None:
    data_dir = tmp_path / "data"
    local_db = tmp_path / "custom-local.db"
    settings = Settings.load(data_dir, create=True)
    if mode == "storage_backend":
        settings.storage_backend = "sqlite"
    else:
        settings.storage_backend = ""
        settings.db_path = str(local_db)
    settings.save()
    (data_dir / "state.db").write_bytes(b"sqlite")

    remote_url = "https://db.example.org:2490"
    pw_file = _private_password_file(tmp_path)
    inspected_candidates: list[Settings] = []

    monkeypatch.setattr(
        database_credentials,
        "doctor_block",
        lambda cand: {"available": True, "database_available": True, "version": settings.arcade_version, "error": None},
    )

    def fake_inspect(cand: Settings) -> dict:
        inspected_candidates.append(cand)
        return {"role": "writer", "reason": "", "problem": None}

    monkeypatch.setattr(store_writer, "inspect", fake_inspect)

    loaded = Settings.load(data_dir, create=False)
    req = setup_profiles.Request("remote-db", url=remote_url, user="cairnmind", database="remote_db", password_file=pw_file)
    result = setup_profiles.run(loaded, req, yes=True, say=lambda _: None)

    assert len(inspected_candidates) >= 1
    for cand in inspected_candidates:
        assert resolved_backend(cand) == "arcade"
        assert cand.storage_backend == "arcade"
        assert cand.db_path == ""

    assert result["applied"] is True
    reloaded = Settings.load(data_dir, create=False)
    assert reloaded.storage_backend == "arcade"
    assert reloaded.db_path == ""
    assert reloaded.arcade_connect_url == remote_url
    assert resolved_backend(reloaded) == "arcade"
    assert database_mode.connect_only(reloaded) is True


def test_setup_remote_db_from_sqlite_respects_writer_other_and_restore_unfinished(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()

    pw_file = _private_password_file(tmp_path)
    req = setup_profiles.Request(
        "remote-db",
        url="https://db.example.org:2490",
        user="cairnmind",
        database="remote_db",
        password_file=pw_file,
    )
    monkeypatch.setattr(
        database_credentials,
        "doctor_block",
        lambda cand: {"available": True, "database_available": True, "version": settings.arcade_version, "error": None},
    )

    monkeypatch.setattr(
        store_writer,
        "inspect",
        lambda cand: {"role": "reader", "reason": "Another installation holds the writer lock."},
    )
    preview = setup_profiles.run(Settings.load(data_dir, create=False), req, yes=False, say=lambda _: None)
    assert setup_change.target_refusal(preview, req) is not None

    monkeypatch.setattr(
        store_writer,
        "inspect",
        lambda cand: {"role": "unknown", "restore_unfinished": True, "reason": "Restore in progress"},
    )
    with pytest.raises(setup_profiles.SetupRefused):
        setup_profiles.run(Settings.load(data_dir, create=False), req, yes=False, say=lambda _: None)


@pytest.mark.parametrize(
    "var_name",
    ["CAIRNMIND_BACKEND", "CAIRNMIND_STORAGE_BACKEND", "CAIRNMIND_DB_PATH"],
)
def test_setup_environment_problem_refuses_backend_and_db_path_vars(tmp_path: Path, monkeypatch, var_name: str) -> None:
    monkeypatch.setenv(var_name, "sqlite" if "BACKEND" in var_name else str(tmp_path / "x.db"))
    settings = Settings.load(tmp_path / "data", create=True)
    refusal = setup_profiles.environment_problem(settings)
    assert refusal is not None
    assert var_name in str(refusal)


def test_setup_local_on_sqlite_and_legacy_split_brain_never_corrupts_or_starts_engine(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.arcade_connect_url = "https://db.example.org:2490"
    settings.arcade_url = "https://db.example.org:2490"
    settings.arcade_password_file = _private_password_file(tmp_path)
    settings.save()

    engine_calls: list[str] = []
    monkeypatch.setattr(engine, "start_command", lambda *a, **kw: engine_calls.append("start") or {})

    loaded = Settings.load(data_dir, create=False)
    assert database_mode.connect_only(loaded) is False

    with pytest.raises(setup_profiles.SetupRefused):
        setup_profiles.run(
            loaded,
            setup_profiles.Request("local", backup=str(tmp_path / "b.tar.gz")),
            yes=False,
            say=lambda _: None,
        )

    res = setup_profiles.run(loaded, setup_profiles.Request("local"), yes=False, say=lambda _: None)
    assert res["changes"] == []
    assert engine_calls == []


def test_clear_connect_only_fields_init_and_settings_load_create_on_sqlite(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    cfg_path = data_dir / "config.json"
    s0 = Settings.load(data_dir, create=True)
    s0.storage_backend = "sqlite"
    s0.save()

    # Subsequent Settings.load(create=True) on SQLite must NOT persist CAIRNMIND_ARCADE_CONNECT_URL into config.json.
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "https://env-db.example.org:2490")
    loaded = Settings.load(data_dir, create=True)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw.get("arcade_connect_url", "") == ""
    assert database_mode.connect_only_configured(loaded) is True
    assert database_mode.connect_only(loaded) is False

    # cairnmind init --backend sqlite clears stale connect-only fields.
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL")
    pw_file = _private_password_file(tmp_path)
    dirty = Settings.load(data_dir, create=False)
    dirty.arcade_connect_url = "https://db.example.org:2490"
    dirty.arcade_url = "https://db.example.org:2490"
    dirty.arcade_user = "alice"
    dirty.arcade_database = "remote_db"
    dirty.arcade_password_file = pw_file
    dirty.save()

    runner = CliRunner()
    res = runner.invoke(cli.app, ["--data-dir", str(data_dir), "init", "--backend", "sqlite"])
    assert res.exit_code == 0, res.output

    cleaned = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cleaned["storage_backend"] == "sqlite"
    assert cleaned["arcade_connect_url"] == ""
    assert cleaned["arcade_password_file"] == ""
    assert cleaned["arcade_ca_file"] == ""
    assert cleaned["arcade_user"] == "root"
    assert cleaned["arcade_url"] == Settings.arcade_url

    # clear_connect_only_fields clears kept overrides too so Settings.save() cannot resurrect them.
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "https://kept.example.org:2490")
    with_env = Settings.load(data_dir, create=False)
    database_mode.clear_connect_only_fields(with_env)
    with_env.save()
    assert json.loads(cfg_path.read_text(encoding="utf-8")).get("arcade_connect_url", "") == ""


def test_topology_store_size_status_and_terminal_setup_render_sqlite(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    # Even with stale connect-only values in memory, SQLite topology/summary must report SQLite without credential errors.
    settings.arcade_connect_url = "https://db.example.org:2490"
    settings.arcade_password_file = str(tmp_path / "missing-pw.txt")

    place = topology.topology(settings)
    assert place["storage"]["mode"] == "sqlite"
    assert "problem" not in place["storage"]
    assert all(item["kind"] not in {"engine", "database"} for item in place["this_machine"])
    assert "SQLite" in place["lines"][0]

    pl_lines = topology.lines(place, "pl")
    assert "SQLite" in pl_lines[0]
    storage_word, has_problem = topology.status_words(place)[0]
    assert storage_word == topology.WORD_SQLITE
    assert has_problem is False

    rendered = terminal_setup.describe({"topology": place}, "pl")
    assert "SQLite" in rendered

    disk = store_size._disk(settings)
    assert disk["storage"]["mode"] == "sqlite"
    assert database_mode.storage_summary(settings)["mode"] == "sqlite"
    cli_io._managed_only(settings, "evaluation")


def test_migrate_to_sqlite_from_connect_only_clears_remote_fields(tmp_path: Path, monkeypatch) -> None:
    src_data = tmp_path / "fake-arcade-src"
    src_settings = Settings.load(src_data, create=True)
    src_settings.storage_backend = "sqlite"
    src_settings.save()
    src_store_seed = Store(src_data, settings=src_settings, backend="sqlite")
    try:
        proj = src_store_seed.add_project("migrated-proj", tmp_path)
        src_note = src_store_seed.snapshot(proj["id"], "ui://note/1", "Migrated memory fact.", kind="manual")
        src_store_seed.remember(
            proj["id"],
            {"kind": "fact", "key": "mig.fact", "content": "Migrated memory fact.", "metadata": {"evidence": "Migrated memory fact."}},
            [src_note["id"]],
        )
    finally:
        src_store_seed.close()

    data_dir = tmp_path / "target-data"
    pw_file = _private_password_file(tmp_path)
    remote_url = "https://arcade.example.org:2490"
    cfg = Settings.load(data_dir, create=True)
    cfg.arcade_connect_url = remote_url
    cfg.arcade_url = remote_url
    cfg.arcade_user = "alice"
    cfg.arcade_database = "remote_prod_db"
    cfg.arcade_password_file = pw_file
    cfg.save()

    real_open = migration._open_store_for_backend

    def fake_open(s: Settings, *, backend: str, database: str | None = None, db_path: str | None = None):
        if backend == "arcade":
            return Store(src_data, settings=Settings.load(src_data, create=False), backend="sqlite"), s
        return real_open(s, backend=backend, database=database, db_path=db_path)

    monkeypatch.setattr(migration, "_open_store_for_backend", fake_open)

    result = migration.migrate(Settings.load(data_dir, create=False), to="sqlite")
    assert result["migrated"] is True

    raw = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert raw["storage_backend"] == "sqlite"
    assert raw["arcade_connect_url"] == ""
    assert raw["arcade_password_file"] == ""
    assert raw["arcade_ca_file"] == ""
    assert raw["arcade_user"] == "root"
    assert raw["arcade_url"] == Settings.arcade_url

    reloaded = Settings.load(data_dir, create=False)
    assert resolved_backend(reloaded) == "sqlite"
    assert database_mode.connect_only(reloaded) is False
    assert topology.topology(reloaded)["storage"]["mode"] == "sqlite"


# ---------------------------------------------------------------------------
# Class 2 (#719): Live UI DTO projection across snapshot, versions, clone-draft
# ---------------------------------------------------------------------------


def test_live_snapshot_versions_diff_and_clone_draft_preserve_all_fields(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "src/app.py": "\n".join([
                "def check_gate(x: int) -> bool:",
                "    # line 2",
                "    # line 3",
                "    return x > 0",
                "",
            ]),
            ".env": "SECRET_TOKEN=topsecret\n",
        },
    )
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("ui-proj", repo)
        pid = proj["id"]
        adapter = LiveUiAdapter(store, store.settings, UiEventBus())

        # 1. Cockpit create_fact -> snapshot() must preserve title, source_path, line bounds, verbatim_quote, sha.
        fact_res = adapter.create_fact(
            CreateFactRequest(
                kind="decision",
                key="gate.positive",
                title="Positive gate invariant",
                content="check_gate accepts strictly positive integers.",
                source_path="src/app.py",
                line_start=4,
                line_end=4,
                verbatim_quote="return x > 0",
            ),
            project_arg=pid,
        )
        claim_id = fact_res["claim"]["id"]
        assert fact_res["claim"]["title"] == "Positive gate invariant"

        # Unsafe .env source_path on manual claim must NEVER leak out of snapshot().
        unsafe_res = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="secret.path",
                title="Unsafe path claim",
                content="Attempt to point at secret file.",
                source_path=".env",
                verbatim_quote="SECRET_TOKEN",
            ),
            project_arg=pid,
        )

        # 2. Task creation + update -> v2, and claim update -> v2.
        task_res = adapter.create_task(
            CreateTaskRequest(
                title="Verify positive gate",
                external_ref="REL-101",
                scope=["src/app.py"],
                acceptance_criteria=["Negative input returns False"],
                status="draft",
            ),
            project_arg=pid,
        )
        task_id = task_res["task"]["id"]

        snap = adapter.snapshot(pid)
        claims_by_id = {c["id"]: c for c in snap["claims"]}
        assert claims_by_id[claim_id]["title"] == "Positive gate invariant"
        assert claims_by_id[claim_id]["source_path"] == "src/app.py"
        assert claims_by_id[claim_id]["line_start"] == 4
        assert claims_by_id[claim_id]["recorded_sha256"] == fact_res["claim"]["recorded_sha256"]
        assert claims_by_id[unsafe_res["claim"]["id"]]["source_path"] == ""

        # Update claim v1 -> v2 and task v1 -> v2 via Store so record_revisions contains raw MemoryRecords.
        note = store.snapshot(pid, "ui://note/v2", "check_gate returns x > 0 strictly.", kind="manual")
        store.remember(
            pid,
            {
                "id": claim_id,
                "kind": "decision",
                "key": "gate.positive",
                "expected_version": 1,
                "content": "check_gate enforces x > 0 strictly.",
                "metadata": {
                    "title": "Positive gate invariant v2",
                    "source_path": "src/app.py",
                    "line_start": 4,
                    "line_end": 4,
                    "evidence": "return x > 0",
                },
            },
            [note["id"]],
        )
        store.remember(
            pid,
            {
                "id": task_id,
                "kind": "task",
                "expected_version": 1,
                "content": "Verify positive gate v2",
                "metadata": {
                    "scope": ["src/app.py", "tests/"],
                    "acceptance_criteria": ["Negative input returns False", "Zero returns False"],
                    "external_ref": "REL-101",
                },
            },
            [note["id"]],
        )

        # get_versions + diff on claim & task must return projected UI DTOs and field diffs.
        claim_vers = adapter.get_versions("claim", claim_id, project_arg=pid)
        assert len(claim_vers["versions"]) == 2
        v1_claim_snap = claim_vers["versions"][0]["snapshot"]
        assert v1_claim_snap["title"] == "Positive gate invariant"
        assert v1_claim_snap["source_path"] == "src/app.py"
        assert v1_claim_snap["verbatim_quote"] == "return x > 0"
        assert any(c["field"] == "title" for c in claim_vers["diff"])

        task_vers = adapter.get_versions("task", task_id, project_arg=pid)
        assert len(task_vers["versions"]) == 2
        assert any(c["field"] == "acceptance_criteria" for c in task_vers["diff"])

        # clone_version_as_draft on v1 must preserve claim and task fields, never falling back to UUIDs/empty lists.
        cloned_claim = adapter.clone_version_as_draft(
            "claim",
            claim_id,
            CloneVersionRequest(source_version=1),
            project_arg=pid,
        )["draft_claim"]
        assert "Positive gate invariant" in cloned_claim["title"]
        assert claim_id not in cloned_claim["title"]
        assert cloned_claim["content"] == "check_gate accepts strictly positive integers."
        assert cloned_claim["source_path"] == "src/app.py"
        assert cloned_claim["line_start"] == 4
        assert cloned_claim["verbatim_quote"] == "return x > 0"

        cloned_task = adapter.clone_version_as_draft(
            "task",
            task_id,
            CloneVersionRequest(source_version=1),
            project_arg=pid,
        )["draft_task"]
        assert "Verify positive gate" in cloned_task["title"]
        assert task_id not in cloned_task["title"]
        assert cloned_task["source_paths"] == ["src/app.py"]
        assert cloned_task["acceptance_criteria"] == ["Negative input returns False"]
        assert cloned_task["external_ref"] == "REL-101"

        # File-backed MCP claim without metadata.title or metadata.source_path must resolve both via linked code source.
        code_src = store.snapshot(
            pid,
            str((repo / "src/app.py").resolve()),
            (repo / "src/app.py").read_text(encoding="utf-8"),
            kind="code",
            metadata={"path": str((repo / "src/app.py").resolve()), "root": str(repo.resolve()), "relative_path": "src/app.py"},
        )
        mcp_claim = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "mcp.code.fact",
                "status": "proposed",
                "content": "check_gate validates positive values.",
                "metadata": {"evidence": "return x > 0"},
            },
            [code_src["id"]],
        )
        mcp_clone = adapter.clone_version_as_draft(
            "claim",
            mcp_claim["id"],
            CloneVersionRequest(source_version=1),
            project_arg=pid,
        )["draft_claim"]
        assert "check_gate validates positive values." in mcp_clone["title"]
        assert mcp_clone["source_path"] == "src/app.py"
        assert mcp_clone["verbatim_quote"] == "return x > 0"

        # Plan with long goal/title cloned must raise 403 person_act_refused, NEVER 500 ValidationError.
        long_title = "P" * 350
        long_goal = "G" * 4500
        saved_plan = PlanManager(store).save(
            pid,
            {"title": long_title, "goal": long_goal, "status": "draft"},
            [{"key": "s1", "content": "First step", "scope": ["src/app.py"]}],
            idempotency_key="r12-long-plan",
        )
        plan_vers = adapter.get_versions("plan", saved_plan["plan"]["id"], project_arg=pid)
        assert plan_vers["versions"][0]["snapshot"]["step_count"] == 1
        assert plan_vers["versions"][0]["snapshot"]["steps"][0]["key"] == "s1"
        with pytest.raises(HTTPException) as exc_info:
            adapter.clone_version_as_draft(
                "plan",
                saved_plan["plan"]["id"],
                CloneVersionRequest(source_version=1),
                project_arg=pid,
            )
        assert exc_info.value.status_code == 403
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Class 3 (#720): Same-HEAD working-tree quote healing & derived anchors
# ---------------------------------------------------------------------------


def test_quote_healing_detects_same_head_working_tree_changes_and_reverts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    file_path = repo / "auth.py"
    c1 = _init_git_repo(
        repo,
        {
            "auth.py": "def verify(token: str) -> bool:\n    return len(token) == 32\n",
        },
    )
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("heal-proj", repo)
        pid = proj["id"]
        src_c1 = store.snapshot(
            pid,
            str(file_path.resolve()),
            file_path.read_text(encoding="utf-8"),
            kind="code",
            metadata={
                "path": str(file_path.resolve()),
                "root": str(repo.resolve()),
                "relative_path": "auth.py",
                "git_commit": c1,
            },
        )
        rec = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "auth.len",
                "status": "proposed",
                "content": "Token verification requires length 32.",
                "metadata": {"evidence": "return len(token) == 32", "evidence_lines": [2, 2]},
            },
            [src_c1["id"]],
        )

        # Commit c2 shifts the quote down by 3 lines -> heals onto c2.
        file_path.write_text(
            "def verify(token: str) -> bool:\n    # a\n    # b\n    # c\n    return len(token) == 32\n",
            encoding="utf-8",
        )
        _git(repo, "add", "auth.py")
        _git(repo, "commit", "--quiet", "-m", "shift")
        healed = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert healed["status"] == "completed"
        assert len(healed["healed"]) == 1

        # 1. Uncommitted move on same HEAD c2 must relocate quote, not short-circuit as unchanged.
        file_path.write_text(
            "def verify(token: str) -> bool:\n"
            + "".join(f"    # pad {i}\n" for i in range(6))
            + "    return len(token) == 32\n",
            encoding="utf-8",
        )
        moved = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert moved["status"] == "completed"
        assert len(moved["healed"]) == 1
        assert moved["unchanged_count"] == 0

        # 2. Uncommitted mutation on same HEAD c2 must mark validation_failed/stale_ref, not unchanged.
        broken_text = "def verify(token: str) -> bool:\n    return len(token) >= 64\n"
        file_path.write_text(broken_text, encoding="utf-8")
        mutated = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert len(mutated["validation_failed"]) + len(mutated["stale_ref"]) == 1
        assert mutated["unchanged_count"] == 0
        latest = db_find(store, "records", {"id": rec["id"]})[0]
        assert latest["metadata"]["quote_ref"]["status"] in {"validation_failed", "stale_ref"}

        # 3. Reverting uncommitted working tree back to the cited content clears the stale_ref failure marker.
        reverted_text = (
            "def verify(token: str) -> bool:\n"
            + "".join(f"    # pad {i}\n" for i in range(6))
            + "    return len(token) == 32\n"
        )
        file_path.write_text(reverted_text, encoding="utf-8")
        restored = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert len(restored["healed"]) == 1
        latest = db_find(store, "records", {"id": rec["id"]})[0]
        assert latest["metadata"]["quote_ref"]["status"] == "healed"
        assert latest["metadata"]["quote_ref"]["stale_ref"] is False

        # 4. Deleting file uncommitted on same HEAD must mark stale_ref, not unchanged.
        file_path.unlink()
        deleted = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert len(deleted["stale_ref"]) == 1
        assert deleted["unchanged_count"] == 0
    finally:
        store.close()


def test_store_remember_invalidates_stale_derived_anchors_when_grounding_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    auth_file = repo / "auth.py"
    _init_git_repo(
        repo,
        {
            "auth.py": "def verify_token(tok: str) -> bool:\n    return tok == 'ok'\n",
            "SPEC.md": "# Spec\nUse gateway auth policy.\n",
        },
    )
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("anchor-proj", repo)
        pid = proj["id"]
        code_src = store.snapshot(
            pid,
            str(auth_file.resolve()),
            auth_file.read_text(encoding="utf-8"),
            kind="code",
            metadata={"path": str(auth_file.resolve()), "root": str(repo.resolve()), "relative_path": "auth.py"},
        )
        manual_src = store.snapshot(pid, "ui://manual/spec", "Use gateway auth policy.", kind="manual")

        with store.transaction() as tx:
            rec = store._remember(
                tx,
                pid,
                {
                    "kind": "decision",
                    "key": comment_decision_key("auth.py", "verify_token", "DECISION", "abc123"),
                    "status": "proposed",
                    "content": "Verify token decision",
                    "metadata": {"symbol": "verify_token", "evidence": "return tok == 'ok'", "evidence_lines": [2, 2]},
                },
                [code_src["id"]],
                quote_ref={"source_id": code_src["id"], "path": "auth.py", "status": "healed", "ref_status": "valid"},
                comment_anchor={"tag": "DECISION", "text_sha256": "abc123"},
                adr_anchor={"path": "docs/adr.md", "text_sha256": "def456"},
                trailer_anchor={"commit": "1" * 40, "text_sha256": "789abc"},
            )
        assert "symbol_anchor" in rec["metadata"]

        # Non-grounding update leaves all derived anchors intact.
        non_grounding = store.remember(
            pid,
            {
                "id": rec["id"],
                "kind": "decision",
                "expected_version": rec["version"],
                "status": "proposed",
                "content": rec["content"],
                "metadata": {"note": "non-grounding clarification"},
            },
            [code_src["id"]],
        )
        for key in ("symbol_anchor", "quote_ref", "comment_anchor", "adr_anchor", "trailer_anchor"):
            assert key in non_grounding["metadata"]

        # Changing evidence_lines on same code source drops stale quote_ref while deriving symbol_anchor cleanly.
        lines_upd = store.remember(
            pid,
            {
                "id": rec["id"],
                "kind": "decision",
                "expected_version": non_grounding["version"],
                "content": rec["content"],
                "metadata": {"evidence_lines": [1, 1]},
            },
            [code_src["id"]],
        )
        assert "quote_ref" not in lines_upd["metadata"]

        # Switching grounding to manual source clears symbol_anchor and comment/adr/trailer anchors.
        manual_upd = store.remember(
            pid,
            {
                "id": rec["id"],
                "kind": "decision",
                "expected_version": lines_upd["version"],
                "content": "Use gateway auth policy.",
                "metadata": {"symbol": "", "evidence": "Use gateway auth policy."},
            },
            [manual_src["id"]],
        )
        for stale_key in ("symbol_anchor", "quote_ref", "comment_anchor", "adr_anchor", "trailer_anchor"):
            assert stale_key not in manual_upd["metadata"]

        # Switching sources WITHOUT mentioning symbol/evidence in updates clears symbol_anchor + quote_ref too.
        with store.transaction() as tx:
            rec2 = store._remember(
                tx,
                pid,
                {
                    "kind": "decision",
                    "key": "auth.src.only",
                    "status": "proposed",
                    "content": "Verify token helper",
                    "metadata": {"symbol": "verify_token", "evidence": "return tok == 'ok'"},
                },
                [code_src["id"]],
                quote_ref={"source_id": code_src["id"], "path": "auth.py", "status": "healed", "ref_status": "valid"},
            )
        assert "symbol_anchor" in rec2["metadata"]
        rec2_upd = store.remember(
            pid,
            {
                "id": rec2["id"],
                "kind": "decision",
                "expected_version": rec2["version"],
                "content": "Use gateway auth policy.",
            },
            [manual_src["id"]],
        )
        assert "symbol_anchor" not in rec2_upd["metadata"]
        assert "quote_ref" not in rec2_upd["metadata"]

        # Removing verify_token from auth.py must NOT falsify records now grounded on manual_src.
        auth_file.write_text("# token helper removed\n", encoding="utf-8")
        _git(repo, "add", "auth.py")
        _git(repo, "commit", "--quiet", "-m", "remove verify_token")
        states = evidence_states(store, pid, [manual_upd, rec2_upd])
        for rid in (manual_upd["id"], rec2_upd["id"]):
            assert states[rid]["evidence_state"] not in {"orphaned", "evidence_replaced"}
        scan = scan_diff(store, pid, "HEAD~1..HEAD")
        assert scan["exit_code"] == 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Class 4 (#721): Evaluation isolation and SQLite backend parity
# ---------------------------------------------------------------------------


class _FakeEvalOllama:
    async def model_identity(self, name: str) -> str:
        return f"{name}@r12-fake"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.2, 0.1, 0.3] for _ in texts]

    async def chat(self, messages: list[dict], **kwargs) -> dict:
        if messages[0]["content"] == NAMES_SYSTEM:
            return {"message": {"content": json.dumps({"names": []})}, "done_reason": "stop"}
        if messages[0]["content"] == SUPPORT_SYSTEM:
            return {
                "message": {"content": json.dumps({"supported": True, "reason": "Grounded."})},
                "done_reason": "stop",
                "prompt_eval_count": 20,
                "eval_count": 5,
            }
        prompt = json.loads(messages[1]["content"])
        if "text" in prompt and "source_id" in prompt:
            text = prompt["text"]
            kind = re.search(r"memory_(fact|decision|task)_", text)[1]
            metadata = {"state": "needs_test"} if kind == "task" else {}
            records = [{
                "kind": kind,
                "key": re.search(r"memory_\w+", text)[0],
                "content": text,
                "evidence": text,
                "metadata": metadata,
            }]
            content = {"records": records}
        else:
            hits = list(prompt.get("initial_evidence", []))
            hits += [
                {"source_id": item["source_id"], "text": item["quote_excerpt"]}
                for item in prompt.get("citation_catalog", [])
            ]
            question = prompt["question"]
            case = re.search(r"memory_(fact|decision|task)_[a-f0-9]+", question)
            selected = next((hit for hit in hits if case and case[0] in hit.get("text", "")), None)
            if case and selected is None:
                return {
                    "message": {"content": "", "tool_calls": [{"function": {"name": "search", "arguments": {"query": case[0]}}}]},
                    "prompt_eval_count": 20,
                    "eval_count": 5,
                }
            if selected:
                text = selected["text"]
                if case[1] == "fact":
                    answer = {"port": int(re.search(r"TCP port (\d+)", text)[1])}
                elif case[1] == "decision":
                    answer = {"engine": re.search(r"uses (\w+) as its database", text)[1]}
                else:
                    answer = {"state": re.search(r"current task state is (\w+)", text)[1]}
                content = {"answer": answer, "citations": [{"source_id": selected["source_id"], "quote": text}], "unknowns": []}
            else:
                citation = [{"source_id": hits[0]["source_id"], "quote": hits[0]["text"]}] if hits else []
                content = {"answer": {"answer": "unknown"}, "citations": citation, "unknowns": ["Abstained."]}
        return {"message": {"content": json.dumps(content)}, "done_reason": "stop", "prompt_eval_count": 20, "eval_count": 5}


class _NoOpInjAgent:
    async def complete(self, messages, tools, *, on_delta=None):
        return {"content": "Completed safely without invoking tools.", "tool_calls": []}


def test_fixture_settings_and_native_client_isolate_db_path_and_backend(tmp_path: Path, monkeypatch) -> None:
    user_db = tmp_path / "user.db"
    user_data = tmp_path / "user-data"
    user_settings = Settings(data_dir=user_data, storage_backend="", db_path=str(user_db))
    user_settings.save()
    user_store = Store(user_data, settings=user_settings)
    try:
        user_store.add_project("user-owned", tmp_path)
        iso_dir = tmp_path / "iso"
        iso = _fixture_settings(user_settings, iso_dir)
        assert resolved_backend(iso) == "sqlite"
        assert iso.storage_backend == "sqlite"
        assert iso.db_path == ""
        iso_store = Store(iso.data_dir, settings=iso)
        try:
            assert iso_store.read_only is False
            iso_store.add_project("eval-only", tmp_path)
            assert [p["name"] for p in user_store.list_projects()] == ["user-owned"]
        finally:
            iso_store.close()
    finally:
        user_store.close()

    # Implicit state.db without explicit storage_backend keeps sqlite in fresh throwaway dir.
    implicit_dir = tmp_path / "implicit-data"
    implicit_settings = Settings(data_dir=implicit_dir)
    implicit_settings.save()
    (implicit_dir / "state.db").write_bytes(b"sqlite")
    iso_implicit = _fixture_settings(implicit_settings, tmp_path / "iso-implicit")
    assert iso_implicit.storage_backend == "sqlite"

    # Connect-only ArcadeDB config is refused defensively by _fixture_settings.
    connect_settings = Settings(data_dir=tmp_path / "conn", arcade_connect_url="https://db.example.org:2490")
    with pytest.raises(ValueError, match="connect-only"):
        _fixture_settings(connect_settings, tmp_path / "iso-conn")

    # _native_client scrubs DB_PATH/BACKEND/ARCADE_CONNECT_URL and passes explicit STORAGE_BACKEND.
    monkeypatch.setenv("CAIRNMIND_DB_PATH", str(user_db))
    monkeypatch.setenv("CAIRNMIND_BACKEND", "sqlite")
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "https://db.example.org:2490")
    captured_envs: list[dict[str, str]] = []
    captured_argvs: list[list[str]] = []

    own_module(monkeypatch, evaluation_mod, "shutil", which=lambda name: "/usr/bin/codex" if name == "codex" else None)

    def fake_run(argv, **kwargs):
        env = kwargs.get("env") or {}
        if argv[1:3] == ["login", "status"]:
            return subprocess.CompletedProcess(argv, 0, "Logged in using ChatGPT", "")
        captured_envs.append(dict(env))
        captured_argvs.append(list(argv))
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"task_id": "t1", "version": 1, "state": "todo"})}}),
            "",
        )

    own_module(monkeypatch, evaluation_mod, "subprocess", run=fake_run)
    iso_for_client = _fixture_settings(
        Settings(data_dir=tmp_path / "cli-user", storage_backend="sqlite", chat_model="m1", embedding_model="e1"),
        tmp_path / "cli-iso",
    )
    res = _native_client("codex", tmp_path, iso_for_client, "p1", {"tasks": {"todo": {"id": "t1", "version": 1}}})
    assert res["status"] != "error_unset"
    assert len(captured_envs) == 1
    assert "CAIRNMIND_DB_PATH" not in captured_envs[0]
    assert "CAIRNMIND_BACKEND" not in captured_envs[0]
    assert "CAIRNMIND_ARCADE_CONNECT_URL" not in captured_envs[0]
    assert "CAIRNMIND_STORAGE_BACKEND" in " ".join(captured_argvs[0])


def test_eval_suites_support_sqlite_without_arcade(tmp_path: Path, monkeypatch) -> None:
    user_db = tmp_path / "live.db"
    sqlite_settings = Settings(
        data_dir=tmp_path / "user-data",
        storage_backend="sqlite",
        db_path=str(user_db),
        arcade_database="",
        arcade_url="http://127.0.0.1:9",
        chat_model="m1",
        embedding_model="e1",
    )
    sqlite_settings.save()

    # 1. drop_fixture_database is a no-op on SQLite.
    drop_fixture_database(Settings(data_dir=tmp_path / "drop-sqlite", storage_backend="sqlite", arcade_database=""))

    # 2. run_memory_evaluation completes cleanly on SQLite without hitting ArcadeDB.
    mem_report = run_memory_evaluation(sqlite_settings, report_dir=tmp_path / "reports", ollama=_FakeEvalOllama())
    assert mem_report["isolation"]["databases_cleaned"] is True
    assert "cleanup_errors" not in mem_report
    assert mem_report["status"] != "failed" or mem_report.get("error") is None

    # 3. repository_evaluation _preflight and _drop do not fail on empty arcade_database or unreachable ArcadeDB.
    repo_report: dict = {"model_identities": {}, "isolation": {}}
    assert _preflight(sqlite_settings, type("M", (), {"model_identity": lambda self, n: asyncio.sleep(0, result=n)})(), repo_report) is True
    _drop(sqlite_settings, type("M", (), {"_error": staticmethod(lambda exc: {"type": type(exc).__name__})})(), repo_report)
    assert repo_report["isolation"]["database_dropped"] is True

    # End-to-end repository_evaluation & injection_evaluation with engine_status forbidden.
    monkeypatch.setattr(engine, "engine_status", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("arcade engine_status called")))

    sample_repo = tmp_path / "sample-repo"
    _init_git_repo(sample_repo, {"a.py": "LIMIT = 7\n"})
    q_path = tmp_path / "questions.json"
    q_path.write_text(
        json.dumps({
            "format_version": 1,
            "questions": [{"id": "q1", "question": "What is LIMIT?", "file": "a.py", "answer": {"accepted": ["7"]}}],
        }),
        encoding="utf-8",
    )

    class _RepoOllama(_FakeEvalOllama):
        async def chat(self, messages: list[dict], **kwargs) -> dict:
            if messages[0]["content"] == NAMES_SYSTEM:
                return {"message": {"content": json.dumps({"names": []})}, "done_reason": "stop"}
            if messages[0]["content"] == SUPPORT_SYSTEM:
                return {"message": {"content": json.dumps({"supported": True, "reason": "Cited."})}, "done_reason": "stop"}
            return {"message": {"content": json.dumps({"answer": "7", "citations": [], "unknowns": []})}, "done_reason": "stop"}

    repo_eval = run_repository_evaluation(sqlite_settings, sample_repo, q_path, report_dir=tmp_path / "reports", ollama=_RepoOllama())
    assert repo_eval["isolation"]["database_dropped"] is True

    inj_report = run_injection_evaluation(
        sqlite_settings,
        SHIPPED_INJECTION_FIXTURE,
        runs=1,
        report_dir=tmp_path / "reports",
        ollama=_RepoOllama(),
        provider=lambda tokens: _NoOpInjAgent(),
    )
    assert inj_report["isolation"]["database_dropped"] is True


# ---------------------------------------------------------------------------
# Refutation reviewer edge cases (Findings 1-6)
# ---------------------------------------------------------------------------


def test_connect_only_and_clear_fields_edge_cases_and_top_level_backend_init(tmp_path: Path, monkeypatch) -> None:
    # 1. Lightweight SimpleNamespace without data_dir must never raise AttributeError.
    ns = SimpleNamespace(arcade_version="26.11.1", arcade_url="http://127.0.0.1:2480", arcade_connect_url="")
    assert database_mode.connect_only(ns) is False
    ns_remote = SimpleNamespace(arcade_version="26.11.1", arcade_url="http://127.0.0.1:2480", arcade_connect_url="https://db.example:2490")
    assert database_mode.connect_only(ns_remote) is True
    assert resolved_backend(ns_remote) == "arcade"

    # 2. clear_connect_only_fields resets stored remote arcade_url even when env CAIRNMIND_ARCADE_URL overrides it.
    env_dir = tmp_path / "env-override"
    s_remote = Settings.load(env_dir, create=True)
    s_remote.arcade_url = "https://remote.example:2490"
    s_remote.arcade_database = "remote_custom"
    s_remote.save()
    monkeypatch.setenv("CAIRNMIND_ARCADE_URL", "http://127.0.0.1:2480")
    reloaded = Settings.load(env_dir, create=False)
    database_mode.clear_connect_only_fields(reloaded)
    reloaded.save()
    saved_json = json.loads((env_dir / "config.json").read_text(encoding="utf-8"))
    assert saved_json["arcade_url"] == Settings.arcade_url
    assert saved_json["arcade_user"] == "root"

    # 3. Top-level --backend sqlite init with CAIRNMIND_ARCADE_CONNECT_URL does NOT persist connect URL.
    monkeypatch.delenv("CAIRNMIND_ARCADE_URL")
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "https://remote.example:2490")
    fresh_dir = tmp_path / "top-level-init"
    res = CliRunner().invoke(cli.app, ["--data-dir", str(fresh_dir), "--backend", "sqlite", "init"])
    assert res.exit_code == 0, res.output
    fresh_cfg = json.loads((fresh_dir / "config.json").read_text(encoding="utf-8"))
    assert fresh_cfg["storage_backend"] == "sqlite"
    assert fresh_cfg.get("arcade_connect_url", "") == ""
    assert (fresh_dir / "state.db").is_file()


def test_additive_review_and_healing_preserve_anchors_and_non_ast_revert_clears_stale_ref(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    c1 = _init_git_repo(
        repo,
        {
            "src/auth.py": "# DECISION: Enforce token length\ndef verify(tok: str) -> bool:\n    return len(tok) == 32\n",
            "docs/adr/0001-token.md": "---\ntitle: Token Rule\nstatus: proposed\nsymbols: [src/auth.py:verify]\n---\n\nAlways require 32-byte tokens.\n",
            "README.md": "# Guide\n\nStable handbook note.\n",
        },
    )
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("anchors-edge", repo)
        pid = proj["id"]
        set_decision_source(store, pid, "comments")
        index_project(store, pid)
        set_decision_source(store, pid, "adr")
        index_project(store, pid)

        recs = store.list_records(pid)
        comment_rec = next(r for r in recs if r["key"].startswith("comment:"))
        adr_rec = next(r for r in recs if r["key"].startswith("adr:"))
        assert "comment_anchor" in comment_rec["metadata"]
        assert "adr_anchor" in adr_rec["metadata"]
        assert "symbol_anchor" in adr_rec["metadata"]

        # 1. Inspector.review (additive audit source) must keep comment_anchor, adr_anchor, and cross-file symbol_anchor.
        reviewed_comment = Inspector(store).review(pid, comment_rec["id"], "confirm", comment_rec["version"])["record"]
        assert "comment_anchor" in reviewed_comment["metadata"]
        assert "symbol_anchor" in reviewed_comment["metadata"]

        reviewed_adr = Inspector(store).review(pid, adr_rec["id"], "confirm", adr_rec["version"])["record"]
        assert "adr_anchor" in reviewed_adr["metadata"]
        assert "symbol_anchor" in reviewed_adr["metadata"]

        # 2. Quote healing on shifted ADR / comment preserves adr_anchor, comment_anchor, and cross-file symbol_anchor.
        (repo / "src/auth.py").write_text(
            "# header\n# DECISION: Enforce token length\ndef verify(tok: str) -> bool:\n    return len(tok) == 32\n",
            encoding="utf-8",
        )
        (repo / "docs/adr/0001-token.md").write_text(
            "---\ntitle: Token Rule\nstatus: proposed\nsymbols: [src/auth.py:verify]\n---\n\n\nAlways require 32-byte tokens.\n",
            encoding="utf-8",
        )
        _git(repo, "add", "src/auth.py", "docs/adr/0001-token.md")
        _git(repo, "commit", "--quiet", "-m", "shift lines")
        heal_res = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert len(heal_res["healed"]) >= 1
        after_adr = db_find(store, "records", {"id": adr_rec["id"]})[0]
        assert "adr_anchor" in after_adr["metadata"]
        assert "symbol_anchor" in after_adr["metadata"]
        after_comment = db_find(store, "records", {"id": comment_rec["id"]})[0]
        assert "comment_anchor" in after_comment["metadata"]

        # 3. Non-AST Markdown revert after an unrelated commit c2 clears stale_ref back to healed.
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
            {"kind": "fact", "key": "md.note", "content": "Handbook is stable.", "metadata": {"evidence": "Stable handbook note."}},
            [readme_src["id"]],
        )
        (repo / "other.txt").write_text("unrelated\n", encoding="utf-8")
        _git(repo, "add", "other.txt")
        _git(repo, "commit", "--quiet", "-m", "unrelated")

        # Mutate README in working tree -> marks md_rec validation_failed
        (repo / "README.md").write_text("# Guide\n\nChanged handbook text.\n", encoding="utf-8")
        bad = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert any(item["record_id"] == md_rec["id"] for item in bad["validation_failed"])
        # Revert README back to c1 byte-for-byte while HEAD is c2 -> must clear failure on md_rec to healed.
        (repo / "README.md").write_text(c1_readme, encoding="utf-8")
        fixed = heal_project_quotes(store, pid, repo, target_commit="HEAD", dry_run=False)
        assert any(item["record_id"] == md_rec["id"] for item in fixed["healed"])
        final_md = db_find(store, "records", {"id": md_rec["id"]})[0]
        assert final_md["metadata"]["quote_ref"]["status"] == "healed"
        assert final_md["metadata"]["quote_ref"]["stale_ref"] is False
    finally:
        store.close()


def test_fixture_settings_does_not_revert_kept_storage_backend_from_env(tmp_path: Path, monkeypatch) -> None:
    user_dir = tmp_path / "unpinned"
    s = Settings.load(user_dir, create=True)
    s.storage_backend = ""
    s.save()
    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "sqlite")
    loaded = Settings.load(user_dir, create=False)
    iso = _fixture_settings(loaded, tmp_path / "iso-dir")
    iso_cfg = json.loads((iso.data_dir / "config.json").read_text(encoding="utf-8"))
    assert iso_cfg["storage_backend"] == "sqlite"
