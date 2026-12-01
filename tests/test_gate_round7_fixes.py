"""Regression tests for #454 release-gate Round 7 fixes (#682-#687)."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi import HTTPException

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.config import Settings
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_audit import audit_memory
from cairnmind.memory.memory_egress import ASK, Gate
from cairnmind.memory.sensitivity import CONVERSATION_KINDS, source_sensitivity
from cairnmind.memory.snapshot_privacy import (
    TRANSCRIPT_SOURCE_KINDS,
    apply_snapshot_privacy,
    merge_snapshots,
)
from cairnmind.pal.path_spelling import ignores_case
from cairnmind.scip import ingest_walk
from cairnmind.scip.ignore_rules import (
    IgnoreMatcher,
    git_check_ignore,
    load_spec_file,
    match_specs,
)
from cairnmind.scip.ingest import current_source, index_project
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


def _sqlite_store(tmp_path: Path, name: str = "data") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.knowledge_agent = "disabled"
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Round 7 Fixture")
    _git(root, "config", "user.email", "round7@example.invalid")
    return root


class _DummyOllama:
    async def models(self):
        return {"models": []}

    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


def test_converted_transcript_stripped_in_team_snapshots_merged_and_audited(tmp_path: Path) -> None:
    """#682: converted_transcript belongs to TRANSCRIPT_SOURCE_KINDS across privacy export, merge, and audit."""
    assert "converted_transcript" in TRANSCRIPT_SOURCE_KINDS
    assert "converted_transcript" in CONVERSATION_KINDS

    store_a = _sqlite_store(tmp_path, name="store-a")
    store_b = _sqlite_store(tmp_path, name="store-b")
    try:
        repo_a = _init_repo(tmp_path / "repo-a")
        (repo_a / "app.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
        _git(repo_a, "add", "app.py")
        _git(repo_a, "commit", "-qm", "init")
        pid = store_a.add_project("conv-tr", repo_a)["id"]

        ref_tr = store_a.snapshot(
            pid,
            "external://conv/1",
            '{"role":"user","raw":"secret imported raw jsonl"}',
            "converted_transcript",
            {"normalized_text": "normalized transcript line", "raw_text": "raw transcript copy"},
        )
        unref_tr = store_a.snapshot(
            pid,
            "external://conv/2",
            '{"role":"user","raw":"unreferenced imported chat"}',
            "converted_transcript",
            {"normalized_text": "unreferenced normalized line"},
        )
        assert source_sensitivity(ref_tr) == "conversation"
        store_a.remember(pid, {"kind": "fact", "key": "f-conv", "content": "Decision from external session"}, [ref_tr["id"]])

        # 1. Team snapshot drops unreferenced converted_transcript and strips referenced one cleanly.
        mm_a = MemoryManager(store_a)
        team_snap = mm_a.snapshot(pid, repo_a, profile="team")
        assert team_snap["contains_transcripts"] is False
        team_manifest = json.loads(Path(team_snap["path"]).read_text(encoding="utf-8"))
        team_sources = [
            json.loads((Path(team_snap["path"]).parent / desc["path"]).read_text(encoding="utf-8"))
            for desc in team_manifest["objects"]["sources"]
        ]
        by_id = {row["id"]: row for row in team_sources}
        assert unref_tr["id"] not in by_id
        assert by_id[ref_tr["id"]]["content"] == ""
        assert by_id[ref_tr["id"]]["evidence_type"] == "transcript_ref_omitted"
        assert "normalized_text" not in (by_id[ref_tr["id"]].get("metadata") or {})
        assert "raw_text" not in (by_id[ref_tr["id"]].get("metadata") or {})

        # 2. Importing team snapshot + re-exporting works seamlessly.
        repo_b = _init_repo(tmp_path / "repo-b")
        (repo_b / "app.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
        _git(repo_b, "add", "app.py")
        _git(repo_b, "commit", "-qm", "init b")
        mm_b = MemoryManager(store_b)
        imp = mm_b.import_snapshot(team_snap["path"], repo_b)
        assert imp["status"] == "imported"
        assert mm_b.snapshot(pid, repo_b, profile="team")["status"] == "created"

        # 3. Merging unprofiled (raw converted_transcript) + team classifies merge as full/contains_transcripts.
        import shutil
        team_copy = tmp_path / "team_copy"
        auto_copy = tmp_path / "auto_copy"
        shutil.copytree(Path(team_snap["path"]).parent, team_copy)
        mm_a.snapshot(pid, repo_a)
        shutil.copytree(Path(team_snap["path"]).parent, auto_copy)
        merged = merge_snapshots(auto_copy / "manifest.json", team_copy / "manifest.json", tmp_path / "merged_out")
        assert merged["contains_transcripts"] is True
        assert merged["profile"] == "full"

        # 4. Direct privacy check & audit_memory distinguish clean team packages from unprofiled raw converted_transcript packages.
        raw_payload = {
            "sources": [dict(ref_tr)],
            "records": [{
                "id": "rec-1", "project_id": pid, "kind": "fact", "key": "k1",
                "content": "fact", "status": "proposed", "source_ids": [ref_tr["id"]], "metadata": {},
            }],
            "record_revisions": [], "plans": [], "plan_revisions": [], "nodes": [], "edges": [], "check_runs": [],
        }
        apply_snapshot_privacy(raw_payload, repo_a, profile="team")
        assert raw_payload["sources"][0]["content"] == ""
        assert raw_payload["sources"][0]["evidence_type"] == "transcript_ref_omitted"

        assert audit_memory(team_copy / "manifest.json")["findings"] == []
        auto_audit = audit_memory(auto_copy / "manifest.json")
        assert any(
            f["code"] == "contains_transcripts" and "raw transcript" in f["message"]
            for f in auto_audit["findings"]
        )
    finally:
        store_a.close()
        store_b.close()


def test_ignore_rules_case_insensitive_patterns_and_negations(tmp_path: Path) -> None:
    """#684: load_spec_file / match_specs and IgnoreMatcher / _files respect case-insensitivity without breaking ranges."""
    # Always verify unit-level case-insensitive spec compilation (including [Z-a] range & !negation).
    spec_file = tmp_path / ".cairnmindignore"
    spec_file.write_text("Secrets/\n!Secrets/Keep.txt\n[Z-a]*.tmp\n*.SECRET\n", encoding="utf-8", newline="\n")
    spec = load_spec_file(spec_file, ignore_case=True)
    assert spec is not None
    specs = {tmp_path: spec}
    assert match_specs(tmp_path, specs, "secrets/token.txt") is True
    assert match_specs(tmp_path, specs, "SECRETS", is_dir=True) is True
    assert match_specs(tmp_path, specs, "SECRETS/keep.txt") is False
    assert match_specs(tmp_path, specs, "key.secret") is True
    assert match_specs(tmp_path, specs, "a_file.TMP") is True

    # Nested directory negation must override root ignore even when queried with mismatched case.
    nested_dir = tmp_path / "Sub"
    nested_dir.mkdir()
    (nested_dir / ".cairnmindignore").write_text("!keep.log\n", encoding="utf-8", newline="\n")
    root_log_file = tmp_path / "root_only.cairnmindignore"
    root_log_file.write_text("*.log\n", encoding="utf-8", newline="\n")
    root_only_spec = load_spec_file(root_log_file, ignore_case=True)
    sub_neg_spec = load_spec_file(nested_dir / ".cairnmindignore", ignore_case=True)
    assert root_only_spec is not None and sub_neg_spec is not None
    nested_specs = {tmp_path: root_only_spec, nested_dir: sub_neg_spec}
    assert match_specs(tmp_path, nested_specs, "sub/drop.log", ignore_case=True) is True
    assert match_specs(tmp_path, nested_specs, "sub/KEEP.log", ignore_case=True) is False

    # On case-insensitive filesystems (macOS APFS / Windows NTFS), verify full end-to-end IgnoreMatcher + walk pruning.
    caseless_root = tmp_path / "caseless-repo"
    caseless_root.mkdir()
    if not ignores_case(caseless_root):
        return

    (caseless_root / ".cairnmindignore").write_text("secrets/\n*.secret\n*.log\n", encoding="utf-8", newline="\n")
    (caseless_root / ".gitignore").write_text("gitsec/\n*.gitsec\n", encoding="utf-8", newline="\n")
    (caseless_root / "Sub").mkdir()
    (caseless_root / "Sub" / ".cairnmindignore").write_text("!keep.log\n", encoding="utf-8", newline="\n")
    (caseless_root / "Sub" / "Keep.log").write_text("keep\n", encoding="utf-8", newline="\n")
    (caseless_root / "Sub" / "drop.log").write_text("drop\n", encoding="utf-8", newline="\n")
    (caseless_root / "SECRETS").mkdir()
    (caseless_root / "SECRETS" / "key.txt").write_text("k=1\n", encoding="utf-8", newline="\n")
    (caseless_root / "GITSEC").mkdir()
    (caseless_root / "GITSEC" / "g.txt").write_text("g=1\n", encoding="utf-8", newline="\n")
    (caseless_root / "token.SECRET").write_text("t=1\n", encoding="utf-8", newline="\n")
    (caseless_root / "a.GITSEC").write_text("a=1\n", encoding="utf-8", newline="\n")
    (caseless_root / "ok.py").write_text("OK = 1\n", encoding="utf-8", newline="\n")

    # Non-Git directory
    non_git_matcher = IgnoreMatcher(caseless_root)
    assert non_git_matcher.ignored_set(
        ["SECRETS/key.txt", "GITSEC/g.txt", "token.SECRET", "a.GITSEC", "sub/keep.log", "sub/drop.log", "ok.py"]
    ) == {
        "SECRETS/key.txt", "GITSEC/g.txt", "token.SECRET", "a.GITSEC", "sub/drop.log",
    }
    walked_nongit = {p.relative_to(caseless_root).as_posix() for p in ingest_walk._files(caseless_root)}
    assert walked_nongit == {".cairnmindignore", ".gitignore", "Sub/.cairnmindignore", "Sub/Keep.log", "ok.py"}

    # Git worktree
    _git(caseless_root, "init", "-q", "-b", "main")
    git_matcher = IgnoreMatcher(caseless_root)
    assert git_matcher.ignored_set(["SECRETS/key.txt", "token.SECRET", "sub/keep.log", "sub/drop.log", "ok.py"]) == {
        "SECRETS/key.txt", "token.SECRET", "sub/drop.log",
    }
    walked_git = [p.relative_to(caseless_root).as_posix() for p in ingest_walk._files(caseless_root)]
    assert "SECRETS/key.txt" not in walked_git
    assert "token.SECRET" not in walked_git
    assert "GITSEC/g.txt" not in walked_git
    assert "a.GITSEC" not in walked_git
    assert "ok.py" in walked_git


def test_ignore_rules_unicode_nfc_nfd_normalization(tmp_path: Path) -> None:
    """#685: Unicode NFC/NFD normalization matches ignore rules consistently on unit helpers and macOS VFS."""
    nfc_name = unicodedata.normalize("NFC", "caf\u00e9.txt")
    nfd_name = unicodedata.normalize("NFD", "caf\u00e9.txt")
    nfd_pattern = unicodedata.normalize("NFD", "na\u00efve.txt")
    nfc_query = unicodedata.normalize("NFC", "na\u00efve.txt")

    spec_file = tmp_path / ".cairnmindignore"
    spec_file.write_text(f"{nfc_name}\n{nfd_pattern}\n", encoding="utf-8", newline="\n")
    spec = load_spec_file(spec_file, normalize_nfc=True)
    assert spec is not None
    specs = {tmp_path: spec}
    assert match_specs(tmp_path, specs, nfd_name, normalize_nfc=True) is True
    assert match_specs(tmp_path, specs, nfc_query, normalize_nfc=True) is True

    # Nested NFD directory negation must override root ignore even when queried in NFC.
    nfd_dir_name = unicodedata.normalize("NFD", "caf\u00e9_sub")
    nfc_dir_name = unicodedata.normalize("NFC", "caf\u00e9_sub")
    nfd_sub = tmp_path / nfd_dir_name
    nfd_sub.mkdir()
    root_log = tmp_path / "unicode_root_logs.ignore"
    root_log.write_text("*.log\n", encoding="utf-8", newline="\n")
    (nfd_sub / ".cairnmindignore").write_text("!keep.log\n", encoding="utf-8", newline="\n")
    root_log_spec = load_spec_file(root_log, normalize_nfc=True)
    nfd_sub_spec = load_spec_file(nfd_sub / ".cairnmindignore", normalize_nfc=True)
    assert root_log_spec is not None and nfd_sub_spec is not None
    nfd_nested_specs = {tmp_path: root_log_spec, nfd_sub: nfd_sub_spec}
    assert match_specs(tmp_path, nfd_nested_specs, f"{nfc_dir_name}/drop.log", normalize_nfc=True) is True
    assert match_specs(tmp_path, nfd_nested_specs, f"{nfc_dir_name}/keep.log", normalize_nfc=True) is False

    if sys.platform != "darwin":
        return

    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "mac-repo")
        cm_nfc = unicodedata.normalize("NFC", "cm_caf\u00e9.txt")
        cm_nfd = unicodedata.normalize("NFD", "cm_caf\u00e9.txt")
        git_nfc = unicodedata.normalize("NFC", "git_caf\u00e9.txt")
        git_nfd = unicodedata.normalize("NFD", "git_caf\u00e9.txt")
        nfd_pat = unicodedata.normalize("NFD", "nfdpat_caf\u00e9.txt")
        nfc_file = unicodedata.normalize("NFC", "nfdpat_caf\u00e9.txt")

        (repo / ".cairnmindignore").write_text(f"{cm_nfc}\n*.log\n", encoding="utf-8", newline="\n")
        (repo / ".gitignore").write_text(f"{git_nfc}\n{nfd_pat}\n", encoding="utf-8", newline="\n")
        (repo / cm_nfd).write_text("cm secret\n", encoding="utf-8", newline="\n")
        (repo / git_nfd).write_text("git secret\n", encoding="utf-8", newline="\n")
        (repo / nfc_file).write_text("nfd pattern secret\n", encoding="utf-8", newline="\n")
        nested_nfd = repo / nfd_dir_name
        nested_nfd.mkdir()
        (nested_nfd / ".cairnmindignore").write_text("!keep.log\n", encoding="utf-8", newline="\n")
        (nested_nfd / "keep.log").write_text("keep\n", encoding="utf-8", newline="\n")
        (nested_nfd / "drop.log").write_text("drop\n", encoding="utf-8", newline="\n")
        (repo / "ok.py").write_text("OK = 1\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".cairnmindignore", ".gitignore", "ok.py")
        _git(repo, "commit", "-qm", "init")

        hits = git_check_ignore(repo, [git_nfd, nfc_file, "ok.py"])
        assert hits == {git_nfd, nfc_file}

        matcher = IgnoreMatcher(repo)
        assert matcher.ignored_set(
            [cm_nfd, git_nfd, nfc_file, f"{nfc_dir_name}/keep.log", f"{nfc_dir_name}/drop.log", "ok.py"]
        ) == {cm_nfd, git_nfd, nfc_file, f"{nfc_dir_name}/drop.log"}
        walked_nfc = {unicodedata.normalize("NFC", p.relative_to(repo).as_posix()) for p in ingest_walk._files(repo)}
        assert walked_nfc == {
            ".cairnmindignore",
            ".gitignore",
            f"{nfc_dir_name}/.cairnmindignore",
            f"{nfc_dir_name}/keep.log",
            "ok.py",
        }

        proj = store.add_project("unicode-ign", repo)
        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=True)
        for hidden in (cm_nfd, git_nfd, nfc_file):
            with pytest.raises(HTTPException) as exc:
                adapter.file_context(hidden, 1, 5, proj["id"])
            assert exc.value.status_code == 403
    finally:
        store.close()


@contextmanager
def _with_ask_gate(gate: Gate):
    token = ASK.set(gate)
    try:
        yield gate
    finally:
        ASK.reset(token)


def test_retriever_graph_filters_held_edge_source_id_under_ask_gate(tmp_path: Path) -> None:
    """#686: Retriever.graph filters held edge source_ids under ASK and never crashes KnowledgeAgent._tool('graph')."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        (repo / "doc.md").write_text("# Postgres architecture\nUses ACID transactions.\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "init")

        proj = store.add_project("graph-gate", repo)
        pid = proj["id"]
        index_project(store, pid)
        doc_src = next(s for s in store.find("sources", {"project_id": pid, "is_current": True}) if s["uri"].endswith("doc.md"))
        tr_src = store.snapshot(pid, "conversation://secret-chat", "Secret chat content about Postgres", "transcript")

        # Two unheld nodes connected by an edge whose source_id points to the held transcript source.
        store.upsert_node({"id": "custom:n1", "project_id": pid, "kind": "custom", "label": "Postgres Engine", "source_id": doc_src["id"]})
        store.upsert_node({"id": "custom:n2", "project_id": pid, "kind": "custom", "label": "WAL Module", "source_id": doc_src["id"]})
        store.upsert_edge({
            "id": "edge:held",
            "project_id": pid,
            "from_id": "custom:n1",
            "to_id": "custom:n2",
            "kind": "relates_to",
            "source_id": tr_src["id"],
            "status": "confirmed",
        })

        agent = KnowledgeAgent(store, store.settings, _DummyOllama())
        gate = Gate(store, frozenset({"conversation", "third_party"}))
        with _with_ask_gate(gate):
            graph = agent.retriever.graph(pid, "Postgres", 24, worktree=str(repo))
            assert graph["truncated"] is True
            assert all(e.get("id") != "edge:held" for e in graph["edges"])
            assert all(s.get("id") != tr_src["id"] for s in graph["sources"])
            assert tr_src["id"] in gate.sources

            ev: dict = {}
            tool_out = asyncio.run(agent._tool("graph", {"query": "Postgres"}, pid, ev, worktree=str(repo)))
            assert all(s.get("id") != tr_src["id"] for s in tool_out["sources"])
            assert tr_src["id"] not in ev
    finally:
        store.close()


def test_current_source_refuses_newly_ignored_unchanged_file_and_caches_in_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#687: adding a file to .cairnmindignore/.gitignore without modifying it invalidates current_source and caches IgnoreMatcher."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        sec = repo / "secret_notes.py"
        keep = repo / "keep.py"
        sec.write_text("TOKEN = 'secret'\n", encoding="utf-8", newline="\n")
        keep.write_text("VAL = 1\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "init")

        proj = store.add_project("ign-fresh", repo)
        pid = proj["id"]
        index_project(store, pid)
        src_sec = next(s for s in store.find("sources", {"project_id": pid, "is_current": True}) if s["uri"].endswith("secret_notes.py"))
        src_keep = next(s for s in store.find("sources", {"project_id": pid, "is_current": True}) if s["uri"].endswith("keep.py"))

        # Add secret_notes.py to .cairnmindignore WITHOUT editing secret_notes.py bytes on disk.
        (repo / ".cairnmindignore").write_text("secret_notes.py\n", encoding="utf-8", newline="\n")

        agent = KnowledgeAgent(store, store.settings, _DummyOllama())
        init_count = 0
        orig_init = IgnoreMatcher.__init__

        def counting_init(self, root: Path) -> None:
            nonlocal init_count
            init_count += 1
            orig_init(self, root)

        monkeypatch.setattr(IgnoreMatcher, "__init__", counting_init)

        scope = agent._check_scope(pid, worktree=str(repo))
        cur_sec = current_source(store, src_sec["id"], scope=scope)
        cur_keep = current_source(store, src_keep["id"], scope=scope)
        assert cur_sec["is_current"] is False
        assert "no longer indexed" in cur_sec.get("freshness_warning", "").lower()
        assert cur_keep["is_current"] is True
        # IgnoreMatcher cached per root inside CheckScope across multiple file checks.
        assert init_count == 1

        with pytest.raises(ValueError, match="cannot be verified"):
            agent._source(src_sec["id"], pid, {}, worktree=str(repo), current=True, scope=scope)
    finally:
        store.close()
