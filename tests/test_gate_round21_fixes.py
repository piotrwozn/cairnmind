"""Release-gate Round 21 regression tests (#749, #750)."""
from __future__ import annotations

import json
import subprocess
import unicodedata
from pathlib import Path

from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.pulse import run_pulse
from cairnmind.memory.quote_healing import heal_project_quotes
from cairnmind.scip import ingest_walk
from cairnmind.scip.ignore_rules import IgnoreMatcher, load_spec_file
from cairnmind.scip.ingest import index_project
from cairnmind.scip.scip_ingest import apply_scip_index
from cairnmind.scip.scip_proto import (
    ROLE_DEFINITION,
    ROLE_IMPORT,
    ROLE_READ_ACCESS,
    ScipDocument,
    ScipIndex,
    ScipMetadata,
    ScipOccurrence,
    ScipSymbolInfo,
    ScipToolInfo,
    encode_scip_index,
)
from cairnmind.scip.scip_registry import detect_project_languages
from cairnmind.storage.storage_query import db_find_one, db_update_where, eq
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


class _NoInference:
    async def models(self) -> dict:
        return {"models": []}

    async def chat(self, *args, **kwargs):
        raise AssertionError("No LLM chat call expected")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.5, 0.5] for _ in texts]


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# #749: Prioritize healed quote_ref / current sources across UI, pulse, & search
# ---------------------------------------------------------------------------


def test_healed_claim_provenance_verified_across_ui_pulse_and_search(tmp_path: Path) -> None:
    quote = "def verify_token(tok: str) -> bool:\n    return len(tok) == 64"
    old_body = f"MAX_ATTEMPTS = 5\n\n{quote}\n"
    shifted_body = f"# module doc\n# shift line 1\n# shift line 2\nMAX_ATTEMPTS = 5\n\n{quote}\n"

    for scenario in ("rename_shift", "same_file_shift"):
        repo = tmp_path / f"repo_{scenario}"
        _init_git_repo(repo, {"auth.py": old_body})
        data_dir = tmp_path / f"data_{scenario}"
        settings = Settings(data_dir=data_dir, storage_backend="sqlite")
        settings.save()
        store = Store(data_dir, settings=settings)
        try:
            proj = store.add_project(f"p-{scenario}", repo)
            pid = proj["id"]
            index_project(store, pid)

            src_init = db_find_one(store, "sources", [eq("project_id", pid), eq("is_current", True)])
            assert src_init is not None
            created = store.remember(
                pid,
                {
                    "kind": "decision",
                    "key": "verify-fn",
                    "content": "verify_token checks 64-char length",
                    "metadata": {"evidence": quote},
                },
                [src_init["id"]],
            )
            rec_id = created["id"]
            old_source_id = src_init["id"]

            if scenario == "rename_shift":
                _git(repo, "mv", "auth.py", "pkg_auth.py")
                new_rel = "pkg_auth.py"
            else:
                new_rel = "auth.py"
            (repo / new_rel).write_text(shifted_body, encoding="utf-8", newline="\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "refactor and shift")
            index_project(store, pid)

            healed = heal_project_quotes(store, pid, dry_run=False)
            assert healed["status"] == "completed"
            assert len(healed["healed"]) == 1

            rec_after = db_find_one(store, "records", {"id": rec_id})
            assert rec_after is not None
            qref = rec_after["metadata"]["quote_ref"]
            assert qref["status"] == "healed"
            new_source_id = qref["source_id"]
            assert new_source_id != old_source_id

            ev = evidence_states(store, pid, [rec_after], quotes=True)
            assert ev[rec_id]["evidence_state"] == "anchored"

            adapter = LiveUiAdapter(store, settings, UiEventBus())
            snap = adapter.snapshot(pid)
            claim = next(c for c in snap["claims"] if c["id"] == rec_id)
            assert claim["provenance_status"] == "VERIFIED"
            assert claim["drift_kind"] == "MATCH"
            assert claim["source_path"] == new_rel
            assert claim["line_start"] == qref["line_start"] == 6
            assert claim["line_end"] == qref["line_end"] == 7
            assert claim["recorded_sha256"]
            assert claim["recorded_sha256"] == claim["current_disk_sha256"]

            drift = adapter.drift_monitor(project_arg=pid)
            assert drift["drift_items"] == []

            rev = adapter.reverify(project_arg=pid)
            assert rev["stale_claims"] == 0
            assert rev["verified_claims"] == 1

            versions = adapter.get_versions("claim", rec_id, project_arg=pid)
            assert len(versions["versions"]) >= 2
            v1_snap = versions["versions"][0]["snapshot"]
            v2_snap = versions["versions"][-1]["snapshot"]
            assert v1_snap["source_path"] == "auth.py"
            assert v2_snap["source_path"] == new_rel
            assert v2_snap["line_start"] == 6
            assert v2_snap["line_end"] == 7
            assert v2_snap["recorded_sha256"] == claim["recorded_sha256"]

            pulse_res = run_pulse(settings, pid, store=store)
            assert pulse_res["status"] == "healthy"
            assert pulse_res["drift_files"] == []

            # FTS record hit returns the healed file source rather than superseded source_ids[0].
            search_hits = Retriever(store, settings, _NoInference()).search(pid, "verify_token 64-char", limit=5)
            rec_hit = next(h for h in search_hits if h.get("record_id") == rec_id)
            assert rec_hit["source_id"] == new_source_id
            assert rec_hit["sha256"] == claim["recorded_sha256"]

            # Subsequent unhealed edit must still trigger drift in run_pulse.
            (repo / new_rel).write_text(shifted_body + "\n# dirty\n", encoding="utf-8", newline="\n")
            dirty_pulse = run_pulse(settings, pid, store=store)
            assert dirty_pulse["status"] == "drift"
            assert new_rel in dirty_pulse["drift_files"]
        finally:
            store.close()


def test_healed_secondary_worktree_claim_routes_file_context_to_new_root(tmp_path: Path) -> None:
    quote = "RETRY_MODE = 'strict'"
    wt_a = tmp_path / "wt_a"
    wt_b = tmp_path / "wt_b"
    _init_git_repo(wt_a, {"mod.py": f"{quote}\nOLD_FLAG = 1\n"})
    _init_git_repo(wt_b, {"mod.py": f"# header\n{quote}\nNEW_FLAG = 2\n"})

    data_dir = tmp_path / "data_wt"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("wt-heal", wt_a)
        pid = proj["id"]
        store.add_project_root(pid, wt_b)
        index_project(store, pid)

        src_a = next(
            row for row in store.find("sources", [eq("project_id", pid), eq("is_current", True)])
            if row.get("metadata", {}).get("root") == str(wt_a.resolve()) and row.get("uri", "").endswith("mod.py")
        )
        src_b = next(
            row for row in store.find("sources", [eq("project_id", pid), eq("is_current", True)])
            if row.get("metadata", {}).get("root") == str(wt_b.resolve()) and row.get("uri", "").endswith("mod.py")
        )
        # Mark src_a non-current and pin src_b via healed quote_ref while old src_a stays first in source_ids.
        db_update_where(store, "sources", set_fields={"is_current": False}, where={"id": src_a["id"]})
        rec = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "retry-mode",
                "content": "RETRY_MODE uses strict mode",
                "metadata": {
                    "evidence": quote,
                    "quote_ref": {
                        "status": "healed",
                        "source_id": src_b["id"],
                        "path": "mod.py",
                        "line_start": 2,
                        "line_end": 2,
                    },
                },
            },
            [src_a["id"], src_b["id"]],
        )
        adapter = LiveUiAdapter(store, settings, UiEventBus())
        ctx = adapter.file_context("mod.py", 1, 3, project_arg=pid, claim_id=rec["id"])
        assert ctx["current_disk_sha256"] == src_b["sha256"]
        assert ctx["current_disk_sha256"] != src_a["sha256"]
        lines_blob = json.dumps(ctx["lines"])
        assert "NEW_FLAG = 2" in lines_blob
        assert "OLD_FLAG = 1" not in lines_blob
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #750: Reversed character ranges in ignore files & NFD/case graph lookups
# ---------------------------------------------------------------------------


