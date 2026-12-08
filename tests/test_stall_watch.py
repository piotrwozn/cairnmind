"""A request of the test engine that has no answer for a while is recorded while it is still pending (#221)."""
import contextlib
import gc
import http.server
import json
import re
import socket
import threading
import time
import warnings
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


def _unexpected_stall_warnings(recorded: list[warnings.WarningMessage]) -> list[str]:
    """Return non-ResourceWarning warnings; asynchronous GC on shared xdist workers emits unrelated ResourceWarnings."""
    return [
        f"{item.category.__name__}: {item.message}"
        for item in recorded
        if not issubclass(item.category, ResourceWarning)
    ]


def test_a_fast_request_records_nothing_and_leaves_no_thread(tmp_path, capsys, recwarn):
    gc.collect()
    recwarn.clear()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"result": []}))
    settings, client = make_client(tmp_path, transport=transport)
    try:
        request = stall_watch.watch(settings, ArcadeClient._request, after=0.5)
        threads = threading.active_count()
        assert request(client, "GET", "/api/v1/databases").status_code == 200
        assert threading.active_count() == threads
        time.sleep(0.8)  # past the stall time: a cancelled watch must not fire
        assert capsys.readouterr().err == ""
        assert not _unexpected_stall_warnings(recwarn.list)
    finally:
        client.close()


def test_fast_request_warning_filter_ignores_gc_resource_warnings(recwarn):
    warnings.warn("unclosed socket from unrelated worker test", ResourceWarning, stacklevel=1)
    assert not _unexpected_stall_warnings(recwarn.list)
    warnings.warn("SLOW REQUEST, answered after 1s", UserWarning, stacklevel=1)
    unexpected = _unexpected_stall_warnings(recwarn.list)
    assert len(unexpected) == 1 and "SLOW REQUEST" in unexpected[0]


def answers_after_the_capture(monkeypatch):
    """A mock handler that answers only once the stall capture has begun, so the order is forced, not timed (#603)."""
    taken = threading.Event()
    real = stall_watch.capture
    monkeypatch.setattr(stall_watch, "capture", lambda *args: taken.set() or real(*args))

    def slow(request):
        assert taken.wait(10), "the stall timer never fired while the request was pending"
        return httpx.Response(200, json={"result": []})
    return slow


def test_a_late_answer_is_marked_as_a_slow_request(tmp_path, capsys, monkeypatch):
    slow = answers_after_the_capture(monkeypatch)

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(slow))
    try:
        request = stall_watch.watch(settings, ArcadeClient._request, after=0.3)
        with pytest.warns(UserWarning, match="SLOW REQUEST, answered after") as seen:
            assert request(client, "GET", "/api/v1/databases").status_code == 200
        assert "GET /api/v1/databases" in str(seen[0].message)
        assert "ENGINE REQUEST PENDING" in capsys.readouterr().err
    finally:
        client.close()


def test_one_thread_dump_for_requests_that_stall_together(tmp_path, monkeypatch):
    taken = []
    monkeypatch.setattr(stall_watch, "engine_threads", lambda log: taken.append(log) or "THREADS")
    log = tmp_path / "engine.log"
    assert stall_watch.thread_dump(log) == "THREADS"
    assert "not taken" in stall_watch.thread_dump(log)  # a second worker, a moment later
    assert len(taken) == 1


def test_late_answer_inside_clirunner_does_not_corrupt_json_output(tmp_path, monkeypatch):
    import typer
    from typer.testing import CliRunner

    slow = answers_after_the_capture(monkeypatch)

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(slow))
    try:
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
    finally:
        client.close()


def test_a_request_over_the_limit_is_named_in_the_summary_answered_or_not(tmp_path, monkeypatch):
    # A whole second between the fast answer and the limit: on a loaded runner a mock round trip took 0.4 s (#603).
    monkeypatch.setattr(stall_watch, "SLOW_AFTER", 1.0)
    answers = iter([1.2, 0.0, 1.2])

    def handler(request):
        time.sleep(next(answers))
        if request.url.path.endswith("/broken"):
            return httpx.Response(500, json={"error": "no"})
        return httpx.Response(200, json={"result": []})

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    try:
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
    finally:
        client.close()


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


