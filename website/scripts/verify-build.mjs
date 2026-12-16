import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DIST = path.resolve(__dirname, '..', 'dist');

const errors = [];
const warnings = [];

function walkHtml(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkHtml(full));
    else if (entry.name.endsWith('.html')) out.push(full);
  }
  return out;
}

function checkRequiredStaticFiles() {
  const mustExist = [
    'robots.txt',
    'llms.txt',
    'llms-full.txt',
    'sitemap-index.xml',
    'favicon.svg',
    'favicon.ico',
    'icon-512.png',
    'apple-touch-icon.png',
    'og-image.png',
    'search-index.json',
    '_headers',
    'media/demo-60s.svg',
    'media/try-demo.gif',
    'media/try-demo-poster.webp',
    'media/handoff-poster.webp',
    'media/handoff-demo.mp4',
    'media/tui-workspace.svg',
    'media/author-avatar.webp',
    'media/product-demo-0130.mp4',
    'media/product-demo-0130-poster.webp',
  ];
  for (const rel of mustExist) {
    const abs = path.join(DIST, rel);
    if (!fs.existsSync(abs)) {
      errors.push(`Missing required dist file: ${rel}`);
    }
  }

  const robotsPath = path.join(DIST, 'robots.txt');
  if (fs.existsSync(robotsPath)) {
    const robots = fs.readFileSync(robotsPath, 'utf-8');
    for (const token of ['GPTBot', 'OAI-SearchBot', 'ClaudeBot', 'PerplexityBot', 'Google-Extended', 'sitemap-index.xml']) {
      if (!robots.includes(token)) {
        errors.push(`robots.txt missing required directive/token: ${token}`);
      }
    }
  }

  const llmsPath = path.join(DIST, 'llms.txt');
  if (fs.existsSync(llmsPath)) {
    const llms = fs.readFileSync(llmsPath, 'utf-8');
    const hasRepoUrl = (llms.match(/https?:\/\/[^\s)>\]"']+/g) ?? []).some((raw) => {
      try {
        const u = new URL(raw.replace(/[.,;:!?]+$/, ''));
        return (
          u.protocol === 'https:' &&
          u.hostname === 'github.com' &&
          (u.pathname === '/piotrwozn/cairnmind' || u.pathname.startsWith('/piotrwozn/cairnmind/'))
        );
      } catch {
        return false;
      }
    });
    if (!hasRepoUrl || !llms.includes('/docs/')) {
      errors.push('llms.txt missing GitHub or /docs/ links');
    }
  }

  const searchIdxPath = path.join(DIST, 'search-index.json');
  if (fs.existsSync(searchIdxPath)) {
    const parsed = JSON.parse(fs.readFileSync(searchIdxPath, 'utf-8'));
    if (!Array.isArray(parsed) || parsed.length < 20) {
      errors.push(`search-index.json too small (${Array.isArray(parsed) ? parsed.length : 'invalid'})`);
    }
  }

  const sitemapIndexPath = path.join(DIST, 'sitemap-index.xml');
  if (fs.existsSync(sitemapIndexPath)) {
    const idxXml = fs.readFileSync(sitemapIndexPath, 'utf-8');
    const sitemapLocs = [...idxXml.matchAll(/<loc>([^<]+)<\/loc>/gi)].map((m) => m[1].trim());
    if (sitemapLocs.length === 0) {
      errors.push('sitemap-index.xml contains no <loc> entries');
    }
    for (const loc of sitemapLocs) {
      const cleanPath = loc.replace(/^https?:\/\/[^/]+/, '').replace(/^\/+/, '');
      const subPath = path.join(DIST, cleanPath);
      if (!fs.existsSync(subPath)) {
        errors.push(`sitemap-index.xml references missing sitemap file: ${cleanPath}`);
        continue;
      }
      const subXml = fs.readFileSync(subPath, 'utf-8');
      const urls = [...subXml.matchAll(/<url>[\s\S]*?<loc>([^<]+)<\/loc>/gi)].map((m) => m[1].trim());
      if (urls.length === 0) {
        errors.push(`${cleanPath} contains 0 URLs`);
      }
      for (const u of urls) {
        if (/\/404(?:\.html|\/)?$/i.test(u)) {
          errors.push(`${cleanPath} exposes 404 URL in sitemap: ${u}`);
        }
      }
    }
  }
}

