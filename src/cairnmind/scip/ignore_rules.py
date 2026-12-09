"""Canonical ignore matching shared by file indexing, snapshot export and memory audit.

Combines Git's own `git check-ignore --stdin -z` (for `.gitignore`, nested ignore files,
negations like `!important.env` and `.git/info/exclude`) with `.cairnmindignore` specs,
while rejecting symlinks that escape the project root and detecting binary files via NUL bytes.
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath

import pathspec
from pathspec.patterns.gitwildmatch import GitWildMatchPattern

from cairnmind.pal.path_spelling import ignores_case, relative_on_disk
from cairnmind.pal.private_files import is_link, is_reparse_point

CAIRNMINDIGNORE = ".cairnmindignore"
GITIGNORE = ".gitignore"
BINARY_PROBE_BYTES = 8192
MAX_IGNORE_FILE_BYTES = 2 * 1024 * 1024
MAX_IGNORE_LINE_CHARS = 8192
_DIR_MARK = "ps_d"

_STRUCT_RE = re.compile(
    r"(\A\^\(\?:\.\+/\)\?|\A\^|\(\?:/\.\+\)\?/"
    r"|\(\?:\(\?P<ps_d>/\)\.\*\)\?\$\Z|\(\?P<ps_d>/\)\.\*\$\Z"
    r"|/\.\*\$\Z|/\.\+\$\Z"
    r"|\(\?:/\$\|\(\?P<ps_d>/\)\.\+\$\)\Z|\(\?:/\$\|\(\?P<ps_d>/\)\.\+\)\?\$\Z"
    r"|\A\^\.\+\(\?P<ps_d>/\)\.\*\$\Z|/\.\+\(\?P<ps_d>/\)\.\*\$\Z|\$\Z)"
)


def _split_unbracketed_slashes(pattern: str) -> list[str]:
    """Split a compiled wildmatch segment expression on ``/`` outside ``[...]`` classes."""
    parts: list[str] = []
    cur: list[str] = []
    in_bracket = False
    escaped = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if escaped:
            cur.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\":
            cur.append(ch)
            escaped = True
            i += 1
            continue
        if not in_bracket and ch == "[":
            in_bracket = True
            cur.append(ch)
            i += 1
            if i < n and pattern[i] == "^":
                cur.append(pattern[i])
                i += 1
            if i < n and pattern[i] == "]":
                cur.append(pattern[i])
                i += 1
            continue
        if in_bracket and ch == "]":
            in_bracket = False
            cur.append(ch)
            i += 1
            continue
        if not in_bracket and ch == "/":
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


def _linearize_segment_regex(seg_re: str) -> str:
    """Eliminate multi-wildcard backtracking inside one segment using Python 3.11+ atomic groups."""
    while "[^/]*[^/]*" in seg_re:
        seg_re = seg_re.replace("[^/]*[^/]*", "[^/]*")
    parts = seg_re.split("[^/]*")
    if len(parts) <= 2:
        return seg_re
    out = [parts[0]]
    for mid in parts[1:-1]:
        out.append(f"(?>[^/]*?{mid})")
    out.append("[^/]*" + parts[-1])
    return "".join(out)


def linearize_gitwildmatch_regex(reg: str) -> str:
    """Rewrite a compiled GitWildMatch regex into an equivalent linear-time atomic form."""
    pieces = _STRUCT_RE.split(reg)
    rebuilt: list[str] = []
    for idx, piece in enumerate(pieces):
        if idx % 2 == 1:
            rebuilt.append(piece)
        else:
            segs = _split_unbracketed_slashes(piece)
            rebuilt.append("/".join(_linearize_segment_regex(seg) for seg in segs))
    reg2 = "".join(rebuilt)
    marker = "(?:/.+)?/"
    if reg2.startswith("^(?:.+/)?"):
        first_marker = reg2.find(marker, len("^(?:.+/)?"))
        if first_marker != -1:
            blk = reg2[len("^(?:.+/)?"):first_marker]
            reg2 = f"^(?>(?:.+?/)??{blk}(?=/))" + reg2[first_marker:]
    out: list[str] = []
    pos = 0
    while True:
        idx = reg2.find(marker, pos)
        if idx == -1:
            out.append(reg2[pos:])
            break
        next_idx = reg2.find(marker, idx + len(marker))
        if next_idx == -1:
            out.append(reg2[pos:])
            break
        out.append(reg2[pos:idx])
        blk = reg2[idx + len(marker):next_idx]
        out.append(f"(?>(?:/.+?)??/{blk}(?=/))")
        pos = next_idx
    return "".join(out)


def compile_safe_gitwildmatch_spec(lines: Iterable[str]) -> pathspec.GitIgnoreSpec:
    """Compile gitwildmatch lines with ReDoS-safe atomic grouping across `*` and `**` runs."""
    spec = pathspec.GitIgnoreSpec.from_lines(lines)
    safe_patterns: list[pathspec.Pattern] = []
    for pat in spec.patterns:
        regex = getattr(pat, "regex", None)
        include = getattr(pat, "include", None)
        if isinstance(pat, GitWildMatchPattern) and regex is not None:
            safe_reg = linearize_gitwildmatch_regex(regex.pattern)
            if safe_reg != regex.pattern:
                pat = GitWildMatchPattern(re.compile(safe_reg, regex.flags), include)
        safe_patterns.append(pat)
    return pathspec.GitIgnoreSpec(safe_patterns)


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
    except (OSError, ValueError, RuntimeError):
        return True
    return not resolved_path.is_relative_to(resolved_root)


def is_git_worktree(root: Path) -> bool:
    """Return True if `root` is inside a Git worktree."""
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

    try:
        result = subprocess.run(
            safe_git_argv(root, "rev-parse", "--is-inside-work-tree"),
            capture_output=True, timeout=15,
            env=safe_git_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.decode("utf-8", "replace").strip() == "true"


def git_ignore_case(root: Path, *, default: bool) -> bool:
    """Return Git's effective `core.ignorecase` setting for `root`, or `default` if Git fails."""
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

    try:
        result = subprocess.run(
            safe_git_argv(root, "config", "--type=bool", "--get", "core.ignorecase"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            env=safe_git_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return default
    if result.returncode == 1:
        return False
    if result.returncode != 0:
        return default
    val = result.stdout.decode("utf-8", "replace").strip().lower()
    if val == "true":
        return True
    if val == "false":
        return False
    return default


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
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

    raw_ignored: set[str] = set()
    env = safe_git_env()
    check_args = ["check-ignore", "--stdin", "-z"]
    if no_index:
        check_args.append("--no-index")
    base_cmd = safe_git_argv(root, *check_args)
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


_POSIX_CLASSES: dict[str, str] = {
    "alnum": "0-9A-Za-z",
    "alpha": "A-Za-z",
    "blank": " \\t",
    "cntrl": "\\x00-\\x1f\\x7f",
    "digit": "0-9",
    "graph": "\\x21-\\x2e\\x30-\\x7e",
    "lower": "a-z",
    "print": "\\x20-\\x2e\\x30-\\x7e",
    "punct": "\\x21-\\x2e\\x3a-\\x40\\x5b-\\x60\\x7b-\\x7e",
    "space": " \\t\\n\\r",
    "upper": "A-Z",
    "xdigit": "0-9A-Fa-f",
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
                if cur == "[" and j + 1 < n and line[j + 1] == ":":
                    end_pos = line.find(":]", j + 2)
                    if end_pos != -1:
                        j = end_pos + 2
                        continue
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


def _re_cls_char(c: str) -> str:
    return f"\\{c}" if c in "\\^-[]" else c


def _prepare_bracket_classes(line: str) -> tuple[str | None, dict[str, str]]:
    """Pre-compile negated, POSIX, slash-containing, escaped, or reversed `[...]` classes into placeholders."""
    if not line or line.startswith("#") or "[" not in line:
        return line, {}
    neg_prefix = "!" if line.startswith("!") else ""
    body = line[1:] if neg_prefix else line
    had_non_trailing_slash = ("/" in body[:-1]) if len(body) > 1 else (body == "/")
    out_parts: list[str] = []
    replacements: dict[str, str] = {}
    i, n = 0, len(body)

    def _read_atom(pos: int) -> tuple[str, int, bool]:
        if body[pos] == "\\" and pos + 1 < n:
            return body[pos + 1], pos + 2, True
        return body[pos], pos + 1, False

    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            out_parts.append(body[i : i + 2])
            i += 2
            continue
        if ch != "[":
            out_parts.append(ch)
            i += 1
            continue
        j = i + 1
        cls_neg = False
        if j < n and body[j] in "!^":
            cls_neg = True
            j += 1
        items: list[tuple[str, ...]] = []
        needs_custom = cls_neg
        first_in_class = True
        closed = False
        while j < n:
            if body[j] == "]" and not first_in_class:
                closed = True
                j += 1
                break
            if body[j] == "[" and j + 1 < n and body[j + 1] == ":":
                end_pos = body.find(":]", j + 2)
                if end_pos != -1:
                    first_in_class = False
                    cls_name = body[j + 2 : end_pos]
                    posix_re = _POSIX_CLASSES.get(cls_name)
                    if posix_re is None:
                        return None, {}
                    needs_custom = True
                    items.append(("raw", posix_re))
                    j = end_pos + 2
                    continue
            first_in_class = False
            lo, next_j, lo_esc = _read_atom(j)
            if lo_esc or lo == "[":
                needs_custom = True
            if next_j + 1 < n and body[next_j] == "-" and body[next_j + 1] != "]":
                hi, after_hi, hi_esc = _read_atom(next_j + 1)
                if hi_esc or hi == "[":
                    needs_custom = True
                j = after_hi
                if ord(lo) > ord(hi):
                    needs_custom = True
                    if lo != "/":
                        items.append(("char", lo))
                elif ord(lo) <= 47 <= ord(hi):
                    needs_custom = True
                    if ord(lo) < 47:
                        items.append(("range", lo, chr(46)))
                    if ord(hi) > 47:
                        items.append(("range", chr(48), hi))
                else:
                    items.append(("range", lo, hi))
                continue
            j = next_j
            if lo == "/":
                needs_custom = True
            else:
                items.append(("char", lo))
        if not closed:
            return line, {}
        if not needs_custom:
            out_parts.append(body[i:j])
        else:
            if not items:
                if not cls_neg:
                    return None, {}
                re_cls = "[^/]"
            else:
                toks: list[str] = []
                for it in items:
                    if it[0] == "raw":
                        toks.append(it[1])
                    elif it[0] == "range":
                        lo_c, hi_c = it[1], it[2]
                        toks.append(_re_cls_char(lo_c) if lo_c == hi_c else f"{_re_cls_char(lo_c)}-{_re_cls_char(hi_c)}")
                    else:
                        toks.append(_re_cls_char(it[1]))
                re_cls = ("[^/" if cls_neg else "[") + "".join(toks) + "]"
            idx = len(replacements)
            ph = f"__CMBKT{idx}__"
            while ph in body or ph in replacements:
                idx += 1
                ph = f"__CMBKT{idx}__"
            replacements[ph] = re_cls
            out_parts.append(ph)
        i = j
    new_body = "".join(out_parts)
    if replacements and had_non_trailing_slash and "/" not in new_body.rstrip("/") and not new_body.startswith("/"):
        new_body = "/" + new_body
    return neg_prefix + new_body, replacements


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
    try:
        if is_link(path) or is_reparse_point(path):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_IGNORE_FILE_BYTES:
                return None
            raw_bytes = bytearray()
            while len(raw_bytes) <= MAX_IGNORE_FILE_BYTES:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                raw_bytes.extend(chunk)
            if len(raw_bytes) > MAX_IGNORE_FILE_BYTES:
                return None
        finally:
            os.close(fd)
        lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if normalize_nfc:
        lines = [unicodedata.normalize("NFC", line) for line in lines]
    patterns: list[GitWildMatchPattern] = []
    for line in lines:
        if len(line) > MAX_IGNORE_LINE_CHARS:
            continue
        if _has_unclosed_bracket(line):
            continue
        rewritten, bracket_replacements = _prepare_bracket_classes(line)
        if rewritten is None:
            continue
        if rewritten.strip() and not rewritten.startswith("#"):
            if rewritten.startswith(" "):
                rewritten = "\\" + rewritten
            elif rewritten.startswith("! "):
                rewritten = "!\\" + rewritten[1:]
        try:
            compiled = GitWildMatchPattern(rewritten)
        except (ValueError, re.error):
            fallback_line = re.sub(r"(?<!\\)((?:\\\\)*)\\/", r"\1/", rewritten)
            if fallback_line == rewritten:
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
            for ph, re_cls in bracket_replacements.items():
                pattern = pattern.replace(ph, re_cls)
            pattern = linearize_gitwildmatch_regex(pattern)
            flags = compiled.regex.flags | (re.IGNORECASE if ignore_case else 0)
            if pattern != raw_pattern or ignore_case or bracket_replacements:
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
    dir_excluded = False
    leaf_include: bool | None = None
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
            if is_ancestor_mark:
                if pattern.include:
                    dir_excluded = True
                    if leaf_include is False:
                        leaf_include = None
                else:
                    dir_excluded = False
            elif pattern.include:
                leaf_include = True
            else:
                leaf_include = False
                dir_excluded = False
    return bool(dir_excluded or leaf_include)


def _normalize_rel_posix(rel_path: str) -> str | None:
    """Normalize a repo-relative POSIX path without stripping leading dots or filename spaces."""
    if not isinstance(rel_path, str):
        return None
    p = rel_path.replace("\\", "/")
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
        try:
            self.root = Path(root).expanduser().resolve()
        except (OSError, ValueError, RuntimeError):
            self.root = Path(root).expanduser()
        self._ignores_case = ignores_case(self.root)
        self._normalize_nfc = is_unicode_insensitive(self.root)
        self._git_repo = is_git_worktree(self.root)
        self._git_ignores_case = (
            git_ignore_case(self.root, default=self._ignores_case) if self._git_repo else self._ignores_case
        )
        self._cairnmind_specs = self._collect_specs(CAIRNMINDIGNORE)
        self._git_specs = {} if self._git_repo else self._collect_specs(GITIGNORE)

    def _disk_rel(self, rel_posix: str) -> str:
        if not (self._ignores_case or self._normalize_nfc):
            return rel_posix
        on_disk = relative_on_disk(self.root / rel_posix, self.root)
        return on_disk.as_posix() if on_disk is not None else rel_posix

    def _collect_specs(self, filename: str) -> dict[Path, pathspec.GitIgnoreSpec]:
        specs: dict[Path, pathspec.GitIgnoreSpec] = {}
        spec_icase = self._git_ignores_case if filename == GITIGNORE else self._ignores_case
        for dirpath, dirs, names in os.walk(self.root, followlinks=False):
            folder = Path(dirpath)
            if folder != self.root:
                try:
                    if is_link(folder) or is_reparse_point(folder):
                        dirs[:] = []
                        continue
                except OSError:
                    dirs[:] = []
                    continue
            entry = find_ignore_entry(folder, names, filename, ignore_case=self._ignores_case)
            if entry is not None:
                spec = load_spec_file(entry, ignore_case=spec_icase, normalize_nfc=self._normalize_nfc)
                if spec is not None:
                    specs[folder] = spec
            kept_dirs: list[str] = []
            for d in sorted(dirs):
                if d.casefold() == ".git":
                    continue
                child = folder / d
                try:
                    if is_link(child) or is_reparse_point(child):
                        continue
                except OSError:
                    continue
                if not self._matches_specs(
                    self.root,
                    specs,
                    child.relative_to(self.root).as_posix(),
                    is_dir=True,
                    ignore_case=spec_icase,
                ):
                    kept_dirs.append(d)
            dirs[:] = kept_dirs
        return specs

    def _matches_specs(self, root: Path, specs: dict[Path, pathspec.GitIgnoreSpec], rel_posix: str,
                       is_dir: bool = False, *, ignore_case: bool | None = None) -> bool:
        return match_specs(
            root, specs, rel_posix,
            is_dir=is_dir,
            ignore_case=self._ignores_case if ignore_case is None else ignore_case,
            normalize_nfc=self._normalize_nfc,
        )

    def _path_or_ancestor_matches(
        self,
        specs: dict[Path, pathspec.GitIgnoreSpec],
        disk_rel: str,
        *,
        explicit_dir: bool = False,
        ignore_case: bool | None = None,
    ) -> bool:
        """Honor directory-pruning semantics when any ancestor directory is ignored before checking the leaf."""
        if not specs:
            return False
        parts = PurePosixPath(disk_rel).parts
        for depth in range(1, len(parts)):
            if self._matches_specs(
                self.root, specs, "/".join(parts[:depth]), is_dir=True, ignore_case=ignore_case
            ):
                return True
        target = self.root / disk_rel
        if explicit_dir:
            leaf_is_dir = True
        else:
            try:
                leaf_is_dir = not is_link(target) and not is_reparse_point(target) and target.is_dir()
            except OSError:
                leaf_is_dir = False
        return self._matches_specs(self.root, specs, disk_rel, is_dir=leaf_is_dir, ignore_case=ignore_case)

    def ignored_set(self, rel_paths: Sequence[str]) -> set[str]:
        """Return the subset of `rel_paths` (POSIX relative to root) ignored by `.cairnmindignore` or `.gitignore`."""
        entries: list[tuple[str, tuple[str, bool]]] = []
        for raw in rel_paths:
            if not isinstance(raw, str):
                continue
            norm = _normalize_rel_posix(raw)
            if norm is not None:
                is_dir_q = raw.replace("\\", "/").endswith("/")
                entries.append((raw, (norm, is_dir_q)))
        unique_keys = list(dict.fromkeys(key for _, key in entries))
        if not unique_keys:
            return set()
        disk_by_norm = {norm: self._disk_rel(norm) for norm in dict.fromkeys(norm for norm, _ in unique_keys)}
        ignored_keys: set[tuple[str, bool]] = set()
        remaining: list[tuple[str, bool]] = []
        for key in unique_keys:
            norm, is_dir_q = key
            # Evaluate the canonical on-disk spelling so a root rule on a non-canonical
            # query cannot short-circuit a nested directory negation (e.g. Sub/!keep.log).
            disk_rel = disk_by_norm[norm]
            if (
                any(part.casefold() == ".git" for part in PurePosixPath(norm).parts)
                or any(part.casefold() == ".git" for part in PurePosixPath(disk_rel).parts)
                or self._path_or_ancestor_matches(
                    self._cairnmind_specs, disk_rel, explicit_dir=is_dir_q, ignore_case=self._ignores_case
                )
            ):
                ignored_keys.add(key)
            else:
                remaining.append(key)
        if remaining:
            fallback = remaining
            if self._git_repo:
                git_query_by_key = {
                    key: (f"{disk_by_norm[key[0]]}/" if key[1] else disk_by_norm[key[0]])
                    for key in remaining
                }
                query_paths = list(dict.fromkeys(git_query_by_key.values()))
                git_hits = git_check_ignore(self.root, query_paths, no_index=True)
                if git_hits is not None:
                    ignored_keys.update(key for key in remaining if git_query_by_key[key] in git_hits)
                    fallback = []
                elif not self._git_specs:
                    self._git_specs = self._collect_specs(GITIGNORE)
            for key in fallback:
                norm, is_dir_q = key
                if self._path_or_ancestor_matches(
                    self._git_specs,
                    disk_rel=disk_by_norm[norm],
                    explicit_dir=is_dir_q,
                    ignore_case=self._git_ignores_case,
                ):
                    ignored_keys.add(key)
        return {raw for raw, key in entries if key in ignored_keys}

    def is_ignored(self, rel_path: str) -> bool:
        return isinstance(rel_path, str) and rel_path in self.ignored_set([rel_path])
