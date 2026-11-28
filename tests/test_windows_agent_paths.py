"""The built-in agent's file tools on native Windows: a model's path is read with Windows' own rules (#514, #515)."""
from __future__ import annotations

import hashlib
import subprocess
import sys

import pytest

from cairnmind.agents.agent_journal import AgentJournal
from cairnmind.agents.agent_tools import ToolExecutor
from cairnmind.config import Settings

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="the paths are read by Windows rules")


def _tools(tmp_path, asked):
    settings = Settings.load(tmp_path / "data", create=True)
    worktree = tmp_path / "worktree"
    (worktree / "sub").mkdir(parents=True)
    (worktree / ".github" / "workflows").mkdir(parents=True)
    (worktree / "CLAUDE.md").write_text("rules\n", encoding="utf-8")
    journal = AgentJournal(settings, "windows-paths")
    return ToolExecutor(settings, worktree, session_id="windows-paths", run_id="run", generation=1, journal=journal,
                        approve=lambda request: asked.append(request) or False)


@windows_only
@pytest.mark.asyncio
async def test_a_path_that_windows_reads_as_leaving_the_worktree_is_refused(tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("SECRET-OUTSIDE", encoding="utf-8")
    digest = hashlib.sha256(b"SECRET-OUTSIDE").hexdigest()  # the real hash: a refusal is the path's, not the hash's
    asked: list = []
    tools = _tools(tmp_path, asked)
    spellings = [
        "..\\outside.txt", "sub\\..\\..\\outside.txt", "sub/..\\..\\outside.txt", f"sub/{secret}",
        f"sub/{str(secret).replace(chr(92), '/')}", "\\\\127.0.0.1\\share\\x", "\\\\?\\C:\\Windows\\win.ini",
        "\\\\.\\C:\\Windows\\win.ini", "C:outside.txt", "sub/NUL", "sub/con.txt", "sub/name.", "sub/name ",
        "sub/a:b", "sub/x\u0001y",
    ]
    for spelling in spellings:
        read = await tools.execute("read_file", {"path": spelling})
        assert read["ok"] is False and "SECRET" not in str(read), spelling
        write = await tools.execute("write_file", {"path": spelling, "content": "pwned", "expected_sha256": None})
        assert write["ok"] is False, spelling
        patch = await tools.execute("apply_patch", {"path": spelling, "expected_sha256": digest,
                                                    "old_text": "SECRET-OUTSIDE", "new_text": "changed"})
        assert patch["ok"] is False, spelling
        deleted = await tools.execute("delete_file", {"path": spelling, "expected_sha256": digest})
        assert deleted["ok"] is False, spelling
    assert secret.read_text(encoding="utf-8") == "SECRET-OUTSIDE"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["data", "outside.txt", "worktree"]
    assert not any((tmp_path / "worktree" / "sub").iterdir())


@windows_only
@pytest.mark.asyncio
async def test_a_spelling_that_windows_reads_as_a_configuring_file_asks_like_the_plain_name(tmp_path):
    asked: list = []
    tools = _tools(tmp_path, asked)
    plain = await tools.execute("write_file", {"path": ".github/workflows/ci.yml", "content": "x\n",
                                               "expected_sha256": None})
    assert plain["error_code"] == "approval_denied" and len(asked) == 1
    for spelling in (".github\\workflows\\ci.yml", ".GitHub\\workflows\\ci2.yml", "CLAUDE.md.", "CLAUDE.md ",
                     ".claude./settings.json", ".vscode/tasks.json."):
        before = len(asked)
        result = await tools.execute("write_file", {"path": spelling, "content": "x\n", "expected_sha256": None})
        assert result["ok"] is False, spelling
        assert not (tmp_path / "worktree" / ".github" / "workflows" / "ci2.yml").exists()
        assert len(asked) == before or result["error_code"] == "approval_denied", spelling
    assert (tmp_path / "worktree" / "CLAUDE.md").read_text(encoding="utf-8") == "rules\n"
    assert not (tmp_path / "worktree" / ".github" / "workflows" / "ci.yml").exists()


@windows_only
@pytest.mark.asyncio
async def test_a_junction_in_the_worktree_is_not_a_way_out_for_any_file_tool(tmp_path):
    """The case the symlink test cannot reach without a privilege: a junction is made by any user (#523)."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("do-not-touch", encoding="utf-8")
    asked: list = []
    tools = _tools(tmp_path, asked)
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "worktree" / "door"), str(outside)],
                          capture_output=True, text=True, check=False)
    assert made.returncode == 0, made.stderr
    digest = hashlib.sha256(b"do-not-touch").hexdigest()
    for door in ("door/", "door\\"):  # the backslash spelling is the one the old per-part check let through
        for name, arguments in (("read_file", {"path": door + "secret.txt"}),
                                ("write_file", {"path": door + "new.txt", "content": "x", "expected_sha256": None}),
                                ("apply_patch", {"path": door + "secret.txt", "expected_sha256": digest,
                                                 "old_text": "do-not-touch", "new_text": "changed"}),
                                ("delete_file", {"path": door + "secret.txt", "expected_sha256": digest})):
            result = await tools.execute(name, arguments)
            assert result["ok"] is False and "do-not-touch" not in str(result), (door, name)
    assert sorted(path.name for path in outside.iterdir()) == ["secret.txt"]
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "do-not-touch"


def test_the_names_windows_does_not_keep_are_told_from_ordinary_ones():
    from cairnmind.agents.agent_tools import _NOT_A_WINDOWS_NAME as refused

    for name in ("a\\b", "C:x", "a:b", "x.", "x ", "CON", "nul.txt", "Com1", "lpt\u00b2", "a|b", "a?b", "a\x01"):
        assert refused.search(name), name
    for name in (".github", ".env", "console.log", "connect", "a.b", "nulled", "com10", "readme.md", "x y"):
        assert not refused.search(name), name