const NAMED_ENTITIES = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: ' ',
  mdash: '—',
  ndash: '–',
  semi: ';',
  lsquo: '‘',
  rsquo: '’',
  ldquo: '“',
  rdquo: '”',
  hellip: '…',
  times: '×',
  rarr: '→',
  larr: '←',
  copy: '©',
};

function decodeHtmlEntities(s) {
  return s.replace(/&(#\d+|#x[0-9a-f]+|[a-z][a-z0-9]+);/gi, (full, body) => {
    const low = body.toLowerCase();
    if (NAMED_ENTITIES[low] !== undefined) return NAMED_ENTITIES[low];
    if (low.startsWith('#x')) {
      const cp = Number.parseInt(low.slice(2), 16);
      return Number.isFinite(cp) ? String.fromCodePoint(cp) : full;
    }
    if (low.startsWith('#')) {
      const cp = Number.parseInt(low.slice(1), 10);
      return Number.isFinite(cp) ? String.fromCodePoint(cp) : full;
    }
    return full;
  });
}

function replaceUntilStable(input, pattern, replacement = '') {
  let prev = input;
  while (true) {
    const next = prev.replace(pattern, replacement);
    if (next === prev) return next;
    prev = next;
  }
}

function stripNonDomBlocks(html) {
  let cur = html;
  while (true) {
    let next = replaceUntilStable(cur, /<!--[\s\S]*?-->/g, '');
    next = replaceUntilStable(next, /<script\b[^>]*>[\s\S]*?<\/script\b[^>]*>/gi, '');
    next = replaceUntilStable(next, /<style\b[^>]*>[\s\S]*?<\/style\b[^>]*>/gi, '');
    if (next === cur) break;
    cur = next;
  }
  return cur
    .replace(/<!--[\s\S]*$/g, '')
    .replace(/<(?:script|style)\b[\s\S]*$/gi, '');
}

function resolveDistTarget(href) {
  const clean = href.split('#')[0].split('?')[0];
  if (!clean || clean === '/') return path.join(DIST, 'index.html');
  const rel = clean.replace(/^\/+/, '');
  const direct = path.join(DIST, rel);
  if (fs.existsSync(direct) && fs.statSync(direct).isFile()) return direct;
  const asIndex = path.join(DIST, rel, 'index.html');
  if (fs.existsSync(asIndex)) return asIndex;
  const asHtml = path.join(DIST, `${rel}.html`);
  if (fs.existsSync(asHtml)) return asHtml;
  return null;
}

const htmlIdsCache = new Map();

function getHtmlIds(absPath) {
  if (htmlIdsCache.has(absPath)) return htmlIdsCache.get(absPath);
  const ids = new Set();
  if (fs.existsSync(absPath) && absPath.endsWith('.html')) {
    const content = stripNonDomBlocks(fs.readFileSync(absPath, 'utf-8'));
    for (const m of content.matchAll(/\bid=(?:"([^"]+)"|'([^']+)')/gi)) {
      const val = m[1] || m[2];
      if (val) ids.add(val);
    }
  }
  htmlIdsCache.set(absPath, ids);
  return ids;
}

if (!fs.existsSync(DIST)) {
  console.error('dist/ does not exist. Run `npm run build` first.');
  process.exit(1);
}

checkRequiredStaticFiles();

// Release-freshness guards: copy that went stale once must not come back silently.
const STALE_COPY_GUARDS = [
  { page: 'index.html', forbidden: ['v0.12.0 ·', 'local browser cockpit', 'auto-follow code refactors', 'cairnmind-0.13.0-py3-none-any.whl'] },
  { page: 'install/index.html', forbidden: ['cairnmind-0.13.0-py3-none-any.whl'] },
  { page: 'benchmarks/index.html', forbidden: ['Time (0.12.0 / 0.11.0)', 'Zero complete-and-wrong'] },
  { page: 'features/index.html', forbidden: ['@decision', 'Obsidian Glass browser inspector'] },
  { page: 'faq/index.html', forbidden: ['Obsidian web inspector'] },
];
for (const guard of STALE_COPY_GUARDS) {
  const abs = path.join(DIST, guard.page);
  if (!fs.existsSync(abs)) {
    errors.push(`Missing page for stale-copy guard: ${guard.page}`);
    continue;
  }
  const html = fs.readFileSync(abs, 'utf-8');
  for (const phrase of guard.forbidden) {
    if (html.includes(phrase)) errors.push(`${guard.page}: contains stale copy "${phrase}"`);
  }
}
const changelogPage = path.join(DIST, 'docs', 'changelog', 'index.html');
if (fs.existsSync(changelogPage) && !fs.readFileSync(changelogPage, 'utf-8').includes('(#461)')) {
  errors.push('docs/changelog/index.html: native Windows annotation (#461) missing');
}

