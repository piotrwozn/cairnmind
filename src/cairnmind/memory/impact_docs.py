"""Documentation pages that mention a definition changed since a commit (part of ``cairnmind impact``).

Records are linked to code by extraction. A page nobody extracted from has no record, so after
``refresh_token()`` changed, ``docs/login.md`` would never be named. This module reads the
documentation files of the worktree and lists, for every definition whose text changed, the pages
that mention its name, with line numbers. A mention means "worth checking", not that the page is wrong.

Read-only like the rest of ``impact``: it reads Git's file list and the files, nothing else.

Which names are looked up: those of definitions that the parser knows in Python, JavaScript and
TypeScript files (functions, classes and methods; in JavaScript and TypeScript also interfaces, type
aliases, enums and variables holding a function) and whose text changed or that were removed. Not looked up: definitions that were
added or only moved (the text is the same), definitions of a changed file that cannot be compared,
names with characters other than letters, digits, ``_`` and ``$`` (so no ``#private`` member), dunder
names such as ``__init__`` and ``constructor`` (every class has one), and names under 4 characters.

Which mentions count. Documentation is prose, and a definition called ``login`` would match half of
it. A name counts only when it is a whole identifier in the text (``refresh_token_v2`` is not a mention
of ``refresh_token``) and either it is distinctive, or it is written as code. Distinctive means it
contains an underscore or a capital letter after its first character (``refresh_token``,
``SessionStore``). Written as code means one of three things. (1) An odd number of backtick runs
comes before it on the same line; runs are counted, not their lengths, so one backtick or two as in
reStructuredText both work, but a code span that continues over several lines is not recognised and a
stray backtick can flip a line. (2) It is inside a fenced block of a Markdown file; a fence must start at
the beginning of a line after at most three spaces, so a fence indented further, or inside a quote, is
treated as text and a short name in it needs backticks or parentheses. (3) It is directly followed by
``(``. So the word login in a sentence is not listed, while login in backticks or login() is.

The file list comes from Git as bytes (a name that is not UTF-8 or starts with a blank is kept as it is).
Reading is bounded by files and bytes that were opened, whatever they turn out to hold; it stops once
the byte budget has been reached, so the last file can take the total a little over it.

Never read: files under the directories the indexer skips (``EXCLUDED_DIRS``), files it treats as
secret, files whose path passes through a symbolic link or leaves the worktree, and files over 1 MB.
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import unicodedata
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from cairnmind.memory.brief import _line
from cairnmind.pal.path_spelling import ignores_case
from cairnmind.pal.private_files import is_link, open_no_follow
from cairnmind.scip.ignore_rules import IgnoreMatcher, git_ignore_case, is_unicode_insensitive
from cairnmind.scip.ingest import _is_secret, excluded_directory
from cairnmind.scip.ingest_walk import normalize_safe_rel_path

DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt")
FENCED_SUFFIXES = (".md", ".mdx")
MAX_DOC_BYTES = 1024 * 1024
MAX_DOCUMENTS = 50
MAX_LINES = 3
MIN_NAME = 4
# Work bounds: how many files are read, how many bytes in all, and how many names are searched for.
MAX_FILES = 2000
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_NAMES = 500
# Directories that hold Cairnmind's own state or Git's: never read, whatever Git says about them.
RESERVED = {".memory", ".cairnmind", ".devbrain", ".git"}
GENERIC = {"constructor"}
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
_TICKS = re.compile(r"`+")


def _git_bytes(root, *args):
    """Git's raw output, or None when Git failed. Not decoded or stripped: a file name may be any bytes."""
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

    try:
        result = subprocess.run(safe_git_argv(root, *args), capture_output=True, timeout=15, check=False,
                                env=safe_git_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _shown(name):
    """A path for people and JSON: bytes that are not UTF-8 appear as escapes, so no lone surrogate survives."""
    return _line(os.fsencode(name).decode("utf-8", "backslashreplace"), 300)


def _doc_names(root, *, ignore_matcher=None):
    """Documentation paths of the worktree: tracked, or untracked and not ignored. None when Git failed."""
    listed = _git_bytes(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--")
    if listed is None:
        return None
    names = []
    for name in {os.fsdecode(item) for item in listed.split(b"\0") if item}:
        if not name.lower().endswith(DOC_SUFFIXES):
            continue
        parts = PurePosixPath(name).parts
        # The indexer never reads these directories or secret-looking files, so neither does this report.
        if not RESERVED & {part.lower() for part in parts} and not any(map(excluded_directory, parts[:-1])) \
                and not _is_secret(Path(name)):
            names.append(name)
    if names:
        matcher = ignore_matcher if ignore_matcher is not None else IgnoreMatcher(Path(root))
        norm_map = {n: None if "\\" in n else normalize_safe_rel_path(n) for n in names}
        check_norms = [norm for norm in norm_map.values() if norm is not None]
        ignored = matcher.ignored_set(check_norms) if check_norms else set()
        names = [n for n in names if norm_map[n] is not None and norm_map[n] not in ignored]
    return sorted(names, key=lambda name: PurePosixPath(name).parts)


def _doc_text(root, real_root, name):
    """``(text, bytes read)``; None when the file was not opened (missing, linked, outside, too large).

    The text is None when the file was opened but is not usable (too large after all, binary, not UTF-8):
    its bytes still count against the budgets.
    """
    parts = PurePosixPath(name).parts
    if not parts or any(part in ("", ".", "..") or "/" in part or "\\" in part for part in parts):
        return None
    path = root / name
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    try:
        # Any link on the way (the file itself or a directory) makes the resolved path differ from the plain one.
        # A link loop raises RuntimeError on Python 3.12.
        if path.resolve() != real_root.joinpath(*parts) or not path.is_file():
            return None
        if o_dir and o_nofollow:
            dir_fd = -1
            try:
                dir_fd = os.open(real_root, os.O_RDONLY | o_dir | o_cloexec)
                for part in parts[:-1]:
                    next_fd = os.open(part, os.O_RDONLY | o_dir | o_nofollow | o_cloexec, dir_fd=dir_fd)
                    prev_fd = dir_fd
                    dir_fd = next_fd
                    os.close(prev_fd)
                fd = os.open(parts[-1], os.O_RDONLY | o_nofollow | o_cloexec, dir_fd=dir_fd)
            finally:
                if dir_fd >= 0:
                    with suppress(OSError):
                        os.close(dir_fd)
        else:
            fd = open_no_follow(path, os.O_RDONLY, private_on_create=False)
        try:
            with os.fdopen(fd, "rb") as handle:
                st = os.fstat(handle.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_DOC_BYTES:
                    return None
                raw = handle.read(MAX_DOC_BYTES + 1)  # capped: a file that grew since the size check is not read whole
        except OSError:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    if len(raw) > MAX_DOC_BYTES or b"\0" in raw:
        return None, len(raw)
    try:
        return raw.decode("utf-8-sig"), len(raw)
    except UnicodeDecodeError:
        return None, len(raw)


def _names(symbols):
    """Sorted names of definitions whose text changed (modified or removed) that are worth looking for."""
    found = {name for per_file in symbols.values() if per_file for name, how in per_file.items()
             if how in ("modified", "removed")}
    return sorted(name for name in found if len(name) >= MIN_NAME and re.fullmatch(r"[\w$]+", name)
                  and name not in GENERIC and not (name.startswith("__") and name.endswith("__")))


def _distinctive(name):
    return "_" in name or any(char.isupper() for char in name[1:])


def written_as_code(name, text):
    """Whether ``text`` (a record's evidence) names the definition ``name`` the way a page must to count.

    The same rule as for documentation: a distinctive name anywhere, any other only as code. A dotted
    field name such as ``Settings.port`` is compound, so it counts anywhere too: extraction links a
    field only when the quote writes it whole. A record without a quote keeps its link, since there
    is nothing to judge it by.
    """
    if not isinstance(text, str) or not text.strip() or _distinctive(name) or "." in name:
        return True
    return name in _mentions(text, re.compile(r"(?<![\w$])(" + re.escape(name) + r")(?![\w$])"))


def _closes(fence, opened):
    """True when the fence match ``opened`` ends the block that ``fence`` began."""
    return bool(opened) and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence) \
        and not opened.group(2).strip()


def _mentions(text, pattern, fenced=True):
    """``{name: [line numbers]}`` for the names of ``pattern`` that count as mentions in ``text``."""
    found: dict[str, list[int]] = {}
    fence = ""  # the run of fence characters that opened the current block, empty outside a block
    for number, line in enumerate(text.split("\n"), 1):
        line = line.removesuffix("\r")
        opened = _FENCE.match(line) if fenced else None
        if fence and _closes(fence, opened):
            fence = ""
            continue
        # An opening backtick fence has no backtick after its run; otherwise it is inline code on a normal line.
        if not fence and opened and not (opened.group(1)[0] == "`" and "`" in opened.group(2)):
            fence = opened.group(1)
            continue
        matches = list(pattern.finditer(line))
        if not matches:
            continue
        runs = [run.start() for run in _TICKS.finditer(line)]  # one pass per line, however many matches
        before = 0
        for match in matches:
            while before < len(runs) and runs[before] < match.start(1):
                before += 1
            name = match.group(1)
            if (_distinctive(name) or fence or before % 2 == 1 or line[match.end(1):match.end(1) + 1] == "(") \
                    and (not found.get(name) or found[name][-1] != number):
                found.setdefault(name, []).append(number)
    return found


def _doc_is_absent(root: Path, doc: Any) -> bool:
    """True only when every existing ancestor along `doc` is a plain directory and `doc` itself is missing."""
    if not isinstance(doc, str) or not doc or "\x00" in doc or "\\" in doc or doc.startswith("/"):
        return False
    win_doc = PureWindowsPath(doc)
    if win_doc.is_absolute() or bool(win_doc.drive) or bool(win_doc.root):
        return False
    parts = PurePosixPath(doc).parts
    if not parts or any(
        p in ("", ".", "..", "/")
        or bool(PureWindowsPath(p).drive)
        or bool(PureWindowsPath(p).root)
        for p in parts
    ):
        return False
    cur = Path(root)
    for part in parts[:-1]:
        cur = cur / part
        try:
            if is_link(cur):
                return False
            st = os.lstat(cur)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
    try:
        os.lstat(cur / parts[-1])
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def documentation_mentions(root, changed, symbols, *, ignore_matcher=None):
    """Documents that mention a changed definition, bounded; also the counters of what was not looked at."""
    names = _names(symbols)
    result = {"documents": [], "omitted_documents": 0, "omitted_lines": 0, "skipped_documents": 0,
              "not_scanned": 0, "names_not_searched": max(len(names) - MAX_NAMES, 0), "unavailable": False}
    names = names[:MAX_NAMES]
    docs = _doc_names(root, ignore_matcher=ignore_matcher) if names else []
    if docs is None:
        result["unavailable"] = True
        return result
    if not docs:
        return result
    pattern = re.compile(r"(?<![\w$])(" + "|".join(re.escape(name) for name in names) + r")(?![\w$])")
    real_root = root.resolve()
    root_path = Path(root)
    norm_nfc = is_unicode_insensitive(root_path)
    fold_case = ignores_case(root_path) or git_ignore_case(root_path, default=ignores_case(root_path))
    changed_nfc = {unicodedata.normalize("NFC", key) for key in changed} if norm_nfc else set()
    changed_folded = (
        {(unicodedata.normalize("NFC", key) if norm_nfc else key).casefold() for key in changed}
        if fold_case
        else set()
    )
    entries, files, total = [], 0, 0
    for index, doc in enumerate(docs):
        if files >= MAX_FILES or total >= MAX_TOTAL_BYTES:
            result["not_scanned"] = len(docs) - index
            break
        read = _doc_text(root, real_root, doc)
        if read is not None:
            files, total = files + 1, total + read[1]  # what was opened counts, usable or not
        if read is None or read[0] is None:
            # A tracked page that was deleted in the worktree is not a skipped one; anything else is.
            result["skipped_documents"] += not _doc_is_absent(root, doc)
            continue
        found = _mentions(read[0], pattern, doc.lower().endswith(FENCED_SUFFIXES))
        if found:
            doc_norm = unicodedata.normalize("NFC", doc) if norm_nfc else doc
            doc_changed = (
                (doc in changed)
                or (norm_nfc and doc_norm in changed_nfc)
                or (fold_case and doc_norm.casefold() in changed_folded)
            )
            # Paths and names go through the same sanitiser as the text report, so no control character leaves in JSON.
            entries.append({"path": _shown(doc), "changed_in_range": doc_changed,
                            "mentions": [{"name": _line(name, 80), "lines": lines[:MAX_LINES],
                                          "more_lines": max(len(lines) - MAX_LINES, 0)}
                                         for name, lines in sorted(found.items())]})
    result["documents"] = entries[:MAX_DOCUMENTS]
    result["omitted_documents"] = len(entries) - len(result["documents"])
    result["omitted_lines"] = sum(item["more_lines"] for entry in result["documents"] for item in entry["mentions"])
    return result


def documentation_lines(documentation):
    """The report section, as lines; empty when there is nothing to list and nothing to say about the scan."""
    entries = documentation["documents"]
    notes = []
    if documentation["unavailable"]:
        notes.append("The documentation files could not be listed (Git did not answer), so no page was checked.")
    if documentation["omitted_documents"]:
        notes.append(f"{documentation['omitted_documents']} more document(s) mention a changed definition "
                     f"and are not listed (at most {MAX_DOCUMENTS} are shown).")
    if documentation["omitted_lines"]:
        notes.append(f"{documentation['omitted_lines']} more line(s) are not listed "
                     f"(at most {MAX_LINES} per document and name).")
    if documentation["skipped_documents"]:
        notes.append(f"{documentation['skipped_documents']} documentation file(s) were not read "
                     "(a link or not a plain file, over 1 MB, or not UTF-8 text).")
    if documentation["not_scanned"]:
        notes.append(f"{documentation['not_scanned']} documentation file(s) were not scanned: "
                     f"at most {MAX_FILES} files are read, and reading stops once "
                     f"{MAX_TOTAL_BYTES // (1024 * 1024)} MB have been read.")
    if documentation["names_not_searched"]:
        notes.append(f"{documentation['names_not_searched']} changed name(s) were not searched for: "
                     f"at most {MAX_NAMES} names are looked up.")
    if not entries and not notes:
        return []
    lines = [""]
    if entries:
        lines.append("Documentation that mentions a changed definition (a mention is worth checking, "
                     "not proof that the page is wrong):")
    for entry in entries:
        shown = []
        for item in entry["mentions"]:
            numbers = ", ".join(str(number) for number in item["lines"])
            extra = f", and {item['more_lines']} more" if item["more_lines"] else ""
            word = "line" if len(item["lines"]) == 1 else "lines"
            shown.append(f"{item['name']} ({word} {numbers}{extra})")
        same = " [also changed in this range]" if entry["changed_in_range"] else ""
        lines.append(f"  - {entry['path']}{same}: " + "; ".join(shown))
    return lines + [f"  {note}" if entries else note for note in notes]
