"""Headless Textual tests for the native Windows standalone workspace (terminal_standalone.py)."""
from __future__ import annotations

import sys

import pytest
from conftest import wait_for
from textual.widgets import DataTable, Static, TabbedContent

from cairnmind.cli_cmds import first_start
from cairnmind.config import Settings
from cairnmind.memory.findings import finding_error, key_error
from cairnmind.pal import person_pipe
from cairnmind.terminal import person_proof, terminal_standalone, workspace
from cairnmind.terminal.cockpit_handlers import validate_fields
from cairnmind.terminal.inspector_api import ConflictBody, ReleaseBody, ReviewBody


class FakeBroker:
    def __init__(self):
        self.calls: list[tuple[str, str, dict | None, dict | None]] = []
        self.projects = [{"id": "p1", "name": "demo", "root": "C:\\work\\demo"}]
        self.records = [{"id": "r1", "kind": "fact", "status": "proposed",
                         "content": "Uses Win32 Named Pipes", "version": 1}]
        self.conflicts = [{
            "candidate": {"id": "c1", "kind": "fact", "status": "proposed", "content": "Candidate", "version": 1},
            "existing": {"id": "r1", "kind": "fact", "status": "proposed", "content": "Existing", "version": 1},
            "can_supersede": True,
        }]

    def request(self, method, path, *, params=None, json=None, timeout=20):
        self.calls.append((method, path, params, json))
        if path == "/api/state":
            return {"projects": self.projects}
        if path == "/api/inspector/records":
            return {"items": self.records}
        if path == "/api/inspector/conflicts":
            return {"items": self.conflicts}
        if path == "/api/inspector/impact":
            assert params is not None and isinstance(params.get("since"), str) and 1 <= len(params["since"]) <= 200
            return {"records": self.records}
        if path == "/api/inspector/plans":
            return {"items": [{"id": "pl1", "status": "active", "title": "Windows support", "version": 1}]}
        if path == "/api/inspector/tasks":
            return {"items": [{"id": "t1", "status": "proposed", "content": "Verify pipe",
                               "metadata": {"state": "in_progress"}}]}
        if path == "/api/inspector/graph":
            return {"nodes": [{"id": "n1", "kind": "fact", "label": "Win32 pipe"}], "edges": []}
        if path == "/api/findings":
            assert isinstance(json, dict)
            required = ("project", "content", "kind", "status", "key")
            validate_fields(json, {*required, "worktree"}, required)
            err = finding_error(json["content"], json["kind"], json["status"]) or key_error(json["key"])
            assert err is None, err
            return {"id": "f1", "saved": True}
        if path.startswith("/api/inspector/records/") and path.endswith("/review"):
            ReviewBody.model_validate(json)
            return {"ok": True}
        if path.startswith("/api/inspector/records/") and path.endswith("/release"):
            ReleaseBody.model_validate(json)
            return {"ok": True}
        if path == "/api/inspector/conflicts/resolve":
            ConflictBody.model_validate(json)
            return {"ok": True}
        return {"ok": True}

    def reconnect(self):
        pass

    def close(self):
        pass


@pytest.mark.asyncio
async def test_standalone_workspace_loads_projects_memory_activity_and_graph(tmp_path):
    settings = Settings.load(tmp_path / "data", create=True)
    broker = FakeBroker()
    app = terminal_standalone.StandaloneWorkspaceApp(settings, broker=broker)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        pt = app.query_one("#projects-table", DataTable)
        it = app.query_one("#inspector-table", DataTable)
        await wait_for(pilot, lambda: pt.row_count == 1 and it.row_count == 1
                       and "Win32 Named Pipes" in str(app.query_one("#inspector-detail", Static).render())
                       and "Windows support" in str(app.query_one("#activity-text", Static).render())
                       and "Nodes: 1" in str(app.query_one("#graph-text", Static).render()), "the loaded panes")
        assert pt.row_count == 1
        assert it.row_count == 1
        assert "Win32 Named Pipes" in str(app.query_one("#inspector-detail", Static).render())
        assert "Windows support" in str(app.query_one("#activity-text", Static).render())
        assert "Nodes: 1" in str(app.query_one("#graph-text", Static).render())

        # Keyboard tab switching works without tmux.
        await pilot.press("2")
        assert app.query_one("#workspace-tabs", TabbedContent).active == "tab-inspector"
        await pilot.press("5")
        assert app.query_one("#workspace-tabs", TabbedContent).active == "tab-settings"
        assert "Standalone Textual" in str(app.query_one("#settings-summary", Static).render())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows workspace_status Named Pipe check")
