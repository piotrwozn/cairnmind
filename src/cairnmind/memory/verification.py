"""CLI-only checks and evidence tied to the actual Git working tree.

Nothing in this module grants an agent execution permissions.  The runner is called
only by the local CLI; the knowledge/MCP surfaces expose the read functions alone.
Fingerprints compare stable observations before and after a check, not an immutable
execution snapshot: an edit followed by a revert between observations is not detected.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import queue
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID, uuid4

from cairnmind.memory.check_profile_messages import unknown_profile_message
from cairnmind.memory.git_worktree import (
    _file_hash as _file_hash,
)
from cairnmind.memory.git_worktree import (
    _git as _git,
)
from cairnmind.memory.git_worktree import (
    _root as _root,
)
from cairnmind.memory.git_worktree import (
    require_git_tree as _require_git_tree_impl,
)
from cairnmind.memory.memory_paths import (
    git_pathspec,
    is_reserved_below,
    is_reserved_memory,
    nested_reserved,
    strip_relative_prefix,
)
from cairnmind.memory.secret_mask import indexed_note_metadata
from cairnmind.memory.verification_diagnostics import build_check_diagnostics, diff_manifests
from cairnmind.pal import kill_log
from cairnmind.pal.path_spelling import ignores_case, lies_in, relative_path_within
from cairnmind.pal.private_files import atomic_replace, fsync_directory, is_link, make_private, open_no_follow
from cairnmind.pal.process_control import ProcessJob, job_popen_kwargs, terminate_group
from cairnmind.pal.process_identity import start as process_start
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.storage.sql import clean_row, json_text, utc_now
from cairnmind.storage.storage_query import (
    asc,
    db_find,
    db_find_one,
    db_insert_document,
    desc,
    eq,
    is_in,
    is_null,
    ne,
)

logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 10 * 1024 * 1024
PARALLEL_HASH_THRESHOLD = 64
# Check profiles are declared in the first file. The second is where versions up to 0.9.0 looked.
_PROFILE_PATHS = (Path(".cairnmind/checks.toml"), Path(".devbrain/checks.toml"))


class _RunReferencesGone(ValueError):
    """Concurrent deletion won over recording check evidence."""


def _hash(value) -> str:
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def _names_git(path) -> bool:
    """Whether a part of the path is `.git` in any letter case: on a file system that ignores case `.GIT` is
    `.git` (#230)."""
    return ".git" in {part.casefold() for part in Path(path).parts}


def _input_patterns(extra_inputs):
    if extra_inputs is None:
        return []
    if not isinstance(extra_inputs, list) or not all(isinstance(x, str) and x for x in extra_inputs):
        raise ValueError("extra_inputs must be a list of relative paths/globs")
    for pattern in extra_inputs:
        path = Path(pattern)
        if path.is_absolute() or ".." in path.parts or _names_git(path) or "\\" in pattern or "\0" in pattern:
            raise ValueError("extra_inputs must stay inside the registered worktree")
        if is_reserved_memory(path):
            raise ValueError("extra_inputs cannot name reserved portable memory artifacts")
    return sorted(set(extra_inputs))


def _inside(root):
    """Whether a directory resolves to a place inside the worktree, remembered for one manifest.

    A regular file is inside exactly when its parent directory is, so resolving each
    directory once replaces resolving every file. Nothing is remembered between manifests:
    a directory can become a symbolic link at any time.
    """
    known = {}

    def check(directory):
        key = os.fspath(directory)
        if key not in known:
            known[key] = directory.resolve().is_relative_to(root)
        return known[key]
    return check


def _entry(root, relative, index_mode, unknowns, inside=None):
    path = root / relative
    entry = {"path": relative, "index_mode": index_mode}
    try:
        mode = path.lstat().st_mode
        entry["mode"] = stat.S_IMODE(mode)
        if stat.S_ISLNK(mode):
            entry.update(kind="symlink", target=os.readlink(path))
            target = path.resolve()
            if not target.is_relative_to(root):
                unknowns.append(f"external symlink input: {relative}")
            elif target.is_file():
                entry["target_sha256"] = _file_hash(target)
                entry["target_mode"] = stat.S_IMODE(target.stat().st_mode)
            else:
                unknowns.append(f"unsupported or missing symlink target: {relative}")
        elif stat.S_ISREG(mode):
            # A parent directory can itself be a symlink outside the worktree.
            if not (inside(path.parent) if inside else path.resolve().is_relative_to(root)):
                unknowns.append(f"external input: {relative}")
            else:
                entry.update(kind="file", sha256=_file_hash(path))
        else:
            entry["kind"] = "unsupported"
            unknowns.append(f"unsupported input: {relative}")
    except FileNotFoundError:
        entry["kind"] = "missing"
    except (OSError, ValueError, RuntimeError) as exc:
        entry["kind"] = "unreadable"
        unknowns.append(f"unstable or unreadable input: {relative} ({type(exc).__name__})")
    return entry


def _collect_manifest_sources(
    root, patterns, nested=()
) -> tuple[dict[str, str], set[str], dict[str, list[str]], list[str]]:
    # ``nested``: the reserved directories of projects registered below this root (#174).
    unknowns: list[str] = []
    tracked_modes: dict[str, str] = {}
    extra_sets: dict[str, set[str]] = {}
    pathspec = git_pathspec(nested, root=root)

    def reserved(relative):
        return is_reserved_memory(relative) or is_reserved_below(relative, nested, root=root)

    for item in _git(root, "ls-files", "--stage", "-z", *pathspec).split(b"\0"):
        if not item:
            continue
        header, raw_path = item.split(b"\t", 1)
        mode, _, stage = header.decode("ascii").split()
        relative = os.fsdecode(raw_path)
        if reserved(relative):
            continue
        tracked_modes[relative] = mode
        if mode == "160000":
            unknowns.append(f"submodule input requires unsupported recursive capture: {relative}")
        if stage != "0":
            unknowns.append(f"unmerged Git input: {relative}")
    untracked_paths = {
        os.fsdecode(p)
        for p in _git(root, "ls-files", "--others", "--exclude-standard", "-z", *pathspec).split(b"\0")
        if p and not reserved(os.fsdecode(p))
    }
    for pattern in patterns:
        # Path's recursive glob does not descend symlink directories.  glob's
        # recursive=True does, including cycles and external trees.
        matches = [p.relative_to(root).as_posix() for p in root.glob(pattern)]
        if not matches:
            unknowns.append(f"extra input has no matches: {pattern}")
        for match in matches:
            if _names_git(match) or reserved(match):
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
                    if (not _names_git(rel_child)
                            and not reserved(rel_child)
                            and (child.is_file() or is_link(child))):
                        extra_sets.setdefault(rel_child.as_posix(), set()).add(pattern)
            else:
                extra_sets.setdefault(Path(match).as_posix(), set()).add(pattern)
    extra_matches = {rel: sorted(matched) for rel, matched in sorted(extra_sets.items())}
    return tracked_modes, untracked_paths, extra_matches, unknowns


def _hash_manifest(root, modes, paths, unknowns):
    inside = _inside(root)
    ordered = sorted(paths)
    if len(ordered) >= PARALLEL_HASH_THRESHOLD:
        for relative in ordered:
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                inside((root / relative).parent)

        def hash_one(relative):
            local_unknowns = []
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
    return entries, sorted(set(unknowns))


def _manifest(root, patterns, nested=()):
    modes, untracked, extra_matches, unknowns = _collect_manifest_sources(root, patterns, nested)
    return _hash_manifest(root, modes, set(modes) | untracked | set(extra_matches), unknowns)


_DEFAULT_MANIFEST = _manifest


def _porcelain_dirty(root, pathspec, nested=()) -> bool:
    """True when Git reports any modified, staged, renamed, unmerged, or untracked non-reserved path."""
    root_path = Path(root)
    prefix = ""
    try:
        top = Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel")).strip())
        rel_root = relative_path_within(root_path, top)
        if rel_root and rel_root != ".":
            prefix = rel_root.rstrip("/") + "/"
    except (OSError, ValueError):
        prefix = ""
    icase = ignores_case(root_path) if root_path.exists() else (os.name == "nt" or sys.platform == "darwin")
    nfc = sys.platform == "darwin"

    def _is_reserved_porcelain(raw_rel: str) -> bool:
        rel = strip_relative_prefix(raw_rel, prefix, case_insensitive=icase, normalize_nfc=nfc) if prefix else raw_rel
        if rel is None:
            return False
        rel = rel.rstrip("/")
        return bool(rel) and (is_reserved_memory(rel) or is_reserved_below(rel, nested, root=root_path))

    tokens = _git(root, "status", "--porcelain=v2", "-z", "--untracked-files=all", *pathspec).split(b"\0")
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry:
            continue
        if entry.startswith(b"# "):
            continue
        text = os.fsdecode(entry)
        kind = text[:1]
        candidates: list[str] = []
        if kind == "1":
            parts = text.split(" ", 8)
            if len(parts) == 9:
                candidates.append(parts[8])
        elif kind == "2":
            parts = text.split(" ", 9)
            if len(parts) == 10:
                candidates.append(parts[9])
            if index < len(tokens):
                orig = os.fsdecode(tokens[index])
                index += 1
                if orig:
                    candidates.append(orig)
        elif kind == "u":
            parts = text.split(" ", 10)
            if len(parts) == 11:
                candidates.append(parts[10])
        elif kind in ("?", "!") and len(text) > 2:
            candidates.append(text[2:])
        if not candidates or any(not _is_reserved_porcelain(cand) for cand in candidates):
            return True
    return False


def _with_git_clean(store, root, state: dict) -> dict:
    """Attach check-run `git_clean` flag without altering `capture_code_state`'s frozen contract shape."""
    if state.get("status") != "fresh":
        return state
    try:
        nested = nested_reserved(store, root)
        return {**state, "git_clean": not _porcelain_dirty(root, git_pathspec(nested, root=root), nested=nested)}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return state


def require_git_tree(root):
    return _require_git_tree_impl(root, git_fn=_git)


class _CapturedCodeState(NamedTuple):
    state: dict[str, Any]
    entries: list[dict[str, Any]] | None
    capture_change: dict[str, Any] | None
    sources: tuple[dict[str, str], set[str], dict[str, list[str]]] | None


def _capture_code_state_with_manifest(store, project_id, worktree=None, extra_inputs=None) -> _CapturedCodeState:
    root = _root(store, project_id, worktree)
    patterns = _input_patterns(extra_inputs)
    result: dict[str, Any] = {
        "status": "unknown", "worktree": str(root), "head": None, "branch": None,
        "fingerprint": None, "manifest_hash": None, "unknowns": [],
    }
    try:
        below = require_git_tree(root)
        nested = nested_reserved(store, root)
        from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

        head = _git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
        branch = subprocess.run(safe_git_argv(root, "symbolic-ref", "--quiet", "--short", "HEAD"),
                                capture_output=True, timeout=20, env=safe_git_env()).stdout.decode(
                                    errors="replace").strip() or None
        first, first_unknowns = _manifest(root, patterns, nested)
        if _manifest is _DEFAULT_MANIFEST:
            modes, untracked, extra_matches, raw_later = _collect_manifest_sources(root, patterns, nested)
            all_paths = set(modes) | untracked | set(extra_matches)
            second, later_unknowns = _hash_manifest(root, modes, all_paths, raw_later)
            sources: tuple[dict[str, str], set[str], dict[str, list[str]]] | None = (
                modes, untracked, extra_matches,
            )
        else:
            second, later_unknowns = _manifest(root, patterns, nested)
            sources = None
        unknowns = list(first_unknowns)
        later_head = _git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
        capture_change = None
        if first != second or head != later_head:
            unknowns.append("worktree changed during code-state capture")
            capture_change = diff_manifests(first, second, before_head=head, after_head=later_head)
        if below and not second:
            unknowns.append("Git lists no file of the registered root")
        unknowns = sorted(set(unknowns + list(later_unknowns)))
        manifest_hash = _hash(second)
        result.update(head=head, branch=branch, manifest_hash=manifest_hash, unknowns=unknowns,
                      fingerprint=_hash({"head": head, "manifest": manifest_hash, "extra_inputs": patterns}))
        if not unknowns:
            result["status"] = "fresh"
        return _CapturedCodeState(result, second, capture_change, sources)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result["unknowns"] = [str(exc)]
        return _CapturedCodeState(result, None, None, None)


def capture_code_state(store, project_id, worktree=None, extra_inputs=None) -> dict:
    return _capture_code_state_with_manifest(store, project_id, worktree, extra_inputs).state


_DEFAULT_CAPTURE_CODE_STATE = capture_code_state


def _capture_for_check(store, project_id, root, extra_inputs) -> _CapturedCodeState:
    if capture_code_state is _DEFAULT_CAPTURE_CODE_STATE:
        return _capture_code_state_with_manifest(store, project_id, root, extra_inputs)
    return _CapturedCodeState(capture_code_state(store, project_id, root, extra_inputs), None, None, None)


def task_definition_hash(task: dict) -> str:
    metadata = task.get("metadata", {})
    definition = {"content": task.get("content"), **{key: metadata.get(key, default) for key, default in (
        ("acceptance_criteria", []), ("depends_on", []), ("requires_test", False),
        ("requires_review", False), ("required_profiles", []), ("plan_context_hash", None))}}
    # Which check proves which criterion is part of the definition. The key is added only when a
    # task has such links, so the hash of every task without them stays what it was.
    if metadata.get("criterion_checks"):
        definition["criterion_checks"] = metadata["criterion_checks"]
    return _hash(definition)


def _config_document(root) -> dict | None:
    """The parsed ``.cairnmind/checks.toml`` of a worktree (or the older name), None when there is none."""
    try:
        present = [root / path for path in _PROFILE_PATHS if (root / path).exists()]
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("Cannot read check profiles") from exc
    if not present:
        return None
    # One file reached through two names (a directory linked to the other) is one declaration.
    try:
        resolved_present = {path.resolve() for path in present}
        config_path = present[0]
        resolved_config = config_path.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("Cannot read check profiles") from exc
    if len(resolved_present) > 1:
        # Two declarations of the same checks would let a run pass under one and be required under the other.
        raise ValueError(f"Check profiles are declared in both {_PROFILE_PATHS[0].as_posix()} and "
                         f"{_PROFILE_PATHS[1].as_posix()}; keep one of them")
    if not resolved_config.is_relative_to(root):
        raise ValueError("Check profile configuration must stay inside its worktree")
    try:
        return tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Cannot read check profiles: {safe_text(str(exc), limit=200)}") from exc
    except OSError as exc:
        raise ValueError("Cannot read check profiles") from exc


def usage_warn_threshold(store, project_id) -> int | None:
    """``warn_over_tokens`` of the ``[usage]`` table in the file that holds the check profiles, or None."""
    document = _config_document(_root(store, project_id))
    table = (document or {}).get("usage", {})
    if not isinstance(table, dict) or set(table) - {"warn_over_tokens"}:
        raise ValueError("[usage] in the checks file accepts only warn_over_tokens")
    value = table.get("warn_over_tokens")
    if value is not None and (type(value) is not int or not 1 <= value <= 10**12):
        raise ValueError("[usage] warn_over_tokens must be a whole number of tokens from 1 to 10**12")
    return value


def load_profiles(store, project_id, worktree=None) -> dict:
    root = _root(store, project_id, worktree)
    document = _config_document(root)
    if document is None:
        return {}
    checks = document.get("checks", {})
    if not isinstance(checks, dict):
        raise ValueError("checks must contain named profiles")
    profiles = {}
    for name, raw in checks.items():
        if not isinstance(raw, dict) or set(raw) - {"argv", "cwd", "timeout_seconds", "output_limit_bytes", "extra_inputs"}:
            raise ValueError(f"Invalid check profile: {name}")
        argv = raw.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x and "\0" not in x for x in argv):
            raise ValueError(f"Check profile {name} requires an argument array")
        cwd = raw.get("cwd", ".")
        if not isinstance(cwd, str) or "\0" in cwd or Path(cwd).is_absolute():
            raise ValueError("Check cwd must stay inside its worktree")
        try:
            resolved_cwd = (root / cwd).resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise ValueError("Check cwd must stay inside its worktree") from exc
        if not resolved_cwd.is_relative_to(root):
            raise ValueError("Check cwd must stay inside its worktree")
        timeout = raw.get("timeout_seconds", 600)
        limit = raw.get("output_limit_bytes", MAX_OUTPUT_BYTES)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
            raise ValueError("Check timeout must be between 0 and 86400 seconds")
        if type(limit) is not int or not 0 < limit <= MAX_OUTPUT_BYTES:
            raise ValueError("Check output limit must be between 1 and 10485760 bytes")
        profile = {"id": name, "argv": argv, "cwd": cwd, "timeout_seconds": timeout,
                   "output_limit_bytes": limit, "extra_inputs": _input_patterns(raw.get("extra_inputs", []))}
        profile["hash"] = _hash(profile)
        profiles[name] = profile
    return profiles


