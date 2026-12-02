"""Release-gate Round 9 tests (#699-#702): path canonicalization, quote healing isolation, graph fingerprint, migration."""
from __future__ import annotations

import json
import subprocess
import sys
import unicodedata
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from typing import cast

import pytest

from cairnmind.agents import recorder_agent
from cairnmind.agents.agent_memory import AgentMemoryClient
from cairnmind.agents.agent_tools_query import _KnowledgeQueryMixin
from cairnmind.agents.repository_evaluation import tracked_files
from cairnmind.agents.retrieval import Retriever
from cairnmind.cli_cmds import io as cli_io
from cairnmind.config import Settings
from cairnmind.mcp.mcp_presets import _check_entry_conflicts
from cairnmind.mcp.mcp_server import _match_containing_root, _resolve_base_dir, _resolve_local_project
from cairnmind.mcp.service_routes import read_scope, selected_memory_scope
from cairnmind.mcp.service_workers import ServiceContext
from cairnmind.memory import integrations, pulse
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_paths import bound_metadata, memory_bindings, origin_relative_parts
from cairnmind.memory.project_removal import add_outcome
from cairnmind.memory.project_removal import apply as apply_remove
from cairnmind.memory.project_removal import plan as plan_remove
from cairnmind.memory.quote_healing import heal_project_quotes
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.path_spelling import canonical_disk_path, ignores_case, same_path
from cairnmind.scip import ingest, scip_ingest
from cairnmind.storage import arcade_measure, migration
from cairnmind.storage.arcade_measure import _ArcadeMeasureMixin
from cairnmind.storage.storage_query import db_find
from cairnmind.store import Store
from cairnmind.terminal.cockpit_handlers import _data_dir_in_roots
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter


def _sqlite_store(base_dir: Path) -> Store:
    data_dir = base_dir / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings, backend="sqlite")


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Cairnmind Dev")
    _git(repo, "config", "user.email", "dev@example.invalid")
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _variant_spelling(path: Path) -> str:
    """Return an alternate valid on-disk spelling of `path` (case or NFD or macOS /var alias)."""
    if sys.platform == "darwin":
        name = path.name
        if name.isascii() and any(ch.isalpha() for ch in name):
            flipped = "".join(ch.lower() if ch.isupper() else ch.upper() for ch in name)
            return str(path.with_name(flipped))
    text = str(path)
    if ignores_case(path.parent):
        flipped = "".join(ch.lower() if ch.isupper() else ch.upper() for ch in path.name)
        return str(path.with_name(flipped))
    return text


# --- Subsystem 1 (#699): worktree/root/source canonicalization --------------------------------


def test_service_routes_and_cli_io_scope_canonicalization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _sqlite_store(tmp_path)
    repo = tmp_path / "AlphaRepo"
    repo.mkdir()
    proj = store.add_project("alpha", repo)
    canon_root = str(canonical_disk_path(repo))
    assert proj["root"] == canon_root

    sess = SessionManager(store, store.settings).prepare(proj["id"], "codex", canon_root)
    sid = sess["session_id"]

    if ignores_case(tmp_path) or sys.platform == "darwin":
        alt = _variant_spelling(repo)
    else:
        nfd_dir = tmp_path / unicodedata.normalize("NFC", "CaféRepo")
        nfd_dir.mkdir()
        p2 = store.add_project("cafe", nfd_dir)
        s2 = SessionManager(store, store.settings).prepare(p2["id"], "codex", p2["root"])
        ctx2 = cast(ServiceContext, SimpleNamespace(store=store, settings=store.settings))
        assert read_scope(ctx2, p2["id"], p2["root"], s2["session_id"]) == p2["root"]
        alt = canon_root

    ctx = cast(ServiceContext, SimpleNamespace(store=store, settings=store.settings))
    assert read_scope(ctx, proj["id"], alt, sid) == canon_root
    assert read_scope(ctx, proj["id"], alt, None) == canon_root
    assert selected_memory_scope(proj["id"], alt, canon_root) == canon_root

    # actor_scope without active session and with active session
    assert cli_io.actor_scope(store, proj["id"], alt) == canon_root
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sid)
    assert cli_io.actor_scope(store, proj["id"], alt) == canon_root


