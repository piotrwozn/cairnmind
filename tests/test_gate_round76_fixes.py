"""Regression tests for Round 76 hardening (#862)."""
from __future__ import annotations

import os
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, cast

import pytest
from textual.widgets import Button, DataTable, Input, Select, TabbedContent
from typer.testing import CliRunner

from cairnmind import config
from cairnmind.cli import app
from cairnmind.cli_cmds import io as io_cmd
from cairnmind.config import Settings
from cairnmind.memory import (
    memory_audit,
    memory_published_check,
    memory_published_release,
    quote_healing,
    scan,
)
from cairnmind.memory.memory_published_release import SecretsRefused
from cairnmind.memory.memory_published_secrets import SecretRulesError
from cairnmind.memory.symbol_anchor import resolve_symbol_anchor
from cairnmind.pal import path_spelling
from cairnmind.scip import ingest
from cairnmind.storage import (
    engine,
    migration,
    sqlite_telemetry,
    store_backup,
    store_prune,
    store_readonly,
    store_size,
)
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.store_readonly import StoreNotReady
from cairnmind.store import Store
from cairnmind.terminal import terminal_standalone
from cairnmind.terminal.cockpit_state import CockpitState


def _posix_nonroot() -> bool:
    return os.name != "nt" and getattr(os, "geteuid", lambda: 1)() != 0


