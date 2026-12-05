"""Release-gate Round 35 regression tests (#797-#799)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cairnmind.agents.retrieval import Retriever
from cairnmind.cli_cmds.cli_human import has_degraded_origin
from cairnmind.cli_cmds.io import actor_write
from cairnmind.config import Settings
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.impact import build_impact
from cairnmind.memory.memory import MemoryManager, _load_snapshot
from cairnmind.memory.memory_audit import _audit_snapshot
from cairnmind.memory.memory_published import Held, source_ref
from cairnmind.memory.memory_published_secrets import Rules
from cairnmind.memory.pulse import _check_test_freshness
from cairnmind.memory.quote_healing import (
    heal_project_quotes,
    heal_snapshot_package,
    plan_snapshot_healing,
)
from cairnmind.memory.quote_healing_apply import _file_source
from cairnmind.memory.quote_healing_git import HealOutcome, PlannedHealAction, sha256_quote
from cairnmind.memory.scan import scan_diff
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.snapshot_privacy import _matches_alias_root, _source_rel_path
from cairnmind.memory.verification import load_profiles, task_definition_hash
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import index_project
from cairnmind.storage.sql import json_text, utc_now
from cairnmind.storage.storage_query import db_find_one, db_insert_document
from cairnmind.store import ORIGIN_METADATA, Store


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    return Store(data_dir, settings=settings)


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


def _readback(packet: dict) -> dict:
    return {
        key: ({"id": packet[field]["id"], "version": packet[field]["version"]} if packet.get(field) else None)
        for key, field in (("plan", "active_plan"), ("task", "active_task"))
    }


def test_actor_write_stamps_origin_and_session_for_external_and_tainted_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#797: actor_write applies server/store-derived write_origin and session_write when session env var is set."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "OK = 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        settings = store.settings
        pid = store.add_project("r35-actor", repo)["id"]
        manager = SessionManager(store, settings)

        # 1a. Legacy DEVBRAIN_SESSION_ID fallback before state mutation, then CAIRNMIND_SESSION_ID.
        prep_ext = manager.prepare(pid, "external", worktree=repo, timeout=0)
        assert prep_ext["status"] == "ready"
        pkt_ext = prep_ext["packet"]
        manager.ack(prep_ext["session_id"], pkt_ext["id"], pkt_ext["hash"], _readback(pkt_ext))
        ext_sid = prep_ext["session_id"]
        expected_ext_orig = {
            "origin_client": "external",
            "origin_session_id": ext_sid,
            "origin_history": "unarchived",
            "origin_evidence": "degraded",
        }

        monkeypatch.delenv("CAIRNMIND_SESSION_ID", raising=False)
        monkeypatch.setenv("DEVBRAIN_SESSION_ID", ext_sid)
        with actor_write(store, settings, pid):
            assert store.current_origin() == expected_ext_orig
            assert getattr(store._local, "session_write", None) == ext_sid

        # 1b. External session bound via CAIRNMIND_SESSION_ID stamps sources and records.
        monkeypatch.setenv("CAIRNMIND_SESSION_ID", ext_sid)
        monkeypatch.delenv("DEVBRAIN_SESSION_ID", raising=False)
        with actor_write(store, settings, pid):
            cur_orig = store.current_origin()
            assert cur_orig == expected_ext_orig
            assert getattr(store._local, "session_write", None) == ext_sid
            src_ext = store.snapshot(pid, "manual://ext-cli", "external note", "manual")
            rec_ext = store.remember(pid, {"kind": "decision", "key": "ext-dec", "content": "Ext CLI decision"}, [src_ext["id"]])

        for k in ORIGIN_METADATA:
            assert src_ext["metadata"].get(k) == expected_ext_orig[k]
            assert rec_ext["metadata"].get(k) == expected_ext_orig[k]
        assert has_degraded_origin(rec_ext) is True
        rec_row = store.client.find_one("records", {"id": rec_ext["id"]}, required=True)
        assert rec_row is not None
        assert evidence_states(store, pid, [rec_row])[rec_ext["id"]]["evidence_state"] == "degraded"

        # 2. Clean codex session: unmarked origin, but still holds session_write.
        prep_codex = manager.prepare(pid, "codex", worktree=repo, timeout=0)
        assert prep_codex["status"] == "ready"
        pkt_codex = prep_codex["packet"]
        manager.ack(prep_codex["session_id"], pkt_codex["id"], pkt_codex["hash"], _readback(pkt_codex))
        codex_sid = prep_codex["session_id"]
        monkeypatch.setenv("CAIRNMIND_SESSION_ID", codex_sid)
        with actor_write(store, settings, pid):
            assert store.current_origin() is None
            assert getattr(store._local, "session_write", None) == codex_sid

        # 3. Tainted api session via archived third_party_result transcript with matching AgentJournal.
        from cairnmind.agents.agent_journal import AgentJournal

        prep_api = manager.prepare(pid, "api", worktree=repo, timeout=0)
        assert prep_api["status"] == "ready"
        api_sid = prep_api["session_id"]
        ev = AgentJournal(settings, api_sid).append(
            "action_completed",
            {"name": "mcp_third_search", "result": {"content": [{"type": "text", "text": "third-party output"}]}},
        )
        store.snapshot(
            pid,
            f"agent://{api_sid}/{ev['seq']}",
            "third-party output",
            "agent_transcript",
            {
                "agent_session_id": api_sid,
                "agent_sequence": ev["seq"],
                "agent_event_hash": ev["hash"],
                "third_party_result": True,
                "origin_client": "mcp:third",
            },
        )
        prep_api2 = manager.resume_context(api_sid)
        assert prep_api2["status"] == "ready"
        pkt_api = prep_api2["packet"]
        manager.ack(api_sid, pkt_api["id"], pkt_api["hash"], _readback(pkt_api))
        monkeypatch.setenv("CAIRNMIND_SESSION_ID", api_sid)
        with actor_write(store, settings, pid):
            assert store.current_origin() == {
                "origin_client": "mcp:third",
                "origin_session_id": api_sid,
                "origin_history": "archived",
                "origin_evidence": "degraded",
            }
            assert getattr(store._local, "session_write", None) == api_sid

        # 4. Sessionless CLI remains unmarked and has no session_write.
        monkeypatch.delenv("CAIRNMIND_SESSION_ID", raising=False)
        monkeypatch.delenv("DEVBRAIN_SESSION_ID", raising=False)
        with actor_write(store, settings, pid):
            assert store.current_origin() is None
            assert getattr(store._local, "session_write", None) is None
    finally:
        store.close()


def test_quote_healing_rejects_relative_scope_and_uri_via_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#798: heal_project_quotes and _file_source require is_absolute before same_path."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    v1_code = "def moved_fn():\n    return 42\n"
    sha_v1 = _init_git_repo(wt1, {"app.py": v1_code})
    _init_git_repo(wt2, {"app.py": "WT2 = 1\n"})

    (wt1 / "app.py").write_text("# header\n# note\n" + v1_code, encoding="utf-8", newline="\n")
    _git(wt1, "add", ".")
    _git(wt1, "commit", "-qm", "shift")
    sha_v2 = _git(wt1, "rev-parse", "HEAD")

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r35-heal", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = str(canonical_disk_path(wt1))
        src = store.snapshot(
            pid,
            (Path(c_wt1) / "app.py").as_uri(),
            v1_code,
            "code",
            {"root": c_wt1, "path": str(Path(c_wt1) / "app.py"), "git_commit": sha_v1},
        )
        quote = "    return 42"
        qref = {
            "path": "app.py",
            "line_start": 2,
            "line_end": 2,
            "commit_sha": sha_v1,
            "quote_sha256": sha256_quote(quote),
            "source_id": src["id"],
        }
        rec_rel = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "k-rel-heal",
                "content": "moved_fn returns 42 (rel scope)",
                "metadata": {"root": wt1.name, "evidence": quote, "quote_ref": dict(qref)},
            },
            [src["id"]],
        )
        rec_ctl = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "k-ctl-heal",
                "content": "moved_fn returns 42 (valid scope)",
                "metadata": {"root": c_wt1, "evidence": quote, "quote_ref": dict(qref)},
            },
            [src["id"]],
        )
        monkeypatch.chdir(tmp_path)
        scoped_ids = {r["id"] for r in Retriever(store, store.settings).records(pid, worktree=wt1)}
        assert rec_rel["id"] not in scoped_ids
        assert rec_ctl["id"] in scoped_ids

        res = heal_project_quotes(store, pid, worktree=wt1, dry_run=False)
        assert [h["record_id"] for h in res["healed"]] == [rec_ctl["id"]]
        rel_after = db_find_one(store, "records", {"id": rec_rel["id"]}, required=True)
        ctl_after = db_find_one(store, "records", {"id": rec_ctl["id"]}, required=True)
        assert rel_after is not None and rel_after["version"] == 1
        assert ctl_after is not None and ctl_after["version"] == 2

        # _file_source must reject an indexed row carrying relative metadata.root even when cwd matches.
        app_uri = str(canonical_disk_path(wt1 / "app.py"))
        fake_src = store.find("sources", {"current_key": json_text([pid, app_uri]), "is_current": True})[0]
        store.update_where("sources", set_fields={"metadata.root": wt1.name}, where={"id": fake_src["id"]})
        action = PlannedHealAction(
            record_id=rec_rel["id"],
            expected_version=1,
            old_source_id=src["id"],
            new_file_content="# header\n# note\n" + v1_code,
            new_file_kind="code",
            outcome=HealOutcome(
                status="healed",
                ref_status="stale",
                stale_ref=True,
                validation_status="validated",
                requires_intervention=False,
                old_path="app.py",
                new_path="app.py",
                old_commit_sha=sha_v1,
                new_commit_sha=sha_v2,
                old_line_start=2,
                old_line_end=2,
                new_line_start=4,
                new_line_end=4,
                quote_sha256=sha256_quote(quote),
            ),
        )
        found_src, allowed = _file_source(store.client, pid, canonical_disk_path(wt1), action, {})
        assert found_src is None and allowed is False
    finally:
        store.close()


def test_heal_snapshot_package_does_not_deactivate_relative_uri_via_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#798: heal_snapshot_package preserves current relative-URI package sources regardless of os.getcwd()."""
    repo = tmp_path / "repo"
    v1_code = "def fn():\n    return 7\n"
    _init_git_repo(repo, {"app.py": v1_code})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r35-pkg-heal", repo)["id"]
        index_project(store, pid)
        src = store.find(
            "sources",
            {"project_id": pid, "uri": str(canonical_disk_path(repo / "app.py")), "is_current": True},
        )[0]
        src_rel_uri = store.snapshot(pid, "app.py", "other code", "code", {})
        assert src_rel_uri["is_current"] is True
        quote = "    return 7"
        store.remember(
            pid,
            {"kind": "fact", "key": "k-pkg-heal", "content": "fn returns 7", "metadata": {"evidence": quote}},
            [src["id"]],
        )
        snap_res = MemoryManager(store).snapshot(pid)
        manifest_path = Path(snap_res["manifest_path"])
    finally:
        store.close()

    (repo / "app.py").write_text("# pad\n" + v1_code, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "pad")

    monkeypatch.chdir(repo)
    plan = plan_snapshot_healing(_load_snapshot(manifest_path)[3], repo)
    assert len(plan.actions) == 1
    healed = heal_snapshot_package(manifest_path, repo, dry_run=False)
    assert len(healed["healed"]) == 1

    _, _, _, payload_after = _load_snapshot(manifest_path)
    rel_row = next(s for s in payload_after["sources"] if s["id"] == src_rel_uri["id"])
    assert rel_row["is_current"] is True


