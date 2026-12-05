"""Shared symbol-definition parsing and impact-verdict primitives (acyclic base for impact & impact_verdicts)."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from cairnmind.pal.private_files import is_link, open_no_follow
from cairnmind.scip.parsing import analyze_code
from cairnmind.storage.sql import json_text
from cairnmind.storage.storage_query import db_find, eq

MAX_FILE_BYTES = 2 * 1024 * 1024

VERDICTS = {"still_valid": "still valid", "needs_update": "needs update", "not_related": "not related"}
MAX_NOTE_CHARS = 4000
PREFIX = "review://impact/"
CLI_REFUSED = ("The command line no longer records an impact verdict. Nothing was saved. The person gives it in the "
               "inspector of the workspace (`cairnmind`): Impact, open the entry, then Verdict.")
STALE = "The code or the record changed since this list was shown; read the current list and decide again"


class StaleVerdict(ValueError):
    """The entry the person saw is no longer the entry the list shows."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _span(lines, symbol):
    """The text of ``symbol`` between its byte columns (the parser counts UTF-8 bytes) in its lines."""
    first, last = symbol["line_start"] - 1, symbol["line_end"] - 1
    chunk = [line.encode("utf-8") for line in lines[first:last + 1]]
    if not chunk:
        return ""
    if len(chunk) == 1:
        chunk[0] = chunk[0][symbol["column_start"]:symbol["column_end"]]
    else:
        chunk[0], chunk[-1] = chunk[0][symbol["column_start"]:], chunk[-1][:symbol["column_end"]]
    return b"\n".join(chunk).decode("utf-8", "replace")


def _definitions(name, text):
    """``{symbol name: sorted definition texts}``, or None when the file cannot be compared by symbol."""
    if text is None:
        return None
    analysis = analyze_code(Path(name), text)
    if analysis["language"] == "text" or any(str(error).startswith("Parser unavailable") for error in analysis["errors"]):
        return None
    lines = [line.removesuffix("\r") for line in text.split("\n")]
    found = {}
    for symbol in analysis["symbols"]:
        start = symbol["line_start"] - 1
        if symbol.get("kind") == "parameter" and "column_start" in symbol:
            found.setdefault(symbol["name"], []).append(_span(lines, symbol))
            continue
        floor = max([other["line_end"] for other in analysis["symbols"] if other["line_end"] < symbol["line_start"]]
                    + [other["line_start"] for other in analysis["symbols"]
                       if other["line_start"] < symbol["line_start"] and other["line_end"] >= symbol["line_end"]] + [0])
        indent = len(lines[start]) - len(lines[start].lstrip())
        top = scan = start
        while scan > floor:
            line = lines[scan - 1]
            body = line.strip()
            depth = len(line) - len(line.lstrip())
            if depth == indent and body.startswith("@"):
                scan -= 1
                top = scan
            elif body and (depth > indent or (depth == indent and body[0] in ")]}"
                                              and body.rstrip(",").endswith((")", "]", "}")))):
                scan -= 1
            else:
                break
        found.setdefault(symbol["name"], []).append("\n".join(lines[top:symbol["line_end"]]))
    return {key: sorted(value) for key, value in found.items()}


def _safe_rel_parts(name: Any) -> tuple[str, ...] | None:
    if (
        not isinstance(name, str)
        or not name
        or "\x00" in name
        or "\\" in name
        or Path(name).is_absolute()
        or PurePosixPath(name).is_absolute()
        or PureWindowsPath(name).drive
        or PureWindowsPath(name).root
    ):
        return None
    parts = PurePosixPath(name).parts
    if not parts or any(part in ("", ".", "..") or part.startswith("/") for part in parts):
        return None
    return parts


def _has_parent_link_or_escapes(root: Path, parts: tuple[str, ...]) -> bool:
    try:
        if is_link(root):
            return True
        cur = root
        for part in parts[:-1]:
            cur = cur / part
            if is_link(cur):
                return True
        return not root.joinpath(*parts).parent.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError):
        return True


def _open_no_follow_under_root(root: Path, parts: tuple[str, ...]) -> int:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    if o_dir and o_nofollow:
        dir_fd = os.open(root, os.O_RDONLY | o_dir | o_cloexec)
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, os.O_RDONLY | o_dir | o_nofollow | o_cloexec, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            return os.open(parts[-1], os.O_RDONLY | o_nofollow | o_cloexec, dir_fd=dir_fd)
        finally:
            with suppress(OSError):
                os.close(dir_fd)
    if _has_parent_link_or_escapes(root, parts):
        raise PermissionError(f"{'/'.join(parts)} traverses a link or escapes {root}")
    return open_no_follow(root.joinpath(*parts), os.O_RDONLY, private_on_create=False)


