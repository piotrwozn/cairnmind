import type { APIRoute } from 'astro';
import { getAllDocs } from '@/lib/docs';
import { COMPARISON_PAGES } from '@/data/comparisons';
import { USE_CASE_PAGES } from '@/data/useCases';
import { FAQ_ITEMS } from '@/data/faq';
import { FEATURE_PILLARS } from '@/data/features';

export const GET: APIRoute = async () => {
  const docs = await getAllDocs();

  const entries = [
    {
      title: 'Cairnmind Overview',
      href: '/',
      section: 'Product',
      excerpt:
        'Verified project memory, verbatim quotes, fingerprint-bound test gates, 12-language SCIP + Tree-sitter code graph, and cold handoffs.',
    },
    {
      title: 'All Implemented Capabilities',
      href: '/features/',
      section: 'Product',
      excerpt: FEATURE_PILLARS.map((p) => `${p.title}: ${p.capabilities.map((c) => c.name).join(', ')}`).join(' · '),
    },
    {
      title: 'Install Cairnmind (Linux, WSL2, macOS, Native Windows, Docker, MCP)',
      href: '/install/',
      section: 'Product',
      excerpt: 'v0.13.0 wheel quick-try (uvx --from ... cairnmind try), install-wsl.sh, install-windows.ps1, Docker engine, remote DB, cairnmind mcp generate.',
    },
    {
      title: 'Measured Evaluations & Benchmarks',
      href: '/benchmarks/',
      section: 'Product',
      excerpt: '0.13.0 release gate: 20/20 golden recall, 14/14 portable-memory checks, 15/15 kept extraction records, 16/20 real-repo Q&A (1 wrong), 23–24/24 absent-feature refusal, plus 24× faster snapshots and ~320 MB service memory.',
    },
    {
      title: 'Compare Cairnmind vs Alternatives',
      href: '/compare/',
      section: 'Compare',
      excerpt: 'Side-by-side comparison against markdown rules, plain vector RAG, graph-only memory, session compaction, and multi-agent sync hacks.',
    },
    ...COMPARISON_PAGES.map((c) => ({
      title: c.title,
      href: `/compare/${c.slug}/`,
      section: 'Compare',
      excerpt: c.intro,
    })),
    {
      title: 'Production Use Cases',
      href: '/use-cases/',
      section: 'Use Cases',
      excerpt: 'Workflow guides for solo coding-agent builders, multi-agent teams, large monorepos, and native Windows engineers.',
    },
    ...USE_CASE_PAGES.map((u) => ({
      title: u.title,
      href: `/use-cases/${u.slug}/`,
      section: 'Use Cases',
      excerpt: u.problemStatement,
    })),
    {
      title: 'Documentation Index',
      href: '/docs/',
      section: 'Docs',
      excerpt: 'Architecture, CLI and MCP contracts, evaluation methodology, SQLite/ArcadeDB storage, privacy guarantees, and upgrade guides.',
    },
    {
      title: 'Technical FAQ',
      href: '/faq/',
      section: 'FAQ',
      excerpt: FAQ_ITEMS.map((f) => f.question).join(' · '),
    },
    ...docs.map((d) => ({
      title: d.title,
      href: `/docs/${d.slug}/`,
      section: `Docs · ${d.group}`,
      excerpt: `${d.description} ${d.plainExcerpt}`.slice(0, 260),
    })),
  ];

  return new Response(JSON.stringify(entries), {
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
};
