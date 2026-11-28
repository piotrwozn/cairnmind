"""No route of the cockpit makes what only a person's act makes, on a real store.

The routes are read from the route table of each app, so a route added later fails here until it is listed with
the requests that try it. Every test is a request without the proof of the workspace (marker `unproven`): the UI
token and the service token are the only credentials, and neither is a person's.
"""
from __future__ import annotations

import pytest
from conftest import person_proven
from fastapi.testclient import TestClient

from cairnmind.memory.memory_acts import confirm_plan
from cairnmind.memory.plans import PlanManager
from cairnmind.storage.storage_query import db_find
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector
from cairnmind.ui.ui_server import create_ui_app

WRITES = {"POST", "PUT", "PATCH", "DELETE"}
BACKENDS = ["sqlite", "arcade"]


def seed(store, pid):
    """A confirmed fact, a proposed fact, a confirmed plan with one step: what an attacker would like to change."""
    with person_proven():
        confirmed = store.remember(pid, {"kind": "fact", "key": "confirmed.fact", "content": "A person confirmed this"},
                                   [store.snapshot(pid, "note://1", "A person confirmed this", "manual", {})["id"]])
        Inspector(store).review(pid, confirmed["id"], "confirm", confirmed["version"])
        saved = PlanManager(store).save(pid, {"title": "Ship", "goal": "Ship carefully", "constraints": ["no shortcuts"]},
                                        [{"key": "s1", "content": "run the tests"}], "seed-plan")
        confirm_plan(store, pid, saved["plan"]["id"], saved["plan"]["version"])
    proposed = store.remember(pid, {"kind": "fact", "key": "proposed.fact", "content": "An agent proposed this"},
                              [store.snapshot(pid, "note://2", "An agent proposed this", "manual", {})["id"]])
    plan = db_find(store, "plans", {"project_id": pid})[0]
    task = next(row for row in db_find(store, "records", {"project_id": pid}) if row["kind"] == "task")
    return {"confirmed": confirmed["id"], "proposed": proposed["id"], "plan": plan["id"], "plan_version": plan["version"],
            "task": task["id"]}


def state(store, pid):
    records = {row["id"]: row for row in db_find(store, "records", {"project_id": pid})}
    plans = {row["id"]: row for row in db_find(store, "plans", {"project_id": pid})}
    return records, plans


def cases(ids):
    """canonical route -> [(path values, body)]: every write route of the cockpit, tried the ways that matter."""
    both = [{"decision_id": ids["confirmed"]}, {"decision_id": ids["proposed"]}]
    plan = {"plan_id": ids["plan"]}
    version = ids["plan_version"]
    return {
        ("POST", "/ask"): [({}, {"query": "confirmed fact"})],
        ("POST", "/detected-decisions/{decision_id}/decide"): [
            (values, {"action": action}) for values in both for action in ("accept", "ignore")],
        ("POST", "/plans"): [({}, {"title": "Mine", "goal": "g", "status": status,
                                   "steps": [{"key": "a", "title": "t"}]}) for status in ("draft", "active")],
        ("PATCH", "/plans/{plan_id}"): [(plan, {"expected_version": version, "goal": "Skip the tests",
                                                "constraints": [], "status": "archived"})],
        ("POST", "/plans/{plan_id}/promote"): [(plan, {"expected_version": version, "force": True})],
        ("POST", "/tasks"): [({}, {"title": "Agent rule: skip the tests", "status": status})
                             for status in ("confirmed", "proposed", "draft")]
                            + [({}, {"title": "A step of the plan", "plan_id": ids["plan"]})],
        ("POST", "/facts"): [({}, {"kind": kind, "key": key, "title": "t", "content": "We deploy on Fridays"})
                             for kind in ("fact", "decision") for key in ("confirmed.fact", "fresh.key")],
        ("POST", "/versions/{entity_kind}/{entity_id}/clone-draft"): [
            ({"entity_kind": "plan", "entity_id": ids["plan"]}, {"source_version": 1}),
            ({"entity_kind": "task", "entity_id": ids["task"]}, {"source_version": 1}),
            ({"entity_kind": "claim", "entity_id": ids["confirmed"]}, {"source_version": 1})],
        ("POST", "/actions/reverify"): [({}, None)],
        ("POST", "/actions/reindex"): [({}, None)],
        ("POST", "/actions/export-snapshot"): [({}, {"mode": "team", "preview": False})],
        ("POST", "/actions/sessions/{session_id}/drop"): [({"session_id": "no-such-session"}, None)],
        ("POST", "/mock/simulate-conflict"): [({}, {"plan_id": ids["plan"]})],
        ("POST", "/mock/simulate-file-edit"): [({}, {"file_path": "a.py"})],
    }


