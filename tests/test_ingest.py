import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from cairnmind.scip.ingest import (
    current_source,
    import_history,
    index_pending_sources,
    index_project,
    poll_imports,
    register_default_histories,
)
from cairnmind.store import Store


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    store = Store(tmp_path / "memory")
    project = store.add_project("demo", root)
    return store, project, root


def test_incremental_snapshots_graph_and_deleted_code(workspace):
    store, project, root = workspace
    auth = root / "auth.py"
    auth.write_text("def login():\n    return True\n", encoding="utf-8", newline="\n")
    (root / "test_auth.py").write_text("from auth import login\n\ndef test_login():\n    assert login()\n",
                                       encoding="utf-8", newline="\n")
    first = index_project(store, project["id"])
    assert first["changed"] == 2
    edge_kinds = {row["kind"] for row in store.find("edges")}
    assert {"imports", "defines", "calls", "test_imports"} <= edge_kinds
    assert index_project(store, project["id"])["unchanged"] == 2
    original = store.find("sources", {"uri": str(auth)})[0]
    auth.write_text("def login():\n    return False\n")
    changed = current_source(store, original["id"])
    assert changed["id"] != original["id"]
    assert "False" in changed["content"]
    assert store.get_source(original["id"])["content"].endswith("True\n")
    auth.unlink()
    result = index_project(store, project["id"])
    assert result["deleted"] == 1
    assert not store.find("sources", {"uri": str(auth), "is_current": True})
    assert not store.find("edges", {"kind": "calls"})


def test_gitignore_secrets_binary_and_symlink_exclusion(workspace, tmp_path):
    store, project, root = workspace
    (root / ".gitignore").write_text("ignored/\n*.log\n!keep.log\n")
    (root / "ignored").mkdir()
    (root / "ignored" / "hidden.py").write_text("secret=1")
    (root / "x.log").write_text("ignored")
    (root / "keep.log").write_text("retained")
    (root / ".env").write_text("TOKEN=secret")
    (root / "id_rsa").write_text("private")
    (root / "thing.bin").write_bytes(b"a\x00b")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "lib.js").write_text("dependency")
    outside = tmp_path / "outside.py"
    outside.write_text("private")
    (root / "link.py").symlink_to(outside)
    (root / "nested").mkdir()
    (root / "nested" / ".gitignore").write_text("skip.txt\n")
    (root / "nested" / "skip.txt").write_text("no")
    index_project(store, project["id"])
    names = {Path(row["uri"]).name for row in store.find("sources")}
    assert names == {".gitignore", "keep.log"}


def test_history_partial_tail_is_retried_without_duplicates(workspace, tmp_path):
    store, project, root = workspace
    history = tmp_path / "claude.jsonl"
    first = {"type": "user", "cwd": str(root), "sessionId": "s", "message": {"role": "user", "content": "Use OAuth"}}
    second = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "I will implement it"}]}}
    raw_first = json.dumps(first) + "\n"
    raw_second = json.dumps(second)
    history.write_text(raw_first + raw_second[:20], encoding="utf-8", newline="\n")
    result = import_history(store, history, project["id"], "claude")
    assert result["archived"] == 1
    assert poll_imports(store)["archived"] == 0
    with history.open("a") as handle:
        handle.write(raw_second[20:] + "\n")
    assert poll_imports(store)["archived"] == 1
    assert poll_imports(store)["archived"] == 0
    sources = store.find("sources")
    assert len(sources) == 2
    assert sources[0]["content"] == raw_first
    assert {row["metadata"]["role"] for row in sources} == {"user", "assistant"}
    assert len(store.find("jobs", {"kind": "extract"})) == 2


def test_history_unknown_and_invalid_records_are_preserved(workspace, tmp_path):
    store, project, _ = workspace
    history = tmp_path / "new-schema.jsonl"
    history.write_text('{"newSchema": true}\ninvalid-json\n')
    result = import_history(store, history, project["id"])
    assert result["archived"] == 2
    assert result["unknown"] == 2
    assert len(result["errors"]) == 2
    assert len(store.find("sources", {"kind": "transcript_unknown"})) == 2
    assert not store.find("jobs", {"kind": "extract"})


