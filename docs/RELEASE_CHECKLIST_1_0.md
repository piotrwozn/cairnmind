# Cairnmind 1.0.0 Release Gate Checklist

Manual qualification checklist and sign-off record for `1.0.0` ([RELEASING.md](RELEASING.md#major-release-gate-100-159), #159, #250). Every post-`0.10.0` surface is included here and executed on clean installations and upgrades from `0.13.0`.

Under the 21 November 2026 rule (#250), **every confirmed defect (reproduced a second time) blocks `1.0.0`**. Confirming a defect means fixing it, cutting the next release candidate (`rc2`, `rc3`, ...), and resetting the 7-day freeze clock.

## 1. Pre-RC prerequisites

Complete these before cutting `v1.0.0-rc5`:

- [x] **Consolidation freeze active:** no unapproved new storage backends, UI surfaces, agent providers, or code-graph indexers remain open for `1.0.0`.
- [x] **ArcadeDB `26.12.1` pin bump merged (#590):** `deploy/arcadedb/Dockerfile` and `src/cairnmind/config.py` updated from `26.11.1` to `26.12.1` (upstream fix `ArcadeData/arcadedb#14568` for `#14296`), container image rebuilt and re-pinned by digest (`ghcr.io/piotrwozn/cairnmind-arcadedb@sha256:b8f1876a6f68818b974039a33cef2ac9352128b90f3db4dbcc48746b34909df0`), and verified under full CI.
- [x] **CI green on consolidated baseline (`main`):** `lint`, `fast-tests`, `macos-fast-tests`, `full-tests` (including `tests`, `sqlite-tests`, `windows-fast-tests`, `windows-arcade-tests`, `coverage`, `eval-replay`, `ui-tests-and-wheel`, `server-tests`, `restore-size`), `contract-declaration`, and `Website build & sync check` all pass. (Verified on `main` commit `dc5657a` in CI run `49032160120`, plus `Website build & sync check` run `49032160105` and `CodeQL` run `49032159772`.)
- [x] **Built wheel & sdist verified (`CAIRNMIND_BUILD_UI=1`):** `cairnmind-<version>-py3-none-any.whl` bundles `cairnmind/ui_dist/index.html`, `cairnmind-<version>.tar.gz` bundles `ui/dist/index.html`, both exclude `website/`, and both install cleanly with no Node.js runtime on the target machine.
- [x] **Live local-model evaluations pass ([EVALUATION.md](EVALUATION.md)):**
  - `cairnmind eval run --report-dir DIR` (exit `0`)
  - `cairnmind eval memory --report-dir DIR` (exit `0`)
  - `cairnmind eval extraction --report-dir DIR` (exit `0`)
  - `cairnmind eval repository . --report-dir DIR` (exit `0`)
- [ ] **Hand-off pilot passes ([../pilot/README.md](../pilot/README.md)):** Codex -> Claude Code -> fresh Codex hand-off completes with consistent state, verified proof, and expected compaction/restart/stale behavior. (Local `fe3e0e4` pre-check verified 3 fresh stdio MCP sessions with `save_plan`, `check run unit`, review checkpoint, compaction `full_packet`, stop/restart continuity, `stale` detection/recovery, and 3 `cairnmind benchmark` queries on Ollama `4B LoRA v3`, while signed-in external `codex` and `claude` CLIs remain for the two-machine run.)
- [x] **Stable contract fixtures up to date ([STABLE_CONTRACT.md](STABLE_CONTRACT.md)):** `tests/fixtures/contracts/` and release fixtures match the release-candidate commit.

## 2. Pre-release installation, upgrade, and rollback (#250)

Run on an isolated environment (`CAIRNMIND_HOME` / `--data-dir` or dedicated host/VM) following [INSTALL.md](INSTALL.md#pre-releases-release-candidates) and [UPGRADING.md](UPGRADING.md#pre-releases-and-release-candidates):

- [ ] **Checksums verified:** `sha256sum --ignore-missing -c SHA256SUMS` succeeds on downloaded RC `.whl` and `.tar.gz` assets from the GitHub pre-release.
- [ ] **Clean wheel install works:** installing `cairnmind-1.0.0rcN-py3-none-any.whl` via `uv tool install --python 3.12` succeeds cleanly, `cairnmind version` matches, and `cairnmind ui` serves the bundled UI without Node.js.
- [ ] **Clean source-archive install works:** unpacking `cairnmind-1.0.0rcN.tar.gz` and running `bash scripts/install-wsl.sh` (POSIX) or Windows manual install completes cleanly and ends with `cairnmind doctor` exit code `0`.
- [ ] **Upgrade from `0.13.0` to `1.0.0-rcN` with real data:** take `cairnmind backup`, stop workspace/cockpit/service/UI/external MCP, install RC, run `cairnmind install <project>` for each registered project, confirm existing records/plans/tasks remain intact, and verify `cairnmind doctor`.
- [ ] **Candidate-to-candidate upgrade (`rcN -> rcN+1`):** upgrading onto an existing RC installation succeeds cleanly while preserving data and project bindings.
- [ ] **Native, Docker, and connect-only modes:** engine start/stop (`--native`, `--docker`), connect-only initialization (`CAIRNMIND_ARCADE_CONNECT_URL`), and remote setup flows match docs.
- [ ] **Rollback to `0.13.0` works:** stopping RC processes, reinstalling `0.13.0`, and restoring the pre-upgrade `0.13.0` backup via `cairnmind restore` brings back pre-upgrade state cleanly (including explicit person-confirmation rule behavior when workspace is open vs closed).

## 3. Ten-area manual and exploratory qualification (#159)

Assign Areas 1 through 10 to isolated testers using separate data directories, database ports, service ports, tmux sockets/sessions, and test repositories:

### Area 1: Installation, `cairnmind try`, SQLite, ArcadeDB, and `cairnmind migrate`

- [ ] **Zero-dependency sandbox (`cairnmind try`):** interactive and non-interactive (`--non-interactive`) demo runs end to end in a temporary directory without Java, Docker, Ollama, or tmux.
- [ ] **Embedded SQLite backend (`cairnmind init --backend sqlite`):** init, project indexing, vector storage (`".[vec]"`), `remember`, `ask`, and `doctor` work without Java or Docker.
- [ ] **ArcadeDB native and Docker:** `cairnmind engine install`, `cairnmind engine start --native`, `cairnmind engine start --docker`, `cairnmind engine status`, and `cairnmind engine stop`.
- [ ] **Lossless migration (`cairnmind migrate`):** SQLite -> ArcadeDB (`--to server`) and ArcadeDB -> SQLite (`--to sqlite`, including `--force` threshold check, `--include-cache`, and interrupted `--resume` / `--abort`) preserve exact per-collection counts and canonical SHA-256 parity.

### Area 2: Terminal workspace panels, keyboard handling, and Web Cockpit (`cairnmind ui`)

- [ ] **Terminal workspace (`cairnmind` / `cairnmind tui`):** panel layout, navigation shortcuts, consent dialogs (typed focus protection, no typeahead acceptance), inspector review/conflict/replace acts, 3D graph panel, and clean `cairnmind workspace stop`.
- [ ] **Web Cockpit (`cairnmind ui`):** loopback-only bind check (non-loopback `--host` is refused), automatic session token/cookie authentication and CSRF protection on mutations, `--mock`, `--no-open`, and `--port` overrides.
- [ ] **Safe read-only mode (`cairnmind ui --read-only`):** provenance inspector, records, plans, and graphs render while all state-mutating routes reject writes cleanly.

### Area 3: Sessions, resume packets, and hand-off

- [ ] **Native launcher sessions (`cairnmind run`):** Codex CLI and Claude Code sessions prepare, acknowledge (`ack_resume`), checkpoint, and resume cleanly across `stale` transitions.
- [x] **Compaction & restart recovery:** session restart/compaction returns fresh packet or `unchanged` short response accurately (`full_packet: true` restores full payload). (Verified in #159 isolated `pilot/` run on `fe3e0e4`.)
- [ ] **Transcript & source linkage:** archived session records carry traceable transcript sources, and partial/unarchived transcripts surface accurate warnings.

### Area 4: Plans, stages, verification gates, and `cairnmind scan`

- [ ] **Plan lifecycle:** `save_plan`, stage transitions, task acceptance/criteria checks, and workspace confirmation of plans and steps.
- [x] **Code fingerprints & check profiles ([WORKFLOW.md](WORKFLOW.md)):** `cairnmind check run` binds passing check runs to the exact code fingerprint, and dirty or modified files mark proof stale and block task completion. (Verified `fresh -> stale -> fresh` roundtrip in #159 isolated `pilot/` run on `fe3e0e4`.)
- [ ] **Serverless CI scan (`cairnmind scan`):** runs offline without starting the background service, verifies architectural contracts/ADR annotations/decisions, and exits with documented status codes.

### Area 5: Built-in agent, MCP tools, and sensitivity boundaries

- [ ] **Connections ([API.md](API.md)):** local Ollama, OpenAI-compatible, Anthropic, and Copilot (`".[copilot]"`) profiles connect and report failures clearly without false fallback.
- [ ] **Sensitivity class boundaries:** hosted/non-loopback built-in agents obey `memory_remote_classes` (holding back `conversation` records while preserving `project` code/docs, reporting held counts).
- [ ] **Permission gates:** built-in agent cannot forge person-only actions (`status: confirmed`, plan confirmation, project memory deletion, confirmed-record replacement).

### Area 6: Memory, portable snapshots, and NLI verifier (`#585`)

- [ ] **Core memory workflow ([MEMORY.md](MEMORY.md)):** `remember`, `ask`, `brief`, `impact`, review (`confirm`/`dispute`), conflict resolution, record replacement, portable `memory snapshot` (`--preview`, export/import), team memory publish/import, and secrets scan refusal on plaintext secrets.
- [ ] **Opt-in CPU NLI verifier (`cairnmind ask --verifier nli`, #585):** with `".[nli]"` installed and local offline ONNX files configured in `CAIRNMIND_MODEL_DIR` or `<data_dir>/models/nli/`, `cairnmind ask --verifier nli` executes refuse-only local CPU NLI before the LLM judge; without ONNX files or extras, fails cleanly without crashing or fetching remote weights at ask time.

### Area 7: External MCP clients and anchored evidence (`#624`)

- [ ] **External MCP bridge ([EXTERNAL_CLIENTS.md](EXTERNAL_CLIENTS.md)):** `cairnmind mcp --client external` auto-starts the knowledge service for writers, refuses to replace a launched native session (`CAIRNMIND_SESSION_ID`), rejects undeclared tool arguments, and honors `cairnmind mcp generate` / `cairnmind mcp test-connection`.
- [ ] **Anchored vs. degraded external evidence (#624):** external writes citing live indexed repository files with verbatim/layout quotes (`metadata.evidence`) or verified passing check runs (`metadata.check_run_ids`) receive `origin_evidence: anchored`; unquoted `sources: []` writes, `checkpoint` records, stale quotes, and failed checks remain `origin_evidence: degraded`; `status: confirmed` stays refused for all session writes.
- [ ] **Claude Code subagent (`cairnmind-recorder`):** `.claude/agents/cairnmind-recorder.md` install (`--recorder` / `--no-recorder`), idempotency, inline MCP server isolation, and recorded external-origin attribution.

### Area 8: Complete CLI reference and observability (`#810`)

- [ ] **Every documented command and option:** execute every CLI command and option documented across `README.md` and `docs/`, checking both human terminal output and `--json` pipe output match docs and exit codes (`doctor --contract --format text`, `setup`, `store`, `project`, `scip manifest/import`, `models`, `records`).
- [ ] **Observability subsystem ([OBSERVABILITY.md](OBSERVABILITY.md), #810):**
  - Default off: unconfigured installation creates zero log/audit telemetry files and returns `404` on authenticated `GET /metrics` (`401` without the service Bearer token).
  - Structured logging (`text` and `json`) writes operational metadata only (zero raw code, memory content, tokens, or prompts).
  - Prometheus `GET /metrics` and OpenTelemetry OTLP/HTTP JSON export report counters/histograms accurately; invalid config (bad category, relative path, non-HTTPS remote OTLP URL, raw token in `credential_ref`) surfaces in `cairnmind doctor` without crashing.
  - Dedicated audit stream (`<data_dir>/logs/audit.jsonl`) uses `0600` private permissions, `schema_version: 1`, and redacts sensitive payloads.

### Area 9: Polish locale, narrow terminals, and responsive Web UI

- [ ] **Polish (`pl`) workspace and CLI sentences:** switch terminal language to Polish and verify panels, consent dialogs, error sentences, and `--backend` / `migrate` messages render cleanly without truncated or mixed placeholders.
- [ ] **Narrow and wide terminals:** verify `80x24` minimum layout, resize handling, and wide multi-column layouts remain legible and operable via keyboard.
- [ ] **Web Cockpit responsive layout:** verify `cairnmind ui` across desktop and narrow viewport widths with no horizontal overflow or clipped primary actions.

### Area 10: Hostile user and core integrity

- [ ] **Malformed and unexpected inputs:** bad UTF-8 paths, oversized arguments, missing permissions, non-existent projects, conflicting env vars (`CAIRNMIND_PORT`, `CAIRNMIND_ARCADE_CONNECT_URL`, `CAIRNMIND_OLLAMA_URL`), and invalid config files fail closed with clear messages.
- [ ] **Interrupted operations and killed processes:** `SIGINT`/`SIGKILL` during `index`, `backup`, `restore`, `migrate`, or `engine stop` leaves the single-writer lock clean or surfaces actionable recovery (`restore_unfinished`, `index-build-in-progress`, `migrate --resume` / `--abort`).
- [ ] **Security and person-act boundaries:** attempts via CLI or direct HTTP/UI requests without the active workspace person key or valid CSRF token cannot confirm records, confirm plans, replace confirmed records, or delete project memory; `cairnmind ui --read-only` rejects mutations.
- [ ] **Kernel log check on crashes:** before reporting any crash/OOM under concurrent load, check `dmesg` / OS crash logs to distinguish process OOM kills from Cairnmind defects.

## 4. Cross-platform sign-off matrix (#159)

Every supported platform must be exercised in a real terminal by a person on the final release candidate before tagging `1.0.0`:

| Platform | Tester | Candidate & Commit | Clean Install Pass? | Upgrade from `0.13.0` Pass? | Notes / Issues |
|---|---|---|---|---|---|
| Linux (native) | `piotrwozn` (`Ubuntu 24.04.5 LTS`) | `1.0.0-rc3` (`9279c70`) | Yes (re-verify `rc5`) | Verified via `rc3` clean + Docker Engine `26.12.1` | Clean install, Web Cockpit E2E, and `#454` dry core rounds passed on `rc3` (re-verify on `rc5`) |
| Windows via WSL2 | `piotrwozn` (`SuperComputer`) | `1.0.0-rc4` (`cae6960`) | Yes (`rc4`, re-verify `rc5`) | Yes (`0.13.0 -> rc2`) | `B1`/`B2`, `C1`–`C3`, `eval run` `20/20` (`4B LoRA v3` on RTX 4080 SUPER), and `C4` (`463` real Codex rollout lines, `0/8` `context_budget`/`citation_invalid`, direct `check://.../stderr` citation) passed on `rc4` |
| Native Windows 10/11 | `piotrwozn` (`SuperComputer`) | `1.0.0-rc4` (`cae6960`) | Yes (`rc4`, re-verify `rc5`) | Yes (`0.13.0 -> rc3`) | Clean + `0.13.0 -> rc3` upgrade (`cp1250`), `try`, wheel & `.tar.gz` `sdist` `ui --mock --no-open` without Node.js (Python `3.13.17`), and `autostart status` passed on Windows 11 Pro |
| macOS (Apple silicon) | `piotrwozn` (`Mac` M3 Pro) | `1.0.0-rc4` (`cae6960`) | Yes (`rc4`, re-verify `rc5`) | Yes (`0.13.0 -> rc4`) | Section 2 wheel + `sdist` install, `0.13.0 -> rc4` upgrade & rollback, `#454` Round 1 ArcadeDB `26.12.1` + Round 2 SQLite passed on `rc4` (re-verify on `rc5`) |

## 5. Two consecutive dry core attack rounds (#454)

Run after every PR targeting the candidate is merged. Attack each core invariant below; **any confirmed core defect resets the dry-round counter to `0`**:

- [ ] **Store and single-writer rule:** concurrent readers/writers, stale PID detection, `store takeover --yes`, lock contention.
- [ ] **Backup and restore:** bounded transactions, interrupted restore recovery (`restore_unfinished`), empty store restore, person-confirmation rule with open vs. closed workspace.
- [ ] **Indexing and code graph:** unchanged files, deleted/renamed/unreadable folders, SCIP manifest enforcement, graph parity.
- [ ] **Upgrades from `0.13.0`:** existing data directory migration, config backward compatibility, index-set rebuilds.
- [ ] **Person's acts:** workspace key enforcement, consent dialog typeahead guard, refusal of CLI/agent/HTTP/UI bypass attempts.
- [ ] **Answer refusals:** unsupported queries, absent feature queries, prompt injection resistance, strict support/names verification.

| Attack Round | Candidate & Commit | Date (UTC) | Scope Attacked | Core Findings Confirmed | Clean Round # (1 or 2) |
|---|---|---|---|---|---|
| Round 1 | | | | | |
| Round 2 | | | | | |

## 6. Seven-day zero-defect RC freeze log (#250)

The `1.0.0` tag may be created only after **7 consecutive days with zero confirmed blocking defects** (any finding reproduced a second time resets the clock via a new `rcN+1` candidate). Final `1.0.0` is built and published from the exact commit of the last passing candidate, unchanged:

| Candidate | Commit SHA | Freeze Start (UTC) | Day 1 | Day 2 | Day 3 | Day 4 | Day 5 | Day 6 | Day 7 | Confirmed Defects | Clock Reset? | Owner Sign-Off |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `1.0.0-rc1` | `1b2db1f` | 2026-12-09 | - | - | - | - | - | - | - | Superseded by PR #901 | Yes | - |
| `1.0.0-rc2` | `224552c` | 2026-12-09 | - | - | - | - | - | - | - | `#159` Windows/Codex/sandbox findings (PR #905) and ArcadeDB `26.12.1` writer-fence cache race (PR #908) | Yes | - |
| `1.0.0-rc3` | `9279c70` | 2026-12-11 | - | - | - | - | - | - | - | `#159` `C4` `pilot/` `ask`/`benchmark` transcript crowding & `sdist` `ui/dist/` bundle (PR #911) | Yes | - |
| `1.0.0-rc4` | `cae6960` | 2026-12-12 | - | - | - | - | - | - | - | Same-day MCP `100/100` schema metadata & sub-500 ms `serve` fast path (PR #913) | Yes | - |
| `1.0.0-rc5` | `1b2a77d` | 2026-12-12 | 0 | 0 | 0 | 0 | - | - | - | `0` confirmed defects across `1.0.0-rc5`; owner approved promotion to `1.0.0` on `2026-12-16` | No | `piotrwozn` (2026-12-16) |
