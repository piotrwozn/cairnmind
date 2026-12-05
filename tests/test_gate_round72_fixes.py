"""Regression tests for Round 72 hardening (#858): _resolve_cli_path OSError propagation & connect-only SQLite parity."""
from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from cairnmind.cli_cmds.projects import _resolve_cli_path
from cairnmind.config import Settings, env_names


def test_resolve_cli_path_propagates_oserror_and_bounds_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "does_not_exist"
    with pytest.raises(FileNotFoundError):
        _resolve_cli_path(missing, strict=True)

    orig_resolve = Path.resolve

    def long_path_oserror(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name.startswith("too_long_"):
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(self))
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", long_path_oserror)
        with pytest.raises(OSError) as exc_info:
            _resolve_cli_path(tmp_path / ("too_long_" + "a" * 600), strict=False)
        assert exc_info.value.errno == errno.ENAMETOOLONG

    def symlink_loop(self: Path, *args: object, **kwargs: object) -> Path:
        if self.name.startswith("loop_"):
            raise RuntimeError("Symlink loop from " + "x" * 600)
        return orig_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", symlink_loop)
        with pytest.raises(ValueError, match="Invalid path:") as loop_exc:
            _resolve_cli_path(tmp_path / ("loop_" + "b" * 600), strict=True)
        assert len(str(loop_exc.value)) < 500


def test_settings_load_create_skips_arcade_password_for_connect_only_under_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("ARCADE_PASSWORD", "ARCADE_URL", "ARCADE_CONNECT_URL", "STORAGE_BACKEND", "BACKEND", "DB_PATH"):
        for key in env_names(name):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "sqlite")

    # Case A: connect-only loopback target must not get a persisted generated password under SQLite.
    loopback_dir = tmp_path / "connect_loopback"
    with monkeypatch.context() as mp:
        mp.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "http://127.0.0.1:12480")
        loaded = Settings.load(loopback_dir, create=True)
        assert loaded.arcade_password == ""
        saved = json.loads((loopback_dir / "config.json").read_text(encoding="utf-8"))
        assert saved.get("arcade_password", "") == ""

    # Case B: remote ArcadeDB host must not get a persisted generated password under SQLite.
    remote_dir = tmp_path / "remote_host"
    with monkeypatch.context() as mp:
        mp.setenv("CAIRNMIND_ARCADE_URL", "https://db.example.org")
        loaded = Settings.load(remote_dir, create=True)
        assert loaded.arcade_password == ""
        saved = json.loads((remote_dir / "config.json").read_text(encoding="utf-8"))
        assert saved.get("arcade_password", "") == ""

    # Fresh local SQLite store without connect-only/remote settings still keeps local SQLite password parity.
    local_dir = tmp_path / "local_sqlite"
    local_loaded = Settings.load(local_dir, create=True)
    assert bool(local_loaded.arcade_password)
