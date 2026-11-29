"""A log of forced terminations, for finding which one ended a process it should not have (#487).

When CAIRNMIND_KILL_LOG names a file, every termination by pid or job that the product or the test helpers issue
(terminate_pid, a job's terminate or close, the product's own Popen.terminate/kill, os.kill) first appends one JSON
line to it: the time, the target's pid, its birth and its command line read just before (cut to the executable and
its first arguments; an argument that could hold a secret is replaced by ?), the caller's pid and the call site. A
job is logged by its member pids. Terminations through a process handle that no helper wraps (the kill of
subprocess.run's timeout, a test's own proc.kill()) are not logged. Unset, record() reads one variable and
returns. It is best effort and never raises: a target that has already ended still gets its line, with nothing
read about it.
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import suppress

from cairnmind.config import env_value

ENV = "CAIRNMIND_KILL_LOG"
KEPT_ARGUMENTS = 4  # the executable and its first three arguments
KEPT_CHARACTERS = 300
_BEST_EFFORT = (OSError, ValueError, TypeError, AttributeError)


def _site(depth: int) -> str:
    frames = []
    for level in range(depth, depth + 2):
        with suppress(ValueError):
            frame = sys._getframe(level)
            frames.append(f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno} {frame.f_code.co_name}")
    return " <- ".join(frames)


def _kept(argument: str) -> str:
    """An argument that can carry a secret (a URL or user:password, key=value, a long token, `-pSecret`) is dropped,
    whatever its shape: the log keeps what names the program and its mode, not what it was given."""
    if len(argument) >= 16 or any(mark in argument for mark in "=:@") or (argument[:1] == "-" and argument[1:2] != "-" and len(argument) > 2):
        return "?"
    return argument


def _command(pid: int) -> str | None:
    from cairnmind.pal import process_identity
    arguments = process_identity.command_line(pid)
    if not arguments:
        return None
    # The executable is kept as it is (a Windows path holds a colon); the others go through _kept.
    kept = [arguments[0], *(_kept(argument) for argument in arguments[1:KEPT_ARGUMENTS])]
    return " ".join(kept)[:KEPT_CHARACTERS]


def record(pid: int) -> None:
    """Append the line for a termination of process `pid` that the caller is about to issue."""
    path = env_value("KILL_LOG")
    if not path:
        return
    try:
        from cairnmind.pal import process_identity
        line: dict[str, object] = {"time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1000) % 1000:03d}Z",
                "pid": pid, "start": None, "command": None, "caller": os.getpid(), "site": _site(2)}
        with suppress(*_BEST_EFFORT):
            line["start"] = process_identity.start(pid)
        with suppress(*_BEST_EFFORT):
            line["command"] = _command(pid)
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as log:
            log.write(json.dumps(line) + "\n")
    except _BEST_EFFORT:
        return  # best effort on the kill path