def test_windows_workspace_status_reflects_live_person_pipe(tmp_path):
    settings = Settings.load(tmp_path / "data", create=True)
    closed = workspace.workspace_status(settings)
    assert closed["mode"] == "standalone" and closed["available"] is False
    assert closed["person_key"] == "unavailable"

    key = person_proof.new_key()
    with person_pipe.PersonPipeServer(settings.data_dir, key):
        opened = workspace.workspace_status(settings)
        assert opened["mode"] == "standalone" and opened["available"] is True
        assert opened["person_key"] == "present"


def test_cockpit_status_treats_standalone_windows_as_ready():
    assert first_start.cockpit_status({"code": "standalone_windows", "mode": "standalone"}) is None


@pytest.mark.asyncio
async def test_standalone_workspace_actions_filters_modals_and_errors(tmp_path, monkeypatch):
    from textual.widgets import Button, Input, Select

    from cairnmind.terminal.terminal_client import BrokerError

    settings = Settings.load(tmp_path / "data", create=True)
    broker = FakeBroker()
    broker.projects = [
        {"id": "p1", "name": "demo", "root": "C:\\work\\demo"},
        {"id": "p2", "name": "second", "root": "C:\\work\\second"},
    ]
    broker.records = [
        {"id": "r1", "kind": "fact", "status": "proposed", "content": "Uses Win32 Named Pipes", "version": 1},
        {"id": "r2", "kind": "decision", "status": "confirmed", "content": "Pinned ArcadeDB", "version": 2},
    ]

    app = terminal_standalone.StandaloneWorkspaceApp(settings, broker=broker)

    async def fake_agreed(_app, _title, _prompt, _confirm):
        return True

    monkeypatch.setattr(terminal_standalone, "agreed", fake_agreed)

    async with app.run_test(size=(120, 40)) as pilot:
        async def settle() -> None:
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()

        await wait_for(pilot, lambda: app.query_one("#inspector-table", DataTable).row_count == 2, "initial rows")
        await settle()

        # Filter inspector rows (matching & non-matching)
        flt = app.query_one("#inspector-filter", Input)
        flt.value = "ArcadeDB"
        await wait_for(pilot, lambda: app.query_one("#inspector-table", DataTable).row_count == 1, "the filtered row")
        assert app.query_one("#inspector-table", DataTable).row_count == 1
        flt.value = "nomatch-xyz"
        await wait_for(pilot, lambda: app.query_one("#inspector-table", DataTable).row_count == 0, "no rows", )
        assert app.query_one("#inspector-table", DataTable).row_count == 0
        flt.value = ""
        await wait_for(pilot, lambda: app.query_one("#inspector-table", DataTable).row_count == 2, "both rows")
        assert app.query_one("#inspector-table", DataTable).row_count == 2

        # Change inspector view select (including tasks and impact with required since=HEAD)
        sel = app.query_one("#inspector-view", Select)
        sel.value = "tasks"
        await wait_for(pilot, lambda: any(c[1] == "/api/inspector/tasks" for c in broker.calls), "the tasks request")
        await settle()
        sel.value = "impact"
        await wait_for(pilot, lambda: any(c[1] == "/api/inspector/impact" for c in broker.calls), "the impact request")
        await settle()
        sel.value = "records"
        await wait_for(pilot, lambda: app.query_one("#inspector-table", DataTable).row_count == 2, "restored rows")
        await settle()

        # Toggle language button + refresh_sidebar + action_refresh_all
        app.query_one("#btn-toggle-lang", Button).press()
        await wait_for(pilot, lambda: app.language == "pl", "the Polish language")
        assert app.language == "pl"
        app.query_one("#btn-toggle-lang", Button).press()
        await wait_for(pilot, lambda: app.language == "en", "the English language")
        assert app.language == "en"
        app.refresh_sidebar()
        await settle()
        app.action_refresh_all()
        await settle()

        # Review actions (confirmed, disputed, release with reason, resolve conflict) validated against live schemas
        async def fake_push_review(_modal):
            return {"reason": "Verified in test"}

        monkeypatch.setattr(app, "push_screen_wait", fake_push_review)
        for idx, bid in enumerate(("#btn-confirm", "#btn-dispute"), start=1):
            app.selected_row = broker.records[0]
            app.query_one(bid, Button).press()
            await wait_for(
                pilot,
                lambda count=idx: sum(1 for c in broker.calls if c[0] == "POST" and c[1] == "/api/inspector/records/r1/review") == count,
                f"review call {idx}",
            )
            await settle()

        async def fake_push_release(_modal):
            return {"reason": "Verified false positive"}

        monkeypatch.setattr(app, "push_screen_wait", fake_push_release)
        app.query_one("#btn-release", Button).press()
        await wait_for(pilot, lambda: any(c[1] == "/api/inspector/records/r1/release" for c in broker.calls), "release")
        await settle()

        sel.value = "conflicts"
        await wait_for(
            pilot,
            lambda: any(c[1] == "/api/inspector/conflicts" for c in broker.calls)
            and isinstance((app.selected_row or {}).get("candidate"), dict),
            "the conflicts view",
        )
        await settle()

        resolve_answers = iter(["keep-first", {"reason": "Candidate is newer"}])

        async def fake_push_resolve(_modal):
            return next(resolve_answers)

        monkeypatch.setattr(app, "push_screen_wait", fake_push_resolve)
        app.query_one("#btn-resolve", Button).press()
        await wait_for(
            pilot,
            lambda: {"/api/inspector/records/r1/review", "/api/inspector/records/r1/release",
                     "/api/inspector/conflicts/resolve"} <= {c[1] for c in broker.calls if c[0] == "POST"},
            "the review requests",
        )
        await settle()
        sel.value = "records"
        await wait_for(pilot, lambda: app.query_one("#inspector-table", DataTable).row_count == 2, "the records view")
        await settle()
        paths = [c[1] for c in broker.calls if c[0] == "POST"]
        assert "/api/inspector/records/r1/review" in paths
        assert "/api/inspector/records/r1/release" in paths
        assert "/api/inspector/conflicts/resolve" in paths

        # Quick finding modal & add project modal (stub push_screen_wait)
        async def fake_push_finding(_modal):
            return {"kind": "decision", "status": "proposed", "content": "New finding"}

        monkeypatch.setattr(app, "push_screen_wait", fake_push_finding)
        app.action_quick_finding()
        await wait_for(pilot, lambda: any(c[1] == "/api/findings" for c in broker.calls), "the finding request")
        await settle()
        assert any(c[1] == "/api/findings" for c in broker.calls)

        async def fake_push_add(_modal):
            return {"name": "proj3", "root": str(tmp_path)}

        monkeypatch.setattr(app, "push_screen_wait", fake_push_add)
        app.query_one("#btn-add-project", Button).press()
        await wait_for(pilot, lambda: any(c[1] == "/api/projects" for c in broker.calls), "the project request")
        await settle()
        assert any(c[1] == "/api/projects" for c in broker.calls)

        # Forget project memory
        app.query_one("#btn-forget-project", Button).press()
        await wait_for(pilot, lambda: any(c[1] == "/api/inspector/projects/forget" for c in broker.calls), "the forget request")
        await settle()
        assert any(c[1] == "/api/inspector/projects/forget" for c in broker.calls)

        # Setup change success & error modal
        async def fake_change_setup(_a):
            raise RuntimeError("setup err")

        monkeypatch.setattr(terminal_standalone.terminal_setup_change, "change_setup", fake_change_setup)
        shown_modals = []

        async def capture_modal(modal):
            shown_modals.append(modal)
            return None

        monkeypatch.setattr(app, "push_screen_wait", capture_modal)
        app.query_one("#btn-change-setup", Button).press()
        await wait_for(pilot, lambda: shown_modals, "the error dialog of the setup change")
        await settle()
        assert shown_modals

        # Project selection event + empty projects + broker errors handled gracefully
        broker.projects = []
        app.load_all()
        await wait_for(pilot, lambda: app.selected_project is None, "no selected project")
        await settle()
        assert app.selected_project is None

        # Actions without selected project show notices instead of crashing
        app.open_finding_form()
        app.review_selected("confirmed")
        app.forget_project_memory()
        await settle()

        # BrokerError handling across load_all, _load_inspector, _load_activity, _load_graph
        def failing_req(*_a, **_k):
            raise BrokerError(503, "broker down")

        monkeypatch.setattr(broker, "request", failing_req)
        app.selected_project = {"id": "p1", "name": "demo"}
        app.load_all()
        await settle()
        await app._load_inspector("p1")
        await app._load_activity("p1")
        await app._load_graph("p1")
        await settle()

        # action_quit_workspace
        app.action_quit_workspace()


