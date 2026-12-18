"""Fast-tier edge-case tests for sessions.py target merging and memory_published_import.py."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from cairnmind.memory import memory_published_import as mpi
from cairnmind.memory.memory import MemoryConflict
from cairnmind.memory.sessions import SessionManager


def test_sessions_same_generation_and_merge_targets_edges(tmp_path):
    f = tmp_path / "log.jsonl"
    content = b"line1\nline2\n"
    f.write_bytes(content)
    st = f.stat()
    dev, ino = st.st_dev, st.st_ino

    base = {"path": str(f), "device": dev, "inode": ino, "size": 6, "observed_size": 6,
            "head_bytes": 6, "head_sha256": hashlib.sha256(content[:6]).hexdigest()}

    # Missing file on size difference -> False
    assert SessionManager._same_generation(
        {**base, "path": str(tmp_path / "missing.jsonl")},
        {**base, "path": str(tmp_path / "missing.jsonl"), "size": 12},
    ) is False

    # Pending tail checks: invalid bounds, wrong hash, OSError
    assert SessionManager._same_generation(
        {**base, "pending_tail_sha256": "a" * 64, "captured_tail_start": 10, "observed_size": 5},
        dict(base),
    ) is False
    assert SessionManager._same_generation(
        {**base, "pending_tail_sha256": "0" * 64, "captured_tail_start": 6, "observed_size": 12},
        {**base, "observed_size": 12},
    ) is False

    # Different head_bytes: left_dev is None -> False; matching prefix bytes on disk -> True; missing file -> False
    longer_head = {**base, "size": 12, "observed_size": 12, "head_bytes": 12,
                   "head_sha256": hashlib.sha256(content).hexdigest()}
    assert SessionManager._same_generation({**base, "device": None}, {**longer_head, "device": None}) is False
    assert SessionManager._same_generation(base, longer_head) is True
    assert SessionManager._same_generation(
        {**base, "path": str(tmp_path / "gone")},
        {**longer_head, "path": str(tmp_path / "gone"), "size": 6, "observed_size": 6},
    ) is False

    # _merge_targets for agent_journal: conflicting same-seq kept separate; valid append merged preserving known_prefix
    jfile = tmp_path / "journal.jsonl"
    jbytes = b"event1\nevent2\n"
    jfile.write_bytes(jbytes)
    t1 = {
        "kind": "agent_journal", "agent_session_id": "s1", "path": str(jfile), "client": "api",
        "sequence": 1, "size": 7, "sha256": hashlib.sha256(jbytes[:7]).hexdigest(), "chain_hash": "h1",
        "proof": {"status": "complete"},
    }
    t1_conflict = {**t1, "sha256": "0" * 64}
    assert len(SessionManager._merge_targets([t1, t1_conflict])) == 2

    t2 = {
        "kind": "agent_journal", "agent_session_id": "s1", "path": str(jfile), "client": "api",
        "sequence": 2, "size": len(jbytes), "sha256": hashlib.sha256(jbytes).hexdigest(), "chain_hash": "h2",
    }
    merged = SessionManager._merge_targets([t1, t2])
    assert len(merged) == 1 and merged[0]["sequence"] == 2 and merged[0]["known_prefix"]["sequence"] == 1

    # Invalid size skipped; OSError skipped
    t_bad_size = {**t1, "size": -1}
    assert len(SessionManager._merge_targets([t_bad_size, t2])) == 2
    t_missing = {**t1, "path": str(tmp_path / "nope")}
    assert len(SessionManager._merge_targets([t_missing, {**t2, "path": str(tmp_path / "nope")}])) == 2


def test_memory_published_import_stubs_store_and_plans_edges(monkeypatch):
    imp = mpi.PublishedImporter(SimpleNamespace(find=lambda *a, **kw: []))

    # _placement missing plan -> {}
    assert imp._placement({}, "missing", "t1") == {}

    # _published_here catches Held and returns []
    from cairnmind.memory.memory_published import Held
    monkeypatch.setattr("cairnmind.memory.memory_published.Publisher.destination", lambda self, pid: (None, "/root"))
    monkeypatch.setattr("cairnmind.memory.memory_published.select_history", lambda *a, **k: (_ for _ in ()).throw(Held("held")))
    assert imp._published_here("p1", "fact", "r1", [], {}) == []

    # _stubs: conflict on mismatched published ref; quote growth updates document
    tree = {
        "records": {
            "r1": {"revisions": [{"quote": {"source": "s1", "lines": [1, 2], "text": "hello"}}]},
        },
        "sources": {
            "s1": {"ref": {"kind": "file", "path": "a.py"}, "passage": "hello"},
        },
    }
    monkeypatch.setattr(mpi, "stub_row", lambda pid, sid, src: {
        "id": sid, "project_id": pid, "kind": "published", "content": "hello",
        "metadata": {"published": src["ref"]},
    })
    monkeypatch.setattr(mpi, "db_find_one", lambda tx, col, where=(), **kw: {
        "id": "s1", "kind": "published", "content": "different", "metadata": {"published": {"kind": "file", "path": "a.py"}},
    })
    with pytest.raises(MemoryConflict, match="published differently"):
        imp._stubs(SimpleNamespace(), tree, "p1", {"stubs": 0})

    updated_docs = []
    monkeypatch.setattr(mpi, "db_find_one", lambda tx, col, where=(), **kw: {
        "id": "s1", "kind": "published", "content": "hello",
        "metadata": {"published": {"kind": "file", "path": "a.py"}, "published_quotes": []},
    })
    monkeypatch.setattr(
        mpi, "db_update_where", lambda tx, tbl, *, set_fields=None, remove_fields=(), where=(): updated_docs.append((tbl, set_fields))
    )
    imp._stubs(SimpleNamespace(), tree, "p1", {"stubs": 0})
    assert len(updated_docs) == 1 and updated_docs[0][0] == "sources"

    # _store active_key collision raises MemoryConflict
    monkeypatch.setattr(mpi, "db_find_one", lambda tx, col, where=(), **kw: {"id": "other-rec"})
    with pytest.raises(MemoryConflict, match="belong to the local record"):
        imp._store(
            SimpleNamespace(),
            {"id": "r1", "project_id": "p1", "kind": "fact", "key": "k1", "status": "confirmed", "version": 1},
            "facts/k1.md",
        )

    # _plans diverged raises MemoryConflict; matching skips
    plan_model = {
        "created_at": "2026-01-01T00:00:00Z",
        "definitions": [{"title": "New", "goal": "G2", "constraints": [], "steps": [["t1", "s1"]], "sources": ["s1"], "at": "2026-01-02"}],
    }
    plan_tree = {"plans": {"pl1": plan_model}, "paths": {"pl1": "plans/pl1.md"}, "records": {}}
    local_plan = {"id": "pl1", "version": 1, "title": "Local", "goal": "G1", "constraints": [], "step_ids": ["t1"],
                  "source_ids": ["s1"], "created_at": "2026-01-01T00:00:00Z"}
    fake_tx = SimpleNamespace(
        query=lambda sql, params: [{
            "snapshot": {
                "plan": {"title": "Local", "goal": "G1", "constraints": []},
                "tasks": [{"id": "t1", "metadata": {"step_key": "s1"}}],
            }
        }],
    )
    monkeypatch.setattr(mpi, "db_find_one", lambda tx, col, where=(), **kw: local_plan)
    with pytest.raises(MemoryConflict, match="diverged from the published memory"):
        imp._plans(fake_tx, "p1", plan_tree, {}, {}, {"plans": []}, "2026-01-03")


def test_mcp_cli_dynamic_client_help_tracks_supported_clients():
    import typer.main

    from cairnmind import cli
    from cairnmind.cli_cmds import sessions as sessions_cli
    from cairnmind.mcp import mcp_presets

    expected_list = ", ".join(mcp_presets.SUPPORTED_CLIENTS[:-1]) + f" or {mcp_presets.SUPPORTED_CLIENTS[-1]}"
    assert sessions_cli._supported_clients_list() == expected_list

    mcp_cmd = typer.main.get_command(cli.app).commands["mcp"]
    gen_opt = next(p for p in mcp_cmd.commands["generate"].params if p.name == "client")
    probe_opt = next(p for p in mcp_cmd.commands["test-connection"].params if p.name == "client")
    assert gen_opt.help == f"Target MCP client: {expected_list}."
    assert probe_opt.help == f"Optional client preset whose command and env should be probed ({expected_list})."


@pytest.mark.parametrize("bad_mode", ["external", "native"])
def test_mcp_test_connection_invalid_client_explains_session_mode_vs_preset(bad_mode, tmp_path, monkeypatch):
    import re

    from typer.testing import CliRunner

    from cairnmind import cli
    from cairnmind.cli_cmds.cli_human import strip_ansi
    from cairnmind.mcp import mcp_presets

    def _unwrap(text: str) -> str:
        return " ".join(re.sub(r"[│┌┐└┘─]+", " ", strip_ansi(text)).split())

    for var in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    res = CliRunner().invoke(
        cli.app,
        ["--data-dir", str(tmp_path / "mem"), "mcp", "test-connection", "--client", bad_mode, "--project", str(repo)],
    )
    assert res.exit_code == 2, res.output
    flat = _unwrap(res.output)
    assert f"Unsupported MCP client: {bad_mode!r}" in flat
    assert f"cairnmind mcp --client {bad_mode}" in flat
    assert "preset name" in flat
    assert "--client generic" in flat
    assert mcp_presets.SUPPORTED_CLIENTS[0] in flat and mcp_presets.SUPPORTED_CLIENTS[-1] in flat

    other = CliRunner().invoke(
        cli.app,
        ["--data-dir", str(tmp_path / "mem"), "mcp", "test-connection", "--client", "bogus", "--project", str(repo)],
    )
    assert other.exit_code == 2
    other_flat = _unwrap(other.output)
    assert "Unsupported MCP client: 'bogus'" in other_flat and "Supported:" in other_flat
    assert "session mode" not in other_flat


def test_mcp_test_connection_external_flag_passed_to_build_server_entry(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from cairnmind import cli
    from cairnmind.mcp import mcp_presets, mcp_probe

    for var in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    seen: list[tuple[str, bool]] = []

    def fake_build(client, settings, project_root, *, scope, worktree=None, external=False, executable=None):
        seen.append((client, external))
        return {"command": "python", "args": ["-m", "cairnmind", "mcp"]}, []

    monkeypatch.setattr(mcp_presets, "build_server_entry", fake_build)
    monkeypatch.setattr(
        mcp_probe,
        "probe_mcp_stdio",
        lambda *a, **kw: {"ok": True, "latency_ms": 5, "tools_count": 8, "backend": "sqlite", "backend_mode": "embedded"},
    )
    for flag, expected in (([], False), (["--external"], True)):
        res = CliRunner().invoke(
            cli.app,
            ["--data-dir", str(tmp_path / "mem"), "mcp", "test-connection", "--client", "codex",
             "--project", str(repo), *flag],
        )
        assert res.exit_code == 0, res.output
        assert seen[-1] == ("codex", expected)


def test_mcp_generate_dry_run_prints_already_up_to_date_when_unchanged(tmp_path, monkeypatch):
    import json

    from typer.testing import CliRunner

    from cairnmind import cli
    from cairnmind.mcp import mcp_presets

    for var in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    existing = repo / ".cursor" / "mcp.json"
    existing.parent.mkdir()
    existing.write_text('{"mcpServers": {}}\n', encoding="utf-8")

    monkeypatch.setattr(
        mcp_presets,
        "generate_preset",
        lambda *a, **kw: {
            "client": "cursor", "scope": "project", "path": str(existing),
            "content": '{"mcpServers": {"cairnmind": {}}}\n', "diff": "",
            "changed": False, "written": False, "backup": None, "warnings": [],
        },
    )
    dry = CliRunner().invoke(
        cli.app, ["--data-dir", str(tmp_path / "mem"), "mcp", "generate", "--client", "cursor", "--project", str(repo)]
    )
    assert dry.exit_code == 0, dry.output
    assert dry.stdout.strip() == f"Already up to date: {existing}"

    as_json = CliRunner().invoke(
        cli.app, ["--data-dir", str(tmp_path / "mem"), "mcp", "generate", "--client", "cursor",
                  "--project", str(repo), "--json"],
    )
    assert as_json.exit_code == 0 and json.loads(as_json.stdout)["changed"] is False

    stdout_only = CliRunner().invoke(
        cli.app, ["--data-dir", str(tmp_path / "mem"), "mcp", "generate", "--client", "cursor",
                  "--project", str(repo), "--stdout"],
    )
    assert stdout_only.exit_code == 0 and "mcpServers" in stdout_only.stdout

    # When diff is non-empty, still prints the diff rather than "Already up to date".
    monkeypatch.setattr(
        mcp_presets,
        "generate_preset",
        lambda *a, **kw: {
            "client": "cursor", "scope": "project", "path": str(existing),
            "content": "{}", "diff": "--- a/mcp.json\n+++ b/mcp.json\n+added\n",
            "changed": True, "written": False, "backup": None, "warnings": [],
        },
    )
    diff_res = CliRunner().invoke(
        cli.app, ["--data-dir", str(tmp_path / "mem"), "mcp", "generate", "--client", "cursor", "--project", str(repo)]
    )
    assert diff_res.exit_code == 0 and "+added" in diff_res.stdout and "Already up to date" not in diff_res.stdout


def test_install_mcp_client_suppresses_install_no_client_when_preset_succeeds(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from cairnmind import cli
    from cairnmind.cli_cmds import first_start
    from cairnmind.cli_cmds import io as cli_io
    from cairnmind.config import Settings
    from cairnmind.mcp import mcp_presets
    from cairnmind.memory import integrations

    for var in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    preset_file = repo / ".cursor" / "mcp.json"
    data_dir = tmp_path / "mem"
    data_dir.mkdir()
    settings = Settings.load(data_dir, create=True)
    monkeypatch.setattr(cli_io, "initialize_settings", lambda ctx, **kw: setattr(ctx, "obj", settings) or settings)
    monkeypatch.setattr(cli_io, "store_for", lambda s, **kw: object())
    monkeypatch.setattr(cli_io, "resolve_project", lambda store, name: {"id": "p1", "name": "demo", "root": str(repo)})
    monkeypatch.setattr(
        integrations,
        "install_integrations",
        lambda *a, **kw: {
            "clients": {"codex": {"installed": False}, "claude": {"installed": False}},
            "changed": [],
            "warnings": [
                first_start.CLIENT_SKIPPED.format(client="codex"),
                first_start.CLIENT_SKIPPED.format(client="claude"),
            ],
        },
    )
    monkeypatch.setattr(
        mcp_presets,
        "generate_preset",
        lambda client, *a, **kw: {"client": client, "path": str(preset_file), "written": True, "warnings": []},
    )
    captured: list[str] = []
    monkeypatch.setattr(cli_io, "_human_or_json", lambda res, as_json, fn: captured.extend(fn()))

    res = CliRunner().invoke(
        cli.app, ["--data-dir", str(data_dir), "install", "demo", "--mcp-client", "cursor"]
    )
    assert res.exit_code == 0, res.output or repr(res.exception)
    assert len(captured) == 1
    assert "Configured external MCP preset(s): cursor." in captured[0]
    assert ".cursor/mcp.json" in captured[0]
    assert "Neither Codex nor Claude Code" not in captured[0]

    captured.clear()
    plain = CliRunner().invoke(cli.app, ["--data-dir", str(data_dir), "install", "demo"])
    assert plain.exit_code == 0, plain.output or repr(plain.exception)
    assert captured == [first_start.INSTALL_NO_CLIENT.format(project="demo")]


def test_mcp_project_root_precedence_closes_store_and_help_and_quote_arg(tmp_path, monkeypatch):
    import sys

    import typer.main
    from typer.testing import CliRunner

    from cairnmind import cli
    from cairnmind.cli_cmds import first_start
    from cairnmind.cli_cmds import io as cli_io
    from cairnmind.config import Settings
    from cairnmind.mcp import mcp_presets
    from cairnmind.memory import integrations
    from cairnmind.pal.path_spelling import canonical_disk_path
    from cairnmind.pal.process_control import quote_arg

    for var in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    cwd = tmp_path / "work"
    local_dir = cwd / "demo"
    local_dir.mkdir(parents=True)
    registered_dir = tmp_path / "registered" / "demo"
    registered_dir.mkdir(parents=True)
    monkeypatch.chdir(cwd)

    opened: list[int] = []
    closed: list[int] = []
    registered = True

    def fake_store_for_read(settings):
        idx = len(opened)
        opened.append(idx)
        return SimpleNamespace(close=lambda: closed.append(idx))

    def fake_resolve(store, name):
        if registered and name == "demo":
            return {"id": "p1", "name": "demo", "root": str(registered_dir)}
        raise ValueError(f"Unknown project: {name}")

    seen_roots: list[str] = []
    monkeypatch.setattr(cli_io, "store_for_read", fake_store_for_read)
    monkeypatch.setattr(cli_io, "resolve_project", fake_resolve)
    monkeypatch.setattr(
        mcp_presets,
        "generate_preset",
        lambda client, settings, root, **kw: seen_roots.append(str(root)) or {
            "client": client, "scope": "stdout", "path": None, "content": "{}",
            "diff": "", "changed": False, "written": False, "backup": None, "warnings": [],
        },
    )
    data_dir = str(tmp_path / "mem")

    # 1. Bare name matches both registered project and cwd/demo -> registered project wins; store closed.
    res = CliRunner().invoke(
        cli.app, ["--data-dir", data_dir, "mcp", "generate", "--client", "generic", "--project", "demo"]
    )
    assert res.exit_code == 0, res.output or repr(res.exception)
    assert seen_roots[-1] == str(canonical_disk_path(registered_dir))
    assert opened == [0] and closed == [0]

    # 2. Explicit ./demo prefers cwd/demo without opening the store.
    res = CliRunner().invoke(
        cli.app, ["--data-dir", data_dir, "mcp", "generate", "--client", "generic", "--project", "./demo"]
    )
    assert res.exit_code == 0, res.output or repr(res.exception)
    assert seen_roots[-1] == str(canonical_disk_path(local_dir))
    assert opened == [0] and closed == [0]

    # 3. Windows drive-relative C:demo (same drive as cwd) is explicit path, not bare name.
    if sys.platform == "win32" and cwd.drive:
        drive_rel = f"{cwd.drive}demo"
        res = CliRunner().invoke(
            cli.app, ["--data-dir", data_dir, "mcp", "generate", "--client", "generic", "--project", drive_rel]
        )
        assert res.exit_code == 0, res.output or repr(res.exception)
        assert seen_roots[-1] == str(canonical_disk_path(local_dir))
        assert opened == [0] and closed == [0]

    # 4. Unregistered bare name falls back to cwd/demo; store closed.
    registered = False
    res = CliRunner().invoke(
        cli.app, ["--data-dir", data_dir, "mcp", "generate", "--client", "generic", "--project", "demo"]
    )
    assert res.exit_code == 0, res.output or repr(res.exception)
    assert seen_roots[-1] == str(canonical_disk_path(local_dir))
    assert opened == [0, 1] and closed == [0, 1]

    # 5. Bare name neither registered nor existing dir raises ValueError; store closed.
    res = CliRunner().invoke(
        cli.app, ["--data-dir", data_dir, "mcp", "generate", "--client", "generic", "--project", "nope"]
    )
    assert res.exit_code == 1 and isinstance(res.exception, ValueError)
    assert "Could not resolve project 'nope'" in str(res.exception)
    assert opened == [0, 1, 2] and closed == [0, 1, 2]

    # 6. `mcp --client` help reflects origin_history: unarchived and origin_evidence: anchored.
    mcp_cmd = typer.main.get_command(cli.app).commands["mcp"]
    client_opt = next(p for p in mcp_cmd.params if p.name == "client")
    assert client_opt.help is not None
    assert "origin_history: unarchived" in client_opt.help
    assert "origin_evidence: anchored" in client_opt.help
    assert "degraded otherwise" in client_opt.help
    assert "evidence-degraded" not in client_opt.help

    # 7. `install` uses cross-OS quote_arg for project names containing spaces.
    settings = Settings.load(tmp_path / "mem_install", create=True)
    monkeypatch.setattr(cli_io, "initialize_settings", lambda ctx, **kw: setattr(ctx, "obj", settings) or settings)
    monkeypatch.setattr(cli_io, "store_for", lambda s, **kw: object())
    monkeypatch.setattr(cli_io, "resolve_project", lambda s, n: {"id": "p2", "name": "my app", "root": str(local_dir)})
    monkeypatch.setattr(
        integrations,
        "install_integrations",
        lambda *a, **kw: {"clients": {"codex": {"installed": False}}, "changed": [], "warnings": []},
    )
    captured: list[str] = []
    monkeypatch.setattr(cli_io, "_human_or_json", lambda res, as_json, fn: captured.extend(fn()))
    inst = CliRunner().invoke(cli.app, ["--data-dir", str(settings.data_dir), "install", "my app"])
    assert inst.exit_code == 0, inst.output or repr(inst.exception)
    assert captured == [first_start.INSTALL_NO_CLIENT.format(project=quote_arg("my app"))]
