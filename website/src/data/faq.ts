import { REPO_META } from '@/lib/repoMeta';
import { RELEASE_FORMATTED } from '@/data/release';

export interface FaqItem {
  id: string;
  category: 'Core & Architecture' | 'Verification & Safety' | 'Setup & Platforms' | 'Project & Licensing';
  question: string;
  answer: string;
  docHref?: string;
  docLabel?: string;
}

export function renderInlineCode(text: string): string {
  const escaped = text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
  return escaped.replace(/`([^`]+)`/g, '<code class="code-inline">$1</code>');
}

export const FAQ_ITEMS: FaqItem[] = [
  {
    id: 'what-is-cairnmind',
    category: 'Core & Architecture',
    question: 'What does Cairnmind do beyond storing coding agent memory?',
    answer:
      'Cairnmind is a local verification, planning, code-intelligence, and memory service for coding agents. It requires verbatim source quotes for Q&A, enforces read-before-write resume packets and optimistic concurrency across assistants, and blocks "done" on test-gated tasks until fresh local checks match the current code fingerprint. It also builds a 12-language Tree-sitter + SCIP code graph for blast-radius impact analysis, runs under 500 ms CI pulse and serverless scan checks, and ships a cross-platform terminal workspace plus an optional local web cockpit that saves proposals only (only you confirm in the terminal workspace).',
    docHref: '/features/',
    docLabel: 'See all 6 capability pillars',
  },
  {
    id: 'do-i-need-gpu-or-ollama',
    category: 'Setup & Platforms',
    question: 'Do I need a GPU, Ollama, or local LLMs to use Cairnmind?',
    answer:
      'No. Models are completely optional. Without Ollama or a configured model server, Cairnmind runs in deterministic-only mode: plans, versioned tasks, fingerprint-bound test checks, code graph indexing, blast-radius impact, brief, pulse, and full-text passage search all work normally, while ask returns status: unavailable with matching passages instead of fabricating answers. You can add local Ollama models (the fine-tuned 4B LoRA v3 default hf.co/cairnmind/cairnmind-qwen35-4b-v3-gguf:Q4_K_M + qwen3-embedding:0.6b, ~3.3 GB total, or optional :Q8_0 / qwen3.5:9b) or an HTTPS OpenAI-compatible server whenever you want cited synthesis and background extraction.',
    docHref: '/docs/install/#5-download-the-models-optional',
    docLabel: 'Deterministic-only mode in INSTALL.md',
  },
  {
    id: 'how-fast-can-i-try',
    category: 'Setup & Platforms',
    question: 'How can I try Cairnmind without installing Java, Docker, or Ollama?',
    answer:
      'Run `uvx cairnmind try` for a 15-second ephemeral sandbox over examples/sample-project (writes zero files). For everyday persistent projects without Java, Docker, WSL2, or Ollama, embedded SQLite (`cairnmind init --backend sqlite`, WAL + FTS5, `state.db` schema v6) is the recommended, full Stable 1.0 backend — not a preview. Run `uv tool install cairnmind`, `cairnmind init --backend sqlite`, and `cairnmind project add my-app .`. Only if you later want HNSW vectors or a remote server do you need ArcadeDB (`cairnmind engine install` or `cairnmind engine start --docker`), migrating losslessly via `cairnmind migrate --to server`.',
    docHref: '/install/',
    docLabel: 'View all install paths',
  },
  {
    id: 'native-windows-support',
    category: 'Setup & Platforms',
    question: 'Does Cairnmind work on native Windows without WSL2 or tmux?',
    answer:
      'Yes. Cairnmind runs natively on Windows 10/11 via PowerShell (`pwsh -File scripts/install-windows.ps1`), stores data in %LOCALAPPDATA%\\cairnmind, opens the standalone Textual workspace directly in Windows Terminal without tmux, and enforces "only you confirm" via an owner-only Windows Named Pipe. Both Windows fast tests and full Windows ArcadeDB tests run in CI. WSL2 Ubuntu 24.04, Linux, and macOS Apple silicon are also supported.',
    docHref: '/docs/install/#native-windows-powershell',
    docLabel: 'Native Windows setup guide',
  },
  {
    id: 'which-assistants-supported',
    category: 'Core & Architecture',
    question: 'Which coding assistants and editors work with Cairnmind?',
    answer:
      'Cairnmind has first-class managed launchers for Codex CLI, Claude Code (including the optional cairnmind-recorder subagent), GitHub Copilot SDK (via optional `cairnmind[copilot]`), and built-in API agents (OpenAI, Anthropic, Ollama, and OpenAI-compatible servers). For editors and external MCP clients (Cursor, Cline, Windsurf, VS Code, Roo Code, Claude Desktop, Gemini CLI, Zed, Antigravity CLI, and generic stdio clients), `cairnmind mcp generate` writes atomic, backed-up presets with server-enforced `origin_history: unarchived` (`origin_evidence: anchored` when cited against live files or check runs, and `degraded` otherwise).',
    docHref: '/docs/external-clients/',
    docLabel: 'External clients documentation',
  },
  {
    id: 'how-prevents-hallucinations',
    category: 'Verification & Safety',
    question: 'How does Cairnmind prevent agents from hallucinating answers or lying about "done"?',
    answer:
      'Two separate mechanisms enforced in the local service, never by prompts alone. First, every `ask` answer must quote live source text verbatim and pair deterministic subject checks with LLM support and product-names verification (refusing 23–24 of 24 questions about absent technologies in four measured runs, none answered wrongly), otherwise returning `partial` or `unknown`. Second, tasks marked `requires_test` cannot transition to `done` without fresh local `cairnmind check run` evidence tied to the current worktree code fingerprint. Any one-line code edit immediately marks earlier test passes as stale.',
    docHref: '/benchmarks/',
    docLabel: 'See measured evaluation figures',
  },
  {
    id: 'only-a-person-confirms',
    category: 'Verification & Safety',
    question: 'Can a coding agent confirm its own findings, resolve conflicts, or bypass the secrets gate?',
    answer:
      'No. Only you confirm or dispute a record, resolve a conflict, confirm a plan, release past the secrets gate, accept unknown transcript record kinds, or delete project memory, using the in-memory confirmation key held exclusively by your open terminal workspace (the tmux server on POSIX, or an owner-only Named Pipe on native Windows). CLI flags, MCP tools, and service-token HTTP calls are refused by the store.',
    docHref: '/docs/stable-contract/#5-safety-rules',
    docLabel: 'Safety invariants in STABLE_CONTRACT.md',
  },
  {
    id: 'git-operations-and-plugins',
    category: 'Verification & Safety',
    question: 'Does Cairnmind ever commit to Git or load third-party plugins?',
    answer:
      'No on both counts. Cairnmind reads Git state and writes reviewable directories such as `.memory/cairnmind-published/`, but it never stages, commits, or pushes. It also never loads third-party plugin code inside its own processes. Check profiles, external MCP clients, third-party MCP tool servers, and custom transcript converters (`cairnmind importer add`) all run strictly out of process with scrubbed credentials.',
    docHref: '/docs/contracts/#extension-surfaces',
    docLabel: 'Extension surfaces & security model',
  },
  {
    id: 'stable-contract-1x',
    category: 'Core & Architecture',
    question: 'What does the 1.0 stable contract promise not to break?',
    answer: `Across all 1.x releases, Cairnmind locks documented CLI commands (including \`try\`, \`init --backend sqlite\`, \`migrate\`, and \`ask --verifier nli\`), exit codes, and \`--json\` shapes (${REPO_META.cliContractFixtures} frozen CLI \`--json\` fixtures, plus ${REPO_META.mcpContractFixtures} MCP captures), all 8 MCP tools and the v2 resume packet, lossless embedded SQLite (\`state.db\` schema v6 — full Stable 1.0, not a preview) and ArcadeDB store upgrades and bidirectional migration, opt-in CPU ONNX NLI verification (\`cairnmind[nli]\`), logical backups (\`.cairnmind.json.gz\`), portable snapshots (v1), published team memory (\`FORMAT.json\` v1), external transcript converters, \`config.json\` / \`CAIRNMIND_*\` env vars (including \`CAIRNMIND_MODEL_DIR\`), and core safety invariants. The only preview surface in 1.x is \`cairnmind ui\` (the optional local web Engineer Cockpit).`,
    docHref: '/docs/stable-contract/',
    docLabel: 'Read the full 1.0 Stable Contract',
  },
  {
    id: 'why-the-name-cairnmind',
    category: 'Project & Licensing',
    question: 'Why is it called Cairnmind?',
    answer:
      'A cairn is a stack of stones hikers leave on a ridge to mark a verified trail for the next walker. Cairnmind does the same for coding agents: durable, source-checked decisions, plans, and fresh test proof left by one session for the next.',
    docHref: '/docs/architecture/',
    docLabel: 'Read how Cairnmind is built',
  },
  {
    id: 'who-builds-cairnmind',
    category: 'Project & Licensing',
    question: 'Who builds Cairnmind and what license is it under?',
    answer: `Cairnmind is an independent open-source project under the Apache License 2.0, created and directed by Piotr Woźnicki. It is dogfooded to build itself: its ${REPO_META.pythonModulesFormatted} Python modules, ${RELEASE_FORMATTED.testCasesCollected} automated test cases, and ${REPO_META.contractFixturesFormatted} frozen fixtures (${REPO_META.cliContractFixtures} CLI + ${REPO_META.mcpContractFixtures} MCP) are developed by coding agents operating under Cairnmind’s own test gates with rules that only you confirm. ArcadeDB is licensed separately under Apache 2.0.`,
    docHref: '/docs/releasing/',
    docLabel: 'Inspect the release gate process',
  },
];
