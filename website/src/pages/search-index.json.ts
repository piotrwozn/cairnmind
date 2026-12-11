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
      excerpt: '15-second sandbox via v0.13.0 release wheel (uvx --from ... cairnmind-0.13.0-py3-none-any.whl cairnmind try), plus 1.0.0-rc3 install-wsl.sh, install-windows.ps1, SQLite and ArcadeDB 26.12.1 engines, remote TLS DB, and cairnmind mcp generate.',
    },
    {
      title: 'Measured Evaluations & Benchmarks',
      href: '/benchmarks/',
      section: 'Product',
      excerpt: '1.0.0-rc3 evaluation: 24-session litestar-org/litestar v3.0.0b0 A/B benchmark on Antigravity CLI (gemini-4-neon-medium, one-time index 289.64 s) achieved 100.0% vs 91.7% canonical primitive reuse, 430 vs 462 new SLOC (-6.9%), 156 vs 180 exploration calls (-13.3%), 1,992,934 vs 2,471,831 prompt cache tokens (-19.4%), 58,430 vs 65,605 output tokens (-10.9%), 317,855 vs 322,635 uncached tokens (-1.5% median), 699.29 s vs 651.79 s median wall time, and 16/20 symmetric external HTTP checks (create_test_client omission), plus 20/20 golden recall and 14/14 portable-memory checks.',
    },
    {
      title: 'Compare Cairnmind vs Alternatives',
      href: '/compare/',
      section: 'Compare',
      excerpt: 'Honest side-by-side comparisons against CLAUDE.md and AGENTS.md instruction files, built-in assistant memory, and vector or MCP memory layers.',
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
      excerpt: 'Production workflows: cross-agent cold handoffs, preventing hallucinated Done via fingerprint test gates, local 12-language code graph, and Git team memory.',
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
