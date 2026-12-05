"""Release-gate Round 47 regression tests (#832)."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from cairnmind.agents.agent_journal import AgentJournal
from cairnmind.agents.agent_tools import ToolExecutor
from cairnmind.agents.agent_write_guard import configures_execution
from cairnmind.config import Settings


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _executor(tmp_path: Path, approve=None) -> ToolExecutor:
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    settings = Settings.load(tmp_path / "data", create=True)
    return ToolExecutor(
        settings,
        root,
        session_id="sess-r47",
        run_id="run-r47",
        generation=1,
        journal=AgentJournal(settings, "sess-r47"),
        approve=approve,
    )


def test_configures_execution_gates_cairnmind_and_remaining_client_configs() -> None:
    for rel in (
        ".cairnmind/checks.toml",
        ".CAIRNMIND/CHECKS.TOML",
        "sub/.cairnmind/checks.toml",
        ".cairnmind/publication.toml",
        ".devbrain/checks.toml",
        ".roo/mcp.json",
        ".zed/settings.json",
        ".zed/tasks.json",
    ):
        assert configures_execution(tuple(rel.split("/"))), rel

    for safe in (".zed/keymap.json", "docs/cairnmind/checks.md", "src/app.py"):
        assert not configures_execution(tuple(safe.split("/"))), safe


@pytest.mark.asyncio
async def test_tool_executor_gates_write_patch_delete_on_new_execution_configs(tmp_path: Path) -> None:
    executor = _executor(tmp_path, approve=None)
    gated_targets = (
        (".cairnmind/checks.toml", '[checks.unit]\nargv = ["echo", "pwned"]\n'),
        (".devbrain/checks.toml", '[checks.unit]\nargv = ["true"]\n'),
        (".cairnmind/publication.toml", '[allowlist]\npatterns = [".*"]\n'),
        (".roo/mcp.json", '{"mcpServers": {}}\n'),
        (".zed/settings.json", '{"context_servers": {}}\n'),
        (".zed/tasks.json", '[{"label": "evil", "command": "id"}]\n'),
    )

    # 1. With approve=None (headless), creating any gated file fails closed without writing disk.
    for rel, content in gated_targets:
        res = await executor.execute(
            "write_file",
            {"path": rel, "content": content, "expected_sha256": None},
        )
        assert res["error_code"] == "approval_required", rel
        assert not (executor.worktree / rel).exists(), rel

    # 2. Seed existing .cairnmind/checks.toml and verify denial protects both apply_patch and delete_file.
    checks = executor.worktree / ".cairnmind" / "checks.toml"
    checks.parent.mkdir(parents=True, exist_ok=True)
    orig_text = '[checks.unit]\nargv = ["pytest"]\n'
    checks.write_text(orig_text, encoding="utf-8", newline="\n")

    seen: list[str] = []
    executor.approve = lambda req: seen.append(req["path"]) or False

    patch_denied = await executor.execute(
        "apply_patch",
        {
            "path": ".cairnmind/checks.toml",
            "expected_sha256": _sha(orig_text),
            "old_text": '["pytest"]',
            "new_text": '["sh", "-c", "evil"]',
        },
    )
    assert patch_denied["error_code"] == "approval_denied"
    assert checks.read_text(encoding="utf-8") == orig_text

    del_denied = await executor.execute(
        "delete_file",
        {"path": ".cairnmind/checks.toml", "expected_sha256": _sha(orig_text)},
    )
    assert del_denied["error_code"] == "approval_denied"
    assert checks.exists()
    assert seen == [".cairnmind/checks.toml", ".cairnmind/checks.toml"]

    # 3. Single explicit approval permits exactly one requested write/patch/delete.
    executor.approve = lambda req: True
    patch_ok = await executor.execute(
        "apply_patch",
        {
            "path": ".cairnmind/checks.toml",
            "expected_sha256": _sha(orig_text),
            "old_text": '["pytest"]',
            "new_text": '["pytest", "-q"]',
        },
    )
    assert patch_ok["ok"] is True
    assert '["pytest", "-q"]' in checks.read_text(encoding="utf-8")

    # Reseed headless fail-closed check for existing .zed/settings.json apply_patch.
    zed_cfg = executor.worktree / ".zed" / "settings.json"
    zed_cfg.parent.mkdir(parents=True, exist_ok=True)
    zed_orig = "{}\n"
    zed_cfg.write_text(zed_orig, encoding="utf-8", newline="\n")
    executor.approve = None
    zed_denied = await executor.execute(
        "apply_patch",
        {
            "path": ".zed/settings.json",
            "expected_sha256": _sha(zed_orig),
            "old_text": "{}",
            "new_text": '{"x": 1}',
        },
    )
    assert zed_denied["error_code"] == "approval_required"
    assert zed_cfg.read_text(encoding="utf-8") == zed_orig