const htmlFiles = walkHtml(DIST);
const seenTitles = new Map();
const seenDescriptions = new Map();
let totalHtmlBytes = 0;

for (const file of htmlFiles) {
  const rel = path.relative(DIST, file).replace(/\\/g, '/');
  const html = fs.readFileSync(file, 'utf-8');
  totalHtmlBytes += Buffer.byteLength(html, 'utf-8');

  if (!/<html[^>]*\blang="en"/i.test(html)) {
    errors.push(`${rel}: missing <html lang="en">`);
  }

  if (!html.includes('href="#main-content"')) {
    errors.push(`${rel}: missing skip-to-content link`);
  }

  const domHtml = stripNonDomBlocks(html);
  const headingHtml = replaceUntilStable(domHtml, /<template\b[^>]*>[\s\S]*?<\/template\b[^>]*>/gi, '');

  const h1Matches = [...headingHtml.matchAll(/<h1\b[^>]*>/gi)];
  if (h1Matches.length !== 1) {
    errors.push(`${rel}: expected exactly 1 <h1>, found ${h1Matches.length}`);
  }

  // Title & description checks (including SERP length discipline on decoded text)
  const titleMatch = html.match(/<title>([^<]+)<\/title>/i);
  if (!titleMatch || !titleMatch[1].trim()) {
    errors.push(`${rel}: missing <title>`);
  } else {
    const t = decodeHtmlEntities(titleMatch[1].trim());
    if (seenTitles.has(t)) {
      errors.push(`${rel}: duplicate <title> "${t}" (also on ${seenTitles.get(t)})`);
    }
    seenTitles.set(t, rel);
    if (!rel.startsWith('docs/') && rel !== '404.html' && t.length > 62) {
      errors.push(`${rel}: <title> exceeds 62 chars (${t.length}): "${t}"`);
    }
  }

  const descMatch = html.match(/<meta\s+name="description"\s+content="([^"]+)"/i);
  if (!descMatch || decodeHtmlEntities(descMatch[1].trim()).length < 25) {
    errors.push(`${rel}: missing or too short <meta name="description">`);
  } else if (rel !== '404.html') {
    const d = decodeHtmlEntities(descMatch[1].trim());
    if (seenDescriptions.has(d)) {
      warnings.push(`${rel}: duplicate meta description with ${seenDescriptions.get(d)}`);
    }
    seenDescriptions.set(d, rel);
    if (!rel.startsWith('docs/') && (d.length < 110 || d.length > 162)) {
      errors.push(`${rel}: <meta description> outside 110..162 SERP range (${d.length})`);
    }
  }

  const requiredTags = [
    /<meta\s+property="og:title"\s+content="[^"]+"/i,
    /<meta\s+property="og:description"\s+content="[^"]+"/i,
    /<meta\s+property="og:image"\s+content="[^"]+"/i,
    /<meta\s+name="twitter:card"\s+content="summary_large_image"/i,
  ];
  if (rel !== '404.html') {
    requiredTags.unshift(/<link\s+rel="canonical"\s+href="https?:\/\/[^"]+"/i);
  } else {
    if (/<link\s+rel="canonical"/i.test(html)) {
      errors.push('404.html: must not emit <link rel="canonical"> on noindex 404 page');
    }
    if (!/<meta\s+name="robots"\s+content="[^"]*noindex/i.test(html)) {
      errors.push('404.html: missing <meta name="robots" content="noindex...">');
    }
  }
  for (const requiredTag of requiredTags) {
    if (!requiredTag.test(html)) {
      errors.push(`${rel}: missing required SEO/OG tag matching ${requiredTag}`);
    }
  }

  // Validate JSON-LD blocks
  const jsonLdBlocks = [...html.matchAll(/<script\s+type="application\/ld\+json"[^>]*>([\s\S]*?)<\/script\b[^>]*>/gi)];
  const ldTypes = new Set();
  for (const block of jsonLdBlocks) {
    try {
      const parsed = JSON.parse(block[1]);
      const types = Array.isArray(parsed['@type'])
        ? parsed['@type']
        : parsed['@type']
          ? [parsed['@type']]
          : [];
      for (const t of types) {
        ldTypes.add(t);
        if (t === 'TechArticle') {
          if (!parsed.headline || !parsed.datePublished || !parsed.dateModified || !parsed.image || !parsed.author?.name) {
            errors.push(`${rel}: TechArticle JSON-LD missing required Rich Results field`);
          }
        } else if (t === 'SoftwareApplication') {
          if (!parsed.name || parsed.offers?.price === undefined || !parsed.offers?.priceCurrency || !parsed.image) {
            errors.push(`${rel}: SoftwareApplication JSON-LD missing required Rich Results field`);
          }
        } else if (t === 'FAQPage') {
          const validFaq =
            Array.isArray(parsed.mainEntity) &&
            parsed.mainEntity.length > 0 &&
            parsed.mainEntity.every(
              (item) =>
                item?.['@type'] === 'Question' &&
                Boolean(item?.name) &&
                item?.acceptedAnswer?.['@type'] === 'Answer' &&
                Boolean(item?.acceptedAnswer?.text)
            );
          if (!validFaq) {
            errors.push(`${rel}: FAQPage JSON-LD has invalid mainEntity Question/Answer entries`);
          }
        }
      }
    } catch (err) {
      errors.push(`${rel}: invalid JSON-LD block (${err.message})`);
    }
  }
  if (rel === 'index.html' && !ldTypes.has('SoftwareApplication')) {
    errors.push('index.html: missing SoftwareApplication JSON-LD');
  }
  if (rel === 'faq/index.html' && !ldTypes.has('FAQPage')) {
    errors.push('faq/index.html: missing FAQPage JSON-LD');
  }

  // Check images have non-empty alt (or explicit empty alt ONLY when decorative aria-hidden/role="presentation")
  for (const img of domHtml.matchAll(/<img\b([^>]*)>/gi)) {
    const attrs = img[1];
    const altMatch = attrs.match(/\balt=(?:"([^"]*)"|'([^']*)')/i);
    if (!altMatch) {
      errors.push(`${rel}: <img> missing alt attribute`);
      continue;
    }
    const altVal = (altMatch[1] ?? altMatch[2] ?? '').trim();
    const isDecorative = /\baria-hidden="true"/i.test(attrs) || /\brole="presentation"/i.test(attrs);
    if (!altVal && !isDecorative) {
      errors.push(`${rel}: <img> has empty alt without aria-hidden="true" or role="presentation"`);
    }
  }

  // Check for empty href="" or src=""
  if (/\b(?:href|src|poster)=(?:""|'')/i.test(domHtml)) {
    errors.push(`${rel}: contains empty href, src, or poster attribute`);
  }

  // Check internal href, src, and poster resolve in dist/ (including #fragment target IDs)
  for (const link of domHtml.matchAll(/\b(href|src|poster)=(?:"(\/[^"]*)"|'(\/[^']*)')/gi)) {
    const attrName = link[1].toLowerCase();
    const target = link[2] || link[3];
    if (!target || target.startsWith('//')) continue;
    const resolved = resolveDistTarget(target);
    if (!resolved) {
      errors.push(`${rel}: broken internal target "${target}"`);
      continue;
    }
    const hashIdx = target.indexOf('#');
    if (attrName === 'href' && hashIdx !== -1) {
      const rawFrag = target.slice(hashIdx + 1).trim();
      if (rawFrag) {
        let frag = rawFrag;
        try {
          frag = decodeURIComponent(rawFrag);
        } catch {}
        if (!getHtmlIds(resolved).has(frag)) {
          errors.push(`${rel}: broken internal fragment "#${frag}" in "${target}"`);
        }
      }
    }
  }

  const selfIds = getHtmlIds(file);
  for (const sameLink of domHtml.matchAll(/\bhref=(?:"#([^"]+)"|'#([^']+)')/gi)) {
    let frag = (sameLink[1] || sameLink[2] || '').trim();
    if (!frag) continue;
    try {
      frag = decodeURIComponent(frag);
    } catch {}
    if (!selfIds.has(frag)) {
      errors.push(`${rel}: broken same-page fragment "#${frag}"`);
    }
  }

  const cleanedHtml = replaceUntilStable(
    replaceUntilStable(domHtml, /<pre\b[^>]*>[\s\S]*?<\/pre\b[^>]*>/gi, ''),
    /<code\b[^>]*>[\s\S]*?<\/code\b[^>]*>/gi,
    ''
  );
  const visibleText = decodeHtmlEntities(cleanedHtml.replace(/<[^>]+>/g, ' '));

  // Enforce zero em-dash across EVERY page (including /docs/*)
  const emIdx = visibleText.indexOf('—');
  if (emIdx !== -1) {
    const snippet = visibleText.slice(Math.max(0, emIdx - 32), emIdx + 40).replace(/\s+/g, ' ').trim();
    errors.push(`${rel}: visible prose contains forbidden em-dash (—): "...${snippet}..."`);
  }

  // Enforce strict heading hierarchy & zero semicolon prose on non-docs authored pages
  if (!rel.startsWith('docs/')) {
    const depths = [...headingHtml.matchAll(/<h([1-6])\b/gi)].map((m) => Number(m[1]));
    for (let i = 1; i < depths.length; i += 1) {
      if (depths[i] > depths[i - 1] + 1) {
        errors.push(`${rel}: heading hierarchy skips from h${depths[i - 1]} to h${depths[i]}`);
        break;
      }
    }

    const semiIdx = visibleText.indexOf(';');
    if (semiIdx !== -1) {
      const snippet = visibleText.slice(Math.max(0, semiIdx - 32), semiIdx + 40).replace(/\s+/g, ' ').trim();
      errors.push(`${rel}: visible prose contains forbidden semicolon (;): "...${snippet}..."`);
    }

    // Check alt, title, aria-label, and SEO/OG meta content attributes for em-dash or semicolon
    const attrRegex = /\b(?:alt|title|aria-label)=(?:"([^"]+)"|'([^']+)')/gi;
    for (const m of cleanedHtml.matchAll(attrRegex)) {
      const val = decodeHtmlEntities(m[1] ?? m[2] ?? '');
      if (val.includes('—') || val.includes(';')) {
        errors.push(`${rel}: attribute contains forbidden em-dash or semicolon: ${m[0].slice(0, 90)}`);
      }
    }
    const metaRegex = /<meta\s+(?:name|property)="(?:description|og:title|og:description|og:image:alt|twitter:title|twitter:description|twitter:image:alt)"\s+content="([^"]+)"/gi;
    for (const m of html.matchAll(metaRegex)) {
      const val = decodeHtmlEntities(m[1]);
      if (val.includes('—') || val.includes(';')) {
        errors.push(`${rel}: meta tag contains forbidden em-dash or semicolon: ${m[0].slice(0, 100)}`);
      }
    }
  }
}

// Measure JS asset footprint
const astroDir = path.join(DIST, '_astro');
let jsBytes = 0;
let jsCount = 0;
if (fs.existsSync(astroDir)) {
  for (const name of fs.readdirSync(astroDir)) {
    if (name.endsWith('.js')) {
      jsCount += 1;
      jsBytes += fs.statSync(path.join(astroDir, name)).size;
    }
  }
}

console.log(
  `[verify-build] audited ${htmlFiles.length} HTML pages (${(totalHtmlBytes / 1024).toFixed(1)} KB HTML total), ${jsCount} JS chunks (${(jsBytes / 1024).toFixed(1)} KB uncompressed).`
);

if (warnings.length > 0) {
  console.warn(`[verify-build] ${warnings.length} warning(s):`);
  for (const w of warnings) console.warn(`  WARN: ${w}`);
}

if (errors.length > 0) {
  console.error(`[verify-build] FAILED with ${errors.length} error(s):`);
  for (const e of errors) console.error(`  ERR: ${e}`);
  process.exit(1);
}

console.log('[verify-build] PASS — SEO, JSON-LD, links, AI crawler files, and a11y checks all green.');
