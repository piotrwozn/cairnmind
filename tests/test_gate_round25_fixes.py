"""Release-gate Round 25 regression tests (#760, #761, #762)."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import pytest
from conftest import person_proven
from fastapi.testclient import TestClient

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.retrieval import Retriever
from cairnmind.config import Settings, sqlite_db_path
from cairnmind.memory.brief import build_brief
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.impact import build_impact
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_audit import audit_memory
from cairnmind.memory.memory_paths import normalize_file_uri_path
from cairnmind.memory.memory_published import source_ref
from cairnmind.memory.quote_healing import heal_project_quotes
from cairnmind.memory.scan import scan_diff
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.snapshot_privacy import apply_snapshot_privacy
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ignore_rules import IgnoreMatcher, git_ignore_case
from cairnmind.scip.ingest_walk import _files
from cairnmind.scip.scip_registry import detect_project_languages
from cairnmind.service import create_app
from cairnmind.storage.sqlite_vectors import search_vectors as sqlite_search_vectors
from cairnmind.storage.store_readonly import ReadOnlyStoreError
from cairnmind.storage.store_writer import StoreNotWriter, StoreWriterLost, take_over_at
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector, InspectorNotFound
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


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


def _add_binding(store: Store, project_id: str, origin: Path | str, local: Path | str) -> None:
    with store.transaction() as tx:
        tx.insert_document(
            "memory_bindings",
            {
                "id": str(uuid4()),
                "project_id": project_id,
                "origin_root": str(origin),
                "local_root": str(local),
            },
        )


def _add_import_receipt(store: Store, project_id: str, source_ids: list[str]) -> None:
    with store.transaction() as tx:
        tx.insert_document(
            "memory_imports",
            {
                "id": str(uuid4()),
                "project_id": project_id,
                "source_ids": source_ids,
            },
        )


def _init_sqlite_store(data_dir: Path, db_file: Path | None = None) -> tuple[Store, Settings]:
    settings = Settings(
        data_dir=data_dir,
        storage_backend="sqlite",
        db_path="" if db_file is None else str(db_file),
    )
    settings.save()
    return Store(data_dir, settings=settings), settings


# ---------------------------------------------------------------------------
# #760: Store.held() re-entrancy, direct SQLiteBackend fencing, vec0 safety
# ---------------------------------------------------------------------------


def test_store_held_reentrant_lock_state_and_init_flag(tmp_path: Path) -> None:
    store, _ = _init_sqlite_store(tmp_path / "inst")
    try:
        assert getattr(store._local, "lock_held", False) is False
        assert store._in_init is False

        with store.held():
            assert store._local.lock_held is True
            with store.transaction():
                assert store._local.lock_held is True
                with store.held():
                    assert store._local.lock_held is True
                assert store._local.lock_held is True
            assert store._local.lock_held is True
        assert getattr(store._local, "lock_held", False) is False

        with store.transaction():
            assert store._local.lock_held is True
            with store.held():
                assert store._local.lock_held is True
            assert store._local.lock_held is True
        assert getattr(store._local, "lock_held", False) is False
    finally:
        store.close()


def test_sqlite_direct_crud_proxy_tx_init_schema_readonly_and_vec_fences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store_a, settings_a = _init_sqlite_store(tmp_path / "inst_a")
    db_file = sqlite_db_path(settings_a)
    data_b = tmp_path / "inst_b"
    settings_b = Settings(data_dir=data_b, storage_backend="sqlite", db_path=str(db_file))
    settings_b.save()

    try:
        proj = store_a.add_project("proj_a", repo)

        # Read-only raw_transaction refuses any direct SQLiteBackend write even when writer is active.
        with pytest.raises(ReadOnlyStoreError), store_a.backend.raw_transaction(commit=False):
            store_a.backend.insert_document(
                store_a.backend,
                "projects",
                {"id": "ro-bad", "name": "ro_bad", "root": str(tmp_path / "ro_bad")},
            )
        with pytest.raises(ReadOnlyStoreError), store_a.backend.raw_transaction(commit=False):
            store_a.backend.upsert_document(
                store_a.backend,
                "projects",
                {"id": "ro-up", "name": "ro_up", "root": str(tmp_path / "ro_up")},
            )
        with pytest.raises(ReadOnlyStoreError), store_a.backend.raw_transaction(commit=False):
            store_a.backend.delete_where(store_a.backend, "projects", {"id": proj["id"]})

        # Uncommitted SQLite writes stay atomic when search_vectors falls back inside open raw_transaction.
        orig_vec = store_a.backend._sqlite_vec_available
        store_a.backend.ensure_vector_index(proj["id"], "test", 4, "stub-model")
        monkeypatch.setattr(store_a.backend, "_sqlite_vec_available", False)
        store_a.backend.insert_document(
            store_a.backend,
            "embeddings",
            {
                "id": "emb-vec-1",
                "project_id": proj["id"],
                "source_id": "src-vec-1",
                "chunk_id": "chk-vec-1",
                "namespace": "test",
                "dimension": 4,
                "vector": [1.0, 0.0, 0.0, 0.0],
            },
        )
        monkeypatch.setattr(store_a.backend, "_sqlite_vec_available", orig_vec)

        with pytest.raises(RuntimeError, match="abort outer tx"), store_a.backend.raw_transaction(commit=True) as rtx:
            store_a.backend.insert_document(
                rtx,
                "projects",
                {"id": "uncommitted-proj", "name": "uncommitted", "root": str(tmp_path / "unc")},
            )
            idx_ok, hits, _, _ = sqlite_search_vectors(
                store_a.backend._conn(),
                proj["id"],
                "test",
                [1.0, 0.0, 0.0, 0.0],
                None,
                5,
                sqlite_vec_available=orig_vec,
                read_only=False,
                synced_tables=set(),
                raw_tx_factory=store_a.backend.raw_transaction,
            )
            assert idx_ok is True
            assert any(h["chunk_id"] == "chk-vec-1" for h in hits)
            raise RuntimeError("abort outer tx")
        assert store_a.backend.find_one("projects", {"id": "uncommitted-proj"}) is None

        # Steal writer via installation B; leave store_a._writer_lost uncached (Case B).
        assert take_over_at(data_b, settings=settings_b)["taken_over"] is True
        assert store_a._writer_lost is None

        for op in (
            lambda: store_a.backend.insert_document(
                store_a.backend, "projects", {"id": "d1", "name": "d1", "root": str(tmp_path / "d1")}
            ),
            lambda: store_a.backend.insert_documents(
                store_a.backend, "projects", [{"id": "d2", "name": "d2", "root": str(tmp_path / "d2")}]
            ),
            lambda: store_a.backend.upsert_document(
                store_a.backend, "projects", {"id": "d3", "name": "d3", "root": str(tmp_path / "d3")}
            ),
            lambda: store_a.backend.delete_where(store_a.backend, "projects", {"id": proj["id"]}),
            lambda: store_a.backend.init_schema(),
            lambda: store_a.client.transaction(commit=True).__enter__(),
        ):
            store_a._writer_lost = None
            with pytest.raises(StoreWriterLost):
                op()
            assert store_a._writer_lost is not None

        # Cached _writer_lost must still raise StoreWriterLost in init_schema(), set_read_only() -> ReadOnlyStoreError,
        # and set_writable() -> StoreWriterLost (including inside read-only raw_transaction).
        assert store_a._writer_lost is not None
        with pytest.raises(StoreWriterLost):
            store_a.backend.init_schema()
        store_a.backend.set_read_only()
        with pytest.raises(ReadOnlyStoreError):
            store_a.backend.insert_document(
                store_a.backend, "projects", {"id": "d4", "name": "d4", "root": str(tmp_path / "d4")}
            )
        store_a.backend.set_writable()
        with pytest.raises(StoreWriterLost):
            store_a.backend.insert_document(
                store_a.backend, "projects", {"id": "d5", "name": "d5", "root": str(tmp_path / "d5")}
            )
        with store_a.backend.raw_transaction(commit=False) as raw_tx_ro, pytest.raises(StoreWriterLost):
            raw_tx_ro.insert_document("projects", {"id": "d6", "name": "d6", "root": str(tmp_path / "d6")})

        # ensure_restored_vector_types raises StoreWriterLost even when _sqlite_vec_available is False.
        monkeypatch.setattr(store_a.backend, "_sqlite_vec_available", False)
        with pytest.raises(StoreWriterLost):
            store_a.backend.ensure_restored_vector_types([])
        with pytest.raises(StoreWriterLost):
            store_a.backend.ensure_restored_vector_types([{"type_name": "vector_p_n_4", "dimension": 4}])

        # Non-writer raises StoreNotWriter and read-only backend raises ReadOnlyStoreError in ensure_restored_vector_types.
        store_ro, _ = _init_sqlite_store(tmp_path / "inst_ro", db_file)
        try:
            assert store_ro.not_writer is not None
            with pytest.raises(StoreNotWriter):
                store_ro.backend.ensure_restored_vector_types([])
            monkeypatch.setattr(store_ro, "not_writer", None)
            store_ro.backend._read_only = True
            with pytest.raises(ReadOnlyStoreError):
                store_ro.backend.ensure_restored_vector_types([])
        finally:
            store_ro.close()

        # search_vectors falls back to exact cosine scan cleanly even when store_a has lost writer status.
        idx_ok2, hits_after_loss, _, _ = sqlite_search_vectors(
            store_a.backend._conn(),
            proj["id"],
            "test",
            [1.0, 0.0, 0.0, 0.0],
            None,
            5,
            sqlite_vec_available=True,
            read_only=False,
            synced_tables=set(),
            raw_tx_factory=store_a.backend.raw_transaction,
        )
        assert idx_ok2 is True
        assert any(h["chunk_id"] == "chk-vec-1" for h in hits_after_loss)

        # Separate non-writer instance raises StoreNotWriter on mutating paths (init_schema is a read-only no-op).
        store_c, _ = _init_sqlite_store(tmp_path / "inst_c", db_file)
        try:
            assert store_c.not_writer
            store_c.backend.init_schema()
            with pytest.raises(StoreNotWriter), store_c.backend.raw_transaction(commit=True):
                pass
            with pytest.raises(StoreNotWriter):
                store_c.backend.insert_document(
                    store_c.backend, "projects", {"id": "c1", "name": "c1", "root": str(tmp_path / "c1")}
                )
        finally:
            store_c.close()
    finally:
        store_a.close()


# ---------------------------------------------------------------------------
# #761: Audit across worktrees, privacy without imports, file:// URI, Live UI
# ---------------------------------------------------------------------------


def test_audit_multi_worktree_privacy_uris_and_live_ui_isolation(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"app.py": "BASE = 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-branch", str(wt2))
    (wt1 / ".gitignore").write_text("only_wt2.py\n", encoding="utf-8", newline="\n")
    _git(wt1, "add", ".gitignore")
    _git(wt1, "commit", "-qm", "wt1 ignores only_wt2")
    (wt2 / "only_wt2.py").write_text("WT2_ONLY = 99\n", encoding="utf-8", newline="\n")
    (wt2 / "sub").mkdir(parents=True, exist_ok=True)
    (wt2 / "sub" / "app.py").write_text("SUB = 1\n", encoding="utf-8", newline="\n")
    _git(wt2, "add", "only_wt2.py", "sub/app.py")
    _git(wt2, "commit", "-qm", "wt2 only files")

    store = Store(tmp_path / "db")
    try:
        # Primary project root at wt2 so LiveUiAdapter.snapshot inspects wt2 directly.
        proj = store.add_project("multiwt", wt2)
        pid = proj["id"]
        store.add_project_root(pid, wt1)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)

        src_wt2 = store.snapshot(
            pid,
            str(c_wt2 / "only_wt2.py"),
            "WT2_ONLY = 99\n",
            "code",
            {
                "root": str(c_wt2),
                "path": str(c_wt2 / "only_wt2.py"),
                "relative_path": "only_wt2.py",
            },
        )
        store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt2-only",
                "content": "Only in wt2",
                "metadata": {"worktree": str(c_wt2), "evidence": "WT2_ONLY = 99"},
            },
            [src_wt2["id"]],
        )

        # Bind a foreign machine root to wt2 without any memory_imports receipt yet.
        foreign_win = PureWindowsPath("C:/Users/alice/secret_repo")
        _add_binding(store, pid, str(foreign_win), str(c_wt2))

        # Export from wt1 (where .gitignore ignores only_wt2.py): audit evaluates only_wt2.py against wt2 (clean),
        # then catches .cairnmindignore placed in wt2 via ignored_path.
        snap = MemoryManager(store).snapshot(pid, wt1, profile="team")
        assert snap["status"] == "created"
        report = audit_memory(wt1 / ".memory" / "cairnmind")
        assert report["findings"] == []

        (wt2 / ".cairnmindignore").write_text("only_wt2.py\n", encoding="utf-8", newline="\n")
        try:
            report_ignored = audit_memory(wt1 / ".memory" / "cairnmind")
        finally:
            (wt2 / ".cairnmindignore").unlink(missing_ok=True)
        assert any(
            f.get("code") == "ignored_path" and f.get("path") == "only_wt2.py"
            for f in report_ignored["findings"]
        )

        # Privacy resolves referenced foreign-bound extra_root_aliases and file:///C:/... URIs even when
        # imported_ids is empty (converted to git_ref with clean relative file_path).
        payload = {
            "sources": [
                {
                    "id": "src-win-uri",
                    "kind": "code",
                    "uri": "file:///C:/Users/alice/secret_repo/sub/app.py",
                    "content": "SUB = 1\n",
                    "metadata": {
                        "root": "C:\\Users\\alice\\secret_repo",
                        "path": "C:\\Users\\alice\\secret_repo\\sub\\app.py",
                    },
                }
            ],
            "records": [
                {
                    "id": "rec-win-1",
                    "kind": "fact",
                    "source_ids": ["src-win-uri"],
                    "content": "Win ref",
                    "metadata": {},
                }
            ],
            "plans": [],
            "checkpoints": [],
            "worktree_states": [],
            "nodes": [],
            "edges": [],
        }
        privacy = apply_snapshot_privacy(
            payload,
            c_wt1,
            profile="team",
            redact=True,
            extra_roots=[str(c_wt2)],
            extra_root_aliases={c_wt2: [str(foreign_win)]},
            imported_ids=set(),
        )
        assert privacy["profile"] == "team"
        assert privacy["git_refs"] == 1
        assert len(payload["sources"]) == 1
        assert payload["sources"][0]["evidence_type"] == "git_ref"
        assert payload["sources"][0]["file_path"] == "sub/app.py"
        assert normalize_file_uri_path("file:///C:/Users/alice/secret_repo/app.py") == "C:/Users/alice/secret_repo/app.py"

        # source_ref resolves file:///C:/... URI for imported source via bindings.
        imp_src = {
            "id": "src-imp-uri",
            "kind": "code",
            "uri": "file:///C:/Users/alice/secret_repo/only_wt2.py",
            "sha256": "0" * 64,
            "created_at": "2026-12-01T00:00:00Z",
            "metadata": {},
        }
        ref, _ = source_ref(
            imp_src,
            c_wt2,
            bindings=[(foreign_win, c_wt2)],
            imported_ids={"src-imp-uri"},
        )
        assert ref["path"] == "only_wt2.py"

        # LiveUiAdapter two-tier binding: local wt1 task never links wt2 claim nor wt1 check_run leak,
        # whereas genuinely imported wt1-bound task still links via bindings.
        _add_binding(store, pid, str(c_wt1), str(c_wt2))
        imp_wt1_src = store.snapshot(
            pid,
            (c_wt1 / "only_wt2.py").as_uri() + "#imp",
            "WT2_ONLY = 99\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "only_wt2.py"), "relative_path": "only_wt2.py"},
        )
        _add_import_receipt(store, pid, [imp_wt1_src["id"]])
        with store.transaction() as tx:
            tx.insert_document(
                "records",
                {
                    "id": "task-wt1-local",
                    "project_id": pid,
                    "kind": "task",
                    "status": "confirmed",
                    "version": 1,
                    "content": "Run wt1 local task",
                    "source_ids": [],
                    "metadata": {
                        "root": str(c_wt1),
                        "worktree": str(c_wt1),
                        "scope": ["only_wt2.py"],
                        "state": "todo",
                    },
                },
            )
            tx.insert_document(
                "records",
                {
                    "id": "task-wt1-imported",
                    "project_id": pid,
                    "kind": "task",
                    "status": "confirmed",
                    "version": 1,
                    "content": "Run wt1 imported task",
                    "source_ids": [imp_wt1_src["id"]],
                    "metadata": {
                        "root": str(c_wt1),
                        "worktree": str(c_wt1),
                        "scope": ["only_wt2.py"],
                        "state": "todo",
                    },
                },
            )
            tx.insert_document(
                "check_runs",
                {
                    "id": "chk-wt1-local",
                    "project_id": pid,
                    "task_id": "task-wt1-local",
                    "profile_id": "prof-1",
                    "worktree": str(c_wt1),
                    "outcome": "pass",
                    "passed": True,
                    "returncode": 0,
                    "started_at": "2026-12-01T00:00:00Z",
                    "ended_at": "2026-12-01T00:01:00Z",
                    "source_ids": [],
                },
            )

        settings_ui = Settings(data_dir=tmp_path / "ui_data", storage_backend=store.settings.storage_backend)
        adapter = LiveUiAdapter(store=store, settings=settings_ui, bus=UiEventBus())
        snap_wt2 = adapter.snapshot(pid)
        tasks_by_id = {t["id"]: t for t in snap_wt2["tasks"]}
        assert tasks_by_id["task-wt1-local"]["claim_ids"] == []
        assert len(tasks_by_id["task-wt1-imported"]["claim_ids"]) == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #762: Two-tier worktree binding isolation & Git core.ignorecase pruning
# ---------------------------------------------------------------------------


def test_cross_worktree_binding_isolated_for_local_rows_but_allows_imports(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"shared.py": "def calc():\n    return 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-iso", str(wt2))

    # Create a second commit on BOTH wt1 and wt2 modifying shared.py for scan/impact diffs.
    (wt1 / "shared.py").write_text("def calc():\n    return 2\n", encoding="utf-8", newline="\n")
    _git(wt1, "add", "shared.py")
    _git(wt1, "commit", "-qm", "wt1 update")

    (wt2 / "shared.py").write_text("def calc():\n    return 3\n", encoding="utf-8", newline="\n")
    _git(wt2, "add", "shared.py")
    _git(wt2, "commit", "-qm", "wt2 update")

    data_dir = tmp_path / "db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="tok-r25-iso")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("iso", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)
        _add_binding(store, pid, c_wt1, c_wt2)

        # Local source & records scoped strictly to wt1 (NO memory_imports receipt).
        local_src = store.snapshot(
            pid,
            str(c_wt1 / "shared.py"),
            "def calc():\n    return 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "shared.py"), "relative_path": "shared.py"},
        )
        local_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-local-dec",
                "content": "Local wt1 calc decision",
                "metadata": {
                    "worktree": str(c_wt1),
                    "symbol": "calc",
                    "evidence": "def calc():\n    return 1",
                },
            },
            [local_src["id"]],
        )
        local_task = store.remember(
            pid,
            {
                "kind": "task",
                "key": "wt1-local-task",
                "content": "Local wt1 task",
                "metadata": {"worktree": str(c_wt1), "state": "todo"},
            },
            [local_src["id"]],
        )

        # Imported source & records (path happens to match c_wt1, backed by memory_imports receipt).
        imp_src = store.snapshot(
            pid,
            (c_wt1 / "shared.py").as_uri() + "#imp",
            "def calc():\n    return 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "shared.py"), "relative_path": "shared.py"},
        )
        _add_import_receipt(store, pid, [imp_src["id"]])
        imp_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-imported-dec",
                "content": "Imported calc decision",
                "metadata": {
                    "worktree": str(c_wt1),
                    "symbol": "calc",
                    "evidence": "def calc():\n    return 1",
                },
            },
            [imp_src["id"]],
        )
        imp_task = store.remember(
            pid,
            {
                "kind": "task",
                "key": "wt1-imported-task",
                "content": "Imported task",
                "metadata": {"worktree": str(c_wt1), "state": "todo"},
            },
            [imp_src["id"]],
        )
        with person_proven():
            insp = Inspector(store)
            for r in (local_rec, local_task, imp_rec, imp_task):
                insp.review(pid, r["id"], "confirm", r["version"])

        # 1. Retriever isolation in wt2.
        ret = Retriever(store, store.settings)
        wt2_rec_ids = {r["id"] for r in ret.records(pid, worktree=c_wt2)}
        assert local_rec["id"] not in wt2_rec_ids
        assert local_task["id"] not in wt2_rec_ids
        assert imp_rec["id"] in wt2_rec_ids
        assert imp_task["id"] in wt2_rec_ids
        ctx = ret.context(pid, worktree=c_wt2)
        ctx_ids = {r["id"] for r in ctx["records"]}
        assert local_rec["id"] not in ctx_ids
        assert imp_rec["id"] in ctx_ids

        # 2. brief isolation in wt2 (proposed findings / checkpoint / plans reflected via _scoped_records).
        store.remember(
            pid,
            {
                "kind": "fact",
                "key": "wt1-local-finding",
                "content": "Local wt1 finding title\nbody",
                "metadata": {"worktree": str(c_wt1)},
            },
            [local_src["id"]],
        )
        store.remember(
            pid,
            {
                "kind": "fact",
                "key": "wt1-imported-finding",
                "content": "Imported wt1 finding title\nbody",
                "metadata": {"worktree": str(c_wt1)},
            },
            [imp_src["id"]],
        )
        brief_wt2 = build_brief(store, pid, worktree=c_wt2)
        brief_text = brief_wt2["text"]
        assert "Local wt1 finding title" not in brief_text
        assert "Imported wt1 finding title" in brief_text

        # 3. SessionManager _state isolation in wt2.
        sm = SessionManager(store, store.settings)
        prep = sm.prepare(pid, "codex", worktree=str(c_wt2), timeout=0)
        sess = sm._session(prep["session_id"])
        state = sm._state(sess)
        state_rec_ids = {r["id"] for r in state["records"]}
        assert local_rec["id"] not in state_rec_ids
        assert imp_rec["id"] in state_rec_ids

        # 4. Inspector page/graph/record/source/revisions/nodes/checks isolation in wt2.
        qref_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-healed-qref-dec",
                "content": "Healed imported quote_ref decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [local_src["id"]],
        )
        with store.transaction() as tx:
            tx.update_where(
                "records",
                set_fields={"metadata.quote_ref": {"source_id": local_src["id"], "original_source_id": imp_src["id"]}},
                where={"id": qref_rec["id"]},
            )
            tx.update_where(
                "record_revisions",
                set_fields={"snapshot.metadata.quote_ref": {"source_id": local_src["id"], "original_source_id": imp_src["id"]}},
                where={"record_id": qref_rec["id"]},
            )
        mixed_rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt1-mixed-sources-dec",
                "content": "Mixed local+imported sources decision",
                "metadata": {"worktree": str(c_wt1)},
            },
            [local_src["id"], imp_src["id"]],
        )
        with person_proven():
            insp = Inspector(store)
            for r in (qref_rec, mixed_rec):
                insp.review(pid, r["id"], "confirm", r["version"])

        with store.transaction() as tx:
            tx.insert_document(
                "nodes",
                {
                    "id": "node-wt1-local",
                    "project_id": pid,
                    "kind": "concept",
                    "label": "Local Wt1 Concept",
                    "source_id": local_src["id"],
                    "is_current": True,
                    "metadata": {"worktree": str(c_wt1)},
                },
            )
            tx.insert_document(
                "nodes",
                {
                    "id": "node-wt1-imp",
                    "project_id": pid,
                    "kind": "concept",
                    "label": "Imported Concept",
                    "source_id": imp_src["id"],
                    "is_current": True,
                    "metadata": {"worktree": str(c_wt1)},
                },
            )
            tx.insert_document(
                "check_runs",
                {
                    "id": "chk-local",
                    "project_id": pid,
                    "task_id": local_task["id"],
                    "profile_id": "prof-1",
                    "worktree": str(c_wt1),
                    "outcome": "pass",
                    "passed": True,
                    "returncode": 0,
                    "started_at": "2026-12-01T00:00:00Z",
                    "ended_at": "2026-12-01T00:01:00Z",
                    "source_ids": {"stdout": local_src["id"]},
                },
            )
            tx.insert_document(
                "check_runs",
                {
                    "id": "chk-imp",
                    "project_id": pid,
                    "task_id": imp_task["id"],
                    "profile_id": "prof-1",
                    "worktree": str(c_wt1),
                    "outcome": "pass",
                    "passed": True,
                    "returncode": 0,
                    "started_at": "2026-12-01T00:00:00Z",
                    "ended_at": "2026-12-01T00:01:00Z",
                    "origin": "portable_import",
                    "source_ids": {"stdout": imp_src["id"]},
                },
            )
        insp = Inspector(store)
        page_ids = {item["id"] for item in insp.page("records", pid, worktree=str(c_wt2))["items"]}
        assert local_rec["id"] not in page_ids
        assert imp_rec["id"] in page_ids
        assert qref_rec["id"] in page_ids
        assert mixed_rec["id"] in page_ids
        chk_ids = {item["id"] for item in insp.page("checks", pid, worktree=str(c_wt2))["items"]}
        assert "chk-local" not in chk_ids
        assert "chk-imp" in chk_ids
        with pytest.raises(InspectorNotFound):
            insp.entity("check_runs", pid, "chk-local", worktree=str(c_wt2))
        assert insp.entity("check_runs", pid, "chk-imp", worktree=str(c_wt2))["item"]["id"] == "chk-imp"

        graph_wt2 = insp.graph(pid, worktree=str(c_wt2))
        graph_node_ids = {n["id"] for n in graph_wt2["nodes"]}
        assert f"record:{local_rec['id']}" not in graph_node_ids
        assert f"record:{imp_rec['id']}" in graph_node_ids
        assert f"record:{qref_rec['id']}" in graph_node_ids
        assert f"record:{mixed_rec['id']}" in graph_node_ids
        assert "node-wt1-local" not in graph_node_ids
        assert "node-wt1-imp" in graph_node_ids
        raw_graph = insp._graph_rows(insp._scope(pid, str(c_wt2)))
        assert any(r["id"] == mixed_rec["id"] for r in raw_graph["records"])
        assert not any(n["id"] == f"record:{mixed_rec['id']}" for n in raw_graph["nodes"])
        assert not any(
            n["id"].startswith("revision:record:") and n.get("owner_id") == local_rec["id"]
            for n in graph_wt2["nodes"]
        )
        assert any(
            n["id"].startswith("revision:record:") and n.get("owner_id") == imp_rec["id"]
            for n in graph_wt2["nodes"]
        )
        assert any(
            n["id"].startswith("revision:record:") and n.get("owner_id") == qref_rec["id"]
            for n in graph_wt2["nodes"]
        )
        with pytest.raises(Exception):
            insp.record(pid, local_rec["id"], worktree=str(c_wt2))
        assert insp.record(pid, imp_rec["id"], worktree=str(c_wt2))["record"]["id"] == imp_rec["id"]
        with pytest.raises(Exception):
            insp.source(pid, local_src["id"], worktree=str(c_wt2))
        assert insp.source(pid, imp_src["id"], worktree=str(c_wt2))["source"]["id"] == imp_src["id"]

        # 5. scan_diff, build_impact, and heal_project_quotes isolation in wt2.
        sc = scan_diff(store, pid, "HEAD~1", worktree=c_wt2)
        sc_ids = {r["id"] for r in sc["records"]}
        assert local_rec["id"] not in sc_ids
        assert imp_rec["id"] in sc_ids

        imp_rep = build_impact(store, pid, "HEAD~1", worktree=c_wt2)
        imp_rec_ids = {r["id"] for r in imp_rep["records"]}
        assert local_rec["id"] not in imp_rec_ids
        assert imp_rec["id"] in imp_rec_ids

        heal = heal_project_quotes(store, pid, worktree=c_wt2, dry_run=True)
        assert str(local_rec["id"]) not in json.dumps(heal)

        # 6. evidence_states works cleanly without cross-worktree corruption on local wt1 records.
        ev = evidence_states(store, pid, [local_rec, imp_rec])
        assert local_rec["id"] in ev and imp_rec["id"] in ev

        # 7. KnowledgeAgent _check_status and record_history enforce two-tier binding isolation.
        agent = KnowledgeAgent(store, store.settings)
        with pytest.raises(ValueError, match="does not exist"):
            agent._check_status(pid, local_task["id"], {}, worktree=c_wt2)
        ok_status = agent._check_status(pid, imp_task["id"], {}, worktree=c_wt2)
        assert ok_status["task_id"] == imp_task["id"]
        with pytest.raises(ValueError, match="does not exist"):
            asyncio.run(agent._tool("record_history", {"record_id": local_rec["id"]}, pid, {}, worktree=c_wt2))
        ok_hist = asyncio.run(agent._tool("record_history", {"record_id": imp_rec["id"]}, pid, {}, worktree=c_wt2))
        assert ok_hist["total"] >= 1

        # 8. Service /checks HTTP route refuses local_wt1_task under wt2 worktree.
        app = create_app(settings, start_worker=False, background_inference=False, store=store)
        with TestClient(app) as client:
            hdrs = {"Authorization": f"Bearer {settings.token}"}
            res_local = client.get(
                "/checks",
                params={"project": pid, "task_id": local_task["id"], "worktree": str(c_wt2)},
                headers=hdrs,
            )
            assert res_local.status_code in (400, 404)
            res_imp = client.get(
                "/checks",
                params={"project": pid, "task_id": imp_task["id"], "worktree": str(c_wt2)},
                headers=hdrs,
            )
            assert res_imp.status_code == 200
    finally:
        store.close()


def test_git_core_ignorecase_false_or_unset_does_not_prune_lowercase_dir(tmp_path: Path) -> None:
    repo = tmp_path / "case_repo"
    _init_git_repo(
        repo,
        {
            ".gitignore": "BUILD_OUT/\n",
            "build_out/main.go": "package main\nfunc main() {}\n",
            "keep.go": "package main\n",
        },
    )
    _git(repo, "config", "core.ignorecase", "false")

    assert git_ignore_case(repo, default=True) is False
    assert IgnoreMatcher(repo).is_ignored("build_out/main.go") is False

    walked = {p.relative_to(repo).as_posix() for p in _files(repo, ())}
    assert "build_out/main.go" in walked
    assert "keep.go" in walked

    langs = {row["language"] for row in detect_project_languages(repo)}
    assert "go" in langs

    # Unsetting core.ignorecase means Git treats patterns case-sensitively (False), even on case-insensitive FS.
    subprocess.run(["git", "-C", str(repo), "config", "--unset", "core.ignorecase"], check=False)
    assert git_ignore_case(repo, default=True) is False
