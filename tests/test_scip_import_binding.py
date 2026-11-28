"""An imported SCIP index is tied to the tree it is imported into: by a manifest of hashes or by the person's word."""
from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path

import pytest
from test_scip_ingest import _build_go_scip_bytes, _make_sample_go_project, _symbol_labels
from typer.testing import CliRunner

from cairnmind.cli import app as cli_app
from cairnmind.scip import scip_ingest
from cairnmind.scip.scip_proto import ScipDocument, ScipIndex, ScipMetadata, ScipToolInfo, encode_scip_index
from cairnmind.store import Store

NAMES = ("pkg/engine.go", "main.go", "main_test.go")


def _setup(tmp_path):
    data_dir = tmp_path / "data"
    repo = _make_sample_go_project(tmp_path / "go_app")
    scip_file = tmp_path / "index.scip"
    scip_file.write_bytes(_build_go_scip_bytes())
    runner = CliRunner()
    added = runner.invoke(cli_app, ["--data-dir", str(data_dir), "project", "add", "app", str(repo), "--no-scip", "--json"])
    assert added.exit_code == 0, added.output
    return runner, data_dir, repo, scip_file


def _run(runner, data_dir, *args):
    return runner.invoke(cli_app, ["--data-dir", str(data_dir), "scip", *args])


def _manifest(runner, data_dir, repo, scip_file):
    made = _run(runner, data_dir, "manifest", str(scip_file), "--root", str(repo))
    assert made.exit_code == 0, made.output
    path = Path(json.loads(made.output)["manifest"])
    assert path.parent == scip_file.parent  # beside the index
    return path


def test_an_import_with_neither_manifest_nor_statement_is_refused(tmp_path):
    runner, data_dir, _repo, scip_file = _setup(tmp_path)
    refused = _run(runner, data_dir, "import", "app", str(scip_file))
    assert refused.exit_code != 0
    assert "--manifest" in refused.output and "--matches-current-tree" in refused.output
    assert _symbol_labels(Store(data_dir), Store(data_dir).resolve_project("app")["id"]) == set()


def test_the_person_may_state_that_the_index_matches_the_tree_and_it_is_recorded(tmp_path):
    runner, data_dir, _repo, scip_file = _setup(tmp_path)
    done = _run(runner, data_dir, "import", "app", str(scip_file), "--matches-current-tree")
    assert done.exit_code == 0, done.output
    body = json.loads(done.output)
    assert body["files_updated"] == 3 and body["tree_match"] == "stated by the person"


def test_a_manifest_that_matches_attaches_every_document(tmp_path):
    runner, data_dir, repo, scip_file = _setup(tmp_path)
    manifest = _manifest(runner, data_dir, repo, scip_file)
    assert {row["path"] for row in json.loads(manifest.read_text(encoding="utf-8"))} == set(NAMES)
    done = _run(runner, data_dir, "import", "app", str(scip_file), "--manifest", str(manifest))
    assert done.exit_code == 0, done.output
    body = json.loads(done.output)
    assert body["files_updated"] == 3 and body["files_skipped"] == 0 and body["tree_match"] == "manifest"


def test_a_stale_an_absent_and_an_unnamed_document_are_left_out_and_named(tmp_path):
    runner, data_dir, repo, scip_file = _setup(tmp_path)
    manifest = _manifest(runner, data_dir, repo, scip_file)
    rows = [row for row in json.loads(manifest.read_text(encoding="utf-8")) if row["path"] != "main_test.go"]
    for row in rows:
        if row["path"] == "main.go":
            row["sha256"] = hashlib.sha256(b"what the indexer read").hexdigest()  # the file moved on since
    manifest.write_text(json.dumps(rows), encoding="utf-8")
    (repo / "pkg" / "engine.go").unlink()  # named by the manifest, gone from the tree
    done = _run(runner, data_dir, "import", "app", str(scip_file), "--manifest", str(manifest))
    assert done.exit_code == 0, done.output
    body = json.loads(done.output)
    reasons = {item["path"]: item["reason"] for item in body["skipped"]}
    assert body["files_updated"] == 0 and body["files_skipped"] == 3 and body["skipped_not_listed"] == 0
    assert "differs" in reasons["main.go"]
    assert "no hash was given" in reasons["main_test.go"]
    assert "absent" in reasons["pkg/engine.go"]  # its stored copy is still there: the hash held, the read failed
    assert _symbol_labels(Store(data_dir), Store(data_dir).resolve_project("app")["id"]) == set()


