"""Release-gate Round 19 regression tests (#747)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from cairnmind.scip import ingest_walk
from cairnmind.scip.ignore_rules import IgnoreMatcher, load_spec_file
from cairnmind.scip.scip_registry import detect_project_languages, find_compile_commands


def _git_untracked(repo: Path) -> set[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard"],
        check=True,
        capture_output=True,
        text=True,
    )
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _walked_rel(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in ingest_walk._files(root)}


# ---------------------------------------------------------------------------
# #747: Cross-file priority, trailing /**/, malformed patterns, and SCIP scan
# ---------------------------------------------------------------------------


def test_cross_file_nested_dir_negation_preserves_parent_file_priority(tmp_path: Path) -> None:
    # 1. Nested .cairnmindignore `!reopened/` under root `logs/**` must not un-ignore files inside reopened/.
    cm_git = tmp_path / "cm_git"
    cm_git.mkdir()
    subprocess.run(["git", "-C", str(cm_git), "init", "--quiet"], check=True)
    (cm_git / ".cairnmindignore").write_text("logs/**\n", encoding="utf-8", newline="\n")
    (cm_git / "logs").mkdir()
    (cm_git / "logs" / ".cairnmindignore").write_text("!reopened/\n!reopened/ok.go\n", encoding="utf-8", newline="\n")
    (cm_git / "logs" / "other.go").write_text("package main\n", encoding="utf-8")
    (cm_git / "logs" / "reopened").mkdir()
    (cm_git / "logs" / "reopened" / "secret.txt").write_text("secret\n", encoding="utf-8")
    (cm_git / "logs" / "reopened" / "ok.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")

    expected_cm = {".cairnmindignore", "logs/reopened/ok.go"}
    assert _walked_rel(cm_git) == expected_cm
    cm_matcher = IgnoreMatcher(cm_git)
    assert cm_matcher.is_ignored("logs/.cairnmindignore")
    assert cm_matcher.is_ignored("logs/reopened/secret.txt")
    assert cm_matcher.is_ignored("logs/other.go")
    assert not cm_matcher.is_ignored("logs/reopened/ok.go")
    langs_cm = {item["language"]: item for item in detect_project_languages(cm_git)}
    assert set(langs_cm) == {"go"}
    assert langs_cm["go"]["files"] == 1

    # 2. Root `*.secret` + nested `sub/.gitignore` (`!nested/`) in Git & non-Git directories.
    git_wild = tmp_path / "git_wild"
    git_wild.mkdir()
    subprocess.run(["git", "-C", str(git_wild), "init", "--quiet"], check=True)
    (git_wild / ".gitignore").write_text("*.secret\nsub/blocked/\n", encoding="utf-8", newline="\n")
    (git_wild / "sub" / "nested").mkdir(parents=True)
    (git_wild / "sub" / "blocked").mkdir(parents=True)
    (git_wild / "sub" / ".gitignore").write_text("!nested/\n!blocked/\n", encoding="utf-8", newline="\n")
    (git_wild / "sub" / "nested" / "a.secret").write_text("top-secret\n", encoding="utf-8")
    (git_wild / "sub" / "nested" / "ok.rs").write_text("pub fn ok() {}\n", encoding="utf-8")
    (git_wild / "sub" / "blocked" / "kept.go").write_text("package main\n", encoding="utf-8")

    git_expected = _git_untracked(git_wild)
    assert git_expected == {
        ".gitignore",
        "sub/.gitignore",
        "sub/nested/ok.rs",
        "sub/blocked/kept.go",
    }
    assert _walked_rel(git_wild) == git_expected

    # Mirror in non-Git directory to exercise pathspec fallback across IgnoreMatcher, _files, and detect_project_languages.
    non_git = tmp_path / "plain_wild"
    non_git.mkdir()
    for p in git_wild.rglob("*"):
        if ".git" in p.parts:
            continue
        rel = p.relative_to(git_wild)
        dst = non_git / rel
        if p.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")

    assert _walked_rel(non_git) == git_expected
    plain_matcher = IgnoreMatcher(non_git)
    assert plain_matcher.is_ignored("sub/nested/a.secret")
    assert not plain_matcher.is_ignored("sub/nested/ok.rs")
    assert not plain_matcher.is_ignored("sub/blocked/kept.go")
    assert detect_project_languages(non_git) == detect_project_languages(git_wild)

    # 3. File-level wildcard (`*.txt`) followed by positive `dir/` and `!dir/` must stay ignored (both single-file & cross-file).
    prio_repo = tmp_path / "prio_repo"
    prio_repo.mkdir()
    subprocess.run(["git", "-C", str(prio_repo), "init", "--quiet"], check=True)
    (prio_repo / ".gitignore").write_text("*.txt\n!sub/dir/keep.txt\n", encoding="utf-8", newline="\n")
    (prio_repo / ".cairnmindignore").write_text("*.tmp\ndir/\n!dir/\n", encoding="utf-8", newline="\n")
    (prio_repo / "dir").mkdir()
    (prio_repo / "dir" / "drop.tmp").write_text("drop\n", encoding="utf-8")
    (prio_repo / "dir" / "keep.go").write_text("package main\n", encoding="utf-8")
    (prio_repo / "sub" / "dir").mkdir(parents=True)
    (prio_repo / "sub" / ".gitignore").write_text("dir/\n!dir/\n", encoding="utf-8", newline="\n")
    (prio_repo / "sub" / "dir" / "keep.txt").write_text("keep\n", encoding="utf-8")
    (prio_repo / "sub" / "dir" / "drop.txt").write_text("drop\n", encoding="utf-8")

    expected_prio = {".gitignore", ".cairnmindignore", "dir/keep.go", "sub/.gitignore", "sub/dir/keep.txt"}
    assert _walked_rel(prio_repo) == expected_prio
    prio_matcher = IgnoreMatcher(prio_repo)
    assert prio_matcher.is_ignored("dir/drop.tmp")
    assert not prio_matcher.is_ignored("dir/keep.go")
    assert prio_matcher.is_ignored("sub/dir/drop.txt")
    assert not prio_matcher.is_ignored("sub/dir/keep.txt")

    plain_prio = tmp_path / "plain_prio"
    plain_prio.mkdir()
    for p in prio_repo.rglob("*"):
        if ".git" in p.parts:
            continue
        dst = plain_prio / p.relative_to(prio_repo)
        if p.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    assert _walked_rel(plain_prio) == expected_prio
    plain_prio_matcher = IgnoreMatcher(plain_prio)
    assert plain_prio_matcher.is_ignored("dir/drop.tmp")
    assert plain_prio_matcher.is_ignored("sub/dir/drop.txt")
    assert not plain_prio_matcher.is_ignored("sub/dir/keep.txt")


def test_trailing_double_star_slash_parity_with_git(tmp_path: Path) -> None:
    for pattern in ("gen/**/", "/gen/**/", "**/gen/**/", "/**/", "gen/**/\n!gen/sub/", "/**/\n!gen/\n!gen/a.go"):
        repo = tmp_path / ("pat_" + str(abs(hash(pattern))))
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
        (repo / ".gitignore").write_text(pattern + "\n", encoding="utf-8", newline="\n")
        for rel, body in {
            "top.go": "package main\n",
            "gen/a.go": "package a\n",
            "gen/sub/b.rs": "pub fn b() {}\n",
            "x/gen/c.go": "package c\n",
            "x/gen/sub/d.rb": "def d; end\n",
        }.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8", newline="\n")

        git_expected = _git_untracked(repo)
        assert _walked_rel(repo) == git_expected
        git_matcher = IgnoreMatcher(repo)
        all_rels = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts)
        assert set(all_rels) - git_matcher.ignored_set(all_rels) == git_expected

        non_git = tmp_path / ("plain_" + str(abs(hash(pattern))))
        non_git.mkdir()
        for rel in all_rels:
            dst = non_git / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text((repo / rel).read_text(encoding="utf-8"), encoding="utf-8")
        assert _walked_rel(non_git) == git_expected
        assert set(all_rels) - IgnoreMatcher(non_git).ignored_set(all_rels) == git_expected
        assert detect_project_languages(non_git) == detect_project_languages(repo)


def test_detect_project_languages_c_suppression_and_compile_commands_respects_ignore_symlinks_and_budget(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.c").write_text("int ext_c(void) { return 1; }\n", encoding="utf-8")
    (outside / "build").mkdir()
    (outside / "build" / "compile_commands.json").write_text("[]\n", encoding="utf-8")

    # 1. C files inside ignored_dir, .cairnmindignore, .git/info/exclude, or outside symlink must NOT trigger C alongside .cpp + .h.
    repo = tmp_path / "cpp_only"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
    (repo / ".gitignore").write_text("ignored/**\n", encoding="utf-8", newline="\n")
    (repo / ".cairnmindignore").write_text("cm_hidden/\n", encoding="utf-8", newline="\n")
    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text("excluded.c\n", encoding="utf-8", newline="\n")
    (repo / "src").mkdir()
    (repo / "src" / "main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
    (repo / "src" / "head.h").write_text("int helper();\n", encoding="utf-8")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "legacy.c").write_text("int legacy(void) { return 1; }\n", encoding="utf-8")
    (repo / "cm_hidden").mkdir()
    (repo / "cm_hidden" / "cm.c").write_text("int cm(void) { return 1; }\n", encoding="utf-8")
    (repo / "excluded.c").write_text("int ex(void) { return 1; }\n", encoding="utf-8")
    try:
        (repo / "src" / "link.c").symlink_to(outside / "outside.c")
        (repo / "build").symlink_to(outside / "build", target_is_directory=True)
    except (OSError, NotImplementedError):
        pass

    assert find_compile_commands(repo) is None
    langs = [item["language"] for item in detect_project_languages(repo)]
    assert langs == ["cpp"]

    # 2. A non-ignored .c file BEYOND max_files must not trigger C either.
    budget_repo = tmp_path / "budget_cpp"
    budget_repo.mkdir()
    (budget_repo / "01_main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
    (budget_repo / "02_head.h").write_text("int h();\n", encoding="utf-8")
    (budget_repo / "99_extra.c").write_text("int extra(void) { return 1; }\n", encoding="utf-8")
    assert [item["language"] for item in detect_project_languages(budget_repo, max_files=2)] == ["cpp"]
    assert [item["language"] for item in detect_project_languages(budget_repo, max_files=10)] == ["c", "cpp"]


def test_load_spec_file_tolerates_git_accepted_backslash_and_unclosed_patterns(tmp_path: Path) -> None:
    repo = tmp_path / "weird_ignore"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
    (repo / ".gitignore").write_text("a\\/**\nfoo\\\n[unclosed\n*.skip\n", encoding="utf-8", newline="\n")
    (repo / ".cairnmindignore").write_text("cm\\/**\nbar\\\n", encoding="utf-8", newline="\n")
    for rel, body in {
        "a/x.rs": "pub fn x() {}\n",
        "cm/y.go": "package cm\n",
        "src/main.rs": "fn main() {}\n",
        "drop.skip": "skip\n",
    }.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    spec = load_spec_file(repo / ".gitignore")
    assert spec is not None
    matcher = IgnoreMatcher(repo)
    assert matcher.is_ignored("a/x.rs")
    assert matcher.is_ignored("cm/y.go")
    assert matcher.is_ignored("drop.skip")
    assert not matcher.is_ignored("src/main.rs")
    assert _walked_rel(repo) == {".gitignore", ".cairnmindignore", "src/main.rs"}
    langs = {item["language"]: item for item in detect_project_languages(repo)}
    assert set(langs) == {"rust"}
    assert langs["rust"]["files"] == 1