def declared_check_names(root) -> list[str] | None:
    """The check profile names a worktree's checks file declares ([] without one), None if it cannot be read.

    Only the names: `stage next` uses them to offer a check run; the run itself still validates the profile.
    """
    try:
        document = _config_document(Path(root).expanduser().resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    checks = (document or {}).get("checks", {})
    return [name for name in checks if isinstance(name, str)] if isinstance(checks, dict) else None


def _stop_group(process, job: ProcessJob | None = None):
    if job is not None:
        job.terminate(grace_seconds=0.3)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            kill_log.record(process.pid)
            process.kill()
            process.wait(timeout=3)
        return
    with contextlib.suppress(ProcessLookupError):
        terminate_group(process.pid, force=False)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=0.3)
    # A parent may already have exited while its children still hold the pipes.
    with contextlib.suppress(ProcessLookupError):
        terminate_group(process.pid, force=True)
    process.wait(timeout=3)


def _execute(profile, root, output_dir, on_start=None):
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    process = None
    job = None
    outcome, error, code = "completed", None, None
    started = time.monotonic()
    old_term = None
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        old_term = signal.getsignal(signal.SIGTERM)

        def cancelled(signum, frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, cancelled)
    logs = {}
    readers = []
    try:
        for name in buffers:
            log_path = output_dir / name
            logs[name] = log_path.open("wb", buffering=0)
            make_private(log_path)
        try:
            cwd = (root / profile["cwd"]).resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise ValueError("Check cwd escaped its worktree") from exc
        if not cwd.is_relative_to(root):
            raise ValueError("Check cwd escaped its worktree")
        job = ProcessJob()
        process = subprocess.Popen(profile["argv"], cwd=cwd, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   shell=False, **job_popen_kwargs())
        job.adopt(process.pid)
        if on_start is not None:
            on_start(process.pid)
        chunks: queue.Queue = queue.Queue()
        open_streams = set(buffers)

        def pump(stream_name, stream):
            try:
                while True:
                    data = stream.read(65536)
                    if not data:
                        break
                    chunks.put((stream_name, data))
            except OSError as exc:
                logger.debug("Check output pipe %s closed: %s", stream_name, exc)
            finally:
                chunks.put((stream_name, None))

        for name in buffers:
            reader = threading.Thread(target=pump, args=(name, getattr(process, name)), daemon=True)
            reader.start()
            readers.append(reader)

        while open_streams:
            elapsed = time.monotonic() - started
            if elapsed >= profile["timeout_seconds"]:
                outcome = "timeout"
                break
            wait_step = min(0.05, max(0.001, profile["timeout_seconds"] - elapsed))
            try:
                stream_name, chunk = chunks.get(timeout=wait_step)
            except queue.Empty:
                continue
            if chunk is None:
                open_streams.discard(stream_name)
                continue
            remaining = profile["output_limit_bytes"] - sum(len(b) for b in buffers.values())
            bounded = chunk[:remaining]
            buffers[stream_name].extend(bounded)
            logs[stream_name].write(bounded)
            if len(chunk) > remaining:
                outcome = "output_limit"
                break

        if outcome != "completed":
            _stop_group(process, job)
        else:
            remaining_time = max(0.001, profile["timeout_seconds"] - (time.monotonic() - started))
            try:
                process.wait(timeout=remaining_time)
            except subprocess.TimeoutExpired:
                outcome = "timeout"
                _stop_group(process, job)
        code = process.returncode
    except KeyboardInterrupt:
        outcome = "cancelled"
        if process is not None:
            _stop_group(process, job)
            code = process.returncode
    except (OSError, ValueError) as exc:
        outcome, error = "error", str(exc)
        if process is not None:
            _stop_group(process, job)
            code = process.returncode
    finally:
        if old_term is not None:
            signal.signal(signal.SIGTERM, old_term)
        if process is not None:
            for name in buffers:
                getattr(process, name).close()
        for reader in readers:
            reader.join(timeout=1.0)
        if job is not None:
            job.close()
        for handle in logs.values():
            os.fsync(handle.fileno())
            handle.close()
    return outcome, code, error, buffers


