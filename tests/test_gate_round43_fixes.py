"""Release-gate Round 43 regression tests (#827-#828)."""
from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.memory import code_decisions, verification
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.storage.sql import utc_now
from cairnmind.store import Store


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str], msg: str = "init") -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", msg)
    return _git(root, "rev-parse", "HEAD")


def test_checkpoint_trailer_and_check_output_roll_back_snapshot_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#827: checkpoint, _ingest_trailers, and check output writes roll back snapshots atomically on failure."""
    pa_w1 = tmp_path / "pa_w1"
    pa_w2 = tmp_path / "pa_w2"
    _init_git_repo(
        pa_w1,
        {"a.py": "A = 1\n"},
        msg="Add module\n\nDecision: Use SHA-256 trailers for provenance.",
    )
    _git(pa_w1, "worktree", "add", "-q", "-b", "wt2", str(pa_w2))
    c_w1 = canonical_disk_path(pa_w1)
    c_w2 = canonical_disk_path(pa_w2)

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("pa", pa_w1)
        pid = proj["id"]
        store.add_project_root(pid, pa_w2)

        # 1. Rejected Store.checkpoint leaves 0 orphaned checkpoint:// sources.
        store.checkpoint(pid, {"step": 1, "worktree": str(c_w1)}, worktree=str(c_w1))
        before_cp = {s["id"] for s in store.find("sources", {"project_id": pid}) if s["uri"].startswith("checkpoint://")}
        with pytest.raises(ValueError, match="different worktree"):
            store.checkpoint(pid, {"step": 2}, worktree=str(c_w2))
        after_cp = {s["id"] for s in store.find("sources", {"project_id": pid}) if s["uri"].startswith("checkpoint://")}
        assert after_cp == before_cp

        # 2. Failed store.remember inside _ingest_trailers rolls back the git://commit source.
        orig_remember = store.remember

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated remember failure")

        monkeypatch.setattr(store, "remember", _boom)
        with pytest.raises(RuntimeError, match="simulated remember failure"):
            code_decisions._ingest_trailers(store, pid, [c_w1])
        monkeypatch.setattr(store, "remember", orig_remember)
        assert not any(
            s["uri"].startswith("git://commit/") for s in store.find("sources", {"project_id": pid})
        )

        # 3. _RunReferencesGone in recover_interrupted_runs and _finish_run rolls back stdout/stderr sources.
        src = store.snapshot(pid, "note://t", "note", "note")
        task = store.remember(
            pid,
            {"kind": "task", "key": "t1", "content": "Task 1", "metadata": {"state": "todo"}},
            [src["id"]],
        )
        run_id = str(uuid.uuid4())
        run_dir = store.settings.data_dir / "checks" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "stdout").write_bytes(b"hello stdout\n")
        (run_dir / "stderr").write_bytes(b"hello stderr\n")
        missing_source_id = "00000000-0000-4000-8000-000000000999"
        (run_dir / "active.json").write_text(
            json.dumps(
                {
                    "id": run_id,
                    "project_id": pid,
                    "task_id": task["id"],
                    "worktree": str(c_w1),
                    "origin": "local_runner",
                    "runner_pid": os.getpid(),
                    "runner_identity": "different process birth token",
                    "profile_id": "unit",
                    "profile_hash": "ph",
                    "task_definition_hash": "h",
                    "profile_source_id": missing_source_id,
                    "started_at": utc_now(),
                    "code_before": {"status": "clean", "fingerprint": "x", "unknowns": []},
                }
            ),
            encoding="utf-8",
        )
        recovered = verification.recover_interrupted_runs(store, store.settings)
        assert len(recovered) == 1 and recovered[0]["outcome"] == "cancelled"
        assert not any(
            s["uri"].startswith(f"check://{run_id}/") for s in store.find("sources", {"project_id": pid})
        )
    finally:
        store.close()


