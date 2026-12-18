"""Fast-tier unit tests for cairnmind.memory.verification_scope (zero ArcadeDB)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import own_module

from cairnmind.memory import verification_scope as vs
from cairnmind.pal.path_spelling import canonical_disk_path

_RESOLVE_TABLES = frozenset({"projects", "project_roots", "sessions"})


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


class _MiniStore:
    def __init__(self, project_id: str, name: str, root: Path, extra_roots: list[tuple[str, Path]] | None = None):
        self.project_id = project_id
        self.name = name
        self.root = canonical_disk_path(root)
        self.roots = [{"project_id": project_id, "path": str(self.root)}]
        for pid, path in extra_roots or []:
            self.roots.append({"project_id": pid, "path": str(canonical_disk_path(path))})

    def resolve_project(self, project_ref: str) -> dict[str, str]:
        if project_ref in (self.project_id, self.name):
            return {"id": self.project_id, "name": self.name, "root": str(self.root)}
        raise ValueError(f"Unknown project: {project_ref}")

    def find(self, collection: str, where=(), **kwargs):
        assert collection in _RESOLVE_TABLES, f"Unexpected table read outside _RESOLVE: {collection}"
        if collection != "project_roots":
            return []
        if isinstance(where, dict) and "project_id" in where:
            return [r for r in self.roots if r["project_id"] == where["project_id"]]
        return list(self.roots)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.invalid")
    (repo / ".gitignore").write_text("ignored/\n*.log\n", encoding="utf-8", newline="\n")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("A = 1\n", encoding="utf-8", newline="\n")
    (repo / "src" / "extra.py").write_text("E = 2\n", encoding="utf-8", newline="\n")
    (repo / ".memory").mkdir()
    (repo / ".memory" / "note.txt").write_text("non-reserved\n", encoding="utf-8", newline="\n")
    (repo / ".memory" / "cairnmind").mkdir()
    (repo / ".memory" / "cairnmind" / "manifest.json").write_text("{}\n", encoding="utf-8", newline="\n")
    (repo / ".cairnmind").mkdir()
    (repo / ".cairnmind" / "checks.toml").write_text(
        '[checks.unit]\nargv = ["pytest"]\nextra_inputs = ["src/a.py", "ignored/*.gen"]\n'
        '[checks.missing]\nargv = ["pytest"]\nextra_inputs = ["ignored/nope-*"]\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", ".gitignore", "src/a.py", "src/extra.py", ".memory/note.txt", ".cairnmind/checks.toml")
    _git(repo, "commit", "-qm", "init")
    (repo / "untracked.py").write_text("U = 3\n", encoding="utf-8", newline="\n")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "gen.gen").write_text("G = 4\n", encoding="utf-8", newline="\n")
    (repo / "ignored" / "skip.txt").write_text("S = 5\n", encoding="utf-8", newline="\n")
    return canonical_disk_path(repo)


def test_inspect_check_scope_counts_profiles_files_and_validation(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    sub = repo / "services" / "a"
    sub.mkdir(parents=True)
    (sub / "app.py").write_text("X = 1\n", encoding="utf-8", newline="\n")
    store = _MiniStore("pid-1", "demo", repo, extra_roots=[("pid-sub", sub)])

    base = vs.inspect_check_scope(store, "demo")
    assert set(base) == {
        "project", "worktree", "profile", "profile_hash", "extra_inputs",
        "scope_model", "scope_summary", "head", "branch", "status",
        "manifest_hash", "fingerprint", "unknowns", "counts", "excluded_reserved",
    }
    assert base["project"] == {"id": "pid-1", "name": "demo"}
    assert base["profile"] is None and base["profile_hash"] is None and base["extra_inputs"] == []
    assert base["scope_model"] == "whole_worktree_bytes"
    assert base["status"] == "fresh" and base["unknowns"] == []
    assert base["counts"] == {
        "tracked": 5, "untracked": 2, "extra_inputs_matched": 0, "extra_inputs_only": 0, "total": 7,
    }
    assert ".git" in base["excluded_reserved"]
    assert ".memory/cairnmind" in base["excluded_reserved"]
    assert ".memory/cairnmind-published" in base["excluded_reserved"]
    assert "services/a/.memory/cairnmind" in base["excluded_reserved"]
    assert "files" not in base and "path_check" not in base

    # Profile with overlapping tracked extra_input + gitignored extra_input; verify invariant.
    prof = vs.inspect_check_scope(store, "pid-1", profile_id="unit", include_files=True, limit=3)
    assert prof["profile"] == "unit" and isinstance(prof["profile_hash"], str)
    c = prof["counts"]
    assert c["tracked"] == 5 and c["untracked"] == 2
    assert c["extra_inputs_matched"] == 2 and c["extra_inputs_only"] == 1 and c["total"] == 8
    assert c["tracked"] + c["untracked"] + c["extra_inputs_only"] == c["total"]
    assert len(prof["files"]) == 3 and prof["files_limit"] == 3 and prof["files_truncated"] is True

    prof_all = vs.inspect_check_scope(store, "pid-1", profile_id="unit", include_files=True, limit=100)
    assert prof_all["files_truncated"] is False
    by_path = {row["path"]: row["sources"] for row in prof_all["files"]}
    assert by_path["src/a.py"] == ["tracked", "extra_input"]
    assert by_path["ignored/gen.gen"] == ["extra_input"]
    assert by_path["untracked.py"] == ["untracked"]
    assert by_path[".memory/note.txt"] == ["tracked"]

    # Unmatched glob reports unknown status.
    miss_glob = vs.inspect_check_scope(store, "pid-1", profile_id="missing")
    assert miss_glob["status"] == "unknown"
    assert any("ignored/nope-*" in u for u in miss_glob["unknowns"])

    # Missing profile raises ValueError.
    with pytest.raises(ValueError, match="Unknown check profile"):
        vs.inspect_check_scope(store, "pid-1", profile_id="nope")

    # Invalid limit and inspect_path raise ValueError.
    for bad_limit in (0, -1, 10_001, True, False, "10"):
        with pytest.raises(ValueError, match="limit"):
            vs.inspect_check_scope(store, "pid-1", limit=bad_limit)  # type: ignore[arg-type]
    for bad_path in ("", "a\x00b", 123):
        with pytest.raises(ValueError, match="inspect_path"):
            vs.inspect_check_scope(store, "pid-1", inspect_path=bad_path)  # type: ignore[arg-type]


def test_explain_scope_path_all_reasons_and_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_repo(tmp_path)
    sub = repo / "services" / "a"
    sub.mkdir(parents=True)
    store = _MiniStore("pid-1", "demo", repo, extra_roots=[("pid-sub", sub)])

    def check(rel: str, profile_id: str | None = "unit") -> dict:
        return vs.inspect_check_scope(store, "pid-1", profile_id=profile_id, inspect_path=rel)["path_check"]

    # Lexical outside_root before touching the filesystem (verify zero stat/lexists calls!).
    touched: list[str] = []
    real_lexists = os.path.lexists

    def spy_lexists(p):
        touched.append(str(p))
        return real_lexists(p)

    own_module(monkeypatch, vs, "os.path", lexists=spy_lexists)
    for ext in ("../secret", "a/../../secret", "/etc/passwd", "\\\\server\\share\\x", "C:\\Windows", "c:rel", "///"):
        res = vs.explain_scope_path(repo, ext, sources=({}, set(), {}), unknowns=())
        assert res["included"] is False and res["reason"] == "outside_root" and "detail" not in res
    assert touched == []
    monkeypatch.undo()

    # "." and collapsing "./" segments.
    assert check(".") == {"path": ".", "included": False, "reason": "directory", "sources": [], "matched_patterns": []}
    assert check("./src/../")["reason"] == "directory"
    assert check("./src\\a.py")["path"] == "src/a.py"

    # Included reasons + non-reserved .memory file.
    a_res = check("src/a.py")
    assert a_res["included"] is True and a_res["reason"] == "tracked"
    assert a_res["sources"] == ["tracked", "extra_input"] and a_res["matched_patterns"] == ["src/a.py"]
    assert check("untracked.py")["reason"] == "untracked"
    gen_res = check("ignored/gen.gen")
    assert gen_res["included"] is True and gen_res["reason"] == "extra_input"
    assert gen_res["matched_patterns"] == ["ignored/*.gen"]
    assert check(".memory/note.txt")["included"] is True

    # Excluded reasons in deterministic order.
    assert check(".GIT/config") == {
        "path": ".GIT/config", "included": False, "reason": "git_dir", "sources": [], "matched_patterns": [],
    }
    assert check(".Memory/Cairnmind/manifest.json")["reason"] == "reserved_memory"
    assert check("services/a/.memory/cairnmind-published/FORMAT.json")["reason"] == "nested_subproject_reserved"
    assert check("ignored/does-not-exist.txt")["reason"] == "missing"  # lexists checked before git check-ignore
    assert check("ignored/skip.txt")["reason"] == "gitignored"
    assert check("ignored")["reason"] == "gitignored"  # check-ignore checked before is_dir
    assert check("src")["reason"] == "directory"
    assert check("src/")["reason"] == "directory"

    # Symlink ancestor escaping root without stat-ing outside targets (simulated cleanly cross-OS).
    link_dir = repo / "linkdir"
    link_dir.mkdir()
    outside_target = str(tmp_path / "outside_dir")
    monkeypatch.setattr(vs, "is_link", lambda p: Path(p) == link_dir)
    own_module(monkeypatch, vs, "os", readlink=lambda p: outside_target)
    esc = vs.explain_scope_path(repo, "linkdir/file.py", sources=({}, set(), {}), unknowns=(), icase=False)
    assert esc["included"] is False and esc["reason"] == "outside_root"

    # Chained symlink inside root that escapes on second hop, plus symlink loop & OSError.
    hop_b = repo / "hop_b"
    hop_b.mkdir()
    monkeypatch.setattr(vs, "is_link", lambda p: Path(p) in (link_dir, hop_b))
    own_module(monkeypatch, vs, "os", readlink=lambda p: "hop_b" if Path(p) == link_dir else "../outside")
    assert vs.explain_scope_path(repo, "linkdir/file.py", sources=({}, set(), {}), unknowns=(), icase=False)["reason"] == "outside_root"

    own_module(monkeypatch, vs, "os", readlink=lambda p: "hop_b" if Path(p) == link_dir else "linkdir")
    assert vs.explain_scope_path(repo, "linkdir/file.py", sources=({}, set(), {}), unknowns=(), icase=False)["reason"] == "outside_root"

    own_module(monkeypatch, vs, "os", readlink=lambda p: (_ for _ in ()).throw(OSError("bad link")))
    assert vs.explain_scope_path(repo, "linkdir/file.py", sources=({}, set(), {}), unknowns=(), icase=False)["reason"] == "outside_root"

    # Non-escaping internal symlink (and icase=True + extended Windows prefix helpers).
    monkeypatch.setattr(vs, "is_link", lambda p: Path(p) == link_dir)
    own_module(monkeypatch, vs, "os", readlink=lambda p: "hop_b")
    assert vs.explain_scope_path(repo, "linkdir/missing.py", sources=({}, set(), {}), unknowns=(), icase=True)["reason"] == "missing"
    own_module(monkeypatch, vs, "os", readlink=lambda p: str(tmp_path / "outside_dir").upper())
    assert vs.explain_scope_path(repo, "linkdir/file.py", sources=({}, set(), {}), unknowns=(), icase=True)["reason"] == "outside_root"
    assert vs.explain_scope_path(repo, "linkdir/file.py", sources=({}, set(), {}), unknowns=(), icase=False)["reason"] == "outside_root"
    own_module(monkeypatch, vs, "sys", platform="win32")
    assert vs._strip_win_extended_prefix("\\\\?\\C:\\x") == "C:\\x"
    assert vs._strip_win_extended_prefix("\\\\?\\UNC\\srv\\sh") == "\\\\srv\\sh"

    # Strict unknowns suffix match: a.py must NOT match extra.py.
    monkeypatch.undo()
    sources = ({"a.py": "100644", "extra.py": "100644", "bad.py": "100644"}, set(), {})
    unknowns = [
        "external symlink input: extra.py",
        "unstable or unreadable input: bad.py (PermissionError)",
    ]
    assert vs.explain_scope_path(repo, "a.py", sources=sources, unknowns=unknowns)["included"] is True
    ex_res = vs.explain_scope_path(repo, "extra.py", sources=sources, unknowns=unknowns)
    assert ex_res["included"] is False and ex_res["reason"] == "unknown"
    assert ex_res["detail"] == "external symlink input: extra.py"
    bad_res = vs.explain_scope_path(repo, "bad.py", sources=sources, unknowns=unknowns)
    assert bad_res["included"] is False and bad_res["reason"] == "unknown"
    assert bad_res["detail"] == "unstable or unreadable input: bad.py (PermissionError)"

    # Case-insensitive lookup returns canonical POSIX path when icase=True, misses when icase=False.
    assert vs.explain_scope_path(repo, "A.PY", sources=sources, unknowns=(), icase=True)["path"] == "a.py"
    assert vs.explain_scope_path(repo, "NO_SUCH.PY", sources=sources, unknowns=(), icase=False)["reason"] == "missing"

    # Existing non-dir, non-gitignored path omitted from sources -> fallback unknown (e.g. git check-ignore error).
    own_module(
        monkeypatch, vs, "subprocess",
        run=lambda *a, **k: SimpleNamespace(returncode=1, stdout=b"", stderr=b""),
    )
    assert vs.explain_scope_path(repo, "untracked.py", sources=({}, set(), {}), unknowns=())["reason"] == "unknown"
    own_module(
        monkeypatch, vs, "subprocess",
        run=lambda *a, **k: (_ for _ in ()).throw(OSError("no git")),
    )
    assert vs.explain_scope_path(repo, "untracked.py", sources=({}, set(), {}), unknowns=())["reason"] == "unknown"

    # Non-Git root -> captured.sources is None -> all counts 0 and path_check reason unknown.
    monkeypatch.undo()
    nongit = tmp_path / "nongit"
    nongit.mkdir()
    (nongit / "file.py").write_text("x = 1\n", encoding="utf-8")
    ng_store = _MiniStore("pid-ng", "ng", nongit)
    ng_rep = vs.inspect_check_scope(ng_store, "pid-ng", inspect_path="file.py")
    assert ng_rep["status"] == "unknown" and ng_rep["counts"]["total"] == 0
    assert ng_rep["path_check"] == {
        "path": "file.py", "included": False, "reason": "unknown", "sources": [], "matched_patterns": [],
    }


def test_render_check_scope_sanitizes_ansi_and_newlines() -> None:
    report = {
        "project": {"id": "p\x1b[31m", "name": "demo\nname"},
        "worktree": "/repo\tpath",
        "profile": "unit\x1b[1m",
        "profile_hash": "abc\x1b[2m",
        "extra_inputs": ["dist/*.bin\x1b[3m"],
        "scope_model": "whole_worktree_bytes",
        "scope_summary": "summary",
        "head": "deadbeef",
        "branch": "main\x1b[4m",
        "status": "unknown",
        "fingerprint": "fp",
        "manifest_hash": "mh",
        "unknowns": ["bad\x1b[5m\nline"],
        "counts": {"tracked": 2, "untracked": 1, "extra_inputs_matched": 0, "extra_inputs_only": 0, "total": 3},
        "excluded_reserved": [".git", ".memory/cairnmind"],
        "path_check": {
            "path": "bad\x1b[6m.py",
            "included": False,
            "reason": "unknown",
            "sources": ["tracked"],
            "matched_patterns": ["*.py"],
            "detail": "err\x1b[7m",
        },
        "files": [{"path": "a\x1b[8m.py", "sources": ["tracked"]}],
        "files_limit": 1,
        "files_truncated": True,
    }
    text = vs.render_check_scope(report)
    assert "\x1b" not in text and "\t" not in text
    assert "demo\\nname (p\\x1b[31m)" in text
    assert "files (1 shown of 3):" in text and "(+2 more)" in text
    assert "path check:" in text and "excluded (unknown" in text and "err\\x1b[7m" in text

    # Minimal report without profile/files/unknowns/path_check.
    minimal = vs.render_check_scope({
        "project": {"id": "p", "name": "d"},
        "worktree": "/r",
        "profile": None,
        "extra_inputs": [],
        "head": None,
        "branch": None,
        "status": "fresh",
        "counts": {},
        "excluded_reserved": [],
    })
    assert "none (base worktree)" in minimal and "branch=detached" in minimal and "files (" not in minimal