def _insert_run(store, run):
    # The only insertion path is the local runner.  Public/model inputs can only
    # refer to immutable IDs, never supply a completed machine-run payload.
    with store.transaction() as tx:
        if not db_find(tx, "projects", [eq("id", run["project_id"]), is_null("removed_at")], columns=("id",)):
            raise _RunReferencesGone("Project removed before check evidence could be recorded")
        if not db_find(tx, "records", {"id": run["task_id"], "project_id": run["project_id"], "kind": "task"},
                       columns=("id",)):
            raise _RunReferencesGone("Task removed before check evidence could be recorded")
        source_ids = [run["profile_source_id"], *run["source_ids"].values()]
        for source_id in source_ids:
            if not db_find(tx, "sources", {"id": source_id, "project_id": run["project_id"]}, columns=("id",)):
                raise _RunReferencesGone("Source removed before check evidence could be recorded")
        existing = db_find(tx, "check_runs", {"id": run["id"]})
        if existing:
            return clean_row(existing[0])
        db_insert_document(tx, "check_runs", run)
        return run


def _cancelled_without_evidence(run, error):
    now = utc_now()
    return {**run, "outcome": "cancelled", "passed": False, "recorded": False,
            "source_ids": {}, "profile_source_id": None, "ended_at": now, "error": error,
            "reasons": [error], "events": [*run.get("events", []), {"state": "cancelled", "at": now}]}


