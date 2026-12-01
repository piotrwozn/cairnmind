"""Regression tests for #454 release-gate Round 6 fixes (#670-#680)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.config import Settings, resolved_backend
from cairnmind.memory import pulse
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_audit import audit_memory
from cairnmind.memory.quote_healing import heal_snapshot_package, plan_snapshot_healing
from cairnmind.memory.snapshot_privacy import (
    SnapshotPrivacyError,
    apply_snapshot_privacy,
    load_rules,
    merge_snapshots,
    scan_and_optionally_redact_payload,
)
from cairnmind.memory.verification import capture_code_state, run_check, validate_completion
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest import current_source, index_project
from cairnmind.storage import migration
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


def _sqlite_store(tmp_path: Path, name: str = "data") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.knowledge_agent = "disabled"
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Round 6 Fixture")
    _git(root, "config", "user.email", "round6@example.invalid")
    return root


class _DummyOllama:
    async def models(self):
        return {"models": []}


class _FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def chat(self, messages, tools=None, **kwargs):
        self.calls.append({"messages": list(messages), "tools": tools, "kwargs": kwargs})
        if messages and isinstance(messages[0].get("content"), str) and "supported" in messages[0]["content"]:
            return {"message": {"role": "assistant", "content": json.dumps({"supported": True, "reason": "ok"})}}
        if messages and isinstance(messages[0].get("content"), str) and '"names"' in messages[0]["content"]:
            return {"message": {"role": "assistant", "content": json.dumps({"names": []})}}
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(messages, tools)
        assert isinstance(reply, dict)
        return {"message": {"role": "assistant", **reply}}

    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]

    async def model_identity(self, name):
        return name + "@test"

    async def models(self):
        return {"models": []}


def test_migration_preserves_custom_sqlite_paths_on_resume_and_unpinned_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#670: unpinned --db-path migrate --to sqlite works and --resume/--abort keep recorded SQLite paths."""
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.knowledge_agent = "disabled"
    settings.save()
    unpinned = Settings.load(data_dir, create=False)
    assert unpinned.storage_backend == "" and unpinned.db_path == ""

    src_sqlite = _sqlite_store(tmp_path, name="seed-src")
    repo = _init_repo(tmp_path / "repo")
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-qm", "init")
    proj = src_sqlite.add_project("mig", repo)
    s = src_sqlite.snapshot(proj["id"], "manual://seed", "seed text", "manual")
    src_sqlite.remember(proj["id"], {"kind": "fact", "key": "f1", "content": "Seed fact"}, [s["id"]])

    custom_target = tmp_path / "custom" / "migrated.db"
    opened_paths: list[str] = []

    def fake_open(s_arg: Settings, *, backend: str, database: str | None = None, db_path: str | None = None):
        if backend == "arcade":
            # Borrow real backend/client rows via a lightweight proxy around src_sqlite.
            proxy = SimpleNamespace(
                client=src_sqlite.client,
                backend=src_sqlite.backend,
                held=lambda: ExitStack(),
                close=lambda: None,
                not_writer=None,
                _writer_lost=None,
            )
            return proxy, s_arg
        assert db_path is not None
        opened_paths.append(db_path)
        target = Store(
            s_arg.data_dir,
            backend="sqlite",
            settings=replace(s_arg, storage_backend="sqlite", db_path=db_path),
        )
        return target, target.settings

    monkeypatch.setattr(migration, "_open_store_for_backend", fake_open)
    monkeypatch.setattr(migration, "_source_size_bytes", lambda *a, **k: 1024)
    monkeypatch.setattr(migration, "_notify_service_reload", lambda *a, **k: {"reloaded": False})

    # 1. Start migrate --to sqlite on an unpinned installation with custom db_path and interrupt mid-copy.
    def interrupt(collection: str, _count: int) -> None:
        if collection == "records":
            raise RuntimeError("simulated crash")

    with pytest.raises(RuntimeError, match="simulated crash"):
        migration.migrate(
            replace(unpinned, db_path=str(custom_target)),
            to="sqlite",
            force=True,
            on_batch_written=interrupt,
        )

    state = migration.load_migration_state(data_dir)
    assert state is not None
    assert state["target_db_path"] == str(custom_target.resolve())
    assert "sources" in state["completed_collections"]
    assert not (data_dir / "state.db").exists()

    # 2. Resuming with a conflicting --db-path is refused cleanly.
    with pytest.raises(migration.MigrationRefused, match="bound to SQLite"):
        migration.migrate(replace(Settings.load(data_dir, create=False), db_path=str(tmp_path / "other.db")), resume=True)

    # 3. Resuming WITHOUT --db-path OR WITH matching --db-path must NOT trigger premature resumed_cleanup;
    # test matching --db-path on abort, re-interrupt, then resume without --db-path (and also test matching --db-path resume).
    res_match = migration.migrate(replace(Settings.load(data_dir, create=False), db_path=str(custom_target)), resume=True)
    assert res_match["migrated"] is True
    assert res_match.get("resumed_cleanup") is None
    assert res_match["parity_verified"] is True
    assert custom_target.is_file()
    assert not (data_dir / "state.db").exists()
    assert set(opened_paths) == {str(custom_target.resolve())}
    final_settings = Settings.load(data_dir, create=False)
    assert final_settings.storage_backend == "sqlite"
    assert final_settings.db_path == str(custom_target.resolve())

    # 4. Also verify abort and --resume WITHOUT repeating --db-path on a second unpinned data dir.
    data_omit = tmp_path / "data-omit"
    s_omit = Settings.load(data_omit, create=True)
    s_omit.knowledge_agent = "disabled"
    s_omit.save()
    omit_target = tmp_path / "custom" / "omit.db"
    opened_paths.clear()

    with pytest.raises(RuntimeError, match="simulated crash"):
        migration.migrate(replace(Settings.load(data_omit, create=False), db_path=str(omit_target)), to="sqlite", force=True, on_batch_written=interrupt)
    aborted = migration.abort_migration(replace(Settings.load(data_omit, create=False), db_path=str(omit_target)))
    assert aborted["aborted"] is True
    assert not omit_target.exists()

    with pytest.raises(RuntimeError, match="simulated crash"):
        migration.migrate(replace(Settings.load(data_omit, create=False), db_path=str(omit_target)), to="sqlite", force=True, on_batch_written=interrupt)
    res_omit = migration.migrate(Settings.load(data_omit, create=False), resume=True)
    assert res_omit["migrated"] is True
    assert res_omit.get("resumed_cleanup") is None
    assert omit_target.is_file()
    assert set(opened_paths) == {str(omit_target.resolve())}
    assert Settings.load(data_omit, create=False).db_path == str(omit_target.resolve())
    src_sqlite.close()