def _new_text(root, name):
    root = Path(root)
    parts = _safe_rel_parts(name)
    if parts is None:
        return None
    try:
        if _has_parent_link_or_escapes(root, parts):
            return None
        fd = _open_no_follow_under_root(root, parts)
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
                return None
            raw = handle.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES or b"\0" in raw:
            return None
        return raw.decode("utf-8")
    except (OSError, ValueError, RuntimeError, UnicodeDecodeError):
        return None


def is_verdict_source(row):
    """Whether a source row is an impact verdict: the one test for reading verdicts and for keeping them out
    of chunks. Reviews and conflict notes share the address scheme and origin but are not verdicts."""
    metadata = row.get("metadata")
    if isinstance(metadata, (str, bytes)):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return False
    return (str(row.get("uri", "")).startswith(PREFIX) and row.get("kind") == "manual"
            and isinstance(metadata, dict) and metadata.get("origin") == "local_user_review"
            and metadata.get("impact_verdict") is True)


def _on_disk(root, name):
    """``(marker, text or None)`` for what is at ``name`` now, read without following a link or leaving root."""
    root = Path(root)
    parts = _safe_rel_parts(name)
    if parts is None:
        return "outside", None
    path = root.joinpath(*parts)
    try:
        if _has_parent_link_or_escapes(root, parts):
            return "outside", None
        if is_link(path):
            return "link:" + _sha(os.readlink(path)), None
        if not os.path.lexists(path):
            return "removed", None
        fd = _open_no_follow_under_root(root, parts)
    except (FileNotFoundError, NotADirectoryError):
        return "removed", None
    except IsADirectoryError:
        return "not-a-file", None
    except (OSError, ValueError, RuntimeError):
        return "unreadable", None
    digest = hashlib.sha256()
    buf = bytearray()
    total = 0
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return "not-a-file", None
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
                if total <= MAX_FILE_BYTES:
                    buf.extend(block)
                total += len(block)
    except (OSError, ValueError, RuntimeError):
        return "unreadable", None
    text = None
    if total <= MAX_FILE_BYTES and b"\0" not in buf:
        try:
            text = buf.decode("utf-8")
        except UnicodeDecodeError:
            text = None
    return "bytes:" + digest.hexdigest(), text


def fingerprints(root, changed, records, rows):
    """``{record id: fingerprint}`` from the worktree as it is now; reads files, writes nothing."""
    seen, definitions = {}, {}

    def current(link):
        name = changed.get(link["path"], {}).get("renamed_to", link["path"])
        if name not in seen:
            seen[name] = _on_disk(root, name)
        marker, body = seen[name]
        if "symbol" not in link or body is None:
            return marker
        if name not in definitions:
            definitions[name] = _definitions(name, body)
        found = definitions[name]
        if found is None:
            return "file:" + marker
        return _sha(json_text(found[link["symbol"]])) if link["symbol"] in found else "removed"

    result = {}
    for row in rows:
        parts = [_sha(str(records[row["id"]].get("content", "")))]
        parts += sorted([link["via"], link["path"], link.get("symbol") or "", current(link)]
                        for link in row["links"])
        result[row["id"]] = _sha(json_text(parts))
    return result


def _uri(record_id, fingerprint):
    return f"{PREFIX}{record_id}/{fingerprint[:32]}"


def current_verdicts(store, project_id):
    """``{uri: (source, verdict document)}`` for the project's current verdicts, in one query."""
    found = {}
    for row in db_find(
        store,
        "sources",
        [
            eq("project_id", project_id),
            eq("is_current", True),
            eq("kind", "manual"),
            eq("metadata.impact_verdict", True),
        ],
        columns=("id", "uri", "kind", "content", "metadata", "created_at"),
    ):
        if not is_verdict_source(row):
            continue
        try:
            document = json.loads(row["content"])
        except (TypeError, ValueError):
            continue
        if isinstance(document, dict) and document.get("verdict") in VERDICTS:
            found[row["uri"]] = (row, document)
    return found


def annotate(store, project_id, root, changed, records, rows):
    """Add ``fingerprint`` and ``verdict`` (None, or the verdict with its time and note) to each row."""
    prints = fingerprints(root, changed, records, rows)
    saved = current_verdicts(store, project_id) if rows else {}
    for row in rows:
        row["fingerprint"] = prints[row["id"]]
        source, document = saved.get(_uri(row["id"], row["fingerprint"]), (None, None))
        if (source is not None and document is not None and document.get("record_id") == row["id"]
                and document.get("fingerprint") == row["fingerprint"]):
            row["verdict"] = {
                "verdict": document["verdict"], "at": document.get("at"), "note": document.get("note") or "",
                "source_id": source["id"]}
        else:
            row["verdict"] = None


def verdict_line(row, line):
    """The short line under a reviewed entry, or None."""
    verdict = row.get("verdict")
    if not verdict:
        return None
    note = f": {line(verdict['note'], 120)}" if verdict.get("note") else ""
    return f"  checked: {VERDICTS[verdict['verdict']]} ({line(str(verdict.get('at') or '')[:10], 10)}){note}"
