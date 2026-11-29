"""A request of the test engine that has no answer for a while is recorded while it is still pending (#221)."""
import json
import re
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import stall_watch
from conftest import own_module

from cairnmind.config import Settings
from cairnmind.storage.arcade import ArcadeClient, ArcadeError

# Taken at import, before the session's engine fixture wraps it: a test that counts requests must not meet that wrapper too.
RAW_REQUEST = ArcadeClient._request


def make_client(tmp_path, port=2480, **options):
    settings = Settings(data_dir=tmp_path, arcade_url=f"http://127.0.0.1:{port}", arcade_database="stall_test",
                        arcade_password="synthetic-local-password")
    return settings, ArcadeClient(settings, **options)


def test_a_request_the_server_never_answers_is_captured_with_its_sockets(tmp_path, capsys):
    with socket.socket() as server:  # accepts connections (the kernel does) and never reads or answers
        server.bind(("127.0.0.1", 0))
        server.listen()
        settings, client = make_client(tmp_path, server.getsockname()[1], session_id="TX-42")
        request = stall_watch.watch(settings, ArcadeClient._request, after=0.5)
        started = time.monotonic()
        with pytest.raises(ArcadeError, match="unavailable"):
            request(client, "POST", "/api/v1/query/stall_test", timeout=2.5,
                    json={"language": "sql", "command": "SELECT FROM t WHERE a = :a", "params": {"a": "SECRET-VALUE"}})
        assert time.monotonic() - started > 2  # the capture did not end the request early
    err = capsys.readouterr().err
    assert "ENGINE REQUEST PENDING" in err
    assert "POST /api/v1/query/stall_test" in err and "SELECT FROM t WHERE a = :a" in err
    assert "SECRET-VALUE" not in err
    assert "HTTP transaction session TX-42" in err
    assert "thread dump: not captured" in err  # no engine here: said, not silent
    assert "engine.log: none" in err
    if stall_watch.shutil.which("ss"):  # the server's side holds the unread request
        assert any(int(queue) > 0 for queue in re.findall(r"^ESTAB\s+(\d+)\s", err, re.M))
    client.close()


def test_statements_are_printed_without_values():
    user = 'create user {"name": "cm", "password": "SECRET-PASSWORD", "databases": {}}'
    assert stall_watch.statement(user, "/api/v1/server") == "create user"
    insert = "INSERT INTO notes CONTENT {\"text\": \"SECRET-TEXT\"}"
    assert stall_watch.statement(insert, "/api/v1/command/db") == "INSERT INTO notes"
    assert stall_watch.statement("SELECT FROM t WHERE a = 'SECRET-TEXT' AND b = :b", "/api/v1/query/db") == \
        "SELECT FROM t WHERE a = ? AND b = :b"


@pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="the kernel's socket table is a Linux file")
def test_without_ss_the_proc_table_is_printed(monkeypatch, tmp_path):
    own_module(monkeypatch, stall_watch, "shutil", which=lambda name: None)
    monkeypatch.setattr(stall_watch.sys, "platform", "linux")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        text = stall_watch.sockets(port)
    assert "/proc/net/tcp" in text and f":{port:04X} " in text


def test_macos_says_that_sockets_are_not_captured(monkeypatch):
    monkeypatch.setattr(stall_watch.sys, "platform", "darwin")
    assert "not captured" in stall_watch.sockets(2480)


def test_a_fast_request_records_nothing_and_leaves_no_thread(tmp_path, capsys, recwarn):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"result": []}))
    settings, client = make_client(tmp_path, transport=transport)
    request = stall_watch.watch(settings, ArcadeClient._request, after=0.5)
    threads = threading.active_count()
    assert request(client, "GET", "/api/v1/databases").status_code == 200
    assert threading.active_count() == threads
    time.sleep(0.8)  # past the stall time: a cancelled watch must not fire
    assert capsys.readouterr().err == ""
    assert not recwarn.list