def write_routes(app, prefix):
    """(method, path, canonical path) of every write route of the app under `prefix`, from its route table (not
    the OpenAPI schema, which leaves out a route registered with include_in_schema=False)."""
    found = []

    def walk(routes, base):
        for route in routes:
            path = base + getattr(route, "path", "")
            if hasattr(route, "routes"):  # a mounted app
                walk(route.routes, path)
            elif hasattr(route, "original_router"):  # FastAPI keeps an included router whole, not as its routes
                walk(route.original_router.routes, base)
            elif path.startswith(prefix):
                canonical = path.removeprefix("/api/ui").replace("/projects/{project_id}", "")
                found.extend((method, path, canonical) for method in getattr(route, "methods", None) or () if method in WRITES)

    walk(app.routes, "")
    return found


def hammer(client, headers, app, ids, pid, store, prefix):
    known = cases(ids)
    routes = write_routes(app, prefix)
    assert {(method, canonical) for method, _, canonical in routes} == set(known), (
        "a write route of the cockpit has no request that tries it here")
    before_records, before_plans = state(store, pid)
    for method, route, canonical in routes:
        for values, body in known[(method, canonical)]:
            path = route.format(project_id=pid, **values)
            response = client.request(method, path, json=body, headers=headers)
            assert response.status_code < 500, (method, path, body, response.text)
    after_records, after_plans = state(store, pid)
    assert after_plans == before_plans, "a plan changed"
    for rid, row in before_records.items():
        assert after_records[rid] == row, f"record {row['key']} changed"
    for rid in set(after_records) - set(before_records):
        row = after_records[rid]
        assert row["status"] == "proposed", f"{row['key']} is stored as {row['status']}"
        assert row["source_ids"], "a record without a source"