def test_unicode_nfd_and_case_variants_across_session_hook_mcp_agent_and_scip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _sqlite_store(tmp_path)
    repo = tmp_path / "WorkRepo"
    (repo / "src").mkdir(parents=True)
    app_file = repo / "src" / "app.py"
    app_file.write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    proj = store.add_project("work", repo)
    canon_root = canonical_disk_path(repo)

    # Record created with non-canonical worktree variant should still appear in SessionManager packet
    src = store.snapshot(proj["id"], str(app_file), "VALUE = 1\n", "code", {"path": str(app_file), "root": str(canon_root)})
    variant = _variant_spelling(repo)
    rec = store.remember(
        proj["id"],
        {"kind": "decision", "key": "d1", "content": "Keep canonical scope.", "worktree": variant},
        [src["id"]],
    )
    sess = SessionManager(store, store.settings).prepare(proj["id"], "codex", str(canon_root))
    resumed = SessionManager(store, store.settings).resume_context(sess["session_id"])
    assert any(r["id"] == rec["id"] for r in resumed["packet"]["records"])

    # _packet_file & AgentMemoryClient & integrations._hook_startup_context
    packet = dict(resumed["packet"])
    packet["worktree"] = variant
    pkt_path = integrations._packet_file(store.settings, {"session_id": sess["session_id"], "packet": packet}, proj, "codex", canon_root)
    assert pkt_path.is_file()

    # Hook startup context with variant cwd matches packet worktree
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", sess["session_id"])
    monkeypatch.setenv("CAIRNMIND_PACKET_ID", packet["id"])
    monkeypatch.setenv("CAIRNMIND_PROJECT", proj["id"])
    monkeypatch.setenv("CAIRNMIND_CLIENT", "codex")

    class _HookResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"status": "ready", "session_id": sess["session_id"], "packet": packet}

    class _HookClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def __enter__(self) -> _HookClient:
            return self

        def __exit__(self, *_a) -> bool:
            return False

        def post(self, url, **kwargs) -> _HookResp:
            return _HookResp()

    monkeypatch.setattr(integrations.httpx, "Client", _HookClient)
    hook_out = integrations._hook_startup_context(store.settings, {"cwd": variant, "source": "startup"})
    ctx_text = hook_out["hookSpecificOutput"]["additionalContext"]
    assert packet["id"] in ctx_text

    # AgentMemoryClient accepts equivalent worktree spelling returned by /sessions/{id} and /sessions/context
    async def _exercise_agent_client() -> None:
        mem = AgentMemoryClient(store.settings, proj["id"], variant, sess["session_id"])
        assert mem.worktree == str(canon_root)

        async def _fake_req(method, path, *, body=None, params=None):
            if path.startswith("/sessions/") and method == "GET":
                return {"session_id": sess["session_id"], "project_id": proj["id"], "client": "api", "worktree": str(canon_root)}
            if path == "/sessions/context":
                return {"session_id": sess["session_id"], "packet": {**packet, "worktree": str(canon_root)}}
            return {}
        monkeypatch.setattr(mem, "_request", _fake_req)
        st = await mem.status()
        assert st["worktree"] == str(canon_root)
        ctx_res = await mem.execute("resume_context", {})
        assert ctx_res["packet"]["id"] == packet["id"]

    import asyncio
    asyncio.run(_exercise_agent_client())

    # MCP server matching & SCIP registered root & Retriever.workflow
    assert _match_containing_root(canon_root / "src", [str(canon_root)]) == str(canon_root)
    assert _resolve_local_project(variant) == str(canon_root)
    assert _resolve_base_dir(variant) == canon_root
    assert scip_ingest._validate_registered_root(store, proj["id"], Path(variant)) == canon_root

    retriever = Retriever(store, store.settings)
    wf = retriever.workflow(proj["id"], worktree=variant)
    assert wf["worktree"] == str(canon_root)

    # _KnowledgeQueryMixin._check_status attaches canonical check_run worktree
    task = store.remember(proj["id"], {"kind": "task", "key": "t1", "content": "Check tests"}, [src["id"]])
    mixin = _KnowledgeQueryMixin()
    mixin.store = store
    mixin.settings = store.settings
    res_check = mixin._check_status(proj["id"], task["id"], {}, worktree=variant)
    assert res_check["worktree"] == str(canon_root)