def _cleanup_run_artifacts(settings, active):
    """Remove only our known files in an owned UUID directory, never recurse."""
    run_id = active.get("id")
    if not isinstance(run_id, str) or str(UUID(run_id)) != run_id:
        return
    try:
        output_root = (Path(settings.data_dir) / "checks").resolve()
        directory = output_root / run_id
        if is_link(directory) or directory.resolve().parent != output_root:
            return
        worktree = Path(active["worktree"]).resolve()
    except (OSError, ValueError, RuntimeError):
        return
    if lies_in(directory, worktree) or lies_in(worktree, directory):
        return
    descriptor = directory / "active.json"
    if is_link(descriptor) or not descriptor.is_file():
        return
    saved = json.loads(descriptor.read_text(encoding="utf-8"))
    if saved.get("id") != run_id or saved.get("origin") != "local_runner" or saved.get("project_id") != active.get("project_id"):
        return
    for name in ("stdout", "stderr", "active.tmp", "active.json"):
        path = directory / name
        if is_link(path) or path.is_file():
            path.unlink(missing_ok=True)
    # Unexpected files belong to the user until proven otherwise.
    with contextlib.suppress(OSError):
        directory.rmdir()


def _process_identity(pid):
    """The birth of a running process: a reused PID is never taken for the runner, and an ended one has none."""
    return process_start(pid, running=True)


def _write_active(path, state):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(state, handle, ensure_ascii=True)
        handle.flush()
        os.fsync(handle.fileno())
    make_private(temporary)
    atomic_replace(temporary, path)
    fsync_directory(path.parent)


def _output_source(store, project_id, run_id, name, data, remaining, *, settings=None, **metadata):
    # Invalid UTF-8 expands when replaced.  Bound the persisted UTF-8 text too,
    # rather than accidentally storing up to three times the raw-output limit.
    rendered = bytes(data).decode("utf-8", errors="replace").replace("\r\n", "\n").encode("utf-8")
    text = rendered[:remaining].decode("utf-8", errors="ignore")
    effective_settings = settings if settings is not None else store.settings
    meta = indexed_note_metadata(
        effective_settings,
        text,
        {
            "run_id": run_id,
            "stream": name,
            "raw_bytes": len(data),
            "raw_sha256": hashlib.sha256(data).hexdigest(),
            "rendered_truncated": len(rendered) > remaining,
            **metadata,
        },
    )
    source = store.snapshot(project_id, f"check://{run_id}/{name}", text, "check_output", meta)
    return source["id"], len(text.encode("utf-8"))


def recover_interrupted_runs(store, settings) -> list[dict]:
    """Recover dead local CLI runs without changing existing immutable evidence."""
    recovered = []
    for path in sorted((Path(settings.data_dir) / "checks").glob("*/active.json")):
        active, owner_dead = None, False
        try:
            if is_link(path) or is_link(path.parent) or str(UUID(path.parent.name)) != path.parent.name:
                continue
            active = json.loads(path.read_text(encoding="utf-8"))
            if active.get("id") != path.parent.name or active.get("origin") != "local_runner":
                continue
            pid = active.get("runner_pid")
            if type(pid) is not int or pid <= 1 or not active.get("runner_identity"):
                continue
            if _process_identity(pid) == active["runner_identity"]:
                continue
            owner_dead = True
            if db_find(store, "check_runs", {"id": active["id"]}, columns=("id",)):
                path.unlink(missing_ok=True)
                continue
            store._require_project(store, active["project_id"])
            process_pid = active.get("process_pid")
            if (type(process_pid) is int and process_pid > 1 and active.get("process_identity")
                    and _process_identity(process_pid) == active["process_identity"]):
                # This is the original group leader; do not signal a reused PID.
                with contextlib.suppress(ProcessLookupError):
                    def same(pid=process_pid, born=active["process_identity"]):
                        return _process_identity(pid) == born
                    terminate_group(process_pid, force=False, verify=same)
                    terminate_group(process_pid, force=True, verify=same)
            raw_outputs: dict[str, bytes] = {}
            total = 0
            for name in ("stdout", "stderr"):
                log = path.parent / name
                data = b""
                if os.path.lexists(log) and not is_link(log):
                    with os.fdopen(open_no_follow(log, os.O_RDONLY, private_on_create=False), "rb") as stream:
                        if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                            data = stream.read(MAX_OUTPUT_BYTES - total)
                total += len(data)
                raw_outputs[name] = data
            ended_at = utc_now()
            with store.transaction():
                source_ids, rendered_total = {}, 0
                for name in ("stdout", "stderr"):
                    source_ids[name], rendered_size = _output_source(
                        store, active["project_id"], active["id"], name, raw_outputs[name],
                        MAX_OUTPUT_BYTES - rendered_total, settings=settings, interrupted=True,
                    )
                    rendered_total += rendered_size
                run = {key: active[key] for key in ("id", "project_id", "task_id", "worktree", "origin",
                       "profile_id", "profile_hash", "task_definition_hash", "profile_source_id", "started_at", "code_before")}
                run.update(ended_at=ended_at, outcome="interrupted", returncode=None, passed=False,
                           source_ids=source_ids, output_bytes=total, error="runner interrupted before recording its result",
                           reasons=["runner interrupted; execution result and code state unknown"],
                           code_after={"status": "unknown", "fingerprint": None, "unknowns": ["runner interrupted"]},
                           events=[{"state": "started", "at": run["started_at"]}]
                                  + ([{"state": "running", "at": active["running_at"]}] if active.get("running_at") else [])
                                  + [{"state": "interrupted", "at": ended_at}])
                recovered.append(_insert_run(store, run))
            path.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if (owner_dead and active and (isinstance(exc, _RunReferencesGone)
                    or not active.get("project_id")
                    or not db_find(store, "projects", [eq("id", active["project_id"]), is_null("removed_at")], columns=("id",)))):
                recovered.append(_cancelled_without_evidence(active, str(exc)))
                try:
                    _cleanup_run_artifacts(settings, active)
                except (OSError, ValueError, KeyError) as exc:
                    logger.debug("Failed to clean up interrupted run artifacts: %s", exc)
            # Corrupt spools are retained for repair; never converted into success.
            continue
    return recovered