def test_task_validate_depends_on_check_run_ids_and_cli_task_add_worktree_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#828: _validate_task enforces worktree scope for depends_on/check_run_ids, and task add / remember accept --worktree."""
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

        ta_w2_todo = store.remember(
            pid,
            {"kind": "task", "key": "tw2-todo", "content": "w2 todo", "metadata": {"state": "todo", "worktree": str(c_w2)}},
            [s_shared["id"]],
        )
        ta_w2_done = store.remember(
            pid,
            {"kind": "task", "key": "tw2-done", "content": "w2 done", "metadata": {"state": "done", "worktree": str(c_w2)}},
            [s_shared["id"]],
        )
        ta_shared = store.remember(
            pid,
            {"kind": "task", "key": "tshared", "content": "Shared task", "metadata": {"state": "done"}},
            [s_shared["id"]],
        )

        # Insert a w2 check run associated with ta_shared to verify check_run_ids worktree isolation.
        run_w2_id = str(uuid.uuid4())
        with store.transaction() as tx:
            tx.insert_document(
                "check_runs",
                {
                    "id": run_w2_id,
                    "project_id": pid,
                    "task_id": ta_shared["id"],
                    "worktree": str(c_w2),
                    "origin": "local_runner",
                    "profile_id": "unit",
                    "profile_hash": "ph",
                    "task_definition_hash": verification.task_definition_hash(ta_shared),
                    "profile_source_id": s_shared["id"],
                    "source_ids": {},
                    "code_before": {"status": "fresh", "fingerprint": "x", "unknowns": []},
                    "code_after": {"status": "fresh", "fingerprint": "x", "unknowns": []},
                    "started_at": utc_now(),
                    "ended_at": utc_now(),
                    "outcome": "completed",
                    "returncode": 0,
                    "passed": True,
                    "reasons": [],
                    "error": None,
                    "output_bytes": 0,
                    "events": [],
                },
            )

        # Cross-worktree depends_on raises the identical project-task error regardless of todo vs done state (no oracle).
        for dep in (ta_w2_todo, ta_w2_done):
            with pytest.raises(ValueError, match="active tasks from the same project"):
                store.remember(
                    pid,
                    {
                        "kind": "task",
                        "key": f"w1-dep-{dep['key']}",
                        "content": "Coupled to w2",
                        "worktree": str(c_w1),
                        "metadata": {"state": "done", "depends_on": [dep["id"]]},
                    },
                    [s_shared["id"]],
                )

        # Unscoped task remains valid as a dependency from w1.
        ok_dep = store.remember(
            pid,
            {
                "kind": "task",
                "key": "w1-dep-shared",
                "content": "Depends on shared",
                "worktree": str(c_w1),
                "metadata": {"state": "done", "depends_on": [ta_shared["id"]]},
            },
            [s_shared["id"]],
        )
        assert ok_dep["version"] == 1

        # Cross-worktree check_run_id in metadata["check_run_ids"] is refused from w1.
        with pytest.raises(ValueError, match="machine runs for this task and project"):
            store.remember(
                pid,
                {
                    "id": ta_shared["id"],
                    "expected_version": ta_shared["version"],
                    "worktree": str(c_w1),
                    "metadata": {"state": "done", "check_run_ids": [run_w2_id]},
                },
                [s_shared["id"]],
            )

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

    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    runner = CliRunner()
    data_dir = str(tmp_path / "db")

    # 1. Bare CLI with --worktree blocks task add --depends-on w2 and remember --source w2.
    bare_bad_task = runner.invoke(
        cli.app,
        ["--data-dir", data_dir, "task", "add", "pa", "Bare w1 task", "--worktree", str(c_w1), "--depends-on", ta_w2_todo["id"]],
    )
    assert bare_bad_task.exit_code != 0
    assert "active tasks from the same project" in str(bare_bad_task.exception)

    bare_bad_rem = runner.invoke(
        cli.app,
        ["--data-dir", data_dir, "remember", "pa", "Bare remember", "--worktree", str(c_w1), "--source", s_w2["id"]],
    )
    assert bare_bad_rem.exit_code != 0
    assert "active worktree" in str(bare_bad_rem.exception)

    # 2. Session-bound CLI task add propagates session scope and blocks w2 dependency while allowing shared.
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess_w1)
    sess_bad_task = runner.invoke(
        cli.app,
        ["--data-dir", data_dir, "task", "add", "pa", "Sess w1 task", "--depends-on", ta_w2_todo["id"]],
    )
    assert sess_bad_task.exit_code != 0
    assert "active tasks from the same project" in str(sess_bad_task.exception)

    sess_ok_task = runner.invoke(
        cli.app,
        ["--data-dir", data_dir, "task", "add", "pa", "Sess shared dep", "--depends-on", ta_shared["id"]],
    )
    assert sess_ok_task.exit_code == 0, sess_ok_task.output
