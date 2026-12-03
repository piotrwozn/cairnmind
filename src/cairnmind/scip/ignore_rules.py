"""Canonical ignore matching shared by file indexing, snapshot export and memory audit.

Combines Git's own `git check-ignore --stdin -z` (for `.gitignore`, nested ignore files,
negations like `!important.env` and `.git/info/exclude`) with `.cairnmindignore` specs,
while rejecting symlinks that escape the project root and detecting binary files via NUL bytes.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import unicodedata
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

import pathspec
from pathspec.patterns.gitwildmatch import GitWildMatchPattern

from cairnmind.pal.path_spelling import ignores_case, relative_on_disk
from cairnmind.pal.private_files import is_link, is_reparse_point

CAIRNMINDIGNORE = ".cairnmindignore"
GITIGNORE = ".gitignore"
BINARY_PROBE_BYTES = 8192
_DIR_MARK = "ps_d"


def is_unicode_insensitive(_root: Path) -> bool:
    """True on platforms (macOS VFS) where NFC and NFD filenames refer to the same file."""
    return sys.platform == "darwin"


def is_binary_bytes(data: bytes) -> bool:
    """Return True if raw bytes contain a NUL byte (canonical binary-file heuristic)."""
    return b"\x00" in data[:BINARY_PROBE_BYTES] or b"\x00" in data


def escapes_root(path: Path, root: Path) -> bool:
    """Return True if `path` (or any symlink along it) resolves outside `root`."""
    try:
        resolved_root = root.expanduser().resolve()
        resolved_path = path.expanduser().resolve()
    except OSError:
        return True
    return not resolved_path.is_relative_to(resolved_root)


def is_git_worktree(root: Path) -> bool:
    """Return True if `root` is inside a Git worktree."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, timeout=15,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.decode("utf-8", "replace").strip() == "true"


