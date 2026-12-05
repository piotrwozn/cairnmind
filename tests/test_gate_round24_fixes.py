"""Release-gate Round 24 regression tests (#757, #758, #759)."""
from __future__ import annotations

import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import person_proven
from fastapi import HTTPException

from cairnmind.config import Settings, sqlite_db_path
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_published import Held, Publisher, source_ref
from cairnmind.memory.snapshot_privacy import SnapshotPrivacyError, _source_rel_path
from cairnmind.scip.ignore_rules import IgnoreMatcher, load_spec_file, match_specs
from cairnmind.scip.ingest import index_project
from cairnmind.scip.ingest_walk import _files
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.arcade_measure import RESTORE_COMMIT_TIMEOUT, _ArcadeMeasureMixin
from cairnmind.storage.sql import utc_now
from cairnmind.storage.storage_query import db_find, db_find_one
from cairnmind.storage.store_readonly import ReadOnlyStoreError
from cairnmind.storage.store_writer import StoreNotWriter, StoreWriterLost, take_over, take_over_at
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.graph import _build_graph_from_entities
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.live_cockpit_plans import (
    CloneVersionRequest,
    CreateFactRequest,
    _inspect_claim_target_with_root,
    preferred_claim_root,
)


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
# #757: Writer fencing across raw transactions and migration/meta batch helpers
# ---------------------------------------------------------------------------


