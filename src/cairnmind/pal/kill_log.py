"""A log of forced terminations, for finding which one ended a process it should not have (#487).

When CAIRNMIND_KILL_LOG names a file, every termination the product or the test helpers issue (terminate_pid,
a job's TerminateJobObject, Popen.terminate/kill, os.kill) first appends one JSON line to it: the time, the
target's pid, its birth and its command line read just before (cut to the executable and its first arguments,
known secret shapes replaced), the caller's pid and the call site. Unset, record() reads one variable and
returns. It is best effort and never raises: a target that has already ended still gets its line, with nothing
read about it.
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import suppress

ENV = "CAIRNMIND_KILL_LOG"
KEPT_ARGUMENTS = 4  # the executable and its first three arguments
KEPT_CHARACTERS = 300


def _site(depth: int) -> str:
    frames = []
    for level in range(depth, depth + 2):
        with suppress(ValueError):
            frame = sys._getframe(level)
            frames.append(f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno} {frame.f_code.co_name}")
    return " <- ".join(frames)


def _command(pid: int) -> str | None:
    from cairnmind.memory.secret_mask import Masker
    from cairnmind.pal import process_identity
    arguments = process_identity.command_line(pid)
    if not arguments:
        return None
    text = " ".join(arguments[:KEPT_ARGUMENTS])[:KEPT_CHARACTERS]
    return Masker().mask(text)[0]


def record(pid: int) -> None:
    """Append the line for a termination of process `pid` that the caller is about to issue."""
    path = os.environ.get(ENV)
    if not path:
        return
    with suppress(Exception):
        from cairnmind.pal import process_identity
        line: dict[str, object] = {"time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1000) % 1000:03d}Z",
                "pid": pid, "start": None, "command": None, "caller": os.getpid(), "site": _site(2)}
        with suppress(Exception):
            line["start"] = process_identity.start(pid)
        with suppress(Exception):
            line["command"] = _command(pid)
        with open(path, "a", encoding="utf-8") as log:
            log.write(json.dumps(line) + "\n")
