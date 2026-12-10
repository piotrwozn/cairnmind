import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Resvg } from '@resvg/resvg-js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const OUT_PATH = path.resolve(__dirname, '..', 'public', 'og-image.png');

const svg = `
<svg width="1200" height="630" viewBox="0 0 1200 630" fill="none" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <pattern id="grid24" width="24" height="24" patternUnits="userSpaceOnUse">
      <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#87afd7" stroke-opacity="0.06" stroke-width="1"/>
    </pattern>
  </defs>

  <!-- Void #060709 4px Gutter -->
  <rect width="1200" height="630" fill="#060709"/>

  <!-- Left Matte Obsidian Pane -->
  <rect x="20" y="20" width="548" height="590" rx="8" fill="#101318" stroke="#f1f5f9" stroke-opacity="0.08"/>
  <text x="58" y="72" fill="#8b98a9" font-family="Consolas, monospace" font-size="16">Apache-2.0 · Local MCP Referee · Zero GPU</text>

  <!-- Cairn 3-stone mark -->
  <rect x="58" y="196" width="52" height="52" rx="6" fill="#141820" stroke="#f1f5f9" stroke-opacity="0.09"/>
  <rect x="72" y="229" width="24" height="6" rx="3" fill="#f1f5f9"/>
  <rect x="75.5" y="221" width="17" height="5.8" rx="2.9" fill="#87afd7"/>
  <rect x="79.5" y="213" width="9" height="5.5" rx="2.75" fill="#9fb0c2"/>

  <!-- Two-tone Swiss Headline -->
  <text x="58" y="308" fill="#f1f5f9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="35" font-weight="500">Your agent says “Done”.</text>
  <text x="58" y="354" fill="#8b98a9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="35" font-weight="400">Cairnmind makes it prove it.</text>

  <text x="58" y="422" fill="#8b98a9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="18">Blocks stale completions, cites live repo lines,</text>
  <text x="58" y="448" fill="#8b98a9" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="18">and carries plans across Claude, Codex &amp; Cursor.</text>

  <!-- Rectangular CTA bar -->
  <rect x="58" y="514" width="196" height="44" rx="6" fill="#f1f5f9"/>
  <text x="156" y="542" text-anchor="middle" fill="#060709" font-family="Consolas, monospace" font-size="16" font-weight="600">$ cairnmind try</text>
  <text x="276" y="542" fill="#8b98a9" font-family="Consolas, monospace" font-size="16">cairnmind.dev</text>

  <!-- Right Orthographic Grid Stage -->
  <rect x="572" y="20" width="608" height="590" rx="8" fill="#080c12" stroke="#87afd7" stroke-opacity="0.14"/>
  <rect x="572" y="20" width="608" height="590" rx="8" fill="url(#grid24)"/>

  <!-- Framed Terminal App Window -->
  <rect x="610" y="88" width="532" height="454" rx="6" fill="#090c11" stroke="#f1f5f9" stroke-opacity="0.14" stroke-width="1.5"/>
  <line x1="610" y1="134" x2="1142" y2="134" stroke="#f1f5f9" stroke-opacity="0.10"/>
  <text x="638" y="116" fill="#f1f5f9" font-family="Consolas, monospace" font-size="14">[pts/0] claude-code · cairnmind mcp:stdio</text>

  <text x="638" y="176" fill="#8b98a9" font-family="Consolas, monospace" font-size="15">14:12 Update src/checkout.py (+2/-1)</text>
  <text x="638" y="208" fill="#87afd7" font-family="Consolas, monospace" font-size="15">mcp.remember({"task": "checkout-tax", "state": "done"})</text>

  <rect x="638" y="232" width="476" height="84" rx="4" fill="#f47067" fill-opacity="0.12" stroke="#f47067" stroke-opacity="0.34"/>
  <text x="658" y="264" fill="#f47067" font-family="Consolas, monospace" font-size="16" font-weight="700">✕ BLOCKED BY CAIRNMIND (fingerprint_mismatch)</text>
  <text x="658" y="294" fill="#d8dee6" font-family="Consolas, monospace" font-size="14">src/checkout.py changed after last unit test run</text>

  <rect x="638" y="336" width="476" height="84" rx="4" fill="#8fd08a" fill-opacity="0.12" stroke="#8fd08a" stroke-opacity="0.32"/>
  <text x="658" y="368" fill="#f1f5f9" font-family="Consolas, monospace" font-size="15">$ cairnmind check run billing unit --task checkout-tax</text>
  <text x="658" y="398" fill="#8fd08a" font-family="Consolas, monospace" font-size="16" font-weight="700">✓ PASS · sha256 pinned · task marked done</text>

  <rect x="638" y="446" width="476" height="62" rx="4" fill="#101318" stroke="#f1f5f9" stroke-opacity="0.10"/>
  <text x="658" y="482" fill="#8fd08a" font-family="Consolas, monospace" font-size="15" font-weight="700">Issue #22 A/B: 10/10 with Cairnmind vs 7/10 CLAUDE.md</text>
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
