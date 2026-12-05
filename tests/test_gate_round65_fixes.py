"""Release-gate Round 65 regression tests (#851)."""
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cairnmind.config import Settings
from cairnmind.memory.pulse import run_pulse
from cairnmind.memory.verification import criteria_status, declared_check_names, load_profiles
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.engine import (
    managed_java_executable,
    native_engine_pid,
    own_engine_recorded,
    process_identity,
)
from cairnmind.store import Store
from cairnmind.ui.schemas import inspect_ui_file
from cairnmind.ui.server import create_ui_app


def _init_git_repo(root: Path, files: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "core.autocrlf", "false"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "tester@example.invalid"], check=True)
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)


def test_corrupt_process_json_hardening_across_all_engine_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    arcade_dir = data_dir / "arcade"
    arcade_dir.mkdir(parents=True)
    settings = Settings.load(data_dir, create=True)
    proc_file = arcade_dir / "process.json"

    def forbid_pid_probe(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("corrupt process.json must not probe OS PID")

    monkeypatch.setattr(process_identity, "command_line", forbid_pid_probe)
    monkeypatch.setattr(process_identity, "alive", forbid_pid_probe)

    invalid_payloads = [
        f'{{"pid": Infinity, "url": "{settings.arcade_url}"}}',
        f'{{"pid": false, "url": "{settings.arcade_url}"}}',
        f'{{"pid": 0, "url": "{settings.arcade_url}"}}',
        f'{{"pid": -5, "url": "{settings.arcade_url}"}}',
        f'{{"pid": 1.5, "url": "{settings.arcade_url}"}}',
        f'{{"pid": true, "url": "{settings.arcade_url}"}}',
        json.dumps([1, 2, 3]),
        json.dumps({"url": settings.arcade_url}),
    ]
    for raw in invalid_payloads:
        proc_file.write_text(raw, encoding="utf-8", newline="\n")
        with pytest.raises(ArcadeError, match="unknown"):
            native_engine_pid(settings)
        assert managed_java_executable(settings) is None
        assert own_engine_recorded(settings) is False


def test_ui_file_context_and_spa_fallback_handle_bad_paths_without_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "X = 1\n"})
    store = Store(tmp_path / "data", backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        app = create_ui_app(
            store=store,
            settings=store.settings,
            default_project=proj["id"],
            host="127.0.0.1",
            port=4310,
        )
        headers = {
            "Host": "127.0.0.1:4310",
            "Authorization": f"Bearer {app.state.ui_auth.session_token}",
        }
        overlong = "a" * 300
        if sys.platform != "win32":
            status, _, _ = inspect_ui_file(repo, overlong, allow_in_root_absolute=False)
            assert status == "bad_request"
            status_abs, _, _ = inspect_ui_file(repo, str(repo / overlong), allow_in_root_absolute=True)
            assert status_abs in ("bad_request", "forbidden")

        with TestClient(app, base_url="http://127.0.0.1:4310") as client:
            if sys.platform != "win32":
                resp = client.get("/api/ui/file-context", params={"path": overlong}, headers=headers)
                assert resp.status_code == 400
            orig_res = Path.resolve

            def enmetoolong_resolve(self: Path, *args: object, **kwargs: object) -> Path:
                if self.name == "overlong_sim.py":
                    raise OSError(errno.ENAMETOOLONG, "Name too long")
                return orig_res(self, *args, **kwargs)  # type: ignore[arg-type]

            with monkeypatch.context() as mp:
                mp.setattr(Path, "resolve", enmetoolong_resolve)
                assert inspect_ui_file(repo, "overlong_sim.py", allow_in_root_absolute=False)[0] == "bad_request"
                assert (
                    inspect_ui_file(repo, str(repo / "overlong_sim.py"), allow_in_root_absolute=True)[0]
                    in ("bad_request", "forbidden")
                )
                resp_sim = client.get("/api/ui/file-context", params={"path": "overlong_sim.py"}, headers=headers)
                assert resp_sim.status_code == 400
    finally:
        store.close()

    # Simulate symlink-loop RuntimeError during _resolve_ui_candidate without relying on OS symlinks.
    orig_resolve = Path.resolve

    def sim_loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "sim_loop.py":
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", sim_loop_resolve)
    assert inspect_ui_file(repo, "sim_loop.py", allow_in_root_absolute=False)[0] == "forbidden"
    monkeypatch.setattr(Path, "resolve", orig_resolve)

    # SPA fallback rejects NUL bytes, overlong segments, and circular symlinks cleanly.
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8", newline="\n")
    if sys.platform != "win32":
        loop_dist = dist / "loop"
        os.symlink(loop_dist, loop_dist)

    spa_app = create_ui_app(read_only=True, static_dir=dist, host="127.0.0.1", port=4310)
    with TestClient(spa_app, base_url="http://127.0.0.1:4310") as client:
        assert client.get("/tasks/123").status_code == 200
        assert client.get("/api/missing").status_code == 404
        assert client.get("/a%00b").status_code == 400
        if sys.platform != "win32":
            assert client.get("/" + ("a" * 300)).status_code == 400
            assert client.get("/loop").status_code == 404
        with monkeypatch.context() as mp:
            def loop_spa_resolve(self: Path, *args: object, **kwargs: object) -> Path:
                if self.name == "sim_spa_loop":
                    raise RuntimeError("Symlink loop from test")
                if self.name == "overlong_spa_sim":
                    raise OSError(errno.ENAMETOOLONG, "Name too long")
                return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

            mp.setattr(Path, "resolve", loop_spa_resolve)
            assert client.get("/sim_spa_loop").status_code == 404
            assert client.get("/overlong_spa_sim").status_code == 400


def test_verification_symlink_loops_convert_to_value_error_or_safe_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        real_repo = tmp_path / "real_loop_repo"
        _init_git_repo(real_repo, {"app.py": "X = 1\n"})
        (real_repo / ".cairnmind").mkdir()
        (real_repo / ".cairnmind" / "checks.toml").write_text(
            '[checks.unit]\nargv = ["true"]\ncwd = "loop_cwd"\n',
            encoding="utf-8",
            newline="\n",
        )
        real_loop = real_repo / "loop_cwd"
        os.symlink(real_loop, real_loop)
        real_store = Store(tmp_path / "real_data", backend="sqlite")
        try:
            real_proj = real_store.add_project("real-demo", real_repo)
            with pytest.raises(ValueError, match="worktree"):
                load_profiles(real_store, real_proj["id"])
            assert isinstance(run_pulse(real_store.settings, real_proj["id"], store=real_store), dict)
        finally:
            real_store.close()

    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "X = 1\n"})
    (repo / ".cairnmind").mkdir()
    (repo / ".cairnmind" / "checks.toml").write_text(
        '[checks.unit]\nargv = ["true"]\ncwd = "loop_cwd"\n',
        encoding="utf-8",
        newline="\n",
    )

    orig_resolve = Path.resolve

    def sim_loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name in ("loop_cwd", "loop_root"):
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", sim_loop_resolve)

    store = Store(tmp_path / "data", backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        with pytest.raises(ValueError, match="worktree"):
            load_profiles(store, proj["id"])

        task = {
            "id": "task-r65",
            "project_id": proj["id"],
            "metadata": {
                "acceptance_criteria": ["unit check passes"],
                "criterion_checks": {"unit check passes": "unit"},
            },
        }
        rows = criteria_status(store, task)
        assert len(rows) == 1
        assert rows[0]["status"] == "machine_unknown"

        pulse = run_pulse(store.settings, proj["id"], store=store)
        assert isinstance(pulse, dict)
        assert declared_check_names(tmp_path / "loop_root") is None
    finally:
        store.close()
