"""Release-gate Round 52 regression tests (#837)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
from conftest import make_symlink_or_skip, own_module

from cairnmind.config import Settings
from cairnmind.memory import impact, impact_docs, scan
from cairnmind.storage import engine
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


def test_settings_url_brackets_ipv6_without_double_bracketing(tmp_path: Path) -> None:
    s_v6 = Settings.load(tmp_path / "v6", create=True)
    s_v6.host = "::1"
    s_v6.port = 8765
    assert s_v6.url == "http://[::1]:8765"
    assert httpx.URL(s_v6.url).host == "::1"
    assert httpx.URL(s_v6.url).port == 8765
    assert urlparse(s_v6.url).hostname == "::1"

    s_bracketed = Settings.load(tmp_path / "v6b", create=True)
    s_bracketed.host = "[::1]"
    s_bracketed.port = 8766
    assert s_bracketed.url == "http://[::1]:8766"

    s_v4 = Settings.load(tmp_path / "v4", create=True)
    s_v4.host = "127.0.0.1"
    s_v4.port = 8765
    assert s_v4.url == "http://127.0.0.1:8765"


def test_install_engine_stages_distribution_and_recovers_partial_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAIRNMIND_ARCADE_CONNECT_URL", raising=False)
    monkeypatch.delenv("DEVBRAIN_ARCADE_CONNECT_URL", raising=False)
    dist = tmp_path / "dist"
    (dist / "lib").mkdir(parents=True)
    (dist / "lib" / "arcade.jar").write_bytes(b"jar-bytes")

    # 1. Interrupted copytree leaves no partial destination behind
    s1 = Settings.load(tmp_path / "m1", create=True)
    dest1 = engine.runtime_dir(s1)

    def failing_copytree(src, dst, *args, **kwargs):
        Path(dst).mkdir(parents=True, exist_ok=True)
        (Path(dst) / "partial.txt").write_text("half", encoding="utf-8")
        raise OSError("disk interrupted")

    with monkeypatch.context() as mp:
        own_module(mp, engine, "shutil", copytree=failing_copytree)
        with pytest.raises(OSError, match="disk interrupted"):
            engine.install_engine(s1, distribution=dist)
    assert not dest1.exists()

    # 2. Pre-existing partial non-empty directory without lib/ is replaced cleanly
    s2 = Settings.load(tmp_path / "m2", create=True)
    dest2 = engine.runtime_dir(s2)
    engine.ensure_private_dir(dest2.parent)
    dest2.mkdir()
    (dest2 / "leftover.txt").write_text("stale", encoding="utf-8")
    installed = engine.install_engine(s2, distribution=dist)
    assert installed == dest2
    assert (dest2 / "lib" / "arcade.jar").read_bytes() == b"jar-bytes"
    assert not (dest2 / "leftover.txt").exists()

    # 3. Symlinked destination is refused without touching target
    s3 = Settings.load(tmp_path / "m3", create=True)
    dest3 = engine.runtime_dir(s3)
    engine.ensure_private_dir(dest3.parent)
    outside = tmp_path / "outside-target"
    (outside / "lib").mkdir(parents=True)
    make_symlink_or_skip(dest3, outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        engine.install_engine(s3, distribution=dist)


def test_impact_and_scan_enforce_cairnmindignore_tracked_gitignore_secrets_and_excluded_dirs(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_repo(
        repo,
        {
            ".gitignore": "tracked_ignored.py\ntracked_ignored.md\n",
            ".cairnmindignore": "secret_mod.py\nprivate_docs/\nignored_old.py\nignored_new.py\n",
            "app.py": "def handle_auth_token():\n    return 1\n",
            "visible_old.py": "def v_old():\n    return 1\n",
            "ignored_old.py": "def i_old():\n    return 1\n",
            "tracked_ignored.py": "def old_secret_fn():\n    return 1\n",
            "tracked_ignored.md": "Mentions handle_auth_token.\n",
            "docs/visible.md": "Mentions handle_auth_token.\n",
        },
    )
    # Force-add gitignored files so they are tracked before committing changes below
    _git(repo, "add", "-f", "tracked_ignored.py", "tracked_ignored.md")
    _git(repo, "commit", "-qm", "track ignored files")

    # Mutate repo: visible code, cross-boundary renames, tracked ignored, untracked secret, cairnmindignore code & docs
    (repo / "app.py").write_text("def handle_auth_token():\n    return 2\n", encoding="utf-8", newline="\n")
    (repo / ".gitignore").write_text("tracked_ignored.py\ntracked_ignored.md\n*.log\n", encoding="utf-8", newline="\n")
    (repo / "tracked_ignored.py").write_text("def secret_gitignored_fn():\n    return 2\n", encoding="utf-8", newline="\n")
    (repo / "tracked_ignored.md").write_text("Still mentions handle_auth_token().\n", encoding="utf-8", newline="\n")
    (repo / "secret_mod.py").write_text("def secret_cairnmindignore_fn():\n    return 1\n", encoding="utf-8", newline="\n")
    (repo / "credentials.json").write_text('{"token": "abc"}\n', encoding="utf-8", newline="\n")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "pkg.py").write_text("def nm_fn():\n    return 1\n", encoding="utf-8", newline="\n")
    (repo / "private_docs").mkdir()
    (repo / "private_docs" / "notes.md").write_text("Calls handle_auth_token().\n", encoding="utf-8", newline="\n")
    (repo / "ignored_old.py").rename(repo / "visible_new.py")
    (repo / "visible_old.py").rename(repo / "ignored_new.py")

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        rep = impact.build_impact(store, proj["id"], base_sha)
        changed_map = {item["path"]: item for item in rep["changed_files"]}

        # Visible files + .gitignore remain reported
        assert "app.py" in changed_map
        assert ".gitignore" in changed_map
        assert changed_map["visible_new.py"]["change"] == "added"
        assert "renamed_from" not in changed_map["visible_new.py"]
        assert changed_map["visible_old.py"]["change"] == "deleted"
        assert "renamed_to" not in changed_map["visible_old.py"]

        # Excluded/ignored files must never appear
        for hidden in (
            "secret_mod.py",
            "tracked_ignored.py",
            "tracked_ignored.md",
            "credentials.json",
            "node_modules/pkg.py",
            "private_docs/notes.md",
            "ignored_old.py",
            "ignored_new.py",
        ):
            assert hidden not in changed_map, f"{hidden} leaked into changed_files"

        doc_paths = {d["path"] for d in rep["documentation"]["documents"]}
        assert "docs/visible.md" in doc_paths
        assert "private_docs/notes.md" not in doc_paths
        assert "tracked_ignored.md" not in doc_paths

        # Stage and commit to test scan._diff_commits(A..B) as well
        _git(repo, "add", "-f", "app.py", ".gitignore", "tracked_ignored.py", "tracked_ignored.md", "secret_mod.py", "visible_new.py", "visible_old.py", "ignored_old.py", "ignored_new.py")
        _git(repo, "commit", "-qm", "second")
        head_sha = _git(repo, "rev-parse", "HEAD")

        diff_map = scan._diff_commits(repo, base_sha, head_sha)
        assert "app.py" in diff_map
        assert diff_map["visible_new.py"] == {"change": "added"}
        assert diff_map["visible_old.py"] == {"change": "deleted"}
        for hidden in ("secret_mod.py", "tracked_ignored.py", "ignored_old.py", "ignored_new.py"):
            assert hidden not in diff_map, f"{hidden} leaked into scan._diff_commits"

        # Verify documentation_mentions standalone as well
        docs_res = impact_docs.documentation_mentions(repo, changed_map, {"app.py": {"handle_auth_token": "modified"}})
        assert {d["path"] for d in docs_res["documents"]} == {"docs/visible.md"}
    finally:
        store.close()