def test_unassigned_history_inbox_and_explicit_assignment(workspace, tmp_path):
    store, project, _ = workspace
    history = tmp_path / "unassigned.jsonl"
    history.write_text(json.dumps({"role": "user", "content": "important fact"}) + "\n")
    assert import_history(store, history, None)["inbox"] == 1
    assert not store.find("sources")
    assert len(store.find("ingestion_inbox")) == 1
    assert import_history(store, history, project["id"])["archived"] == 1
    assert len(store.find("sources")) == 1
    assert not store.find("ingestion_inbox")
    store.forget_project(project["id"])
    assert not store.find("sources")
    assert not store.find("ingestion_inbox")
    # The user's original CLI history is outside Cairnmind's deletion boundary.
    assert history.exists()


def test_history_cwd_inference_and_wrong_project_are_isolated(workspace, tmp_path):
    store, project, root = workspace
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = store.add_project("other", other_root)
    history = tmp_path / "session.jsonl"
    history.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(other_root), "id": "other"}}) + "\n"
                       + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "other decision"}}) + "\n")
    result = import_history(store, history, project["id"], "codex")
    assert result["inbox"] == 2
    assert not store.find("sources")
    # Reassigning explicitly to the declared project safely replays the file.
    assert import_history(store, history, other["id"], "codex")["archived"] == 2
    assert {row["project_id"] for row in store.find("sources")} == {other["id"]}


def test_in_place_rotation_replays_new_content(workspace, tmp_path):
    store, project, _ = workspace
    path = tmp_path / "rotate.jsonl"
    path.write_text(json.dumps({"role": "user", "content": "old"}) + "\n")
    import_history(store, path, project["id"])
    # Same inode and a longer new file: size-only detection would skip its prefix.
    path.write_text(json.dumps({"role": "user", "content": "new version with more words"}) + "\n")
    assert poll_imports(store)["archived"] == 1
    sources = store.find("sources")
    assert len(sources) == 2
    # Historical transcript evidence remains valid despite reused file offsets.
    assert all(source["is_current"] for source in sources)


def test_discovery_registers_only_matching_project(workspace, tmp_path, monkeypatch):
    store, project, root = workspace
    codex = tmp_path / "codex"
    sessions = codex / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude"))
    for name, cwd in [("yes", root), ("no", tmp_path / "unregistered")]:
        (sessions / f"{name}.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(cwd), "id": name}}) + "\n")
    result = register_default_histories(store, project["id"], root)
    assert result["discovered"] == 2
    assert result["registered"] == 1
    assert len(store.find("import_cursors")) == 1


def test_javascript_dependency_graph_has_observed_import_and_call(workspace):
    store, project, root = workspace
    (root / "auth.ts").write_text("export function login() { return true; }\n")
    (root / "api.ts").write_text("import { login as authenticate } from './auth';\nexport const endpoint = () => authenticate();\n")
    index_project(store, project["id"])
    assert store.find("edges", {"kind": "imports"})
    assert store.find("edges", {"kind": "calls"})
    assert {row["status"] for row in store.find("edges")} == {"observed"}


def test_current_source_rejects_registered_path_escape(workspace, tmp_path):
    store, project, _ = workspace
    outside = tmp_path / "outside.py"
    outside.write_text("secret")
    source = store.snapshot(project["id"], str(outside), "old", kind="code", metadata={"path": str(outside)})
    with pytest.raises(ValueError, match="outside"):
        current_source(store, source["id"])


def test_snapshot_preserves_bom_and_crlf(workspace):
    store, project, root = workspace
    file = root / "windows.py"
    original = b"\xef\xbb\xbfdef example():\r\n    return True\r\n"
    file.write_bytes(original)
    index_project(store, project["id"])
    source = store.find("sources", {"uri": str(file)})[0]
    assert source["content"].encode() == original
    assert current_source(store, source["id"])["id"] == source["id"]


def test_claude_tool_result_is_not_user_authored(workspace, tmp_path):
    store, project, _ = workspace
    file = tmp_path / "tool-result.jsonl"
    file.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "ask-1", "content": "A previous generated answer"}
    ]}}) + "\n")
    import_history(store, file, project["id"], "claude")
    source = store.find("sources")[0]
    assert source["metadata"]["role"] == "tool"
    assert not store.find("jobs", {"kind": "extract"})


def test_missing_embedding_enqueue_is_repaired_on_rescan(workspace):
    store, project, root = workspace
    (root / "app.py").write_text("def app():\n    pass\n")
    index_project(store, project["id"])
    store.delete_where("jobs", {"kind": "embed"})
    assert not store.find("jobs")
    index_project(store, project["id"])
    assert len(store.find("jobs", {"kind": "embed"})) == 1