def test_the_list_of_documents_left_out_is_bounded_and_the_rest_counted(tmp_path):
    store = Store(tmp_path / "data")
    repo = _make_sample_go_project(tmp_path / "go_app")
    pid = store.add_project("app", repo)["id"]
    documents = [ScipDocument(relative_path=f"gone{i}.go", language="go", occurrences=[]) for i in range(23)]
    scip_file = tmp_path / "many.scip"
    scip_file.write_bytes(encode_scip_index(ScipIndex(
        metadata=ScipMetadata(tool_info=ScipToolInfo(name="scip-go", version="v1")), documents=documents)))
    body = scip_ingest.apply_scip_index(store, pid, repo, scip_file, content_hashes={})
    assert body["files_skipped"] == 23 and len(body["skipped"]) == 20 and body["skipped_not_listed"] == 3


@pytest.mark.parametrize("form", ["relative", "absolute", "symlinked_folder", "symlinked_file"])
def test_a_manifest_path_that_leaves_the_repository_is_refused(tmp_path, form):
    runner, data_dir, repo, scip_file = _setup(tmp_path)
    outside = tmp_path / "outside.go"
    outside.write_text("package x\n", encoding="utf-8")
    if form == "symlinked_folder":
        (repo / "link").symlink_to(tmp_path, target_is_directory=True)
    if form == "symlinked_file":
        (repo / "link.go").symlink_to(outside)
    named = {"relative": "../outside.go", "absolute": str(outside), "symlinked_folder": "link/outside.go",
             "symlinked_file": "link.go"}[form]
    manifest = tmp_path / "escape.json"
    manifest.write_text(json.dumps([{"path": named, "sha256": "0" * 64}]), encoding="utf-8")
    refused = _run(runner, data_dir, "import", "app", str(scip_file), "--manifest", str(manifest))
    assert refused.exit_code != 0 and "outside the repository" in refused.output
    assert _symbol_labels(Store(data_dir), Store(data_dir).resolve_project("app")["id"]) == set()


def test_an_unstored_file_the_manifest_names_but_cannot_be_read_is_left_out_not_a_crash(tmp_path, monkeypatch):
    late = tmp_path / "late.go"
    late.write_text("package x\n", encoding="utf-8")
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError()) if self == late else real(self))
    assert scip_ingest._unstored_mismatch(late, {late: "0" * 64}) == "the file is absent or cannot be read"


def test_the_reasons_of_a_run_without_a_manifest_do_not_speak_of_one(tmp_path):
    late = tmp_path / "gen.go"
    late.write_text("package x\n", encoding="utf-8")
    assert "manifest" not in scip_ingest._unstored_mismatch(late, {})


def test_no_agent_or_service_path_can_state_that_an_index_matches(tmp_path):
    store = Store(tmp_path / "data")
    repo = _make_sample_go_project(tmp_path / "go_app")
    pid = store.add_project("app", repo)["id"]
    scip_file = tmp_path / "index.scip"
    scip_file.write_bytes(_build_go_scip_bytes())
    try:
        scip_ingest.apply_scip_index(store, pid, repo, scip_file)
    except ValueError as exc:
        assert "manifest" in str(exc)
    else:
        raise AssertionError("an index was imported with no manifest and no statement")
    assert "stated_by_person" not in inspect.signature(scip_ingest.index_project_scip).parameters
    src = Path(scip_ingest.__file__).parents[1]
    users = sorted(p.relative_to(src).as_posix() for p in src.rglob("*.py") if "stated_by_person" in p.read_text("utf-8"))
    assert users == ["cli_cmds/scip_cmds.py", "scip/scip_ingest.py"]  # the service, MCP and agents never pass it
