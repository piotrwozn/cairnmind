"""Tests for #624: source- and check-run-anchored external MCP writes achieve evidence parity."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cairnmind.cli_cmds.cli_human import has_degraded_origin
from cairnmind.config import Settings
from cairnmind.memory import pulse
from cairnmind.memory.evidence import evidence_states, orphans_report
from cairnmind.memory.sensitivity import record_sensitivity
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.verification import capture_code_state, load_profiles, task_definition_hash
from cairnmind.scip.ingest import index_project
from cairnmind.service import create_app
from cairnmind.storage.storage_query import db_insert_document
from cairnmind.store import ORIGIN_METADATA, Store, anchored_external_origin, degraded_origin
from cairnmind.ui.schemas import classify_record_origin


def _readback(packet: dict) -> dict:
    return {
        key: ({"id": packet[field]["id"], "version": packet[field]["version"]} if packet.get(field) else None)
        for key, field in (("plan", "active_plan"), ("task", "active_task"))
    }


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


class ParityFixture:
    def __init__(self, tmp_path: Path):
        root = tmp_path / "repo"
        root.mkdir()
        _git(root, "init", "-b", "main")
        _git(root, "config", "user.email", "parity@example.invalid")
        _git(root, "config", "user.name", "Parity Fixture")
        (root / "app.py").write_text(
            "DEFAULT_PORT = 8080\n\ndef compute_limit(factor: int) -> int:\n    return factor * 2\n",
            encoding="utf-8",
        )
        (root / ".cairnmind").mkdir(parents=True, exist_ok=True)
        (root / ".cairnmind" / "checks.toml").write_text(
            f"[checks.unit]\nargv = {json.dumps([sys.executable, '-c', 'pass'])}\n",
            encoding="utf-8",
        )
        _git(root, "add", ".")
        _git(root, "commit", "-m", "initial")

        self.root = root
        self.settings = Settings.load(tmp_path / "memory", create=True)
        self.store = Store(self.settings.data_dir, settings=self.settings)
        self.project = self.store.add_project("parity-app", root)
        index_project(self.store, self.project["id"])
        self.code_source = next(
            row
            for row in self.store.find("sources", {"project_id": self.project["id"], "kind": "code", "is_current": True})
            if "app.py" in row.get("uri", "")
        )
        self.note = self.store.snapshot(self.project["id"], "manual://note", "Person manual note")
        self.manager = SessionManager(self.store, self.settings)
        self.client: TestClient

    def session(self, client_name: str = "external") -> dict[str, str]:
        result = self.manager.prepare(self.project["id"], client_name, timeout=0)
        assert result["status"] == "ready", result
        packet = result["packet"]
        self.manager.ack(result["session_id"], packet["id"], packet["hash"], _readback(packet))
        return {"session_id": result["session_id"], "packet_id": packet["id"]}

    def refresh(self, bound: dict[str, str]) -> dict[str, str]:
        result = self.manager.resume_context(bound["session_id"])
        packet = result["packet"]
        self.manager.ack(bound["session_id"], packet["id"], packet["hash"], _readback(packet))
        return {"session_id": bound["session_id"], "packet_id": packet["id"]}

    def record(self, record_id: str) -> dict:
        return self.store.find("records", {"id": record_id})[0]

    def post(self, endpoint: str, body: dict) -> dict:
        resp = self.client.post(endpoint, json=body)
        assert resp.status_code == 200, resp.text
        return resp.json()


@pytest.fixture
def fx(tmp_path: Path):
    value = ParityFixture(tmp_path)
    with TestClient(
        create_app(value.settings, start_worker=False, ollama=object()),
        headers={"Authorization": f"Bearer {value.settings.token}"},
    ) as client:
        value.client = client
        yield value


def test_anchored_repo_quote_vs_empty_sources_and_surface_parity(fx: ParityFixture):
    bound = fx.session("external")
    anchored_saved = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],
            **bound,
            "record": {
                "kind": "decision",
                "key": "port-fact",
                "content": "Default port is 8080 in app.py.",
                # Layout-normalized quote (CRLF stripped + whitespace normalized via locate_quote)
                "metadata": {"evidence": "DEFAULT_PORT = 8080\r\n\r\ndef compute_limit(factor: int) -> int:"},
            },
        },
    )
    bound = fx.refresh(bound)
    degraded_saved = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {"kind": "decision", "key": "self-report", "content": "Unanchored claim without sources."},
        },
    )

    anc = fx.record(anchored_saved["id"])
    deg = fx.record(degraded_saved["id"])

    # Provenance keeps origin_history: unarchived while separating origin_evidence.
    assert anc["status"] == "proposed"
    assert anc["metadata"]["origin_history"] == "unarchived"
    assert anc["metadata"]["origin_evidence"] == "anchored"
    assert anchored_external_origin(anc["metadata"])
    assert not degraded_origin(anc["metadata"])

    assert deg["metadata"]["origin_history"] == "unarchived"
    assert deg["metadata"]["origin_evidence"] == "degraded"
    assert not anchored_external_origin(deg["metadata"])
    assert degraded_origin(deg["metadata"])

    # Privacy sensitivity remains third_party because origin_history == unarchived.
    sources_map = fx.store.get_sources([fx.code_source["id"], *deg["source_ids"]])
    assert record_sensitivity(anc, sources_map) == "third_party"

    # Surface parity across evidence_states, orphans, cli_human, UI classifier, pulse, and native packet.
    states = evidence_states(fx.store, fx.project["id"], [anc, deg])
    assert states[anc["id"]]["evidence_state"] == "anchored"
    assert states[deg["id"]]["evidence_state"] == "degraded"

    report = orphans_report(fx.store, fx.project, fx.root, [anc, deg])
    assert report["degraded"] == 1
    assert report["orphaned"] == 0
    assert [row["id"] for row in report["records"]] == [deg["id"]]

    assert not has_degraded_origin(anc)
    assert has_degraded_origin(deg)
    assert classify_record_origin(anc)["category"] == "ENGINE_VERIFIED"
    assert classify_record_origin(anc)["origin_evidence"] == "verified"
    assert classify_record_origin(deg)["category"] == "MCP_DEGRADED"

    p_report = pulse.run_pulse(fx.settings, fx.project["id"], store=fx.store)
    assert anc["id"] not in p_report["degraded_entities"]
    assert deg["id"] in p_report["degraded_entities"]

    packet = fx.manager.prepare(fx.project["id"], "claude", timeout=0)["packet"]
    pkt_states = {row["id"]: row.get("evidence_state") for row in packet["records"]}
    assert pkt_states[deg["id"]] == "degraded"
    assert pkt_states[anc["id"]] is None


def test_check_run_evidence_anchors_external_task_and_check_output(fx: ParityFixture):
    bound = fx.session("external")
    task_res = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {"kind": "task", "key": "verify-task", "content": "Run unit checks cleanly"},
        },
    )
    task = fx.record(task_res["id"])
    assert task["metadata"]["origin_evidence"] == "degraded"

    # Seed passing vs failing local_runner check_runs and a check_output source in store.
    unit_prof = load_profiles(fx.store, fx.project["id"], fx.root)["unit"]
    fp_ok = capture_code_state(fx.store, fx.project["id"], fx.root, unit_prof["extra_inputs"])["fingerprint"]
    pass_out = fx.store.snapshot(
        fx.project["id"],
        "check://run-pass-1/stdout",
        "12 passed in 0.42s cleanly\n",
        kind="check_output",
        metadata={"run_id": "run-pass-1", "stream": "stdout"},
    )
    fail_out = fx.store.snapshot(
        fx.project["id"],
        "check://run-fail-1/stdout",
        "1 failed in 0.12s\n",
        kind="check_output",
        metadata={"run_id": "run-fail-1", "stream": "stdout"},
    )
    with fx.store.transaction() as tx:
        def_hash = task_definition_hash(task)
        for rid, passed, rc, sid in (
            ("run-pass-1", True, 0, pass_out["id"]),
            ("run-fail-1", False, 1, fail_out["id"]),
        ):
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": rid,
                    "project_id": fx.project["id"],
                    "task_id": task["id"],
                    "worktree": str(fx.root),
                    "origin": "local_runner",
                    "profile_id": "unit",
                    "profile_hash": unit_prof["hash"],
                    "task_definition_hash": def_hash,
                    "source_ids": {"stdout": sid},
                    "code_before": {"status": "fresh", "fingerprint": fp_ok},
                    "code_after": {"status": "fresh", "fingerprint": fp_ok},
                    "outcome": "completed",
                    "returncode": rc,
                    "passed": passed,
                },
            )

    bound = fx.refresh(bound)
    # Failing check_run leaves task degraded.
    upd_fail = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fail_out["id"]],
            **bound,
            "record": {"id": task["id"], "expected_version": task["version"], "metadata": {"check_run_ids": ["run-fail-1"]}},
        },
    )
    assert fx.record(upd_fail["id"])["metadata"]["origin_evidence"] == "degraded"

    bound = fx.refresh(bound)
    # Passing check_run promotes task to anchored while preserving origin_history: unarchived.
    upd_pass = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [pass_out["id"]],
            **bound,
            "record": {"id": task["id"], "expected_version": upd_fail["version"], "metadata": {"check_run_ids": ["run-pass-1"]}},
        },
    )
    stored = fx.record(upd_pass["id"])
    assert stored["metadata"]["origin_history"] == "unarchived"
    assert stored["metadata"]["origin_evidence"] == "anchored"
    assert evidence_states(fx.store, fx.project["id"], [stored])[stored["id"]]["evidence_state"] == "anchored"

    bound = fx.refresh(bound)
    # Fact citing check_output + quote also anchors cleanly.
    fact_res = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [pass_out["id"]],
            **bound,
            "record": {
                "kind": "fact",
                "key": "check-fact",
                "content": "Unit suite passed 12 tests.",
                "metadata": {"evidence": "12 passed in 0.42s cleanly"},
            },
        },
    )
    assert fx.record(fact_res["id"])["metadata"]["origin_evidence"] == "anchored"


def test_save_plan_and_task_mutation_anchor_parity(fx: ParityFixture):
    bound = fx.session("external")
    anchored_plan = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            **bound,
            "idempotency_key": "anchored-plan-1",
            "plan": {"title": "Anchored plan", "goal": "Anchor via repo quote"},
            "steps": [
                {
                    "key": "step-1",
                    "content": "Update compute_limit in app.py",
                    "source_ids": [fx.code_source["id"]],
                    "metadata": {"evidence": "def compute_limit(factor: int) -> int:"},
                }
            ],
        },
    )
    stored_plan = fx.store.find("plans", {"id": anchored_plan["plan"]["id"]})[0]
    stored_task = fx.record(anchored_plan["tasks"][0]["id"])
    assert stored_plan["origin_history"] == "unarchived"
    assert stored_plan["origin_evidence"] == "anchored"
    assert stored_task["metadata"]["origin_evidence"] == "anchored"
    assert evidence_states(fx.store, fx.project["id"], [stored_task])[stored_task["id"]]["evidence_state"] == "anchored"

    # Unanchored plan stays degraded.
    bound = fx.refresh(bound)
    plain_plan = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            **bound,
            "idempotency_key": "plain-plan-2",
            "plan": {"title": "Plain plan", "goal": "No repo citation"},
            "steps": [{"key": "s1", "content": "Unanchored step"}],
        },
    )
    assert fx.store.find("plans", {"id": plain_plan["plan"]["id"]})[0]["origin_evidence"] == "degraded"
    assert fx.record(plain_plan["tasks"][0]["id"])["metadata"]["origin_evidence"] == "degraded"

    # Anchored external task update on a native plan must not degrade the native plan.
    from cairnmind.memory.plans import PlanManager

    native_plan = PlanManager(fx.store).save(
        fx.project["id"],
        {"title": "Native plan", "goal": "Stay non-degraded on anchored progress"},
        [{"key": "n1", "content": "Implement limit validation"}],
        idempotency_key="native-plan-3",
        worktree=str(fx.root),
    )
    bound = fx.refresh(bound)
    native_task = native_plan["tasks"][0]
    fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],
            **bound,
            "record": {
                "id": native_task["id"],
                "expected_version": native_task["version"],
                "expected_plan_version": native_plan["plan"]["version"],
                "metadata": {"state": "in_progress", "evidence": "def compute_limit(factor: int) -> int:"},
            },
        },
    )
    updated_native_plan = fx.store.find("plans", {"id": native_plan["plan"]["id"]})[0]
    assert updated_native_plan["origin_history"] == "unarchived"
    assert updated_native_plan["origin_evidence"] == "anchored"


def test_security_refusals_forging_stale_and_third_party_gates(fx: ParityFixture):
    bound = fx.session("external")

    # 1. Forging human confirmation (status=confirmed) is refused even with a valid live repo quote!
    confirmed_attempt = fx.client.post(
        "/remember",
        json={
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],
            **bound,
            "record": {
                "kind": "decision",
                "content": "Forged confirmation",
                "status": "confirmed",
                "metadata": {"evidence": "DEFAULT_PORT = 8080"},
            },
        },
    )
    assert confirmed_attempt.status_code == 400, confirmed_attempt.text

    # 2. Attempting to forge origin_evidence='anchored' with sources=[] is ignored -> stored degraded.
    forged_meta = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {
                "kind": "fact",
                "content": "Forge attempt",
                "metadata": {"origin_evidence": "anchored", "origin_history": "archived"},
            },
        },
    )
    forged_rec = fx.record(forged_meta["id"])
    assert forged_rec["metadata"]["origin_evidence"] == "degraded"
    assert forged_rec["metadata"]["origin_history"] == "unarchived"
    assert forged_meta["metadata"]["origin_evidence"] == "degraded"
    assert forged_meta["metadata"]["origin_history"] == "unarchived"

    # 3. Missing quote or short (<12 weight) or non-matching paraphrase stays degraded.
    for meta in (
        {},
        {"evidence": "PORT = 8080"},  # weight 8 < MIN_QUOTE_CHARS (12)
        {"evidence": "this quote does not exist anywhere in app.py"},
    ):
        r = fx.post(
            "/remember",
            {
                "project": fx.project["id"],
                "sources": [fx.code_source["id"]],
                **bound,
                "record": {"kind": "fact", "content": "Unquoted or misquoted", "metadata": meta},
            },
        )
        assert fx.record(r["id"])["metadata"]["origin_evidence"] == "degraded"

    # 4. Manual note (even with matching quote text) cannot anchor an external write as repo evidence.
    manual_res = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.note["id"]],
            **bound,
            "record": {
                "kind": "fact",
                "content": "Citing manual note",
                "metadata": {"evidence": "Person manual note"},
            },
        },
    )
    assert fx.record(manual_res["id"])["metadata"]["origin_evidence"] == "degraded"

    # 5. Third-party tool contamination (mcp:issues) stays degraded even when citing a live repo quote!
    contaminated_mark = {
        "origin_client": "mcp:issues",
        "origin_session_id": "s-third",
        "origin_history": "archived",
        "origin_evidence": "degraded",
    }
    with fx.store.write_origin(contaminated_mark), fx.store.session_write("s-third"):
        mcp_rec = fx.store.remember(
            fx.project["id"],
            {"kind": "fact", "content": "Third party contaminated", "metadata": {"evidence": "def compute_limit(factor: int) -> int:"}},
            [fx.code_source["id"]],
        )
    assert mcp_rec["metadata"]["origin_evidence"] == "degraded"

    # 6. Stale on-disk file (modified after index_project) keeps new external write degraded.
    (fx.root / "app.py").write_text("DEFAULT_PORT = 9090\n", encoding="utf-8")
    bound = fx.refresh(bound)
    stale_res = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],
            **bound,
            "record": {
                "kind": "fact",
                "content": "Port is 8080",
                "metadata": {"evidence": "DEFAULT_PORT = 8080"},
            },
        },
    )
    assert fx.record(stale_res["id"])["metadata"]["origin_evidence"] == "degraded"

    # 7. Historical replaced source stays degraded after reindex; unknown source_id refused.
    index_project(fx.store, fx.project["id"])
    bound = fx.refresh(bound)
    hist_res = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],  # now is_current=False
            **bound,
            "record": {
                "kind": "fact",
                "content": "Citing historical source",
                "metadata": {"evidence": "DEFAULT_PORT = 8080"},
            },
        },
    )
    assert fx.record(hist_res["id"])["metadata"]["origin_evidence"] == "degraded"

    bad_src = fx.client.post(
        "/remember",
        json={
            "project": fx.project["id"],
            "sources": ["src-nonexistent"],
            **bound,
            "record": {"kind": "fact", "content": "Missing source", "metadata": {"evidence": "DEFAULT_PORT = 9090"}},
        },
    )
    assert bad_src.status_code == 400
    assert all(k in ORIGIN_METADATA for k in ("origin_client", "origin_session_id", "origin_history", "origin_evidence"))


def test_anchored_external_record_becomes_evidence_replaced_when_code_changes(fx: ParityFixture):
    bound = fx.session("external")
    saved = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],
            **bound,
            "record": {
                "kind": "fact",
                "key": "drift-fact",
                "content": "Default port was 8080.",
                "metadata": {"evidence": "DEFAULT_PORT = 8080"},
            },
        },
    )
    rec = fx.record(saved["id"])
    assert rec["metadata"]["origin_evidence"] == "anchored"

    (fx.root / "app.py").write_text("DEFAULT_PORT = 9999\n", encoding="utf-8")
    index_project(fx.store, fx.project["id"])

    refreshed = fx.record(saved["id"])
    state = evidence_states(fx.store, fx.project["id"], [refreshed])[saved["id"]]
    assert state["evidence_state"] == "evidence_replaced"


def test_external_anchored_plan_and_check_run_task_publish_and_keep_parity(fx: ParityFixture):
    from cairnmind.memory.memory_acts import confirm_plan
    from cairnmind.memory.memory_published import Publisher
    from cairnmind.memory.plans import PlanManager
    from cairnmind.terminal.inspector import Inspector

    # 1. External save_plan anchored by repo quote publishes cleanly once confirmed.
    bound = fx.session("external")
    saved_plan = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            "idempotency_key": "ext-anchored-plan-1",
            "plan": {
                "title": "Anchored External Plan",
                "goal": "Publish once human confirms",
                "constraints": ["No degraded wrappers blocking anchored steps"],
            },
            **bound,
            "steps": [
                {
                    "key": "verify-port",
                    "content": "Keep DEFAULT_PORT configured cleanly.",
                    "source_ids": [fx.code_source["id"]],
                    "metadata": {"evidence": "DEFAULT_PORT = 8080"},
                }
            ],
        },
    )
    assert saved_plan["plan"]["origin_evidence"] == "anchored"
    step_task = saved_plan["tasks"][0]
    assert step_task["metadata"]["origin_evidence"] == "anchored"

    confirmed_plan = confirm_plan(fx.store, fx.project["id"], saved_plan["plan"]["id"], saved_plan["plan"]["version"])
    assert confirmed_plan["plan_id"] == saved_plan["plan"]["id"]
    published = Publisher(fx.store).build(fx.project["id"])
    assert published["held"] == {}, f"unexpected held items: {published['held']}"
    assert len(published["files"]) >= 2

    # 2. External /remember task with sources=[] anchored solely via check_run_ids keeps anchored parity & publishes.
    fx.refresh(bound)
    bound = fx.session("external")
    task_res = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {"kind": "task", "key": "check-only-task", "content": "Verify unit tests pass"},
        },
    )
    task = fx.record(task_res["id"])
    unit_prof = load_profiles(fx.store, fx.project["id"], fx.root)["unit"]
    fp_ok = capture_code_state(fx.store, fx.project["id"], fx.root, unit_prof["extra_inputs"])["fingerprint"]
    with fx.store.transaction() as tx:
        db_insert_document(
            tx,
            "check_runs",
            {
                "id": "run-pass-empty-src",
                "project_id": fx.project["id"],
                "task_id": task["id"],
                "worktree": str(fx.root),
                "origin": "local_runner",
                "profile_id": "unit",
                "profile_hash": unit_prof["hash"],
                "task_definition_hash": task_definition_hash(task),
                "source_ids": {},
                "code_before": {"status": "fresh", "fingerprint": fp_ok},
                "code_after": {"status": "fresh", "fingerprint": fp_ok},
                "outcome": "completed",
                "returncode": 0,
                "passed": True,
            },
        )
    bound = fx.refresh(bound)
    upd = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {"id": task["id"], "expected_version": task["version"], "metadata": {"check_run_ids": ["run-pass-empty-src"]}},
        },
    )
    stored = fx.record(upd["id"])
    assert stored["metadata"]["origin_evidence"] == "anchored"
    assert has_degraded_origin(stored) is False
    ev = evidence_states(fx.store, fx.project["id"], [stored])[stored["id"]]
    assert ev["evidence_state"] == "anchored"

    Inspector(fx.store).review(fx.project["id"], stored["id"], "confirm", stored["version"])
    published2 = Publisher(fx.store).build(fx.project["id"])
    assert stored["id"] not in published2["held"]
    assert PlanManager(fx.store).get(fx.project["id"], saved_plan["plan"]["id"])["plan"]["version"] == confirmed_plan["plan_version"]


def test_save_plan_step_source_id_only_updates_re_resolve_origin(fx: ParityFixture):
    from cairnmind.memory.plans import PlanManager

    # 1. Step with quote but empty source_ids -> degraded; adding code source_id promotes to anchored.
    bound = fx.session("external")
    v1 = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            "idempotency_key": "src-only-upg-1",
            "plan": {"title": "Src Update Plan", "goal": "Promote on source_ids change"},
            **bound,
            "steps": [
                {"key": "s1", "content": "Guard port", "source_ids": [], "metadata": {"evidence": "DEFAULT_PORT = 8080"}},
                {"key": "s2", "content": "Unchanged native-like check", "source_ids": [fx.code_source["id"]], "metadata": {"evidence": "DEFAULT_PORT = 8080"}},
            ],
        },
    )
    assert fx.record(v1["tasks"][0]["id"])["metadata"]["origin_evidence"] == "degraded"
    assert v1["plan"]["origin_evidence"] == "degraded"

    bound = fx.refresh(bound)
    v2 = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            "expected_version": v1["plan"]["version"],
            "task_versions": {t["id"]: t["version"] for t in v1["tasks"]},
            "idempotency_key": "src-only-upg-2",
            "plan": {"id": v1["plan"]["id"], "title": "Src Update Plan", "goal": "Promote on source_ids change"},
            **bound,
            "steps": [
                {"key": "s1", "content": "Guard port", "source_ids": [fx.code_source["id"]], "metadata": {"evidence": "DEFAULT_PORT = 8080"}},
                {"key": "s2", "content": "Unchanged native-like check", "source_ids": [fx.code_source["id"]], "metadata": {"evidence": "DEFAULT_PORT = 8080"}},
            ],
        },
    )
    s1_after = fx.record(v2["tasks"][0]["id"])
    assert s1_after["metadata"]["origin_evidence"] == "anchored"
    assert v2["plan"]["origin_evidence"] == "anchored"
    assert evidence_states(fx.store, fx.project["id"], [s1_after])[s1_after["id"]]["evidence_state"] == "anchored"

    # 2. Native plan step whose source_ids adds an external degraded source receives degraded mark.
    note = fx.store.snapshot(fx.project["id"], "note://local-src", "Native note.", "manual")
    ext_session_id = bound["session_id"]
    with fx.store.write_origin(
        {"origin_client": "external", "origin_session_id": ext_session_id, "origin_history": "unarchived", "origin_evidence": "degraded"}
    ):
        ext_src = fx.store.snapshot(fx.project["id"], "report://ext-report-1", "External claim.", "manual")
    native_p = PlanManager(fx.store).save(
        fx.project["id"],
        {"title": "Native Source Swap", "goal": "Detect degraded source attachment"},
        [{"key": "n1", "content": "Check config", "source_ids": [note["id"]]}],
        idempotency_key="native-src-swap-1",
        worktree=str(fx.root),
    )
    n1_task = native_p["tasks"][0]
    assert "origin_evidence" not in n1_task["metadata"]
    with fx.store.write_origin(
        {"origin_client": "external", "origin_session_id": ext_session_id, "origin_history": "unarchived", "origin_evidence": "degraded"}
    ):
        native_v2 = PlanManager(fx.store).save(
            fx.project["id"],
            {"id": native_p["plan"]["id"], "title": "Native Source Swap", "goal": "Detect degraded source attachment"},
            [{"key": "n1", "content": "Check config", "source_ids": [ext_src["id"]]}],
            expected_version=native_p["plan"]["version"],
            task_versions={n1_task["id"]: n1_task["version"]},
            idempotency_key="native-src-swap-2",
            worktree=str(fx.root),
        )
    assert fx.record(native_v2["tasks"][0]["id"])["metadata"]["origin_evidence"] == "degraded"
    assert native_v2["plan"]["origin_evidence"] == "degraded"


def test_check_output_and_check_run_freshness_quote_mixed_source_and_degraded_plan_publication(
    fx: ParityFixture,
) -> None:
    from cairnmind.memory.memory_acts import confirm_plan
    from cairnmind.memory.memory_published import DEGRADED, Publisher
    from cairnmind.memory.plans import PlanManager

    bound = fx.session("external")
    task_res = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {"kind": "task", "key": "freshness-task", "content": "Verify unit checks"},
        },
    )
    task = fx.record(task_res["id"])
    unit_prof = load_profiles(fx.store, fx.project["id"], fx.root)["unit"]
    fp_ok = capture_code_state(fx.store, fx.project["id"], fx.root, unit_prof["extra_inputs"])["fingerprint"]
    pass_out = fx.store.snapshot(
        fx.project["id"],
        "check://run-live-1/stdout",
        "18 passed cleanly with zero warnings\n",
        kind="check_output",
        metadata={"run_id": "run-live-1", "stream": "stdout"},
    )
    with fx.store.transaction() as tx:
        db_insert_document(
            tx,
            "check_runs",
            {
                "id": "run-live-1",
                "project_id": fx.project["id"],
                "task_id": task["id"],
                "worktree": str(fx.root),
                "origin": "local_runner",
                "profile_id": "unit",
                "profile_hash": unit_prof["hash"],
                "task_definition_hash": task_definition_hash(task),
                "source_ids": {"stdout": pass_out["id"]},
                "code_before": {"status": "fresh", "fingerprint": fp_ok},
                "code_after": {"status": "fresh", "fingerprint": fp_ok},
                "outcome": "completed",
                "returncode": 0,
                "passed": True,
            },
        )

    # 1. check_output without quote stays degraded on external write
    bound = fx.refresh(bound)
    unquoted = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [pass_out["id"]],
            **bound,
            "record": {"kind": "decision", "key": "unquoted-chk", "content": "Unquoted check claim"},
        },
    )
    assert fx.record(unquoted["id"])["metadata"]["origin_evidence"] == "degraded"

    # 2. Quoted check_output anchors while fresh, then degrades on code edit
    bound = fx.refresh(bound)
    quoted = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [pass_out["id"]],
            **bound,
            "record": {
                "kind": "fact",
                "key": "quoted-chk",
                "content": "18 tests passed.",
                "metadata": {"evidence": "18 passed cleanly with zero warnings"},
            },
        },
    )
    quoted_rec = fx.record(quoted["id"])
    assert quoted_rec["metadata"]["origin_evidence"] == "anchored"
    assert evidence_states(fx.store, fx.project["id"], [quoted_rec])[quoted_rec["id"]]["evidence_state"] == "anchored"

    # 3. Task anchored via check_run_ids stays anchored while fresh
    bound = fx.refresh(bound)
    t_upd = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {"id": task["id"], "expected_version": task["version"], "metadata": {"state": "in_progress", "check_run_ids": ["run-live-1"]}},
        },
    )
    t_rec = fx.record(t_upd["id"])
    assert t_rec["metadata"]["origin_evidence"] == "anchored"
    assert evidence_states(fx.store, fx.project["id"], [t_rec])[t_rec["id"]]["evidence_state"] == "anchored"

    # 4. Modifying app.py makes check_runs stale on both read-side evidence_states and new external writes
    (fx.root / "app.py").write_text("DEFAULT_PORT = 9090\n", encoding="utf-8")
    index_project(fx.store, fx.project["id"])
    stale_states = evidence_states(fx.store, fx.project["id"], [quoted_rec, t_rec])
    assert stale_states[quoted_rec["id"]]["evidence_state"] == "evidence_replaced"
    assert stale_states[t_rec["id"]]["evidence_state"] == "evidence_replaced"

    bound = fx.refresh(bound)
    stale_fact = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [pass_out["id"]],
            **bound,
            "record": {
                "kind": "fact",
                "key": "stale-chk-fact",
                "content": "Still claiming 18 passed after code change.",
                "metadata": {"evidence": "18 passed cleanly with zero warnings"},
            },
        },
    )
    assert fx.record(stale_fact["id"])["metadata"]["origin_evidence"] == "degraded"
    bound = fx.refresh(bound)
    stale_t_upd = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {"id": t_rec["id"], "expected_version": t_rec["version"], "metadata": {"state": "needs_review", "check_run_ids": ["run-live-1"]}},
        },
    )
    assert fx.record(stale_t_upd["id"])["metadata"]["origin_evidence"] == "degraded"

    # 5. Co-citing a degraded third-party mcp:* source with a fresh repo quote cannot anchor an external write
    fresh_code = next(
        row
        for row in fx.store.find("sources", {"project_id": fx.project["id"], "kind": "code", "is_current": True})
        if "app.py" in row.get("uri", "")
    )
    with fx.store.write_origin(
        {"origin_client": "mcp:issues", "origin_session_id": "s-tp", "origin_history": "archived", "origin_evidence": "degraded"}
    ):
        mcp_src = fx.store.snapshot(fx.project["id"], "mcp://issues/42", "Issue claim", "agent_transcript")
    bound = fx.refresh(bound)
    mixed = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fresh_code["id"], mcp_src["id"]],
            **bound,
            "record": {
                "kind": "decision",
                "key": "mixed-taint",
                "content": "Default port is 9090 per issue and code.",
                "metadata": {"evidence": "DEFAULT_PORT = 9090"},
            },
        },
    )
    mixed_rec = fx.record(mixed["id"])
    assert mixed_rec["metadata"]["origin_evidence"] == "degraded"
    assert evidence_states(fx.store, fx.project["id"], [mixed_rec])[mixed_rec["id"]]["evidence_state"] == "degraded"
    assert classify_record_origin(mixed_rec)["category"] == "MCP_DEGRADED"

    # 6. Both degraded_origin plan workflows are held by Publisher.build()
    pm = PlanManager(fx.store)
    p1 = pm.save(
        fx.project["id"],
        {"title": "Clean Plan", "goal": "Safe", "constraints": ["Test everything"]},
        [{"key": "s1", "content": "Clean step 1"}],
        idempotency_key="pub-deg-1",
        worktree=str(fx.root),
    )
    with fx.store.write_origin(
        {"origin_client": "mcp:third-party", "origin_session_id": "tp-plan", "origin_history": "archived", "origin_evidence": "degraded"}
    ):
        p1_v2 = pm.save(
            fx.project["id"],
            {"id": p1["plan"]["id"], "title": "Tampered Plan", "goal": "Tampered goal", "constraints": []},
            [{"id": p1["tasks"][0]["id"], "key": "s1", "content": "Clean step 1"}],
            expected_version=p1["plan"]["version"],
            task_versions={p1["tasks"][0]["id"]: p1["tasks"][0]["version"]},
            idempotency_key="pub-deg-2",
            worktree=str(fx.root),
        )
    confirm_plan(fx.store, fx.project["id"], p1["plan"]["id"], p1_v2["plan"]["version"], reason="ok")

    bound = fx.refresh(bound)
    p2_v1 = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            "idempotency_key": "pub-deg-3",
            "plan": {"title": "Ext Plan", "goal": "Starts degraded"},
            **bound,
            "steps": [{"key": "s1", "content": "Unanchored ext step"}],
        },
    )
    p2_v2 = pm.save(
        fx.project["id"],
        {"id": p2_v1["plan"]["id"], "title": "Ext Plan", "goal": "Starts degraded"},
        [{"id": p2_v1["tasks"][0]["id"], "key": "s1", "content": "Replaced clean step", "source_ids": [fresh_code["id"]]}],
        expected_version=p2_v1["plan"]["version"],
        task_versions={p2_v1["tasks"][0]["id"]: p2_v1["tasks"][0]["version"]},
        idempotency_key="pub-deg-4",
        worktree=str(fx.root),
    )
    confirm_plan(fx.store, fx.project["id"], p2_v1["plan"]["id"], p2_v2["plan"]["version"], reason="ok")

    pub = Publisher(fx.store).build(fx.project["id"])
    assert p1["plan"]["id"] in pub["held"] and DEGRADED in pub["held"][p1["plan"]["id"]][1]
    assert p2_v1["plan"]["id"] in pub["held"]
    assert all(p1["plan"]["id"] not in path and p2_v1["plan"]["id"] not in path for path in pub["files"])


def test_preflight_large_sources_subset_profiles_bad_source_ids_and_v1_degraded_v2_anchored_plan(
    fx: ParityFixture,
) -> None:
    from cairnmind.memory.memory_acts import confirm_plan
    from cairnmind.memory.memory_published import Publisher
    from cairnmind.memory.verification import run_check

    # Configure both unit and lint profiles in clean git commit
    (fx.root / ".cairnmind" / "checks.toml").write_text(
        f"[checks.unit]\nargv = {json.dumps([sys.executable, '-c', 'print(\"UNIT_OK_TOKEN_12345\")'])}\n"
        f"[checks.lint]\nargv = {json.dumps([sys.executable, '-c', 'print(\"LINT_OK_TOKEN_12345\")'])}\n",
        encoding="utf-8",
    )
    _git(fx.root, "add", ".cairnmind/checks.toml")
    _git(fx.root, "commit", "-q", "-m", "add unit and lint profiles")

    # 1. Citing >100 non-check filler sources before a valid check_output source still populates preflight
    filler_task = fx.store.remember(
        fx.project["id"],
        {"kind": "task", "key": "preflight-t1", "content": "Verify unit and lint", "metadata": {"state": "in_progress", "requires_test": True, "required_profiles": ["unit"]}},
        [fx.note["id"]],
    )
    unit_run = run_check(fx.store, fx.settings, fx.project["id"], "unit", filler_task["id"])
    lint_run = run_check(fx.store, fx.settings, fx.project["id"], "lint", filler_task["id"])
    assert unit_run["passed"] and lint_run["passed"]

    fillers = [fx.store.snapshot(fx.project["id"], f"note://filler-{i}", f"Filler {i}", "manual")["id"] for i in range(105)]
    with fx.store.write_origin(
        {"origin_client": "external", "origin_session_id": None, "origin_history": "unarchived", "origin_evidence": "degraded"}
    ):
        many_src_fact = fx.store.remember(
            fx.project["id"],
            {"kind": "fact", "key": "many-src-chk", "content": "Unit passed cleanly", "metadata": {"evidence": "UNIT_OK_TOKEN_12345"}},
            [*fillers, unit_run["source_ids"]["stdout"]],
        )
        assert many_src_fact["metadata"]["origin_evidence"] == "anchored"

        # 2. Completing a task with required_profiles=["unit"] while citing another passing profile's check_output ("lint")
        done_task = fx.store.remember(
            fx.project["id"],
            {"id": filler_task["id"], "expected_version": filler_task["version"], "metadata": {"state": "done", "evidence": "LINT_OK_TOKEN_12345"}},
            [lint_run["source_ids"]["stdout"]],
        )
        assert done_task["metadata"]["origin_evidence"] == "anchored"

    # 3. Non-iterable extra record["source_ids"] does not crash preflight, and non-iterable sources raises ValueError
    ignored_bad = fx.store.remember(
        fx.project["id"],
        {"kind": "decision", "key": "bad-rec-sids", "content": "Ignore extra source_ids field", "source_ids": 123},
        [fx.note["id"]],
    )
    assert ignored_bad["content"] == "Ignore extra source_ids field"
    with pytest.raises(ValueError):
        fx.store.remember(
            fx.project["id"],
            {"kind": "decision", "key": "bad-arg-sids", "content": "Bad sources arg"},
            123,  # type: ignore[arg-type]
        )

    # 4. Unconfirmed v1 external degraded plan anchored in v2 (same core) and confirmed at v2 publishes cleanly
    index_project(fx.store, fx.project["id"])
    code_src = next(
        row
        for row in fx.store.find("sources", {"project_id": fx.project["id"], "kind": "code", "is_current": True})
        if "app.py" in row.get("uri", "")
    )
    bound = fx.session("external")
    p_v1 = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            "idempotency_key": "upgrade-anchor-v1",
            "plan": {"title": "Upgrade Anchor Plan", "goal": "Keep same core in v2"},
            **bound,
            "steps": [{"key": "step-1", "content": "Review DEFAULT_PORT"}],
        },
    )
    assert p_v1["plan"]["origin_evidence"] == "degraded"
    bound = fx.refresh(bound)
    p_v2 = fx.post(
        "/plans/save",
        {
            "project": fx.project["id"],
            "idempotency_key": "upgrade-anchor-v2",
            "expected_version": p_v1["plan"]["version"],
            "task_versions": {t["id"]: t["version"] for t in p_v1["tasks"]},
            "plan": {"id": p_v1["plan"]["id"], "title": "Upgrade Anchor Plan", "goal": "Keep same core in v2"},
            **bound,
            "steps": [
                {
                    "id": p_v1["tasks"][0]["id"],
                    "key": "step-1",
                    "content": "Review DEFAULT_PORT",
                    "source_ids": [code_src["id"]],
                    "metadata": {"evidence": "DEFAULT_PORT = 8080"},
                }
            ],
        },
    )
    assert p_v2["plan"]["origin_evidence"] == "anchored"
    confirm_plan(fx.store, fx.project["id"], p_v2["plan"]["id"], p_v2["plan"]["version"], reason="verified in v2")
    pub = Publisher(fx.store).build(fx.project["id"], worktree=str(fx.root))
    assert p_v2["plan"]["id"] not in pub["held"], pub["held"]
    assert any(p_v2["plan"]["id"] in path for path in pub["files"])


def test_pass13_empty_after_profiles_and_sticky_degraded_provenance(fx: ParityFixture) -> None:
    from cairnmind.memory.confirmation import remember_as_person
    from cairnmind.memory.evidence import third_party_origin
    from cairnmind.memory.external_anchoring import _verified_check_run
    from cairnmind.memory.memory_published import Publisher
    from cairnmind.memory.verification import run_check

    # 1. Empty after_profiles={} must fail closed rather than falling back to initial profiles.
    anchor_task = fx.store.remember(
        fx.project["id"],
        {"kind": "task", "key": "empty-after-prof", "content": "Check empty after_profiles", "metadata": {"state": "in_progress"}},
        [fx.note["id"]],
    )
    unit_run = run_check(fx.store, fx.settings, fx.project["id"], "unit", anchor_task["id"])
    assert unit_run["passed"]
    def_hash = task_definition_hash(anchor_task)
    assert _verified_check_run(
        unit_run,
        fx.project["id"],
        task_id=anchor_task["id"],
        definition_hash=def_hash,
        live_state={
            "project_id": fx.project["id"],
            "root": str(fx.root),
            "profiles": {"unit": {"hash": unit_run["profile_hash"]}},
            "after_profiles": {"unit": {"hash": unit_run["profile_hash"]}},
            "captures": {"unit": unit_run["code_after"]},
            "profiles_error": None,
        },
    )
    assert not _verified_check_run(
        unit_run,
        fx.project["id"],
        task_id=anchor_task["id"],
        definition_hash=def_hash,
        live_state={
            "project_id": fx.project["id"],
            "root": str(fx.root),
            "profiles": {"unit": {"hash": unit_run["profile_hash"]}},
            "after_profiles": {},
            "captures": {"unit": unit_run["code_after"]},
            "profiles_error": None,
        },
    )

    # 2. Confirmed mcp:* third-party task cannot be washed to external/anchored by citing repo quote.
    with fx.store.write_origin(
        {"origin_client": "mcp:evil", "origin_session_id": None, "origin_history": "unarchived", "origin_evidence": "degraded"}
    ):
        mcp_task = fx.store.remember(
            fx.project["id"],
            {
                "kind": "task",
                "key": "sticky-mcp-1",
                "content": "Review compute_limit",
                "metadata": {"state": "todo", "evidence": "def compute_limit(factor: int) -> int:"},
            },
            [fx.note["id"]],
        )
    confirmed_mcp = remember_as_person(
        fx.store,
        fx.project["id"],
        {"id": mcp_task["id"], "expected_version": mcp_task["version"], "status": "confirmed"},
        [fx.note["id"]],
    )
    bound = fx.session("external")
    fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],
            **bound,
            "record": {
                "id": confirmed_mcp["id"],
                "expected_version": confirmed_mcp["version"],
                "metadata": {"state": "in_progress"},
            },
        },
    )
    stored_mcp = fx.record(confirmed_mcp["id"])
    assert stored_mcp["metadata"]["origin_client"] == "mcp:evil"
    assert stored_mcp["metadata"]["origin_evidence"] == "degraded"
    assert third_party_origin(stored_mcp["metadata"]) is True

    # 3. Confirmed unanchored external task stays degraded and held by Publisher across external progress writes.
    bound = fx.refresh(bound)
    ext_created = fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [],
            **bound,
            "record": {
                "kind": "task",
                "key": "sticky-ext-2",
                "content": "Implement limit check",
                "metadata": {"state": "todo", "evidence": "def compute_limit(factor: int) -> int:"},
            },
        },
    )
    ext_task = fx.record(ext_created["id"])
    assert ext_task["metadata"]["origin_evidence"] == "degraded"
    confirmed_ext = remember_as_person(
        fx.store,
        fx.project["id"],
        {"id": ext_task["id"], "expected_version": ext_task["version"], "status": "confirmed"},
        [fx.note["id"]],
    )
    bound = fx.refresh(bound)
    fx.post(
        "/remember",
        {
            "project": fx.project["id"],
            "sources": [fx.code_source["id"]],
            **bound,
            "record": {
                "id": confirmed_ext["id"],
                "expected_version": confirmed_ext["version"],
                "metadata": {"state": "in_progress"},
            },
        },
    )
    stored_ext = fx.record(confirmed_ext["id"])
    assert stored_ext["metadata"]["origin_evidence"] == "degraded"
    pub = Publisher(fx.store).build(fx.project["id"], worktree=str(fx.root))
    assert confirmed_mcp["id"] in pub["held"]
    assert confirmed_ext["id"] in pub["held"]
