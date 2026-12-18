"""Fast, read-only project memory consistency micro-audit (`cairnmind pulse`).

Performs four read-only checks without starting the engine/service, without creating
lock or temporary files, and without running full-text reindexing:
1. Git & fingerprint drift check (targeted to dirty/cited paths, never scanning 50k files).
2. Test freshness check (mirrors `verification.validate_completion` rules).
3. Degraded evidence audit (`origin_evidence: degraded` / external & third-party writes).
4. Snapshot & reference integrity (`.memory/cairnmind/`, DB references, lock/migration marks).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import sqlite3
import stat
import subprocess
import sys
import time
import unicodedata
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import unquote

from cairnmind.config import Settings, default_data_dir
from cairnmind.memory.evidence import evidence_states, third_party_origin
from cairnmind.memory.memory_paths import (
    MEMORY_DIRECTORIES,
    MEMORY_RELATIVE,
    bound_metadata,
    foreign_memory_bindings,
    git_pathspec,
    has_control_chars,
    imported_source_ids,
    is_reserved_below,
    is_reserved_memory,
    memory_bindings,
    nested_reserved,
    normalize_file_uri_path,
    origin_relative_parts,
    snapshot_directory,
    source_expected_sha256,
    strip_relative_prefix,
)
from cairnmind.pal.file_locks import is_exclusively_locked
from cairnmind.pal.path_spelling import (
    canonical_disk_path,
    ignores_case,
    path_within,
    relative_path_within,
    resolve_under_roots,
    same_path,
)
from cairnmind.pal.private_files import is_link, open_no_follow
from cairnmind.pal.process_control import format_command
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.scip.ignore_rules import escapes_root
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.database_mode import describe as describe_storage
from cairnmind.storage.storage_query import asc, db_find, eq, is_in
from cairnmind.storage.storage_query import desc as order_desc
from cairnmind.storage.store_readonly import StoreNotReady
from cairnmind.store import Store, degraded_origin

log = logging.getLogger(__name__)

# Client/Cairnmind-managed config files that must never trigger false code drift.
MANAGED_CONFIG_FILES = frozenset({
    ".mcp.json",
    ".cursor/mcp.json",
    ".vscode/mcp.json",
    ".roo/mcp.json",
    ".codex/config.toml",
    ".codex/hooks.json",
    ".claude/settings.local.json",
    ".claude/agents/cairnmind-recorder.md",
    ".gemini/settings.json",
    ".zed/settings.json",
    "AGENTS.md",
    "CLAUDE.md",
})

MANAGED_CONFIG_PREFIXES = (".cairnmind/", ".devbrain/")
MANAGED_BACKUP_MARKERS = (".cairnmind.bak", ".cairnmind-backup-", ".devbrain-backup-")
_MANAGED_CONFIG_FILES_CF = frozenset(p.casefold() for p in MANAGED_CONFIG_FILES) | {".cairnmind", ".devbrain"}
_MANAGED_CONFIG_PREFIXES_CF = tuple(p.casefold() for p in MANAGED_CONFIG_PREFIXES)
_MANAGED_BACKUP_MARKERS_CF = tuple(m.casefold() for m in MANAGED_BACKUP_MARKERS)

_FILE_KINDS = ("code", "document", "file")
_ACTIVE_TASK_STATES = ("in_progress", "needs_test", "needs_review")
_SMALL_REPO_FILE_LIMIT = 500
_NO_GIT_SOURCE_LIMIT = 2000


def _strip_dot_slash(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.rstrip("/")


def is_managed_config_path(relative: str, *, case_insensitive: bool = False) -> bool:
    """Whether a repo-relative POSIX path is a Cairnmind-managed config or backup file."""
    if not isinstance(relative, str) or "\x00" in relative:
        return False
    collapsed = posixpath.normpath(relative.replace("\\", "/"))
    norm = _strip_dot_slash(collapsed)
    if norm in ("", ".", "..") or norm.startswith(("/", "../")):
        return False
    if case_insensitive:
        norm_cf = norm.casefold()
        if norm_cf in _MANAGED_CONFIG_FILES_CF:
            return True
        if any(norm_cf.startswith(prefix) for prefix in _MANAGED_CONFIG_PREFIXES_CF):
            return True
        name_cf = PurePosixPath(norm_cf).name
        return any(marker in name_cf for marker in _MANAGED_BACKUP_MARKERS_CF)
    if norm in MANAGED_CONFIG_FILES or norm in (".cairnmind", ".devbrain"):
        return True
    if any(norm.startswith(prefix) for prefix in MANAGED_CONFIG_PREFIXES):
        return True
    name = PurePosixPath(norm).name
    return any(marker in name for marker in MANAGED_BACKUP_MARKERS)


def _is_nested_reserved(
    rel: str,
    nested: tuple[Path, ...],
    *,
    case_insensitive: bool,
    normalize_nfc: bool = True,
) -> bool:
    return is_reserved_below(rel, nested, case_insensitive=case_insensitive, normalize_nfc=normalize_nfc)


def _git_run(root: Path, *args: str, timeout: float = 5.0) -> subprocess.CompletedProcess[bytes] | None:
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

    try:
        return subprocess.run(
            safe_git_argv(root, *args),
            capture_output=True,
            timeout=timeout,
            check=False,
            env=safe_git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _hash_open_fd(fd: int, *, fast_match: tuple[int, int] | None = None) -> tuple[str, str | None]:
    closed = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "invalid", None
        if fast_match is not None and (st.st_mtime_ns, st.st_size) == fast_match:
            return "unchanged", None
        digest = hashlib.sha256()
        closed = True
        with os.fdopen(fd, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return "ok", digest.hexdigest()
    except OSError:
        return "invalid", None
    finally:
        if not closed:
            with suppress(OSError):
                os.close(fd)


def _safe_rel_posix_parts(rel_posix: Any) -> tuple[str, ...] | None:
    if not isinstance(rel_posix, str) or not rel_posix or "\x00" in rel_posix or "\\" in rel_posix:
        return None
    win_rel = PureWindowsPath(rel_posix)
    if rel_posix.startswith("/") or win_rel.is_absolute() or bool(win_rel.drive) or bool(win_rel.root):
        return None
    parts = PurePosixPath(rel_posix).parts
    if not parts or any(
        p in ("", ".", "..", "/")
        or bool(PureWindowsPath(p).drive)
        or bool(PureWindowsPath(p).root)
        for p in parts
    ):
        return None
    return parts


def _stat_and_hash_under_root(
    root: Path,
    rel_posix: str,
    *,
    fast_match: tuple[int, int] | None = None,
) -> tuple[str, str | None]:
    """Safely open/stat/hash `root / rel_posix` without following symlinks or reparse points."""
    parts = _safe_rel_posix_parts(rel_posix)
    if parts is None:
        return "invalid", None
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    if o_dir and o_nofollow:
        dir_fd = -1
        try:
            dir_fd = os.open(root, os.O_RDONLY | o_dir | o_cloexec)
            for part in parts[:-1]:
                try:
                    next_fd = os.open(part, os.O_RDONLY | o_dir | o_nofollow | o_cloexec, dir_fd=dir_fd)
                except (FileNotFoundError, NotADirectoryError):
                    return "missing", None
                except OSError:
                    return "invalid", None
                prev_fd = dir_fd
                dir_fd = next_fd
                os.close(prev_fd)
            try:
                fd = os.open(parts[-1], os.O_RDONLY | o_nofollow | o_cloexec, dir_fd=dir_fd)
            except FileNotFoundError:
                return "missing", None
            except OSError:
                return "invalid", None
        except (FileNotFoundError, NotADirectoryError):
            return "missing", None
        except OSError:
            return "invalid", None
        finally:
            if dir_fd >= 0:
                with suppress(OSError):
                    os.close(dir_fd)
        return _hash_open_fd(fd, fast_match=fast_match)

    try:
        if is_link(root):
            return "invalid", None
        if not root.exists() or not root.is_dir():
            return "missing", None
        cur = root
        for part in parts[:-1]:
            cur = cur / part
            if is_link(cur):
                return "invalid", None
            if not cur.exists() or not cur.is_dir():
                return "missing", None
        target = cur / parts[-1]
        if is_link(target):
            return "invalid", None
    except (FileNotFoundError, NotADirectoryError):
        return "missing", None
    except OSError:
        return "invalid", None
    try:
        fd = open_no_follow(target, os.O_RDONLY)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "invalid", None
    return _hash_open_fd(fd, fast_match=fast_match)


def _file_sha256(path: Path) -> str | None:
    try:
        if is_link(path):
            return None
        fd = open_no_follow(path, os.O_RDONLY)
    except OSError:
        return None
    status, digest = _hash_open_fd(fd)
    return digest if status == "ok" else None


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _has_link_along(root: Path, rel_posix: str) -> bool:
    """True if any path component along `root / rel_posix` is a symlink/reparse point or unreadable."""
    parts = _safe_rel_posix_parts(rel_posix)
    if parts is None:
        return True
    cur = root
    for part in parts:
        cur = cur / part
        try:
            if is_link(cur):
                return True
        except OSError:
            return True
    return False


def _has_git_marker(path: Path) -> bool:
    """Fast pure-Python check for a `.git` file/directory in path or any ancestor."""
    if os.environ.get("GIT_DIR"):
        return True
    current = path
    while True:
        if _safe_exists(current / ".git"):
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _git_toplevel(root: Path) -> Path | None:
    """Resolve Git worktree toplevel with 0 subprocesses for standard repo/worktree roots and non-Git dirs."""
    resolved = canonical_disk_path(root)
    if not os.environ.get("GIT_DIR") and _safe_exists(resolved / ".git"):
        return resolved
    if not _has_git_marker(resolved):
        return None
    proc = _git_run(resolved, "rev-parse", "--show-toplevel")
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return canonical_disk_path(os.fsdecode(proc.stdout).strip())
    except OSError:
        return None


def _parse_porcelain_v2_with_branch(
    raw: bytes,
    root: Path,
    toplevel: Path | None,
    nested: tuple[Path, ...],
) -> tuple[str | None, str | None, list[str], list[str], list[str]]:
    """Parse `git status --porcelain=v2 --branch -z -uall` into (head, branch, dirty_files, untracked_files, all_dirty)."""
    tokens = raw.split(b"\0")
    head: str | None = None
    branch: str | None = None
    dirty: list[str] = []
    all_dirty: list[str] = []
    untracked: list[str] = []
    index = 0
    prefix = ""
    if toplevel is not None:
        rel_root = relative_path_within(root, toplevel)
        if rel_root and rel_root != ".":
            prefix = rel_root.rstrip("/") + "/"

    icase = ignores_case(root) if _safe_exists(root) else (os.name == "nt" or sys.platform == "darwin")

    nfc = sys.platform == "darwin"

    def normalize(raw_path: str, *, include_managed: bool = False) -> str | None:
        rel = strip_relative_prefix(raw_path, prefix, case_insensitive=icase, normalize_nfc=nfc) if prefix else raw_path
        if rel is None:
            return None
        rel = rel.rstrip("/")
        if not rel or is_reserved_memory(rel) or _is_nested_reserved(rel, nested, case_insensitive=icase):
            return None
        if not include_managed and is_managed_config_path(rel, case_insensitive=icase):
            return None
        return rel

    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry:
            continue
        text = os.fsdecode(entry)
        if text.startswith("# branch.oid "):
            oid = text[len("# branch.oid "):].strip()
            head = None if oid in ("", "(initial)") else oid
            continue
        if text.startswith("# branch.head "):
            raw_branch = text[len("# branch.head "):].strip()
            branch = "detached" if raw_branch in ("", "(detached)") else raw_branch
            continue
        if text.startswith("# "):
            continue
        kind = text[:1]
        if kind == "1":
            # 1 XY sub mH mI mW hH hI path
            parts = text.split(" ", 8)
            if len(parts) == 9:
                norm = normalize(parts[8])
                if norm:
                    dirty.append(norm)
                norm_all = normalize(parts[8], include_managed=True)
                if norm_all:
                    all_dirty.append(norm_all)
        elif kind == "2":
            # 2 XY sub mH mI mW hH hI Xscore path\0origPath
            parts = text.split(" ", 9)
            if len(parts) == 10:
                norm = normalize(parts[9])
                if norm:
                    dirty.append(norm)
                norm_all = normalize(parts[9], include_managed=True)
                if norm_all:
                    all_dirty.append(norm_all)
            if index < len(tokens):
                raw_orig = os.fsdecode(tokens[index])
                orig = normalize(raw_orig)
                index += 1
                if orig:
                    dirty.append(orig)
                orig_all = normalize(raw_orig, include_managed=True)
                if orig_all:
                    all_dirty.append(orig_all)
        elif kind == "u":
            # u XY sub m1 m2 m3 mW h1 h2 h3 path
            parts = text.split(" ", 10)
            if len(parts) == 11:
                norm = normalize(parts[10])
                if norm:
                    dirty.append(norm)
                norm_all = normalize(parts[10], include_managed=True)
                if norm_all:
                    all_dirty.append(norm_all)
        elif kind == "?":
            # ? path
            raw_untracked = text[2:]
            norm_dirty = normalize(raw_untracked, include_managed=False)
            if norm_dirty:
                dirty.append(norm_dirty)
            norm_all = normalize(raw_untracked, include_managed=True)
            if norm_all:
                untracked.append(norm_all)
                all_dirty.append(norm_all)
    return head, branch, sorted(set(dirty)), sorted(set(untracked)), sorted(set(all_dirty))


def _git_snapshot(root: Path, nested: tuple[Path, ...]) -> dict[str, Any]:
    """Capture Git head, branch, dirty files, and untracked files in a single `git status` call."""
    toplevel = _git_toplevel(root)
    if toplevel is None:
        return {
            "available": False,
            "has_commits": False,
            "toplevel": None,
            "head": None,
            "branch": None,
            "dirty_files": [],
            "all_dirty_files": [],
            "untracked_files": [],
        }
    proc = _git_run(root, "status", "--porcelain=v2", "--branch", "-z", "-uall", *git_pathspec(nested, root=root))
    if proc is None or proc.returncode != 0:
        return {
            "available": False,
            "has_commits": False,
            "toplevel": str(toplevel),
            "head": None,
            "branch": None,
            "dirty_files": [],
            "all_dirty_files": [],
            "untracked_files": [],
        }
    head, branch, dirty_files, untracked_files, all_dirty = _parse_porcelain_v2_with_branch(
        proc.stdout, root, toplevel, nested
    )
    if not head:
        # Fresh `git init` without commits -> fallback mode as required.
        return {
            "available": False,
            "has_commits": False,
            "toplevel": str(toplevel),
            "head": None,
            "branch": branch,
            "dirty_files": dirty_files,
            "all_dirty_files": all_dirty,
            "untracked_files": untracked_files,
        }
    return {
        "available": True,
        "has_commits": True,
        "toplevel": str(toplevel),
        "head": head,
        "branch": branch or "detached",
        "dirty_files": dirty_files,
        "all_dirty_files": all_dirty,
        "untracked_files": untracked_files,
    }


def _staged_entries(root: Path, nested: tuple[Path, ...]) -> tuple[dict[str, str], list[str]] | None:
    """List tracked Git index entries in one `git ls-files --stage -z` call."""
    proc = _git_run(root, "ls-files", "--stage", "-z", *git_pathspec(nested, root=root))
    if proc is None or proc.returncode != 0:
        return None
    modes: dict[str, str] = {}
    unknowns: list[str] = []
    for item in proc.stdout.split(b"\0"):
        if not item:
            continue
        header, raw_path = item.split(b"\t", 1)
        mode, _, stage = header.decode("ascii").split()
        relative = os.fsdecode(raw_path)
        if is_reserved_memory(relative) or is_reserved_below(relative, nested, root=root):
            continue
        modes[relative] = mode
        if mode == "160000":
            unknowns.append(f"submodule input requires unsupported recursive capture: {relative}")
        if stage != "0":
            unknowns.append(f"unmerged Git input: {relative}")
    return modes, unknowns


def _single_pass_code_state(
    root: Path,
    git: dict[str, Any],
    modes: dict[str, str],
    base_unknowns: list[str],
    nested: tuple[Path, ...],
    extra_inputs: Any = None,
) -> dict[str, Any]:
    """Compute the exact `verification.capture_code_state` fingerprint in one pass with zero extra Git calls."""
    from cairnmind.memory.verification import (
        PARALLEL_HASH_THRESHOLD,
        _entry,
        _hash,
        _input_patterns,
        _inside,
        _names_git,
    )

    patterns = _input_patterns(extra_inputs)
    unknowns = list(base_unknowns)
    paths: set[str] = set(modes) | set(git.get("untracked_files") or ())
    for pattern in patterns:
        matches = [p.relative_to(root).as_posix() for p in root.glob(pattern)]
        if not matches:
            unknowns.append(f"extra input has no matches: {pattern}")
        for match in matches:
            if _names_git(match) or is_reserved_memory(match) or is_reserved_below(match, nested, root=root):
                continue
            path = root / match
            try:
                is_rel = path.resolve().is_relative_to(root)
            except (OSError, ValueError, RuntimeError) as exc:
                unknowns.append(f"unstable or unreadable extra input: {match} ({exc})")
                continue
            if not is_rel:
                unknowns.append(f"external extra input: {match}")
            elif path.is_dir() and not is_link(path):
                for child in path.rglob("*"):
                    rel_child = child.relative_to(root)
                    if (
                        not _names_git(rel_child)
                        and not is_reserved_memory(rel_child)
                        and not is_reserved_below(rel_child, nested, root=root)
                        and (child.is_file() or is_link(child))
                    ):
                        paths.add(rel_child.as_posix())
            else:
                paths.add(Path(match).as_posix())

    inside = _inside(root)
    ordered = sorted(paths)
    if len(ordered) >= PARALLEL_HASH_THRESHOLD:
        for relative in ordered:
            with suppress(OSError, ValueError, RuntimeError):
                inside((root / relative).parent)

        def hash_one(relative: str) -> tuple[Any, list[str]]:
            local_unknowns: list[str] = []
            entry = _entry(root, relative, modes.get(relative), local_unknowns, inside)
            return entry, local_unknowns

        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            hashed = list(pool.map(hash_one, ordered))
        entries = []
        for entry, local_unknowns in hashed:
            entries.append(entry)
            unknowns.extend(local_unknowns)
    else:
        entries = [_entry(root, p, modes.get(p), unknowns, inside) for p in ordered]
    below = bool(git.get("toplevel") and not same_path(root, git["toplevel"]))
    if below and not entries:
        unknowns.append("Git lists no file of the registered root")
    unknowns = sorted(set(unknowns))
    manifest_hash = _hash(entries)
    head = git["head"]
    branch = None if git.get("branch") == "detached" else git.get("branch")
    fingerprint = _hash({"head": head, "manifest": manifest_hash, "extra_inputs": patterns})
    return {
        "status": "fresh" if not unknowns else "unknown",
        "worktree": str(root),
        "head": head,
        "branch": branch,
        "fingerprint": fingerprint,
        "manifest_hash": manifest_hash,
        "unknowns": unknowns,
    }


def _resolve_project_and_root(
    store: Store,
    project: str | None,
    worktree: Path | str | None,
) -> tuple[dict[str, Any], Path]:
    """Resolve the target project and exact worktree without mixing other worktrees."""
    from cairnmind.cli import actor_scope
    from cairnmind.memory.verification import _root

    if project is not None:
        selected = store.resolve_project(project)
        if selected is None:
            raise ValueError(f"Unknown project: {project}")
        scope = actor_scope(store, selected["id"], worktree)
        if scope is None:
            # Prefer the registered worktree containing cwd when a project has multiple worktrees.
            rows = db_find(store, "project_roots", {"project_id": selected["id"]}, columns=("path",))
            roots = [canonical_disk_path(r["path"]) for r in rows if isinstance(r.get("path"), str)]
            if len(roots) > 1:
                cwd = canonical_disk_path(Path.cwd())
                inside = [r for r in roots if path_within(cwd, r)]
                if not inside:
                    git_top = _git_toplevel(cwd)
                    if git_top is not None:
                        inside = [r for r in roots if path_within(git_top, r)]
                if inside:
                    scope = str(max(inside, key=lambda p: len(p.parts)))
        root = _root(store, selected["id"], scope)
        return selected, root

    # Project omitted: infer from --worktree or current working directory / git toplevel.
    base = canonical_disk_path(worktree or Path.cwd())
    rows = db_find(store, "project_roots", columns=("project_id", "path"))
    registered = [
        (row["project_id"], canonical_disk_path(row["path"]))
        for row in rows
        if isinstance(row.get("path"), str) and isinstance(row.get("project_id"), str)
    ]
    matches = [(len(reg.parts), pid, reg) for pid, reg in registered if path_within(base, reg)]
    if not matches:
        git_top = _git_toplevel(base)
        if git_top is not None and git_top != base:
            matches = [
                (len(reg.parts), pid, reg)
                for pid, reg in registered
                if path_within(git_top, reg)
            ]
    if not matches:
        raise ValueError(
            f"No registered Cairnmind project contains {base}. "
            "Pass PROJECT explicitly or run `cairnmind project add NAME FOLDER`."
        )
    _, pid, matched_root = max(matches, key=lambda item: item[0])
    selected = store.resolve_project(pid)
    if selected is None:
        raise ValueError(f"Unknown project: {pid}")
    scope = actor_scope(store, selected["id"], worktree or matched_root)
    root = _root(store, selected["id"], scope)
    return selected, root


def _latest_baseline(store: Store, project_id: str, root: Path) -> dict[str, Any] | None:
    """Latest recorded Git (head, branch) for this exact worktree from check runs or resume packets."""
    worktree_str = str(root)
    runs = db_find(
        store,
        "check_runs",
        {"project_id": project_id, "worktree": worktree_str, "origin": "local_runner"},
        columns=("ended_at", "code_after"),
        order_by=(order_desc("ended_at"),),
        limit=5,
    )
    for row in runs:
        code = row.get("code_after")
        if isinstance(code, dict) and isinstance(code.get("head"), str) and code["head"]:
            return {
                "source": "check_run",
                "head": code["head"],
                "branch": code.get("branch"),
                "at": row.get("ended_at"),
            }
    packets = db_find(
        store,
        "resume_packets",
        {"project_id": project_id, "worktree": worktree_str},
        columns=("created_at", "payload"),
        order_by=(order_desc("created_at"),),
        limit=3,
    )
    for row in packets:
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = None
        if isinstance(payload, dict):
            code = payload.get("code")
            if isinstance(code, dict) and isinstance(code.get("head"), str) and code["head"]:
                return {
                    "source": "resume_packet",
                    "head": code["head"],
                    "branch": code.get("branch"),
                    "at": row.get("created_at"),
                }
    return None


def _is_os_absolute(path: str) -> bool:
    win = PureWindowsPath(path)
    return (
        Path(path).is_absolute()
        or PurePosixPath(path).is_absolute()
        or win.is_absolute()
        or bool(win.drive)
        or bool(win.root)
    )


def _same_path_val(a: str, b: str) -> bool:
    if Path(a).is_absolute() and Path(b).is_absolute():
        return same_path(a, b)
    return a.strip().replace("\\", "/").casefold() == b.strip().replace("\\", "/").casefold()


def _decode_source_path_value(value: str) -> str | None:
    stripped = value.strip()
    if not stripped:
        return None
    if "://" in stripped:
        if has_control_chars(unquote(stripped)):
            return None
        decoded = normalize_file_uri_path(stripped)
        if decoded is None or has_control_chars(decoded):
            return None
        return decoded
    return stripped


def _norm_rel_parts(parts: tuple[str, ...], *, ignore_case: bool, normalize_nfc: bool) -> tuple[str, ...]:
    if normalize_nfc:
        parts = tuple(unicodedata.normalize("NFC", part) for part in parts)
    if ignore_case:
        parts = tuple(part.casefold() for part in parts)
    return parts


def _collect_pulse_roots(
    canon_root: Path,
    *,
    store: Store | None,
    project_id: str | None,
    roots: Iterable[Path | str] | None,
) -> tuple[Path, ...]:
    items: list[Path | str] = [canon_root]
    if roots is not None:
        items.extend(roots)
    elif store is not None and project_id is not None:
        for row in db_find(store, "project_roots", {"project_id": project_id}, columns=("path",)):
            r_path = row.get("path")
            if isinstance(r_path, str) and r_path.strip():
                items.append(r_path)
    unique: list[Path] = []
    for item in items:
        cp = canonical_disk_path(item)
        if not any(same_path(cp, existing) for existing in unique):
            unique.append(cp)
    return tuple(unique)


def _source_relative_path(
    source: dict[str, Any],
    root: Path,
    *,
    store: Store | None = None,
    project_id: str | None = None,
    imported: set[str] | None = None,
    bindings: Any = None,
    foreign_bindings: Any = None,
    nested: tuple[Path, ...] = (),
    roots: Iterable[Path | str] | None = None,
) -> str | None:
    """Resolve a file source's path relative to `root` without escaping `root`."""
    canon_root = canonical_disk_path(root)
    icase = ignores_case(canon_root) if _safe_exists(canon_root) else (os.name == "nt" or sys.platform == "darwin")
    all_roots = _collect_pulse_roots(canon_root, store=store, project_id=project_id, roots=roots)

    raw_meta = source.get("metadata")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    raw_meta_root = meta.get("root")
    if raw_meta_root is not None and (not isinstance(raw_meta_root, str) or has_control_chars(raw_meta_root)):
        return None
    meta_root = raw_meta_root.strip() if isinstance(raw_meta_root, str) and raw_meta_root.strip() else None
    if meta_root is not None and not _is_os_absolute(meta_root):
        return None

    meta_path = meta.get("path")
    if meta_path is not None and (not isinstance(meta_path, str) or has_control_chars(meta_path)):
        return None
    raw_uri = source.get("uri")
    if raw_uri is not None and (not isinstance(raw_uri, str) or has_control_chars(raw_uri)):
        return None

    m_val: str | None = None
    if isinstance(meta_path, str) and meta_path.strip():
        m_val = _decode_source_path_value(meta_path)
        if m_val is None or "://" in m_val:
            return None
    u_val: str | None = None
    if isinstance(raw_uri, str) and raw_uri.strip():
        u_val = _decode_source_path_value(raw_uri)
        if u_val is None or "://" in u_val:
            return None

    if m_val is not None and u_val is not None:
        m_abs = _is_os_absolute(m_val)
        u_abs = _is_os_absolute(u_val)
        if m_abs and u_abs:
            if not _same_path_val(m_val, u_val):
                return None
        elif m_abs != u_abs:
            abs_v, rel_v = (m_val, u_val) if m_abs else (u_val, m_val)
            rel_norm = PurePosixPath(_strip_dot_slash(rel_v.replace("\\", "/")))
            if (
                rel_norm.is_absolute()
                or not rel_norm.parts
                or any(p in ("", ".", "..") for p in rel_norm.parts)
                or rel_norm.as_posix() == "."
            ):
                return None
            if meta_root is not None:
                orig_parts = origin_relative_parts(abs_v, meta_root)
                if orig_parts is not None:
                    win_mr = PureWindowsPath(meta_root)
                    orig_icase = True if (bool(win_mr.drive) or meta_root.startswith(("\\\\", "//"))) else icase
                    orig_nfc = sys.platform == "darwin"
                    if _norm_rel_parts(orig_parts, ignore_case=orig_icase, normalize_nfc=orig_nfc) != _norm_rel_parts(
                        rel_norm.parts, ignore_case=orig_icase, normalize_nfc=orig_nfc
                    ):
                        return None
                elif Path(abs_v).is_absolute() and Path(meta_root).is_absolute():
                    if not same_path(canonical_disk_path(Path(meta_root) / rel_norm), canonical_disk_path(abs_v)):
                        return None
                else:
                    return None
            elif len(all_roots) == 1 and Path(abs_v).is_absolute():
                if not same_path(canonical_disk_path(canon_root / rel_norm), canonical_disk_path(abs_v)):
                    return None
            else:
                return None
        else:
            m_parts = PurePosixPath(_strip_dot_slash(m_val.replace("\\", "/"))).parts
            u_parts = PurePosixPath(_strip_dot_slash(u_val.replace("\\", "/"))).parts
            if _norm_rel_parts(m_parts, ignore_case=icase, normalize_nfc=(sys.platform == "darwin")) != _norm_rel_parts(
                u_parts, ignore_case=icase, normalize_nfc=(sys.platform == "darwin")
            ):
                return None

    raw_path = m_val if m_val is not None else u_val
    if not isinstance(raw_path, str) or not raw_path or has_control_chars(raw_path) or "://" in raw_path:
        return None

    if meta_root is not None and _is_os_absolute(raw_path):
        orig_parts = origin_relative_parts(raw_path, meta_root)
        if orig_parts is not None:
            if not orig_parts:
                return None
        elif Path(raw_path).is_absolute() and Path(meta_root).is_absolute():
            under_mr = resolve_under_roots(Path(raw_path), (canonical_disk_path(meta_root),))
            if under_mr is None or under_mr[1] == ".":
                return None
        else:
            return None

    sid = source.get("id")
    is_imp = isinstance(sid, str) and (imported is None or sid in imported)
    eff_b = bindings if is_imp else foreign_bindings
    eff_root = meta_root
    if store is not None and project_id is not None and eff_b:
        bind_payload: dict[str, Any] = {"path": raw_path}
        if meta_root is not None:
            bind_payload["root"] = meta_root
        mapped_meta = bound_metadata(store, project_id, bind_payload, bindings=eff_b)
        mapped_path = mapped_meta.get("path")
        if isinstance(mapped_path, str) and mapped_path:
            if has_control_chars(mapped_path):
                return None
            raw_path = mapped_path
        if meta_root is not None:
            mapped_root = mapped_meta.get("root")
            if isinstance(mapped_root, str) and mapped_root.strip():
                if has_control_chars(mapped_root):
                    return None
                eff_root = mapped_root.strip()

    if meta_root is not None and (
        not isinstance(eff_root, str)
        or not eff_root.strip()
        or not Path(eff_root).is_absolute()
        or not same_path(eff_root, canon_root)
    ):
        return None

    candidate = Path(raw_path)
    if candidate.is_absolute():
        under = resolve_under_roots(candidate, all_roots)
        if under is None or under[1] == "." or not same_path(under[0], canon_root):
            return None
        rel = under[1]
    elif _is_os_absolute(raw_path):
        return None
    else:
        if len(all_roots) > 1 and meta_root is None:
            return None
        raw_rel = _strip_dot_slash(raw_path.replace("\\", "/"))
        parts = PurePosixPath(raw_rel).parts
        if not parts or any(p in ("", ".", "..") for p in parts):
            return None
        under_rel = resolve_under_roots(canon_root / PurePosixPath(*parts), all_roots)
        if under_rel is None or under_rel[1] == "." or not same_path(under_rel[0], canon_root):
            return None
        rel = (
            under_rel[1]
            if _safe_exists(canon_root) and (sys.platform == "darwin" or icase)
            else PurePosixPath(*parts).as_posix()
        )
    final_parts = PurePosixPath(rel).parts
    if (
        not rel
        or rel == "."
        or not final_parts
        or any(
            p in ("", ".", "..")
            or p.casefold() == ".git"
            or bool(PureWindowsPath(p).drive)
            or bool(PureWindowsPath(p).root)
            for p in final_parts
        )
    ):
        return None
    if (
        rel.startswith(("/", "../"))
        or is_reserved_memory(rel)
        or _is_nested_reserved(rel, nested, case_insensitive=icase)
        or is_managed_config_path(rel, case_insensitive=icase)
    ):
        return None
    if _safe_exists(canon_root) and (_has_link_along(canon_root, rel) or escapes_root(canon_root / rel, canon_root)):
        return None
    return rel


