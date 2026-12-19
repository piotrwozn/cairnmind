"""Release-gate Round 57 regression tests (#842)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.memory import verification
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.verification import run_check
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.service import create_app
from cairnmind.store import Store


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_checked_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    (root / "app.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
    (root / ".cairnmind").mkdir(parents=True, exist_ok=True)
    checks_toml = f'[checks.unit]\nargv = [{json.dumps(sys.executable)}, "-c", "print(\'ok\')"]\n'
    (root / ".cairnmind" / "checks.toml").write_text(checks_toml, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")


def _sqlite_store(tmp_path: Path, name: str = "db57") -> Store:
    data_dir = tmp_path / name
    s = Settings.load(data_dir, create=True)
    s.storage_backend = "sqlite"
    s.save()
    return Store(data_dir, settings=s)


def test_done_task_definition_or_requirement_change_enforces_completion_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_checked_repo(repo)
    canon = str(canonical_disk_path(repo))
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("p57", repo)
        pid = proj["id"]
        with store.transaction() as tx:
            src = store.new_source(
                tx, pid, "notes://r57", "evidence", kind="note", metadata={"origin": "human", "role": "person"}
            )
            review_src = store.new_source(
                tx, pid, "review://r57", "approved", kind="review", metadata={"origin": "human", "role": "person"}
            )

        todo_dep = store.remember(pid, {"kind": "task", "content": "Unfinished dep"}, [src["id"]])
        done_task = store.remember(
            pid,
            {
                "kind": "task",
                "content": "Initial spec",
                "metadata": {
                    "state": "done",
                    "requires_review": True,
                    "review_passed": True,
                    "review_source_ids": [review_src["id"]],
                },
            },
            [src["id"], review_src["id"]],
        )

        # 1. Omitting "state": "done" cannot add unfinished depends_on
        with pytest.raises(ValueError, match="dependencies are unfinished"):
            store.remember(
                pid,
                {
                    "id": done_task["id"],
                    "expected_version": done_task["version"],
                    "metadata": {"depends_on": [todo_dep["id"]]},
                },
                [src["id"], review_src["id"]],
            )

        # 2. Omitting "state": "done" while changing content strips review_passed and fails review gate
        with pytest.raises(ValueError, match="review_passed=true"):
            store.remember(
                pid,
                {
                    "id": done_task["id"],
                    "expected_version": done_task["version"],
                    "content": "Changed spec without new review",
                },
                [src["id"], review_src["id"]],
            )

        # 3. Omitting "state": "done" while newly enabling acceptance_criteria fails acceptance gate
        with pytest.raises(ValueError, match="acceptance_passed=true"):
            store.remember(
                pid,
                {
                    "id": done_task["id"],
                    "expected_version": done_task["version"],
                    "metadata": {"acceptance_criteria": ["New gate"]},
                },
                [src["id"], review_src["id"]],
            )

        # 4. Omitting "state": "done" while newly enabling requires_test enforces validate_completion & outside-tx preflight
        preflight_tx_states: list[bool] = []
        real_capture = verification.capture_code_state

        def _spy_capture(st, proj_id, root, extra_inputs=()):
            preflight_tx_states.append(bool(getattr(getattr(st, "_local", None), "transaction", None)))
            return real_capture(st, proj_id, root, extra_inputs)

        monkeypatch.setattr(verification, "capture_code_state", _spy_capture)

        plain_done = store.remember(
            pid,
            {"kind": "task", "content": "Plain done", "metadata": {"state": "done"}},
            [src["id"]],
        )
        with pytest.raises(ValueError, match="fresh machine check"):
            store.remember(
                pid,
                {
                    "id": plain_done["id"],
                    "expected_version": plain_done["version"],
                    "metadata": {"requires_test": True, "required_profiles": ["unit"]},
                    "worktree": canon,
                },
                [src["id"]],
            )
        assert preflight_tx_states == [False]

        # Verify pre-requires_test check run cannot satisfy the new definition either,
        # and the only valid path is reopening -> running check -> completing.
        stale_run = run_check(store, store.settings, pid, "unit", plain_done["id"], repo)
        assert stale_run["passed"] is True
        with pytest.raises(ValueError, match="fresh machine check"):
            store.remember(
                pid,
                {
                    "id": plain_done["id"],
                    "expected_version": plain_done["version"],
                    "metadata": {
                        "requires_test": True,
                        "required_profiles": ["unit"],
                        "check_run_ids": [stale_run["id"]],
                    },
                    "worktree": canon,
                },
                [src["id"]],
            )
        reopened = store.remember(
            pid,
            {
                "id": plain_done["id"],
                "expected_version": plain_done["version"],
                "metadata": {"state": "needs_test", "requires_test": True, "required_profiles": ["unit"]},
            },
            [src["id"]],
        )
        run = run_check(store, store.settings, pid, "unit", reopened["id"], repo)
        assert run["passed"] is True
        completed = store.remember(
            pid,
            {
                "id": reopened["id"],
                "expected_version": reopened["version"],
                "metadata": {"state": "done", "check_run_ids": [run["id"]]},
                "worktree": canon,
            },
            [src["id"]],
        )
        assert completed["metadata"]["state"] == "done" and completed["metadata"]["requires_test"] is True
        assert len(preflight_tx_states) >= 3 and all(in_tx is False for in_tx in preflight_tx_states)

        # 5. Non-task record with metadata.state='done' setting requires_test=True does not invoke task verification
        fact = store.remember(
            pid,
            {"kind": "fact", "content": "Fact with done metadata", "metadata": {"state": "done"}},
            [src["id"]],
        )
        fact_updated = store.remember(
            pid,
            {
                "id": fact["id"],
                "expected_version": fact["version"],
                "metadata": {"requires_test": True},
            },
            [src["id"]],
        )
        assert fact_updated["metadata"]["requires_test"] is True
    finally:
        store.close()


def test_plan_manager_enforces_completion_gates_and_allows_retire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo_plan"
    _init_checked_repo(repo)
    canon = str(canonical_disk_path(repo))
    store = _sqlite_store(tmp_path, "db57_plan")
    try:
        proj = store.add_project("p57-plan", repo)
        pid = proj["id"]
        with store.transaction() as tx:
            rev_src = store.new_source(
                tx, pid, "review://p57", "approved", kind="review", metadata={"origin": "human", "role": "person"}
            )
        mgr = PlanManager(store)
        plan = mgr.save(
            pid,
            {"title": "Plan 57", "goal": "Gate test", "constraints": []},
            [
                {"key": "dep", "content": "Dep step", "metadata": {}},
                {"key": "main", "content": "Main step", "metadata": {"requires_review": True}},
            ],
            idempotency_key="p57-init",
            worktree=canon,
        )
        t_dep, t_main = plan["tasks"]
        done_main = store.remember(
            pid,
            {
                "id": t_main["id"],
                "expected_version": t_main["version"],
                "expected_plan_version": plan["plan"]["version"],
                "metadata": {"state": "done", "review_passed": True, "review_source_ids": [rev_src["id"]]},
            },
            list(dict.fromkeys([*t_main["source_ids"], rev_src["id"]])),
        )
        cur = mgr.get(pid, plan["plan"]["id"])
        step_dep = next(t for t in cur["tasks"] if t["id"] == t_dep["id"])

        # 1. PlanManager.save cannot add an unfinished dependency to an already-done step
        with pytest.raises(ValueError, match="dependencies are unfinished"):
            mgr.save(
                pid,
                {"id": cur["plan"]["id"], "title": "Plan 57", "goal": "Gate test", "constraints": []},
                [
                    {"id": t_dep["id"], "key": "dep", "content": "Dep step", "metadata": {}},
                    {
                        "id": done_main["id"],
                        "key": "main",
                        "content": "Main step",
                        "depends_on": ["dep"],
                        "metadata": {"requires_review": True},
                    },
                ],
                idempotency_key="p57-bad-dep",
                expected_version=cur["plan"]["version"],
                task_versions={t_dep["id"]: step_dep["version"], done_main["id"]: done_main["version"]},
                worktree=canon,
            )

        # 2. PlanManager.save cannot change content on a done requires_review step (review_passed is stripped)
        with pytest.raises(ValueError, match="review_passed=true"):
            mgr.save(
                pid,
                {"id": cur["plan"]["id"], "title": "Plan 57", "goal": "Gate test", "constraints": []},
                [
                    {"id": t_dep["id"], "key": "dep", "content": "Dep step", "metadata": {}},
                    {
                        "id": done_main["id"],
                        "key": "main",
                        "content": "Rewritten main step",
                        "metadata": {"requires_review": True},
                    },
                ],
                idempotency_key="p57-bad-edit",
                expected_version=cur["plan"]["version"],
                task_versions={t_dep["id"]: step_dep["version"], done_main["id"]: done_main["version"]},
                worktree=canon,
            )

        # 3. PlanManager.save key-addressed done step newly enabling requires_test captures outside tx & fails gate
        done_dep = store.remember(
            pid,
            {
                "id": step_dep["id"],
                "expected_version": step_dep["version"],
                "expected_plan_version": cur["plan"]["version"],
                "metadata": {"state": "done"},
            },
            list(step_dep["source_ids"]),
        )
        cur2 = mgr.get(pid, plan["plan"]["id"])
        step_main2 = next(t for t in cur2["tasks"] if t["id"] == done_main["id"])
        preflight_tx_states: list[bool] = []
        real_capture = verification.capture_code_state

        def _spy_capture(st, proj_id, root, extra_inputs=()):
            preflight_tx_states.append(bool(getattr(getattr(st, "_local", None), "transaction", None)))
            return real_capture(st, proj_id, root, extra_inputs)

        monkeypatch.setattr(verification, "capture_code_state", _spy_capture)
        with pytest.raises(ValueError, match="fresh machine check"):
            mgr.save(
                pid,
                {"id": cur2["plan"]["id"], "title": "Plan 57", "goal": "Gate test", "constraints": []},
                [
                    {"key": "dep", "content": "Dep step", "metadata": {"requires_test": True, "required_profiles": ["unit"]}},
                    {"id": step_main2["id"], "key": "main", "content": "Main step", "metadata": {"requires_review": True}},
                ],
                idempotency_key="p57-req-test",
                expected_version=cur2["plan"]["version"],
                task_versions={done_dep["id"]: done_dep["version"], step_main2["id"]: step_main2["version"]},
                worktree=canon,
            )
        assert preflight_tx_states == [False]

        # 4. HTTP POST /plans/save and CLI `plans save` preflight key-addressed step outside writer transaction
        class _NoModel:
            async def models(self):
                return []

            async def chat(self, *args, **kwargs):
                raise AssertionError("No model call expected")

            async def embed(self, *args, **kwargs):
                raise AssertionError("No model call expected")

        app = create_app(store.settings, start_worker=False, ollama=_NoModel(), store=store)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        http_plan_payload = {
            "project": pid,
            "plan": {"id": cur2["plan"]["id"], "title": "Plan 57", "goal": "Gate test", "constraints": []},
            "steps": [
                {"key": "dep", "content": "Dep step", "metadata": {"requires_test": True, "required_profiles": ["unit"]}},
                {"id": step_main2["id"], "key": "main", "content": "Main step", "metadata": {"requires_review": True}},
            ],
            "idempotency_key": "p57-http-preflight",
            "expected_version": cur2["plan"]["version"],
            "task_versions": {done_dep["id"]: done_dep["version"], step_main2["id"]: step_main2["version"]},
            "worktree": canon,
        }
        preflight_tx_states.clear()
        with TestClient(app) as client:
            http_resp = client.post("/plans/save", headers=headers, json=http_plan_payload)
        assert http_resp.status_code == 400
        assert "fresh machine check" in http_resp.json()["detail"]
        assert preflight_tx_states == [False]

        cli_plan_file = tmp_path / "plan_save_cli.json"
        cli_plan_file.write_text(
            json.dumps({
                "plan": http_plan_payload["plan"],
                "steps": http_plan_payload["steps"],
                "expected_version": cur2["plan"]["version"],
                "task_versions": http_plan_payload["task_versions"],
            }),
            encoding="utf-8",
        )
        preflight_tx_states.clear()
        cli_res = CliRunner().invoke(
            cli.app,
            [
                "--data-dir",
                str(store.settings.data_dir),
                "plan",
                "save",
                pid,
                str(cli_plan_file),
                "--idempotency-key",
                "p57-cli-preflight",
                "--worktree",
                canon,
            ],
        )
        assert cli_res.exit_code != 0
        assert "fresh machine check" in f"{cli_res.exception or ''}\n{cli_res.output}"
        assert preflight_tx_states == [False]

        # 5. Secondary registered worktree forwards worktree into validate_completion for requires_test_enabled
        wt2 = tmp_path / "wt2"
        _init_checked_repo(wt2)
        wt2_canon = str(canonical_disk_path(wt2))
        store.add_project_root(pid, wt2)
        preflight_tx_states.clear()
        seen_roots: list[str] = []
        seen_completion_wt: list[object] = []
        real_validate_completion = verification.validate_completion

        def _spy_capture_root(st, proj_id, root, extra_inputs=()):
            preflight_tx_states.append(bool(getattr(getattr(st, "_local", None), "transaction", None)))
            seen_roots.append(str(root))
            return real_capture(st, proj_id, root, extra_inputs)

        def _spy_validate_completion(st, tx, proj_id, task):
            seen_completion_wt.append(task.get("_completion_worktree"))
            return real_validate_completion(st, tx, proj_id, task)

        monkeypatch.setattr(verification, "capture_code_state", _spy_capture_root)
        monkeypatch.setattr(verification, "validate_completion", _spy_validate_completion)
        with pytest.raises(ValueError, match="fresh machine check"):
            mgr.save(
                pid,
                {"id": cur2["plan"]["id"], "title": "Plan 57", "goal": "Gate test", "constraints": []},
                [
                    {"key": "dep", "content": "Dep step", "metadata": {"requires_test": True, "required_profiles": ["unit"]}},
                    {"id": step_main2["id"], "key": "main", "content": "Main step", "metadata": {"requires_review": True}},
                ],
                idempotency_key="p57-wt2-preflight",
                expected_version=cur2["plan"]["version"],
                task_versions={done_dep["id"]: done_dep["version"], step_main2["id"]: step_main2["version"]},
                worktree=wt2_canon,
            )
        assert preflight_tx_states == [False]
        assert seen_roots == [wt2_canon]
        assert seen_completion_wt == [wt2_canon]
        monkeypatch.setattr(verification, "validate_completion", real_validate_completion)

        # 6. Archiving (retiring) a done requires_review step in PlanManager.save must still succeed
        retired = mgr.save(
            pid,
            {"id": cur2["plan"]["id"], "title": "Plan 57", "goal": "Gate test", "constraints": []},
            [{"id": done_dep["id"], "key": "dep", "content": "Dep step", "metadata": {}}],
            idempotency_key="p57-retire",
            expected_version=cur2["plan"]["version"],
            task_versions={done_dep["id"]: done_dep["version"], step_main2["id"]: step_main2["version"]},
            worktree=canon,
        )
        assert [t["id"] for t in retired["tasks"]] == [done_dep["id"]]
    finally:
        store.close()