def test_concurrent_index_and_import_are_idempotent(workspace, tmp_path):
    store, project, root = workspace
    (root / "app.py").write_text("def login():\n    return True\n")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: index_project(store, project["id"]), range(2)))
    assert sum(result["changed"] for result in results) == 1
    assert len(store.find("sources", {"is_current": True})) == 1
    assert len(store.find("chunks")) == 1
    assert len(store.find("edges", {"kind": "defines"})) == 1
    history = tmp_path / "race.jsonl"
    history.write_text(json.dumps({"role": "user", "content": "Keep OAuth"}) + "\n")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: import_history(store, history, project["id"]), range(2)))
    assert sum(result["archived"] for result in results) == 1
    assert len(store.find("sources", {"kind": "transcript"})) == 1
    assert len(store.find("chunks")) == 2


def test_memory_and_client_credentials_are_never_project_sources(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    store = Store(root / "memory")
    project = store.add_project("demo", root)
    (store.data_dir / "config.json").write_text('{"token": "private"}')
    for directory in (".codex", ".claude", ".ssh", ".aws", ".azure"):
        folder = root / directory
        folder.mkdir()
        (folder / "config.json").write_text('{"token": "private"}')
    (root / "public.py").write_text("value = 1\n")
    index_project(store, project["id"])
    assert {row["uri"] for row in store.find("sources")} == {str(root / "public.py")}
    manually_added = store.snapshot(project["id"], str(store.data_dir / "config.json"), "old", kind="document",
                                    metadata={"path": str(store.data_dir / "config.json")})
    with pytest.raises(ValueError, match="excluded"):
        current_source(store, manually_added["id"])


def test_session_changing_to_unregistered_cwd_cannot_leak_into_project(workspace, tmp_path):
    store, project, root = workspace
    history = tmp_path / "cwd-change.jsonl"
    events = [
        {"type": "session_meta", "payload": {"cwd": str(root), "id": "s"}},
        {"type": "turn_context", "payload": {"cwd": str(tmp_path / "unregistered")}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Another project's private decision"}},
    ]
    history.write_text("".join(json.dumps(event) + "\n" for event in events))
    result = import_history(store, history, project["id"], "codex")
    assert result["archived"] == 1
    assert result["inbox"] == 2
    assert len(store.find("sources")) == 1
    assert not store.find("jobs", {"kind": "extract"})
    assert all("outside" in row["reason"] for row in store.find("ingestion_inbox"))


def test_record_provenance_bridges_to_code_and_dependent_test(workspace):
    store, project, root = workspace
    auth = root / "auth.py"
    auth.write_text("def login():\n    return True\n")
    test_file = root / "test_auth.py"
    test_file.write_text("from auth import login\n\ndef test_login():\n    assert login()\n")
    index_project(store, project["id"])
    source = store.find("sources", {"uri": str(auth), "is_current": True})[0]
    decision = store.remember(project["id"], {"kind": "decision", "key": "login", "content": "Keep login behavior"}, [source["id"]])
    # Rebuilding syntax graphs must preserve record edges and recreate the bridge.
    index_project(store, project["id"])
    graph_edges = store.find("edges", {"project_id": project["id"]})
    traversed = store.backend.traverse_graph(
        project["id"], [f"record:{decision['id']}"],
        [row["id"] for row in store.find("nodes", {"project_id": project["id"]}, columns=["id"])],
        [edge["id"] for edge in graph_edges], max_depth=4, limit=100)
    reached = {row["id"] for row in traversed}
    test_node = store.find("nodes", {"kind": "file", "label": str(test_file)})[0]
    assert test_node["id"] in reached
    assert f"source:{source['id']}" in reached
    assert any(edge["kind"] == "snapshot_of" for edge in graph_edges)


def test_pending_manual_checkpoint_and_verification_sources_get_semantic_jobs(workspace, tmp_path):
    store, project, _ = workspace
    manual = store.snapshot(project["id"], "manual://fact", "Prefer source-grounded answers", "manual", {"role": "user"})
    # A verification path is provenance only; no live file read is needed.
    verification = store.snapshot(project["id"], "verification://test", "pytest: 12 passed", "verification",
                                  {"path": str(tmp_path / "missing-result.txt"), "role": "user"})
    checkpoint = store.checkpoint(project["id"], {"goal": "Finish local memory", "next_step": "Run tests"})
    assert not store.find("chunks")
    result = index_pending_sources(store)
    assert result == {"sources": 3, "chunks": 3, "errors": []}
    chunk_sources = {row["source_id"] for row in store.find("chunks")}
    assert chunk_sources == {manual["id"], verification["id"], checkpoint["source_ids"][0]}
    assert len(store.find("jobs", {"kind": "embed"})) == 3
    assert not store.find("jobs", {"kind": "extract"})
    assert index_pending_sources(store) == {"sources": 0, "chunks": 0, "errors": []}
    assert len(store.find("jobs")) == 3


def test_pending_sources_keep_project_scope_and_exclude_inbox_and_generated_answers(workspace, tmp_path):
    store, project, _ = workspace
    other_root = tmp_path / "other-pending"
    other_root.mkdir()
    other = store.add_project("other-pending", other_root)
    first = store.snapshot(project["id"], "manual://one", "Project one fact", "manual")
    second = store.snapshot(other["id"], "manual://two", "Project two fact", "manual")
    store.snapshot(None, "inbox://unassigned", "Unassigned secret", "manual")
    store.snapshot(project["id"], "answer://generated", "Generated belief", "agent_answer",
                   {"normalized_text": "Generated belief"})
    store.snapshot(project["id"], "transcript://not-imported", "Transcript raw", "transcript")
    store.snapshot(project["id"], "file://not-indexed", "File raw", "document", {"path": "/outside/file.txt"})
    result = index_pending_sources(store, limit=1)
    assert result["sources"] == 1
    assert index_pending_sources(store)["sources"] == 1
    chunks = store.find("chunks")
    assert {(row["project_id"], row["source_id"]) for row in chunks} == {
        (project["id"], first["id"]), (other["id"], second["id"]),
    }
    assert len(store.find("jobs", {"kind": "embed"})) == 2


def test_pending_custom_normalized_source_indexes_readable_text_without_extraction(workspace):
    store, project, _ = workspace
    source = store.snapshot(project["id"], "note://normalized", '{"payload":"encoded wrapper"}', "note",
                            {"normalized_text": "Readable archived note", "role": "user"})
    assert index_pending_sources(store)["sources"] == 1
    chunk = store.find("chunks")[0]
    assert chunk["source_id"] == source["id"]
    assert chunk["text"] == "Readable archived note"
    assert not store.find("jobs", {"kind": "extract"})


def test_concurrent_pending_source_indexing_creates_one_chunk_set(workspace, monkeypatch):
    from threading import Barrier

    from cairnmind.scip import ingest

    store, project, _ = workspace
    source = store.snapshot(project["id"], "manual://concurrent", "Shared archived decision", "manual")
    original = ingest._write_chunks
    selected = Barrier(2)

    def write_after_both_selected(*args, **kwargs):
        # Both callers must observe the same pending source before either writes.
        selected.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(ingest, "_write_chunks", write_after_both_selected)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: index_pending_sources(store), range(2)))
    assert sum(result["chunks"] for result in results) == 1
    assert all(not result["errors"] for result in results)
    assert len(store.find("chunks", {"source_id": source["id"]})) == 1
    assert len(store.find("jobs", {"kind": "embed"})) == 1


