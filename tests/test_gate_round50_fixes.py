"""Release-gate Round 50 regression tests (#835)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cairnmind.config import Settings
from cairnmind.memory import memory_published_import, memory_published_main, verification
from cairnmind.memory.memory import MemoryConflict, MemoryManager
from cairnmind.memory.memory_published import PUBLICATION_SWITCH, Publisher
from cairnmind.memory.memory_published_import import PublishedImporter
from cairnmind.memory.memory_published_main import import_commit
from cairnmind.memory.quote_healing import heal_project_quotes
from cairnmind.scip import ingest_walk
from cairnmind.scip.ingest import index_project
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector

GUIDE = "# Guide\n\nThe active backend is ArcadeDB.\nNothing else stores memory.\n"
PUBLISHED = Path(".memory/cairnmind-published")


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_repo(root: Path, files: dict[str, str]) -> str:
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


def test_published_import_git_top_runs_outside_writer_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PUBLICATION_SWITCH, "1")
    repo = tmp_path / "mono"
    _init_repo(
        repo,
        {
            "README.md": "# Mono\n",
            "services/a/docs/GUIDE.md": GUIDE.replace("Guide", "Team A"),
            "services/b/docs/GUIDE.md": GUIDE.replace("Guide", "Team B"),
        },
    )
    pub_store = _sqlite_store(tmp_path, "pub-b")
    imp_store = _sqlite_store(tmp_path, "imp-a")
    try:
        proj_b = pub_store.add_project("team-b", repo / "services" / "b")
        index_project(pub_store, proj_b["id"])
        guide_b = next(
            row
            for row in pub_store.find("sources", {"project_id": proj_b["id"], "is_current": True}, columns=["id", "metadata"])
            if row["metadata"].get("relative_path") == "docs/GUIDE.md"
        )
        note_b = pub_store.snapshot(proj_b["id"], "note://b", "Team B decision.", "note")
        rec_b = pub_store.remember(
            proj_b["id"],
            {"kind": "decision", "key": "b-key", "content": "Team B decision.", "metadata": {"evidence": "The active backend is ArcadeDB."}},
            [note_b["id"], guide_b["id"]],
        )
        Inspector(pub_store).review(proj_b["id"], rec_b["id"], "confirm", rec_b["version"])
        Publisher(pub_store).publish(proj_b["id"])

        proj_a = imp_store.add_project("team-a", repo / "services" / "a")

        tx_states: list[bool] = []
        real_git_top = memory_published_import._git_top

        def spy_git_top(root):
            tx_states.append(bool(getattr(getattr(imp_store, "_local", None), "transaction", None)))
            return real_git_top(root)

        monkeypatch.setattr(memory_published_import, "_git_top", spy_git_top)

        # Sibling project in same Git repo is refused without calling _git_top inside tx
        with pytest.raises(MemoryConflict, match="each project imports only its own"):
            PublishedImporter(imp_store).import_published(repo / "services" / "b" / PUBLISHED, proj_a["id"], bind=True)

        assert tx_states and all(in_tx is False for in_tx in tx_states), f"_git_top ran inside tx: {tx_states}"

        # Copying the published dir outside the repo imports cleanly and still checks outside tx
        tx_states.clear()
        outside = tmp_path / "outside-checkout" / PUBLISHED
        shutil.copytree(repo / "services" / "b" / PUBLISHED, outside)
        res = PublishedImporter(imp_store).import_published(outside, proj_a["id"], bind=True)
        assert res["status"] == "imported"
        assert tx_states and all(in_tx is False for in_tx in tx_states), f"_git_top ran inside tx: {tx_states}"
    finally:
        pub_store.close()
        imp_store.close()


def test_import_commit_recheck_runs_git_outside_writer_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PUBLICATION_SWITCH, "1")
    repo = tmp_path / "repo"
    _init_repo(repo, {"docs/GUIDE.md": GUIDE})
    pub_store = _sqlite_store(tmp_path, "pub")
    ci_store = _sqlite_store(tmp_path, "ci")
    try:
        proj = pub_store.add_project("team", repo)
        index_project(pub_store, proj["id"])
        guide = next(
            row
            for row in pub_store.find("sources", {"project_id": proj["id"], "is_current": True}, columns=["id", "metadata"])
            if row["metadata"].get("relative_path") == "docs/GUIDE.md"
        )
        note = pub_store.snapshot(proj["id"], "note://k", "ArcadeDB stores memory.", "note")
        rec = pub_store.remember(
            proj["id"],
            {"kind": "decision", "key": "k", "content": "ArcadeDB stores memory.", "metadata": {"evidence": "The active backend is ArcadeDB."}},
            [note["id"], guide["id"]],
        )
        Inspector(pub_store).review(proj["id"], rec["id"], "confirm", rec["version"])
        Publisher(pub_store).publish(proj["id"])
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "publish memory")
        rev = _git(repo, "rev-parse", "HEAD")

        ci_proj = ci_store.add_project("team", repo)

        pf_tx_states: list[bool] = []
        rb_tx_states: list[bool] = []
        real_pf = memory_published_main.project_files
        real_rb = memory_published_main.read_blobs

        def spy_pf(root, commit, nested=()):
            pf_tx_states.append(bool(getattr(getattr(ci_store, "_local", None), "transaction", None)))
            return real_pf(root, commit, nested)

        def spy_rb(root, oids):
            rb_tx_states.append(bool(getattr(getattr(ci_store, "_local", None), "transaction", None)))
            return real_rb(root, oids)

        monkeypatch.setattr(memory_published_main, "project_files", spy_pf)
        monkeypatch.setattr(memory_published_main, "read_blobs", spy_rb)

        dry = import_commit(ci_store, ci_proj["id"], rev, dry_run=True)
        assert dry["status"] == "dry_run"
        assert dry["rechecked"]

        real = import_commit(ci_store, ci_proj["id"], rev, dry_run=False)
        assert real["status"] == "imported"
        assert real["rechecked"]

        assert len(pf_tx_states) == 2 and all(in_tx is False for in_tx in pf_tx_states), pf_tx_states
        assert len(rb_tx_states) == 2 and all(in_tx is False for in_tx in rb_tx_states), rb_tx_states
    finally:
        pub_store.close()
        ci_store.close()


def test_quote_healing_files_walk_runs_outside_writer_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin_repo = tmp_path / "origin"
    _init_repo(
        origin_repo,
        {"mod.py": "def config():\n    PORT = 5432\n    return PORT\n"},
    )
    origin_store = _sqlite_store(tmp_path, "origin-db")
    dest_store_a = _sqlite_store(tmp_path, "dest-db-a")
    dest_store_b = _sqlite_store(tmp_path, "dest-db-b")
    try:
        proj = origin_store.add_project("proj", origin_repo)
        index_project(origin_store, proj["id"])
        mod_src = next(
            row
            for row in origin_store.find("sources", {"project_id": proj["id"], "is_current": True}, columns=["id", "metadata"])
            if row["metadata"].get("relative_path") == "mod.py"
        )
        note = origin_store.snapshot(proj["id"], "note://port", "Port is 5432.", "note")
        origin_store.remember(
            proj["id"],
            {"kind": "fact", "key": "port", "content": "Port is 5432.", "metadata": {"evidence": "    PORT = 5432"}},
            [note["id"], mod_src["id"]],
        )
        snap = MemoryManager(origin_store).snapshot(proj["id"], origin_repo)

        # Clone to dest repo where mod.py was renamed -> moved quote targets unindexed moved_mod.py
        dest_repo = tmp_path / "dest"
        subprocess.run(["git", "clone", "-q", str(origin_repo), str(dest_repo)], check=True, capture_output=True)
        _git(dest_repo, "config", "user.name", "Dest")
        _git(dest_repo, "config", "user.email", "dest@example.invalid")
        (dest_repo / "mod.py").unlink()
        (dest_repo / "moved_mod.py").write_text(
            "def config():\n    PORT = 5432\n    return PORT\n", encoding="utf-8", newline="\n"
        )
        _git(dest_repo, "add", "-A")
        _git(dest_repo, "commit", "-qm", "rename mod.py")

        walk_tx_states: list[bool] = []
        real_files = ingest_walk._files

        def spy_files(root):
            in_tx = bool(
                getattr(getattr(dest_store_a, "_local", None), "transaction", None)
                or getattr(getattr(dest_store_b, "_local", None), "transaction", None)
            )
            walk_tx_states.append(in_tx)
            return real_files(root)

        monkeypatch.setattr(ingest_walk, "_files", spy_files)

        # 1. import_snapshot dry_run=True and dry_run=False
        dry_imp = MemoryManager(dest_store_a).import_snapshot(snap["manifest_path"], dest_repo, dry_run=True)
        assert len(dry_imp["quote_healing"]["healed"]) == 1

        real_imp = MemoryManager(dest_store_a).import_snapshot(snap["manifest_path"], dest_repo, dry_run=False)
        assert len(real_imp["quote_healing"]["healed"]) == 1

        # 2. heal_project_quotes on an imported snapshot before re-indexing (moved_mod.py has no current source yet)
        unhealed = MemoryManager(dest_store_b).import_snapshot(
            snap["manifest_path"], dest_repo, dry_run=False, heal_quotes=False
        )
        assert unhealed["status"] == "imported"
        healed = heal_project_quotes(dest_store_b, proj["id"], dest_repo, dry_run=False)
        assert len(healed["healed"]) == 1

        assert walk_tx_states and all(in_tx is False for in_tx in walk_tx_states), f"_files ran inside tx: {walk_tx_states}"
    finally:
        origin_store.close()
        dest_store_a.close()
        dest_store_b.close()


def test_refused_authorize_skips_published_and_healing_preflights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PUBLICATION_SWITCH, "1")
    repo = tmp_path / "repo"
    _init_repo(repo, {"docs/GUIDE.md": GUIDE, "mod.py": "def config():\n    PORT = 5432\n    return PORT\n"})
    pub_store = _sqlite_store(tmp_path, "pub")
    imp_store = _sqlite_store(tmp_path, "imp")
    try:
        proj = pub_store.add_project("team", repo)
        index_project(pub_store, proj["id"])
        guide = next(
            row
            for row in pub_store.find("sources", {"project_id": proj["id"], "is_current": True}, columns=["id", "metadata"])
            if row["metadata"].get("relative_path") == "docs/GUIDE.md"
        )
        note = pub_store.snapshot(proj["id"], "note://k", "ArcadeDB stores memory.", "note")
        rec = pub_store.remember(
            proj["id"],
            {"kind": "decision", "key": "k", "content": "ArcadeDB stores memory.", "metadata": {"evidence": "The active backend is ArcadeDB."}},
            [note["id"], guide["id"]],
        )
        Inspector(pub_store).review(proj["id"], rec["id"], "confirm", rec["version"])
        Publisher(pub_store).publish(proj["id"])
        snap = MemoryManager(pub_store).snapshot(proj["id"], repo)

        imp_proj = imp_store.add_project("team", repo)

        git_calls: list[str] = []
        walk_calls: list[str] = []

        def deny_git(*args, **kwargs):
            git_calls.append("called")
            raise AssertionError("_git must not run when authorize already refused")

        def deny_files(root):
            walk_calls.append(str(root))
            raise AssertionError("_files must not run when authorize already refused")

        monkeypatch.setattr(verification, "_git", deny_git)
        monkeypatch.setattr(ingest_walk, "_files", deny_files)

        class RefusedAuth:
            _code = {"error": ValueError("the session was not acknowledged")}

            def refresh(self):
                return None

            def __call__(self):
                raise ValueError("the session was not acknowledged")

        outside = tmp_path / "outside" / PUBLISHED
        shutil.copytree(repo / PUBLISHED, outside)
        with pytest.raises(ValueError, match="not acknowledged"):
            PublishedImporter(imp_store).import_published(outside, imp_proj["id"], authorize=RefusedAuth(), bind=True)

        # Rename mod.py in another dir so import_snapshot creates a healed move if not skipped by RefusedAuth
        dest_repo = tmp_path / "dest-auth"
        subprocess.run(["git", "clone", "-q", str(repo), str(dest_repo)], check=True, capture_output=True)
        _git(dest_repo, "config", "user.name", "Tester")
        _git(dest_repo, "config", "user.email", "tester@example.invalid")
        (dest_repo / "mod.py").unlink()
        (dest_repo / "moved_mod.py").write_text(
            "def config():\n    PORT = 5432\n    return PORT\n", encoding="utf-8", newline="\n"
        )
        _git(dest_repo, "add", "-A")
        _git(dest_repo, "commit", "-qm", "rename mod.py")

        dest_auth_store = _sqlite_store(tmp_path, "dest-auth-db")
        try:
            with pytest.raises(ValueError, match="not acknowledged"):
                MemoryManager(dest_auth_store).import_snapshot(snap["manifest_path"], dest_repo, authorize=RefusedAuth())
        finally:
            dest_auth_store.close()

        assert git_calls == []
        assert walk_calls == []
    finally:
        pub_store.close()
        imp_store.close()
