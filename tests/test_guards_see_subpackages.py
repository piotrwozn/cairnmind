"""Every guard that reads the source tree reads all of it, at any depth, and fails on a violation put in a subpackage (#552).

When the flat package was split into subpackages, two consent guards went on reading `terminal/` alone (53 of 285
modules) and nothing failed. Here each guard is pointed at a scratch tree in which one module sits two folders deep:
with a violation in it the guard must fail, without it the same tree must pass, so the failure is the guard's reading
and not the tree. The real tree is checked by `source_walk.modules()` in each guard (count against the disk, floor).
"""
from __future__ import annotations

from pathlib import Path

import pytest
import source_walk
import test_httpx_verify_guard as httpx_guard
import test_import_graph as graph_guard
import test_no_process_wide_time_patch as time_guard
import test_person_acts_consent as consent_guard
import test_storage_dal_guard as dal_guard
import test_ui_file_gate_guard as ui_file_guard
import test_windows_guards as windows_guard
import test_workspace_cli as language_guard
import test_workspace_setup_screen as setup_guard
import test_worktree_canonical_guard as worktree_guard

CLEAN = "import os\n\n\ndef f():\n    return os.getcwd()\n"


def plant(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def fails_only_with_the_plant(tmp_path, monkeypatch, patch, guard, relative, bad, clean=CLEAN, match=None, both=()):
    """`guard` passes on a tree whose module two folders down is clean, and fails when that module is the violation."""
    good = tmp_path / "clean"
    plant(good, relative, clean)
    for other in both:
        plant(good, other, "")
    monkeypatch.setattr(*patch, good)
    guard()
    bad_tree = tmp_path / "planted"
    plant(bad_tree, relative, bad)
    for other in both:
        plant(bad_tree, other, "")
    monkeypatch.setattr(*patch, bad_tree)
    with pytest.raises(AssertionError, match=match):
        guard()


def test_the_walk_counts_every_module_and_fails_on_a_narrowed_one(tmp_path):
    files = source_walk.modules()
    assert len(files) >= source_walk.FLOOR
    assert {p.relative_to(source_walk.SRC).parts[0] for p in files} >= {"terminal", "ui", "cli_cmds", "memory", "storage"}
    source_walk.assert_saw(len(files))
    with pytest.raises(AssertionError):
        source_walk.assert_saw(len(list((source_walk.SRC / "terminal").glob("*.py"))))  # what the consent guards read
    with pytest.raises(AssertionError):
        source_walk.modules(tmp_path)  # no module at all is not a clean tree


def test_the_folder_of_cli_py_is_the_whole_package_the_guards_walk():
    assert Path(language_guard.cli.__file__).parent == source_walk.REAL_SRC
    assert source_walk.SRC == source_walk.REAL_SRC


def test_the_httpx_guard_reads_a_subpackage(tmp_path, monkeypatch):
    fails_only_with_the_plant(
        tmp_path, monkeypatch, (httpx_guard, "SRC"), httpx_guard.test_every_httpx_client_states_verify_and_none_turns_it_off_by_a_literal,
        "sub/deeper/client.py", "import httpx\n\n\ndef f():\n    return httpx.get('http://x')\n", match="without verify")


def test_the_storage_guard_reads_a_subpackage_and_exempts_a_path_not_a_name(tmp_path, monkeypatch):
    # `sql.py` is exempt under storage/ only; the same name two folders deep in another package is not.
    fails_only_with_the_plant(
        tmp_path, monkeypatch, (dal_guard, "SRC_ROOT"), dal_guard.test_zero_raw_sql_calls_outside_storage_layer,
        "ui/deeper/sql.py", "def f(db):\n    return db.query('select 1')\n", match="Raw DB SQL calls")


def test_the_import_graph_guards_read_a_subpackage(tmp_path, monkeypatch):
    imports_b, imports_a = "from cairnmind.sub import b\n", "from cairnmind.sub import a\n"
    good, bad = tmp_path / "clean", tmp_path / "planted"
    plant(good, "sub/a.py", CLEAN)
    plant(good, "sub/b.py", imports_a)
    plant(bad, "sub/a.py", imports_b)
    plant(bad, "sub/b.py", imports_a)
    monkeypatch.setattr(graph_guard, "SRC_DIR", good)
    graph_guard.test_zero_top_level_import_cycles()
    monkeypatch.setattr(graph_guard, "SRC_DIR", bad)
    with pytest.raises(AssertionError, match="circular"):
        graph_guard.test_zero_top_level_import_cycles()
    fails_only_with_the_plant(
        tmp_path / "pal", monkeypatch, (graph_guard, "SRC_DIR"), graph_guard.test_pal_layer_never_imports_upper_domains,
        "pal/deeper/x.py", "from cairnmind.ui import y\n", clean=CLEAN, match="PAL modules", both=("ui/__init__.py",))
    fails_only_with_the_plant(
        tmp_path / "suppress", monkeypatch, (graph_guard, "SRC_DIR"), graph_guard.test_zero_broad_suppress_exception_in_src,
        "sub/deeper/s.py", "from contextlib import suppress\n\nwith suppress(Exception):\n    pass\n", match="suppress")


@pytest.mark.parametrize("guard,bad,match", [
    ("test_no_fcntl_flock_or_unapproved_fcntl_imports", "import fcntl\n", "fcntl"),
    ("test_no_unapproved_chmod_or_getuid_calls", "def f(p):\n    p.chmod(0o600)\n", "privacy"),
    ("test_no_direct_os_pread_outside_private_files", "import os\n\n\ndef f():\n    return os.pread(1, 1, 0)\n", "pread"),
    ("test_explicit_utf8_encoding_on_all_text_file_io", "def f(p):\n    return p.read_text()\n", "encoding"),
])
def test_the_windows_guards_read_a_subpackage(tmp_path, monkeypatch, guard, bad, match):
    fails_only_with_the_plant(tmp_path, monkeypatch, (windows_guard, "SRC_DIR"), getattr(windows_guard, guard),
                              "sub/deeper/mod.py", bad, match=match)


def test_the_time_guard_reads_a_subfolder(tmp_path, monkeypatch):
    fails_only_with_the_plant(
        tmp_path, monkeypatch, (time_guard, "TESTS"), time_guard.test_no_test_patches_an_attribute_of_a_shared_module,
        "sub/deeper/test_x.py", "def test_x(monkeypatch):\n    monkeypatch.setattr(cli.time, 'sleep', None)\n", match="time")


def test_the_consent_guards_read_a_subpackage(tmp_path, monkeypatch):
    sender = ('async def act(app, record):\n'
              '    form = await app.push_screen_wait(FormModal("x", []))\n'
              '    await app.request("POST", f"/api/inspector/records/{record}/review", json={"reason": form})\n')
    fails_only_with_the_plant(
        tmp_path, monkeypatch, (source_walk, "SRC"), consent_guard.test_no_panel_sends_a_persons_act_without_its_consent_dialog,
        "ui/deeper/panel.py", sender)
    # The one starter that is allowed is in terminal_setup_change.py, below the line of its guard (padded to sit there).
    allowed = "\n" * 4000 + "setup_change.begin\n"
    good, bad = tmp_path / "setup-clean", tmp_path / "setup-planted"
    plant(good, "terminal/terminal_setup_change.py", allowed)
    plant(bad, "terminal/terminal_setup_change.py", allowed)
    plant(bad, "cli_cmds/deeper/go.py", "def go(settings):\n    return setup_change.begin(settings)\n")
    monkeypatch.setattr(source_walk, "SRC", good)
    setup_guard.test_nothing_starts_a_change_except_after_the_consent_dialog_agreed()
    monkeypatch.setattr(source_walk, "SRC", bad)
    with pytest.raises(AssertionError):
        setup_guard.test_nothing_starts_a_change_except_after_the_consent_dialog_agreed()


def test_the_language_guard_reads_every_module_and_both_of_two_with_one_name(tmp_path, monkeypatch):
    polish = 'MESSAGE = "zażółć gęślą jaźń"\n'
    def build(root, extra):
        for name in sorted(language_guard.POLISH_ALLOWED_MODULES):
            plant(root, name, polish)
        for index, name in enumerate(sorted(language_guard.ENGLISH_ONLY_GUARDED_MODULES)):
            plant(root, f"pkg{index % 3}/{name}", CLEAN)
        for relative, text in extra.items():
            plant(root, relative, text)

    monkeypatch.setattr(source_walk, "SRC", tmp_path / "clean")
    build(tmp_path / "clean", {})
    language_guard.test_no_message_in_non_i18n_modules_is_polish()
    # A second module of the name of an English one, in another subpackage, with Polish in it: the dict of the old guard
    # kept one file per name and could not see it.
    monkeypatch.setattr(source_walk, "SRC", tmp_path / "planted")
    build(tmp_path / "planted", {"sub/deeper/msg.py": polish, "other/deeper/msg.py": CLEAN})
    with pytest.raises(AssertionError, match="msg.py"):
        language_guard.test_no_message_in_non_i18n_modules_is_polish()


def test_the_polish_allow_list_is_by_path_so_a_module_of_the_same_name_deeper_is_not_exempt(tmp_path, monkeypatch):
    polish = 'MESSAGE = "zazo\u0142\u0107 g\u0119\u015bl\u0105 ja\u017a\u0144"\n'
    root = tmp_path / "tree"
    for name in sorted(language_guard.POLISH_ALLOWED_MODULES):
        plant(root, name, polish)
    for index, name in enumerate(sorted(language_guard.ENGLISH_ONLY_GUARDED_MODULES)):
        plant(root, f"pkg{index % 3}/{name}", CLEAN)
    plant(root, "zzsub/deeper/first_start.py", polish)
    monkeypatch.setattr(source_walk, "SRC", root)
    with pytest.raises(AssertionError, match="zzsub/deeper/first_start.py"):
        language_guard.test_no_message_in_non_i18n_modules_is_polish()


def test_the_consent_exception_is_by_path_so_a_workspace_finding_module_deeper_is_not_exempt():
    source = 'def go(request):\n    return request("POST", "/api/findings", json={})\n'
    assert consent_guard.unguarded_person_acts(source, "terminal/workspace_finding.py") == []
    assert consent_guard.unguarded_person_acts(source, "zzsub/deeper/workspace_finding.py") != []


def test_the_worktree_canonical_guard_reads_a_subpackage(tmp_path, monkeypatch):
    fails_only_with_the_plant(
        tmp_path,
        monkeypatch,
        (source_walk, "SRC"),
        worktree_guard.test_no_raw_resolve_worktree_or_root_comparisons,
        "sub/deeper/scope.py",
        'from pathlib import Path\n\n\ndef ok(req, session):\n    return str(Path(req).resolve()) != session["worktree"]\n',
        match="same_path",
    )
    fails_only_with_the_plant(
        tmp_path / "rel",
        monkeypatch,
        (source_walk, "SRC"),
        worktree_guard.test_no_raw_resolve_worktree_or_root_comparisons,
        "sub/deeper/rel.py",
        'from pathlib import Path\n\n\ndef ok(cwd, root):\n    return cwd.is_relative_to(Path(root).expanduser().resolve())\n',
        match="path_within",
    )
    fails_only_with_the_plant(
        tmp_path / "toplevel",
        monkeypatch,
        (source_walk, "SRC"),
        worktree_guard.test_no_raw_resolve_worktree_or_root_comparisons,
        "sub/deeper/pulse_like.py",
        'from pathlib import Path\n\n\ndef ok(root, git):\n    return root.resolve() != Path(git["toplevel"]).resolve()\n',
        match="same_path",
    )
    fails_only_with_the_plant(
        tmp_path / "repo",
        monkeypatch,
        (source_walk, "SRC"),
        worktree_guard.test_no_raw_resolve_worktree_or_root_comparisons,
        "sub/deeper/repo_like.py",
        'from pathlib import Path\n\n\ndef ok(top, root):\n    return Path(top.stdout.strip()).resolve() != root\n',
        match="same_path",
    )
    fails_only_with_the_plant(
        tmp_path / "self_link",
        monkeypatch,
        (source_walk, "SRC"),
        worktree_guard.test_no_raw_resolve_worktree_or_root_comparisons,
        "sub/deeper/self_link.py",
        'from pathlib import Path\n\n\ndef ok(root, git):\n    return root.resolve() != Path(git["toplevel"]).resolve()\n',
        clean="def ok(root):\n    return root.resolve() != root\n",
        match="same_path",
    )


def test_the_ui_file_gate_guard_reads_a_subpackage(tmp_path, monkeypatch):
    fails_only_with_the_plant(
        tmp_path,
        monkeypatch,
        (source_walk, "SRC"),
        ui_file_guard.test_ui_modules_route_file_reads_through_safe_gates,
        "ui/deeper/leak.py",
        'from pathlib import Path\n\n\ndef read_it(p: Path) -> bytes:\n    return p.read_bytes()\n',
        match="safe_read_ui_file",
    )
    fails_only_with_the_plant(
        tmp_path / "open_leak",
        monkeypatch,
        (source_walk, "SRC"),
        ui_file_guard.test_ui_modules_route_file_reads_through_safe_gates,
        "ui/deeper/open_leak.py",
        'def read_it(p):\n    with open(p, "rb") as f:\n        return f.read()\n',
        match="safe_read_ui_file",
    )
    fails_only_with_the_plant(
        tmp_path / "path_open_leak",
        monkeypatch,
        (source_walk, "SRC"),
        ui_file_guard.test_ui_modules_route_file_reads_through_safe_gates,
        "ui/deeper/path_open_leak.py",
        'from pathlib import Path\n\n\ndef read_it(p: Path) -> bytes:\n    with p.open("rb") as f:\n        return f.read()\n',
        match="safe_read_ui_file",
    )