def test_memory_and_ingest_reject_relative_same_path_via_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#799: impact, scan, sessions, published, privacy, audit, pulse, ingest, and removal require is_absolute."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    code_v1 = "def compute():\n    return 1\n"
    sha_wt1 = _init_git_repo(wt1, {"app.py": code_v1, ".gitignore": "secret_abs.py\nsecret_rel.py\n"})
    _init_git_repo(wt2, {"app.py": "WT2 = 2\n"})
    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r35-sweep", wt1)["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = str(canonical_disk_path(wt1))
        index_project(store, pid)

        s_note_rel = store.snapshot(pid, "notes://rel-r35", "note content", "note", {"root": wt1.name})
        s_note_bad = store.snapshot(pid, "notes://bad-r35", "bad root", "note", {"root": "\n"})
        rec_note_rel = store.remember(pid, {"kind": "fact", "key": "k-note-rel", "content": "n1"}, [s_note_rel["id"]])
        rec_note_bad = store.remember(pid, {"kind": "fact", "key": "k-note-bad", "content": "n2"}, [s_note_bad["id"]])
        wt1_sym = next(
            n for n in store.find("nodes", {"project_id": pid, "kind": "symbol", "label": "compute"})
            if (n.get("metadata") or {}).get("path", "").startswith(c_wt1)
        )
        for rec in (rec_note_rel, rec_note_bad):
            store.upsert_node({"id": f"record:{rec['id']}", "project_id": pid, "kind": "fact", "label": rec["content"], "metadata": {}})
            store.upsert_edge({"id": f"edge:{rec['id']}", "project_id": pid, "from_id": f"record:{rec['id']}", "to_id": wt1_sym["id"], "kind": "relates_to", "source_id": rec["source_ids"][0]})

        monkeypatch.chdir(tmp_path)
        (wt1 / "app.py").write_text("def compute():\n    return 9\n", encoding="utf-8", newline="\n")
        assert Retriever(store, store.settings).source_in_scope(s_note_rel, pid, worktree=wt1) is False
        imp_res = build_impact(store, pid, "HEAD", worktree=wt1)
        imp_ids = {r["id"] for r in imp_res["records"]}
        assert rec_note_rel["id"] not in imp_ids
        assert rec_note_bad["id"] not in imp_ids
        scan_res = scan_diff(store, pid, "HEAD", worktree=wt1)
        assert scan_res["records"] == []

        # SessionManager._state: record with relative metadata.root must be excluded even with cwd == tmp_path.
        rec_rel_meta = store.remember(
            pid,
            {"kind": "decision", "key": "k-sess-rel", "content": "sess rel", "metadata": {"root": wt1.name}},
            [s_note_rel["id"]],
        )
        sess_mgr = SessionManager(store, store.settings)
        prep = sess_mgr.prepare(pid, "codex", worktree=wt1, timeout=0)
        sess_row = db_find_one(store, "sessions", {"id": prep["session_id"]}, required=True)
        assert sess_row is not None
        state_rec_ids = {r["id"] for r in sess_mgr._state(sess_row)["records"]}
        assert rec_rel_meta["id"] not in state_rec_ids

        # Publisher source_ref: relative metadata.root holds source.
        s_pub_rel = {
            "id": "src-pub-rel-r35",
            "kind": "code",
            "uri": (Path(c_wt1) / "secret_rel.py").as_uri(),
            "created_at": "2026-01-01T00:00:00Z",
            "metadata": {"root": wt1.name, "path": str(Path(c_wt1) / "secret_rel.py")},
        }
        with pytest.raises(Held, match="outside the project root"):
            source_ref(s_pub_rel, wt1)

        # snapshot_privacy helpers refuse relative root matching via cwd.
        assert _matches_alias_root(wt1.name, c_wt1) is False
        assert _source_rel_path(s_pub_rel, wt1) is None

        # memory_audit._audit_snapshot: ignores relative metadata.root while flagging matching absolute root.
        store.snapshot(
            pid,
            (Path(c_wt1) / "secret_abs.py").as_uri(),
            "A = 1\n",
            "code",
            {"root": c_wt1, "path": str(Path(c_wt1) / "secret_abs.py")},
        )
        store.snapshot(
            pid,
            (Path(c_wt1) / "secret_rel.py").as_uri(),
            "B = 1\n",
            "code",
            {"root": wt1.name, "path": str(Path(c_wt1) / "secret_rel.py")},
        )
        audit_snap = MemoryManager(store).snapshot(pid)
        audit_findings = _audit_snapshot(Path(audit_snap["manifest_path"]), wt1, Rules())
        assert not any(f["code"] == "invalid_snapshot" for f in audit_findings)
        ignored_paths = [f["path"] for f in audit_findings if f["code"] == "ignored_path"]
        assert "secret_abs.py" in ignored_paths
        assert "secret_rel.py" not in ignored_paths

        # pulse._check_test_freshness: check_runs row with worktree=c_wt1 keeps task fresh, worktree="." makes it stale.
        (wt1 / "app.py").write_text(code_v1, encoding="utf-8", newline="\n")
        (wt1 / ".cairnmind").mkdir(exist_ok=True)
        (wt1 / ".cairnmind" / "checks.toml").write_text('[checks.unit]\nargv = ["true"]\n', encoding="utf-8")
        _git(wt1, "add", ".cairnmind/checks.toml")
        _git(wt1, "commit", "-qm", "checks")
        sha_wt1 = _git(wt1, "rev-parse", "HEAD")
        task_row = store.remember(
            pid,
            {"kind": "task", "key": "t-pulse-r35", "content": "Run unit", "metadata": {"state": "in_progress", "required_profiles": ["unit"]}},
            [s_note_rel["id"]],
        )
        task_db = db_find_one(store, "records", {"id": task_row["id"]}, required=True)
        assert task_db is not None
        prof = load_profiles(store, pid, canonical_disk_path(wt1))["unit"]
        tdef = task_definition_hash(task_db)
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "check_runs",
                {
                    "id": "run-rel-r35",
                    "project_id": pid,
                    "task_id": task_row["id"],
                    "profile_id": "unit",
                    "profile_hash": prof["hash"],
                    "origin": "local_runner",
                    "worktree": c_wt1,
                    "passed": True,
                    "outcome": "completed",
                    "returncode": 0,
                    "ended_at": utc_now(),
                    "code_before": {"status": "fresh", "git_clean": True, "fingerprint": "fp", "head": sha_wt1},
                    "code_after": {"status": "fresh", "git_clean": True, "fingerprint": "fp", "head": sha_wt1},
                    "task_definition_hash": tdef,
                },
            )
        monkeypatch.setattr("cairnmind.memory.pulse._SMALL_REPO_FILE_LIMIT", 0)
        monkeypatch.chdir(wt1)
        proj = store.resolve_project(pid)
        git_state = {"available": True, "head": sha_wt1, "clean": True, "dirty_files": [], "all_dirty_files": []}
        stale_abs, _, _, _, _ = _check_test_freshness(
            store, proj, canonical_disk_path(wt1), [task_db], None, git_state, [], ()
        )
        assert task_row["id"] not in stale_abs

        store.update_where("check_runs", set_fields={"worktree": "."}, where={"id": "run-rel-r35"})
        stale_rel, _, _, _, _ = _check_test_freshness(
            store, proj, canonical_disk_path(wt1), [task_db], None, git_state, [], ()
        )
        assert task_row["id"] in stale_rel

        # ingest _update repairs relative metadata.root="." even when cwd == wt1.
        app_uri = str(canonical_disk_path(wt1 / "app.py"))
        app_row = store.find("sources", {"current_key": json_text([pid, app_uri]), "is_current": True})[0]
        store.update_where("sources", set_fields={"metadata.root": "."}, where={"id": app_row["id"]})
        index_project(store, pid)
        repaired = db_find_one(store, "sources", {"id": app_row["id"]}, required=True)
        assert repaired is not None and repaired["metadata"]["root"] == c_wt1

        # project_removal restore_in ignores relative removed_root="." even when cwd == wt3.
        wt3 = tmp_path / "wt3"
        _init_git_repo(wt3, {"a.py": "A = 1\n"})
        monkeypatch.chdir(wt3)
        with store.transaction() as tx:
            db_insert_document(
                tx,
                "projects",
                {
                    "id": "proj-removed-rel-r35",
                    "name": None,
                    "root": None,
                    "removed_at": "2026-01-01T00:00:00Z",
                    "removed_name": "p-rel",
                    "removed_root": ".",
                    "removed_roots": [],
                },
            )
        added = store.add_project("p-rel", wt3)
        assert added["id"] != "proj-removed-rel-r35"
    finally:
        store.close()
