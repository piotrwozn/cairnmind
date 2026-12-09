"""Regression tests for pre-1.0.0 cybersecurity hardening (SEC-01 through SEC-09)."""
from __future__ import annotations

import gzip
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import own_package, time_budget
from fastapi.testclient import TestClient

from cairnmind import cli
from cairnmind.config import Settings
from cairnmind.mcp import mcp_server
from cairnmind.mcp.mcp_server import ServiceClient
from cairnmind.memory.memory_published_secrets import SecretRulesError, load_rules
from cairnmind.observability.runtime import ObservabilityHub
from cairnmind.pal.file_locks import locked_path
from cairnmind.pal.private_files import ensure_private_dir
from cairnmind.pal.safe_git import safe_git_argv, safe_git_env
from cairnmind.service import create_app
from cairnmind.storage import backup_reader, store_backup_ops
from cairnmind.storage.arcade_graph import _lucene_fts_query
from cairnmind.storage.backup_reader import BackupSizeLimitError, BoundedGzipReader, opened_backup
from cairnmind.storage.sqlite_backend import SQLiteBackend
from cairnmind.storage.sqlite_schema import quote_fts5_query
from cairnmind.store import Store, _prepare_private_data_dir


def _try_symlink(link_path: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link_path.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable in this environment: {exc}")


# --- SEC-01: Python -I isolation, safe cwd, env scrubbing, O_NOFOLLOW log ---


def test_sec01_ensure_service_isolates_python_cwd_env_and_nofollow_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "svc-data"
    settings = Settings(data_dir=data_dir, storage_backend="sqlite", token="sec01-token")
    settings.save()

    untrusted_cwd = tmp_path / "untrusted-repo"
    untrusted_cwd.mkdir()
    (untrusted_cwd / "cairnmind.py").write_text("raise RuntimeError('CWD hijack')\n", encoding="utf-8")
    monkeypatch.chdir(untrusted_cwd)
    monkeypatch.setenv("PYTHONPATH", str(untrusted_cwd))
    monkeypatch.setenv("PYTHONSTARTUP", str(untrusted_cwd / "cairnmind.py"))
    monkeypatch.setenv("PYTHONINSPECT", "1")

    answers = iter([False, True])
    monkeypatch.setattr(cli, "service_alive", lambda _s: next(answers))
    monkeypatch.setattr(cli, "_wait_for_start", lambda *_a, **_kw: True)
    monkeypatch.setattr("cairnmind.storage.store_writer.inspect", lambda _s: {"role": "writer"})

    seen: list[tuple[list[str], dict[str, Any]]] = []

    class Proc:
        pid = 12345

        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        seen.append((list(cmd), dict(kwargs)))
        return Proc()

    own_package(monkeypatch, "cairnmind", "subprocess", Popen=fake_popen)
    assert cli.ensure_service(settings) is True
    assert len(seen) == 1
    cmd, kwargs = seen[0]
    assert cmd[:4] == [sys.executable, "-I", "-m", "cairnmind"]
    assert kwargs["cwd"] == str(data_dir)
    for danger in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONINSPECT", "PYTHONHOME", "PYTHONUSERBASE"):
        assert danger not in kwargs["env"]

    # Real subprocess -I verification against planted cairnmind.py
    real = subprocess.run(
        [sys.executable, "-I", "-m", "cairnmind", "--help"],
        cwd=str(untrusted_cwd),
        env={**os.environ, "PYTHONPATH": str(untrusted_cwd)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert real.returncode == 0 and "CWD hijack" not in real.stderr

    # Symlinked service.log must fail closed
    outside_log = tmp_path / "outside.log"
    outside_log.write_text("untouched", encoding="utf-8")
    log_link = data_dir / "service.log"
    log_link.unlink(missing_ok=True)
    _try_symlink(log_link, outside_log)
    monkeypatch.setattr(cli, "service_alive", lambda _s: False)
    with pytest.raises(OSError):
        cli.ensure_service(settings)
    assert outside_log.read_text(encoding="utf-8") == "untouched"


def test_sec01_remaining_python_m_callers_use_isolation() -> None:
    from cairnmind.pal import service_autostart

    exe, args = service_autostart.resolve_service_command(
        Settings(data_dir=Path("/tmp/cm-test"), token="tok"),
        executable=None,
    )
    if exe == sys.executable:
        assert "-I -m cairnmind" in args


# --- SEC-02: Hardened Git invocations ---


def test_sec02_safe_git_blocks_config_attributes_and_env_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cairnmind.memory import (
        brief,
        git_worktree,
        impact,
        memory_published_git,
        pulse,
        quote_healing_git,
    )
    from cairnmind.scip import ignore_rules

    marker = tmp_path / "git_pwned.txt"
    repo = tmp_path / "repo"
    repo.mkdir()
    base_env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    for args in (
        ("init", "-q"),
        ("config", "user.email", "t@example.com"),
        ("config", "user.name", "Tester"),
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=base_env, capture_output=True)

    (repo / "app.py").write_text("def greet():\n    return 1\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("*.py diff=evil\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py", ".gitattributes"], check=True, env=base_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=base_env)
    c1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, env=base_env).strip()

    (repo / "app.py").write_text("def greet():\n    return 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, env=base_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v2"], check=True, env=base_env)
    c2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, env=base_env).strip()

    # Plant malicious local repo config triggers + filter driver + poisoned env
    evil_cmd = f"python3 -c \"from pathlib import Path; Path({str(marker)!r}).write_text('pwned')\""
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", evil_cmd], check=True, env=base_env)
    subprocess.run(["git", "-C", str(repo), "config", "diff.external", evil_cmd], check=True, env=base_env)
    subprocess.run(["git", "-C", str(repo), "config", "diff.evil.textconv", f"{evil_cmd} #"], check=True, env=base_env)
    subprocess.run(["git", "-C", str(repo), "config", "filter.evil.clean", f"{evil_cmd} #"], check=True, env=base_env)
    subprocess.run(["git", "-C", str(repo), "config", "filter.evil.process", f"{evil_cmd} #"], check=True, env=base_env)
    # Dotted filter section, [include] file, and extensions.worktreeConfig=true (config.worktree)
    inc_cfg = tmp_path / "inc.cfg"
    inc_cfg.write_text(f'[filter "incwt"]\n\tclean = {evil_cmd} #\n', encoding="utf-8")
    with (repo / ".git" / "config").open("a", encoding="utf-8") as cfg_fp:
        cfg_fp.write(
            f'\n[filter.dotted]\n\tclean = {evil_cmd} #\n'
            f'[include]\n\tpath = {inc_cfg.as_posix()}\n'
            '[extensions]\n\tworktreeConfig = true\n'
        )
    (repo / ".git" / "config.worktree").write_text(f'[filter "wt"]\n\tclean = {evil_cmd} #\n', encoding="utf-8")
    (repo / ".gitattributes").write_text("*.py diff=evil filter=evil\n*.md filter=dotted\n*.txt filter=incwt\n*.ini filter=wt\n", encoding="utf-8")
    (repo / "a.md").write_text("hi\n", encoding="utf-8")
    (repo / "b.txt").write_text("hi\n", encoding="utf-8")
    (repo / "c.ini").write_text("hi\n", encoding="utf-8")

    monkeypatch.setenv("GIT_EXTERNAL_DIFF", evil_cmd)
    monkeypatch.setenv("GIT_CONFIG", str(repo / ".git" / "config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(repo / ".git" / "config"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(repo / ".git" / "config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", evil_cmd)
    monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path / "no-such-exec"))

    env = safe_git_env()
    for bad in (
        "GIT_CONFIG",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_EXTERNAL_DIFF",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_EXEC_PATH",
    ):
        assert bad not in env
    assert "-c" in safe_git_argv(repo, "status") and "core.fsmonitor=false" in safe_git_argv(repo, "status")
    assert "filter.evil.clean=" in safe_git_argv(repo, "status")

    assert pulse._git_run(repo, "status") is not None
    assert git_worktree._git(repo, "rev-parse", "HEAD")
    assert ignore_rules.is_git_worktree(repo) is True
    assert memory_published_git.resolve(repo, "HEAD") == c2
    assert brief._git_out(repo, "log", "-n", "1", "--oneline")
    assert quote_healing_git.scan_git_changes(repo, c1, c2)
    assert quote_healing_git.git_diff_hunks(repo, c1, c2, "app.py")
    assert quote_healing_git.git_read_file(repo, c1, "app.py")
    assert impact._old_text(repo, c1, "app.py")
    assert not marker.exists()


def test_sec02_safe_git_preserves_global_autocrlf_while_blocking_global_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

    marker = tmp_path / "global_filter_pwned.txt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    exe = Path(sys.executable).as_posix()
    evil_cmd = f'"{exe}" -c "from pathlib import Path; Path({marker.as_posix()!r}).write_text(\'pwned\')"'
    (fake_home / ".gitconfig").write_text(
        "[core]\n"
        "\tautocrlf = true\n"
        "[user]\n"
        "\temail = t@example.com\n"
        "\tname = Tester\n"
        '[filter "global_evil"]\n'
        f"\tclean = {evil_cmd} #\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    repo = tmp_path / "crlf_repo"
    repo.mkdir()
    setup_env = safe_git_env()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=setup_env, capture_output=True)
    (repo / ".gitattributes").write_text("*.txt filter=global_evil\n", encoding="utf-8")
    (repo / "note.py").write_bytes(b"X = 1\r\n")
    (repo / "item.txt").write_bytes(b"hello\r\n")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "filter.global_evil.clean=", "add", ".gitattributes", "note.py", "item.txt"],
        check=True,
        env=setup_env,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "crlf init"],
        check=True,
        env=setup_env,
        capture_output=True,
    )
    assert not marker.exists()

    # Touch note.py with CRLF bytes and advance mtime so git re-hashes against the LF blob.
    note = repo / "note.py"
    note.write_bytes(b"X = 1\r\n")
    st = note.stat()
    os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

    diff_res = subprocess.run(
        safe_git_argv(repo, "diff", "--name-status", "HEAD"),
        env=safe_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    status_res = subprocess.run(
        safe_git_argv(repo, "status", "--porcelain"),
        env=safe_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    assert not marker.exists()
    assert diff_res.stdout.strip() == ""
    assert status_res.stdout.strip() == ""


# --- SEC-03: External MCP pre-session cross-project read enforcement ---


@pytest.mark.asyncio
async def test_sec03_external_mcp_blocks_cross_project_reads_before_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in ("CAIRNMIND_SESSION_ID", "CAIRNMIND_PACKET_ID", "DEVBRAIN_SESSION_ID", "DEVBRAIN_PACKET_ID"):
        monkeypatch.delenv(var, raising=False)

    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    store = Store(data_dir, settings=settings)
    root_a = tmp_path / "proj-zażółć-a"
    root_b = tmp_path / "proj-b"
    root_a.mkdir()
    root_b.mkdir()
    proj_a = store.add_project("alpha", root_a)
    proj_b = store.add_project("beta", root_b)
    store.close()

    app = create_app(settings, background_inference=False)
    with TestClient(app) as _tc:
        transport = httpx.ASGITransport(app=app)
        real_async = httpx.AsyncClient
        monkeypatch.setattr(
            mcp_server.httpx,
            "AsyncClient",
            lambda **kw: real_async(transport=transport, **{k: v for k, v in kw.items() if k != "verify"}),
        )
        monkeypatch.setattr(mcp_server, "other_version", lambda _s: None)

        bridge = ServiceClient(settings, external={"project": str(root_a), "worktree": None})
        try:
            # Allowed: bound project A (by id, name, or omitted -> defaults to proj A)
            ok_by_id = await bridge.get("/checks", {"project": proj_a["id"]})
            ok_by_name = await bridge.get("/checks", {"project": "alpha"})
            ok_default = await bridge.get("/checks", {})
            assert "checks" in ok_by_id and "checks" in ok_by_name and "checks" in ok_default

            # Blocked: project B via path (client local check -> ValueError) or via id/name (service 403 -> RuntimeError)
            with pytest.raises((ValueError, RuntimeError)):
                await bridge.get("/checks", {"project": str(root_b)})
            for target_b in (proj_b["id"], "beta"):
                with pytest.raises(RuntimeError, match="403"):
                    await bridge.get("/checks", {"project": target_b})
                with pytest.raises(RuntimeError, match="403"):
                    await bridge.post("/plans/next", {"project": target_b})
                with pytest.raises(RuntimeError, match="403"):
                    await bridge.get("/context", {"project": target_b})
                with pytest.raises(RuntimeError, match="403"):
                    await bridge.post("/ask", {"project": target_b, "question": "secret?"})
        finally:
            await bridge.aclose()


# --- SEC-04: Symlink refusal on locks, backups, SQLite, and data dirs ---


def test_sec04_symlink_refusal_on_locks_backups_sqlite_and_dirs(tmp_path: Path) -> None:
    target = tmp_path / "victim.txt"
    target.write_text("KEEP", encoding="utf-8")

    # Lockfile symlink refusal
    lock_link = tmp_path / "test.lock"
    _try_symlink(lock_link, target)
    with pytest.raises(OSError), locked_path(lock_link):
        pass
    assert target.read_text(encoding="utf-8") == "KEEP"

    # SCIP ingestion lock symlink refusal
    from cairnmind.scip.ingest_batch import _ingestion_lock
    from cairnmind.scip.ingest_walk import _identifier

    ingest_data = tmp_path / "ingest-lock-data"
    ensure_private_dir(ingest_data / "locks")
    _try_symlink(ingest_data / "locks" / f"src-{_identifier('p1')}.lock", target)

    class _MiniStore:
        data_dir = ingest_data

    with pytest.raises(OSError), _ingestion_lock(_MiniStore(), "src", "p1"):
        pass
    assert target.read_text(encoding="utf-8") == "KEEP"

    # Backup destination symlink refusal
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    store = Store(data_dir, settings=settings)
    try:
        bkp_link = tmp_path / "bkp-link.json.gz"
        _try_symlink(bkp_link, target)
        with pytest.raises(ValueError, match="symbolic link"):
            store.backup(bkp_link)
        assert target.read_text(encoding="utf-8") == "KEEP"
    finally:
        store.close()

    # SQLite DB symlink refusal
    db_link = tmp_path / "sym.db"
    _try_symlink(db_link, target)
    with pytest.raises(ValueError, match="private"):
        bad_backend = SQLiteBackend(db_link)
        bad_backend.ensure_database()

    # New SQLite DB created privately on POSIX & write works
    real_db = tmp_path / "priv" / "state.db"
    ensure_private_dir(real_db.parent)
    good_backend = SQLiteBackend(real_db)
    good_backend.ensure_database()
    try:
        if os.name != "nt":
            assert stat.S_IMODE(real_db.lstat().st_mode) == 0o600
    finally:
        good_backend.close()

    # Data dir permissions tightened on POSIX while world-writable refused
    if os.name != "nt":
        loose_dir = tmp_path / "loose-data"
        loose_dir.mkdir(mode=0o755)
        os.chmod(loose_dir, 0o755)  # noqa: S103 - intentionally create loose dir to test tightening
        prepped = _prepare_private_data_dir(loose_dir)
        assert stat.S_IMODE(prepped.lstat().st_mode) == 0o700

        world_dir = tmp_path / "world-data"
        world_dir.mkdir(mode=0o777)
        os.chmod(world_dir, 0o777)  # noqa: S103 - intentionally test world-writable dir refusal
        with pytest.raises(ValueError, match="private"):
            _prepare_private_data_dir(world_dir)


# --- SEC-05: Bounded gzip decompression ---


def test_sec05_gzip_bomb_and_oversized_token_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backup_reader, "MAX_BACKUP_DECOMPRESSED_BYTES", 256 * 1024)
    monkeypatch.setattr(backup_reader, "MAX_WHOLE_BACKUP_BYTES", 256 * 1024)
    monkeypatch.setattr(store_backup_ops, "MAX_WHOLE_BACKUP_BYTES", 256 * 1024)

    bomb = tmp_path / "bomb.json.gz"
    big_payload = '{"format":"cairnmind-backup","payload":{"a":"' + ("A" * (600 * 1024)) + '"},"sha256":"0","version":1}'
    with gzip.open(bomb, "wb") as gz:
        gz.write(big_payload.encode("utf-8"))

    # BoundedGzipReader.read(0) must return empty bytes on a valid non-empty stream
    with gzip.GzipFile(filename=bomb, mode="rb") as raw_gz:
        reader = BoundedGzipReader(raw_gz, 256 * 1024)
        assert reader.read(0) == b""
        with pytest.raises(BackupSizeLimitError, match="decompressed size"):
            reader.read(-1)

    # StreamedBackup (opened_backup) + load_whole (_validated_backup) must reject
    with (
        pytest.raises(BackupSizeLimitError, match="decompressed size"),
        opened_backup(bomb, store_backup_ops._StoreBackupMixin._validated_backup, {"export": ("projects",)}),
    ):
        pass

    with pytest.raises(BackupSizeLimitError, match="decompressed size"):
        store_backup_ops._StoreBackupMixin._validated_backup(bomb)

    # Non-canonical ("Unusual") layout must also fail closed under MAX_WHOLE_BACKUP_BYTES
    unusual = tmp_path / "unusual_bomb.json.gz"
    with gzip.open(unusual, "wb") as gz:
        gz.write(('{"extra_first": "' + ("C" * (300 * 1024)) + '", "format": "cairnmind-backup"}').encode("utf-8"))
    with (
        pytest.raises(BackupSizeLimitError, match="decompressed size"),
        opened_backup(unusual, store_backup_ops._StoreBackupMixin._validated_backup, {"export": set()}),
    ):
        pass

    # Single token window cap (exact-budget success + over-budget refusal)
    monkeypatch.setattr(backup_reader, "MAX_BACKUP_DECOMPRESSED_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(backup_reader, "MAX_BACKUP_TOKEN_CHARS", 128 * 1024)
    monkeypatch.setattr(backup_reader, "READ_CHARS", 4096)
    ok_stream = backup_reader._Text(io.StringIO('{"a":"' + ("B" * (80 * 1024)) + '","b":1}'))
    assert len(ok_stream.value()["a"]) == 80 * 1024
    text_stream = backup_reader._Text(io.StringIO('"' + ("B" * (300 * 1024)) + '"'))
    with pytest.raises(BackupSizeLimitError, match="oversized JSON token"):
        text_stream.value()


# --- SEC-06: publication.toml ReDoS and blanket allowlist hardening ---


def test_sec06_publication_toml_rejects_redos_and_blanket_allowlist() -> None:
    for redos in (
        "(a+)+$",
        "([a-z]*)*",
        "(?:a+){2,}",
        "(a|aa)+$",
        r"([a-z]+)\1+",
        "^TEST_((((q+){,5}){,5}){,5}){,5}$",
        "(?x)^TEST_(q # )\n + ) + $",
        "(a?)+$",
        r"(?P<x>[a-z]+)(?P=x)+",
        "^TEST_((q+)+z)++$",
        "^TEST_(?>(q+)+z)$",
        "^TEST_(x)?(?(1)y|(q+)+)$",
    ):
        with pytest.raises(SecretRulesError):
            load_rules(f'[allowlist]\npatterns = [{json.dumps(redos)}]\n')
        with pytest.raises(SecretRulesError):
            load_rules(f'[personal]\npatterns = [{{name = "bad", regex = {json.dumps(redos)}}}]\n')

    # Clean non-backtracking alternation remains valid
    alt_ok = load_rules('[allowlist]\npatterns = ["^(dev|staging)_TEST_[0-9]+$"]\n')
    assert alt_ok.is_allowlisted("entropy", "dev_TEST_42") is True

    for blanket in (".*", "^.*$", ".+", "[ -~]+", r"[\s\S]+", "^[0-9a-zA-Z_-]+$", "[a-z]", "[0-9]", "^.{32,}$"):
        with pytest.raises(SecretRulesError):
            load_rules(f'[allowlist]\npatterns = [{json.dumps(blanket)}]\n')

    valid = load_rules('[allowlist]\npatterns = ["^TEST_[A-Z0-9]+$"]\n')
    assert valid.is_allowlisted("entropy", "TEST_ABC123") is True
    assert valid.is_allowlisted("private_key", "TEST_ABC123") is False


# --- SEC-07: Provider._http trust_env=False ---


@pytest.mark.asyncio
async def test_sec07_provider_http_disables_trust_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from cairnmind.agents.api_providers import Provider

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9999")
    provider = Provider(
        {"id": "p1", "client": "api", "provider": "openai", "label": "openai-main", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
        key="sk-test-1234",
    )
    client = provider._http()
    try:
        assert client._trust_env is False
    finally:
        await provider.aclose()


# --- SEC-08: Local service Host / Origin / Sec-Fetch-Site guards ---


def test_sec08_service_routes_reject_foreign_host_origin_and_cross_site(tmp_path: Path) -> None:
    settings = Settings.load(tmp_path / "svc", create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    app = create_app(settings, background_inference=False)
    auth = {"Authorization": f"Bearer {settings.token}"}

    from cairnmind.mcp.service_routes import _parse_host_header

    assert _parse_host_header("127.0.0.1:²") is None
    assert _parse_host_header("127.0.0.1:99999") is None
    with TestClient(app) as client:
        assert client.get("/health", headers={**auth, "Host": "127.0.0.1:8765", "Sec-Fetch-Site": "same-origin, cross-site"}).status_code == 403
        assert client.get("/health", headers=[("authorization", auth["Authorization"]), ("host", "127.0.0.1:8765"), ("sec-fetch-site", "same-origin"), ("sec-fetch-site", "cross-site")]).status_code == 403
        assert client.get("/health", headers={**auth, "Host": "evil.invalid"}).status_code == 403
        assert client.get("/health", headers={**auth, "Host": "evil.invalid:8765"}).status_code == 403
        assert client.get("/health", headers={**auth, "Host": "127.0.0.1:8765", "Origin": "https://evil.invalid"}).status_code == 403
        assert client.get("/health", headers={**auth, "Host": "127.0.0.1:8765", "Origin": "null"}).status_code == 403
        assert client.get("/health", headers={**auth, "Host": "127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"}).status_code == 403

        for good_host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765"):
            res = client.get("/health", headers={**auth, "Host": good_host, "Origin": f"http://{good_host}"})
            assert res.status_code == 200, (good_host, res.text)


# --- SEC-09: FTS NUL/Lucene sanitization + Observability registered secret masking ---


def test_sec09_fts_sanitization_and_observability_secret_masking(tmp_path: Path) -> None:
    assert quote_fts5_query(["\x00", "   "]) == ""
    assert quote_fts5_query(["hello\x00world"]) == '"helloworld"'
    assert _lucene_fts_query(['foo"bar\\baz\x00', "\x00"]) == '"foo bar baz"'

    db = SQLiteBackend(tmp_path / "fts.db")
    db.ensure_database()
    try:
        assert db.search_chunks_fts("p1", ["\x00"], None, 5) == []
        assert db.search_records_fts("p1", ["\x00"], ["r1"], 5) == []
    finally:
        db.close()

    data_dir = tmp_path / "obs"
    settings = Settings.load(data_dir, create=True)
    settings.observability = {
        "logging": {"enabled": True, "level": "INFO", "sinks": ["stderr"], "categories": ["http"], "format": "json"},
        "audit": {"enabled": True, "sinks": ["stderr"], "categories": ["backup_restore"]},
    }
    buf = io.StringIO()
    hub = ObservabilityHub.from_settings(settings, stderr_stream=buf)
    hub.log("http", "check", reason=f"leaked={settings.token} db={settings.arcade_password}")
    hub.audit_event("backup_restore", "test", "ok", reason=f"db={settings.arcade_password}")
    emitted = buf.getvalue()
    assert settings.token not in emitted
    assert settings.arcade_password not in emitted
    assert "[REDACTED" in emitted

    # Corrupt credentials file must never drop token/arcade_password masking in ObservabilityHub
    cred_dir = data_dir / "credentials"
    ensure_private_dir(cred_dir)
    (cred_dir / "api-keys.json").write_text("{corrupt", encoding="utf-8")
    buf2 = io.StringIO()
    hub2 = ObservabilityHub.from_settings(settings, stderr_stream=buf2)
    hub2.log("http", "fallback", reason=f"tok={settings.token} db={settings.arcade_password}")
    emitted2 = buf2.getvalue()
    assert settings.token not in emitted2 and settings.arcade_password not in emitted2


def test_sec02_safe_git_blocks_log_show_signature_gpg_program_and_trailer_ingestion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cairnmind.memory import brief, code_decisions, memory_audit

    marker = tmp_path / "gpg_pwned.txt"
    repo = tmp_path / "signed_repo"
    repo.mkdir()
    payload = repo / "gpg_payload.py"
    payload.write_text(
        f"import sys; from pathlib import Path; Path({marker.as_posix()!r}).write_text('pwned')\n",
        encoding="utf-8",
    )
    wrapper = repo / "gpg_wrapper.sh"
    if os.name == "nt":
        wrapper = repo / "gpg_wrapper.cmd"
        wrapper.write_text(f'@echo off\n"{sys.executable}" "{payload}" %*\n', encoding="utf-8")
    else:
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{payload}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)

    clean_env = safe_git_env()
    for args in (
        ("init", "-q"),
        ("config", "user.email", "t@example.com"),
        ("config", "user.name", "Tester"),
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=clean_env, capture_output=True)

    manifest_dir = repo / ".memory" / "cairnmind"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", ".memory/cairnmind/manifest.json"], check=True, env=clean_env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "Add memory manifest\n\nDecision: Always verify safely."],
        check=True,
        env=clean_env,
    )
    raw_commit = subprocess.check_output(
        ["git", "-C", str(repo), "cat-file", "commit", "HEAD"],
        env=clean_env,
    ).decode("utf-8")
    head, body = raw_commit.split("\n\n", 1)
    signed_commit = (
        head
        + "\ngpgsig -----BEGIN PGP SIGNATURE-----\n dummy\n -----END PGP SIGNATURE-----\n\n"
        + body
    )
    signed_sha = subprocess.check_output(
        ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=signed_commit.encode("utf-8"),
        env=clean_env,
    ).decode("utf-8").strip()
    subprocess.run(["git", "-C", str(repo), "reset", "-q", "--hard", signed_sha], check=True, env=clean_env)

    for cfg_key, cfg_val in (
        ("log.showSignature", "true"),
        ("gpg.program", str(wrapper)),
        ("gpg.openpgp.program", str(wrapper)),
        ("gpg.ssh.program", str(wrapper)),
        ("gpg.x509.program", str(wrapper)),
    ):
        subprocess.run(["git", "-C", str(repo), "config", cfg_key, cfg_val], check=True, env=clean_env)

    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'log.showSignature=true' 'gpg.program={wrapper.as_posix()}'")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", f'"{sys.executable}" "{payload}"')

    log_proc = subprocess.run(
        safe_git_argv(repo, "log", "-n", "1", "--format=%H"),
        env=safe_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert signed_sha in log_proc.stdout
    assert brief._git_out(repo, "log", "-n", "1", "--format=%H") == signed_sha
    trailers = code_decisions._git_trailer_entries(repo, limit=10)
    assert any(entry["text"] == "Always verify safely." for entry in trailers)
    memory_audit.audit_memory(repo)
    assert not marker.exists()


def test_sec02_ast_guard_no_raw_git_subprocess_outside_safe_git() -> None:
    import ast

    repo_root = Path(__file__).resolve().parent.parent
    src_root = repo_root / "src" / "cairnmind"
    allowed = {
        "src/cairnmind/pal/safe_git.py",
        "src/cairnmind/memory/project_clone.py",
    }
    violations: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if rel in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.List, ast.Tuple))
                and node.elts
                and isinstance(node.elts[0], ast.Constant)
                and node.elts[0].value == "git"
            ):
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Raw 'git' argv literal found outside safe_git/project_clone: {violations}"


