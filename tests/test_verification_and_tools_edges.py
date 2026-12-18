"""Edge-case tests for verification.py and agent_tools.py (pure fast-tier)."""
from __future__ import annotations

import asyncio
import stat
import subprocess
from types import SimpleNamespace

import pytest
from conftest import own_module

from cairnmind.agents import agent_tools
from cairnmind.config import Settings
from cairnmind.memory import verification as ver
from cairnmind.memory import verification_diagnostics as diag


class _MiniStore:
    def __init__(self, root):
        self.root = str(root)

    def resolve_project(self, project_id):
        return {"id": project_id, "root": self.root}

    def query(self, sql, params=None):
        return []


def test_verification_entries_manifest_profiles_and_stop_group_edges(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("hi", encoding="utf-8")

    # _entry: unsupported mode (FIFO-like via monkeypatched Path.lstat) and OSError unreadable
    from pathlib import Path
    unknowns = []
    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(st_mode=stat.S_IFIFO | 0o600))
    entry = ver._entry(root, "a.txt", "100644", unknowns, lambda p: True)
    assert entry["kind"] == "unsupported" and any("unsupported input" in u for u in unknowns)

    unknowns = []
    monkeypatch.setattr(Path, "lstat", lambda self: (_ for _ in ()).throw(PermissionError("denied")))
    entry = ver._entry(root, "a.txt", "100644", unknowns, lambda p: True)
    assert entry["kind"] == "unreadable" and any("unreadable input" in u for u in unknowns)
    monkeypatch.undo()

    # _manifest: unmerged stage + extra_input directory recursion
    sub = root / "extra_dir"
    sub.mkdir()
    (sub / "nested.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        ver,
        "_git",
        lambda r, *args: b"100644 0000 2\ta.txt\0" if "--stage" in args else b"",
    )
    entries, man_unknowns = ver._manifest(root, ["extra_dir"])
    assert any("unmerged Git input" in u for u in man_unknowns)
    assert any(e["path"] == "extra_dir/nested.txt" for e in entries)

    # require_git_tree: check-ignore returncode 2 raises ValueError
    monkeypatch.setattr(ver, "_git", lambda r, *args: str(tmp_path).encode())
    own_module(monkeypatch, "cairnmind.memory.git_worktree", "subprocess",
               run=lambda *a, **k: SimpleNamespace(returncode=2, stdout=b"", stderr=b""))
    with pytest.raises(ValueError, match="Cannot inspect Git worktree"):
        ver.require_git_tree(root)
    monkeypatch.undo()

    # load_profiles validation errors & declared_check_names invalid TOML
    cfg_dir = root / ".cairnmind"
    cfg_dir.mkdir()
    cfg = cfg_dir / "checks.toml"
    store = _MiniStore(root)
    monkeypatch.setattr(ver, "_root", lambda s, pid, wt=None: root.resolve())

    cfg.write_text("[checks.bad]\nargv=['pytest']\nunknown_key=1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid check profile"):
        ver.load_profiles(store, "p1")

    cfg.write_text("[checks.bad]\nargv=['pytest']\ntimeout_seconds=0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="timeout"):
        ver.load_profiles(store, "p1")

    cfg.write_text("[checks.bad]\nargv=['pytest']\noutput_limit_bytes=0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="output limit"):
        ver.load_profiles(store, "p1")

    cfg.write_text("not = [valid toml", encoding="utf-8")
    assert ver.declared_check_names(root) is None

    # _stop_group: job path with TimeoutExpired fallback to kill(), and job=None POSIX path
    killed = []

    class _SlowProc:
        pid = 12345

        def __init__(self):
            self.calls = 0

        def wait(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired(["x"], timeout)
            return 0

        def kill(self):
            killed.append(True)

    ver._stop_group(_SlowProc(), job=SimpleNamespace(terminate=lambda grace_seconds=0.3: None))
    assert killed == [True]

    monkeypatch.setattr(ver, "terminate_group", lambda pid, force=False: (_ for _ in ()).throw(ProcessLookupError()))
    ver._stop_group(_SlowProc(), job=None)

    # _execute rejects escaped cwd
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    res = ver._execute({"argv": ["echo", "hi"], "cwd": "../outside", "timeout_seconds": 5, "output_limit_bytes": 1000}, root, out_dir)
    assert "escaped" in str(res)


@pytest.mark.asyncio
async def test_agent_tools_walk_search_and_terminate_edges(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    (work / "nul.bin").write_bytes(b"abc\x00def")
    (work / "bad.utf8").write_bytes(b"\xff\xfe")
    (work / "good.txt").write_text("hello world\n", encoding="utf-8")

    settings = Settings(data_dir=tmp_path / "data")
    journal = SimpleNamespace(append=lambda *a, **k: {"id": "e1"}, redact=lambda v: v)
    tools = agent_tools.ToolExecutor(settings, work, session_id="s1", run_id="r1", generation=1, journal=journal)

    # _list non-bool recursive
    with pytest.raises(agent_tools.ToolError, match="boolean"):
        tools._list({"recursive": "yes"})

    # _search invalid args + skips binary/invalid utf8 files
    with pytest.raises(agent_tools.ToolError, match="nonempty"):
        tools._search({"query": ""})
    with pytest.raises(agent_tools.ToolError, match="boolean"):
        tools._search({"query": "hello", "case_sensitive": "no"})
    found = tools._search({"query": "hello"})
    assert len(found["matches"]) == 1

    # _walk depth >= 32 truncation
    cur = work
    for i in range(34):
        cur = cur / f"d{i}"
        cur.mkdir()
    listed = tools._list({"recursive": True, "limit": 500})
    assert listed["truncated"] is True

    # _terminate on Windows: job timeout -> False; job raises -> False; no job + process wait timeout -> False
    monkeypatch.setattr(agent_tools, "IS_WINDOWS", True)
    monkeypatch.setattr(agent_tools, "KILL_WAIT_SECONDS", 0.05)

    class _FakeProc:
        pid = 777

        def kill(self):
            pass

        async def wait(self):
            await asyncio.sleep(5)

    proc = _FakeProc()
    tools._jobs[proc.pid] = SimpleNamespace(terminate=lambda: None, running=lambda: True)
    assert await tools._terminate(proc, birth=None) is False

    tools._jobs[proc.pid] = SimpleNamespace(
        terminate=lambda: None,
        running=lambda: (_ for _ in ()).throw(RuntimeError("job err")),
    )
    assert await tools._terminate(proc, birth=None) is False

    tools._jobs.pop(proc.pid)
    monkeypatch.setattr(agent_tools, "recorded", lambda pid, birth: True)
    assert await tools._terminate(proc, birth=None) is False

    # _kill_group swallows exception; _signal_group handles ProcessLookupError & owned=False
    agent_tools.ToolExecutor._kill_group(SimpleNamespace(pid=1, kill=lambda: (_ for _ in ()).throw(OSError("x"))), None)
    monkeypatch.setattr(agent_tools, "recorded", lambda pid, birth: False)
    assert await agent_tools.ToolExecutor._signal_group(123, proc, None) is True
    monkeypatch.setattr(agent_tools, "recorded", lambda pid, birth: True)
    own_module(monkeypatch, agent_tools, "os", killpg=lambda pgid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    own_module(monkeypatch, agent_tools, "signal", SIGKILL=9)
    assert await agent_tools.ToolExecutor._signal_group(123, proc, None) is True


def test_diff_manifests_unavailable_round_robin_and_path_bounds():
    unavailable = diag.diff_manifests(None, [{"path": "a.py"}], before_head="aaa", after_head="bbb")
    assert unavailable == {
        "head_changed": True,
        "head_before": "aaa",
        "head_after": "bbb",
        "added": [],
        "modified": [],
        "removed": [],
        "total_added": 0,
        "total_modified": 0,
        "total_removed": 0,
        "total_changed": 0,
        "truncated": False,
        "paths_unavailable": True,
    }
    unavailable_after = diag.diff_manifests([{"path": "a.py"}], None, before_head="aaa", after_head="aaa")
    assert unavailable_after["paths_unavailable"] is True and unavailable_after["head_changed"] is False

    # Detects sha256, mode, index_mode, kind, and symlink target differences.
    before = [
        {"path": "sha.py", "kind": "file", "sha256": "1", "mode": 0o644, "index_mode": "100644"},
        {"path": "mode.py", "kind": "file", "sha256": "1", "mode": 0o644, "index_mode": "100644"},
        {"path": "idx.py", "kind": "file", "sha256": "1", "mode": 0o644, "index_mode": "100644"},
        {"path": "kind.py", "kind": "file", "sha256": "1"},
        {"path": "link", "kind": "symlink", "target": "old"},
        {"path": "same.py", "kind": "file", "sha256": "9"},
        {"path": "gone.py", "kind": "file", "sha256": "2"},
    ]
    after = [
        {"path": "sha.py", "kind": "file", "sha256": "2", "mode": 0o644, "index_mode": "100644"},
        {"path": "mode.py", "kind": "file", "sha256": "1", "mode": 0o755, "index_mode": "100644"},
        {"path": "idx.py", "kind": "file", "sha256": "1", "mode": 0o644, "index_mode": "100755"},
        {"path": "kind.py", "kind": "missing"},
        {"path": "link", "kind": "symlink", "target": "new"},
        {"path": "same.py", "kind": "file", "sha256": "9"},
        {"path": "new.py", "kind": "file", "sha256": "3"},
    ]
    diff = diag.diff_manifests(before, after, before_head="h1", after_head="h2")
    assert "paths_unavailable" not in diff
    assert diff["head_changed"] is True
    assert diff["added"] == ["new.py"]
    assert diff["removed"] == ["gone.py"]
    assert diff["modified"] == ["idx.py", "kind.py", "link", "mode.py", "sha.py"]
    assert diff["total_changed"] == 7 and diff["truncated"] is False

    # Round-robin prevents many added files from hiding modified/removed entries.
    many_before = [
        {"path": "keep_mod.py", "sha256": "1"},
        {"path": "keep_rem.py", "sha256": "1"},
    ]
    many_after = [{"path": "keep_mod.py", "sha256": "2"}] + [
        {"path": f"gen_{i:03d}.py", "sha256": "x"} for i in range(60)
    ]
    capped = diag.diff_manifests(many_before, many_after, limit=5)
    assert capped["added"] == ["gen_000.py", "gen_001.py", "gen_002.py"]
    assert capped["modified"] == ["keep_mod.py"]
    assert capped["removed"] == ["keep_rem.py"]
    assert capped["total_added"] == 60 and capped["total_changed"] == 62 and capped["truncated"] is True

    default_capped = diag.diff_manifests(many_before, many_after)
    assert len(default_capped["added"]) == diag.MAX_DIFF_PATHS - 2
    assert default_capped["truncated"] is True

    zero_cap = diag.diff_manifests(many_before, many_after, limit=0)
    assert zero_cap["added"] == [] and zero_cap["total_changed"] == 62 and zero_cap["truncated"] is True

    # Path bounding at MAX_PATH_CHARS preserves sorted order after truncation.
    prefix = "p" * (diag.MAX_PATH_CHARS - 3)
    exact_500 = prefix + "zzz"
    over_500 = prefix + "aaaa"
    bounded = diag.diff_manifests([], [{"path": exact_500}, {"path": over_500}])
    assert bounded["added"] == [prefix + "...", exact_500]
    assert all(len(p) == diag.MAX_PATH_CHARS for p in bounded["added"])


def test_build_check_diagnostics_and_format_failure_hints():
    clean = {"head": "h1", "unknowns": []}
    assert diag.build_check_diagnostics([], clean, clean) is None
    assert diag.build_check_diagnostics(["profile changed during check"], clean, clean) is None
    assert diag.build_check_diagnostics(["code state unknown"], clean, clean) is None

    many_unknowns = [f"u-{i}" for i in range(diag.MAX_UNKNOWNS + 3)]
    built = diag.build_check_diagnostics(
        ["code changed during check", "code state unknown"],
        {"head": "h1", "unknowns": many_unknowns},
        {"head": "h2", "unknowns": ["after-only"]},
        before_entries=[{"path": "a.py", "sha256": "1"}],
        after_entries=[{"path": "a.py", "sha256": "2"}],
        before_capture_change={"head_changed": False, "added": ["race.tmp"], "total_added": 1, "total_changed": 1},
        after_capture_change={"head_changed": True, "head_before": "h1", "head_after": "h2", "total_changed": 0},
    )
    assert built is not None
    assert len(built["unknowns_before"]) == diag.MAX_UNKNOWNS
    assert built["unknowns_before_truncated"] is True
    assert built["unknowns_after"] == ["after-only"]
    assert "unknowns_after_truncated" not in built
    assert built["code_change"]["modified"] == ["a.py"]
    assert built["capture_change_before"]["added"] == ["race.tmp"]
    assert built["capture_change_after"]["head_changed"] is True

    # format_check_failure_hints skips passed runs and unrelated failures.
    assert diag.format_check_failure_hints({"passed": True, "reasons": ["code changed during check"]}) == []
    assert diag.format_check_failure_hints({"passed": False, "reasons": ["profile changed during check"]}) == []
    assert diag.format_check_failure_hints({"passed": False, "reasons": "not-a-list"}) == []

    # Round-robin hint sampling + (+N more) + ANSI/newline/tab sanitization.
    dirty_change = diag.diff_manifests(
        [{"path": "mod\x1b[31m.py", "sha256": "1"}, {"path": "rem\nline.py", "sha256": "1"}],
        [{"path": "mod\x1b[31m.py", "sha256": "2"}] + [{"path": f"a{i:02d}\t.py"} for i in range(15)],
        before_head="abc\x1b[1m",
        after_head="def",
    )
    hints = diag.format_check_failure_hints(
        {
            "passed": False,
            "profile_id": "unit\x1b[2m",
            "reasons": ["code changed during check"],
            "diagnostics": {"code_change": dirty_change},
        },
        project="proj\nname",
    )
    joined = "\n".join(hints)
    assert "\x1b" not in joined and "\t" not in joined
    assert all("\n" not in line for line in hints)
    assert "HEAD changed from abc\\x1b[1m to def." in joined
    assert "(+7 more)" in joined
    assert "~mod\\x1b[31m.py" in joined and "-rem\\nline.py" in joined
    assert "cairnmind check scope proj\\nname --profile unit\\x1b[2m" in joined
    assert ".gitignore" in joined and "extra_inputs" in joined and "python -B" in joined

    # Missing diagnostics falls back to paths_unavailable + code_before/code_after heads; default PROJECT label.
    fallback = diag.format_check_failure_hints({
        "passed": False,
        "reasons": ["code changed during check"],
        "code_before": {"head": "h1"},
        "code_after": {"head": None},
    })
    assert any("HEAD changed from h1 to none." in line for line in fallback)
    assert any("manifest diff unavailable" in line for line in fallback)
    assert any("cairnmind check scope PROJECT" in line and "--profile" not in line for line in fallback)

    # Empty sample lists with nonzero total_changed, and zero-diff fingerprint mismatch.
    no_samples = diag.format_check_failure_hints({
        "passed": False,
        "reasons": ["code changed during check"],
        "diagnostics": {"code_change": diag.diff_manifests([], [{"path": "x.py"}], limit=0)},
    })
    assert any(line.endswith("1 added.") for line in no_samples)
    zero_diff = diag.format_check_failure_hints({
        "passed": False,
        "reasons": ["code changed during check"],
        "diagnostics": {"code_change": diag.diff_manifests([], [], before_head="h", after_head="h")},
    })
    assert any("without recorded file or HEAD differences" in line for line in zero_diff)
    head_only = diag.format_check_failure_hints({
        "passed": False,
        "reasons": ["code changed during check"],
        "diagnostics": {"code_change": diag.diff_manifests([], [], before_head="h1", after_head="h2")},
    })
    assert head_only[0] == "Code changed during check: HEAD changed from h1 to h2."
    assert len(head_only) == 2

    # Unknown state hints: truncated (>10 and <=10), fallback to code_after.unknowns, capture_change summary.
    unknown_hints = diag.format_check_failure_hints({
        "passed": False,
        "reasons": ["code state unknown"],
        "diagnostics": {
            "unknowns_before": [f"bad\x1b[{i}" for i in range(12)],
            "unknowns_before_truncated": True,
            "capture_change_before": {
                "head_changed": False,
                "added": ["race.py"],
                "modified": [],
                "removed": [],
                "total_added": 1,
                "total_changed": 1,
            },
        },
        "code_after": {"unknowns": ["from-state"]},
    })
    assert any("(+2+ more)" in line and "\x1b" not in line for line in unknown_hints)
    assert any("Worktree changed during capture (before): 1 added (+race.py)." in line for line in unknown_hints)
    assert any("Code state unknown (after): from-state." in line for line in unknown_hints)

    short_trunc = diag.format_check_failure_hints({
        "passed": False,
        "reasons": ["code state unknown"],
        "diagnostics": {"unknowns_before": ["only-one"], "unknowns_before_truncated": True},
    })
    assert any("only-one (+more)." in line for line in short_trunc)

    plain_overflow = diag.format_check_failure_hints({
        "passed": False,
        "reasons": ["code state unknown"],
        "diagnostics": {"unknowns_before": [f"u{i}" for i in range(12)]},
    })
    assert any("(+2 more)" in line and "+2+" not in line for line in plain_overflow)


def test_collect_manifest_sources_and_capture_dispatch(tmp_path, monkeypatch):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    (root / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    (root / "untracked.py").write_text("y = 2\n", encoding="utf-8")
    (root / "extra").mkdir()
    (root / "extra" / "a.txt").write_text("e\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("", encoding="utf-8")

    def fake_git(_root, *args):
        if "--stage" in args:
            return (
                b"100644 0000 0\ttracked.py\0"
                b"160000 0000 0\tsubmod\0"
                b"100644 0000 0\t.memory/cairnmind/manifest.json\0"
            )
        if "--others" in args:
            return b"untracked.py\0.memory/cairnmind/skip.json\0"
        return b"abc123\n"

    monkeypatch.setattr(ver, "_git", fake_git)
    modes, untracked, extra_matches, unknowns = ver._collect_manifest_sources(
        root, ["extra", "extra/*.txt", "missing/*", ".git/*"]
    )
    assert modes == {"tracked.py": "100644", "submod": "160000"}
    assert untracked == {"untracked.py"}
    assert extra_matches == {"extra/a.txt": ["extra", "extra/*.txt"]}
    assert any("submodule input" in u for u in unknowns)
    assert any("extra input has no matches: missing/*" in u for u in unknowns)

    # Default capture returns frozen 7-key shape and populates entries/sources.
    store = _MiniStore(root)
    monkeypatch.setattr(ver, "_root", lambda s, pid, wt=None: root)
    monkeypatch.setattr(ver, "require_git_tree", lambda r: False)
    monkeypatch.setattr(ver, "nested_reserved", lambda s, r: ())
    own_module(monkeypatch, ver, "subprocess", run=lambda *a, **k: SimpleNamespace(stdout=b"main\n"))
    monkeypatch.setattr(
        ver,
        "_git",
        lambda r, *args: b"100644 0000 0\ttracked.py\0" if "--stage" in args else (b"" if "--others" in args else b"abc\n"),
    )
    state = ver.capture_code_state(store, "p1")
    assert set(state) == {"status", "worktree", "head", "branch", "fingerprint", "manifest_hash", "unknowns"}
    assert state["status"] == "fresh"

    captured = ver._capture_for_check(store, "p1", root, [])
    assert captured.entries is not None and captured.sources is not None and captured.capture_change is None
    assert captured.sources[0] == {"tracked.py": "100644"}

    # Monkeypatched capture_code_state is respected and returns None manifest fields.
    sentinel = {**state, "fingerprint": "patched"}
    monkeypatch.setattr(ver, "capture_code_state", lambda s, pid, wt=None, extra=None: sentinel)
    patched = ver._capture_for_check(store, "p1", root, [])
    assert patched == ver._CapturedCodeState(sentinel, None, None, None)

    # Exception path inside _capture_code_state_with_manifest returns None entries/capture_change/sources.
    monkeypatch.setattr(ver, "require_git_tree", lambda r: (_ for _ in ()).throw(ValueError("not git")))
    failed = ver._capture_code_state_with_manifest(store, "p1", root, [])
    assert failed.state["status"] == "unknown" and failed.state["unknowns"] == ["not git"]
    assert failed.entries is None and failed.capture_change is None and failed.sources is None
