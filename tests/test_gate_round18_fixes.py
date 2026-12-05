"""Release-gate Round 18 regression tests (#746)."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.vcr import VcrOllama, deterministic_uuid4, request_key
from cairnmind.config import Settings
from cairnmind.scip import ingest_walk
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest import index_project
from cairnmind.scip.scip_registry import detect_project_languages
from cairnmind.store import Store


def _git_untracked(repo: Path) -> set[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard"],
        check=True,
        capture_output=True,
        text=True,
    )
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _walked_rel(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in ingest_walk._files(root)}


# ---------------------------------------------------------------------------
# #746: Trailing /** ignore parity across walk, IgnoreMatcher, and language scan
# ---------------------------------------------------------------------------


def test_trailing_glob_negation_parity_matches_git_and_non_git(tmp_path: Path) -> None:
    git_repo = tmp_path / "git_repo"
    git_repo.mkdir()
    subprocess.run(["git", "-C", str(git_repo), "init", "--quiet"], check=True)
    (git_repo / ".gitignore").write_text(
        "logs/**\n"
        "!logs/.gitkeep\n"
        "!logs/keep.go\n"
        "!logs/nested/unopened.rb\n"
        "!logs/reopened/\n"
        "!logs/reopened/kept.rs\n"
        "blocked/\n"
        "!blocked/.gitkeep\n",
        encoding="utf-8",
        newline="\n",
    )
    for rel, body in {
        "app.py": "VALUE = 1\n",
        "logs/.gitkeep": "keep\n",
        "logs/keep.go": "package main\nfunc main() {}\n",
        "logs/app.log": "secret\n",
        "logs/nested/unopened.rb": "IGNORED = true\n",
        "logs/reopened/kept.rs": "pub fn kept() -> i32 { 1 }\n",
        "logs/reopened/drop.txt": "drop\n",
        "blocked/.gitkeep": "blocked\n",
    }.items():
        target = git_repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8", newline="\n")

    git_expected = _git_untracked(git_repo)
    assert git_expected == {
        ".gitignore",
        "app.py",
        "logs/.gitkeep",
        "logs/keep.go",
        "logs/reopened/kept.rs",
    }
    walked = _walked_rel(git_repo)
    assert walked == git_expected

    matcher = IgnoreMatcher(git_repo)
    all_rels = sorted(
        p.relative_to(git_repo).as_posix()
        for p in git_repo.rglob("*")
        if p.is_file() and ".git" not in p.parts
    )
    assert set(all_rels) - matcher.ignored_set(all_rels) == git_expected

    langs = {item["language"]: item for item in detect_project_languages(git_repo)}
    assert set(langs) == {"go", "rust"}
    assert langs["go"]["files"] == 1
    assert langs["rust"]["files"] == 1

    # Same behavior when root is NOT a Git repo (pathspec fallback in IgnoreMatcher).
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    (non_git / ".gitignore").write_text((git_repo / ".gitignore").read_text(encoding="utf-8"), encoding="utf-8")
    for rel in all_rels:
        if rel == ".gitignore":
            continue
        dst = non_git / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((git_repo / rel).read_text(encoding="utf-8"), encoding="utf-8")
    assert _walked_rel(non_git) == git_expected
    plain_matcher = IgnoreMatcher(non_git)
    assert set(all_rels) - plain_matcher.ignored_set(all_rels) == git_expected
    assert detect_project_languages(non_git) == detect_project_languages(git_repo)


def test_cairnmindignore_trailing_glob_negation_parity(tmp_path: Path) -> None:
    repo = tmp_path / "cm_repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
    (repo / ".cairnmindignore").write_text("generated/**\n!generated/schema.py\n", encoding="utf-8", newline="\n")
    (repo / "generated").mkdir()
    (repo / "generated" / "schema.py").write_text("SCHEMA = 1\n", encoding="utf-8")
    (repo / "generated" / "dump.py").write_text("DUMP = 1\n", encoding="utf-8")

    walked = _walked_rel(repo)
    assert walked == {".cairnmindignore", "generated/schema.py"}
    matcher = IgnoreMatcher(repo)
    assert not matcher.is_ignored("generated/schema.py")
    assert matcher.is_ignored("generated/dump.py")


# ---------------------------------------------------------------------------
# #746: VCR record/replay ID binding for definition citations & graph seeds
# ---------------------------------------------------------------------------


class _DefCitationStub:
    def __init__(self) -> None:
        self.settings = None

    async def model_identity(self, name: str) -> str:
        return f"{name}@sha256:{'a' * 64}"

    async def model_digest(self, name: str) -> str | None:
        return "sha256:" + "a" * 64

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.5, 0.5] for _ in texts]

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, **kwargs) -> dict:
        fmt = (kwargs.get("format") or {}).get("properties") or {}
        if "supported" in fmt:
            return {"message": {"content": json.dumps({"reason": "ok", "supported": True})}}
        if "names" in fmt:
            return {"message": {"content": json.dumps({"names": [{"name": "DEFAULT_RETRY_LIMIT", "stated": True}]})}}
        payload = json.loads(messages[-1]["content"])
        defn = next(i for i in payload["initial_evidence"] if str(i.get("id", "")).startswith("definition:"))
        return {
            "message": {
                "content": json.dumps(
                    {
                        "answer": "DEFAULT_RETRY_LIMIT is 5.",
                        "citations": [{"source_id": defn["id"], "quote": "DEFAULT_RETRY_LIMIT = 5"}],
                        "unknowns": [],
                    }
                )
            }
        }


class _GraphContinuationStub:
    def __init__(self, *, use_file_node: bool, json_string_args: bool) -> None:
        self.settings = None
        self.turn = 0
        self.use_file_node = use_file_node
        self.json_string_args = json_string_args

    def _call(self, query: str) -> dict:
        args: dict | str = {"query": query}
        if self.json_string_args:
            args = json.dumps(args)
        return {"function": {"name": "graph", "arguments": args}}

    async def model_identity(self, name: str) -> str:
        return f"{name}@sha256:{'a' * 64}"

    async def model_digest(self, name: str) -> str | None:
        return "sha256:" + "a" * 64

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.5, 0.5] for _ in texts]

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, **kwargs) -> dict:
        fmt = (kwargs.get("format") or {}).get("properties") or {}
        if "supported" in fmt:
            return {"message": {"content": json.dumps({"reason": "ok", "supported": True})}}
        if "names" in fmt:
            return {"message": {"content": json.dumps({"names": []})}}
        self.turn += 1
        if self.turn == 1:
            return {"message": {"content": "", "tool_calls": [self._call("helper_fn")]}}
        if self.turn == 2:
            graph_out = json.loads(messages[-1]["content"])
            want_kind = "file" if self.use_file_node else "symbol"
            node = next(n for n in graph_out["nodes"] if n["kind"] == want_kind)
            return {"message": {"content": "", "tool_calls": [self._call(node["id"])]}}
        graph_out = json.loads(messages[-1]["content"])
        assert graph_out["nodes"]
        assert graph_out["edges"]
        src = next(s for s in graph_out["sources"] if "helper_fn" in s["uri"] or s["uri"].endswith("a.py"))
        return {
            "message": {
                "content": json.dumps(
                    {
                        "answer": "helper_fn returns RETRY (5).",
                        "citations": [{"source_id": src["id"], "quote": "def helper_fn():\n    return RETRY"}],
                        "unknowns": [],
                    }
                )
            }
        }


def test_vcr_definition_citation_replays_across_different_eval_roots(tmp_path: Path) -> None:
    cassette = tmp_path / "def_citation.json"
    roots = [
        tmp_path / "rec" / "cairnmind-repo-eval-11111111" / "repo",
        tmp_path / "replay" / "deeper" / "path" / "cairnmind-repo-eval-22222222" / "repo",
    ]
    for mode, repo in zip(["record", "replay"], roots, strict=True):
        (repo / "docs").mkdir(parents=True)
        for idx in range(1, 10):
            (repo / "docs" / f"note{idx}.md").write_text(
                f"What is the value of DEFAULT_RETRY_LIMIT note {idx}?\n", encoding="utf-8"
            )
        (repo / "constants.py").write_text("DEFAULT_RETRY_LIMIT = 5\n", encoding="utf-8")
        st = Settings(
            data_dir=tmp_path / f"data_{mode}",
            storage_backend="sqlite",
            chat_model="m",
            embedding_model="e",
        )
        with deterministic_uuid4("seed"):
            store = Store(st.data_dir, settings=st)
            try:
                proj = store.add_project("p", repo)
                index_project(store, proj["id"])
                ollama = (
                    VcrOllama.record(_DefCitationStub(), cassette)
                    if mode == "record"
                    else VcrOllama.replay(cassette)
                )
                res = asyncio.run(KnowledgeAgent(store, st, ollama=ollama).ask(proj["id"], "What is the value of DEFAULT_RETRY_LIMIT?"))
                assert res["status"] == "complete"
                assert res["diagnostics"]["code"] == "ok"
                if mode == "record":
                    ollama.save()
                else:
                    assert ollama.replay_hits >= 2
            finally:
                store.close()

    cass_raw = cassette.read_text(encoding="utf-8")
    assert "definition:<VCR_DEF_1>" in cass_raw


@pytest.mark.parametrize(
    ("use_file_node", "json_string_args"),
    [
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    ],
)
def test_vcr_graph_node_continuation_replays_across_different_eval_roots(
    tmp_path: Path, use_file_node: bool, json_string_args: bool
) -> None:
    cassette = tmp_path / f"graph_{int(use_file_node)}_{int(json_string_args)}.json"
    roots = [
        tmp_path / "rec" / "cairnmind-repo-eval-11111111" / "repo",
        tmp_path / "replay" / "much" / "longer" / "cairnmind-repo-eval-22222222" / "repo",
    ]
    for mode, repo in zip(["record", "replay"], roots, strict=True):
        repo.mkdir(parents=True)
        (repo / "a.py").write_text("RETRY = 5\ndef helper_fn():\n    return RETRY\n", encoding="utf-8")
        (repo / "b.py").write_text("from a import helper_fn\ndef caller_fn():\n    return helper_fn()\n", encoding="utf-8")
        st = Settings(
            data_dir=tmp_path / f"data_{mode}_{int(use_file_node)}_{int(json_string_args)}",
            storage_backend="sqlite",
            chat_model="m",
            embedding_model="e",
        )
        with deterministic_uuid4("seed"):
            store = Store(st.data_dir, settings=st)
            try:
                proj = store.add_project("p", repo)
                index_project(store, proj["id"])
                ollama = (
                    VcrOllama.record(
                        _GraphContinuationStub(use_file_node=use_file_node, json_string_args=json_string_args),
                        cassette,
                    )
                    if mode == "record"
                    else VcrOllama.replay(cassette)
                )
                res = asyncio.run(KnowledgeAgent(store, st, ollama=ollama).ask(proj["id"], "How does helper_fn work?"))
                assert res["status"] == "complete"
                assert res["diagnostics"]["code"] == "ok"
                if mode == "record":
                    ollama.save()
                else:
                    assert ollama.replay_hits >= 3
            finally:
                store.close()


def test_request_key_without_vcr_tokens_stays_stable() -> None:
    payload = {"messages": [{"role": "user", "content": "plain question without hashes"}]}
    assert request_key("chat", payload) == request_key("chat", dict(payload))
