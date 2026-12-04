"""Release-gate Round 27 regression tests (#764)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from cairnmind.config import Settings
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.pulse import (
    _check_snapshot_and_locks,
    _file_sha256,
    _source_relative_path,
    _stat_and_hash_under_root,
    is_managed_config_path,
    run_pulse,
)
from cairnmind.pal.path_spelling import canonical_disk_path, ignores_case
from cairnmind.store import Store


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


def test_is_managed_config_path_normalizes_dotdot_and_backslashes() -> None:
    assert is_managed_config_path("sub/../.cairnmind/secrets.json") is True
    assert is_managed_config_path("sub\\..\\.mcp.json") is True
    assert is_managed_config_path("a/b/../../.devbrain/x") is True
    assert is_managed_config_path("./sub/../AGENTS.md") is True
    assert is_managed_config_path("sub/../../outside.txt") is False
    assert is_managed_config_path("..") is False
    assert is_managed_config_path("/etc/passwd") is False
    assert is_managed_config_path("sub\x00/.mcp.json") is False


def test_pulse_source_relative_path_rejects_traversal_symlinks_nested_and_local_bindings(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    nested = Path(".worktrees/wt2/.memory/cairnmind")
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_SECRET = 1\n", encoding="utf-8", newline="\n")
    (root / "sub").mkdir(parents=True, exist_ok=True)
    (root / nested).mkdir(parents=True, exist_ok=True)
    (root / ".cairnmind").mkdir(parents=True, exist_ok=True)
    (root / ".cairnmind" / "secrets.json").write_text("{\"token\": \"abc\"}\n", encoding="utf-8", newline="\n")
    (root / "legit.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
    (root / nested / "inner.json").write_text("{\"snap\": 1}\n", encoding="utf-8", newline="\n")

    # Symlinks inside root pointing outside, to managed .cairnmind, and broken target.
    out_link = root / "out_link.txt"
    cfg_link = root / "cfg_link.json"
    broken_link = root / "broken_link.txt"
    try:
        os.symlink(outside, out_link)
        os.symlink(root / ".cairnmind" / "secrets.json", cfg_link)
        os.symlink(tmp_path / "does_not_exist.txt", broken_link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable on this platform: {exc}")

    # Direct relative traversal and managed-config traversal.
    for bad in (
        "sub/../../outside.txt",
        "sub\\..\\..\\outside.txt",
        "sub/../.cairnmind/secrets.json",
        "sub\\..\\.mcp.json",
        ".git/config",
        "sub/../.git/HEAD",
        "out_link.txt",
        "cfg_link.json",
        "broken_link.txt",
        str(out_link),
        str(cfg_link),
        ".worktrees/wt2/.memory/cairnmind/inner.json",
        "foo\x00bar.py",
    ):
        src = {"id": "s-bad", "kind": "code", "uri": bad, "metadata": {"path": bad}}
        assert _source_relative_path(src, root, nested=(nested,)) is None, bad

    # Symlink itself cannot be hashed by _file_sha256.
    assert _file_sha256(out_link) is None
    assert _file_sha256(cfg_link) is None
    assert _file_sha256(root / "legit.py") == hashlib.sha256(b"X = 1\n").hexdigest()

    # Legitimate in-repo path works.
    good_src = {"id": "s-ok", "kind": "code", "uri": "legit.py", "metadata": {"path": "legit.py"}}
    assert _source_relative_path(good_src, root, nested=(nested,)) == "legit.py"

    # Two-tier binding isolation: local wt1 -> wt2 binding does not map non-imported source,
    # whereas foreign binding maps when origin is not a registered local root.
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _init_git_repo(wt1, {"app.py": "A = 1\n"})
    _git(wt1, "worktree", "add", "-q", "-b", "wt2-r27", str(wt2))
    data_dir = tmp_path / "db"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r27-bind", wt1)
        pid = proj["id"]
        store.add_project_root(pid, wt2)
        c_wt1 = canonical_disk_path(wt1)
        c_wt2 = canonical_disk_path(wt2)
        foreign = "/foreign/repo"

        local_src = store.snapshot(
            pid,
            str(c_wt1 / "app.py"),
            "A = 1\n",
            "code",
            {"root": str(c_wt1), "path": str(c_wt1 / "app.py"), "relative_path": "app.py"},
        )
        foreign_src = store.snapshot(
            pid,
            f"{foreign}/app.py",
            "A = 1\n",
            "code",
            {"root": foreign, "path": f"{foreign}/app.py", "relative_path": "app.py"},
        )
        all_b = [
            (Path(c_wt1), Path(c_wt2)),
            (Path(foreign), Path(c_wt2)),
        ]
        for_b = [(Path(foreign), Path(c_wt2))]
        assert _source_relative_path(
            local_src,
            c_wt2,
            store=store,
            project_id=pid,
            imported=set(),
            bindings=all_b,
            foreign_bindings=for_b,
        ) is None
        assert _source_relative_path(
            foreign_src,
            c_wt2,
            store=store,
            project_id=pid,
            imported=set(),
            bindings=all_b,
            foreign_bindings=for_b,
        ) == "app.py"
    finally:
        store.close()


def test_import_snapshot_and_run_pulse_ignore_traversal_and_symlink_sources(tmp_path: Path) -> None:
    outside_match = tmp_path / "outside_match.txt"
    outside_diff = tmp_path / "outside_diff.txt"
    outside_match.write_text("OUTSIDE_VALUE = 1\n", encoding="utf-8", newline="\n")
    outside_diff.write_text("OUTSIDE_CHANGED = 2\n", encoding="utf-8", newline="\n")

    src_repo = tmp_path / "src_repo"
    (src_repo / "sub").mkdir(parents=True)
    (src_repo / "good.py").write_text("GOOD = 1\n", encoding="utf-8", newline="\n")

    src_data = tmp_path / "src_db"
    src_settings = Settings(data_dir=src_data, storage_backend="sqlite")
    src_settings.save()
    src_store = Store(src_data, settings=src_settings)
    try:
        proj = src_store.add_project("r27-import", src_repo)
        pid = proj["id"]
        good_src = src_store.snapshot(pid, "good.py", "GOOD = 1\n", "code", {})
        bad_trav_diff = src_store.snapshot(pid, "sub/../../outside_diff.txt", "OUTSIDE_ORIG = 1\n", "code", {})
        bad_trav_match = src_store.snapshot(pid, "sub/../../outside_match.txt", "OUTSIDE_VALUE = 1\n", "code", {})
        bad_win = src_store.snapshot(pid, "sub\\..\\..\\outside_diff.txt", "OUTSIDE_ORIG = 1\n", "code", {})
        bad_cfg = src_store.snapshot(pid, "sub/../.cairnmind/secrets.json", "{\"k\": 1}\n", "code", {})
        bad_link = src_store.snapshot(pid, "link_out.txt", "OUTSIDE_ORIG = 1\n", "code", {})

        for idx, srow in enumerate((good_src, bad_trav_diff, bad_trav_match, bad_win, bad_cfg, bad_link)):
            src_store.remember(
                pid,
                {
                    "kind": "decision",
                    "key": f"dec-{idx}-{uuid4().hex[:6]}",
                    "content": f"Decision {idx}",
                    "metadata": {},
                },
                [srow["id"]],
            )
        exported = MemoryManager(src_store).snapshot(pid, worktree=src_repo, profile="full", include_transcripts=True)
    finally:
        src_store.close()

    dst_repo = tmp_path / "dst_repo"
    (dst_repo / "sub").mkdir(parents=True)
    (dst_repo / "good.py").write_text("GOOD = 999\n", encoding="utf-8", newline="\n")
    (dst_repo / ".cairnmind").mkdir(parents=True)
    (dst_repo / ".cairnmind" / "secrets.json").write_text("{\"k\": 999}\n", encoding="utf-8", newline="\n")
    try:
        os.symlink(outside_diff, dst_repo / "link_out.txt")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable on this platform: {exc}")

    dst_data = tmp_path / "dst_db"
    dst_settings = Settings(data_dir=dst_data, storage_backend="sqlite")
    dst_settings.save()
    dst_store = Store(dst_data, settings=dst_settings)
    try:
        MemoryManager(dst_store).import_snapshot(Path(exported["path"]), dst_repo)
        report = run_pulse(dst_settings, pid, worktree=dst_repo, store=dst_store)
        assert report["status"] == "drift", report
        assert report["drift_files"] == ["good.py"]
    finally:
        dst_store.close()


def test_pulse_case_insensitive_internal_symlinks_stat_hash_and_snapshot_symlinks(tmp_path: Path) -> None:
    root = canonical_disk_path(tmp_path / "repo_v2")
    root.mkdir(parents=True, exist_ok=True)
    nested = Path(".worktrees/wt2/.memory/cairnmind")
    (root / nested).mkdir(parents=True, exist_ok=True)
    (root / nested / "inner.json").write_text("{\"snap\": 1}\n", encoding="utf-8", newline="\n")
    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8", newline="\n")
    (root / ".cairnmind").mkdir(parents=True, exist_ok=True)
    (root / ".cairnmind" / "secrets.json").write_text("{\"s\": 1}\n", encoding="utf-8", newline="\n")
    (root / ".mcp.json").write_text("{}\n", encoding="utf-8", newline="\n")
    legit = root / "legit.py"
    legit.write_text("LEGIT = 1\n", encoding="utf-8", newline="\n")
    (root / "sub").mkdir(parents=True, exist_ok=True)

    # 1. Case-insensitive managed config helper checks + .git casefold check.
    assert is_managed_config_path("sub/../.CAIRNMIND/secrets.json", case_insensitive=True) is True
    assert is_managed_config_path(".MCP.JSON", case_insensitive=True) is True
    assert is_managed_config_path(".GiT/config", case_insensitive=True) is False
    for git_var in (".GIT/config", ".Git/HEAD", "sub/../.GIT/config"):
        assert _source_relative_path({"id": "s-git", "kind": "code", "uri": git_var, "metadata": {}}, root) is None
    if ignores_case(root):
        for ci_bad in (
            ".CAIRNMIND/secrets.json",
            ".MCP.json",
            ".WORKTREES/wt2/.memory/cairnmind/inner.json",
        ):
            src_ci = {"id": "s-ci", "kind": "code", "uri": ci_bad, "metadata": {"path": ci_bad}}
            assert _source_relative_path(src_ci, root, nested=(nested,)) is None, ci_bad

    # 2. Internal live and broken symlinks across non-canonical/case-variant absolute prefixes.
    live_in_link = root / "link_to_legit.py"
    broken_in_link = root / "broken_inside.py"
    sub_link = root / "sub" / "link_dir"
    ext_dir = tmp_path / "ext_dir"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "file.py").write_text("EXT = 1\n", encoding="utf-8", newline="\n")
    try:
        os.symlink(legit, live_in_link)
        os.symlink(root / "missing_inside.py", broken_in_link)
        os.symlink(ext_dir, sub_link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable on this platform: {exc}")

    prefixes = [str(root)]
    if str(root).startswith("/private/var/"):
        prefixes.append(str(root).removeprefix("/private"))
    if ignores_case(root):
        prefixes.append(str(root).upper())
    for pfx in prefixes:
        for name in ("link_to_legit.py", "broken_inside.py", "sub/link_dir/file.py"):
            abs_cand = f"{pfx}/{name}"
            src_abs = {"id": "s-abs", "kind": "code", "uri": abs_cand, "metadata": {"path": abs_cand}}
            assert _source_relative_path(src_abs, root) is None, abs_cand

    # 3. _stat_and_hash_under_root atomic regular-file / link / missing / fast_match semantics.
    st = legit.stat()
    assert _stat_and_hash_under_root(root, "legit.py", fast_match=(st.st_mtime_ns, st.st_size)) == ("unchanged", None)
    assert _stat_and_hash_under_root(root, "legit.py") == ("ok", hashlib.sha256(b"LEGIT = 1\n").hexdigest())
    assert _stat_and_hash_under_root(root, "missing.py") == ("missing", None)
    assert _stat_and_hash_under_root(root, "link_to_legit.py") == ("invalid", None)
    assert _stat_and_hash_under_root(root, "broken_inside.py") == ("invalid", None)
    assert _stat_and_hash_under_root(root, "sub") == ("invalid", None)

    # 4. Snapshot directory symlink checks in _check_snapshot_and_locks / _verify_snapshot_dir.
    ext_snap = tmp_path / "ext_snap"
    ext_snap.mkdir(parents=True, exist_ok=True)
    obj_rel = "objects/" + ("a" * 64) + ".json"
    (ext_snap / "objects").mkdir(parents=True, exist_ok=True)
    (ext_snap / obj_rel).write_text("{}\n", encoding="utf-8", newline="\n")
    from cairnmind.memory.memory import FORMATS, VERSION

    manifest_doc = {
        "format": sorted(FORMATS)[0],
        "format_version": VERSION,
        "objects": {"sources": [{"id": "s1", "path": obj_rel}]},
    }
    (ext_snap / "manifest.json").write_text(json.dumps(manifest_doc), encoding="utf-8", newline="\n")

    settings = Settings(data_dir=tmp_path / "db_snap", storage_backend="sqlite")
    settings.save()

    # Case A: root/.memory symlinked to external dir containing cairnmind/manifest.json.
    snap_repo_a = tmp_path / "snap_repo_a"
    snap_repo_a.mkdir(parents=True, exist_ok=True)
    mem_parent_target = tmp_path / "mem_parent_target"
    (mem_parent_target / "cairnmind").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ext_snap / "manifest.json", mem_parent_target / "cairnmind" / "manifest.json")
    os.symlink(mem_parent_target, snap_repo_a / ".memory")
    broken_a, _ = _check_snapshot_and_locks(settings, snap_repo_a, None, {}, {"available": False})
    assert "snapshot:.memory is missing or symlink" in broken_a

    # Case B: root/.memory/cairnmind symlinked directly to external snapshot dir.
    snap_repo_b = tmp_path / "snap_repo_b"
    (snap_repo_b / ".memory").mkdir(parents=True, exist_ok=True)
    os.symlink(ext_snap, snap_repo_b / ".memory" / "cairnmind")
    broken_b, _ = _check_snapshot_and_locks(settings, snap_repo_b, None, {}, {"available": False})
    assert "snapshot:.memory/cairnmind is missing or symlink" in broken_b

    # Case C: root/.memory/cairnmind is real dir, but objects/ is a symlink.
    snap_repo_c = tmp_path / "snap_repo_c"
    (snap_repo_c / ".memory" / "cairnmind").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ext_snap / "manifest.json", snap_repo_c / ".memory" / "cairnmind" / "manifest.json")
    os.symlink(ext_snap / "objects", snap_repo_c / ".memory" / "cairnmind" / "objects")
    broken_c, _ = _check_snapshot_and_locks(settings, snap_repo_c, None, {}, {"available": False})
    assert f"snapshot:missing object {obj_rel}" in broken_c
