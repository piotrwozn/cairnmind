"""What a pull request needs CI to run, from the files it changes (the `changes` job of ci.yml).

    python3 scripts/ci_scope.py BASE_REF      # writes `code=...` and `heavy=...` lines to $GITHUB_OUTPUT

code=false only when every changed file is a Markdown file that no test reads (the doc-link test, the
deployment test, lint and the contract check run anyway). A document a test names, a fixture, anything
that is not Markdown, or an empty or unreadable diff, is code=true: the whole suite runs.
heavy=true when the change touches the store, the engine's errors, the graph write, the engine image, the
commands, any test module or the workflows themselves: the jobs that used to run only on main (server-tests,
restore-size) run too. A test module is heavy because server-tests runs it in a mode no other job has (#608).
Standard library only: the `changes` job runs it before any dependency is installed.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Read by tests whatever the file name says (the secrets scan globs docs/*.md): a change always runs the suite.
ALWAYS_CODE = re.compile(r"^(tests/|examples/|website/|pilot/|docs/[^/]+\.md$|docs/evaluation/)")
HEAVY = re.compile(
    r"^(src/cairnmind/(storage|scip|cli_cmds)/|src/cairnmind/(store|config)\.py$|src/cairnmind/ui/graph|deploy/arcadedb/|\.github/workflows/"
    r"|tests/[^/]+\.py$"
    r"|pyproject\.toml$|uv\.lock$)")


def read_by_a_test(path: str, tests: Path = ROOT / "tests") -> bool:
    """Whether a test names this file, by its path or its file name (a name shared with a fixture counts)."""
    name = path.rsplit("/", 1)[-1]
    return any(path in text or name in text
               for text in (t.read_text(encoding="utf-8", errors="replace") for t in tests.rglob("*.py")))


def scope(changed: list[str], tests: Path = ROOT / "tests") -> dict[str, bool]:
    docs_only = bool(changed) and all(
        path.endswith(".md") and not ALWAYS_CODE.match(path) and not read_by_a_test(path, tests) for path in changed)
    return {"code": not docs_only, "heavy": any(HEAVY.match(path) for path in changed)}


def changed_files(base_ref: str) -> list[str]:
    subprocess.run(["git", "fetch", "--no-tags", "origin", base_ref], check=True)
    out = subprocess.run(["git", "diff", "--name-only", "FETCH_HEAD...HEAD"], check=True, capture_output=True, text=True)
    return out.stdout.split()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    # Not a pull request (no base): everything runs.
    result = scope(changed_files(argv[1])) if argv[1] else {"code": True, "heavy": True}
    lines = "".join(f"{key}={str(value).lower()}\n" for key, value in result.items())
    print(lines, end="")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
