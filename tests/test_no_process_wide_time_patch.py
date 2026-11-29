"""No test replaces a function of a module the whole process shares, such as ``time`` or ``subprocess`` (#417, #429)."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import source_walk

# ``monkeypatch.setattr(module.time, "sleep", ...)`` changes the one ``time`` module every thread and every module shares:
TESTS = Path(__file__).parent
# in server mode the other code of the process sleeps too, and each of those calls ends in the stand-in. The same holds
# for the modules below, which the tests replaced functions of (#429): ``own_module(monkeypatch, module, "subprocess",
# run=...)`` (tests/conftest.py) replaces only the name ``module`` reads them through.
SHARED = frozenset({"time", "subprocess", "shutil", "os", "socket", "asyncio", "ctypes", "tempfile", "ssl", "signal",
                    "fcntl", "platform", "webbrowser", "urllib", "importlib"})
TARGET = re.compile(r"(?:^|\.)(?:" + "|".join(sorted(SHARED)) + r")\.\w+(?:\.\w+)*$")
MODULE = re.compile(r"(?:^|\.)(?:" + "|".join(sorted(SHARED)) + r")$")
PATCHERS = {"setattr", "delattr", "patch", "object", "multiple"}  # monkeypatch.setattr, mock.patch, patch.object, ...
OWN = {"self", "cls"}  # ``self.socket`` is an attribute of an object, not the module
# A patch that cannot be done through a module's own name says so, with the reason, on its own line: the code that reads the
# function is not ours (jsonschema, a call-time import) or the function is the shared module's own cache (tempfile.tempdir).
MARKER = re.compile(r"#\s*process-wide on purpose:\s*\S")
MARKER_TEXT = "  # process-wide on purpose: the reason"


def _imported(tree):
    """The names this source binds to a shared module: ``import os``, ``import subprocess as sp``, ``from os import path``,
    ``from cairnmind.cli import subprocess`` (a name taken from a shared module is taken for a module of it)."""
    names = {(alias.asname or alias.name).split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
             for alias in node.names if alias.name.split(".")[0] in SHARED}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names
                         if alias.name in SHARED or (node.module or "").split(".")[0] in SHARED)
    return names


def _is_shared(node, names):
    """A shared module: a name bound to it, ``x.subprocess`` (also deeper: ``x.urllib.request``), ``getattr(x, "os")``."""
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Attribute):
        root = node
        while isinstance(root, ast.Attribute):
            if root.attr in SHARED and not (isinstance(root.value, ast.Name) and root.value.id in OWN):
                return True
            root = root.value
        return isinstance(root, ast.Name) and root.id in names
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
            and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and node.args[1].value in SHARED)


def process_wide_patches(source):
    """The line numbers where ``source`` replaces something of a shared module."""
    tree = ast.parse(source)
    names = _imported(tree) | {"time"}  # ``time`` is the one name taken for the module even without an import
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_shared(node.value, names):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    found = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and len(node.args) > 1 and getattr(node.func, "attr", "") == "setitem"
                and getattr(node.args[0], "attr", "") == "modules" and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in SHARED):
            found.append(node.lineno)  # monkeypatch.setitem(sys.modules, "shutil", fake)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in PATCHERS and (
                node.args or any(keyword.arg == "target" for keyword in node.keywords)):
            first = node.args[0] if node.args else next(k.value for k in node.keywords if k.arg == "target")
            if _is_shared(first, names) or (isinstance(first, ast.Constant) and isinstance(first.value, str) and (
                    TARGET.search(first.value) or (getattr(node.func, "attr", "") == "multiple"
                                                   and MODULE.search(first.value)))):  # "subprocess" names the module
                found.append(node.lineno)
        elif (isinstance(node, ast.Assign) and any(isinstance(t, ast.Attribute) and _is_shared(t.value, names)
                                                   for t in node.targets)) or (
                isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value in SHARED
                and getattr(node.value, "attr", "") == "modules"):
            found.append(node.lineno)  # x.os.fsync = f, sys.modules["shutil"] = fake
    lines = source.splitlines()
    return sorted({number for number in found if not MARKER.search(lines[number - 1])})


def test_no_test_patches_an_attribute_of_a_shared_module():
    found = [f"{path.name}:{number}" for path in source_walk.modules(TESTS) if path != Path(__file__)
             for number in process_wide_patches(path.read_text(encoding="utf-8"))]
    assert not found, (
        f"{', '.join(found)} patch an attribute of a module's `time`, `subprocess`, `shutil`, `os`, `socket`, `asyncio` "
        "or another shared module, which is the one module the whole process shares: every other thread, the engine's "
        "helper and the other modules get the stand-in. Write `own_module(monkeypatch, module, \"subprocess\", run=...)` "
        "(`own_time` for time; tests/conftest.py): only that module's own name is replaced, and `module` must be the "
        "one that runs the code the test is about.")


def test_the_guard_finds_what_it_is_for():
    for source in ('monkeypatch.setattr(cli.time, "sleep", f)', 'patch.object(engine.time, "sleep", f)',
                   'monkeypatch.setattr("cairnmind.cli.time.sleep", f)', 'monkeypatch.setattr(time, "sleep", f)',
                   'mock.patch("time.sleep")', 'with patch("time.sleep", f): pass', 'monkeypatch.setattr("time.sleep", f)',
                   'setattr(getattr(cli, "time"), "sleep", f)', 't = cli.time\nsetattr(t, "sleep", f)',
                   'import time as clock\nsetattr(clock, "sleep", f)', 'monkeypatch.setattr(\n    cli.time, "sleep", f)',
                   'sys.modules["time"] = fake', 'time.sleep = f', 'cli.time.sleep = f',
                   # the modules of #429
                   'monkeypatch.setattr(cli.subprocess, "Popen", f)', 'patch.object(engine.shutil, "which", f)',
                   'monkeypatch.setattr("cairnmind.cli.os.kill", f)', 'monkeypatch.setattr("shutil.which", f)',
                   'import os\nmonkeypatch.setattr(os, "fsync", f)', 'mock.patch("socket.gethostname")',
                   'import asyncio\nmonkeypatch.setattr(asyncio, "create_subprocess_exec", f)',
                   'import subprocess as sp\nsetattr(sp, "run", f)', 's = cli.subprocess\nsetattr(s, "run", f)',
                   'sys.modules["shutil"] = fake', 'cli.os.fsync = f', 'import shutil\nshutil.which = f',
                   'monkeypatch.setattr(\n    agent_tools.asyncio, "create_subprocess_exec", f, raising=False)',
                   'monkeypatch.setattr("urllib.request.urlopen", f)', 'monkeypatch.setattr(cli.urllib.request, "urlopen", f)',
                   'import ssl\nmonkeypatch.setattr(ssl, "create_default_context", f)',
                   'monkeypatch.setattr(ws.platform, "system", f)', 'monkeypatch.delattr(cli.signal, "SIGKILL")',
                   'monkeypatch.setitem(sys.modules, "shutil", fake)',
                   'monkeypatch.setattr("webbrowser.open", f)  # process-wide on purpose:',  # no reason given
                   'import tempfile\nmonkeypatch.setattr(tempfile, "gettempdir", f)', 'monkeypatch.setattr(ca.importlib.metadata, "version", f)',
                   'import importlib.metadata\nmonkeypatch.setattr(importlib.metadata, "version", f)',
                   'from os import path\nmonkeypatch.setattr(path, "exists", f)',
                   'from importlib import metadata\nmonkeypatch.setattr(metadata, "version", f)',
                   'from cairnmind.cli import subprocess\nmonkeypatch.setattr(subprocess, "run", f)',
                   'from asyncio import subprocess as sp\nmonkeypatch.setattr(sp, "run", f)',
                   'mock.patch.multiple(cli.subprocess, run=f)', 'patch.multiple("subprocess", run=f)',
                   'monkeypatch.setattr(target=cli.subprocess, name="run", value=f)'):
        assert process_wide_patches(source), source
    for source in ('monkeypatch.setattr(agent_module, "time", SimpleNamespace(monotonic=clock))', 'x = self.time, 3',
                   'own_module(monkeypatch, cli, "subprocess", run=f)', 'own_time(monkeypatch, cli, sleep=f)',
                   'monkeypatch.setattr("cairnmind.cli.datetime.now", f)', 'time.sleep(1)', 'subprocess.run(["ls"])',
                   'monkeypatch.setattr(agent_module, "subprocess", SimpleNamespace(run=f))',
                   'monkeypatch.setattr("cairnmind.cli.subprocess", fake)',
                   'monkeypatch.setattr(cli, "which", f)', 'monkeypatch.setattr("cairnmind.cli_cmds.io.request", f)',
                   'socket = FakeSocket()\nmonkeypatch.setattr(socket, "connect", f)',
                   'self.socket.timeout = 5', 'import os\nmonkeypatch.setenv("HOME", str(tmp))\nos.environ["A"] = "b"',
                   'import shutil\nshutil.which("git")', 'monkeypatch.setattr(manager, "socket", fake)',
                   'import os\nmonkeypatch.setitem(os.environ, "A", "b")',
                   'own_module(monkeypatch, ca, "importlib.metadata", version=f)',
                   'monkeypatch.setattr("webbrowser.open", f)' + MARKER_TEXT,
                   'import tempfile\nmonkeypatch.setattr(tempfile, "tempdir", None)' + MARKER_TEXT,
                   'from os import path\nown_module(monkeypatch, cli, "os.path", exists=f)',
                   'patch.multiple(cli, run=f)', 'monkeypatch.setattr(target=cli, name="run", value=f)'):
        assert not process_wide_patches(source), source