def test_sqlite_writer_fence_enforced_across_raw_tx_migration_meta_vectors_and_proxy(
    tmp_path: Path,
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    data_a = tmp_path / "inst_a"
    settings_a = Settings(data_dir=data_a, storage_backend="sqlite")
    settings_a.save()
    store_a = Store(data_a, settings=settings_a)
    db_file = sqlite_db_path(settings_a)

    data_b = tmp_path / "inst_b"
    settings_b = Settings(data_dir=data_b, storage_backend="sqlite", db_path=str(db_file))
    settings_b.save()

    try:
        store_a.add_project("proj_a", repo_a)

        # Installation B steals writer role cleanly while store_a has NOT cached _writer_lost yet (Case B).
        takeover = take_over_at(data_b, settings=settings_b)
        assert takeover["taken_over"] is True
        assert store_a._writer_lost is None

        # Case B: import_migration_batch, upsert_meta_row, and _SQLiteClientProxy must detect takeover and refuse.
        with pytest.raises(StoreWriterLost):
            store_a.backend.import_migration_batch(
                "projects",
                [{"id": "rogue-b", "name": "rogue_b", "root": str(tmp_path / "rb")}],
            )
        assert store_a._writer_lost is not None

        store_a._writer_lost = None
        with pytest.raises(StoreWriterLost):
            store_a.backend.import_migration_batch(
                "journal_state",
                [{"id": "current", "epoch": 99, "seq": 1, "first_seq": 1, "writer": "rogue-inst"}],
            )
        assert store_a._writer_lost is not None

        store_a._writer_lost = None
        with pytest.raises(StoreWriterLost):
            store_a.backend.upsert_meta_row({"name": "rogue_meta_b", "value": "bad"})
        assert store_a._writer_lost is not None

        store_a._writer_lost = None
        with pytest.raises(StoreWriterLost):
            store_a.client.insert_document(
                "projects",
                {"id": "rogue-proxy-b", "name": "rp_b", "root": str(tmp_path / "rpb")},
            )
        assert store_a._writer_lost is not None

        # Case A: _writer_lost cached -> raw_transaction(commit=True), empty batch, meta, proxy, vec all raise.
        with pytest.raises(StoreWriterLost), store_a.backend.raw_transaction():
            pass
        with pytest.raises(StoreWriterLost):
            store_a.backend.import_migration_batch("projects", [])
        with pytest.raises(StoreWriterLost):
            store_a.backend.upsert_meta_row({"name": "rogue_meta_a", "value": "bad"})
        with pytest.raises(StoreWriterLost):
            store_a.client.insert_documents(
                "projects",
                [{"id": "rogue-proxy-a", "name": "rp_a", "root": str(tmp_path / "rpa")}],
            )
        with pytest.raises(StoreWriterLost):
            store_a.client.upsert_document(
                "projects",
                {"id": "rogue-proxy-u", "name": "rp_u", "root": str(tmp_path / "rpu")},
            )
        with pytest.raises(StoreWriterLost):
            store_a.client.delete_where("projects", {"name": "proj_a"})
        with pytest.raises(StoreWriterLost):
            store_a.backend.ensure_restored_vector_types([{"type_name": "vector_p_n_4", "dimension": 4}])

        # Reader (not_writer) must raise StoreNotWriter, not sqlite3.OperationalError.
        data_c = tmp_path / "inst_c"
        settings_c = Settings(data_dir=data_c, storage_backend="sqlite", db_path=str(db_file))
        settings_c.save()
        store_c = Store(data_c, settings=settings_c)
        try:
            assert store_c.not_writer
            with pytest.raises(StoreNotWriter), store_c.backend.raw_transaction():
                pass
            with pytest.raises(StoreNotWriter):
                store_c.backend.import_migration_batch(
                    "projects",
                    [{"id": "rogue-c", "name": "rogue_c", "root": str(tmp_path / "rc")}],
                )
            with pytest.raises(StoreNotWriter):
                store_c.backend.upsert_meta_row({"name": "rogue_meta_c", "value": "bad"})
        finally:
            store_c.close()

        # open_readonly must raise ReadOnlyStoreError, not sqlite3.OperationalError.
        ro_store = Store.open_readonly(settings_b)
        try:
            with pytest.raises(ReadOnlyStoreError), ro_store.backend.raw_transaction():
                pass
            with pytest.raises(ReadOnlyStoreError):
                ro_store.backend.import_migration_batch(
                    "projects",
                    [{"id": "rogue-ro", "name": "rogue_ro", "root": str(tmp_path / "rro")}],
                )
            with pytest.raises(ReadOnlyStoreError):
                ro_store.backend.upsert_meta_row({"name": "rogue_meta_ro", "value": "bad"})
        finally:
            ro_store.close()

        # Reclaiming leadership restores normal writes and proves zero rogue rows persisted.
        take_over(store_a)
        assert [r["name"] for r in db_find(store_a.backend, "projects")] == ["proj_a"]
        meta_rows = {r["name"]: r for r in db_find(store_a.backend, "devbrain_meta")}
        assert "rogue_meta_a" not in meta_rows
        assert "rogue_meta_b" not in meta_rows
        assert meta_rows["writer"]["installation_id"] == store_a.installation.id
    finally:
        store_a.close()


def test_arcade_measure_writer_fence_enforces_writer_loss_readonly_and_concurrent_mod() -> None:
    calls: list[str] = []

    class _Tx:
        def __init__(self, *, writer_id: str, raise_503: bool = False) -> None:
            self.writer_id = writer_id
            self.raise_503 = raise_503

        def query(self, sql: str, params: dict | None = None) -> list[dict]:
            if "FROM journal_state" in sql:
                return [{"writer": self.writer_id}]
            if "FROM devbrain_meta" in sql:
                return [{"value": {"installation_id": self.writer_id, "label": "other"}}]
            return []

        def command(self, sql: str, params: dict | None = None) -> list[dict]:
            calls.append(sql)
            if self.raise_503:
                raise ArcadeError("ConcurrentModification", status_code=503, exception_name="ConcurrentModification")
            return []

    class _Client:
        def __init__(self, *, writer_id: str, raise_503: bool = False) -> None:
            self.writer_id = writer_id
            self.raise_503 = raise_503

        def query(self, sql: str, params: dict | None = None) -> list[dict]:
            return _Tx(writer_id=self.writer_id, raise_503=self.raise_503).query(sql, params)

        @contextmanager
        def transaction(self, *, commit: bool = True, commit_timeout: float = 30.0):
            yield _Tx(writer_id=self.writer_id, raise_503=self.raise_503)

    class _Mixin(_ArcadeMeasureMixin):
        def __init__(self, store: SimpleNamespace, client: _Client, types: set[str]) -> None:
            self._fake_store = store
            self._fake_client = client
            self._types = types

        @property
        def _store(self):
            return self._fake_store

        @property
        def _client(self):
            return self._fake_client

        def list_collections(self, reader=None) -> set[str]:
            return set(self._types)

    # 1. Case A: cached _writer_lost blocks import_migration_batch (even empty) and upsert_meta_row.
    client_other = _Client(writer_id="inst-other")
    store_lost = SimpleNamespace(
        installation=SimpleNamespace(id="inst-a"),
        client=client_other,
        _writer_lost="writer lost elsewhere",
        not_writer=None,
        read_only=False,
    )
    mixin_lost = _Mixin(store_lost, client_other, {"devbrain_meta", "journal_state", "projects"})
    with pytest.raises(StoreWriterLost):
        mixin_lost.import_migration_batch("projects", [])
    with pytest.raises(StoreWriterLost):
        mixin_lost.import_migration_batch("projects", [{"id": "p1"}])
    with pytest.raises(StoreWriterLost):
        mixin_lost.upsert_meta_row({"name": "k", "value": "v"})
    assert calls == []

    # 2. Case B: _writer_lost not yet cached, hold_wipe_writer checks require_writer / verify_wipe_writer_in_tx.
    store_uncached = SimpleNamespace(
        installation=SimpleNamespace(id="inst-a"),
        client=_Client(writer_id="inst-other"),
        _writer_lost=None,
        not_writer=None,
        read_only=False,
    )
    mixin_uncached = _Mixin(store_uncached, store_uncached.client, {"devbrain_meta", "journal_state", "projects"})
    with pytest.raises(StoreWriterLost):
        mixin_uncached.import_migration_batch("projects", [{"id": "p1"}])
    store_uncached._writer_lost = None
    with pytest.raises(StoreWriterLost):
        mixin_uncached.upsert_meta_row({"name": "k", "value": "v"})
    assert calls == []

    # 3. 503 ConcurrentModification inside transaction maps to StoreWriterLost via require_writer.
    class _Tx503Client(_Client):
        def query(self, sql: str, params: dict | None = None) -> list[dict]:
            if "FROM journal_state" in sql:
                return [{"writer": "inst-other"}]
            if "FROM devbrain_meta" in sql:
                return [{"value": {"installation_id": "inst-other", "label": "winner"}}]
            return []

    tx_only_503 = _Tx503Client(writer_id="inst-a", raise_503=True)
    store_503 = SimpleNamespace(
        installation=SimpleNamespace(id="inst-a"),
        client=tx_only_503,
        _writer_lost=None,
        not_writer=None,
        read_only=False,
    )
    # Force require_writer at entry to think inst-a is still writer once, then return inst-other after 503.
    checks = {"n": 0}

    @contextmanager
    def _race_tx(*, commit: bool = True, commit_timeout: float = 30.0):
        checks["n"] += 1
        yield _Tx(writer_id="inst-a", raise_503=(checks["n"] >= 2))

    tx_only_503.transaction = _race_tx  # type: ignore[method-assign]
    mixin_503 = _Mixin(store_503, tx_only_503, {"devbrain_meta", "journal_state", "projects"})
    with pytest.raises(StoreWriterLost):
        mixin_503.upsert_meta_row({"name": "k", "value": "v"})

    # 4. Read-only store raises ReadOnlyStoreError.
    store_ro = SimpleNamespace(
        installation=None,
        client=None,
        _writer_lost=None,
        not_writer=None,
        read_only=True,
    )
    mixin_ro = _Mixin(store_ro, _Client(writer_id="inst-a"), set())
    with pytest.raises(ReadOnlyStoreError):
        mixin_ro.import_migration_batch("projects", [{"id": "p1"}])
    with pytest.raises(ReadOnlyStoreError):
        mixin_ro.upsert_meta_row({"name": "k", "value": "v"})
    assert RESTORE_COMMIT_TIMEOUT > 0


# ---------------------------------------------------------------------------
# #758: Multi-worktree UI, graph, bindings, snapshot privacy & publication
# ---------------------------------------------------------------------------


def test_ui_primary_root_fact_deletion_missing_draft_clone_bindings_and_worktree_graph(
    tmp_path: Path,
) -> None:
    wt_primary = tmp_path / "primary"
    wt_secondary = tmp_path / "secondary"
    _init_git_repo(wt_primary, {"shared.py": "MODE = 'primary'\n", "keep.py": "KEEP = 1\n"})
    _init_git_repo(wt_secondary, {"shared.py": "MODE = 'secondary'\n", "keep.py": "KEEP = 2\n"})

    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("wt-iso", wt_primary)
        pid = proj["id"]
        store.add_project_root(pid, wt_secondary)
        index_project(store, pid)

        adapter = LiveUiAdapter(store, settings, UiEventBus(), default_project=pid)

        # 1. create_fact on primary root records metadata["root"] == str(wt_primary); deleting from primary
        # must mark FILE_MISSING and 404 on file_context(..., claim_id=...), never falling back to wt_secondary.
        c_prim = adapter.create_fact(
            CreateFactRequest(
                kind="decision",
                key="prim-shared",
                title="Primary shared",
                content="MODE is primary",
                source_path="shared.py",
                line_start=1,
                line_end=1,
                verbatim_quote="MODE = 'primary'",
            ),
            project_arg=pid,
        )["claim"]
        rec_prim = db_find_one(store, "records", {"id": c_prim["id"], "project_id": pid})
        assert rec_prim is not None
        assert rec_prim["metadata"].get("root") == str(wt_primary.resolve())

        src_sec_shared = db_find_one(
            store,
            "sources",
            {"project_id": pid, "is_current": True, "uri": str(wt_secondary.resolve() / "shared.py")},
        )
        assert src_sec_shared is not None
        c_sec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "sec-shared",
                "content": "MODE is secondary",
                "metadata": {
                    "source_path": "shared.py",
                    "evidence": "MODE = 'secondary'",
                    "root": str(wt_secondary.resolve()),
                },
            },
            [src_sec_shared["id"]],
        )

        # Create tasks scoped to primary vs secondary worktrees.
        plan_src = store.snapshot(pid, "plan://wt-test", "Plan note", "plan")
        task_prim = store.remember(
            pid,
            {
                "kind": "task",
                "key": "task-prim",
                "content": "Primary task",
                "metadata": {"scope": ["shared.py"], "root": str(wt_primary.resolve()), "step_key": "t-p"},
            },
            [plan_src["id"]],
        )
        task_sec = store.remember(
            pid,
            {
                "kind": "task",
                "key": "task-sec",
                "content": "Secondary task",
                "metadata": {"scope": ["shared.py"], "root": str(wt_secondary.resolve()), "step_key": "t-s"},
            },
            [plan_src["id"]],
        )

        # Delete wt_primary/shared.py and re-check snapshot, file_context, task linking, and graph nodes.
        (wt_primary / "shared.py").unlink()
        snap = adapter.snapshot(pid)
        claims_by_id = {c["id"]: c for c in snap["claims"]}
        assert claims_by_id[c_prim["id"]]["provenance_status"] == "STALE"
        assert claims_by_id[c_prim["id"]]["drift_kind"] == "FILE_MISSING"
        assert claims_by_id[c_sec["id"]]["provenance_status"] == "VERIFIED"

        with pytest.raises(HTTPException) as exc_404:
            adapter.file_context("shared.py", 1, 5, pid, claim_id=c_prim["id"])
        assert exc_404.value.status_code == 404

        tasks_by_id = {t["id"]: t for t in snap["tasks"]}
        assert tasks_by_id[task_prim["id"]]["claim_ids"] == [c_prim["id"]]
        assert tasks_by_id[task_prim["id"]]["evidence_status"] == "STALE"
        assert tasks_by_id[task_sec["id"]]["claim_ids"] == [c_sec["id"]]
        assert tasks_by_id[task_sec["id"]]["evidence_status"] == "VERIFIED"

        file_nodes = {n["id"]: n for n in snap["graph"]["nodes"] if n["category"] == "source_file"}
        assert "file:shared.py" in file_nodes
        assert file_nodes["file:shared.py"]["status"] == "STALE"
        assert f"file:{wt_secondary.resolve()}:shared.py" in file_nodes
        sec_node = file_nodes[f"file:{wt_secondary.resolve()}:shared.py"]
        assert sec_node["status"] == "VERIFIED"
        assert sec_node["ref_id"] == "shared.py"

        # 2. Unanchored missing-everywhere file picks first_missing (primary), omits root, & clone keeps it unanchored.
        st, rel, _, mroot = _inspect_claim_target_with_root(
            [(wt_primary.resolve(), None), (wt_secondary.resolve(), None)],
            "never_existed.py",
        )
        assert st == "not_found" and rel == "never_existed.py" and mroot == wt_primary.resolve()

        c_unanchored = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="unanchored-missing",
                title="Missing everywhere",
                content="References future file",
                source_path="never_existed.py",
                line_start=1,
                line_end=1,
                verbatim_quote="x",
            ),
            project_arg=pid,
        )["claim"]
        vers_un = adapter.get_versions("claim", c_unanchored["id"], project_arg=pid)
        assert "source_root" not in vers_un["versions"][0]["snapshot"]
        cloned_un = adapter.clone_version_as_draft(
            "claim",
            c_unanchored["id"],
            CloneVersionRequest(source_version=1),
            project_arg=pid,
        )["draft_claim"]
        cloned_row = db_find_one(store, "records", {"id": cloned_un["id"], "project_id": pid})
        assert cloned_row is not None
        assert "root" not in cloned_row["metadata"]

        # 3. memory_bindings pointing wt_secondary -> wt_primary must NOT redirect local non-imported claims.
        src_sec_keep = db_find_one(
            store,
            "sources",
            {"project_id": pid, "is_current": True, "uri": str(wt_secondary.resolve() / "keep.py")},
        )
        assert src_sec_keep is not None
        c_local_sec = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "local-sec-keep",
                "content": "KEEP is 2 locally in secondary",
                "metadata": {"source_path": "keep.py", "evidence": "KEEP = 2"},
            },
            [src_sec_keep["id"]],
        )
        with store.transaction() as tx:
            tx.insert_document(
                "memory_bindings",
                {
                    "id": "bind-sec-to-prim",
                    "project_id": pid,
                    "origin_root": str(wt_secondary.resolve()),
                    "local_root": str(wt_primary.resolve()),
                    "created_at": utc_now(),
                },
            )
        assert preferred_claim_root(store, pid, c_local_sec) == str(wt_secondary.resolve())
        snap_bound = adapter.snapshot(pid)
        local_sec_item = next(c for c in snap_bound["claims"] if c["id"] == c_local_sec["id"])
        assert local_sec_item["provenance_status"] == "VERIFIED"
        assert local_sec_item["drift_kind"] == "MATCH"

        # Single-worktree graph compatibility check: no claim_roots or primary_root -> plain `file:<path>`.
        simple_graph = _build_graph_from_entities([claims_by_id[c_sec["id"]]], [])
        assert any(n["id"] == "file:shared.py" for n in simple_graph["nodes"])
    finally:
        store.close()


