"""Path names on a file system that ignores letter case (#230).

A Windows drive seen from WSL (under /mnt/c) and macOS by default ignore letter case: `.GIT/hooks` is the
folder `.git/hooks`. A Windows drive also answers to the short 8.3 alias of a long name: `GIT~1` is `.git`.
So a guard that compares names as text compares them case-folded, and where text cannot decide (a short
alias, a worktree spelled another way) the answer comes from identity: device and inode.

On a file system that respects case every check here answers as an exact comparison did: names that differ
only in case are different files there, and their identities differ.
"""
from __future__ import annotations

import os
import sys
import unicodedata
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from cairnmind.pal.private_files import is_link


def identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def entry_identity(name: str, directory: int | Path) -> tuple[int, int] | None:
    """The identity of `name` in the open directory `directory`, without following a link; None when absent."""
    try:
        if isinstance(directory, int):
            return identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
        return identity(os.stat(Path(directory) / name, follow_symlinks=False))
    except OSError:
        return None


def is_alias(name: str, directory: int | Path) -> bool:
    """Whether `name` reaches an entry of the open directory `directory` that is listed under another name,
    letter case aside: the short 8.3 alias of a Windows drive. Such an alias always holds a '~', so only those
    names are looked up; a name that is listed (as `foo~1` on Linux) is not an alias."""
    if "~" not in name or entry_identity(name, directory) is None:
        return False
    folded = name.casefold()
    with os.scandir(directory) as entries:
        return not any(entry.name.casefold() == folded for entry in entries)