def _check_file_drift(
    store: Store,
    project_id: str,
    root: Path,
    git: dict[str, Any],
    active_records: list[dict[str, Any]],
    active_plan: dict[str, Any] | None,
    nested: tuple[Path, ...],
) -> tuple[list[str], list[str], list[str], dict[str, Any] | None]:
    """Check targeted code/evidence drift. Returns (drift_files, dirty_git_files, broken_db_refs, divergence)."""
    drift_files: set[str] = set()
    dirty_git_files: list[str] = []
    broken_refs: list[str] = []
    divergence: dict[str, Any] | None = None

    # 1. Branch / HEAD divergence against latest recorded baseline for this worktree.
    if git["available"]:
        baseline = _latest_baseline(store, project_id, root)
        if baseline and baseline.get("head") and baseline["head"] != git["head"]:
            divergence = {
                "previous_head": baseline["head"],
                "current_head": git["head"],
                "previous_branch": baseline.get("branch"),
                "current_branch": git.get("branch"),
                "baseline_source": baseline.get("source"),
            }
        # 2. Dirty/untracked files already captured by the single `_git_snapshot` call.
        dirty_git_files = list(git.get("dirty_files") or ())
        drift_files.update(dirty_git_files)

    # 3. Targeted check of file sources cited by active plans, tasks, and records.
    cited_ids: set[str] = set()
    for record in active_records:
        for sid in record.get("source_ids") or []:
            if isinstance(sid, str):
                cited_ids.add(sid)
        rmeta = record.get("metadata")
        if isinstance(rmeta, dict):
            qref = rmeta.get("quote_ref")
            if isinstance(qref, dict) and isinstance(qref.get("source_id"), str) and qref["source_id"]:
                cited_ids.add(qref["source_id"])
    if active_plan:
        for sid in active_plan.get("source_ids") or []:
            if isinstance(sid, str):
                cited_ids.add(sid)

    sources_by_id: dict[str, dict[str, Any]] = {}
    if cited_ids:
        rows = db_find(
            store,
            "sources",
            [is_in("id", sorted(cited_ids))],
            columns=("id", "project_id", "uri", "kind", "sha256", "is_current", "metadata"),
        )
        sources_by_id = {r["id"]: r for r in rows if r.get("project_id") == project_id}

    # Check missing source references in DB for active records/plan.
    for record in active_records:
        for sid in record.get("source_ids") or []:
            if isinstance(sid, str) and sid not in sources_by_id:
                broken_refs.append(f"record:{record['id']} -> missing source:{sid}")
        rmeta = record.get("metadata")
        if isinstance(rmeta, dict):
            qref = rmeta.get("quote_ref")
            qsid = qref.get("source_id") if isinstance(qref, dict) else None
            if isinstance(qsid, str) and qsid and qsid not in sources_by_id:
                broken_refs.append(f"record:{record['id']} -> missing source:{qsid}")
    if active_plan:
        for sid in active_plan.get("source_ids") or []:
            if isinstance(sid, str) and sid not in sources_by_id:
                broken_refs.append(f"plan:{active_plan['id']} -> missing source:{sid}")

    # Check authoritative cited file sources (pinned quote_ref -> current -> latest fallback) against disk state.
    effective_sources: dict[str, dict[str, Any]] = {}
    items = [*active_records, *([active_plan] if active_plan else ())]
    for item in items:
        imeta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        qref = imeta.get("quote_ref") if isinstance(imeta, dict) else None
        qsid = qref.get("source_id") if isinstance(qref, dict) else None
        if isinstance(qsid, str) and qsid in sources_by_id and sources_by_id[qsid].get("kind") in _FILE_KINDS:
            effective_sources[qsid] = sources_by_id[qsid]
            continue
        fsrcs = [
            sources_by_id[sid]
            for sid in (item.get("source_ids") or ())
            if isinstance(sid, str) and sid in sources_by_id and sources_by_id[sid].get("kind") in _FILE_KINDS
        ]
        if not fsrcs:
            continue
        current_fsrcs = [s for s in fsrcs if s.get("is_current")]
        chosen = current_fsrcs if current_fsrcs else [fsrcs[-1]]
        for src in chosen:
            effective_sources[src["id"]] = src

    need_b = bool(effective_sources or not git["available"])
    bindings = memory_bindings(store, project_id) if need_b else []
    for_bindings = foreign_memory_bindings(store, project_id, bindings=bindings) if bindings else []
    imported = imported_source_ids(store, project_id) if need_b else set()

    canon_root = canonical_disk_path(root)
    all_roots = _collect_pulse_roots(canon_root, store=store, project_id=project_id, roots=None)
    checked_paths: set[str] = set()
    for source in effective_sources.values():
        rel = _source_relative_path(
            source,
            canon_root,
            store=store,
            project_id=project_id,
            imported=imported,
            bindings=bindings,
            foreign_bindings=for_bindings,
            nested=nested,
            roots=all_roots,
        )
        if not rel:
            continue
        checked_paths.add(rel)
        state, actual_sha = _stat_and_hash_under_root(canon_root, rel)
        if state == "invalid":
            continue
        if state == "missing":
            drift_files.add(rel)
            continue
        expected_sha = source_expected_sha256(source)
        if expected_sha and actual_sha != expected_sha:
            drift_files.add(rel)

    # 4. No-Git fallback: check current indexed file sources via fast (mtime_ns, size) + SHA-256.
    if not git["available"]:
        current_files = db_find(
            store,
            "sources",
            [eq("project_id", project_id), eq("is_current", True), is_in("kind", _FILE_KINDS)],
            columns=("id", "uri", "kind", "sha256", "metadata"),
            limit=_NO_GIT_SOURCE_LIMIT,
        )
        for source in current_files:
            rel = _source_relative_path(
                source,
                canon_root,
                store=store,
                project_id=project_id,
                imported=imported,
                bindings=bindings,
                foreign_bindings=for_bindings,
                nested=nested,
                roots=all_roots,
            )
            if not rel or rel in checked_paths:
                continue
            checked_paths.add(rel)
            raw_meta = source.get("metadata")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            stored_mtime = meta.get("mtime_ns")
            stored_size = meta.get("size")
            fast_match = (
                (stored_mtime, stored_size)
                if source.get("id") not in imported
                and isinstance(stored_mtime, int)
                and isinstance(stored_size, int)
                else None
            )
            state, actual_sha = _stat_and_hash_under_root(canon_root, rel, fast_match=fast_match)
            if state in ("invalid", "unchanged"):
                continue
            if state == "missing":
                drift_files.add(rel)
                continue
            expected_sha = source_expected_sha256(source)
            if expected_sha and actual_sha != expected_sha:
                drift_files.add(rel)

    return sorted(drift_files), dirty_git_files, sorted(set(broken_refs)), divergence