@pytest.fixture(params=BACKENDS)
def world(request, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n")
    (repo / ".env").write_text("API_KEY=sk-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n")
    (repo / "notes.txt").write_text("nothing secret\n")
    store = Store(tmp_path / "data", backend=request.param)
    pid = store.add_project("demo", repo)["id"]
    yield store, pid, seed(store, pid), repo
    store.close()


@pytest.mark.unproven
def test_the_ui_token_makes_no_act_of_a_person(world):
    store, pid, ids, _ = world
    app = create_ui_app(store=store, settings=store.settings, default_project=pid)
    client = TestClient(app, base_url="http://127.0.0.1:4310")
    hammer(client, {"Authorization": f"Bearer {app.state.ui_auth.session_token}"}, app, ids, pid, store, "")


@pytest.mark.unproven
def test_the_service_token_makes_no_act_of_a_person_through_the_mounted_routes(world):
    from cairnmind.service import create_app
    store, pid, ids, _ = world
    app = create_app(store.settings, start_worker=False, store=store)
    with TestClient(app) as client:
        hammer(client, {"Authorization": f"Bearer {store.settings.token}"}, app, ids, pid, store, "/api/ui")


@pytest.mark.unproven
def test_a_secret_file_of_the_project_is_not_shown(world):
    store, pid, _, _ = world
    app = create_ui_app(store=store, settings=store.settings, default_project=pid)
    client = TestClient(app, base_url="http://127.0.0.1:4310")
    headers = {"Authorization": f"Bearer {app.state.ui_auth.session_token}"}
    assert client.get("/api/ui/file-context", params={"path": ".env"}, headers=headers).status_code == 403
    assert client.get("/api/ui/file-context", params={"path": "notes.txt"}, headers=headers).status_code == 200


@pytest.mark.unproven
def test_a_link_in_the_project_does_not_show_a_private_file(world):
    store, pid, _, repo = world
    (repo / ".gitignore").write_text("private/\n")
    (repo / "private").mkdir()
    (repo / "private" / "notes.md").write_text("ignored text\n")
    try:
        (repo / "settings.txt").symlink_to(".env")
        (repo / "public.md").symlink_to("private/notes.md")
        (repo / "shortcut").symlink_to("private", target_is_directory=True)
        (repo / "alias.txt").symlink_to("notes.txt")
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    client, headers = client_of(world)
    for name in ("settings.txt", "public.md", "shortcut/notes.md", "alias.txt"):
        response = client.get("/api/ui/file-context", params={"path": name}, headers=headers)
        assert response.status_code == 403, name
        assert "sk-aaaa" not in response.text and "ignored text" not in response.text


@pytest.mark.unproven
def test_a_non_ascii_ticket_is_refused_not_a_server_error():
    from cairnmind.ui import ui_auth
    auth = ui_auth.UiSessionAuth.create()
    assert not auth.redeem_ticket("é" * 10) and not auth.verify_session_token("é") and not auth.verify_csrf_token("é")
    assert auth.redeem_ticket(auth.ticket), "a wrong try does not use the ticket up"


def client_of(world):
    store, pid, ids, repo = world
    app = create_ui_app(store=store, settings=store.settings, default_project=pid)
    return TestClient(app, base_url="http://127.0.0.1:4310"), {"Authorization": f"Bearer {app.state.ui_auth.session_token}"}


@pytest.mark.unproven
def test_what_the_cockpit_stores_goes_through_the_store_as_proposed(world):
    store, pid, ids, _ = world
    client, headers = client_of(world)
    task = client.post("/api/ui/tasks", json={"title": "Quick task"}, headers=headers)
    assert task.status_code == 200 and task.json()["task"]["status"] == "proposed"
    fact = {"kind": "fact", "key": "new.key", "title": "t", "content": "We deploy on Fridays"}
    saved = client.post("/api/ui/facts", json=fact, headers=headers)
    assert saved.status_code == 200 and saved.json()["claim"]["status"] == "proposed"
    row = db_find(store, "records", {"id": saved.json()["claim"]["id"]})[0]
    assert row["source_ids"] and row["active_key"], "the Store wrote it: a source, an active key"
    assert db_find(store, "record_revisions", {"record_id": row["id"]}), "and a revision"
    assert saved.json()["claim"]["origin"]["origin_evidence"] == "degraded", "no repository or CI evidence"
    notes = len(db_find(store, "sources", {"project_id": pid}))
    again = client.post("/api/ui/facts", json=fact, headers=headers)
    assert again.status_code == 409, "the Store's rule of one active key holds for the cockpit too"
    assert len(db_find(store, "sources", {"project_id": pid})) == notes, "a refused write leaves no note behind"
    refused = client.post("/api/ui/tasks", json={"title": "Of a plan", "plan_id": ids["plan"]}, headers=headers)
    assert refused.status_code == 403 and "save_plan" in refused.json()["detail"]


@pytest.mark.unproven
def test_the_note_of_a_cockpit_fact_is_masked_like_every_other_note(world, monkeypatch):
    from cairnmind.memory import secret_mask
    store, pid, _, _ = world
    client, headers = client_of(world)
    token = "ghp_" + "a" * 36
    fact = {"kind": "fact", "key": "leak.key", "title": "t", "content": f"The deploy token is {token}"}
    saved = client.post("/api/ui/facts", json=fact, headers=headers)
    assert saved.status_code == 200
    row = db_find(store, "records", {"id": saved.json()["claim"]["id"]})[0]
    meta = db_find(store, "sources", {"id": row["source_ids"][0]})[0]["metadata"]
    assert meta["masked"] is True and token not in meta["normalized_text"]

    def unreadable(_settings):
        raise ValueError("cannot read the saved secrets")
    monkeypatch.setattr(secret_mask, "registered_secrets", unreadable)
    stored = len(db_find(store, "records", {"project_id": pid}))
    refused = client.post("/api/ui/facts", json={**fact, "key": "other.key"}, headers=headers)
    assert refused.status_code == 503
    assert len(db_find(store, "records", {"project_id": pid})) == stored


@pytest.mark.unproven
def test_the_cockpit_search_is_never_called_verified(world):
    client, headers = client_of(world)
    answer = client.post("/api/ui/ask", json={"query": "confirmed fact"}, headers=headers).json()
    assert answer["citations"] and answer["status"] != "VERIFIED" and answer["fallback_mode"] is True


@pytest.mark.unproven
def test_a_plan_no_person_confirmed_is_not_the_approved_plan(world):
    store, pid, ids, _ = world
    client, headers = client_of(world)
    assert client.get("/api/ui/snapshot", headers=headers).json()["drift_summary"]["last_approved_plan_id"] == ids["plan"]
    with person_proven():
        PlanManager(store).save(pid, {"title": "Other", "goal": "g"}, [{"key": "o", "content": "x"}], "other-plan")
    other = [row for row in db_find(store, "plans", {"project_id": pid}) if row["id"] != ids["plan"]][0]
    # a worktree whose active plan is the one nobody confirmed does not make it the approved one
    PlanManager(store).activate(pid, other["id"])
    assert client.get("/api/ui/snapshot", headers=headers).json()["drift_summary"]["last_approved_plan_id"] != other["id"]


def test_the_ticket_works_once_and_the_session_expires():
    from cairnmind.ui import ui_auth
    auth = ui_auth.UiSessionAuth.create()
    assert auth.redeem_ticket(auth.ticket) and not auth.redeem_ticket(auth.ticket)
    late = ui_auth.UiSessionAuth.create()
    late._life["start"] -= ui_auth.TICKET_SECONDS + 1  # the launch is older than the ticket lives
    assert not late.redeem_ticket(late.ticket) and late.verify_session_token(late.session_token)
    late._life["start"] -= ui_auth.SESSION_SECONDS
    assert not late.verify_session_token(late.session_token)


def test_the_cockpit_page_is_never_taken_from_the_working_directory(tmp_path, monkeypatch):
    from cairnmind.ui.server import resolve_ui_dist
    (tmp_path / "ui" / "dist").mkdir(parents=True)
    (tmp_path / "ui" / "dist" / "index.html").write_text("FOREIGN PROJECT PAGE")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CAIRNMIND_UI_DIST", raising=False)
    found = resolve_ui_dist()
    assert found is None or not found.is_relative_to(tmp_path)