def test_one_bad_line_or_a_failing_log_changes_neither_the_summary_nor_the_request(tmp_path, monkeypatch):
    log = tmp_path / "slow-requests.jsonl"
    row = {"seconds": 12.0, "request": "GET /x", "pid": 1, "statement": "", "outcome": "answered"}
    log.write_text(json.dumps(row) + '\n{"seconds": 3\ngarbage\n', encoding="utf-8")
    lines = stall_watch.slow_summary(log)
    assert lines[0].startswith("12.0s answered: GET /x") and "2 unreadable" in lines[1]
    monkeypatch.setattr(stall_watch, "SLOW_AFTER", 0.0)
    settings, client = make_client(tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"result": []})))
    try:
        request = stall_watch.watch(settings, RAW_REQUEST, after=60, slow_log=tmp_path)  # a directory: appending fails
        assert request(client, "GET", "/api/v1/databases").status_code == 200
    finally:
        client.close()



@contextlib.contextmanager
def answering_engine():
    """A stand-in that answers every request on a new connection at once, as the engine does after a stall (#558)."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def timing_out_request(tmp_path, port, monkeypatch, **options):
    """A watched request whose stand-in engine takes 0.5 s, the client's limit here, and then reports a read timeout."""
    monkeypatch.setattr(stall_watch, "SLOW_AFTER", 0.2)
    monkeypatch.setenv(stall_watch.STALL_DIR, str(tmp_path / "captures"))

    def handler(request):
        time.sleep(0.5)
        raise httpx.ReadTimeout("no answer")

    settings, client = make_client(tmp_path, port, transport=httpx.MockTransport(handler), **options)
    return client, stall_watch.watch(settings, RAW_REQUEST, after=60, slow_log=tmp_path / "slow.jsonl")


SQL = {"json": {"language": "sql", "command": "SELECT FROM t WHERE a = 'SECRET-VALUE'"}}


def test_a_read_timeout_with_a_live_engine_names_the_known_stall_and_saves_what_it_saw(tmp_path, monkeypatch):
    with answering_engine() as port:
        client, request = timing_out_request(tmp_path, port, monkeypatch, session_id="AS-1")
        try:
            with pytest.raises(ArcadeError, match="ReadTimeout"):
                request(client, "POST", "/api/v1/query/stall_test", timeout=0.5, **SQL)
        finally:
            client.close()
        text = "\n".join(stall_watch.slow_summary(tmp_path / "slow.jsonl"))
    assert "read timeout: POST /api/v1/query/stall_test 'SELECT FROM t WHERE a = ?'" in text
    assert "the known engine stall of issue 558" in text and "answered in" in text and "inside an HTTP transaction" in text
    assert "Rerun the job" in text and "for this signature only" in text
    saved = list((tmp_path / "captures").glob("read-timeout-*.txt"))
    assert [path.name for path in saved] == ["read-timeout-1.txt"] and "read-timeout-1.txt" in text
    content = saved[0].read_text(encoding="utf-8")
    assert "sockets on port" in content and "engine.log: none" in content and "thread dump:" in content
    assert "a new connection was answered" in content and "SECRET-VALUE" not in content + text


def test_a_read_timeout_that_does_not_fit_the_known_stall_says_so_and_does_not_ask_for_a_rerun(tmp_path, monkeypatch):
    with socket.socket() as closed:  # nothing listens here any more: the engine is not reachable after the timeout
        closed.bind(("127.0.0.1", 0))
        dead = closed.getsockname()[1]
    client, request = timing_out_request(tmp_path, dead, monkeypatch)
    try:
        with pytest.raises(ArcadeError):
            request(client, "GET", "/api/v1/databases", timeout=0.5)
    finally:
        client.close()
    with answering_engine() as port:
        client, request = timing_out_request(tmp_path, port, monkeypatch)
        try:
            with pytest.raises(ArcadeError):
                request(client, "POST", "/api/v1/command/stall_test", timeout=0.5, **SQL)  # a write
            with pytest.raises(ArcadeError):
                request(client, "GET", "/api/v1/databases", timeout=30)  # gave up long before its limit
        finally:
            client.close()
    lines = [line for line in stall_watch.slow_summary(tmp_path / "slow.jsonl") if "NOT the signature of the known engine stall" in line]
    assert len(lines) == 3 and not any("Rerun" in line for line in lines)
    assert any("did not answer a new connection either" in line for line in lines)
    assert any("not a read" in line for line in lines) and any("did not wait the client's 30 s" in line for line in lines)