def test_migration_sqlite_to_arcade_resume_preserves_custom_source_db_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#670: sqlite_to_arcade pre-cutover --resume uses checkpoint source_db_path without repeating --db-path."""
    data_dir = tmp_path / "data"
    custom_src = tmp_path / "elsewhere" / "custom.db"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.knowledge_agent = "disabled"
    settings.save()

    src_store = Store(
        data_dir,
        backend="sqlite",
        settings=replace(settings, storage_backend="sqlite", db_path=str(custom_src)),
    )
    repo = _init_repo(tmp_path / "repo")
    proj = src_store.add_project("mig-s2a", repo)
    s = src_store.snapshot(proj["id"], "manual://s", "s text", "manual")
    src_store.remember(proj["id"], {"kind": "fact", "key": "f1", "content": "Custom sqlite row"}, [s["id"]])
    src_store.close()

    # Write a pre-cutover sqlite_to_arcade checkpoint pointing at custom_src while Settings omits db_path.
    migration._atomic_write_json(
        migration.migration_state_path(data_dir),
        {
            "migration_id": "resume-s2a",
            "direction": "sqlite_to_arcade",
            "status": "running",
            "started_at": "2026-12-01T12:00:00+00:00",
            "target_namespace": "cairnmind_target",
            "source_db_path": str(custom_src.resolve()),
            "cutover_done": False,
            "completed_collections": [],
            "rows_copied": {},
        },
    )
    opened_source_paths: list[str | None] = []

    def fake_open(s_arg: Settings, *, backend: str, database: str | None = None, db_path: str | None = None):
        if backend == "sqlite":
            opened_source_paths.append(db_path)
            st = Store(s_arg.data_dir, backend="sqlite", settings=replace(s_arg, storage_backend="sqlite", db_path=db_path or ""))
            return st, st.settings
        raise RuntimeError("reached arcade open")

    monkeypatch.setattr(migration, "_open_store_for_backend", fake_open)
    monkeypatch.setattr(migration, "_check_arcade_server", lambda _s: (_ for _ in ()).throw(RuntimeError("reached arcade check")))

    with pytest.raises(RuntimeError, match="reached arcade check"):
        migration.migrate(Settings.load(data_dir, create=False), resume=True)

    assert opened_source_paths == [str(custom_src.resolve())]


