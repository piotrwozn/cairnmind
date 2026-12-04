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
import sys
import unicodedata
from collections.abc import Mapping
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from cairnmind.pal.path_spelling import (
    canonical_disk_path,
    ignores_case,
    match_registered_root,
    path_within,
    relative_on_disk,
    same_path,
)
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


def _norm_part(part: str, *, case_insensitive: bool = False, normalize_nfc: bool = False) -> str:
    value = unicodedata.normalize("NFC", part) if normalize_nfc else part
    return value.casefold() if case_insensitive else value


def _root_flags(
    root: Path | None,
    case_insensitive: bool | None,
    normalize_nfc: bool | None,
) -> tuple[bool, bool]:
    icase = (
        case_insensitive
        if case_insensitive is not None
        else (ignores_case(root) if root is not None and root.exists() else False)
    )
    nfc = normalize_nfc if normalize_nfc is not None else (sys.platform == "darwin")
    return icase, nfc


def strip_relative_prefix(
    path_posix: str,
    prefix_posix: str,
    *,
    case_insensitive: bool = False,
    normalize_nfc: bool = False,
) -> str | None:
    """Strip a repository subdirectory prefix segment-wise, respecting case/NFC settings."""
    if not prefix_posix:
        return path_posix
    prefix_parts = tuple(
        _norm_part(p, case_insensitive=case_insensitive, normalize_nfc=normalize_nfc)
        for p in PurePosixPath(prefix_posix.rstrip("/")).parts
        if p and p != "."
    )
    if not prefix_parts:
        return path_posix
    raw_parts = PurePosixPath(path_posix).parts
    if len(raw_parts) < len(prefix_parts):
        return None
    head = tuple(
        _norm_part(p, case_insensitive=case_insensitive, normalize_nfc=normalize_nfc)
        for p in raw_parts[:len(prefix_parts)]
    )
    if head != prefix_parts:
        return None
    tail = raw_parts[len(prefix_parts):]
    return PurePosixPath(*tail).as_posix() if tail else ""


def _in_reserved(
    path: Path,
    directory: Path,
    *,
    case_insensitive: bool = False,
    normalize_nfc: bool = False,
) -> bool:
    """Whether ``path`` lies in ``directory``, whose last two names (`.memory/<name>`) are compared without
    case: on a file system that ignores case `.Memory/Cairnmind` is the reserved directory (#230). The
    names before them (the place of a project registered below a root) honor ``case_insensitive``/``normalize_nfc``."""
    size = len(directory.parts)
    head = max(0, size - 2)
    if len(path.parts) < size:
        return False
    prefix_ok = (
        tuple(_norm_part(p, case_insensitive=case_insensitive, normalize_nfc=normalize_nfc) for p in path.parts[:head])
        == tuple(_norm_part(p, case_insensitive=case_insensitive, normalize_nfc=normalize_nfc) for p in directory.parts[:head])
    )
    tail_ok = (
        tuple(_norm_part(p, case_insensitive=True, normalize_nfc=normalize_nfc) for p in path.parts[head:size])
        == tuple(_norm_part(p, case_insensitive=True, normalize_nfc=normalize_nfc) for p in directory.parts[head:])
    )
    return prefix_ok and tail_ok


def is_reserved_memory(relative: str | Path) -> bool:
    # Called for every file of a worktree: a path that does not mention the directory
    # cannot normalise into it. Case-folded, because the reserved names are compared without case.
    nfc = sys.platform == "darwin"
    if ".memory" not in os.fspath(relative).casefold():
        return False
    path = Path(os.path.normpath(relative))
    return not path.is_absolute() and any(_in_reserved(path, directory, normalize_nfc=nfc) for directory in RESERVED_DIRECTORIES)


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
    icase = ignores_case(base) if base.exists() else (os.name == "nt" or sys.platform == "darwin")
    nfc = sys.platform == "darwin"
    seen: dict[tuple[str, ...], Path] = {}

    def _add_rel(rel: Path) -> None:
        key = tuple(_norm_part(p, case_insensitive=icase, normalize_nfc=nfc) for p in rel.parts)
        if key not in seen:
            seen[key] = rel

    # Below `base` by identity too, spelled as a walk of `base` lists the names: on a file system that ignores
    # case a project registered as `REPO/Services/Alpha` is the folder `services/alpha` of `Repo` (#230).
    for root in roots:
        relative = relative_on_disk(root, base)
        if relative is not None:
            _add_rel(relative)
    place = _repository_place(base) if roots else None
    if place is not None:
        common, prefix = place
        base_prefix_norm = tuple(_norm_part(p, case_insensitive=icase, normalize_nfc=nfc) for p in prefix)
        for root in roots:
            other = _repository_place(root)
            if (
                other is not None
                and same_path(other[0], common)
                and len(other[1]) > len(prefix)
                and tuple(_norm_part(p, case_insensitive=icase, normalize_nfc=nfc) for p in other[1][:len(prefix)]) == base_prefix_norm
            ):
                _add_rel(Path(*other[1][len(prefix):]))
    return tuple(sorted(relative / directory for relative in seen.values() for directory in RESERVED_DIRECTORIES))


