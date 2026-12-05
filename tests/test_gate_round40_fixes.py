"""Release-gate Round 40 regression tests (#816-#821)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.memory import project_removal, verification
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip import ingest_history
from cairnmind.storage import inspector_graph
from cairnmind.storage.sql import utc_now
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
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


def test_inspector_graph_held_keeps_paged_mode_for_relative_uri_with_metadata_root(tmp_path: Path) -> None:
    """#817: inspector_graph.held includes metadata.root and kind when prechecking path_pairs."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"app.py": "A = 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2", str(wt2))

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("multi", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)
        src = store.snapshot(
            pid,
            "app.py",
            "A = 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "app.py"), "relative_path": "app.py"},
        )
        store.remember(
            pid,
            {"kind": "fact", "key": "k1", "content": "Fact on wt1.", "metadata": {"worktree": str(c_wt1)}},
            [src["id"]],
        )

        insp = Inspector(store)
        scope_wt2 = insp._scope(pid, str(c_wt2))
        assert inspector_graph.held(insp, scope_wt2) is not None
        assert insp.graph(pid, worktree=str(c_wt2))["counts"] == insp.graph(pid, worktree=str(c_wt2), _full=True)["counts"]
    finally:
        store.close()


def test_verification_and_history_handle_soft_removed_projects(tmp_path: Path) -> None:
    """#818: verification cleanup/_insert_run and ingest_history._save_cursor enforce removed_at IS NULL."""
    root = tmp_path / "repo"
    _init_git_repo(root, {"a.py": "X = 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("app", root)
        pid = proj["id"]
        src = store.snapshot(pid, "note://seed", "Seed", "note")
        task = store.remember(pid, {"kind": "task", "key": "t1", "content": "Check task"}, [src["id"]])
        prof = store.snapshot(pid, "check://p/profile", "{}", "check_profile")

        run_id = "00000000-0000-4000-8000-000000000123"
        run_dir = store.data_dir / "checks" / run_id
        run_dir.mkdir(parents=True, mode=0o700)
        active = {
            "id": run_id,
            "project_id": pid,
            "task_id": task["id"],
            "worktree": str(canonical_disk_path(root)),
            "origin": "local_runner",
            "profile_id": "test",
            "profile_hash": "h",
            "task_definition_hash": "d",
            "profile_source_id": prof["id"],
            "started_at": utc_now(),
            "code_before": {"status": "clean", "fingerprint": "fp"},
            "runner_pid": 999999,
            "runner_identity": "dead-runner",
        }
        (run_dir / "active.json").write_text(json.dumps(active), encoding="utf-8")

        project_removal.apply(store, project_removal.plan(store.settings, store, proj))

        recovered = verification.recover_interrupted_runs(store, store.settings)
        assert len(recovered) == 1
        assert recovered[0]["outcome"] == "cancelled"
        assert not (run_dir / "active.json").exists()

        with pytest.raises(verification._RunReferencesGone):
            verification._insert_run(
                store,
                {
                    **active,
                    "id": "new-run-after-remove",
                    "source_ids": {},
                    "outcome": "pass",
                    "passed": True,
                    "returncode": 0,
                    "ended_at": utc_now(),
                },
            )

        with pytest.raises(ValueError, match="Project no longer exists"):
            ingest_history._save_cursor(store, tmp_path / "hist.jsonl", pid, "codex", 10)
    finally:
        store.close()


def test_session_worktree_and_cli_scoping_across_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#819/#820/#821: session isolation, worktree filtering for task/check list, and CLI session guards."""
    pa_w1 = tmp_path / "pa_w1"
    pa_w2 = tmp_path / "pa_w2"
    pb_dir = tmp_path / "pb"
    for d in (pa_w1, pa_w2, pb_dir):
        d.mkdir()
    _init_git_repo(pa_w1, {"a.py": "A = 1\n"})
    _git(pa_w1, "worktree", "add", "-q", "-b", "wt2", str(pa_w2))
    (pa_w1 / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    (pa_w2 / "go.mod").write_text("module example.com/wt2\n", encoding="utf-8")
    (pa_w2 / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    _init_git_repo(pb_dir, {"b.py": "B = 1\n"})
    c_w1 = canonical_disk_path(pa_w1)
    c_w2 = canonical_disk_path(pa_w2)

    store = _sqlite_store(tmp_path)
    try:
        pa = store.add_project("pa", pa_w1)
        store.add_project_root(pa["id"], pa_w2)
        pb = store.add_project("pb", pb_dir)

        sa = store.snapshot(pa["id"], "note://pa", "A note", "note")
        sb = store.snapshot(pb["id"], "note://pb", "B note", "note")
        ta_w1 = store.remember(
            pa["id"],
            {"kind": "task", "key": "tw1", "content": "Task in w1", "metadata": {"state": "todo", "worktree": str(c_w1)}},
            [sa["id"]],
        )
        ta_w2 = store.remember(
            pa["id"],
            {"kind": "task", "key": "tw2", "content": "Task in w2", "metadata": {"state": "todo", "worktree": str(c_w2)}},
            [sa["id"]],
        )
        tb = store.remember(
            pb["id"],
            {"kind": "task", "key": "tb1", "content": "Task in pb", "metadata": {"state": "todo"}},
            [sb["id"]],
        )

        mgr = SessionManager(store, store.settings)
        sess_a = mgr.prepare(pa["id"], "external", worktree=str(c_w1), timeout=0)["session_id"]
        sess_a2 = mgr.prepare(pa["id"], "external", worktree=str(c_w2), timeout=0)["session_id"]
        sess_b = mgr.prepare(pb["id"], "external", worktree=str(pb_dir), timeout=0)["session_id"]
    finally:
        store.close()

    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    runner = CliRunner()
    data_dir = str(tmp_path / "db")

    # 1. Worktree isolation on bare `--worktree` for task list and check list --task.
    tl = runner.invoke(cli.app, ["--data-dir", data_dir, "task", "list", "pa", "--worktree", str(c_w1)])
    assert tl.exit_code == 0, tl.output
    t_ids = {row["id"] for row in json.loads(tl.stdout)}
    assert ta_w1["id"] in t_ids and ta_w2["id"] not in t_ids

    cl = runner.invoke(
        cli.app, ["--data-dir", data_dir, "check", "list", "pa", "--task", ta_w2["id"], "--worktree", str(c_w1)]
    )
    assert cl.exit_code != 0

    # 2. Session-bound checks under sess_a (project pa, worktree c_w1).
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_a)
    monkeypatch.setattr(cli, "request", lambda *a, **k: {"session_id": a[2].split("/")[-1], "status": "ready"})

    # Cross-session show/context denied; own session show/context permitted.
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "session", "show", sess_b]).exit_code != 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "session", "context", sess_b]).exit_code != 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "session", "show", sess_a]).exit_code == 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "session", "context", sess_a]).exit_code == 0

    # Cross-project read commands fail via actor_scope.
    for cross_cmd in (
        ["record-kind", "list", "pb"],
        ["answers", "list", "pb"],
        ["answers", "show", "pb", "00000000-0000-4000-8000-000000000001"],
        ["memory", "reextract", "pb", "--dry-run"],
        ["scip", "status", "pb"],
        ["store", "size", "pb", "--json"],
        ["store", "size", "--json"],
        ["task", "update", "pb", tb["id"], "in_progress"],
    ):
        res = runner.invoke(cli.app, ["--data-dir", data_dir, *cross_cmd])
        assert res.exit_code != 0, cross_cmd

    # Same-project read commands succeed (and scip status inspects the session worktree, not primary root).
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "record-kind", "list", "pa"]).exit_code == 0
    assert runner.invoke(cli.app, ["--data-dir", data_dir, "store", "size", "pa", "--json"]).exit_code == 0
    scip_w1 = runner.invoke(cli.app, ["--data-dir", data_dir, "scip", "status", "pa"])
    assert scip_w1.exit_code == 0
    assert [item["language"] for item in json.loads(scip_w1.stdout)["detected_languages"]] == ["rust"]
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_a2)
    scip_w2 = runner.invoke(cli.app, ["--data-dir", data_dir, "scip", "status", "pa"])
    assert scip_w2.exit_code == 0
    assert [item["language"] for item in json.loads(scip_w2.stdout)["detected_languages"]] == ["go"]
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_a)

    # Mutating/global/privileged CLI commands refused inside any model session.
    dummy_file = tmp_path / "dummy.scip"
    dummy_file.write_text("x", encoding="utf-8")
    for refused_cmd in (
        ["session", "prepare", "pb", "codex"],
        ["install", "pa"],
        ["run", "pa", "codex"],
        ["mcp", "generate", "--client", "codex", "--dry-run"],
        ["mcp", "test-connection"],
        ["add", "newproj", str(pb_dir)],
        ["project", "add", "newproj", str(pb_dir)],
        ["project", "list"],
        ["project", "root", "pa", str(pb_dir)],
        ["index", "pa"],
        ["import", str(dummy_file), "--project", "pa"],
        ["plan", "contract", "pa", "--write", "abc"],
        ["answers", "prune", "pa", "--keep", "1"],
        ["cache", "clear"],
        ["scip", "install", "go"],
        ["scip", "index", "pa"],
        ["scip", "import", "pa", str(dummy_file), "--matches-current-tree"],
        ["scip", "enable", "pa"],
        ["scip", "disable", "pa"],
        ["models", "set", "--role", "chat", "--provider", "ollama", "--model", "qwen"],
        ["models", "pull"],
        ["store", "drop-replaced-chunks"],
    ):
        res = runner.invoke(cli.app, ["--data-dir", data_dir, *refused_cmd])
        assert res.exit_code != 0, refused_cmd