def run_check(store, settings, project_id, profile_id, task_id, worktree=None) -> dict:
    recover_interrupted_runs(store, settings)
    root = _root(store, project_id, worktree)
    task = db_find_one(
        store,
        "records",
        [eq("id", task_id), eq("project_id", project_id), eq("kind", "task"), ne("status", "superseded")],
    )
    if task is not None:
        from cairnmind.terminal.inspector import Inspector
        inspector = Inspector(store)
        if not inspector._matches(inspector._scope(project_id, root), task):
            task = None
    if task is None:
        raise ValueError("Check task must be an active task in the project")
    profiles = load_profiles(store, project_id, root)
    if profile_id not in profiles:
        raise ValueError(unknown_profile_message(profile_id, profiles))
    profile = profiles[profile_id]
    output_root = (Path(settings.data_dir) / "checks").resolve()
    if lies_in(output_root, root):  # also spelled with other letter case (#230)
        raise ValueError("Check output directory must be outside the working tree")
    run_id, started_at = str(uuid4()), utc_now()
    output_dir = output_root / run_id
    output_dir.mkdir(parents=True, mode=0o700)
    before_capture = _capture_for_check(store, project_id, root, profile["extra_inputs"])
    before = _with_git_clean(store, root, before_capture.state)
    profile_text = json_text(profile)
    profile_source = store.snapshot(
        project_id,
        f"check://{run_id}/profile",
        profile_text,
        "check_profile",
        indexed_note_metadata(settings, profile_text, {"run_id": run_id}),
    )
    definition_hash = task_definition_hash(task)
    active = {"id": run_id, "project_id": project_id, "task_id": task_id, "worktree": str(root),
              "origin": "local_runner", "profile_id": profile_id, "profile_hash": profile["hash"],
              "task_definition_hash": definition_hash, "profile_source_id": profile_source["id"],
              "started_at": started_at, "code_before": before,
              "runner_pid": os.getpid(), "runner_identity": _process_identity(os.getpid())}
    active_path = output_dir / "active.json"
    _write_active(active_path, active)

    def on_start(pid):
        active.update(process_pid=pid, process_identity=_process_identity(pid), running_at=utc_now())
        _write_active(active_path, active)

    outcome, returncode, error, buffers = _execute(profile, root, output_dir, on_start)
    try:
        run = _finish_run(
            store, root, profile, active, outcome, returncode, error, buffers,
            settings=settings, before_manifest=before_capture.entries,
            before_capture_change=before_capture.capture_change,
        )
    except ValueError as exc:
        if (
            not isinstance(exc, _RunReferencesGone)
            and db_find(store, "projects", [eq("id", project_id), is_null("removed_at")], columns=("id",))
        ):
            raise
        run = _cancelled_without_evidence({**active, "returncode": returncode,
            "output_bytes": sum(len(b) for b in buffers.values())}, str(exc))
        try:
            _cleanup_run_artifacts(settings, active)
        except (OSError, ValueError, KeyError) as exc:
            logger.debug("Failed to clean up cancelled run artifacts: %s", exc)
        return run
    active_path.unlink(missing_ok=True)
    return run


def _finish_run(
    store, root, profile, active, outcome, returncode, error, buffers,
    *, settings=None, before_manifest=None, before_capture_change=None,
):
    project_id, task_id, run_id = active["project_id"], active["task_id"], active["id"]
    before, definition_hash, started_at = active["code_before"], active["task_definition_hash"], active["started_at"]
    profile_id = active["profile_id"]
    after_capture = _capture_for_check(store, project_id, root, profile["extra_inputs"])
    after = _with_git_clean(store, root, after_capture.state)
    reasons = []
    if before["status"] != "fresh" or after["status"] != "fresh":
        reasons.append("code state unknown")
    if before["fingerprint"] != after["fingerprint"]:
        reasons.append("code changed during check")
    try:
        current_profile = load_profiles(store, project_id, root).get(profile_id)
    except ValueError:
        current_profile = None
    if current_profile is None or current_profile["hash"] != profile["hash"]:
        reasons.append("profile changed during check")
    current_task = db_find(
        store, "records", [eq("id", task_id), eq("project_id", project_id), ne("status", "superseded")]
    )
    if not current_task or task_definition_hash(current_task[0]) != definition_hash:
        reasons.append("task definition changed during check")
    source_ids, rendered_total = {}, 0
    for name, data in buffers.items():
        source_ids[name], rendered_size = _output_source(store, project_id, run_id, name, data,
            profile["output_limit_bytes"] - rendered_total, settings=settings, truncated=outcome == "output_limit")
        rendered_total += rendered_size
    ended_at = utc_now()
    diagnostics = build_check_diagnostics(
        reasons,
        before,
        after,
        before_entries=before_manifest,
        after_entries=after_capture.entries,
        before_capture_change=before_capture_change,
        after_capture_change=after_capture.capture_change,
    )
    run = {"id": run_id, "project_id": project_id, "task_id": task_id, "worktree": str(root),
           "origin": "local_runner", "profile_id": profile_id, "profile_hash": profile["hash"],
           "task_definition_hash": definition_hash, "profile_source_id": active["profile_source_id"],
           "source_ids": source_ids, "code_before": before, "code_after": after,
           "started_at": started_at, "ended_at": ended_at, "outcome": outcome, "returncode": returncode,
           "passed": outcome == "completed" and returncode == 0 and not reasons,
           "reasons": reasons, "error": error, "output_bytes": sum(len(b) for b in buffers.values()),
           "events": [{"state": "started", "at": started_at}]
                     + ([{"state": "running", "at": active["running_at"]}] if active.get("running_at") else [])
                     + [{"state": outcome, "at": ended_at}]}
    if diagnostics is not None:
        run["diagnostics"] = diagnostics
    run = _insert_run(store, run)
    return run


_STALE_CAUSE_ORDER = (
    "profile_changed",
    "missing_required_profile",
    "latest_run_failed",
    "code_changed",
    "task_definition_changed",
)


