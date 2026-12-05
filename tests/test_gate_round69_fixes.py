"""Regression tests for Round 69 hardening (#855): external MCP with deleted/unreadable CWD."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from cairnmind.config import Settings, env_names
from cairnmind.mcp.mcp_server import ServiceClient, _resolve_base_dir, _resolve_local_project


def test_external_mcp_deleted_or_unreadable_cwd_falls_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("SESSION_ID", "PACKET_ID"):
        for key in env_names(name):
            monkeypatch.delenv(key, raising=False)

    def missing_cwd() -> Path:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(Path, "cwd", staticmethod(missing_cwd))
    assert _resolve_base_dir("myproj") is None

    def loop_expanduser(_self: Path) -> Path:
        raise RuntimeError("Symlink loop during expanduser")

    with monkeypatch.context() as mp:
        mp.setattr(Path, "expanduser", loop_expanduser)
        assert _resolve_local_project("~/missing") == "~/missing"

    client = ServiceClient(Settings(data_dir=tmp_path), external={"project": "myproj", "worktree": None})
    seen: list[tuple[str, str, dict[str, Any] | None]] = []

    async def fake_send(
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None,
        params: dict[str, Any] | None,
        *,
        allow_list: bool = False,
        adopt: bool = False,
    ) -> dict[str, Any]:
        del params, allow_list
        seen.append((method, endpoint, payload))
        if endpoint == "/projects":
            return {"items": [{"id": "p1", "name": "myproj"}]}
        if endpoint == "/sessions/prepare":
            assert adopt is True
            assert payload == {
                "project": "myproj",
                "client": "external",
                "worktree": None,
                "reason": "startup",
            }
            client.session_id = "s1"
            return client._adopt({"session_id": "s1", "packet": {"id": "pk1", "hash": "h1"}})
        raise AssertionError(f"Unexpected endpoint: {method} {endpoint}")

    monkeypatch.setattr(client, "_send", fake_send)
    res = asyncio.run(client._start_external())
    assert res["session_id"] == "s1"
    assert client.packet_id == "pk1"
    assert [ep for _, ep, _ in seen] == ["/projects", "/sessions/prepare"]

    if sys.platform != "win32":
        monkeypatch.undo()
        orig_cwd = os.getcwd()
        vanished = tmp_path / "vanished_cwd"
        vanished.mkdir()
        try:
            os.chdir(vanished)
            vanished.rmdir()
            assert _resolve_base_dir("myproj") is None
        finally:
            os.chdir(orig_cwd)