def test_load_spec_file_handles_reversed_character_ranges_without_crashing(tmp_path: Path) -> None:
    repo = tmp_path / "rev_range"
    _init_git_repo(repo, {"main.go": "package main\nfunc main() {}\n", "skip.tmp": "x\n"})
    (repo / ".gitignore").write_text("[z-a]\n[9-0]\na[b-a]c\n[!z-a]\n*.tmp\n", encoding="utf-8", newline="\n")
    (repo / ".cairnmindignore").write_text("[z-a]\nsecret/*.log\n", encoding="utf-8", newline="\n")
    (repo / "secret").mkdir()
    (repo / "secret" / "debug.log").write_text("log\n", encoding="utf-8")

    git_out = set(_git(repo, "ls-files", "--others", "--exclude-standard").splitlines())
    assert ".gitignore" in git_out and ".cairnmindignore" in git_out and "secret/debug.log" in git_out
    assert "skip.tmp" not in git_out

    assert load_spec_file(repo / ".gitignore") is not None
    assert load_spec_file(repo / ".cairnmindignore") is not None
    walked = {p.relative_to(repo).as_posix() for p in ingest_walk._files(repo)}
    assert walked == {".gitignore", ".cairnmindignore", "main.go"}
    assert [item["language"] for item in detect_project_languages(repo)] == ["go"]

    matcher = IgnoreMatcher(repo)
    assert matcher.is_ignored("skip.tmp")
    assert matcher.is_ignored("secret/debug.log")
    assert not matcher.is_ignored("main.go")


