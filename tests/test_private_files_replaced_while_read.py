"""A private file that is replaced while another process reads it is read whole and judged private (#589).

On Windows the access list was judged through the file's name after it was opened; a replace in between made
the name another file and the user's own state was refused as "not private". Each kind of private file the
product replaces and reads is hammered here: a writer replaces it in a loop, a reader reads it, and a read
either returns a whole file or fails for a real reason; there is none here.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from cairnmind.agents import answer_log, api_runtime, client_runtime
from cairnmind.agents.api_credentials import CredentialStore
from cairnmind.config import Settings
from cairnmind.pal import private_files
from cairnmind.pal.private_files import ensure_private_dir, write_durable_private
from cairnmind.storage.database_credentials import read_private_file
from cairnmind.terminal.cockpit_state import _atomic
from cairnmind.terminal.workspace_state import WorkspaceState

REPLACES = 150


def _workspace(tmp_path):
    state = WorkspaceState(SimpleNamespace(data_dir=tmp_path / "data"))
    ensure_private_dir(state.directory.parent)
    ensure_private_dir(state.directory)
    _atomic(state.path, {**state.defaults(), "revision": 1})

    def write(n):
        _atomic(state.path, {**state.defaults(), "revision": n + 1, "last_error": f"n{n}"})

    return write, lambda: state.read()["revision"] >= 1


def _credentials(tmp_path):
    store = CredentialStore(Settings(data_dir=tmp_path / "data"))
    store._directory(create=True)
    store._write({"profile": "key-0"})
    return (lambda n: store._write({"profile": f"key-{n}"})), lambda: store._read()["profile"].startswith("key-")


def _registry(tmp_path):
    runtime = client_runtime.NativeRuntime(Settings(data_dir=tmp_path / "data"))
    ensure_private_dir(runtime.directory)
    runtime._save([])
    return (lambda n: runtime._save([{"id": f"run{n}"}])), lambda: isinstance(runtime._read(), list)


def _answers(tmp_path):
    folder = tmp_path / "answers"
    ensure_private_dir(folder)
    answer_log._rewrite(folder, [b'{"n": 0}\n'])
    return (lambda n: answer_log._rewrite(folder, [b'{"n": %d}\n' % n])), \
        lambda: answer_log._read_file(folder / "answers.jsonl").endswith(b"}\n")


def _agent_configuration(tmp_path):
    path = tmp_path / "agent.json"
    write_durable_private(path, json.dumps({"n": 0}))
    return (lambda n: write_durable_private(path, json.dumps({"n": n}))), lambda: "n" in api_runtime._read_private(path)


def _password_file(tmp_path):
    path = tmp_path / "password"
    write_durable_private(path, "secret-0\n")
    return (lambda n: write_durable_private(path, f"secret-{n}\n")), \
        lambda: read_private_file(str(path), "arcade_password_file").startswith("secret-")


KINDS = {"workspace state": _workspace, "credential store": _credentials, "native run registry": _registry,
         "answer log": _answers, "agent configuration": _agent_configuration, "password file": _password_file}


@pytest.mark.parametrize("kind", list(KINDS))
def test_a_reader_never_meets_a_replaced_private_file_as_not_private_or_not_whole(tmp_path, kind):
    write, read = KINDS[kind](tmp_path)
    failures, reads, writing = [], [0], threading.Event()
    writing.set()

    def hammer():
        try:
            for n in range(1, REPLACES + 1):
                write(n)
        except Exception as error:  # noqa: BLE001
            failures.append(("writer", error))
        finally:
            writing.clear()

    writer = threading.Thread(target=hammer)
    writer.start()
    while (writing.is_set() or reads[0] < 20) and not failures:
        try:
            assert read()
        except Exception as error:  # noqa: BLE001
            failures.append(("reader", error))
        reads[0] += 1
    writer.join(timeout=60)
    assert failures == [], failures[:3]


def _make_readable_by_everyone(path):
    if private_files.IS_WINDOWS:
        from test_windows_private_files import _apply_sddl
        _apply_sddl(path, f"D:P(A;;FA;;;{private_files.current_user_sid()})(A;;FR;;;WD)")
    else:
        os.chmod(path, 0o644)


def test_a_state_file_that_really_is_not_private_is_still_refused_at_once(tmp_path):
    state = WorkspaceState(SimpleNamespace(data_dir=tmp_path / "data"))
    ensure_private_dir(state.directory.parent)
    ensure_private_dir(state.directory)
    _atomic(state.path, {**state.defaults(), "revision": 1})
    assert state.read()["revision"] == 1
    _make_readable_by_everyone(state.path)
    with pytest.raises(ValueError, match="private file of the user"):
        state.read()


def test_the_file_that_was_opened_is_judged_not_the_name_it_had(tmp_path):
    opened, other = tmp_path / "opened", tmp_path / "other"
    for path in (opened, other):
        write_durable_private(path, "x")
    fd = private_files.open_no_follow(opened, os.O_RDONLY, private_on_create=False)
    try:
        info = os.fstat(fd)
        _make_readable_by_everyone(other)
        private_files.atomic_replace(other, opened)  # the name now holds a file that is not private
        assert private_files.is_private_stat(info, opened, fd=fd)  # the opened one still is
        if private_files.IS_WINDOWS:  # POSIX judges the stat of the descriptor either way
            assert not private_files.is_private_stat(info, opened)  # judged by the name, it is not
    finally:
        os.close(fd)


def test_a_file_that_is_really_missing_is_still_an_honest_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        private_files.open_no_follow(tmp_path / "missing", os.O_RDONLY, private_on_create=False)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows shows a replaced name as missing")  # runs there
def test_a_name_that_is_missing_for_a_moment_is_waited_for(tmp_path, monkeypatch):
    from conftest import own_time

    path, away = tmp_path / "file", tmp_path / "away"
    write_durable_private(path, "x")
    os.rename(path, away)
    waited = []

    def restore_on_second_wait(delay):
        waited.append(delay)
        if len(waited) == 2:
            os.rename(away, path)

    own_time(monkeypatch, private_files, sleep=restore_on_second_wait)
    os.close(private_files.open_no_follow(path, os.O_RDONLY, private_on_create=False))
    assert waited == [0.001, 0.002]


def test_a_copilot_receipt_replaced_while_read_is_judged_through_its_handle(tmp_path):
    from cairnmind.agents import copilot_adapter

    settings = SimpleNamespace(data_dir=tmp_path / "data")
    root = copilot_adapter._runtime_root(settings)
    with pytest.raises(copilot_adapter.CopilotError, match="copilot_runtime_missing"):
        copilot_adapter._runtime_path(settings)
    root.mkdir(parents=True)
    receipt = root / "receipt.json"
    write_durable_private(receipt, '{"sdk_version": "other"}')
    stop, seen = threading.Event(), set()

    def replace():
        while not stop.is_set():
            write_durable_private(root / "next", '{"sdk_version": "other"}')
            private_files.atomic_replace(root / "next", receipt)

    writer = threading.Thread(target=replace)
    writer.start()
    try:
        for _ in range(300):
            try:
                copilot_adapter._runtime_path(settings)
            except copilot_adapter.CopilotError as error:
                seen.add(str(error))
    finally:
        stop.set()
        writer.join()
    assert {text.split(":")[0] for text in seen} == {"copilot_runtime_invalid"}  # the content is wrong on purpose; never missing, never unreadable