def test_resolved_backend_keeps_connect_only_arcade_even_with_leftover_state_db(tmp_path: Path) -> None:
    """#671: unpinned connect-only installations stay 'arcade' even if data_dir/state.db exists."""
    data_dir = tmp_path / "connect-data"
    settings = Settings.load(data_dir, create=True)
    settings.arcade_connect_url = "https://db.example.invalid:2490"
    settings.knowledge_agent = "disabled"
    settings.save()
    (data_dir / "state.db").write_bytes(b"SQLite format 3\x00leftover")

    reloaded = Settings.load(data_dir, create=False)
    assert reloaded.storage_backend == ""
    assert resolved_backend(reloaded) == "arcade"


def test_team_snapshot_import_round_trips_into_subsequent_snapshot_and_backup_restore(tmp_path: Path) -> None:
    """#672: importing a team snapshot with omitted transcript, working_tree_ref, and stale_ref stays valid across snapshot/import/backup/restore."""
    store_a = _sqlite_store(tmp_path, name="store-a")
    store_b = _sqlite_store(tmp_path, name="store-b")
    store_c = _sqlite_store(tmp_path, name="store-c")
    try:
        repo_a = _init_repo(tmp_path / "repo-a")
        committed_file = repo_a / "committed.py"
        committed_file.write_text("COMMITTED = 1\n", encoding="utf-8", newline="\n")
        _git(repo_a, "add", "committed.py")
        _git(repo_a, "commit", "-qm", "committed")
        dirty_file = repo_a / "dirty.py"
        dirty_file.write_text("DIRTY = 2\n", encoding="utf-8", newline="\n")

        proj_a = store_a.add_project("portable-team", repo_a)
        pid = proj_a["id"]
        src_transcript = store_a.snapshot(pid, "transcript://sess-1", "Raw prompt text secret-free", "transcript")
        src_committed = store_a.snapshot(
            pid,
            str(committed_file.resolve()),
            "COMMITTED = 1\n",
            "code",
            {"root": str(repo_a.resolve()), "path": str(committed_file.resolve()), "relative_path": "committed.py"},
        )
        src_dirty = store_a.snapshot(
            pid,
            str(dirty_file.resolve()),
            "DIRTY = 2\n",
            "code",
            {"root": str(repo_a.resolve()), "path": str(dirty_file.resolve()), "relative_path": "dirty.py"},
        )
        store_a.remember(pid, {"kind": "fact", "key": "k-tr", "content": "Decision from transcript"}, [src_transcript["id"]])
        store_a.remember(pid, {"kind": "fact", "key": "k-com", "content": "Committed file note"}, [src_committed["id"]])
        store_a.remember(pid, {"kind": "fact", "key": "k-wt", "content": "Uncommitted file note"}, [src_dirty["id"]])

        mm_a = MemoryManager(store_a)
        s1 = mm_a.snapshot(pid, repo_a, profile="team", skip_uncommitted=True)

        # Recipient repo B does not have repo A's committed.py blob -> resolves as stale_ref.
        repo_b = _init_repo(tmp_path / "repo-b")
        (repo_b / "README.md").write_text("other\n", encoding="utf-8", newline="\n")
        _git(repo_b, "add", "README.md")
        _git(repo_b, "commit", "-qm", "init b")

        mm_b = MemoryManager(store_b)
        imp1 = mm_b.import_snapshot(s1["path"], repo_b)
        assert imp1["status"] == "imported"
        assert imp1.get("stale_refs")

        # Subsequent team snapshot superseding the omitted transcript + resolving committed.py locally
        # must preserve DB is_current=False and upgrade the stale_ref stub from team snapshot git_ref.
        src_transcript_v2 = store_a.snapshot(pid, "transcript://sess-1", "Turn 2 secret-free", "transcript")
        store_a.remember(pid, {"kind": "fact", "key": "k-tr-v2", "content": "Decision v2"}, [src_transcript_v2["id"]])
        _git(repo_b, "fetch", str(repo_a), "main")
        s1_v2 = mm_a.snapshot(pid, repo_a, profile="team", skip_uncommitted=True)
        imp_v2 = mm_b.import_snapshot(s1_v2["path"], repo_b)
        assert imp_v2["status"] == "imported"
        upgraded_com = store_b.find("sources", {"id": src_committed["id"]})[0]
        assert upgraded_com["content"] == "COMMITTED = 1\n"
        assert "portable_ref" not in (upgraded_com.get("metadata") or {})

        # Sync repo_b's HEAD with fetched commit before re-exporting a team snapshot from repo_b.
        _git(repo_b, "merge", "--allow-unrelated-histories", "FETCH_HEAD", "-qm", "sync")
        # Subsequent preview and backup/restore -> snapshot(profile='team') must succeed without competing-current errors.
        prev_b = mm_b.preview(pid, repo_b, profile="team")
        assert prev_b["status"] == "preview"

        backup_path = tmp_path / "bkp.json.gz"
        store_b.backup(backup_path)
        store_c.restore(backup_path)
        snap_c = MemoryManager(store_c).snapshot(pid, repo_b, profile="team")
        assert snap_c["status"] in {"created", "unchanged"}

        # Importing a later full snapshot containing hydrated content upgrades transcript stubs seamlessly.
        s2_full = mm_a.snapshot(pid, repo_a, profile="full", include_transcripts=True)
        imp_full = mm_b.import_snapshot(s2_full["path"], repo_b)
        assert imp_full["status"] == "imported"
        upgraded_tr = store_b.find("sources", {"id": src_transcript["id"]})[0]
        assert upgraded_tr["content"] == "Raw prompt text secret-free"
        assert upgraded_tr["is_current"] is False
        assert "portable_ref" not in (upgraded_tr.get("metadata") or {})
    finally:
        store_a.close()
        store_b.close()
        store_c.close()