def test_nfd_filenames_preserve_scip_and_python_ts_graph_edges(tmp_path: Path) -> None:
    nfd_go = unicodedata.normalize("NFD", "caf\u00e9.go")
    nfc_go = unicodedata.normalize("NFC", "caf\u00e9.go")

    def _run_scip_case(go_name: str) -> dict[str, int]:
        repo = tmp_path / f"scip_{int(go_name == nfd_go)}"
        repo.mkdir()
        (repo / "go.mod").write_text("module demo\n", encoding="utf-8")
        (repo / go_name).write_text(
            "package main\nfunc Helper() int { return 1 }\nfunc Brew() int { return Helper() }\n",
            encoding="utf-8",
        )
        (repo / "main.go").write_text("package main\nfunc main() { _ = Brew() }\n", encoding="utf-8")

        scip_index = ScipIndex(
            metadata=ScipMetadata(tool_info=ScipToolInfo(name="scip-go", version="0.1.0"), project_root=str(repo)),
            documents=[
                ScipDocument(
                    relative_path=nfc_go,
                    language="go",
                    occurrences=[
                        ScipOccurrence(symbol="demo/Helper().", symbol_roles=ROLE_DEFINITION, start_line=1, end_line=1),
                        ScipOccurrence(symbol="demo/Brew().", symbol_roles=ROLE_DEFINITION, start_line=2, end_line=2),
                        ScipOccurrence(symbol="demo/Helper().", symbol_roles=ROLE_READ_ACCESS, start_line=2, end_line=2),
                    ],
                    symbols=[
                        ScipSymbolInfo(symbol="demo/Helper().", kind=17),
                        ScipSymbolInfo(symbol="demo/Brew().", kind=17),
                    ],
                ),
                ScipDocument(
                    relative_path="main.go",
                    language="go",
                    occurrences=[
                        ScipOccurrence(symbol="demo/", symbol_roles=ROLE_IMPORT, start_line=0, end_line=0),
                        ScipOccurrence(symbol="demo/main().", symbol_roles=ROLE_DEFINITION, start_line=1, end_line=1),
                        ScipOccurrence(symbol="demo/Brew().", symbol_roles=ROLE_READ_ACCESS, start_line=1, end_line=1),
                    ],
                    symbols=[ScipSymbolInfo(symbol="demo/main().")],
                ),
            ],
        )
        # Ensure `resolved_imports` targets the helper file across NFC/NFD spellings.
        scip_index.documents[1].occurrences[0] = ScipOccurrence(
            symbol="demo/Helper().", symbol_roles=ROLE_IMPORT, start_line=0, end_line=0
        )
        scip_file = tmp_path / f"index_{int(go_name == nfd_go)}.scip"
        scip_file.write_bytes(encode_scip_index(scip_index))

        settings = Settings(data_dir=tmp_path / f"scip_data_{int(go_name == nfd_go)}", storage_backend="sqlite")
        settings.save()
        store = Store(settings.data_dir, settings=settings)
        try:
            proj = store.add_project("scip-nfd", repo)
            pid = proj["id"]
            index_project(store, pid)
            apply_scip_index(store, pid, repo, scip_file, stated_by_person=True)
            edges = store.find("edges", [eq("project_id", pid)])
            counts: dict[str, int] = {}
            for edge in edges:
                counts[edge["kind"]] = counts.get(edge["kind"], 0) + 1
            return counts
        finally:
            store.close()

    nfc_counts = _run_scip_case(nfc_go)
    nfd_counts = _run_scip_case(nfd_go)
    assert nfd_counts == nfc_counts
    assert nfd_counts.get("calls", 0) >= 2
    assert nfd_counts.get("imports", 0) >= 1

    # Non-SCIP Python & TypeScript imports referencing NFC spelling against NFD disk filenames.
    for lang, mod_name, mod_body, main_name, main_body in [
        (
            "py",
            unicodedata.normalize("NFD", "caf\u00e9.py"),
            "def brew():\n    return 1\n",
            "main.py",
            "from " + unicodedata.normalize("NFC", "caf\u00e9") + " import brew\n\ndef run():\n    return brew()\n",
        ),
        (
            "ts",
            unicodedata.normalize("NFD", "caf\u00e9.ts"),
            "export function brew() { return 1; }\n",
            "main.ts",
            'import { brew } from "./' + unicodedata.normalize("NFC", "caf\u00e9") + '";\nexport function run() { return brew(); }\n',
        ),
    ]:
        repo = tmp_path / f"non_scip_{lang}"
        repo.mkdir()
        (repo / mod_name).write_text(mod_body, encoding="utf-8")
        (repo / main_name).write_text(main_body, encoding="utf-8")
        settings = Settings(data_dir=tmp_path / f"non_scip_data_{lang}", storage_backend="sqlite")
        settings.save()
        store = Store(settings.data_dir, settings=settings)
        try:
            proj = store.add_project(f"non-scip-{lang}", repo)
            pid = proj["id"]
            index_project(store, pid)
            nodes = store.find("nodes", [eq("project_id", pid)])
            edges = store.find("edges", [eq("project_id", pid)])
            assert not any(n["kind"] in ("external_module", "unresolved_reference") for n in nodes), json.dumps(nodes)
            assert any(e["kind"] == "calls" for e in edges)
            assert any(e["kind"] == "imports" for e in edges)
        finally:
            store.close()
