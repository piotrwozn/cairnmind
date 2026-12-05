"""Release-gate Round 62 regression tests (#848)."""
from __future__ import annotations

import errno
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cairnmind import __version__, cli
from cairnmind.cli_cmds.service_version import instance_id
from cairnmind.config import Settings
from cairnmind.memory import pulse as pulse_mod
from cairnmind.memory.pulse import _has_link_along, _source_relative_path, run_pulse
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal import path_spelling as path_spelling_mod
from cairnmind.pal.path_spelling import (
    _existing_ancestor,
    canonical_disk_path,
    ignores_case,
    path_within,
    relative_path_within,
    resolve_under_roots,
    same_path,
)
from cairnmind.service import create_app
from cairnmind.store import Store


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


def test_path_spelling_existing_ancestor_handles_oserror_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    c_root = canonical_disk_path(root)
    overlong = root / ("a" * 5000) / "child.py"

    assert _existing_ancestor(overlong) == c_root or _existing_ancestor(overlong).exists()
    assert same_path(overlong, overlong) is True
    assert path_within(overlong, root) is True
    assert relative_path_within(overlong, root) == ("a" * 5000) + "/child.py"
    resolved = resolve_under_roots(overlong, (root,))
    assert resolved is not None and same_path(resolved[0], root)
    sub = root / "sub"
    sub.mkdir()
    assert isinstance(ignores_case(overlong), bool)
    resolved_nested = resolve_under_roots(overlong, (root, sub))
    assert resolved_nested is not None and same_path(resolved_nested[0], root)

    real_exists = Path.exists
    denied = root / "denied" / "inner"

    def guarded_exists(self: Path) -> bool:
        if self == denied or self == denied.parent:
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", guarded_exists)
    ancestor = _existing_ancestor(denied)
    assert ancestor == root
    assert same_path(denied, denied) is True
    assert resolve_under_roots(denied, (root,)) is not None

    monkeypatch.setattr(path_spelling_mod, "is_link", lambda _p: (_ for _ in ()).throw(PermissionError(13, "EACCES")))
    assert resolve_under_roots(sub / "file.py", (root, sub)) is not None

    monkeypatch.setattr(pulse_mod, "is_link", lambda _p: (_ for _ in ()).throw(PermissionError(13, "EACCES")))
    assert _has_link_along(root, "sub/file.py") is True


