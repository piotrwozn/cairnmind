"""The release-fixture builder runs inside the PUBLISHED release, whose modules are not the new tree's (#9007).

0.10.0 to 0.12.0 have flat modules (cairnmind.ingest, cairnmind.memory, cairnmind.sql, cairnmind.inspector,
cairnmind.memory_published); the subpackages came with 0.13.0. The inner driver must find either, and must import by
a path that exists only on the new tree nothing a published release has under another path.
"""
from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# The modules every one of 0.10.0, 0.11.0 and 0.12.0 has (memory_published from 0.11.0 on).
FLAT = {"cairnmind.config", "cairnmind.store", "cairnmind.ingest", "cairnmind.memory", "cairnmind.sql",
        "cairnmind.inspector", "cairnmind.memory_published"}
# Imported under `except ImportError` for what no release before 0.13.0 has: the person's proof.
NEW_ONLY_GUARDED = {"cairnmind.terminal"}


def _driver_tree() -> ast.Module:
    spec = importlib.util.spec_from_file_location("build_release_fixtures", ROOT / "scripts" / "build_release_fixtures.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    return ast.parse(builder._inner_driver_code())


def _guarded(tree: ast.Module) -> set[int]:
    """The ids of the nodes inside a `try` that handles ImportError."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(
                "ImportError" in ast.unparse(handler.type) for handler in node.handlers if handler.type):
            found |= {id(inner) for statement in node.body for inner in ast.walk(statement)}
    return found


def test_the_driver_imports_nothing_by_a_path_only_the_new_tree_has():
    tree = _driver_tree()
    guarded = _guarded(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("cairnmind"):
            path = node.module
            ok = path in FLAT or (id(node) in guarded and path in NEW_ONLY_GUARDED)
            assert ok, f"line {node.lineno}: `from {path} import ...` exists only on the new tree"
        if isinstance(node, ast.Import):
            assert not any(alias.name.startswith("cairnmind.") for alias in node.names), node.lineno
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "module":
            paths = [arg.value for arg in node.args if isinstance(arg, ast.Constant)]
            assert any(path in FLAT for path in paths) and any(path not in FLAT for path in paths), (
                f"line {node.lineno}: module() must list the flat path and the subpackage path: {paths}")


def test_the_flat_paths_are_the_ones_the_published_tags_have():
    for tag, expected in (("v0.10.0", FLAT - {"cairnmind.memory_published"}), ("v0.11.0", FLAT), ("v0.12.0", FLAT)):
        listing = subprocess.run(["git", "ls-tree", "--name-only", tag, "src/cairnmind/"], cwd=ROOT,
                                 capture_output=True, text=True)
        if listing.returncode:
            pytest.skip("the release tags are not in this clone")
        names = {Path(line).stem for line in listing.stdout.split()}
        assert {path.removeprefix("cairnmind.") for path in expected} <= names, tag


def test_module_takes_the_flat_path_and_never_hides_a_missing_dependency(tmp_path, monkeypatch):
    source = next(node for node in _driver_tree().body if isinstance(node, ast.FunctionDef) and node.name == "module")
    namespace: dict = {}
    exec(compile(ast.Module([source], []), "driver", "exec"), {"importlib": importlib}, namespace)  # noqa: S102
    module = namespace["module"]
    package = tmp_path / "oldrelease"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "flat.py").write_text("NAME = 'flat'\n")
    (package / "needs.py").write_text("import a_dependency_nobody_installed\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert module("oldrelease.sub.flat", "oldrelease.flat").NAME == "flat"
    assert module("oldrelease.flat", "oldrelease.sub.flat").NAME == "flat"
    assert module("oldrelease.sub.none", "oldrelease.none", required=False) is None
    with pytest.raises(ModuleNotFoundError, match="none of these modules"):
        module("oldrelease.sub.none", "oldrelease.none")
    with pytest.raises(ModuleNotFoundError, match="a_dependency_nobody_installed"):
        module("oldrelease.sub.needs", "oldrelease.needs")


def test_the_driver_starts_under_the_new_tree_too():
    """The same header (imports and module()) runs where the subpackages are: this tree."""
    header = []
    for node in _driver_tree().body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "work":
            break
        header.append(node)
    code = textwrap.dedent("""
        import ast, sys
        exec(compile(ast.parse(sys.argv[1]), 'driver', 'exec'))
        print(index_project.__module__, MemoryManager.__module__, clean_row.__module__)
    """)
    done = subprocess.run([sys.executable, "-c", code, ast.unparse(ast.Module(header, []))],
                          capture_output=True, text=True, cwd=ROOT)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["cairnmind.scip.ingest", "cairnmind.memory.memory", "cairnmind.storage.sql"]
