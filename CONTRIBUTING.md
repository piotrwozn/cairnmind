# Contributing to Cairnmind

Thank you for your interest in Cairnmind. This guide explains how to set up a development environment, run the tests and propose a change.

## Ground rules

Cairnmind is built around one promise: memory that coding agents can trust. Changes are reviewed against that promise first.

- A model answer never becomes independent evidence. Quotes must stay literal and verifiable.
- Safety contracts are deliberate. If a test asserts that something blocks, such as an unknown transcript record blocking a verified resume, change it only together with the contract in [docs/CONTRACTS.md](docs/CONTRACTS.md) or [docs/MEMORY_CONTRACTS.md](docs/MEMORY_CONTRACTS.md), and explain why in the pull request.
- Prefer removing code to adding a new layer. Every feature has to be maintained by a small team.

## Development environment

Cairnmind runs on Linux, native Windows 10/11, WSL2 Ubuntu and macOS. You need Python 3.12, [uv](https://docs.astral.sh/uv/), Java 21+ (and tmux 3.4+ on POSIX for the tmux workspace tests).

```bash
git clone https://github.com/piotrwozn/cairnmind.git
cd cairnmind
uv sync --locked --extra dev
```

The file `.python-version` pins Python 3.12, the version the lock file and CI cover, so `uv sync` uses it even when a newer Python is installed (a newer one can lack wheels for some dependencies, such as tree-sitter). Do not run `uv sync` with another `--python` unless you are testing that on purpose.

Ollama and the coding clients are needed only for the explicit evaluations, never for the automated test suite.

## Running checks

```bash
uv run ruff check src tests scripts hatch_build.py
uv run pytest -m "not arcade and not tmux"   # fast tier: no database, no tmux
uv run pytest                                # full suite with the real ArcadeDB engine
uv run pytest -n 4                           # the same full suite in 4 parallel processes
```

- `-n N` (pytest-xdist) runs the tests in N processes that share one ArcadeDB engine; each process uses its own databases. Use at most 4 on a workstation or in WSL, so that the run does not hold every core for its whole length; `-n auto` takes one process per core. Without `-n` the suite runs in one process, as before.
- Tests that need the real engine are marked `arcade`. New test modules get the marker by default. Add a module to `NO_ARCADE_MODULES` in `tests/conftest.py` only after it passes with no engine running.
- Tests that drive a real tmux server are listed in `TMUX_MODULES` in the same file.
- A test never replaces a function of a module the whole process shares (`time`, `subprocess`, `shutil`, `os`, `socket`, `asyncio`, ...) with `monkeypatch.setattr(module.subprocess, "run", ...)`: every other thread of the process, such as the engine's helper in server mode, would get the stand-in too. Write `own_module(monkeypatch, module, "subprocess", run=...)` (`own_time` for time; `own_package` for a stand-in that must never be reached anywhere in the product), from `tests/conftest.py`, with the module that runs the code the test is about. `tests/test_no_process_wide_time_patch.py` fails the test run for the other form; a patch that cannot be done through a module's own name carries `# process-wide on purpose: <the reason>` on its line.
- To run the engine tests against your own ArcadeDB server instead of starting an engine, set `CAIRNMIND_TEST_ARCADE_SERVER_URL` and `CAIRNMIND_TEST_ARCADE_SERVER_PASSWORD_FILE` (a 0600 file with the root password) and run `uv run pytest -m arcade -rs`; the tests that cannot run against a server are skipped with a reason (`LEFT_OUT_ON_A_SERVER`). See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#the-engine-tests-against-this-server).
- The size test, `tests/test_restore_size.py` (a store of this repository's size restored on an engine with the default 1 GB heap, 5 to 7 minutes), is marked `slow_size` and is left out of every run, the whole suite and the CI shards included. Run it by hand with `uv run pytest -s -m slow_size tests/test_restore_size.py`; it prints the seconds and the engine's largest resident memory. CI runs it in the `restore-size` job, on pushes to main, on a pull request that touches the store, the engine, the graph write or the workflows, and by `gh workflow run ci.yml --ref BRANCH`. The fast check of the same rule, that a restore never holds more than the bound of rows in one transaction, is `test_a_restore_commits_no_more_than_the_bound_per_transaction` in `tests/test_restore_staged.py`.
- A test that guards the source tree (an AST scan, a list of allowed modules) lists the modules with `source_walk.modules()` from `tests/source_walk.py`, never with a glob of one folder: it walks all of `src/cairnmind` at any depth and fails when it finds fewer modules than are on disk. An exemption names a module by its path (`storage/sql.py`), not its file name, so a module of the same name in another subpackage is not exempt. `tests/test_guards_see_subpackages.py` shows each guard failing on a violation put two folders deep.
- Keyboard latency budgets target a developer workstation. On slow or shared machines, set `CAIRNMIND_LATENCY_SCALE`, as CI does.
- Every test has a time limit, 300 s by default (doubled under coverage): a test that hangs fails and the run goes on. A test that needs longer says so with `@pytest.mark.time_limit(seconds)`; `CAIRNMIND_TEST_TIME_LIMIT=0` turns the limit off, for example under a debugger. What a test started and left running (child processes, a tmux server on a socket it created, an engine in its `tmp_path`) is stopped after it and reported as a `LeftRunning` warning. A process of this user that still names the test's `tmp_path` or a folder it made with `tempfile` after the test also fails that test; one that names the run's base directory at the end of the run fails the run (exit 1); and a `ps` that cannot be run ends the run at once (exit 3). See `tests/run_guard.py`.

### Coverage

Coverage is measured only when you ask for it. In CI the suite runs without coverage in six parts at the same time (`uv run pytest -n 4 --shard 2/6` runs one part locally); a separate `coverage` job runs the same suite with coverage beside it and shows the numbers in its job summary. The required `full-tests` check waits for it and fails when the total of all of `src/cairnmind` is under the floors in `pyproject.toml` (`[tool.cairnmind.coverage_floor]`, 92.0 % of lines and 84.5 % of branches; 92.8 % and 85.2 % were measured on 28 November 2026 with the earlier report settings, which left out `__main__` blocks and `pragma: no cover` lines, and the present ones give about 85.0 % of branches, so the branch floor waits for a measure of the merged tree). The configuration omits no file and honours no `pragma: no cover`, so nothing is hidden from the figure. The same two numbers CI shows on a pull request, the coverage of all of `src/cairnmind` and of the lines your branch adds or changes since it left `origin/main`:

```bash
uv run pytest -n 4 --cov --cov-report=xml && uv run python scripts/coverage_summary.py
```

`--compare-branch` names another base; `--no-patch` prints the total only. Run `git fetch origin` first so that `origin/main` is current. Python processes that the tests start are measured too; a process ended by a signal, such as a terminal pane closed with its tmux server, records nothing, so the terminal modules read lower than they are exercised. Coverage adds about half to the run time. Without `--cov` nothing is measured and no coverage file is written.

## Where to start

Looking for a first task? Issues labelled [`good first issue`](https://github.com/piotrwozn/cairnmind/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) touch a small part of the code and can be verified without models.

### Code map

All modules are in `src/cairnmind/`, all tests in `tests/`. **Fast** tests run with `uv run pytest -m "not arcade and not tmux"` and need only Python; **engine** tests start the real ArcadeDB and need Java 21.

| You want to change | Start in | Run | Tier |
|---|---|---|---|
| How `ask` answers are validated, cited or repaired | `agents/agent.py`, `agents/answer_contract.py` | `test_knowledge.py`, `test_memory_stabilization.py`, `test_answer_contract.py` | engine; `test_answer_contract.py` is fast |
| What gets extracted from conversations into records | `agents/agent.py` (extraction) | `test_extraction_grounding.py`, `test_extraction_safety.py` | engine |
| Search ranking and the context sent to assistants | `agents/retrieval.py` | `test_knowledge.py` | engine |
| Records, revisions, sources, backups | `store.py` | `test_store.py`, `test_migrations.py` | engine |
| Resume packets and ACK | `memory/sessions.py`, `mcp/mcp_server.py` | `test_sessions.py`, `test_session_lifecycle.py`, `test_resume_mcp_protocol.py` | engine |
| Plans and the next task | `memory/plans.py` | `test_plans.py` | engine |
| Check profiles and test freshness | `memory/verification.py` | `test_verification.py` | engine |
| Portable memory snapshots and import | `memory/memory.py` | `test_portable_memory.py`, `test_memory_adversarial.py` | engine |
| Indexing code and importing transcripts | `scip/ingest.py`, `scip/parsing.py` | `test_ingest.py`, `test_transcript_compatibility.py`, `test_parsing.py` | engine; `test_parsing.py` is fast |
| Codex and Claude Code detection, hooks, MCP config | `memory/integrations.py`, `agents/client_auth.py` | `test_integrations.py`, `test_client_auth.py` | engine; `test_client_auth.py` is fast |
| Terminal panels, forms, command palette | `terminal/terminal_panels.py`, `terminal/terminal_ui.py`, `terminal/terminal_commands.py` | `test_terminal_panels.py`, `test_terminal_ux080.py`, `test_terminal_commands.py` | fast |
| Memory inspector and graph views | `terminal/terminal_inspector.py`, `terminal/terminal_graph.py` | `test_terminal_panels.py`, `test_terminal_graph.py` | fast |
| tmux workspace layout | `terminal/workspace.py` | `test_workspace.py`, `test_workspace_cli.py` | fast; `test_workspace.py` needs tmux |
| The built-in API agent and its tools | `agents/api_agent.py`, `agents/agent_tools.py`, `agents/api_providers.py` | `test_api_agent.py`, `test_agent_tools.py`, `test_api_providers.py` | `test_api_agent.py` is engine; the others are fast |
| GitHub Copilot adapter | `agents/copilot_adapter.py` | `test_copilot_adapter.py` | fast |
| The local broker API used by the panels | `terminal/cockpit.py` | `test_cockpit_server.py` | fast |
| CLI commands and help | `cli.py` | `test_cli.py`, `test_diagnostic_cli.py` | engine |
| Evaluations | `agents/evaluation.py`, `agents/memory_evaluation.py` | `test_evaluation.py`, `test_memory_evaluation.py` | engine |

Run a single file with, for example, `uv run pytest tests/test_terminal_commands.py`.

A few names still say `devbrain` on purpose: the data directory of an existing installation, the directory and format name of snapshots written by earlier versions, the `devbrain_` prefix of the database name of an installation from before 0.13.0 and the `devbrain_meta` type inside it, and the spellings that are read for compatibility. Environment variables are `CAIRNMIND_*`, with `DEVBRAIN_*` still read. That is expected until the compatible migration in [#40](https://github.com/piotrwozn/cairnmind/issues/40). The Python module is `cairnmind`; the `devbrain` module alias was removed in 0.13.0, and `cairnmind install` rewrites the project files that still start `-m devbrain`.

## Evaluations

These run real local models and are not part of CI:

```bash
cairnmind eval run              # 20 recall cases with the local knowledge agent
cairnmind eval memory           # extraction, portable transfer and cited recall
cairnmind eval extraction       # what extraction proposes from conversations
cairnmind eval run --clients    # adds the Codex → Claude Code → Codex hand-off; uses your client quotas
```

If a change touches the knowledge agent, retrieval or extraction, include evaluation results in the pull request. The release gate and the release steps are in [docs/RELEASING.md](docs/RELEASING.md).

## Pull requests

1. Open an issue first for anything larger than a bug fix, so the approach can be agreed on.
2. Keep each pull request focused on one change, with tests.
3. Make sure lint and the fast tier pass locally. CI runs the full suite.
4. Describe what you changed, why, and what you could not verify.
5. A pull request that touches the store, the engine's errors or the graph write (`src/cairnmind/storage/`, `src/cairnmind/scip/`, `deploy/arcadedb/`), the commands (`src/cairnmind/cli_cmds/`), any test module or the workflows runs `server-tests` and `restore-size` by itself, and the required `full-tests` check fails until both are green: the engine of production mode words some errors differently from the one the tests start (#455). Windows, the SQLite backend (with sqlite-vec) and the coverage floors are part of the same `full-tests` gate. A pull request that changes only Markdown no test reads skips the suite, and runs lint, the doc-link test and the contract check; a document a test names runs the suite (`scripts/ci_scope.py`).

## Reporting security issues

Do not open a public issue for a vulnerability. Follow [SECURITY.md](SECURITY.md).
