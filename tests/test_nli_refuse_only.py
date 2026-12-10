"""Tests for opt-in refuse-only local CPU NLI verifier (#585)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.agents import nli_verifier as nli
from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.scip.ingest import index_project
from cairnmind.store import Store


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


class _DummyEmbeddingOllama:
    def __init__(self, replies: list[dict]):
        self.base_url = "http://127.0.0.1:11434"
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.support_calls: list[dict] = []
        self.names_calls: list[dict] = []

    async def model_identity(self, model: str) -> str:
        return model

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0, 0.0] for _ in texts]

    async def chat(self, messages, tools=None, **kwargs):
        system = messages[0]["content"] if messages else ""
        if "asked:" in system.lower() and "quote states:" in system.lower():
            self.support_calls.append({"messages": messages, **kwargs})
            return {"message": {"content": json.dumps({"reason": "Asked: port. Quote states: port = 8080. Same thing: yes.", "supported": True})}, "done_reason": "stop"}
        if "product and technology names" in system.lower():
            self.names_calls.append({"messages": messages, **kwargs})
            return {"message": {"content": json.dumps({"names": []})}, "done_reason": "stop"}
        self.calls.append({"messages": messages, "tools": tools, **kwargs})
        if not self.replies:
            raise AssertionError("Unexpected extra Ollama chat call")
        return self.replies.pop(0)


@pytest.fixture
def sqlite_workspace(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    app_file = repo / "app.py"
    app_file.write_text("DEFAULT_PORT = 8080\nWORKER_POOL = 4\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-qm", "initial")

    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        storage_backend="sqlite",
        chat_model="qwen3.5:9b",
        embedding_model="qwen3-embedding:0.6b",
        knowledge_agent="enabled",
        scip_mode="off",
    )
    store = Store(data_dir, settings=settings)
    try:
        project = store.add_project("demo", repo)
        index_project(store, project["id"])
        yield store, project, settings, repo
    finally:
        store.close()


def _install_fake_onnx(monkeypatch, *, logits_fn, token_budget: int = 8):
    """Install lightweight fake onnxruntime + tokenizers modules enforcing sliding windows."""

    class FakeEncoded:
        def __init__(self, ids: list[int], overflowing=None):
            self.ids = ids
            self.attention_mask = [1] * len(ids)
            self.type_ids = [0] * len(ids)
            self.overflowing = overflowing or []

    class FakeTokenizer:
        def __init__(self):
            self.max_len = None
            self.stride = 0
            self.strategy = None

        @classmethod
        def from_file(cls, _path: str):
            return cls()

        def enable_truncation(self, *, max_length: int, stride: int = 0, strategy: str = "only_first"):
            self.max_len = max_length
            self.stride = stride
            self.strategy = strategy

        def encode(self, text: str, text_pair: str | None = None, add_special_tokens: bool = True):
            words = [len(w) for w in text.split()]
            if text_pair is None:
                return FakeEncoded(words)
            pair_words = [len(w) for w in text_pair.split()]
            max_p = max(4, (self.max_len or 512) - len(pair_words) - 3)
            if self.max_len and len(words) > max_p:
                # Encode premise tail markers into negative token ids so logits_fn sees tail words cleanly
                tokens = list(text.split())
                step = max(1, max_p - self.stride)
                chunks: list[FakeEncoded] = []
                idx = 0
                while idx < len(tokens):
                    slice_toks = tokens[idx: idx + max_p]
                    has_neg = any("NOT_SUPPORTED" in tok for tok in slice_toks)
                    chunks.append(FakeEncoded([1 if not has_neg else -999] * (len(slice_toks) + len(pair_words))))
                    if idx + max_p >= len(tokens):
                        break
                    idx += step
                return FakeEncoded(chunks[0].ids, overflowing=chunks[1:])
            has_neg = "NOT_SUPPORTED" in text
            return FakeEncoded([1 if not has_neg else -999] * 6)

    class FakeInput:
        def __init__(self, name: str):
            self.name = name

    class FakeSession:
        def __init__(self, model_path: str, providers=None):
            self.model_path = model_path

        def get_inputs(self):
            return [FakeInput("input_ids"), FakeInput("attention_mask"), FakeInput("token_type_ids")]

        def run(self, _output_names, feeds):
            return [[logits_fn(feeds["input_ids"][0])]]

    fake_ort = types.SimpleNamespace(InferenceSession=FakeSession)
    fake_tok = types.SimpleNamespace(Tokenizer=FakeTokenizer)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setitem(sys.modules, "tokenizers", fake_tok)
    nli._SCORER_CACHE.clear()


def _write_local_nli_artifacts(model_dir: Path, id2label: dict[str, str], *, weight_bytes: bytes = b"onnx-v1", max_pos: int = 512, write_sha: bool = True) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    model_file = model_dir / "model.onnx"
    model_file.write_bytes(weight_bytes)
    (model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    (model_dir / "config.json").write_text(
        json.dumps({"_name_or_path": "local/test-nli", "id2label": id2label, "max_position_embeddings": max_pos}),
        encoding="utf-8",
    )
    if write_sha:
        digest = hashlib.sha256(weight_bytes).hexdigest()
        (model_dir / "sha256.txt").write_text(f"{digest}  model.onnx\n", encoding="utf-8")


def test_dynamic_id2label_orders_and_invalid_config_raises(tmp_path: Path, monkeypatch):
    # Layout A: 0=contradiction, 1=entailment, 2=neutral (e.g., cross-encoder/nli-deberta-v3-small)
    dir_a = tmp_path / "model_a"
    _write_local_nli_artifacts(dir_a, {"0": "contradiction", "1": "entailment", "2": "neutral"})
    _install_fake_onnx(monkeypatch, logits_fn=lambda _ids: [5.0, -5.0, -5.0])
    scorer_a = nli.OnnxNliScorer(dir_a)
    scores_a = scorer_a.score("port = 8080", "port is 9000")
    assert scores_a.contradiction > 0.99 and scores_a.entailment < 0.01

    # Layout B: 0=entailment, 1=neutral, 2=contradiction (e.g., MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli)
    dir_b = tmp_path / "model_b"
    _write_local_nli_artifacts(dir_b, {"0": "entailment", "1": "neutral", "2": "contradiction"})
    scorer_b = nli.OnnxNliScorer(dir_b)
    scores_b = scorer_b.score("port = 8080", "port is 8080")
    assert scores_b.entailment > 0.99 and scores_b.contradiction < 0.01

    # Missing/corrupt id2label must raise NliUnavailable instead of guessing indices (#585)
    dir_bad = tmp_path / "model_bad"
    _write_local_nli_artifacts(dir_bad, {"0": "LABEL_0", "1": "LABEL_1", "2": "LABEL_2"})
    with pytest.raises(nli.NliUnavailable, match="id2label"):
        nli.OnnxNliScorer(dir_bad)


def test_long_premise_preserves_tail_contradiction_window(tmp_path: Path, monkeypatch):
    mdir = tmp_path / "model_tail"
    _write_local_nli_artifacts(mdir, {"0": "entailment", "1": "neutral", "2": "contradiction"}, max_pos=32)

    def logits_fn(ids: list[int]):
        # Tail tokens carry -999 -> strong contradiction at index 2; prefix gives strong entailment at index 0
        if -999 in ids:
            return [-5.0, -5.0, 6.0]
        return [6.0, -5.0, -5.0]

    _install_fake_onnx(monkeypatch, logits_fn=logits_fn)
    scorer = nli.OnnxNliScorer(mdir)
    long_premise = " ".join(f"filler{i}" for i in range(60)) + " NOT_SUPPORTED_PORT_9999"
    scores, truncated = scorer.score_detailed(long_premise, "port is 9999")
    assert truncated is True
    assert scores.contradiction > 0.99 and scores.entailment < 0.01


def test_sha256_mismatch_and_mtime_cache_reload_and_digest_change(tmp_path: Path, monkeypatch):
    mdir = tmp_path / "models" / "nli"
    _write_local_nli_artifacts(mdir, {"0": "entailment", "1": "neutral", "2": "contradiction"}, weight_bytes=b"v1")
    _install_fake_onnx(monkeypatch, logits_fn=lambda _ids: [4.0, 0.0, -4.0])

    # Empty CAIRNMIND_MODEL_DIR falls back to <data_dir>/models/nli (#565)
    monkeypatch.setenv("CAIRNMIND_MODEL_DIR", "")
    assert nli.resolve_nli_model_dir(tmp_path) == mdir

    s1 = nli.load_nli_scorer(tmp_path)
    monkeypatch.setenv("CAIRNMIND_MODEL_DIR", str(mdir))
    _write_local_nli_artifacts(mdir, {"0": "entailment", "1": "neutral", "2": "contradiction"}, weight_bytes=b"v2-updated", max_pos=512, write_sha=True)
    # Bump mtime deterministically by >=1ms if needed
    import os
    os.utime(mdir / "model.onnx", (s1_t := (mdir / "model.onnx").stat().st_mtime + 2, s1_t))
    s2 = nli.load_nli_scorer(tmp_path)
    assert s2 is not s1
    assert s2.model_digest != s1.model_digest
    assert s2.cache_identity != s1.cache_identity

    # Corrupt checksum triggers NliUnavailable
    (mdir / "sha256.txt").write_text("0" * 64 + "  model.onnx\n", encoding="utf-8")
    nli._SCORER_CACHE.clear()
    with pytest.raises(nli.NliUnavailable, match="checksum mismatch"):
        nli.OnnxNliScorer(mdir)

    # Empty or invalid UTF-8 sha256.txt fails closed via NliUnavailable across helpers (#585)
    sample_sources = [
        {"id": "s1", "uri": "src/a.py", "quote": "PORT = 8080", "line_start": 1, "line_end": 1, "content": "PORT = 8080"}
    ]
    for bad_checksum in (b"   \n", b"\xff\xfe\x00"):
        (mdir / "sha256.txt").write_bytes(bad_checksum)
        nli._SCORER_CACHE.clear()
        scorer_none, ident, _ = nli.resolve_scorer_identity(None, tmp_path)
        assert scorer_none is None and ident == ""
        dec = nli.evaluate_nli_refuse_only("Port?", "PORT is 8080.", sample_sources, data_dir=tmp_path)
        assert dec.decision == "escalate" and dec.reason.startswith("nli_unavailable:")

    # Corrupt model.onnx / tokenizer.json also fail closed via NliUnavailable across both helpers
    (mdir / "sha256.txt").unlink(missing_ok=True)
    nli._SCORER_CACHE.clear()

    def _boom_tok(_path: str):
        raise ValueError("corrupt tokenizer")

    fake_tok = sys.modules["tokenizers"]
    monkeypatch.setattr(fake_tok.Tokenizer, "from_file", staticmethod(_boom_tok))
    scorer_none, ident, _ = nli.resolve_scorer_identity(None, tmp_path)
    assert scorer_none is None and ident == ""
    dec = nli.evaluate_nli_refuse_only("Port?", "PORT is 8080.", sample_sources, data_dir=tmp_path)
    assert dec.decision == "escalate" and dec.reason.startswith("nli_unavailable:")


def test_refuse_only_multi_citation_veto_secondary_and_never_accept():
    sources = [
        {"id": "s1", "uri": "src/a.py", "quote": "PORT = 8080", "line_start": 1, "line_end": 1, "content": "PORT = 8080"},
        {"id": "s2", "uri": "src/b.py", "quote": "PORT = 9090 # override", "line_start": 1, "line_end": 1, "content": "PORT = 9090 # override"},
    ]

    # Even 0.9999 entailment on citation 1 cannot override contradiction on citation 2
    def veto_scorer(premise: str, _hyp: str) -> nli.NliScores:
        if "9090" in premise:
            return nli.NliScores(entailment=0.001, neutral=0.001, contradiction=0.998)
        return nli.NliScores(entailment=0.999, neutral=0.001, contradiction=0.0)

    dec = nli.evaluate_nli_refuse_only("Port?", "PORT is 8080.", sources, scorer=veto_scorer)
    assert dec.decision == "reject"

    # High entailment everywhere STILL escalates (never returns accept!)
    def always_entail(_p, _h):
        return nli.NliScores(entailment=0.9999, neutral=0.0001, contradiction=0.0)
    esc = nli.evaluate_nli_refuse_only("Port?", "PORT is 8080.", [sources[0]], scorer=always_entail)
    assert esc.decision == "escalate"

    # Secondary/test files always escalate without invoking scorer
    test_src = [{"id": "t1", "uri": "tests/test_a.py", "quote": "PORT = 9999", "line_start": 1, "line_end": 1, "content": "PORT = 9999"}]
    sec = nli.evaluate_nli_refuse_only("Port?", "PORT is 8080.", test_src, scorer=lambda _p, _h: (_ for _ in ()).throw(AssertionError("should not score")))
    assert sec.decision == "escalate" and sec.reason == "secondary_file_requires_llm"


@pytest.mark.asyncio
async def test_knowledge_agent_ask_nli_refuse_only_rejects_and_escalates_with_cache(sqlite_workspace):
    store, project, settings, repo = sqlite_workspace
    sources = store.find("sources", {"project_id": project["id"]})
    app_src = next(s for s in sources if str(s["uri"]).endswith("app.py"))
    answer_payload = json.dumps({
        "answer": "DEFAULT_PORT is 8080.",
        "citations": [{"source_id": app_src["id"], "quote": "DEFAULT_PORT = 8080"}],
        "unknowns": [],
    })

    # 1. NLI rejects strong contradiction BEFORE calling LLM support judge or names check
    reply_msg = {"message": {"content": answer_payload, "tool_calls": []}, "done_reason": "stop"}
    reject_ollama = _DummyEmbeddingOllama([reply_msg, reply_msg])
    agent = KnowledgeAgent(store, settings, ollama=reject_ollama, retriever=Retriever(store, settings, reject_ollama))

    class StubRejectScorer:
        model_id = "stub-nli"
        model_digest = "aaaa1111bbbb2222cccc3333dddd4444"
        max_length = 512
        calls = 0

        def score_detailed(self, _p: str, _h: str):
            StubRejectScorer.calls += 1
            return nli.NliScores(entailment=0.01, neutral=0.04, contradiction=0.95), False

    res_rej = await agent.ask(project["id"], "What is DEFAULT_PORT?", verifier="nli", nli_scorer=StubRejectScorer())
    assert res_rej["status"] == "partial"
    assert res_rej["diagnostics"]["code"] == "answer_unsupported"
    assert res_rej["diagnostics"]["nli_check"] == "rejected"
    assert res_rej["diagnostics"]["support_check"] == "nli_rejected"
    assert res_rej["diagnostics"].get("nli_cache") == "miss"
    assert reject_ollama.support_calls == [] and reject_ollama.names_calls == []

    # Second identical ask hits persistent VerdictCache without re-running NLI scorer
    res_hit = await agent.ask(
        project["id"],
        "What is DEFAULT_PORT?",
        verifier="nli",
        nli_scorer=StubRejectScorer(),
    )
    assert res_hit["diagnostics"].get("nli_cache") == "hit"
    assert res_hit["diagnostics"]["nli_check"] == "rejected"
    assert StubRejectScorer.calls == 1

    class StubEscalateScorerV2:
        model_id = "stub-nli"
        model_digest = "99998888777766665555444433332222"
        max_length = 512

        def score_detailed(self, _p: str, _h: str):
            return nli.NliScores(entailment=0.99, neutral=0.01, contradiction=0.0), False

    esc_ollama = _DummyEmbeddingOllama([{"message": {"content": answer_payload, "tool_calls": []}, "done_reason": "stop"}])
    esc_agent = KnowledgeAgent(store, settings, ollama=esc_ollama, retriever=Retriever(store, settings, esc_ollama))
    res_esc = await esc_agent.ask(project["id"], "What is DEFAULT_PORT?", verifier="nli", nli_scorer=StubEscalateScorerV2())
    assert res_esc["status"] == "complete"
    assert res_esc["diagnostics"]["nli_check"] == "escalated"
    assert res_esc["diagnostics"].get("nli_cache") == "miss"
    # Critical refuse-only guarantee: LLM support judge AND names check STILL ran!
    assert len(esc_ollama.support_calls) == 1
    assert len(esc_ollama.names_calls) == 1

    # 3. Missing NLI model/runtime still gracefully falls back to LLM judge on a fresh claim
    fallback_payload = json.dumps({
        "answer": "WORKER_POOL is 4.",
        "citations": [{"source_id": app_src["id"], "quote": "WORKER_POOL = 4"}],
        "unknowns": [],
    })
    fallback_ollama = _DummyEmbeddingOllama([{"message": {"content": fallback_payload, "tool_calls": []}, "done_reason": "stop"}])
    fallback_agent = KnowledgeAgent(store, settings, ollama=fallback_ollama, retriever=Retriever(store, settings, fallback_ollama))
    res_fb = await fallback_agent.ask(project["id"], "What is WORKER_POOL?", verifier="nli")
    assert res_fb["status"] == "complete"
    assert res_fb["diagnostics"]["nli_check"] == "unavailable"
    assert len(fallback_ollama.support_calls) == 1
    assert len(fallback_ollama.names_calls) == 1


def test_cli_ask_verifier_flag_payload_and_validation(tmp_path: Path, monkeypatch):
    calls: list[dict] = []

    def fake_request(_settings, _method, _path, **kwargs):
        calls.append(kwargs["json"])
        return {"status": "complete", "answer": "ok", "sources": []}

    monkeypatch.setattr("cairnmind.cli_cmds.io.service_alive", lambda *a, **k: True)
    monkeypatch.setattr("cairnmind.cli_cmds.io._refuse_other_version", lambda *a, **k: None)
    monkeypatch.setattr("cairnmind.cli_cmds.io.request", fake_request)

    data_dir = tmp_path / "mem"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(json.dumps({"data_dir": str(data_dir)}), encoding="utf-8")

    runner = CliRunner()
    r_def = runner.invoke(cli.app, ["--data-dir", str(data_dir), "ask", "demo", "q?"])
    assert r_def.exit_code == 0, r_def.output
    assert "verifier" not in calls[-1]

    r_nli = runner.invoke(cli.app, ["--data-dir", str(data_dir), "ask", "demo", "q?", "--verifier", "nli"])
    assert r_nli.exit_code == 0, r_nli.output
    assert calls[-1]["verifier"] == "nli"

    r_bad = runner.invoke(cli.app, ["--data-dir", str(data_dir), "ask", "demo", "q?", "--verifier", "bogus"])
    assert r_bad.exit_code == 2


@pytest.mark.asyncio
async def test_nli_skips_structured_answer_schema_payloads(sqlite_workspace):
    store, project, settings, _repo = sqlite_workspace
    sources = store.find("sources", {"project_id": project["id"]})
    app_src = next(s for s in sources if str(s["uri"]).endswith("app.py"))
    schema = {
        "type": "object",
        "properties": {"port": {"type": "string"}},
        "required": ["port"],
        "additionalProperties": False,
    }
    schema_payload = json.dumps({
        "answer": json.dumps({"port": "8080"}),
        "citations": [{"source_id": app_src["id"], "quote": "DEFAULT_PORT = 8080"}],
        "unknowns": [],
    })
    ollama = _DummyEmbeddingOllama([{"message": {"content": schema_payload, "tool_calls": []}, "done_reason": "stop"}])
    agent = KnowledgeAgent(store, settings, ollama=ollama, retriever=Retriever(store, settings, ollama))

    class RejectIfCalledScorer:
        model_id = "stub-nli"
        model_digest = "deadbeefcafebabe"
        max_length = 512
        calls = 0

        def score_detailed(self, _p: str, _h: str):
            RejectIfCalledScorer.calls += 1
            return nli.NliScores(entailment=0.01, neutral=0.02, contradiction=0.97), False

    res = await agent.ask(
        project["id"],
        "Return DEFAULT_PORT in schema.",
        answer_schema=schema,
        verifier="nli",
        nli_scorer=RejectIfCalledScorer(),
    )
    assert RejectIfCalledScorer.calls == 0
    assert res["status"] == "complete"
    assert res["diagnostics"]["nli_check"] == "skipped_schema"
    assert len(ollama.support_calls) == 1


def test_ask_route_honors_cairnmind_verifier_env_and_explicit_override(sqlite_workspace, monkeypatch):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from cairnmind.service import create_app

    store, project, settings, _repo = sqlite_workspace
    store.close()
    settings = replace(settings, token="test-token-for-nli-route")
    ollama = _DummyEmbeddingOllama([])
    app = create_app(settings, start_worker=False, ollama=ollama)
    seen_verifiers: list[str | None] = []

    async def fake_ask(self, _project_id, _question, **kwargs):
        seen_verifiers.append(kwargs.get("verifier"))
        return {"status": "complete", "answer": "ok", "sources": [], "diagnostics": {}}

    monkeypatch.setattr(KnowledgeAgent, "ask", fake_ask)
    monkeypatch.setenv("CAIRNMIND_VERIFIER", "nli")
    headers = {"Authorization": f"Bearer {settings.token}"}
    with TestClient(app) as client:
        r_env = client.post(
            "/ask",
            headers=headers,
            json={"project": project["id"], "question": "What is DEFAULT_PORT?"},
        )
        assert r_env.status_code == 200, r_env.text

        r_explicit = client.post(
            "/ask",
            headers=headers,
            json={"project": project["id"], "question": "What is DEFAULT_PORT?", "verifier": "llm"},
        )
        assert r_explicit.status_code == 200, r_explicit.text

    assert seen_verifiers == ["nli", "llm"]