def test_ingest_current_source_and_project_removal_and_live_adapter(tmp_path: Path) -> None:
    store = _sqlite_store(tmp_path)
    repo = tmp_path / "MainProj"
    sub = repo / "pkg"
    sub.mkdir(parents=True)
    code_file = sub / "mod.py"
    code_file.write_text("X = 1\n", encoding="utf-8", newline="\n")
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET\n", encoding="utf-8", newline="\n")

    proj = store.add_project("mainproj", repo)
    canon_root = canonical_disk_path(repo)

    # Variant path (same disk identity via case on caseless FS) refreshes cleanly in current_source
    variant_file = Path(_variant_spelling(repo)) / "pkg" / "mod.py"
    src_var = store.snapshot(
        proj["id"],
        str(variant_file),
        "X = 1\n",
        "code",
        {"path": str(variant_file), "root": str(canon_root)},
    )
    if ignores_case(tmp_path):
        refreshed = ingest.current_source(store, src_var["id"])
        assert refreshed["is_current"] is True

    # Symlink pointing outside registered root must STILL fail closed
    link_path = sub / "escape.py"
    link_path.symlink_to(outside)
    src_link = store.snapshot(
        proj["id"],
        str(link_path),
        "SECRET\n",
        "code",
        {"path": str(link_path), "root": str(canon_root)},
    )
    with pytest.raises(ValueError, match="outside registered roots"):
        ingest.current_source(store, src_link["id"])

    # Planted external symlink prefix pointing back into registered root must STILL fail closed at any depth
    same_depth_link = tmp_path / "link_same"
    same_depth_link.symlink_to(repo)
    deep_parent = tmp_path / "a" / "b"
    deep_parent.mkdir(parents=True)
    deep_link = deep_parent / "link_to_proj"
    deep_link.symlink_to(repo)
    for planted_root in (same_depth_link, deep_link):
        planted_file = planted_root / "pkg" / "mod.py"
        src_planted = store.snapshot(
            proj["id"],
            str(planted_file),
            "X = 1\n",
            "code",
            {"path": str(planted_file), "root": str(canon_root)},
        )
        with pytest.raises(ValueError, match="outside registered roots"):
            ingest.current_source(store, src_planted["id"])

    # LiveUiAdapter derives relative source_path safely across case spellings
    adapter = LiveUiAdapter(store, store.settings, UiEventBus())
    rec = store.remember(proj["id"], {"kind": "fact", "key": "f1", "content": "X is 1", "metadata": {"evidence": "X = 1"}}, [src_var["id"]])
    assert rec["id"]
    if ignores_case(tmp_path):
        snap_view = adapter.snapshot("mainproj")
        claim = next(c for c in snap_view["claims"] if c["id"] == rec["id"])
        assert claim["source_path"] == "pkg/mod.py"

        # Editing the file cited via a non-canonical case variant refreshes to the canonical indexed source
        code_file.write_text("X = 2\n", encoding="utf-8", newline="\n")
        refreshed_edit = ingest.current_source(store, src_var["id"])
        assert refreshed_edit["is_current"] is True
        assert refreshed_edit["uri"] == str(canon_root / "pkg" / "mod.py")
        assert refreshed_edit["content"] == "X = 2\n"
        assert store.get_source(src_var["id"])["is_current"] is False

    # Editing or deleting a file cited via an unnormalized URI refreshes/deactivates on every platform (incl. Linux)
    unnorm_uri = f"{canon_root}/pkg//mod.py"
    src_unnorm = store.snapshot(
        proj["id"],
        unnorm_uri,
        "X = 2\n",
        "code",
        {"path": unnorm_uri, "root": str(canon_root)},
    )
    code_file.write_text("X = 3\n", encoding="utf-8", newline="\n")
    refreshed_unnorm = ingest.current_source(store, src_unnorm["id"])
    assert refreshed_unnorm["is_current"] is True
    assert refreshed_unnorm["content"] == "X = 3\n"
    code_file.unlink()
    deleted_unnorm = ingest.current_source(store, refreshed_unnorm["id"])
    assert deleted_unnorm["is_current"] is False
    assert deleted_unnorm["deleted"] is True
    assert store.get_source(refreshed_unnorm["id"])["is_current"] is False

    # Project removal & memory_bindings canonicalization
    extra_wt = tmp_path / "ExtraWt"
    extra_wt.mkdir()
    store.add_project_root(proj["id"], extra_wt)
    rem_plan = plan_remove(store.settings, store, proj, Path(_variant_spelling(extra_wt)))
    assert same_path(rem_plan["root"], extra_wt)
    applied = apply_remove(store, rem_plan)
    assert applied["applied"] is True

    # Full removal then add_outcome matches removed_root across case variants
    full_plan = plan_remove(store.settings, store, store.resolve_project(proj["id"]))
    assert len(full_plan["extra_roots"]) == 0
    full_applied = apply_remove(store, full_plan)
    assert full_applied["removed_at"]
    removed_rows = db_find(store, "projects", {"id": proj["id"]})
    other_proj = {"id": "other-id", "name": "different-name", "root": _variant_spelling(repo)}
    _, kept, _ = add_outcome(removed_rows, set(), other_proj)
    assert len(kept) == 1

    # memory_bindings matches local_root canonically and preserves both POSIX and Windows origin_root bindings
    code_file.write_text("X = 3\n", encoding="utf-8", newline="\n")
    canon_proj = canonical_disk_path(repo)
    store2 = _sqlite_store(tmp_path / "s2")
    p2 = store2.add_project("bindp", repo)
    from cairnmind.storage.storage_query import db_insert_document
    with store2.transaction() as tx:
        db_insert_document(tx, "memory_bindings", {
            "id": "b1",
            "project_id": p2["id"],
            "origin_root": "/foreign/repo",
            "local_root": _variant_spelling(repo),
        })
        db_insert_document(tx, "memory_bindings", {
            "id": "b2",
            "project_id": p2["id"],
            "origin_root": "D:\\ForeignWin\\Repo",
            "local_root": _variant_spelling(repo),
        })
    bindings = memory_bindings(store2, p2["id"])
    assert bindings == [
        (PurePosixPath("/foreign/repo"), canon_proj),
        (PureWindowsPath("D:\\ForeignWin\\Repo"), canon_proj),
    ]
    mapped_posix = bound_metadata(store2, p2["id"], {"path": "/foreign/repo/pkg/mod.py", "root": "/foreign/repo"}, bindings=bindings)
    mapped_win = bound_metadata(store2, p2["id"], {"path": "d:\\foreignwin\\repo\\pkg\\mod.py", "root": "d:/foreignwin/repo"}, bindings=bindings)
    assert mapped_posix == {"path": str(canon_proj / "pkg" / "mod.py"), "root": str(canon_proj)}
    assert mapped_win == {"path": str(canon_proj / "pkg" / "mod.py"), "root": str(canon_proj)}
    assert origin_relative_parts("\\\\srv\\share\\repo\\pkg\\mod.py", "//SRV/Share/Repo") == ("pkg", "mod.py")
    assert origin_relative_parts(Path("rel/a.py"), Path("rel")) is None

    # Imported cross-OS source resolves cleanly in current_source (no TypeError on mixed PurePath flavours)
    ingest.index_project(store2, p2["id"])
    imp_bound = store2.snapshot(
        p2["id"],
        "D:\\ForeignWin\\Repo\\pkg\\mod.py",
        "X = 1\n",
        "code",
        {"path": "D:\\ForeignWin\\Repo\\pkg\\mod.py", "root": "D:\\ForeignWin\\Repo"},
    )
    imp_unmapped = store2.snapshot(
        p2["id"],
        "/unmapped/other/mod.py",
        "X = 1\n",
        "code",
        {"path": "/unmapped/other/mod.py", "root": "/unmapped/other"},
    )
    with store2.transaction() as tx:
        db_insert_document(tx, "memory_imports", {
            "id": "imp1",
            "project_id": p2["id"],
            "source_ids": [imp_bound["id"], imp_unmapped["id"]],
        })
    resolved_imp = ingest.current_source(store2, imp_bound["id"])
    assert resolved_imp["is_current"] is True
    assert resolved_imp["content"] == "X = 3\n"
    unmapped_res = ingest.current_source(store2, imp_unmapped["id"])
    assert unmapped_res["is_current"] is False

    # Portable snapshot import preserves canonical registered root spelling on alternate-case input
    snap_repo = tmp_path / "SnapRepo"
    snap_repo.mkdir()
    store_src = _sqlite_store(tmp_path / "snap-src")
    sp = store_src.add_project("snap-proj", snap_repo)
    snap = MemoryManager(store_src).snapshot(sp["id"])
    store_dst = _sqlite_store(tmp_path / "snap-dst")
    imported = MemoryManager(store_dst).import_snapshot(snap["manifest_path"], _variant_spelling(snap_repo))
    assert imported["project"]["root"] == str(canonical_disk_path(snap_repo))


