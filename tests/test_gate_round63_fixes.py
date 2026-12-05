"""Release-gate Round 63 regression tests (#849)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import own_module

from cairnmind.config import Settings
from cairnmind.memory import impact_docs
from cairnmind.memory import pulse as pulse_mod
from cairnmind.memory.pulse import (
    _check_snapshot_and_locks,
    _git_toplevel,
    _has_git_marker,
    _has_link_along,
    _stat_and_hash_under_root,
    _verify_snapshot_dir,
    run_pulse,
)
from cairnmind.scip.ingest_walk import normalize_safe_rel_path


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


def test_pulse_stat_and_hash_rejects_escape_paths_and_handles_missing_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    target = root / "sub" / "app.py"
    target.write_text("X = 1\n", encoding="utf-8", newline="\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE = 1\n", encoding="utf-8", newline="\n")
    reg_file = tmp_path / "not_a_dir.txt"
    reg_file.write_text("FILE\n", encoding="utf-8", newline="\n")

    for bad_rel in (
        str(outside.resolve()),
        "/etc/passwd",
        r"\secret.txt",
        r"C:\secret.txt",
        "C:secret.txt",
        "sub/D:secret.txt",
        "sub/D:dir/secret.txt",
        "a\x00b",
    ):
        assert _stat_and_hash_under_root(root, bad_rel) == ("invalid", None)
    assert _stat_and_hash_under_root(reg_file, "app.py") == ("missing", None)
    assert _has_link_along(root, "sub/D:secret.txt") is True

    own_module(monkeypatch, pulse_mod, "os", O_DIRECTORY=0, O_NOFOLLOW=0)
    for bad_rel in (
        str(outside.resolve()),
        "/etc/passwd",
        r"\secret.txt",
        r"C:\secret.txt",
        "C:secret.txt",
        "sub/D:secret.txt",
        "sub/D:dir/secret.txt",
        "a\x00b",
    ):
        assert _stat_and_hash_under_root(root, bad_rel) == ("invalid", None)
    assert _stat_and_hash_under_root(reg_file, "app.py") == ("missing", None)

    real_is_link = pulse_mod.is_link
    monkeypatch.setattr(
        pulse_mod,
        "is_link",
        lambda p: (_ for _ in ()).throw(PermissionError(13, "EACCES")) if Path(p) == root else real_is_link(p),
    )
    assert _stat_and_hash_under_root(root, "sub/app.py") == ("invalid", None)

    monkeypatch.setattr(pulse_mod, "is_link", real_is_link)
    real_is_dir = Path.is_dir

    def denied_dir(self: Path) -> bool:
        if self == root / "sub":
            raise PermissionError(13, "EACCES", str(self))
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", denied_dir)
    assert _stat_and_hash_under_root(root, "sub/app.py") == ("invalid", None)

    monkeypatch.setattr(Path, "is_dir", real_is_dir)
    real_exists = Path.exists

    def overlong_exists(self: Path) -> bool:
        if self == root / "sub":
            raise OSError(63, "File name too long", str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", overlong_exists)
    assert _stat_and_hash_under_root(root, "sub/app.py") == ("invalid", None)


def test_run_pulse_lock_git_and_snapshot_oserror_do_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "memory"
    data_dir.mkdir()
    settings = Settings.load(data_dir, create=True)
    top_lock = data_dir / "migration.lock"
    real_exists = Path.exists

    def denied_lock_exists(self: Path) -> bool:
        if self == top_lock:
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", denied_lock_exists)
    report = run_pulse(settings)
    assert report["status"] == "broken"
    assert report["would_block_done"] is True
    assert report["integrity_errors"]

    non_git = tmp_path / "plain_dir"
    non_git.mkdir()

    def denied_git_exists(self: Path) -> bool:
        if self.name == ".git":
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", denied_git_exists)
    assert _has_git_marker(non_git) is False
    assert _git_toplevel(non_git) is None

    monkeypatch.setattr(Path, "exists", real_exists)
    real_is_link = pulse_mod.is_link
    (non_git / ".memory").mkdir()
    monkeypatch.setattr(
        pulse_mod,
        "is_link",
        lambda p: (_ for _ in ()).throw(PermissionError(13, "EACCES")) if Path(p) == non_git / ".memory" else real_is_link(p),
    )
    b_refs, i_errs = _check_snapshot_and_locks(settings, non_git, None, {}, {"available": False})
    assert b_refs and i_errs

    # Snapshot manifest object paths with Windows drive prefixes must be rejected cleanly.
    from cairnmind.memory.memory import FORMATS, VERSION

    snap_repo = tmp_path / "snap-repo"
    snap_dir = snap_repo / ".memory" / "cairnmind"
    snap_dir.mkdir(parents=True)
    bad_manifest = {
        "format": next(iter(FORMATS)),
        "version": VERSION,
        "objects": {
            "sources": [
                {"path": "D:secret.json"},
                {"path": "sub/D:secret.json"},
                {"path": "C:manifest.json"},
            ]
        },
    }
    (snap_dir / "manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8", newline="\n")
    snap_refs: list[str] = []
    _verify_snapshot_dir(snap_dir, snap_repo, {"available": False}, snap_refs)
    assert any("D:secret.json" in r for r in snap_refs), snap_refs
    assert any("sub/D:secret.json" in r for r in snap_refs), snap_refs
    assert any("C:manifest.json" in r for r in snap_refs), snap_refs


def test_impact_docs_fails_closed_and_counts_unreadable_or_symlinked_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Platform-independent check via mocked git ls-files output (POSIX-only filenames can appear across clones).
    mock_repo = tmp_path / "mock-repo"
    (mock_repo / "docs").mkdir(parents=True)
    (mock_repo / "docs" / "ok.md").write_text("See `refresh_token`.\n", encoding="utf-8", newline="\n")

    fake_ls = b"\\secret.md\x00C:secret.md\x00sub/D:secret.md\x00foo\\bar.md\x00docs/ok.md\x00"
    assert normalize_safe_rel_path("sub/D:secret.md") is None
    assert normalize_safe_rel_path("sub/D:dir/secret.md") is None
    assert impact_docs._doc_is_absent(mock_repo, "sub/D:secret.md") is False
    with monkeypatch.context() as mp:
        mp.setattr(impact_docs, "_git_bytes", lambda _r, *_a: fake_ls)
        assert impact_docs._doc_names(mock_repo) == ["docs/ok.md"]
        (mock_repo / ".cairnmindignore").write_text("*.md\n", encoding="utf-8", newline="\n")
        assert impact_docs._doc_names(mock_repo) == []

    # Deleted doc vs unreadable parent directory check for skipped_documents.
    repo_skip = tmp_path / "skip-repo"
    _init_git_repo(
        repo_skip,
        {
            "a.py": "def refresh_token():\n    return 1\n",
            "docs/deleted.md": "Uses `refresh_token`.\n",
            "docs/sub/locked.md": "Uses `refresh_token`.\n",
        },
    )
    (repo_skip / "docs" / "deleted.md").unlink()
    real_lstat = os.lstat

    def denied_lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if Path(str(path)) == repo_skip / "docs" / "sub":
            raise PermissionError(13, "EACCES", str(path))
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        own_module(mp, impact_docs, "os", lstat=denied_lstat)
        mp.setattr(impact_docs, "_doc_text", lambda _r, _rr, _d: None)
        skip_res = impact_docs.documentation_mentions(repo_skip, set(), {"a.py": {"refresh_token": "modified"}})
        assert skip_res["skipped_documents"] == 1

    # End-to-end Git check on POSIX where backslash/colon names and directory symlinks exist on disk.
    if sys.platform != "win32":
        repo = tmp_path / "posix-repo"
        _init_git_repo(
            repo,
            {
                "a.py": "def refresh_token():\n    return 1\n",
                "docs/visible.md": "Uses `refresh_token`.\n",
                "docs/ext/page.md": "Uses `refresh_token`.\n",
            },
        )
        (repo / ".gitignore").write_text("tracked-ignored.md\n", encoding="utf-8", newline="\n")
        (repo / ".cairnmindignore").write_text("foo\\\\bar.md\n*.secret.md\n", encoding="utf-8", newline="\n")
        for fname in (r"\secret.md", "C:secret.md", r"foo\bar.md"):
            (repo / fname).write_text("Hidden `refresh_token`.\n", encoding="utf-8", newline="\n")
        subprocess.run(
            ["git", "-C", str(repo), "add", "-f", r"\secret.md", "C:secret.md", ".gitignore"],
            check=True,
            capture_output=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-qm", "add special names"],
            check=True,
            capture_output=True,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )

        names = impact_docs._doc_names(repo)
        assert names == ["docs/ext/page.md", "docs/visible.md"], names
        mentions = impact_docs.documentation_mentions(repo, set(), {"a.py": {"refresh_token": "modified"}})
        doc_paths = [entry["path"] for entry in mentions["documents"]]
        assert doc_paths == ["docs/ext/page.md", "docs/visible.md"], doc_paths

        # Replace docs/ext dir with a symlink outside the worktree (where page.md does not exist): must count skipped.
        outside_dir = tmp_path / "outside-empty"
        outside_dir.mkdir()
        (repo / "docs" / "ext" / "page.md").unlink()
        (repo / "docs" / "ext").rmdir()
        os.symlink(outside_dir, repo / "docs" / "ext")
        mentions_sym = impact_docs.documentation_mentions(repo, set(), {"a.py": {"refresh_token": "modified"}})
        assert mentions_sym["skipped_documents"] == 1