def test_merge_snapshots_classifies_raw_transcripts_and_prefers_full_over_stubs(tmp_path: Path) -> None:
    """#673: merge_snapshots never stamps profile='team' onto raw-transcript/unprofiled merges and preserves inline content."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        (repo / "src.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "src.py")
        _git(repo, "commit", "-qm", "init")
        proj = store.add_project("merge-test", repo)
        pid = proj["id"]
        tr = store.snapshot(pid, "transcript://chat", "Raw chat log here", "transcript")
        store.remember(pid, {"kind": "fact", "key": "f-tr", "content": "Fact from chat"}, [tr["id"]])

        mm = MemoryManager(store)
        team_dir = tmp_path / "team_pkg"
        full_dir = tmp_path / "full_pkg"
        auto_dir = tmp_path / "auto_pkg"

        # Export auto (profile=None), team, and full manifests cleanly without removing tracked manifest between calls.
        mm.snapshot(pid, repo)
        pkg_dir = repo / ".memory" / "cairnmind"
        import shutil
        shutil.copytree(pkg_dir, auto_dir)

        mm.snapshot(pid, repo, profile="team")
        shutil.copytree(pkg_dir, team_dir)

        mm.snapshot(pid, repo, profile="full", include_transcripts=True)
        shutil.copytree(pkg_dir, full_dir)

        out_auto = merge_snapshots(auto_dir / "manifest.json", team_dir / "manifest.json", tmp_path / "merged_auto")
        assert out_auto["contains_transcripts"] is True
        assert out_auto["profile"] == "full"

        out_mixed = merge_snapshots(team_dir / "manifest.json", full_dir / "manifest.json", tmp_path / "merged_mixed")
        assert out_mixed["contains_transcripts"] is True
        assert out_mixed["profile"] == "full"
        merged_manifest = json.loads(Path(out_mixed["path"]).read_text(encoding="utf-8"))
        merged_sources = [
            json.loads((tmp_path / "merged_mixed" / desc["path"]).read_text(encoding="utf-8"))
            for desc in merged_manifest["objects"]["sources"]
        ]
        tr_merged = next(row for row in merged_sources if row["id"] == tr["id"])
        assert tr_merged["content"] == "Raw chat log here"
        assert tr_merged.get("evidence_type") != "transcript_ref_omitted"
    finally:
        store.close()


def test_snapshot_privacy_high_entropy_not_suppressed_by_file_scheme_in_text(tmp_path: Path) -> None:
    """#674: file:// prefix inside non-path or multiline strings cannot disable HIGH_ENTROPY detection."""
    rules = load_rules("")
    secret = "xK9mQp2vL8nR4wZ7yB3cF6hJ0dT5gN1q"
    payload = {
        "sources": [
            {
                "id": "src-path",
                "project_id": "proj-1",
                "kind": "code",
                "uri": (tmp_path / "tmp9q8w7e6r5t4y" / "src.py").resolve().as_uri(),
                "content": "pass",
                "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                "metadata": {},
                "is_current": False,
            }
        ],
        "records": [
            {
                "id": "rec-1",
                "project_id": "proj-1",
                "kind": "fact",
                "key": "k-file",
                "content": f"file:///tmp/x\n{secret}",
                "status": "proposed",
                "source_ids": ["src-path"],
                "metadata": {},
            }
        ],
        "record_revisions": [],
        "plans": [],
        "plan_revisions": [],
        "nodes": [],
        "edges": [],
        "check_runs": [],
    }
    hits, _ = scan_and_optionally_redact_payload(payload, rules, redact=False)
    assert any(h["table"] == "records" and h["field"] == "content" for h in hits)
    assert not any(h["table"] == "sources" and h["field"] == "uri" for h in hits)