def _data_dir_args(settings: Settings) -> tuple[str, ...]:
    """Return ``('--data-dir', dir)`` when ``settings.data_dir`` differs from the plain-shell default."""
    data_dir = settings.data_dir
    if data_dir is None or same_path(data_dir, default_data_dir(environ={})):
        return ()
    return ("--data-dir", str(data_dir))


def _pulse_command(
    data_dir_args: tuple[str, ...],
    parts: list[str],
    worktree_args: tuple[str, ...] = (),
) -> str:
    return format_command(["cairnmind", *data_dir_args, *parts, *worktree_args])


def _check_test_freshness(
    store: Store,
    project: dict[str, Any],
    root: Path,
    tasks: list[dict[str, Any]],
    active_plan: dict[str, Any] | None,
    git: dict[str, Any],
    dirty_git_files: list[str],
    nested: tuple[Path, ...],
    *,
    data_dir_args: tuple[str, ...] = (),
    worktree_args: tuple[str, ...] = (),
) -> tuple[list[str], bool, list[str], list[str], list[str]]:
    """Verify active/closing tasks have fresh test results matching current code.

    Returns (stale_test_tasks, would_block_done, recommended_actions, warnings, integrity_errors).
    """
    from cairnmind.memory.verification import _verification_status, load_profiles

    project_id = project["id"]
    project_label = project.get("name") or project_id
    stale_tasks: list[str] = []
    would_block_done = False
    actions: list[str] = []
    warnings: list[str] = []
    integrity_errors: list[str] = []

    try:
        profiles = load_profiles(store, project_id, root)
    except ValueError as exc:
        integrity_errors.append(f"Invalid check profiles configuration: {exc}")
        return [], True, [], warnings, integrity_errors

    active_plan_steps = set(active_plan.get("step_ids") or []) if active_plan else set()
    relevant_tasks = [
        t
        for t in tasks
        if t.get("status") != "superseded"
        and (
            (t.get("metadata") or {}).get("state", "todo") in _ACTIVE_TASK_STATES
            or (
                t["id"] in active_plan_steps
                and (t.get("metadata") or {}).get("state", "todo") != "done"
                and (
                    (t.get("metadata") or {}).get("requires_test")
                    or (t.get("metadata") or {}).get("required_profiles")
                )
            )
        )
    ]

    if not relevant_tasks:
        return [], False, [], warnings, integrity_errors

    # Warn (not error) when active tasks have no configured test profiles.
    if not profiles:
        warnings.append("unverified_no_test_profile")

    # Decide between exact single-pass capture (small/medium repos) and fast Git check (large monorepos).
    staged = _staged_entries(root, nested) if (git["available"] and profiles) else None
    use_exact = bool(staged is not None and len(staged[0]) <= _SMALL_REPO_FILE_LIMIT)

    observed: dict[tuple[str, ...], dict[str, Any]] = {}

    def memo_capture(st, pid, wt=None, extra_inputs=None):
        key = tuple(sorted(extra_inputs or ()))
        if key not in observed:
            if staged is None:
                raise RuntimeError("Staged Git entries are required for exact pulse capture.")
            observed[key] = _single_pass_code_state(root, git, staged[0], staged[1], nested, extra_inputs)
        return observed[key]

    # Bulk-load check runs for relevant tasks when using fast path.
    runs_by_task: dict[str, list[dict[str, Any]]] = {}
    if not use_exact:
        task_ids = [t["id"] for t in relevant_tasks]
        rows = db_find(
            store,
            "check_runs",
            [eq("project_id", project_id), is_in("task_id", task_ids)],
            order_by=(order_desc("ended_at"), asc("id")),
        )
        for row in rows:
            if isinstance(row.get("worktree"), str) and Path(row["worktree"]).is_absolute() and same_path(row["worktree"], root):
                runs_by_task.setdefault(row["task_id"], []).append(row)

    for task in relevant_tasks:
        meta = task.get("metadata") or {}
        requires_test = bool(meta.get("requires_test"))
        required_profiles = [p for p in (meta.get("required_profiles") or []) if isinstance(p, str) and p]
        linked_profiles = [
            p for p in ((meta.get("criterion_checks") or {}).values()) if isinstance(p, str) and p
        ] if isinstance(meta.get("criterion_checks"), dict) else []
        needed_profiles = list(dict.fromkeys(required_profiles or linked_profiles))

        if not requires_test and not needed_profiles:
            continue

        if not profiles:
            if requires_test:
                stale_tasks.append(task["id"])
                would_block_done = True
                cmd = _pulse_command(
                    data_dir_args,
                    ["check", "run", project_label, "<profile>", "--task", task["id"]],
                    worktree_args,
                )
                actions.append(f"Configure a test profile in .cairnmind/checks.toml and run `{cmd}`")
            continue

        candidate_profiles = required_profiles or list(profiles.keys())
        needs_extra_inputs = staged is not None and any(
            bool(profiles.get(prof_id, {}).get("extra_inputs")) for prof_id in candidate_profiles
        )
        task_runs = runs_by_task.get(task["id"], [])
        has_dirty_tree_run = staged is not None and any(
            (r.get("code_before") or {}).get("git_clean") is False
            or (r.get("code_after") or {}).get("git_clean") is False
            for r in task_runs
        )
        has_staged_unknowns = staged is not None and (
            bool(staged[1])
            or (bool(git.get("toplevel") and not same_path(root, git["toplevel"])) and not staged[0])
        )
        if use_exact or needs_extra_inputs or has_dirty_tree_run:
            status = _verification_status(store, store, task, root, capture=memo_capture)
            is_fresh = status.get("status") == "fresh"
        elif has_staged_unknowns:
            is_fresh = False
        else:
            is_fresh = _fast_task_fresh(task, profiles, task_runs, git, dirty_git_files)

        if not is_fresh:
            stale_tasks.append(task["id"])
            if requires_test:
                would_block_done = True
            target_profiles = needed_profiles or list(profiles.keys())[:1]
            for prof in target_profiles:
                if prof in profiles:
                    actions.append(
                        _pulse_command(
                            data_dir_args,
                            ["check", "run", project_label, prof, "--task", task["id"]],
                            worktree_args,
                        )
                    )
                else:
                    actions.append(
                        f"Declare missing check profile '{prof}' in .cairnmind/checks.toml for task {task['id']}"
                    )

    return sorted(set(stale_tasks)), would_block_done, list(dict.fromkeys(actions)), sorted(set(warnings)), integrity_errors


