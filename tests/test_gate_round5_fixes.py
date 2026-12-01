"""Regression tests for #454 release-gate Round 5 fixes (#663-#668)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.config import Settings
from cairnmind.memory import pulse
from cairnmind.memory.evidence import evidence_states
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_published_secrets import Rules
from cairnmind.memory.quote_healing import heal_project_quotes, heal_snapshot_package
from cairnmind.memory.scan import scan_diff
from cairnmind.memory.secret_mask import Masker
from cairnmind.memory.snapshot_privacy import (
    SnapshotPrivacyError,
    apply_snapshot_privacy,
    scan_and_optionally_redact_payload,
)
from cairnmind.memory.verification import capture_code_state, run_check, validate_completion
from cairnmind.pal.path_spelling import ignores_case
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.scip.ingest import current_source, index_project
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import scan_and_redact_payload


def _sqlite_store(tmp_path: Path, name: str = "data") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.knowledge_agent = "disabled"
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Round 5 Fixture")
    _git(root, "config", "user.email", "round5@example.invalid")
    return root


class _DummyOllama:
    async def models(self):
        return {"models": []}


def test_snapshot_privacy_scans_dict_keys_and_nested_structural_names(tmp_path: Path) -> None:
    """#663: scan_and_optionally_redact_payload and apply_snapshot_privacy scan dict keys and nested skip names."""
    registered = "registered_token_value_9876543210"
    gh_tok = "ghp_" + "aBcDeFgHiJ0123456789kLmNoPqRsTuVwXyZ"
    sk_tok = "sk-ant-" + "B" * 30
    rec = {
        "id": "rec-1",
        "project_id": "proj-1",
        "kind": "fact",
        "key": "k-1",
        "content": "Safe content.",
        "status": "proposed",
        "source_ids": [],
        "metadata": {
            gh_tok: "flag",
            "[REDACTED:github_token]": "literal-existing",
            "origin": sk_tok,
            "nested": {"id": registered},
        },
    }
    payload = {
        "sources": [],
        "records": [rec],
        "record_revisions": [{"id": "rec-1:1", "project_id": "proj-1", "record_id": "rec-1", "version": 1, "snapshot": rec}],
        "plans": [],
        "plan_revisions": [],
        "nodes": [],
        "edges": [],
        "check_runs": [],
    }
    rules = Rules(registered=(registered,))

    hits, counts = scan_and_optionally_redact_payload(payload, rules, redact=False)
    assert counts == {}
    assert len(hits) >= 6  # records + record_revisions for all 3 secrets

    with pytest.raises(SnapshotPrivacyError):
        apply_snapshot_privacy(
            payload,
            tmp_path,
            profile="team",
            redact=False,
        )

    redact_hits, red_counts = scan_and_optionally_redact_payload(payload, rules, redact=True)
    assert len(redact_hits) >= 6
    assert sum(red_counts.values()) >= 6
    exported_rec = payload["records"][0]
    exported_rev = payload["record_revisions"][0]["snapshot"]
    for obj in (exported_rec, exported_rev):
        serialized = json.dumps(obj)
        assert gh_tok not in serialized
        assert sk_tok not in serialized
        assert registered not in serialized
        assert "flag" in obj["metadata"].values()
        assert "literal-existing" in obj["metadata"].values()
        assert obj["id"] == "rec-1"
        assert obj["kind"] == "fact"
        assert obj["status"] == "proposed"


def test_ui_schemas_redacts_unclosed_pem_extended_bearer_and_dict_keys() -> None:
    """#664: scan_and_redact_payload scrubs unclosed PEM bodies, extended bearer tokens, and dict keys."""
    pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    pem_body = "MIIEpAIBAAKCAQEA7VTestSecretKeyBody1234567890"
    bearer = "Bearer " + "abcdefghij1234567890abcd/RestOfSecretToken+123="
    gh_key = "ghp_" + "Z" * 30
    reg = "custom_registered_secret_xyz123"

    payload = {
        "pem": f"header:\n{pem_header}\n{pem_body}\nafter line",
        "auth": f"Authorization: {bearer}",
        "nested": {gh_key: reg, "[REDACTED:generic_api_token]": "literal-ui-tag"},
    }
    clean, gate = scan_and_redact_payload(payload, masker=Masker([reg]))
    assert gate["status"] == "REDACTED"
    serialized = json.dumps(clean)
    assert pem_body not in serialized
    assert "RestOfSecretToken" not in serialized
    assert gh_key not in serialized
    assert reg not in serialized
    assert len(clean["nested"]) == 2
    assert "literal-ui-tag" in clean["nested"].values()
    assert "after line" in clean["pem"]
    assert "[REDACTED:" in clean["pem"]
    assert "[REDACTED:" in clean["auth"]


