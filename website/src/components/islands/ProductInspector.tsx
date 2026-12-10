import { useRef, useState, type KeyboardEvent } from 'react';
import { Check, Copy, FileCode2 } from 'lucide-react';
import type { ContractSample } from '@/lib/contracts';

interface Props {
  samples: ContractSample[];
  repoUrl: string;
}

function announceCopied(msg: string) {
  const live = document.getElementById('cm-live-status');
  if (!live) return;
  live.textContent = '';
  window.requestAnimationFrame(() => {
    live.textContent = msg;
  });
}

export default function ProductInspector({ samples, repoUrl }: Props) {
  const [selectedId, setSelectedId] = useState<string>(samples[0]?.id ?? '');
  const [copied, setCopied] = useState(false);
  const [expandedJson, setExpandedJson] = useState(false);
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const active = samples.find((s) => s.id === selectedId) ?? samples[0];
  if (!active) return null;

  const isMcpCall = active.command.startsWith('mcp.');
  const jsonLines = active.payloadPretty.split('\n');
  const isLongJson = jsonLines.length > 16;
  const displayedJson = expandedJson || !isLongJson ? active.payloadPretty : jsonLines.slice(0, 14).join('\n');

  const handleTabKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    let nextIdx: number | null = null;
    if (e.key === 'ArrowRight') nextIdx = (idx + 1) % samples.length;
    else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + samples.length) % samples.length;
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = samples.length - 1;
    if (nextIdx === null) return;
    e.preventDefault();
    setSelectedId(samples[nextIdx].id);
    setExpandedJson(false);
    tabRefs.current[nextIdx]?.focus();
  };

  const copyCommand = async () => {
    try {
      await navigator.clipboard.writeText(active.command);
      setCopied(true);
      announceCopied(`Copied ${active.command}`);
      setTimeout(() => setCopied(false), 1600);
    } catch {}
  };

  return (
    <div className="rounded-[8px] border border-white/[0.1] bg-[#0c0c0f] p-5 sm:p-6">
      <div className="flex flex-wrap items-center justify-between gap-3 pb-4 border-b border-[var(--rule-subtle)]">
        <div>
          <p className="eyebrow">Live Contract Explorer</p>
          <h3 className="mt-1 text-lg sm:text-xl font-normal tracking-[-0.025em]">
            Inspect real CI-frozen JSON &amp; MCP outputs
          </h3>
        </div>
        <span className="glass-pill glass-pill-ok">
          <svg
            width="14"
            height="14"
            viewBox="0 0 28 28"
            fill="none"
            xmlns="http://www.w3.org/2000/svg"
            aria-hidden="true"
          >
            <rect x="4" y="19" width="20" height="5" rx="2.5" fill="currentColor" fillOpacity="0.95" />
            <rect x="7" y="12.5" width="14" height="4.8" rx="2.4" fill="var(--accent)" />
            <rect x="10.2" y="6" width="7.6" height="4.6" rx="2.3" fill="currentColor" fillOpacity="0.72" />
          </svg>
          Loaded directly from tests/fixtures/contracts/
        </span>
      </div>

      {/* Selector tabs */}
      <div
        role="tablist"
        aria-label="Frozen Cairnmind contract samples"
        className="mt-4 flex flex-wrap gap-5 border-b border-white/[0.08]"
      >
        {samples.map((sample, idx) => {
          const isSelected = sample.id === active.id;
          return (
            <button
              key={sample.id}
              ref={(el) => {
                tabRefs.current[idx] = el;
              }}
              type="button"
              role="tab"
              id={`contract-tab-${sample.id}`}
              aria-selected={isSelected}
              aria-controls="contract-panel"
              tabIndex={isSelected ? 0 : -1}
              onClick={() => {
                setSelectedId(sample.id);
                setExpandedJson(false);
              }}
              onKeyDown={(e) => handleTabKeyDown(e, idx)}
              className={`min-h-[44px] sm:min-h-[40px] px-0.5 py-2 text-xs font-mono cursor-pointer transition-colors bg-transparent border-0 border-b-2 -mb-px rounded-none ${
                isSelected
                  ? 'border-[#34d399] text-[#fafafa] font-medium'
                  : 'border-transparent text-[var(--text-muted)] hover:text-[var(--text-strong)]'
              }`}
            >
              {sample.label}
            </button>
          );
        })}
      </div>

      {/* Active payload view */}
      <div
        role="tabpanel"
        id="contract-panel"
        aria-labelledby={`contract-tab-${active.id}`}
        className="mt-5 grid grid-cols-1 lg:grid-cols-12 gap-5"
      >
        <div className="lg:col-span-5 flex flex-col justify-between gap-4">
          <div className="space-y-3">
            <span className="glass-pill">{active.category}</span>
            <p className="text-sm text-[var(--text-primary)] leading-relaxed">{active.summary}</p>

            <div className="spec-ledger grid-cols-1 mt-1">
              {active.highlights.map((h) => (
                <div key={h.field} className="spec-cell">
                  <p
                    className={`font-mono text-xs font-semibold ${
                      h.tone === 'ok'
                        ? 'text-[var(--ok)]'
                        : h.tone === 'warn'
                          ? 'text-[var(--warn)]'
                          : 'text-[var(--accent)]'
                    }`}
                  >
                    {h.field}
                  </p>
                  <p className="mt-1 text-xs text-[var(--text-muted)] leading-snug">{h.meaning}</p>
                </div>
              ))}
            </div>
          </div>

          <div className="pt-3 border-t border-[var(--glass-border)] flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
            <a
              href={`${repoUrl}/blob/main/${active.fixtureRelPath}`}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1.5 min-h-[44px]"
            >
              <FileCode2 size={13} aria-hidden="true" />
              View fixture on GitHub ↗
            </a>
            <a href="/docs/stable-contract/" className="inline-flex items-center min-h-[44px]">
              1.0 Contract →
            </a>
          </div>
        </div>

        <div className="lg:col-span-7 min-w-0 rounded-[6px] border border-[var(--glass-border)] bg-[var(--bg-code)] overflow-hidden flex flex-col">
          <div className="flex items-center justify-between gap-2 px-3.5 py-2 border-b border-[var(--glass-border)] bg-[var(--glass-bg-subtle)]">
            <code className="min-w-0 flex-1 text-xs text-[var(--accent)] truncate" title={active.command}>
              {isMcpCall ? `MCP · ${active.command}` : `$ ${active.command}`}
            </code>
            <button
              type="button"
              onClick={copyCommand}
              aria-label={`Copy ${active.command}`}
              className="inline-flex items-center gap-1 min-h-[44px] sm:min-h-[38px] px-3 py-1 rounded-[5px] text-xs font-mono border border-white/[0.12] bg-white/[0.06] text-[var(--text-primary)] hover:bg-white/[0.14] cursor-pointer shrink-0 transition-colors"
            >
              {copied ? <Check size={12} className="text-[var(--ok)]" aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
              {copied ? 'Copied' : 'Copy'}
            </button>
          </div>
          <div className="relative">
            <div className="cm-pre-scroll-wrap">
              <pre tabIndex={0} role="region" aria-label={`Frozen contract payload for ${active.command}`} className="m-0 p-4 text-xs leading-relaxed overflow-auto max-h-[380px] text-[var(--text-primary)]">
                <code>{displayedJson}</code>
              </pre>
            </div>
            {isLongJson && (
              <div className="px-4 py-2.5 border-t border-[var(--glass-border)] bg-[#09090b] flex items-center justify-between gap-2">
                <span className="font-mono text-[11px] text-[#8e8e98]">
                  {expandedJson ? `Showing all ${jsonLines.length} lines` : `Showing 14 of ${jsonLines.length} lines`}
                </span>
                <button
                  type="button"
                  onClick={() => setExpandedJson((prev) => !prev)}
                  className="min-h-[44px] sm:min-h-[36px] px-3 rounded-[5px] border border-white/[0.14] bg-white/[0.06] hover:bg-white/[0.14] font-mono text-xs text-[#fafafa] cursor-pointer transition-colors"
                >
                  {expandedJson ? 'Collapse JSON' : `Show full JSON (${jsonLines.length} lines)`}
                </button>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Zero-JS static summary of all 6 real contract samples */}
      <noscript>
        <div className="mt-6 pt-5 border-t border-[var(--glass-border)] grid grid-cols-1 md:grid-cols-2 gap-3">
          {samples.slice(1).map((s) => (
            <div key={s.id} className="p-3.5 rounded-[6px] border border-[var(--glass-border)] bg-[var(--glass-bg-subtle)]">
              <p className="font-mono text-xs text-[var(--accent)]">{s.command}</p>
              <p className="mt-1 text-xs text-[var(--text-muted)]">{s.summary}</p>
            </div>
          ))}
        </div>
      </noscript>
    </div>
  );
}
