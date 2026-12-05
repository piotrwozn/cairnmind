"""Release-gate Round 42 regression tests (#825-#826)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.verification import run_check
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.store import Store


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


def test_worktree_isolation_on_task_update_check_run_remember_plans_and_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#825: write/check/plan/checkpoint paths enforce worktree scope while allowing unscoped records."""
    pa_w1 = tmp_path / "pa_w1"
    pa_w2 = tmp_path / "pa_w2"
    _init_git_repo(pa_w1, {"a.py": "A = 1\n"})
    _git(pa_w1, "worktree", "add", "-q", "-b", "wt2", str(pa_w2))
    (pa_w2 / "b.py").write_text("B = 2\n", encoding="utf-8")
    c_w1 = canonical_disk_path(pa_w1)
    c_w2 = canonical_disk_path(pa_w2)

    store = _sqlite_store(tmp_path)
    try:
        pa = store.add_project("pa", pa_w1)
        pid = pa["id"]
        store.add_project_root(pid, pa_w2)

        s_shared = store.snapshot(pid, "note://shared", "Shared note", "note")
        s_w2 = store.snapshot(
            pid,
            (c_w2 / "b.py").as_uri(),
            "B = 2\n",
            "code",
            metadata={"root": str(c_w2), "relative_path": "b.py"},
        )

        ta_w2 = store.remember(
            pid,
            {"kind": "task", "key": "tw2", "content": "Task w2", "metadata": {"state": "todo", "worktree": str(c_w2)}},
            [s_shared["id"]],
        )
        ta_shared = store.remember(
            pid,
            {"kind": "task", "key": "tshared", "content": "Task shared", "metadata": {"state": "todo"}},
            [s_shared["id"]],
        )
        r_w2 = store.remember(
            pid,
            {"kind": "fact", "key": "rw2", "content": "Fact w2", "metadata": {"worktree": str(c_w2)}},
            [s_w2["id"]],
        )
        r_shared = store.remember(
            pid,
            {"kind": "fact", "key": "rshared", "content": "Fact shared"},
            [s_shared["id"]],
        )
        store.remember(
            pid,
            {
                "kind": "task",
                "key": "leg1",
                "content": "Legacy w2 task",
                "metadata": {"state": "todo", "plan_id": "grp-w2", "worktree": str(c_w2)},
            },
            [s_shared["id"]],
        )

        # Store-level remember isolation checks.
        with pytest.raises(ValueError, match="different worktree"):
            store.remember(
                pid,
                {"id": r_w2["id"], "expected_version": r_w2["version"], "content": "Mutated", "worktree": str(c_w1)},
                [s_shared["id"]],
            )
        with pytest.raises(ValueError, match="same worktree"):
            store.remember(
                pid,
                {"kind": "fact", "key": "rw2-new", "content": "Replace", "supersedes": r_w2["id"], "worktree": str(c_w1)},
                [s_shared["id"]],
            )
        with pytest.raises(ValueError, match="active worktree"):
            store.remember(
                pid,
                {"kind": "fact", "key": "f-src-w2", "content": "Citing w2 source", "worktree": str(c_w1)},
                [s_w2["id"]],
            )
        for bad_meta in ({"root": str(c_w2)}, {"worktree": str(c_w2)}, {"worktree_root": str(c_w2)}):
            with pytest.raises(ValueError, match="metadata scope"):
                store.remember(
                    pid,
                    {"kind": "fact", "key": f"bad-{list(bad_meta)[0]}", "content": "Bad", "metadata": bad_meta, "worktree": str(c_w1)},
                    [s_shared["id"]],
                )

        # Unscoped records remain mutable from w1.
        updated_shared = store.remember(
            pid,
            {"id": r_shared["id"], "expected_version": r_shared["version"], "content": "Fact shared v2", "worktree": str(c_w1)},
            [s_shared["id"]],
        )
        assert updated_shared["version"] == 2

        # run_check rejects w2-scoped task from w1 while reaching profile check on shared task.
        with pytest.raises(ValueError, match="active task"):
            run_check(store, store.settings, pid, "unit", ta_w2["id"], c_w1)
        with pytest.raises(ValueError, match="profile"):
            run_check(store, store.settings, pid, "unit", ta_shared["id"], c_w1)

        # PlanManager rejects root/worktree_root in save steps, strips them on adoption, and blocks cross-worktree adoption.
        pm = PlanManager(store)
        with pytest.raises(ValueError, match="different worktree"):
            pm.adopt_legacy(pid, "grp-w2", idempotency_key="adopt-1", worktree=c_w1)
        store.remember(
            pid,
            {
                "kind": "task",
                "key": "leg-w1",
                "content": "Legacy w1 task",
                "metadata": {"state": "todo", "plan_id": "grp-w1", "worktree": str(c_w1), "root": str(c_w1), "worktree_root": str(c_w1)},
            },
            [s_shared["id"]],
        )
        adopted = pm.adopt_legacy(pid, "grp-w1", idempotency_key="adopt-w1", worktree=c_w1)
        step_meta = adopted["tasks"][0]["metadata"]
        assert "root" not in step_meta and "worktree_root" not in step_meta and "worktree" not in step_meta
        for bad_step_meta in ({"root": str(c_w2)}, {"worktree_root": str(c_w2)}):
            with pytest.raises(ValueError, match="Managed step fields"):
                pm.save(
                    pid,
                    {"title": "Plan"},
                    [{"key": "s1", "content": "Step 1", "metadata": bad_step_meta}],
                    idempotency_key=f"plan-{list(bad_step_meta)[0]}",
                    worktree=c_w1,
                )

        # Checkpoint enforces worktree metadata scope and cross-worktree overwrite protection.
        with pytest.raises(ValueError, match="metadata scope"):
            store.checkpoint(pid, {"worktree": str(c_w2)}, worktree=str(c_w1))
        store.checkpoint(pid, {"note": "w2", "worktree": str(c_w2)}, worktree=str(c_w2))
        with pytest.raises(ValueError, match="different worktree"):
            store.checkpoint(pid, {"note": "overwrite from w1"}, worktree=str(c_w1))

        mgr = SessionManager(store, store.settings)
        prep = mgr.prepare(pid, "external", worktree=str(c_w1), timeout=0)
        sess_w1 = prep["session_id"]
        pkt = prep["packet"]
        readback = {
            key: ({"id": pkt[field]["id"], "version": pkt[field]["version"]} if pkt.get(field) else None)
            for key, field in (("plan", "active_plan"), ("task", "active_task"))
        }
        mgr.ack(sess_w1, pkt["id"], pkt["hash"], readback)
    finally:
        store.close()

    # CLI checks inside ACKed sess_w1.
    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_w1)
    runner = CliRunner()
    data_dir = str(tmp_path / "db")

    bad_upd = runner.invoke(cli.app, ["--data-dir", data_dir, "task", "update", "pa", ta_w2["id"], "in_progress"])
    assert bad_upd.exit_code != 0
    assert "Task does not exist in this project" in str(bad_upd.exception)
    bad_chk = runner.invoke(cli.app, ["--data-dir", data_dir, "check", "run", "pa", "unit", "--task", ta_w2["id"]])
    assert bad_chk.exit_code != 0
    assert "active task" in str(bad_chk.exception)
    bad_rem = runner.invoke(cli.app, ["--data-dir", data_dir, "remember", "pa", "Cross source", "--source", s_w2["id"]])
    assert bad_rem.exit_code != 0
    assert "active worktree" in str(bad_rem.exception)
    ok_upd = runner.invoke(cli.app, ["--data-dir", data_dir, "task", "update", "pa", ta_shared["id"], "in_progress"])
    assert ok_upd.exit_code == 0, ok_upd.output


