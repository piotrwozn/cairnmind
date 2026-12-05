"""Release-gate Round 26 regression tests (#763)."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from conftest import person_proven

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings
from cairnmind.memory.snapshot_privacy import SnapshotPrivacyError, apply_snapshot_privacy
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.storage import inspector_graph
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector
from cairnmind.ui.live_cockpit_plans import preferred_claim_root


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


def test_local_wt1_record_graph_nodes_preserved_with_wt1_to_wt2_binding_and_imports(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"shared.py": "def calc():\n    return 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-r26", str(wt2))

    data_dir = tmp_path / "db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r26-graph", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)

        with store.transaction() as tx:
            tx.insert_document(
                "memory_bindings",
                {
                    "id": str(uuid4()),
                    "project_id": pid,
                    "origin_root": str(c_wt1),
                    "local_root": str(c_wt2),
                },
            )

        local_src = store.snapshot(
            pid,
            str(c_wt1 / "shared.py"),
            "def calc():\n    return 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "shared.py"), "relative_path": "shared.py"},
        )
        imp_src = store.snapshot(
            pid,
            (c_wt1 / "shared.py").as_uri() + "#imp",
            "def calc():\n    return 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "shared.py"), "relative_path": "shared.py"},
        )
        with store.transaction() as tx:
            tx.insert_document(
                "memory_imports",
                {
                    "id": str(uuid4()),
                    "project_id": pid,
                    "source_ids": [imp_src["id"]],
                },
            )

        local_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-alpha-local",
                "content": "Alpha local calc decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [local_src["id"]],
        )
        imp_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-beta-imported",
                "content": "Beta imported calc decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [imp_src["id"]],
        )
        mixed_imp_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-gamma-mixed",
                "content": "Gamma mixed imported calc decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [local_src["id"], imp_src["id"]],
        )
        qref_imp_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-delta-qref",
                "content": "Delta qref imported calc decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [local_src["id"]],
        )
        with store.transaction() as tx:
            tx.update_where(
                "records",
                set_fields={"metadata.quote_ref": {"source_id": local_src["id"], "original_source_id": imp_src["id"]}},
                where={"id": qref_imp_rec["id"]},
            )
            tx.update_where(
                "record_revisions",
                set_fields={
                    "snapshot.metadata.quote_ref": {
                        "source_id": local_src["id"],
                        "original_source_id": imp_src["id"],
                    }
                },
                where={"record_id": qref_imp_rec["id"]},
            )

        with person_proven():
            insp = Inspector(store)
            for rec in (local_rec, imp_rec, mixed_imp_rec, qref_imp_rec):
                insp.review(pid, rec["id"], "confirm", rec["version"])

        ret = Retriever(store, store.settings)
        roots = [c_wt1, c_wt2]

        # 1. Retriever._graph_ids and Retriever.graph on wt1 keep local_rec and its supported_by edge,
        # while excluding all three imported records bound wt1 -> wt2.
        elig_src_wt1 = ret._source_ids(pid, c_wt1, roots, include_history=True)
        nodes_wt1, edges_wt1 = ret._graph_ids(pid, c_wt1, roots, elig_src_wt1)
        assert f"record:{local_rec['id']}" in nodes_wt1
        assert f"record:{imp_rec['id']}" not in nodes_wt1
        assert f"record:{mixed_imp_rec['id']}" not in nodes_wt1
        assert f"record:{qref_imp_rec['id']}" not in nodes_wt1
        assert local_rec["id"] in ret._record_ids(pid, c_wt1, roots)

        g_wt1 = ret.graph(pid, "Alpha local calc decision", worktree=c_wt1)
        g_wt1_node_ids = {n["id"] for n in g_wt1["nodes"]}
        assert f"record:{local_rec['id']}" in g_wt1_node_ids
        assert any(
            e["kind"] == "supported_by"
            and e["from_id"] == f"record:{local_rec['id']}"
            and e["to_id"] == f"source:{local_src['id']}"
            for e in g_wt1["edges"]
        )
        assert f"record:{imp_rec['id']}" not in g_wt1_node_ids
        assert f"record:{mixed_imp_rec['id']}" not in g_wt1_node_ids
        assert f"record:{qref_imp_rec['id']}" not in g_wt1_node_ids
        assert edges_wt1  # non-empty incident edges retained

        # KnowledgeAgent graph tool on wt1 sees local_rec.
        agent = KnowledgeAgent(store, store.settings)
        agent_g_wt1 = asyncio.run(
            agent._tool("graph", {"query": "Alpha local calc decision"}, pid, {}, worktree=c_wt1)
        )
        assert f"record:{local_rec['id']}" in {n["id"] for n in agent_g_wt1["nodes"]}

        # 2. Retriever._graph_ids, Retriever.graph, and KnowledgeAgent on wt2 exclude local_rec and
        # include all three imported records.
        elig_src_wt2 = ret._source_ids(pid, c_wt2, roots, include_history=True)
        nodes_wt2, _ = ret._graph_ids(pid, c_wt2, roots, elig_src_wt2)
        assert f"record:{local_rec['id']}" not in nodes_wt2
        assert f"record:{imp_rec['id']}" in nodes_wt2
        assert f"record:{mixed_imp_rec['id']}" in nodes_wt2
        assert f"record:{qref_imp_rec['id']}" in nodes_wt2

        g_wt2 = ret.graph(pid, "imported calc decision", worktree=c_wt2)
        g_wt2_node_ids = {n["id"] for n in g_wt2["nodes"]}
        assert f"record:{local_rec['id']}" not in g_wt2_node_ids
        assert f"record:{imp_rec['id']}" in g_wt2_node_ids
        assert f"record:{mixed_imp_rec['id']}" in g_wt2_node_ids
        assert f"record:{qref_imp_rec['id']}" in g_wt2_node_ids

        # 3. Inspector.graph and _graph_rows match symmetry on wt1 vs wt2 with zero orphan record:* nodes
        # and exact counts parity between paged (_full=False) and full (_full=True) views.
        insp_g_wt1 = insp.graph(pid, worktree=str(c_wt1))
        insp_g_wt1_full = insp.graph(pid, worktree=str(c_wt1), _full=True)
        assert insp_g_wt1["counts"] == insp_g_wt1_full["counts"]
        insp_wt1_ids = {n["id"] for n in insp_g_wt1["nodes"]}
        assert f"record:{local_rec['id']}" in insp_wt1_ids
        assert f"record:{imp_rec['id']}" not in insp_wt1_ids
        assert f"record:{mixed_imp_rec['id']}" not in insp_wt1_ids
        assert f"record:{qref_imp_rec['id']}" not in insp_wt1_ids
        raw_wt1 = insp._graph_rows(insp._scope(pid, str(c_wt1)))
        assert {n["id"] for n in raw_wt1["nodes"] if n["id"].startswith("record:")} == {
            f"record:{local_rec['id']}"
        }

        insp_g_wt2 = insp.graph(pid, worktree=str(c_wt2))
        insp_g_wt2_full = insp.graph(pid, worktree=str(c_wt2), _full=True)
        assert insp_g_wt2["counts"] == insp_g_wt2_full["counts"]
        insp_wt2_ids = {n["id"] for n in insp_g_wt2["nodes"]}
        assert f"record:{local_rec['id']}" not in insp_wt2_ids
        assert f"record:{imp_rec['id']}" in insp_wt2_ids
        assert f"record:{mixed_imp_rec['id']}" in insp_wt2_ids
        assert f"record:{qref_imp_rec['id']}" in insp_wt2_ids
        raw_wt2 = insp._graph_rows(insp._scope(pid, str(c_wt2)))
        raw_wt2_record_nodes = {n["id"] for n in raw_wt2["nodes"] if n["id"].startswith("record:")}
        assert raw_wt2_record_nodes == {f"record:{imp_rec['id']}"}
    finally:
        store.close()


def test_foreign_binding_paged_counts_parity_with_mixed_source_record(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"shared.py": "def calc():\n    return 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-r26-foreign", str(wt2))

    data_dir = tmp_path / "db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r26-foreign-parity", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)
        foreign_origin = "/foreign/repo"

        with store.transaction() as tx:
            tx.insert_document(
                "memory_bindings",
                {
                    "id": str(uuid4()),
                    "project_id": pid,
                    "origin_root": foreign_origin,
                    "local_root": str(c_wt2),
                },
            )

        local_src = store.snapshot(
            pid,
            str(c_wt1 / "shared.py"),
            "def calc():\n    return 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "shared.py"), "relative_path": "shared.py"},
        )
        imp_src = store.snapshot(
            pid,
            f"file://{foreign_origin}/shared.py#imp",
            "def calc():\n    return 1\n",
            "code",
            {"root": foreign_origin, "path": f"{foreign_origin}/shared.py", "relative_path": "shared.py"},
        )
        with store.transaction() as tx:
            tx.insert_document(
                "memory_imports",
                {
                    "id": str(uuid4()),
                    "project_id": pid,
                    "source_ids": [imp_src["id"]],
                },
            )

        mixed_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "foreign-mixed",
                "content": "Mixed source foreign record",
                "metadata": {"worktree": foreign_origin},
            },
            [local_src["id"], imp_src["id"]],
        )

        insp = Inspector(store)
        scope_wt2 = insp._scope(pid, str(c_wt2))
        assert scope_wt2[4] == scope_wt2[3]
        assert inspector_graph.held(insp, scope_wt2) is not None

        paged = insp.graph(pid, worktree=str(c_wt2))
        full = insp.graph(pid, worktree=str(c_wt2), _full=True)
        assert paged["counts"] == full["counts"]
        assert f"record:{mixed_rec['id']}" in {n["id"] for n in paged["nodes"]}
        assert f"record:{mixed_rec['id']}" in {n["id"] for n in full["nodes"]}
    finally:
        store.close()


def test_portable_import_origin_without_memory_imports_parity(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"shared.py": "def calc():\n    return 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-r26-origin", str(wt2))

    data_dir = tmp_path / "db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r26-origin-parity", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)

        with store.transaction() as tx:
            tx.insert_document(
                "memory_bindings",
                {
                    "id": str(uuid4()),
                    "project_id": pid,
                    "origin_root": str(c_wt1),
                    "local_root": str(c_wt2),
                },
            )

        local_src = store.snapshot(
            pid,
            str(c_wt1 / "shared.py"),
            "def calc():\n    return 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "shared.py"), "relative_path": "shared.py"},
        )
        imp_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "portable-origin-only",
                "content": "Portable origin decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [local_src["id"]],
        )
        with store.transaction() as tx:
            tx.update_where("records", set_fields={"origin": "portable_import"}, where={"id": imp_rec["id"]})
            tx.update_where(
                "record_revisions",
                set_fields={"snapshot.origin": "portable_import"},
                where={"record_id": imp_rec["id"]},
            )
            tx.update_where(
                "nodes",
                set_fields={"origin": "portable_import"},
                where={"id": f"record:{imp_rec['id']}"},
            )

        ret = Retriever(store, store.settings)
        roots = [c_wt1, c_wt2]
        assert {r["id"] for r in ret.records(pid, worktree=c_wt2)} == {imp_rec["id"]}
        assert ret._record_ids(pid, c_wt2, roots) == {imp_rec["id"]}
        elig_wt2 = ret._source_ids(pid, c_wt2, roots, include_history=True)
        nodes_wt2, _ = ret._graph_ids(pid, c_wt2, roots, elig_wt2)
        assert f"record:{imp_rec['id']}" in nodes_wt2
        assert f"record:{imp_rec['id']}" in {n["id"] for n in ret.graph(pid, "Portable origin decision", worktree=c_wt2)["nodes"]}

        assert ret.records(pid, worktree=c_wt1) == []
        assert ret._record_ids(pid, c_wt1, roots) == set()

        insp = Inspector(store)
        assert insp.record(pid, imp_rec["id"], worktree=str(c_wt2))["record"]["id"] == imp_rec["id"]
        assert [row["id"] for row in insp.page("records", pid, worktree=str(c_wt2))["items"]] == [imp_rec["id"]]
        assert insp.page("records", pid, worktree=str(c_wt1))["items"] == []

        paged = insp.graph(pid, worktree=str(c_wt2))
        full = insp.graph(pid, worktree=str(c_wt2), _full=True)
        assert paged["counts"] == full["counts"]
        assert f"record:{imp_rec['id']}" in {n["id"] for n in paged["nodes"]}

        full_row = insp.record(pid, imp_rec["id"], worktree=str(c_wt2))["record"]
        # Local file source retains its own root unless the file source itself is imported.
        assert preferred_claim_root(store, pid, full_row) == str(c_wt1)

        note_src = store.snapshot(pid, "note://origin", "Portable note", "manual")
        note_imp_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "portable-origin-note",
                "content": "Portable origin note decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [note_src["id"]],
        )
        with store.transaction() as tx:
            tx.update_where("records", set_fields={"origin": "portable_import"}, where={"id": note_imp_rec["id"]})
        note_full_row = insp.record(pid, note_imp_rec["id"], worktree=str(c_wt2))["record"]
        assert preferred_claim_root(store, pid, note_full_row) == str(c_wt2)
    finally:
        store.close()


def test_snapshot_privacy_path_leaf_keys_allow_macos_tempdir_but_block_real_secrets(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    macos_temp_path = "/private/var/folders/kz/rkfs0ysx0l53tp0_8jr00qrh0000gn/T/proj"
    clean_payload = {
        "sources": [
            {
                "id": "src-cwd",
                "kind": "transcript",
                "uri": "transcript://cwd",
                "content": "clean text",
                "sha256": "0" * 64,
                "metadata": {
                    "cwd": macos_temp_path,
                    "worktree_root": macos_temp_path,
                    "source_path": f"{macos_temp_path}/mod.py",
                    "import_path": f"{macos_temp_path}/snap",
                },
            }
        ],
        "records": [],
        "record_revisions": [],
        "plans": [],
        "plan_revisions": [],
        "nodes": [],
        "edges": [],
        "check_runs": [],
    }
    res = apply_snapshot_privacy(clean_payload, root, profile="full", include_transcripts=True)
    assert res["profile"] == "full"

    token_payload = {
        "sources": [
            {
                "id": "src-secret",
                "kind": "transcript",
                "uri": "transcript://secret",
                "content": "clean text",
                "sha256": "0" * 64,
                "metadata": {
                    "cwd": "/tmp/" + "ghp_" + "A" * 36,
                },
            }
        ],
        "records": [],
        "record_revisions": [],
        "plans": [],
        "plan_revisions": [],
        "nodes": [],
        "edges": [],
        "check_runs": [],
    }
    with pytest.raises(SnapshotPrivacyError, match="github token in metadata.cwd"):
        apply_snapshot_privacy(token_payload, root, profile="full", include_transcripts=True)
