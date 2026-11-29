"""Process control on native Windows: a kill checks who it ends, a job holds the whole tree from the first
instruction, and `engine stop` asks the server to stop first (#487, #517, #521)."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import suppress
from types import SimpleNamespace

import pytest

from cairnmind.pal import process_identity
from cairnmind.pal.process_control import ProcessJob, job_popen_kwargs, terminate_pid
from cairnmind.storage import engine

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects and handles")


def _sleeper():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL)


def _ended(pid, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not process_identity.alive(pid):
            return True
        time.sleep(0.05)
    return False


@windows_only
def test_a_kill_that_is_not_verified_for_the_process_it_holds_ends_nothing():
    bystander = _sleeper()
    try:
        with pytest.raises(ProcessLookupError):
            terminate_pid(bystander.pid, force=True, verify=lambda: False)
        assert process_identity.alive(bystander.pid) and bystander.poll() is None
        terminate_pid(bystander.pid, force=True, verify=lambda: process_identity.command_line(bystander.pid) is not None)
        assert bystander.wait(timeout=10) == 1
    finally:
        bystander.kill()
        bystander.wait()


@windows_only
def test_a_closed_job_never_ends_a_process_by_the_number_it_remembers():
    bystander = _sleeper()
    job = ProcessJob()
    try:
        job.close()
        job._pid = bystander.pid  # what a leader's id becomes once its process is gone and the number is reused
        job.terminate()
        time.sleep(0.3)
        assert bystander.poll() is None and process_identity.alive(bystander.pid)
    finally:
        bystander.kill()
        bystander.wait()


@windows_only
def test_the_job_holds_a_process_before_it_runs_and_ends_the_tree_it_started_at_once(tmp_path):
    marker, child_pid = tmp_path / "ran", tmp_path / "child.pid"
    code = ("import subprocess, sys, time\n"
            f"open({str(marker)!r}, 'w').close()\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            f"open({str(child_pid)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(120)\n")
    job = ProcessJob()
    process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, **job_popen_kwargs())
    try:
        time.sleep(1.0)
        assert not marker.exists(), "the process ran before the job held it"
        job.adopt(process.pid)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not (child_pid.exists() and child_pid.read_text().strip().isdigit()):
            time.sleep(0.05)  # the file exists before the number is written to it
        grandchild = int(child_pid.read_text())
        assert process_identity.alive(grandchild) and job.running() is True
        job.terminate()
        assert _ended(grandchild) and _ended(process.pid)
    finally:
        job.close()
        process.kill()
        process.wait()


@windows_only
def test_a_process_the_job_cannot_hold_is_refused_not_left_outside_it():
    process = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
    process.wait()
    job = ProcessJob()
    try:
        with pytest.raises(OSError, match="job object"):
            job.adopt(process.pid)
    finally:
        job.close()


@windows_only
def test_the_mcp_probe_ends_the_children_of_a_launcher_it_started(tmp_path):
    from cairnmind.mcp.mcp_probe import probe_mcp_stdio

    child_pid = tmp_path / "child.pid"
    code = ("import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            f"open({str(child_pid)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(120)\n")
    result = probe_mcp_stdio(sys.executable, ["-c", code], timeout=8.0)
    assert result["ok"] is False
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (child_pid.exists() and child_pid.read_text().strip().isdigit()):
        time.sleep(0.05)
    assert child_pid.exists(), "the launcher had not started its child before the probe ended it"
    assert _ended(int(child_pid.read_text()))


def test_engine_stop_asks_the_server_to_shut_down_and_forces_only_after_the_wait(tmp_path, monkeypatch):
    asked, killed = [], []

    class _Client:
        def __init__(self, settings):
            pass

        def server_command(self, command):
            asked.append(command)

        def close(self):
            pass

    alive = {"value": True}
    monkeypatch.setattr(engine, "ArcadeClient", _Client)
    monkeypatch.setattr(engine, "WINDOWS_STOP_SECONDS", 0.3)
    monkeypatch.setattr(engine.process_identity, "alive", lambda pid: alive["value"])
    monkeypatch.setattr(engine.process_identity, "command_line", lambda pid: ["java", "com.arcadedb.server.ArcadeDBServer",
                                                                          str(tmp_path)])
    monkeypatch.setattr(engine, "terminate_pid", lambda pid, force=False, verify=None: killed.append((pid, force, verify())))
    settings = SimpleNamespace(arcade_url="http://127.0.0.1:2480")

    alive["value"] = False  # the server closed its databases and left after the command
    engine._stop_windows(settings, 4242, tmp_path)
    assert asked == ["shutdown"] and killed == []

    alive["value"] = True  # one that does not leave is forced, with its identity re-read at the kill
    engine._stop_windows(settings, 4242, tmp_path)
    assert asked == ["shutdown", "shutdown"] and killed == [(4242, True, True)]

    # connect-only: the address is another server's, so no command goes there; the recorded process is ended
    connected = SimpleNamespace(arcade_url="http://127.0.0.1:2480", arcade_connect_url="http://127.0.0.1:2480")
    engine._stop_windows(connected, 4242, tmp_path)
    assert asked == ["shutdown", "shutdown"] and killed[-1] == (4242, True, True)

    # a process alive at the kill whose command line cannot be read is not reported as stopped
    monkeypatch.setattr(engine.process_identity, "command_line", lambda pid: None)
    with pytest.raises(engine.ArcadeError):
        engine._stop_windows(settings, 4242, tmp_path)


@windows_only
@pytest.mark.arcade
def test_a_real_engine_stops_when_asked_and_is_never_ended_by_force(arcade_test_engine, tmp_path, monkeypatch):
    """The server's own shutdown command closes the engine on Windows: no process is ended by TerminateProcess (#517).

    ArcadeDB only: it stops the real engine process, which a SQLite installation does not have."""
    from cairnmind.config import Settings
    from cairnmind.pal import private_files, process_control

    source = engine.runtime_dir(arcade_test_engine[0])
    if not (source / "lib").is_dir():
        pytest.skip("Managed local ArcadeDB runtime not installed (server mode)")
    data_dir = private_files.ensure_private_dir(tmp_path / "asked-engine")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings.load(data_dir, create=True)
    settings.arcade_url = f"http://127.0.0.1:{port}"
    settings.save()
    target = engine.runtime_dir(settings)
    target.parent.mkdir(parents=True, exist_ok=True)
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(target), str(source)], capture_output=True, text=True)
    assert made.returncode == 0, made.stderr
    forced = []
    real = process_control.terminate_pid
    monkeypatch.setattr(engine, "terminate_pid", lambda *a, **k: forced.append(a) or real(*a, **k))
    try:
        assert engine.start_engine(settings)["available"] is True
        pid = int(json.loads((data_dir / "arcade" / "process.json").read_text(encoding="utf-8"))["pid"])
        engine.stop_engine(settings)
        assert not process_identity.alive(pid) and forced == []
        assert engine.engine_status(settings)["available"] is False
    finally:
        with suppress(Exception):
            engine.stop_engine(settings)
        os.rmdir(target)