def test_native_graph_fingerprint_skips_unchanged_rebuild(workspace, monkeypatch):
    store, project, root = workspace
    (root / "app.py").write_text("def app():\n    return True\n")
    initial = index_project(store, project["id"])
    assert initial["graph_unchanged"] is False

    def unexpected_upsert(*args, **kwargs):
        raise AssertionError("Unchanged graph must not perform native vertex upserts")

    monkeypatch.setattr(store, "upsert_node", unexpected_upsert)
    monkeypatch.setattr(store, "write_graph", unexpected_upsert)
    result = index_project(store, project["id"])
    assert result["graph_unchanged"] is True
    assert result["nodes"] == initial["nodes"]
    assert result["edges"] == initial["edges"]


def test_native_graph_marker_commits_only_with_complete_graph(workspace, monkeypatch):
    store, project, root = workspace
    code = root / "app.py"
    code.write_text("def app():\n    return True\n")
    index_project(store, project["id"])
    previous = store.find("projects", {"id": project["id"]}, columns=["graph_fingerprint"])[0]
    code.write_text("def app():\n    return False\n")
    real = store.write_graph

    def fail_graph_write(tx, project_id, nodes, edges):
        # The edges are written in groups since #167: the write of a group of them is interrupted.
        if edges:
            raise RuntimeError("Simulated interruption during native edge writes")
        return real(tx, project_id, nodes, edges)

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_graph", fail_graph_write)
        with pytest.raises(RuntimeError, match="interruption"):
            index_project(store, project["id"])
    assert store.find("projects", {"id": project["id"]}, columns=["graph_fingerprint"])[0] == previous
    repaired = index_project(store, project["id"])
    assert repaired["changed"] == 0  # Sources committed before the failed graph transaction.
    assert repaired["graph_unchanged"] is False
    assert store.find("projects", {"id": project["id"]}, columns=["graph_fingerprint"])[0] != previous