def test_refutation_hardening_pulse_presets_eval_cockpit_and_recorder(tmp_path: Path) -> None:
    """Verify pulse, repository_evaluation, mcp_presets, cockpit_handlers, and recorder_agent canonical checks."""
    git_top = tmp_path / (unicodedata.normalize("NFD", "CaféRepo") if sys.platform == "darwin" else "GitRoot")
    sub = git_top / "sub"
    _init_git_repo(git_top, {"outside.py": "O = 1\n", "sub/inside.py": "I = 1\n"})
    root_nfc = canonical_disk_path(sub)
    toplevel = pulse._git_toplevel(root_nfc)
    assert toplevel is not None and same_path(toplevel, git_top)

    raw_porcelain = b"1 .M N... 100644 100644 100644 0 0 sub/inside.py\x001 .M N... 100644 100644 100644 0 0 outside.py\x00"
    _h, _b, dirty, _u, all_dirty = pulse._parse_porcelain_v2_with_branch(raw_porcelain, root_nfc, toplevel, ())
    assert dirty == ["inside.py"] and all_dirty == ["inside.py"]

    variant_top = Path(_variant_spelling(git_top))
    if sys.platform == "darwin" or ignores_case(tmp_path):
        files = tracked_files(variant_top, [])
        assert files == ["outside.py", "sub/inside.py"]

    # mcp_presets user-scope conflict check treats equivalent root spellings as the same project
    existing_entry = {"command": "cairnmind", "args": ["mcp", "--client", "external", "--project", _variant_spelling(git_top)]}
    _check_entry_conflicts(
        existing_entry,
        server_name="cairnmind",
        scope="user",
        project_root=canonical_disk_path(git_top),
        path=tmp_path / ".claude.json",
        force=False,
    )

    # cockpit_handlers detects non-existent data_dir inside a case-variant project root
    nonexistent_data = git_top / "uncreated-data" / "inner"
    assert _data_dir_in_roots(nonexistent_data, [_variant_spelling(git_top)]) is True
    assert _data_dir_in_roots(tmp_path / "elsewhere", [str(canonical_disk_path(git_top))]) is False

    # recorder_agent._inspect accepts real .claude/agents and refuses symlinked .claude or .claude/agents
    real_proj = tmp_path / "RecProj"
    (real_proj / ".claude" / "agents").mkdir(parents=True)
    rec_md = real_proj / recorder_agent.RECORDER_PATH
    rec_md.write_text(f"---\n---\n{integrations.BEGIN}\nhi\n{integrations.END}\n", encoding="utf-8")
    _, inside_ok, ours_ok = recorder_agent._inspect(Path(_variant_spelling(real_proj)))
    assert inside_ok is True and ours_ok is True

    outside_agents = tmp_path / "shared-agents"
    outside_agents.mkdir()
    sym_proj = tmp_path / "SymProj"
    (sym_proj / ".claude").mkdir(parents=True)
    (sym_proj / ".claude" / "agents").symlink_to(outside_agents)
    _, inside_sym, _ = recorder_agent._inspect(sym_proj)
    assert inside_sym is False


