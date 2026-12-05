"""Release-gate Round 66 regression tests (#852)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import own_module

from cairnmind.mcp import mcp_host, mcp_probe
from cairnmind.memory import impact_core, importers, pulse
from cairnmind.memory.importers import ImporterExecutionError
from cairnmind.memory.memory import FORMATS, VERSION
from cairnmind.pal.process_control import ProcessJob
from cairnmind.scip import ignore_rules, ingest
from cairnmind.store import Store


def test_current_source_and_ignore_rules_handle_symlink_loops_and_is_link_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "mod.py"
    target.write_text("X = 1\n", encoding="utf-8", newline="\n")

    store = Store(tmp_path / "data", backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        ingest.index_project(store, proj["id"])
        row = store.find("sources", {"uri": str(target)})[0]

        # Simulated Python 3.12 RuntimeError("Symlink loop") from Path.resolve must convert to ValueError.
        orig_resolve = Path.resolve

        def sim_loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
            if self.name == "mod.py":
                raise RuntimeError("Symlink loop from test")
            return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        with monkeypatch.context() as mp:
            mp.setattr(Path, "resolve", sim_loop_resolve)
            with pytest.raises(ValueError, match="outside registered roots or excluded"):
                ingest.current_source(store, row["id"])

        # PermissionError from is_link inside current_source converts cleanly to ValueError.
        def eacces_link(_p: Path) -> bool:
            raise PermissionError(13, "Permission denied")

        with monkeypatch.context() as mp:
            mp.setattr(ingest, "is_link", eacces_link)
            with pytest.raises(ValueError, match="outside registered roots or excluded"):
                ingest.current_source(store, row["id"])

        # ignore_rules.escapes_root fails closed on RuntimeError and IgnoreMatcher tolerates resolve RuntimeError.
        with monkeypatch.context() as mp:
            mp.setattr(Path, "resolve", sim_loop_resolve)
            assert ignore_rules.escapes_root(target, repo) is True
            loop_dir = repo / "loop_dir"
            loop_dir.mkdir()
            def loop_dir_resolve(self: Path, *args: object, **kwargs: object) -> Path:
                if self.name == "loop_dir":
                    raise RuntimeError("Symlink loop from test")
                return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

            mp.setattr(Path, "resolve", loop_dir_resolve)
            matcher = ignore_rules.IgnoreMatcher(loop_dir)
            assert matcher.root == loop_dir

        if sys.platform != "win32":
            loop_file = repo / "real_loop.py"
            os.symlink(loop_file, loop_file)
            assert ignore_rules.escapes_root(loop_file, repo) is True
    finally:
        store.close()


def test_pulse_snapshot_and_impact_core_handle_runtime_and_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".memory" / "cairnmind-published").mkdir(parents=True)
    snap_dir = repo / ".memory" / "cairnmind-published"
    (snap_dir / "manifest.json").write_text(
        json.dumps({
            "format": sorted(FORMATS)[0],
            "format_version": VERSION,
            "objects": {"records": [{"path": "objects/obj1.json"}]},
        }),
        encoding="utf-8",
        newline="\n",
    )
    (snap_dir / "objects").mkdir()
    (snap_dir / "objects" / "obj1.json").write_text("{}", encoding="utf-8", newline="\n")

    orig_resolve = Path.resolve

    calls = {"snap": 0}

    def snap_dir_loop(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "cairnmind-published":
            calls["snap"] += 1
            if calls["snap"] >= 2:
                raise RuntimeError("Symlink loop on snapshot dir")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    broken_refs: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", snap_dir_loop)
        pulse._verify_snapshot_dir(snap_dir, repo, {"available": False}, broken_refs)
    assert any("unreadable snapshot directory" in item for item in broken_refs)

    def obj_loop(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "obj1.json":
            raise RuntimeError("Symlink loop on snapshot object")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    broken_obj_refs: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", obj_loop)
        pulse._verify_snapshot_dir(snap_dir, repo, {"available": False}, broken_obj_refs)
    assert any("unreadable object" in item for item in broken_obj_refs)

    # impact_core handles PermissionError in is_link and RuntimeError in Path.resolve cleanly.
    sample = repo / "src" / "a.py"
    sample.parent.mkdir(parents=True)
    sample.write_text("x = 1\n", encoding="utf-8", newline="\n")

    with monkeypatch.context() as mp:
        mp.setattr(impact_core, "is_link", lambda _p: (_ for _ in ()).throw(PermissionError(13, "denied")))
        assert impact_core._has_parent_link_or_escapes(repo, ("src", "a.py")) is True
        assert impact_core._new_text(repo, "src/a.py") is None
        assert impact_core._on_disk(repo, "src/a.py") == ("outside", None)

    def src_loop(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "src":
            raise RuntimeError("Symlink loop on parent")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", src_loop)
        assert impact_core._has_parent_link_or_escapes(repo, ("src", "a.py")) is True
        assert impact_core._new_text(repo, "src/a.py") is None
        assert impact_core._on_disk(repo, "src/a.py") == ("outside", None)


def test_mcp_host_mcp_probe_and_importers_process_job_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeStdin:
        def __init__(self) -> None:
            self.closed = False

        def is_closing(self) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True
            events.append("stdin_closed")

    class FakePipe:
        def close(self) -> None:
            events.append("pipe_closed")

    class FakeTransport:
        def __init__(self) -> None:
            self.closed = False

        def is_closing(self) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True
            events.append("transport_closed")

    class FakeAsyncProc:
        def __init__(self) -> None:
            self.pid = 717171
            self.returncode: int | None = None
            self.stdin = FakeStdin()
            self._transport = FakeTransport()

        def kill(self) -> None:
            self.returncode = -9
            events.append("async_kill")

        def terminate(self) -> None:
            self.returncode = -15
            events.append("async_term")

        async def wait(self) -> int:
            if self.returncode is None:
                self.returncode = -9
            events.append("async_wait")
            return self.returncode

    class FakeJobInitFail:
        def __init__(self) -> None:
            raise OSError("CreateJobObjectW failed")

    class FakeJobAdoptFail:
        def adopt(self, _pid: int) -> None:
            raise OSError("AssignProcessToJobObject failed")

        def close(self) -> None:
            events.append("job_closed")

    # 1. McpServer._owned preserves self.process on Windows job init/adopt failure so _halt reaps and closes pipes.
    for job_cls in (FakeJobInitFail, FakeJobAdoptFail):
        events.clear()
        srv = mcp_host.McpServer({"id": "srv-r66", "command": sys.executable, "args": []})
        fake_proc = FakeAsyncProc()
        loop = asyncio.new_event_loop()
        try:
            async def run_case() -> bool:
                fut = asyncio.get_running_loop().create_future()
                fut.set_result(fake_proc)
                srv._spawning = fut
                owned = srv._owned()
                await srv._halt()
                return owned

            with monkeypatch.context() as mp:
                mp.setattr(mcp_host, "IS_WINDOWS", True)
                mp.setattr(mcp_host, "process_start", lambda _pid: "birth-1")
                mp.setattr(mcp_host, "recorded", lambda _pid, _birth: True)
                mp.setattr(mcp_host, "ProcessJob", job_cls)
                owned_result = loop.run_until_complete(run_case())
        finally:
            loop.close()
        assert owned_result is False
        assert srv.process is None
        assert "stdin_closed" in events
        assert "async_wait" in events
        assert "transport_closed" in events

    # 2. mcp_probe closes pipes, kills/reaps proc, and closes job when ProcessJob.adopt fails.
    class FakeSyncProc:
        def __init__(self, *_a: object, **_k: object) -> None:
            self.pid = 818181
            self.returncode: int | None = None
            self.stdin = FakePipe()
            self.stdout = FakePipe()
            self.stderr = FakePipe()

        def poll(self) -> int | None:
            return self.returncode

        def kill(self) -> None:
            self.returncode = -9
            events.append("sync_kill")

        def wait(self, timeout: float | None = None) -> int:
            events.append("sync_wait")
            return -9

    events.clear()
    with monkeypatch.context() as mp:
        own_module(mp, mcp_probe, "subprocess", Popen=FakeSyncProc, TimeoutExpired=subprocess.TimeoutExpired)
        mp.setattr(mcp_probe, "ProcessJob", FakeJobAdoptFail)
        res = mcp_probe.probe_mcp_stdio(sys.executable, [], timeout=1.0)
    assert res["ok"] is False
    assert "Failed to start MCP server process" in (res["error"] or "")
    assert events.count("pipe_closed") == 3
    assert "sync_kill" in events and "sync_wait" in events and "job_closed" in events

    # 3. importers.execute_converter kills/reaps proc and closes pipes/job when ProcessJob.adopt fails.
    events.clear()
    sample_in = tmp_path / "in.jsonl"
    sample_in.write_text("{}\n", encoding="utf-8", newline="\n")
    entry = {"name": "imp", "argv": [sys.executable], "timeout_seconds": 5, "output_limit_bytes": 1024}
    with monkeypatch.context() as mp:
        own_module(mp, importers, "subprocess", Popen=FakeSyncProc, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE)
        mp.setattr(importers, "ProcessJob", FakeJobAdoptFail)
        with pytest.raises(ImporterExecutionError, match="Failed to start importer"):
            importers.execute_converter(entry, sample_in)
    assert events.count("pipe_closed") == 2
    assert "sync_kill" in events and "sync_wait" in events and "job_closed" in events
    assert isinstance(ProcessJob, type)
