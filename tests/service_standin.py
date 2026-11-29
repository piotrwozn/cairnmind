"""A stand-in for `cairnmind serve`, for tests of what a command does about a service that is slow to answer (#602).

usage: python service_standin.py DATA_DIR MODE [SECONDS]

It takes service.lock as `serve` does and ends at once when another process holds it. It listens on the port of the
data directory's settings, and then, by MODE:
  late    answers /health, every first, third, ... request only after SECONDS (later than a command waits for one);
  slow    answers every /health request only after SECONDS;
  mute    accepts connections and never answers;
  hold    holds the lock and listens to nothing, as `restore` does; setup: the same, with a change of setup's mark;
  serve   as `serve`: answers /health once SECONDS have passed since it started.
It runs until it is ended.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cairnmind import __version__
from cairnmind.cli_cmds.service_version import instance_id
from cairnmind.config import Settings
from cairnmind.pal.file_locks import lock_exclusive

data_dir, mode = Path(sys.argv[1]), sys.argv[2]
seconds = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
settings = Settings.load(data_dir, create=False)
lock = (data_dir / "service.lock").open("a", encoding="utf-8")
try:
    lock_exclusive(lock, blocking=False)
except BlockingIOError:
    print("Error: The service is already running for this store.", file=sys.stderr, flush=True)
    raise SystemExit(2) from None
if mode in ("hold", "setup"):  # holds the lock as a restore does, or with a change of setup's mark; listens to nothing
    from cairnmind.terminal import setup_mark
    with setup_mark.held(data_dir) if mode == "setup" else contextlib.nullcontext():
        print("READY", flush=True)
        time.sleep(3600)
began, requests, guard = time.monotonic(), [0], threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        with guard:
            requests[0] += 1
            late = mode == "slow" or (mode == "late" and requests[0] % 2 == 1)
        if mode == "mute":
            time.sleep(3600)
        if late:
            time.sleep(seconds)
        if mode == "serve":
            time.sleep(max(0.0, began + seconds - time.monotonic()))
        body = json.dumps({"service": "cairnmind", "instance": instance_id(settings), "version": __version__}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Cairnmind-Started-By", os.environ.get("CAIRNMIND_STARTED_BY", ""))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(OSError):  # the command gave up waiting
            self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("127.0.0.1", settings.port), Handler)
print("READY", flush=True)
server.serve_forever()
