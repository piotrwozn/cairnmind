"""Reserved portable-memory artifacts and read-only bindings of foreign paths.

Bindings change a local scope view, never the archived source or record itself.
Foreign paths are normalized lexically: resolving them on this machine could
follow an unrelated host's symlink and would change their provenance. Only the
system's own links (/tmp and /var on macOS, see system_links) are spelled out.
"""
from __future__ import annotations

import json
import ntpath
import os
import posixpath
import subprocess
import unicodedata
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from cairnmind.pal.path_spelling import canonical_disk_path, match_registered_root, relative_on_disk
from cairnmind.pal.private_files import is_link
from cairnmind.pal.system_links import system_spelling
from cairnmind.storage.storage_query import db_find

# Snapshots are written to the first directory. The second is where versions up to 0.9.0 wrote
# them: it is still read, and still reserved, so that a package left there is neither indexed
# nor counted as project code.
MEMORY_RELATIVE = Path(".memory/cairnmind")
EARLIER_MEMORY_RELATIVE = Path(".memory/devbrain")
MEMORY_DIRECTORIES = (MEMORY_RELATIVE, EARLIER_MEMORY_RELATIVE)
# The published memory of a team (#170): one file per record, committed with a branch. It is not an
# archive, so it is not in MEMORY_DIRECTORIES (where snapshots are looked for), but it is reserved like
# one: a commit that only changes memory then changes no code fingerprint, index or scope check.
PUBLISHED_RELATIVE = Path(".memory/cairnmind-published")
RESERVED_DIRECTORIES = (*MEMORY_DIRECTORIES, PUBLISHED_RELATIVE)
# Pathspecs that keep Git from listing the reserved directories at all: a snapshot of a large project
# holds tens of thousands of objects, and the worktree is listed at every code-state capture (#158).
# Case-sensitive in Git; is_reserved_memory, which ignores case, still filters what Git lists.
GIT_PATHSPEC = ("--", ".", *(f":(exclude){directory.as_posix()}" for directory in RESERVED_DIRECTORIES))


def _in_reserved(path: Path, directory: Path) -> bool:
    """Whether ``path`` lies in ``directory``, whose last two names (`.memory/<name>`) are compared without
    case: on a file system that ignores case `.Memory/Cairnmind` is the reserved directory (#230). The
    names before them (the place of a project registered below a root) are compared exactly."""
    size = len(directory.parts)
    head = size - 2
    return (len(path.parts) >= size and path.parts[:head] == directory.parts[:head]
            and tuple(part.casefold() for part in path.parts[head:size]) == directory.parts[head:])


def is_reserved_memory(relative: str | Path) -> bool:
    # Called for every file of a worktree: a path that does not mention the directory
    # cannot normalise into it. Case-folded, because the reserved names are compared without case.
    if ".memory" not in os.fspath(relative).casefold():
        return False
    path = Path(os.path.normpath(relative))
    return not path.is_absolute() and any(_in_reserved(path, directory) for directory in RESERVED_DIRECTORIES)


def nested_reserved(store, base: str | Path) -> tuple[Path, ...]:
    """The reserved directories of every registered project root strictly below ``base``, relative to it (#174).

    One repository can hold several projects, each registered at its own subdirectory and publishing
    its memory there. What one project's memory writes is then neither indexed, fingerprinted nor
    scope-checked as code of a project registered above it. A directory of the same name that is no
    registered project's is ordinary files.

    A root counts by where it lies in its repository, not only by its path: in another worktree of the
    same repository, a project registered at ``services/a`` of the main checkout still reserves
    ``services/a/.memory/...`` there.
    """
    base = canonical_disk_path(base)
    roots = {canonical_disk_path(row["path"]) for row in db_find(store, "project_roots", columns=("path",))
             if isinstance(row.get("path"), str) and row["path"]}
    # Below `base` by identity too, spelled as a walk of `base` lists the names: on a file system that ignores
    # case a project registered as `REPO/Services/Alpha` is the folder `services/alpha` of `Repo` (#230).
    below = {relative for relative in (relative_on_disk(root, base) for root in roots) if relative is not None}
    place = _repository_place(base) if roots else None
    if place is not None:
        common, prefix = place
        for root in roots:
            other = _repository_place(root)
            if other is not None and other[0] == common and len(other[1]) > len(prefix) \
                    and other[1][:len(prefix)] == prefix:
                below.add(Path(*other[1][len(prefix):]))
    return tuple(sorted(relative / directory for relative in below for directory in RESERVED_DIRECTORIES))


