"""Release-gate Round 64 regression tests (#850)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import own_module
from fastapi.testclient import TestClient

from cairnmind.agents.agent_tools import ToolExecutor
from cairnmind.config import Settings
from cairnmind.memory import pulse as pulse_mod
from cairnmind.memory import verification as verification_mod
from cairnmind.memory.quote_healing_git import read_worktree_file
from cairnmind.pal.private_files import is_private_stat
from cairnmind.scip import scip_ingest, scip_manager
from cairnmind.scip.scip_manager import ScipRunError
from cairnmind.scip.scip_proto import ScipDocument, ScipIndex
from cairnmind.service import create_app
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.engine import stop_engine
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.store_writer import installation
from cairnmind.store import Store
from cairnmind.terminal.terminal_published_import import folder_error, full_path


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def test_storage_dir_privacy_and_open_memory_isolation(tmp_path: Path) -> None:
    mem_store = Store.open_memory(None)
    try:
        assert mem_store.data_dir.name.startswith("cairnmind-memory-")
        assert is_private_stat(mem_store.data_dir.stat(), directory=True, path=mem_store.data_dir)
    finally:
        mem_store.close()

    # Newly created directories via Store, installation, and SQLiteBackend enforce private permissions.
    store_dir = tmp_path / "new-store-data"
    s = Store(store_dir, backend="sqlite")
    try:
        assert is_private_stat(store_dir.stat(), directory=True, path=store_dir)
    finally:
        s.close()

    inst_dir = tmp_path / "new-inst-data"
    installation(inst_dir)
    assert is_private_stat(inst_dir.stat(), directory=True, path=inst_dir)

    sql_dir = tmp_path / "new-sqlite-parent"
    backend = SQLiteBackend(sql_dir / "state.db")
    try:
        backend.ensure_database()
        assert is_private_stat(sql_dir.stat(), directory=True, path=sql_dir)
    finally:
        backend.close()

    if sys.platform != "win32":
        real_dir = tmp_path / "real-target"
        real_dir.mkdir(mode=0o700)
        sym_dir = tmp_path / "sym-target"
        os.symlink(real_dir, sym_dir)
        for bad_target in (sym_dir, sym_dir / "nested"):
            for call in (
                lambda p=bad_target: Store.open_memory(p),
                lambda p=bad_target: Store(p, backend="sqlite"),
                lambda p=bad_target: installation(p),
                lambda p=bad_target: SQLiteBackend(p / "state.db"),
            ):
                with pytest.raises(ValueError, match="private"):
                    call()

        # Regular file or world-writable directory rejected cleanly.
        reg_file = tmp_path / "not_a_dir"
        reg_file.write_text("x", encoding="utf-8", newline="\n")
        open_dir = tmp_path / "open_777"
        open_dir.mkdir()
        open_dir.chmod(0o777)
        for bad_existing in (reg_file, open_dir):
            with pytest.raises(ValueError, match="private"):
                Store(bad_existing, backend="sqlite")
            with pytest.raises(ValueError, match="private"):
                installation(bad_existing)

        # Symlink loop converts cleanly to ValueError rather than RuntimeError/OSError.
        s_loop_a = tmp_path / "s_loop_a"
        s_loop_b = tmp_path / "s_loop_b"
        os.symlink(s_loop_b, s_loop_a)
        os.symlink(s_loop_a, s_loop_b)
        for call in (
            lambda: Store(s_loop_a / "sub", backend="sqlite"),
            lambda: installation(s_loop_a / "sub"),
            lambda: SQLiteBackend(s_loop_a / "sub" / "state.db"),
        ):
            with pytest.raises(ValueError, match="private"):
                call()

    if sys.platform == "darwin":
        # macOS system /tmp symlink is permitted.
        tmp_backend = SQLiteBackend(Path("/tmp/cairnmind_r64_syslink_check.db"))
        tmp_backend.close()


def test_stop_engine_handles_corrupt_process_json(tmp_path: Path) -> None:
    data_dir = tmp_path / "memory"
    settings = Settings.load(data_dir, create=True)
    proc_file = data_dir / "arcade" / "process.json"
    proc_file.parent.mkdir(parents=True, exist_ok=True)
    for bad in (
        "{}",
        "null",
        "[]",
        '{"pid": null}',
        '{"pid": false}',
        '{"pid": 0}',
        '{"pid": 1.5}',
        '{"pid": Infinity}',
        "{not-json",
    ):
        proc_file.write_text(bad, encoding="utf-8", newline="\n")
        with pytest.raises(ArcadeError):
            stop_engine(settings)


def test_service_routes_and_tui_forms_reject_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "memory"
    settings = Settings.load(data_dir, create=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    store = Store(data_dir, settings=settings)
    try:
        store.add_project("r64-rel", repo)
        app = create_app(settings, store=store, start_worker=False, ollama=object())
        headers = {"Authorization": f"Bearer {settings.token}"}
        with TestClient(app, headers=headers) as client:
            r_imp = client.post("/import", json={"path": "relative/history.json"})
            assert r_imp.status_code == 400
            r_ins = client.post("/memory/inspect", json={"path": "relative/snapshot"})
            assert r_ins.status_code == 400
            r_mem = client.post("/memory/import", json={"path": "relative/snapshot", "root": str(repo), "dry_run": True})
            assert r_mem.status_code == 400
            r_root = client.post("/memory/import", json={"path": str(tmp_path / "snap"), "root": "rel-dest", "dry_run": True})
            assert r_root.status_code == 400
    finally:
        store.close()

    assert folder_error("relative/snapshot") is not None
    assert folder_error(str(repo)) is None
    assert Path(full_path(str(repo))).is_absolute()
    if os.name == "nt":
        assert folder_error("/snap") is not None
    with monkeypatch.context() as mp:
        import cairnmind.terminal.cockpit_state as cs
        mp.setattr(cs, "normalize_path", lambda _v: (_ for _ in ()).throw(RuntimeError("loop")))
        assert full_path("C:\\snap") == "C:\\snap"


def test_scip_and_agent_tools_handle_process_job_failures_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed_handles: list[str] = []
    killed_pids: list[int] = []

    class BrokenJob:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def adopt(self, pid: int) -> None:
            raise OSError("adopt failed")

        def terminate(self) -> None:
            closed_handles.append("terminated")

        def close(self) -> None:
            closed_handles.append("closed")

    class FakePipe:
        def __init__(self) -> None:
            self.is_closed = False

        def close(self) -> None:
            self.is_closed = True

    class FakePopen:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.pid = 424242
            self.stdout = FakePipe()
            self.stderr = FakePipe()
            self.returncode = 0

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            return b"", b""

        def kill(self) -> None:
            killed_pids.append(self.pid)

        def wait(self, timeout: float | None = None) -> int:
            return 0

    with monkeypatch.context() as mp:
        own_module(mp, scip_manager, "subprocess", Popen=FakePopen)
        mp.setattr(scip_manager, "ProcessJob", BrokenJob)
        with pytest.raises(ScipRunError):
            scip_manager._run_managed_process(["scip-python"])
        assert "closed" in closed_handles
        assert killed_pids == [424242]

    # ToolExecutor._command on Windows fallback cleans ProcessJob & leaves zero dangling journal entries.
    data_dir = tmp_path / "mem"
    settings = Settings.load(data_dir, create=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    executor = ToolExecutor(settings, wt, session_id="s-r64", run_id="r-1", generation=1, approve=lambda *_a: True)

    class FakeAsyncProc:
        def __init__(self) -> None:
            self.pid = 515151
            self.returncode: int | None = None
            self.stdout = None
            self.stderr = None

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    async def fake_exec(*_a: object, **_k: object) -> FakeAsyncProc:
        return FakeAsyncProc()

    agent_closed: list[str] = []

    class AgentBrokenJob:
        def adopt(self, pid: int) -> None:
            raise OSError("agent adopt failed")

        def close(self) -> None:
            agent_closed.append("closed")

    with monkeypatch.context() as mp:
        from cairnmind.agents import agent_tools

        mp.setattr(agent_tools, "IS_WINDOWS", True)
        mp.setattr(agent_tools, "job_popen_kwargs", lambda: {})
        mp.setattr(agent_tools, "_windows_shell", lambda: ["cmd.exe", "/c"])
        mp.setattr(agent_tools, "ProcessJob", AgentBrokenJob)
        mp.setattr(agent_tools, "process_start", lambda _pid: 0)
        own_module(mp, agent_tools, "asyncio", create_subprocess_exec=fake_exec)
        res = asyncio.run(executor.execute("run_command", {"command": "echo hi"}))
        assert res["ok"] is False
        assert "closed" in agent_closed
        assert executor.journal.pending_actions() == []

    # PermissionError from job.terminate() on timeout/OSError still produces ScipRunError.
    class EpermTimeoutJob(BrokenJob):
        def adopt(self, pid: int) -> None:
            return None

        def terminate(self) -> None:
            closed_handles.append("eperm-term")
            raise PermissionError(1, "Operation not permitted")

    class TimeoutPopen(FakePopen):
        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            if timeout == 1:
                raise subprocess.TimeoutExpired(["scip-python"], 1)
            return b"", b""

    with monkeypatch.context() as mp:
        own_module(mp, scip_manager, "subprocess", Popen=TimeoutPopen)
        mp.setattr(scip_manager, "ProcessJob", EpermTimeoutJob)
        with pytest.raises(ScipRunError):
            scip_manager._run_managed_process(["scip-python"], timeout=1)

    # Approval-phase interrupt/cancellation must not append orphan action_interrupted events.
    exec2 = ToolExecutor(settings, wt, session_id="s-r64-int", run_id="r-1b", generation=1, approve=lambda *_a: True)

    async def interrupt_during_approve(*_a: object) -> bool:
        await exec2.interrupt()
        return True

    exec2.approve = interrupt_during_approve
    res_int = asyncio.run(exec2.execute("run_command", {"command": "echo hi"}))
    assert res_int["error_code"] == "command_interrupted"
    assert [ev["type"] for ev in exec2.journal.events()] == ["approval_requested", "approval_decided"]

    exec3 = ToolExecutor(settings, wt, session_id="s-r64-can", run_id="r-1c", generation=1, approve=lambda *_a: True)

    async def cancel_during_approve(*_a: object) -> bool:
        raise asyncio.CancelledError

    exec3.approve = cancel_during_approve
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(exec3.execute("run_command", {"command": "echo hi"}))
    assert [ev["type"] for ev in exec3.journal.events()] == ["approval_requested"]


def test_symlink_loops_and_scip_ingest_do_not_raise_unhandled_runtime_or_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "X = 1\n"})
    # scip_ingest refuses bad/overlong/NUL paths cleanly even if _screen_documents leaves them to scip_to_file_analyses.
    bad_idx = ScipIndex(documents=[
        ScipDocument(relative_path="../escape.py"),
        ScipDocument(relative_path="bad\x00name.py"),
    ])
    kept, skipped = scip_ingest._screen_documents(bad_idx, repo, {}, None)
    assert isinstance(kept, list) and isinstance(skipped, list)
    analyses = scip_ingest.scip_to_file_analyses(bad_idx, repo)
    assert analyses == {}

    # Cross-platform simulated RuntimeError("Symlink loop") and OSError from Path.resolve across scip, verification, pulse, quote_healing, agent_tools.
    orig_resolve = Path.resolve

    def loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if "loop_item" in str(self):
            raise RuntimeError("Symlink loop from test")
        if "oserr_item" in str(self):
            raise OSError(63, "File name too long")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", loop_resolve)
    mixed_idx = ScipIndex(documents=[
        ScipDocument(relative_path="loop_item.py"),
        ScipDocument(relative_path="oserr_item.py"),
    ])
    assert scip_ingest.scip_to_file_analyses(mixed_idx, repo) == {}
    assert read_worktree_file(repo, "loop_item.py") is None
    with pytest.raises(ValueError, match="outside the repository"):
        scip_ingest._inside(repo, "loop_item.py")

    # _directory leaf symlink loop converts RuntimeError into ToolError/filesystem_error via execute.
    data_dir = tmp_path / "mem2"
    settings = Settings.load(data_dir, create=True)
    executor = ToolExecutor(settings, repo, session_id="s-r64-dir", run_id="r-2", generation=1)
    monkeypatch.setattr(executor, "_root", lambda: _null_cm(repo))
    res = asyncio.run(executor.execute("read_file", {"path": "loop_item.py"}))
    assert res["ok"] is False and res["error_code"] == "filesystem_error"

    if sys.platform != "win32":
        loop_a = repo / "loop_a"
        loop_b = repo / "loop_b"
        os.symlink(loop_b, loop_a)
        os.symlink(loop_a, loop_b)
        extra_dir = repo / "loop_dir"
        extra_dir.mkdir()
        os.symlink(loop_a, extra_dir / "cycle")
        for idx in range(70):
            (repo / f"f{idx:02d}.py").write_text(f"V = {idx}\n", encoding="utf-8", newline="\n")
        _entries, unknowns = verification_mod._manifest(repo, ["loop_dir/cycle", "loop_dir"])
        assert unknowns
        git_snap = pulse_mod._git_snapshot(repo, ())
        staged = pulse_mod._staged_entries(repo, ())
        assert staged is not None
        modes, base_unknowns = staged
        pulse_state = pulse_mod._single_pass_code_state(
            repo, git_snap, modes, base_unknowns, (), extra_inputs=["loop_dir/cycle", "loop_dir"]
        )
        assert pulse_state["unknowns"]


@contextmanager
def _null_cm(val: Path) -> Iterator[Path]:
    yield val
