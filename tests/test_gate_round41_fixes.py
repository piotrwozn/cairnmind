"""Release-gate Round 41 regression tests (#822-#824)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.memory import integrations, project_removal, verification
from cairnmind.memory.impact import build_impact
from cairnmind.memory.impact_core import _new_text, _on_disk, _safe_rel_parts
from cairnmind.memory.memory_published_release import SecretsRefused, config_text, publication_rules
from cairnmind.memory.memory_published_secrets import SecretRulesError
from cairnmind.memory.sessions import _empty_scope
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip import scip_ingest
from cairnmind.storage import migration
from cairnmind.storage.sql import utc_now
from cairnmind.storage.storage_query import db_update_where
from cairnmind.store import Store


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


def test_migration_refuses_conflicting_session_and_packet_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#822: migrate and abort_migration fail closed on conflicting or packet-only session env vars."""
    store = _sqlite_store(tmp_path)
    store.close()
    settings = Settings.load(tmp_path / "db")
    runner = CliRunner()

    cases = [
        {"CAIRNMIND_SESSION_ID": "sess-a", "DEVBRAIN_SESSION_ID": "sess-b"},
        {"CAIRNMIND_PACKET_ID": "pkt-only"},
        {"DEVBRAIN_PACKET_ID": "legacy-pkt-only"},
    ]
    for env_vars in cases:
        for key in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID", "CAIRNMIND_PACKET_ID", "DEVBRAIN_PACKET_ID"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env_vars.items():
            monkeypatch.setenv(key, value)

        with pytest.raises(migration.MigrationRefused) as m_exc:
            migration.migrate(settings, to="server")
        assert m_exc.value.code == "in_session"

        with pytest.raises(migration.MigrationRefused) as a_exc:
            migration.abort_migration(settings)
        assert a_exc.value.code == "in_session"

        m_cli = runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", "--to", "server"])
        assert m_cli.exit_code != 0
        a_cli = runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", "--abort"])
        assert a_cli.exit_code != 0


def test_stale_scip_files_and_doctor_exclude_soft_removed_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#823: stale_scip_files and cairnmind doctor exclude soft-removed projects."""
    p_rem = tmp_path / "removed_proj"
    p_act = tmp_path / "active_proj"
    p_rem.mkdir()
    p_act.mkdir()
    (p_rem / "a.go").write_text("package a\n", encoding="utf-8")
    (p_act / "b.go").write_text("package b\n", encoding="utf-8")

    store = _sqlite_store(tmp_path)
    try:
        rem = store.add_project("rem", p_rem)
        s_rem = store.snapshot(
            rem["id"],
            (p_rem / "a.go").resolve().as_uri(),
            "package a\n",
            "code",
            metadata={"relative_path": "a.go"},
        )
        with store.transaction() as tx:
            db_update_where(
                tx,
                "sources",
                set_fields={"metadata": {"scip_stale": True, "relative_path": "a.go"}},
                where={"id": s_rem["id"]},
            )
        project_removal.apply(store, project_removal.plan(store.settings, store, rem))
        assert scip_ingest.stale_scip_files(store) == {}

        act = store.add_project("act", p_act)
        s_act = store.snapshot(
            act["id"],
            (p_act / "b.go").resolve().as_uri(),
            "package b\n",
            "code",
            metadata={"relative_path": "b.go"},
        )
        with store.transaction() as tx:
            db_update_where(
                tx,
                "sources",
                set_fields={"metadata": {"scip_stale": True, "relative_path": "b.go"}},
                where={"id": s_act["id"]},
            )
        assert scip_ingest.stale_scip_files(store) == {act["id"]: 1}
    finally:
        store.close()

    monkeypatch.setattr(cli, "service_alive", lambda settings: False)
    res = CliRunner().invoke(cli.app, ["--data-dir", str(tmp_path / "db"), "doctor", "--json"])
    assert res.exit_code == 0, res.output
    report = json.loads(res.stdout)
    assert report["projects"] == 1
    assert list(report["scip_stale"].keys()) == [act["id"]]
    assert rem["id"] not in report["scip_stale"]