def _verification_status(store, reader, task, worktree=None, capture=None, *, gate=None, preflight=None):
    # A display-only caller may pass a memoizing capture; the completion gate never does.
    from cairnmind.memory.memory_egress import ASK, check_run_held

    capture = capture or capture_code_state
    active_gate = gate if gate is not None else ASK.get()
    metadata = task.get("metadata", {})
    project_id = task["project_id"]
    root = _root(store, project_id, worktree)
    active_preflight = preflight if preflight is not None and preflight.get("root") == str(root) else None
    runs = [clean_row(r) for r in db_find(
        reader, "check_runs", {"project_id": project_id, "task_id": task["id"]},
        order_by=(desc("ended_at"), asc("id")))]
    if active_gate is not None:
        if "project" in active_gate.held:
            for r in runs:
                check_run_held(active_gate, r)
            return {"status": "unknown", "reasons": ["machine verification is held back by memory egress settings"],
                    "run_ids": []}
        runs = [r for r in runs if not check_run_held(active_gate, r)]
    scoped = [r for r in runs if r.get("worktree") == str(root)]
    if active_preflight is not None:
        if active_preflight.get("profiles_error") is not None:
            return {"status": "unknown", "reasons": [f"check profiles unavailable: {active_preflight['profiles_error']}"],
                    "run_ids": []}
        profiles = active_preflight["profiles"]
    else:
        try:
            profiles = load_profiles(store, project_id, root)
        except ValueError as exc:
            return {"status": "unknown", "reasons": [f"check profiles unavailable: {exc}"], "run_ids": []}
    required = metadata.get("required_profiles", [])
    if not isinstance(required, list) or not all(isinstance(p, str) and p for p in required):
        return {"status": "unknown", "reasons": ["invalid required profiles"], "run_ids": []}
    missing = [p for p in required if p not in profiles]
    if missing:
        return {"status": "unknown", "reasons": [f"required profile unavailable: {p}" for p in missing], "run_ids": []}
    definition = task_definition_hash(task)
    eligible = []
    unknowns = []
    # Required checks must describe one stable observed input horizon.  Reading
    # unit inputs on tree A and integration inputs later on tree B cannot certify
    # the combination.  A single check already has a stable double capture.
    horizon = None
    horizon_pair = None
    horizon_inputs = sorted({p for name in required for p in profiles[name]["extra_inputs"]})
    if len(required) > 1:
        if active_preflight is not None:
            horizon_pair = active_preflight.get("horizons", {}).get(tuple(required))
        horizon = horizon_pair[0] if horizon_pair is not None else capture(store, project_id, root, horizon_inputs)
        if horizon["status"] != "fresh":
            return {"status": "unknown", "reasons": horizon["unknowns"], "run_ids": []}
    local_runs = [r for r in scoped if r.get("origin") == "local_runner"]
    stale_causes: set[str] = set()
    for profile_id in required or profiles:
        profile = profiles[profile_id]
        profile_runs = [r for r in local_runs if r.get("profile_id") == profile_id]
        candidates = [
            r for r in profile_runs
            if r.get("task_definition_hash") == definition and r.get("profile_hash") == profile["hash"]
        ]
        if not candidates:
            if not profile_runs:
                if required:
                    stale_causes.add("missing_required_profile")
            elif any(r.get("task_definition_hash") == definition for r in profile_runs):
                stale_causes.add("profile_changed")
            else:
                stale_causes.add("task_definition_changed")
            continue
        current = active_preflight["captures"].get(profile_id) if active_preflight is not None else None
        if current is None:
            current = capture(store, project_id, root, profile["extra_inputs"])
        if current["status"] != "fresh":
            unknowns.extend(current["unknowns"])
            continue
        # The latest matching attempt wins; a newer failure must not be hidden
        # by an older success on an otherwise identical tree.
        run = next((r for r in candidates if r.get("code_before", {}).get("fingerprint") == current["fingerprint"]), None)
        if (run and run.get("passed") is True and run.get("outcome") == "completed"
                and type(run.get("returncode")) is int and run.get("returncode") == 0
                and run.get("code_before", {}).get("status") == "fresh"
                and run.get("code_after", {}).get("status") == "fresh"
                and run["code_after"].get("fingerprint") == current["fingerprint"]):
            eligible.append(run)
            if not required:
                break
        else:
            stale_causes.add("latest_run_failed" if run is not None else "code_changed")
    found = {r["profile_id"] for r in eligible}
    if eligible and (not required or set(required) <= found):
        if horizon is not None:
            after = horizon_pair[1] if horizon_pair is not None else capture(store, project_id, root, horizon_inputs)
            if after is None or after["status"] != "fresh":
                return {"status": "unknown", "reasons": (after or horizon)["unknowns"], "run_ids": []}
            if after["fingerprint"] != horizon["fingerprint"]:
                return {
                    "status": "stale",
                    "stale_cause": "horizon_changed",
                    "reasons": ["inputs changed while checking required evidence"],
                    "run_ids": [],
                }
        if active_preflight is not None:
            current_profiles = active_preflight["after_profiles"]
        else:
            try:
                current_profiles = load_profiles(store, project_id, root)
            except ValueError:
                current_profiles = {}
        if any(current_profiles.get(r["profile_id"], {}).get("hash") != r["profile_hash"] for r in eligible):
            return {
                "status": "stale",
                "stale_cause": "profile_changed",
                "reasons": ["profile changed while checking evidence"],
                "run_ids": [],
            }
        return {"status": "fresh", "reasons": [], "run_ids": [r["id"] for r in eligible]}
    if unknowns:
        return {"status": "unknown", "reasons": sorted(set(unknowns)), "run_ids": []}
    if local_runs:
        cause = next((name for name in _STALE_CAUSE_ORDER if name in stale_causes), "other")
        return {
            "status": "stale",
            "stale_cause": cause,
            "reasons": ["no successful matching run for current code, profile and task definition"],
            "run_ids": [],
        }
    if any(r.get("origin") == "portable_import" for r in runs):
        return {"status": "reported", "reasons": ["imported machine checks are historical; a new local run is required"],
                "run_ids": []}
    if metadata.get("test_passed") or metadata.get("test_source_ids"):
        test_sids = metadata.get("test_source_ids")
        if active_gate is not None and test_sids is not None and (
            not isinstance(test_sids, list)
            or any(not isinstance(sid, str) or active_gate.source_id_held(sid) for sid in test_sids)
        ):
            return {"status": "unknown", "reasons": ["no machine checks for this task and worktree"], "run_ids": []}
        return {"status": "reported", "reasons": ["historical/client-reported evidence is not a machine check"], "run_ids": []}
    return {"status": "unknown", "reasons": ["no machine checks for this task and worktree"], "run_ids": []}


CRITERION_STATES = ("machine_fresh", "machine_stale", "machine_missing", "machine_unknown",
                    "manual_reported", "manual_pending")