def test_apply_snapshot_privacy_handles_file_uris_and_unmapped_file_sources(tmp_path: Path) -> None:
    """#675: file:// URIs inside root resolve for ignore/uncommitted checks and unmapped files cannot stay raw inline in team snapshots."""
    repo = _init_repo(tmp_path / "repo")
    (repo / ".cairnmindignore").write_text("ignored.txt\n", encoding="utf-8", newline="\n")
    (repo / "ignored.txt").write_text("secret note\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".cairnmindignore")
    _git(repo, "commit", "-qm", "init")

    ignored_uri_payload = {
        "sources": [
            {
                "id": "s-ign",
                "project_id": "p1",
                "kind": "document",
                "uri": (repo / "ignored.txt").resolve().as_uri(),
                "content": "secret note\n",
                "sha256": "0" * 64,
                "metadata": {},
                "is_current": True,
            }
        ],
        "records": [
            {
                "id": "r1",
                "project_id": "p1",
                "kind": "fact",
                "key": "k1",
                "content": "Cited ignored doc",
                "status": "proposed",
                "source_ids": ["s-ign"],
                "metadata": {},
            }
        ],
        "record_revisions": [],
        "plans": [],
        "plan_revisions": [],
        "nodes": [],
        "edges": [],
        "check_runs": [],
    }
    with pytest.raises(SnapshotPrivacyError, match="ignored"):
        apply_snapshot_privacy(ignored_uri_payload, repo, profile="team")

    unmapped_payload = {
        "sources": [
            {
                "id": "s-ext",
                "project_id": "p1",
                "kind": "code",
                "uri": "/outside/other/worktree/secret.py",
                "content": "EXTERNAL = 'raw inline code'\n",
                "sha256": "1" * 64,
                "metadata": {"path": "/outside/other/worktree/secret.py"},
                "is_current": True,
            }
        ],
        "records": [
            {
                "id": "r2",
                "project_id": "p1",
                "kind": "fact",
                "key": "k2",
                "content": "Cited external file",
                "status": "proposed",
                "source_ids": ["s-ext"],
                "metadata": {},
            }
        ],
        "record_revisions": [],
        "plans": [],
        "plan_revisions": [],
        "nodes": [],
        "edges": [],
        "check_runs": [],
    }
    with pytest.raises(SnapshotPrivacyError, match="uncommitted"):
        apply_snapshot_privacy(json.loads(json.dumps(unmapped_payload)), repo, profile="team")

    skipped_copy = json.loads(json.dumps(unmapped_payload))
    res = apply_snapshot_privacy(skipped_copy, repo, profile="team", skip_uncommitted=True)
    assert skipped_copy["sources"][0]["content"] == ""
    assert skipped_copy["sources"][0]["evidence_type"] == "working_tree_ref"
    assert res["skipped_uncommitted"] == ["/outside/other/worktree/secret.py"]

    # Synthetic non-file URI documents (e.g. manual://note with no path metadata) remain inline in team profile,
    # whereas unmapped file:// URIs outside root are blocked as uncommitted.
    manual_payload = json.loads(json.dumps(unmapped_payload))
    manual_payload["sources"][0]["kind"] = "document"
    manual_payload["sources"][0]["uri"] = "manual://note"
    manual_payload["sources"][0]["metadata"] = {}
    manual_payload["sources"][0]["content"] = "A note written inline"
    res_manual = apply_snapshot_privacy(manual_payload, repo, profile="team")
    assert res_manual["profile"] == "team"
    assert manual_payload["sources"][0]["content"] == "A note written inline"

    file_uri_outside = json.loads(json.dumps(manual_payload))
    file_uri_outside["sources"][0]["uri"] = (tmp_path / "outside" / "secret.py").resolve().as_uri()
    with pytest.raises(SnapshotPrivacyError, match="uncommitted"):
        apply_snapshot_privacy(file_uri_outside, repo, profile="team")


def test_ignore_matcher_preserves_leading_dot_paths(tmp_path: Path) -> None:
    """#676: IgnoreMatcher keeps leading dots on .secrets/... and ./-prefixed paths across callers."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        (repo / ".cairnmindignore").write_text(".secrets/\n.hidden.yaml\n", encoding="utf-8", newline="\n")
        (repo / ".secrets").mkdir()
        (repo / ".secrets" / "api_key.txt").write_text("KEY=123\n", encoding="utf-8", newline="\n")
        (repo / ".hidden.yaml").write_text("token: abc\n", encoding="utf-8", newline="\n")
        (repo / "ok.txt").write_text("safe\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".cairnmindignore", "ok.txt")
        _git(repo, "commit", "-qm", "init")

        matcher = IgnoreMatcher(repo)
        assert matcher.is_ignored(".secrets/api_key.txt") is True
        assert matcher.is_ignored("./.secrets/api_key.txt") is True
        assert matcher.is_ignored(".hidden.yaml") is True
        assert matcher.is_ignored("ok.txt") is False
        assert matcher.ignored_set([".secrets/api_key.txt", "./.hidden.yaml", "ok.txt"]) == {
            ".secrets/api_key.txt",
            "./.hidden.yaml",
        }

        proj = store.add_project("dot-ignore", repo)
        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=True)
        for path in (".secrets/api_key.txt", ".hidden.yaml"):
            with pytest.raises(HTTPException) as exc:
                adapter.file_context(path, 1, 5, proj["id"])
            assert exc.value.status_code == 403

        # audit_memory catches an ignored dot-file source even when present in a package.
        dot_src = store.snapshot(
            proj["id"],
            str((repo / ".secrets" / "api_key.txt").resolve()),
            "KEY=123\n",
            "document",
            {"root": str(repo.resolve()), "path": str((repo / ".secrets" / "api_key.txt").resolve()), "relative_path": ".secrets/api_key.txt"},
        )
        store.remember(proj["id"], {"kind": "fact", "key": "k-dot", "content": "Secret path"}, [dot_src["id"]])
        snap = MemoryManager(store).snapshot(proj["id"], repo)
        audit = audit_memory(snap["path"])
        assert any(f["code"] == "ignored_path" and f["path"] == ".secrets/api_key.txt" for f in audit["findings"])
    finally:
        store.close()


def test_knowledge_agent_historical_scoping_and_strict_tool_args(tmp_path: Path) -> None:
    """#677: records/record_history do not mark sources historical, invalid arg types fail, and historical citations report is_current=False."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        policy = repo / "policy.py"
        quote = 'POLICY_TOKEN = "initial_policy_value"'
        policy.write_text(quote + "\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "policy.py")
        _git(repo, "commit", "-qm", "init")

        proj = store.add_project("ka-scope", repo)
        pid = proj["id"]
        index_project(store, pid)
        src = next(s for s in store.find("sources", {"project_id": pid, "is_current": True}) if s["uri"].endswith("policy.py"))
        store.remember(pid, {"kind": "fact", "key": "pol", "content": "Policy fact"}, [src["id"]])

        # 1. read_source(current=None) must fail argument validation rather than silently skipping checks.
        agent = KnowledgeAgent(store, store.settings, _DummyOllama())
        with pytest.raises(ValueError, match="boolean"):
            asyncio.run(agent._tool("read_source", {"source_id": src["id"], "current": None}, pid, {}, worktree=str(repo)))

        # 2. records(include_history=True) must NOT poison initial evidence with _historical_requested=True.
        def call_records_then_final():
            return [
                {"tool_calls": [{"function": {"name": "records", "arguments": {"include_history": True}}}]},
                lambda _m, _t: (
                    policy.write_text('POLICY_TOKEN = "mutated_on_disk"\n', encoding="utf-8", newline="\n"),
                    {"content": json.dumps({"answer": "Still initial.", "citations": [{"source_id": src["id"], "quote": quote}], "unknowns": []})},
                )[1],
            ]

        res = asyncio.run(
            KnowledgeAgent(store, store.settings, _FakeModel(call_records_then_final())).ask(
                pid, "POLICY_TOKEN", worktree=str(repo)
            )
        )
        assert res["status"] == "partial"

        # 3. records(include_history=True) and record_history never set _historical_requested or expose unshown excerpts in _citation_catalog.
        policy.write_text(quote + "\n", encoding="utf-8", newline="\n")
        index_project(store, pid)
        evidence_only_ptr: dict = {}
        asyncio.run(agent._tool("records", {"include_history": True}, pid, evidence_only_ptr, worktree=str(repo)))
        assert not evidence_only_ptr[src["id"]].get("_historical_requested")
        assert agent._citation_catalog(pid, evidence_only_ptr, worktree=str(repo)) == []
        payload_bad_cite = json.dumps({
            "answer": "Cited historical version",
            "citations": [{"source_id": src["id"], "quote": quote}],
            "unknowns": [],
        })

        # 4. Explicit historical read_source(current=False) must record is_current=False on final cited source.
        evidence_hist: dict = {}
        asyncio.run(agent._tool("read_source", {"source_id": src["id"], "current": False}, pid, evidence_hist, worktree=str(repo)))
        assert evidence_hist[src["id"]].get("_historical_requested") is True
        final_ok, _ = agent._validate_final(payload_bad_cite, pid, evidence_hist, 0.0, worktree=str(repo))
        assert final_ok["status"] == "complete"
        assert final_ok["sources"][0]["is_current"] is False
    finally:
        store.close()


def test_pulse_fast_path_matches_validate_completion_on_reverted_dirty_runs_and_managed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#678: >500-file pulse fast path agrees with validate_completion on reverted dirty check runs and managed config edits."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        (repo / ".cairnmind").mkdir()
        (repo / ".cairnmind" / "checks.toml").write_text(
            f'[checks.unit]\nargv = {json.dumps([sys.executable, "-c", "print(\'ok\')"])}\n',
            encoding="utf-8",
            newline="\n",
        )
        (repo / "app.py").write_text("VAL = 1\n", encoding="utf-8", newline="\n")
        (repo / "AGENTS.md").write_text("# Instructions\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "init")

        proj = store.add_project("fast-equiv", repo)
        pid = proj["id"]
        src = store.snapshot(pid, "manual://t", "task src", "manual")
        task = store.remember(
            pid,
            {
                "kind": "task",
                "key": "t-equiv",
                "content": "Check fast path parity",
                "metadata": {"state": "in_progress", "requires_test": True, "required_profiles": ["unit"]},
            },
            [src["id"]],
        )

        # Frozen contract shape of capture_code_state() stays clean while check runs attach git_clean.
        assert "git_clean" not in capture_code_state(store, pid, worktree=repo)

        # Lower _SMALL_REPO_FILE_LIMIT to force fast-path evaluation.
        monkeypatch.setattr(pulse, "_SMALL_REPO_FILE_LIMIT", 0)

        # Case A: dirty tracked check run, then reverted cleanly via `git checkout -- app.py`.
        (repo / "app.py").write_text("VAL = 2\n", encoding="utf-8", newline="\n")
        dirty_run = run_check(store, store.settings, pid, "unit", task["id"], worktree=repo)
        assert dirty_run["passed"] is True and dirty_run["code_after"]["git_clean"] is False

        _git(repo, "checkout", "--", "app.py")
        reverted_pulse = pulse.run_pulse(store.settings, "fast-equiv", worktree=repo, store=store)
        assert task["id"] in reverted_pulse["stale_test_tasks"]
        assert reverted_pulse["would_block_done"] is True
        with pytest.raises(ValueError):
            validate_completion(store, store, pid, {**task, "_completion_worktree": str(repo)})

        # Case B: clean check run, followed by editing managed file AGENTS.md (must be stale, not false healthy).
        clean_run = run_check(store, store.settings, pid, "unit", task["id"], worktree=repo)
        assert clean_run["passed"] is True and clean_run["code_after"]["git_clean"] is True
        healthy = pulse.run_pulse(store.settings, "fast-equiv", worktree=repo, store=store)
        assert healthy["stale_test_tasks"] == []

        (repo / "AGENTS.md").write_text("# Edited instructions\n", encoding="utf-8", newline="\n")
        managed_pulse = pulse.run_pulse(store.settings, "fast-equiv", worktree=repo, store=store)
        assert task["id"] in managed_pulse["stale_test_tasks"]
        assert managed_pulse["would_block_done"] is True
        with pytest.raises(ValueError):
            validate_completion(store, store, pid, {**task, "_completion_worktree": str(repo)})
    finally:
        store.close()


def test_heal_snapshot_package_rejects_secret_ignored_moves_and_keeps_team_git_ref(tmp_path: Path) -> None:
    """#679: snapshot package healing blocks moves into .env/.cairnmindignore and preserves git_ref in team snapshots."""
    store = _sqlite_store(tmp_path)
    try:
        # 1. Moving source into .env must NOT heal/embed .env into snapshot package.
        repo = _init_repo(tmp_path / "repo")
        (repo / "src").mkdir()
        code = "def cfg() -> str:\n    return 'top-secret-db-token'\n"
        (repo / "src" / "cfg.py").write_text(code, encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "init")

        proj = store.add_project("heal-sec", repo)
        pid = proj["id"]
        index_project(store, pid)
        src = next(s for s in store.find("sources", {"project_id": pid, "is_current": True}) if s["uri"].endswith("cfg.py"))
        store.remember(
            pid,
            {
                "kind": "decision",
                "key": "cfg-quote",
                "content": "cfg returns token",
                "metadata": {"root": str(repo), "symbol": "cfg", "evidence": "return 'top-secret-db-token'"},
            },
            [src["id"]],
        )
        snap = MemoryManager(store).snapshot(pid, repo)
        manifest_path = Path(snap["path"])

        _git(repo, "mv", "src/cfg.py", ".env")
        _git(repo, "commit", "-qm", "move to secret .env")

        plan = plan_snapshot_healing(
            {
                "records": store.list_records(pid),
                "sources": store.find("sources", {"project_id": pid}),
            },
            repo,
        )
        assert all(a.outcome.status != "healed" for a in plan.actions)
        healed_sec = heal_snapshot_package(manifest_path, repo)
        assert healed_sec["healed"] == []

        # 2. Legitimate rename in a team-profile snapshot resolves git_ref and re-emits git_ref with content=''.
        repo_t = _init_repo(tmp_path / "repo-team")
        (repo_t / "src").mkdir()
        (repo_t / "src" / "old.py").write_text("def fn() -> int:\n    return 77\n", encoding="utf-8", newline="\n")
        _git(repo_t, "add", ".")
        _git(repo_t, "commit", "-qm", "init team")
        proj_t = store.add_project("heal-team", repo_t)
        pt_id = proj_t["id"]
        index_project(store, pt_id)
        src_t = next(s for s in store.find("sources", {"project_id": pt_id, "is_current": True}) if s["uri"].endswith("old.py"))
        store.remember(
            pt_id,
            {
                "kind": "decision",
                "key": "fn-team",
                "content": "fn returns 77",
                "metadata": {"root": str(repo_t), "symbol": "fn", "evidence": "return 77"},
            },
            [src_t["id"]],
        )
        team_snap = MemoryManager(store).snapshot(pt_id, repo_t, profile="team")
        team_manifest = Path(team_snap["path"])
        _git(repo_t, "mv", "src/old.py", "src/new.py")
        _git(repo_t, "commit", "-qm", "rename to new")

        res_team = heal_snapshot_package(team_manifest, repo_t)
        assert len(res_team["healed"]) == 1
        new_manifest_obj = json.loads(team_manifest.read_text(encoding="utf-8"))
        assert new_manifest_obj["profile"] == "team"
        src_objs = [
            json.loads((team_manifest.parent / desc["path"]).read_text(encoding="utf-8"))
            for desc in new_manifest_obj["objects"]["sources"]
        ]
        new_src = next(s for s in src_objs if s.get("file_path") == "src/new.py")
        assert new_src["evidence_type"] == "git_ref"
        assert new_src["content"] == ""
    finally:
        store.close()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks required")
def test_current_source_refuses_symlinked_excluded_or_memory_parent_directory(tmp_path: Path) -> None:
    """#680: replacing an indexed subdir with a symlink to .ssh/.git/.memory fails closed even on matching sha256."""
    from conftest import make_symlink_or_skip

    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        sub = repo / "sub"
        sub.mkdir()
        target = sub / "known_hosts"
        text = "host.example ssh-ed25519 AAAA\n"
        target.write_text(text, encoding="utf-8", newline="\n")
        (repo / ".ssh").mkdir()
        (repo / ".ssh" / "known_hosts").write_text(text, encoding="utf-8", newline="\n")

        proj = store.add_project("symlink-dir", repo)
        pid = proj["id"]
        src = store.snapshot(
            pid,
            str(target.resolve()),
            text,
            kind="document",
            metadata={"path": str(target.resolve()), "root": str(repo.resolve()), "relative_path": "sub/known_hosts"},
        )

        target.unlink()
        sub.rmdir()
        make_symlink_or_skip(sub, repo / ".ssh", target_is_directory=True)

        with pytest.raises(ValueError, match="outside registered roots or excluded"):
            current_source(store, src["id"])
    finally:
        store.close()
