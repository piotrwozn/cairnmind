"""Release-gate Round 49 regression tests (#834)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from conftest import person_proven
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.memory import confirmation, memory_acts, record_kinds, verification
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.verification import run_check
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.service import create_app
from cairnmind.store import Store


class _NoModel:
    async def models(self):
        return []

    async def chat(self, *args, **kwargs):
        raise AssertionError("No model call expected")

    async def embed(self, *args, **kwargs):
        raise AssertionError("No model call expected")


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_repo(root: Path, files: dict[str, str]) -> str:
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


def test_act_context_runs_outside_writer_transaction_for_findings_record_kinds_and_remember_as_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace_person: dict[str, str]
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "X = 1\n"})
    store = _sqlite_store(tmp_path)
    seen_tx_states: list[bool] = []
    real_act_context = memory_acts.act_context

    def spy_act_context(s, project_id, worktree=None):
        seen_tx_states.append(bool(getattr(getattr(s, "_local", None), "transaction", None)))
        return real_act_context(s, project_id, worktree)

    monkeypatch.setattr(memory_acts, "act_context", spy_act_context)

    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]

        # 1. record_kinds.act_as_person (accept and withdraw)
        with person_proven():
            acc = record_kinds.act_as_person(store, pid, "claude", "custom-kind", "accept note", route="inspector_review")
            assert acc["status"] == "accepted"
            wd = record_kinds.act_as_person(
                store, pid, "claude", "custom-kind", "withdraw note", route="inspector_review", withdraw=True
            )
            assert wd["status"] == "withdrawn"

        # 2. confirmation.remember_as_person
        with person_proven():
            rec = confirmation.remember_as_person(
                store,
                pid,
                {"kind": "fact", "key": "person.fact", "content": "Person fact", "status": "confirmed"},
                route="cli",
            )
            assert rec["status"] == "confirmed"

        # 3. POST /findings via service app
        app = create_app(store.settings, start_worker=False, ollama=_NoModel(), store=store)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        with TestClient(app) as client:
            res = client.post(
                "/findings",
                headers={**headers, **workspace_person},
                json={
                    "project": pid,
                    "key": str(uuid4()),
                    "content": "Finding text",
                    "kind": "decision",
                    "status": "confirmed",
                },
            )
            assert res.status_code == 200, res.text

        assert len(seen_tx_states) == 4
        assert all(in_tx is False for in_tx in seen_tx_states), f"act_context ran inside tx: {seen_tx_states}"
    finally:
        store.close()


def test_validate_completion_captures_code_state_outside_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "X = 1\n"})
    (repo / ".cairnmind").mkdir(parents=True, exist_ok=True)
    checks_toml = f'[checks.unit]\nargv = [{json.dumps(sys.executable)}, "-c", "print(\'ok\')"]\n'
    (repo / ".cairnmind" / "checks.toml").write_text(checks_toml, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add check")

    store = _sqlite_store(tmp_path)
    real_capture = verification.capture_code_state
    capture_tx_states: list[bool] = []

    def spy_capture(s, project_id, root, extra_inputs=()):
        capture_tx_states.append(bool(getattr(getattr(s, "_local", None), "transaction", None)))
        return real_capture(s, project_id, root, extra_inputs)

    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]
        canon = str(canonical_disk_path(repo))
        mgr = PlanManager(store)

        saved_plan = mgr.save(
            pid,
            {"title": "R49 Plan", "goal": "Verify preflight", "constraints": []},
            [
                {"key": "task-remember", "content": "Task via store.remember", "metadata": {"requires_test": True, "required_profiles": ["unit"]}},
                {"key": "task-plan", "content": "Task via PlanManager.save", "metadata": {"requires_test": True, "required_profiles": ["unit"]}},
                {"key": "task-route", "content": "Task via POST /remember", "metadata": {"requires_test": True, "required_profiles": ["unit"]}},
            ],
            idempotency_key="r49-plan-init",
            worktree=canon,
        )
        t_rem, t_plan, t_route = saved_plan["tasks"]

        for t in (t_rem, t_plan, t_route):
            run = run_check(store, store.settings, pid, "unit", t["id"], repo)
            assert run["passed"] is True

        # Start spying AFTER run_check setup; assert zero captures inside tx during all completion paths.
        monkeypatch.setattr(verification, "capture_code_state", spy_capture)

        # (a) Direct Store.remember completion
        done_rem = store.remember(
            pid,
            {
                "id": t_rem["id"],
                "expected_version": t_rem["version"],
                "expected_plan_version": saved_plan["plan"]["version"],
                "metadata": {"state": "done"},
                "worktree": canon,
            },
            t_rem["source_ids"],
        )
        assert done_rem["metadata"]["state"] == "done"

        # (b) CLI `task update` completing a requires_test step + PlanManager.save re-save with done steps
        cli_res = CliRunner().invoke(
            cli.app,
            ["--data-dir", str(store.settings.data_dir), "task", "update", pid, t_plan["id"], "done", "--worktree", canon],
        )
        assert cli_res.exit_code == 0, cli_res.output

        cur_plan = mgr.get(pid, saved_plan["plan"]["id"])
        step_plan = next(t for t in cur_plan["tasks"] if t["id"] == t_plan["id"])
        step_route = next(t for t in cur_plan["tasks"] if t["id"] == t_route["id"])
        step_rem_now = next(t for t in cur_plan["tasks"] if t["id"] == t_rem["id"])
        assert step_plan["metadata"]["state"] == "done"
        done_plan = mgr.save(
            pid,
            {"id": cur_plan["plan"]["id"], "title": "R49 Plan", "goal": "Verify preflight", "constraints": []},
            [
                {"id": step_rem_now["id"], "key": "task-remember", "content": step_rem_now["content"], "metadata": {"state": "done", "requires_test": True, "required_profiles": ["unit"]}},
                {"id": step_plan["id"], "key": "task-plan", "content": step_plan["content"], "metadata": {"state": "done", "requires_test": True, "required_profiles": ["unit"]}},
                {"id": step_route["id"], "key": "task-route", "content": step_route["content"], "metadata": {"state": "todo", "requires_test": True, "required_profiles": ["unit"]}},
            ],
            idempotency_key="r49-plan-complete",
            expected_version=cur_plan["plan"]["version"],
            task_versions={step_rem_now["id"]: step_rem_now["version"], step_plan["id"]: step_plan["version"], step_route["id"]: step_route["version"]},
            worktree=canon,
        )
        assert any(t["id"] == t_plan["id"] and t["metadata"]["state"] == "done" for t in done_plan["tasks"])

        # (c) POST /remember completing a requires_test step
        cur_plan2 = mgr.get(pid, saved_plan["plan"]["id"])
        step_route2 = next(t for t in cur_plan2["tasks"] if t["id"] == t_route["id"])
        app = create_app(store.settings, start_worker=False, ollama=_NoModel(), store=store)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        with TestClient(app) as client:
            res = client.post(
                "/remember",
                headers=headers,
                json={
                    "project": pid,
                    "record": {
                        "id": step_route2["id"],
                        "expected_version": step_route2["version"],
                        "expected_plan_version": cur_plan2["plan"]["version"],
                        "metadata": {"state": "done"},
                        "worktree": canon,
                    },
                    "sources": step_route2["source_ids"],
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["metadata"]["state"] == "done"

        assert len(capture_tx_states) >= 3
        assert all(in_tx is False for in_tx in capture_tx_states), f"capture_code_state ran inside tx: {capture_tx_states}"

        # Modifying repo without re-running checks still blocks new completion cleanly.
        (repo / "app.py").write_text("X = 2\n", encoding="utf-8", newline="\n")
        extra_plan = mgr.save(
            pid,
            {"title": "Stale Plan", "goal": "Verify stale blocks", "constraints": []},
            [{"key": "task-stale", "content": "Unchecked", "metadata": {"requires_test": True, "required_profiles": ["unit"]}}],
            idempotency_key="r49-plan-stale",
            worktree=canon,
        )
        t_stale = extra_plan["tasks"][0]
        with pytest.raises(ValueError, match="fresh machine check evidence"):
            store.remember(
                pid,
                {
                    "id": t_stale["id"],
                    "expected_version": t_stale["version"],
                    "expected_plan_version": extra_plan["plan"]["version"],
                    "metadata": {"state": "done"},
                    "worktree": canon,
                },
                t_stale["source_ids"],
            )
    finally:
        store.close()


def test_refused_unacked_session_completing_requires_test_task_hashes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "X = 1\n"})
    (repo / ".cairnmind").mkdir(parents=True, exist_ok=True)
    checks_toml = f'[checks.unit]\nargv = [{json.dumps(sys.executable)}, "-c", "print(\'ok\')"]\n'
    (repo / ".cairnmind" / "checks.toml").write_text(checks_toml, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add check")

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]
        canon = str(canonical_disk_path(repo))
        saved_plan = PlanManager(store).save(
            pid,
            {"title": "Unacked Plan", "goal": "Verify refusal hashes nothing", "constraints": []},
            [{"key": "task-req", "content": "Needs check", "metadata": {"requires_test": True, "required_profiles": ["unit"]}}],
            idempotency_key="r49-unacked-init",
            worktree=canon,
        )
        t_req = saved_plan["tasks"][0]

        app = create_app(store.settings, start_worker=False, ollama=_NoModel(), store=store)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        capture_calls: list[tuple[str, str]] = []
        real_capture = verification.capture_code_state

        def count_capture(s, project_id, root, extra_inputs=()):
            capture_calls.append((str(project_id), str(root)))
            return real_capture(s, project_id, root, extra_inputs)

        with TestClient(app) as client:
            prep = client.post(
                "/sessions/prepare",
                headers=headers,
                json={"project": pid, "client": "external", "reason": "startup", "worktree": canon},
            )
            assert prep.status_code == 200, prep.text
            session_id = prep.json()["session_id"]
            packet_id = prep.json()["packet"]["id"]

            monkeypatch.setattr(verification, "capture_code_state", count_capture)

            # 1. Unacked POST /remember completing a requires_test task
            res_rem = client.post(
                "/remember",
                headers=headers,
                json={
                    "project": pid,
                    "session_id": session_id,
                    "packet_id": packet_id,
                    "record": {
                        "id": t_req["id"],
                        "expected_version": t_req["version"],
                        "expected_plan_version": saved_plan["plan"]["version"],
                        "metadata": {"state": "done"},
                        "worktree": canon,
                    },
                    "sources": t_req["source_ids"],
                },
            )
            assert res_rem.status_code == 409, res_rem.text
            assert capture_calls == []

            # 2. Unacked POST /plans/save with a done requires_test step
            res_plan = client.post(
                "/plans/save",
                headers=headers,
                json={
                    "project": pid,
                    "session_id": session_id,
                    "packet_id": packet_id,
                    "idempotency_key": "r49-unacked-plan",
                    "plan": {"title": "New", "goal": "Goal", "constraints": []},
                    "steps": [{"key": "s1", "content": "Step", "metadata": {"state": "done", "requires_test": True, "required_profiles": ["unit"]}}],
                    "worktree": canon,
                },
            )
            assert res_plan.status_code == 409, res_plan.text
            assert capture_calls == []

            # 3. Unacked CLI task update completing a requires_test task
            monkeypatch.setenv("CAIRNMIND_SESSION_ID", session_id)
            cli_res = CliRunner().invoke(
                cli.app,
                ["--data-dir", str(store.settings.data_dir), "task", "update", pid, t_req["id"], "done", "--worktree", canon],
            )
            assert cli_res.exit_code != 0
            assert capture_calls == []
    finally:
        store.close()