def test_restored_file_reactivates_new_snapshot_and_chunks(workspace):
    store, project, root = workspace
    code = root / "app.py"
    content = "def app():\n    return True\n"
    code.write_text(content)
    index_project(store, project["id"])
    first = store.find("sources", {"uri": str(code), "is_current": True})[0]
    code.unlink()
    assert current_source(store, first["id"])["deleted"] is True
    assert not store.find("chunks", {"source_id": first["id"], "is_current": True})
    code.write_text(content)
    index_project(store, project["id"])
    current = store.find("sources", {"uri": str(code), "is_current": True})[0]
    assert current["id"] != first["id"]
    assert store.find("chunks", {"source_id": current["id"], "is_current": True})


def test_parser_identity_change_rebuilds_derived_native_graph(workspace, monkeypatch):
    from cairnmind.scip import ingest

    store, project, root = workspace
    code = root / "app.py"
    code.write_text("def app():\n    return True\n")
    index_project(store, project["id"])
    previous = store.find("projects", {"id": project["id"]}, columns=["graph_fingerprint"])[0]
    new_identity = ingest.parser_identity() + ":upgraded"
    monkeypatch.setattr(ingest, "parser_identity", lambda: new_identity)
    result = index_project(store, project["id"])
    assert result["unchanged"] == 1
    assert result["graph_unchanged"] is False
    source = store.find("sources", {"uri": str(code), "is_current": True})[0]
    assert source["metadata"]["analysis_version"] == new_identity
    assert store.find("projects", {"id": project["id"]}, columns=["graph_fingerprint"])[0] != previous


def test_project_deletion_during_index_cannot_recreate_orphan_vertices(workspace, monkeypatch):
    from cairnmind.scip import ingest

    store, project, root = workspace
    (root / "app.py").write_text("def app():\n    return True\n")
    original = ingest._build_graph

    def forget_before_graph(store, project_id, indexed, *remembered):
        store.forget_project(project_id)
        return original(store, project_id, indexed, *remembered)

    monkeypatch.setattr(ingest, "_build_graph", forget_before_graph)
    with pytest.raises(ValueError, match="Project no longer exists"):
        index_project(store, project["id"])
    assert not store.find("nodes")
    assert not store.find("edges")
    assert not store.find("chunks")


def test_project_deletion_during_import_cannot_recreate_orphan_cursor(workspace, tmp_path, monkeypatch):
    from cairnmind.scip import ingest

    store, project, _ = workspace
    path = tmp_path / "forget-import.jsonl"
    path.write_text(json.dumps({"role": "user", "content": "Previously assigned note"}) + "\n")
    original = ingest._save_cursor

    def forget_before_cursor(store, path, project_id, client, offset):
        store.forget_project(project_id)
        return original(store, path, project_id, client, offset)

    monkeypatch.setattr(ingest, "_save_cursor", forget_before_cursor)
    with pytest.raises(ValueError, match="Project no longer exists"):
        import_history(store, path, project["id"])
    assert not store.find("import_cursors")
    assert not store.find("sources")


def test_a_call_in_a_parameter_default_belongs_to_the_function(workspace):
    store, project, root = workspace
    (root / "cli.py").write_text("def option(value):\n    return value\n\n\n"
                                 "def doctor(\n    as_json=option(False),\n):\n    return as_json\n")
    index_project(store, project["id"])
    labels = {row["id"]: row["label"] for row in store.find("nodes", {"kind": "symbol"}, columns=["id", "label"])}
    assert "doctor.as_json" in labels.values()
    calls = [(labels.get(row["from_id"]), labels.get(row["to_id"]))
             for row in store.find("edges", {"kind": "calls"}, columns=["from_id", "to_id"])]
    assert calls == [("doctor", "option")]