def test_snapshot_privacy_and_published_memory_multi_worktree_and_foreign_paths(
    tmp_path: Path,
) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    foreign = tmp_path / "foreign"
    _init_git_repo(
        wt1,
        {
            ".gitignore": "sec_only.py\n",
            "app.py": "PRI = 1\n",
        },
    )
    subprocess.run(["git", "-C", str(wt1), "worktree", "add", "-q", "-b", "sec", str(wt2)], check=True)
    (wt2 / ".gitignore").write_text("sec_ignored.py\n", encoding="utf-8", newline="\n")
    (wt2 / "sec_only.py").write_text("SEC = 42\n", encoding="utf-8", newline="\n")
    _git(wt2, "add", ".gitignore", "sec_only.py")
    _git(wt2, "commit", "-qm", "sec")
    (wt2 / "sec_ignored.py").write_text("SECRET_IGNORED = 1\n", encoding="utf-8", newline="\n")
    _init_git_repo(foreign, {"app.py": "FOREIGN = 9\n"})

    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("mw-mem", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)

        # 1. Committed wt2/sec_only.py (ignored in wt1, unignored in wt2) succeeds cleanly in team snapshot(wt1).
        src_sec = store.snapshot(
            pid,
            str((wt2 / "sec_only.py").resolve()),
            "SEC = 42\n",
            "code",
            {
                "root": str(wt2.resolve()),
                "path": str((wt2 / "sec_only.py").resolve()),
                "relative_path": "sec_only.py",
            },
        )
        rec_sec = store.remember(
            pid,
            {"kind": "decision", "key": "sec-only", "content": "SEC is 42 in secondary"},
            [src_sec["id"]],
        )
        snap = MemoryManager(store).snapshot(pid, wt1, profile="team")
        assert snap["status"] == "created"
        assert snap["git_refs"] == 1

        # 2. Publisher on wt2 publishes confirmed rec_sec cleanly; Publisher on wt1 holds wt2-anchored source.
        with person_proven():
            Inspector(store).review(pid, rec_sec["id"], "confirm", rec_sec["version"])
        built_wt2 = Publisher(store).build(pid, wt2)
        assert len(built_wt2["models"]) == 1
        built_wt1 = Publisher(store).build(pid, wt1)
        assert built_wt1["models"] == []
        assert rec_sec["id"] in built_wt1["held"]
        assert "outside the project root" in built_wt1["held"][rec_sec["id"]][1]

        # 3. wt2-ignored file referenced in memory blocks team snapshot(wt1) even though wt1 does NOT ignore it.
        src_sec_ign = store.snapshot(
            pid,
            str((wt2 / "sec_ignored.py").resolve()),
            "SECRET_IGNORED = 1\n",
            "code",
            {
                "root": str(wt2.resolve()),
                "path": str((wt2 / "sec_ignored.py").resolve()),
                "relative_path": "sec_ignored.py",
            },
        )
        store.remember(
            pid,
            {"kind": "fact", "key": "sec-ign", "content": "Ignored in wt2"},
            [src_sec_ign["id"]],
        )
        with pytest.raises(SnapshotPrivacyError, match="sec_ignored.py"):
            MemoryManager(store).snapshot(pid, wt1, profile="team")

        # 4. Spoofed foreign root or traversal relative_path is refused by both _source_rel_path and source_ref.
        foreign_src = {
            "id": "src-foreign",
            "kind": "code",
            "uri": str((foreign / "app.py").resolve()),
            "sha256": "0" * 64,
            "created_at": utc_now(),
            "metadata": {
                "root": str(foreign.resolve()),
                "path": str((foreign / "app.py").resolve()),
                "relative_path": "app.py",
            },
        }
        assert _source_rel_path(foreign_src, wt1.resolve()) is None
        with pytest.raises(Held, match="outside the project root"):
            source_ref(foreign_src, wt1.resolve())

        bad_rel_src = {
            "id": "src-bad-rel",
            "kind": "code",
            "uri": str((wt1 / ".env").resolve()),
            "sha256": "0" * 64,
            "created_at": utc_now(),
            "metadata": {"root": str(wt1.resolve()), "path": str((wt1 / ".env").resolve()), "relative_path": "app.py"},
        }
        assert _source_rel_path(bad_rel_src, wt1.resolve()) is None
        with pytest.raises(Held, match="outside the project root"):
            source_ref(bad_rel_src, wt1.resolve())

        traversal_src = {
            "id": "src-trav",
            "kind": "code",
            "uri": "../escape.py",
            "sha256": "0" * 64,
            "created_at": utc_now(),
            "metadata": {"relative_path": "../escape.py"},
        }
        assert _source_rel_path(traversal_src, wt1.resolve()) is None
        with pytest.raises(Held, match="outside the project root"):
            source_ref(traversal_src, wt1.resolve())
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #759: Negated classes, POSIX classes, and trailing-slash directory queries
# ---------------------------------------------------------------------------


