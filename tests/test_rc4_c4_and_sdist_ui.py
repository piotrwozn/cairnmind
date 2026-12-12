"""Regression tests for v1.0.0-rc4 #159 C4 fixes (transcript crowding, wire budget, RRF parity, check citations)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_knowledge import FakeOllama, final

from cairnmind.agents.agent import EXCERPT_CHARS, INITIAL_HITS, KnowledgeAgent
from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.memory.verification import run_check
from cairnmind.scip.ingest import index_pending_sources, index_project_if_changed
from cairnmind.store import Store


def _git_init(root: Path) -> None:
    if not any(root.iterdir()):
        (root / "README.md").write_text("# Pilot\n", encoding="utf-8")
    for args in (
        ("init", "-b", "main"),
        ("add", "."),
        ("-c", "user.name=Pilot", "-c", "user.email=pilot@localhost", "-c", "commit.gpgsign=false", "commit", "-m", "init"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _insert_transcript_chunk(
    store: Store,
    project_id: str,
    idx: int,
    text: str,
    *,
    kind: str = "transcript",
    role: str = "tool",
) -> str:
    sid = store.snapshot(
        project_id,
        f"transcript://codex/sess/{idx}/{hashlib.sha256(text.encode()).hexdigest()[:12]}",
        text,
        kind,
        metadata={"client": "codex", "role": role},
    )["id"]
    with store.transaction() as tx:
        tx.insert_document(
            "chunks",
            {
                "id": str(uuid4()),
                "project_id": project_id,
                "source_id": sid,
                "text": text,
                "line_start": 1,
                "line_end": 1,
                "metadata": {"role": role},
                "is_current": True,
            },
        )
    return sid


def test_repo_code_and_plan_outrank_many_transcript_chunks(tmp_path: Path) -> None:
    repo = tmp_path / "pilot"
    repo.mkdir()
    (repo / "pilot-plan.json").write_text(
        json.dumps(
            {
                "plan": {
                    "goal": "Hand over one real task preserving goal, state, and constraints.",
                    "constraints": ["Work only in devbrain-pilot.", "No external dependencies."],
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (repo / "token_auth.py").write_text(
        "def validate_token(token):\n    return isinstance(token, str) and token == 'valid'\n",
        encoding="utf-8",
    )
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_token_auth.py").write_text(
        '"""Unit tests covering token validation cases."""\n'
        "import unittest\nfrom token_auth import validate_token\n\n"
        "class TokenTest(unittest.TestCase):\n"
        "    def test_valid(self):\n        self.assertIs(validate_token('valid'), True)\n",
        encoding="utf-8",
    )
    _git_init(repo)

    store = Store(tmp_path / "home", backend="sqlite")
    try:
        project = store.add_project("devbrain-pilot", repo)
        index_project_if_changed(store, project["id"])
        for idx in range(45):
            payload = {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "output": (
                        f"validate_token token_auth goal constraints test_{idx} " * 40
                    ),
                },
            }
            _insert_transcript_chunk(store, project["id"], idx, json.dumps(payload), role="tool")

        retriever = Retriever(store, store.settings, FakeOllama())
        q1_hits = retriever.search(project["id"], "What is the goal of the pilot and what are its constraints?", limit=8)
        assert any("pilot-plan.json" in hit["uri"] for hit in q1_hits[:4])

        q3_hits = retriever.search(project["id"], "Where is the token validation located and which cases do the tests cover?", limit=8)
        uris = [hit["uri"] for hit in q3_hits[:5]]
        assert any("token_auth.py" in uri for uri in uris)
        assert any("test_token_auth.py" in uri for uri in uris)
    finally:
        store.close()


async def test_ask_bounds_double_escaped_jsonl_excerpts_under_context_budget(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    _git_init(repo)
    data_dir = tmp_path / "home"
    store = Store(data_dir, backend="sqlite")
    try:
        project = store.add_project("json-heavy", repo)
        settings = Settings(data_dir=data_dir)
        inner = json.dumps({"goal": 'Implement "token_auth.py" with "HMAC" checks\\nline2'})
        raw_line = json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "output": inner * 12}})
        last_sid = ""
        for idx in range(INITIAL_HITS + 2):
            line = f"{idx} " + raw_line
            last_sid = _insert_transcript_chunk(store, project["id"], idx, line, role="assistant")

        model = FakeOllama([final(last_sid, '"response_item"', "Anchored answer.")])
        result = await KnowledgeAgent(store, settings, model).ask(project["id"], "What is the goal?")
        assert result["diagnostics"]["code"] != "context_budget"
        assert len(model.calls) >= 1
        sent = model.calls[0]["messages"]
        assert sum(len(json.dumps(m, ensure_ascii=False)) for m in sent) <= result["diagnostics"]["budget"]["context_limit_chars"]
        initial_ev = json.loads(sent[1]["content"])["initial_evidence"]
        assert all(
            len(json.dumps(json.dumps(item["text"], ensure_ascii=False), ensure_ascii=False)) <= EXCERPT_CHARS * 2
            for item in initial_ev
        )
    finally:
        store.close()


async def test_record_rrf_parity_and_hyphenated_key_with_vector_ranking(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    _git_init(repo)
    data_dir = tmp_path / "home"
    store = Store(data_dir, backend="sqlite")
    try:
        project = store.add_project("devbrain-pilot", repo)
        plan_src = store.snapshot(project["id"], "pilot://plan", "Pilot validation plan", "note")
        ckpt_src = store.snapshot(
            project["id"],
            "checkpoint://review",
            "Review passed for token validation with 12 unit tests OK.",
            "checkpoint",
        )
        index_pending_sources(store)

        for idx in range(16):
            fact_src = store.snapshot(project["id"], f"transcript://f/{idx}", f"Chat chatter {idx} on token state.", "transcript")
            store.remember(
                project["id"],
                {
                    "kind": "fact",
                    "content": f"Session token state note {idx} about token validation evidence.",
                    "status": "proposed",
                    "metadata": {"origin": "extractor", "extractor": {"version": "1", "model": "test"}},
                },
                [fact_src["id"]],
            )

        task = store.remember(
            project["id"],
            {
                "kind": "task",
                "key": "token-validation",
                "content": "Validate tokens in token_auth.py",
                "metadata": {"state": "done", "review_passed": True},
            },
            [plan_src["id"], ckpt_src["id"]],
        )
        # Embed all chunks with matching unit vectors so both lexical and semantic chunk rankings exist.
        retriever = Retriever(store, store.settings, FakeOllama(vector=[1.0, 0.0, 0.0]))
        for job in store.find("jobs", {"project_id": project["id"], "kind": "embed"}):
            await retriever.embed_pending(job)

        hits = await retriever.asearch(
            project["id"],
            "What is the state of the token validation task and what evidence does it have?",
            limit=8,
        )
        rec_hits = [hit for hit in hits if hit.get("record_id") == task["id"]]
        assert rec_hits, f"Expected task record in top-8 fused hits, got {[h.get('id') for h in hits]}"
    finally:
        store.close()


async def test_ask_includes_citable_check_output_and_keeps_stale_race_guard(tmp_path: Path) -> None:
    repo = tmp_path / "pilot"
    repo.mkdir()
    (repo / "token_auth.py").write_text("def validate_token(tok):\n    return tok == 'valid'\n", encoding="utf-8")
    cm_dir = repo / ".cairnmind"
    cm_dir.mkdir()
    (cm_dir / "checks.toml").write_text(
        "[checks.unit]\nargv = "
        + json.dumps(
            [sys.executable, "-c", "import sys; print('Ran 12 tests in 0.001s OK', file=sys.stderr)"]
        )
        + '\ncwd = "."\n',
        encoding="utf-8",
    )
    _git_init(repo)

    data_dir = tmp_path / "home"
    store = Store(data_dir, backend="sqlite")
    try:
        project = store.add_project("devbrain-pilot", repo)
        settings = Settings(data_dir=data_dir)
        task_src = store.snapshot(project["id"], "pilot://plan", "Token validation task", "note")
        task = store.remember(
            project["id"],
            {
                "kind": "task",
                "key": "token-validation",
                "content": "Implement token_auth.py validation",
                "metadata": {"state": "done"},
            },
            [task_src["id"]],
        )
        run = run_check(store, settings, project["id"], "unit", task["id"], worktree=repo)
        stderr_sid = run["source_ids"]["stderr"]

        model = FakeOllama([final(stderr_sid, "Ran 12 tests in 0.001s OK", "Unit run ran 12 tests OK.")])
        result = await KnowledgeAgent(store, settings, model).ask(
            project["id"],
            "Which unit check run verified token_auth.py and how many tests ran?",
        )
        assert result["status"] == "complete"
        assert result["sources"][0]["id"] == stderr_sid
        prompt_payload = json.loads(model.calls[0]["messages"][1]["content"])
        assert any(item["source_id"] == stderr_sid for item in prompt_payload["initial_evidence"])
        assert any(item["source_id"] == stderr_sid for item in prompt_payload["citation_catalog"])

        # An unrelated subject filename absent from both check_output and its bound task must still be refused.
        unrelated = await KnowledgeAgent(
            store,
            settings,
            FakeOllama([final(stderr_sid, "Ran 12 tests in 0.001s OK", "Unit run verified billing_stripe.py.")]),
        ).ask(project["id"], "Which unit check run verified billing_stripe.py and how many tests ran?")
        assert unrelated["status"] == "partial"
        assert unrelated["diagnostics"]["code"] == "answer_unsupported"

        # Modifying tracked code mid-answer must still trip the race-safety stale check.
        def _mutate_during_call(_messages, _tools):
            (repo / "token_auth.py").write_text("def validate_token(tok):\n    return False\n", encoding="utf-8")
            return final(stderr_sid, "Ran 12 tests in 0.001s OK", "Unit run ran 12 tests OK.")

        race_model = FakeOllama([_mutate_during_call])
        raced = await KnowledgeAgent(store, settings, race_model).ask(
            project["id"],
            "Which unit check run verified token_auth.py and how many tests ran?",
        )
        assert raced["status"] == "partial"
        assert raced["diagnostics"]["code"] == "source_stale"
    finally:
        store.close()


def test_claimed_meanwhile_recovers_on_http_500_only_when_other_writer_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cairnmind.storage import store_writer
    from cairnmind.storage.arcade import ArcadeError

    me = store_writer.Installation("a" * 32)
    other = {"installation_id": "b" * 32, "host": "other"}
    ddl_500 = ArcadeError("ArcadeDB HTTP 500: Internal error", status_code=500, exception_name="")

    monkeypatch.setattr(store_writer, "read_writer", lambda _client: other)
    assert store_writer.claimed_meanwhile(None, me, ddl_500, wait=0) == other

    monkeypatch.setattr(store_writer, "read_writer", lambda _client: None)
    assert store_writer.claimed_meanwhile(None, me, ddl_500, wait=0) is None


def test_stamp_fences_via_live_head_when_repeatable_read_tx_serves_stale_page(
    tmp_path: Path,
) -> None:
    from cairnmind.storage import store_writer
    from cairnmind.storage.arcade import ArcadeClient, ArcadeError

    stale_row = {"id": "current", "epoch": "ep-1", "seq": 0, "writer": "first", "writer_change": "wc-0"}
    live_row = {"id": "current", "epoch": "ep-1", "seq": 1, "writer": "first", "writer_change": "wc-0"}
    seen_commands: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/query/"):
            is_tx = bool(request.headers.get("arcadedb-session-id"))
            return httpx.Response(200, json={"result": [stale_row if is_tx else live_row]})
        seen_commands.append(request.url.path)
        return httpx.Response(200, json={"result": []})

    data_dir = tmp_path / "home"
    data_dir.mkdir(parents=True)
    settings = Settings(
        data_dir=data_dir,
        arcade_url="http://127.0.0.1:2480",
        arcade_user="cairnmind",
        arcade_password="secret",
        arcade_database="testdb",
    )
    tx_client = ArcadeClient(
        settings,
        session_id="tx-session-1",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(ArcadeError) as exc_info:
            store_writer.stamp(
                tx_client,
                "second",
                store_writer._head_signature(stale_row),
            )
        assert exc_info.value.status_code == 503
        assert "ConcurrentModificationException" in exc_info.value.exception_name
        assert seen_commands == []
    finally:
        tx_client.close()


def test_arcade_transaction_rollback_evicts_poisoned_h11_pool_and_preserves_original_error(
    tmp_path: Path,
) -> None:
    import h11

    from cairnmind.storage.arcade import ArcadeClient, _Connections

    data_dir = tmp_path / "home"
    data_dir.mkdir(parents=True)
    settings = Settings(
        data_dir=data_dir,
        arcade_url="http://127.0.0.1:2480",
        arcade_user="cairnmind",
        arcade_password="secret",
        arcade_database="testdb",
    )
    closed_calls = 0

    class FakeHttpClient:
        def request(self, method: str, path: str, **_kwargs):
            if path.startswith("/api/v1/begin/"):
                return httpx.Response(200, headers={"arcadedb-session-id": "tx-1"}, json={"result": {}})
            if path.startswith("/api/v1/rollback/"):
                raise h11.LocalProtocolError("can't handle event type Request when role=CLIENT and state=DONE")
            return httpx.Response(200, json={"result": []})

        def close(self) -> None:
            return None

    class SpyConnections(_Connections):
        def client(self):  # type: ignore[override]
            return FakeHttpClient()

        def close(self) -> None:
            nonlocal closed_calls
            closed_calls += 1

    client = ArcadeClient(
        settings,
        _connections=SpyConnections("http://127.0.0.1:2480", ("cairnmind", "secret"), None, False),
    )
    with pytest.raises(RuntimeError, match="original failure"), client.transaction():
        raise RuntimeError("original failure")
    assert closed_calls >= 1