def test_status_cli_and_http_session_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "memory"
    settings = Settings.load(data_dir, create=True)
    repo_a = tmp_path / "proj-a"
    repo_b = tmp_path / "proj-b"
    repo_a.mkdir()
    repo_b.mkdir()

    store = Store(data_dir, settings=settings)
    try:
        proj_a = store.add_project("proj-a", repo_a)
        proj_b = store.add_project("proj-b", repo_b)
        pid_a = proj_a["id"]
        pid_b = proj_b["id"]
        store.snapshot(pid_a, "manual://a", "Project A fact", "manual")
        store.snapshot(pid_b, "manual://b", "Project B secret", "manual")
        SessionManager(store, settings).prepare(pid_a, "claude", str(repo_a), "sess-a", "startup")

        # 1. CLI refuses whole-store or blank-project status when a model session is active and sends no HTTP request.
        original_client = httpx.Client
        monkeypatch.setenv("CAIRNMIND_SESSION_ID", "sess-a")
        monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: pytest.fail("Unscoped session status must not hit HTTP"))
        for bad_args in (["status"], ["status", "--project", ""], ["status", "--project", "   "]):
            res_unscoped = CliRunner().invoke(cli.app, ["--data-dir", str(data_dir), *bad_args])
            assert res_unscoped.exit_code != 0
            assert "whole-store status" in res_unscoped.output

        # 2. CLI forwards session_id when querying status for its own project.
        seen: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, json={"service": "cairnmind", "version": __version__,
                                                 "instance": instance_id(settings)})
            seen.append(dict(request.url.params))
            return httpx.Response(200, json={"projects": 1})

        monkeypatch.setattr(
            cli.httpx,
            "Client",
            lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handler)),
        )
        res_scoped = CliRunner().invoke(cli.app, ["--data-dir", str(data_dir), "status", "--project", pid_a])
        assert res_scoped.exit_code == 0, res_scoped.output
        assert seen and seen[0].get("session_id") == "sess-a"

        # 3. Direct HTTP GET /status enforces session authorization and scopes service-wide fields.
        headers = {"Authorization": f"Bearer {settings.token}"}
        app = create_app(settings, store=store, start_worker=False, ollama=object())
        with TestClient(app, headers=headers) as client:
            en = client.post("/background-inference/enable", json={"project": pid_b})
            assert en.status_code == 200, en.text

            unbound = client.get("/status")
            assert unbound.status_code == 200
            unbound_data = unbound.json()
            assert "deleted_projects" in unbound_data
            assert pid_b in unbound_data["background"]["inference"]["project_ids"]

            missing_proj = client.get("/status", params={"session_id": "sess-a"})
            assert missing_proj.status_code == 400

            empty_sid = client.get("/status", params={"project": pid_a, "session_id": ""})
            assert empty_sid.status_code == 400

            cross_proj = client.get("/status", params={"project": pid_b, "session_id": "sess-a"})
            assert cross_proj.status_code == 400

            own_proj = client.get("/status", params={"project": pid_a, "session_id": "sess-a"})
            assert own_proj.status_code == 200, own_proj.text
            own_data = own_proj.json()
            assert own_data["projects"] == 1
            assert own_data["unassigned_sources"] == 0
            assert own_data["inbox"] == 0
            assert own_data["inference_queue"] == 0
            assert own_data["cached_answers"] == 0
            assert "deleted_projects" not in own_data
            assert pid_b not in own_data["background"]["inference"]["project_ids"]
            for hidden_key in ("scan_errors", "embedding_missing", "embedding_held_back"):
                assert hidden_key not in own_data["background"]
            assert own_data["background"]["scanner_error"] is None
            assert own_data["background"]["scip_error"] is None
            assert own_data["background"]["memory_error"] is None
    finally:
        store.close()