def _git_ignore_probe(root: Path, query: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "--no-index", query],
        capture_output=True,
    )
    return proc.returncode == 0


def test_ignore_rules_negated_classes_posix_classes_and_trailing_slash_parity(
    tmp_path: Path,
) -> None:
    # 1. Negated classes [!...] / [^...] exclude slashes and [!/] stays root-anchored.
    neg_git = tmp_path / "neg_git"
    neg_nongit = tmp_path / "neg_nongit"
    neg_files = {
        ".gitignore": "a[!0-9]b\na[^a]b\n[!a][!b]/\n",
        "a/b": "1\n",
        "axb": "1\n",
        "sub/a/b": "1\n",
        "c/file.txt": "1\n",
    }
    _init_git_repo(neg_git, neg_files)
    shutil.copytree(neg_git, neg_nongit, ignore=shutil.ignore_patterns(".git"))

    spec = load_spec_file(neg_nongit / ".gitignore")
    assert spec is not None
    for q, is_d in [("a/b", False), ("axb", False), ("sub/a/b", False), ("c", True), ("c/", True)]:
        assert _git_ignore_probe(neg_git, q) == match_specs(neg_nongit.resolve(), {neg_nongit.resolve(): spec}, q, is_dir=is_d)
    assert IgnoreMatcher(neg_git).is_ignored("a/b") is False
    assert IgnoreMatcher(neg_nongit).is_ignored("a/b") is False
    assert IgnoreMatcher(neg_git).is_ignored("axb") is True
    assert IgnoreMatcher(neg_nongit).is_ignored("axb") is True

    # [!/] anchored to root in Git
    root_anchor = tmp_path / "root_anchor"
    _init_git_repo(root_anchor, {".gitignore": "[!/]\n", "x": "1\n", "sub/x": "1\n"})
    ra_spec = load_spec_file(root_anchor / ".gitignore")
    assert ra_spec is not None
    assert _git_ignore_probe(root_anchor, "x") is True
    assert _git_ignore_probe(root_anchor, "sub/x") is False
    assert match_specs(root_anchor.resolve(), {root_anchor.resolve(): ra_spec}, "x") is True
    assert match_specs(root_anchor.resolve(), {root_anchor.resolve(): ra_spec}, "sub/x") is False

    # 2. All 12 Git POSIX character classes + combined/negated/invalid/unclosed cases match real Git.
    posix_git = tmp_path / "posix_git"
    _init_git_repo(posix_git, {".gitignore": "seed\n"})
    posix_cases = [
        ("x[[:alnum:]]y", ["xay", "xZy", "x5y", "x-y", "x/y"]),
        ("x[[:alpha:]]y", ["xay", "xZy", "x5y", "x/y"]),
        ("x[[:blank:]]y", ["x y", "x\ty", "xay", "x/y"]),
        ("x[[:cntrl:]]y", ["x\x01y", "x\x7fy", "xay", "x/y"]),
        ("x[[:digit:]]y", ["x5y", "xd]y", "x:]y", "x[]y", "x/y"]),
        ("x[[:graph:]]y", ["xay", "x_y", "x!y", "x[y", "x]y", "x y", "x/y"]),
        ("x[[:lower:]]y", ["xay", "xZy", "x5y", "x/y"]),
        ("x[[:print:]]y", ["x y", "xay", "x!y", "x\x01y", "x/y"]),
        ("x[[:punct:]]y", ["x_y", "x!y", "x:y", "x;y", "x]y", "xay", "x5y", "x/y"]),
        ("x[[:space:]]y", ["x y", "x\ty", "xay", "x/y"]),
        ("x[[:upper:]]y", ["xZy", "xay", "x5y", "x/y"]),
        ("x[[:xdigit:]]y", ["xay", "xFy", "x5y", "xgy", "x/y"]),
        ("[!a[:digit:]]", ["b", "a", "5", "/"]),
        ("x[[:digit:]-z]y", ["x5y", "x-y", "xzy", "xay", "x/y"]),
        ("x[[:word:]]y", ["xwy", "xw]y", "x_y", "x]y"]),
        ("[![:word:]]", ["a", "!", " "]),
        ("x[[:ascii:]]y", ["xay", "xa]y"]),
        ("x[[:digit:]", ["xd", "x5", "xd]"]),
        ("x[[:digit]y", ["xdy", "x[y", "x:y", "x5y"]),
    ]
    for ignore_case in (False, True):
        _git(posix_git, "config", "core.ignorecase", "true" if ignore_case else "false")
        for pat, probes in posix_cases:
            (posix_git / ".gitignore").write_text(pat + "\n", encoding="utf-8", newline="\n")
            spec_ic = load_spec_file(posix_git / ".gitignore", ignore_case=ignore_case)
            spec_map = {posix_git.resolve(): spec_ic} if spec_ic is not None else {}
            for probe in probes:
                if sys.platform == "win32" and (":" in probe or any(ord(c) < 32 or ord(c) == 127 for c in probe)):
                    continue
                git_ans = _git_ignore_probe(posix_git, probe)
                cm_ans = bool(spec_map) and match_specs(posix_git.resolve(), spec_map, probe)
                assert cm_ans is git_ans, f"pattern={pat!r} probe={probe!r} ic={ignore_case}"

    # 3. Trailing-slash directory queries do not leak across keys and match real Git.
    ts_git = tmp_path / "ts_git"
    ts_nongit = tmp_path / "ts_nongit"
    _init_git_repo(ts_git, {".gitignore": "future_build/\na/b/\n", "real.py": "1\n"})
    shutil.copytree(ts_git, ts_nongit, ignore=shutil.ignore_patterns(".git"))
    (ts_nongit / ".cairnmindignore").write_text("future_build/\na/b/\n", encoding="utf-8", newline="\n")
    (ts_nongit / ".gitignore").unlink()

    for root in (ts_git, ts_nongit):
        m = IgnoreMatcher(root)
        assert m.is_ignored("future_build/") is True
        assert m.is_ignored("future_build") is False
        assert m.ignored_set(["future_build/", "future_build", "a/b/", "a/b"]) == {"future_build/", "a/b/"}
        assert m.ignored_set(["future_build", "future_build/", "a/b", "a/b/"]) == {"future_build/", "a/b/"}
        assert "real.py" in {p.relative_to(root.resolve()).as_posix() for p in _files(root.resolve())}