def test_ignore_matcher_and_file_context_respect_on_disk_casing(tmp_path: Path) -> None:
    """#665: mixed-case paths cannot bypass excluded_directory or .cairnmindignore on case-insensitive disks."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        (repo / "src").mkdir()
        (repo / "src" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / ".cairnmindignore").write_text("secrets/\n", encoding="utf-8")
        (repo / "secrets").mkdir()
        (repo / "secrets" / "token.txt").write_text("TOP_SECRET\n", encoding="utf-8")
        (repo / "venv").mkdir()
        (repo / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        _git(repo, "add", "src/main.py", ".cairnmindignore")
        _git(repo, "commit", "-qm", "init")

        proj = store.add_project("case-app", repo)
        adapter = LiveUiAdapter(store, store.settings, UiEventBus(), read_only=True)

        ok = adapter.file_context("src/main.py", 1, 5, proj["id"])
        assert ok["lines"][0]["text"] == "VALUE = 1"

        for blocked in ("venv/pyvenv.cfg", "secrets/token.txt"):
            with pytest.raises(HTTPException) as exc:
                adapter.file_context(blocked, 1, 5, proj["id"])
            assert exc.value.status_code == 403

        if ignores_case(repo):
            matcher = IgnoreMatcher(repo)
            assert matcher.is_ignored("SECRETS/token.txt") is True
            for mixed in ("VENV/pyvenv.cfg", "SECRETS/token.txt"):
                with pytest.raises(HTTPException) as exc:
                    adapter.file_context(mixed, 1, 5, proj["id"])
                assert exc.value.status_code == 403
    finally:
        store.close()


def test_quote_healing_refreshes_symbol_anchor_after_file_rename(tmp_path: Path) -> None:
    """#666: healing a renamed file updates symbol_anchor.path so evidence_states stays anchored and scan_diff tracks edits."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        (repo / "src").mkdir()
        src_code = (
            "def helper() -> int:\n"
            "    return 41 + 1\n"
        )
        (repo / "src" / "old.py").write_text(src_code, encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "initial")

        proj = store.add_project("heal-anchor", repo)
        pid = proj["id"]
        index_project(store, pid)
        old_src = next(s for s in store.find("sources", {"project_id": pid, "is_current": True}) if s["uri"].endswith("old.py"))
        rec = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "helper-val",
                "content": "helper returns 42",
                "metadata": {"root": str(repo), "symbol": "helper", "evidence": "return 41 + 1"},
            },
            [old_src["id"]],
        )
        assert rec["metadata"]["symbol_anchor"]["path"] == "src/old.py"

        _git(repo, "mv", "src/old.py", "src/new.py")
        _git(repo, "commit", "-qm", "rename old -> new")

        heal_res = heal_project_quotes(store, pid, worktree=repo)
        assert len(heal_res["healed"]) == 1

        healed_rec = next(r for r in store.list_records(pid) if r["id"] == rec["id"])
        assert healed_rec["metadata"]["quote_ref"]["path"] == "src/new.py"
        assert healed_rec["metadata"]["symbol_anchor"]["path"] == "src/new.py"

        states = evidence_states(store, pid, [healed_rec])
        assert states[rec["id"]]["evidence_state"] == "anchored"
        assert states[rec["id"]]["symbol_state"] == "unchanged"

        # A subsequent modification to helper in src/new.py must be caught by scan_diff.
        (repo / "src" / "new.py").write_text("def helper() -> int:\n    return 99\n", encoding="utf-8")
        diff_report = scan_diff(store, pid, "HEAD", worktree=repo)
        assert any(item["id"] == rec["id"] for item in diff_report["records"])

        # Snapshot package healing across rename also updates symbol_anchor.path.
        snap_store = _sqlite_store(tmp_path, name="snap-data")
        try:
            snap_repo = _init_repo(tmp_path / "snap-repo")
            (snap_repo / "src").mkdir()
            (snap_repo / "src" / "old.py").write_text(src_code, encoding="utf-8")
            _git(snap_repo, "add", ".")
            _git(snap_repo, "commit", "-qm", "snap v1")
            snap_proj = snap_store.add_project("heal-pkg", snap_repo)
            spid = snap_proj["id"]
            index_project(snap_store, spid)
            snap_src = next(
                s for s in snap_store.find("sources", {"project_id": spid, "is_current": True}) if s["uri"].endswith("old.py")
            )
            snap_store.remember(
                spid,
                {
                    "kind": "decision",
                    "key": "helper-val-pkg",
                    "content": "helper returns 42",
                    "metadata": {"root": str(snap_repo), "symbol": "helper", "evidence": "return 41 + 1"},
                },
                [snap_src["id"]],
            )
            MemoryManager(snap_store).snapshot(spid, snap_repo)
            manifest_path = snap_repo / ".memory" / "cairnmind" / "manifest.json"
            _git(snap_repo, "mv", "src/old.py", "src/new.py")
            _git(snap_repo, "commit", "-qm", "snap rename")
            res_pkg = heal_snapshot_package(manifest_path, snap_repo)
            assert len(res_pkg["healed"]) == 1
            healed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            rec_obj = json.loads((manifest_path.parent / healed_manifest["objects"]["records"][0]["path"]).read_text("utf-8"))
            assert rec_obj["metadata"]["symbol_anchor"]["path"] == "src/new.py"
        finally:
            snap_store.close()
    finally:
        store.close()


