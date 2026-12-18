# Cairnmind

[![CI](https://github.com/piotrwozn/cairnmind/actions/workflows/ci.yml/badge.svg)](https://github.com/piotrwozn/cairnmind/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fpiotrwozn%2Fcairnmind%2Fbadges%2Fcoverage.json)](https://github.com/piotrwozn/cairnmind/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)
[![PyPI](https://img.shields.io/pypi/v/cairnmind)](https://pypi.org/project/cairnmind/)
[![Glama MCP Server](https://glama.ai/mcp/servers/piotrwozn/cairnmind/badges/score.svg)](https://glama.ai/mcp/servers/piotrwozn/cairnmind)

**Memory as evidence, not notes. Verified project memory for coding agents.**

1. **Your agent does not guess:** `ask` returns a verbatim quote verified against the current code, or `unknown`.
2. **Your agent does not lie that it finished:** marking a task `done` is blocked if the code changed after the last passing test run.

![Cairnmind 60-second demo: without Cairnmind vs. with Cairnmind](docs/assets/demo-60s.svg)

*60-second before & after on [`examples/sample-project`](examples/sample-project/README.md): **0:00–0:20** hallucinated flag vs. `unknown` · **0:20–0:45** stale `done` blocked after a code edit · **0:45–1:00** fresh check run pins the code fingerprint and unlocks verified `done`.*

**Try Cairnmind in 15 seconds (Python + `uv` only, zero external services, zero files written in your directory):**

```bash
uvx cairnmind try
```

Works on Linux, macOS, and native Windows using an ephemeral in-memory SQLite store over the bundled [`examples/sample-project`](examples/sample-project/README.md). You can also inspect the snapshot directly with `cairnmind memory show examples/sample-project/.memory/cairnmind`.

*A cairn is the pile of stones a walker leaves to mark the trail for the next one. Cairnmind is the durable, versioned memory one coding agent leaves for the next across Codex CLI, Claude Code, GitHub Copilot, API agents and MCP clients. Formerly DevBrain.*

## How it works

Cairnmind runs as a separate local service that coding assistants connect to. It never treats a model's claim as evidence:

- **Verbatim source quotes or `unknown`.** Every `ask` answer must quote the source text verbatim. The service re-checks the quote against the current file and runs a support check before accepting the answer.
- **Read-before-write resume.** A coding session cannot write to memory until it acknowledges the exact plan and task versions it read.
- **Fresh machine proof for `done`.** Test-gated tasks require a passing local check run bound to the current [code fingerprint](docs/WORKFLOW.md#the-code-fingerprint) of the whole registered Git worktree root (raw file bytes + mode, additive `extra_inputs`). Editing any hashed file invalidates earlier runs.
- **Portable memory.** Snapshots and published team memory travel with the repository through Git without credentials.

The full architecture taxonomy (`origin_evidence`, resume packets, plan versions, check profiles, guarantees and limits) lives in [docs/CONTRACTS.md](docs/CONTRACTS.md#architecture-taxonomy).

![Cairnmind demo: a proposed decision and task survive a cold hand-off, then a one-line edit turns fresh test evidence stale.](docs/assets/handoff-demo.gif)

**A decision survives a cold hand-off. A passing test does not survive a code change.** One session reads `DESIGN.md` and saves a proposed decision and a verification task. A fresh session starts cold and recovers the decision, the task and its source quote. Then `cairnmind check run` records `Checks fresh`, and a one-line edit in `checkout.py` (or any other tracked or non-ignored file under the whole registered Git worktree root; see [the code fingerprint](docs/WORKFLOW.md#the-code-fingerprint)) turns that evidence `Checks stale` without running the test again.

## Quick start

Cairnmind runs on Linux, on Windows (natively on Windows 10/11 or inside WSL2 Ubuntu via `wsl --install -d Ubuntu`, where Ubuntu 24.04 is the tested platform) and on macOS with Apple silicon.

**Lightweight local start (embedded SQLite, Python + `uv` only, zero external services):**

```sh
uvx cairnmind try
uv tool install cairnmind
cairnmind init --backend sqlite                   # initializes local SQLite WAL + FTS5 store in data_dir/state.db
cairnmind project add my-app .                    # registers the current repository before generating MCP config
```

Scale losslessly to ArcadeDB at any time (`cairnmind engine install` or `cairnmind engine start --docker`, then `cairnmind migrate --to server`), or install the full ArcadeDB stack directly below.

**What you need** (full ArcadeDB stack): `uv` (`curl -LsSf https://astral.sh/uv/install.sh | sh`) and one way to run the database. **Java 21** is the simplest (`sudo apt install -y openjdk-21-jre-headless` on Ubuntu/WSL2), or Docker. Nothing else is required upfront: no Ollama, no models, no GPU, no tmux and no coding assistant are needed.

**What gets installed:** the `cairnmind` CLI via `uv`, the local ArcadeDB engine (or SQLite store with `--backend sqlite`), and the read-only health check at the end of installation.

```bash
bash scripts/install-wsl.sh                    # 1. installs Cairnmind + ArcadeDB and runs the readiness check (native Windows PowerShell: pwsh -File scripts/install-windows.ps1)
cairnmind project add my-app ~/src/my-app      # 2. registers your project's folder and indexes its files
cairnmind remember my-app "Accounts lock after five failed logins."   # 3. stores a first finding, as proposed
cairnmind brief my-app                         # 4. where work stands: your finding is listed, marked as unconfirmed
cairnmind ask my-app "When do accounts lock?"  # 5. finds it again; passages of your files that use the question's words are searched too
```

In a terminal, commands explain what happened and how to fix blocks in plain language. With `--json` (or in a pipe/script), `stdout` emits pure JSON while hints and warnings go strictly to `stderr` (`NO_COLOR=1` disables ANSI styling). `cairnmind doctor` repeats the installer's check at any time and exits 1 when something required is missing. Optional integrations (Ollama, `tmux` and GitHub Copilot via `cairnmind[copilot]`) are covered under [Optional integrations](#optional-integrations).

- If the installer prints `Add this directory to PATH`, do what that line says and open a new terminal.
- `my-app` is any name you choose, and `~/src/my-app` stands for a project folder (a Git repo with at least one commit unlocks `impact`, coding sessions and commit history in `brief`). To clone and register a repository in one step, use `cairnmind add --clone owner/repo` (or `cairnmind project add [NAME] [FOLDER] --clone REPO`, or an HTTPS/SSH URL directly).
- Findings stored via CLI or assistants start as *proposed* and are immediately usable in `brief` and `ask`. You can confirm or dispute them later in the memory inspector (see [Optional integrations](#optional-integrations)).
- Without local models, `ask` searches passages deterministically without fabricating an answer (`status: unavailable` in `--json`). Enable local models below to turn on cited answers.

### Connect Codex or Claude Code

With [Codex CLI](https://developers.openai.com/codex/cli) or [Claude Code](https://code.claude.com/docs/en/setup) installed and signed in:

```bash
cairnmind install my-app          # connects the installed clients to this project
cairnmind run my-app claude       # or codex: starts the client bound to this project's memory
```

`cairnmind install` writes only for installed clients: a marked Cairnmind block (`AGENTS.md` for Codex, `CLAUDE.md` for Claude Code), its MCP entry and its hooks (`.mcp.json` and `.claude/settings.local.json` for Claude Code, `.codex/config.toml` and `.codex/hooks.json` for Codex). Cairnmind leaves its own block out of the project's index. Review the files before committing.

Cursor, Cline, Zed and other MCP clients connect via `cairnmind mcp --client external` (`origin_history: unarchived`: self-reported writes stay `origin_evidence: degraded`, while writes anchored in verified live-file quotes or passing `cairnmind check run` records receive `origin_evidence: anchored`; `status: confirmed` remains human-only): see [docs/EXTERNAL_CLIENTS.md](docs/EXTERNAL_CLIENTS.md).

### Fast health checks and universal MCP presets

- **`cairnmind pulse [PROJECT]`**: read-only consistency micro-audit (< 500 ms) checking code drift, test freshness, `origin_evidence: degraded` records, and `.memory/cairnmind/` snapshot/reference integrity. Supports `--json` and `--strict` (exit `0` healthy / soft drift, `1` drift with `--strict`, `2` broken) for CI and `pre-push` hooks.
- **`cairnmind mcp generate --client <name> [--write]`** (or `--auto`): generates and safely deep-merges MCP presets for `claude-code`, `claude-desktop`, `cursor`, `windsurf`, `vscode`, `cline`, `roo-code`, `codex`, `gemini-cli`, `zed`, `antigravity` and `generic` (JSON, JSONC and TOML), creating `<file>.cairnmind.bak` backups with atomic writes and never adding auto-approval flags.
- **`cairnmind mcp test-connection`**: verifies a live stdio JSON-RPC `initialize` + `tools/list` handshake and fails hard on any non-JSON-RPC output on `stdout`.
- **`cairnmind doctor --check-mcp`**: combines storage, Memory Pulse, detected MCP presets, a bounded stdio handshake check (waits up to 15 seconds for the MCP handshake, `initialize` and `tools/list` together), and Docker/WSL/permissions pre-flight diagnostics in one report.

**[Step-by-step installation guide](docs/INSTALL.md)**: preparing Linux, macOS, native Windows (both embedded SQLite and full ArcadeDB with the standalone Textual workspace; see [Native Windows](docs/INSTALL.md#native-windows-powershell)) and WSL2 (Ubuntu 24.04 is the tested platform for the full ArcadeDB + tmux setup), installing from a release, native or Docker engine, connecting assistants, upgrading, uninstalling and troubleshooting. To see what Cairnmind keeps before you install anything, read the [sample project memory](examples/sample-project/README.md) (`examples/sample-project`).

## Optional integrations

### Local models (Ollama)

With [Ollama](https://ollama.com) running ([installation, step 2](docs/INSTALL.md#2-install-system-tools)):

```bash
cairnmind models pull            # downloads fine-tuned 4B LoRA v3 (Q4_K_M, ~2.7 GB) and qwen3-embedding:0.6b into Ollama (~3.3 GB total)
cairnmind stop                   # the service reads the choice on next start
```

`cairnmind models pull` enables cited answers, semantic vectors and background extraction. `cairnmind models set` points at another Ollama or an OpenAI-compatible HTTPS server ([docs/API.md](docs/API.md#the-knowledge-agents-models)).

### Terminal workspace (tmux 3.4+ / Windows standalone)

On Linux, WSL2 and macOS, with tmux 3.4+ (`sudo apt install tmux`, or `brew install tmux` on macOS), `cairnmind` opens the multi-pane workspace: Codex and Claude Code run in panes beside the projects, the memory inspector and the graph ([docs/TERMINAL.md](docs/TERMINAL.md)). On native Windows, `cairnmind` opens the standalone Textual workspace directly in Windows Terminal or PowerShell without requiring tmux, backed by an owner-only Windows Named Pipe for person-confirmed actions. In the POSIX workspace, `Ctrl+B then i` opens the memory inspector. In the native Windows standalone workspace, press `2` for Memory. Every other CLI command works without `tmux`.

### Local web UI inspector (`cairnmind ui`)

An optional loopback-only browser inspector (`http://127.0.0.1:4310`) for viewing OCC session alignment, task test gates, verbatim quote provenance with SHA-256 fingerprint diffs, the 4-column dependency & blast-radius graph, and the MCP guardrail audit log alongside a running Cairnmind workspace or service. Release wheels bundle the pre-built frontend (`cairnmind/ui_dist/`), so installing the release wheel requires no Node.js. When running directly from a source checkout without a built `ui/dist/`, build the frontend once (Node.js 22+):

```bash
cd ui && npm install && npm run build
```

Then run `cairnmind ui` in a separate terminal alongside Cairnmind:

```bash
cairnmind ui --port 4310                    # live mode against your local Cairnmind store (latest project)
cairnmind ui --port 4310 --project my-app   # inspect a specific registered project
cairnmind ui --port 4310 --read-only        # strictly read-only inspection (disables all UI writes)
cairnmind ui --port 4310 --mock             # preview all states with deterministic sample data (no database needed)
```

Pass `--no-open` to skip opening a browser tab automatically. Each launch prints a one-time bootstrap URL (`/auth/bootstrap?ticket=...`, valid for two minutes, never logged) that issues an `HttpOnly; SameSite=Strict` session cookie of another secret that expires after 12 hours and a per-session CSRF token (`X-Cairnmind-UI-Token`), enforces strict loopback `Host`/`Origin`/`Sec-Fetch-Site` validation, never confirms, supersedes or rewrites what a person decided (an agent proposes; the cockpit stores only proposals through the Store, and the review is made in the workspace), streams live updates over SSE (`/api/ui/events`), and provides `Ctrl+K` search and `j`/`k`/`1`–`7`/`Esc` keyboard navigation.

## How it compares

| | Instruction file (`CLAUDE.md`, `AGENTS.md`) | Memory built into an assistant | Memory plugin or layer | Cairnmind |
|---|---|---|---|---|
| Who writes it | You, by hand | The model | The model | The model and you, each record tied to a source |
| Checked against the source | No | Usually no | Usually no | Every cited quote must occur literally in a current source |
| Works across assistants | Each assistant reads its own file | No | Depends on the plugin | Codex CLI, Claude Code, Copilot, API agents and external MCP clients |
| "Done" needs proof | No | No | Usually no | Fresh local check run bound to the [code fingerprint](docs/WORKFLOW.md#the-code-fingerprint) of the whole registered Git worktree root (raw file bytes + mode, additive `extra_inputs`) |
| Setup | None | None | Usually one command | `uv` + embedded SQLite (or Java 21 / Docker for ArcadeDB); Ollama and `tmux` are optional |

For the complete guarantees-vs-non-guarantees table and known limits, see [docs/CONTRACTS.md](docs/CONTRACTS.md#what-it-guarantees-and-what-it-does-not). Shared team memory works through Git ([Team memory](docs/MEMORY.md#team-memory)).

## Measured results

Fine-tuned **1.0.0** defaults (`hf.co/cairnmind/cairnmind-qwen35-4b-v3-gguf:Q4_K_M` [2.7 GB] / `:Q8_0` [4.5 GB] + `qwen3-embedding:0.6b`, measured 7 Dec 2026 on Apple M3 Pro in isolated databases alongside CPU ONNX `cairnmind/cairnmind-nli-deberta-v3-base-v3`; see [docs/EVALUATION.md](docs/EVALUATION.md#fine-tuned-100-models-4b-lora-v3-and-cpu-nli-v3-868-585) and [docs/evaluation/RESULTS.md](docs/evaluation/RESULTS.md)):

| Evaluation | `qwen3.5:9b` *(0.13.0 gate, 7.6 GB)* | `4B LoRA v3 :Q4_K_M` *(1.0.0 default, 2.7 GB)* | `4B LoRA v3 :Q8_0` *(4.5 GB)* |
|---|---|---|---|
| Recall: 20 golden questions (`eval run`) | 20/20 (668 s) | **20/20** (`0` wrong, **425 s**) | **20/20** (`0` wrong, 430 s) |
| Portable memory (`eval memory`) | 14/14 checks (245 s) | **14/14 checks** (**99 s**) | **14/14 checks** (107 s) |
| Extraction (`eval extraction --runs 3`) | 15/15 (21.7% noise/dup, 241 s) | **15/15 (`0` dups**, **214 s**) | **15/15 (`0` dups**, 218 s) |
| Real repository (`eval repository .`) | 16/20 (`1` wrong, 2,467 s) | **17/20** (`1` wrong, Q&A **436 s**) | **17/20** (`1` wrong, Q&A 464 s) |
| Unseen 3-language holdout (`py`/`ts`/`go`, 24) | 24/24 (616 s) | **24/24** (`0` wrong, **301 s**) | **24/24** (`0` wrong, 325 s) |

Optional CPU NLI verifier (`cairnmind ask --verifier nli`, `704 MB` FP32 ONNX): **99.33%** contradictions caught (`149/150`) with **0.00%** false refusals (`0/300`) on unseen contrastive stress pairs (`30.5 ms` p50 CPU, `2.3x` faster than baseline `DeBERTa-v3-base`), catching real code-comment traps such as `journal-events` (`0.9918` vs baseline `0.035`). Historical `0.13.0` / `0.12.0` / `0.11.0` `qwen3.5:9b` release-gate measurements are preserved in [docs/EVALUATION.md](docs/EVALUATION.md).

### On an ordinary laptop

Measured on an ordinary laptop without a discrete GPU (**Apple M3 Pro, 12-core CPU, 18 GB unified memory**, see [docs/EVALUATION.md](docs/EVALUATION.md#ordinary-laptop-experience-issue-35)):

- **Without a local LLM (deterministic mode: embedded SQLite or native ArcadeDB):** indexing a mid-sized 308-file Python package (`5.97 MB`) finishes in **`12.1 s` on SQLite** (`249 MB` service RSS, zero Java/Ollama) or **`19.1 s` on ArcadeDB** (`600 MB` Java + `375 MB` Python RSS), and `pulse` / `brief` / `impact` respond in **`0.26–0.41 s`**. Recommended for 8 GB laptops or whenever you skip local models.
- **With the `1.0.0` default local model (`4B LoRA v3 :Q4_K_M`, `2.7 GB` + `qwen3-embedding:0.6b`, `num_ctx = 16,384`):** **`4.9 GB` smaller on disk** than `9B` (`~2.8x` less), running `eval repository .` Q&A at **`5,190 MB` (`~5.1 GB`) peak Ollama process RSS** (under half of `9B`'s `~12–13 GiB` unified GPU allocation and **`1.63 GB` less** than `:Q8_0`), while passing `eval run` **`20/20`** in **`425 s`** (`1.57x` faster), `eval memory` in **`99 s`** (`2.47x` faster), and 20-question `eval repository .` Q&A in **`435.5 s`** (`~21.8 s` avg/Q, **`17/20`** right).
- **Compared with `0.13.0` `qwen3.5:9b` (`7.6 GB`):** full vector indexing took **`546 s`** (308 files) / **`1,774 s`** (1,179 files, same embedder), `ask` median latency was **`32.8–34.9 s`** (`90.7 s` cold first call), and `eval run` took **`668 s`** while allocating **`~12–13 GiB`** in unified GPU memory. An entry-level discrete-GPU laptop was not measured directly.

### Independent MCP & security audits

Verified against `cairnmind mcp --client external` (stdio JSON-RPC `2025-11-25`, 8 tools, 26 typed parameters) and the frozen runtime dependency set:

| Auditor | Scope | Result |
|---|---|---|
| **ClearFrame MCP Observatory** (`@kryptosai/mcp-observatory 1.51.0`) | `score`, `scan deep --security`, `attack-sim`, `audit --profile nsa-mcp` | **100/100 (A, Platinum)** across Protocol Compliance, Schema Quality, Security, Reliability, and Performance (`409 ms` cold start) · **100/100** `nsa-mcp` (`enterprise_ready`) · `7/7` conformance · `0` attack-sim findings |
| **MCP-Shield** (`mcp-shield 1.0.4`) | Prompt injection, hidden instructions, exfiltration, tool shadowing, client-ID spoofing (`claude-desktop` vs `cursor`) | **8/8 tools Verified** (`0` vulnerabilities, `0` client-spoofing diffs) |
| **Anthropic MCP Inspector CLI** (`@modelcontextprotocol/inspector 2.19.0`) | `tools/list`, `prompts/list`, `resources/list`, live `resume_context` & `check_status` calls | **5/5 PASS** (valid schema v2 `structuredContent`, `isError: false`) |
| **Cisco AI Defense `mcp-scanner`** (`cisco-ai-mcp-scanner 4.8.8`) | Security & supply-chain analyzers: `yara`, `schema`, `vulnerable-package` | **SAFE (`0` security findings)** across all `8/8` tools and `50/50` runtime packages |
| **Snyk Agent Scan** (`snyk-agent-scan 0.7.4`) | `inspect` local stdio protocol negotiation & tool signature extraction | **PASS** (clean `2025-11-25` stdio handshake, all 8 tool signatures extracted with zero stdout noise) |
| **Bandit & GitHub CodeQL** (`bandit 1.9.4` + CodeQL) | Static AST security analysis across `src/cairnmind/` (113k+ Python LOC, zero `#nosec`) & `ui/src/` | **0 High-severity AST issues** and **0 open CodeQL alerts** (Python, JavaScript/TypeScript, Actions) |
| **`pip-audit` & Dependabot** (`pip-audit 2.10.1`) | Supply-chain CVE scan across all 50 frozen runtime packages | **0 known vulnerabilities** (`0` open Dependabot alerts) |

## Documentation

Version 1.0.1 is the current stable release (published on [PyPI](https://pypi.org/project/cairnmind/), the [Official MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers?search=cairnmind), and [Glama](https://glama.ai/mcp/servers/piotrwozn/cairnmind)). See [CHANGELOG.md](CHANGELOG.md), [docs/UPGRADING.md](docs/UPGRADING.md), [docs/STABLE_CONTRACT.md](docs/STABLE_CONTRACT.md), and the [roadmap issues](https://github.com/piotrwozn/cairnmind/issues?q=is%3Aissue+label%3Aroadmap).

- [docs/STABLE_CONTRACT.md](docs/STABLE_CONTRACT.md): what the `1.x` stable contract covers (CLI `--json`, MCP tools, persistent formats, settings, safety rules, deprecation policy, supported matrix and PR enforcement).
- [docs/RELEASING.md](docs/RELEASING.md) & [docs/RELEASE_CHECKLIST_1_0.md](docs/RELEASE_CHECKLIST_1_0.md): release gate, 7-day RC freeze policy, and full `1.0.0` manual qualification checklist.
- [docs/CONTRACTS.md](docs/CONTRACTS.md): architecture taxonomy, guarantees, limits, implementation contracts and [extension surfaces](docs/CONTRACTS.md#extension-surfaces).
- [docs/INSTALL.md](docs/INSTALL.md): installation, native or Docker engine, models, verification and troubleshooting.
- [docs/WORKFLOW.md](docs/WORKFLOW.md): plans, check profiles, code fingerprints, evidence states, MCP tools, `brief`, `usage`, `impact`, [symbol-anchored evidence](docs/WORKFLOW.md#symbol-anchored-evidence), [opt-in code decisions](docs/WORKFLOW.md#opt-in-decisions-from-code-comments-adr-trailers) and [serverless CI `scan`](docs/WORKFLOW.md#serverless-ci-check-cairnmind-scan).
- [docs/MEMORY.md](docs/MEMORY.md) & [docs/MEMORY_CONTRACTS.md](docs/MEMORY_CONTRACTS.md): portable snapshots, team memory, secrets gate and import rules.
- [docs/TERMINAL.md](docs/TERMINAL.md): terminal workspace, memory inspector and keyboard shortcuts.
- [docs/EXTERNAL_CLIENTS.md](docs/EXTERNAL_CLIENTS.md): Cursor, Cline, Zed and other external MCP clients.
- [docs/STORAGE_AND_MAINTENANCE.md](docs/STORAGE_AND_MAINTENANCE.md): data directory, backups, single writer, migration and maintenance.
- [docs/API.md](docs/API.md): API, Ollama, Copilot connections, sensitivity classes and third-party MCP tools.
- [docs/EVALUATION.md](docs/EVALUATION.md): explicit evaluations and measured results.
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): containers, remote servers, Kubernetes and connect-only installations.
- [docs/UPGRADING.md](docs/UPGRADING.md): upgrading an existing installation.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): system architecture, dependencies, repository layout and dev commands.
- [CHANGELOG.md](CHANGELOG.md): release history.

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first, and report vulnerabilities as described in [SECURITY.md](SECURITY.md).

## License

Cairnmind is licensed under the [Apache License 2.0](LICENSE). ArcadeDB is licensed separately under the same license. See [NOTICE](NOTICE).

<!-- mcp-name: io.github.piotrwozn/cairnmind -->