# --- Subsystem 2 (#700): multi-worktree & nested-root isolation in quote_healing ----------------


def test_quote_healing_isolates_sibling_worktrees_and_nested_roots(tmp_path: Path) -> None:
    store = _sqlite_store(tmp_path)
    wt_a = tmp_path / "wt-a"
    quote_a = "def only_in_a() -> int:\n    return 42"
    _init_git_repo(wt_a, {"shared.py": "SHARED = 1\n", "feature_a.py": f"HEADER = 0\n\n{quote_a}\n"})

    wt_b = tmp_path / "wt-b"
    _git(wt_a, "worktree", "add", "-b", "branch-b", str(wt_b))
    _git(wt_b, "rm", "-q", "feature_a.py")
    _commit_files(wt_b, {"shared.py": "SHARED = 2\n"}, "remove feature_a on branch-b")

    proj = store.add_project("multi-wt", wt_a)
    store.add_project_root(proj["id"], wt_b)
    ingest.index_project(store, proj["id"])

    src_a = db_find(store, "sources", {"project_id": proj["id"], "uri": str(canonical_disk_path(wt_a / "feature_a.py")), "is_current": True})[0]
    rec_scoped = store.remember(
        proj["id"],
        {"kind": "decision", "key": "rec-a-scoped", "content": "Keep 42.", "worktree": str(canonical_disk_path(wt_a)), "metadata": {"evidence": quote_a}},
        [src_a["id"]],
    )
    rec_unscoped = store.remember(
        proj["id"],
        {"kind": "decision", "key": "rec-a-legacy", "content": "Also keep 42.", "metadata": {"evidence": quote_a}},
        [src_a["id"]],
    )

    # Healing wt_b must NOT corrupt or mark stale_ref (file_deleted) either record owned by wt_a!
    heal_b = heal_project_quotes(store, proj["id"], worktree=wt_b)
    assert heal_b["healed"] == []
    assert heal_b["stale_ref"] == []
    assert heal_b["unchanged_count"] == 0
    recs_after_b = {r["id"]: r for r in store.list_records(proj["id"])}
    assert recs_after_b[rec_scoped["id"]]["version"] == 1
    assert recs_after_b[rec_unscoped["id"]]["version"] == 1

    # Refactor wt_a/feature_a.py so lines shift, then heal wt_a -> both wt_a records heal cleanly!
    _commit_files(wt_a, {"feature_a.py": f"# shifted down\nHEADER = 0\n\n\n{quote_a}\n"}, "shift feature_a")
    heal_a = heal_project_quotes(store, proj["id"], worktree=wt_a)
    assert len(heal_a["healed"]) == 2
    assert {e["new_lines"][0] for e in heal_a["healed"]} == {5}

    # Nested registered root isolation: outer repo + nested subproject /repo/sub
    outer = tmp_path / "outer-mono"
    quote_inner = "def inner_fn() -> str:\n    return 'nested'"
    _init_git_repo(outer, {"top.py": "TOP = 1\n", "sub/inner.py": f"{quote_inner}\n"})
    inner = outer / "sub"
    _init_git_repo(inner, {"inner.py": f"{quote_inner}\n"})

    p_nest = store.add_project("mono", outer)
    store.add_project_root(p_nest["id"], inner)
    ingest.index_project(store, p_nest["id"])

    src_inner = db_find(store, "sources", {"project_id": p_nest["id"], "uri": str(canonical_disk_path(inner / "inner.py")), "is_current": True})[0]
    rec_inner = store.remember(
        p_nest["id"],
        {"kind": "decision", "key": "rec-inner", "content": "Inner returns nested.", "metadata": {"evidence": quote_inner}},
        [src_inner["id"]],
    )

    # Healing outer repo must ignore records belonging to deeper registered root /outer/sub!
    heal_outer = heal_project_quotes(store, p_nest["id"], worktree=outer)
    assert heal_outer["stale_ref"] == []
    assert heal_outer["healed"] == []
    assert next(r for r in store.list_records(p_nest["id"]) if r["id"] == rec_inner["id"])["version"] == 1

    # Healing nested /outer/sub heals rec_inner cleanly when sub/inner.py lines shift!
    _commit_files(inner, {"inner.py": f"# header comment\n\n{quote_inner}\n"}, "shift inner")
    heal_sub = heal_project_quotes(store, p_nest["id"], worktree=inner)
    assert len(heal_sub["healed"]) == 1
    assert heal_sub["healed"][0]["record_id"] == rec_inner["id"]
    assert heal_sub["healed"][0]["new_lines"] == [3, 4]