def test_privileged_lifecycle_eval_manifest_and_merge_cli_refused_in_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#826: remaining lifecycle, eval, scip manifest, and memory merge CLI commands refuse inside a session."""
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", proj_dir)
        sess_id = SessionManager(store, store.settings).prepare(
            proj["id"], "external", worktree=str(proj_dir), timeout=0
        )["session_id"]
    finally:
        store.close()

    idx = tmp_path / "index.scip"
    idx.write_text("x", encoding="utf-8")
    pw_file = tmp_path / "admin.pw"
    pw_file.write_text("secret\n", encoding="utf-8")
    ours = tmp_path / "ours"
    theirs = tmp_path / "theirs"
    out_dir = tmp_path / "merged"
    ours.mkdir()
    theirs.mkdir()

    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_id)
    runner = CliRunner()
    data_dir = str(tmp_path / "db")

    refused_cmds = [
        ["tui"],
        ["workspace", "detach"],
        ["workspace", "takeover"],
        ["workspace", "stop"],
        ["cockpit", "serve"],
        ["cockpit", "stop"],
        ["init"],
        ["ui", "--mock", "--no-open"],
        ["serve"],
        ["stop"],
        ["engine", "install"],
        ["engine", "start"],
        ["engine", "up"],
        ["engine", "stop"],
        ["db", "create-user", "--admin-password-file", str(pw_file)],
        ["service-autostart", "install"],
        ["service-autostart", "remove"],
        ["eval", "run"],
        ["eval", "memory"],
        ["eval", "extraction"],
        ["eval", "repository", str(proj_dir)],
        ["eval", "injection"],
        ["eval", "replay", "demo"],
        ["scip", "manifest", str(idx)],
        ["memory", "merge", str(ours), str(theirs), "--output", str(out_dir)],
    ]
    for args in refused_cmds:
        res = runner.invoke(cli.app, ["--data-dir", data_dir, *args])
        assert res.exit_code != 0, args

    # Read-only status/doctor commands still work inside a session.
    for ok_args in (["version"], ["workspace", "status"], ["cockpit", "status"], ["doctor", "--json"]):
        ok = runner.invoke(cli.app, ["--data-dir", data_dir, *ok_args])
        assert ok.exit_code == 0, (ok_args, ok.output)
        json.loads(ok.stdout)
