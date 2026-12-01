"""Record a request of the test engine that has no answer yet, while it is still pending (#221).

A stalled request once showed an idle engine in a thread dump taken after the client gave up, which cannot tell
a slow request from a lost one. When a request has waited STALL_AFTER seconds (well under the client's 30 s),
a timer thread of the test process writes what the request was, the sockets on the engine's port with their
queues, the end of engine.log and the engine's threads, without touching the request. Unread bytes on the
server's side mean the engine never read the request; on the client's side, that the answer was never read;
both empty with idle workers, that a handler never answered. A request answered late is reported as slow.
The connection is not named (httpx hides it): the header gives this worker's pid, and the request's row is the
one of that pid in the socket table (ss shows `pid=`) whose lastsnd is about STALL_AFTER seconds, if several.
Statements are printed without values (see statement()).
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cairnmind.pal import file_locks, process_identity
from cairnmind.storage.arcade import REQUEST_TIMEOUT, ArcadeError
from cairnmind.storage.engine import _matches_engine_state

STALL_AFTER = 20.0
SLOW_AFTER = 10.0  # a request that takes longer is named in the run's summary, answered or not (#558)
MAX_CAPTURES = 5  # files a run saves after read timeouts
STALL_DIR = "CAIRNMIND_TEST_STALL_DIR"  # where CI collects them; else <the run's root>/stall-captures
DUMP_EVERY = 10.0  # at most one thread dump in this many seconds for all workers sharing the engine
LOG_LINES = 100
ENGINES: dict[str, Any] = {}


def target_settings(default_settings, client):
    """The engine Settings for `client`: a private engine registered by URL, else `client.settings` on another URL, else `default_settings` (#698)."""
    base = getattr(client, "_base_url", "").rstrip("/")
    if base and base in ENGINES:
        return ENGINES[base]
    client_settings = getattr(client, "settings", None)
    if client_settings is not None and base and base != default_settings.arcade_url.rstrip("/"):
        return client_settings
    return default_settings


def jdk_threads(pid: int, cmdline: list[str]) -> str | None:
    """`jcmd <pid> Thread.print`, else `jstack <pid>`, of a JVM that the caller has checked is the engine; bounded to 3 s.

    The tool is the one beside the engine's own java, else on the PATH. None where there is none, or it fails (#558)."""
    suffix = ".exe" if sys.platform == "win32" else ""
    for tool, args in (("jcmd", ["Thread.print"]), ("jstack", [])):
        beside = Path(cmdline[0]).with_name(tool + suffix) if cmdline else None
        found = str(beside) if beside and beside.is_file() else shutil.which(tool)
        if not found:
            continue
        try:
            done = subprocess.run([found, str(pid), *args], capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            return None
        out = (done.stdout + done.stderr)[:80_000]
        return out if done.returncode == 0 and out.strip() else None
    return None


def engine_threads(log: Path, wait: float = 1.5) -> str:
    """What the test engine's Java threads are doing right now, for the stall report (#221).

    On POSIX, SIGQUIT makes a JVM print its threads to its output, which is engine.log, and go on running.
    On Windows, jcmd <pid> Thread.print (from the JDK) prints the same JVM thread dump without killing it.
    Only run against a process whose command line is the ArcadeDB server.
    """
    pid = int(json.loads((log.parent / "process.json").read_text())["pid"])
    cmdline = process_identity.command_line(pid) or []
    if not _matches_engine_state(cmdline, log.parent, exact_flag=True):
        return f"(none taken: process {pid} is not the engine)"
    if sys.platform == "win32":
        return jdk_threads(pid, cmdline) or "(not captured on Windows: no jcmd or jstack, or it failed)"
    before = log.stat().st_size
    os.kill(pid, signal.SIGQUIT)
    time.sleep(wait)
    with log.open("rb") as handle:
        handle.seek(before)
        return handle.read(80_000).decode(errors="replace")


def thread_dump(log: Path) -> str:
    """The engine's threads, taken once per DUMP_EVERY seconds across the workers (a file lock and a time stamp)."""
    with (log.parent / "stall-dump.stamp").open("a+") as handle:
        try:
            file_locks.lock_exclusive(handle, blocking=False)
        except BlockingIOError:
            return "(not taken: another worker is taking one now, it is in engine.log)"
        try:
            handle.seek(0)
            ago = time.time() - float(handle.read() or 0)
            if ago < DUMP_EVERY:
                return f"(not taken: another worker took one {ago:.0f}s ago, it is in engine.log)"
            handle.seek(0)
            handle.truncate()
            handle.write(str(time.time()))
            handle.flush()
            return engine_threads(log)
        finally:
            file_locks.unlock(handle)


def sockets(port: int) -> str:
    """Both ends of every connection on the port, with the receive and send queues (Linux: ss, else /proc)."""
    if sys.platform == "darwin":
        return "(not captured on macOS)"
    if sys.platform == "win32":
        return "(not captured on Windows)"
    if shutil.which("ss"):
        done = subprocess.run(["ss", "-tnpi", f"( sport = :{port} or dport = :{port} )"],
                              capture_output=True, text=True, timeout=5)
        return done.stdout + done.stderr
    lines = []  # tx_queue:rx_queue are hex byte counts, st 01 is ESTABLISHED
    for name in ("tcp", "tcp6"):
        try:
            rows = Path(f"/proc/net/{name}").read_text().splitlines()
        except OSError:
            continue
        lines += [f"/proc/net/{name}: {row}" for row in rows[:1] + [r for r in rows if f":{port:04X} " in r]]
    return "\n".join(lines) or "(no ss and no /proc/net/tcp: not captured)"


def log_end(log: Path) -> str:
    if not log.exists():
        return "none"
    with log.open("rb") as handle:
        handle.seek(max(0, log.stat().st_size - 65_536))
        tail = handle.read().decode(errors="replace").splitlines()[-LOG_LINES:]
    return f"last line written {time.time() - log.stat().st_mtime:.0f}s ago, ends:\n" + "\n".join(tail)


def statement(command, path: str) -> str:
    """The statement without values: some carry them in the text ('create user {...password...}', 'CONTENT {...}')."""
    if path == "/api/v1/server":  # administration commands: the verb and its object only
        return " ".join(str(command).split()[:2])
    return re.sub(r"'[^']*'|\"[^\"]*\"", "?", str(command).split(" CONTENT ")[0])[:500]


def capture(settings, client, method, path, kwargs, started) -> str:
    log = settings.data_dir / "arcade" / "engine.log"
    command = statement((kwargs.get("json") or {}).get("command", ""), path)
    session = f"HTTP transaction session {client.session_id}" if client.session_id else "no HTTP transaction session"
    parts = [f"ENGINE REQUEST PENDING {time.monotonic() - started:.0f}s: {method} {path} {command!r}, {session}, worker pid {os.getpid()}"]
    port = urlparse(settings.arcade_url).port
    for title, take in ((f"sockets on port {port}", lambda: sockets(port)), ("engine.log", lambda: log_end(log)),
                        ("thread dump", lambda: thread_dump(log))):
        try:  # a sick engine may fail the report too: nothing here may replace the request's own outcome
            parts.append(f"{title}: {take()}")
        except Exception as problem:
            parts.append(f"{title}: not captured ({problem!r})")
    return "\n".join(parts)


def _report_stream():
    """Return pytest's stderr stream without writing into Click/Typer CliRunner's captured CLI output."""
    stream = sys.stderr
    if type(stream).__module__.startswith(("click.", "typer.")) and sys.__stderr__ is not None:
        return sys.__stderr__
    return stream


def answers_at_once(settings, wait: float = 2.0) -> float | None:
    """Seconds a NEW connection to the engine needs to get any answer (even a refusal) to a readiness request, or None
    if it gets none in `wait`. Bounded and never raises (#558)."""
    parsed = urlparse(settings.arcade_url)
    connect = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    started = time.monotonic()
    try:
        connection = connect(parsed.hostname, parsed.port, timeout=wait)
        try:
            connection.request("GET", "/api/v1/ready")
            connection.getresponse().read()
        finally:
            connection.close()
    except Exception:
        return None
    return time.monotonic() - started


def saved_threads(log: Path) -> str:
    pid = int(json.loads((log.parent / "process.json").read_text())["pid"])
    cmdline = process_identity.command_line(pid) or []
    if not _matches_engine_state(cmdline, log.parent, exact_flag=True):
        return f"(none taken: process {pid} is not the engine)"
    return jdk_threads(pid, cmdline) or "(no jcmd or jstack found, or it failed: not captured)"


def save_capture(folder: Path, settings, client, method, path, kwargs, seconds, answer) -> str:
    """Write what the engine looked like after a read timeout to the run's artifacts folder; return the file's name (#558).

    The request without values, the probe, the sockets on the engine's port with their queues, the end of engine.log and
    the threads of the engine's own process (jcmd or jstack, 3 s at most, only the process the harness started, found by
    its recorded pid). At most MAX_CAPTURES files a run; every part is taken on its own and a failure only says so."""
    log = settings.data_dir / "arcade" / "engine.log"
    port = urlparse(settings.arcade_url).port
    session = f"HTTP transaction session {client.session_id}" if client.session_id else "no HTTP transaction session"
    parts = [f"READ TIMEOUT after {seconds:.1f}s: {method} {path} "
             f"{statement((kwargs.get('json') or {}).get('command', ''), path)!r}, {session}, worker pid {os.getpid()}",
             "probe: " + (f"a new connection was answered in {answer:.2f}s" if answer is not None
                          else "a new connection was not answered in 2 s")]
    for title, take in ((f"sockets on port {port}", lambda: sockets(port)), ("engine.log", lambda: log_end(log)),
                        ("thread dump", lambda: saved_threads(log))):
        try:
            parts.append(f"{title}: {take()}")
        except Exception as problem:
            parts.append(f"{title}: not captured ({problem!r})")
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, MAX_CAPTURES + 1):
        try:
            handle = (folder / f"read-timeout-{number}.txt").open("x", encoding="utf-8")  # "x": workers share the folder
        except FileExistsError:
            continue
        with handle:
            handle.write("\n".join(parts) + "\n")
        return Path(handle.name).name
    return f"no capture saved: the {MAX_CAPTURES} of this run are already there"


def read_timeout_note(folder: Path, settings, client, method, path, kwargs, seconds) -> str:
    """The line under a request that ended in a read timeout: whether it fits the known engine stall of #558, and the capture."""
    limit = kwargs.get("timeout", REQUEST_TIMEOUT)
    answer = answers_at_once(settings)
    saved = save_capture(folder, settings, client, method, path, kwargs, seconds, answer)
    if answer is None:
        why = "the engine did not answer a new connection either"
    elif not (method == "GET" or path.startswith("/api/v1/query/")):
        why = "it was not a read: a commit that is only slow looks the same"
    elif seconds < 0.9 * limit:
        why = f"it did not wait the client's {limit:g} s"
    else:
        where = " inside an HTTP transaction (the engine drops it: nothing is half-written)" if client.session_id else ""
        return (f"this is the known engine stall of issue 558: a read got no answer in {seconds:.0f} s, the client's limit{where}, "
                f"and a new connection to the engine was answered in {answer:.2f} s. Rerun the job: that is the agreed "
                f"handling for this signature only. Saved: {saved}")
    return (f"NOT the signature of the known engine stall of issue 558 ({why}): do not just rerun, read engine.log and "
            f"the capture. Saved: {saved}")


def note_slow(slow_log: Path, settings, client, method, path, kwargs, started, outcome: str) -> None:
    """Append what a request that took longer than SLOW_AFTER was, and how it ended; the run's summary prints them (#558).

    One short line per request, appended whole by each worker to the run's file: workers share no memory.
    A read timeout also takes the probe and the capture, and carries the line that says what it is."""
    seconds = time.monotonic() - started
    row = {"seconds": round(seconds, 1), "request": f"{method} {path}", "pid": os.getpid(),
           "statement": statement((kwargs.get("json") or {}).get("command", ""), path), "outcome": outcome}
    if outcome == "read timeout":
        folder = Path(os.environ.get(STALL_DIR) or slow_log.parent / "stall-captures")
        row["note"] = read_timeout_note(folder, settings, client, method, path, kwargs, seconds)
    with slow_log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def slow_summary(slow_log: Path) -> list[str]:
    """The lines of the summary section: every request that took longer than SLOW_AFTER, slowest first."""
    try:
        text = slow_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows, skipped = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:  # appends of several workers are not atomic on Windows: skip the one bad line, not the run
            row = json.loads(line)
            row["seconds"], row["outcome"], row["request"], row["statement"], row["pid"]
            rows.append(row)
        except (ValueError, KeyError, TypeError):
            skipped += 1
    rows.sort(key=lambda row: -row["seconds"])
    lines = []
    for row in rows:
        lines.append(f"{row['seconds']:.1f}s {row['outcome']}: {row['request']} {row['statement']!r} (worker pid {row['pid']})")
        if row.get("note"):
            lines.append(f"    {row['note']}")
    return lines + ([f"({skipped} unreadable line(s) of {slow_log.name} skipped)"] if skipped else [])


def watch(settings, original, after: float = STALL_AFTER, slow_log: Path | None = None):
    """Wrap ArcadeClient._request: a timer per request, cancelled and joined when it ends, so no thread outlives it."""
    def request(client, method, path, **kwargs):
        active = target_settings(settings, client)
        record = []
        started = time.monotonic()

        def fire():
            record.append(capture(active, client, method, path, kwargs, started))
            print(record[0], file=_report_stream(), flush=True)  # reaches pytest fd/sys stderr, never CliRunner.output

        timer = threading.Timer(after, fire)
        timer.daemon = True
        timer.start()
        outcome = "failed"
        try:
            response = original(client, method, path, **kwargs)
            outcome = "answered"
        except ArcadeError as exc:
            outcome = "read timeout" if "(ReadTimeout)" in str(exc) else "failed"
            raise
        finally:
            timer.cancel()
            timer.join()
            if slow_log is not None and time.monotonic() - started > SLOW_AFTER:
                try:  # diagnostics never replace the answer or the error of the request
                    note_slow(slow_log, active, client, method, path, kwargs, started, outcome)
                except Exception as problem:
                    print(f"slow request not recorded: {problem!r}", file=_report_stream(), flush=True)
        if record:  # a passing test shows no stderr: a warning reaches the summary
            warnings.warn(
                f"SLOW REQUEST, answered after {time.monotonic() - started:.0f}s, not lost:\n{record[0]}",
                stacklevel=2,
            )
        return response
    return request