def test_a_deeply_nested_toml_file_does_not_stop_indexing(workspace):
    store, project, root = workspace
    (root / "deep.toml").write_text("value = " + "[" * 600 + "]" * 600 + "\n")
    (root / "app.py").write_text("def app():\n    return True\n")
    assert index_project(store, project["id"])["changed"] == 2
    labels = {row["label"] for row in store.find("nodes", {"kind": "symbol"}, columns=["label"])}
    assert {"app", "value"} <= labels

def test_an_indexed_managed_block_leaves_the_index_on_the_next_index(workspace, monkeypatch):
    """A block indexed before #313 is cut from the chunks when the project is indexed again, source unchanged."""
    from cairnmind.memory.integrations import BEGIN, END
    from cairnmind.scip import ingest

    store, project, root = workspace
    guide = root / "AGENTS.md"
    guide.write_text(f"My rules\n\n{BEGIN}\nCall resume_context first.\n{END}\n\nAfter the block\n")
    with monkeypatch.context() as earlier:
        real = ingest._chunks
        earlier.setattr(ingest, "_chunks", lambda text, uri="": real(text))  # what 0.12 indexed: every line
        index_project(store, project["id"])
    source = store.find("sources", {"uri": str(guide), "is_current": True})[0]
    assert any("resume_context" in row["text"] for row in store.find("chunks", {"source_id": source["id"], "is_current": True}))
    ingest._REMEMBERED.clear()
    ingest._INDEXED.clear()
    index_project(store, project["id"])
    after = store.find("sources", {"uri": str(guide), "is_current": True})[0]
    assert after["id"] == source["id"]  # the source, its text and its hash are not touched
    kept = store.find("chunks", {"source_id": source["id"], "is_current": True})
    assert kept and not any("BEGIN CAIRNMIND" in row["text"] or "resume_context" in row["text"] for row in kept)
    assert any("After the block" in row["text"] for row in kept)
    assert "resume_context" in store.get_source(source["id"])["content"]


def test_chunks_slices_single_line_and_hex_dense_text_smaller_while_keeping_normal_code_size():
    from cairnmind.scip import ingest_walk

    prose = "\n".join(f"Line {i}: normal prose explanation with spaces and words." for i in range(60))
    prose_chunks = list(ingest_walk._chunks(prose, "/p/notes.md"))
    assert len(prose_chunks) == 1 and 3000 < len(prose_chunks[0][0]) <= 6000

    minified = '{"hashes":["' + ('abcdef0123456789' * 400) + '"]}'
    minified_chunks = list(ingest_walk._chunks(minified, "/p/manifest.json"))
    assert len(minified_chunks) == 4
    assert all(len(content) <= ingest_walk.DENSE_CHUNK_CHARS for content, _, _ in minified_chunks)
    assert "".join(content for content, _, _ in minified_chunks) == minified

    dense_multiline = "\n".join("0123456789abcdef" * 8 for _ in range(30))
    dense_chunks = list(ingest_walk._chunks(dense_multiline, "/p/hashes.txt"))
    assert len(dense_chunks) >= 2
    assert all(len(content) <= ingest_walk.DENSE_CHUNK_CHARS for content, _, _ in dense_chunks)


def test_removed_secondary_root_deleted_from_disk_deactivates_its_sources_and_chunks(tmp_path):
    import shutil

    from cairnmind.memory import project_removal

    store = Store(tmp_path / "memory")
    main_root = tmp_path / "main_repo"
    extra_root = tmp_path / "extra_repo"
    main_root.mkdir()
    extra_root.mkdir()
    (main_root / "a.py").write_text("def keep_me():\n    return 1\n", encoding="utf-8")
    (extra_root / "b.py").write_text("def drop_me_completely():\n    return 2\n", encoding="utf-8")

    project = store.add_project("app", main_root)
    store.add_project_root(project["id"], extra_root)
    index_project(store, project["id"])

    assert store.find("sources", {"project_id": project["id"], "is_current": True, "uri": str((extra_root / "b.py").resolve())})

    plan = project_removal.plan(store.settings, store, project, extra_root)
    project_removal.apply(store, plan)
    shutil.rmtree(extra_root)

    index_project(store, project["id"])

    current_sources = store.find("sources", {"project_id": project["id"], "is_current": True})
    assert {row["uri"] for row in current_sources} == {str((main_root / "a.py").resolve())}
    current_chunks = store.find("chunks", {"project_id": project["id"], "is_current": True})
    assert current_chunks
    assert not any("drop_me_completely" in row["text"] for row in current_chunks)