def _fast_task_fresh(
    task: dict[str, Any],
    profiles: dict[str, dict[str, Any]],
    scoped_runs: list[dict[str, Any]],
    git: dict[str, Any],
    dirty_git_files: list[str],
) -> bool:
    """Fast staleness check for large monorepos (> 500 tracked files) or non-Git folders."""
    from cairnmind.memory.verification import task_definition_hash

    if not git["available"]:
        return False
    meta = task.get("metadata") or {}
    required = meta.get("required_profiles") or []
    if any(p not in profiles for p in required):
        return False
    definition = task_definition_hash(task)
    target_profiles = required or list(profiles.keys())
    all_dirty = git.get("all_dirty_files", dirty_git_files)
    found: set[str] = set()
    for profile_id in target_profiles:
        profile = profiles[profile_id]
        candidates = [
            r
            for r in scoped_runs
            if r.get("profile_id") == profile_id
            and r.get("origin") == "local_runner"
            and r.get("task_definition_hash") == definition
            and r.get("profile_hash") == profile["hash"]
        ]
        if not candidates:
            continue
        latest = candidates[0]
        before = latest.get("code_before") or {}
        after = latest.get("code_after") or {}
        if after.get("git_clean") is True:
            if all_dirty:
                continue
        elif dirty_git_files:
            continue
        if (
            latest.get("passed") is True
            and latest.get("outcome") == "completed"
            and type(latest.get("returncode")) is int and latest.get("returncode") == 0
            and before.get("status") == "fresh"
            and after.get("status") == "fresh"
            and before.get("git_clean") is not False
            and after.get("git_clean") is not False
            and before.get("fingerprint") == after.get("fingerprint")
            and after.get("head") == git["head"]
        ):
            found.add(profile_id)
            if not required:
                return True
    return bool(found) and (not required or set(required) <= found)