def _repository_place(path: Path) -> tuple[Path, tuple[str, ...]] | None:
    """(common Git directory, parts of the path below its worktree's top), or None outside Git.

    Read from the files where they say it (a `.git` directory), so that no process is started for
    each registered root; a `.git` file (a linked worktree or a submodule) is asked of Git.
    """
    for top in (path, *path.parents):
        marker = top / ".git"
        try:
            if marker.is_dir():
                return canonical_disk_path(marker), path.relative_to(top).parts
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
        return canonical_disk_path(path / lines[0]), Path(lines[1]).parts
    return None


def is_reserved_below(
    relative: str | Path,
    directories: tuple[Path, ...],
    *,
    root: Path | None = None,
    case_insensitive: bool | None = None,
    normalize_nfc: bool | None = None,
) -> bool:
    """Whether a path relative to a root lies in one of ``directories`` (from nested_reserved)."""
    if not directories or ".memory" not in os.fspath(relative).casefold():
        return False
    path = Path(os.path.normpath(relative))
    icase, nfc = _root_flags(root, case_insensitive, normalize_nfc)
    return not path.is_absolute() and any(
        _in_reserved(path, directory, case_insensitive=icase, normalize_nfc=nfc) for directory in directories
    )


def git_pathspec(
    directories: tuple[Path, ...] = (),
    *,
    root: Path | None = None,
    case_insensitive: bool | None = None,
) -> tuple[str, ...]:
    """GIT_PATHSPEC, also leaving out ``directories``; taken literally, with ``icase`` on case-insensitive trees."""
    icase = (
        case_insensitive
        if case_insensitive is not None
        else (ignores_case(root) if root is not None and root.exists() else False)
    )
    if icase:
        return (
            "--",
            ".",
            *(f":(exclude,icase){directory.as_posix()}" for directory in RESERVED_DIRECTORIES),
            *(f":(exclude,literal,icase){directory.as_posix()}" for directory in directories),
        )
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
    path_obj, root_raw = Path(path), Path(root)
    root_sp = system_spelling(os.path.abspath(root_raw))
    path_sp = system_spelling(os.path.abspath(path_obj if path_obj.is_absolute() else root_sp / path_obj))
    icase = ignores_case(root_sp) if root_sp.exists() else (os.name == "nt" or sys.platform == "darwin")
    nfc = sys.platform == "darwin"
    if len(path_sp.parts) <= len(root_sp.parts):
        return False
    head_path = tuple(_norm_part(p, case_insensitive=icase, normalize_nfc=nfc) for p in path_sp.parts[:len(root_sp.parts)])
    head_root = tuple(_norm_part(p, case_insensitive=icase, normalize_nfc=nfc) for p in root_sp.parts)
    if head_path != head_root:
        return False
    return is_reserved_memory(Path(*path_sp.parts[len(root_sp.parts):]))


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
    rows = db_find(store, "memory_bindings", {"project_id": project_id}, columns=("origin_root", "local_root"))
    if not rows:
        return []
    registered = [
        canonical_disk_path(row["path"])
        for row in db_find(store, "project_roots", {"project_id": project_id}, columns=("path",))
        if isinstance(row.get("path"), str) and row["path"]
    ]
    candidates: dict[PurePath, set[Path]] = {}
    for row in rows:
        origin, local = _origin_absolute(row.get("origin_root")), _absolute(row.get("local_root"))
        matched = match_registered_root(local, registered) if (origin is not None and local is not None) else None
        if origin is not None and matched is not None:
            candidates.setdefault(origin, set()).add(Path(matched))
    return sorted(((origin, next(iter(locals_))) for origin, locals_ in candidates.items()
                   if len(locals_) == 1), key=lambda pair: (-len(pair[0].parts), str(pair[0]), str(pair[1])))


