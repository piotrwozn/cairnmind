"""Regression tests for v1.0.0-rc3 #159 Major Release Gate findings (B1, B2, C1, C2, C3, C4)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.extraction_input import source_text
from cairnmind.cli_cmds import doctor_attention
from cairnmind.config import Settings
from cairnmind.mcp.mcp_server import ServiceClient, resolve_running_service_settings
from cairnmind.pal.file_locks import lock_exclusive, open_lock_file, unlock
from cairnmind.pal.private_files import ensure_private_dir
from cairnmind.scip import ingest
from cairnmind.storage import engine
from cairnmind.storage.arcade import ArcadeError
from cairnmind.store import Store

INSTALL_WINDOWS = Path(__file__).resolve().parents[1] / "scripts" / "install-windows.ps1"


# ---------------------------------------------------------------------------
# C3: Codex 0.166.0 "compacted" transcript record recognition & reparse
# ---------------------------------------------------------------------------


def test_codex_compacted_record_is_recognized_and_malformed_rejected() -> None:
    valid = {
        "type": "compacted",
        "timestamp": "2026-12-09T19:40:00Z",
        "payload": {"message": "", "replacement_history": [{"role": "user", "content": "summary"}]},
    }
    assert "compacted" in ingest.CODEX_TECHNICAL_RECORDS
    assert ingest._event_text(valid, "codex") == ("", "metadata", "codex", True)
    assert ingest._event_text(valid, "auto") == ("", "metadata", "codex", True)

    valid_no_history = {"type": "compacted", "payload": {"message": "compacted"}}
    assert ingest._event_text(valid_no_history, "codex") == ("", "metadata", "codex", True)

    bad_payload = {"type": "compacted", "payload": {"message": 123}}
    assert ingest._event_text(bad_payload, "codex") == ("", "unknown", "codex", False)

    bad_history = {"type": "compacted", "payload": {"message": "", "replacement_history": "not-a-list"}}
    assert ingest._event_text(bad_history, "codex") == ("", "unknown", "codex", False)


def test_codex_compacted_legacy_unknown_reparses_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairnmind.memory.sessions import SessionManager

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    for args in (("init", "-b", "main"), ("add", "."),
                 ("-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-m", "initial")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    store = Store(tmp_path / "memory", backend="sqlite")
    try:
        proj = store.add_project("compact-reparse", repo)
        rollout = tmp_path / "rollout.jsonl"
        events = [
            {"type": "session_meta", "payload": {"id": "native-session", "cwd": str(repo)}},
            {"type": "compacted", "timestamp": "2026-12-09T19:40:00Z",
             "payload": {"message": "", "replacement_history": [{"role": "user", "content": "x"}]}},
        ]
        rollout.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8", newline="\n")
        current_parser = ingest._event_text

        def old_parser(event, client):
            if event.get("type") == "compacted":
                return "", "unknown", "codex", False
            return current_parser(event, client)

        with monkeypatch.context() as old:
            old.setattr(ingest, "_event_text", old_parser)
            old.setattr(ingest, "reparse_history_sources", lambda *a, **k: {"repaired": 0, "unchanged": 0, "errors": []})
            imported = ingest.import_history(store, rollout, proj["id"], "codex")
            assert imported["unknown"] == 1
        manager = SessionManager(store, store.settings)
        ready = manager.prepare(proj["id"], "codex", timeout=0)
        assert ready["status"] == "ready", ready["unknowns"]
        assert ingest.reparse_history_sources(store, rollout, proj["id"], "codex")["repaired"] == 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# C2: Never start engine inside a model session or unlink another PID's lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_var", ["CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"])
def test_ensure_engine_refuses_to_start_inside_model_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_var: str
) -> None:
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("DEVBRAIN_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.setenv(env_var, "sess-123")
    data_dir = tmp_path / "home"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    monkeypatch.setattr(engine, "engine_status", lambda *_a, **_k: {"available": False, "error": "blocked"})
    monkeypatch.setattr(engine, "start_engine", lambda *_a, **_k: pytest.fail("start_engine must not run"))

    with pytest.raises(ArcadeError, match="model session never starts"):
        engine.ensure_engine(settings)


def test_start_engine_refuses_when_recorded_pid_lives_and_never_unlinks_foreign_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("DEVBRAIN_ARCADE_CONNECT_URL", raising=False)
    data_dir = tmp_path / "home"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    arcade_dir = data_dir / "arcade"
    ensure_private_dir(arcade_dir)
    pid_file = arcade_dir / "process.json"
    pid_file.write_text(
        json.dumps({"pid": 999999, "url": settings.arcade_url, "root": str(arcade_dir)}),
        encoding="utf-8",
    )
    monkeypatch.setattr(engine, "engine_status", lambda *_a, **_k: {"available": False, "error": "ConnectError"})
    monkeypatch.setattr(engine, "native_engine_pid", lambda _s: 999999)

    with pytest.raises(ArcadeError, match="PID 999999.*already running"):
        engine.start_engine(settings)
    assert pid_file.exists()

    engine._unlink_own_process_record(pid_file, 111111)
    assert pid_file.exists()
    engine._unlink_own_process_record(pid_file, 999999)
    assert not pid_file.exists()


# ---------------------------------------------------------------------------
# B1 & B2: Windows PowerShell 5.1 BOM/cp1250 & quote-stripping resilience
# ---------------------------------------------------------------------------


def test_install_windows_avoids_inline_quotes_and_uses_utf8_no_bom() -> None:
    text = INSTALL_WINDOWS.read_text(encoding="utf-8")
    assert "function Invoke-Utf8Pipe" in text
    assert "--init-marks" in text
    init_start = text.index("function Show-InitMarks {")
    init_end = text.index("\n    }\n", init_start) + 6
    assert "-c $pyCode" not in text[init_start:init_end]
    assert "UTF8Encoding]::new($false)" in text


def test_doctor_attention_handles_utf8_bom_on_cp1250_stdio() -> None:
    payload = {
        "confirmations_before_rule": {"marked_as_a_persons": 2, "still_before_the_rule": 1},
        "environment_notes": [],
        "data_dir": "/tmp/missing-dir",
        "store_writer": {"role": "writer"},
    }
    raw_bom = b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "cp1250", "PYTHONUTF8": "0"}

    marks = subprocess.run(
        [sys.executable, "-m", "cairnmind.cli_cmds.doctor_attention", "--init-marks"],
        input=raw_bom,
        capture_output=True,
        env=env,
        timeout=30,
    )
    assert marks.returncode == 0, marks.stderr.decode("utf-8", errors="replace")
    assert b"2" in marks.stdout

    doctor = subprocess.run(
        [sys.executable, "-m", "cairnmind.cli_cmds.doctor_attention", "--language", "pl"],
        input=raw_bom,
        capture_output=True,
        env=env,
        timeout=30,
    )
    assert doctor.returncode == 0, doctor.stderr.decode("utf-8", errors="replace")
    assert b"could not be read" not in doctor.stdout


def test_doctor_attention_init_marks_rejects_invalid_and_nondict_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not-json"))
    assert doctor_attention.main(["--init-marks"]) == 1
    monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeff[]"))
    assert doctor_attention.main(["--init-marks"]) == 1


# ---------------------------------------------------------------------------
# C1: Active service.json port discovery when PORT env var is omitted by MCP
# ---------------------------------------------------------------------------


def test_service_client_discovers_locked_service_json_port_only_when_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("CAIRNMIND_PORT", "DEVBRAIN_PORT", "CAIRNMIND_SESSION_ID", "CAIRNMIND_PACKET_ID"):
        monkeypatch.delenv(key, raising=False)
    data_dir = tmp_path / "home"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    address_file = data_dir / "service.json"
    address_file.write_text(json.dumps({"host": "127.0.0.1", "port": 29865, "pid": 4242}), encoding="utf-8")

    # Without service.lock held, stale service.json must be ignored.
    assert resolve_running_service_settings(settings).port == settings.port

    with open_lock_file(data_dir / "service.lock") as lock:
        lock_exclusive(lock, blocking=False)
        try:
            client = ServiceClient(settings)
            assert client.settings.port == 29865

            # Explicit CAIRNMIND_PORT in MCP env overrides service.json.
            monkeypatch.setenv("CAIRNMIND_PORT", "29999")
            explicit = Settings.load(data_dir, create=False)
            assert resolve_running_service_settings(explicit).port == 29999
        finally:
            unlock(lock)


def test_resolve_running_service_settings_handles_invalid_files_and_origin_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("CAIRNMIND_PORT", "DEVBRAIN_PORT"):
        monkeypatch.delenv(key, raising=False)
    data_dir = tmp_path / "home"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    with_origin = Settings.load(data_dir, create=False)
    with_origin._origin["environment"]["port"] = "CAIRNMIND_PORT"
    assert resolve_running_service_settings(with_origin).port == with_origin.port

    address_file = data_dir / "service.json"
    with open_lock_file(data_dir / "service.lock") as lock:
        lock_exclusive(lock, blocking=False)
        try:
            for payload in ("{not-json", "[]", json.dumps({"host": "0.0.0.0", "port": 29865})):
                address_file.write_text(payload, encoding="utf-8")
                assert resolve_running_service_settings(settings).port == settings.port
        finally:
            unlock(lock)


async def test_service_client_relocates_on_connect_error_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("CAIRNMIND_PORT", "DEVBRAIN_PORT", "CAIRNMIND_SESSION_ID", "CAIRNMIND_PACKET_ID"):
        monkeypatch.delenv(key, raising=False)
    data_dir = tmp_path / "home"
    ensure_private_dir(data_dir)
    settings = Settings.load(data_dir, create=True)
    client = ServiceClient(settings, session_id="s-1", packet_id="p-1")
    seen_ports: list[str] = []

    class FakeHttp:
        async def request(self, method, url, **kwargs):
            seen_ports.append(url)
            if f":{settings.port}/" in url:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json={"ok": True}, request=httpx.Request(method, url))

    monkeypatch.setattr(client, "_client", lambda: FakeHttp())
    (data_dir / "service.json").write_text(json.dumps({"host": "127.0.0.1", "port": 29865}), encoding="utf-8")
    with open_lock_file(data_dir / "service.lock") as lock:
        lock_exclusive(lock, blocking=False)
        try:
            result = await client._send("GET", "/health", None, {})
            assert result == {"ok": True}
            assert client.settings.port == 29865
            assert len(seen_ports) == 2 and ":29865/health" in seen_ports[1]
        finally:
            unlock(lock)


# ---------------------------------------------------------------------------
# C4: Verbatim source_excerpt & query-matched non-file source for records
# ---------------------------------------------------------------------------


def test_search_picks_query_matched_non_file_source_and_attaches_source_excerpt(tmp_path: Path) -> None:
    repo = tmp_path / "pilot"
    repo.mkdir()
    (repo / "token_auth.py").write_text("def verify(tok):\n    return tok == 'ok'\n", encoding="utf-8")
    for args in (("init", "-b", "main"), ("add", "."),
                 ("-c", "user.name=Pilot", "-c", "user.email=pilot@localhost", "commit", "-m", "init")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    store = Store(tmp_path / "home", backend="sqlite")
    try:
        proj = store.add_project("devbrain-pilot", repo)
        plan_src = store.snapshot(
            proj["id"],
            "pilot://plan",
            "Goal: build token validation with HMAC expiry and at least 12 unit tests.",
            "note",
        )
        ckpt_impl = store.snapshot(
            proj["id"],
            "checkpoint://impl",
            "Implemented token_auth.py with tests_not_run=true.",
            "checkpoint",
        )
        ckpt_review = store.snapshot(
            proj["id"],
            "checkpoint://review",
            "Review and evidence for token validation: unit check run deb1a943 executed 12 tests OK.",
            "checkpoint",
        )
        store.remember(
            proj["id"],
            {
                "kind": "task",
                "key": "token-validation",
                "content": "Implement token_auth.py validation and tests",
                "metadata": {"state": "done", "review_passed": True, "acceptance_passed": True},
            },
            [plan_src["id"], ckpt_impl["id"], ckpt_review["id"]],
        )
        agent = KnowledgeAgent(store, store.settings, SimpleNamespace())
        evidence: dict = {}
        hits = agent._hits(
            agent.retriever.search(proj["id"], "What review and evidence does the token validation task have?", limit=4),
            proj["id"],
            evidence,
            query="What review and evidence does the token validation task have?",
        )
        rec_hits = [h for h in hits if str(h.get("id", "")).startswith("record:")]
        assert rec_hits
        hit = rec_hits[0]
        assert hit["source_id"] == ckpt_review["id"]
        assert "source_excerpt" in hit
        assert hit["source_excerpt"] in source_text(evidence[hit["source_id"]])
        assert "deb1a943" in hit["source_excerpt"]
        catalog = agent._citation_catalog(proj["id"], evidence)
        assert any(item["source_id"] == ckpt_review["id"] and "deb1a943" in item["quote_excerpt"] for item in catalog)
    finally:
        store.close()
