"""Release-gate Round 39 regression tests (#812-#815)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.agents.retrieval import Retriever
from cairnmind.cli_cmds import doctor_attention
from cairnmind.config import Settings
from cairnmind.memory import code_decisions, project_removal, record_kinds
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_published import PUBLICATION_SWITCH, Publisher
from cairnmind.memory.memory_published_import import PublishedImporter
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.sessions import SessionManager
from cairnmind.storage import graph_duplicates
from cairnmind.storage.storage_query import db_insert_document
from cairnmind.store import Store


def _sqlite_store(tmp_path: Path, name: str = "db", **extra_settings: object) -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", **extra_settings)  # type: ignore[arg-type]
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


def test_graph_duplicates_by_project_and_doctor_handle_soft_removed_projects() -> None:
    """#812: by_project and doctor_attention handle soft-removed rows without returning None or `index <name>`."""
    pid_active = "11111111-1111-1111-1111-111111111111"
    pid_removed = "22222222-2222-2222-2222-222222222222"

    class _FakeArcadeReader:
        backend = SimpleNamespace(backend_kind="arcade")

        def query(self, sql: str, params=None):  # noqa: ANN001, ARG002
            if "FROM nodes" in sql:
                return [
                    {"project_id": pid_active, "n": 5, "d": 4},
                    {"project_id": pid_removed, "n": 3, "d": 2},
                ]
            if "FROM edges" in sql:
                return []
            if "FROM projects" in sql:
                return [
                    {"id": pid_active, "name": "live-app", "removed_name": None, "removed_at": None},
                    {"id": pid_removed, "name": None, "removed_name": "old-app", "removed_at": "2026-12-01T00:00:00Z"},
                ]
            return []

    rows = graph_duplicates.by_project(_FakeArcadeReader())
    assert rows == [
        {"project": "live-app", "vertices": 1, "edges": 0},
        {"project": "old-app", "id": pid_removed, "removed": True, "vertices": 1, "edges": 0},
    ]

    report = {
        "data_dir": "/tmp/cm",
        "required_present": ["store"],
        "required_missing": [],
        "optional_broken": [],
        "optional_off": [],
        "optional_on": [],
        "notes": [],
        "projects": 1,
        "graphs_stored_twice": rows,
    }
    text = "\n".join(doctor_attention.summary(report))
    assert "cairnmind index live-app" in text
    assert "old-app" in text and pid_removed in text
    assert "cairnmind index old-app" not in text


def test_rebuild_vectors_scopes_to_target_project_and_engine_admin_cmds_refuse_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#813: rebuild-vectors passes project_ids=[pid]; rebuild-vectors/export/backup/restore refuse SESSION_ID."""
    p1_dir = tmp_path / "p1"
    p2_dir = tmp_path / "p2"
    p1_dir.mkdir()
    p2_dir.mkdir()

    store = _sqlite_store(tmp_path)
    try:
        p1 = store.add_project("p1", p1_dir)
        p2 = store.add_project("p2", p2_dir)
        s1 = store.snapshot(p1["id"], "note://p1", "Project one note text.", "note")
        s2 = store.snapshot(p2["id"], "note://p2", "Project two note text.", "note")
        with store.transaction() as tx:
            for cid, pid, sid in (("c1", p1["id"], s1["id"]), ("c2", p2["id"], s2["id"])):
                db_insert_document(
                    tx,
                    "chunks",
                    {
                        "id": cid,
                        "source_id": sid,
                        "project_id": pid,
                        "chunk_index": 0,
                        "text": f"chunk for {pid}",
                        "fts_text": f"chunk for {pid}",
                        "is_current": True,
                        "metadata": {},
                    },
                )
        sess_id = SessionManager(store, store.settings).prepare(p1["id"], "external", worktree=p1_dir, timeout=0)["session_id"]
    finally:
        store.close()

    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    from cairnmind.agents import knowledge_mode
    from cairnmind.memory import memory_fingerprint

    monkeypatch.setattr(knowledge_mode, "needs_models", lambda settings, cmd: None)

    class _FakeModels:
        async def model_identity(self, model: str) -> str:
            return f"{model}@fake:123"

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr("cairnmind.memory.memory_models.from_settings", lambda settings: _FakeModels())
    monkeypatch.setattr(memory_fingerprint, "client_of", lambda models: None)

    runner = CliRunner()
    res = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "db"), "rebuild-vectors", "p1"])
    assert res.exit_code == 0, (res.output, res.exception)
    payload = json.loads(res.stdout)
    assert payload["project"] == p1["id"]
    assert payload["missing_vectors_queued"] == 1

    check_store = Store(tmp_path / "db")
    try:
        assert check_store.count("jobs", {"project_id": p1["id"], "kind": "embed"}) == 1
        assert check_store.count("jobs", {"project_id": p2["id"], "kind": "embed"}) == 0
    finally:
        check_store.close()

    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_id)
    dummy_file = tmp_path / "dummy.bak"
    dummy_file.write_text("x", encoding="utf-8")
    for args in (
        ["rebuild-vectors", "p1"],
        ["export", str(tmp_path / "out.json")],
        ["backup", str(tmp_path / "bak.cairnmind.json.gz")],
        ["restore", str(dummy_file)],
    ):
        denied = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "db"), *args])
        assert denied.exit_code != 0, args


