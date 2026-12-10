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
      <path d="M 24 0 L 0 0 0 24" fill="none" stroke="#ffffff" stroke-opacity="0.045" stroke-width="1"/>
    </pattern>
  </defs>

  <!-- Carbon Zinc #09090b Blueprint Drafting Canvas -->
  <rect width="1200" height="630" fill="#09090b"/>
  <rect x="40" y="34" width="1120" height="562" fill="#0c0c0f" stroke="#ffffff" stroke-opacity="0.1"/>
  <rect x="40" y="34" width="1120" height="562" fill="url(#grid24)"/>

  <!-- Corner Crosshair Marks (+) -->
  <path d="M 33 34 H 47 M 40 27 V 41 M 1153 34 H 1167 M 1160 27 V 41 M 33 596 H 47 M 40 589 V 603 M 1153 596 H 1167 M 1160 589 V 603" stroke="#fafafa" stroke-opacity="0.45" stroke-width="1.5"/>

  <!-- Top Blueprint Coordinate Strip -->
  <line x1="40" y1="84" x2="1160" y2="84" stroke="#ffffff" stroke-opacity="0.1"/>
  <text x="68" y="65" fill="#fafafa" font-family="Consolas, monospace" font-size="14" letter-spacing="1">[ 00 // LOCAL MCP REFEREE ]</text>
  <text x="815" y="65" fill="#34d399" font-family="Consolas, monospace" font-size="14">STDIO JSON-RPC · SHA-256 PIN · CPU ONNX NLI</text>

  <!-- Left Column: Cairn Mark + Headline -->
  <rect x="68" y="132" width="46" height="46" rx="7" fill="#131317" stroke="#ffffff" stroke-opacity="0.14"/>
  <rect x="79" y="161" width="24" height="5.5" rx="2.75" fill="#fafafa"/>
  <rect x="82.5" y="153.5" width="17" height="5.5" rx="2.75" fill="#34d399"/>
  <rect x="86.5" y="146" width="9" height="5.5" rx="2.75" fill="#a1a1aa"/>

  <text x="68" y="246" fill="#fafafa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="38" font-weight="500">Your agent says “Done”.</text>
  <text x="68" y="294" fill="#a1a1aa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="38" font-weight="400">Cairnmind makes it prove it.</text>

  <text x="68" y="362" fill="#a1a1aa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="17">Blocks stale writes on changed files, pins tests to SHA-256,</text>
  <text x="68" y="388" fill="#a1a1aa" font-family="Inter, Segoe UI, Arial, sans-serif" font-size="17">and carries verified state across Claude, Codex, and Cursor.</text>

  <!-- Command & Telemetry Footer -->
  <rect x="68" y="458" width="470" height="46" rx="6" fill="#09090b" stroke="#ffffff" stroke-opacity="0.14"/>
  <text x="86" y="486" fill="#34d399" font-family="Consolas, monospace" font-size="15">$</text>
  <text x="106" y="486" fill="#fafafa" font-family="Consolas, monospace" font-size="15">uvx --from cairnmind cairnmind try</text>
  <rect x="68" y="524" width="470" height="40" rx="5" fill="#111114" stroke="#34d399" stroke-opacity="0.32"/>
  <text x="86" y="549" fill="#34d399" font-family="Consolas, monospace" font-size="13.5" font-weight="700">Litestar 3.0 A/B: 100.0% reuse · -19.4% cache · -13.3% tools</text>

  <!-- Right Column: 3-Node Live Wire Bus Schematic -->
  <rect x="576" y="116" width="554" height="448" rx="8" fill="#09090b" stroke="#ffffff" stroke-opacity="0.14" stroke-width="1.5"/>
  <line x1="576" y1="158" x2="1130" y2="158" stroke="#ffffff" stroke-opacity="0.1"/>
  <circle cx="602" cy="137" r="4.5" fill="#f87171"/>
  <text x="618" y="142" fill="#fafafa" font-family="Consolas, monospace" font-size="13">LIVE MCP WIRE · src/checkout.py</text>

  <!-- Node 1 -> Wire -> Node 2 -> Wire -> Node 3 -->
  <rect x="602" y="182" width="144" height="58" rx="5" fill="#111114" stroke="#ffffff" stroke-opacity="0.14"/>
  <text x="614" y="204" fill="#8e8e98" font-family="Consolas, monospace" font-size="11">01 · AGENT</text>
  <text x="614" y="225" fill="#fafafa" font-family="Consolas, monospace" font-size="12">state="done"</text>

  <line x1="746" y1="211" x2="778" y2="211" stroke="#f87171" stroke-width="2" stroke-dasharray="4 4"/>
  <rect x="780" y="182" width="148" height="58" rx="5" fill="#111114" stroke="#f87171" stroke-opacity="0.5"/>
  <text x="792" y="204" fill="#f87171" font-family="Consolas, monospace" font-size="11">02 · REFEREE</text>
  <text x="792" y="225" fill="#fafafa" font-family="Consolas, monospace" font-size="12">BLOCKED (sha)</text>

  <line x1="928" y1="211" x2="960" y2="211" stroke="#34d399" stroke-width="2" stroke-dasharray="4 4"/>
  <rect x="962" y="182" width="144" height="58" rx="5" fill="#111114" stroke="#34d399" stroke-opacity="0.45"/>
  <text x="974" y="204" fill="#34d399" font-family="Consolas, monospace" font-size="11">03 · CHECK</text>
  <text x="974" y="225" fill="#fafafa" font-family="Consolas, monospace" font-size="12">pin a80c3e9</text>

  <!-- Verdict Console Cards -->
  <rect x="602" y="264" width="504" height="92" rx="6" fill="#f87171" fill-opacity="0.09" stroke="#f87171" stroke-opacity="0.34"/>
  <text x="622" y="294" fill="#f87171" font-family="Consolas, monospace" font-size="15" font-weight="700">✕ BLOCKED (fingerprint_mismatch)</text>
  <text x="622" y="324" fill="#e4e4e7" font-family="Consolas, monospace" font-size="13.5">disk digest 915d108 != pinned check cf37974</text>

  <rect x="602" y="376" width="504" height="92" rx="6" fill="#34d399" fill-opacity="0.09" stroke="#34d399" stroke-opacity="0.32"/>
  <text x="622" y="406" fill="#fafafa" font-family="Consolas, monospace" font-size="13.5">$ cairnmind check run checkout unit --task checkout-tax</text>
  <text x="622" y="436" fill="#34d399" font-family="Consolas, monospace" font-size="15" font-weight="700">✓ PASS · sha256 a80c3e9 pinned · task marked done</text>

  <text x="602" y="514" fill="#8e8e98" font-family="Consolas, monospace" font-size="12.5">99.33% CPU ONNX NLI (30.5ms p50) · 20/20 Golden Recall</text>
  <text x="602" y="538" fill="#a1a1aa" font-family="Consolas, monospace" font-size="12.5">Zero GPU for deterministic gates · Native Windows, Linux, macOS</text>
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
