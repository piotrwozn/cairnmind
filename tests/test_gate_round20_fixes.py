"""Release-gate Round 20 regression tests (#748)."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.vcr import VcrOllama, deterministic_uuid4
from cairnmind.config import Settings
from cairnmind.scip import ignore_rules, ingest_walk, scip_registry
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
# #748: VCR sticky session bindings across _compact_repair & _support_gate
# ---------------------------------------------------------------------------


class _GraphRepairStub:
    """Calls `graph`, emits an invalid citation citing bare node ID triggering `_compact_repair`, then repairs echoing it."""

    def __init__(self) -> None:
        self.settings = None
        self.discovery_turn = 0
        self.seen_node_id = ""
        self.seen_source_id = ""
        self.support_calls = 0
        self.names_calls = 0

    async def model_identity(self, name: str) -> str:
        return f"{name}@sha256:{'a' * 64}"

    async def model_digest(self, name: str) -> str | None:
        return "sha256:" + "a" * 64

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.5, 0.5] for _ in texts]

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, **kwargs) -> dict:
        fmt = (kwargs.get("format") or {}).get("properties") or {}
        if "supported" in fmt:
            self.support_calls += 1
            return {"message": {"content": json.dumps({"reason": f"verified {self.seen_node_id}", "supported": True})}}
        if "names" in fmt:
            self.names_calls += 1
            return {"message": {"content": json.dumps({"names": [{"name": "RETRY", "stated": True}]})}}
        payload = json.loads(messages[-1]["content"])
        if isinstance(payload, dict) and "instruction" in payload and "draft" in payload:
            # Repair response intentionally echoes bare graph node ID alongside valid source citation.
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "answer": f"Node {self.seen_node_id} helper_fn returns RETRY (5).",
                            "citations": [
                                {"source_id": self.seen_source_id, "quote": "def helper_fn():\n    return RETRY"}
                            ],
                            "unknowns": [],
                        }
                    )
                }
            }
        self.discovery_turn += 1
        if self.discovery_turn == 1:
            return {"message": {"content": "", "tool_calls": [{"function": {"name": "graph", "arguments": {"query": "helper_fn"}}}]}}
        sym = next(n for n in payload["nodes"] if n["kind"] == "symbol" and n.get("label") == "helper_fn")
        self.seen_node_id = sym["id"]
        self.seen_source_id = payload["sources"][0]["id"]
        return {
            "message": {
                "content": json.dumps(
                    {
                        "answer": f"Node {self.seen_node_id} returns RETRY.",
                        "citations": [{"source_id": self.seen_node_id, "quote": "def helper_fn():\n    return RETRY"}],
                        "unknowns": [],
                    }
                )
            }
        }


class _GraphSupportGateStub:
    """Calls `graph`, emits a valid answer mentioning bare graph node ID -> hits `support` and `names` gates."""

    def __init__(self) -> None:
        self.settings = None
        self.discovery_turn = 0
        self.seen_node_id = ""
        self.support_calls = 0
        self.names_calls = 0

    async def model_identity(self, name: str) -> str:
        return f"{name}@sha256:{'a' * 64}"

    async def model_digest(self, name: str) -> str | None:
        return "sha256:" + "a" * 64

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.5, 0.5] for _ in texts]

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, **kwargs) -> dict:
        fmt = (kwargs.get("format") or {}).get("properties") or {}
        if "supported" in fmt:
            self.support_calls += 1
            return {"message": {"content": json.dumps({"reason": f"supported node {self.seen_node_id}", "supported": True})}}
        if "names" in fmt:
            self.names_calls += 1
            return {"message": {"content": json.dumps({"names": [{"name": "RETRY", "stated": True}]})}}
        self.discovery_turn += 1
        if self.discovery_turn == 1:
            return {"message": {"content": "", "tool_calls": [{"function": {"name": "graph", "arguments": {"query": "helper_fn"}}}]}}
        graph_out = json.loads(messages[-1]["content"])
        sym = next(n for n in graph_out["nodes"] if n["kind"] == "symbol" and n.get("label") == "helper_fn")
        src = graph_out["sources"][0]
        self.seen_node_id = sym["id"]
        return {
            "message": {
                "content": json.dumps(
                    {
                        "answer": f"helper_fn ({self.seen_node_id}) returns RETRY (5).",
                        "citations": [{"source_id": src["id"], "quote": "def helper_fn():\n    return RETRY"}],
                        "unknowns": [],
                    }
                )
            }
        }


def test_vcr_repair_and_support_gate_rebind_bare_graph_ids_across_eval_roots(tmp_path: Path) -> None:
    roots = [
        tmp_path / "rec" / "cairnmind-repo-eval-11111111" / "repo",
        tmp_path / "replay" / "deep" / "dir" / "cairnmind-repo-eval-22222222" / "repo",
    ]
    for label, stub_factory in [("repair", _GraphRepairStub), ("support", _GraphSupportGateStub)]:
        cassette = tmp_path / f"{label}_gate.json"
        answers: list[str] = []
        observed_ids: list[str] = []
        for mode, repo in zip(["record", "replay"], roots, strict=True):
            if not repo.exists():
                repo.mkdir(parents=True)
                (repo / "a.py").write_text("RETRY = 5\ndef helper_fn():\n    return RETRY\n", encoding="utf-8")
            st = Settings(
                data_dir=tmp_path / f"data_{label}_{mode}",
                storage_backend="sqlite",
                chat_model="m",
                embedding_model="e",
            )
            with deterministic_uuid4("seed"):
                store = Store(st.data_dir, settings=st)
                try:
                    proj = store.add_project("p", repo)
                    index_project(store, proj["id"])
                    sym_row = store.find_one("nodes", [])
                    assert sym_row is not None
                    stub = stub_factory()
                    ollama = VcrOllama.record(stub, cassette) if mode == "record" else VcrOllama.replay(cassette)
                    res = asyncio.run(KnowledgeAgent(store, st, ollama=ollama).ask(proj["id"], "How does helper_fn work?"))
                    assert res["status"] == "complete"
                    assert res["diagnostics"]["code"] == "ok"
                    answers.append(res["answer"])
                    if mode == "record":
                        observed_ids.append(stub.seen_node_id)
                        ollama.save()
                    else:
                        # Compute the replay repo's symbol node ID independently to verify rebinding.
                        replay_sym = next(
                            row["id"]
                            for row in store.find("nodes", [])
                            if row.get("kind") == "symbol" and row.get("label") == "helper_fn"
                        )
                        observed_ids.append(replay_sym)
                        assert ollama.replay_hits >= 4
                finally:
                    store.close()
        assert observed_ids[0] != observed_ids[1]
        assert observed_ids[1] in answers[1]
        assert observed_ids[0] not in answers[1]


# ---------------------------------------------------------------------------
# #748: Unclosed bracket gitignore, git/info/exclude max_files, and case-fold
# ---------------------------------------------------------------------------


def test_unclosed_bracket_gitignore_and_info_exclude_max_files_parity(tmp_path: Path) -> None:
    repo = tmp_path / "bracket_git"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
    (repo / ".gitignore").write_text("a[b*.c\na\\[c*.c\n", encoding="utf-8", newline="\n")
    (repo / "a[b1.c").write_text("int ok(void) { return 1; }\n", encoding="utf-8")
    (repo / "a[c1.go").write_text("package main\n", encoding="utf-8")
    (repo / "a[c1.c").write_text("int dropped(void) { return 0; }\n", encoding="utf-8")

    git_expected = _git_untracked(repo)
    assert git_expected == {".gitignore", "a[b1.c", "a[c1.go"}
    assert _walked_rel(repo) == git_expected
    matcher = IgnoreMatcher(repo)
    assert not matcher.is_ignored("a[b1.c")
    assert matcher.is_ignored("a[c1.c")
    assert [item["language"] for item in detect_project_languages(repo)] == ["go", "c"]

    plain = tmp_path / "bracket_plain"
    plain.mkdir()
    for rel in (".gitignore", "a[b1.c", "a[c1.go", "a[c1.c"):
        (plain / rel).write_text((repo / rel).read_text(encoding="utf-8"), encoding="utf-8")
    assert _walked_rel(plain) == git_expected
    assert detect_project_languages(plain) == detect_project_languages(repo)

    # .git/info/exclude files must not consume max_files budget before valid source files in detect_project_languages.
    excl_repo = tmp_path / "exclude_budget"
    excl_repo.mkdir()
    subprocess.run(["git", "-C", str(excl_repo), "init", "--quiet"], check=True)
    exclude_file = excl_repo / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text("00_ignored_*.txt\n", encoding="utf-8", newline="\n")
    for idx in range(6):
        (excl_repo / f"00_ignored_{idx}.txt").write_text("noise\n", encoding="utf-8")
    (excl_repo / "99_main.go").write_text("package main\n", encoding="utf-8")
    assert [item["language"] for item in detect_project_languages(excl_repo, max_files=3)] == ["go"]


def test_case_insensitive_ignore_filenames_and_git_dir_pruning(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "ci_root"
    root.mkdir()
    (root / ".CAIRNMINDIGNORE").write_text("*.secret\n*.go\n", encoding="utf-8", newline="\n")
    (root / "a.secret").write_text("top-secret\n", encoding="utf-8")
    (root / "app.go").write_text("package main\n", encoding="utf-8")
    (root / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
    git_upper = root / ".GIT"
    git_upper.mkdir()
    (git_upper / ".cairnmindignore").write_text("*.c\n", encoding="utf-8", newline="\n")

    # Simulate case-insensitive filesystem behavior deterministically across macOS/Linux/Windows.
    monkeypatch.setattr(ignore_rules, "ignores_case", lambda _p: True)
    monkeypatch.setattr(ingest_walk, "ignores_case", lambda _p: True)
    monkeypatch.setattr(scip_registry, "ignores_case", lambda _p: True)

    walked = _walked_rel(root)
    assert walked == {".CAIRNMINDIGNORE", "main.c"}
    assert [item["language"] for item in detect_project_languages(root)] == ["c"]

    matcher = IgnoreMatcher(root)
    assert matcher.is_ignored("a.secret")
    assert matcher.is_ignored("app.go")
    assert not matcher.is_ignored("main.c")
    assert all(part.casefold() != ".git" for p in matcher._cairnmind_specs for part in p.parts)