def has_alias(path: Path, root: Path) -> bool:
    """Whether a part of `path` below `root` is a short alias (see is_alias); False when it cannot be read."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    folder = root
    for part in parts:
        if "~" in part:
            if sys.platform != "win32" and hasattr(os, "O_DIRECTORY") and os.stat in os.supports_dir_fd:
                try:
                    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                except OSError:
                    return False
                try:
                    if is_alias(part, fd):
                        return True
                except OSError:
                    return False
                finally:
                    os.close(fd)
            else:
                try:
                    if is_alias(part, folder):
                        return True
                except OSError:
                    return False
        folder = folder / part
    return False


def same_or_below(path: Path, directory: tuple[int, int] | None) -> bool:
    """Whether `path` or one of its parents is the directory of identity `directory`, however it is spelled."""
    if directory is None:
        return False
    for candidate in (path, *path.parents):
        try:
            if identity(os.stat(candidate)) == directory:
                return True
        except OSError:
            continue
    return False


def lies_in(path: Path | str, directory: Path | str) -> bool:
    """`path.is_relative_to(directory)` that also sees the two spelled differently (both resolved)."""
    path, directory = Path(path), Path(directory)
    return path.is_relative_to(directory) or same_or_below(path, path_identity(directory))


def path_identity(path: Path | str) -> tuple[int, int] | None:
    try:
        return identity(os.stat(path))
    except OSError:
        return None


def ignores_case(directory: Path) -> bool:
    """Whether the file system of `directory` ignores letter case: probes parent/self on the same
    filesystem in two stat calls first, falling back to directory entries across mountpoint boundaries."""
    for candidate in (directory, *directory.parents):
        name = candidate.name
        own = path_identity(candidate)
        parent_id = path_identity(candidate.parent) if name else None
        same_fs = own is not None and parent_id is not None and own[0] == parent_id[0]
        if same_fs and name.swapcase() != name:
            return own == path_identity(candidate.parent / name.swapcase())
        if not same_fs and _safe_is_dir(candidate):
            try:
                with os.scandir(candidate) as entries:
                    for entry in entries:
                        ename = entry.name
                        if ename.swapcase() == ename:
                            continue
                        eown = entry_identity(ename, candidate)
                        if eown is not None:
                            return eown == entry_identity(ename.swapcase(), candidate)
            except OSError:
                pass
        if own is not None and name.swapcase() != name:
            return own == path_identity(candidate.parent / name.swapcase())
    return False


def relative_on_disk(path: Path | str, base: Path | str) -> Path | None:
    """`path` relative to `base`, both resolved, each name spelled as the directory lists it; None when `path`
    does not lie strictly below `base`. On a file system that ignores case `REPO/Services/Alpha` below `Repo`
    is `services/alpha`, the names a walk of `Repo` sees. A name that cannot be read is kept as given."""
    path, base = Path(path), Path(base)
    if path.is_relative_to(base):
        parts = path.relative_to(base).parts
    else:
        wanted = path_identity(base)
        top = None if wanted is None else next(
            (parent for parent in path.parents if path_identity(parent) == wanted), None)
        if top is None:
            return None
        parts = path.relative_to(top).parts
    if not parts:
        return None
    spelled, folder = [], base
    for part in parts:
        name = _listed_name(folder, part)
        spelled.append(name)
        folder = folder / name
    return Path(*spelled)


def _listed_name(folder: Path, part: str) -> str:
    """The name under which `folder` lists its entry `part` (the same entry, by identity); `part` itself when
    it is listed or cannot be read."""
    try:
        wanted = identity(os.stat(folder / part, follow_symlinks=False))
        with os.scandir(folder) as entries:
            names = [entry.name for entry in entries]
        if part in names:
            return part
        return next((name for name in names
                     if identity(os.stat(folder / name, follow_symlinks=False)) == wanted), part)
    except OSError:
        return part


def _existing_ancestor(path: Path) -> Path:
    current = path
    while not _safe_exists(current) and current != current.parent:
        current = current.parent
    return current


def _walk_listed_names(path: Path) -> Path:
    parts = path.parts
    if len(parts) <= 1:
        return path
    folder = Path(parts[0])
    for part in parts[1:]:
        folder = folder / _listed_name(folder, part)
    return folder


def _normalize_parts(parts: tuple[str, ...], *, ignore_case: bool, normalize_nfc: bool) -> tuple[str, ...]:
    if normalize_nfc:
        parts = tuple(unicodedata.normalize("NFC", part) for part in parts)
    if ignore_case:
        parts = tuple(part.casefold() for part in parts)
    return parts


def _darwin_getpath(existing: Path) -> Path | None:
    """Ask macOS XNU's vnode cache for `existing`'s canonical disk path without scanning ancestor dirs."""
    if sys.platform != "darwin":
        return None
    try:
        import fcntl
    except ImportError:
        return None
    f_getpath = getattr(fcntl, "F_GETPATH", None)
    fcntl_fn = getattr(fcntl, "fcntl", None)
    if f_getpath is None or fcntl_fn is None:
        return None
    flags = getattr(os, "O_EVTONLY", os.O_RDONLY)
    pathconf_fn = getattr(os, "pathconf", None)
    try:
        buf_size = max(1024, int(pathconf_fn("/", "PC_PATH_MAX"))) if pathconf_fn is not None else 4096
    except (OSError, ValueError, TypeError):
        buf_size = 4096
    try:
        fd = os.open(existing, flags)
        try:
            raw = fcntl_fn(fd, f_getpath, bytes(buf_size)).split(b"\x00", 1)[0]
            return Path(raw.decode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _has_nul(path: str | os.PathLike[str]) -> bool:
    return "\x00" in os.fspath(path)


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_link(path: Path) -> bool:
    try:
        return is_link(path)
    except OSError:
        return True


def canonical_disk_path(path: str | os.PathLike[str]) -> Path:
    """Canonicalize an expanded path's on-disk spelling (case and macOS NFC) while preserving missing tails."""
    if _has_nul(path):
        return Path(path)
    try:
        resolved = Path(path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return Path(path)
    if sys.platform == "win32":
        text = str(resolved)
        if len(text) >= 2 and text[1] == ":":
            return Path(text[0].upper() + text[1:])
        return resolved
    existing = resolved
    tail: list[str] = []
    while not _safe_exists(existing) and existing != existing.parent:
        tail.append(existing.name)
        existing = existing.parent
    canon = existing
    if _safe_exists(existing):
        darwin_canon = _darwin_getpath(existing) if sys.platform == "darwin" else None
        if darwin_canon is not None:
            canon = darwin_canon
        elif ignores_case(existing):
            canon = _walk_listed_names(existing)
    if sys.platform == "darwin":
        if canon.parts:
            canon = Path(*(unicodedata.normalize("NFC", part) for part in canon.parts))
        tail = [unicodedata.normalize("NFC", part) for part in tail]
    for part in reversed(tail):
        canon = canon / part
    return canon


def same_path(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    """True when `left` and `right` refer to the same filesystem path across case/Unicode differences."""
    if not left or not right or _has_nul(left) or _has_nul(right):
        return False
    pl, pr = canonical_disk_path(left), canonical_disk_path(right)
    if pl == pr:
        return True
    il, ir = path_identity(pl), path_identity(pr)
    if il is not None and ir is not None:
        return il == ir
    icase = ignores_case(_existing_ancestor(pl)) or ignores_case(_existing_ancestor(pr))
    norm_nfc = sys.platform == "darwin"
    if not (icase or norm_nfc):
        return False
    return _normalize_parts(pl.parts, ignore_case=icase, normalize_nfc=norm_nfc) == _normalize_parts(
        pr.parts, ignore_case=icase, normalize_nfc=norm_nfc
    )


def path_within(path: str | os.PathLike[str], directory: str | os.PathLike[str]) -> bool:
    """True when `path` equals `directory` or lies inside it across case/Unicode differences."""
    if not path or not directory or _has_nul(path) or _has_nul(directory):
        return False
    pp, pd = canonical_disk_path(path), canonical_disk_path(directory)
    if pp.is_relative_to(pd) or lies_in(pp, pd):
        return True
    icase = ignores_case(_existing_ancestor(pp)) or ignores_case(_existing_ancestor(pd))
    norm_nfc = sys.platform == "darwin"
    if not (icase or norm_nfc):
        return False
    np = _normalize_parts(pp.parts, ignore_case=icase, normalize_nfc=norm_nfc)
    nd = _normalize_parts(pd.parts, ignore_case=icase, normalize_nfc=norm_nfc)
    return bool(nd) and len(np) >= len(nd) and np[: len(nd)] == nd


def match_registered_root(candidate: str | os.PathLike[str], root_paths: Iterable[str | os.PathLike[str]]) -> str | None:
    """Return the first registered root path string matching `candidate` canonically, else None."""
    if not candidate:
        return None
    for root in root_paths:
        if same_path(candidate, root):
            return str(root)
    return None


def relative_path_within(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> str | None:
    """POSIX relative path of `path` inside `root` across case/Unicode differences, even if missing on disk."""
    if not path or not root or _has_nul(path) or _has_nul(root):
        return None
    pp, pd = canonical_disk_path(path), canonical_disk_path(root)
    try:
        return pp.relative_to(pd).as_posix()
    except ValueError:
        pass
    if not path_within(pp, pd):
        return None
    tail = pp.parts[len(pd.parts) :]
    return PurePosixPath(*tail).as_posix() if tail else "."


def resolve_under_roots(
    path: str | os.PathLike[str],
    roots: Iterable[str | os.PathLike[str]],
) -> tuple[Path, str] | None:
    """Resolve `path` lexically against registered `roots` without following symlinks inside a root.

    Returns ``(deepest_matching_canonical_root, posix_relative_path)`` with on-disk spelling for
    each existing segment below the owning root, or ``None`` if `path` lies outside every root.
    """
    if not path or _has_nul(path):
        return None
    canon_roots = sorted(
        {canonical_disk_path(root) for root in roots if root and not _has_nul(root)},
        key=lambda p: len(p.parts),
    )
    if not canon_roots:
        return None
    try:
        raw = Path(os.path.abspath(os.path.expanduser(path)))
    except (OSError, ValueError):
        return None

    matches: list[tuple[Path, tuple[str, ...]]] = []
    first = next((c_root for c_root in canon_roots if raw.is_relative_to(c_root)), None)
    if first is not None:
        tail = raw.relative_to(first).parts
        matches.append((first, tail))
        deeper = [c_root for c_root in canon_roots if len(c_root.parts) > len(first.parts)]
        if deeper and tail:
            cur = first
            for idx, part in enumerate(tail):
                cur = cur / part
                if _safe_is_link(cur):
                    break
                for c_root in deeper:
                    if cur == c_root or same_path(cur, c_root):
                        matches.append((c_root, tail[idx + 1 :]))
    else:
        for idx in range(1, len(raw.parts) + 1):
            prefix = Path(*raw.parts[:idx])
            if matches and _safe_is_link(prefix):
                break
            for c_root in canon_roots:
                if same_path(prefix, c_root):
                    matches.append((c_root, raw.parts[idx:]))

    if not matches:
        return None
    winner_root, tail_parts = max(matches, key=lambda item: len(item[0].parts))
    if not tail_parts:
        return winner_root, "."
    spelled_parts: list[str] = []
    spell_disk = sys.platform == "darwin" or ignores_case(_existing_ancestor(winner_root))
    folder = winner_root
    for part in tail_parts:
        name = _listed_name(folder, part) if spell_disk else part
        if sys.platform == "darwin":
            name = unicodedata.normalize("NFC", name)
        spelled_parts.append(name)
        folder = folder / name
    return winner_root, PurePosixPath(*spelled_parts).as_posix()