def criteria_status(store, task, worktree=None, *, capture=None, reader=None, gate=None) -> list[dict]:
    """Each acceptance criterion with how it stands, derived now and stored nowhere.

    A criterion linked to a check profile is `machine_fresh` when a passed local run of that
    profile matches the current task definition, profile and code; `machine_stale` when the
    profile ran here but no run matches any more; `machine_missing` when it never ran here;
    `machine_unknown` when the profile is not declared or the code state cannot be read.
    A criterion without a check is `manual_pending`, or `manual_reported` when the task carries
    a reported acceptance with its sources. Reported is a claim, never a machine result.
    """
    from cairnmind.memory.memory_egress import ASK, check_run_held

    reader = reader or store
    active_gate = gate if gate is not None else ASK.get()
    metadata = task.get("metadata", {})
    criteria = [text for text in metadata.get("acceptance_criteria", []) if isinstance(text, str)]
    links = metadata.get("criterion_checks") if isinstance(metadata.get("criterion_checks"), dict) else {}
    if not criteria:
        return []
    acc_sids = metadata.get("acceptance_source_ids")
    acc_held = bool(
        active_gate is not None
        and acc_sids is not None
        and (
            not isinstance(acc_sids, list)
            or any(not isinstance(sid, str) or active_gate.source_id_held(sid) for sid in acc_sids)
        )
    )
    manual = "manual_reported" if (
        metadata.get("acceptance_passed") is True and acc_sids and not acc_held
    ) else "manual_pending"
    rows = [{"text": text, "check": links.get(text), "status": manual, "run_id": None} for text in criteria]
    if not links:
        return rows
    if active_gate is not None and "project" in active_gate.held:
        for row in rows:
            if row["check"] is not None:
                row["status"] = "machine_unknown"
                row["run_id"] = None
                row["reason"] = "machine verification is held back by memory egress settings"
        return rows
    root = _root(store, task["project_id"], worktree)
    try:
        profiles = load_profiles(store, task["project_id"], root)
        problem = None
    except ValueError as exc:
        profiles, problem = {}, str(exc)
    definition = task_definition_hash(task)
    runs = [clean_row(r) for r in db_find(
        reader, "check_runs", {"project_id": task["project_id"], "task_id": task["id"]},
        order_by=(desc("ended_at"), asc("id")))]
    if active_gate is not None:
        runs = [r for r in runs if not check_run_held(active_gate, r)]
    local = [r for r in runs if r.get("worktree") == str(root) and r.get("origin") == "local_runner"]
    captured: dict[tuple, dict] = {}
    take = capture or capture_code_state

    def state(profile_id):
        profile = profiles.get(profile_id)
        if profile is None:
            return "machine_unknown", None, problem or f"check profile is not declared: {profile_id}"
        mine = [r for r in local if r.get("profile_id") == profile_id]
        if not mine:
            return "machine_missing", None, "the check has not been run in this worktree"
        candidates = [r for r in mine if r.get("task_definition_hash") == definition and r.get("profile_hash") == profile["hash"]]
        if not candidates:
            # Decided without reading the tree: no run was made for this definition and profile.
            return "machine_stale", None, "no passed run matches the current code, profile and task definition"
        key = tuple(profile["extra_inputs"])
        if key not in captured:
            captured[key] = take(store, task["project_id"], root, profile["extra_inputs"])
        current = captured[key]
        if current["status"] != "fresh":
            return "machine_unknown", None, ("; ".join(current["unknowns"]) or "the code state cannot be read")[:300]
        # The latest run on this exact tree decides, as for the task as a whole.
        run = next((r for r in candidates if r.get("code_before", {}).get("fingerprint") == current["fingerprint"]), None)
        if (run and run.get("passed") is True and run.get("outcome") == "completed"
                and type(run.get("returncode")) is int and run.get("returncode") == 0
                and run.get("code_before", {}).get("status") == "fresh" and run.get("code_after", {}).get("status") == "fresh"
                and run["code_after"].get("fingerprint") == current["fingerprint"]):
            return "machine_fresh", run["id"], None
        return "machine_stale", None, "no passed run matches the current code, profile and task definition"

    decided: dict[str, tuple] = {}
    for row in rows:
        if row["check"] is None:
            continue
        if row["check"] not in decided:
            decided[row["check"]] = state(row["check"])
        row["status"], row["run_id"], reason = decided[row["check"]]
        if reason:
            row["reason"] = reason
    return rows


def verification_status(store, task, worktree=None, *, capture=None, gate=None) -> dict:
    """The verification of a task as a whole, plus `criteria` when the task declares any."""
    from cairnmind.memory.memory_egress import ASK

    active_gate = gate if gate is not None else ASK.get()
    result = _verification_status(store, store, task, worktree, capture, gate=active_gate)
    try:
        criteria = criteria_status(store, task, worktree, capture=capture, gate=active_gate)
    except ValueError as exc:
        criteria = [{"text": text, "check": None, "status": "machine_unknown", "run_id": None, "reason": str(exc)}
                    for text in task.get("metadata", {}).get("acceptance_criteria", []) if isinstance(text, str)]
    if criteria and task.get("metadata", {}).get("criterion_checks"):
        # Only for a task that links a criterion to a check: every other task answers as it always did.
        result["criteria"] = [{**row, "text": row["text"][:500]} for row in criteria[:20]]
        result["criteria_total"] = len(criteria)
    if task.get("metadata", {}).get("scope") and not (active_gate is not None and "project" in active_gate.held):
        # A warning beside the verification, never part of it: drift does not make a check stale or a task blocked.
        from cairnmind.memory.scope import scope_drift
        drift = scope_drift(store, task, worktree)
        if drift is not None:
            result["scope_drift"] = drift
    return result


_COMPLETION_PREFLIGHT: ContextVar[dict | None] = ContextVar("cairnmind_completion_preflight", default=None)


def preflight_completion(
    store,
    project_id: str,
    worktree=None,
    required_profiles: list[str] | None = None,
    *,
    horizon_sets: set[tuple[str, ...]] | None = None,
) -> dict:
    """Capture Git/worktree check-state outside open writer transactions."""
    root = _root(store, project_id, worktree)
    profiles: dict = {}
    profiles_error: str | None = None
    try:
        profiles = load_profiles(store, project_id, root)
    except ValueError as exc:
        profiles_error = str(exc)
        return {
            "project_id": project_id,
            "root": str(root),
            "profiles": profiles,
            "profiles_error": profiles_error,
            "after_profiles": {},
            "captures": {},
            "horizons": {},
        }

    names = list(profiles)
    horizons: dict[tuple[str, ...], tuple[dict, dict | None]] = {}
    reqs_to_horizon: set[tuple[str, ...]] = set(horizon_sets or set())
    if required_profiles is not None and all(isinstance(p, str) and p in profiles for p in required_profiles):
        if required_profiles:
            names = list(dict.fromkeys(required_profiles))
        if len(required_profiles) > 1:
            reqs_to_horizon.add(tuple(required_profiles))

    horizon_befores: dict[tuple[str, ...], tuple[list[str], dict]] = {}
    for req_tuple in sorted(reqs_to_horizon):
        if len(req_tuple) > 1 and all(isinstance(p, str) and p in profiles for p in req_tuple):
            inputs = sorted({p for name in req_tuple for p in profiles[name]["extra_inputs"]})
            before = capture_code_state(store, project_id, root, inputs)
            horizon_befores[req_tuple] = (inputs, before)
            if before["status"] != "fresh":
                horizons[req_tuple] = (before, None)

    captures = {
        profile_id: capture_code_state(store, project_id, root, profiles[profile_id]["extra_inputs"])
        for profile_id in names
    }

    for req_tuple, (inputs, before) in horizon_befores.items():
        if before["status"] == "fresh":
            after = capture_code_state(store, project_id, root, inputs)
            horizons[req_tuple] = (before, after)

    try:
        after_profiles = load_profiles(store, project_id, root)
    except ValueError:
        after_profiles = {}

    return {
        "project_id": project_id,
        "root": str(root),
        "profiles": profiles,
        "profiles_error": None,
        "after_profiles": after_profiles,
        "captures": captures,
        "horizons": horizons,
    }


def _find_preflight_record_info(store, project_id: str, record: dict, plan_id: str | None) -> tuple[dict, list[str]]:
    if isinstance(record.get("id"), str) and record["id"]:
        existing = db_find_one(
            store, "records", {"id": record["id"], "project_id": project_id}, columns=("metadata", "source_ids")
        )
    elif plan_id and isinstance(record.get("key"), str) and record["key"]:
        from cairnmind.storage.storage_query import eq, ne
        existing = db_find_one(
            store,
            "records",
            [
                eq("project_id", project_id),
                eq("key", f"plan:{plan_id}:{record['key']}"),
                eq("kind", "task"),
                ne("status", "superseded"),
            ],
            columns=("metadata", "source_ids"),
        )
    else:
        return {}, []
    existing_meta = (existing or {}).get("metadata")
    existing_sids = (existing or {}).get("source_ids")
    return (
        existing_meta if isinstance(existing_meta, dict) else {},
        [s for s in existing_sids if isinstance(s, str)] if isinstance(existing_sids, list) else [],
    )