def test_cli_read_and_decision_commands_enforce_session_and_worktree_scoping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#814: memory decisions, source, records, plan list/show, extraction-stats, and usage enforce session scope."""
    p1_w1 = tmp_path / "p1_w1"
    p1_w2 = tmp_path / "p1_w2"
    p2_dir = tmp_path / "p2"
    p_rem_dir = tmp_path / "p_rem"
    for d in (p1_w1, p1_w2, p2_dir, p_rem_dir):
        d.mkdir()
    (p1_w1 / "f1.py").write_text("X = 1\n", encoding="utf-8")
    (p1_w2 / "f2.py").write_text("Y = 2\n", encoding="utf-8")

    store = _sqlite_store(tmp_path)
    try:
        p1 = store.add_project("p1", p1_w1)
        store.add_project_root(p1["id"], p1_w2)
        p2 = store.add_project("p2", p2_dir)
        p_rem = store.add_project("p_rem", p_rem_dir)

        s_w1 = store.snapshot(p1["id"], (p1_w1 / "f1.py").as_uri(), "w1 code", "code", metadata={"root": str(p1_w1)})
        s_w2 = store.snapshot(p1["id"], (p1_w2 / "f2.py").as_uri(), "w2 code", "code", metadata={"root": str(p1_w2)})
        s_p2 = store.snapshot(p2["id"], "note://p2", "CONFIDENTIAL P2", "note")
        s_rem = store.snapshot(p_rem["id"], "note://rem", "REMOVED CONTENT", "note")

        r_w1 = store.remember(
            p1["id"],
            {"kind": "fact", "key": "k1", "content": "Fact in w1.", "metadata": {"worktree": str(p1_w1)}},
            [s_w1["id"]],
        )
        r_w2 = store.remember(
            p1["id"],
            {"kind": "fact", "key": "k2", "content": "Fact in w2.", "metadata": {"worktree": str(p1_w2)}},
            [s_w2["id"]],
        )
        plan_p1 = PlanManager(store).save(
            p1["id"],
            {"title": "P1 Plan", "goal": "Goal", "constraints": []},
            [{"key": "s1", "content": "Step 1", "state": "todo"}],
            "pk1",
        )["plan"]["id"]
        plan_p2 = PlanManager(store).save(
            p2["id"],
            {"title": "P2 Plan", "goal": "Goal", "constraints": []},
            [{"key": "s1", "content": "Step 1", "state": "todo"}],
            "pk2",
        )["plan"]["id"]

        project_removal.apply(store, project_removal.plan(store.settings, store, p_rem))

        mgr = SessionManager(store, store.settings)
        sess_id = mgr.prepare(p1["id"], "external", worktree=p1_w1, timeout=0)["session_id"]
        dropped_id = mgr.prepare(p1["id"], "external", worktree=p1_w1, timeout=0)["session_id"]
        store.update_where("sessions", set_fields={"status": "dropped"}, where={"id": dropped_id})
    finally:
        store.close()

    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    runner = CliRunner()
    data_dir = str(tmp_path / "db")

    # Bare CLI (no SESSION_ID): active source works, soft-removed source is rejected.
    monkeypatch.delenv("CAIRNMIND_SESSION_ID", raising=False)
    monkeypatch.delenv("DEVBRAIN_SESSION_ID", raising=False)
    ok_bare = runner.invoke(cli.app, ["--data-dir", data_dir, "source", s_w1["id"]])
    assert ok_bare.exit_code == 0 and json.loads(ok_bare.stdout)["id"] == s_w1["id"]
    rem_bare = runner.invoke(cli.app, ["--data-dir", data_dir, "source", s_rem["id"]])
    assert rem_bare.exit_code != 0

    # Dropped session is refused by actor_scope.
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", dropped_id)
    dropped_res = runner.invoke(cli.app, ["--data-dir", data_dir, "plan", "list", "p1"])
    assert dropped_res.exit_code != 0

    # Active session bound to p1 / w1 enforces project + worktree isolation and blocks decision writes.
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_id)
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "memory", "decisions", "p1", "comments"]).exit_code != 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "memory", "decisions", "p2", "comments"]).exit_code != 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "memory", "decisions", "p2"]).exit_code != 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "memory", "decisions", "p1", "--json"]).exit_code == 0

    assert runner.invoke(cli.app, ["--data-dir", data_dir, "source", s_p2["id"]]).exit_code != 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "source", s_rem["id"]]).exit_code != 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "source", s_w2["id"]]).exit_code != 0
    ok_sess = runner.invoke(cli.app, ["--data-dir", data_dir, "source", s_w1["id"]])
    assert ok_sess.exit_code == 0 and json.loads(ok_sess.stdout)["id"] == s_w1["id"]

    rec_ok = runner.invoke(cli.app, ["--data-dir", data_dir, "records", "p1"])
    assert rec_ok.exit_code == 0
    rec_ids = {row["id"] for row in json.loads(rec_ok.stdout)}
    assert r_w1["id"] in rec_ids and r_w2["id"] not in rec_ids

    for cross_args in (
        ["records", "p2"],
        ["plan", "list", "p2"],
        ["plan", "show", "p2", plan_p2],
        ["memory", "extraction-stats", "p2"],
        ["usage", "p2", "--json"],
    ):
        res = runner.invoke(cli.app, ["--data-dir", data_dir, *cross_args])
        assert res.exit_code != 0, cross_args

    assert runner.invoke(cli.app, ["--data-dir", data_dir, "plan", "list", "p1"]).exit_code == 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "plan", "show", "p1", plan_p1]).exit_code == 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "memory", "extraction-stats", "p1", "--json"]).exit_code == 0
    verify_store = Store(tmp_path / "db")
    try:
        assert code_decisions.get_decision_source(verify_store, p1["id"]) == "off"
    finally:
        verify_store.close()


