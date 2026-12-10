import { REPO_META } from '@/lib/repoMeta';

/**
 * Single source of the *measured* facts of the current release.
 *
 * Counts that can be derived from the repository at build time (Python modules, test functions,
 * contract fixtures, version) live in `REPO_META` (src/lib/repoMeta.ts). Everything here is a figure
 * that was measured once for the release and is quoted with its source, so every page (home, FAQ,
 * features, benchmarks, llms-full.txt) shows the same number. Update this file when a release ships.
 */
export const RELEASE = {
  /** Package version read from pyproject.toml at build time. */
  version: REPO_META.version,
  /** Fallback release date when the GitHub API is unavailable at build time (commit "Release 0.13.0 (#877)"). */
  dateIso: '2026-12-06T08:32:53Z',

  /**
   * Test cases collected by `pytest --collect-only` (parametrized cases included) on the current HEAD tree.
   * Measured 6 Dec 2026: 8,139 collected, 8,137 in the default selection (2 deselected).
   */
  testCasesCollected: 8137,

  /** Regression-test-locked hardening rounds: tests/**\/test_gate_round1…77 (#863 is round 77). */
  hardeningRounds: 77,
  hardeningModules: 76,

  /** CHANGELOG 0.13.0: 21 consecutive load-suite runs (#221). */
  soak: { runs: 21, executions: '~168,350', productFailures: 0, issue: '#221' },

  /** CHANGELOG 0.13.0 (#411): scripts/measure_symbol_anchoring.py on Cairnmind's src/ history. */
  symbolAnchoring: {
    reductionPct: '94.7%',
    symbolEvaluations: '1,077',
    fileLevelEvaluations: '20,338',
    commits: 59,
    issue: '#411',
  },

  /** CHANGELOG 0.13.0 / docs/evaluation/RESULTS.md (#169): 10,000-record first `memory snapshot`. */
  snapshot10k: {
    before: '160 to 186 s',
    after: '7.0 to 7.3 s',
    speedup: '24×',
    environment: 'WSL 2, Intel Core i9-14900K, ArcadeDB 26.11.1, 3 runs each',
    issue: '#169',
  },

  /** CHANGELOG 0.13.0 (#410): resident memory of the knowledge service over a long session. */
  serviceMemory: {
    before: '1.4 GB',
    after: '~320 MB',
    environment: 'one long editing session before and after, with malloc arenas trimmed (glibc)',
    issue: '#410',
  },

  /** CHANGELOG 0.13.0 (#409): first indexing pass after one file changes. */
  oneFileReindex: {
    before: '5.6 s',
    after: '~2 s',
    environment: 'project of 586 files',
    issue: '#409',
  },

  /** `cairnmind mcp generate --client <name>` presets (README.md, CHANGELOG 0.13.0). */
  mcpPresets: [
    'claude-code',
    'claude-desktop',
    'cursor',
    'windsurf',
    'vscode',
    'cline',
    'roo-code',
    'codex',
    'gemini-cli',
    'zed',
    'generic',
  ],
} as const;

const fmt = new Intl.NumberFormat('en-US');

export const RELEASE_FORMATTED = {
  testCasesCollected: fmt.format(RELEASE.testCasesCollected),
  mcpPresetCount: RELEASE.mcpPresets.length,
} as const;