def _find_preflight_task_meta(store, project_id: str, record: dict, plan_id: str | None) -> dict:
    return _find_preflight_record_info(store, project_id, record, plan_id)[0]


def _has_nonempty_str_items(value: object) -> bool:
    return isinstance(value, list) and any(isinstance(item, str) and bool(item) for item in value)


def _safe_str_ids(value: object) -> list[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    return [s for s in value if isinstance(s, str) and bool(s)]


def _cites_check_output(store, project_id: str, cand_sids: list[str]) -> bool:
    for start in range(0, len(cand_sids), 500):
        if db_find(
            store,
            "sources",
            [eq("project_id", project_id), is_in("id", cand_sids[start:start + 500]), eq("kind", "check_output")],
            columns=("id",),
        ):
            return True
    return False


def _preflight_requirements(
    store,
    project_id: str,
    record: dict,
    *,
    plan_id: str | None = None,
    sources: object = None,
    include_record_source_ids: bool = False,
) -> tuple[bool, list[str] | None, set[tuple[str, ...]]]:
    meta = record.get("metadata")
    meta_dict = meta if isinstance(meta, dict) else {}
    existing_meta: dict | None = None
    existing_sids: list[str] = []

    def _existing() -> tuple[dict, list[str]]:
        nonlocal existing_meta, existing_sids
        if existing_meta is None:
            if isinstance(record.get("id"), str) or (plan_id and isinstance(record.get("key"), str)):
                existing_meta, existing_sids = _find_preflight_record_info(store, project_id, record, plan_id)
            else:
                existing_meta, existing_sids = {}, []
        return existing_meta, existing_sids

    completion_needs = False
    req_profiles: list[str] | None = None
    state = meta_dict.get("state")
    if isinstance(meta, dict):
        if state != "done":
            if state is None and meta_dict.get("requires_test"):
                prev_meta, _ = _existing()
                if prev_meta.get("state") == "done" and not prev_meta.get("requires_test"):
                    completion_needs = True
                    raw_req = meta_dict.get("required_profiles")
                    if raw_req is None:
                        raw_req = prev_meta.get("required_profiles")
                    if isinstance(raw_req, list) and all(isinstance(p, str) and p for p in raw_req):
                        req_profiles = list(raw_req)
        else:
            requires_test = meta_dict.get("requires_test")
            raw_req = meta_dict.get("required_profiles")
            if (requires_test is None or raw_req is None) and (
                isinstance(record.get("id"), str) or (plan_id and isinstance(record.get("key"), str))
            ):
                prev_meta, _ = _existing()
                if requires_test is None:
                    requires_test = prev_meta.get("requires_test")
                if raw_req is None:
                    raw_req = prev_meta.get("required_profiles")
            if requires_test:
                completion_needs = True
                if isinstance(raw_req, list) and all(isinstance(p, str) and p for p in raw_req):
                    req_profiles = list(raw_req)

    anchoring_needs = _has_nonempty_str_items(meta_dict.get("check_run_ids"))
    if not anchoring_needs:
        prev_meta, prev_sids = _existing()
        if _has_nonempty_str_items(prev_meta.get("check_run_ids")):
            anchoring_needs = True
        else:
            cand_sids = list(
                dict.fromkeys(
                    _safe_str_ids(sources)
                    + (_safe_str_ids(record.get("source_ids")) if include_record_source_ids else [])
                    + prev_sids
                )
            )
            if cand_sids and _cites_check_output(store, project_id, cand_sids):
                anchoring_needs = True

    if not completion_needs and not anchoring_needs:
        return False, None, set()
    horizons: set[tuple[str, ...]] = (
        {tuple(req_profiles)} if (completion_needs and req_profiles and len(req_profiles) > 1) else set()
    )
    effective_req_profiles = None if anchoring_needs else req_profiles
    return True, effective_req_profiles, horizons


def _needs_completion_preflight(
    store,
    project_id: str,
    record: dict,
    *,
    plan_id: str | None = None,
    sources: object = None,
) -> tuple[bool, list[str] | None]:
    needs, req_profiles, _ = _preflight_requirements(
        store, project_id, record, plan_id=plan_id, sources=sources, include_record_source_ids=False
    )
    return needs, req_profiles


@contextmanager
def completion_preflight_for_record(
    store,
    project_id: str,
    record,
    worktree=None,
    *,
    sources: object = None,
):
    """Run check-state capture before opening a writer transaction for a completing task."""
    if getattr(getattr(store, "_local", None), "transaction", None) or not isinstance(record, dict):
        yield
        return
    needs, req_profiles, horizons = _preflight_requirements(
        store, project_id, record, sources=sources, include_record_source_ids=False
    )
    if not needs:
        yield
        return
    target_wt = worktree if worktree is not None else record.get("worktree")
    try:
        preflight = preflight_completion(
            store, project_id, target_wt, required_profiles=req_profiles, horizon_sets=horizons
        )
    except ValueError:
        yield
        return
    token = _COMPLETION_PREFLIGHT.set(preflight)
    try:
        yield
    finally:
        _COMPLETION_PREFLIGHT.reset(token)


@contextmanager
def completion_preflight_for_plan(store, project_id: str, steps, worktree=None, *, plan_id: str | None = None):
    """Run check-state capture before opening a writer transaction when a plan step marks done."""
    if getattr(getattr(store, "_local", None), "transaction", None) or not isinstance(steps, list):
        yield
        return
    horizon_sets: set[tuple[str, ...]] = set()
    any_needs = False
    for step in steps:
        if not isinstance(step, dict):
            continue
        needs, _req_profiles, step_horizons = _preflight_requirements(
            store, project_id, step, plan_id=plan_id, include_record_source_ids=True
        )
        if needs:
            any_needs = True
            horizon_sets.update(step_horizons)
    if not any_needs:
        yield
        return
    try:
        preflight = preflight_completion(store, project_id, worktree, required_profiles=None, horizon_sets=horizon_sets)
    except ValueError:
        yield
        return
    token = _COMPLETION_PREFLIGHT.set(preflight)
    try:
        yield
    finally:
        _COMPLETION_PREFLIGHT.reset(token)


def validate_completion(store, tx, project_id, task: dict) -> None:
    if task.get("project_id") != project_id:
        raise ValueError("Machine verification task belongs to another project")
    if not task.get("metadata", {}).get("requires_test"):
        return
    # Session/manual completion scope is transient: plans and task progress are
    # shared across roots.  It must not become a permanent task definition field.
    worktree = task.get("_completion_worktree")
    preflight = _COMPLETION_PREFLIGHT.get()
    if preflight is not None and preflight.get("project_id") != project_id:
        preflight = None
    state = _verification_status(store, tx, task, worktree, preflight=preflight)
    if state["status"] != "fresh":
        raise ValueError("Task completion requires fresh machine check evidence: " + "; ".join(state["reasons"]))
