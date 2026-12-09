"""Hardened Git command construction and environment scrubbing for operational calls."""
from __future__ import annotations

import functools
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from cairnmind.pal.private_files import is_link, open_no_follow

_REAL_SUBPROCESS_RUN = subprocess.run

SAFE_GIT_CONFIG_ARGS: tuple[str, ...] = (
    "-c", "core.fsmonitor=false",
    "-c", "diff.external=",
    "-c", "core.pager=cat",
    "-c", "log.showSignature=false",
    "-c", "gpg.program=",
    "-c", "gpg.openpgp.program=",
    "-c", "gpg.x509.program=",
    "-c", "gpg.ssh.program=",
    "-c", "protocol.ext.allow=never",
    "-c", "diff.ignoreSubmodules=all",
    "-c", "submodule.recurse=false",
)

_STRIPPED_GIT_ENV_KEYS = frozenset({
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_EXTERNAL_DIFF",
    "GIT_EXEC_PATH",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_PAGER",
    "GIT_EDITOR",
    "GIT_SEQUENCE_EDITOR",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_TEMPLATE_DIR",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
})

_STRIPPED_GIT_ENV_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
_DRIVER_SECTION_RE = re.compile(
    r'(?im)^\s*\[\s*(filter|diff)(?:\s+"((?:\\.|[^"\\\r\n])*)"|\.([^\]\r\n\s]+))\s*\]'
)
_MAX_GIT_CONFIG_BYTES = 512 * 1024


def _read_config_safely(path: Path) -> tuple[str, bool]:
    """Read up to `_MAX_GIT_CONFIG_BYTES` of a non-symlink config file.

    Returns `(text, force_full_query)` where `force_full_query` is True when `path` is a symlink
    or exceeds `_MAX_GIT_CONFIG_BYTES` so callers fall back to `git config` inspection.
    """
    if is_link(path):
        return "", True
    try:
        fd = open_no_follow(path, os.O_RDONLY, private_on_create=False)
    except OSError:
        return "", False
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(_MAX_GIT_CONFIG_BYTES + 1)
    except OSError:
        return "", False
    if len(raw) > _MAX_GIT_CONFIG_BYTES:
        return raw[:_MAX_GIT_CONFIG_BYTES].decode("utf-8", "replace"), True
    return raw.decode("utf-8", "replace"), False


def _parse_null_driver_entries(raw: bytes) -> tuple[set[str], set[str]]:
    """Extract filter and diff driver names from NUL-delimited `git config -z` output."""
    filters: set[str] = set()
    diffs: set[str] = set()
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        key = entry.split(b"\n", 1)[0].decode("utf-8", "surrogateescape")
        first_dot = key.find(".")
        last_dot = key.rfind(".")
        if first_dot <= 0 or last_dot <= first_dot:
            continue
        kind = key[:first_dot].lower()
        driver = key[first_dot + 1:last_dot]
        if any(ch in driver for ch in ("\r", "\n", "\x00")):
            continue
        if kind == "filter":
            filters.add(driver)
        elif kind == "diff":
            diffs.add(driver)
    return filters, diffs