@pytest.mark.asyncio
async def test_soft_removed_project_rejected_in_memory_scope_published_import_record_kinds_and_embed_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#815: MemoryManager._scope, PublishedImporter._apply, record_kinds, and embed_pending reject removed projects."""
    monkeypatch.setenv(PUBLICATION_SWITCH, "1")
    root = tmp_path / "repo"
    _init_git_repo(root, {"a.py": "VAL = 1\n"})

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("repo", root)
        pid = proj["id"]
        src = store.snapshot(pid, "note://seed", "Seed note text.", "note")
        store.remember(pid, {"kind": "decision", "key": "d1", "content": "Decision text."}, [src["id"]])
        Publisher(store).publish(pid)
        pub_dir = root / ".memory" / "cairnmind-published"

        with store.transaction() as tx:
            db_insert_document(
                tx,
                "chunks",
                {
                    "id": "chunk-1",
                    "source_id": src["id"],
                    "project_id": pid,
                    "chunk_index": 0,
                    "text": "Seed note text.",
                    "fts_text": "Seed note text.",
                    "is_current": True,
                    "metadata": {},
                },
            )

        project_removal.apply(store, project_removal.plan(store.settings, store, proj))

        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            MemoryManager(store).preview(pid)

        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            PublishedImporter(store).import_published(pub_dir, pid)

        with pytest.raises(ValueError, match="Unknown project"):
            record_kinds.accepted(store, pid)

        embed_calls: list[str] = []

        class _FakeOllama:
            async def model_identity(self, model: str) -> str:
                return f"{model}@fake"

        retriever = Retriever(store, store.settings, ollama=_FakeOllama())
        monkeypatch.setattr(
            retriever,
            "_embed_chunk_text",
            lambda text: embed_calls.append(text) or [1.0, 0.0],  # type: ignore[arg-type, return-value]
        )
        await retriever.embed_pending({"project_id": pid, "payload": {"chunk_id": "chunk-1"}})
        assert embed_calls == []
    finally:
        store.close()
