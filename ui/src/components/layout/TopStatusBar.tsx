import {
  Activity,
  Cpu,
  Download,
  GitBranch,
  Lock,
  RefreshCw,
  Search,
  Terminal,
} from 'lucide-react';
import { getCockpitAdapter } from '@/api/client';
import type { ConnectionState } from '@/api/events';
import { GlassBadge } from '@/components/glass/GlassBadge';
import { StatusDot } from '@/components/glass/StatusPulse';
import { cn } from '@/lib/utils';
import type { ReindexProgressState, UiSnapshot } from '@/types/contracts';

interface TopStatusBarProps {
  snapshot: UiSnapshot | undefined;
  connection: ConnectionState;
  reindexProgress: ReindexProgressState | null;
  reindexing: boolean;
  onOpenPalette: () => void;
  onOpenAskDrawer: () => void;
  onReindex: () => void;
  onOpenDoctor: () => void;
  onOpenExport: () => void;
}

export function TopStatusBar({
  snapshot,
  connection,
  reindexProgress,
  reindexing,
  onOpenPalette,
  onOpenAskDrawer,
  onReindex,
  onOpenDoctor,
  onOpenExport,
}: TopStatusBarProps) {
  const project = snapshot?.project;
  const writable = snapshot?.capabilities?.writable ?? true;
  const readOnlyReason = snapshot?.capabilities?.read_only_reason;
  const activeSessions = snapshot?.sessions.length ?? 0;
  const outdatedSessions =
    snapshot?.sessions.filter((s) => s.sync_status === 'OUTDATED_ACK').length ?? 0;
  const stateRev = snapshot?.state_rev ?? 0;

  const adapter = getCockpitAdapter();
  const isMock = adapter.mode === 'mock';

  return (
    <header className="flex min-h-11 shrink-0 flex-wrap items-center justify-between gap-2 sm:gap-3 border-b border-white/[0.08] bg-[#09090b] px-3 sm:px-4 py-1.5 sm:py-0">
      {/* Left: Project Breadcrumb & Live Git Context */}
      <div className="flex min-w-0 items-center gap-2">
        <div className="flex min-w-0 items-center gap-1.5 text-xs">
          <h1 className="sr-only">cairnmind</h1>
          <span aria-hidden="true" className="text-[#8e8e98] font-mono-tabular">
            workspace
          </span>
          <span aria-hidden="true" className="text-[#52525b]">/</span>
          <span className="truncate font-medium text-[#fafafa]">
            {project?.name ?? 'Connecting…'}
          </span>
        </div>

        {project?.branch && (
          <GlassBadge tone="zinc" className="hidden xl:inline-flex">
            <GitBranch className="h-3 w-3 text-[#a1a1aa]" strokeWidth={1.5} />
            <span>{project.branch}</span>
            {project.head && <span className="text-[#8e8e98]">@{project.head.slice(0, 7)}</span>}
          </GlassBadge>
        )}

        <span className="hidden items-center gap-1.5 text-[11px] text-[#8e8e98] font-mono-tabular sm:inline-flex">
          <StatusDot tone={connection === 'LIVE' ? 'emerald' : 'amber'} pulse />
          <span className={connection === 'LIVE' ? 'text-[#34d399]' : 'text-[#fbbf24]'}>
            {connection}
          </span>
          <span aria-hidden="true" className="text-[#52525b]">·</span>
          <span>rev #{stateRev}</span>
        </span>

        {project?.mode === 'mock' && <GlassBadge tone="sky">MOCK</GlassBadge>}
        {!writable && (
          <GlassBadge tone="amber">
            <Lock className="h-2.5 w-2.5" strokeWidth={1.75} />
            <span>READ-ONLY</span>
          </GlassBadge>
        )}
      </div>

      {/* Right: Re-index Telemetry, Actions, Command Palette */}
      <div className="flex shrink-0 items-center gap-1.5">
        {reindexProgress && (
          <div className="hidden items-center gap-2 rounded-[5px] border border-[rgba(52,211,153,0.28)] bg-[rgba(52,211,153,0.08)] px-2 py-0.5 text-[10px] text-[#e4e4e7] font-mono-tabular lg:flex">
            <RefreshCw
              className={cn('h-3 w-3 text-[#34d399]', reindexProgress.active && 'animate-spin')}
              strokeWidth={1.5}
            />
            <span className="max-w-[110px] truncate">{reindexProgress.stage}</span>
            <progress
              aria-label="Repository re-index progress"
              value={reindexProgress.percent}
              max={100}
              className="cm-progress h-1.5 w-14"
            />
            <span>{reindexProgress.percent}%</span>
          </div>
        )}

        <GlassBadge tone={outdatedSessions > 0 ? 'amber' : 'emerald'} className="hidden lg:inline-flex">
          <Cpu className="h-3 w-3" strokeWidth={1.5} />
          <span>{activeSessions}</span>
          {outdatedSessions > 0 && <span className="text-[#fbbf24]">({outdatedSessions} stale)</span>}
        </GlassBadge>

        <div className="flex items-center gap-1 border-l border-white/[0.08] pl-2">
          <button
            type="button"
            onClick={onOpenAskDrawer}
            title="Open Quick Ask Drawer from any view"
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-[rgba(52,211,153,0.3)] bg-[rgba(52,211,153,0.1)] px-2.5 text-xs font-medium text-[#34d399] transition-colors hover:bg-[rgba(52,211,153,0.18)] hover:text-[#fafafa]"
          >
            <Terminal className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span className="sr-only sm:not-sr-only">Ask</span>
          </button>

          <button
            type="button"
            disabled={!writable || reindexing}
            onClick={onReindex}
            title={
              writable
                ? 'Re-index repository (POST /api/actions/reindex with SSE progress)'
                : readOnlyReason || 'Read-only mode: re-index disabled'
            }
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-white/[0.08] bg-[#131317] px-2 text-xs font-medium text-[#e4e4e7] transition-colors hover:border-white/[0.16] hover:text-[#fafafa] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <RefreshCw
              className={cn('h-3.5 w-3.5', reindexing && 'animate-spin text-[#34d399]')}
              strokeWidth={1.6}
            />
            <span className="sr-only xl:not-sr-only">Re-index</span>
          </button>

          <button
            type="button"
            onClick={onOpenDoctor}
            title="Run Doctor / Healthcheck (GET /api/doctor)"
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-white/[0.08] bg-[#131317] px-2 text-xs font-medium text-[#e4e4e7] transition-colors hover:border-white/[0.16] hover:text-[#fafafa]"
          >
            <Activity className="h-3.5 w-3.5 text-[#34d399]" strokeWidth={1.6} />
            <span className="sr-only xl:not-sr-only">Doctor</span>
          </button>

          <button
            type="button"
            onClick={onOpenExport}
            title="Export Safe Snapshot (team) with Redaction Gate"
            className="flex h-7 items-center gap-1.5 rounded-[5px] border border-white/[0.08] bg-[#131317] px-2 text-xs font-medium text-[#e4e4e7] transition-colors hover:border-white/[0.16] hover:text-[#fafafa]"
          >
            <Download className="h-3.5 w-3.5 text-[#a1a1aa]" strokeWidth={1.6} />
            <span className="sr-only xl:not-sr-only">Export</span>
          </button>

          {isMock && adapter.mockControls && (
            <button
              type="button"
              aria-pressed={!writable}
              onClick={() => {
                const flags = adapter.mockControls!.getMockFlags();
                adapter.mockControls!.setReadOnly(!flags.readOnly);
              }}
              title="Toggle simulated --read-only capability in ?mock=1"
              className={cn(
                'flex h-7 items-center gap-1 rounded-[5px] border px-2 text-[10px] font-mono-tabular transition-colors',
                !writable
                  ? 'border-[rgba(251,191,36,0.34)] bg-[rgba(251,191,36,0.12)] text-[#fbbf24]'
                  : 'border-white/[0.08] bg-[#111114] text-[#8e8e98] hover:text-[#fafafa]',
              )}
            >
              <Lock className="h-3 w-3" strokeWidth={1.5} />
              <span>RO</span>
            </button>
          )}
        </div>

        <button
          type="button"
          onClick={onOpenPalette}
          className="flex h-7 items-center gap-2 rounded-[5px] border border-white/[0.08] bg-[#111114] px-2.5 text-xs text-[#a1a1aa] transition-colors hover:border-white/[0.16] hover:text-[#fafafa]"
        >
          <Search className="h-3.5 w-3.5 text-[#8e8e98]" strokeWidth={1.6} />
          <span className="sr-only 2xl:not-sr-only">Search…</span>
          <kbd className="rounded-[3px] border border-white/[0.12] bg-[#18181d] px-1 py-0.25 text-[10px] text-[#a1a1aa] font-mono-tabular">
            Ctrl+K
          </kbd>
        </button>
      </div>
    </header>
  );
}