# --- Subsystem 3 (#701): code-graph fingerprint covers non-default owning roots -----------------


def test_code_graph_fingerprint_invalidates_when_nested_root_added_or_removed(tmp_path: Path) -> None:
    store = _sqlite_store(tmp_path)
    repo = tmp_path / "graph-mono"
    (repo / "sub" / "pkg").mkdir(parents=True)
    outer_helper = repo / "helper.py"
    inner_helper = repo / "sub" / "helper.py"
    app_py = repo / "sub" / "pkg" / "app.py"
    outer_helper.write_text("def greet():\n    return 'outer'\n", encoding="utf-8")
    inner_helper.write_text("def greet():\n    return 'inner'\n", encoding="utf-8")
    app_py.write_text("from helper import greet\n\nVALUE = greet()\n", encoding="utf-8")

    proj = store.add_project("graphmono", repo)
    first = ingest.index_project(store, proj["id"])
    assert first["graph_unchanged"] is False

    outer_src_id = db_find(store, "sources", {"project_id": proj["id"], "uri": str(canonical_disk_path(outer_helper)), "is_current": True})[0]["id"]
    inner_src_id = db_find(store, "sources", {"project_id": proj["id"], "uri": str(canonical_disk_path(inner_helper)), "is_current": True})[0]["id"]
    app_src_id = db_find(store, "sources", {"project_id": proj["id"], "uri": str(canonical_disk_path(app_py)), "is_current": True})[0]["id"]

    edges_before = [e for e in db_find(store, "edges", {"project_id": proj["id"], "kind": "imports", "is_current": True})
                    if e["source_id"] == app_src_id]
    assert len(edges_before) == 1
    before_target = db_find(store, "nodes", {"id": edges_before[0]["to_id"]})[0]
    assert before_target["source_id"] == outer_src_id

    # Register nested root without modifying any file on disk -> warm & cold re-index must rebuild edges!
    store.add_project_root(proj["id"], repo / "sub")
    second = ingest.index_project(store, proj["id"])
    assert second["graph_unchanged"] is False

    edges_nested = [e for e in db_find(store, "edges", {"project_id": proj["id"], "kind": "imports", "is_current": True})
                    if e["source_id"] == app_src_id]
    assert len(edges_nested) == 1
    nested_target = db_find(store, "nodes", {"id": edges_nested[0]["to_id"]})[0]
    assert nested_target["source_id"] == inner_src_id

    # Cold process (forget remembered in-process state) stays unchanged now that nested root is stored in fingerprint
    ingest.forget_index_signature(store, proj["id"])
    cold = ingest.index_project(store, proj["id"])
    assert cold["graph_unchanged"] is True

    # Removing the nested root without file edits invalidates the fingerprint back to outer helper!
    rem = plan_remove(store.settings, store, store.resolve_project(proj["id"]), repo / "sub")
    apply_remove(store, rem)
    third = ingest.index_project(store, proj["id"])
    assert third["graph_unchanged"] is False

    edges_restored = [e for e in db_find(store, "edges", {"project_id": proj["id"], "kind": "imports", "is_current": True})
                      if e["source_id"] == app_src_id]
    assert len(edges_restored) == 1
    restored_target = db_find(store, "nodes", {"id": edges_restored[0]["to_id"]})[0]
    assert restored_target["source_id"] == outer_src_id