def git_check_ignore(root: Path, rel_paths: Sequence[str], *, no_index: bool = True) -> set[str] | None:
    """Batch-check relative POSIX paths with `git check-ignore --stdin -z`.

    Returns the set of ignored paths, or None if Git is unavailable or `root` is not a Git worktree.
    Chunks large batches to avoid oversized stdin buffers.
    """
    cleaned = [p for p in rel_paths if isinstance(p, str) and p and "\x00" not in p]
    if not cleaned:
        return set()
    unicode_folds = is_unicode_insensitive(root)
    if unicode_folds:
        expanded = list(dict.fromkeys(
            cand
            for p in cleaned
            for cand in (p, unicodedata.normalize("NFC", p), unicodedata.normalize("NFD", p))
        ))
    else:
        expanded = list(dict.fromkeys(cleaned))
    raw_ignored: set[str] = set()
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    base_cmd = ["git", "-C", str(root), "check-ignore", "--stdin", "-z"]
    if no_index:
        base_cmd.append("--no-index")
    for offset in range(0, len(expanded), 4000):
        batch = expanded[offset:offset + 4000]
        payload = ("\x00".join(batch) + "\x00").encode("utf-8", "surrogateescape")
        try:
            result = subprocess.run(base_cmd, input=payload, capture_output=True, timeout=30,
                                    env=env, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode == 1:
            continue  # Exit 1 means none of the paths in this batch were ignored.
        if result.returncode != 0:
            return None  # Exit 128 etc.: not a git repo or unreadable ignore state.
        for item in result.stdout.split(b"\x00"):
            if item:
                raw_ignored.add(item.decode("utf-8", "surrogateescape"))
    if not unicode_folds:
        return {p for p in cleaned if p in raw_ignored}
    return {
        p for p in cleaned
        if p in raw_ignored
        or unicodedata.normalize("NFC", p) in raw_ignored
        or unicodedata.normalize("NFD", p) in raw_ignored
    }


def _has_unclosed_bracket(line: str) -> bool:
    """Return True when a gitignore line contains an unclosed `[` class that Git rejects."""
    if not line or line.startswith("#"):
        return False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            j = i + 1
            if j < n and line[j] in "!^":
                j += 1
            if j < n and line[j] == "]":
                j += 1
            closed = False
            while j < n:
                cur = line[j]
                if cur == "\\":
                    j += 2
                    continue
                if cur == "/":
                    return True
                if cur == "]":
                    closed = True
                    i = j + 1
                    break
                j += 1
            if not closed:
                return True
            continue
        i += 1
    return False


def find_ignore_entry(
    folder: Path,
    names: Sequence[str],
    filename: str,
    *,
    ignore_case: bool,
) -> Path | None:
    """Locate `filename` inside `folder` using `names`, matching case-insensitively when requested."""
    if filename in names:
        return folder / filename
    if not ignore_case:
        return None
    want = filename.casefold()
    for name in sorted(names):
        if name.casefold() == want:
            return folder / name
    return None


def load_spec_file(
    path: Path,
    *,
    ignore_case: bool = False,
    normalize_nfc: bool = False,
) -> pathspec.GitIgnoreSpec | None:
    """Load one ignore file without following symlinks or reparse points."""
    if is_link(path) or is_reparse_point(path) or not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if normalize_nfc:
        lines = [unicodedata.normalize("NFC", line) for line in lines]
    patterns: list[GitWildMatchPattern] = []
    for line in lines:
        if _has_unclosed_bracket(line):
            continue
        try:
            compiled = GitWildMatchPattern(line)
        except (ValueError, re.error):
            fallback_line = re.sub(r"(?<!\\)((?:\\\\)*)\\/", r"\1/", line)
            if fallback_line == line:
                continue
            try:
                compiled = GitWildMatchPattern(fallback_line)
            except (ValueError, re.error):
                continue
        if compiled.regex is not None:
            raw_pattern = compiled.regex.pattern
            pattern = raw_pattern
            if pattern == "^(?:.+/)?(?P<ps_d>/).*$":
                pattern = "^.+(?P<ps_d>/).*$"
            elif pattern.endswith("(?:/.+)?(?P<ps_d>/).*$"):
                pattern = pattern.removesuffix("(?:/.+)?(?P<ps_d>/).*$") + "/.+(?P<ps_d>/).*$"
            elif pattern.endswith("/.*$") and not pattern.endswith("(?P<ps_d>/).*$"):
                # Git treats `dir/**` as matching strictly inside `dir/`, never `dir/` itself, so `!dir/file` can re-include.
                pattern = f"{pattern.removesuffix('/.*$')}/.+$"
            # Allow `!dir/` / `!dir` directory negations to reopen directories blocked by `dir/**` without un-ignoring files inside.
            if compiled.include is False:
                if pattern.endswith("(?P<ps_d>/).*$"):
                    pattern = pattern.removesuffix("(?P<ps_d>/).*$") + "(?:/$|(?P<ps_d>/).+$)"
                elif pattern.endswith("(?:(?P<ps_d>/).*)?$"):
                    pattern = pattern.removesuffix("(?:(?P<ps_d>/).*)?$") + "(?:/$|(?P<ps_d>/).+)?$"
            flags = compiled.regex.flags | (re.IGNORECASE if ignore_case else 0)
            if pattern != raw_pattern or ignore_case:
                try:
                    compiled = GitWildMatchPattern(re.compile(pattern, flags), compiled.include)
                except (ValueError, re.error):
                    continue
        patterns.append(compiled)
    return pathspec.GitIgnoreSpec(patterns)


def _norm_part_tuple(
    parts: tuple[str, ...],
    *,
    ignore_case: bool,
    normalize_nfc: bool,
) -> tuple[str, ...]:
    if normalize_nfc:
        parts = tuple(unicodedata.normalize("NFC", part) for part in parts)
    if ignore_case:
        parts = tuple(part.casefold() for part in parts)
    return parts


def match_specs(
    root: Path,
    specs: dict[Path, pathspec.GitIgnoreSpec],
    rel_posix: str,
    *,
    is_dir: bool = False,
    ignore_case: bool = False,
    normalize_nfc: bool = False,
) -> bool:
    """Evaluate a sorted mapping of directory specs against a project-relative POSIX path."""
    if not specs:
        return False
    raw_rel_parts = PurePosixPath(rel_posix).parts
    norm_rel_parts = _norm_part_tuple(raw_rel_parts, ignore_case=ignore_case, normalize_nfc=normalize_nfc)
    out_include: bool | None = None
    out_priority = 0
    for base, spec in sorted(specs.items(), key=lambda row: len(row[0].parts)):
        if not base.is_relative_to(root):
            continue
        norm_base_parts = _norm_part_tuple(base.relative_to(root).parts, ignore_case=ignore_case, normalize_nfc=normalize_nfc)
        depth = len(norm_base_parts)
        if len(norm_rel_parts) <= depth or norm_rel_parts[:depth] != norm_base_parts:
            continue
        relative = "/".join(raw_rel_parts[depth:]) + ("/" if is_dir else "")
        if normalize_nfc:
            relative = unicodedata.normalize("NFC", relative)
        for pattern in spec.patterns:
            if pattern.include is None:
                continue
            matched = pattern.match_file(relative)
            if matched is None:
                continue
            dir_mark = matched.match.groupdict().get(_DIR_MARK)
            is_ancestor_mark = bool(dir_mark) and matched.match.end(_DIR_MARK) < len(relative)
            priority = 1 if is_ancestor_mark else 2
            if priority >= out_priority:
                out_include = pattern.include
                out_priority = priority
    return bool(out_include)


def _normalize_rel_posix(rel_path: str) -> str | None:
    """Normalize a repo-relative POSIX path without stripping leading dots on hidden entries."""
    if not isinstance(rel_path, str):
        return None
    p = rel_path.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    while "//" in p:
        p = p.replace("//", "/")
    p = p.rstrip("/")
    if not p or p == "." or "\x00" in p:
        return None
    parts = PurePosixPath(p).parts
    if ".." in parts:
        return None
    return PurePosixPath(*parts).as_posix()


class IgnoreMatcher:
    """Canonical matcher combining `.gitignore` (via Git when available) and `.cairnmindignore`."""

    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()
        self._ignores_case = ignores_case(self.root)
        self._normalize_nfc = is_unicode_insensitive(self.root)
        self._git_repo = is_git_worktree(self.root)
        self._cairnmind_specs = self._collect_specs(CAIRNMINDIGNORE)
        self._git_specs = {} if self._git_repo else self._collect_specs(GITIGNORE)

    def _disk_rel(self, rel_posix: str) -> str:
        if not (self._ignores_case or self._normalize_nfc):
            return rel_posix
        on_disk = relative_on_disk(self.root / rel_posix, self.root)
        return on_disk.as_posix() if on_disk is not None else rel_posix

    def _collect_specs(self, filename: str) -> dict[Path, pathspec.GitIgnoreSpec]:
        specs: dict[Path, pathspec.GitIgnoreSpec] = {}
        for dirpath, dirs, names in os.walk(self.root, followlinks=False):
            folder = Path(dirpath)
            if folder != self.root and (is_link(folder) or is_reparse_point(folder)):
                dirs[:] = []
                continue
            entry = find_ignore_entry(folder, names, filename, ignore_case=self._ignores_case)
            if entry is not None:
                spec = load_spec_file(entry, ignore_case=self._ignores_case, normalize_nfc=self._normalize_nfc)
                if spec is not None:
                    specs[folder] = spec
            dirs[:] = [
                d
                for d in sorted(dirs)
                if d.casefold() != ".git"
                and not is_link(folder / d)
                and not is_reparse_point(folder / d)
                and not self._matches_specs(
                    self.root, specs, (folder / d).relative_to(self.root).as_posix(), is_dir=True
                )
            ]
        return specs

    def _matches_specs(self, root: Path, specs: dict[Path, pathspec.GitIgnoreSpec], rel_posix: str,
                       is_dir: bool = False) -> bool:
        return match_specs(
            root, specs, rel_posix,
            is_dir=is_dir, ignore_case=self._ignores_case, normalize_nfc=self._normalize_nfc,
        )

    def _path_or_ancestor_matches(self, specs: dict[Path, pathspec.GitIgnoreSpec], disk_rel: str) -> bool:
        """Honor directory-pruning semantics when any ancestor directory is ignored before checking the file."""
        if not specs:
            return False
        parts = PurePosixPath(disk_rel).parts
        for depth in range(1, len(parts)):
            if self._matches_specs(self.root, specs, "/".join(parts[:depth]), is_dir=True):
                return True
        return self._matches_specs(self.root, specs, disk_rel, is_dir=False)

    def ignored_set(self, rel_paths: Sequence[str]) -> set[str]:
        """Return the subset of `rel_paths` (POSIX relative to root) ignored by `.cairnmindignore` or `.gitignore`."""
        pairs: list[tuple[str, str]] = []
        for raw in rel_paths:
            if not isinstance(raw, str):
                continue
            norm = _normalize_rel_posix(raw)
            if norm is not None:
                pairs.append((raw, norm))
        normalized = list(dict.fromkeys(norm for _, norm in pairs))
        if not normalized:
            return set()
        disk_by_rel = {rel: self._disk_rel(rel) for rel in normalized}
        ignored_norms: set[str] = set()
        remaining: list[str] = []
        for rel in normalized:
            # Evaluate the canonical on-disk spelling so a root rule on a non-canonical
            # query cannot short-circuit a nested directory negation (e.g. Sub/!keep.log).
            disk_rel = disk_by_rel[rel]
            if (
                any(part.casefold() == ".git" for part in PurePosixPath(rel).parts)
                or any(part.casefold() == ".git" for part in PurePosixPath(disk_rel).parts)
                or self._path_or_ancestor_matches(self._cairnmind_specs, disk_rel)
            ):
                ignored_norms.add(rel)
            else:
                remaining.append(rel)
        if remaining:
            fallback = remaining
            if self._git_repo:
                query_paths = list(dict.fromkeys(disk_by_rel[rel] for rel in remaining))
                git_hits = git_check_ignore(self.root, query_paths, no_index=True)
                if git_hits is not None:
                    ignored_norms.update(rel for rel in remaining if disk_by_rel[rel] in git_hits)
                    fallback = []
                elif not self._git_specs:
                    self._git_specs = self._collect_specs(GITIGNORE)
            for rel in fallback:
                if self._path_or_ancestor_matches(self._git_specs, disk_by_rel[rel]):
                    ignored_norms.add(rel)
        return {raw for raw, norm in pairs if norm in ignored_norms}

    def is_ignored(self, rel_path: str) -> bool:
        return isinstance(rel_path, str) and rel_path in self.ignored_set([rel_path])
