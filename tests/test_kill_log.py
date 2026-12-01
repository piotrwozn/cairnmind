"""The kill log: one line per forced termination, only when CAIRNMIND_KILL_LOG names a file (#487)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager

from cairnmind.pal import kill_log, process_control, process_identity

SLEEP = "import sys, time; sys.stdout.buffer.write(b'!'); sys.stdout.flush(); time.sleep(60)"


@contextmanager
def sleeper(*extra: str):
    process = subprocess.Popen(
        [sys.executable, "-c", SLEEP, *extra],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.read(1) == b"!"
        yield process
    finally:
        if process.stdout is not None:
            process.stdout.close()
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
    monkeypatch.delenv("DEVBRAIN_KILL_LOG", raising=False)
    monkeypatch.chdir(tmp_path)

    def read(*_args):
        raise AssertionError("the target was read although no log is named")

    monkeypatch.setattr(process_identity, "start", read)
    monkeypatch.setattr(process_identity, "command_line", read)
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
    assert line["pid"] == process.pid
    if sys.platform != "win32":  # Windows keeps an ended process readable while the test holds its handle
        assert line["start"] is None and line["command"] is None


def test_a_log_that_cannot_be_written_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv(kill_log.ENV, str(tmp_path / "missing" / "kill.jsonl"))
    kill_log.record(os.getpid())


def test_an_argument_that_could_hold_a_secret_is_dropped(tmp_path, monkeypatch):
    log = tmp_path / "kill.jsonl"
    monkeypatch.setenv(kill_log.ENV, str(log))
    secrets = ["ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", "https://bob:S3cretPw@example.com/r.git", "password=Sup3r", "-pSecret", "user:pw"]
    for secret in secrets:
        with sleeper(secret) as process:
            kill_log.record(process.pid)
    text = log.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in text
    # python -c <script> <secret>: the script and the secret are both replaced.
    assert all(line["command"].endswith(" -c ? ?") for line in lines(log))


def test_the_log_is_private_and_the_other_spelling_names_it_too(tmp_path, monkeypatch):
    log = tmp_path / "kill.jsonl"
    monkeypatch.delenv(kill_log.ENV, raising=False)
    monkeypatch.setenv("DEVBRAIN_KILL_LOG", str(log))
    kill_log.record(os.getpid())
    assert len(lines(log)) == 1
    if os.name == "posix":
        assert log.stat().st_mode & 0o077 == 0