# --- Subsystem 4 (#702): ArcadeDB graph migration awaits vertices & verifies edge counts --------


def test_arcade_import_migration_batch_retries_edges_after_await_vertices(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"script": 0, "await": []}

    class _Tx:
        def query(self, sql, params=None):
            return []

        def command(self, sql, params=None):
            return []

        def script(self, sql, params=None):
            calls["script"] += 1
            if calls["script"] == 1:
                return [{"n": 0}]  # First attempt misses endpoint due to async vertex index visibility
            return [{"n": len(params["ids"])}]

    class _Client:
        @contextmanager
        def transaction(self, *, commit: bool = True, commit_timeout: float = 30.0):
            assert commit_timeout == arcade_measure.RESTORE_COMMIT_TIMEOUT
            yield _Tx()

    class _FakeMixin(_ArcadeMeasureMixin):
        def __init__(self):
            self._fake_store = SimpleNamespace()
            self._fake_client = _Client()

        @property
        def _store(self):
            return self._fake_store

        @property
        def _client(self):
            return self._fake_client

    monkeypatch.setattr(arcade_measure, "await_vertices", lambda store, ids, timeout: calls["await"].append((sorted(ids), timeout)))
    mixin = _FakeMixin()
    rows = [{"id": "e1", "from_id": "n1", "to_id": "n2", "kind": "calls", "project_id": "p1"}]
    mixin.import_migration_batch("edges", rows)
    assert calls["script"] == 2
    assert calls["await"] == [(["n1", "n2"], arcade_measure.RESTORE_COMMIT_TIMEOUT)]