def test_a_late_answer_is_marked_as_a_slow_request(tmp_path, capsys):
    def slow(request):
        time.sleep(1)
        return httpx.Response(200, json={"result": []})

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(slow))
    request = stall_watch.watch(settings, ArcadeClient._request, after=0.3)
    with pytest.warns(UserWarning, match="SLOW REQUEST, answered after") as seen:
        assert request(client, "GET", "/api/v1/databases").status_code == 200
    assert "GET /api/v1/databases" in str(seen[0].message)
    assert "ENGINE REQUEST PENDING" in capsys.readouterr().err


def test_one_thread_dump_for_requests_that_stall_together(tmp_path, monkeypatch):
    taken = []
    monkeypatch.setattr(stall_watch, "engine_threads", lambda log: taken.append(log) or "THREADS")
    log = tmp_path / "engine.log"
    assert stall_watch.thread_dump(log) == "THREADS"
    assert "not taken" in stall_watch.thread_dump(log)  # a second worker, a moment later
    assert len(taken) == 1


def test_late_answer_inside_clirunner_does_not_corrupt_json_output(tmp_path):
    import typer
    from typer.testing import CliRunner

    def slow(request):
        time.sleep(0.35)
        return httpx.Response(200, json={"result": []})

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(slow))
    request = stall_watch.watch(settings, ArcadeClient._request, after=0.1)
    app = typer.Typer()

    @app.command()
    def cmd():
        request(client, "GET", "/api/v1/databases")
        print(json.dumps({"ok": True}))

    with pytest.warns(UserWarning, match="SLOW REQUEST"):
        result = CliRunner().invoke(app)
    assert result.exit_code == 0
    assert json.loads(result.output) == {"ok": True}


def test_a_request_over_the_limit_is_named_in_the_summary_answered_or_not(tmp_path, monkeypatch):
    monkeypatch.setattr(stall_watch, "SLOW_AFTER", 0.2)
    answers = iter([0.4, 0.0, 0.4])

    def handler(request):
        time.sleep(next(answers))
        if request.url.path.endswith("/broken"):
            return httpx.Response(500, json={"error": "no"})
        return httpx.Response(200, json={"result": []})

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    slow_log = tmp_path / "slow-requests.jsonl"
    request = stall_watch.watch(settings, RAW_REQUEST, after=60, slow_log=slow_log)
    sql = {"json": {"language": "sql", "command": "SELECT FROM t WHERE a = 'SECRET-VALUE'"}}
    assert request(client, "POST", "/api/v1/query/stall_test", **sql).status_code == 200  # slow, answered
    assert request(client, "GET", "/api/v1/databases").status_code == 200  # fast: not named
    with pytest.raises(ArcadeError):
        request(client, "POST", "/api/v1/command/broken", **sql)  # slow, failed
    lines = stall_watch.slow_summary(slow_log)
    assert len(lines) == 2
    assert "answered: POST /api/v1/query/stall_test 'SELECT FROM t WHERE a = ?'" in "\n".join(lines)
    assert "failed: POST /api/v1/command/broken" in "\n".join(lines)
    assert "SECRET-VALUE" not in "\n".join(lines)
    assert stall_watch.slow_summary(tmp_path / "none.jsonl") == []  # a run without a slow request prints nothing


def test_the_controller_prints_the_slow_requests_of_the_run(tmp_path):
    import conftest

    class Factory:
        def getbasetemp(self):
            return tmp_path

    class Config:
        _tmp_path_factory = Factory()

    class Reporter:
        def __init__(self):
            self.written = []

        def section(self, title):
            self.written.append(title)

        def write_line(self, line):
            self.written.append(line)

    row = {"seconds": 31.0, "request": "POST /api/v1/query/db", "pid": 7, "statement": "SELECT 1", "outcome": "failed"}
    (tmp_path / conftest.SLOW_REQUESTS).write_text(json.dumps(row) + "\n", encoding="utf-8")
    reporter = Reporter()
    conftest.pytest_terminal_summary(reporter, Config())
    assert "more than 10 s" in reporter.written[0]
    assert reporter.written[1] == "31.0s failed: POST /api/v1/query/db 'SELECT 1' (worker pid 7)"
    (tmp_path / conftest.SLOW_REQUESTS).unlink()
    quiet = Reporter()
    conftest.pytest_terminal_summary(quiet, Config())
    assert quiet.written == []


