"""ArcadeDB integration tests for SCIP ingestion, code graph, preservation, CLI, and background worker."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cairnmind.cli import app as cli_app
from cairnmind.config import Settings
from cairnmind.scip.ingest import index_project
from cairnmind.scip.scip_ingest import apply_scip_index, enqueue_project_scip
from cairnmind.scip.scip_proto import (
    ROLE_DEFINITION,
    ROLE_IMPORT,
    ROLE_READ_ACCESS,
    ScipDocument,
    ScipIndex,
    ScipMetadata,
    ScipOccurrence,
    ScipRelationship,
    ScipSymbolInfo,
    ScipToolInfo,
    encode_scip_index,
)
from cairnmind.service import create_app
from cairnmind.store import Store


def _make_sample_go_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "go.mod").write_text("module example.com/billing\n\ngo 1.22\n", encoding="utf-8")
    (root / "pkg").mkdir(exist_ok=True)
    (root / "pkg" / "engine.go").write_text(
        "package pkg\n\n"
        "type Calculator interface {\n"
        "    Compute(x int) int\n"
        "}\n\n"
        "type BillingEngine struct {\n"
        "    TaxRate int\n"
        "}\n\n"
        "func (b *BillingEngine) Compute(x int) int {\n"
        "    return x + b.TaxRate\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "main.go").write_text(
        "package main\n\n"
        'import "fmt"\n'
        'import "example.com/billing/pkg"\n\n'
        "func main() {\n"
        "    eng := &pkg.BillingEngine{TaxRate: 5}\n"
        "    fmt.Println(eng.Compute(10))\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "main_test.go").write_text(
        "package main\n\n"
        'import "testing"\n'
        'import "example.com/billing/pkg"\n\n'
        "func TestCompute(t *testing.T) {\n"
        "    eng := &pkg.BillingEngine{TaxRate: 2}\n"
        "    _ = eng.Compute(3)\n"
        "}\n",
        encoding="utf-8",
    )
    return root


def _build_go_scip_bytes() -> bytes:
    sym_calc = "scip-go gomod example.com/billing v0.1.0 pkg/Calculator#"
    sym_engine = "scip-go gomod example.com/billing v0.1.0 pkg/BillingEngine#"
    sym_tax = "scip-go gomod example.com/billing v0.1.0 pkg/BillingEngine#TaxRate."
    sym_compute = "scip-go gomod example.com/billing v0.1.0 pkg/BillingEngine#Compute()."
    sym_main = "scip-go gomod example.com/billing v0.1.0 main()."
    sym_test = "scip-go gomod example.com/billing v0.1.0 TestCompute()."
    sym_fmt = "scip-go gomod std 1.22 fmt/"

    index = ScipIndex(
        metadata=ScipMetadata(
            tool_info=ScipToolInfo(name="scip-go", version="v0.2.10"),
        ),
        documents=[
            ScipDocument(
                relative_path="pkg/engine.go",
                language="go",
                occurrences=[
                    ScipOccurrence(2, 5, 2, 15, sym_calc, ROLE_DEFINITION, 2, 4),
                    ScipOccurrence(6, 5, 6, 18, sym_engine, ROLE_DEFINITION, 6, 8),
                    ScipOccurrence(7, 4, 7, 11, sym_tax, ROLE_DEFINITION, 7, 7),
                    ScipOccurrence(10, 24, 10, 31, sym_compute, ROLE_DEFINITION, 10, 12),
                ],
                symbols=[
                    ScipSymbolInfo(symbol=sym_calc, kind=21, display_name="Calculator"),
                    ScipSymbolInfo(
                        symbol=sym_engine,
                        kind=49,
                        display_name="BillingEngine",
                        relationships=[ScipRelationship(symbol=sym_calc, is_implementation=True)],
                    ),
                    ScipSymbolInfo(symbol=sym_tax, kind=15, display_name="TaxRate"),
                    ScipSymbolInfo(symbol=sym_compute, kind=26, display_name="Compute"),
                ],
            ),
            ScipDocument(
                relative_path="main.go",
                language="go",
                occurrences=[
                    ScipOccurrence(2, 7, 2, 12, sym_fmt, ROLE_IMPORT),
                    ScipOccurrence(5, 5, 5, 9, sym_main, ROLE_DEFINITION, 5, 8),
                    ScipOccurrence(6, 16, 6, 29, sym_engine, ROLE_READ_ACCESS),
                    ScipOccurrence(7, 20, 7, 27, sym_compute, ROLE_READ_ACCESS),
                ],
                symbols=[ScipSymbolInfo(symbol=sym_main, kind=17, display_name="main")],
            ),
            ScipDocument(
                relative_path="main_test.go",
                language="go",
                occurrences=[
                    ScipOccurrence(5, 5, 5, 16, sym_test, ROLE_DEFINITION, 5, 8),
                    ScipOccurrence(6, 16, 6, 29, sym_engine, ROLE_READ_ACCESS),
                    ScipOccurrence(7, 12, 7, 19, sym_compute, ROLE_READ_ACCESS),
                ],
                symbols=[ScipSymbolInfo(symbol=sym_test, kind=17, display_name="TestCompute")],
            ),
        ],
    )
    return encode_scip_index(index)


def test_scip_import_builds_full_arcadedb_graph_and_survives_reindexing(tmp_path):
    store = Store(tmp_path / "data")
    repo = _make_sample_go_project(tmp_path / "go_app")
    project = store.add_project("billing", repo)
    pid = project["id"]

    # Fast initial index treats .go files as text without SCIP symbols
    first = index_project(store, pid)
    assert first["files"] >= 3
    before_symbols = store.query("SELECT id,label FROM nodes WHERE project_id=:p AND kind='symbol'", {"p": pid})
    assert before_symbols == []

    # Apply binary SCIP index
    scip_file = tmp_path / "billing.scip"
    scip_file.write_bytes(_build_go_scip_bytes())
    applied = apply_scip_index(store, pid, repo, scip_file, stated_by_person=True)
    assert applied["files_updated"] == 3
    assert applied["symbols"] == 6
    assert applied["calls"] >= 2
    assert applied["references"] >= 3

    nodes = store.query("SELECT id,kind,label,metadata FROM nodes WHERE project_id=:p AND is_current=true", {"p": pid})
    edges = store.query("SELECT from_id,to_id,kind FROM edges WHERE project_id=:p AND is_current=true", {"p": pid})

    sym_labels = {n["label"]: n for n in nodes if n["kind"] == "symbol"}
    assert "BillingEngine" in sym_labels
    assert "BillingEngine.Compute" in sym_labels
    assert "BillingEngine.TaxRate" in sym_labels
    assert "Calculator" in sym_labels
    assert "main" in sym_labels
    assert "TestCompute" in sym_labels
    assert sym_labels["Calculator"]["metadata"]["kind"] == "interface"
    assert sym_labels["BillingEngine.Compute"]["metadata"]["owner"] == "BillingEngine"

    edge_kinds = {e["kind"] for e in edges}
    assert {"defines", "imports", "test_imports", "calls", "references"}.issubset(edge_kinds)
    ext_nodes = [n for n in nodes if n["kind"] == "external_module"]
    assert any("std" in n["label"] or "fmt" in n["label"] for n in ext_nodes)

    # Verify cross-file call edge: main -> BillingEngine.Compute
    main_id = sym_labels["main"]["id"]
    compute_id = sym_labels["BillingEngine.Compute"]["id"]
    assert any(e["kind"] == "calls" and e["from_id"] == main_id and e["to_id"] == compute_id for e in edges)

    # Verify implementation reference edge: BillingEngine -> Calculator
    engine_id = sym_labels["BillingEngine"]["id"]
    calc_id = sym_labels["Calculator"]["id"]
    assert any(e["kind"] == "references" and e["from_id"] == engine_id and e["to_id"] == calc_id for e in edges)

    # Re-running fast index_project on unchanged files MUST preserve SCIP symbols & edges!
    second = index_project(store, pid)
    assert second["changed"] == 0
    nodes_after = store.query("SELECT id,label FROM nodes WHERE project_id=:p AND kind='symbol' AND is_current=true", {"p": pid})
    assert len(nodes_after) == len(sym_labels)

    # Editing main.go invalidates stale SCIP analysis for main.go while preserving pkg/engine.go!
    (repo / "main.go").write_text(
        (repo / "main.go").read_text(encoding="utf-8") + "\n// edited\n",
        encoding="utf-8",
    )
    third = index_project(store, pid)
    assert third["changed"] == 1
    assert third["scip_stale"] == 1  # said, not silent (#9005)
    remaining_syms = {
        n["label"]
        for n in store.query("SELECT label FROM nodes WHERE project_id=:p AND kind='symbol' AND is_current=true", {"p": pid})
    }
    assert "BillingEngine.Compute" in remaining_syms
    assert "main" not in remaining_syms  # stale line numbers cleared on edit


def test_cli_project_add_never_queues_scip_until_enabled_and_scip_import(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    repo = _make_sample_go_project(tmp_path / "go_cli")
    scip_file = tmp_path / "index.scip"
    scip_file.write_bytes(_build_go_scip_bytes())

    monkeypatch.setenv("CAIRNMIND_SCIP_MODE", "auto")
    runner = CliRunner()

    # 1. project add --no-scip does not queue a scip_index job
    res_skip = runner.invoke(
        cli_app,
        ["--data-dir", str(data_dir), "project", "add", "go-skip", str(repo), "--no-scip", "--json"],
    )
    assert res_skip.exit_code == 0, res_skip.output
    body_skip = json.loads(res_skip.output)
    assert "scip" not in body_skip

    # 2. Even the mode "auto" queues nothing for a project nobody turned it on for (#9005)
    repo2 = _make_sample_go_project(tmp_path / "go_cli_auto")
    res_auto = runner.invoke(
        cli_app,
        ["--data-dir", str(data_dir), "project", "add", "go-auto", str(repo2), "--json"],
    )
    assert res_auto.exit_code == 0, res_auto.output
    assert "scip" not in json.loads(res_auto.output)

    # 2b. `scip enable` says what would run, from where and that it may build, and changes nothing without --yes
    shown = runner.invoke(cli_app, ["--data-dir", str(data_dir), "scip", "enable", "go-auto"])
    assert shown.exit_code == 0, shown.output
    plan = json.loads(shown.output)
    assert plan["enabled"] is False and plan["indexers"][0]["indexer"] == "scip-go"
    assert plan["indexers"][0]["version"] and plan["indexers"][0]["from"]
    assert "may_run_project_build" in plan["indexers"][0] and "--yes" in plan["note"]
    settings = Settings.load(data_dir, create=False)
    store = Store(data_dir)
    pid = store.resolve_project("go-auto")["id"]
    assert enqueue_project_scip(store, settings, pid, repo2)["queued"] is False

    from cairnmind.scip.scip_manager import InstalledIndexer
    fetched: list = []
    monkeypatch.setattr("cairnmind.scip.scip_manager.ensure_indexer",
                        lambda cfg, iid, allow_download=True: fetched.append(iid) or InstalledIndexer(iid, "v", "ready", "native"))
    on = runner.invoke(cli_app, ["--data-dir", str(data_dir), "scip", "enable", "go-auto", "--yes"])
    assert on.exit_code == 0, on.output
    assert json.loads(on.output)["enabled"] is True and fetched == ["scip-go"]
    queued = enqueue_project_scip(store, settings, pid, repo2)
    assert queued["queued"] is True and "go" in queued["detected_languages"] and queued["job_id"]
    off = runner.invoke(cli_app, ["--data-dir", str(data_dir), "scip", "disable", "go-auto"])
    assert off.exit_code == 0, off.output
    assert enqueue_project_scip(store, settings, pid, repo2)["queued"] is False

    from cairnmind.scip.scip_manager import ScipError

    def failing(cfg, iid, allow_download=True):
        raise ScipError("no network")

    monkeypatch.setattr("cairnmind.scip.scip_manager.ensure_indexer", failing)
    failed = runner.invoke(cli_app, ["--data-dir", str(data_dir), "scip", "enable", "go-auto", "--yes"])
    assert failed.exit_code == 1 and json.loads(failed.output)["enabled"] is False
    assert enqueue_project_scip(store, settings, pid, repo2)["queued"] is False  # no consent was recorded

    # 3. cairnmind scip import ingests external index.scip into ArcadeDB
    res_imp = runner.invoke(
        cli_app,
        ["--data-dir", str(data_dir), "scip", "import", "go-skip", str(scip_file), "--matches-current-tree"],
    )
    assert res_imp.exit_code == 0, res_imp.output
    imp_body = json.loads(res_imp.output)
    assert imp_body["files_updated"] == 3
    assert imp_body["symbols"] == 6

    # 4. cairnmind scip status is read-only and reports Go detected
    res_status = runner.invoke(
        cli_app,
        ["--data-dir", str(data_dir), "scip", "status", "go-skip"],
    )
    assert res_status.exit_code == 0, res_status.output
    st_body = json.loads(res_status.output)
    assert any(item["language"] == "go" for item in st_body["detected_languages"])
    assert "scip-go" in st_body["indexers"]


def test_service_scip_worker_processes_queued_job_in_background(tmp_path, monkeypatch):
    monkeypatch.setenv("CAIRNMIND_SCIP_MODE", "auto")
    settings = Settings.load(tmp_path / "data", create=True)
    settings.poll_seconds = 0.2
    settings.save()
    store = Store(settings.data_dir)
    repo = _make_sample_go_project(tmp_path / "go_svc")
    project = store.add_project("go-svc", repo)
    pid = project["id"]
    index_project(store, pid)

    # Mock index_project_scip so the background worker applies our binary SCIP fixture cleanly
    scip_file = tmp_path / "svc.scip"
    scip_file.write_bytes(_build_go_scip_bytes())

    seen_background: list = []

    def fake_index_project_scip(st, cfg, project_id, *, languages=None, worktree=None, allow_download=True,
                                background=False):
        seen_background.append(background)
        applied = apply_scip_index(st, project_id, Path(worktree or repo), scip_file, stated_by_person=True)
        return {"project_id": project_id, "errors": [], "indexers": [applied]}

    monkeypatch.setattr("cairnmind.scip.scip_ingest.index_project_scip", fake_index_project_scip)

    assert enqueue_project_scip(store, settings, pid, repo)["queued"] is False  # not enabled for this project
    from cairnmind.scip import scip_consent
    scip_consent.set_allowed(settings, pid, ["scip-go"])
    queued = enqueue_project_scip(store, settings, pid, repo)
    assert queued["queued"] is True
    job_id = queued["job_id"]

    app = create_app(settings, start_worker=True, background_inference=False, store=store)
    with TestClient(app):
        # Wait up to 8s for scip_worker to claim & complete the job
        end = time.monotonic() + 8.0
        state = "pending"
        while time.monotonic() < end:
            row = store.query("SELECT state FROM jobs WHERE id=:id", {"id": job_id})
            state = row[0]["state"] if row else "missing"
            if state == "completed":
                break
            time.sleep(0.15)
        assert state == "completed"

    sym_labels = {
        n["label"]
        for n in store.query("SELECT label FROM nodes WHERE project_id=:p AND kind='symbol' AND is_current=true", {"p": pid})
    }
    assert "BillingEngine.Compute" in sym_labels
    assert seen_background == [True]  # the service worker installs nothing and runs only what was enabled


def test_index_project_scip_paths_cli_install_index_and_edge_cases(tmp_path, monkeypatch):
    monkeypatch.setenv("CAIRNMIND_SCIP_MODE", "manual")  # the suite sets off; a project must also be enabled
    from cairnmind.scip import scip_ingest as si
    from cairnmind.scip.scip_manager import InstalledIndexer, ScipRunError

    settings = Settings.load(tmp_path / "data", create=True)
    store = Store(settings.data_dir)
    repo = _make_sample_go_project(tmp_path / "go_full")
    proj = store.add_project("go-full", repo)
    pid = proj["id"]
    index_project(store, pid)

    scip_file = tmp_path / "real.scip"
    scip_file.write_bytes(_build_go_scip_bytes())

    # 1. Helper unit paths: is_scip_analysis_version, _normalize_language aliases, scip_to_file_analyses edge cases
    assert si.is_scip_analysis_version("scip-v1:test") is True
    assert si.is_scip_analysis_version("tree-sitter") is False
    assert si._normalize_language("golang", Path("a.go")) == "go"
    assert si._normalize_language("c++", Path("a.cpp")) == "cpp"
    assert si._normalize_language("c#", Path("a.cs")) == "csharp"
    assert si._normalize_language("", Path("a.rb")) == "ruby"

    # Forward definition + external_symbols + escaping root path skipped
    fwd_sym = "scip-clang . . . core/Foo()."
    ext_sym = "scip-clang . . . std/println()."
    idx = ScipIndex(
        external_symbols=[ScipSymbolInfo(symbol=ext_sym, kind=17, display_name="println")],
        documents=[
            ScipDocument(
                relative_path="pkg/engine.go",
                language="golang",
                occurrences=[
                    ScipOccurrence(0, 0, 0, 3, fwd_sym, 0x40),  # ROLE_FORWARD_DEFINITION
                    ScipOccurrence(0, 0, 0, 3, fwd_sym, ROLE_READ_ACCESS),  # self-edge on decl line skipped
                    ScipOccurrence(1, 0, 1, 7, ext_sym, ROLE_IMPORT),
                ],
            )
        ],
    )
    analyses = si.scip_to_file_analyses(idx, repo)
    assert len(analyses) == 1
    only = next(iter(analyses.values()))
    assert only["language"] == "go"
    assert only["symbols"][0]["name"] == "Foo"
    assert only["external_imports"][0]["module"] == "std"

    # 2. index_project_scip: success, missing_toolchain, install_failed, ScipRunError, scip_languages filter
    fake_exe = tmp_path / "scip-go"
    fake_exe.write_bytes(b"bin")
    monkeypatch.setattr(si, "ensure_indexer", lambda cfg, iid, allow_download=True: InstalledIndexer(iid, "v0.2.10", "ready", "native", fake_exe))

    def fake_run_indexer(cfg, iid, root, *, installed=None, timeout=None):
        copy = tmp_path / "tmp_run" / "index.scip"
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(scip_file.read_bytes())
        return copy

    monkeypatch.setattr(si, "run_indexer", fake_run_indexer)
    res_ok = si.index_project_scip(store, settings, pid)
    assert res_ok["errors"] == []
    assert res_ok["indexers"][0]["status"] == "indexed"
    assert res_ok["indexers"][0]["files_updated"] == 3
    # Second run on unchanged SCIP reports files_unchanged == 3
    res_again = si.index_project_scip(store, settings, pid, languages=["go"])
    assert res_again["indexers"][0]["files_unchanged"] == 3

    # Settings.scip_languages filtering excludes 'go' when restricted to ['rust']
    from cairnmind.scip import scip_consent
    scip_consent.set_allowed(settings, pid, ["scip-go"])
    settings.scip_languages = ["rust"]
    assert si.index_project_scip(store, settings, pid)["indexers"] == []
    assert si.enqueue_project_scip(store, settings, pid, repo)["queued"] is False
    settings.scip_languages = []

    # missing_toolchain path (not treated as fatal error)
    monkeypatch.setattr(si, "ensure_indexer", lambda cfg, iid, allow_download=True: InstalledIndexer(iid, "v0.2.10", "missing_toolchain", "native", missing_tools=["go"], detail="no go"))
    res_miss = si.index_project_scip(store, settings, pid)
    assert res_miss["errors"] == [] and res_miss["indexers"][0]["status"] == "missing_toolchain"

    # install_failed path
    monkeypatch.setattr(si, "ensure_indexer", lambda cfg, iid, allow_download=True: (_ for _ in ()).throw(RuntimeError("net down")))
    res_inst_err = si.index_project_scip(store, settings, pid)
    assert res_inst_err["indexers"][0]["status"] == "install_failed" and res_inst_err["errors"]

    # run_indexer failure path
    monkeypatch.setattr(si, "ensure_indexer", lambda cfg, iid, allow_download=True: InstalledIndexer(iid, "v0.2.10", "ready", "native", fake_exe))
    monkeypatch.setattr(si, "run_indexer", lambda *a, **k: (_ for _ in ()).throw(ScipRunError("compile failed")))
    res_run_err = si.index_project_scip(store, settings, pid)
    assert res_run_err["indexers"][0]["status"] == "failed" and "compile failed" in res_run_err["errors"][0]

    # Unregistered root refused
    with pytest.raises(ValueError, match="not registered"):
        si.index_project_scip(store, settings, pid, worktree=tmp_path)

    # 3. CLI scip install & scip index commands
    runner = CliRunner()
    monkeypatch.setattr("cairnmind.scip.scip_manager.ensure_indexer", lambda cfg, iid, allow_download=True: InstalledIndexer(iid, "1", "ready", "native", fake_exe))
    cli_inst = runner.invoke(cli_app, ["--data-dir", str(settings.data_dir), "scip", "install", "go", "rust"])
    assert cli_inst.exit_code == 0, cli_inst.output
    assert set(json.loads(cli_inst.output)["indexers"].keys()) == {"scip-go", "rust-analyzer"}

    cli_bad = runner.invoke(cli_app, ["--data-dir", str(settings.data_dir), "scip", "install", "brainfuck"])
    assert cli_bad.exit_code != 0

    monkeypatch.setattr(si, "run_indexer", fake_run_indexer)
    cli_idx = runner.invoke(cli_app, ["--data-dir", str(settings.data_dir), "scip", "index", "go-full", "--lang", "go"])
    assert cli_idx.exit_code == 0, cli_idx.output
    assert json.loads(cli_idx.output)["indexers"][0]["status"] == "indexed"


def _symbol_labels(store, pid):
    rows = store.query("SELECT label FROM nodes WHERE project_id=:p AND kind='symbol' AND is_current=true", {"p": pid})
    return {row["label"] for row in rows}


def test_a_remembered_pass_does_not_wipe_what_another_process_wrote(tmp_path, monkeypatch):
    from cairnmind.scip import ingest

    monkeypatch.setattr(ingest, "RACY_WINDOW_NS", -10**12)  # files just written count as settled, as they do later

    store = Store(tmp_path / "data")
    repo = _make_sample_go_project(tmp_path / "go_app")
    pid = store.add_project("billing", repo)["id"]
    index_project(store, pid)  # what the service did, and remembers
    memory = (dict(ingest._INDEXED), dict(ingest._REMEMBERED))
    scip_file = tmp_path / "billing.scip"
    scip_file.write_bytes(_build_go_scip_bytes())
    apply_scip_index(store, pid, repo, scip_file, stated_by_person=True)  # `cairnmind scip import` in another process
    ingest._INDEXED.update(memory[0])  # the service's memory knows nothing of it
    ingest._REMEMBERED.update(memory[1])
    (repo / "NOTES.md").write_text("notes\n", encoding="utf-8")
    result = ingest.index_project_if_changed(store, pid)
    assert result["changed"] == 1
    assert "BillingEngine.Compute" in _symbol_labels(store, pid)
    calls = store.query("SELECT id FROM edges WHERE project_id=:p AND kind='calls' AND is_current=true", {"p": pid})
    assert len(calls) >= 2


def test_an_index_of_other_content_is_left_out_and_said(tmp_path):
    store = Store(tmp_path / "data")
    repo = _make_sample_go_project(tmp_path / "go_app")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    pid = store.add_project("billing", repo)["id"]
    index_project(store, pid)
    ghost = "scip-go gomod example.com/billing v0.1.0 pkg/Ghost#"
    other = ScipIndex(
        metadata=ScipMetadata(tool_info=ScipToolInfo(name="scip-go", version="v0.2.10")),
        documents=[
            ScipDocument(relative_path="pkg/engine.go", language="go",
                         occurrences=[ScipOccurrence(5000, 0, 5000, 5, ghost, ROLE_DEFINITION, 5000, 5201)]),
            ScipDocument(relative_path="README.md", language="", occurrences=[]),
            # an untrusted index may declare any language for a file: the file's own extension decides
            ScipDocument(relative_path="NOTES.md", language="go",
                         occurrences=[ScipOccurrence(0, 0, 0, 5, "scip-go gomod example.com/billing v0.1.0 Notes#",
                                                     ROLE_DEFINITION, 0, 1)]),
        ],
    )
    (repo / "NOTES.md").write_text("notes\n", encoding="utf-8")
    index_project(store, pid)
    scip_file = tmp_path / "other.scip"
    scip_file.write_bytes(encode_scip_index(other))
    applied = apply_scip_index(store, pid, repo, scip_file, stated_by_person=True)
    assert applied["files_updated"] == 0 and applied["files_skipped"] == 3
    reasons = {item["path"]: item["reason"] for item in applied["skipped"]}
    assert "lines the file does not have" in reasons["pkg/engine.go"]
    assert "not a source file" in reasons["README.md"] and "not a source file" in reasons["NOTES.md"]
    assert "Ghost" not in _symbol_labels(store, pid) and "Notes" not in _symbol_labels(store, pid)
    for name in ("README.md", "NOTES.md"):
        kinds = store.query("SELECT kind FROM sources WHERE project_id=:p AND uri LIKE :u AND is_current=true",
                            {"p": pid, "u": f"%{name}"})
        assert kinds == [{"kind": "document"}]


def test_an_index_is_attached_only_to_the_content_the_indexer_read(tmp_path):
    import hashlib

    store = Store(tmp_path / "data")
    repo = _make_sample_go_project(tmp_path / "go_app")
    pid = store.add_project("billing", repo)["id"]
    index_project(store, pid)
    scip_file = tmp_path / "billing.scip"
    scip_file.write_bytes(_build_go_scip_bytes())
    seen = {(repo / name).resolve(): hashlib.sha256((repo / name).read_bytes()).hexdigest()
            for name in ("pkg/engine.go", "main.go", "main_test.go")}
    seen[(repo / "pkg" / "engine.go").resolve()] = "0" * 64  # the indexer read other content of this file
    (repo / "main.go").write_text("package main\n// edited, not indexed yet\n", encoding="utf-8")  # the disk moved on
    applied = apply_scip_index(store, pid, repo, scip_file, content_hashes=seen)
    reasons = {item["path"]: item["reason"] for item in applied["skipped"]}
    assert applied["files_updated"] == 1 and set(reasons) == {"pkg/engine.go", "main.go"}
    assert "differs from what the indexer read" in reasons["pkg/engine.go"]
    assert "not the stored copy" in reasons["main.go"]
    assert _symbol_labels(store, pid) == {"TestCompute"}


def test_an_edit_while_the_indexer_runs_is_not_attached(tmp_path, monkeypatch):
    from cairnmind.scip import scip_ingest as si
    from cairnmind.scip.scip_manager import InstalledIndexer

    settings = Settings.load(tmp_path / "data", create=True)
    store = Store(settings.data_dir)
    repo = _make_sample_go_project(tmp_path / "go_app")
    pid = store.add_project("billing", repo)["id"]
    index_project(store, pid)
    monkeypatch.setattr(si, "ensure_indexer", lambda cfg, iid, allow_download=True: InstalledIndexer(
        iid, "v0.2.10", "ready", "native", tmp_path / "scip-go"))

    def run(cfg, iid, root, *, installed=None, timeout=None):
        (repo / "pkg" / "engine.go").write_text("package pkg\n", encoding="utf-8")  # edited while it runs
        copy = tmp_path / "tmp_run" / "index.scip"
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(_build_go_scip_bytes())
        return copy

    monkeypatch.setattr(si, "run_indexer", run)
    result = si.index_project_scip(store, settings, pid)
    applied = result["indexers"][0]
    assert applied["files_updated"] == 2 and [item["path"] for item in applied["skipped"]] == ["pkg/engine.go"]
    assert "BillingEngine" not in _symbol_labels(store, pid)


def test_an_edit_stored_while_the_indexer_runs_is_not_attached(tmp_path, monkeypatch):
    """Disk equals the stored copy here, so only the hashes taken before the run can tell it is not what was read."""
    from cairnmind.scip import scip_ingest as si
    from cairnmind.scip.scip_manager import InstalledIndexer

    settings = Settings.load(tmp_path / "data", create=True)
    store = Store(settings.data_dir)
    repo = _make_sample_go_project(tmp_path / "go_app")
    pid = store.add_project("billing", repo)["id"]
    index_project(store, pid)
    monkeypatch.setattr(si, "ensure_indexer", lambda cfg, iid, allow_download=True: InstalledIndexer(
        iid, "v0.2.10", "ready", "native", tmp_path / "scip-go"))

    def run(cfg, iid, root, *, installed=None, timeout=None):
        (repo / "pkg" / "engine.go").write_text("package pkg\n", encoding="utf-8")
        index_project(store, pid)  # a pass stores the edit while the indexer is still running
        copy = tmp_path / "tmp_run" / "index.scip"
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(_build_go_scip_bytes())
        return copy

    monkeypatch.setattr(si, "run_indexer", run)
    applied = si.index_project_scip(store, settings, pid)["indexers"][0]
    skipped = {item["path"]: item["reason"] for item in applied["skipped"]}
    assert "differs from what the indexer read" in skipped["pkg/engine.go"]
    assert "BillingEngine" not in _symbol_labels(store, pid)


def test_editing_an_indexed_file_marks_it_stale_until_an_indexer_runs_again(tmp_path):
    from cairnmind.scip.scip_ingest import stale_scip_files

    store = Store(tmp_path / "data")
    repo = _make_sample_go_project(tmp_path / "go_app")
    pid = store.add_project("billing", repo)["id"]
    index_project(store, pid)
    scip_file = tmp_path / "billing.scip"
    scip_file.write_bytes(_build_go_scip_bytes())
    apply_scip_index(store, pid, repo, scip_file, stated_by_person=True)
    assert stale_scip_files(store) == {}
    pristine = (repo / "main.go").read_text(encoding="utf-8")
    (repo / "main.go").write_text(pristine + "\n// edited\n", encoding="utf-8")
    result = index_project(store, pid)
    assert result["scip_stale"] == 1 and stale_scip_files(store) == {pid: 1}
    doctor = CliRunner().invoke(cli_app, ["--data-dir", str(store.data_dir), "doctor", "--json"])
    report = json.loads(doctor.output)
    assert report["scip_stale"] == {pid: 1} and any("edited since an indexer" in note for note in report["environment_notes"])
    assert index_project(store, pid).get("scip_stale") is None  # nothing new edited: said when it happens
    assert stale_scip_files(store) == {pid: 1}  # but still marked
    original = (repo / "main.go").read_text(encoding="utf-8")
    (repo / "main.go").write_text(original + "// edited again\n", encoding="utf-8")
    assert index_project(store, pid)["scip_stale"] == 1 and stale_scip_files(store) == {pid: 1}  # still said
    (repo / "main.go").write_text("package main\n", encoding="utf-8")  # any other content
    assert index_project(store, pid)["scip_stale"] == 1 and stale_scip_files(store) == {pid: 1}
    (repo / "main.go").write_text(pristine, encoding="utf-8")  # back to what the index describes
    index_project(store, pid)
    assert stale_scip_files(store) == {pid: 1}
    applied = apply_scip_index(store, pid, repo, scip_file, stated_by_person=True)
    assert applied["files_updated"] >= 1 and stale_scip_files(store) == {}


def test_the_background_worker_installs_nothing_and_runs_only_what_was_enabled(tmp_path, monkeypatch):
    from cairnmind.scip import scip_consent
    from cairnmind.scip import scip_ingest as si
    from cairnmind.scip.scip_manager import InstalledIndexer
    from cairnmind.scip.scip_registry import INDEXERS

    monkeypatch.setenv("CAIRNMIND_SCIP_MODE", "manual")

    settings = Settings.load(tmp_path / "data", create=True)
    store = Store(settings.data_dir)
    repo = tmp_path / "go_app"
    repo.mkdir()
    (repo / "main.go").write_text("package main\n", encoding="utf-8")
    pid = store.add_project("go-app", repo)["id"]
    calls: list = []
    monkeypatch.setattr(si, "ensure_indexer", lambda cfg, iid, allow_download=True: calls.append(allow_download)
                        or InstalledIndexer(iid, "v", "missing_toolchain", "native"))
    not_enabled = si.index_project_scip(store, settings, pid, background=True)
    assert [item["status"] for item in not_enabled["indexers"]] == ["not_enabled"] and calls == []
    scip_consent.set_allowed(settings, pid, ["scip-go"])
    si.index_project_scip(store, settings, pid, background=True)
    assert calls == [False]  # never a download from the service, even for an enabled project
    assert scip_consent.allowed(settings, pid) == {"scip-go": INDEXERS["scip-go"].version}