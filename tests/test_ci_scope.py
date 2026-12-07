"""What CI runs for a pull request, and that the required gate cannot pass without it (#548, #549, #553, #554).

The workflow itself cannot run here, so the parts that decide are tested where they can be: the scope of a
change (scripts/ci_scope.py), the gate's own shell script run with every combination of results, the wiring of
ci.yml read as text (that it parses as YAML is tests/test_workflows_parse.py), and the coverage floors.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Built in two pieces: a file name that stands whole in a test is a file a test names (scripts/ci_scope.py).
UNREAD = "docs/sub/zz_" + "unread.md"  # below docs/, where no test globs
WORKFLOW = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ci_scope = load_script("ci_scope")
coverage_summary = load_script("coverage_summary")


def job(name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [\w-]+:\n|\Z)", WORKFLOW, re.S | re.M)
    assert match, f"job {name} is missing from ci.yml"
    return match.group(1)


# --- the scope of a change ------------------------------------------------------------------------------------

def test_a_pull_request_of_markdown_no_test_reads_skips_the_suite():
    assert ci_scope.scope([UNREAD]) == {"code": False, "heavy": False}


@pytest.mark.parametrize("changed", [
    ["docs/STABLE_CONTRACT.md"],  # tests/test_contract_pr_check.py and the contract fixtures read it
    ["docs/evaluation/RESULTS.md"],
    ["docs/ARCHITECTURE.md"],  # test_published_memory_secrets globs docs/*.md: a secret-like string there fails main
    ["docs/INSTALL.md"],  # read by test_install_macos, test_website_sync, test_readme_first_start
    ["README.md"],
    ["tests/fixtures/releases/0.12.0/published_memory/decision/42ca5c1c-a091-4ffd-8792-55ae59e43a1d.md"],
    [UNREAD, "src/cairnmind/cli.py"],
    [UNREAD, "docs/data.json"],
    [],  # an empty or unreadable diff never skips anything
])
def test_everything_else_runs_the_suite(changed):
    assert ci_scope.scope(changed)["code"] is True


def test_every_document_a_test_names_runs_the_suite(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_x.py").write_text('open("docs/NAMED.md")\n')
    assert ci_scope.scope(["docs/NAMED.md"], tests)["code"] is True
    assert ci_scope.scope(["docs/sub/OTHER.md"], tests)["code"] is False
    # A different folder with the same file name is read as well: a name shared with a fixture counts.
    assert ci_scope.scope(["sub/NAMED.md"], tests)["code"] is True


@pytest.mark.parametrize("path", [
    "src/cairnmind/storage/store_graph.py", "src/cairnmind/store.py", "src/cairnmind/config.py", "src/cairnmind/storage/engine.py", "src/cairnmind/scip/code_graph.py",
    ".github/workflows/ci.yml", "deploy/arcadedb/Dockerfile", "tests/test_restore_groups.py",
    "tests/test_service_slow_answer.py", "tests/conftest.py", "src/cairnmind/cli_cmds/engine_cmds.py",  # #608
])
def test_a_change_to_the_store_the_engine_the_graph_write_or_the_workflows_runs_the_heavy_jobs(path):
    assert ci_scope.scope([path])["heavy"] is True


def test_a_change_elsewhere_does_not_run_the_heavy_jobs():
    assert ci_scope.scope(["src/cairnmind/terminal/terminal_panels.py", UNREAD])["heavy"] is False
    assert ci_scope.scope(["tests/fixtures/contracts/cli_json/brief.json"])["heavy"] is False  # no test module


def test_every_module_of_the_storage_package_is_heavy():
    modules = sorted((ROOT / "src" / "cairnmind" / "storage").rglob("*.py"))
    assert len(modules) > 30
    assert all(ci_scope.HEAVY.match(m.relative_to(ROOT).as_posix()) for m in modules)


# --- the gate -------------------------------------------------------------------------------------------------

def gate_script() -> str:
    block = job("full-tests")
    body = block.split("        run: |\n", 1)[1]
    return textwrap.dedent(body)


GATED = ("tests", "sqlite-tests", "windows-fast-tests", "windows-py313-fast-tests", "windows-arcade-tests", "coverage", "eval-replay", "ui-tests-and-wheel")
HEAVY_JOBS = ("server-tests", "restore-size")


def run_gate(event="push", code="true", heavy="true", changes="success", **results):
    states = {name: results.get(name.replace("-", "_"), "success") for name in GATED + HEAVY_JOBS}
    env = {**os.environ, "EVENT": event, "CHANGES": changes, "CODE": code, "HEAVY": heavy,
           "WHEN_CODE": " ".join(f"{n}={states[n]}" for n in GATED),
           "WHEN_HEAVY": " ".join(f"{n}={states[n]}" for n in HEAVY_JOBS), }
    return subprocess.run([BASH, "-c", gate_script()], env=env, capture_output=True, text=True).returncode


def _bash():
    """A path, not the name: on Windows CreateProcess finds System32's bash (the WSL launcher, which does not pass
    the environment on) before PATH, so there it is the bash of Git for Windows, next to the git on PATH."""
    found = shutil.which("bash")
    if os.name == "nt" and (found is None or "system32" in found.lower()):
        git = shutil.which("git")
        found = str(Path(git).resolve().parent.parent / "bin" / "bash.exe") if git else None
    return found


BASH = _bash()
posix_only = pytest.mark.skipif(BASH is None, reason="runs the gate's bash script")


@posix_only
def test_the_gate_passes_when_everything_passed():
    assert run_gate() == 0
    assert run_gate(event="pull_request") == 0


@posix_only
@pytest.mark.parametrize("name", [n.replace("-", "_") for n in GATED + HEAVY_JOBS])
@pytest.mark.parametrize("state", ["failure", "cancelled", "skipped"])
def test_the_gate_fails_for_a_job_that_did_not_pass_on_main(name, state):
    assert run_gate(event="push", **{name: state}) == 1


@posix_only
@pytest.mark.parametrize("name", [n.replace("-", "_") for n in GATED])
def test_the_gate_fails_for_a_failed_or_skipped_job_on_a_pull_request_of_code(name):
    assert run_gate(event="pull_request", **{name: "failure"}) == 1
    assert run_gate(event="pull_request", code="true", **{name: "skipped"}) == 1


@posix_only
@pytest.mark.parametrize("name", [n.replace("-", "_") for n in HEAVY_JOBS])
def test_the_heavy_jobs_may_be_skipped_only_when_the_change_cannot_touch_them(name):
    assert run_gate(event="pull_request", heavy="false", **{name: "skipped"}) == 0
    assert run_gate(event="pull_request", heavy="true", **{name: "skipped"}) == 1
    assert run_gate(event="pull_request", heavy="false", **{name: "failure"}) == 1
    assert run_gate(event="workflow_dispatch", heavy="false", **{name: "skipped"}) == 1


@posix_only
def test_a_pull_request_of_unread_markdown_passes_with_the_suite_skipped_and_nothing_else_does():
    skipped = {n.replace("-", "_"): "skipped" for n in GATED + HEAVY_JOBS}
    assert run_gate(event="pull_request", code="false", heavy="false", **skipped) == 0
    assert run_gate(event="push", code="false", heavy="false", **skipped) == 1


@posix_only
def test_the_gate_fails_when_the_scope_could_not_be_decided():
    assert run_gate(event="pull_request", changes="failure") == 1
    assert run_gate(event="pull_request", changes="skipped") == 1


def test_the_gate_waits_for_every_job_that_guards_a_merge_and_always_runs():
    block = job("full-tests")
    needs = re.search(r"^    needs: \[(.*)\]$", block, re.M)
    assert needs
    assert set(n.strip() for n in needs.group(1).split(",")) == {"changes", *GATED, *HEAVY_JOBS}
    assert "if: ${{ always() }}" in block


def test_the_jobs_that_ran_only_on_main_run_on_a_pull_request_that_touches_the_store():
    for name in HEAVY_JOBS:
        block = job(name)
        assert "\n    needs: changes\n" in block
        assert "github.event_name != 'pull_request' || needs.changes.outputs.heavy == 'true'" in block
    assert "heavy: ${{ steps.filter.outputs.heavy }}" in job("changes")


def test_a_pull_request_of_unread_markdown_still_runs_lint_the_doc_links_and_the_contract_check():
    assert "needs:" not in job("lint") and "if:" not in job("lint")
    fast = job("fast-tests")
    assert "tests/test_doc_links.py" in fast and "tests/test_contract_pr_check.py" in fast
    contract = (ROOT / ".github" / "workflows" / "contract-check.yml").read_text(encoding="utf-8")
    assert "pull_request:" in contract and "paths" not in contract  # on every pull request


def test_every_fast_tier_docs_only_test_module_runs_without_arcade_or_tmux():
    import conftest

    fast = job("fast-tests")
    modules = re.findall(r"tests/(test_[A-Za-z0-9_]+)\.py", fast)
    assert modules
    missing = [name for name in modules if name not in conftest.NO_ARCADE_MODULES]
    assert missing == [], f"fast-tests docs-only modules missing from NO_ARCADE_MODULES: {missing}"
    tmux_modules = [name for name in modules if name in conftest.TMUX_MODULES]
    assert tmux_modules == [], f"fast-tests docs-only modules require tmux: {tmux_modules}"


def test_run_guard_test_roots_handles_node_without_funcargs(tmp_path):
    import run_guard

    class Node:
        funcargs = None

    assert run_guard.test_roots(Node(), [tmp_path]) == [tmp_path]


def test_the_scope_script_is_what_every_job_uses_to_decide():
    assert "python3 scripts/ci_scope.py" in job("changes")
    for name in ("deployment-image", "kubernetes-manifests"):
        assert "python3 scripts/ci_scope.py" in job(name)
    assert "grep -qvE" not in WORKFLOW  # no second copy of the rule


# --- coverage -------------------------------------------------------------------------------------------------

PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]

# Python modules of src/cairnmind that carry a `pragma: no cover` marker, with how many. The configuration does not
# honour the marker (exclude_lines below), and none is left: a new one fails the test below.
PRAGMA_MARKERS: dict[str, int] = {}


def test_coverage_measures_all_of_the_package_and_hides_no_code():
    config = PYPROJECT["coverage"]
    assert config["run"]["source"] == ["src/cairnmind"]
    assert "omit" not in config["run"] and "omit" not in config["report"]
    assert config["run"]["branch"] is True
    # The default pattern of `pragma: no cover` is replaced, and `exclude_also` (which would add to it) is not used.
    assert config["report"]["exclude_lines"] == ["if TYPE_CHECKING:"]
    assert "exclude_also" not in config["report"] and "include" not in config["run"]


def test_no_code_line_hides_behind_a_no_cover_marker_beyond_the_counted_list():
    found = {}
    for path in (ROOT / "src" / "cairnmind").rglob("*.py"):
        count = len(re.findall(r"pragma:\s*no cover", path.read_text(encoding="utf-8")))
        if count:
            found[path.relative_to(ROOT / "src" / "cairnmind").as_posix()] = count
    assert all(count <= PRAGMA_MARKERS.get(name, 0) for name, count in found.items()), found


def test_the_floors_are_the_figures_that_were_measured_and_cannot_be_lowered_here():
    floor = PYPROJECT["cairnmind"]["coverage_floor"]
    assert floor["lines"] >= 92.0 and floor["branches"] >= 84.5
    assert floor["lines"] <= 92.8 and floor["branches"] <= 85.2  # a floor above the measure would fail every run


def test_coverage_summary_fails_under_a_floor_and_passes_above_it(tmp_path, capsys):
    def report(lines_covered, branches_covered):
        xml = tmp_path / "coverage.xml"
        xml.write_text(f'<coverage lines-covered="{lines_covered}" lines-valid="1000" '
                       f'branches-covered="{branches_covered}" branches-valid="1000"/>')
        return xml

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[tool.cairnmind.coverage_floor]\nlines = 92.0\nbranches = 85.0\n")
    args = ["--no-patch", "--enforce", str(pyproject), "--xml"]
    assert coverage_summary.main([*args, str(report(930, 860))]) == 0
    assert coverage_summary.main([*args, str(report(919, 860))]) == 1  # lines 91.9
    assert "line coverage 91.9% is below its floor of 92.0%" in capsys.readouterr().err
    assert coverage_summary.main([*args, str(report(930, 849))]) == 1  # branches 84.9
    assert coverage_summary.main(["--no-patch", "--xml", str(report(1, 1))]) == 0  # no --enforce: nothing fails
    empty = tmp_path / "empty.xml"
    empty.write_text('<coverage lines-covered="0" lines-valid="0" branches-covered="0" branches-valid="0"/>')
    assert coverage_summary.main([*args, str(empty)]) == 1  # a measure that cannot be computed is under the floor


def test_the_coverage_job_enforces_the_floors_when_the_tests_passed():
    block = job("coverage")
    assert "--enforce pyproject.toml" in block
    assert "coverage_summary.py" in block


@pytest.mark.parametrize("name", ["windows-fast-tests", "windows-py313-fast-tests", "windows-arcade-tests"])
def test_a_windows_job_logs_its_forced_terminations_and_uploads_the_log_when_it_fails(name):
    text = job(name)
    assert "CAIRNMIND_KILL_LOG: ${{ runner.temp }}/kill-log.jsonl" in text
    upload = re.search(r"- uses: actions/upload-artifact@v\d+\n\s+if: \$\{\{ failure\(\) \}\}\n"
                       r"\s+with:\n\s+name: [^\n]*kill-log[^\n]*\n\s+path: \$\{\{ runner.temp \}\}/kill-log.jsonl\n"
                       r"\s+if-no-files-found: ignore", text)
    assert upload, f"{name} does not upload the kill log when it fails"
