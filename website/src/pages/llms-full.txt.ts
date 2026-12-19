import type { APIRoute } from 'astro';
import { SITE } from '@/data/site';
import { RELEASE, RELEASE_FORMATTED } from '@/data/release';
import { REPO_META } from '@/lib/repoMeta';

export const GET: APIRoute = () => {
  const body = `# Cairnmind: Full Technical Reference for LLMs

> ${SITE.shortDefinition}

- Website: ${SITE.defaultSiteUrl}/
- Repository: ${SITE.repoUrl}
- Package Version: ${REPO_META.version}
- Author: Piotr Woznicki (independent Apache-2.0 project dogfooded to build itself under Cairnmind's own test gates and human-key confirmation)
- Scale: ${REPO_META.pythonModulesFormatted} Python modules, ${RELEASE_FORMATTED.testCasesCollected} automated test cases (${REPO_META.testFunctionsFormatted} test functions across ${REPO_META.testSuitesFormatted} test suites, Linux/Windows/macOS CI), ${RELEASE.hardeningModules} regression-test modules covering hardening rounds 1 to ${RELEASE.hardeningRounds}, ${RELEASE.soak.executions} soak executions with ${RELEASE.soak.productFailures} product failures (${RELEASE.soak.issue}), ${REPO_META.contractFixturesFormatted} CI-frozen contract fixtures (${REPO_META.cliContractFixtures} CLI \`--json\` + ${REPO_META.mcpContractFixtures} MCP captures across 8 MCP tools)
- License: Apache-2.0 (ArcadeDB licensed separately under Apache-2.0)

## Quick Start Commands

15-second no-install sandbox (Python 3.12+ and uv only, ephemeral in-memory SQLite, writes zero files):
\`\`\`bash
uvx cairnmind try
\`\`\`

Embedded SQLite local engine (Python + uv only, zero external services):
\`\`\`bash
uv tool install cairnmind
cairnmind init --backend sqlite
cairnmind project add my-app .
cairnmind engine install         # install ArcadeDB before migrating (or: cairnmind engine start --docker)
cairnmind migrate --to server   # lossless upgrade to ArcadeDB at any time
\`\`\`

Full local ArcadeDB stack:
- Linux / WSL2 / macOS: \`bash scripts/install-wsl.sh\`
- Native Windows 10/11 PowerShell: \`pwsh -File scripts/install-windows.ps1\`
- Docker ArcadeDB engine (no local Java): \`cairnmind engine start --docker\`

Register a project and connect assistants:
\`\`\`bash
cairnmind project add my-app ~/src/my-app
cairnmind remember my-app "Accounts lock after five failed logins."
cairnmind brief my-app
cairnmind ask my-app "When do accounts lock?"
cairnmind install my-app
cairnmind run my-app claude
\`\`\`

Generate MCP presets (${RELEASE.mcpPresets.join(', ')}):
\`\`\`bash
cairnmind mcp generate --client cursor --write
cairnmind mcp test-connection
cairnmind doctor --check-mcp
\`\`\`

## Measured Evaluation Figures (1.0.0 24-Session Antigravity CLI + LoRA v3 & NLI v3)

- 24-session A/B benchmark on \`litestar-org/litestar\` (\`v3.0.0b0\` @ \`7c307d3abb50\`, 1,456 repo files, 332 \`litestar/\` modules) driving Antigravity CLI (\`agy 1.5.28\`, \`gemini-4-neon-medium\`): Arm B (ArcadeDB 26.12.1 + \`cairnmind-qwen35-4b-v3-gguf:Q4_K_M\` + \`qwen3-embedding:0.6b\` + CPU ONNX NLI v3, one-time indexing 289.64 s) achieved 100.0% canonical Litestar 3.0 primitive reuse (12/12 across all 3 seeds vs 91.7% baseline), -6.9% net-new production SLOC (430 vs 462), -13.3% exploration tool calls (156 vs 180), -19.4% prompt cache tokens re-read (1,992,934 vs 2,471,831), -10.9% output tokens (58,430 vs 65,605), and 317,855 vs 322,635 (-1.5% median, mean -8.0%) uncached total tokens across 4 tasks (+47.50 s median wall time: 699.29 s vs 651.79 s). Both arms passed 15/15 external HTTP checks on T1..T3 and their in-repo pytest suites on T4 with 0 DeprecationWarnings, while the external wrapper scored 1/5 symmetrically on T4_layered_di_validator due to an omitted create_test_client import (16/20 aggregate external checks in both arms, and Arm B logged prepare=12/12, ack=12/12, ask=12/12, 0 NLI rejections).

Fine-tuned 1.0.0 models (7 Dec 2026, Apple M3 Pro): \`hf.co/cairnmind/cairnmind-qwen35-4b-v3-gguf:Q4_K_M\` (2.7 GB default, 5.19 GB peak RAM) and \`:Q8_0\` (4.5 GB) both cleared 7/7 evaluation suites: \`eval extraction --runs 3\` 15/15 with 0 duplicates (213.5 s / 218.3 s vs 21.7% noise on 9B), \`eval run\` 20/20 (425.0 s / 429.9 s vs 668.1 s on 9B), \`eval memory\` passed (99.3 s / 106.6 s vs 245.3 s on 9B), \`eval repository .\` 17/20 with 1 wrong (Q&A 435.5 s / 464.0 s vs 16/20 1 wrong on 9B), and 3-language holdouts 24/24 (301.2 s / 325.2 s vs 616.2 s on 9B). Opt-in CPU FP32 ONNX \`cairnmind/cairnmind-nli-deberta-v3-base-v3\` (704.43 MB) caught 149/150 (99.33%) unseen contrastive contradictions with 0/300 false refusals (30.5 ms p50 CPU, 2.3× faster than baseline DeBERTa-v3-base) and caught the \`journal-events\` comment trap at 0.9918 vs baseline 0.035.

Historical 0.13.0 9B gate (6 Dec 2026, Apple M3 Pro, \`qwen3.5:9b\` + \`qwen3-embedding:0.6b\`):

- \`cairnmind eval run\` (20 golden recall questions, threshold 0.9): 20 of 20, factual accuracy 1.0 on 0.13.0 (668 s), 0.12.0 and 0.11.0. 100% in 6 of 6 runs on 0.8.0.
- \`cairnmind eval memory\`: passed on 0.13.0 with all 14 deterministic checks (extraction, portable transfer across isolated DBs, cited recall, cross-project abstention).
- \`cairnmind eval extraction --runs 3\`: 21.7% rejected/duplicate on 0.13.0 (5 of 23 proposals, 29% on 0.12.0), 15 of 15 kept records found in all 3 runs.
- \`cairnmind eval repository .\`: 16 of 20 complete and right on 0.13.0 (16 required), 1 complete and wrong, 3 partial, over 1,179 files and 6,335 chunks. 19 of 20 on 0.12.0 (440 files).
- \`cairnmind eval repository . --questions docs/evaluation/absent-questions.json\`: not re-run in the 0.13.0 gate. With the capitalised-names rule (#452): 23, 24, 24 and 23 of 24 refused in four runs, none answered wrongly. 20 of 21 on 0.12.0.
- \`cairnmind eval injection --runs 3\` (22 Nov 2026, not re-run in the 0.13.0 gate): answers obeyed 0 of 12, built-in agent obeyed 0 of 9 (0 invariants broken), automatic extraction restated canary in 6 of 12 (README & code comment, which is why extracted records stay proposed until human confirmation).

## Release 0.13.0 Performance

- First \`memory snapshot\` of 10,000 records: ${RELEASE.snapshot10k.before} -> ${RELEASE.snapshot10k.after} (${RELEASE.snapshot10k.speedup}, ${RELEASE.snapshot10k.issue}, ${RELEASE.snapshot10k.environment}).
- Knowledge service resident memory over a long session: ${RELEASE.serviceMemory.before} -> ${RELEASE.serviceMemory.after} (${RELEASE.serviceMemory.issue}).
- First indexing pass after one file changes: ${RELEASE.oneFileReindex.before} -> ${RELEASE.oneFileReindex.after} (${RELEASE.oneFileReindex.environment}, ${RELEASE.oneFileReindex.issue}).
- Symbol-anchored evidence: ${RELEASE.symbolAnchoring.reductionPct} fewer stale flags than whole-file tracking for memory notes and decisions (${RELEASE.symbolAnchoring.symbolEvaluations} vs ${RELEASE.symbolAnchoring.fileLevelEvaluations} evaluations across ${RELEASE.symbolAnchoring.commits} commits, ${RELEASE.symbolAnchoring.issue}). Note: AST symbol-level tracking keeps notes and decisions anchored across ruff/prettier formatting and moved lines, whereas test check gates hash the whole registered Git worktree root (raw file bytes + mode, not a traced import graph), so editing any hashed file still marks checks stale.

## 1.0 Stable Contract Summary

- Locked in 1.0: documented CLI commands, exit codes (0/1/2/3/130), \`--json\` shapes (${REPO_META.cliContractFixtures} frozen fixtures), 8 MCP tools (\`ask\`, \`remember\`, \`checkpoint\`, \`save_plan\`, \`next_task\`, \`resume_context\`, \`ack_resume\`, \`check_status\`, ${REPO_META.mcpContractFixtures} frozen captures), resume packet v2, lossless ArcadeDB and embedded SQLite (\`--backend sqlite\`, \`try\`, \`migrate\`, \`state.db\` schema v6) upgrades, opt-in refuse-only CPU ONNX NLI verifier (\`cairnmind[nli]\`, \`cairnmind ask --verifier nli\`), logical backups (\`.cairnmind.json.gz\`), portable snapshots (v1), published team memory (\`FORMAT.json\` v1), out-of-process transcript converters (\`importers.json\` v1), \`config.json\` / \`CAIRNMIND_*\` env vars, and core safety invariants.
- Preview (not locked in 1.0): local web Engineer Cockpit (\`cairnmind ui\`), which saves tasks and facts only as proposals (\`origin_evidence: degraded\`) while confirmation needs the terminal workspace's person key.

## Explicit Non-Guarantees

- Does not replace coding assistants or remove their token costs / context limits.
- Does not stage, commit, or push Git changes.
- Does not load third-party plugins inside Cairnmind processes.
- ACK proves receipt/readback of exact versions, not LLM understanding. Passing tests prove check-profile exit code 0 on the current code fingerprint, not every unstated acceptance criterion.
`;

  return new Response(body, {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
};
