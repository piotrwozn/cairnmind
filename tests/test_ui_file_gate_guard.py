"""Static AST guard ensuring all UI file reads route through `inspect_ui_file` (#706)."""
from __future__ import annotations

import ast
from pathlib import Path

import source_walk

_ALLOWED_READS: frozenset[tuple[str, str]] = frozenset({
    ("ui/schemas.py", "inspect_ui_file"),
})
_READ_ATTRS = frozenset({"read_bytes", "read_text", "open"})


class _ReadVisitor(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.func_stack: list[str] = []
        self.violations: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.func_stack.append(node.name)
        self.generic_visit(node)
        self.func_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.func_stack.append(node.name)
        self.generic_visit(node)
        self.func_stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        fn = self.func_stack[-1] if self.func_stack else "<module>"
        if isinstance(node.func, ast.Attribute) and node.func.attr in _READ_ATTRS and (self.rel, fn) not in _ALLOWED_READS:
            self.violations.append(
                f"{self.rel}:{node.lineno}: .{node.func.attr}() in {fn}() bypasses safe UI file gates "
                "(use inspect_ui_file / safe_read_ui_file / safe_file_fingerprint)"
            )
        elif isinstance(node.func, ast.Name) and node.func.id == "open" and (self.rel, fn) not in _ALLOWED_READS:
            self.violations.append(
                f"{self.rel}:{node.lineno}: open() in {fn}() bypasses safe UI file gates "
                "(use inspect_ui_file / safe_read_ui_file / safe_file_fingerprint)"
            )
        self.generic_visit(node)


def _scan_module(path: Path, rel: str) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    visitor = _ReadVisitor(rel)
    visitor.visit(tree)
    return visitor.violations


def test_ui_modules_route_file_reads_through_safe_gates() -> None:
    """Every module under src/cairnmind/ui must route disk reads through `inspect_ui_file`."""
    files = source_walk.modules()
    seen = 0
    violations: list[str] = []
    for path in files:
        seen += 1
        rel = path.relative_to(source_walk.SRC).as_posix()
        if not rel.startswith("ui/"):
            continue
        violations.extend(_scan_module(path, rel))
    source_walk.assert_saw(seen)
    assert not violations, "Ungated UI file reads found:\n" + "\n".join(violations)