def test_at_most_a_few_captures_are_saved_in_a_run(tmp_path, monkeypatch):
    with answering_engine() as port:
        client, request = timing_out_request(tmp_path, port, monkeypatch)
        try:
            for _ in range(stall_watch.MAX_CAPTURES + 2):
                with pytest.raises(ArcadeError):
                    request(client, "GET", "/api/v1/databases", timeout=0.5)
        finally:
            client.close()
    assert len(list((tmp_path / "captures").glob("read-timeout-*.txt"))) == stall_watch.MAX_CAPTURES
    assert "no capture saved" in "\n".join(stall_watch.slow_summary(tmp_path / "slow.jsonl"))


def test_a_read_nobody_answered_is_raised_and_never_sent_again(tmp_path):
    import conftest
    calls = []

    def handler(request):
        calls.append(request.url.path)
        time.sleep(0.4)
        raise httpx.ReadTimeout("no answer")

    settings, client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    try:
        request = conftest.explained_when_unavailable(settings, RAW_REQUEST)
        with pytest.raises(ArcadeError, match="ReadTimeout"):
            request(client, "GET", "/api/v1/databases")
    finally:
        client.close()
    assert calls == ["/api/v1/databases"]  # the product waits its 30 s and says so; the tests' client does the same

def test_no_thread_dump_of_a_process_that_only_mentions_arcadedb(tmp_path):
    import subprocess
    import sys

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "arcadedb-lookalike"])
    try:
        (tmp_path / "process.json").write_text(json.dumps({"pid": sleeper.pid}))
        for take in (stall_watch.saved_threads, stall_watch.engine_threads):
            assert "is not the engine" in take(tmp_path / "engine.log")
    finally:
        sleeper.kill()
        sleeper.wait()


def test_private_engine_registered_by_url_is_captured_instead_of_shared_engine(tmp_path, monkeypatch):
    """#698: A slow request or timeout against a private engine inspects that engine's port and engine.log."""
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        dead_shared_port = closed.getsockname()[1]

    shared_dir = tmp_path / "shared"
    shared_arcade = shared_dir / "arcade"
    shared_arcade.mkdir(parents=True)
    (shared_arcade / "engine.log").write_text("SHARED_ENGINE_MARKER\n", encoding="utf-8")
    shared_settings, shared_client = make_client(shared_dir, dead_shared_port)
    shared_client.close()

    monkeypatch.setattr(stall_watch, "SLOW_AFTER", 0.2)
    monkeypatch.setenv(stall_watch.STALL_DIR, str(tmp_path / "captures"))

    def handler(request):
        time.sleep(0.5)
        raise httpx.ReadTimeout("no answer")

    with answering_engine() as private_port:
        private_dir = tmp_path / "private"
        private_arcade = private_dir / "arcade"
        private_arcade.mkdir(parents=True)
        (private_arcade / "engine.log").write_text("PRIVATE_ENGINE_MARKER\n", encoding="utf-8")
        private_settings, client = make_client(private_dir, private_port, transport=httpx.MockTransport(handler))
        monkeypatch.setitem(stall_watch.ENGINES, private_settings.arcade_url.rstrip("/"), private_settings)

        request = stall_watch.watch(shared_settings, RAW_REQUEST, after=60, slow_log=tmp_path / "slow.jsonl")
        with pytest.raises(ArcadeError, match="ReadTimeout"):
            request(client, "GET", "/api/v1/databases", timeout=0.5)
        client.close()

    saved = (tmp_path / "captures" / "read-timeout-1.txt").read_text(encoding="utf-8")
    assert "a new connection was answered" in saved
    assert f"sockets on port {private_port}" in saved
    assert "PRIVATE_ENGINE_MARKER" in saved
    assert "SHARED_ENGINE_MARKER" not in saved
    assert f"sockets on port {dead_shared_port}" not in saved
    summary = "\n".join(stall_watch.slow_summary(tmp_path / "slow.jsonl"))
    assert "the known engine stall of issue 558" in summary