def test_migration_awaits_vertices_before_edges_and_clears_failed_collections_on_parity_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify sqlite -> server awaits vertices before edges (including --resume) and parity failure clears completed_collections."""
    store = _sqlite_store(tmp_path / "src")
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "b.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (repo / "a.py").write_text("from b import f\nf()\n", encoding="utf-8")
    proj = store.add_project("migproj", repo)
    ingest.index_project(store, proj["id"])
    expected_nodes = sorted(r["id"] for r in store.find("nodes", columns=["id"]))
    assert expected_nodes and store.count("edges") > 0
    store.close()

    data_dir = tmp_path / "src" / "data"
    settings = Settings.load(data_dir, create=False)

    awaited: list[list[str]] = []
    fake_arcade_rows: dict[str, list[dict]] = {c: [] for c in migration.MIGRATION_COLLECTIONS}
    fake_meta_rows: list[dict] = []

    class _FakeArcadeBackend:
        backend_kind = "arcade"

        def collection_counts(self, client):
            return {c: len(fake_arcade_rows[c]) for c in migration.MIGRATION_COLLECTIONS}

        def wipe_all_collections(self, cols):
            for c in cols:
                fake_arcade_rows[c].clear()

        def import_migration_batch(self, col, rows):
            existing_ids = {r.get("id") for r in fake_arcade_rows[col] if r.get("id") is not None}
            fake_arcade_rows[col].extend(r for r in rows if r.get("id") not in existing_ids)

        def find(self, col, where=None, *, columns=None, order_by=None, limit=None, distinct=False, reader=None):
            if col == "devbrain_meta":
                return list(fake_meta_rows)
            return list(fake_arcade_rows.get(col, []))

        def iter_collection(self, client, col, batch_size=1000):
            if fake_arcade_rows[col]:
                yield list(fake_arcade_rows[col])

        def upsert_meta_row(self, row):
            fake_meta_rows[:] = [r for r in fake_meta_rows if r.get("name") != row.get("name")]
            fake_meta_rows.append(row)

    class _FakeArcadeStore:
        def __init__(self):
            self.backend = _FakeArcadeBackend()
            self.client = self
            self.not_writer = False
            self._writer_lost = False
            self._local = SimpleNamespace(lock_held=False)

        def query(self, sql, params=None):
            return list(fake_meta_rows)

        def close(self):
            pass

    real_parity = migration.compute_store_parity
    parity_calls = {"n": 0}

    def _failing_once_parity(s, *, batch_size=1000, transform=None):
        counts, digests, sha = real_parity(s, batch_size=batch_size, transform=transform)
        if transform is None:
            parity_calls["n"] += 1
            if parity_calls["n"] == 1:
                counts = {**counts, "edges": 0}
                digests = {**digests, "edges": "0" * 64}
                sha = "bad"
        return counts, digests, sha

    real_open_backend = migration._open_store_for_backend
    monkeypatch.setattr(migration, "await_vertices", lambda s, ids, timeout: awaited.append(sorted(ids)))
    monkeypatch.setattr(
        migration,
        "_open_store_for_backend",
        lambda st, *, backend, database=None, db_path=None: (
            (_FakeArcadeStore(), st)
            if backend == "arcade"
            else real_open_backend(st, backend=backend, database=database, db_path=db_path)
        ),
    )
    monkeypatch.setattr(migration, "_check_arcade_server", lambda st: {"_database_exists": True})
    monkeypatch.setattr(migration, "_notify_service_reload", lambda st: {"reloaded": False})

    # 1. Interrupt right after nodes complete -> --resume must load node IDs and await_vertices before edges!
    with pytest.raises(RuntimeError, match="stop_after_nodes"):
        migration.migrate(
            settings,
            to="server",
            target_namespace="cairnmind_test_r9",
            on_batch_written=lambda col, _n: (_ for _ in ()).throw(RuntimeError("stop_after_nodes"))
            if col == "nodes"
            else None,
        )
    assert awaited == []

    # 2. Resume hits parity mismatch on edges -> awaits vertices first, then removes edges from completed_collections!
    monkeypatch.setattr(migration, "compute_store_parity", _failing_once_parity)
    with pytest.raises(migration.MigrationParityError):
        migration.migrate(settings, to="server", target_namespace="cairnmind_test_r9", resume=True)

    assert awaited == [expected_nodes]
    state = json.loads((data_dir / "runtime" / "migration-state.json").read_text(encoding="utf-8"))
    assert state["status"] == "parity_failed"
    assert "edges" not in state["completed_collections"]
    assert "nodes" in state["completed_collections"]

    # 3. Second resume re-transfers edges cleanly, awaits vertices again, and completes parity + cutover!
    monkeypatch.setattr(migration, "compute_store_parity", real_parity)
    rep = migration.migrate(settings, to="server", target_namespace="cairnmind_test_r9", resume=True)
    assert rep["migrated"] is True
    assert rep["parity_verified"] is True
    assert awaited == [expected_nodes, expected_nodes]
