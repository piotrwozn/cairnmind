import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Resvg } from '@resvg/resvg-js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const OUT_PATH = path.resolve(__dirname, '..', 'public', 'og-image.png');

const svg = `
<svg width="1200" height="630" viewBox="0 0 1200 630" fill="none" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <radialGradient id="steel" cx="30%" cy="22%" r="72%">
      <stop offset="0%" stop-color="#87afd7" stop-opacity="0.30"/>
      <stop offset="55%" stop-color="#1e4a78" stop-opacity="0.58"/>
      <stop offset="100%" stop-color="#09111c" stop-opacity="1"/>
    </radialGradient>
  </defs>

  <!-- Void #060709 Bento Gutters -->
  <rect width="1200" height="630" fill="#060709"/>

  <!-- Left Matte Obsidian Pane -->
  <rect x="20" y="20" width="548" height="590" rx="22" fill="#101318"/>
  <text x="58" y="72" fill="#8b98a9" font-family="Consolas, monospace" font-size="16">Apache-2.0 · Local MCP Referee · Zero GPU</text>

  <!-- Cairn 3-stone mark -->
  <rect x="58" y="196" width="52" height="52" rx="14" fill="#161b22" stroke="#f1f5f9" stroke-opacity="0.08"/>
  <rect x="72" y="229" width="24" height="6" rx="3" fill="#f1f5f9"/>
  <rect x="75.5" y="221" width="17" height="5.8" rx="2.9" fill="#87afd7"/>
  <rect x="79.5" y="213" width="9" height="5.5" rx="2.75" fill="#9fb0c2"/>

  <!-- Two-tone Swiss Headline -->
  <text x="58" y="308" fill="#f1f5f9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="35" font-weight="500">Your agent says “Done”.</text>
  <text x="58" y="354" fill="#8b98a9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="35" font-weight="400">Cairnmind makes it prove it.</text>

  <text x="58" y="422" fill="#8b98a9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="18">Blocks stale completions, cites live repo lines,</text>
  <text x="58" y="448" fill="#8b98a9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="18">and carries plans across Claude, Codex &amp; Cursor.</text>

  <!-- Pill bar -->
  <rect x="58" y="514" width="168" height="44" rx="22" fill="#f1f5f9"/>
  <text x="142" y="542" text-anchor="middle" fill="#060709" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="16" font-weight="600">Try in 15s</text>
  <text x="252" y="542" fill="#8b98a9" font-family="Consolas, monospace" font-size="16">cairnmind.dev</text>

  <!-- Right Steel-Navy Product Stage -->
  <rect x="576" y="20" width="604" height="590" rx="22" fill="#09111c"/>
  <rect x="576" y="20" width="604" height="590" rx="22" fill="url(#steel)"/>

  <!-- Framed Terminal App Window -->
  <rect x="614" y="88" width="528" height="454" rx="14" fill="#090c11" fill-opacity="0.94" stroke="#f1f5f9" stroke-opacity="0.16" stroke-width="1.5"/>
  <line x1="614" y1="134" x2="1142" y2="134" stroke="#f1f5f9" stroke-opacity="0.10"/>
  <circle cx="642" cy="111" r="5" fill="#f47067" fill-opacity="0.85"/>
  <circle cx="660" cy="111" r="5" fill="#f0cf87" fill-opacity="0.85"/>
  <circle cx="678" cy="111" r="5" fill="#8fd08a" fill-opacity="0.85"/>
  <text x="700" y="116" fill="#f1f5f9" font-family="Consolas, monospace" font-size="14">Claude Code · cairnmind mcp</text>

  <text x="642" y="176" fill="#8b98a9" font-family="Consolas, monospace" font-size="15">14:12 Update src/checkout.py (+2/-1)</text>
  <text x="642" y="208" fill="#87afd7" font-family="Consolas, monospace" font-size="15">mcp.remember({"task": "checkout-tax", "state": "done"})</text>

  <rect x="642" y="232" width="472" height="84" rx="10" fill="#f47067" fill-opacity="0.12" stroke="#f47067" stroke-opacity="0.34"/>
  <text x="662" y="264" fill="#f47067" font-family="Consolas, monospace" font-size="16" font-weight="700">✕ BLOCKED BY CAIRNMIND (fingerprint_mismatch)</text>
  <text x="662" y="294" fill="#d8dee6" font-family="Consolas, monospace" font-size="14">src/checkout.py changed after last unit test run</text>

  <rect x="642" y="336" width="472" height="84" rx="10" fill="#8fd08a" fill-opacity="0.12" stroke="#8fd08a" stroke-opacity="0.32"/>
  <text x="662" y="368" fill="#f1f5f9" font-family="Consolas, monospace" font-size="15">$ cairnmind check run billing unit --task checkout-tax</text>
  <text x="662" y="398" fill="#8fd08a" font-family="Consolas, monospace" font-size="16" font-weight="700">✓ PASS · sha256 pinned · task marked done</text>

  <rect x="642" y="446" width="472" height="62" rx="10" fill="#141820" stroke="#f1f5f9" stroke-opacity="0.10"/>
  <text x="662" y="482" fill="#8fd08a" font-family="Consolas, monospace" font-size="15" font-weight="700">Issue #22 A/B: 10/10 with Cairnmind vs 7/10 CLAUDE.md</text>
</svg>
`;

const resvg = new Resvg(svg, {
  fitTo: { mode: 'width', value: 1200 },
  font: { loadSystemFonts: true },
});
const pngData = resvg.render();
const pngBuffer = pngData.asPng();
fs.writeFileSync(OUT_PATH, pngBuffer);
console.log(`[generate-og] wrote ${OUT_PATH} (${pngBuffer.length} bytes, ${pngData.width}x${pngData.height})`);
