"""Release-gate Round 23 regression tests (#754, #755, #756)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

from cairnmind.config import Settings, sqlite_db_path
from cairnmind.memory.sessions import SessionManager
from cairnmind.scip.ignore_rules import IgnoreMatcher, _normalize_rel_posix, load_spec_file, match_specs
from cairnmind.scip.ingest import index_project
from cairnmind.scip.ingest_walk import _files
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.storage_query import (
    db_delete_where,
    db_find,
    db_find_one,
    db_insert_document,
    db_insert_documents,
    db_update_where,
    db_upsert_document,
)
from cairnmind.storage.store_writer import StoreNotWriter, StoreWriterLost, take_over, take_over_at
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.live_cockpit_plans import (
    CloneVersionRequest,
    CreateFactRequest,
    safe_multi_root_file_fingerprint,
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
# #754: StorageBackend transaction routing, DQS upsert keys, & writer-loss fence
# ---------------------------------------------------------------------------


def test_storage_query_mutations_work_against_sqlite_backend(tmp_path: Path) -> None:
    db_path = tmp_path / "standalone.sqlite3"
    backend = SQLiteBackend(db_path)
    try:
        backend.init_schema()
        db_insert_document(backend, "projects", {"id": "p1", "name": "alpha", "root": str(tmp_path)})
        db_insert_documents(
            backend,
            "projects",
            [
                {"id": "p2", "name": "beta", "root": str(tmp_path / "b")},
                {"id": "p3", "name": "gamma", "root": str(tmp_path / "c")},
            ],
        )
        db_update_where(backend, "projects", set_fields={"name": "alpha-2"}, where={"id": "p1"})
        assert db_find_one(backend, "projects", {"id": "p1"})["name"] == "alpha-2"  # type: ignore[index]

        db_upsert_document(backend, "projects", {"id": "p2", "name": "beta-2", "root": str(tmp_path / "b")})
        assert db_find_one(backend, "projects", {"id": "p2"})["name"] == "beta-2"  # type: ignore[index]

        db_delete_where(backend, "projects", {"id": "p3"})
        assert db_find_one(backend, "projects", {"id": "p3"}) is None
        assert len(db_find(backend, "projects")) == 2
    finally:
        backend.close()


def test_sqlite_upsert_non_column_key_field_avoids_dqs_corruption(tmp_path: Path) -> None:
    db_path = tmp_path / "upsert.sqlite3"
    backend = SQLiteBackend(db_path)
    try:
        backend.init_schema()
        # `source_key` and `metadata.dedupe` are JSON-only (not top-level columns of `ingestion_inbox`).
        db_upsert_document(
            backend,
            "ingestion_inbox",
            {"id": "row-1", "project_id": "p1", "source_key": "sk-1", "metadata": {"dedupe": "m1"}, "content": "v1"},
            key_field="source_key",
        )
        db_upsert_document(
            backend,
            "ingestion_inbox",
            {"id": "row-2", "project_id": "p1", "source_key": "sk-1", "metadata": {"dedupe": "m1"}, "content": "v2"},
            key_field="source_key",
        )
        rows = db_find(backend, "ingestion_inbox")
        assert len(rows) == 1 and rows[0]["content"] == "v2"

        # Value matching the key name itself must NOT overwrite unrelated rows via DQS.
        db_upsert_document(
            backend,
            "ingestion_inbox",
            {"id": "row-3", "project_id": "p1", "source_key": "source_key", "metadata": {"dedupe": "m2"}, "content": "v3"},
            key_field="source_key",
        )
        rows_after = {r["source_key"]: r["content"] for r in db_find(backend, "ingestion_inbox")}
        assert rows_after == {"sk-1": "v2", "source_key": "v3"}

        # Dotted key_field must also resolve and update cleanly.
        db_upsert_document(
            backend,
            "ingestion_inbox",
            {"id": "row-4", "project_id": "p1", "source_key": "sk-4", "metadata": {"dedupe": "m2"}, "content": "v4"},
            key_field="metadata.dedupe",
        )
        rows_dotted = {r["metadata"]["dedupe"]: r["content"] for r in db_find(backend, "ingestion_inbox")}
        assert rows_dotted == {"m1": "v2", "m2": "v4"}

        # DQS is disabled on opened SQLite connections so double-quoted literals cannot mask bugs.
        if hasattr(sqlite3, "SQLITE_DBCONFIG_DQS_DML"):
            with pytest.raises(sqlite3.OperationalError):
                backend._conn().execute('SELECT id FROM ingestion_inbox WHERE "missing_literal" = ?', ("missing_literal",))
    finally:
        backend.close()

    # Verify Store-attached JournalTransaction also routes dotted key_field cleanly without KeyError.
    data_j = tmp_path / "journal_upsert"
    st_j = Settings(data_dir=data_j, storage_backend="sqlite")
    st_j.save()
    store_j = Store(data_j, settings=st_j)
    try:
        store_j.add_project("jproj", tmp_path)
        pid_j = store_j.resolve_project("jproj")["id"]
        db_upsert_document(
            store_j.backend,
            "ingestion_inbox",
            {"id": "j1", "project_id": pid_j, "metadata": {"dedupe": "k-1"}, "content": "one"},
            key_field="metadata.dedupe",
        )
        db_upsert_document(
            store_j,
            "ingestion_inbox",
            {"id": "j2", "project_id": pid_j, "metadata": {"dedupe": "k-1"}, "content": "two"},
            key_field="metadata.dedupe",
        )
        rows_j = db_find(store_j, "ingestion_inbox", {"project_id": pid_j})
        assert len(rows_j) == 1 and rows_j[0]["content"] == "two"
    finally:
        store_j.close()


def test_sqlite_backend_and_client_enforce_writer_loss_while_allowing_takeover(tmp_path: Path) -> None:
    db_file = tmp_path / "shared" / "cairnmind.sqlite3"
    data_a = tmp_path / "inst_a"
    data_b = tmp_path / "inst_b"
    settings_a = Settings(data_dir=data_a, storage_backend="sqlite", db_path=str(db_file))
    settings_a.save()
    settings_b = Settings(data_dir=data_b, storage_backend="sqlite", db_path=str(db_file))
    settings_b.save()

    repo = tmp_path / "repo"
    repo.mkdir()
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    store_a = Store(data_a, settings=settings_a)
    try:
        store_a.add_project("proj_a", repo)
        take_over_at(data_b, settings=settings_b)

        with pytest.raises(StoreWriterLost):
            store_a.add_project("blocked_via_store", repo2)
        assert store_a.backend.read_only is True

        for fn in (
            lambda: store_a.backend.insert_document(store_a.backend, "projects", {"id": "rogue1", "name": "r1", "root": str(repo)}),
            lambda: store_a.backend.insert_documents(store_a.backend, "projects", [{"id": "rogue2", "name": "r2", "root": str(repo)}]),
            lambda: store_a.backend.update_where(store_a.backend, "projects", set_fields={"name": "hack"}, where={"name": "proj_a"}),
            lambda: store_a.backend.delete_where(store_a.backend, "projects", {"name": "proj_a"}),
            lambda: store_a.backend.upsert_document(store_a.backend, "projects", {"id": "rogue3", "name": "r3", "root": str(repo)}),
            lambda: db_insert_document(store_a.backend, "projects", {"id": "rogue4", "name": "r4", "root": str(repo)}),
            lambda: store_a.client.insert_document("projects", {"id": "rogue5", "name": "r5", "root": str(repo)}),
            lambda: store_a.client.update_where("projects", set_fields={"name": "hack2"}, where={"name": "proj_a"}),
        ):
            with pytest.raises(StoreWriterLost):
                fn()

        with pytest.raises(StoreWriterLost), store_a.backend.raw_transaction():
            pass

        with store_a.backend.raw_transaction(commit=False) as raw_tx:
            with pytest.raises(StoreWriterLost):
                raw_tx.insert_document("projects", {"id": "rogue6", "name": "r6", "root": str(repo)})
            with pytest.raises(StoreWriterLost):
                raw_tx.command("SELECT 1")

        # Opening a reader Store while inst_b owns the writer must raise StoreNotWriter on backend too.
        data_c = tmp_path / "inst_c"
        settings_c = Settings(data_dir=data_c, storage_backend="sqlite", db_path=str(db_file))
        settings_c.save()
        store_c = Store(data_c, settings=settings_c)
        try:
            assert store_c.not_writer
            with pytest.raises(StoreNotWriter):
                store_c.backend.insert_document(store_c.backend, "projects", {"id": "rogue7", "name": "r7", "root": str(repo)})
            with pytest.raises(StoreNotWriter):
                store_c.backend.command("SELECT 1")
            with pytest.raises(StoreNotWriter):
                store_c.backend.ensure_database()
        finally:
            store_c.close()

        assert [r["name"] for r in db_find(store_a.backend, "projects")] == ["proj_a"]

        # Reclaiming writer leadership via take_over(store_a) must still succeed cleanly.
        reclaimed = take_over(store_a)
        assert reclaimed["taken_over"] is True
        assert store_a.backend.read_only is False
    finally:
        store_a.close()
    assert sqlite_db_path(settings_a) == db_file


# ---------------------------------------------------------------------------
# #755: UI ack/event ordering, primary-root draft clones, multi-worktree ignores
# ---------------------------------------------------------------------------


def test_ui_snapshot_tracks_latest_epoch_ack_and_session_events_beyond_limit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "VAL = 1\n"})
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("epochs", repo)
        pid = proj["id"]
        index_project(store, pid)
        sm = SessionManager(store, settings)

        # Epoch 1
        p1 = sm.prepare(pid, "external", str(repo))
        sid = p1["session_id"]
        sm.ack(sid, p1["packet"]["id"], p1["packet"]["hash"], {"plan": None, "task": None})

        # Seed >205 historical acks so active ack_id lookup must bypass limit=200.
        with store.transaction() as tx:
            batch = [
                {
                    "id": f"filler-ack-{i:03d}",
                    "project_id": pid,
                    "session_id": f"old-sess-{i:03d}",
                    "packet_id": f"old-pkt-{i:03d}",
                    "packet_hash": f"old-hash-{i:012d}",
                    "epoch": 1,
                    "created_at": f"2026-01-01T00:00:{i % 60:02d}+00:00",
                }
                for i in range(205)
            ]
            tx.insert_documents("resume_acks", batch)

        # Mutate disk file -> epoch 2
        (repo / "app.py").write_text("VAL = 2\n", encoding="utf-8", newline="\n")
        p2 = sm.resume_context(sid)
        sm.ack(sid, p2["packet"]["id"], p2["packet"]["hash"], {"plan": None, "task": None})

        # Insert hook-shaped session_event using `created_at` and `hook_event_name`.
        with store.transaction() as tx:
            tx.insert_document(
                "session_events",
                {
                    "id": "hook-ev-1",
                    "project_id": pid,
                    "session_id": sid,
                    "hook_event_name": "SessionStart",
                    "detail": "Hook started session",
                    "created_at": "2026-12-03T12:00:00+00:00",
                },
            )

        adapter = LiveUiAdapter(store, settings, UiEventBus(), default_project=pid)
        snap2 = adapter.snapshot(pid)
        sess2 = snap2["sessions"][0]
        assert sess2["sync_status"] == "SYNCED"
        assert sess2["packet_id"] == p2["packet"]["id"]
        assert sess2["packet_hash"] == p2["packet"]["hash"][:16]

        ev_rows = [e for e in snap2["audit_log"] if e["id"] == "hook-ev-1"]
        assert len(ev_rows) == 1
        assert ev_rows[0]["mcp_tool"] == "SessionStart"
        assert ev_rows[0]["timestamp"] == "2026-12-03T12:00:00+00:00"

        # Mutate file -> epoch 3 (unacked): fallback packet_id/hash must point to epoch 2, not epoch 1.
        (repo / "app.py").write_text("VAL = 3\n", encoding="utf-8", newline="\n")
        sm.resume_context(sid)
        snap3 = adapter.snapshot(pid)
        sess3 = snap3["sessions"][0]
        assert sess3["sync_status"] == "OUTDATED_ACK"
        assert sess3["packet_hash"] == p2["packet"]["hash"][:16]
    finally:
        store.close()


def test_clone_version_as_draft_preserves_primary_worktree_anchor(tmp_path: Path) -> None:
    wt_primary = tmp_path / "primary"
    wt_secondary = tmp_path / "secondary"
    _init_git_repo(wt_primary, {"shared.py": "MODE = 'primary'\n"})
    _init_git_repo(wt_secondary, {"shared.py": "MODE = 'secondary'\n"})
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("clone-wt", wt_primary)
        pid = proj["id"]
        store.add_project_root(pid, wt_secondary)
        index_project(store, pid)

        adapter = LiveUiAdapter(store, settings, UiEventBus(), default_project=pid)
        created = adapter.create_fact(
            CreateFactRequest(
                kind="decision",
                key="mode-setting",
                title="Primary mode setting",
                content="MODE is set to primary in shared.py",
                source_path="shared.py",
                line_start=1,
                line_end=1,
                verbatim_quote="MODE = 'primary'",
            ),
            project_arg=pid,
        )
        claim_id = created["claim"]["id"]
        primary_sha = created["claim"]["recorded_sha256"]

        # Update v2 to anchor strictly to secondary worktree.
        src_sec = db_find_one(
            store,
            "sources",
            {"project_id": pid, "is_current": True, "uri": str(wt_secondary.resolve() / "shared.py")},
        )
        assert src_sec is not None

        store.remember(
            pid,
            {
                "id": claim_id,
                "expected_version": 1,
                "kind": "decision",
                "key": "mode-setting",
                "content": "MODE is set to secondary in shared.py",
                "metadata": {
                    "source_path": "shared.py",
                    "root": str(wt_secondary.resolve()),
                    "evidence": "MODE = 'secondary'",
                },
            },
            [src_sec["id"]],
        )

        # Clone v1 back as a draft -> must re-anchor to primary, NOT secondary.
        cloned = adapter.clone_version_as_draft(
            "claim",
            claim_id,
            CloneVersionRequest(source_version=1),
            project_arg=pid,
        )
        draft = cloned["draft_claim"]
        assert draft["recorded_sha256"] == primary_sha
        assert draft["recorded_sha256"] != src_sec["sha256"]
    finally:
        store.close()


def test_secondary_worktree_resolves_when_missing_file_is_ignored_in_primary(tmp_path: Path) -> None:
    wt_primary = tmp_path / "primary"
    wt_secondary = tmp_path / "secondary"
    _init_git_repo(
        wt_primary,
        {
            ".gitignore": "sec_only.py\nignored_both.py\n",
            "ignored_both.py": "SECRET = 'hidden_in_primary'\n",
            "app.py": "OK = True\n",
        },
    )
    _init_git_repo(
        wt_secondary,
        {
            "sec_only.py": "SECONDARY_CONST = 42\n",
            "ignored_both.py": "SECRET = 'in_secondary'\n",
            "app.py": "OK = True\n",
        },
    )
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("sec-ignore", wt_primary)
        pid = proj["id"]
        store.add_project_root(pid, wt_secondary)
        index_project(store, pid)

        adapter = LiveUiAdapter(store, settings, UiEventBus(), default_project=pid)

        # Missing in primary (matching primary .gitignore), present & unignored in secondary -> allowed.
        ctx = adapter.file_context("sec_only.py", 1, 5, pid)
        assert any("SECONDARY_CONST = 42" in row["text"] for row in ctx["lines"])

        created = adapter.create_fact(
            CreateFactRequest(
                kind="decision",
                key="sec-const",
                title="Secondary constant",
                content="SECONDARY_CONST is 42 in sec_only.py",
                source_path="sec_only.py",
                line_start=1,
                line_end=1,
                verbatim_quote="SECONDARY_CONST = 42",
            ),
            project_arg=pid,
        )
        assert created["claim"]["source_path"] == "sec_only.py"
        assert created["claim"]["recorded_sha256"]
        rev = adapter.reverify(pid)
        assert rev["checked_files"] == 1
        assert rev["stale_claims"] == 0
        snap = adapter.snapshot(pid)
        assert snap["claims"][0]["source_path"] == "sec_only.py"
        assert snap["claims"][0]["current_disk_sha256"] == created["claim"]["recorded_sha256"]

        # Present AND ignored in primary -> MUST STILL block 403 and NEVER fall through to secondary.
        with pytest.raises(HTTPException) as exc_present:
            adapter.file_context("ignored_both.py", 1, 5, pid)
        assert exc_present.value.status_code == 403

        roots = [(wt_primary.resolve(), IgnoreMatcher(wt_primary)), (wt_secondary.resolve(), IgnoreMatcher(wt_secondary))]
        assert safe_multi_root_file_fingerprint(roots, "ignored_both.py")[0] is False
        assert safe_multi_root_file_fingerprint(roots, "sec_only.py")[0] is True

        # Secret paths must always return 403 regardless of secondary worktree.
        (wt_secondary / ".env").write_text("TOKEN=x\n", encoding="utf-8", newline="\n")
        with pytest.raises(HTTPException) as exc_secret:
            adapter.file_context(".env", 1, 5, pid)
        assert exc_secret.value.status_code == 403

        # Single-root ignored-and-missing stays 403.
        single_root = tmp_path / "single_root"
        _init_git_repo(single_root, {".gitignore": "gone.py\n"})
        sp = store.add_project("single-ignore", single_root)
        single_adapter = LiveUiAdapter(store, settings, UiEventBus(), default_project=sp["id"])
        with pytest.raises(HTTPException) as exc_single:
            single_adapter.file_context("gone.py", 1, 5)
        assert exc_single.value.status_code == 403
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #756: Directory exclusion priority, slash character classes, space filenames
# ---------------------------------------------------------------------------


def test_ignore_rules_directory_priority_slash_classes_and_whitespace(tmp_path: Path) -> None:
    # 1. Earlier file negation must be overridden by later directory ignore rule.
    prio_dir = tmp_path / "prio"
    prio_dir.mkdir()
    (prio_dir / "foo").mkdir()
    (prio_dir / "foo/bar.txt").write_text("x\n", encoding="utf-8", newline="\n")
    (prio_dir / "dir").mkdir()
    (prio_dir / "dir/keep.go").write_text("package p\n", encoding="utf-8", newline="\n")
    (prio_dir / "dir/drop.tmp").write_text("x\n", encoding="utf-8", newline="\n")
    (prio_dir / "logs/reopened").mkdir(parents=True)
    (prio_dir / "logs/reopened/secret.txt").write_text("x\n", encoding="utf-8", newline="\n")

    ig = prio_dir / ".cairnmindignore"
    ig.write_text("!foo/bar.txt\nfoo/\n*.tmp\ndir/\n!dir/\nlogs/**\n!logs/reopened/\n", encoding="utf-8", newline="\n")
    spec = load_spec_file(ig)
    assert spec is not None
    specs = {prio_dir.resolve(): spec}
    assert match_specs(prio_dir.resolve(), specs, "foo/bar.txt", is_dir=False) is True
    assert match_specs(prio_dir.resolve(), specs, "dir/keep.go", is_dir=False) is False
    assert match_specs(prio_dir.resolve(), specs, "dir/drop.tmp", is_dir=False) is True
    assert match_specs(prio_dir.resolve(), specs, "logs/reopened/secret.txt", is_dir=False) is True

    non_git_matcher = IgnoreMatcher(prio_dir)
    assert non_git_matcher.is_ignored("foo") is True
    assert non_git_matcher.is_ignored("foo/bar.txt") is True
    assert non_git_matcher.is_ignored("dir/keep.go") is False

    # 2. Valid Git character classes containing `/` must match identically between Git and non-Git.
    cls_git = tmp_path / "cls_git"
    cls_nongit = tmp_path / "cls_nongit"
    files = {
        ".gitignore": "[a/b].go\na[b/]c.go\n[!x/y].txt\n[a-z/].rs\n[]/k].rb\n[unclosed/pat.go\n[/].py\n",
        "a.go": "1",
        "b.go": "1",
        "[a/b].go": "1",
        "sub/a.go": "1",
        "abc.go": "1",
        "a/c.go": "1",
        "x.txt": "1",
        "z.txt": "1",
        "c.rs": "1",
        "].rb": "1",
        "k.rb": "1",
        "keep.py": "1",
    }
    _init_git_repo(cls_git, files)
    shutil.copytree(cls_git, cls_nongit)

    def _onexc(func: object, path: str, _exc: BaseException) -> None:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)  # type: ignore[operator]

    shutil.rmtree(cls_nongit / ".git", onexc=_onexc)

    m_git = IgnoreMatcher(cls_git)
    m_ng = IgnoreMatcher(cls_nongit)
    for query, want in [
        ("a.go", True),
        ("b.go", True),
        ("[a/b].go", False),
        ("sub/a.go", False),
        ("abc.go", True),
        ("a/c.go", False),
        ("x.txt", False),
        ("z.txt", True),
        ("c.rs", True),
        ("].rb", True),
        ("k.rb", True),
        ("keep.py", False),
    ]:
        assert m_git.is_ignored(query) is want, f"git mismatch on {query}"
        assert m_ng.is_ignored(query) is want, f"non-git mismatch on {query}"

    # 2b. Escaped range bounds and backslash/bracket literals inside classes must match Git identically.
    esc_git = tmp_path / "esc_git"
    esc_nongit = tmp_path / "esc_nongit"
    esc_files = {
        ".gitignore": r"[\.-0/].py" + "\n" + r"[\--0/].py" + "\n" + r"[A-\]/].py" + "\n" + r"[A-\\/].py" + "\n" + r"[a\]b].py" + "\n",
        "-.py": "1",
        "..py": "1",
        "0.py": "1",
        "A.py": "1",
        "Z.py": "1",
        "].py": "1",
        "\\.py": "1",
        "a.py": "1",
        "b.py": "1",
        "z.py": "1",
    }
    _init_git_repo(esc_git, esc_files)
    shutil.copytree(esc_git, esc_nongit)
    shutil.rmtree(esc_nongit / ".git", onexc=_onexc)
    m_egit = IgnoreMatcher(esc_git)
    m_eng = IgnoreMatcher(esc_nongit)
    for query in ("-.py", "..py", "0.py", "A.py", "Z.py", "].py", "\\.py", "a.py", "b.py", "z.py"):
        assert m_egit.is_ignored(query) is m_eng.is_ignored(query), f"escaped range mismatch on {query}"

    # 3. Leading/trailing spaces in filenames must not be stripped by _normalize_rel_posix.
    assert _normalize_rel_posix("trail.py ") == "trail.py "
    ws_git = tmp_path / "ws_git"
    ws_nongit = tmp_path / "ws_nongit"
    ws_files = {
        ".gitignore": " #space.py\nnormal.py\ntrail.py\\ \n",
        " #space.py": "1\n",
        "normal.py": "1\n",
        " normal.py": "1\n",
    }
    if sys.platform != "win32":
        ws_files["trail.py "] = "1\n"
    _init_git_repo(ws_git, ws_files)
    shutil.copytree(ws_git, ws_nongit)
    shutil.rmtree(ws_nongit / ".git", onexc=_onexc)

    for matcher, walker_root in ((IgnoreMatcher(ws_git), ws_git), (IgnoreMatcher(ws_nongit), ws_nongit)):
        assert matcher.is_ignored(" #space.py") is True
        if sys.platform != "win32":
            assert matcher.is_ignored("trail.py ") is True
        assert matcher.is_ignored("normal.py") is True
        assert matcher.is_ignored(" normal.py") is False
        walked = sorted(p.relative_to(walker_root.resolve()).as_posix() for p in _files(walker_root.resolve()))
        assert walked == [" normal.py", ".gitignore"]
