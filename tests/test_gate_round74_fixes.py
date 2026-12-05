"""Regression tests for Round 74 hardening (#860): oversized STATIC_FILES collected as read_tree errors."""
from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from cairnmind.cli import app
from cairnmind.memory.memory_published_check import MAX_FILE_BYTES, STATIC_FILES, check_directory, read_tree
from cairnmind.memory.memory_published_secrets import Rules


def test_read_tree_collects_oversized_static_files_as_errors(tmp_path: Path) -> None:
    for static_name in sorted(STATIC_FILES):
        pub_dir = tmp_path / f"pkg_{static_name.strip('.')}" / ".memory" / "cairnmind-published"
        pub_dir.mkdir(parents=True)
        (pub_dir / static_name).write_bytes(b"x" * (MAX_FILE_BYTES + 1))

        files, errors = read_tree(pub_dir)
        assert static_name not in files
        assert (static_name, "the file is larger than 1 MiB") in errors

        parsed, dir_errors = check_directory(pub_dir, Rules())
        assert parsed is None
        assert (static_name, "the file is larger than 1 MiB") in dir_errors

    repo = tmp_path / "repo_audit"
    published = repo / ".memory" / "cairnmind-published"
    published.mkdir(parents=True)
    (published / "FORMAT.json").write_bytes(b"{" + b" " * MAX_FILE_BYTES + b"}")

    res = CliRunner().invoke(app, ["memory", "audit", str(repo), "--no-history", "--json"])
    assert res.exit_code == 1, res.output
    payload = json.loads(res.stdout)
    assert payload["status"] != "passed"
    assert any(f.get("code") == "published_error" for f in payload.get("findings", []))
