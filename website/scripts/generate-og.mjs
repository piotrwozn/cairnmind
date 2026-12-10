import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Resvg } from '@resvg/resvg-js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const OUT_PATH = path.resolve(__dirname, '..', 'public', 'og-image.png');

const svg = `
<svg width="1200" height="630" viewBox="0 0 1200 630" fill="none" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <pattern id="dots20" width="20" height="20" patternUnits="userSpaceOnUse">
      <circle cx="10" cy="10" r="1" fill="#ffffff" fill-opacity="0.08"/>
    </pattern>
  </defs>

  <!-- Carbon Zinc #09090b full-bleed canvas -->
  <rect width="1200" height="630" fill="#09090b"/>
  <rect x="610" y="0" width="590" height="630" fill="#0c0c0f"/>
  <rect x="610" y="0" width="590" height="630" fill="url(#dots20)"/>
  <line x1="610" y1="0" x2="610" y2="630" stroke="#ffffff" stroke-opacity="0.08"/>

  <!-- Top eyebrow pill -->
  <rect x="58" y="54" width="380" height="32" rx="6" fill="#34d399" fill-opacity="0.10" stroke="#34d399" stroke-opacity="0.28"/>
  <circle cx="76" cy="70" r="4" fill="#34d399"/>
  <text x="90" y="75" fill="#34d399" font-family="Consolas, monospace" font-size="14">Apache-2.0 · Local MCP Referee · Zero GPU</text>

  <!-- Updated 3-stone Cairn mark -->
  <rect x="58" y="168" width="52" height="52" rx="8" fill="#131317" stroke="#ffffff" stroke-opacity="0.12"/>
  <rect x="72" y="201" width="24" height="6" rx="3" fill="#fafafa"/>
  <rect x="75.5" y="193" width="17" height="5.8" rx="2.9" fill="#34d399"/>
  <rect x="79.5" y="185" width="9" height="5.5" rx="2.75" fill="#a1a1aa"/>

  <!-- Two-tone Headline -->
  <text x="58" y="286" fill="#fafafa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="36" font-weight="500">Your agent says “Done”.</text>
  <text x="58" y="334" fill="#a1a1aa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="36" font-weight="400">Cairnmind makes it prove it.</text>

  <text x="58" y="402" fill="#a1a1aa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="18">Blocks stale completions, cites live repo lines,</text>
  <text x="58" y="428" fill="#a1a1aa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="18">and carries plans across Claude, Codex &amp; Cursor.</text>

  <!-- Crisp White CTA -->
  <rect x="58" y="512" width="196" height="46" rx="6" fill="#fafafa"/>
  <text x="156" y="541" text-anchor="middle" fill="#09090b" font-family="Consolas, monospace" font-size="16" font-weight="600">$ cairnmind try</text>
  <text x="276" y="541" fill="#a1a1aa" font-family="Consolas, monospace" font-size="16">cairnmind.dev</text>

  <!-- Framed Terminal App Window -->
  <rect x="646" y="84" width="504" height="462" rx="8" fill="#09090b" stroke="#ffffff" stroke-opacity="0.14" stroke-width="1.5"/>
  <line x1="646" y1="130" x2="1150" y2="130" stroke="#ffffff" stroke-opacity="0.10"/>
  <text x="672" y="112" fill="#fafafa" font-family="Consolas, monospace" font-size="14">[pts/0] claude-code · mcp:stdio</text>

  <text x="672" y="172" fill="#a1a1aa" font-family="Consolas, monospace" font-size="15">14:12 edit src/checkout.py (+2/-1)</text>
  <text x="672" y="204" fill="#34d399" font-family="Consolas, monospace" font-size="15">mcp.remember({"task": "checkout-tax", "state": "done"})</text>

  <rect x="672" y="232" width="452" height="84" rx="6" fill="#f87171" fill-opacity="0.10" stroke="#f87171" stroke-opacity="0.34"/>
  <text x="692" y="264" fill="#f87171" font-family="Consolas, monospace" font-size="15" font-weight="700">✕ BLOCKED (fingerprint_mismatch)</text>
  <text x="692" y="294" fill="#e4e4e7" font-family="Consolas, monospace" font-size="13.5">src/checkout.py changed after last unit check run</text>

  <rect x="672" y="336" width="452" height="84" rx="6" fill="#34d399" fill-opacity="0.10" stroke="#34d399" stroke-opacity="0.32"/>
  <text x="692" y="368" fill="#fafafa" font-family="Consolas, monospace" font-size="14">$ cairnmind check run billing unit --task checkout-tax</text>
  <text x="692" y="398" fill="#34d399" font-family="Consolas, monospace" font-size="15" font-weight="700">✓ PASS · sha256 pinned · task marked done</text>

  <rect x="672" y="446" width="452" height="62" rx="6" fill="#111114" stroke="#ffffff" stroke-opacity="0.10"/>
  <text x="692" y="482" fill="#34d399" font-family="Consolas, monospace" font-size="13" font-weight="700">Litestar 3.0 A/B: 100.0% reuse · -19.4% cache · -13.3% tools</text>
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