def test_current_source_verifies_file_kind_sources_against_disk(tmp_path: Path) -> None:
    """#667: current_source verifies kind='file' sources against disk instead of returning stale content."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "repo")
        target = repo / "notes.custom"
        target.write_text("version 1\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "notes.custom")
        _git(repo, "commit", "-qm", "init notes")

        proj = store.add_project("file-kind", repo)
        pid = proj["id"]
        src = store.snapshot(
            pid,
            str(target.resolve()),
            "version 1\n",
            kind="file",
            metadata={"path": str(target.resolve()), "root": str(repo.resolve()), "relative_path": "notes.custom"},
        )

        # Modify on disk: current_source refreshes kind='file' via index_project instead of returning stale content.
        target.write_text("version 2 changed\n", encoding="utf-8", newline="\n")
        refreshed = current_source(store, src["id"])
        assert refreshed["is_current"] is True
        assert refreshed["content"] == "version 2 changed\n"

        agent = KnowledgeAgent(store, store.settings, _DummyOllama())
        got = agent._source(src["id"], pid, {}, worktree=str(repo), current=True)
        assert got["content"] == "version 2 changed\n"

        # Ignore the file and modify again: index_project skips it, so current_source warns stale and _source fails closed.
        (repo / ".cairnmindignore").write_text("notes.custom\n", encoding="utf-8", newline="\n")
        target.write_text("version 3 ignored\n", encoding="utf-8", newline="\n")
        stale = current_source(store, refreshed["id"])
        assert stale["is_current"] is False
        assert "no longer indexed" in stale.get("freshness_warning", "").lower()

        with pytest.raises(ValueError, match="deleted or cannot be verified"):
            agent._source(refreshed["id"], pid, {}, worktree=str(repo), current=True)

        # Delete on disk: current_source marks deleted and deactivated.
        target.unlink()
        deleted = current_source(store, refreshed["id"])
        assert deleted["is_current"] is False
        assert deleted.get("deleted") is True
    finally:
        store.close()


def test_pulse_checks_extra_inputs_even_when_tracked_files_exceed_fast_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#668: pulse evaluates profile extra_inputs on >500-file repos when gitignored extra inputs change."""
    store = _sqlite_store(tmp_path)
    try:
        repo = _init_repo(tmp_path / "mono")
        (repo / ".gitignore").write_text(".env.test\n", encoding="utf-8")
        (repo / ".cairnmind").mkdir()
        (repo / ".cairnmind" / "checks.toml").write_text(
            f'[checks.unit]\nargv = {json.dumps([sys.executable, "-c", "print(\'ok\')"])}\nextra_inputs = [".env.test"]\n',
            encoding="utf-8",
            newline="\n",
        )
        (repo / ".env.test").write_text("MODE=v1\n", encoding="utf-8")
        for idx in range(510):
            (repo / f"f_{idx:03d}.txt").write_text(f"{idx}\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "seed 510 files")

        proj = store.add_project("mono-extra", repo)
        pid = proj["id"]
        task_src = store.snapshot(pid, "manual://task-extra", "task source", "manual")
        task = store.remember(
            pid,
            {
                "kind": "task",
                "key": "extra-task",
                "content": "Verify gitignored extra_inputs in large repo",
                "metadata": {"state": "in_progress", "requires_test": True, "required_profiles": ["unit"]},
            },
            [task_src["id"]],
        )

        # Lower _SMALL_REPO_FILE_LIMIT below 510 explicitly to exercise the >500 fast-path gate too.
        monkeypatch.setattr(pulse, "_SMALL_REPO_FILE_LIMIT", 500)
        run_res = run_check(store, store.settings, pid, "unit", task["id"], worktree=repo)
        assert run_res["passed"] is True

        healthy = pulse.run_pulse(store.settings, "mono-extra", worktree=repo, store=store)
        assert healthy["stale_test_tasks"] == []
        assert pulse.exit_code_for_pulse(healthy, strict=True) == 0

        # Mutate the gitignored extra input: git status remains clean, yet both validation and pulse must mark stale.
        (repo / ".env.test").write_text("MODE=v2\n", encoding="utf-8")
        assert _git(repo, "status", "--porcelain") == ""

        cap = capture_code_state(store, pid, repo, extra_inputs=[".env.test"])
        assert cap["status"] == "fresh"
        with pytest.raises(ValueError):
            validate_completion(store, store, pid, {**task, "_completion_worktree": str(repo)})

        drifted = pulse.run_pulse(store.settings, "mono-extra", worktree=repo, store=store)
        assert task["id"] in drifted["stale_test_tasks"]
        assert pulse.exit_code_for_pulse(drifted, strict=True) == 1
    finally:
        store.close()
