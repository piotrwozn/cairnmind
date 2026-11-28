"""The kill log: one line per forced termination, only when CAIRNMIND_KILL_LOG names a file (#487)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager

from cairnmind.pal import kill_log, process_control, process_identity

SLEEP = "import time; time.sleep(60)"


@contextmanager
def sleeper(*extra: str):
    process = subprocess.Popen([sys.executable, "-c", SLEEP, *extra], stdin=subprocess.DEVNULL)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_process_the_test_killed_has_its_line(tmp_path, monkeypatch):
    log = tmp_path / "kill.jsonl"
    monkeypatch.setenv(kill_log.ENV, str(log))
    with sleeper("one", "two", "LATE") as process:
        birth = process_identity.start(process.pid)
        assert birth is not None
        process_control.terminate_pid(process.pid, force=True)
        process.wait(timeout=10)
    (line,) = lines(log)
    assert line["pid"] == process.pid and line["start"] == birth and line["caller"] == os.getpid()
    assert "terminate_pid" in line["site"] and "test_kill_log.py" in line["site"]
    # The executable and its first arguments only.
    assert line["command"].startswith(sys.executable) and "one" in line["command"] and "LATE" not in line["command"]
    assert len(line["time"]) == 24


def test_nothing_is_written_without_the_variable(tmp_path, monkeypatch):
    monkeypatch.delenv(kill_log.ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    with sleeper() as process:
        process_control.terminate_pid(process.pid, force=True)
        process.wait(timeout=10)
    assert list(tmp_path.iterdir()) == []


def test_a_target_that_vanished_before_the_read_still_has_a_line(tmp_path, monkeypatch):
    log = tmp_path / "kill.jsonl"
    monkeypatch.setenv(kill_log.ENV, str(log))
    with sleeper() as process:
        process.kill()
        process.wait()
        kill_log.record(process.pid)
    (line,) = lines(log)
    assert line["pid"] == process.pid and line["start"] is None and line["command"] is None


def test_a_log_that_cannot_be_written_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv(kill_log.ENV, str(tmp_path / "missing" / "kill.jsonl"))
    kill_log.record(os.getpid())


def test_a_known_secret_shape_in_the_kept_arguments_is_replaced(tmp_path, monkeypatch):
    log = tmp_path / "kill.jsonl"
    monkeypatch.setenv(kill_log.ENV, str(log))
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    with sleeper(secret) as process:
        kill_log.record(process.pid)
    assert secret not in log.read_text(encoding="utf-8")