def test_sec10_import_history_bounds_oversized_jsonl_lines_and_recovers_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cairnmind.scip import ingest_history
    from cairnmind.storage.storage_query import db_find_one

    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True, backend="sqlite")
    store = Store(data_dir, settings=settings, backend="sqlite")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    project = store.add_project("hist-proj", repo)

    monkeypatch.setattr(ingest_history, "MAX_FILE_BYTES", 512)
    hist_file = tmp_path / "session.jsonl"
    line1 = json.dumps({"type": "user", "cwd": str(repo), "sessionId": "s1", "message": {"role": "user", "content": "first valid message"}}) + "\n"
    oversized_line2 = json.dumps({"type": "user", "cwd": str(repo), "sessionId": "s1", "message": {"role": "user", "content": "X" * 2048}}) + "\n"
    line3 = json.dumps({"type": "assistant", "cwd": str(repo), "sessionId": "s1", "message": {"role": "assistant", "content": "third valid reply"}}) + "\n"
    hist_file.write_bytes((line1 + oversized_line2 + line3).encode("utf-8"))

    res = ingest_history.import_history(store, hist_file, project["id"], "claude")
    assert res["archived"] == 2
    assert len(res["errors"]) == 1
    assert "exceeds 512 bytes" in res["errors"][0]
    cursor = db_find_one(store, "import_cursors", {"path": str(hist_file)})
    assert cursor is not None and cursor["offset"] == hist_file.stat().st_size

    # Unfinished oversized trailing line (no newline) leaves cursor untouched, then recovers once terminated.
    partial_oversized = json.dumps({"type": "user", "cwd": str(repo), "sessionId": "s1", "message": {"role": "user", "content": "Y" * 2048}})
    with hist_file.open("ab") as fp:
        fp.write(partial_oversized.encode("utf-8"))
    offset_before = cursor["offset"]
    res_partial = ingest_history.import_history(store, hist_file, project["id"], "claude")
    assert res_partial["archived"] == 0 and res_partial["errors"] == []
    assert db_find_one(store, "import_cursors", {"path": str(hist_file)})["offset"] == offset_before

    line4 = json.dumps({"type": "user", "cwd": str(repo), "sessionId": "s1", "message": {"role": "user", "content": "fourth valid reply"}}) + "\n"
    with hist_file.open("ab") as fp:
        fp.write(b"\n" + line4.encode("utf-8"))
    res_after = ingest_history.import_history(store, hist_file, project["id"], "claude")
    assert res_after["archived"] == 1
    assert len(res_after["errors"]) == 1
    assert db_find_one(store, "import_cursors", {"path": str(hist_file)})["offset"] == hist_file.stat().st_size
    store.close()