def test_impact_new_text_on_disk_and_build_impact_refuse_parent_symlinks(tmp_path: Path) -> None:
    """#824: _new_text, _on_disk, and build_impact block parent-directory symlinks."""
    content = "def foo():\n    return 42\n"
    root = tmp_path / "repo"
    base_sha = _init_git_repo(root, {"pkg/a.py": content})
    pkg_a_uri = (canonical_disk_path(root) / "pkg" / "a.py").as_uri()

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.py").write_text(content, encoding="utf-8")

    # Replace tracked directory pkg with a symlink to outside dir containing identical bytes.
    (root / "pkg" / "a.py").unlink()
    (root / "pkg").rmdir()
    try:
        (root / "pkg").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")

    assert _new_text(root, "pkg/a.py") is None
    assert _on_disk(root, "pkg/a.py") == ("outside", None)
    assert _new_text(root, "a\x00b") is None
    assert _on_disk(root, "a\x00b/c") == ("outside", None)
    assert _safe_rel_parts("/a.py") is None
    assert _safe_rel_parts("//foo") is None
    assert _safe_rel_parts("/") is None
    assert _new_text(root, "/a.py") is None
    assert _on_disk(root, "/a.py") == ("outside", None)

    # In-root parent directory symlink is also rejected by both helpers.
    (root / "real_sub").mkdir()
    (root / "real_sub" / "x.py").write_text("X = 1\n", encoding="utf-8")
    (root / "inroot_link").symlink_to(root / "real_sub", target_is_directory=True)
    assert _new_text(root, "inroot_link/x.py") is None
    assert _on_disk(root, "inroot_link/x.py") == ("outside", None)

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("repo", root)
        src = store.snapshot(
            proj["id"],
            pkg_a_uri,
            content,
            "code",
            metadata={"relative_path": "pkg/a.py"},
        )
        # Ensure source sha256 matches the outside file so only the deleted-guard keeps impact visible.
        assert src.get("sha256") == hashlib.sha256(content.encode("utf-8")).hexdigest()
        rec = store.remember(
            proj["id"],
            {
                "kind": "decision",
                "key": "use-foo",
                "content": "Decision depending on pkg/a.py",
                "metadata": {"evidence": ["foo"]},
            },
            [src["id"]],
        )
        impact = build_impact(store, proj["id"], since=base_sha, worktree=root)
        hit_ids = {row["id"] for row in impact["records"]}
        assert rec["id"] in hit_ids
    finally:
        store.close()


def test_memory_readers_and_integrations_refuse_parent_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#824: sibling memory readers and integration installers reject symlinked parent dirs and leaves."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "config.toml").write_text("# cairnmind\noutside\n", encoding="utf-8")
    (outside / "hooks.json").write_text("{}\n", encoding="utf-8")
    (outside / "publication.toml").write_text('[[rule]]\nname = "bad"\npattern = "secret"\n', encoding="utf-8")
    (outside / "AGENTS.md").write_text("external agents\n", encoding="utf-8")
    (outside / "stdout.log").write_bytes(b"secret outside stdout")

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    try:
        (proj_dir / ".codex").symlink_to(outside, target_is_directory=True)
        (proj_dir / ".cairnmind").symlink_to(outside, target_is_directory=True)
        (proj_dir / "AGENTS.md").symlink_to(outside / "AGENTS.md")
    except OSError:
        pytest.skip("symlinks unavailable")

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", proj_dir)

        eligible, _, _ = _empty_scope(str(proj_dir), store.settings, proj)
        assert eligible is False

        with pytest.raises(SecretRulesError):
            config_text(proj_dir)
        with pytest.raises(SecretsRefused):
            publication_rules(proj_dir, store.settings)

        assert all(not p.startswith(str(proj_dir / ".codex")) for p in project_removal._folder_files(str(proj_dir)))

        # install_integrations refuses symlinked AGENTS.md and .codex without modifying outside files.
        monkeypatch.setattr(
            integrations,
            "_probe_cli",
            lambda client, _root: (
                {"installed": True, "mcp": True, "hooks": True, "version": "1.0.0"}
                if client == "codex"
                else {"installed": False, "mcp": False, "hooks": False}
            ),
        )
        res = integrations.install_integrations(store.settings, proj)
        assert res["changed"] == []
        assert res["clients"]["codex"]["instructions_configured"] is False
        assert res["clients"]["codex"]["mcp_configured"] is False
        assert res["clients"]["codex"]["hooks_configured"] is False
        assert (outside / "AGENTS.md").read_text(encoding="utf-8") == "external agents\n"
        assert (outside / "config.toml").read_text(encoding="utf-8") == "# cairnmind\noutside\n"

        # recover_interrupted_runs ignores symlinked stdout/stderr inside check run folder.
        run_id = str(uuid.uuid4())
        run_dir = store.settings.data_dir / "checks" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "stdout").symlink_to(outside / "stdout.log")
        src = store.snapshot(proj["id"], "note://t", "note", "note")
        task = store.remember(
            proj["id"],
            {"kind": "task", "key": "t1", "content": "Task 1", "metadata": {"state": "todo"}},
            [src["id"]],
        )
        (run_dir / "active.json").write_text(
            json.dumps(
                {
                    "id": run_id,
                    "project_id": proj["id"],
                    "task_id": task["id"],
                    "worktree": str(proj_dir),
                    "origin": "local_runner",
                    "runner_pid": os.getpid(),
                    "runner_identity": "different process birth token",
                    "profile_id": "unit",
                    "profile_hash": "ph",
                    "task_definition_hash": "h",
                    "profile_source_id": src["id"],
                    "started_at": utc_now(),
                    "code_before": {"status": "clean", "fingerprint": "x", "unknowns": []},
                }
            ),
            encoding="utf-8",
        )
        recovered = verification.recover_interrupted_runs(store, store.settings)
        assert len(recovered) == 1
        assert recovered[0]["output_bytes"] == 0
    finally:
        store.close()