def _check_degraded(
    store: Store,
    project_id: str,
    active_records: list[dict[str, Any]],
    active_plan: dict[str, Any] | None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Audit active records and active plan for `origin_evidence: degraded`."""
    degraded_ids: set[str] = set()
    details: list[dict[str, Any]] = []
    states = evidence_states(store, project_id, active_records, quotes=False) if active_records else {}
    for record in active_records:
        raw_meta = record.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        st = states.get(record["id"], {})
        if st.get("evidence_state") == "degraded" or degraded_origin(meta):
            degraded_ids.add(record["id"])
            details.append({
                "id": record["id"],
                "kind": record.get("kind"),
                "origin_client": meta.get("origin_client"),
                "degraded_by": "third_party_tool" if third_party_origin(meta) else st.get("degraded_by", "external"),
            })
    if active_plan and degraded_origin(active_plan):
        degraded_ids.add(active_plan["id"])
        details.append({
            "id": active_plan["id"],
            "kind": "plan",
            "origin_client": active_plan.get("origin_client"),
            "degraded_by": "third_party_tool" if third_party_origin(active_plan) else "external",
        })
    return sorted(degraded_ids), details


def _inspect_migration_lock(lock_candidate: Path) -> tuple[str, str, str] | None:
    """Return `(error, broken_ref, action)` when `lock_candidate` indicates a live or corrupt lock."""
    try:
        has_lock = lock_candidate.exists() or is_link(lock_candidate)
    except OSError as exc:
        return (
            f"Unable to inspect migration lock {lock_candidate}: {exc}",
            f"lock:{lock_candidate}",
            "Run `cairnmind doctor` to inspect storage readiness",
        )
    if not has_lock:
        return None
    try:
        if is_link(lock_candidate):
            return (
                f"Blocked migration lock present: {lock_candidate}",
                f"lock:{lock_candidate}",
                f"Verify no migration is active, then remove {lock_candidate}",
            )
        st = lock_candidate.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return (
            f"Unable to inspect migration lock {lock_candidate}: {exc}",
            f"lock:{lock_candidate}",
            "Run `cairnmind doctor` to inspect storage readiness",
        )
    if not stat.S_ISREG(st.st_mode) or st.st_size > 0:
        return (
            f"Blocked migration lock present: {lock_candidate}",
            f"lock:{lock_candidate}",
            f"Verify no migration is active, then remove {lock_candidate}",
        )
    # Completed `flock`/`LockFileEx` migrations leave an idle 0-byte lockfile; only an actively held lock blocks.
    try:
        held = is_exclusively_locked(lock_candidate)
    except OSError as exc:
        return (
            f"Unable to inspect migration lock {lock_candidate}: {exc}",
            f"lock:{lock_candidate}",
            "Run `cairnmind doctor` to inspect storage readiness",
        )
    if held:
        return (
            f"Blocked migration lock present: {lock_candidate}",
            f"lock:{lock_candidate}",
            "Wait for the active migration to finish, then re-run `cairnmind pulse`",
        )
    return None


def _inspect_migration_marker(marker: Path, *, label: str) -> tuple[str, str, str] | None:
    """Return `(error, broken_ref, action)` when an unfinished migration marker or checkpoint is present."""
    try:
        present = marker.exists() or is_link(marker)
    except OSError as exc:
        return (
            f"Unable to inspect migration state {marker}: {exc}",
            f"lock:{marker}",
            "Run `cairnmind doctor` to inspect storage readiness",
        )
    if present:
        return (
            f"Unfinished migration {label} present: {marker}",
            f"lock:{marker}",
            "Wait for the active migration to finish, or run `cairnmind migrate --resume` / `cairnmind migrate --abort`",
        )
    return None


def _check_snapshot_and_locks(
    settings: Settings,
    root: Path,
    active_plan: dict[str, Any] | None,
    tasks_by_id: dict[str, dict[str, Any]],
    git: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Verify `.memory/cairnmind/` integrity, plan-step refs, and lock/migration marks."""
    broken_refs: list[str] = []
    integrity_errors: list[str] = []

    # 1. Blocked migration lock or unfinished operational state.
    for lock_candidate in (
        settings.data_dir / "migration.lock",
        root / ".cairnmind" / "migration.lock",
        root / MEMORY_RELATIVE / "migration.lock",
    ):
        if issue := _inspect_migration_lock(lock_candidate):
            integrity_errors.append(issue[0])
            broken_refs.append(issue[1])
    for marker, label in (
        (settings.data_dir / "migration-in-progress", "marker"),
        (settings.data_dir / "runtime" / "migration-state.json", "checkpoint"),
    ):
        if issue := _inspect_migration_marker(marker, label=label):
            integrity_errors.append(issue[0])
            broken_refs.append(issue[1])

    from cairnmind.cli_cmds import upgrade_mark
    from cairnmind.terminal import setup_mark

    if (reason := setup_mark.unchecked(settings.data_dir)) or (reason := setup_mark.refusal(settings.data_dir)):
        integrity_errors.append(str(reason))
    if reason := upgrade_mark.refusal():
        integrity_errors.append(str(reason))

    # 2. Active plan step reference integrity.
    if active_plan:
        for step_id in active_plan.get("step_ids") or []:
            if step_id not in tasks_by_id:
                broken_refs.append(f"plan:{active_plan['id']} -> missing task:{step_id}")

    # 3. Portable snapshot integrity in `.memory/cairnmind/` (or `.memory/devbrain/`).
    try:
        mem_is_link = is_link(root / ".memory")
    except OSError as exc:
        integrity_errors.append(f"Unable to inspect snapshot state under {root / '.memory'}: {exc}")
        broken_refs.append("snapshot:.memory is unreadable")
        return sorted(set(broken_refs)), integrity_errors
    if mem_is_link:
        broken_refs.append("snapshot:.memory is missing or symlink")
        return sorted(set(broken_refs)), integrity_errors
    try:
        snap_dir = snapshot_directory(root)
    except OSError as exc:
        integrity_errors.append(f"Unable to inspect snapshot directory under {root}: {exc}")
        broken_refs.append("snapshot:.memory is unreadable")
        return sorted(set(broken_refs)), integrity_errors
    if snap_dir is None:
        # Check if `.memory/cairnmind` exists with a broken or missing manifest.
        for candidate_rel in MEMORY_DIRECTORIES:
            candidate = root / candidate_rel
            try:
                if is_link(candidate):
                    broken_refs.append(f"snapshot:{candidate_rel.as_posix()} is missing or symlink")
                    break
                if candidate.is_dir() and any(candidate.iterdir()):
                    manifest = candidate / "manifest.json"
                    if not manifest.exists() and not is_link(manifest):
                        broken_refs.append(f"snapshot:{candidate_rel.as_posix()}/manifest.json missing")
                    break
            except OSError as exc:
                integrity_errors.append(f"Unable to inspect snapshot directory {candidate}: {exc}")
                broken_refs.append(f"snapshot:{candidate_rel.as_posix()} is unreadable")
                break
    else:
        _verify_snapshot_dir(snap_dir, root, git, broken_refs)

    return sorted(set(broken_refs)), integrity_errors


def _verify_snapshot_dir(snap_dir: Path, root: Path, git: dict[str, Any], broken_refs: list[str]) -> None:
    """Fast structural verification of a `.memory/cairnmind/` snapshot directory."""
    from cairnmind.memory.memory import FORMATS, VERSION

    rel_snap = snap_dir.relative_to(root).as_posix()
    try:
        is_dir = snap_dir.is_dir()
    except OSError:
        is_dir = False
    if _has_link_along(root, rel_snap) or escapes_root(snap_dir, root) or not is_dir:
        broken_refs.append(f"snapshot:{rel_snap} is missing or symlink")
        return
    manifest_path = snap_dir / "manifest.json"
    try:
        fd = open_no_follow(manifest_path, os.O_RDONLY)
    except OSError:
        broken_refs.append(f"snapshot:{manifest_path.relative_to(root).as_posix()} is missing or symlink")
        return
    raw_bytes = b""
    closed = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            broken_refs.append(f"snapshot:{manifest_path.relative_to(root).as_posix()} is missing or symlink")
            return
        closed = True
        with os.fdopen(fd, "rb") as handle:
            raw_bytes = handle.read()
    except OSError as exc:
        broken_refs.append(f"snapshot:{manifest_path.relative_to(root).as_posix()} invalid JSON ({exc})")
        return
    finally:
        if not closed:
            with suppress(OSError):
                os.close(fd)
    try:
        manifest = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        broken_refs.append(f"snapshot:{manifest_path.relative_to(root).as_posix()} invalid JSON ({exc})")
        return
    manifest_version = manifest.get("format_version") if isinstance(manifest, dict) else None
    if manifest_version is None and isinstance(manifest, dict):
        manifest_version = manifest.get("version")
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") not in FORMATS
        or manifest_version != VERSION
        or not isinstance(manifest.get("objects"), dict)
    ):
        broken_refs.append(f"snapshot:{manifest_path.relative_to(root).as_posix()} invalid manifest schema")
        return

    try:
        snap_resolved = snap_dir.resolve()
    except (OSError, ValueError, RuntimeError):
        broken_refs.append(f"snapshot:{manifest_path.relative_to(root).as_posix()} unreadable snapshot directory")
        return
    missing_objects = 0
    for table, descriptors in manifest["objects"].items():
        if not isinstance(descriptors, list):
            broken_refs.append(f"snapshot:invalid object list for {table}")
            continue
        for desc in descriptors:
            rel_obj = desc.get("path") if isinstance(desc, dict) else None
            if not isinstance(rel_obj, str) or not rel_obj:
                broken_refs.append(f"snapshot:{table} entry missing object path")
                continue
            if _safe_rel_posix_parts(rel_obj) is None:
                missing_objects += 1
                if missing_objects <= 10:
                    broken_refs.append(f"snapshot:missing object {safe_text(rel_obj, limit=120)}")
                continue
            obj_path = snap_dir / rel_obj
            try:
                if (
                    _has_link_along(snap_dir, rel_obj)
                    or not obj_path.is_file()
                    or not obj_path.resolve().is_relative_to(snap_resolved)
                ):
                    missing_objects += 1
                    if missing_objects <= 10:
                        broken_refs.append(f"snapshot:missing object {rel_obj}")
            except (OSError, ValueError, RuntimeError):
                missing_objects += 1
                if missing_objects <= 10:
                    broken_refs.append(f"snapshot:unreadable object {rel_obj}")
    if missing_objects > 10:
        broken_refs.append(f"snapshot:{missing_objects - 10} more missing objects")

    # Check stale commit reference in manifest if recorded.
    commit = manifest.get("git_head") or (manifest.get("code") or {}).get("head") if isinstance(manifest.get("code"), dict) else manifest.get("git_head")
    if isinstance(commit, str) and commit and git["available"]:
        check = _git_run(root, "cat-file", "-e", f"{commit}^{{commit}}")
        if check is None or check.returncode != 0:
            broken_refs.append(f"snapshot:commit {commit[:12]} not found in Git history")


