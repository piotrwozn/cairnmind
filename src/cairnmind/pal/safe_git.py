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
_DRIVER_SECTION_RE = re.compile(r'(?im)^\s*\[\s*(filter|diff)(?:\s+"([^"\r\n]+)"|\.([^\]\r\n\s]+))\s*\]')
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
        if not driver or any(ch in driver for ch in ("\r", "\n", "\x00")):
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


def _git_config_driver_keys(root: Path) -> tuple[set[str], set[str]]:
    """Query `git config --includes` for filter/diff drivers across includes and worktreeConfig."""
    try:
        res = _REAL_SUBPROCESS_RUN(
            ["git", *SAFE_GIT_CONFIG_ARGS, "-C", str(root), "config", "--includes", "-z", "--get-regexp",
             r"^(filter|diff)\."],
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
    objects_dir = git_dir / "objects"
    refs_dir = git_dir / "refs"
    reftable_dir = git_dir / "reftable"
    return (
        (objects_dir.is_dir() or is_link(objects_dir))
        and (
            refs_dir.is_dir()
            or is_link(refs_dir)
            or (refs_dir.is_file() and (reftable_dir.is_dir() or is_link(reftable_dir)))
        )
        and _is_valid_git_head(git_dir / "HEAD")
    )


def _collect_repo_drivers(root: Path | str | None) -> tuple[set[str], set[str]]:
    """Collect filter and diff driver names declared across system, global, and repository configs."""
    ambient_filters, ambient_diffs = _ambient_driver_keys(
        os.environ.get("HOME"),
        os.environ.get("USERPROFILE"),
        os.environ.get("XDG_CONFIG_HOME"),
    )
    seen_filters: set[str] = set(ambient_filters)
    seen_diffs: set[str] = set(ambient_diffs)

    if root is not None:
        raw_root = os.fspath(root)
        scan_starts = list(dict.fromkeys([Path(os.path.abspath(raw_root)), Path(os.path.realpath(raw_root))]))
        config_paths: list[Path] = []
        needs_git_config = False
        for scan_start in scan_starts:
            cur = scan_start
            while True:
                dot_git = cur / ".git"
                try:
                    exists = dot_git.exists()
                except OSError:
                    exists = False
                if exists:
                    if is_link(dot_git):
                        needs_git_config = True
                    elif dot_git.is_dir():
                        if _is_valid_git_dir(dot_git):
                            config_paths.extend([dot_git / "config", dot_git / "config.worktree"])
                    elif dot_git.is_file():
                        pointer_text, ptr_force = _read_config_safely(dot_git)
                        if ptr_force:
                            needs_git_config = True
                        for line in pointer_text.splitlines():
                            if line.lower().startswith("gitdir:"):
                                gitdir_raw = line.split(":", 1)[1].strip()
                                gitdir = (cur / gitdir_raw) if not Path(gitdir_raw).is_absolute() else Path(gitdir_raw)
                                config_paths.extend([gitdir / "config", gitdir / "config.worktree"])
                                commondir_file = gitdir / "commondir"
                                common_raw, common_force = _read_config_safely(commondir_file)
                                if common_force:
                                    needs_git_config = True
                                common_raw = common_raw.strip()
                                if common_raw:
                                    commondir = (
                                        (gitdir / common_raw) if not Path(common_raw).is_absolute() else Path(common_raw)
                                    )
                                    config_paths.extend([commondir / "config", commondir / "config.worktree"])
                else:
                    bare_cfg = cur / "config"
                    if _is_valid_git_dir(cur) and (is_link(bare_cfg) or bare_cfg.is_file()):
                        config_paths.extend([bare_cfg, cur / "config.worktree"])
                if cur.parent == cur:
                    break
                cur = cur.parent

        for cfg in dict.fromkeys(config_paths):
            if cfg.name == "config.worktree" and (is_link(cfg) or cfg.exists()):
                needs_git_config = True
            text, force_query = _read_config_safely(cfg)
            if force_query:
                needs_git_config = True
            if not text:
                continue
            folded = text.replace("\\\r\n", "").replace("\\\n", "").lower()
            if any(kw in folded for kw in ("filter", "diff", "include", "worktreeconfig")):
                needs_git_config = True
            for match in _DRIVER_SECTION_RE.finditer(text):
                kind = match.group(1).lower()
                driver = match.group(2) or match.group(3)
                if not driver or any(ch in driver for ch in ("\r", "\n", "\x00")):
                    continue
                if kind == "filter":
                    seen_filters.add(driver)
                elif kind == "diff":
                    seen_diffs.add(driver)

        if needs_git_config:
            git_filters, git_diffs = _git_config_driver_keys(scan_starts[-1])
            seen_filters.update(git_filters)
            seen_diffs.update(git_diffs)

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
