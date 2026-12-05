"""Release-gate Round 61 regression tests (#847)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from cairnmind.config import Settings
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import current_source, index_project, parser_identity
from cairnmind.scip.parsing import analyze_code
from cairnmind.storage.storage_query import db_find, eq
from cairnmind.store import Store


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def test_current_source_validates_plain_uri_paths_without_metadata_path_or_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            ".gitignore": "ignored.py\nvirtual_ignored.py\n",
            "app.py": "VAL = 1\n",
            "gone.py": "GONE = 1\n",
            "ignored.py": "IGN = 1\n",
        },
    )
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET_OUTSIDE = 1\n", encoding="utf-8", newline="\n")

    store = _sqlite_store(tmp_path)
    try:
        pid = store.add_project("r61-cur", repo)["id"]
        c_repo = canonical_disk_path(repo)

        for kind in ("code", "document"):
            s_out = store.snapshot(pid, str(outside), "x", kind=kind)
            with pytest.raises(ValueError, match="outside registered roots"):
                current_source(store, s_out["id"])

            s_sec = store.snapshot(pid, str(c_repo / ".env"), "KEY=1", kind=kind)
            with pytest.raises(ValueError, match="outside registered roots"):
                current_source(store, s_sec["id"])

            s_ign = store.snapshot(pid, str(c_repo / "ignored.py"), "IGN = 1\n", kind=kind)
            ign_res = current_source(store, s_ign["id"])
            assert ign_res["is_current"] is False
            assert ign_res.get("freshness_warning") == "Source no longer indexed"

        # Existing disk file modified -> refreshes to disk content
        s_code = store.snapshot(pid, str(c_repo / "app.py"), "VAL = 1\n", kind="code")
        (repo / "app.py").write_text("VAL = 2\n", encoding="utf-8", newline="\n")
        refreshed = current_source(store, s_code["id"])
        assert refreshed["content"] == "VAL = 2\n" and refreshed["is_current"] is True

        # Deleted disk file with kind='code' -> marked deleted
        s_gone = store.snapshot(pid, str(c_repo / "gone.py"), "GONE = 1\n", kind="code")
        (repo / "gone.py").unlink()
        gone_res = current_source(store, s_gone["id"])
        assert gone_res["is_current"] is False and gone_res.get("deleted") is True

        # Ignored virtual kind='document' (absent on disk, matching .gitignore) must also be refused
        s_virt_ign = store.snapshot(pid, str(c_repo / "virtual_ignored.py"), "VIRT = 1\n", kind="document")
        virt_ign_res = current_source(store, s_virt_ign["id"])
        assert virt_ign_res["is_current"] is False
        assert virt_ign_res.get("freshness_warning") == "Source no longer indexed"

        # Virtual kind='document' under root (not on disk, no metadata.path/root, not ignored/secret) stays current
        s_virtual = store.snapshot(
            pid,
            str(c_repo / "virtual" / "spec.py"),
            "SPEC = 1\n",
            kind="document",
            metadata={"relative_path": "virtual/spec.py"},
        )
        virt_res = current_source(store, s_virtual["id"])
        assert virt_res["id"] == s_virtual["id"] and virt_res["is_current"] is True
    finally:
        store.close()


def test_index_project_away_folder_ignores_non_absolute_kept_metadata_path(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"main.py": "def run():\n    return 1\n"})
    _init_git_repo(wt2, {"app.py": "def helper():\n    return 2\n"})

    store = _sqlite_store(tmp_path, "db-away")
    try:
        pid = store.add_project("r61-away", wt1)["id"]
        store.add_project_root(pid, wt2)
        index_project(store, pid)

        c_wt2 = canonical_disk_path(wt2)
        wt2_uri = (c_wt2 / "app.py").as_uri()
        s_rel_meta = store.snapshot(
            pid,
            wt2_uri,
            "def helper():\n    return 2\n",
            "code",
            {
                "root": str(c_wt2),
                "path": "app.py",
                "relative_path": "app.py",
                "analysis_version": parser_identity(),
                "analysis": analyze_code(Path("app.py"), "def helper():\n    return 2\n"),
            },
        )
        # Deactivate original wt2 source so s_rel_meta is the kept source when wt2 goes missing
        for row in db_find(store, "sources", [eq("project_id", pid), eq("is_current", True)]):
            if row["id"] != s_rel_meta["id"] and row["uri"] == str(c_wt2 / "app.py"):
                store.update_where("sources", set_fields={"is_current": False, "current_key": None}, where={"id": row["id"]})

        def _onexc(func: object, path: str, _exc: BaseException) -> None:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            func(path)  # type: ignore[operator]

        shutil.rmtree(wt2, onexc=_onexc)
        index_project(store, pid)

        file_nodes = db_find(store, "nodes", [eq("project_id", pid), eq("kind", "file"), eq("is_current", True)])
        paths = [str((n.get("metadata") or {}).get("path") or n.get("label") or "") for n in file_nodes]
        assert "app.py" not in paths
        assert any(Path(p).is_absolute() and p.endswith("app.py") for p in paths)
    finally:
        store.close()