def _active_plan(store: Store, project_id: str, root: Path) -> dict[str, Any] | None:
    """Read the active plan row for this exact worktree without failing on missing step references."""
    rows = db_find(
        store,
        "worktree_states",
        {"project_id": project_id, "worktree": str(root)},
        columns=("active_plan_id",),
    )
    plan_id = rows[0].get("active_plan_id") if rows else None
    if not isinstance(plan_id, str) or not plan_id:
        return None
    plans = db_find(
        store,
        "plans",
        {"id": plan_id, "project_id": project_id},
    )
    return plans[0] if plans else None


def _backend_info(settings: Settings) -> tuple[str, str]:
    from cairnmind.config import resolved_backend

    with suppress(ValueError):
        if resolved_backend(settings) == "sqlite":
            return "sqlite", "embedded"
    info = describe_storage(settings)
    mode = info.get("mode", "managed")
    if mode == "managed":
        engine = info.get("engine", "native")
        return "arcadedb", f"managed_{engine}"
    return "arcadedb", "connect"


def run_pulse(
    settings: Settings,
    project: str | None = None,
    worktree: Path | str | None = None,
    *,
    store: Store | None = None,
) -> dict[str, Any]:
    """Execute the read-only memory pulse micro-audit and return a structured report."""
    started = time.perf_counter()
    backend, backend_mode = _backend_info(settings)

    def finalize(payload: dict[str, Any]) -> dict[str, Any]:
        payload["latency_ms"] = max(1, int(round((time.perf_counter() - started) * 1000)))
        return payload

    def broken(errors: list[str], *, broken_refs: list[str] | None = None, actions: list[str] | None = None) -> dict[str, Any]:
        return finalize({
            "status": "broken",
            "latency_ms": 0,
            "backend": backend,
            "backend_mode": backend_mode,
            "project": None,
            "worktree": str(canonical_disk_path(worktree)) if worktree else None,
            "git_available": False,
            "branch_or_tree_diverged": False,
            "drift_files": [],
            "stale_test_tasks": [],
            "degraded_entities": [],
            "broken_refs": broken_refs or [],
            "warnings": [],
            "integrity_errors": errors,
            "would_block_done": True,
            "recommended_actions": actions or [],
        })

    # Fast pre-check for top-level data_dir migration lock or unfinished state even if DB is unreachable.
    for issue in (
        _inspect_migration_lock(settings.data_dir / "migration.lock"),
        _inspect_migration_marker(settings.data_dir / "migration-in-progress", label="marker"),
        _inspect_migration_marker(settings.data_dir / "runtime" / "migration-state.json", label="checkpoint"),
    ):
        if issue is not None:
            error_msg, broken_ref, action = issue
            return broken([error_msg], broken_refs=[broken_ref], actions=[action])

    data_dir_args = _data_dir_args(settings)
    owns_store = store is None
    if store is None:
        try:
            store = Store.open_readonly(settings)
        except (StoreNotReady, ArcadeError, OSError, ValueError) as exc:
            doctor_cmd = _pulse_command(data_dir_args, ["doctor"])
            return broken([str(exc)], actions=[f"Run `{doctor_cmd}` to inspect storage readiness"])

    try:
        from cairnmind.cli import READ_KINDS
        from cairnmind.memory.brief import _scoped_records

        def read_all():
            selected, root = _resolve_project_and_root(store, project, worktree)
            pid = selected["id"]
            records = _scoped_records(store, pid, root)
            active_records = [r for r in records if r.get("status") != "superseded"]
            tasks = [r for r in records if r.get("kind") == "task"]
            active_plan = _active_plan(store, pid, root)
            nested = nested_reserved(store, root)
            git = _git_snapshot(root, nested)

            primary_root = selected.get("root")
            needs_worktree = worktree is not None or not (
                isinstance(primary_root, str) and primary_root and same_path(root, primary_root)
            )
            worktree_args = ("--worktree", str(root)) if needs_worktree else ()

            drift_files, dirty_git_files, db_broken_refs, divergence = _check_file_drift(
                store, pid, root, git, active_records, active_plan, nested
            )
            stale_tasks, would_block_done, test_actions, warnings, check_errors = _check_test_freshness(
                store,
                selected,
                root,
                tasks,
                active_plan,
                git,
                dirty_git_files,
                nested,
                data_dir_args=data_dir_args,
                worktree_args=worktree_args,
            )
            degraded_entities, degraded_details = _check_degraded(store, pid, active_records, active_plan)
            snap_broken_refs, lock_errors = _check_snapshot_and_locks(
                settings, root, active_plan, {t["id"]: t for t in tasks}, git
            )

            all_broken_refs = sorted(set(db_broken_refs + snap_broken_refs))
            all_integrity_errors = lock_errors + check_errors
            recommended = list(test_actions)
            if drift_files and not test_actions:
                proj_label = selected.get("name") or pid
                recommended.append(_pulse_command(data_dir_args, ["index", proj_label]))
            if degraded_entities:
                proj_label = selected.get("name") or pid
                recommended.append(_pulse_command(data_dir_args, ["memory", "orphans", proj_label], worktree_args))
            if all_broken_refs or all_integrity_errors:
                recommended.append(_pulse_command(data_dir_args, ["doctor"]))

            has_broken = bool(all_broken_refs or all_integrity_errors)
            has_drift = bool(
                drift_files
                or stale_tasks
                or degraded_entities
                or divergence is not None
                or would_block_done
            )
            status = "broken" if has_broken else ("drift" if has_drift else "healthy")

            report: dict[str, Any] = {
                "status": status,
                "latency_ms": 0,
                "backend": backend,
                "backend_mode": backend_mode,
                "project": {"id": pid, "name": selected.get("name")},
                "worktree": str(root),
                "git_available": git["available"],
                "branch_or_tree_diverged": divergence is not None,
                "drift_files": drift_files,
                "stale_test_tasks": stale_tasks,
                "degraded_entities": degraded_entities,
                "broken_refs": all_broken_refs,
                "warnings": warnings,
                "integrity_errors": all_integrity_errors,
                "would_block_done": would_block_done or has_broken,
                "recommended_actions": list(dict.fromkeys(recommended)),
            }
            if divergence is not None:
                report["divergence"] = divergence
            if degraded_details:
                report["degraded_details"] = degraded_details
            return pid, report

        if getattr(store, "read_only", False) and hasattr(store, "read_consistently"):
            result = store.read_consistently(read_all, READ_KINDS["pulse"])
        else:
            _, result = read_all()
        return finalize(result)
    except (StoreNotReady, ArcadeError, OSError, ValueError, RuntimeError) as exc:
        return broken([str(exc)])
    finally:
        if owns_store and hasattr(store, "client") and hasattr(store.client, "close"):
            try:
                store.client.close()
            except (OSError, RuntimeError, ArcadeError, sqlite3.Error) as exc:
                log.debug("Failed to close pulse store client: %s", exc)


