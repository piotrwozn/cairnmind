"""A command does not start a second service beside one that is running but slow to answer, and says `Started` only
for a service its own process brought up (#602). The services here are real processes that hold service.lock
(tests/service_standin.py), so the lock is held across processes as it is on every platform."""
from __future__ import annotations

import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import typer
from conftest import own_module

from cairnmind.cli_cmds import io as cio
from cairnmind.cli_cmds import service_version, upgrade_mark
from cairnmind.config import Settings

STANDIN = str(Path(__file__).with_name("service_standin.py"))


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.delenv("CAIRNMIND_PORT", raising=False)
    monkeypatch.setattr(upgrade_mark, "refusal", lambda: None)  # the person's own installer mark is not read
    for name in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    found = Settings.load(tmp_path / "data", create=True)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        found.port = probe.getsockname()[1]
    found.save()
    return Settings.load(found.data_dir, create=False)


@pytest.fixture
def processes():
    started = []
    yield started
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait(10)
        if process.stdout:
            process.stdout.close()


def standin(processes, settings, mode, seconds=0.0):
    process = subprocess.Popen([sys.executable, STANDIN, str(settings.data_dir), mode, str(seconds)],
                               stdout=subprocess.PIPE, text=True)
    processes.append(process)
    assert process.stdout.readline().strip() == "READY"
    return process


def spawns(monkeypatch, processes, *, as_serve=None):
    """Record every start of `serve`; run the stand-in in its place when `as_serve` says how, else a start that
    must not happen fails."""
    commands = []

    def popen(command, *args, **kwargs):
        commands.append(command)
        if as_serve is None:
            raise AssertionError("a second service was started")
        settings, seconds = as_serve
        process = subprocess.Popen([sys.executable, STANDIN, str(settings.data_dir), "serve", str(seconds)],
                                   *args, **kwargs)
        processes.append(process)
        return process

    own_module(monkeypatch, cio, "subprocess", Popen=popen)
    return commands


def announced(capsys):
    captured = capsys.readouterr()
    assert captured.out == ""  # a command whose standard output is JSON gets nothing else there
    return captured.err


def test_a_late_health_answer_starts_no_second_service_and_says_nothing(settings, processes, monkeypatch, capsys):
    standin(processes, settings, "late", 1.2)  # every other probe takes longer than the 0.7 s a command gives one
    commands = spawns(monkeypatch, processes)
    for _ in range(6):
        cio._ensure_service_or_refuse(settings)
    assert commands == []
    assert "Started" not in announced(capsys)


def test_a_stopped_data_directory_is_started_once_and_said_once(settings, processes, monkeypatch, capsys):
    commands = spawns(monkeypatch, processes, as_serve=(settings, 0.3))
    assert not cio.service_lock_held(settings)
    cio._ensure_service_or_refuse(settings)
    assert len(commands) == 1 and cio.service_lock_held(settings)
    cio._ensure_service_or_refuse(settings)  # now it runs: used, not started again
    assert len(commands) == 1
    assert announced(capsys).count("Started the Cairnmind service") == 1


def test_a_lock_held_by_a_dead_process_is_taken_over(settings, processes, monkeypatch, capsys):
    standin(processes, settings, "mute").kill()
    processes[0].wait(10)
    # Windows gives up a dead process's lock a moment after it ends: the command's wait sees it go and then starts.
    commands = spawns(monkeypatch, processes, as_serve=(settings, 0.3))
    cio._ensure_service_or_refuse(settings)
    assert len(commands) == 1
    assert announced(capsys).count("Started the Cairnmind service") == 1


def test_a_live_process_that_never_answers_is_waited_for_then_named_and_no_second_is_started(
        settings, processes, monkeypatch, capsys):
    standin(processes, settings, "mute")
    commands = spawns(monkeypatch, processes)
    monkeypatch.setattr(cio, "_START_WAIT", 2)
    with pytest.raises(cio.ServiceDidNotStart) as refused:
        cio.ensure_service(settings)
    sentence = refused.value.args[0]
    assert isinstance(sentence, service_version.Sentence) and sentence.template == service_version.SERVICE_SILENT
    assert str(settings.data_dir / "service.lock") in sentence and "no second service was started" in sentence
    assert service_version.SERVICE_SILENT in service_version.MESSAGES  # and its Polish
    assert commands == []
    with pytest.raises(typer.Exit):  # the command line says it as a refusal, on standard error only
        cio._ensure_service_or_refuse(settings)
    captured = capsys.readouterr()
    assert captured.out == "" and "no second service was started" in captured.err


def test_stop_does_not_call_a_running_but_silent_service_not_running(settings, processes, monkeypatch):
    from typer.testing import CliRunner

    from cairnmind import cli
    standin(processes, settings, "mute")
    monkeypatch.setattr(cio, "_START_WAIT", 2)
    result = CliRunner().invoke(cli.app, ["--data-dir", str(settings.data_dir), "stop"])
    assert result.exit_code == 2 and "was not running" not in result.output
    assert "no second service was started" in result.stderr and result.stdout == ""


def test_two_commands_at_once_on_a_stopped_data_directory_bring_up_one_service(
        settings, processes, monkeypatch, capsys):
    commands = spawns(monkeypatch, processes, as_serve=(settings, 1.0))
    results, errors = [], []

    def command():
        try:
            results.append(cio.ensure_service(settings))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=command) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(90)
    assert errors == []
    assert sorted(results) == [False, True]  # one started the service that serves; the other found it
    assert 1 <= len(commands) <= 2 and cio.service_lock_held(settings)
    running = [process for process in processes if process.poll() is None]
    assert len(running) == 1  # the start that lost the race ended on the lock


def test_a_start_that_lost_the_lock_to_another_starter_does_not_say_started(settings, processes, monkeypatch, capsys):
    standin(processes, settings, "serve", 1.0)  # another command's service, still starting: the lock is held
    commands = spawns(monkeypatch, processes, as_serve=(settings, 0.0))
    monkeypatch.setattr(cio, "wait_for_running_service", lambda settings: False)  # as if the lock were taken just after
    cio._ensure_service_or_refuse(settings)
    assert len(commands) == 1
    assert "Started" not in announced(capsys)