def has_control_chars(value: str) -> bool:
    """True when `value` contains any ASCII or Unicode Cc control character (NUL, LF, CR, ESC, DEL, C1)."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def normalize_file_uri_path(raw_uri: str) -> str | None:
    """Decode an RFC 8089 `file://` URI to a local/origin filesystem path string, or None if invalid/remote."""
    if not isinstance(raw_uri, str) or not raw_uri or has_control_chars(raw_uri):
        return None
    parsed = urlparse(raw_uri)
    if parsed.scheme.lower() != "file" or parsed.netloc not in ("", "localhost"):
        return None
    path = url2pathname(parsed.path)
    if not path or has_control_chars(path):
        return None
    if (
        os.name != "nt"
        and len(path) >= 3
        and path[0] == "/"
        and path[1].isascii()
        and path[1].isalpha()
        and path[2] == ":"
        and (len(path) == 3 or path[3] in ("/", "\\"))
    ):
        path = path[1:]
    return path


def foreign_memory_bindings(
    store,
    project_id: str,
    *,
    bindings=None,
    registered_roots=None,
) -> list[tuple[PurePath, Path]]:
    """Return memory bindings whose `origin_root` does not overlap any registered root of this project."""
    all_b = memory_bindings(store, project_id) if bindings is None else list(bindings)
    if not all_b:
        return []
    reg = (
        [canonical_disk_path(r) for r in registered_roots]
        if registered_roots is not None
        else [
            canonical_disk_path(row["path"])
            for row in db_find(store, "project_roots", {"project_id": project_id}, columns=("path",))
            if isinstance(row.get("path"), str) and row["path"]
        ]
    )
    if not reg:
        return all_b
    out: list[tuple[PurePath, Path]] = []
    for origin, local in all_b:
        same_os = (
            isinstance(origin, Path)
            or (isinstance(origin, PurePosixPath) and os.name != "nt")
            or (isinstance(origin, PureWindowsPath) and os.name == "nt")
        )
        if same_os and any(same_path(origin, r) or path_within(origin, r) or path_within(r, origin) for r in reg):
            continue
        out.append((origin, local))
    return out


def record_is_imported(record: Mapping[str, Any], imported_ids: set[str] | frozenset[str]) -> bool:
    """True if any source referenced by `record` (including `quote_ref` or snapshot) belongs to `imported_ids`."""
    if record.get("origin") == "portable_import":
        return True
    if not imported_ids:
        snap_only = record.get("snapshot")
        if isinstance(snap_only, str):
            try:
                snap_only = json.loads(snap_only)
            except (TypeError, ValueError):
                snap_only = None
        return isinstance(snap_only, Mapping) and snap_only.get("origin") == "portable_import"
    for single_key in ("source_id", "profile_source_id"):
        single_val = record.get(single_key)
        if isinstance(single_val, str) and single_val in imported_ids:
            return True
    sids = record.get("source_ids")
    if isinstance(sids, str):
        try:
            sids = json.loads(sids)
        except (TypeError, ValueError):
            sids = ()
    if isinstance(sids, Mapping) and any(isinstance(v, str) and v in imported_ids for v in sids.values()):
        return True
    if isinstance(sids, (list, tuple, set)) and any(isinstance(sid, str) and sid in imported_ids for sid in sids):
        return True
    meta = record.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (TypeError, ValueError):
            meta = {}
    if isinstance(meta, Mapping):
        qref = meta.get("quote_ref")
        if isinstance(qref, Mapping):
            for key in ("source_id", "original_source_id"):
                qsid = qref.get(key)
                if isinstance(qsid, str) and qsid in imported_ids:
                    return True
    snap = record.get("snapshot")
    if isinstance(snap, str):
        try:
            snap = json.loads(snap)
        except (TypeError, ValueError):
            snap = None
    return isinstance(snap, Mapping) and record_is_imported(snap, imported_ids)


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


def source_expected_sha256(source: Mapping[str, Any]) -> str:
    """Expected content SHA-256 of a `sources` row, reading `metadata.portable_ref.content_sha256` on unhydrated stubs."""
    content = source.get("content")
    if not isinstance(content, str) or content == "":
        meta = source.get("metadata")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (TypeError, ValueError):
                meta = None
        if isinstance(meta, Mapping):
            pref = meta.get("portable_ref")
            if isinstance(pref, Mapping):
                orig_sha = pref.get("content_sha256")
                if isinstance(orig_sha, str) and orig_sha:
                    return orig_sha
    sha = source.get("sha256")
    return sha if isinstance(sha, str) else ""


def is_file_backed_source(source: Mapping[str, Any]) -> bool:
    """True when a file-kind source row refers to an on-disk path, file:// URI, or portable file ref."""
    raw_meta = source.get("metadata")
    if isinstance(raw_meta, str):
        try:
            raw_meta = json.loads(raw_meta)
        except (TypeError, ValueError):
            raw_meta = None
    meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    if isinstance(meta.get("path"), str) and meta["path"].strip():
        return True
    if isinstance(meta.get("relative_path"), str) and meta["relative_path"].strip():
        return True
    if isinstance(meta.get("evidence_ref"), Mapping):
        return True
    portable_ref = meta.get("portable_ref")
    if (
        isinstance(portable_ref, Mapping)
        and portable_ref.get("evidence_type") in {"git_ref", "working_tree_ref", "stale_ref"}
    ):
        return True
    if source.get("evidence_type") in {"git_ref", "working_tree_ref", "stale_ref"}:
        return True
    uri = source.get("uri")
    if not isinstance(uri, str) or not uri.strip():
        return False
    if "://" in uri:
        return urlparse(uri).scheme.strip().lower() == "file"
    return True
