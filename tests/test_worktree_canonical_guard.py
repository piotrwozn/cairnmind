"""Static AST guard preventing raw Path.resolve() worktree/root comparisons (#699)."""
from __future__ import annotations

import ast
from pathlib import Path

import source_walk

_SCOPE_NAMES = frozenset({
    "worktree",
    "worktree_root",
    "removed_root",
    "removed_roots",
    "project_root",
    "local_root",
    "scope",
    "main",
    "root_path",
    "root",
    "toplevel",
})
_SCOPE_ATTRS = frozenset({"worktree", "root"})
_SCOPE_KEYS = frozenset({"worktree", "worktree_root", "removed_root", "removed_roots", "root", "toplevel"})
_ALLOWED_RESOLVE_RECEIVERS = frozenset({"store", "credentials"})


def _is_self_symlink_check(left: ast.AST, right: ast.AST) -> bool:
    for a, b in ((left, right), (right, left)):
        if (
            isinstance(a, ast.Call)
            and isinstance(a.func, ast.Attribute)
            and a.func.attr == "resolve"
            and not a.args
            and not a.keywords
            and ast.dump(a.func.value) == ast.dump(b)
        ):
            return True
    return False


def _contains_path_resolve(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr == "resolve":
            receiver = child.func.value
            if isinstance(receiver, ast.Name) and receiver.id in _ALLOWED_RESOLVE_RECEIVERS:
                continue
            if isinstance(receiver, ast.Attribute) and receiver.attr in _ALLOWED_RESOLVE_RECEIVERS:
                continue
            return True
    return False


def _contains_scope_expr(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in _SCOPE_NAMES:
            return True
        if isinstance(child, ast.Attribute) and child.attr in _SCOPE_ATTRS:
            return True
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value in _SCOPE_KEYS:
            return True
    return False


def _is_inline_path_resolve(node: ast.AST) -> bool:
    target = node.value if isinstance(node, ast.NamedExpr) else node
    if not _contains_path_resolve(target):
        return False
    return any(isinstance(child, ast.Name) and child.id == "Path" for child in ast.walk(target))


def _scan_module(path: Path, rel: str) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            comparators = [node.left, *node.comparators]
            for idx, op in enumerate(node.ops):
                if not isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
                    continue
                left, right = comparators[idx], comparators[idx + 1]
                if _is_self_symlink_check(left, right):
                    continue
                if (_contains_path_resolve(left) and _contains_scope_expr(right)) or (
                    _contains_path_resolve(right) and _contains_scope_expr(left)
                ):
                    violations.append(
                        f"{rel}:{node.lineno}: raw .resolve() compared against worktree/root scope "
                        "(use same_path/canonical_disk_path)"
                    )
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "is_relative_to"
            and node.args
            and _is_inline_path_resolve(node.args[0])
        ):
            violations.append(
                f"{rel}:{node.lineno}: raw Path(...).resolve() passed to .is_relative_to() "
                "(use path_within/canonical_disk_path)"
            )
    return violations


def test_no_raw_resolve_worktree_or_root_comparisons() -> None:
    """Every module under src/cairnmind must use canonical helpers instead of raw .resolve() scope checks."""
    files = source_walk.modules()
    seen = 0
    violations: list[str] = []
    for path in files:
        seen += 1
        rel = path.relative_to(source_walk.SRC).as_posix()
        if rel.startswith("pal/"):
            continue
        violations.extend(_scan_module(path, rel))
    source_walk.assert_saw(seen)
    assert not violations, "Raw .resolve() worktree/root comparisons found:\n" + "\n".join(violations)
