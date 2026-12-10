import { useRef, useState, type KeyboardEvent } from 'react';
import { Check, Copy, Terminal } from 'lucide-react';
import installData from '@/data/install.json';

interface TabItem {
  id: string;
  label: string;
  badge: string;
  summary: string;
  blocks: { label: string; commands: string[] }[];
  note?: string;
}

const TABS: TabItem[] = [
  {
    id: installData.quickTry.id,
    label: installData.quickTry.label,
    badge: installData.quickTry.badge,
    summary: installData.quickTry.summary,
    blocks: [
      {
        label: '15-second ephemeral sandbox (zero files written)',
        commands: installData.quickTry.commands,
      },
      {
        label: installData.quickTry.localLabel,
        commands: installData.quickTry.localCommands,
      },
    ],
    note: installData.quickTry.note,
  },
  ...installData.platforms.map((p) => ({
    id: p.id,
    label: p.label,
    badge: p.badge,
    summary: p.summary,
    blocks: [
      { label: p.prereqLabel, commands: p.prereqCommands },
      { label: p.installLabel, commands: p.installCommands },
      { label: p.manualLabel, commands: p.manualCommands },
    ],
  })),
];

function announceCopied(msg: string) {
  const live = document.getElementById('cm-live-status');
  if (!live) return;
  live.textContent = '';
  window.requestAnimationFrame(() => {
    live.textContent = msg;
  });
}

function CopyCodeBlock({ label, commands }: { label: string; commands: string[] }) {
  const [copied, setCopied] = useState(false);
  const text = commands.join('\n');

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      announceCopied(`Copied commands for ${label}`);
      setTimeout(() => setCopied(false), 1800);
    } catch {}
  };

  return (
    <div className="rounded-[6px] border border-[var(--glass-border)] bg-[var(--bg-code)] overflow-hidden">
      <div className="flex items-center justify-between gap-2 px-3.5 py-2 border-b border-[var(--glass-border)] bg-[var(--glass-bg-subtle)]">
        <span className="inline-flex items-center gap-1.5 font-mono text-xs text-[var(--text-muted)]">
          <Terminal size={12} aria-hidden="true" />
          {label}
        </span>
        <button
          type="button"
          onClick={handleCopy}
          aria-label={`Copy commands for ${label}`}
          className="inline-flex items-center gap-1 min-h-[44px] sm:min-h-[38px] px-3 py-1 rounded-[5px] text-xs font-mono border border-white/[0.12] bg-white/[0.06] text-[var(--text-primary)] hover:bg-white/[0.14] cursor-pointer transition-colors"
        >
          {copied ? <Check size={12} className="text-[var(--ok)]" aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <div className="cm-pre-scroll-wrap">
        <pre tabIndex={0} role="region" aria-label={`Install commands for ${label}`} className="m-0 p-3.5 text-xs sm:text-[0.83rem] leading-relaxed overflow-x-auto text-[var(--text-strong)]">
          <code>{text}</code>
        </pre>
      </div>
    </div>
  );
}

export default function InstallSwitcher() {
  const [activeId, setActiveId] = useState<string>(TABS[0].id);
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const active = TABS.find((t) => t.id === activeId) ?? TABS[0];

  const handleTabKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    let nextIdx: number | null = null;
    if (e.key === 'ArrowRight') nextIdx = (idx + 1) % TABS.length;
    else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + TABS.length) % TABS.length;
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = TABS.length - 1;
    if (nextIdx === null) return;
    e.preventDefault();
    setActiveId(TABS[nextIdx].id);
    tabRefs.current[nextIdx]?.focus();
  };

  return (
    <div className="rounded-[8px] border border-white/[0.1] bg-[#0c0c0f] p-5 sm:p-6">
      <div
        role="tablist"
        aria-label="Installation platforms"
        className="flex flex-wrap gap-5 border-b border-white/[0.08]"
      >
        {TABS.map((tab, idx) => {
          const selected = tab.id === active.id;
          return (
            <button
              key={tab.id}
              ref={(el) => {
                tabRefs.current[idx] = el;
              }}
              type="button"
              role="tab"
              id={`install-tab-${tab.id}`}
              aria-selected={selected}
              aria-controls="install-panel"
              tabIndex={selected ? 0 : -1}
              onClick={() => setActiveId(tab.id)}
              onKeyDown={(e) => handleTabKeyDown(e, idx)}
              className={`min-h-[44px] min-w-[44px] sm:min-w-0 sm:min-h-[42px] px-1 py-2 text-xs sm:text-sm cursor-pointer transition-colors bg-transparent border-0 border-b-2 -mb-px rounded-none ${
                selected
                  ? 'border-[#34d399] text-[#fafafa] font-medium'
                  : 'border-transparent text-[var(--text-muted)] hover:text-[var(--text-strong)]'
              }`}
            >
              {tab.label}
            </button>
          );
        })}
      </div>

      <div
        role="tabpanel"
        id="install-panel"
        aria-labelledby={`install-tab-${active.id}`}
        className="mt-5 space-y-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm text-[var(--text-primary)] max-w-2xl leading-relaxed">{active.summary}</p>
          <span className="glass-pill">{active.badge}</span>
        </div>

        <div className="grid grid-cols-1 gap-3.5">
          {active.blocks.map((block) => (
            <CopyCodeBlock key={block.label} label={block.label} commands={block.commands} />
          ))}
        </div>

        {active.note && (
          <p className="text-xs font-mono text-[var(--text-muted)]">{active.note}</p>
        )}
      </div>

      <noscript>
        <div className="mt-6 pt-5 border-t border-[var(--glass-border)] space-y-4">
          <p className="font-mono text-xs text-[var(--text-muted)]">
            JavaScript is off, so all platform install commands are shown below:
          </p>
          {TABS.slice(1).map((tab) => (
            <div key={tab.id} className="space-y-2">
              <p className="text-sm font-semibold text-[var(--text-strong)]">
                {tab.label} ({tab.badge})
              </p>
              {tab.blocks.map((b) => (
                <pre key={b.label} tabIndex={0} role="region" aria-label={`${tab.label}: ${b.label} commands`} className="code-block">
                  <code>{b.commands.join('\n')}</code>
                </pre>
              ))}
            </div>
          ))}
        </div>
      </noscript>
    </div>
  );
}
