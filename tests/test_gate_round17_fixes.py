"""Release-gate Round 17 regression tests (#744-#745)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cairnmind.agents.retrieval import Retriever
from cairnmind.agents.vcr import deterministic_uuid4, request_key
from cairnmind.config import Settings
from cairnmind.scip import ingest_walk
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest import index_project
from cairnmind.storage.journal import Journal
from cairnmind.storage.restore_staged import RestoreUnfinished
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.storage_query import (
    db_find_one,
    db_insert_document,
    db_insert_documents,
    db_upsert_document,
)
from cairnmind.storage.store_readonly import ReadOnlyStoreError
from cairnmind.storage.store_writer import StoreNotWriter, StoreWriterLost, take_over_at
from cairnmind.store import Store


def _init_repo(root: Path, files: dict[str, str], *, name: str = "repo") -> tuple[Path, str]:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    env_git = [
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@localhost",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run(["git", "-C", str(repo), "-c", "core.longpaths=true", "init", "--quiet"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "core.longpaths=true", "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "core.longpaths=true", *env_git, "commit", "--quiet", "-m", "init"], check=True
    )
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return repo, head.stdout.strip()


# ---------------------------------------------------------------------------
# #744: Store document insert/upsert transaction routing + init handle cleanup
# ---------------------------------------------------------------------------


def test_db_insert_upsert_on_sqlite_store_uses_transaction_fence_journal_and_atomicity(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir = tmp_path / "inst"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("tx-parity", tmp_path)
        pid = proj["id"]
        journal = Journal(store)
        seq0 = journal.cursor()["seq"]

        db_insert_document(
            store,
            "ingestion_inbox",
            {
                "id": "inbox-1",
                "project_id": pid,
                "source_key": "k1",
                "content": "hello",
                "status": "pending",
                "created_at": "2026-12-03T10:00:00Z",
            },
        )
        seq1 = journal.cursor()["seq"]
        assert seq1 > seq0

        db_upsert_document(
            store,
            "ingestion_inbox",
            {
                "id": "inbox-1",
                "project_id": pid,
                "source_key": "k1",
                "content": "updated",
                "status": "done",
                "created_at": "2026-12-03T10:00:00Z",
            },
            key_field="id",
        )
        seq2 = journal.cursor()["seq"]
        assert seq2 > seq1
        updated_row = db_find_one(store, "ingestion_inbox", {"id": "inbox-1"})
        assert updated_row is not None and updated_row["content"] == "updated"

        # Atomic rollback when batch insert fails mid-batch
        orig_insert_row = store.backend._insert_row
        calls = {"n": 0}

        def _fail_second(conn, collection, data):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom on second row")
            return orig_insert_row(conn, collection, data)

        monkeypatch.setattr(store.backend, "_insert_row", _fail_second)
        with pytest.raises(RuntimeError, match="boom on second row"):
            db_insert_documents(
                store,
                "ingestion_inbox",
                [
                    {
                        "id": "inbox-batch-1",
                        "project_id": pid,
                        "source_key": "b1",
                        "content": "row1",
                        "status": "pending",
                        "created_at": "2026-12-03T10:01:00Z",
                    },
                    {
                        "id": "inbox-batch-2",
                        "project_id": pid,
                        "source_key": "b2",
                        "content": "row2",
                        "status": "pending",
                        "created_at": "2026-12-03T10:01:00Z",
                    },
                ],
            )
        assert db_find_one(store, "ingestion_inbox", {"id": "inbox-batch-1"}) is None
        monkeypatch.undo()

        # Fenced store must refuse writes via db_* helpers after another installation takes over
        assert take_over_at(tmp_path / "inst2", backend="sqlite", db_path=str(data_dir / "state.db"))["taken_over"] is True
        with pytest.raises(StoreWriterLost):
            db_insert_document(
                store,
                "ingestion_inbox",
                {
                    "id": "inbox-fenced",
                    "project_id": pid,
                    "source_key": "kf",
                    "content": "no",
                    "status": "pending",
                    "created_at": "2026-12-03T10:02:00Z",
                },
            )
        with pytest.raises(StoreWriterLost):
            db_upsert_document(
                store,
                "ingestion_inbox",
                {
                    "id": "inbox-1",
                    "project_id": pid,
                    "source_key": "k1",
                    "content": "no",
                    "status": "done",
                    "created_at": "2026-12-03T10:02:00Z",
                },
                key_field="id",
            )

        # Read-only store must refuse writes via Store and direct backend calls
        store.read_only = True
        with pytest.raises((ReadOnlyStoreError, StoreNotWriter)):
            db_insert_document(store, "ingestion_inbox", {"id": "ro-1", "project_id": pid})
        store.read_only = False
        store.backend.set_read_only()
        with pytest.raises(ReadOnlyStoreError):
            store.backend.insert_document(store.backend, "ingestion_inbox", {"id": "ro-2", "project_id": pid})
    finally:
        store.read_only = False
        store.close()


def test_store_init_failure_closes_sqlite_backend_and_arcade_client(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "init-fail"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    setup_store = Store(data_dir, settings=settings)
    try:
        db_insert_document(
            setup_store,
            "devbrain_meta",
            {
                "id": "restore_unfinished",
                "name": "restore_unfinished",
                "started_at": "2026-12-03T10:00:00Z",
                "installation": "inst-1",
                "backup": "backup.zip",
                "before": "before.zip",
                "before_installation": "inst-1",
            },
        )
    finally:
        setup_store.close()

    opened_backends: list[SQLiteBackend] = []
    orig_ensure = SQLiteBackend.ensure_database

    def _track_ensure(self):
        opened_backends.append(self)
        return orig_ensure(self)

    monkeypatch.setattr(SQLiteBackend, "ensure_database", _track_ensure)
    with pytest.raises(RestoreUnfinished):
        Store(data_dir, settings=settings)

    assert len(opened_backends) == 1
    leaked_candidate = opened_backends[0]
    assert leaked_candidate._closed is True
    assert leaked_candidate._all_conns == []
    # Connection handles are closed so the DB file can be removed cleanly if desired
    (data_dir / "state.db").unlink()

    # Also verify Arcade initialization path closes client/backend when init() fails.
    arc_events: list[str] = []

    class _FakeArcadeClient:
        def __init__(self, _settings):
            pass

        def ensure_database(self):
            arc_events.append("ensure")

        def close(self):
            arc_events.append("close")

    import cairnmind.storage.arcade as arcade_mod
    import cairnmind.storage.engine as engine_mod

    monkeypatch.setattr(engine_mod, "ensure_engine", lambda _s: None)
    monkeypatch.setattr(arcade_mod, "ArcadeClient", _FakeArcadeClient)
    monkeypatch.setattr(Store, "init", lambda _self: (_ for _ in ()).throw(RuntimeError("init boom")))

    arc_dir = tmp_path / "arc-fail"
    arc_settings = Settings(data_dir=arc_dir, storage_backend="arcade")
    arc_settings.save()
    with pytest.raises(RuntimeError, match="init boom"):
        Store(arc_dir, settings=arc_settings)
    assert arc_events == ["ensure", "close"]

    # Also verify pre-client failures propagate their real error instead of AttributeError from lazy Store.backend.
    with pytest.raises(ValueError, match="Unsupported storage backend"):
        Store(arc_dir, settings=arc_settings, backend="bogus")

    monkeypatch.setattr(engine_mod, "ensure_engine", lambda _s: (_ for _ in ()).throw(RuntimeError("engine down")))
    with pytest.raises(RuntimeError, match="engine down"):
        Store(arc_dir, settings=arc_settings)


# ---------------------------------------------------------------------------
# #745: IgnoreMatcher loads folder ignore before pruning & Retriever.graph label slicing
# ---------------------------------------------------------------------------


def test_ignore_matcher_loads_folder_spec_before_pruning_subdirs(tmp_path: Path) -> None:
    repo = tmp_path / "nested_ignore_parity"
    repo.mkdir()
    (repo / ".cairnmindignore").write_text("gen/\npriv/\n", encoding="utf-8", newline="\n")
    (repo / ".gitignore").write_text("ggen/\n", encoding="utf-8", newline="\n")

    (repo / "sub").mkdir()
    (repo / "sub" / ".cairnmindignore").write_text("!gen/\n", encoding="utf-8", newline="\n")
    (repo / "sub" / "gen").mkdir()
    (repo / "sub" / "gen" / ".cairnmindignore").write_text("secret.txt\n", encoding="utf-8", newline="\n")
    (repo / "sub" / "gen" / "secret.txt").write_text("CM_SECRET\n", encoding="utf-8", newline="\n")
    (repo / "sub" / "gen" / "public.txt").write_text("CM_PUBLIC\n", encoding="utf-8", newline="\n")

    (repo / "gsub").mkdir()
    (repo / "gsub" / ".gitignore").write_text("!ggen/\n", encoding="utf-8", newline="\n")
    (repo / "gsub" / "ggen").mkdir()
    (repo / "gsub" / "ggen" / ".gitignore").write_text("gsecret.txt\n", encoding="utf-8", newline="\n")
    (repo / "gsub" / "ggen" / "gsecret.txt").write_text("GIT_SECRET\n", encoding="utf-8", newline="\n")
    (repo / "gsub" / "ggen" / "gpublic.txt").write_text("GIT_PUBLIC\n", encoding="utf-8", newline="\n")

    (repo / "priv").mkdir()
    (repo / "priv" / ".cairnmindignore").write_text("!token.txt\n", encoding="utf-8", newline="\n")
    (repo / "priv" / "token.txt").write_text("STILL_IGNORED\n", encoding="utf-8", newline="\n")

    walked = {p.relative_to(repo).as_posix() for p in ingest_walk._files(repo)}
    assert "sub/gen/secret.txt" not in walked
    assert "sub/gen/public.txt" in walked
    assert "gsub/ggen/gsecret.txt" not in walked
    assert "gsub/ggen/gpublic.txt" in walked
    assert "priv/token.txt" not in walked

    matcher = IgnoreMatcher(repo)
    assert matcher.is_ignored("sub/gen/secret.txt") is True
    assert matcher.is_ignored("sub/gen/public.txt") is False
    assert matcher.is_ignored("gsub/ggen/gsecret.txt") is True
    assert matcher.is_ignored("gsub/ggen/gpublic.txt") is False
    assert matcher.is_ignored("priv/token.txt") is True


def test_retriever_graph_normalizes_deep_node_label_slicing_across_tmpdir_lengths(tmp_path: Path) -> None:
    short_base = tmp_path / "s"
    short_repo = short_base / "cairnmind-repo-eval-11111111"
    depth = max(10, (440 - len(str(short_repo)) - len("/deep_target.py")) // 4)
    deep_rel = ("sub/" * depth) + "deep_target.py"
    files = {deep_rel: "DEEP_TOKEN = 42\n"}
    long_base = tmp_path
    while len(str(long_base / "cairnmind-repo-eval-22222222" / deep_rel)) <= 505:
        long_base = long_base / "spaced eval dir segment"

    r_short, _ = _init_repo(short_base, files, name="cairnmind-repo-eval-11111111")
    r_long, _ = _init_repo(long_base, files, name="cairnmind-repo-eval-22222222")
    assert len(str(r_short / deep_rel)) < 500
    assert len(str(r_long / deep_rel)) > 500

    with deterministic_uuid4("deep-label-seed"):
        st1 = Settings(data_dir=tmp_path / "d1", storage_backend="sqlite")
        s1 = Store(st1.data_dir, settings=st1)
        try:
            p1 = s1.add_project("deep-g", r_short)
            index_project(s1, p1["id"])
            g1 = Retriever(s1, st1).graph(p1["id"], "DEEP_TOKEN")
        finally:
            s1.close()

    with deterministic_uuid4("deep-label-seed"):
        st2 = Settings(data_dir=tmp_path / "d2", storage_backend="sqlite")
        s2 = Store(st2.data_dir, settings=st2)
        try:
            p2 = s2.add_project("deep-g", r_long)
            index_project(s2, p2["id"])
            g2 = Retriever(s2, st2).graph(p2["id"], "DEEP_TOKEN")
        finally:
            s2.close()

    assert g1["nodes"] and g2["nodes"]
    assert request_key("chat", {"messages": [{"role": "tool", "content": json.dumps(g1)}]}) == request_key(
        "chat", {"messages": [{"role": "tool", "content": json.dumps(g2)}]}
    )
