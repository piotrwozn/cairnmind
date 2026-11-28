"""The one way a guard test lists the modules it reads (#9006).

A guard that globs a folder reads only that folder: when the flat package was split into subpackages, two consent
guards went on reading `terminal/` alone (53 of 285 modules) and nothing failed. `modules()` walks the whole tree and
fails when it finds fewer modules than a second, independent count (`os.walk`) does or fewer than the floor below;
`assert_saw()` makes a guard that filters or skips files after the walk prove that it still looked at every one.
"""
from __future__ import annotations

import os
from pathlib import Path

REAL_SRC = Path(__file__).resolve().parents[1] / "src" / "cairnmind"
SRC = REAL_SRC  # a test of a guard may point this at a scratch tree, which the floor below does not apply to
# Modules of src/cairnmind on 28 November 2026 (287). A guard that sees fewer is looking at a part of the package.
# Raise it when modules are added; lowering it hides a guard that has gone blind.
FLOOR = 280


def modules(root: Path | None = None, pattern: str = "*.py") -> list[Path]:
    """Every file of the pattern under root (default: src/cairnmind), at any depth, sorted."""
    root = SRC if root is None else root
    files = sorted(root.rglob(pattern))
    on_disk = sum(1 for _, _, names in os.walk(root) for name in names if Path(name).match(pattern))
    assert files and len(files) >= on_disk, f"{root}: {len(files)} files found, {on_disk} on disk"
    if root == REAL_SRC:
        assert len(files) >= FLOOR, f"only {len(files)} modules of src/cairnmind found; the floor is {FLOOR}"
    return files


def assert_saw(seen: int, root: Path | None = None, pattern: str = "*.py") -> None:
    """A guard read `seen` files; the tree has this many."""
    expected = len(modules(root, pattern))
    assert seen >= expected, f"the guard read {seen} of {expected} files under {root}"
