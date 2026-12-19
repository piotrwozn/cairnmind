"""Fast-tier CLI tests for `cairnmind check run` hints and `cairnmind check scope` (zero ArcadeDB)."""
from __future__ import annotations

import json
import subprocess
from contextlib import nullcontext
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairnmind.cli import app
from cairnmind.cli_cmds import io as cli_io
from cairnmind.memory import verification, verification_diagnostics
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.store import Store


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


class _ReadOnlyStore:
    def __init__(self, project_id: str, name: str, root: Path) -> None:
        self.project_id = project_id
        self.name = name
        self.root = canonical_disk_path(root)
        self.seen_kinds: list[frozenset[str]] = []

    def resolve_project(self, project_ref: str) -> dict[str, str]:
        if project_ref in (self.project_id, self.name):
            return {"id": self.project_id, "name": self.name, "root": str(self.root)}
        raise ValueError(f"Unknown project: {project_ref}")

    def find(self, collection: str, where=(), **kwargs):
        assert collection in {"projects", "project_roots", "sessions"}
        if collection == "project_roots":
            return [{"project_id": self.project_id, "path": str(self.root)}]
        return []

    def read_consistently(self, fn, kinds):
        self.seen_kinds.append(frozenset(kinds))
        _, value = fn()
        return value


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.invalid")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8", newline="\n")
    (repo / "a.py").write_text("A = 1\n", encoding="utf-8", newline="\n")
    (repo / "b.py").write_text("B = 2\n", encoding="utf-8", newline="\n")
    (repo / ".cairnmind").mkdir()
    (repo / ".cairnmind" / "checks.toml").write_text(
        '[checks.unit]\nargv = ["pytest"]\nextra_inputs = ["ignored/*.gen"]\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "x.gen").write_text("X\n", encoding="utf-8", newline="\n")
    return canonical_disk_path(repo)


def test_check_run_stdout_is_pure_json_and_stderr_hints_only_on_drift_or_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    data_dir = tmp_path / "data"
    fake_store = _ReadOnlyStore("pid-1", "demo", tmp_path)
    monkeypatch.setattr(Store, "__init__", lambda *a, **k: pytest.fail("Store.__init__ should not run"))
    monkeypatch.setattr(cli_io, "store_for", lambda settings, **kw: fake_store)
    monkeypatch.setattr(cli_io, "actor_write", lambda store, settings, pid, wt=None, **kw: nullcontext(str(tmp_path)))

    # 1. Passing run: exit 0, pure JSON stdout, empty stderr.
    passing = {"id": "r1", "passed": True, "outcome": "completed", "returncode": 0, "reasons": []}
    monkeypatch.setattr(verification, "run_check", lambda *a, **k: passing)
    res_ok = runner.invoke(app, ["--data-dir", str(data_dir), "check", "run", "demo", "unit", "--task", "t1"])
    assert res_ok.exit_code == 0, res_ok.output
    assert json.loads(res_ok.stdout) == passing
    assert res_ok.stderr == ""

    # 2. Drift failure: exit 1, pure JSON stdout, sanitized stderr hints.
    drift = {
        "id": "r2",
        "profile_id": "unit",
        "passed": False,
        "outcome": "completed",
        "returncode": 0,
        "reasons": ["code changed during check"],
        "diagnostics": {
            "code_change": verification_diagnostics.diff_manifests(
                [{"path": "a.py", "sha256": "1"}],
                [{"path": "a.py", "sha256": "2"}, {"path": "gen\x1b[31m.tmp", "sha256": "3"}],
                before_head="h1",
                after_head="h1",
            )
        },
    }
    monkeypatch.setattr(verification, "run_check", lambda *a, **k: drift)
    res_drift = runner.invoke(app, ["--data-dir", str(data_dir), "check", "run", "demo", "unit", "--task", "t1"])
    assert res_drift.exit_code == 1
    assert json.loads(res_drift.stdout) == drift
    assert "\x1b" not in res_drift.stderr
    assert "gen\\x1b[31m.tmp" in res_drift.stderr
    assert ".gitignore" in res_drift.stderr
    assert "cairnmind check scope demo --profile unit" in res_drift.stderr

    # 3. Unknown state failure: exit 1, pure JSON stdout, sanitized stderr hints.
    unknown = {
        "id": "r3",
        "passed": False,
        "outcome": "completed",
        "returncode": 0,
        "reasons": ["code state unknown"],
        "diagnostics": {"unknowns_before": ["extra input has no matches: bad\x1b[2m"]},
    }
    monkeypatch.setattr(verification, "run_check", lambda *a, **k: unknown)
    res_unk = runner.invoke(app, ["--data-dir", str(data_dir), "check", "run", "demo", "unit", "--task", "t1"])
    assert res_unk.exit_code == 1
    assert json.loads(res_unk.stdout) == unknown
    assert "\x1b" not in res_unk.stderr
    assert "bad\\x1b[2m" in res_unk.stderr

    # 4. Unrelated non-zero failure: exit 1, pure JSON stdout, empty stderr.
    unrelated = {"id": "r4", "passed": False, "outcome": "completed", "returncode": 2, "reasons": []}
    monkeypatch.setattr(verification, "run_check", lambda *a, **k: unrelated)
    res_fail = runner.invoke(app, ["--data-dir", str(data_dir), "check", "run", "demo", "unit", "--task", "t1"])
    assert res_fail.exit_code == 1
    assert json.loads(res_fail.stdout) == unrelated
    assert res_fail.stderr == ""


def test_check_scope_cli_readonly_json_text_flags_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli_io.READ_KINDS["check scope"] == frozenset({"project", "scope", "session"})
    repo = _make_repo(tmp_path)
    data_dir = tmp_path / "data"
    fake_store = _ReadOnlyStore("pid-1", "demo", repo)
    opened_readonly = 0

    def fake_store_for_read(_settings):
        nonlocal opened_readonly
        opened_readonly += 1
        return fake_store

    monkeypatch.setattr(Store, "__init__", lambda *a, **k: pytest.fail("check scope must not prepare Store"))
    monkeypatch.setattr(cli_io, "store_for", lambda *a, **k: pytest.fail("check scope must use store_for_read"))
    monkeypatch.setattr(cli_io, "store_for_read", fake_store_for_read)
    runner = CliRunner()

    # Invalid --path "" and NUL exit 2 before opening store; invalid --limit exits 2.
    for bad_args in (
        ["check", "scope", "demo", "--path", ""],
        ["check", "scope", "demo", "--path", "a\x00b"],
        ["check", "scope", "demo", "--limit", "0"],
        ["check", "scope", "demo", "--limit", "10001"],
    ):
        bad = runner.invoke(app, ["--data-dir", str(data_dir), *bad_args])
        assert bad.exit_code == 2, (bad_args, bad.output)
    assert opened_readonly == 0

    # Default text output (no --json).
    res_text = runner.invoke(app, ["--data-dir", str(data_dir), "check", "scope", "demo"])
    assert res_text.exit_code == 0, res_text.output
    assert "Verification scope: demo (pid-1)" in res_text.stdout
    assert "whole_worktree_bytes" in res_text.stdout
    assert res_text.stderr == ""
    assert not data_dir.exists()

    # JSON output with --profile, --worktree, --files, --limit, --path (included & outside_root).
    res_json = runner.invoke(
        app,
        [
            "--data-dir", str(data_dir),
            "check", "scope", "demo",
            "--profile", "unit",
            "--worktree", str(repo),
            "--files", "--limit", "2",
            "--path", "ignored/x.gen",
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["profile"] == "unit" and payload["scope_model"] == "whole_worktree_bytes"
    assert len(payload["files"]) == 2 and payload["files_limit"] == 2 and payload["files_truncated"] is True
    assert payload["path_check"]["included"] is True and payload["path_check"]["reason"] == "extra_input"

    res_out = runner.invoke(
        app, ["--data-dir", str(data_dir), "check", "scope", "demo", "--path", "../outside", "--json"]
    )
    assert res_out.exit_code == 0, res_out.output
    assert json.loads(res_out.stdout)["path_check"]["reason"] == "outside_root"
    assert all(k == frozenset({"project", "scope", "session"}) for k in fake_store.seen_kinds)
