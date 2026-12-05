"""Release-gate Round 37 regression tests (#807-#809)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import own_module

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.cli_cmds import io as io_mod
from cairnmind.config import Settings
from cairnmind.memory import project_forget, project_removal
from cairnmind.memory.plans import PlanManager
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.storage_query import db_find, db_insert_document, eq, like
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


def test_caller_path_resolves_windows_backslash_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#807: caller_path treats os.sep ('\\\\' on Windows) as a path separator when unregistered."""
    own_module(monkeypatch, io_mod, "os", sep="\\")
    resolved_target = (tmp_path / "resolved").resolve()
    monkeypatch.setattr(Path, "exists", lambda self: str(self) in {r"dir\subdir", r"team\api"})
    monkeypatch.setattr(Path, "resolve", lambda self: resolved_target)

    assert io_mod.caller_path(r"dir\subdir", registered=lambda: frozenset()) == str(resolved_target)
    assert io_mod.caller_path(r"team\api", registered=lambda: frozenset({r"team\api"})) == r"team\api"
    assert io_mod.caller_path(r"dir\subdir", registered=lambda: None) == r"dir\subdir"


def test_soft_removed_project_rejected_across_active_paths_and_kept_for_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#808: _require_project, resolve_project, and PlanManager._worktree reject soft-removed projects."""
    app_dir = tmp_path / "app"
    extra_dir = tmp_path / "extra"
    outer_dir = tmp_path / "outer"
    nested_dir = outer_dir / "nested"
    _init_git_repo(app_dir, {"a.py": "A = 1\n"})
    extra_dir.mkdir()
    _init_git_repo(outer_dir, {"outer.py": "O = 1\n"})
    nested_dir.mkdir()

    store = _sqlite_store(tmp_path)
    try:
        app = store.add_project("app", app_dir)
        pid = app["id"]
        outer = store.add_project("outer", outer_dir)
        src = store.snapshot(pid, "note://initial", "Initial source content.", "note")
        saved = PlanManager(store).save(
            pid,
            {"title": "Plan", "goal": "Goal", "constraints": []},
            [{"key": "s1", "content": "Step 1", "state": "todo"}],
            "plan-key-1",
        )
        plan_id = saved["plan"]["id"]

        plan = project_removal.plan(store.settings, store, app)
        project_removal.apply(store, plan)

        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            store.add_project_root(pid, extra_dir)
        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            store.remember(pid, {"kind": "fact", "key": "k", "content": "New fact."}, [src["id"]])
        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            store.snapshot(pid, "note://after-remove", "Should fail.", "note")
        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            store.enqueue("embed", pid, {"source_id": src["id"]}, "embed:removed")
        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            store.upsert_node({"id": f"n:{pid}", "project_id": pid, "kind": "file", "label": "a.py"})
        with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
            PlanManager(store).activate(pid, plan_id)

        # Simulate stale project_roots entries left on a soft-removed project row.
        with store.transaction() as tx:
            db_insert_document(tx, "project_roots", {"id": "stale-root-app", "project_id": pid, "path": str(app_dir)})
            db_insert_document(
                tx, "project_roots", {"id": "stale-root-nested", "project_id": pid, "path": str(nested_dir)}
            )

        with pytest.raises(project_removal.ProjectRemoved):
            store.resolve_project(app_dir)
        assert store.resolve_project(nested_dir)["id"] == outer["id"]

        # Transaction known cache must isolate allow_removed=True from active-only checks.
        with store.transaction() as tx:
            tx.known = {"projects": set(), "sources": {}, "nodes": {}, "edges": {}}
            store._require_project(tx, pid, allow_removed=True)
            assert pid not in tx.known["projects"]
            with pytest.raises(ValueError, match=f"Unknown project: {pid}"):
                store._require_project(tx, pid)

        # Admin / archival operations keep working on the removed project ID.
        exported = store.export(pid)
        assert [row["id"] for row in exported["projects"]] == [pid]
        assert store.status(pid)["sources"] >= 1

        from cairnmind.terminal import person_proof

        monkeypatch.setattr(person_proof, "present", lambda: True)
        deleted = project_forget.delete(store.settings, store, pid)
        assert deleted["deleted"] == pid
        assert store.find("projects", {"id": pid}) == []
    finally:
        store.close()


def test_sqlite_case_sensitive_like_and_agent_extract_candidates(tmp_path: Path) -> None:
    """#809: SQLite LIKE matches ASCII case-sensitively like ArcadeDB on RW and RO stores."""
    root = tmp_path / "proj"
    _init_git_repo(root, {"Foo.py": "X = 1\n"})
    store = _sqlite_store(tmp_path)
    ro_backend: SQLiteBackend | None = None
    try:
        proj = store.add_project("proj", root)
        pid = proj["id"]
        with store.transaction() as tx:
            for idx in range(25):
                db_insert_document(
                    tx,
                    "nodes",
                    {
                        "id": f"file:lower-{idx}",
                        "project_id": pid,
                        "kind": "file",
                        "label": f"pkg_{idx:02d}/foo.py",
                        "is_current": True,
                        "metadata": {"path": str(root / f"pkg_{idx:02d}" / "foo.py")},
                    },
                )
            db_insert_document(
                tx,
                "nodes",
                {
                    "id": "file:upper",
                    "project_id": pid,
                    "kind": "file",
                    "label": "pkg_upper/FOO.py",
                    "is_current": True,
                    "metadata": {"path": str(root / "pkg_upper" / "FOO.py")},
                },
            )
            db_insert_document(
                tx,
                "nodes",
                {
                    "id": "file:exact",
                    "project_id": pid,
                    "kind": "file",
                    "label": "src/Foo.py",
                    "is_current": True,
                    "metadata": {"path": str(root / "src" / "Foo.py")},
                },
            )

        rw_hits = db_find(store, "nodes", [eq("project_id", pid), like("label", "%Foo.py")], columns=("id", "label"))
        assert [row["id"] for row in rw_hits] == ["file:exact"]

        ro_backend = SQLiteBackend(store.data_dir / "state.db", read_only=True)
        ro_hits = db_find(
            ro_backend, "nodes", [eq("project_id", pid), like("label", "%Foo.py")], columns=("id", "label")
        )
        assert [row["id"] for row in ro_hits] == ["file:exact"]

        agent = SimpleNamespace(store=store, _registered_roots_desc=lambda p: [root], _node_matches_source_root=lambda *a: True)
        candidates = KnowledgeAgent._link_candidates(agent, pid, "Check Foo.py for details")  # type: ignore[arg-type]
        assert [row["id"] for row in candidates] == ["file:exact"]
    finally:
        if ro_backend is not None:
            ro_backend.close()
        store.close()