@functools.lru_cache(maxsize=16)
def _ambient_driver_keys(
    home: str | None,
    userprofile: str | None,
    xdg_config_home: str | None,
) -> tuple[frozenset[str], frozenset[str]]:
    """Query system and global git configs for filter/diff drivers so `.gitattributes` cannot trigger them."""
    _ = (home, userprofile, xdg_config_home)
    filters: set[str] = set()
    diffs: set[str] = set()
    env = safe_git_env()
    for scope_flag in ("--system", "--global"):
        try:
            res = _REAL_SUBPROCESS_RUN(
                [
                    "git",
                    *SAFE_GIT_CONFIG_ARGS,
                    "config",
                    scope_flag,
                    "--includes",
                    "-z",
                    "--get-regexp",
                    r"^(filter|diff)\.",
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if isinstance(res.stdout, bytes) and res.stdout:
            scope_filters, scope_diffs = _parse_null_driver_entries(res.stdout)
            filters.update(scope_filters)
            diffs.update(scope_diffs)
    return frozenset(filters), frozenset(diffs)


def _git_config_driver_keys(root: Path | str | None) -> tuple[set[str], set[str]]:
    """Query `git config --includes` for filter/diff drivers across includes and worktreeConfig."""
    target = Path(".") if root is None else Path(os.fspath(root))
    try:
        if not target.exists():
            return set(), set()
        query_dir = target if target.is_dir() else target.parent
    except OSError:
        return set(), set()
    cmd = ["git", *SAFE_GIT_CONFIG_ARGS]
    if root is not None:
        cmd.extend(["-C", str(query_dir)])
    cmd.extend(["config", "--includes", "-z", "--get-regexp", r"^(filter|diff)\."])
    try:
        res = _REAL_SUBPROCESS_RUN(
            cmd,
            env=safe_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set(), set()
    if not isinstance(res.stdout, bytes) or not res.stdout:
        return set(), set()
    return _parse_null_driver_entries(res.stdout)


def _resolve_commondir(git_dir: Path) -> Path | None:
    """Resolve ``<git_dir>/commondir`` when present, returning None if absent or unreadable."""
    common_raw, _ = _read_config_safely(git_dir / "commondir")
    common_clean = common_raw.strip()
    if not common_clean:
        return None
    commondir = Path(common_clean)
    return commondir if commondir.is_absolute() else (git_dir / commondir)


_GIT_INTERNAL_SUBDIRS = frozenset({"objects", "refs", "logs", "hooks", "info", "rr-cache", "reftable", "branches"})


def _collect_gitdir_configs(git_dir: Path, config_paths: list[Path]) -> None:
    """Append local, worktree, commondir, and submodule config candidates for ``git_dir``."""
    config_paths.extend([git_dir / "config", git_dir / "config.worktree"])
    bases = [git_dir]
    commondir = _resolve_commondir(git_dir)
    if commondir is not None:
        config_paths.extend([commondir / "config", commondir / "config.worktree"])
        bases.append(commondir)
    for base in bases:
        modules_dir = base / "modules"
        try:
            if not modules_dir.is_dir() or is_link(modules_dir):
                continue
            for walked, (dirpath, dirnames, _) in enumerate(os.walk(modules_dir, followlinks=False), start=1):
                dirnames[:] = [d for d in dirnames if d not in _GIT_INTERNAL_SUBDIRS]
                if walked > 256:
                    dirnames.clear()
                    break
                mdir = Path(dirpath)
                config_paths.extend([mdir / "config", mdir / "config.worktree"])
        except OSError:
            continue


def _is_valid_git_head(head_path: Path) -> bool:
    """Return True if ``head_path`` resembles a real Git HEAD file (ref pointer or 40/64-hex OID)."""
    if is_link(head_path):
        return True
    if not head_path.is_file():
        return False
    text, force = _read_config_safely(head_path)
    if force:
        return True
    first = text.splitlines()[0].strip() if text.splitlines() else ""
    if first.startswith("ref:"):
        return first[4:].lstrip(" \t").startswith("refs/")
    return len(first) in (40, 64) and all(ch in "0123456789abcdefABCDEF" for ch in first)


def _is_valid_git_dir(git_dir: Path) -> bool:
    """Return True if ``git_dir`` passes Git's repository directory validation."""
    commondir = _resolve_commondir(git_dir)
    bases = [git_dir, commondir] if commondir is not None else [git_dir]
    has_objects = any((base / "objects").is_dir() or is_link(base / "objects") for base in bases)
    has_refs = any(
        (base / "refs").is_dir()
        or is_link(base / "refs")
        or ((base / "refs").is_file() and ((base / "reftable").is_dir() or is_link(base / "reftable")))
        for base in bases
    )
    return has_objects and has_refs and _is_valid_git_head(git_dir / "HEAD")


def _collect_repo_drivers(root: Path | str | None) -> tuple[set[str], set[str]]:
    """Collect filter and diff driver names declared across system, global, and repository configs."""
    ambient_filters, ambient_diffs = _ambient_driver_keys(
        os.environ.get("HOME"),
        os.environ.get("USERPROFILE"),
        os.environ.get("XDG_CONFIG_HOME"),
    )
    seen_filters: set[str] = set(ambient_filters)
    seen_diffs: set[str] = set(ambient_diffs)

    effective_raw = "." if root is None else os.fspath(root)
    scan_starts = list(dict.fromkeys([Path(os.path.abspath(effective_raw)), Path(os.path.realpath(effective_raw))]))

    # Layer 1: Authoritative Git config engine query across logical and resolved roots.
    query_targets: list[Path | str | None] = [root]
    for scan_start in scan_starts:
        if root is None or str(scan_start) != effective_raw:
            query_targets.append(scan_start)
    for target in query_targets:
        git_filters, git_diffs = _git_config_driver_keys(target)
        seen_filters.update(git_filters)
        seen_diffs.update(git_diffs)

    # Layer 2: Static Python ancestor walk and config scan as defense in depth.
    config_paths: list[Path] = []
    for scan_start in scan_starts:
        try:
            cur = scan_start if scan_start.is_dir() else scan_start.parent
        except OSError:
            cur = scan_start
        while True:
            dot_git = cur / ".git"
            try:
                is_dir = dot_git.is_dir()
                is_file = (not is_dir) and dot_git.is_file() and not is_link(dot_git)
            except OSError:
                is_dir = False
                is_file = False
            if is_dir:
                _collect_gitdir_configs(dot_git, config_paths)
            elif is_file:
                pointer_text, _ = _read_config_safely(dot_git)
                for line in pointer_text.splitlines():
                    if line.lower().startswith("gitdir:"):
                        gitdir_raw = line.split(":", 1)[1].strip()
                        if gitdir_raw:
                            gitdir = (cur / gitdir_raw) if not Path(gitdir_raw).is_absolute() else Path(gitdir_raw)
                            _collect_gitdir_configs(gitdir, config_paths)
            try:
                bare_candidate = (
                    _is_valid_git_dir(cur)
                    or _is_valid_git_head(cur / "HEAD")
                    or (cur / "commondir").is_file()
                    or is_link(cur / "commondir")
                )
            except OSError:
                bare_candidate = False
            if bare_candidate:
                _collect_gitdir_configs(cur, config_paths)
            if cur.parent == cur:
                break
            cur = cur.parent

    for cfg in dict.fromkeys(config_paths):
        text, _ = _read_config_safely(cfg)
        if not text:
            continue
        for match in _DRIVER_SECTION_RE.finditer(text):
            kind = match.group(1).lower()
            quoted_driver = match.group(2)
            dot_driver = match.group(3)
            if quoted_driver is not None:
                driver = re.sub(r"\\(.)", r"\1", quoted_driver)
            elif dot_driver is not None:
                driver = dot_driver.lower()
            else:
                continue
            if any(ch in driver for ch in ("\r", "\n", "\x00")):
                continue
            if kind == "filter":
                seen_filters.add(driver)
            elif kind == "diff":
                seen_diffs.add(driver)

    return seen_filters, seen_diffs


def _repo_driver_override_args(root: Path | str | None) -> list[str]:
    """Return CLI overrides disabling every filter/diff driver declared in system/global/repo git config."""
    seen_filters, seen_diffs = _collect_repo_drivers(root)
    overrides: list[str] = []
    for driver in sorted(seen_filters):
        if "=" in driver:
            # Git's `-c key=val` splits on the first `=`, whereas `--config-env=key=ENV` splits on the last.
            overrides.extend([
                f"--config-env=filter.{driver}.clean=CAIRNMIND_GIT_EMPTY",
                f"--config-env=filter.{driver}.smudge=CAIRNMIND_GIT_EMPTY",
                f"--config-env=filter.{driver}.process=CAIRNMIND_GIT_EMPTY",
                f"--config-env=filter.{driver}.required=CAIRNMIND_GIT_FALSE",
            ])
        else:
            overrides.extend([
                "-c", f"filter.{driver}.clean=",
                "-c", f"filter.{driver}.smudge=",
                "-c", f"filter.{driver}.process=",
                "-c", f"filter.{driver}.required=false",
            ])
    for driver in sorted(seen_diffs):
        if "=" in driver:
            overrides.extend([
                f"--config-env=diff.{driver}.command=CAIRNMIND_GIT_EMPTY",
                f"--config-env=diff.{driver}.textconv=CAIRNMIND_GIT_EMPTY",
            ])
        else:
            overrides.extend([
                "-c", f"diff.{driver}.command=",
                "-c", f"diff.{driver}.textconv=",
            ])
    return overrides


def safe_git_argv(
    root: Path | str | None,
    *args: str,
    literal_pathspecs: bool = False,
) -> list[str]:
    """Build a hardened `git` argv that disables fsmonitor, external diff, textconv, and filter drivers."""
    cmd = ["git", *SAFE_GIT_CONFIG_ARGS, *_repo_driver_override_args(root)]
    if literal_pathspecs:
        cmd.append("--literal-pathspecs")
    if root is not None:
        cmd.extend(["-C", str(root)])
    cmd.extend(args)
    return cmd


def safe_git_env(
    environ: Mapping[str, str] | None = None,
    *,
    allow_ssh: bool = False,
    interactive: bool = False,
    optional_locks: bool = False,
) -> dict[str, str]:
    """Return a copy of `environ` with dangerous Git execution/config overrides removed."""
    source = os.environ if environ is None else environ
    env = {
        k: v
        for k, v in source.items()
        if k not in _STRIPPED_GIT_ENV_KEYS
        and not k.startswith(_STRIPPED_GIT_ENV_PREFIXES)
        and (allow_ssh or k not in {"GIT_SSH", "GIT_SSH_COMMAND"})
    }
    if not optional_locks:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    if not interactive:
        env["GIT_TERMINAL_PROMPT"] = "0"
    env["CAIRNMIND_GIT_EMPTY"] = ""
    env["CAIRNMIND_GIT_FALSE"] = "false"
    return env
