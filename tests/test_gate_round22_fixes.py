"""Release-gate Round 22 regression tests (#751, #752, #753)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from cairnmind.agents.agent import KnowledgeAgent
from cairnmind.agents.evaluation import MeasuredOllama
from cairnmind.agents.retrieval import Retriever
from cairnmind.agents.vcr import VcrOllama, deterministic_uuid4
from cairnmind.agents.verdict_cache import VerdictCache
from cairnmind.config import Settings, sqlite_db_path
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.pulse import _source_relative_path, run_pulse
from cairnmind.memory.sessions import SessionManager
from cairnmind.scip.ingest import index_project
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def _open_fd_count() -> int | None:
    if os.name != "posix":
        return None
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return None


# ---------------------------------------------------------------------------
# #751: Close SQLite connections on post-connect PRAGMA or setup errors
# ---------------------------------------------------------------------------


def test_sqlite_open_failure_does_not_leak_fds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    db_path = sqlite_db_path(settings)
    assert db_path.is_file()
    store.close()

    kept_errors: list[BaseException] = []
    if os.name == "posix" and os.geteuid() != 0:
        for suffix in ("-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        os.chmod(data_dir, 0o500)
        baseline_fds = _open_fd_count()
        try:
            for _ in range(20):
                try:
                    backend = SQLiteBackend(db_path)
                    try:
                        backend.list_collections()
                    finally:
                        backend.close()
                except sqlite3.OperationalError as exc:
                    kept_errors.append(exc)
            assert len(kept_errors) == 20
            after_fds = _open_fd_count()
            if baseline_fds is not None and after_fds is not None:
                assert after_fds - baseline_fds <= 2
        finally:
            os.chmod(data_dir, 0o700)

    # Also verify read-only PRAGMA failure + VerdictCache failure leave no open FDs.
    real_connect = sqlite3.connect
    opened_ro_conns: list[sqlite3.Connection] = []

    class _FailingPragmaConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.closed = False

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def execute(self, sql: str, *args, **kwargs):
            if "PRAGMA query_only=ON" in sql or "PRAGMA journal_mode=WAL" in sql:
                raise sqlite3.OperationalError("simulated pragma failure")
            return self._inner.execute(sql, *args, **kwargs)

        def close(self) -> None:
            self.closed = True
            self._inner.close()

    def _wrapped_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        wrapper = _FailingPragmaConn(conn)
        opened_ro_conns.append(wrapper)  # type: ignore[arg-type]
        return wrapper

    monkeypatch.setattr("cairnmind.storage.sqlite_backend.sqlite3.connect", _wrapped_connect)
    ro_errors: list[BaseException] = []
    for _ in range(10):
        try:
            ro_backend = SQLiteBackend(db_path, read_only=True)
            ro_backend.list_collections()
        except sqlite3.OperationalError as exc:
            ro_errors.append(exc)
    assert len(ro_errors) == 10
    assert opened_ro_conns and all(getattr(c, "closed", False) for c in opened_ro_conns)

    opened_cache_conns: list[_FailingPragmaConn] = []

    def _wrapped_cache_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        wrapper = _FailingPragmaConn(conn)
        opened_cache_conns.append(wrapper)
        return wrapper

    monkeypatch.setattr("cairnmind.agents.verdict_cache.sqlite3.connect", _wrapped_cache_connect)
    cache = VerdictCache(tmp_path / "cache_dir")
    for _ in range(10):
        assert cache._connect(create=True) is None
    assert opened_cache_conns and all(c.closed for c in opened_cache_conns)


# ---------------------------------------------------------------------------
# #752: Bind imported source paths in pulse drift checks & UI session sync
# ---------------------------------------------------------------------------


def test_pulse_detects_committed_drift_and_deletion_on_imported_repo(tmp_path: Path) -> None:
    # Git repository imported onto another machine (repo_a -> repo_b): committed changes stay clean in git.
    repo_a = tmp_path / "repo_a"
    _init_git_repo(repo_a, {"src/app.py": "VALUE = 1\n"})
    data_a = tmp_path / "data_a"
    settings_a = Settings(data_dir=data_a, storage_backend="sqlite")
    settings_a.save()
    store_a = Store(data_a, settings=settings_a)
    try:
        proj_a = store_a.add_project("app", repo_a)
        pid = proj_a["id"]
        index_project(store_a, pid)
        src_a = store_a.client.find_one("sources", {"project_id": pid, "is_current": True})
        assert src_a is not None
        store_a.remember(
            pid,
            {
                "kind": "decision",
                "key": "app-value",
                "content": "VALUE is set to 1 in src/app.py",
                "metadata": {"evidence": "VALUE = 1"},
            },
            [src_a["id"]],
        )
        exported = MemoryManager(store_a).snapshot(pid, worktree=repo_a)
    finally:
        store_a.close()

    repo_b = tmp_path / "repo_b"
    shutil.copytree(repo_a, repo_b)
    data_b = tmp_path / "data_b"
    settings_b = Settings(data_dir=data_b, storage_backend="sqlite")
    settings_b.save()
    store_b = Store(data_b, settings=settings_b)
    try:
        MemoryManager(store_b).import_snapshot(Path(exported["path"]), repo_b)
        healthy = run_pulse(settings_b, pid, store=store_b)
        assert healthy["status"] == "healthy", healthy

        # Commit an edit to src/app.py in repo_b so git working tree stays clean.
        (repo_b / "src/app.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        _git(repo_b, "add", "src/app.py")
        _git(repo_b, "commit", "-qm", "bump value")

        drifted = run_pulse(settings_b, pid, store=store_b)
        assert drifted["status"] == "drift", drifted
        assert "src/app.py" in drifted["drift_files"]
    finally:
        store_b.close()

    # Non-git imported repository: deletion must also trigger drift on imported sources.
    plain_a = tmp_path / "plain_a"
    (plain_a / "src").mkdir(parents=True)
    (plain_a / "src/mod.py").write_text("FLAG = True\n", encoding="utf-8", newline="\n")
    data_pa = tmp_path / "data_pa"
    settings_pa = Settings(data_dir=data_pa, storage_backend="sqlite")
    settings_pa.save()
    store_pa = Store(data_pa, settings=settings_pa)
    try:
        proj_pa = store_pa.add_project("plain", plain_a)
        ppid = proj_pa["id"]
        index_project(store_pa, ppid)
        src_pa = store_pa.client.find_one("sources", {"project_id": ppid, "is_current": True})
        assert src_pa is not None
        store_pa.remember(
            ppid,
            {
                "kind": "decision",
                "key": "flag-rule",
                "content": "FLAG is True in src/mod.py",
                "metadata": {"evidence": "FLAG = True"},
            },
            [src_pa["id"]],
        )
        exported_plain = MemoryManager(store_pa).snapshot(ppid, worktree=plain_a)
    finally:
        store_pa.close()

    plain_b = tmp_path / "plain_b"
    shutil.copytree(plain_a, plain_b)
    data_pb = tmp_path / "data_pb"
    settings_pb = Settings(data_dir=data_pb, storage_backend="sqlite")
    settings_pb.save()
    store_pb = Store(data_pb, settings=settings_pb)
    try:
        MemoryManager(store_pb).import_snapshot(Path(exported_plain["path"]), plain_b)
        assert run_pulse(settings_pb, ppid, store=store_pb)["status"] == "healthy"
        (plain_b / "src/mod.py").unlink()
        drifted_del = run_pulse(settings_pb, ppid, store=store_pb)
        assert drifted_del["status"] == "drift", drifted_del
        assert "src/mod.py" in drifted_del["drift_files"]
    finally:
        store_pb.close()


def test_pulse_does_not_treat_windows_drive_path_as_relative(tmp_path: Path) -> None:
    other = Path("Z:/unbound/src/app.py") if os.name == "nt" else tmp_path / "other_root"
    win_source = {
        "id": "src-win",
        "kind": "code",
        "uri": "C:\\Users\\alice\\repo\\src\\app.py",
        "metadata": {"path": "C:\\Users\\alice\\repo\\src\\app.py"},
    }
    assert _source_relative_path(win_source, tmp_path / "local_root") is None
    assert _source_relative_path({"id": "s-drive", "kind": "code", "uri": "C:src\\app.py", "metadata": {}}, other) is None
    assert _source_relative_path({"id": "s-root", "kind": "code", "uri": "\\etc\\passwd", "metadata": {}}, other) is None


def test_ui_snapshot_marks_stale_acknowledged_sessions_outdated_ack(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "PORT = 8080\n"})
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    ro_store = None
    try:
        proj = store.add_project("ui-sess", repo)
        pid = proj["id"]
        index_project(store, pid)
        src = store.client.find_one("sources", {"project_id": pid, "is_current": True})
        assert src is not None

        sm = SessionManager(store, settings)
        prepared = sm.prepare(pid, "external", str(repo))
        sid = prepared["session_id"]
        sm.ack(sid, prepared["packet"]["id"], prepared["packet"]["hash"], {"plan": None, "task": None})

        adapter = LiveUiAdapter(store, settings, UiEventBus(), default_project=pid)
        snap_ok = adapter.snapshot(pid)
        assert len(snap_ok["sessions"]) == 1
        s_ok = snap_ok["sessions"][0]
        assert s_ok["sync_status"] == "SYNCED"
        assert s_ok["acknowledged_rev"] == s_ok["current_state_rev"]

        # State mutation (new record) invalidates prior packet ACK without rotating session.packet_id.
        store.remember(
            pid,
            {
                "kind": "decision",
                "key": "port-policy",
                "content": "PORT defaults to 8080",
                "metadata": {"evidence": "PORT = 8080"},
            },
            [src["id"]],
        )
        assert sm.status(sid)["stale"] is True
        snap_rec = adapter.snapshot(pid)
        s_rec = snap_rec["sessions"][0]
        assert s_rec["sync_status"] == "OUTDATED_ACK"
        assert s_rec["acknowledged_rev"] < s_rec["current_state_rev"]

        # Re-ack to SYNCED, then modify tracked code on disk.
        refreshed = sm.resume_context(sid)
        sm.ack(sid, refreshed["packet"]["id"], refreshed["packet"]["hash"], {"plan": None, "task": None})
        assert adapter.snapshot(pid)["sessions"][0]["sync_status"] == "SYNCED"

        (repo / "app.py").write_text("PORT = 9090\n", encoding="utf-8", newline="\n")
        assert sm.status(sid)["stale"] is True

        snap_code = adapter.snapshot(pid)
        s_code = snap_code["sessions"][0]
        assert s_code["sync_status"] == "OUTDATED_ACK"
        assert s_code["acknowledged_rev"] < s_code["current_state_rev"]

        # Also verify ReadOnly Store mode behaves identically.
        ro_store = Store.open_readonly(settings)
        ro_adapter = LiveUiAdapter(ro_store, settings, UiEventBus(), default_project=pid, read_only=True)
        ro_sess = ro_adapter.snapshot(pid)["sessions"][0]
        assert ro_sess["sync_status"] == "OUTDATED_ACK"
        assert ro_sess["acknowledged_rev"] < ro_sess["current_state_rev"]
    finally:
        if ro_store is not None:
            ro_store.close()
        store.close()


# ---------------------------------------------------------------------------
# #753: Worktree scope on record search source selection & deterministic VCR
# ---------------------------------------------------------------------------


def test_retriever_and_agent_select_in_scope_record_sources_across_worktrees(tmp_path: Path) -> None:
    wt_a = tmp_path / "wt_a"
    wt_b = tmp_path / "wt_b"
    _init_git_repo(wt_a, {"cfg.py": "MAX_CONN_A = 10\n"})
    _init_git_repo(wt_b, {"cfg.py": "MAX_CONN_B = 20\n"})
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("multi-wt", wt_a)
        pid = proj["id"]
        store.add_project_root(pid, wt_b)
        index_project(store, pid)

        src_a = store.client.find_one(
            "sources",
            {"project_id": pid, "is_current": True, "uri": str(wt_a.resolve() / "cfg.py")},
        )
        src_b = store.client.find_one(
            "sources",
            {"project_id": pid, "is_current": True, "uri": str(wt_b.resolve() / "cfg.py")},
        )
        assert src_a is not None and src_b is not None

        with store.transaction() as tx:
            src_m = store.new_source(
                tx,
                pid,
                "manual://notes/max-conn",
                "Shared cluster connection limit is documented manually.",
                kind="manual",
                metadata={},
            )

        # Project-wide record citing manual + wt_b (both orders).
        rec_mb = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "cluster-conn",
                "content": "CLUSTER_LIMIT shared rule across manual notes and wt_b",
                "metadata": {"evidence": "documented manually"},
            },
            [src_m["id"], src_b["id"]],
        )
        rec_bm = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "cluster-conn-rev",
                "content": "CLUSTER_LIMIT reverse order wt_b first then manual",
                "metadata": {"evidence": "documented manually"},
            },
            [src_b["id"], src_m["id"]],
        )
        # Project-wide record citing both wt_a and wt_b with quote_ref pinned to wt_b.
        rec_ab = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "wt-conn",
                "content": "CLUSTER_LIMIT uses MAX_CONN_A in wt_a",
                "metadata": {
                    "evidence": "MAX_CONN_A = 10",
                    "quote_ref": {"source_id": src_b["id"], "line_start": 1, "line_end": 1},
                },
            },
            [src_a["id"], src_b["id"]],
        )
        # Project-wide record citing ONLY wt_b file.
        rec_only_b = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "only-b",
                "content": "CLUSTER_LIMIT internal wt_b setting MAX_CONN_B",
                "metadata": {"evidence": "MAX_CONN_B = 20"},
            },
            [src_b["id"]],
        )

        class _StubInference:
            async def models(self) -> dict:
                return {"models": []}

            async def chat(self, *args, **kwargs):
                return {"message": {"content": "{}"}}

            async def embed(self, texts: list[str]) -> list[list[float]]:
                return [[0.5, 0.5] for _ in texts]

        retriever = Retriever(store, settings, _StubInference())
        hits = retriever.search(pid, "CLUSTER_LIMIT", limit=10, worktree=wt_a)
        by_rec = {h["record_id"]: h for h in hits if h.get("record_id")}

        assert by_rec[rec_mb["id"]]["source_id"] == src_m["id"]
        assert by_rec[rec_bm["id"]]["source_id"] == src_m["id"]
        assert by_rec[rec_ab["id"]]["source_id"] == src_a["id"]
        assert rec_only_b["id"] not in by_rec
        assert all(src_b["uri"] != h.get("uri") for h in hits)

        agent = KnowledgeAgent(store, settings, _StubInference(), retriever=retriever)
        scope = agent._check_scope(pid, wt_a)
        evidence: dict = {}
        shown = agent._hits(hits, pid, evidence, wt_a, "CLUSTER_LIMIT", False, scope=scope)
        shown_ids = {item["id"] for item in shown}
        assert {f"record:{rec_mb['id']}", f"record:{rec_bm['id']}", f"record:{rec_ab['id']}"} <= shown_ids
        assert "An indexed file is missing or cannot be checked on disk" not in retriever.warnings
    finally:
        store.close()


def test_vcr_second_look_is_deterministic_across_slow_record_and_fast_replay(tmp_path: Path) -> None:
    filler = "\n".join(f"# padding line {i:03d} keeping initial excerpt full beyond nine hundred characters" for i in range(28))
    code = f"# kiln configuration header line\n{filler}\nOUTPUT_TARGET = 1260\n"

    class _SlowSecondLookStub:
        def __init__(self, delay: float) -> None:
            self.delay = delay
            self.calls = 0

        async def models(self) -> dict:
            return {"models": [{"name": "test-chat"}, {"name": "test-embed"}]}

        async def model_identity(self, name: str) -> str:
            return f"{name}:test-digest"

        async def model_digest(self, name: str) -> str | None:
            return "test-digest"

        async def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.25, 0.75] for _ in texts]

        async def chat(self, messages: list[dict], tools=None, format=None, options=None) -> dict:
            self.calls += 1
            if self.calls == 1 and self.delay > 0:
                await asyncio.sleep(self.delay)
            payload = messages[-1]["content"]
            # Support / names verification judges use structured output schemas.
            if format is not None:
                props = format.get("properties") or {}
                if "supported" in props:
                    return {"message": {"content": json.dumps({"supported": True, "reason": "quoted"})}}
                if "names" in props:
                    return {"message": {"content": json.dumps({"names": []})}}
            # Whole-chunk second_look pass contains OUTPUT_TARGET = 1260; excerpt-only pass does not.
            if "OUTPUT_TARGET = 1260" in payload:
                parsed = json.loads(payload)
                sid = parsed["citation_catalog"][0]["source_id"]
                return {
                    "message": {
                        "content": json.dumps({
                            "answer": "OUTPUT_TARGET is 1260.",
                            "citations": [{"source_id": sid, "quote": "OUTPUT_TARGET = 1260"}],
                            "unknowns": [],
                        })
                    }
                }
            # First pass excerpt does not show OUTPUT_TARGET -> partial answer -> triggers second_look.
            return {
                "message": {
                    "content": json.dumps({
                        "answer": "unknown",
                        "citations": [],
                        "unknowns": ["Value is not shown in the excerpt."],
                    })
                }
            }

    async def _run_ask(root_name: str, mode: str, cassette: Path, *, wrap_measured: bool) -> dict:
        base = tmp_path / root_name
        repo = base / "cairnmind-repo-eval-fixture"
        repo.mkdir(parents=True)
        (repo / "kiln.py").write_text(code, encoding="utf-8", newline="\n")
        data_dir = base / "data"
        # Short ask_timeout (6s) + slow call (1.8s) leaves <5s after pass 1,
        # which previously skipped second_look on record and crashed on 0ms replay.
        settings = Settings(data_dir=data_dir, storage_backend="sqlite", ask_timeout=6.0)
        settings.save()
        with deterministic_uuid4("cairnmind-repo-eval-v1"):
            store = Store(data_dir, settings=settings)
            try:
                proj = store.add_project("kiln", repo)
                pid = proj["id"]
                index_project(store, pid)
                if mode == "record":
                    vcr = VcrOllama.record(_SlowSecondLookStub(delay=3.2), cassette, suite="repo_eval")
                else:
                    vcr = VcrOllama.replay(cassette)
                client = MeasuredOllama(vcr) if wrap_measured else vcr
                agent = KnowledgeAgent(store, settings, client)
                result = await agent.ask(pid, "What is the kiln configuration?")
                if mode == "record":
                    with contextlib.suppress(OSError):
                        vcr.save()
                return result
            finally:
                store.close()

    for wrap_measured in (False, True):
        cassette = tmp_path / f"cassette_wrap_{int(wrap_measured)}.json"
        rec_res = asyncio.run(_run_ask(f"rec_{int(wrap_measured)}", "record", cassette, wrap_measured=wrap_measured))
        assert rec_res["status"] == "complete", rec_res
        assert rec_res["diagnostics"].get("second_look") == "answered"

        rep_res = asyncio.run(_run_ask(f"rep_{int(wrap_measured)}", "replay", cassette, wrap_measured=wrap_measured))
        assert rep_res["status"] == "complete", rep_res
        assert rep_res["diagnostics"].get("second_look") == "answered"
        assert "1260" in rep_res["answer"]
