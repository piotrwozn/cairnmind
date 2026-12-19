"""Fast-tier CLI tests for `check init`, `source --json`, and `sources` (zero ArcadeDB)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner as ClickRunner
from typer.main import get_command
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.cli_cmds import io as cli_io
from cairnmind.cli_cmds import plans as plans_cmd
from cairnmind.cli_cmds import projects as projects_cmd
from cairnmind.config import Settings
from cairnmind.memory import check_init as check_init_mod
from cairnmind.pal import path_spelling
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.store import Store

_BASE_SOURCE_COLUMNS = ("id", "kind", "uri", "metadata", "sha256", "is_current")


class _ReadOnlyStore:
    def __init__(
        self,
        *,
        project_id: str = "pid-1",
        name: str = "demo",
        roots: list[Path],
        sources: list[dict[str, Any]] | None = None,
        sessions: dict[str, dict[str, Any]] | None = None,
        retry_once: bool = False,
    ) -> None:
        self.project_id = project_id
        self.name = name
        self.roots = [canonical_disk_path(root) for root in roots]
        self.sources = list(sources or [])
        self.sessions = dict(sessions or {})
        self.retry_once = retry_once
        self.seen_kinds: list[frozenset[str]] = []
        self.find_calls: list[dict[str, Any]] = []

    def resolve_project(self, project_ref: str) -> dict[str, str]:
        if project_ref in (self.project_id, self.name):
            return {"id": self.project_id, "name": self.name, "root": str(self.roots[0])}
        raise ValueError(f"Unknown project: {project_ref}")

    def get_source(self, source_id: str) -> dict[str, Any]:
        for row in self.sources:
            if row["id"] == source_id:
                return dict(row)
        raise ValueError(f"Unknown source: {source_id}")

    def find(
        self,
        collection: str,
        where: Any = (),
        *,
        columns: Any = None,
        order_by: Any = None,
        limit: int | None = None,
        distinct: bool = False,
    ) -> list[dict[str, Any]]:
        assert collection in {
            "projects",
            "project_roots",
            "sessions",
            "sources",
            "memory_bindings",
            "memory_imports",
        }
        self.find_calls.append({
            "collection": collection,
            "where": dict(where) if isinstance(where, dict) else where,
            "columns": tuple(columns) if columns is not None else None,
            "order_by": order_by,
            "limit": limit,
            "distinct": distinct,
        })
        if collection == "project_roots":
            return [{"project_id": self.project_id, "path": str(root)} for root in self.roots]
        if collection == "sessions":
            if isinstance(where, dict) and where.get("id") in self.sessions:
                return [dict(self.sessions[where["id"]])]
            return []
        if collection in {"memory_bindings", "memory_imports"}:
            return []
        assert collection == "sources"
        col_set = set(columns) if columns is not None else None
        matched: list[dict[str, Any]] = []
        for row in self.sources:
            if isinstance(where, dict) and any(row.get(key) != val for key, val in where.items()):
                continue
            if col_set is None:
                matched.append(dict(row))
            else:
                matched.append({key: row[key] for key in col_set if key in row})
        return matched

    def read_consistently(self, fn: Any, kinds: Any) -> Any:
        self.seen_kinds.append(frozenset(kinds))
        if self.retry_once:
            fn()
        _, value = fn()
        return value


def _forbid_store(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Store should not be opened or initialized")

    monkeypatch.setattr(Store, "__init__", _boom)
    monkeypatch.setattr(cli_io, "store_for", _boom)
    monkeypatch.setattr(cli_io, "store_for_read", _boom)


def test_check_init_cwd_and_worktree_before_cairnmind_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = CliRunner()
    _forbid_store(monkeypatch)
    monkeypatch.setattr(cli_io, "session_value", lambda name: None)
    data_dir = tmp_path / "never-init" / "data"

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8", newline="\n")
    (repo / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8", newline="\n")
    monkeypatch.chdir(repo)

    # Dry-run text from cwd touches neither checks.toml nor data_dir.
    res_dry = runner.invoke(cli.app, ["--data-dir", str(data_dir), "check", "init"])
    assert res_dry.exit_code == 0, res_dry.output
    assert "Dry run" in res_dry.stdout
    assert not (repo / ".cairnmind").exists()
    assert not data_dir.parent.exists()

    # Dry-run JSON.
    res_json = runner.invoke(cli.app, ["--data-dir", str(data_dir), "check", "init", "--json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["written"] is False
    assert payload["detected"] == ["python"]
    assert list(payload["profiles"]) == ["lint"]
    assert payload["root"] == str(canonical_disk_path(repo))

    # Write succeeds and emits JSON.
    res_write = runner.invoke(cli.app, ["--data-dir", str(data_dir), "check", "init", "--write", "--json"])
    assert res_write.exit_code == 0, res_write.output
    assert json.loads(res_write.stdout)["written"] is True
    assert (repo / ".cairnmind" / "checks.toml").is_file()

    # Refuses overwrite without --force (exit 2, empty stdout).
    res_dup = runner.invoke(cli.app, ["--data-dir", str(data_dir), "check", "init", "--write"])
    assert res_dup.exit_code == 2
    assert res_dup.stdout == ""
    assert "--force" in res_dup.stderr

    # Overwrites with --force (text).
    res_force = runner.invoke(cli.app, ["--data-dir", str(data_dir), "check", "init", "--write", "--force"])
    assert res_force.exit_code == 0, res_force.output
    assert "Wrote" in res_force.stdout

    # Legacy .devbrain/checks.toml is refused even with --force (exit 2).
    legacy = tmp_path / "legacy"
    (legacy / ".devbrain").mkdir(parents=True)
    (legacy / ".devbrain" / "checks.toml").write_text("", encoding="utf-8", newline="\n")
    (legacy / "go.mod").write_text("module example.com/legacy\n", encoding="utf-8", newline="\n")
    res_legacy = runner.invoke(
        cli.app,
        ["--data-dir", str(data_dir), "check", "init", "--worktree", str(legacy), "--write", "--force"],
    )
    assert res_legacy.exit_code == 2
    assert res_legacy.stdout == ""
    assert ".devbrain/checks.toml" in res_legacy.stderr

    # Explicit --worktree without project writes in that directory.
    other = tmp_path / "other"
    other.mkdir()
    (other / "go.mod").write_text("module example.com/other\n", encoding="utf-8", newline="\n")
    res_wt = runner.invoke(
        cli.app, ["--data-dir", str(data_dir), "check", "init", "--worktree", str(other), "--write", "--json"]
    )
    assert res_wt.exit_code == 0, res_wt.output
    wt_payload = json.loads(res_wt.stdout)
    assert wt_payload["written"] is True
    assert wt_payload["detected"] == ["go"]
    assert (other / ".cairnmind" / "checks.toml").is_file()

    # Nonexistent --worktree exits 2 with empty stdout.
    res_missing = runner.invoke(
        cli.app, ["--data-dir", str(data_dir), "check", "init", "--worktree", str(tmp_path / "nope")]
    )
    assert res_missing.exit_code == 2
    assert res_missing.stdout == ""

    # Empty folder produces 0 profiles and writes nothing even with --write.
    empty = tmp_path / "empty"
    empty.mkdir()
    res_empty = runner.invoke(
        cli.app, ["--data-dir", str(data_dir), "check", "init", "--worktree", str(empty), "--write", "--json"]
    )
    assert res_empty.exit_code == 0, res_empty.output
    assert json.loads(res_empty.stdout)["written"] is False
    assert not (empty / ".cairnmind").exists()

    # Works through entrypoint() before `cairnmind init` without creating configuration.
    original_load = Settings.load

    def _no_create_load(cls: type[Settings], target: Any = None, *, create: bool = False) -> Settings:
        assert create is False
        return original_load(target, create=False)

    monkeypatch.setattr(Settings, "load", classmethod(_no_create_load))
    monkeypatch.setattr("sys.argv", ["cairnmind", "--data-dir", str(data_dir), "check", "init", "--json"])
    with pytest.raises(SystemExit) as stopped:
        cli.entrypoint()
    assert stopped.value.code == 0
    assert json.loads(capsys.readouterr().out)["detected"] == ["python"]
    assert not data_dir.parent.exists()


def test_check_init_project_uses_read_store_and_runs_init_outside_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    monkeypatch.setattr(cli_io, "session_value", lambda name: None)
    root = tmp_path / "main"
    wt2 = tmp_path / "wt2"
    root.mkdir()
    wt2.mkdir()
    (root / "pyproject.toml").write_text("[tool.pytest]\n", encoding="utf-8", newline="\n")
    (wt2 / "Cargo.toml").write_text('[package]\nname = "wt2"\n', encoding="utf-8", newline="\n")

    store = _ReadOnlyStore(roots=[root, wt2], retry_once=True)
    monkeypatch.setattr(Store, "__init__", lambda *a, **k: pytest.fail("Store.__init__ should not run"))
    monkeypatch.setattr(cli_io, "store_for", lambda *a, **k: pytest.fail("store_for should not run"))
    monkeypatch.setattr(cli_io, "store_for_read", lambda settings, **kw: store)

    real_init = check_init_mod.init_checks
    init_calls = 0

    def _counting_init(target: Path, *, write: bool = False, force: bool = False) -> dict[str, Any]:
        nonlocal init_calls
        init_calls += 1
        return real_init(target, write=write, force=force)

    monkeypatch.setattr(check_init_mod, "init_checks", _counting_init)

    # Default project root.
    res = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "check", "init", "demo", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["root"] == str(canonical_disk_path(root))
    assert store.seen_kinds == [cli_io._RESOLVE]
    assert init_calls == 1

    # Registered worktree with --write: init_checks called once despite read_consistently retry.
    res_wt = runner.invoke(
        cli.app,
        ["--data-dir", str(tmp_path / "d"), "check", "init", "demo", "--worktree", str(wt2), "--write", "--json"],
    )
    assert res_wt.exit_code == 0, res_wt.output
    wt_payload = json.loads(res_wt.stdout)
    assert wt_payload["root"] == str(canonical_disk_path(wt2))
    assert wt_payload["written"] is True
    assert init_calls == 2
    assert (wt2 / ".cairnmind" / "checks.toml").is_file()

    # Unregistered worktree and unknown project refuse with exit 2 and empty stdout.
    unreg = tmp_path / "unreg"
    unreg.mkdir()
    res_unreg = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "check", "init", "demo", "--worktree", str(unreg)]
    )
    assert res_unreg.exit_code == 2 and res_unreg.stdout == ""

    res_unknown = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "check", "init", "missing-proj"])
    assert res_unknown.exit_code == 2 and res_unknown.stdout == ""

    # store_for_read errors stay outside ValueError refusal (not converted to exit 2).
    monkeypatch.setattr(cli_io, "store_for_read", lambda settings, **kw: (_ for _ in ()).throw(ValueError("not ready")))
    res_err = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "check", "init", "demo"])
    assert res_err.exit_code == 1
    assert isinstance(res_err.exception, ValueError)


def test_check_init_session_blocks_write_before_resolution_and_allows_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    monkeypatch.setattr(cli_io, "session_value", lambda name: "sess-1" if name == "SESSION_ID" else None)

    def _fail(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Resolution or store access ran before SESSION_ID write guard")

    class _FailCwdPath(type(Path())):
        @classmethod
        def cwd(cls) -> Path:
            pytest.fail("Path.cwd() ran before SESSION_ID write guard")

    click_app = get_command(cli.app)
    click_runner = ClickRunner()
    monkeypatch.setattr(cli_io, "store_for", _fail)
    monkeypatch.setattr(cli_io, "store_for_read", _fail)
    monkeypatch.setattr(cli_io, "resolve_project", _fail)
    monkeypatch.setattr(cli_io, "actor_scope", _fail)
    monkeypatch.setattr(path_spelling, "canonical_disk_path", _fail)
    monkeypatch.setattr(check_init_mod, "init_checks", _fail)
    monkeypatch.setattr(plans_cmd, "Path", _FailCwdPath)

    for extra in (["--write"], ["no-such-proj", "--write"], ["--worktree", str(tmp_path / "x"), "--write"]):
        res = click_runner.invoke(click_app, ["--data-dir", str(tmp_path / "d"), "check", "init", *extra])
        assert res.exit_code == 2, (extra, res.exit_code, res.output)
        assert res.stdout == ""
        assert "cannot write checks.toml" in res.stderr

    # Restore helpers and confirm dry-run is allowed inside a session.
    monkeypatch.undo()
    monkeypatch.setattr(cli_io, "session_value", lambda name: "sess-1" if name == "SESSION_ID" else None)
    repo = tmp_path / "sess-repo"
    repo.mkdir()
    (repo / "go.mod").write_text("module example.com/s\n", encoding="utf-8", newline="\n")
    canon_repo = canonical_disk_path(repo)
    store = _ReadOnlyStore(
        roots=[canon_repo],
        sessions={"sess-1": {"project_id": "pid-1", "worktree": str(canon_repo), "status": "active"}},
    )
    monkeypatch.setattr(cli_io, "store_for_read", lambda settings, **kw: store)

    res_dry_wt = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "check", "init", "--worktree", str(repo), "--json"]
    )
    assert res_dry_wt.exit_code == 0, res_dry_wt.output
    assert json.loads(res_dry_wt.stdout)["written"] is False

    res_dry_proj = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "check", "init", "demo", "--json"])
    assert res_dry_proj.exit_code == 0, res_dry_proj.output
    assert json.loads(res_dry_proj.stdout)["root"] == str(canon_repo)


def test_source_json_flag_is_additive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    monkeypatch.setattr(cli_io, "session_value", lambda name: None)
    row = {"id": "s1", "project_id": "pid-1", "kind": "code", "uri": "file:///a.py", "content": "x = 1"}
    store = _ReadOnlyStore(roots=[tmp_path], sources=[row])
    monkeypatch.setattr(cli_io, "store_for_read", lambda settings, **kw: store)

    res_plain = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "source", "s1"])
    res_json = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "source", "s1", "--json"])
    assert res_plain.exit_code == 0 and res_json.exit_code == 0
    assert json.loads(res_plain.stdout) == json.loads(res_json.stdout) == row
    assert store.seen_kinds == [cli_io.READ_KINDS["source"], cli_io.READ_KINDS["source"]]


def test_sources_cli_filtering_columns_sorting_and_no_content_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli_io.READ_KINDS["sources"] == frozenset({"project", "scope", "session", "source", "memory"})
    runner = CliRunner()
    monkeypatch.setattr(cli_io, "session_value", lambda name: None)
    secret = "TOP_SECRET_BODY_9911"
    rows = [
        {
            "id": "s-b",
            "project_id": "pid-1",
            "kind": "code",
            "uri": "file:///repo/src/alpha.py",
            "metadata": {"relative_path": "src/Alpha.py", "path": r"C:\repo\src\Alpha.py"},
            "sha256": "aaaa111122223333",
            "is_current": True,
            "content": f"def alpha(): return '{secret}'",
        },
        {
            "id": "s-a",
            "project_id": "pid-1",
            "kind": "code",
            "uri": "file:///repo/src/alpha.py",
            "metadata": json.dumps({"path": r"C:\repo\src\old_alpha.py"}),
            "sha256": "bbbb111122223333",
            "is_current": False,
            "content": "archived copy",
        },
        {
            "id": "s-stub",
            "project_id": "pid-1",
            "kind": "file",
            "uri": "file:///repo/docs/guide.md",
            "metadata": {"relative_path": "docs/guide.md", "portable_ref": {"content_sha256": "fedcba9876543210"}},
            "sha256": "stub-empty-sha",
            "is_current": True,
            "content": "",
        },
        {
            "id": "s-bad",
            "project_id": "pid-1",
            "kind": "manual",
            "uri": "manual://note/a[1].py\x1b[31m\nforged",
            "metadata": "{not-json",
            "sha256": "",
            "is_current": 1,
            "content": {"not": "a string"},
        },
        {
            "id": "s-nonmap",
            "project_id": "pid-1",
            "kind": "manual",
            "uri": "manual://note/list",
            "metadata": "[1, 2, 3]",
            "sha256": "cccc1111",
            "is_current": True,
            "content": None,
        },
    ]
    store = _ReadOnlyStore(roots=[tmp_path], sources=rows)
    monkeypatch.setattr(Store, "__init__", lambda *a, **k: pytest.fail("Store.__init__ should not run"))
    monkeypatch.setattr(cli_io, "store_for", lambda *a, **k: pytest.fail("store_for should not run"))
    monkeypatch.setattr(cli_io, "store_for_read", lambda settings, **kw: store)

    # Default call: no `content` column, deterministic (uri, id) sort, ignores_case untouched.
    icase_calls: list[Path] = []
    monkeypatch.setattr(path_spelling, "ignores_case", lambda p: icase_calls.append(p) or False)
    res = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--json"])
    assert res.exit_code == 0, res.output
    assert secret not in res.stdout
    assert icase_calls == []
    assert store.seen_kinds[-1] == cli_io.READ_KINDS["sources"]
    call = store.find_calls[-1]
    assert call["where"] == {"project_id": "pid-1"}
    assert call["columns"] == _BASE_SOURCE_COLUMNS
    data = json.loads(res.stdout)
    assert set(data) == {"project", "worktree", "total", "limit", "truncated", "sources"}
    assert data["project"] == {"id": "pid-1", "name": "demo"}
    assert data["worktree"] is None
    assert data["total"] == 5 and data["limit"] == 50 and data["truncated"] is False
    assert [item["id"] for item in data["sources"]] == ["s-stub", "s-a", "s-b", "s-bad", "s-nonmap"]
    for item in data["sources"]:
        assert set(item) == {"id", "kind", "uri", "path", "sha256", "is_current"}
    stub_row = data["sources"][0]
    assert stub_row["sha256"] == "fedcba9876543210"
    assert data["sources"][1]["path"] == r"C:\repo\src\old_alpha.py"
    assert data["sources"][3]["path"] is None and data["sources"][3]["is_current"] is True

    # Pushed kind + current-only, still no content column.
    res_kc = runner.invoke(
        cli.app,
        ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--kind", "code", "--current-only", "--json"],
    )
    assert res_kc.exit_code == 0, res_kc.output
    assert store.find_calls[-1]["where"] == {"project_id": "pid-1", "kind": "code", "is_current": True}
    assert store.find_calls[-1]["columns"] == _BASE_SOURCE_COLUMNS
    assert [item["id"] for item in json.loads(res_kc.stdout)["sources"]] == ["s-b"]

    # Empty --grep must NOT request content column.
    res_eg = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--grep", "", "--json"])
    assert res_eg.exit_code == 0
    assert store.find_calls[-1]["columns"] == _BASE_SOURCE_COLUMNS
    assert json.loads(res_eg.stdout)["total"] == 5

    # Non-empty --grep appends content column, matches case-insensitively, never leaks content.
    res_g = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--grep", "top_secret_body", "--json"]
    )
    assert res_g.exit_code == 0, res_g.output
    assert store.find_calls[-1]["columns"] == (*_BASE_SOURCE_COLUMNS, "content")
    assert secret not in res_g.stdout
    g_data = json.loads(res_g.stdout)
    assert [item["id"] for item in g_data["sources"]] == ["s-b"]
    assert "content" not in g_data["sources"][0]

    # --grep also matches URI/path when content is empty/non-matching, and skips non-string content.
    res_gu = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--grep", "GUIDE.MD", "--json"])
    assert res_gu.exit_code == 0
    assert [item["id"] for item in json.loads(res_gu.stdout)["sources"]] == ["s-stub"]

    # --path respects ignores_case=False vs True (substring, glob, backslash, literal bracket).
    monkeypatch.setattr(path_spelling, "ignores_case", lambda p: False)
    res_cs = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", "*.PY", "--json"])
    assert res_cs.exit_code == 0 and json.loads(res_cs.stdout)["sources"] == []
    res_cs_rel = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", "src/*.py", "--json"]
    )
    assert [item["id"] for item in json.loads(res_cs_rel.stdout)["sources"]] == ["s-b"]
    res_cs_glob = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", "*/src/*.py", "--json"]
    )
    assert [item["id"] for item in json.loads(res_cs_glob.stdout)["sources"]] == ["s-a", "s-b"]
    res_cs_sub = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", "src/", "--json"]
    )
    assert [item["id"] for item in json.loads(res_cs_sub.stdout)["sources"]] == ["s-a", "s-b"]
    res_bs = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", r"src\Alpha", "--json"]
    )
    assert [item["id"] for item in json.loads(res_bs.stdout)["sources"]] == ["s-b"]
    res_br = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", "a[1].py", "--json"]
    )
    assert [item["id"] for item in json.loads(res_br.stdout)["sources"]] == ["s-bad"]

    monkeypatch.setattr(path_spelling, "ignores_case", lambda p: True)
    res_ci = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", "DOCS/*.MD", "--json"])
    assert [item["id"] for item in json.loads(res_ci.stdout)["sources"]] == ["s-stub"]
    res_ci_sub = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--path", "SRC/OLD_ALPHA", "--json"]
    )
    assert [item["id"] for item in json.loads(res_ci_sub.stdout)["sources"]] == ["s-a"]

    # Truncation + text mode sanitization (no raw ESC, no embedded newline splitting a row).
    res_lim = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--limit", "4"]
    )
    assert res_lim.exit_code == 0, res_lim.output
    assert "\x1b" not in res_lim.stdout
    lines = res_lim.stdout.splitlines()
    assert len(lines) == 5
    assert "\\x1b[31m\\nforged" in lines[3]
    assert lines[4] == "(+1 more)"
    assert secret not in res_lim.stdout

    # Empty result text & JSON.
    res_none = runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--kind", "nope"])
    assert res_none.exit_code == 0 and "No matching sources" in res_none.stdout

    # --limit bounds enforced by Typer.
    assert runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--limit", "0"]).exit_code == 2
    assert runner.invoke(cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--limit", "501"]).exit_code == 2


def test_sources_cli_worktree_scoping_uses_inspector_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    monkeypatch.setattr(cli_io, "session_value", lambda name: None)
    root_a = tmp_path / "wt-a"
    root_b = tmp_path / "wt-b"
    root_a.mkdir()
    root_b.mkdir()
    file_a = root_a / "a.py"
    file_b = root_b / "b.py"
    file_a.write_text("a\n", encoding="utf-8", newline="\n")
    file_b.write_text("b\n", encoding="utf-8", newline="\n")
    canon_a = canonical_disk_path(root_a)

    rows = [
        {
            "id": "sa",
            "project_id": "pid-1",
            "kind": "code",
            "uri": file_a.as_uri(),
            "metadata": {"path": str(file_a), "relative_path": "a.py", "worktree": str(canon_a)},
            "sha256": "1111",
            "is_current": True,
            "content": "secret-a",
        },
        {
            "id": "sb",
            "project_id": "pid-1",
            "kind": "code",
            "uri": file_b.as_uri(),
            "metadata": {"path": str(file_b), "relative_path": "b.py", "worktree": str(canonical_disk_path(root_b))},
            "sha256": "2222",
            "is_current": True,
            "content": "secret-b",
        },
    ]
    store = _ReadOnlyStore(roots=[root_a, root_b], sources=rows)
    monkeypatch.setattr(cli_io, "store_for_read", lambda settings, **kw: store)

    res = runner.invoke(
        cli.app, ["--data-dir", str(tmp_path / "d"), "sources", "demo", "--worktree", str(root_a), "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["worktree"] == str(canon_a)
    assert data["total"] == 1
    assert [item["id"] for item in data["sources"]] == ["sa"]
    assert "secret-a" not in res.stdout and "secret-b" not in res.stdout


def test_entrypoint_preserves_glob_args_without_windows_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Click must not expand glob tokens like `--path src/*.py` via `windows_expand_args`."""
    monkeypatch.setattr(cli_io, "session_value", lambda name: None)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    for filename in ("a.py", "b.py", "only_one.py"):
        (src_dir / filename).write_text("", encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)

    rows = [
        {
            "id": "s-a",
            "project_id": "pid-1",
            "kind": "code",
            "uri": "file:///repo/src/a.py",
            "metadata": {"relative_path": "src/a.py"},
            "sha256": "1",
            "is_current": True,
        },
        {
            "id": "s-b",
            "project_id": "pid-1",
            "kind": "code",
            "uri": "file:///repo/src/b.py",
            "metadata": {"relative_path": "src/b.py"},
            "sha256": "2",
            "is_current": True,
        },
        {
            "id": "s-only-1",
            "project_id": "pid-1",
            "kind": "code",
            "uri": "file:///repo/src/only_one.py",
            "metadata": {"relative_path": "src/only_one.py"},
            "sha256": "3",
            "is_current": True,
        },
        {
            "id": "s-only-archived",
            "project_id": "pid-1",
            "kind": "code",
            "uri": "file:///repo/src/only_archived.py",
            "metadata": {"relative_path": "src/only_archived.py"},
            "sha256": "4",
            "is_current": False,
        },
        {
            "id": "s-doc",
            "project_id": "pid-1",
            "kind": "file",
            "uri": "file:///repo/README.md",
            "metadata": {"relative_path": "README.md"},
            "sha256": "5",
            "is_current": True,
        },
    ]
    store = _ReadOnlyStore(roots=[tmp_path], sources=rows)
    monkeypatch.setattr(cli_io, "store_for_read", lambda settings, **kw: store)
    seen_patterns: list[str] = []
    real_match = projects_cmd._matches_source_path

    def _spy_match(row: Any, meta: Any, pattern: str, *, icase: bool) -> bool:
        seen_patterns.append(pattern)
        return real_match(row, meta, pattern, icase=icase)

    monkeypatch.setattr(projects_cmd, "_matches_source_path", _spy_match)
    data_dir = str(tmp_path / "data")

    # Multi-file glob token must not expand into extra positional args (exit 2 on Windows).
    monkeypatch.setattr("sys.argv", ["cairnmind", "--data-dir", data_dir, "sources", "demo", "--path", "src/*.py", "--json"])
    with pytest.raises(SystemExit) as multi_exit:
        cli.entrypoint()
    assert multi_exit.value.code == 0
    multi_out, multi_err = capsys.readouterr()
    assert multi_err == ""
    assert [item["id"] for item in json.loads(multi_out)["sources"]] == [
        "s-a",
        "s-b",
        "s-only-archived",
        "s-only-1",
    ]
    assert seen_patterns and set(seen_patterns) == {"src/*.py"}

    # Single-file glob token must stay literal (not collapse to `src\only_one.py` and miss archived rows).
    seen_patterns.clear()
    monkeypatch.setattr(
        "sys.argv", ["cairnmind", "--data-dir", data_dir, "sources", "demo", "--path", "src/only_*.py", "--json"]
    )
    with pytest.raises(SystemExit) as single_exit:
        cli.entrypoint()
    assert single_exit.value.code == 0
    single_out, single_err = capsys.readouterr()
    assert single_err == ""
    assert [item["id"] for item in json.loads(single_out)["sources"]] == ["s-only-archived", "s-only-1"]
    assert seen_patterns and set(seen_patterns) == {"src/only_*.py"}