def exit_code_for_pulse(report: dict[str, Any], *, strict: bool = False) -> int:
    """Deterministic exit code: 0 healthy (or soft drift), 1 drift with --strict, 2 broken."""
    status = report.get("status")
    if status == "broken":
        return 2
    if status == "drift" and strict:
        return 1
    return 0


def _use_color(tty: bool | None = None) -> bool:
    is_tty = sys.stdout.isatty() if tty is None else tty
    if not is_tty or os.environ.get("NO_COLOR"):
        return False
    return os.environ.get("TERM") != "dumb"


def render_pulse(report: dict[str, Any], *, color: bool | None = None) -> str:
    """Render concise, terminal-safe human output for `cairnmind pulse`."""
    use_color = _use_color() if color is None else color
    status = str(report.get("status", "broken")).upper()
    colors = {"HEALTHY": "\x1b[32m", "DRIFT": "\x1b[33m", "BROKEN": "\x1b[31m"}
    reset = "\x1b[0m"
    label = f"{colors.get(status, '')}PULSE: {status}{reset}" if use_color else f"PULSE: {status}"

    drift = report.get("drift_files") or []
    stale = report.get("stale_test_tasks") or []
    degraded = report.get("degraded_entities") or []
    broken_refs = report.get("broken_refs") or []
    errors = report.get("integrity_errors") or []
    latency = report.get("latency_ms", 0)

    summary_parts = [
        f"{latency} ms",
        f"{len(drift)} drift",
        f"{len(stale)} stale tests",
        f"{len(degraded)} degraded",
    ]
    if broken_refs:
        summary_parts.append(f"{len(broken_refs)} broken refs")
    lines = [f"{label} ({', '.join(summary_parts)})"]

    if report.get("branch_or_tree_diverged") and isinstance(report.get("divergence"), dict):
        div = report["divergence"]
        prev_h = safe_text(str(div.get("previous_head") or "unknown")[:12])
        curr_h = safe_text(str(div.get("current_head") or "unknown")[:12])
        prev_b = safe_text(str(div.get("previous_branch") or "detached"))
        curr_b = safe_text(str(div.get("current_branch") or "detached"))
        lines.append(f"  branch_or_tree_diverged: {prev_b}@{prev_h} -> {curr_b}@{curr_h}")
    if drift:
        shown = ", ".join(safe_text(path, limit=120) for path in drift[:10])
        more = f" (+{len(drift) - 10} more)" if len(drift) > 10 else ""
        lines.append(f"  drift files: {shown}{more}")
    if stale:
        shown = ", ".join(safe_text(t, limit=80) for t in stale[:10])
        more = f" (+{len(stale) - 10} more)" if len(stale) > 10 else ""
        lines.append(f"  stale test tasks: {shown}{more}")
    if degraded:
        shown = ", ".join(safe_text(e, limit=80) for e in degraded[:10])
        more = f" (+{len(degraded) - 10} more)" if len(degraded) > 10 else ""
        lines.append(f"  degraded entities: {shown}{more}")
    for ref in broken_refs[:10]:
        lines.append(f"  broken ref: {safe_text(ref, limit=160)}")
    if len(broken_refs) > 10:
        lines.append(f"  ... (+{len(broken_refs) - 10} more)")
    for err in errors[:5]:
        lines.append(f"  integrity error: {safe_text(err, limit=240)}")
    if len(errors) > 5:
        lines.append(f"  ... (+{len(errors) - 5} more)")
    if not report.get("git_available") and status != "BROKEN":
        lines.append("  note: git_available=false (using file mtime/size + SHA-256 fallback)")
    for warning in report.get("warnings") or []:
        lines.append(f"  warning: {safe_text(warning, limit=160)}")
    actions = report.get("recommended_actions") or []
    if actions:
        lines.append("  next:")
        for action in actions[:5]:
            lines.append(f"    {safe_text(action, limit=240)}")
        if len(actions) > 5:
            lines.append(f"    ... (+{len(actions) - 5} more)")
    return "\n".join(lines)
