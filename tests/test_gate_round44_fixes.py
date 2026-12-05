"""Release-gate Round 44 regression tests (#829)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from cairnmind.config import Settings
from cairnmind.memory import impact, memory_published_git, pulse, quote_healing_git, scan, scope, verification
from cairnmind.memory.memory_paths import (
    PUBLISHED_RELATIVE,
    git_pathspec,
    is_memory_path,
    is_reserved_below,
    nested_reserved,
    strip_relative_prefix,
)
from cairnmind.pal.path_spelling import ignores_case
from cairnmind.scip.ignore_rules import is_unicode_insensitive
from cairnmind.scip.ingest import index_project
from cairnmind.store import Store


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def test_cross_worktree_case_and_nfc_nested_reserved_exclusions(tmp_path: Path) -> None:
    """#829: case/NFC normalization in nested_reserved, git_pathspec, and all reserved-path callers."""
    # 1. Pure path/pathspec unit checks (platform-independent flags + NFC).
    nested_dir = (Path("Services/Alpha") / PUBLISHED_RELATIVE,)
    assert is_reserved_below("Services/Alpha/.memory/cairnmind-published/r.json", nested_dir, case_insensitive=False)
    assert not is_reserved_below("services/alpha/.memory/cairnmind-published/r.json", nested_dir, case_insensitive=False)
    assert is_reserved_below("services/alpha/.memory/cairnmind-published/r.json", nested_dir, case_insensitive=True)

    nfc_nested = (Path("caf\u00e9/subproj") / PUBLISHED_RELATIVE,)
    nfd_rel = "cafe\u0301/subproj/.memory/cairnmind-published/r.json"
    assert is_reserved_below(nfd_rel, nfc_nested, case_insensitive=False, normalize_nfc=True)
    assert pulse._is_nested_reserved(nfd_rel, nfc_nested, case_insensitive=True)

    assert strip_relative_prefix("Services/Alpha/a.py", "services/", case_insensitive=True, normalize_nfc=True) == "Alpha/a.py"
    assert strip_relative_prefix("services/Alpha/a.py", "Services/", case_insensitive=False, normalize_nfc=True) is None
    assert strip_relative_prefix("cafe\u0301/subproj/a.py", "caf\u00e9/", case_insensitive=False, normalize_nfc=True) == "subproj/a.py"

    assert git_pathspec(nested_dir, case_insensitive=False)[-1] == ":(exclude,literal)Services/Alpha/.memory/cairnmind-published"
    ic_spec = git_pathspec(nested_dir, case_insensitive=True)
    assert ":(exclude,icase).memory/cairnmind-published" in ic_spec
    assert ":(exclude,literal,icase)Services/Alpha/.memory/cairnmind-published" in ic_spec

    # 2. Real multi-worktree Git repository verification.
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    base_sha = _init_git_repo(
        wt1,
        {
            "app.py": "A = 1\n",
            "Services/Alpha/alpha.py": "ALPHA = 1\n",
            "Services/Alpha/.memory/cairnmind-published/pub.json": '{"id": "1"}\n',
            "cafe\u0301/subproj/sub.py": "SUB = 1\n",
            "cafe\u0301/subproj/.memory/cairnmind-published/rec.json": '{"id": "2"}\n',
            "wt1_only/keep.py": "KEEP = 1\n",
        },
    )
    _git(wt1, "worktree", "add", "-q", "-b", "wt2", str(wt2))

    # Modify tracked code & nested published memory to create diffs and untracked reserved files.
    (wt1 / "app.py").write_text("A = 2\n", encoding="utf-8")
    (wt1 / "Services/Alpha/.memory/cairnmind-published/pub.json").write_text('{"id": "1b"}\n', encoding="utf-8")
    (wt1 / "cafe\u0301/subproj/.memory/cairnmind-published/rec.json").write_text('{"id": "2b"}\n', encoding="utf-8")
    _git(wt1, "add", ".")
    _git(wt1, "commit", "-qm", "update code and nested published memory")
    head_sha = _git(wt1, "rev-parse", "HEAD")

    # Add an untracked reserved file so porcelain_dirty is exercised too.
    (wt1 / "Services/Alpha/.memory/cairnmind-published/untracked.json").write_text('{"id": "3"}\n', encoding="utf-8")
    # Leave only nested published memory dirty after staging/resetting app.py? app.py is already committed cleanly above.

    icase = ignores_case(wt1)
    # On case-sensitive Linux, create exact case-matching path under wt2 if Services wasn't case-folded.
    child_alpha = (wt2 / "services" / "Alpha") if icase else (wt2 / "Services" / "Alpha")
    child_cafe = wt2 / "caf\u00e9" / "subproj"
    if not is_unicode_insensitive(wt1):
        child_cafe = wt2 / "cafe\u0301" / "subproj"

    store = _sqlite_store(tmp_path)
    try:
        parent = store.add_project("parent", wt1)
        store.add_project("child-alpha", child_alpha)
        store.add_project("child-cafe", child_cafe)

        # Subdirectory parent lookup across worktrees when base uses Services and child uses services/Alpha.
        sub_parent = (wt1 / "Services").resolve()
        sub_nested = nested_reserved(store, sub_parent)
        assert Path("Alpha") / PUBLISHED_RELATIVE in sub_nested

        # Indexing excludes child published memory under both NFD and cross-worktree casing.
        index_project(store, parent["id"])
        src_uris = {s["uri"] for s in store.find("sources", {"project_id": parent["id"], "is_current": True})}
        assert not any(".memory/cairnmind-published" in uri for uri in src_uris)

        # Verification manifest, porcelain_dirty, scope, impact, scan, and quote_healing_git all exclude them.
        nested = nested_reserved(store, wt1)
        code_state_before = verification.capture_code_state(store, parent["id"], wt1)
        assert code_state_before["status"] == "fresh"
        (wt1 / "Services/Alpha/.memory/cairnmind-published/untracked.json").write_text('{"id": "3b"}\n', encoding="utf-8")
        code_state_after = verification.capture_code_state(store, parent["id"], wt1)
        assert code_state_after["fingerprint"] == code_state_before["fingerprint"]
        assert code_state_after["manifest_hash"] == code_state_before["manifest_hash"]
        assert not verification._porcelain_dirty(wt1, git_pathspec(nested, root=wt1), nested=nested)

        sc = scope.path_states(store, parent["id"], wt1)
        assert not any(".memory/cairnmind-published" in p for p in sc["paths"])

        ch = impact._changes(wt1, base_sha, nested)
        assert "app.py" in ch and not any(".memory/cairnmind-published" in p for p in ch)

        dc = scan._diff_commits(wt1, base_sha, head_sha, nested)
        assert "app.py" in dc and not any(".memory/cairnmind-published" in p for p in dc)

        qh = quote_healing_git.scan_git_changes(wt1, base_sha, head_sha, nested)
        assert "app.py" in qh and not any(".memory/cairnmind-published" in p for p in qh)

        pf = memory_published_git.project_files(wt1, head_sha, nested)
        assert "app.py" in pf and not any(".memory/cairnmind-published" in p for p in pf)

        if icase:
            assert is_memory_path(str(wt1 / "Services" / "Alpha" / ".MEMORY" / "Cairnmind-Published" / "x.json"), str(wt1 / "services" / "alpha"))
    finally:
        store.close()
