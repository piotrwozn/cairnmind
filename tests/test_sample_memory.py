"""The committed sample memory stays readable by the commands its walkthrough names (issue #36).

No engine, model or service is used: these tests are what a reader with only Python does.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import tomllib
from pathlib import Path

import pytest
import typer.main
from conftest import own_package
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.memory.memory import _load_snapshot, inspect_snapshot
from cairnmind.memory.memory_audit import audit_memory
from cairnmind.memory.memory_paths import source_expected_sha256
from cairnmind.memory.memory_view import show_snapshot
from cairnmind.storage.sql import json_text

REPOSITORY = Path(__file__).resolve().parents[1]
SAMPLE = REPOSITORY / "examples" / "sample-project"
PACKAGE = SAMPLE / ".memory" / "cairnmind"
NEUTRAL = "/tmp/cairnmind-sample/trail-notes"


def test_the_sample_verifies_with_the_loader_the_commands_use():
    summary = inspect_snapshot(PACKAGE)
    assert summary["status"] == "valid" and summary["project"]["name"] == "trail-notes"
    assert summary["counts"]["plans"] == 1 and summary["counts"]["check_runs"] == 1 and summary["counts"]["records"] == 7


def test_the_sample_shows_what_the_walkthrough_says_it_shows():
    decisions = show_snapshot(PACKAGE, kind="decision")
    assert decisions.count("[decision] confirmed") == 2 and decisions.count("[decision] superseded") == 1
    assert "  | Every note gets a random UUID as its identifier." in decisions
    assert "  | Notes are numbered in the order they are written." in decisions
    assert f"  sources: note://trail-notes/2026-03-02-storage, {NEUTRAL}/trail_notes/store.py" in decisions
    everything = show_snapshot(PACKAGE)
    assert "[constraint] confirmed" in everything and "Plans (1 shown of 1)" in everything
    assert "[plan] Find notes by tag" in everything and "active in the origin worktree" in everything
    for line in ("  1. [done] Store a list of tags with each note", "  2. [in_progress] List the notes that carry a given tag",
                 "  3. [todo] Describe tags in the README"):
        assert line in everything
    assert "historical check runs" in everything and "      unit: passed, ended " in everything
    assert "reported by an agent, not verified by this view: acceptance passed" in everything


def _block(text, needle):
    return next(block for block in text.split("\n\n") if needle in block)


def test_the_sample_shows_source_text_replacement_and_criteria():
    decisions = show_snapshot(PACKAGE, kind="decision", sources_text=True)
    storage = _block(decisions, "key: storage-format")
    assert ("  source note://trail-notes/2026-03-02-storage (sensitivity: conversation):\n"
            "    | Meeting notes, 2 March.") in storage
    # Identifiers change with every build of the sample, so the new decision is found through the old one.
    replaced = _block(decisions, "[decision] superseded")
    new_id = re.search(r"  replaced by: (\S+) \(note-identifiers\)", replaced).group(1)
    replacing = _block(decisions, f"  id: {new_id}")
    assert "[decision] confirmed" in replacing and "  replaces: " in replacing
    assert "Meeting notes, 2 March." not in show_snapshot(PACKAGE, kind="decision")
    first = _block(show_snapshot(PACKAGE, kind="task"), "| Store a list of tags with each note")
    assert ("  acceptance criteria:\n    - The unit check passes. (check: unit)\n"
            "    - A note written before tags existed still loads. (no check)\n") in first


def test_the_command_has_the_sources_option_and_prints_the_note_under_its_decision(monkeypatch):
    for name in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    result = CliRunner().invoke(cli.app, ["memory", "show", str(PACKAGE), "--kind", "decision", "--sources"])
    assert result.exit_code == 0, result.output
    assert "    | Meeting notes, 2 March." in result.output
    # The help text is read from the command itself: a narrow, coloured terminal wraps "--sources" in the box.
    show = typer.main.get_command(cli.app).commands["memory"].commands["show"]
    option = next(param for param in show.params if param.name == "sources")
    assert option.opts == ["--sources"] and "printed under each" in option.help


def test_the_sample_names_no_machine_and_holds_only_what_its_manifest_lists():
    manifest = json.loads((PACKAGE / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["origin_root"] == NEUTRAL
    files = sorted(path.relative_to(PACKAGE).as_posix() for path in PACKAGE.rglob("*") if path.is_file())
    assert "manifest.json" in files and all(re.fullmatch(r"manifest\.json|objects/[0-9a-f]{64}\.json|manifests/[0-9a-f]{64}\.json", name)
                                            for name in files), files
    text = "".join(path.read_text(encoding="utf-8") for path in PACKAGE.rglob("*.json"))
    for forbidden in ("/home/", "/mnt/", "/Users/", "\\\\Users\\\\", "OneDrive"):
        assert forbidden not in text, forbidden
    # What the sample is there to show is in the package, also where the read-only view does not print it.
    assert '"criterion_checks"' in text and '"supersedes"' in text and "The unit check passes." in text


def test_the_code_the_sample_points_at_is_the_code_in_the_repository():
    code_lf = (SAMPLE / "trail_notes" / "store.py").read_bytes().replace(b"\r\n", b"\n")
    expected_sha = hashlib.sha256(code_lf).hexdigest()
    objects = [json.loads(path.read_text(encoding="utf-8")) for path in (PACKAGE / "objects").glob("*.json")]
    stored = [row for row in _rows(objects) if row.get("uri") == f"{NEUTRAL}/trail_notes/store.py"]
    assert stored, "run scripts/build_sample_memory.py after changing the sample's code"
    assert stored[0].get("evidence_type") == "git_ref" and stored[0].get("content") == ""
    assert source_expected_sha256(stored[0]) == expected_sha, (
        "run scripts/build_sample_memory.py after changing the sample's code"
    )
    for rel in ("checks/notes_check.py", "trail_notes/__init__.py"):
        assert (SAMPLE / rel).read_text(encoding="utf-8").strip(), rel


def test_the_sample_check_profile_and_audit_match_the_repository():
    raw_profile = tomllib.loads((SAMPLE / ".cairnmind" / "checks.toml").read_text(encoding="utf-8"))["checks"]["unit"]
    expected_profile = {
        "id": "unit",
        "argv": raw_profile["argv"],
        "cwd": raw_profile.get("cwd", "."),
        "timeout_seconds": raw_profile.get("timeout_seconds", 600),
        "output_limit_bytes": raw_profile.get("output_limit_bytes", 10_485_760),
        "extra_inputs": sorted(raw_profile.get("extra_inputs", [])),
    }
    expected_hash = hashlib.sha256(json_text(expected_profile).encode("utf-8")).hexdigest()
    _, _, manifest, payload = _load_snapshot(PACKAGE)
    assert manifest.get("profile") == "team" and manifest.get("contains_transcripts") is False
    assert len(payload["check_runs"]) == 1
    run = payload["check_runs"][0]
    assert run["profile_hash"] == expected_hash, (
        "run scripts/build_sample_memory.py after changing examples/sample-project/.cairnmind/checks.toml"
    )
    profile_uri = f"check://{run['id']}/profile"
    sources = {row["uri"]: row for row in payload["sources"]}
    assert profile_uri in sources
    recorded_profile = json.loads(sources[profile_uri]["content"])
    for key in ("id", "argv", "cwd", "timeout_seconds", "output_limit_bytes", "extra_inputs"):
        assert recorded_profile[key] == expected_profile[key]
    assert recorded_profile["hash"] == expected_hash
    audit = audit_memory(PACKAGE, check_history=False)
    assert audit["status"] == "passed" and audit["findings"] == [], audit


def _rows(objects):
    for item in objects:
        if isinstance(item, dict):
            yield item
            for value in item.values():
                if isinstance(value, dict):
                    yield value


def _commands():
    text = (SAMPLE / "README.md").read_text(encoding="utf-8")
    return [line.strip() for block in re.findall(r"```bash\n(.*?)```", text, re.S) for line in block.splitlines()
            if line.strip().startswith("cairnmind ")]


def test_every_command_of_the_walkthrough_runs_with_nothing_installed_but_python(tmp_path, monkeypatch):
    commands = _commands()
    assert len(commands) >= 4 and all(" memory show " in line or " memory inspect " in line for line in commands), commands
    missing = tmp_path / "nothing" / "here"
    for name in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: pytest.fail("the walkthrough made an HTTP call"))
    own_package(monkeypatch, "cairnmind", "subprocess", Popen=lambda *a, **k: pytest.fail("the walkthrough started a process"))
    monkeypatch.chdir(REPOSITORY)
    before = {path: path.read_bytes() for path in PACKAGE.rglob("*") if path.is_file()}
    for line in commands:
        result = CliRunner().invoke(cli.app, ["--data-dir", str(missing), *shlex.split(line)[1:]])
        assert result.exit_code == 0, (line, result.output or repr(result.exception))
        assert "trail-notes" in result.output
    assert not missing.parent.exists()
    assert before == {path: path.read_bytes() for path in PACKAGE.rglob("*") if path.is_file()}
