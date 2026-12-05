"""Release-gate Round 67 regression tests (#853)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from conftest import own_module
from fastapi.testclient import TestClient

from cairnmind.cli_cmds.doctor_preflight import (
    doctor_mcp_handshake,
    security_guards_status,
    storage_preflight,
)
from cairnmind.config import Settings
from cairnmind.mcp.mcp_presets import build_server_entry, discover_configured_presets
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.project_clone import prepare_destination
from cairnmind.service import create_app
from cairnmind.store import Store
from cairnmind.terminal import cockpit
from cairnmind.terminal.cockpit_state import CockpitState, ProjectDiscovery, normalize_path


class _MinimalRuntime:
    def list_runs(self) -> list[dict]:
        return []

    def start_auth(self, client: str) -> dict:
        return {"id": f"auth-{client}", "client": client}


def _cockpit_test_client(tmp_path: Path, project_root: Path):
    settings = Settings.load(tmp_path / "cockpit-data", create=True)
    CockpitState(settings).update({
        "profiles": [
            {"id": "codex", "label": "Codex", "client": "codex"},
            {"id": "claude", "label": "Claude", "client": "claude"},
        ]
    })

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/projects":
            return httpx.Response(200, json=[{"id": "p1", "name": "Demo", "root": str(project_root)}])
        if request.url.path == "/project-roots":
            return httpx.Response(200, json={"roots": [str(project_root)], "unavailable": []})
        return httpx.Response(200, json={})

    app = cockpit.create_cockpit_app(
        settings,
        public_url="http://127.0.0.1:8766",
        runtime=_MinimalRuntime(),
        proxy_transport=httpx.MockTransport(upstream_handler),
    )
    client = TestClient(app, base_url="http://127.0.0.1:8766", raise_server_exceptions=False)
    res_t = client.post("/_control/ticket", headers={"authorization": f"Bearer {settings.token}"})
    assert res_t.status_code == 200
    res_e = client.post(
        "/auth/exchange",
        json={"ticket": res_t.json()["ticket"]},
        headers={"origin": "http://127.0.0.1:8766"},
    )
    assert res_e.status_code == 200
    headers = {"x-csrf-token": res_e.json()["csrf"], "origin": "http://127.0.0.1:8766"}
    return settings, client, headers


def test_cockpit_and_clone_handle_bad_paths_without_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    settings, client, headers = _cockpit_test_client(tmp_path, repo)

    orig_resolve = Path.resolve
    orig_expanduser = Path.expanduser

    def sim_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "sim_loop":
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    def sim_expanduser(self: Path) -> Path:
        if str(self).startswith("~nonexistent_user_xyz_999"):
            raise RuntimeError("Could not determine home directory.")
        return orig_expanduser(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", sim_resolve)
        mp.setattr(Path, "expanduser", sim_expanduser)

        for bad_raw in ("~nonexistent_user_xyz_999", str(tmp_path / "sim_loop")):
            with pytest.raises(ValueError, match="valid folder path"):
                normalize_path(bad_raw)

            r_proj = client.post("/api/projects", headers=headers, json={"name": "x", "root": bad_raw})
            assert r_proj.status_code == 400
            r_insp = client.post("/api/projects/inspect", headers=headers, json={"root": bad_raw})
            assert r_insp.status_code == 400
            r_clone_d = client.post(
                "/api/projects/clone",
                headers=headers,
                json={"repo": "https://github.com/octocat/Hello-World.git", "destination": bad_raw},
            )
            assert r_clone_d.status_code == 422
            r_clone_p = client.post(
                "/api/projects/clone",
                headers=headers,
                json={"repo": "https://github.com/octocat/Hello-World.git", "parent": bad_raw},
            )
            assert r_clone_p.status_code == 422
            r_set = client.put("/api/settings", headers=headers, json={"scan_roots": [bad_raw]})
            assert r_set.status_code == 400
            r_disc = client.post("/api/discovery", headers=headers, json={"roots": [bad_raw]})
            assert r_disc.status_code == 400
            r_run = client.post(
                "/api/client-runs",
                headers=headers,
                json={"project": "p1", "idempotency_key": f"k-{bad_raw}", "profile_id": "codex", "worktree": bad_raw},
            )
            assert r_run.status_code == 400
            r_stage = client.get("/api/stage", params={"project": "p1", "worktree": bad_raw})
            assert r_stage.status_code == 400

        overlong = str(tmp_path / ("a" * 300))
        assert client.post("/api/projects/inspect", headers=headers, json={"root": overlong}).status_code == 422
        assert (
            client.post(
                "/api/projects/clone",
                headers=headers,
                json={"repo": "https://github.com/octocat/Hello-World.git", "destination": overlong},
            ).status_code
            == 422
        )
        assert client.put("/api/settings", headers=headers, json={"scan_roots": [overlong]}).status_code == 400
        with pytest.raises(ValueError, match="exist and be unique"):
            ProjectDiscovery().start([overlong])
        if sys.platform != "win32":
            with pytest.raises(ValueError):
                prepare_destination(Path(overlong), settings.data_dir)
            with pytest.raises(ValueError, match="valid folder path"):
                prepare_destination(Path("~nonexistent_user_xyz_999"), settings.data_dir)

        orig_expanduser = Path.expanduser

        def sim_bad_home(self: Path) -> Path:
            if str(self).startswith("~nonexistent_user_xyz_999"):
                raise RuntimeError("Could not determine home directory.")
            return orig_expanduser(self)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "resolve", sim_resolve)
            mp.setattr(Path, "expanduser", sim_bad_home)
            with pytest.raises(ValueError, match="valid folder path"):
                prepare_destination(Path(str(tmp_path / "loop_dir_target")), settings.data_dir)
            with pytest.raises(ValueError, match="valid folder path"):
                prepare_destination(Path("~nonexistent_user_xyz_999"), settings.data_dir)

    if sys.platform != "win32":
        loop_path = tmp_path / "real_loop"
        os.symlink(loop_path, loop_path)
        for route, payload in (
            ("/api/projects", {"name": "x", "root": str(loop_path)}),
            ("/api/projects/inspect", {"root": str(loop_path)}),
        ):
            assert client.post(route, headers=headers, json=payload).status_code == 400


def test_service_endpoints_and_store_handle_runtime_and_overlong_paths_without_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = Store(tmp_path / "service-data", backend="sqlite")
    try:
        proj = store.add_project("demo", repo)
        app = create_app(store.settings, start_worker=False, store=store)
        headers = {"Authorization": f"Bearer {store.settings.token}"}
        client = TestClient(app, raise_server_exceptions=False)

        snap_dir = repo / "snap_pkg"
        snap_dir.mkdir()
        (snap_dir / "manifest.json").write_text("{}", encoding="utf-8", newline="\n")

        orig_resolve = Path.resolve
        orig_expanduser = Path.expanduser

        def sim_resolve(self: Path, *args: object, **kwargs: object) -> Path:
            if self.name == "sim_loop":
                raise RuntimeError("Symlink loop from test")
            return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

        def sim_expanduser(self: Path) -> Path:
            if str(self).startswith("~nonexistent_user_xyz_999"):
                raise RuntimeError("Could not determine home directory.")
            return orig_expanduser(self)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "resolve", sim_resolve)
            mp.setattr(Path, "expanduser", sim_expanduser)

            for bad_wt in ("~nonexistent_user_xyz_999", str(tmp_path / "sim_loop")):
                r_plan = client.post("/plans/next", headers=headers, json={"project": proj["id"], "worktree": bad_wt})
                assert r_plan.status_code == 400
                r_brief = client.get("/brief", headers=headers, params={"project": proj["id"], "worktree": bad_wt})
                assert r_brief.status_code == 400
                r_insp = client.get(
                    "/inspector/records", headers=headers, params={"project": proj["id"], "worktree": bad_wt}
                )
                assert r_insp.status_code == 400
                r_imp = client.get(
                    "/inspector/impact", headers=headers, params={"project": proj["id"], "worktree": bad_wt}
                )
                assert r_imp.status_code in (400, 422)
                r_ctx = client.get(
                    "/context", headers=headers, params={"project": proj["id"], "worktree": bad_wt, "q": "demo"}
                )
                assert r_ctx.status_code in (400, 422)

                with pytest.raises(ValueError):
                    store.resolve_project(bad_wt)
                with pytest.raises(ValueError):
                    PlanManager(store)._worktree(store, proj["id"], bad_wt)
                with pytest.raises(ValueError):
                    MemoryManager(store)._scope(proj["id"], bad_wt)

            with pytest.raises(ValueError):
                MemoryManager(store).import_snapshot(snap_dir, str(tmp_path / "sim_loop"))
            overlong = str(tmp_path / ("b" * 300))
            with pytest.raises(ValueError):
                store.resolve_project(overlong)
            with pytest.raises(ValueError):
                MemoryManager(store).import_snapshot(snap_dir, overlong)
            r_import = client.post(
                "/memory/import",
                headers=headers,
                json={"path": str(snap_dir), "root": overlong, "dry_run": True},
            )
            assert r_import.status_code == 400
    finally:
        store.close()


def test_folder_picker_browse_and_doctor_preflight_handle_runtime_and_permission_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairnmind.terminal import terminal_ui
    from cairnmind.terminal.terminal_ui import FolderPicker

    picker = FolderPicker(tmp_path)
    notices: list[str] = []
    focused = {"count": 0}

    class FakeNotice:
        def update(self, msg: object) -> None:
            notices.append(str(msg))

    class FakeInput:
        value = ""

        def focus(self) -> None:
            focused["count"] += 1

    monkeypatch.setattr(picker, "t", lambda s: s)
    monkeypatch.setattr(
        picker,
        "query_one",
        lambda selector, *_a: FakeNotice() if selector == "#folder-notice" else FakeInput(),
    )

    async def fake_to_thread(_fn: object) -> object:
        raise RuntimeError("Symlink loop from test")

    own_module(monkeypatch, terminal_ui, "asyncio", to_thread=fake_to_thread)
    browse_coro = FolderPicker.browse.__wrapped__  # type: ignore[attr-defined]
    asyncio.run(browse_coro(picker, str(tmp_path)))
    assert notices and focused["count"] == 1

    # doctor_preflight & discover_configured_presets tolerate RuntimeError and PermissionError cleanly.
    settings = Settings.load(tmp_path / "doc-data", create=True)
    repo = tmp_path / "doc-repo"
    repo.mkdir()
    orig_resolve = Path.resolve

    def sim_loop_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "doc-repo":
            raise RuntimeError("Symlink loop from test")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", sim_loop_resolve)
        pre = storage_preflight(settings, repo)
        assert isinstance(pre, dict) and "writable" in pre
        guards = security_guards_status(settings, repo)
        assert guards["snapshot_profile"] == "none"
        hs = doctor_mcp_handshake(settings, repo)
        assert hs["ok"] is False and "resolved" in (hs.get("error") or "")
        entry, _ = build_server_entry("vscode", settings, repo, scope="project")
        assert isinstance(entry, dict)

    # Simulated PermissionError on exists/is_dir/is_file.
    orig_exists = Path.exists

    def sim_eacces_exists(self: Path) -> bool:
        if "blocked_cfg" in str(self):
            raise PermissionError(13, "Permission denied")
        return orig_exists(self)

    home_dir = tmp_path / "home"
    (home_dir / ".cursor" / "blocked_cfg").mkdir(parents=True)
    (home_dir / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"cairnmind": {"command": "cm", "args": []}}}),
        encoding="utf-8",
        newline="\n",
    )
    with monkeypatch.context() as mp:
        mp.setattr(Path, "exists", sim_eacces_exists)
        found = discover_configured_presets(project_root=repo, home=home_dir)
        assert isinstance(found, list)

    with monkeypatch.context() as mp:
        orig_exp = Path.expanduser

        def sim_user_expanduser(self: Path) -> Path:
            if str(self).startswith("~nonexistent_user_xyz_999"):
                raise RuntimeError("Could not determine home directory.")
            return orig_exp(self)

        mp.setattr(Path, "expanduser", sim_user_expanduser)
        found_bad = discover_configured_presets(project_root=Path("~nonexistent_user_xyz_999/repo"), home=home_dir)
        assert isinstance(found_bad, list)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "cwd", classmethod(lambda _cls: (_ for _ in ()).throw(FileNotFoundError(2, "missing cwd"))))
        found_no_cwd = discover_configured_presets(project_root=None, home=home_dir)
        assert isinstance(found_no_cwd, list)

    if sys.platform != "win32" and getattr(os, "geteuid", lambda: 1)() != 0:
        unreadable = repo / ".memory"
        unreadable.mkdir()
        cursor_dir = home_dir / ".cursor"
        _settings, c_client, c_headers = _cockpit_test_client(tmp_path / "c2", repo)
        try:
            os.chmod(unreadable, 0o000)
            os.chmod(cursor_dir, 0o000)
            assert isinstance(storage_preflight(settings, repo), dict)
            assert security_guards_status(settings, repo)["snapshot_profile"] == "none"
            assert isinstance(discover_configured_presets(project_root=repo, home=home_dir), list)
            insp_resp = c_client.post("/api/projects/inspect", headers=c_headers, json={"root": str(repo)})
            assert insp_resp.status_code == 200
            assert insp_resp.json()["memory_snapshot"] is None
            assert c_client.get("/api/state").status_code == 200
        finally:
            os.chmod(unreadable, 0o700)
            os.chmod(cursor_dir, 0o700)
