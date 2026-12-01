"""A command does not start a second service beside one that is running but slow to answer, and says `Started` only
for a service its own process brought up (#602). The services here are real processes that hold service.lock
(tests/service_standin.py), so the lock is held across processes as it is on every platform."""
from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import typer
from conftest import own_module
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.cli_cmds import index_mark, service_version, upgrade_mark
from cairnmind.cli_cmds import io as cio
from cairnmind.config import Settings
from cairnmind.terminal.terminal_i18n import tr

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
    from cairnmind.terminal import setup_mark
    extra = [setup_mark.MODULE] if mode == "setup" else []  # the mark names its process by what it runs
    process = subprocess.Popen([sys.executable, STANDIN, str(settings.data_dir), mode, str(seconds), *extra],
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


@pytest.fixture
def builder(processes, settings):
    """A living process that is cairnmind by its command line, with the mark of an index build written for it."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "cairnmind"])
    processes.append(process)
    index_mark.mark_path(settings.data_dir).write_text(f"{process.pid}\n")
    return process


def test_a_service_building_a_lookup_index_is_named_so_not_called_silent_and_no_second_is_started(
        settings, processes, builder, monkeypatch):
    standin(processes, settings, "mute")  # holds service.lock and does not listen yet, as a service that builds an index
    commands = spawns(monkeypatch, processes)
    monkeypatch.setattr(cio, "_START_WAIT", 1)
    with pytest.raises(cio.ServiceSilent) as refused:
        cio.ensure_service(settings)
    sentence = refused.value.args[0]
    assert sentence.template == index_mark.REFUSED and sentence.values == {"pid": builder.pid}  # the workspace translates it
    assert "did not answer" not in sentence and "was not run" in sentence and "Run it again" in sentence
    assert "indeksu" in tr(sentence.template, "pl", **sentence.values)
    assert commands == []


def test_a_stale_mark_of_a_build_that_is_gone_leaves_the_silent_sentence(settings, processes, builder, monkeypatch):
    builder.kill()
    builder.wait(10)
    standin(processes, settings, "mute")
    monkeypatch.setattr(cio, "_START_WAIT", 1)
    with pytest.raises(cio.ServiceSilent) as refused:
        cio.ensure_service(settings)
    assert refused.value.args[0].template == service_version.SERVICE_SILENT


def test_stop_during_a_lookup_index_build_does_not_say_not_running(settings, processes, builder, monkeypatch):
    standin(processes, settings, "mute")
    monkeypatch.setattr(cio, "_START_WAIT", 1)
    result = CliRunner().invoke(cli.app, ["--data-dir", str(settings.data_dir), "stop"])
    assert result.exit_code == 2 and "was not running" not in result.output
    assert f"process {builder.pid}" in result.stderr and "Run it again" in result.stderr


def test_the_mcp_bridge_adds_the_retry_advice_to_a_build_that_began_during_the_wait(settings, builder, monkeypatch):
    from cairnmind.mcp import mcp_server

    mark = index_mark.mark_path(settings.data_dir)
    mark.unlink()  # the check before the start finds no build; one begins while the start waits

    def silent(_):
        mark.write_text(f"{builder.pid}\n")
        raise cio.ServiceSilent(index_mark.note(settings.data_dir, index_mark.REFUSED))

    monkeypatch.setattr(cli, "ensure_service", silent)
    with pytest.raises(RuntimeError) as refused:
        mcp_server.start_service(settings)
    assert str(refused.value) == index_mark.BRIDGE_INDEX.format(reason=index_mark.note(settings.data_dir))

def test_stop_does_not_call_a_running_but_silent_service_not_running(settings, processes, monkeypatch):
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


def test_a_service_whose_every_answer_is_late_is_used_not_refused(settings, processes, monkeypatch):
    standin(processes, settings, "slow", 1.2)  # no answer ever comes within the first probe's 0.7 s
    commands = spawns(monkeypatch, processes)
    assert cio.ensure_service(settings) is False
    assert commands == []


def test_a_change_of_setup_that_holds_the_lock_keeps_its_own_refusal_at_once(settings, processes, monkeypatch):
    from cairnmind.mcp import mcp_server
    from cairnmind.terminal import setup_mark
    standin(processes, settings, "setup")
    commands = spawns(monkeypatch, processes)
    began = time.monotonic()
    with pytest.raises(cio.SetupInProgress):
        cio.ensure_service(settings)
    with pytest.raises(RuntimeError) as bridge:
        mcp_server.start_service(settings)
    assert str(bridge.value).startswith(setup_mark.refusal(settings.data_dir).split(" (process")[0])
    assert "Call the tool again when the change has finished" in str(bridge.value)
    result = CliRunner().invoke(cli.app, ["--data-dir", str(settings.data_dir), "stop"])  # as before: not running
    assert result.exit_code == 0 and "The service is not running" in result.output
    assert commands == [] and time.monotonic() - began < 20  # not the 60 s of a wait


def test_a_lock_held_by_a_restore_is_not_called_a_running_service(settings, processes, monkeypatch):
    from cairnmind.mcp import mcp_server
    standin(processes, settings, "hold")
    commands = spawns(monkeypatch, processes)
    began = time.monotonic()
    result = CliRunner().invoke(cli.app, ["--data-dir", str(settings.data_dir), "stop"])
    assert result.exit_code == 0 and "The service is not running" in result.output
    assert time.monotonic() - began < 20  # nothing listens: it is not waited for as a slow service is
    monkeypatch.setattr(cio, "_START_WAIT", 1)
    with pytest.raises(cio.ServiceSilent) as refused:
        cio.ensure_service(settings)
    assert "is running or starting" not in refused.value.args[0] and "restore" in refused.value.args[0]
    with pytest.raises(RuntimeError) as bridge:  # the client gets that sentence, not "not running ... serve"
        mcp_server.start_service(settings)
    assert str(bridge.value) == refused.value.args[0] and "not running" not in str(bridge.value)
    assert commands == []


def test_engine_stop_does_not_stop_the_engine_beneath_a_service_that_holds_the_lock(settings, processes):
    standin(processes, settings, "mute")  # a service that does not answer in time
    result = CliRunner().invoke(cli.app, ["--data-dir", str(settings.data_dir), "engine", "stop"])
    assert result.exit_code == 2 and "Run cairnmind stop first" in result.stderr


def test_a_port_taken_on_windows_is_told_from_the_systems_words(tmp_path):
    log = tmp_path / "service.log"
    log.write_bytes(b"old\n[WinError 10048] Only one usage of each socket address (protocol/network address/port)")
    assert cio._bind_failed(log, 4) and not cio._bind_failed(log, len(log.read_bytes()))