def _repository_place(path: Path) -> tuple[Path, tuple[str, ...]] | None:
    """(common Git directory, parts of the path below its worktree's top), or None outside Git.

    Read from the files where they say it (a `.git` directory), so that no process is started for
    each registered root; a `.git` file (a linked worktree or a submodule) is asked of Git.
    """
    for top in (path, *path.parents):
        marker = top / ".git"
        try:
            if marker.is_dir():
                return marker.resolve(), path.relative_to(top).parts
            if not marker.exists():
                continue
        except OSError:
            return None
        try:
            result = subprocess.run(["git", "-C", str(path), "rev-parse", "--git-common-dir", "--show-prefix"],
                                    capture_output=True, timeout=20, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
        except (OSError, subprocess.SubprocessError):
            return None
        lines = os.fsdecode(result.stdout).split("\n")
        if result.returncode or len(lines) < 2 or not lines[0]:
            return None
        return (path / lines[0]).resolve(), Path(lines[1]).parts
    return None


def is_reserved_below(relative: str | Path, directories: tuple[Path, ...]) -> bool:
    """Whether a path relative to a root lies in one of ``directories`` (from nested_reserved)."""
    if not directories or ".memory" not in os.fspath(relative).casefold():
        return False
    path = Path(os.path.normpath(relative))
    return not path.is_absolute() and any(_in_reserved(path, directory) for directory in directories)


def git_pathspec(directories: tuple[Path, ...] = ()) -> tuple[str, ...]:
    """GIT_PATHSPEC, also leaving out ``directories``; taken literally, since they are names of real folders."""
    return (*GIT_PATHSPEC, *(f":(exclude,literal){directory.as_posix()}" for directory in directories))


def snapshot_directory(root: str | Path) -> Path | None:
    """The directory of a worktree that holds a snapshot to read: the current one, else the earlier one."""
    for directory in MEMORY_DIRECTORIES:
        manifest = Path(root) / directory / "manifest.json"
        if manifest.exists() or is_link(manifest):
            return Path(root) / directory
    return None


def is_memory_path(path: str | Path, root: str | Path) -> bool:
    """Match the exact reserved subtree without following foreign symlinks."""
    path, root = Path(path), system_spelling(os.path.abspath(root))
    path = system_spelling(os.path.abspath(path if path.is_absolute() else root / path))
    return path.is_relative_to(root) and is_reserved_memory(path.relative_to(root))


def _absolute(value) -> Path | None:
    """A recorded absolute path, normalized and spelled through the system's own links, so that a path
    recorded as /var/folders/... and one recorded as /private/var/folders/... on macOS compare equal (#229).
    No other link is followed: those of an unrelated host would change the path's provenance."""
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    path = Path(value)
    return system_spelling(os.path.normpath(value)) if path.is_absolute() else None


def _origin_absolute(value) -> PurePath | None:
    """A recorded origin path from either POSIX or Windows, normalized lexically without following foreign symlinks."""
    if isinstance(value, PurePath):
        if not value.is_absolute():
            return None
        return system_spelling(value) if isinstance(value, Path) else value
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    value = unicodedata.normalize("NFC", value)
    is_unc = value.startswith(("\\\\", "//")) and not value.startswith("///") and PureWindowsPath(value).is_absolute()
    if is_unc:
        norm_unc = ntpath.normpath(value)
        return Path(norm_unc) if os.name == "nt" else PureWindowsPath(norm_unc)
    native = Path(value)
    if native.is_absolute():
        return system_spelling(os.path.normpath(value))
    if not value.startswith(("//", "\\")) and PurePosixPath(value).is_absolute():
        return PurePosixPath(posixpath.normpath(value))
    if PureWindowsPath(value).is_absolute():
        return PureWindowsPath(ntpath.normpath(value))
    return None


def origin_relative_parts(value: str | PurePath | None, origin: str | PurePath | None) -> tuple[str, ...] | None:
    """Relative path parts of ``value`` inside ``origin`` (``()`` when equal), across POSIX and Windows flavours."""
    path = _origin_absolute(value)
    base = _origin_absolute(origin)
    if path is None or base is None:
        return None
    if isinstance(path, PurePosixPath) and isinstance(base, PurePosixPath):
        p_posix, b_posix = PurePosixPath(path), PurePosixPath(base)
        return p_posix.relative_to(b_posix).parts if p_posix.is_relative_to(b_posix) else None
    if isinstance(path, PureWindowsPath) and isinstance(base, PureWindowsPath):
        p_win, b_win = PureWindowsPath(path), PureWindowsPath(base)
        if p_win.is_relative_to(b_win):
            return p_win.relative_to(b_win).parts
        p_parts = tuple(unicodedata.normalize("NFC", part).casefold() for part in p_win.parts)
        b_parts = tuple(unicodedata.normalize("NFC", part).casefold() for part in b_win.parts)
        if b_parts and len(p_parts) >= len(b_parts) and p_parts[: len(b_parts)] == b_parts:
            return p_win.parts[len(b_parts) :]
        return None
    return None


def is_under_origin(value: str | PurePath | None, origin: str | PurePath | None) -> bool:
    """True when ``value`` equals or lies inside ``origin`` in the same OS path flavour."""
    return origin_relative_parts(value, origin) is not None


def memory_bindings(store, project_id: str) -> list[tuple[PurePath, Path]]:
    """Return unambiguous, project-scoped mappings into registered local roots."""
    registered = [
        canonical_disk_path(row["path"])
        for row in db_find(store, "project_roots", {"project_id": project_id}, columns=("path",))
        if isinstance(row.get("path"), str) and row["path"]
    ]
    rows = db_find(store, "memory_bindings", {"project_id": project_id}, columns=("origin_root", "local_root"))
    candidates: dict[PurePath, set[Path]] = {}
    for row in rows:
        origin, local = _origin_absolute(row.get("origin_root")), _absolute(row.get("local_root"))
        matched = match_registered_root(local, registered) if (origin is not None and local is not None) else None
        if origin is not None and matched is not None:
            candidates.setdefault(origin, set()).add(Path(matched))
    return sorted(((origin, next(iter(locals_))) for origin, locals_ in candidates.items()
                   if len(locals_) == 1), key=lambda pair: (-len(pair[0].parts), str(pair[0]), str(pair[1])))


def imported_source_ids(store, project_id: str) -> set[str]:
    """Receipt membership distinguishes imported archives from local evidence."""
    rows = db_find(store, "memory_imports", {"project_id": project_id}, columns=("source_ids",))
    return {source_id for row in rows for source_id in (row.get("source_ids") or []) if isinstance(source_id, str)}


def bound_metadata(store, project_id: str, metadata, *, bindings=None) -> dict:
    """Map scope-bearing fields; leave every other provenance field untouched."""
    if isinstance(metadata, (str, bytes)):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            return {}
    if not isinstance(metadata, dict):
        return {}
    result = dict(metadata)
    mappings = memory_bindings(store, project_id) if bindings is None else bindings
    for field in ("root", "worktree", "worktree_root", "path"):
        raw_val = result.get(field)
        if not isinstance(raw_val, str) or not raw_val:
            continue
        for origin, local in mappings:
            rel_parts = origin_relative_parts(raw_val, origin)
            if rel_parts is not None:
                result[field] = str(Path(local).joinpath(*rel_parts))
                break
    return result