def test_resolved_backend_open_readonly_and_store_init_path_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("DEVBRAIN_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("DEVBRAIN_ARCADE_CONNECT_URL", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    runtime = data_dir / "runtime"
    runtime.mkdir()
    (data_dir / "state.db").write_bytes(b"sqlite")
    settings = Settings.load(data_dir, create=False)

    if _posix_nonroot():
        os.chmod(runtime, 0o400)
        try:
            assert config.resolved_backend(settings) == "sqlite"
        finally:
            os.chmod(runtime, 0o700)

        os.chmod(data_dir, 0o400)
        try:
            assert config.resolved_backend(settings) == "arcade"
            with pytest.raises(StoreNotReady):
                store_readonly.open_readonly(Store, settings)
        finally:
            os.chmod(data_dir, 0o700)

    if sys.platform != "win32":
        with pytest.raises(ValueError, match="Directory must belong to the user and be private"):
            Store(cast(Any, "~nonexistent_user_r76/data"))
        with pytest.raises(ValueError, match="Directory must belong to the user and be private"):
            SQLiteBackend(cast(Any, "~nonexistent_user_r76/state.db"))

    orig_expanduser = Path.expanduser

    def fail_expanduser(self: Path) -> Path:
        if str(self).startswith("~nonexistent_user_r76"):
            raise RuntimeError("Could not determine home directory.")
        return orig_expanduser(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "expanduser", fail_expanduser)
        with pytest.raises(ValueError, match="Directory must belong to the user and be private"):
            Store(cast(Any, "~nonexistent_user_r76/data"))
        with pytest.raises(ValueError, match="Directory must belong to the user and be private"):
            SQLiteBackend(cast(Any, "~nonexistent_user_r76/state.db"))


def test_sqlite_telemetry_backup_prune_size_migration_and_engine_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("DEVBRAIN_ARCADE_CONNECT_URL", raising=False)
    assert sqlite_telemetry.metrics_path(Path("~nonexistent_user_r76/data")).name == "sqlite-metrics.json"
    risk = sqlite_telemetry.detect_filesystem_risk("~nonexistent_user_r76/state.db", platform_name="linux", is_wsl=False)
    assert risk["risk"] is False

    orig_resolve = Path.resolve

    def loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if "r76_loop" in str(self):
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", loop_resolve)
        loop_dir = tmp_path / "r76_loop"
        assert sqlite_telemetry.metrics_path(loop_dir) == loop_dir / "runtime" / "sqlite-metrics.json"
        assert migration.is_migration_in_progress(loop_dir) is False
        assert migration._configured_matches_target(
            Settings.load(tmp_path / "m_data", create=True),
            {"target_db_path": str(loop_dir / "state.db")},
            "sqlite",
        ) is False

    data_dir = tmp_path / "store_data"
    data_dir.mkdir()
    settings = Settings.load(data_dir, create=True)
    backups = data_dir / "backups"
    backups.mkdir()
    arcade_dir = data_dir / "arcade"
    arcade_dir.mkdir()
    (arcade_dir / "process.json").write_text("{}", encoding="utf-8", newline="\n")
    agents_dir = data_dir / "runtime" / "agents"
    agents_dir.mkdir(parents=True)

    if _posix_nonroot():
        os.chmod(data_dir, 0o400)
        try:
            assert sqlite_telemetry._read_db_counts(data_dir / "state.db") == (0, 0, 0)
            health = sqlite_telemetry.evaluate_sqlite_health(settings)
            assert health["exists"] is False
            assert store_backup.stale_temporaries(backups, 0.0) == []
            assert store_prune.safety_backups(backups) == []
            res_restore = store_prune.named_by_a_restore(settings)
            assert res_restore == set() or isinstance(res_restore, str)
            assert store_size._backups(backups)["safety"] == []
            assert store_size._old_engine_logs(arcade_dir / "engine.log")["files"] == 0
            assert store_size._disk(settings)["old_engine_logs"]["files"] == 0
            assert migration.is_migration_in_progress(data_dir) is False
            assert migration._unpinned_backend_flip_risk(settings, "arcade_to_sqlite") is False
            assert engine.local_process_recorded(settings) is False
        finally:
            os.chmod(data_dir, 0o700)

    # Engine distribution unreadable/loop raises ValueError (fail closed).
    dist_settings = Settings.load(tmp_path / "dist_data", create=True)
    bad_dist = tmp_path / "missing_dist"
    with pytest.raises(ValueError, match="invalid or unreadable"):
        engine.install_engine(dist_settings, distribution=bad_dist)

    # caller_path tolerates nonexistent ~user and 0o400 parents.
    assert io_cmd.caller_path("~nonexistent_user_r76/proj") == "~nonexistent_user_r76/proj"
    parent_ro = tmp_path / "ro_caller"
    parent_ro.mkdir()
    if _posix_nonroot():
        os.chmod(parent_ro, 0o400)
        try:
            rel_ro = str(parent_ro / "child")
            assert io_cmd.caller_path(rel_ro) == rel_ro
        finally:
            os.chmod(parent_ro, 0o700)


def test_has_alias_returns_false_on_traverse_only_dir_while_is_alias_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    sub = root / "sub"
    sub.mkdir(parents=True)
    target = sub / "FOO~1.TXT"
    target.write_text("hi\n", encoding="utf-8", newline="\n")

    if _posix_nonroot():
        os.chmod(sub, 0o111)  # noqa: S103 - traverse-only test directory
        try:
            with pytest.raises(PermissionError):
                path_spelling.is_alias("FOO~1.TXT", sub)
            assert path_spelling.has_alias(target, root) is False
        finally:
            os.chmod(sub, 0o700)

    # Non-dir_fd branch (e.g., Windows traverse-only folder without list permission).
    with monkeypatch.context() as mp:
        mp.setattr(path_spelling.sys, "platform", "win32")
        mp.setattr(
            path_spelling,
            "is_alias",
            lambda _part, _folder: (_ for _ in ()).throw(PermissionError(13, "Permission denied")),
        )
        assert path_spelling.has_alias(target, root) is False


def test_published_read_tree_and_release_config_handle_permission_errors(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    pub = repo / ".memory" / "cairnmind-published"
    dec = pub / "decision"
    dec.mkdir(parents=True)
    (pub / "FORMAT.json").write_text('{"format":"cairnmind-published","format_version":1}\n', encoding="utf-8")
    rec_file = dec / "00000000-0000-4000-8000-000000000001.md"
    rec_file.write_text("# rec\n", encoding="utf-8")
    cm_dir = repo / ".cairnmind"
    cm_dir.mkdir()
    (cm_dir / "publication.toml").write_text("", encoding="utf-8")

    if _posix_nonroot():
        settings = Settings.load(tmp_path / "data", create=True)
        os.chmod(rec_file, 0o000)
        try:
            files, errors = memory_published_check.read_tree(pub)
            assert "decision/00000000-0000-4000-8000-000000000001.md" not in files
            assert any("00000000-0000-4000-8000-000000000001.md" in p for p, _ in errors)
            report = memory_audit.audit_memory(repo, check_history=False)
            assert report["status"] != "passed"
        finally:
            os.chmod(rec_file, 0o600)

        os.chmod(dec, 0o000)
        try:
            _files, dir_errors = memory_published_check.read_tree(pub)
            assert any("decision" in p for p, _ in dir_errors)
        finally:
            os.chmod(dec, 0o700)

        os.chmod(cm_dir, 0o000)
        try:
            with pytest.raises(SecretRulesError, match="cannot be read safely"):
                memory_published_release.config_text(repo)
            with pytest.raises(SecretsRefused):
                memory_published_release.publication_rules(repo, settings)
            cli_res = CliRunner().invoke(app, ["memory", "audit", str(repo), "--no-history", "--json"])
            assert cli_res.exit_code == 2
        finally:
            os.chmod(cm_dir, 0o700)

        # Symlinked .cairnmind preserves its exact SecretRulesError message (not swallowed by except ValueError).
        outside = tmp_path / "outside_cm"
        outside.mkdir()
        (outside / "publication.toml").write_text("", encoding="utf-8")
        sym_repo = tmp_path / "sym_repo"
        sym_repo.mkdir()
        os.symlink(outside, sym_repo / ".cairnmind")
        with pytest.raises(SecretRulesError, match="must not traverse a symbolic link"):
            memory_published_release.config_text(sym_repo)


class _FakeBroker:
    def request(self, _method: str, path: str, *, params=None, json=None, timeout=20) -> dict[str, Any]:
        if path == "/api/state":
            return {"projects": []}
        return {"items": [], "records": [], "nodes": [], "edges": []}

    def reconnect(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_standalone_workspace_reads_persists_and_applies_language(tmp_path: Path) -> None:
    settings = Settings.load(tmp_path / "data", create=True)
    CockpitState(settings).update({"language": "pl"})
    app_ui = terminal_standalone.StandaloneWorkspaceApp(settings, broker=_FakeBroker())
    assert app_ui.language == "pl"

    async with app_ui.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.1)
        await app_ui.workers.wait_for_complete()
        tabs = app_ui.query_one("#workspace-tabs", TabbedContent)
        assert str(tabs.get_tab("tab-projects").label) == app_ui.t("Projects")
        assert str(app_ui.query_one("#btn-add-project", Button).label) == app_ui.t("Add project")
        assert app_ui.query_one("#inspector-filter", Input).placeholder == app_ui.t("Filter loaded page\u2026")
        pt = app_ui.query_one("#projects-table", DataTable)
        assert [col.label.plain for col in pt.columns.values()] == [
            app_ui.t("Project"),
            app_ui.t("Folder"),
            app_ui.t("ID"),
        ]
        sel = app_ui.query_one("#inspector-view", Select)
        assert sel.value == "records"

        app_ui.query_one("#btn-toggle-lang", Button).press()
        await pilot.pause(0.1)
        assert app_ui.language == "en"
        assert CockpitState(settings).load()["language"] == "en"
        assert str(tabs.get_tab("tab-projects").label) == "Projects"
        assert str(app_ui.query_one("#btn-add-project", Button).label) == "Add project"
        assert [col.label.plain for col in pt.columns.values()] == ["Project", "Folder", "ID"]


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return res.stdout.strip()


def test_macos_nfd_nfc_parity_across_ingest_quote_healing_and_scan_diff(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        return

    repo = tmp_path / "repo_nfd"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")

    nfd_name = unicodedata.normalize("NFD", "caf\u00e9.py")
    nfc_name = unicodedata.normalize("NFC", "caf\u00e9.py")
    code_v1 = "def brew() -> int:\n    return 1\n\ndef ping() -> int:\n    return 7\n"
    (repo / nfd_name).write_text(code_v1, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v1")
    commit1 = _git(repo, "rev-parse", "HEAD")

    settings = Settings.load(tmp_path / "data", create=True)
    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("nfd_demo", repo)
        ingest.index_project(store, proj["id"])
        srcs = store.find("sources", {"project_id": proj["id"], "kind": "code", "is_current": True})
        assert len(srcs) == 1
        src = srcs[0]
        assert src["uri"] == unicodedata.normalize("NFC", src["uri"])
        assert src["metadata"]["relative_path"] == nfc_name

        # Record citing the NFD-named file via symbol_anchor and verbatim quote for ping().
        anchor = resolve_symbol_anchor(nfd_name, code_v1, src["metadata"]["analysis"], symbol_name="brew")
        assert anchor is not None
        rec = store.remember(
            proj["id"],
            {
                "kind": "decision",
                "content": "Brew and ping integer contract.",
                "status": "proposed",
                "metadata": {
                    "evidence": "def ping() -> int:\n    return 7",
                    "quote_ref": {
                        "source_id": src["id"],
                        "commit_sha": commit1,
                        "path": nfd_name,
                        "line_start": 4,
                        "line_end": 5,
                        "quote": "def ping() -> int:\n    return 7",
                    },
                },
            },
            [src["id"]],
            symbol_anchor={**anchor, "path": nfd_name},
        )

        # Modify brew() body (for scan_diff) and shift ping() down (for clean quote healing relocation).
        code_v2 = "def brew() -> int:\n    return 2\n\n# shifted\n# lines\ndef ping() -> int:\n    return 7\n"
        (repo / nfd_name).write_text(code_v2, encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "v2")

        # scan_diff must detect the NFD-anchored symbol change against NFC git diff.
        diff_res = scan.scan_diff(store, proj["id"], f"{commit1}..HEAD", worktree=repo)
        assert any(item["id"] == rec["id"] for item in diff_res.get("records", []))

        # heal_project_quotes must relocate ping() without creating duplicate current sources.
        heal_res = quote_healing.heal_project_quotes(store, proj["id"], worktree=repo)
        assert len(heal_res.get("healed") or []) == 1
        live_codes = store.find("sources", {"project_id": proj["id"], "kind": "code", "is_current": True})
        assert len(live_codes) == 1

        # Subsequent edit must keep current_source working cleanly on the healed source.
        (repo / nfd_name).write_text(code_v2 + "\n# later edit\n", encoding="utf-8", newline="\n")
        cur = ingest.current_source(store, live_codes[0]["id"])
        assert cur["is_current"] is True

        # Unchanged-file re-index after clearing cache uses stored_path (NFC), keeping graph_fingerprint stable.
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "v3")
        ingest.index_project(store, proj["id"])
        fp_before = store.find("projects", {"id": proj["id"]}, columns=("graph_fingerprint",))[0]["graph_fingerprint"]
        ingest._INDEXED.clear()
        ingest._REMEMBERED.clear()
        ingest.index_project(store, proj["id"])
        fp_after = store.find("projects", {"id": proj["id"]}, columns=("graph_fingerprint",))[0]["graph_fingerprint"]
        assert fp_before == fp_after

        # git mv with core.precomposeunicode=false + NFD symbol_anchor re-anchors cleanly onto renamed file.
        _git(repo, "config", "core.precomposeunicode", "false")
        _git(repo, "mv", nfc_name, "renamed_nfd.py")
        _git(repo, "commit", "-m", "rename_nfd")
        ingest.index_project(store, proj["id"])
        reanchored_heal = quote_healing.heal_project_quotes(store, proj["id"], worktree=repo)
        assert len(reanchored_heal.get("healed") or []) == 1
        updated_rec = store.find("records", {"id": rec["id"]})[0]
        assert updated_rec["metadata"]["symbol_anchor"]["path"] == "renamed_nfd.py"
    finally:
        store.close()