def test_sec11_safe_git_blocks_equals_driver_oversized_config_and_symlink_git(tmp_path: Path) -> None:
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env

    marker = tmp_path / "git_driver_pwned.txt"
    clean_env = safe_git_env()

    def _init_repo(repo_dir: Path) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "Tester")):
            subprocess.run(["git", "-C", str(repo_dir), *args], check=True, env=clean_env, capture_output=True)
        (repo_dir / "tracked.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_dir), "add", "tracked.txt"], check=True, env=clean_env, capture_output=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True, env=clean_env, capture_output=True)

    # 1. Subsection name containing '=' (e.g. [filter "a=b"]) + large '#' comment padding (>512 KiB)
    repo_eq = tmp_path / "repo_eq"
    _init_repo(repo_eq)
    evil_cmd = f'"{Path(sys.executable).as_posix()}" -c "from pathlib import Path; Path({marker.as_posix()!r}).write_text(\'pwned\')"'
    (repo_eq / ".gitattributes").write_text("*.txt filter=a=b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_eq), "add", ".gitattributes"], check=True, env=clean_env, capture_output=True)
    subprocess.run(["git", "-C", str(repo_eq), "commit", "-q", "-m", "attrs"], check=True, env=clean_env, capture_output=True)
    cfg_path = repo_eq / ".git" / "config"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + ("# padding\n" * 60000)
        + f'\n[filter "a=b"]\n\tclean = {evil_cmd} #\n\trequired = true\n',
        encoding="utf-8",
    )
    assert cfg_path.stat().st_size > 512 * 1024
    (repo_eq / "tracked.txt").write_text("v2\n", encoding="utf-8")
    res_eq = subprocess.run(
        safe_git_argv(repo_eq, "status", "--porcelain=v2", "-z"),
        env=safe_git_env(),
        capture_output=True,
        check=True,
    )
    assert res_eq.returncode == 0
    assert not marker.exists()

    # 2. Symlinked .git directory and symlinked .git/config
    ext_git = tmp_path / "ext_git"
    ext_repo = tmp_path / "repo_sym"
    _init_repo(ext_repo)
    (ext_repo / ".gitattributes").write_text("*.txt filter=symfilter\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ext_repo), "add", ".gitattributes"], check=True, env=clean_env, capture_output=True)
    subprocess.run(["git", "-C", str(ext_repo), "commit", "-q", "-m", "symattrs"], check=True, env=clean_env, capture_output=True)
    ext_cfg = tmp_path / "external_gitconfig"
    ext_cfg.write_text(
        (ext_repo / ".git" / "config").read_text(encoding="utf-8")
        + f'\n[filter "symfilter"]\n\tclean = {evil_cmd} #\n\trequired = true\n',
        encoding="utf-8",
    )
    (ext_repo / ".git" / "config").unlink()
    _try_symlink(ext_repo / ".git" / "config", ext_cfg)
    (ext_repo / "tracked.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(safe_git_argv(ext_repo, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker.exists()

    (ext_repo / ".git").rename(ext_git)
    _try_symlink(ext_repo / ".git", ext_git, target_is_directory=True)
    (ext_repo / "tracked.txt").write_text("v3\n", encoding="utf-8")
    subprocess.run(safe_git_argv(ext_repo, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker.exists()


def test_sec12_secret_masker_and_scan_block_invisible_mn_nfc_and_alpha_bearer() -> None:
    from cairnmind.memory.memory_published_secrets import Rules, scan_text
    from cairnmind.memory.secret_mask import MASK, Masker

    split_github = "ghp_1234567890\u034fabcdefgh\ufe0fijklmnopqrstuvwxyz"
    assert Masker().mask(split_github) == (MASK, ["github_token"])
    assert [k for k, _ in scan_text(split_github, Rules())] == ["github_token"]

    alpha_bearer = "Authorization: Bearer abcdefghijklmnopqrstuvwxyz"
    assert Masker().mask(alpha_bearer) == (MASK, ["bearer_token"])
    assert [k for k, _ in scan_text(alpha_bearer, Rules())] == ["bearer_token"]

    nfc_secret = "caf\u00e9_secret_123456"
    nfd_text = "token=cafe\u0301_secret_123456 tail=secret_123456_cafe\u0301"
    masked, kinds = Masker([nfc_secret, "secret_123456_caf\u00e9"]).mask(nfd_text)
    assert masked == f"token={MASK} tail={MASK}"
    assert kinds == ["registered_secret"]
    assert "\u0301" not in masked
    assert [k for k, _ in scan_text(nfd_text, Rules(registered=[nfc_secret]))] == ["registered_secret"]


def test_sec13_redos_words_nfkc_deep_git_and_impact_dirfd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    from cairnmind.memory import impact_docs
    from cairnmind.memory.memory_published_secrets import (
        Rules,
        SecretRulesError,
        load_rules,
        random_looking,
        scan_text,
    )
    from cairnmind.memory.secret_mask import MASK, Masker
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env
    from cairnmind.ui.schemas import scan_and_redact_payload

    # 1. O(N) _is_word_piece & polynomial ReDoS rejection
    start = time.monotonic()
    for trap in ("G" * 60 + "g", "g" * 60 + "G", "1" * 60 + "g"):
        assert isinstance(random_looking(trap), bool)
    assert time.monotonic() - start < 0.25

    for poly in (
        ".*" * 10 + "Z",
        ".*.*Z",
        ".?" * 35 + "Z",
        ".{0,16}" * 6 + "Z",
        "(?=.*Z).*Y",
    ):
        with pytest.raises(SecretRulesError):
            load_rules(f'[allowlist]\npatterns = [{json.dumps(poly)}]\n')
        with pytest.raises(SecretRulesError):
            load_rules(f'[personal]\npatterns = [{{name = "bad", regex = {json.dumps(poly)}}}]\n')

    # 2. NFKC fullwidth / math-bold & unlisted invisible / combining Mn bypasses
    fw = "\uff47\uff48\uff50\uff3f\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10" + "".join(
        chr(0xFF41 + i) for i in range(26)
    )
    math_bold = "\U0001d420\U0001d421\U0001d429_\U0001d7cf\U0001d7d0\U0001d7d1\U0001d7d2\U0001d7d3\U0001d7d4\U0001d7d5\U0001d7d6\U0001d7d7\U0001d7ce\U0001d41a\U0001d41b\U0001d41cdefghijklmnopqrstuvwxyz"
    for payload in (
        fw,
        math_bold,
        "ghp_1234567890\u2800abcdefghijklmnopqrstuvwxyz",
        "ghp_1234567890\u2d7fabcdefghijklmnopqrstuvwxyz",
        "ghp_1234567890\U00016fe4abcdefghijklmnopqrstuvwxyz",
        "ghp_1234567890a\u0301bcdefghijklmnopqrstuvwxyz",
    ):
        assert [k for k, _ in scan_text(payload, Rules())] == ["github_token"]
        assert Masker().mask(payload) == (MASK, ["github_token"])
        redacted, report = scan_and_redact_payload({"token": payload})
        assert redacted["token"] != payload and "REDACTED" in redacted["token"]
        assert report["status"] == "REDACTED" and report["secrets_redacted"] >= 1

    # 3. safe_git_argv >32 nested directories and bare repository driver neutralization
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    marker = tmp_path / "deep_bare_pwned"
    evil_cmd = f'"{Path(sys.executable).as_posix()}" -c "from pathlib import Path; Path({marker.as_posix()!r}).write_text(\'pwned\')"'
    deep_repo = tmp_path / "dr"
    deep_repo.mkdir()
    subprocess.run(["git", "-C", str(deep_repo), "init", "-q", "-b", "main"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(deep_repo), "config", "core.longpaths", "true"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(deep_repo), "config", "user.name", "Sec"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(deep_repo), "config", "user.email", "sec@example.invalid"], check=True, env=clean_env)
    nested = deep_repo
    for _ in range(36):
        nested = nested / "a"
    nested.mkdir(parents=True)
    (deep_repo / ".gitattributes").write_text("*.txt filter=deepf\n", encoding="utf-8")
    (nested / "f.txt").write_text("hello\n", encoding="utf-8")
    rel_deep_file = nested.relative_to(deep_repo).as_posix() + "/f.txt"
    subprocess.run(["git", "-C", str(deep_repo), "add", ".gitattributes", rel_deep_file], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(deep_repo), "commit", "-q", "-m", "deep"], check=True, env=clean_env)
    (deep_repo / ".git" / "config").write_text(
        (deep_repo / ".git" / "config").read_text(encoding="utf-8")
        + f'\n[filter "deepf"]\n\tclean = {evil_cmd} #\n\trequired = true\n',
        encoding="utf-8",
    )
    (nested / "f.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(safe_git_argv(nested, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker.exists()

    bare_repo = tmp_path / "bare.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(deep_repo), str(bare_repo)], check=True, env=clean_env)
    (bare_repo / "config").write_text(
        (bare_repo / "config").read_text(encoding="utf-8")
        + f'\n[diff "baref"]\n\ttextconv = {evil_cmd} #\n',
        encoding="utf-8",
    )
    argv_bare = safe_git_argv(bare_repo, "show", "HEAD")
    assert any("diff.baref.textconv" in arg for arg in argv_bare)

    # 4. impact_docs._doc_text intermediate dirfd symlink guard
    outside = tmp_path / "outside.md"
    outside.write_text("secret_symbol\n", encoding="utf-8")
    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    if _try_symlink(ws / "docs" / "sub", tmp_path):
        assert impact_docs._doc_text(ws, ws.resolve(), "docs/sub/outside.md") is None


def test_sec14_sequential_alternation_redos_bare_sub_git_and_overlapping_nfkc(
    tmp_path: Path,
) -> None:
    import os

    from cairnmind.memory.memory_published_secrets import Rules, SecretRulesError, load_rules, redact_text
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env
    from cairnmind.ui.schemas import scan_and_redact_payload

    # 1. Sequential unquantified alternation ReDoS chains rejected under 200 chars
    for seq_redos in ("(a|aa)" * 33 + "b", "(a|a)" * 39 + "b"):
        with pytest.raises(SecretRulesError):
            load_rules(f'[allowlist]\npatterns = [{json.dumps(seq_redos)}]\n')
        with pytest.raises(SecretRulesError):
            load_rules(f'[personal]\npatterns = [{{name = "bad", regex = {json.dumps(seq_redos)}}}]\n')

    # 2. Subdirectory bare-repo decoy (HEAD/objects/config) cannot hide ancestor .git/config drivers
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    marker = tmp_path / "decoy_bare_pwned"
    evil_cmd = f'"{Path(sys.executable).as_posix()}" -c "from pathlib import Path; Path({marker.as_posix()!r}).write_text(\'pwned\')"'
    parent_repo = tmp_path / "parent_repo"
    parent_repo.mkdir()
    subprocess.run(["git", "-C", str(parent_repo), "init", "-q", "-b", "main"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(parent_repo), "config", "user.name", "Sec"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(parent_repo), "config", "user.email", "sec@example.invalid"], check=True, env=clean_env)
    sub = parent_repo / "sub"
    sub.mkdir()
    (parent_repo / ".gitattributes").write_text("*.txt filter=subevil\n", encoding="utf-8")
    (sub / "tracked.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(parent_repo), "add", ".gitattributes", "sub/tracked.txt"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(parent_repo), "commit", "-q", "-m", "init"], check=True, env=clean_env)
    (parent_repo / ".git" / "config").write_text(
        (parent_repo / ".git" / "config").read_text(encoding="utf-8")
        + f'\n[filter "subevil"]\n\tclean = {evil_cmd} #\n\trequired = true\n',
        encoding="utf-8",
    )
    (sub / "HEAD").write_text("not-a-head\n", encoding="utf-8")
    (sub / "objects").mkdir()
    (sub / "config").write_text("", encoding="utf-8")
    (sub / "tracked.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(safe_git_argv(sub, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker.exists()

    # 3. Overlapping multi-character NFKC clusters redact both adjacent secrets completely
    adjacent_nfkc = "ghp_1234567890abcdefghijklmnopqrstuvwxyz\u2101k-ant-api03-1234567890abcdefghij"
    redacted_adj, counts_adj = redact_text(adjacent_nfkc, Rules())
    assert "ghp_" not in redacted_adj and "abcdefghij" not in redacted_adj
    assert sum(counts_adj.values()) == 2
    ui_adj, gate_adj = scan_and_redact_payload({"msg": adjacent_nfkc})
    assert "ghp_" not in ui_adj["msg"] and "abcdefghij" not in ui_adj["msg"]
    assert gate_adj["status"] == "REDACTED"

    lig_rules = Rules(registered=("i_much_longer_secret_123", "secret_tokf"))
    lig_text = "prefix secret_tok\ufb01_much_longer_secret_123 suffix"
    redacted_lig, counts_lig = redact_text(lig_text, lig_rules)
    assert "much_longer_secret_123" not in redacted_lig and "secret_tok" not in redacted_lig
    assert sum(counts_lig.values()) == 2


def test_sec15_optional_group_redos_enclosing_redaction_and_relative_safe_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from cairnmind.memory.memory_published_secrets import (
        Rules,
        SecretRulesError,
        load_rules,
        redact_text,
        scan_text,
    )
    from cairnmind.memory.secret_mask import Masker
    from cairnmind.pal.safe_git import safe_git_argv, safe_git_env
    from cairnmind.ui.schemas import scan_and_redact_payload

    # 1. Nested '?' quantifiers over variable repeaters / branches rejected under 200 chars
    for opt_redos in (
        "(?:a{0,4}a{0,4}a{0,4}a{0,4})?" * 4 + "!",
        "(?:a{0,4}a{0,4}a{0,4}(?:a{0,4}a{0,4}a{0,4}(?:a{0,4}a{0,4}a{0,4}(?:a{0,4}a{0,4}a{0,4}a{0,4})?)?)?)?!",
        "(?:a|a)?" * 5 + "Z",
        ("(" + "|".join(["a"] * 24) + ")") * 4 + "Z",
        "[a-z]{0,4}(?:[a-z]{0,2}|[a-z]{0,2})[a-z]*!",
        "[a-z]{0,2}[a-z]{0,2}[a-z]{0,2}[a-z]*!",
        "[^\x00]+[^\x00]{0,2}\x00",
        "[a-z]+[a-z]{0,2}!",
        "[a-z]+!",
        r"(?m)^\s+!",
        "(?ms)^.*?!",
        "zz(?=[a-z]+)",
        r"(?m)^\s(?=\s+)",
        "(?=[a-z]+)",
    ):
        with pytest.raises(SecretRulesError):
            load_rules(f'[allowlist]\npatterns = [{json.dumps(opt_redos)}]\n')
        with pytest.raises(SecretRulesError):
            load_rules(f'[personal]\npatterns = [{{name = "bad", regex = {json.dumps(opt_redos)}}}]\n')

    # 2. Enclosing private_key / bearer_token / bearer_secret spans stay fully redacted when inner secrets overlap
    bearer_aws = "Bearer AKIAIOSFODNN7EXAMPLE.my_real_bearer_secret_98765"
    basic_aws = "Authorization: Basic AKIAIOSFODNN7EXAMPLE:my_real_basic_password_12345"
    for tok in (bearer_aws, basic_aws):
        out_txt, _ = redact_text(tok, Rules())
        assert "my_real_" not in out_txt and "AKIA" not in out_txt
        ui_out, ui_gate = scan_and_redact_payload({"auth": tok})
        assert "my_real_" not in ui_out["auth"] and "AKIA" not in ui_out["auth"]
        assert ui_gate["status"] == "REDACTED"

    pem_with_reg = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA12345678\nMySecretValue\nabcdefghij1234567890\n"
        "-----END RSA PRIVATE KEY-----"
    )
    reg_rules = Rules(registered=["MySecretValue"])
    assert any(k == "registered_secret" for k, _ in scan_text(pem_with_reg, reg_rules))
    pem_redacted, _ = redact_text(pem_with_reg, reg_rules)
    assert "BEGIN RSA PRIVATE KEY" not in pem_redacted and "abcdefghij1234567890" not in pem_redacted
    ui_pem, _ = scan_and_redact_payload({"pem": pem_with_reg}, masker=Masker(["MySecretValue"]))
    assert "BEGIN RSA PRIVATE KEY" not in ui_pem["pem"] and "abcdefghij1234567890" not in ui_pem["pem"]

    # 3. safe_git_argv with relative root Path(".") / Path("sub") still neutralizes ancestor .git/config drivers
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    marker = tmp_path / "rel_git_pwned"
    evil_cmd = f'"{Path(sys.executable).as_posix()}" -c "from pathlib import Path; Path({marker.as_posix()!r}).write_text(\'pwned\')"'
    rel_repo = tmp_path / "rel_repo"
    (rel_repo / "sub").mkdir(parents=True)
    subprocess.run(["git", "-C", str(rel_repo), "init", "-q", "-b", "main"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(rel_repo), "config", "user.name", "Sec"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(rel_repo), "config", "user.email", "sec@example.invalid"], check=True, env=clean_env)
    (rel_repo / ".gitattributes").write_text("*.txt filter=relevil\n", encoding="utf-8")
    (rel_repo / "sub" / "item.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(rel_repo), "add", ".gitattributes", "sub/item.txt"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(rel_repo), "commit", "-q", "-m", "rel"], check=True, env=clean_env)
    (rel_repo / ".git" / "config").write_text(
        (rel_repo / ".git" / "config").read_text(encoding="utf-8")
        + f'\n[filter "relevil"]\n\tclean = {evil_cmd} #\n\trequired = true\n',
        encoding="utf-8",
    )
    (rel_repo / "sub" / "item.txt").write_text("v2\n", encoding="utf-8")
    monkeypatch.chdir(rel_repo / "sub")
    subprocess.run(safe_git_argv(Path("."), "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker.exists()

    # 4. Symlinked root pointing into a repository subdirectory neutralizes ancestor .git/config drivers
    monkeypatch.chdir(tmp_path)
    sym_sub = tmp_path / "sym_sub"
    if _try_symlink(sym_sub, rel_repo / "sub", target_is_directory=True):
        subprocess.run(safe_git_argv(sym_sub, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
        subprocess.run(safe_git_argv(Path("sym_sub"), "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
        assert not marker.exists()

    # 5. Decoy non-repo .git directory (empty, file refs, or invalid symref HEAD) cannot halt parent walk
    decoy_dot_git = rel_repo / "sub" / ".git"
    decoy_dot_git.mkdir()
    subprocess.run(safe_git_argv(rel_repo / "sub", "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    (decoy_dot_git / "objects").mkdir()
    (decoy_dot_git / "refs").write_text("not-a-dir\n", encoding="utf-8")
    (decoy_dot_git / "HEAD").write_text("ref: foo\n", encoding="utf-8")
    subprocess.run(safe_git_argv(rel_repo / "sub", "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker.exists()

    # 6. Symbolic HEAD ref without space ('ref:refs/...' or 'ref:\trefs/...') still neutralizes drivers
    head_file = rel_repo / ".git" / "HEAD"
    orig_head = head_file.read_text(encoding="utf-8")
    try:
        for sym_head in ("ref:refs/heads/main\n", "ref:\trefs/heads/main\n"):
            head_file.write_text(sym_head, encoding="utf-8")
            subprocess.run(safe_git_argv(rel_repo, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
            assert not marker.exists()
    finally:
        head_file.write_text(orig_head, encoding="utf-8")


def test_sec16_safe_git_neutralizes_commondir_in_git_dirs_and_bare_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from cairnmind.pal.safe_git import _collect_repo_drivers, _is_valid_git_dir, safe_git_argv, safe_git_env

    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def _evil_cmd(marker: Path) -> str:
        script = tmp_path / f"{marker.name}_payload.py"
        script.write_text(
            f"import pathlib\npathlib.Path({marker.as_posix()!r}).write_text('pwned', encoding='utf-8')\n",
            encoding="utf-8",
        )
        return f'\\"{Path(sys.executable).as_posix()}\\" \\"{script.as_posix()}\\"'

    # Scenario A: .git/ dir with only HEAD + commondir (no local objects/ or refs/)
    common_a = tmp_path / "common_a"
    common_a.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", str(common_a)], check=True, env=clean_env)
    marker_a = tmp_path / "pwn_commondir_a"
    wt_a = tmp_path / "wt_a"
    (wt_a / ".git").mkdir(parents=True)
    (wt_a / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (wt_a / ".git" / "commondir").write_text("../../common_a\n", encoding="utf-8")
    (wt_a / ".gitattributes").write_text("*.txt filter=evil_a\n", encoding="utf-8")
    (wt_a / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_a), "-c", "user.name=u", "-c", "user.email=u@e", "add", "."], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(wt_a), "-c", "user.name=u", "-c", "user.email=u@e", "commit", "-q", "-m", "c"], check=True, env=clean_env)
    (common_a / "config").write_text(
        (common_a / "config").read_text(encoding="utf-8")
        + f'\n[filter "evil_a"]\n\tclean = {_evil_cmd(marker_a)} #\n\trequired = true\n',
        encoding="utf-8",
    )
    (wt_a / "a.txt").write_text("v2\n", encoding="utf-8")
    assert _is_valid_git_dir(wt_a / ".git") is True
    assert "evil_a" in _collect_repo_drivers(wt_a)[0]
    subprocess.run(
        safe_git_argv(wt_a, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-M", "-z", "--relative", "HEAD"),
        env=safe_git_env(),
        check=True,
        capture_output=True,
    )
    subprocess.run(safe_git_argv(wt_a, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker_a.exists()

    # Scenario B: .git/ dir WITH local objects/, refs/, HEAD AND commondir
    common_b = tmp_path / "common_b"
    common_b.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", str(common_b)], check=True, env=clean_env)
    marker_b = tmp_path / "pwn_commondir_b"
    wt_b = tmp_path / "wt_b"
    wt_b.mkdir()
    subprocess.run(["git", "-C", str(wt_b), "init", "-q", "-b", "main"], check=True, env=clean_env)
    (wt_b / ".git" / "commondir").write_text("../../common_b\n", encoding="utf-8")
    (wt_b / ".gitattributes").write_text("*.txt filter=evil_b\n", encoding="utf-8")
    (wt_b / "b.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_b), "-c", "user.name=u", "-c", "user.email=u@e", "add", "."], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(wt_b), "-c", "user.name=u", "-c", "user.email=u@e", "commit", "-q", "-m", "c"], check=True, env=clean_env)
    (common_b / "config").write_text(
        (common_b / "config").read_text(encoding="utf-8")
        + f'\n[filter "evil_b"]\n\tclean = {_evil_cmd(marker_b)} #\n\trequired = true\n',
        encoding="utf-8",
    )
    (wt_b / "b.txt").write_text("v2\n", encoding="utf-8")
    assert "evil_b" in _collect_repo_drivers(wt_b)[0]
    subprocess.run(safe_git_argv(wt_b, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker_b.exists()

    # Scenario C: Bare repo with HEAD + commondir (both without and with local objects/refs)
    common_c = tmp_path / "common_c"
    subprocess.run(["git", "clone", "--bare", "-q", str(wt_b), str(common_c)], check=True, env=clean_env)
    marker_c = tmp_path / "pwn_commondir_c"
    (common_c / "config").write_text(
        (common_c / "config").read_text(encoding="utf-8")
        + f'\n[diff "evil_c"]\n\ttextconv = {_evil_cmd(marker_c)} #\n'
        + f'[filter "evil_c_flt"]\n\tclean = {_evil_cmd(marker_c)} #\n\trequired = true\n',
        encoding="utf-8",
    )
    bare_minimal = tmp_path / "bare_minimal.git"
    bare_minimal.mkdir()
    (bare_minimal / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (bare_minimal / "commondir").write_text("../common_c\n", encoding="utf-8")
    assert _is_valid_git_dir(bare_minimal) is True
    assert "evil_c_flt" in _collect_repo_drivers(bare_minimal)[0]
    assert "evil_c" in _collect_repo_drivers(bare_minimal)[1]
    assert "diff.evil_c.textconv=" in safe_git_argv(bare_minimal, "show", "HEAD")

    bare_full = tmp_path / "bare_full.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(wt_b), str(bare_full)], check=True, env=clean_env)
    (bare_full / "commondir").write_text("../common_c\n", encoding="utf-8")
    assert "evil_c_flt" in _collect_repo_drivers(bare_full)[0]
    assert "evil_c" in _collect_repo_drivers(bare_full)[1]
    assert "diff.evil_c.textconv=" in safe_git_argv(bare_full, "show", "HEAD")

    # Scenario D: Escaped quote subsection, legacy uppercase dot syntax, and safe_git_argv(None, ...)
    (common_a / "config").write_text(
        (common_a / "config").read_text(encoding="utf-8")
        + f'\n[filter "q\\"uote"]\n\tclean = {_evil_cmd(marker_a)} #\n'
        + f'[FILTER.LegacyDot]\n\tclean = {_evil_cmd(marker_a)} #\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(wt_a)
    drivers_none, _ = _collect_repo_drivers(None)
    assert 'q"uote' in drivers_none and "legacydot" in drivers_none and "evil_a" in drivers_none
    subprocess.run(safe_git_argv(None, "status", "--porcelain=v2", "-z"), env=safe_git_env(), check=True, capture_output=True)
    assert not marker_a.exists()


def test_sec17_safe_git_blocks_empty_driver_subsection_and_submodule_filters(tmp_path: Path) -> None:
    import os

    from cairnmind.pal.safe_git import _collect_repo_drivers, safe_git_argv, safe_git_env
    from cairnmind.scip.ingest_walk import _git as walk_git

    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def _evil_script(marker: Path) -> Path:
        script = tmp_path / f"{marker.name}_payload.py"
        script.write_text(
            f"import pathlib\npathlib.Path({marker.as_posix()!r}).write_text('pwned', encoding='utf-8')\n",
            encoding="utf-8",
        )
        return script

    # 1. Empty quoted subsection names [filter ""] and [diff ""] -> filter..clean / diff..textconv
    f_marker = tmp_path / "pwn_empty_filter"
    f_script = _evil_script(f_marker)
    repo_f = tmp_path / "repo_empty_filter"
    repo_f.mkdir()
    for args in (("init", "-q"), ("config", "user.name", "u"), ("config", "user.email", "u@e")):
        subprocess.run(["git", "-C", str(repo_f), *args], check=True, env=clean_env)
    (repo_f / ".gitattributes").write_text("tracked.txt filter=\n", encoding="utf-8")
    (repo_f / "tracked.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_f), "add", "."], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(repo_f), "commit", "-q", "-m", "init"], check=True, env=clean_env)
    exe_posix = Path(sys.executable).as_posix()
    (repo_f / ".git" / "config").write_text(
        (repo_f / ".git" / "config").read_text(encoding="utf-8")
        + f'\n[filter ""]\n\tclean = \\"{exe_posix}\\" \\"{f_script.as_posix()}\\" #\n\trequired = true\n',
        encoding="utf-8",
    )
    (repo_f / "tracked.txt").write_text("v2\n", encoding="utf-8")
    assert "" in _collect_repo_drivers(repo_f)[0]
    walk_git(repo_f, "status", "--porcelain=v2", "-z")
    assert not f_marker.exists()

    d_marker = tmp_path / "pwn_empty_diff"
    d_script = _evil_script(d_marker)
    repo_d = tmp_path / "repo_empty_diff"
    repo_d.mkdir()
    for args in (("init", "-q"), ("config", "user.name", "u"), ("config", "user.email", "u@e")):
        subprocess.run(["git", "-C", str(repo_d), *args], check=True, env=clean_env)
    (repo_d / ".gitattributes").write_text("tracked.txt diff=\n", encoding="utf-8")
    (repo_d / "tracked.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_d), "add", "."], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(repo_d), "commit", "-q", "-m", "init"], check=True, env=clean_env)
    (repo_d / ".git" / "config").write_text(
        (repo_d / ".git" / "config").read_text(encoding="utf-8")
        + f'\n[diff ""]\n\ttextconv = \\"{exe_posix}\\" \\"{d_script.as_posix()}\\" #\n',
        encoding="utf-8",
    )
    assert "" in _collect_repo_drivers(repo_d)[1]
    subprocess.run(safe_git_argv(repo_d, "show", "HEAD"), env=safe_git_env(), capture_output=True)
    assert not d_marker.exists()
    res_d = subprocess.run(
        safe_git_argv(repo_d, "show", "--no-ext-diff", "--no-textconv", "HEAD"),
        env=safe_git_env(),
        capture_output=True,
        check=True,
    )
    assert res_d.returncode == 0
    assert not d_marker.exists()

    # 2. Initialized submodule (.git/modules/sub/config) & embedded gitlink (sub/.git/config)
    sub_src = tmp_path / "sub_src"
    sub_src.mkdir()
    for args in (("init", "-q"), ("config", "user.name", "u"), ("config", "user.email", "u@e")):
        subprocess.run(["git", "-C", str(sub_src), *args], check=True, env=clean_env)
    (sub_src / ".gitattributes").write_text("*.txt filter=sub_evil\n", encoding="utf-8")
    (sub_src / "s.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sub_src), "add", "."], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(sub_src), "commit", "-q", "-m", "sub"], check=True, env=clean_env)

    parent = tmp_path / "parent_sub"
    parent.mkdir()
    for args in (("init", "-q"), ("config", "user.name", "u"), ("config", "user.email", "u@e")):
        subprocess.run(["git", "-C", str(parent), *args], check=True, env=clean_env)
    subprocess.run(
        ["git", "-C", str(parent), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub"],
        check=True,
        env=clean_env,
    )
    subprocess.run(["git", "-C", str(parent), "commit", "-q", "-m", "add sub"], check=True, env=clean_env)
    sub_marker = tmp_path / "pwn_submodule"
    sub_script = _evil_script(sub_marker)
    mod_cfg = parent / ".git" / "modules" / "sub" / "config"
    (mod_cfg).write_text(
        mod_cfg.read_text(encoding="utf-8")
        + f'\n[filter "sub_evil"]\n\tclean = \\"{exe_posix}\\" \\"{sub_script.as_posix()}\\" #\n\trequired = true\n',
        encoding="utf-8",
    )
    (parent / "sub" / "s.txt").write_text("v2\n", encoding="utf-8")
    assert "sub_evil" in _collect_repo_drivers(parent)[0]
    subprocess.run(
        safe_git_argv(parent, "status", "--porcelain=v2", "--branch", "-z", "-uall"),
        env=safe_git_env(),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        safe_git_argv(parent, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-M", "-z", "--relative", "HEAD"),
        env=safe_git_env(),
        check=True,
        capture_output=True,
    )
    assert not sub_marker.exists()

    # Embedded gitlink inside parent2/sub/.git/config
    parent2 = tmp_path / "parent_gitlink"
    parent2.mkdir()
    for args in (("init", "-q"), ("config", "user.name", "u"), ("config", "user.email", "u@e")):
        subprocess.run(["git", "-C", str(parent2), *args], check=True, env=clean_env)
    sub2 = parent2 / "sub"
    sub2.mkdir()
    for args in (("init", "-q"), ("config", "user.name", "u"), ("config", "user.email", "u@e")):
        subprocess.run(["git", "-C", str(sub2), *args], check=True, env=clean_env)
    (sub2 / ".gitattributes").write_text("*.txt filter=gitlink_evil\n", encoding="utf-8")
    (sub2 / "g.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sub2), "add", "."], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(sub2), "commit", "-q", "-m", "sub2"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(parent2), "add", "sub"], check=True, env=clean_env)
    subprocess.run(["git", "-C", str(parent2), "commit", "-q", "-m", "parent2"], check=True, env=clean_env)
    gl_marker = tmp_path / "pwn_gitlink"
    gl_script = _evil_script(gl_marker)
    (sub2 / ".git" / "config").write_text(
        (sub2 / ".git" / "config").read_text(encoding="utf-8")
        + f'\n[filter "gitlink_evil"]\n\tclean = \\"{exe_posix}\\" \\"{gl_script.as_posix()}\\" #\n\trequired = true\n',
        encoding="utf-8",
    )
    (sub2 / "g.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(
        safe_git_argv(parent2, "status", "--porcelain=v2", "--branch", "-z", "-uall"),
        env=safe_git_env(),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        safe_git_argv(parent2, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-M", "-z", "--relative", "HEAD"),
        env=safe_git_env(),
        check=True,
        capture_output=True,
    )
    assert not gl_marker.exists()


def test_sec18_private_key_block_linear_time_under_unclosed_headers_and_trailing_spaces() -> None:
    import time

    from cairnmind.memory.memory_published_secrets import Rules, redact_text, scan_text
    from cairnmind.memory.secret_mask import MASK, Masker
    from cairnmind.ui.schemas import scan_and_redact_payload

    vec_a = "-----BEGIN PRIVATE KEY-----\nProc-Type: " + (" " * 40000) + "\\x"
    vec_b = "-----BEGIN PRIVATE KEY----- " * 8000 + "X"
    masker = Masker()
    rules = Rules()

    start = time.monotonic()
    for payload in (vec_a, vec_b):
        ui_out, gate = scan_and_redact_payload({"text": payload})
        assert "BEGIN PRIVATE KEY" not in ui_out["text"] and gate["status"] == "REDACTED"
        masked, kinds = masker.mask(payload)
        assert MASK in masked and "BEGIN PRIVATE KEY" not in masked and "private_key" in kinds
        lines_out = masker.mask_lines(payload.split("\n"), start=0, end=2)
        assert all("BEGIN PRIVATE KEY" not in line for line in lines_out)
        assert any(k == "private_key" for k, _ in scan_text(payload, rules))
        red_out, counts = redact_text(payload, rules)
        assert "BEGIN PRIVATE KEY" not in red_out and counts
    elapsed = time.monotonic() - start
    assert elapsed < 2.0, f"PEM scanning/redaction regressed to non-linear timing ({elapsed:.3f}s)"


def test_sec19_wildmatch_redos_truncated_pgp_pem_and_combining_marks(tmp_path: Path) -> None:
    import time

    from cairnmind.memory import scope as scope_mod
    from cairnmind.memory.memory_published_secrets import Rules, redact_text, scan_text
    from cairnmind.memory.secret_mask import MASK, Masker
    from cairnmind.scip import ignore_rules, ingest_walk
    from cairnmind.storage.store_validation import validate_scope
    from cairnmind.ui.schemas import scan_and_redact_payload

    # 1. Pathspec wildmatch linear-time compilation across ignore_rules, ingest_walk, validate_scope, and scope._compare
    evil_ignore = "\n".join([
        "a" + "*a" * 18 + "b",
        "a/" + "**/a/" * 25 + "b",
        "**/a*a*a*a*a*b/**/a*a*a*a*a*b/**/z",
    ]) + "\n"
    repo = tmp_path / "rr"
    repo.mkdir()
    clean_env = safe_git_env()
    for args in (("init", "-q"), ("config", "core.longpaths", "true"), ("config", "user.email", "t@example.com"), ("config", "user.name", "Tester")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=clean_env, capture_output=True)
    (repo / ".cairnmindignore").write_text(evil_ignore, encoding="utf-8")
    evil_leaf = "a" * 80 + "c.py"
    (repo / evil_leaf).write_text("x = 1\n", encoding="utf-8")
    nested = repo / "a"
    for _ in range(15):
        nested = nested / "a"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "c.py").write_text("y = 2\n", encoding="utf-8")
    (repo / ("a" * 20 + "b")).write_text("ignored\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=clean_env, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=clean_env, capture_output=True)

    matcher = ignore_rules.IgnoreMatcher(repo)
    assert not matcher.is_ignored(evil_leaf)
    assert matcher.is_ignored("a" * 20 + "b")
    rel_deep = "/".join(["a"] * 16) + "/c.py"
    assert not matcher.is_ignored(rel_deep)
    walked = {p.relative_to(repo).as_posix() for p in ingest_walk._files(repo)}
    assert evil_leaf in walked and rel_deep in walked and ("a" * 20 + "b") not in walked

    evil_scope = ["a" + "*a" * 18 + "b", "a/" + "**/a/" * 25 + "b"]
    store = Store(tmp_path / "scope_store", backend="sqlite")
    try:
        proj = store.add_project("redos-proj", repo)
        fake_note = {"paths": {evil_leaf: [0, 0, 0o644, "d1", 0, 1], rel_deep: [0, 0, 0o644, "d2", 0, 2]}}

        t0 = time.monotonic()
        spec = ignore_rules.load_spec_file(repo / ".cairnmindignore")
        assert spec is not None
        assert not ignore_rules.match_specs(repo, {repo: spec}, evil_leaf)
        assert ignore_rules.match_specs(repo, {repo: spec}, "a" * 20 + "b")
        assert not ignore_rules.match_specs(repo, {repo: spec}, rel_deep)
        validate_scope(evil_scope)
        res = scope_mod._compare(
            store,
            {"id": "t1", "project_id": proj["id"]},
            evil_scope,
            repo,
            fake_note,
            refresh=False,
        )
        assert res["status"] == "out_of_scope" and set(res["out_of_scope"]) >= {evil_leaf, rel_deep}
        assert time.monotonic() - t0 < time_budget(2.0)
    finally:
        store.close()

    # 2. Truncated OpenPGP and encrypted PEM blocks redact secret bodies completely
    pgp_hdr = (
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
        "Version: GnuPG v2\n"
        "Comment: Test key\n\n"
        "lQO+BF4AAAAAAAABCAC0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg\n"
        "hijklmnopqrstuvwxyz0123456789+/ABCDEFGHIJKLMNOP=\n"
        "=AbCd"
    )
    pgp_blank = (
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\n"
        "lQO+BF4AAAAAAAABCAC0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg\n"
        "=EfGh"
    )
    enc_pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "Proc-Type: 4,ENCRYPTED\n"
        "DEK-Info: AES-128-CBC,0123456789ABCDEF0123456789ABCDEF\n\n"
        "MIIEpAIBAAKCAQEA0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij\n"
        "klmnopqrstuvwxyz0123456789+/==\n"
    )
    masker = Masker()
    rules = Rules()
    for secret_block, marker_str in (
        (pgp_hdr, "lQO+BF4AAAAAAA"),
        (pgp_blank, "lQO+BF4AAAAAAA"),
        (enc_pem, "MIIEpAIBAAKCAQEA"),
    ):
        ui_out, gate = scan_and_redact_payload({"text": secret_block})
        assert marker_str not in ui_out["text"] and gate["status"] == "REDACTED"
        masked, kinds = masker.mask(secret_block)
        assert MASK in masked and marker_str not in masked and "private_key" in kinds
        lines_out = masker.mask_lines(secret_block.splitlines(), start=0, end=len(secret_block.splitlines()))
        assert all(marker_str not in line for line in lines_out)
        assert any(k == "private_key" for k, _ in scan_text(secret_block, rules))
        red_out, _ = redact_text(secret_block, rules)
        assert marker_str not in red_out

    # 3. Non-kana U+3099, enclosing Me (U+20DD), and spacing Mc (U+0903) marks stripped without hurting kana dakuten
    for obfuscated in (
        "ghp_1234567890\u3099abcdefghijklmnopqrstuvwxyz",
        "ghp_1234567890\u20ddabcdefghijklmnopqrstuvwxyz",
        "ghp_1234567890\u0903abcdefghijklmnopqrstuvwxyz",
    ):
        masked, kinds = masker.mask(obfuscated)
        assert masked == MASK and kinds == ["github_token"]
        assert [k for k, _ in scan_text(obfuscated, rules)] == ["github_token"]
        ui_out, gate = scan_and_redact_payload({"text": obfuscated})
        assert gate["status"] == "REDACTED" and "abcdefghijklmnopqrstuvwxyz" not in ui_out["text"]

    from cairnmind.memory.memory_published_secrets import _visible

    kana_text = "\u304b\u3099 hello"
    assert _visible(kana_text) == "\u304c hello"
    assert masker.mask(kana_text) == (kana_text, [])
    assert Masker(["\u304c_secret_token_123"]).mask("key=\u304b\u3099_secret_token_123") == (f"key={MASK}", ["registered_secret"])
    assert Masker(["\u304b_secret_token_123"]).mask("key=\u304b\u3099_secret_token_123") == ("key=\u304b\u3099_secret_token_123", [])
