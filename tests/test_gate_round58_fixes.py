"""Release-gate Round 58 regression tests (#843)."""
from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.agents.agent_extract import _extraction_failure_reason
from cairnmind.config import Settings
from cairnmind.storage.store_graph import record_graph
from cairnmind.store import Store


def _sqlite_store(tmp_path: Path, name: str = "db58") -> Store:
    data_dir = tmp_path / name
    s = Settings.load(data_dir, create=True)
    s.storage_backend = "sqlite"
    s.save()
    return Store(data_dir, settings=s)


def test_duplicate_depends_on_rejected_and_record_graph_resilient(tmp_path: Path) -> None:
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("p58", tmp_path)
        pid = proj["id"]
        with store.transaction() as tx:
            src = store.new_source(
                tx, pid, "notes://r58", "note text", kind="note", metadata={"origin": "human", "role": "person"}
            )
        t1 = store.remember(pid, {"kind": "task", "content": "First step"}, [src["id"]])
        t2 = store.remember(pid, {"kind": "task", "content": "Second step"}, [src["id"]])

        # 1. Task creation/update via Store.remember rejects duplicate depends_on cleanly
        with pytest.raises(ValueError, match="must not contain duplicates") as exc1:
            store.remember(
                pid,
                {"kind": "task", "content": "Bad dep create", "metadata": {"depends_on": [t1["id"], t1["id"]]}},
                [src["id"]],
            )
        assert _extraction_failure_reason(exc1.value) == "task_dependencies_invalid"

        with pytest.raises(ValueError, match="must not contain duplicates"):
            store.remember(
                pid,
                {"id": t2["id"], "expected_version": t2["version"], "metadata": {"depends_on": [t1["id"], t1["id"]]}},
                [src["id"]],
            )

        # 2. CLI `task add` rejects duplicate --depends-on cleanly without hitting SQLite UNIQUE edges.id
        cli_res = CliRunner().invoke(
            cli.app,
            [
                "--data-dir",
                str(store.settings.data_dir),
                "task",
                "add",
                pid,
                "Cli task",
                "--depends-on",
                t1["id"],
                "--depends-on",
                t1["id"],
            ],
        )
        assert cli_res.exit_code != 0
        assert "UNIQUE constraint failed" not in f"{cli_res.exception or ''}\n{cli_res.output}"
        assert "must not contain duplicates" in f"{cli_res.exception or ''}\n{cli_res.output}"

        # 3. Non-task record with duplicate or non-list depends_on and direct record_graph with duplicate sources
        fact = store.remember(
            pid,
            {"kind": "fact", "content": "Fact note", "metadata": {"depends_on": [t1["id"], t1["id"]]}},
            [src["id"]],
        )
        fact2 = store.remember(
            pid,
            {"kind": "fact", "content": "Fact nonlist", "metadata": {"depends_on": 123}},
            [src["id"]],
        )
        fact3 = store.remember(
            pid,
            {"kind": "fact", "content": "Fact unhashable", "metadata": {"depends_on": [{"id": "x"}, ["nested"]]}},
            [src["id"]],
        )
        assert fact["id"] and fact2["id"] and fact3["id"]

        with store.transaction() as tx:
            tx.known = {"projects": {pid}, "sources": {}, "nodes": {}, "edges": {}}
            record_graph(
                store,
                tx,
                {
                    "id": fact["id"],
                    "project_id": pid,
                    "kind": "fact",
                    "content": "Fact note",
                    "status": "confirmed",
                    "source_ids": [src["id"], src["id"]],
                    "metadata": {"depends_on": [t1["id"], t1["id"]]},
                },
            )
            # Second call in same transaction with pre-populated tx.known also updates cleanly and keeps edges
            record_graph(
                store,
                tx,
                {
                    "id": fact["id"],
                    "project_id": pid,
                    "kind": "fact",
                    "content": "Fact note updated",
                    "status": "confirmed",
                    "source_ids": [src["id"], src["id"]],
                    "metadata": {"depends_on": [t1["id"], t1["id"], {"bad": 1}]},
                },
            )
        persisted_edges = store.find("edges", {"from_id": f"record:{fact['id']}"})
        assert {(e["kind"], e["to_id"]) for e in persisted_edges} == {
            ("supported_by", f"source:{src['id']}"),
            ("depends_on", f"record:{t1['id']}"),
        }
        assert len(persisted_edges) == 2
    finally:
        store.close()
