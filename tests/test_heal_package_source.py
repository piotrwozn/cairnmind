"""A quote healed inside a snapshot package leaves a source every reader treats like any other source (#574).

A package has no chunks table: chunks are derived on import for each current source, never carried. So the source
healing adds is written as the exporter writes a file source, and these tests show each reader copes with the
healed package on the backend the suite runs: import, search, evidence, export, the inspector page, backup+restore.
No raw query: the module runs on both backends.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from cairnmind.agents.retrieval import Retriever
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.quote_healing import heal_snapshot_package, sha256_quote
from cairnmind.scip.ingest import index_project
from cairnmind.storage.storage_query import db_find
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector

V1 = "import os\n\ndef verify_session(token):\n    return len(token) == 64\n"
V2 = "# one\n# two\n# three\n" + V1
QUOTE = "    return len(token) == 64"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def _healed_package(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "auth.py").write_text(V1, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v1")
    origin = Store(tmp_path / "origin")
    project = origin.add_project("demo", repo)
    index_project(origin, project["id"])
    source = db_find(origin, "sources", {"project_id": project["id"], "uri": str(repo / "auth.py"), "is_current": True})[0]
    record = origin.remember(project["id"], {"kind": "decision", "key": "tokens", "content": "Tokens are 64 characters.",
                                             "metadata": {"evidence": QUOTE}}, [source["id"]])
    manifest = MemoryManager(origin).snapshot(project["id"])["manifest_path"]
    (repo / "auth.py").write_text(V2, encoding="utf-8", newline="\n")
    _git(repo, "commit", "-qam", "v2")
    healed = heal_snapshot_package(manifest, repo)
    assert len(healed["healed"]) == 1
    return repo, manifest, project["id"], record["id"], healed


def test_a_quote_healed_in_a_package_is_read_by_every_reader_and_survives_backup_and_restore(tmp_path):
    repo, manifest, pid, rid, healed = _healed_package(tmp_path)
    dest = Store(tmp_path / "dest")
    assert MemoryManager(dest).import_snapshot(manifest, repo)["status"] == "imported"

    def check(store):
        record = next(r for r in store.list_records(pid) if r["id"] == rid)
        ref = record["metadata"]["quote_ref"]
        assert ref["status"] == "healed" and ref["quote_sha256"] == sha256_quote(QUOTE)
        # The healed quote verifies against the bytes of the source the record points at.
        source = store.get_source(ref["source_id"])
        lines = source["content"].splitlines()
        assert "\n".join(lines[ref["line_start"] - 1:ref["line_end"]]) == QUOTE
        assert evidence_states(store, pid, [record])[rid]["evidence_state"] == "anchored"
        # Search reads the project's indexed copy of the file; the package source, like every imported file
        # source, has no chunks of its own.
        retriever = Retriever(store, store.settings, None)
        assert any(rid in str(hit) for hit in retriever.search(pid, "tokens characters"))
        assert any("verify_session" in str(hit) for hit in retriever.search(pid, "verify_session"))
        # The inspector opens the record's page and lists the healed source.
        inspector = Inspector(store)
        assert inspector.record(pid, rid)["record"]["id"] == rid
        assert ref["source_id"] in {s["id"] for s in inspector.page("sources", pid)["items"]}
        assert inspector.page("records", pid)["items"]
        assert any(r["id"] == rid for r in store.export(pid)["records"])

    index_project(dest, pid)  # an imported file source is unverified until the local files are indexed
    check(dest)
    restored = Store(tmp_path / "restored")
    restored.restore(dest.backup(tmp_path / "b.cairnmind.json.gz"))
    check(restored)