def lost_read_client(tmp_path, monkeypatch, stalls_on):
    """A stand-in engine that never answers the first request to a path ending in `stalls_on`, then answers."""
    import conftest
    monkeypatch.setattr(stall_watch, "STALL_AFTER", 0.2)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith(stalls_on) and calls.count(request.url.path) == 1:
            time.sleep(0.4)
            raise httpx.ReadTimeout("no answer")
        return httpx.Response(200, json={"result": []})

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    return calls, client, conftest.explained_when_unavailable(settings, RAW_REQUEST)


def test_a_read_the_engine_never_answered_is_sent_once_more_and_the_run_says_so(tmp_path, monkeypatch):
    calls, client, request = lost_read_client(tmp_path, monkeypatch, "/query/stall_test")
    sql = {"json": {"language": "sql", "command": "SELECT FROM t WHERE a = 'SECRET-VALUE'"}}
    with pytest.warns(UserWarning, match="ENGINE LOST A READ: no answer for") as seen:
        assert request(client, "POST", "/api/v1/query/stall_test", **sql).status_code == 200
    assert "SELECT FROM t WHERE a = ?" in str(seen[0].message) and "SECRET-VALUE" not in str(seen[0].message)
    assert calls.count("/api/v1/query/stall_test") == 2  # sent once more, not twice more


def test_a_write_or_a_quick_failure_is_never_sent_again(tmp_path, monkeypatch):
    calls, client, request = lost_read_client(tmp_path, monkeypatch, "/command/stall_test")
    with pytest.raises(ArcadeError, match="ReadTimeout"):
        request(client, "POST", "/api/v1/command/stall_test", json={"language": "sql", "command": "INSERT INTO t"})
    assert calls.count("/api/v1/command/stall_test") == 1  # the engine may have applied it
    monkeypatch.setattr(stall_watch, "STALL_AFTER", 5)  # a failure that came at once says nothing about a lost read
    calls.clear()
    with pytest.raises(ArcadeError, match="ReadTimeout"):
        request(client, "GET", "/api/v1/command/stall_test")
    assert calls.count("/api/v1/command/stall_test") == 1


def test_a_read_inside_a_session_is_never_sent_again(tmp_path, monkeypatch):
    calls, client, request = lost_read_client(tmp_path, monkeypatch, "/query/stall_test")
    client.session_id = "AS-1"  # the engine drops an idle transaction: a second try would meet a misleading 404
    with pytest.raises(ArcadeError, match="ReadTimeout"):
        request(client, "POST", "/api/v1/query/stall_test", json={"language": "sql", "command": "SELECT 1"})
    assert calls.count("/api/v1/query/stall_test") == 1


def test_one_bad_line_or_a_failing_log_changes_neither_the_summary_nor_the_request(tmp_path, monkeypatch):
    log = tmp_path / "slow-requests.jsonl"
    row = {"seconds": 12.0, "request": "GET /x", "pid": 1, "statement": "", "outcome": "answered"}
    log.write_text(json.dumps(row) + '\n{"seconds": 3\ngarbage\n', encoding="utf-8")
    lines = stall_watch.slow_summary(log)
    assert lines[0].startswith("12.0s answered: GET /x") and "2 unreadable" in lines[1]
    monkeypatch.setattr(stall_watch, "SLOW_AFTER", 0.0)
    settings, client = make_client(tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"result": []})))
    request = stall_watch.watch(settings, RAW_REQUEST, after=60, slow_log=tmp_path)  # a directory: appending fails
    assert request(client, "GET", "/api/v1/databases").status_code == 200


def test_a_read_that_stalls_again_fails_after_one_more_try(tmp_path, monkeypatch):
    import conftest
    monkeypatch.setattr(stall_watch, "STALL_AFTER", 0.2)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        time.sleep(0.4)
        raise httpx.ReadTimeout("no answer")

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    request = conftest.explained_when_unavailable(settings, RAW_REQUEST)
    with pytest.warns(UserWarning, match="ENGINE LOST A READ"), pytest.raises(ArcadeError, match="ReadTimeout"):
        request(client, "GET", "/api/v1/databases")
    assert calls.count("/api/v1/databases") == 2  # the first try and one more, not a third