def test_pulse_source_relative_path_and_drift_enforce_root_uri_and_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "mono"
    child = parent / "packages" / "sub"
    sibling = tmp_path / "sibling"
    _init_git_repo(
        parent,
        {
            "app.py": "APP = 1\n",
            "packages/sub/mod.py": "MOD = 1\n",
            "src/ok.py": "OK = 1\n",
            "src/other.py": "OTHER = 1\n",
        },
    )
    _init_git_repo(sibling, {"app.py": "APP = 1\n"})

    c_parent = canonical_disk_path(parent)
    c_child = canonical_disk_path(child)
    c_sibling = canonical_disk_path(sibling)

    # 1. Conflicting metadata.path vs uri, remote scheme, or control chars fail closed.
    bad_sources = [
        {"id": "s1", "kind": "code", "uri": (c_parent / "src" / "other.py").as_uri(),
         "metadata": {"root": str(c_parent), "path": "src/ok.py"}},
        {"id": "s2", "kind": "code", "uri": "https://example.invalid/app.py",
         "metadata": {"root": str(c_parent), "path": "app.py"}},
        {"id": "s3", "kind": "code", "uri": "app.py\x1b[31m",
         "metadata": {"path": "app.py"}},
        {"id": "s4", "kind": "code", "uri": (c_parent / "app.py").as_uri(),
         "metadata": {"root": str(c_sibling), "path": "app.py"}},
    ]
    if sys.platform != "win32":
        bad_sources.append(
            {"id": "s4b", "kind": "code", "uri": ("a" * 5000) + "/x.py",
             "metadata": {"path": ("a" * 5000) + "/x.py"}}
        )
    for src in bad_sources:
        assert _source_relative_path(src, c_parent) is None, src

    orig_resolve = Path.resolve

    def sim_enametoolong(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name == "overlong_pulse_sim.py":
            raise OSError(errno.ENAMETOOLONG, "Name too long")
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", sim_enametoolong)
        assert _source_relative_path(
            {"id": "s4b-sim", "kind": "code", "uri": "overlong_pulse_sim.py",
             "metadata": {"path": "overlong_pulse_sim.py"}},
            c_parent,
        ) is None

    # Case-sensitive disagreement between uri and metadata.path fails closed when icase is False.
    with monkeypatch.context() as mp:
        mp.setattr(pulse_mod, "ignores_case", lambda _p: False)
        if sys.platform != "win32":
            cs_mismatch = {"id": "s-cs", "kind": "code", "uri": (c_parent / "src" / "ok.py").as_uri(),
                           "metadata": {"root": str(c_parent), "path": "src/OK.py"}}
            assert _source_relative_path(cs_mismatch, c_parent) is None
        cs_rel_mismatch = {"id": "s-cs-rel", "kind": "code", "uri": "src/ok.py",
                           "metadata": {"path": "src/OK.py"}}
        assert _source_relative_path(cs_rel_mismatch, c_parent) is None

    # macOS NFC/NFD-mixed uri and metadata.path remain accepted as the same path.
    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "darwin")
        mp.setattr(pulse_mod, "ignores_case", lambda _p: True)
        nfc_abs_src = {"id": "s-nfc-1", "kind": "code", "uri": (c_parent / "caf\u00e9.py").as_uri(),
                       "metadata": {"root": str(c_parent), "path": "cafe\u0301.py"}}
        assert _source_relative_path(nfc_abs_src, c_parent) is not None
        nfc_rel_src = {"id": "s-nfc-2", "kind": "code", "uri": "caf\u00e9.py",
                       "metadata": {"path": "cafe\u0301.py"}}
        assert _source_relative_path(nfc_rel_src, c_parent) is not None

    # 2. Nested child root owns its subtree; parent refuses claiming it, while sibling root cannot match.
    nested_abs = {"id": "s5", "kind": "code", "uri": (c_child / "mod.py").as_uri(),
                  "metadata": {"path": str(c_child / "mod.py")}}
    assert _source_relative_path(nested_abs, c_parent, roots=(c_parent, c_child)) is None
    assert _source_relative_path(nested_abs, c_child, roots=(c_parent, c_child)) == "mod.py"

    nested_rel = {"id": "s6", "kind": "code", "uri": "packages/sub/mod.py",
                  "metadata": {"root": str(c_parent), "path": "packages/sub/mod.py"}}
    assert _source_relative_path(nested_rel, c_parent, roots=(c_parent, c_child)) is None

    # 3. Rootless relative path rejected when multiple project roots exist, allowed for single root or pinned root.
    rootless = {"id": "s7", "kind": "code", "uri": "app.py", "metadata": {"path": "app.py"}}
    assert _source_relative_path(rootless, c_parent, roots=(c_parent, c_sibling)) is None
    assert _source_relative_path(rootless, c_parent, roots=(c_parent,)) == "app.py"
    pinned = {"id": "s8", "kind": "code", "uri": "app.py", "metadata": {"root": str(c_parent), "path": "app.py"}}
    assert _source_relative_path(pinned, c_parent, roots=(c_parent, c_sibling)) == "app.py"

    # 4. End-to-end run_pulse isolation across sibling worktrees with modified file under mismatched root.
    data_dir = tmp_path / "db"
    settings = Settings.load(data_dir, create=True)
    store = Store(data_dir, settings=settings)
    try:
        proj = store.add_project("r62-pulse", parent)
        pid = proj["id"]
        store.add_project_root(pid, child)
        store.add_project_root(pid, sibling)

        sib_src = store.snapshot(
            pid,
            (c_sibling / "app.py").as_uri(),
            "APP = 1\n",
            "code",
            {"root": str(c_sibling), "path": "app.py"},
        )
        store.remember(
            pid,
            {"kind": "fact", "key": "sib-fact", "content": "Sibling file check",
             "metadata": {"worktree": str(c_sibling)}},
            [sib_src["id"]],
        )
        # Modify sibling/app.py so a root-confusion bug would falsely report drift on parent.
        (sibling / "app.py").write_text("APP = 2\n", encoding="utf-8", newline="\n")
        rep_parent = run_pulse(settings, pid, worktree=parent, store=store)
        assert rep_parent["drift_files"] == [], rep_parent
        assert rep_parent["status"] == "healthy", rep_parent
    finally:
        store.close()