def test_run_standalone_non_tty_refused_and_tty_lifecycle(tmp_path, monkeypatch):
    settings = Settings.load(tmp_path / "data", create=True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(ValueError, match="interactive terminal"):
        terminal_standalone.run_standalone(settings)

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(terminal_standalone, "BrokerClient", lambda s, ensure=True: FakeBroker())
    monkeypatch.setattr(
        terminal_standalone.StandaloneWorkspaceApp,
        "run",
        lambda self: 0,
    )
    assert terminal_standalone.run_standalone(settings) == 0


@pytest.mark.asyncio
async def test_standalone_workspace_against_real_inspector_router(tmp_path, monkeypatch):
    """#691: Exercise StandaloneWorkspaceApp actions end-to-end against real create_inspector_router + SQLite Store."""
    import os
    import subprocess
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from textual.widgets import Button, Select

    from cairnmind.memory.plans import PlanManager
    from cairnmind.store import Store
    from cairnmind.terminal.inspector_api import create_inspector_router
    from cairnmind.terminal.terminal_client import BrokerError

    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {"GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "tester@example.com",
               "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "tester@example.com"}
    for cmd in (["init", "-q", "-b", "main"], ["config", "user.name", "Tester"], ["config", "user.email", "tester@example.com"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    tracked = repo / "app.py"
    tracked.write_text("def compute_value():\n    return 1\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, env={**os.environ, **git_env})

    settings = Settings.load(tmp_path / "data", create=True)
    settings.storage_backend = "sqlite"
    store = Store(settings.data_dir, settings=settings, backend="sqlite")
    try:
        proj = store.add_project("real-standalone", repo)
        pid = proj["id"]
        src = store.snapshot(pid, str(tracked), tracked.read_text(encoding="utf-8"), "code", {"path": str(tracked), "root": str(repo)})
        r_confirm = store.remember(pid, {"kind": "fact", "content": "Uses compute_value function", "metadata": {"path": str(tracked), "root": str(repo)}}, [src["id"]])
        r_dispute = store.remember(pid, {"kind": "decision", "content": "Old port 9000 rule", "metadata": {"root": str(repo)}}, [src["id"]])
        plan_res = PlanManager(store).save(
            pid,
            {"title": "Rollout plan", "goal": "Ship safely", "constraints": []},
            [{"key": "step-one", "content": "Verify rollout step", "source_ids": [src["id"]]}],
            idempotency_key="standalone-router-plan",
        )
        plan_id = plan_res["plan"]["id"]
        task_id = plan_res["tasks"][0]["id"]

        def _rec(rec_id: str) -> dict:
            return store.find("records", {"id": rec_id})[0]

        # Modify tracked file on disk so impact lists r_confirm.
        tracked.write_text("def compute_value():\n    return 2\n", encoding="utf-8", newline="\n")

        monkeypatch.setattr(person_proof, "check", lambda _s, _h, _r=None: None)
        fastapi_app = FastAPI()
        fastapi_app.include_router(create_inspector_router(store, settings), prefix="/api")
        http_client = TestClient(fastapi_app)
        headers = {"Authorization": f"Bearer {settings.token}"}

        class RouterBroker:
            def __init__(self):
                self.calls: list[tuple[str, str, int]] = []

            def request(self, method, path, *, params=None, json=None, timeout=20):
                if path == "/api/state":
                    return {"projects": [proj]}
                resp = http_client.request(method, path, params=params, json=json, headers=headers)
                self.calls.append((method, path, resp.status_code))
                if resp.status_code >= 400:
                    raise BrokerError(resp.status_code, resp.text)
                return resp.json()

            def reconnect(self):
                pass

            def close(self):
                pass

        broker = RouterBroker()
        app = terminal_standalone.StandaloneWorkspaceApp(settings, broker=broker)

        async def auto_agree(_app, _title, _prompt, _btn):
            return True

        monkeypatch.setattr(terminal_standalone, "agreed", auto_agree)
        answers: list[object] = []

        async def scripted_modal(_modal):
            return answers.pop(0)

        monkeypatch.setattr(app, "push_screen_wait", scripted_modal)

        async with app.run_test(size=(120, 40)) as pilot:
            async def settle() -> None:
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()

            await settle()
            await wait_for(pilot, lambda: app.selected_project is not None and bool(app.inspector_rows), "initial records load")
            await settle()

            # 1. Confirm a plain fact
            app.selected_row = next(r for r in app.inspector_rows if r["id"] == r_confirm["id"])
            answers.append({"reason": "Confirmed by review"})
            app.query_one("#btn-confirm", Button).press()
            await wait_for(pilot, lambda: _rec(r_confirm["id"])["status"] == "confirmed", "confirm fact")
            await settle()

            # 2. Dispute a record with required reason (should NOT raise 400)
            app.selected_row = next(r for r in app.inspector_rows if r["id"] == r_dispute["id"])
            answers.append({"reason": "Replaced by dynamic port"})
            app.query_one("#btn-dispute", Button).press()
            await wait_for(pilot, lambda: _rec(r_dispute["id"])["status"] == "disputed", "dispute decision")
            await settle()

            # 3. Replace record via #btn-replace
            app.selected_row = _rec(r_dispute["id"])
            answers.append({"content": "Updated dynamic port rule", "reason": "Keep current config"})
            app.query_one("#btn-replace", Button).press()
            await wait_for(pilot, lambda: _rec(r_dispute["id"])["status"] == "superseded", "replace decision")
            await settle()

            # 4. Plan-linked task confirm in tasks view sends expected_plan_version (should NOT raise 409)
            sel = app.query_one("#inspector-view", Select)
            sel.value = "tasks"
            await wait_for(pilot, lambda: any(r.get("id") == task_id for r in app.inspector_rows), "tasks view")
            await settle()
            app.selected_row = next(r for r in app.inspector_rows if r["id"] == task_id)
            answers.append({"reason": "Task verified"})
            app.query_one("#btn-confirm", Button).press()
            await wait_for(pilot, lambda: _rec(task_id)["status"] == "confirmed", "confirm plan-linked task")
            await settle()

            # 5. Confirm plan in plans view calls /api/inspector/plans/{id}/confirm (should NOT raise 404)
            # Guard check: pressing Dispute or Release on plans must NOT send any HTTP request.
            sel.value = "plans"
            await wait_for(pilot, lambda: any(r.get("id") == plan_id for r in app.inspector_rows), "plans view")
            await settle()
            app.selected_row = next(r for r in app.inspector_rows if r["id"] == plan_id)
            calls_before = len(broker.calls)
            app.query_one("#btn-dispute", Button).press()
            app.query_one("#btn-release", Button).press()
            await settle()
            assert len(broker.calls) == calls_before

            answers.append({"reason": "Plan approved"})
            app.query_one("#btn-confirm", Button).press()
            await wait_for(
                pilot,
                lambda: any(p == f"/api/inspector/plans/{plan_id}/confirm" and st == 200 for _, p, st in broker.calls),
                "confirm plan route",
            )
            await settle()

            # 6. Sources view guards block review/release/replace HTTP calls
            sel.value = "sources"
            await wait_for(pilot, lambda: any(r.get("id") == src["id"] for r in app.inspector_rows), "sources view")
            await settle()
            calls_before_src = len(broker.calls)
            for bid in ("#btn-confirm", "#btn-dispute", "#btn-release", "#btn-replace"):
                app.query_one(bid, Button).press()
            await settle()
            assert len(broker.calls) == calls_before_src

            # 7. Impact view verdict
            sel.value = "impact"
            await wait_for(pilot, lambda: any(r.get("id") == r_confirm["id"] for r in app.inspector_rows), "impact view")
            await settle()
            app.selected_row = next(r for r in app.inspector_rows if r["id"] == r_confirm["id"])
            answers.extend(["needs_update", {"note": "Update compute_value return"}])
            app.query_one("#btn-confirm", Button).press()
            await wait_for(
                pilot,
                lambda: any(p == "/api/inspector/impact/verdict" and st == 200 for _, p, st in broker.calls),
                "impact verdict route",
            )
            await settle()
            assert Path(repo).exists()
    finally:
        store.close()
